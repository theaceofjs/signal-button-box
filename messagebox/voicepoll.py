#!/usr/bin/env python3
"""Button Box incoming-audio receiver.

Subscribes to the local signal-cli daemon, queues voice notes and ordinary
video soundtracks from allowed chats as WAVs for the button service to play
(answering-machine model: nothing auto-plays; the button's lamp signals
waiting messages), and turns Signal "viewed" receipts into listened notices.
The queue dir is persistent and survives reboots. Config is loaded from
/etc/messagebox/env by systemd.

signal-cli downloads every attachment the linked account receives. Anything
that is not queued is deleted as soon as its message is seen, and a periodic
sweep removes leftovers, so other people's photos and files do not accumulate.
"""
import json
import math
import os
import re
import subprocess
import time

from messagebox import signal_backend
from messagebox.contacts import ContactError, ContactStore
from messagebox.listened_receipts import ReceiptStore, load_listener_profiles
from messagebox.runtime_paths import APP_DIR, CONTACTS_FILE
from messagebox.runtime_paths import QUEUE_DIR as DEFAULT_QUEUE_DIR
from messagebox.runtime_paths import STATE_DIR

POLL_S = float(os.environ.get("MSGBOX_POLL_S", "3"))
QUEUE_DIR = str(DEFAULT_QUEUE_DIR)
EVENTS_FILE = str(STATE_DIR / "events.jsonl")
ATTACHMENTS_DIR = os.environ.get(
    "MSGBOX_SIGNAL_ATTACHMENTS", "/var/lib/messagebox/signal-cli/attachments"
)
ATTACHMENT_MAX_AGE_S = 3600
SWEEP_EVERY_S = 600
MAX_ATTEMPTS = 5
LISTENED_DIR = str(STATE_DIR / "listened-receipts")
LISTENED_FALLBACK_WAV = os.environ.get(
    "MSGBOX_LISTENED_FALLBACK_WAV",
    str(APP_DIR / "sounds" / "listen-receipts" / "someone-listened.wav"),
)
_SAFE_ATTACHMENT = re.compile(r"^[A-Za-z0-9_-][A-Za-z0-9_.-]{0,254}$")
VIDEO_MAX_BYTES = int(os.environ.get("MSGBOX_VIDEO_MAX_BYTES", str(100 * 1024 * 1024)))
VIDEO_MAX_DURATION_S = float(os.environ.get("MSGBOX_VIDEO_MAX_DURATION_S", "600"))


class MediaRejected(Exception):
    """A permanent media failure that should not be retried every poll."""


def load_contact_authorizations(path=CONTACTS_FILE):
    """Return validated ``chat ID -> receive_after`` authorization rules."""
    try:
        contacts = ContactStore(path).load()["contacts"]
    except ContactError:
        return {}
    return {
        jid: contact["receive_after"]
        for jid, contact in contacts.items()
    }


def message_is_authorized(item, authorizations):
    """Allow only exact configured chats, and only messages sent after adding them."""
    receive_after = authorizations.get(item.get("chat"))
    if receive_after is None:
        return False
    return item["timestamp"] / 1000 >= receive_after


def log_event(**ev):
    """Append an analytics event (best-effort; never breaks the pipeline)."""
    try:
        ev["ts"] = time.time()
        os.makedirs(os.path.dirname(EVENTS_FILE), exist_ok=True)
        with open(EVENTS_FILE, "a") as f:
            f.write(json.dumps(ev) + "\n")
    except Exception:
        print("event log error", flush=True)
# EQ for the small boxy speaker: cut low-mid mud, lift presence/highs, then
# normalize loudness. Set to "" to disable, or override with any ffmpeg -af chain.
EQ_FILTER = os.environ.get("MSGBOX_EQ_FILTER",
    "highpass=f=150,treble=g=6:f=3000,loudnorm=I=-16:TP=-1.5")
STATE_FILE = str(STATE_DIR / "seen.json")
_last_queue_ms = 0


def load_seen():
    try:
        with open(STATE_FILE) as f:
            return set(json.load(f))
    except (FileNotFoundError, ValueError):
        return set()


def save_seen(seen):
    os.makedirs(os.path.dirname(STATE_FILE), exist_ok=True)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(sorted(seen), f)
    os.replace(tmp, STATE_FILE)


def next_queue_ms():
    """Return a strictly increasing millisecond queue prefix."""
    global _last_queue_ms
    _last_queue_ms = max(int(time.time() * 1000), _last_queue_ms + 1)
    return _last_queue_ms


