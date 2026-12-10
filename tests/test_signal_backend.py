import json
import os
import socket
import tempfile
import threading
import unittest

from messagebox import signal_backend as sb
from messagebox.signal_backend import SignalError

ALICE = "11111111-2222-4333-8444-555555555555"
BOB = "66666666-7777-4888-9999-000000000000"
GROUP_ID = "R" * 43 + "="
GROUP = f"group:{GROUP_ID}"


def receive(envelope, *, subscribed=True):
    if subscribed:
        params = {"subscription": 0, "result": {"account": "+15550000000", "envelope": envelope}}
    else:
        params = {"envelope": envelope}
    return {"jsonrpc": "2.0", "method": "receive", "params": params}


def voice_envelope(**data):
    message = {
        "timestamp": 1700000000123,
        "attachments": [
            {"contentType": "audio/aac", "id": "abc123.m4a", "size": 9000, "isVoiceNote": True}
        ],
    }
    message.update(data)
    return {
        "source": "+15551112222",
        "sourceNumber": "+15551112222",
        "sourceUuid": ALICE,
        "sourceName": "Grandma",
        "timestamp": 1700000000123,
        "dataMessage": message,
    }


def success(timestamp=1700000000999, *types):
    return {
        "timestamp": timestamp,
        "results": [{"recipientAddress": {"uuid": BOB}, "type": t} for t in (types or ("SUCCESS",))],
    }


class FakeDaemon:
    """A one-connection-per-request UNIX socket server, like signal-cli."""

    def __init__(self, test, respond):
        self.directory = tempfile.TemporaryDirectory()
        test.addCleanup(self.directory.cleanup)
        self.path = os.path.join(self.directory.name, "socket")
        self.requests = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        test.addCleanup(self.server.close)
        self.respond = respond
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection:
                request = json.loads(connection.makefile("r").readline())
                self.requests.append(request)
                for line in self.respond(request):
                    connection.sendall(line if isinstance(line, bytes) else json.dumps(line).encode() + b"\n")


class CallTests(unittest.TestCase):
    def test_skips_notifications_and_returns_matching_result(self):
        def respond(request):
            yield receive(voice_envelope(), subscribed=False)
            yield {"jsonrpc": "2.0", "id": "someone-else", "result": 1}
            yield {"jsonrpc": "2.0", "id": request["id"], "result": success()}

        daemon = FakeDaemon(self, respond)
        result = sb.call("send", {"recipient": [BOB]}, socket_path=daemon.path, timeout=2)
        self.assertEqual(result["timestamp"], 1700000000999)
        self.assertEqual(daemon.requests[0]["method"], "send")
        self.assertEqual(daemon.requests[0]["params"], {"recipient": [BOB]})

    def test_rpc_error_reason_hides_daemon_message(self):
        def respond(request):
            yield {"jsonrpc": "2.0", "id": request["id"],
                   "error": {"code": -1, "message": "Unregistered user +15551112222"}}

        daemon = FakeDaemon(self, respond)
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path=daemon.path, timeout=2)
        self.assertEqual(caught.exception.reason, "rpc_error_-1")
        self.assertNotIn("1555", str(caught.exception))

    def test_missing_daemon_and_closed_connection_fail(self):
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path="/nonexistent/socket", timeout=1)
        self.assertEqual(caught.exception.reason, "daemon_unavailable")

        daemon = FakeDaemon(self, lambda request: [b'{"jsonrpc":"2.0"'])
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path=daemon.path, timeout=2)
        self.assertEqual(caught.exception.reason, "daemon_closed")


class AmbiguityTests(unittest.TestCase):
    def test_only_failures_after_the_request_was_written_may_have_been_sent(self):
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path="/nonexistent/socket", timeout=1)
        self.assertFalse(caught.exception.maybe_sent)

        silent = FakeDaemon(self, lambda request: [])
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path=silent.path, timeout=2)
        self.assertEqual(caught.exception.reason, "daemon_closed")
        self.assertTrue(caught.exception.maybe_sent)

        def hang(request):
            threading.Event().wait(0.5)
            return []

        slow = FakeDaemon(self, hang)
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path=slow.path, timeout=0.1)
        self.assertEqual(caught.exception.reason, "timeout")
        self.assertTrue(caught.exception.maybe_sent)

    def test_daemon_error_reply_was_not_sent(self):
        daemon = FakeDaemon(self, lambda request: [{"jsonrpc": "2.0", "id": request["id"], "error": {"code": -3}}])
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {}, socket_path=daemon.path, timeout=2)
        self.assertFalse(caught.exception.maybe_sent)


def voice_file(test):
    """A stand-in encoded recording; send_voice only reads its bytes."""
    handle = tempfile.NamedTemporaryFile(suffix=".m4a", delete=False)
    handle.write(b"aac-bytes")
    handle.close()
    test.addCleanup(os.unlink, handle.name)
    return handle.name


VOICE_URI = "data:audio/aac;filename=voice.m4a;base64,YWFjLWJ5dGVz"


