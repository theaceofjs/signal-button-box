"""Signal messaging through a local signal-cli daemon (JSON-RPC over a UNIX socket).

Recipients are routed exactly as stored: a person is their Signal account ID
(ACI UUID) and a group is ``group:<base64 group id>``. Anything else is
rejected before any request is sent, so routing fails closed.

Errors carry only a fixed reason code. Recipients, phone numbers, message
timestamps, and daemon output are never put in exception text.
"""

from __future__ import annotations

import base64
import json
import os
import re
import socket
import subprocess
import sys
import uuid

SOCKET_PATH = os.environ.get("MSGBOX_SIGNAL_SOCKET", "/run/messagebox-signal/socket")
SIGNAL_CLI = "/usr/local/bin/signal-cli"
CONFIG_DIR = os.environ.get("MSGBOX_SIGNAL_CONFIG", "/var/lib/messagebox/signal-cli")
CALL_TIMEOUT_S = float(os.environ.get("MSGBOX_SIGNAL_TIMEOUT_S", "60"))
# Uploading a voice note on weak Wi-Fi can take far longer than a normal request.
SEND_TIMEOUT_S = max(CALL_TIMEOUT_S, 300.0)
MAX_REPLY_BYTES = 1024 * 1024
PLAYABLE_PREFIXES = ("audio/", "video/")

_PERSON = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_GROUP = re.compile(r"^group:[A-Za-z0-9+/]{43}=$")


class SignalError(Exception):
    """A Signal request failed; ``reason`` is a fixed, log-safe code.

    ``maybe_sent`` is True when the request reached the daemon but no answer
    came back, so Signal may already have delivered it.
    """

    def __init__(self, reason: str, *, maybe_sent: bool = False):
        super().__init__(reason)
        self.reason = reason
        self.maybe_sent = maybe_sent


def recipient_kind(value: object) -> str | None:
    """Return ``"person"`` or ``"group"`` for an exact stored recipient, else None."""
    if not isinstance(value, str):
        return None
    if _PERSON.fullmatch(value):
        return "person"
    if _GROUP.fullmatch(value):
        return "group"
    return None


def valid_recipient(value: object) -> bool:
    return recipient_kind(value) is not None


def target_params(recipient: str) -> dict:
    if not isinstance(recipient, str):
        raise SignalError("invalid_recipient")
    if _GROUP.fullmatch(recipient):
        return {"groupId": recipient[len("group:"):]}
    if _PERSON.fullmatch(recipient):
        return {"recipient": [recipient]}
    raise SignalError("invalid_recipient")


def call(method: str, params: dict | None = None, *, socket_path: str = SOCKET_PATH,
         timeout: float = CALL_TIMEOUT_S):
    """Send one request on its own connection and return its ``result``."""
    request_id = uuid.uuid4().hex
    request = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params:
        request["params"] = params
    written = False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(socket_path)
            written = True
            sock.sendall(json.dumps(request).encode() + b"\n")
            buffered = b""
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    raise SignalError("daemon_closed", maybe_sent=True)
                buffered += chunk
                if len(buffered) > MAX_REPLY_BYTES:
                    raise SignalError("reply_too_large", maybe_sent=True)
                while b"\n" in buffered:
                    line, buffered = buffered.split(b"\n", 1)
                    try:
                        reply = _parse_reply(line)
                    except SignalError:
                        raise SignalError("invalid_reply", maybe_sent=True) from None
                    if reply is not None and reply.get("id") == request_id:
                        if "error" in reply:
                            raise _rpc_error(reply.get("error"))
                        return reply.get("result")
    except socket.timeout:
        raise SignalError("timeout", maybe_sent=written) from None
    except (FileNotFoundError, ConnectionRefusedError):
        raise SignalError("daemon_unavailable") from None
    except OSError:
        raise SignalError("socket_error", maybe_sent=written) from None


# Read-only requests the setup flow needs before the daemon is running.
_CLI_COMMANDS = {
    "listContacts": lambda params: ["listContacts"],
    "listGroups": lambda params: ["listGroups"],
    "getUserStatus": lambda params: ["getUserStatus", *params["recipient"]],
}


