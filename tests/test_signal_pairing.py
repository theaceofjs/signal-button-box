import base64
import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from messagebox.onboarding import signal_pairing as sp
from messagebox.onboarding.recipients import RecipientSetup

URI = "sgnl://linkdevice?uuid=AbCdEfGhIjKl&pub_key=BQ%2Babc123"
SVG = b'<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"></svg>'
ACCOUNT = {"uuid": "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee", "number": "+15551234567"}


def wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class FakeLink:
    """Stands in for `signal-cli link`: prints the URI, then waits for the phone."""

    def __init__(self, *, returncode=0, on_finish=None):
        self.returncode = returncode
        self.on_finish = on_finish
        self.scanned = threading.Event()
        self.pid = os.getpid()
        self.commands = []

    def __call__(self, command, **kwargs):
        self.commands.append(command)
        fake = self

        class Process:
            pid = os.getpid()

            def __init__(self):
                self.stdout = io.StringIO(f"{URI}\n")
                self._code = None

            def wait(self):
                fake.scanned.wait(3)
                if fake.on_finish:
                    fake.on_finish()
                self._code = fake.returncode
                return self._code

            def poll(self):
                return self._code

            def terminate(self):
                fake.returncode = 1
                fake.scanned.set()

        return Process()


class EngineCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.config = self.root / "signal-cli"
        self.linked = None
        self.runs = []
        self.recipients = RecipientSetup(
            state_path=self.root / "recipient-state.json",
            contacts_path=self.root / "contacts.json",
            events_path=self.root / "events.jsonl",
            voice_request_path=self.root / "voice-request.json",
            account_reset_paths=(),
            resolve_phone=lambda phone: ACCOUNT["uuid"],
        )

    def fake_run(self, command, **kwargs):
        self.runs.append(command)
        if command[0] == "qrencode":
            return SimpleNamespace(returncode=0, stdout=SVG)
        return SimpleNamespace(returncode=0, stdout=b"")

    def engine(self, popen=None, **kwargs):
        return sp.PairingEngine(
            pairing_root=self.root / "pairing",
            config_dir=self.config,
            popen=popen or FakeLink(),
            run=self.fake_run,
            recipient_setup=self.recipients,
            account=lambda: self.linked,
            chats=lambda: [{"jid": "11111111-2222-4333-8444-555555555555", "name": "Grandma", "kind": "person"}],
            **kwargs,
        )


class QrTests(unittest.TestCase):
    def test_qr_is_rendered_from_a_valid_link_uri_only(self):
        calls = []

        def run(command, **kwargs):
            calls.append(command)
            return SimpleNamespace(returncode=0, stdout=SVG)

        qr = sp.render_qr(URI, run=run)
        self.assertTrue(sp.valid_link_qr(qr))
        self.assertEqual(base64.b64decode(qr[len(sp.QR_PREFIX):]), SVG)
        self.assertEqual(calls[0][-1], URI)
        for bad in ("https://example.com", "sgnl://linkdevice?x", "sgnl://linkdevice?uuid=a b c d e f g", None):
            with self.subTest(bad=bad), self.assertRaises(sp.PairingError):
                sp.render_qr(bad, run=run)

    def test_hint_masks_the_number(self):
        self.assertEqual(sp.phone_hint(ACCOUNT), "Signal number ending in 4567")
        self.assertEqual(sp.phone_hint({"uuid": ACCOUNT["uuid"], "number": None}), "Linked account")