class SendTests(unittest.TestCase):
    def setUp(self):
        self.voice = voice_file(self)

    def rpc(self, result):
        calls = []

        def fake(method, params):
            calls.append((method, params))
            return result

        return fake, calls

    def test_voice_note_to_person_and_group(self):
        fake, calls = self.rpc(success(42))
        self.assertEqual(sb.send_voice(self.voice, BOB, rpc=fake), 42)
        self.assertEqual(sb.send_voice(self.voice, GROUP, rpc=fake), 42)
        self.assertEqual(
            calls,
            [
                ("send", {"recipient": [BOB], "attachments": [VOICE_URI], "voiceNote": True}),
                ("send", {"groupId": GROUP_ID, "attachments": [VOICE_URI], "voiceNote": True}),
            ],
        )

    def test_unreadable_recording_is_a_retryable_failure(self):
        fake, calls = self.rpc(success(42))
        with self.assertRaises(SignalError) as caught:
            sb.send_voice(self.voice + ".missing", BOB, rpc=fake)
        self.assertEqual(
            (caught.exception.reason, caught.exception.maybe_sent),
            ("attachment_unreadable", False),
        )
        self.assertEqual(calls, [])

    def test_invalid_recipient_never_reaches_daemon(self):
        fake, calls = self.rpc(success())
        for recipient in ("", "+15551112222", "15551234567@s.whatsapp.net", "group:short", None, "AAAAAAAA-BBBB-4CCC-8DDD-EEEEEEEEEEEE"):
            with self.subTest(recipient=recipient), self.assertRaises(SignalError):
                sb.send_voice(self.voice, recipient, rpc=fake)
        self.assertEqual(calls, [])

    def test_send_without_any_success_is_not_delivered(self):
        for result in (success(1, "UNREGISTERED_FAILURE"), success(1, "NETWORK_FAILURE", "IDENTITY_FAILURE"),
                       {"timestamp": 1}, None, {"timestamp": True, "results": []}):
            fake, _ = self.rpc(result)
            with self.subTest(result=result), self.assertRaises(SignalError):
                sb.send_voice(self.voice, BOB, rpc=fake)

    def test_partial_group_delivery_counts_as_sent(self):
        fake, _ = self.rpc(success(7, "NETWORK_FAILURE", "SUCCESS"))
        self.assertEqual(sb.send_voice(self.voice, GROUP, rpc=fake), 7)

    def test_reaction_and_typing(self):
        fake, calls = self.rpc(success())
        sb.send_reaction(GROUP, ALICE, 1700000000123, "🎧", rpc=fake)
        sb.send_typing(BOB, rpc=fake)
        sb.send_typing(BOB, stop=True, rpc=fake)
        self.assertEqual(
            calls,
            [
                ("sendReaction", {"groupId": GROUP_ID, "emoji": "🎧", "targetAuthor": ALICE,
                                  "targetTimestamp": 1700000000123}),
                ("sendTyping", {"recipient": [BOB]}),
                ("sendTyping", {"recipient": [BOB], "stop": True}),
            ],
        )


class IncomingTests(unittest.TestCase):
    def test_direct_voice_note_routes_to_sender(self):
        for subscribed in (True, False):
            with self.subTest(subscribed=subscribed):
                [item] = sb.incoming_media(receive(voice_envelope(), subscribed=subscribed))
                self.assertEqual(item["chat"], ALICE)
                self.assertEqual(item["sender"], ALICE)
                self.assertEqual(item["timestamp"], 1700000000123)
                self.assertEqual(item["attachment_id"], "abc123.m4a")
                self.assertEqual(item["media_type"], "audio")
                self.assertTrue(item["voice_note"])

    def test_group_message_routes_to_group_and_keeps_sender(self):
        envelope = voice_envelope(groupInfo={"groupId": GROUP_ID, "groupName": "Family", "type": "DELIVER"})
        [item] = sb.incoming_media(receive(envelope))
        self.assertEqual(item["chat"], GROUP)
        self.assertEqual(item["sender"], ALICE)

    def test_only_playable_attachments_are_returned(self):
        envelope = voice_envelope(attachments=[
            {"contentType": "image/jpeg", "id": "p.jpg"},
            {"contentType": "video/mp4", "id": "v.mp4", "isVoiceNote": False},
            {"contentType": "audio/ogg", "id": None},
        ])
        self.assertEqual([m["attachment_id"] for m in sb.incoming_media(receive(envelope))], ["v.mp4"])

    def test_own_sync_copies_and_malformed_routes_are_ignored(self):
        sync = {"sourceUuid": BOB, "timestamp": 1,
                "syncMessage": {"sentMessage": voice_envelope()["dataMessage"]}}
        no_uuid = voice_envelope()
        no_uuid["sourceUuid"] = None
        bad_group = voice_envelope(groupInfo={"groupId": "not-a-group"})
        for envelope in (sync, no_uuid, bad_group):
            with self.subTest(envelope=envelope):
                self.assertEqual(sb.incoming_media(receive(envelope)), [])
        self.assertEqual(sb.incoming_media({"jsonrpc": "2.0", "id": "x", "result": 0}), [])

    def test_viewed_receipt(self):
        envelope = {"sourceUuid": ALICE, "timestamp": 5,
                    "receiptMessage": {"when": 5, "isDelivery": False, "isRead": False,
                                       "isViewed": True, "timestamps": [42, 43]}}
        self.assertEqual(sb.viewed_receipt(receive(envelope)), {"listener": ALICE, "timestamps": [42, 43]})
        envelope["receiptMessage"]["isViewed"] = False
        self.assertIsNone(sb.viewed_receipt(receive(envelope)))