def cli_call(method: str, params: dict | None = None, *, config_dir: str = CONFIG_DIR,
             run=subprocess.run, timeout: float = 90):
    """Run one read-only request through the signal-cli command line (JSON output)."""
    if method not in _CLI_COMMANDS:
        raise SignalError("unsupported_cli_method")
    command = [SIGNAL_CLI, "--config", config_dir, "-o", "json", *_CLI_COMMANDS[method](params or {})]
    try:
        result = run(command, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise SignalError("timeout") from None
    except OSError:
        raise SignalError("cli_unavailable") from None
    if result.returncode != 0:
        raise SignalError("cli_failed")
    try:
        return json.loads(result.stdout or "null")
    except ValueError:
        raise SignalError("invalid_reply") from None


def local_rpc(method: str, params: dict | None = None):
    """Ask the daemon; when it is not running (during setup), use the CLI instead."""
    try:
        return call(method, params)
    except SignalError as exc:
        if exc.reason != "daemon_unavailable":
            raise
    return cli_call(method, params)


def subscribe(*, socket_path: str = SOCKET_PATH, idle_s: float = 1.0):
    """Yield receive notifications from one subscription; ``None`` on idle ticks.

    The daemon runs with ``--receive-mode manual``, so Signal keeps messages
    queued on its server until this subscription exists. Raises SignalError
    when the connection ends; the caller reconnects.
    """
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.connect(socket_path)
    except (FileNotFoundError, ConnectionRefusedError):
        sock.close()
        raise SignalError("daemon_unavailable") from None
    except OSError:
        sock.close()
        raise SignalError("socket_error") from None
    with sock:
        request_id = uuid.uuid4().hex
        sock.sendall(json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "subscribeReceive"}).encode() + b"\n")
        sock.settimeout(idle_s)
        buffered = b""
        while True:
            try:
                chunk = sock.recv(65536)
            except socket.timeout:
                yield None
                continue
            except OSError:
                raise SignalError("socket_error") from None
            if not chunk:
                raise SignalError("daemon_closed")
            buffered += chunk
            if len(buffered) > MAX_REPLY_BYTES and b"\n" not in buffered:
                raise SignalError("reply_too_large")
            while b"\n" in buffered:
                line, buffered = buffered.split(b"\n", 1)
                message = _parse_reply(line)
                if message is None:
                    continue
                if message.get("id") == request_id:
                    if "error" in message:
                        raise SignalError("subscribe_failed")
                    continue
                if message.get("method") == "receive":
                    yield message


def _parse_reply(line: bytes):
    try:
        reply = json.loads(line)
    except ValueError:
        raise SignalError("invalid_reply") from None
    # Unsolicited notifications have no id and are not ours to consume.
    return reply if isinstance(reply, dict) else None


def _rpc_error(error) -> SignalError:
    """Map a daemon error reply to a log-safe reason.

    signal-cli answers a send that reached no recipient (for example, an
    unregistered account) with an error carrying the per-recipient results in
    ``data.response``, not with a normal result.
    """
    error = error if isinstance(error, dict) else {}
    response = (error.get("data") or {}).get("response") if isinstance(error.get("data"), dict) else None
    results = response.get("results") if isinstance(response, dict) else None
    if isinstance(results, list) and results and not any(
        isinstance(item, dict) and item.get("type") == "SUCCESS" for item in results
    ):
        return SignalError("not_delivered")
    code = error.get("code")
    return SignalError(f"rpc_error_{code}" if isinstance(code, int) and not isinstance(code, bool) else "rpc_error")


def _sent_timestamp(result) -> int:
    """Return the message timestamp only if at least one recipient accepted it.

    The daemon answered without an error, so an unrecognized result may still
    mean the message went out.
    """
    if not isinstance(result, dict):
        raise SignalError("invalid_reply", maybe_sent=True)
    timestamp = result.get("timestamp")
    results = result.get("results")
    if not isinstance(timestamp, int) or isinstance(timestamp, bool) or not isinstance(results, list):
        raise SignalError("invalid_reply", maybe_sent=True)
    if not any(isinstance(item, dict) and item.get("type") == "SUCCESS" for item in results):
        raise SignalError("not_delivered")
    return timestamp