class LinkFlowTests(EngineCase):
    def test_link_shows_qr_then_syncs_and_becomes_ready(self):
        link = FakeLink(on_finish=lambda: setattr(self, "linked", ACCOUNT))
        engine = self.engine(popen=link)
        self.assertEqual(engine.start()["status"], "starting")
        self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "code_pending"))
        pending = engine.public_state()
        self.assertTrue(sp.valid_link_qr(pending["pairing_code"]))
        self.assertNotIn(URI, json.dumps(pending))
        self.assertNotIn(URI, (self.root / "pairing" / "state.json").read_text())

        link.scanned.set()
        self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "ready"))
        ready = engine.public_state()
        self.assertEqual(ready["phone_hint"], "Signal number ending in 4567")
        self.assertEqual(ready["eligible_count"], 1)
        self.assertIsNone(ready["pairing_code"])
        self.assertEqual(link.commands[0][-3:], ["link", "-n", sp.DEVICE_NAME])
        self.assertTrue(any("sendSyncRequest" in command for command in self.runs))
        receive = next(command for command in self.runs if "receive" in command)
        self.assertIn("--ignore-attachments", receive)

    def test_failed_or_cancelled_link_never_becomes_ready(self):
        link = FakeLink(returncode=1)
        engine = self.engine(popen=link)
        engine.start()
        self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "code_pending"))
        link.scanned.set()
        self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "expired"))
        self.assertEqual(engine.public_state()["safe_error"], "PAIRING_INTERRUPTED")

        link = FakeLink()
        engine = self.engine(popen=link, recover=False)
        engine.start()
        self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "code_pending"))
        with mock.patch.object(sp.os, "killpg", side_effect=lambda pid, sig: link.scanned.set()):
            engine.cancel()
        self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "idle"))

    def test_qr_failure_stops_the_waiting_link_process(self):
        link = FakeLink()

        def broken_qr(command, **kwargs):
            if command[0] == "qrencode":
                return SimpleNamespace(returncode=1, stdout=b"")
            return SimpleNamespace(returncode=0, stdout=b"")

        engine = self.engine(popen=link)
        engine.run = broken_qr
        killed = []
        with mock.patch.object(sp.os, "killpg", side_effect=lambda pid, sig: killed.append(sig) or link.scanned.set()):
            engine.start()
            self.assertTrue(wait_for(lambda: engine.public_state()["status"] == "failed"))
        self.assertEqual(engine.public_state()["safe_error"], "PAIRING_UNAVAILABLE")
        self.assertTrue(killed)

    def test_existing_account_blocks_a_second_link(self):
        engine = self.engine()
        self.linked = ACCOUNT
        self.assertEqual(engine.start()["safe_error"], "STORE_CONFLICT")


class RecoveryTests(EngineCase):
    def test_startup_reconciles_state_with_the_account_store(self):
        self.linked = ACCOUNT
        self.assertEqual(self.engine().public_state()["status"], "ready")
        self.linked = None
        self.assertEqual(self.engine().public_state()["status"], "idle")

        engine = self.engine(recover=False)
        engine._set_state("starting")
        self.assertEqual(self.engine().public_state()["safe_error"], "PAIRING_INTERRUPTED")

    def test_relink_erases_the_account_and_routes(self):
        self.linked = ACCOUNT
        engine = self.engine()
        (self.config / "data").mkdir(parents=True)
        (self.config / "data" / "accounts.json").write_text("{}")
        self.recipients.contacts.add_contact(ACCOUNT["uuid"].replace("a", "c"), "Grandma")
        self.linked = None
        self.assertEqual(engine.relink()["status"], "idle")
        self.assertEqual(list(self.config.iterdir()), [])
        self.assertEqual(self.recipients.contacts.load()["contacts"], {})

    def test_recipient_calls_require_a_linked_account(self):
        engine = self.engine()
        with self.assertRaisesRegex(sp.PairingError, "signal_not_ready"):
            engine.recipient_list()


class DiscoveryOrderTests(EngineCase):
    def test_groups_are_offered_before_people(self):
        self.linked = ACCOUNT
        chats = [
            {"jid": f"{index:08x}-2222-4333-8444-555555555555", "name": f"Person {index:02d}", "kind": "person"}
            for index in range(12)
        ] + [{"jid": "group:" + "G" * 43 + "=", "name": "Zebra family", "kind": "group"}]
        engine = self.engine()
        engine.service._chats = lambda: chats
        listed = engine.recipient_list(refresh=True)["recipients"]
        self.assertIn("Zebra family", [item["label"] for item in listed])


class SocketTests(EngineCase):
    def test_client_receives_a_qr_sized_state_over_the_socket(self):
        big_qr = sp.QR_PREFIX + "A" * 60000
        engine = SimpleNamespace(public_state=lambda: {"status": "code_pending", "pairing_code": big_qr})
        path = str(self.root / "worker.sock")
        server = sp._PairingServer(path, engine)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(server.shutdown)
        state = sp.SignalPairingClient(path).status()
        self.assertEqual(state["pairing_code"], big_qr)
        with socket.socket(socket.AF_UNIX) as raw:
            raw.connect(path)
            raw.sendall(b'{"action":"start","phone":"+15551234567"}\n')
            reply = json.loads(raw.makefile().readline())
        self.assertFalse(reply["ok"])


if __name__ == "__main__":
    unittest.main()
