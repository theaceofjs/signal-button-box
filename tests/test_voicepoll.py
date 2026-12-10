import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from messagebox import voicepoll
from messagebox.contacts import ContactStore
from messagebox.listened_receipts import ReceiptStore
from messagebox.signal_backend import SignalError
from messagebox.voicepoll import (
    MediaRejected,
    load_contact_authorizations,
    message_is_authorized,
)


PERSON = "d588bf66-b91e-4000-80a2-027060724a2a"
OTHER = "8b0a4404-8f58-488b-886b-dd0d245b22a8"
GROUP = "group:NeOtPKRNUZTgjGVEW6MHjoyUaiLU/Gui0zXwP04twto="


def notification(*, sender=PERSON, timestamp=2_000_000, group=None, attachments=None, **envelope_extra):
    data = {
        "timestamp": timestamp,
        "attachments": attachments if attachments is not None else [
            {"contentType": "audio/aac", "id": f"voice-{timestamp}.m4a", "isVoiceNote": True}
        ],
    }
    if group:
        data["groupInfo"] = {"groupId": group[len("group:"):], "groupName": "Family"}
    envelope = {"sourceUuid": sender, "sourceName": "Grandma", "timestamp": timestamp, "dataMessage": data}
    envelope.update(envelope_extra)
    return {"jsonrpc": "2.0", "method": "receive", "params": {"subscription": 0, "result": {"envelope": envelope}}}


class StreamTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.attachments = self.root / "attachments"
        self.attachments.mkdir()
        self.receipts = ReceiptStore(str(self.root / "listened"))
        for name, value in {
            "ATTACHMENTS_DIR": str(self.attachments),
            "STATE_FILE": str(self.root / "seen.json"),
            "EVENTS_FILE": str(self.root / "events.jsonl"),
            "CONTACTS_FILE": str(self.root / "contacts.json"),
        }.items():
            patcher = mock.patch.object(voicepoll, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def attachment(self, name):
        path = self.attachments / name
        path.write_bytes(b"media")
        return path


class StreamHandlingTests(StreamTestCase):
    def test_authorized_media_is_pending_and_everything_else_is_deleted(self):
        authorizations = {GROUP: 1_000, PERSON: 1_000}
        cases = {
            "group": (notification(group=GROUP, timestamp=2_000_000), True),
            "direct": (notification(timestamp=2_000_001), True),
            "stranger": (notification(sender=OTHER, timestamp=2_000_002), False),
            "before_added": (notification(timestamp=999_999), False),
            "photo": (notification(timestamp=2_000_003, attachments=[{"contentType": "image/jpeg", "id": "photo.jpg"}]), False),
            "own_sync": (
                {"jsonrpc": "2.0", "method": "receive", "params": {"envelope": {
                    "sourceUuid": OTHER, "timestamp": 5,
                    "syncMessage": {"sentMessage": {"attachments": [{"contentType": "audio/ogg", "id": "mine.ogg"}]}}}}},
                False,
            ),
        }
        pending, seen = [], set()
        for name, (message, expected) in cases.items():
            ids = voicepoll.attachment_ids(message)
            for attachment_id in ids:
                self.attachment(attachment_id)
            with self.subTest(name):
                voicepoll.handle_notification(message, seen, authorizations, pending, self.receipts)
                for attachment_id in ids:
                    self.assertEqual((self.attachments / attachment_id).exists(), expected)
        self.assertEqual([item["chat"] for item in pending], [GROUP, PERSON])

        # A repeated notification is not queued twice.
        voicepoll.handle_notification(cases["direct"][0], seen, authorizations, pending, self.receipts)
        self.assertEqual(len(pending), 2)

    def test_viewed_receipt_for_tracked_message_queues_a_listened_notice(self):
        self.receipts.track_sent("1700000000001", PERSON)
        receipt = {"jsonrpc": "2.0", "method": "receive", "params": {"envelope": {
            "sourceUuid": PERSON, "timestamp": 9,
            "receiptMessage": {"isViewed": True, "timestamps": [1700000000001]}}}}
        with mock.patch.object(voicepoll, "log_event") as event:
            voicepoll.handle_notification(receipt, set(), {}, [], self.receipts)
        self.assertEqual(self.receipts.pending_count(), 1)
        event.assert_called_once_with(type="listen_receipt", listener="Someone", remote_id="1700000000001")


class DrainTests(StreamTestCase):
    def item(self, timestamp):
        attachment_id = f"voice-{timestamp}.m4a"
        self.attachment(attachment_id)
        return {"chat": GROUP, "sender": PERSON, "sender_name": "Grandma", "timestamp": timestamp,
                "attachment_id": attachment_id, "media_type": "audio"}

    def test_transient_failure_retries_without_blocking_later_messages(self):
        first, second = self.item(1), self.item(2)
        pending, seen = [first, second], set()
        outcomes = [OSError("disk busy"), (str(self.root / "q2.wav"), 2), (str(self.root / "q1.wav"), 1)]
        with mock.patch.object(voicepoll, "queue_message", side_effect=outcomes) as queue:
            voicepoll.drain(pending, seen)
            self.assertEqual(pending, [first])
            self.assertTrue((self.attachments / first["attachment_id"]).exists())
            self.assertFalse((self.attachments / second["attachment_id"]).exists())
            voicepoll.drain(pending, seen)
        self.assertEqual(pending, [])
        self.assertEqual([call.args[0]["timestamp"] for call in queue.call_args_list], [1, 2, 1])
        self.assertEqual(seen, {voicepoll.media_key(first), voicepoll.media_key(second)})

    def test_permanent_rejection_and_repeated_failure_are_skipped(self):
        rejected, flaky = self.item(1), self.item(2)
        pending, seen = [rejected, flaky], set()
        failures = [MediaRejected("invalid media")] + [OSError("x")] * voicepoll.MAX_ATTEMPTS
        with mock.patch.object(voicepoll, "queue_message", side_effect=failures):
            for _ in range(voicepoll.MAX_ATTEMPTS):
                voicepoll.drain(pending, seen)
        self.assertEqual(pending, [])
        self.assertEqual(list(self.attachments.iterdir()), [])

    def test_missing_attachment_is_skipped(self):
        item = self.item(1)
        (self.attachments / item["attachment_id"]).unlink()
        self.assertEqual(voicepoll.process_message(item, set()), "skipped")

    def test_service_output_omits_private_fields(self):
        item = self.item(1700000000123)
        item["sender_name"] = "PRIVATE-SENDER-NAME"
        output = io.StringIO()
        with (
            mock.patch.object(voicepoll, "queue_message", return_value=("/private/queue/q.wav", 2)),
            mock.patch.object(voicepoll, "log_event") as event,
            redirect_stdout(output),
        ):
            self.assertEqual(voicepoll.process_message(item, set()), "queued")
        rendered = output.getvalue()
        for private in ("1700000000123", "PRIVATE-SENDER-NAME", PERSON, GROUP, "/private/queue"):
            self.assertNotIn(private, rendered)
        event.assert_called_once_with(
            type="received", chat=GROUP, sender="PRIVATE-SENDER-NAME", sender_jid=PERSON,
            msgid="1700000000123", file="q.wav", dur=2,
        )


class AttachmentHygieneTests(StreamTestCase):
    def test_attachment_paths_cannot_escape_the_directory(self):
        for bad in ("../etc/passwd", ".hidden", "a/b", "", None, "x" * 300):
            with self.subTest(bad=bad):
                self.assertIsNone(voicepoll.attachment_path(bad))
        self.assertEqual(voicepoll.attachment_path("abc.m4a"), str(self.attachments / "abc.m4a"))

    def test_sweep_removes_only_old_files_not_pending(self):
        old, kept = self.attachment("old.jpg"), self.attachment("pending.m4a")
        self.attachment("new.jpg")
        past = time.time() - voicepoll.ATTACHMENT_MAX_AGE_S - 10
        for path in (old, kept):
            os.utime(path, (past, past))
        voicepoll.sweep_attachments(keep={"pending.m4a"})
        self.assertEqual(sorted(p.name for p in self.attachments.iterdir()), ["new.jpg", "pending.m4a"])


class ReceiverLoopTests(StreamTestCase):
    def test_reconnects_after_lost_connection_and_processes_messages(self):
        connections = []

        def subscribe(idle_s):
            connections.append(idle_s)
            if len(connections) == 1:
                raise SignalError("daemon_unavailable")
            self.attachment("voice-2000000.m4a")
            yield notification(timestamp=2_000_000)
            yield None
            raise KeyboardInterrupt

        with (
            mock.patch.object(voicepoll, "load_contact_authorizations", return_value={PERSON: 0}),
            mock.patch.object(voicepoll, "queue_message", return_value=(str(self.root / "q.wav"), 1)) as queue,
            mock.patch.object(voicepoll, "ReceiptStore", return_value=self.receipts),
            mock.patch.object(voicepoll.time, "sleep"),
            redirect_stdout(io.StringIO()),
            self.assertRaises(KeyboardInterrupt),
        ):
            voicepoll.main(subscribe=subscribe)
        self.assertEqual(len(connections), 2)
        queue.assert_called_once()


class ContactAuthorizationTests(unittest.TestCase):
    def test_store_is_reloaded_and_only_contacts_authorize(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.json"
            store = ContactStore(path)
            store.upsert_listener("bbbbbbbb-2222-4222-8222-222222222222", "Mom")

            self.assertEqual(load_contact_authorizations(path), {})
            store.add_contact(GROUP, "Family", receive_after=100)
            store.assign_card(GROUP, "04:A1:00:FF")
            self.assertEqual(load_contact_authorizations(path), {GROUP: 100})

            store.add_contact(PERSON, "Grandma", receive_after=200.5)
            self.assertEqual(
                load_contact_authorizations(path),
                {GROUP: 100, PERSON: 200.5},
            )

    def test_missing_empty_and_corrupt_store_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.json"
            self.assertEqual(load_contact_authorizations(path), {})
            path.write_text("", encoding="utf-8")
            self.assertEqual(load_contact_authorizations(path), {})
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(load_contact_authorizations(path), {})

    def test_receive_after_uses_signal_millisecond_timestamps(self):
        authorizations = {GROUP: 1_000.5}

        def message(timestamp_ms, chat=GROUP):
            return {"chat": chat, "timestamp": timestamp_ms}

        self.assertFalse(message_is_authorized(message(1_000_499), authorizations))
        self.assertTrue(message_is_authorized(message(1_000_500), authorizations))
        self.assertFalse(message_is_authorized(message(2_000_000, PERSON), authorizations))


class MediaQueueTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.queue = self.root / "queue"
        self.audio = self.root / "voice.wav"
        self.video = self.root / "video.mp4"
        self.silent_video = self.root / "silent.mp4"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-ar", "48000", "-ac", "1", str(self.audio),
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=32x32:d=2",
                "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
                "-shortest", "-c:v", "mpeg4", "-c:a", "aac", str(self.video),
            ],
            check=True,
        )
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-y", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=blue:s=32x32:d=2",
                "-c:v", "mpeg4", str(self.silent_video),
            ],
            check=True,
        )
        self.patches = (
            mock.patch.object(voicepoll, "QUEUE_DIR", str(self.queue)),
            mock.patch.object(voicepoll, "EQ_FILTER", ""),
            mock.patch.object(voicepoll, "VIDEO_MAX_BYTES", 10 * 1024 * 1024),
            mock.patch.object(voicepoll, "VIDEO_MAX_DURATION_S", 10),
        )
        for patch in self.patches:
            patch.start()

    def tearDown(self):
        for patch in reversed(self.patches):
            patch.stop()
        self.temporary.cleanup()

    def message(self, media_type, message_id):
        return {
            "chat": GROUP,
            "timestamp": abs(hash(message_id)) % 10**12,
            "sender": PERSON,
            "media_type": media_type,
        }

    def test_ordinary_video_queues_first_audio_track_with_routing_sidecar(self):
        message = self.message("video", "synthetic-video")
        queued, duration = voicepoll.queue_message(message, str(self.video))
        queued = Path(queued)
        self.assertTrue(queued.is_file())
        self.assertAlmostEqual(duration, 2, delta=0.1)
        self.assertEqual(
            json.loads(Path(f"{queued}.json").read_text(encoding="utf-8")),
            {
                "version": 1,
                "chat": GROUP,
                "msgid": str(message["timestamp"]),
                "sender_jid": PERSON,
                "media_type": "video",
            },
        )
        self.assertEqual(list(self.queue.glob("*.part")), [])

    def test_existing_voice_note_path_still_queues_audio(self):
        queued, duration = voicepoll.queue_message(
            self.message("audio", "synthetic-audio"), str(self.audio)
        )
        self.assertTrue(Path(queued).is_file())
        self.assertAlmostEqual(duration, 2, delta=0.1)

    def test_video_transcode_always_has_a_hard_duration_cap(self):
        def create_output(command, **_kwargs):
            Path(command[-1]).write_bytes(b"synthetic wav")
            return SimpleNamespace(returncode=0)

        with (
            mock.patch.object(voicepoll, "audio_duration", return_value=2),
            mock.patch.object(voicepoll, "wav_duration", return_value=2),
            mock.patch.object(voicepoll.subprocess, "run", side_effect=create_output) as run,
        ):
            voicepoll.queue_message(
                self.message("video", "bounded-video"), str(self.video)
            )

        command = run.call_args.args[0]
        self.assertEqual(
            command[command.index("-t") + 1],
            str(voicepoll.VIDEO_MAX_DURATION_S),
        )

    def test_probe_and_transcode_timeouts_remain_retryable(self):
        message = self.message("video", "retryable-timeout")
        with mock.patch.object(
            voicepoll.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired("ffprobe", 30),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                voicepoll.queue_message(message, str(self.video))

        with (
            mock.patch.object(voicepoll, "audio_duration", return_value=2),
            mock.patch.object(
                voicepoll.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired("ffmpeg", 120),
            ),
        ):
            with self.assertRaises(subprocess.TimeoutExpired):
                voicepoll.queue_message(message, str(self.video))

    def test_video_without_audio_is_rejected_without_queue_artifacts(self):
        with self.assertRaisesRegex(MediaRejected, "no audio track"):
            voicepoll.queue_message(
                self.message("video", "synthetic-silent"), str(self.silent_video)
            )
        self.assertFalse(self.queue.exists())

    def test_invalid_and_configured_limits_are_rejected(self):
        invalid = self.root / "invalid.mp4"
        invalid.write_text("synthetic invalid media", encoding="utf-8")
        cases = (
            (invalid, {}, "invalid media"),
            (self.video, {"VIDEO_MAX_BYTES": 1}, "size limit"),
            (self.video, {"VIDEO_MAX_DURATION_S": 1}, "duration limit"),
        )
        for source, changes, expected in cases:
            with self.subTest(expected=expected):
                patches = [mock.patch.object(voicepoll, name, value) for name, value in changes.items()]
                for patch in patches:
                    patch.start()
                try:
                    with self.assertRaisesRegex(MediaRejected, expected):
                        voicepoll.queue_message(
                            self.message("video", f"synthetic-{expected}"), str(source)
                        )
                finally:
                    for patch in reversed(patches):
                        patch.stop()
        self.assertFalse(self.queue.exists())


if __name__ == "__main__":
    unittest.main()