def send_voice(path: str, recipient: str, *, rpc=call) -> int:
    """Send one AAC voice note; return its Signal timestamp (the message identity).

    The audio goes as a data URI so its type is ``audio/aac``, the type phones
    give their own voice notes; Signal on iPhone shows other audio as a file.
    """
    params = target_params(recipient)
    try:
        with open(path, "rb") as handle:
            audio = base64.b64encode(handle.read()).decode("ascii")
    except OSError:
        raise SignalError("attachment_unreadable") from None
    params.update({
        "attachments": [f"data:audio/aac;filename=voice.m4a;base64,{audio}"],
        "voiceNote": True,
    })
    if rpc is call:
        return _sent_timestamp(call("send", params, timeout=SEND_TIMEOUT_S))
    return _sent_timestamp(rpc("send", params))


def send_reaction(chat: str, target_author: str, target_timestamp: int, emoji: str, *, rpc=call) -> None:
    if recipient_kind(target_author) != "person" or not isinstance(target_timestamp, int):
        raise SignalError("invalid_target")
    params = target_params(chat)
    params.update({"emoji": emoji, "targetAuthor": target_author, "targetTimestamp": target_timestamp})
    _sent_timestamp(rpc("sendReaction", params))


def send_typing(recipient: str, *, stop: bool = False, rpc=call) -> None:
    params = target_params(recipient)
    if stop:
        params["stop"] = True
    rpc("sendTyping", params)


def _envelope(notification):
    if not isinstance(notification, dict) or notification.get("method") != "receive":
        return None
    params = notification.get("params") or {}
    # Manual receive mode wraps the envelope in a subscription result.
    result = params.get("result") if "subscription" in params else params
    envelope = (result or {}).get("envelope") if isinstance(result, dict) else None
    return envelope if isinstance(envelope, dict) else None


def incoming_media(notification) -> list[dict]:
    """Return playable attachments from someone else's message, oldest first.

    Sync copies of the account's own messages arrive as ``syncMessage`` and are
    ignored. Each entry keeps the exact chat (person or group) and sender so a
    reply can be routed back without guessing.
    """
    envelope = _envelope(notification)
    if not envelope:
        return []
    data = envelope.get("dataMessage")
    sender = envelope.get("sourceUuid")
    timestamp = envelope.get("timestamp")
    if not isinstance(data, dict) or recipient_kind(sender) != "person":
        return []
    if not isinstance(timestamp, int) or isinstance(timestamp, bool):
        return []
    group = data.get("groupInfo")
    if group is not None:
        group_id = group.get("groupId") if isinstance(group, dict) else None
        chat = f"group:{group_id}"
        if not _GROUP.fullmatch(chat):
            return []
    else:
        chat = sender
    media = []
    for attachment in data.get("attachments") or []:
        if not isinstance(attachment, dict):
            continue
        content_type = str(attachment.get("contentType") or "").lower()
        attachment_id = attachment.get("id")
        if not content_type.startswith(PLAYABLE_PREFIXES) or not isinstance(attachment_id, str):
            continue
        media.append(
            {
                "chat": chat,
                "sender": sender,
                "sender_name": envelope.get("sourceName") or "",
                "timestamp": timestamp,
                "attachment_id": attachment_id,
                "media_type": content_type.split("/", 1)[0],
                "content_type": content_type,
                "size": attachment.get("size"),
                "voice_note": attachment.get("isVoiceNote") is True,
            }
        )
    return media


def viewed_receipt(notification) -> dict | None:
    """Return ``{"listener", "timestamps"}`` for a played (viewed) receipt."""
    envelope = _envelope(notification)
    receipt = (envelope or {}).get("receiptMessage")
    listener = (envelope or {}).get("sourceUuid")
    if not isinstance(receipt, dict) or receipt.get("isViewed") is not True:
        return None
    if recipient_kind(listener) != "person":
        return None
    timestamps = [t for t in receipt.get("timestamps") or [] if isinstance(t, int) and not isinstance(t, bool)]
    return {"listener": listener, "timestamps": timestamps} if timestamps else None


def _clean_name(value) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", "").split())[:80]