def audio_duration(path):
    """Return the first audio stream duration, or ``None`` when unavailable."""
    result = subprocess.run(
        [
            "ffprobe", "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=duration:format=duration", "-of", "json", path,
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        raise MediaRejected("invalid media")
    try:
        details = json.loads(result.stdout)
    except (TypeError, ValueError) as exc:
        raise MediaRejected("invalid media") from exc
    streams = details.get("streams") or []
    if not streams:
        raise MediaRejected("video has no audio track")

    candidates = [streams[0].get("duration"), (details.get("format") or {}).get("duration")]
    for raw in candidates:
        try:
            duration = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isfinite(duration) and duration >= 0:
            return duration
    return None


def wav_duration(path):
    try:
        import wave
        with wave.open(path) as wav:
            return wav.getnframes() / wav.getframerate()
    except Exception:
        return None


def safe_unlink(path):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def attachment_path(attachment_id):
    """Return the daemon's local file for an attachment ID, refusing path tricks."""
    if not isinstance(attachment_id, str) or not _SAFE_ATTACHMENT.fullmatch(attachment_id):
        return None
    return os.path.join(ATTACHMENTS_DIR, attachment_id)


def attachment_ids(value):
    """Collect every attachment ID anywhere in a notification."""
    found = set()
    if isinstance(value, dict):
        if isinstance(value.get("id"), str) and isinstance(value.get("contentType"), str):
            found.add(value["id"])
        for child in value.values():
            found |= attachment_ids(child)
    elif isinstance(value, list):
        for child in value:
            found |= attachment_ids(child)
    return found


def discard_attachment(attachment_id):
    path = attachment_path(attachment_id)
    if path:
        safe_unlink(path)


def sweep_attachments(keep=(), now=None):
    """Delete leftover attachments older than an hour, except ones still pending."""
    cutoff = (time.time() if now is None else now) - ATTACHMENT_MAX_AGE_S
    try:
        entries = list(os.scandir(ATTACHMENTS_DIR))
    except FileNotFoundError:
        return
    for entry in entries:
        try:
            if (
                entry.name not in keep
                and entry.is_file(follow_symlinks=False)
                and entry.stat().st_mtime < cutoff
            ):
                os.unlink(entry.path)
        except FileNotFoundError:
            pass


def media_key(item):
    return f"{item['sender']}:{item['timestamp']}:{item['attachment_id']}"


def queue_message(message, source_path):
    media_type = message["media_type"]
    if media_type == "video":
        source_size = os.path.getsize(source_path)
        if source_size > VIDEO_MAX_BYTES:
            raise MediaRejected("video exceeds the configured size limit")
        duration = audio_duration(source_path)
        if duration is not None and duration > VIDEO_MAX_DURATION_S:
            raise MediaRejected("video exceeds the configured duration limit")

    os.makedirs(QUEUE_DIR, exist_ok=True)
    # Millisecond prefix keeps the queue sorted oldest-first.
    qwav = os.path.join(QUEUE_DIR, f"{next_queue_ms()}-{message['timestamp']}.wav")
    qtmp = qwav + ".part"
    qmeta = qwav + ".json"
    qmeta_tmp = qmeta + ".part"
    metadata_published = False
    try:
        eq = ["-af", EQ_FILTER] if EQ_FILTER else []
        audio_selection = ["-map", "0:a:0", "-vn"] if media_type == "video" else []
        # Probe metadata is advisory. Always cap video output so corrupt or
        # misreported input cannot expand until the process timeout or storage
        # exhaustion on the Pi.
        duration_limit = ["-t", str(VIDEO_MAX_DURATION_S)] if media_type == "video" else []
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-i", source_path,
                *audio_selection, *duration_limit, *eq,
                "-ar", "48000", "-ac", "1", "-f", "wav", qtmp,
            ],
            check=True,
            timeout=120,
        )
        duration = wav_duration(qtmp)
        if duration is None:
            raise MediaRejected("transcoded audio is invalid")
        if media_type == "video" and duration is not None and duration > VIDEO_MAX_DURATION_S:
            raise MediaRejected("video exceeds the configured duration limit")

        # Persist exact reply routing before exposing the WAV. The button
        # service never infers or falls back to another chat.
        with open(qmeta_tmp, "w") as f:
            json.dump({
                "version": 1,
                "chat": message["chat"],
                "msgid": str(message["timestamp"]),
                "sender_jid": message["sender"],
                "media_type": media_type,
            }, f, sort_keys=True)
            f.flush()
            os.fsync(f.fileno())
        os.replace(qmeta_tmp, qmeta)
        metadata_published = True
        os.replace(qtmp, qwav)  # WAV appears only after routing metadata
        return qwav, duration
    except subprocess.TimeoutExpired:
        raise
    except subprocess.CalledProcessError as exc:
        raise MediaRejected("media audio could not be decoded") from exc
    finally:
        safe_unlink(qtmp)
        safe_unlink(qmeta_tmp)
        if metadata_published and not os.path.exists(qwav):
            safe_unlink(qmeta)