FIXTURES = os.path.join(os.path.dirname(__file__), "fixtures", "signal")


def recorded(name):
    """Load a redacted signal-cli 0.14.10 recording from the Pi spike (2026-11-18)."""
    with open(os.path.join(FIXTURES, f"{name}.json"), encoding="utf-8") as handle:
        return json.load(handle)


class RecordedDaemonTests(unittest.TestCase):
    """Real daemon output from a numberless account, so field-name drift shows up here."""

    SENDER = "00000000-0000-4000-8000-000000000001"

    def test_incoming_voice_notes_and_video_route_to_their_chat(self):
        [direct] = sb.incoming_media(recorded("receive-direct-voice-note"))
        self.assertEqual((direct["chat"], direct["sender"]), (self.SENDER, self.SENDER))
        self.assertEqual((direct["content_type"], direct["voice_note"]), ("audio/aac", True))

        [group] = sb.incoming_media(recorded("receive-group-voice-note"))
        self.assertEqual(sb.recipient_kind(group["chat"]), "group")
        self.assertEqual((group["sender"], group["voice_note"]), (self.SENDER, True))

        [video] = sb.incoming_media(recorded("receive-direct-video"))
        self.assertEqual((video["media_type"], video["voice_note"]), ("video", False))

    def test_own_messages_typing_and_other_receipts_are_not_media_or_listens(self):
        for name in ("receive-own-sync-voice-note", "receive-typing",
                     "receive-delivery-receipt", "receive-read-receipt"):
            with self.subTest(name=name):
                self.assertEqual(sb.incoming_media(recorded(name)), [])
                self.assertIsNone(sb.viewed_receipt(recorded(name)))

    def test_played_voice_note_receipt(self):
        self.assertEqual(
            sb.viewed_receipt(recorded("receive-viewed-receipt")),
            {"listener": self.SENDER, "timestamps": [1700054053918]},
        )

    def test_send_replies(self):
        def replay(name):
            def respond(request):
                reply = recorded(name)
                reply["id"] = request["id"]
                yield reply
            return FakeDaemon(self, respond)

        daemon = replay("reply-send-voice-note")
        self.assertEqual(
            sb.send_voice(voice_file(self), BOB, rpc=lambda m, p: sb.call(m, p, socket_path=daemon.path, timeout=2)),
            1700054053918,
        )

        daemon = replay("reply-send-unregistered")
        with self.assertRaises(SignalError) as caught:
            sb.call("send", {"recipient": [BOB]}, socket_path=daemon.path, timeout=2)
        self.assertEqual(caught.exception.reason, "not_delivered")
        self.assertFalse(caught.exception.maybe_sent)


class DiscoveryTests(unittest.TestCase):
    def test_lists_reachable_people_and_member_groups_without_numbers(self):
        replies = {
            "listContacts": [
                {"number": "+15551112222", "uuid": ALICE, "name": "", "nickName": "Grandma",
                 "isBlocked": False, "isHidden": False, "unregistered": False},
                {"number": "+15553334444", "uuid": BOB, "name": "",
                 "profile": {"givenName": "Bob", "familyName": "Jones"}},
                {"number": "+15556667777", "uuid": None, "name": "No uuid"},
                {"uuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "name": "Blocked", "isBlocked": True},
            ],
            "listGroups": [
                {"id": GROUP_ID, "name": "Family", "isMember": True, "isBlocked": False},
                {"id": "S" * 43 + "=", "name": "Left", "isMember": False},
                {"id": "bad", "name": "Bad", "isMember": True},
            ],
        }
        chats = sb.list_chats(rpc=lambda method, params: replies[method])
        self.assertEqual(
            chats,
            [
                {"jid": BOB, "name": "Bob Jones", "kind": "person"},
                {"jid": GROUP, "name": "Family", "kind": "group"},
                {"jid": ALICE, "name": "Grandma", "kind": "person"},
            ],
        )
        self.assertNotIn("1555", json.dumps(chats))

    def test_recipient_kind_and_daemon_ready(self):
        self.assertEqual(sb.recipient_kind(ALICE), "person")
        self.assertEqual(sb.recipient_kind(GROUP), "group")
        self.assertIsNone(sb.recipient_kind("+15551112222"))
        self.assertTrue(sb.daemon_ready(rpc=lambda method, params: {"version": "0.14.10"}))

        def down(method, params):
            raise SignalError("daemon_unavailable")

        self.assertFalse(sb.daemon_ready(rpc=down))


if __name__ == "__main__":
    unittest.main()