def _contact_name(contact: dict) -> str:
    profile = contact.get("profile") if isinstance(contact.get("profile"), dict) else {}
    for candidate in (
        contact.get("nickName"),
        contact.get("name"),
        " ".join(filter(None, (profile.get("givenName"), profile.get("familyName")))),
    ):
        name = _clean_name(candidate)
        if name:
            return name
    return ""


def list_chats(*, rpc=local_rpc) -> list[dict]:
    """Return people and groups the box can message, without phone numbers."""
    chats = {}
    contacts = rpc("listContacts", {})
    groups = rpc("listGroups", {})
    if not isinstance(contacts, list) or not isinstance(groups, list):
        raise SignalError("invalid_reply")
    for contact in contacts:
        if not isinstance(contact, dict):
            continue
        jid = contact.get("uuid")
        if recipient_kind(jid) != "person" or any(
            contact.get(flag) is True for flag in ("isBlocked", "isHidden", "unregistered")
        ):
            continue
        chats[jid] = {"jid": jid, "name": _contact_name(contact), "kind": "person"}
    for group in groups:
        if not isinstance(group, dict):
            continue
        jid = f"group:{group.get('id')}"
        if recipient_kind(jid) != "group" or group.get("isMember") is not True or any(
            group.get(flag) is True for flag in ("isBlocked", "isTerminated")
        ):
            continue
        chats[jid] = {"jid": jid, "name": _clean_name(group.get("name")), "kind": "group"}
    return sorted(chats.values(), key=lambda chat: (chat["name"].casefold(), chat["jid"]))


def resolve_phone(phone: str, *, rpc=local_rpc) -> str:
    """Return the Signal person ID registered to an E.164 phone number."""
    if not isinstance(phone, str) or not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone):
        raise SignalError("invalid_phone")
    result = rpc("getUserStatus", {"recipient": [phone]})
    for status in result if isinstance(result, list) else []:
        if isinstance(status, dict) and status.get("isRegistered") is True:
            uuid_value = status.get("uuid")
            if recipient_kind(uuid_value) == "person":
                return uuid_value
    raise SignalError("not_on_signal")


def linked_account(config_dir: str = CONFIG_DIR) -> dict | None:
    """Return ``{"uuid", "number"}`` for the one account signal-cli has linked.

    signal-cli has no single-account request for its own ID, so this reads its
    account index (``data/accounts.json``, storage version 2). Anything other
    than exactly one valid account is treated as not linked.
    """
    try:
        with open(os.path.join(config_dir, "data", "accounts.json"), encoding="utf-8") as handle:
            document = json.load(handle)
    except (OSError, ValueError):
        return None
    accounts = document.get("accounts") if isinstance(document, dict) else None
    if not isinstance(accounts, list) or len(accounts) != 1 or not isinstance(accounts[0], dict):
        return None
    account = accounts[0]
    if recipient_kind(account.get("uuid")) != "person":
        return None
    number = account.get("number")
    return {"uuid": account["uuid"], "number": number if isinstance(number, str) else None}


def daemon_ready(*, rpc=None, timeout: float = 3.0) -> bool:
    """True when the daemon answers for its linked account within ``timeout``."""
    try:
        if rpc is None:
            call("version", {}, timeout=timeout)
        else:
            rpc("version", {})
    except SignalError:
        return False
    return True


def daemon_command(account: dict, *, config_dir: str = CONFIG_DIR, socket_path: str = SOCKET_PATH) -> list[str]:
    """Build the signal-cli daemon command for the linked account.

    Manual receive mode leaves messages queued on Signal's server until the
    receiver subscribes. ``--no-receive-stdout`` keeps message contents out of
    the journal.
    """
    return [
        SIGNAL_CLI,
        "--config", config_dir,
        "-a", account["number"] or account["uuid"],
        "daemon",
        "--socket", socket_path,
        "--receive-mode", "manual",
        "--no-receive-stdout",
        "--ignore-stories",
        "--ignore-avatars",
        "--ignore-stickers",
    ]


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv != ["daemon"]:
        print("usage: python3 -m messagebox.signal_backend daemon", file=sys.stderr)
        return 2
    account = linked_account()
    if account is None:
        print("Signal is not linked; run the Button Box onboarding to link it.", file=sys.stderr)
        return 1
    command = daemon_command(account)
    os.execv(command[0], command)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