def process_message(message, seen):
    """Queue one authorized attachment; return "queued", "skipped" or "retry".

    Signal has already delivered the file, so only local conversion can fail
    transiently. The attachment is deleted once the message is done.
    """
    started = time.time()
    msgid = str(message["timestamp"])
    print("NEW media message", flush=True)
    path = attachment_path(message["attachment_id"])
    if path is None or not os.path.isfile(path):
        print("SKIPPED media: attachment missing", flush=True)
        log_event(type="receive_skipped", msgid=msgid, reason="attachment missing")
        outcome = "skipped"
    else:
        try:
            queued_path, duration = queue_message(message, path)
            outcome = "queued"
        except MediaRejected as exc:
            print(f"SKIPPED media: {exc}", flush=True)
            log_event(type="receive_skipped", msgid=msgid, reason=str(exc))
            outcome = "skipped"
        except Exception:
            message["attempts"] = message.get("attempts", 0) + 1
            if message["attempts"] < MAX_ATTEMPTS:
                print("RETRY media: queue failure", flush=True)
                log_event(type="receive_retry", msgid=msgid, reason="queue failure")
                return "retry"
            print("SKIPPED media: repeated queue failure", flush=True)
            log_event(type="receive_skipped", msgid=msgid, reason="queue failure")
            outcome = "skipped"
    seen.add(media_key(message))
    save_seen(seen)
    if path:
        safe_unlink(path)
    if outcome == "queued":
        log_event(
            type="received",
            chat=message["chat"],
            sender=message.get("sender_name"),
            sender_jid=message["sender"],
            msgid=msgid,
            file=os.path.basename(queued_path),
            dur=duration,
        )
        print(f"QUEUED media total={time.time() - started:.1f}s", flush=True)
    return outcome


def handle_notification(notification, seen, authorizations, pending, receipts):
    """Queue authorized media, discard every other attachment, record receipts."""
    keep = set()
    known = {media_key(item) for item in pending}
    for item in signal_backend.incoming_media(notification):
        key = media_key(item)
        if key in seen or key in known or not message_is_authorized(item, authorizations):
            continue
        pending.append(item)
        known.add(key)
        keep.add(item["attachment_id"])
    for attachment_id in attachment_ids(notification) - keep:
        discard_attachment(attachment_id)

    receipt = signal_backend.viewed_receipt(notification)
    if receipt:
        try:
            notices = receipts.ingest_viewed(
                receipt, load_listener_profiles(CONTACTS_FILE), LISTENED_FALLBACK_WAV
            )
        except (OSError, ValueError):
            print("receipt error: not recorded", flush=True)
            notices = []
        for notice in notices:
            log_event(type="listen_receipt", listener=notice.listener_name, remote_id=notice.remote_id)


def drain(pending, seen):
    """Process pending media oldest first; keep only items that should retry."""
    pending[:] = [item for item in pending if process_message(item, seen) == "retry"]


def main(subscribe=signal_backend.subscribe):
    seen = load_seen()
    receipts = ReceiptStore(LISTENED_DIR)
    pending = []
    last_sweep = 0.0
    print(f"messagebox receiver up: seen={len(seen)}", flush=True)
    while True:
        try:
            for notification in subscribe(idle_s=POLL_S):
                if notification is not None:
                    handle_notification(
                        notification, seen, load_contact_authorizations(), pending, receipts
                    )
                drain(pending, seen)
                if time.monotonic() - last_sweep >= SWEEP_EVERY_S:
                    sweep_attachments(keep={item["attachment_id"] for item in pending})
                    last_sweep = time.monotonic()
        except signal_backend.SignalError as exc:
            print(f"receive connection lost: {exc.reason}", flush=True)
        except Exception:
            print("receive error: processing failed", flush=True)
        time.sleep(POLL_S)


if __name__ == "__main__":
    main()
