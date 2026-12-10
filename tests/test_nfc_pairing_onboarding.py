import json
import os
import wave
import struct
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from messagebox.contacts import ContactStore
from messagebox.onboarding.nfc import NfcOnboardingEngine, NfcOnboardingError, TonePlayer
from messagebox.onboarding.recipients import RecipientSetup


TOKEN_A = "recipient-token-0001"
TOKEN_B = "recipient-token-0002"
PERSON = "d588bf66-b91e-4000-80a2-027060724a2a"
GROUP = "group:Vdj5aOBr7Cv7tPgmxlR3j8X9rfteEd+a989EdzrF1k8="
CARD_A = b"\x04\x01\x02\x03"
CARD_B = b"\x04\x05\x06\x07"



def resolve_phone(phone):
    """Deterministic stand-in for Signal's phone-number lookup."""
    import hashlib
    digest = hashlib.md5(phone.lstrip("+").encode()).hexdigest()
    return f"{digest[:8]}-{digest[8:12]}-4{digest[13:16]}-8{digest[17:20]}-{digest[20:32]}"

class Clock:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


class Reader:
    def read(self):
        return None


class TonePlayerTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is required")
    def test_read_cue_is_long_audible_and_does_not_reuse_old_asset(self):
        with tempfile.TemporaryDirectory() as directory:
            old = Path(directory) / "read-v2.wav"
            old.write_bytes(b"stale cue")
            calls = []
            def run(command, **kwargs):
                calls.append(command)
                if command[0] == "ffmpeg":
                    return subprocess.run(command, **kwargs)

            player = TonePlayer(directory, run=run)
            player("read")
            with wave.open(calls[-1][-1], "rb") as source:
                self.assertAlmostEqual(source.getnframes() / source.getframerate(), 0.40)
                raw = source.readframes(source.getnframes())
                self.assertGreaterEqual(max(struct.unpack(f"<{len(raw) // 2}h", raw)), 15000)
            self.assertEqual(old.read_bytes(), b"stale cue")

    def test_uses_complete_configured_speaker_device(self):
        calls = []
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ,
            {"MSGBOX_SPK_DEV": "plughw:CARD=speaker,DEV=2"},
        ):
            player = TonePlayer(
                directory, run=lambda *args, **kwargs: calls.append((args, kwargs))
            )
            player("success")

        self.assertEqual(
            calls[0][0][0][0:4],
            ["aplay", "-q", "-D", "plughw:CARD=speaker,DEV=2"],
        )


def completed_recipients(root, clock):
    contacts_path = root / "contacts.json"
    store = ContactStore(contacts_path, clock=clock)
    store.add_contact(PERSON, "Grandma", make_default=True)
    store.add_contact(GROUP, "Family")
    state_path = root / "recipient.json"
    state_path.write_text(
        json.dumps(
            {
                "version": 1,
                "status": "complete",
                "default_token": TOKEN_A,
                "started_at": clock(),
                "candidates": {
                    TOKEN_A: {
                        "jid": PERSON,
                        "label": "Grandma",
                        "kind": "person",
                        "available": True,
                    },
                    TOKEN_B: {
                        "jid": GROUP,
                        "label": "Family",
                        "kind": "group",
                        "available": True,
                    },
                },
                "proof": {
                    "received": True,
                    "played": True,
                    "replied": True,
                    "received_file": "voice.ogg",
                    "session_id": "session",
                    "message_id": "message",
                },
            }
        ),
        encoding="utf-8",
    )
    recipients = RecipientSetup(
        resolve_phone=resolve_phone,
        state_path=state_path,
        contacts_path=contacts_path,
        events_path=root / "events.jsonl",
        voice_request_path=root / "voice-request.json",
        clock=clock,
    )
    return store, recipients, contacts_path


class NfcPairingOnboardingTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.clock = Clock()
        self.contacts, self.recipients, self.contacts_path = completed_recipients(
            self.root, self.clock
        )
        self.tones = []
        self.engine = NfcOnboardingEngine(
            state_path=self.root / "nfc.json",
            contacts_path=self.contacts_path,
            recipients=self.recipients,
            reader_factory=Reader,
            tone_player=self.tones.append,
            clock=self.clock,
        )

    def tearDown(self):
        self.directory.cleanup()

    def test_tag_first_pairing_is_redacted_atomic_and_allows_multiple_tags(self):
        self.assertEqual(self.engine.start()["status"], "waiting")
        detected = self.engine.observe(CARD_A)
        self.assertEqual(detected["status"], "choose")
        self.assertEqual(self.tones, ["read"])
        self.assertNotIn("04:01:02:03", json.dumps(detected))
        self.assertNotIn("@s.whatsapp.net", json.dumps(detected))

        paired = self.engine.assign(TOKEN_A)
        self.assertEqual(paired["status"], "success")
        self.assertEqual(paired["recipient"], {"label": "Grandma", "kind": "person"})
        self.assertEqual(paired["mapped_count"], 1)
        self.assertEqual(self.tones, ["read", "success"])

        waiting = self.engine.next()
        self.assertTrue(waiting["remove_tag"])
        self.clock.value += 1
        self.engine.observe(None)
        self.engine.observe(CARD_B)
        second = self.engine.assign(TOKEN_A)
        self.assertEqual(second["mapped_count"], 2)
        self.assertEqual(self.contacts.public_view()["contacts"][PERSON]["card_count"], 2)

    def test_existing_mapping_requires_explicit_reassignment(self):
        self.contacts.assign_card(PERSON, "04:01:02:03")
        self.engine.start()
        mapped = self.engine.observe(CARD_A)
        self.assertEqual(mapped["status"], "already_paired")
        self.assertEqual(mapped["recipient"]["label"], "Grandma")
        with self.assertRaises(NfcOnboardingError):
            self.engine.assign(TOKEN_B)
        self.assertEqual(self.engine.allow_reassign()["status"], "choose")
        reassigned = self.engine.assign(TOKEN_B)
        self.assertEqual(reassigned["recipient"]["label"], "Family")
        self.assertEqual(self.contacts.resolve_card("04:01:02:03")["jid"], GROUP)

    def test_allow_recipient_preserves_scanned_tag_default_and_existing_mapping(self):
        self.contacts.assign_card(PERSON, "04:01:02:03")
        self.engine.start()
        self.engine.observe(CARD_B)
        before = json.loads(self.engine.state_path.read_text())
        default = self.contacts.load()["default_recipient"]
        added_recipient = self.recipients.add_phone("+15555550123")
        repeated = self.recipients.add_phone("+15555550123")
        self.assertEqual(repeated, added_recipient)
        self.assertEqual(json.loads(self.engine.state_path.read_text()), before)
        view = self.engine.public_state()
        self.assertEqual(view["status"], "choose")
        self.assertEqual(view["mapped_count"], 1)
        added = next(r for r in view["recipients"] if r["label"] == "+15555550123")
        self.engine.assign(added["token"])
        self.assertEqual(self.contacts.resolve_card(CARD_B)["jid"], "000b7a1d-6658-46e9-8213-8db686bd7d5f")
        self.assertEqual(self.contacts.resolve_card(CARD_A)["jid"], PERSON)
        self.assertEqual(self.contacts.load()["default_recipient"], default)

    def test_pending_tag_resumes_then_expires_without_exposing_uid(self):
        self.engine.start()
        self.engine.observe(CARD_A)
        self.clock.value += 60
        resumed = NfcOnboardingEngine(
            state_path=self.root / "nfc.json",
            contacts_path=self.contacts_path,
            recipients=self.recipients,
            reader_factory=Reader,
            tone_player=self.tones.append,
            clock=self.clock,
        )
        self.assertEqual(resumed.public_state()["status"], "choose")
        self.clock.value += 61
        expired = resumed.public_state()
        self.assertEqual(expired["status"], "waiting")
        self.assertNotIn("04:01:02:03", json.dumps(expired))

    def test_reader_failure_can_retry_or_finish_without_cards(self):
        attempts = []

        def reader_factory():
            attempts.append(True)
            if len(attempts) == 1:
                raise RuntimeError("private hardware detail")
            return Reader()

        engine = NfcOnboardingEngine(
            state_path=self.root / "retry.json",
            contacts_path=self.contacts_path,
            recipients=self.recipients,
            reader_factory=reader_factory,
            tone_player=self.tones.append,
            clock=self.clock,
        )
        self.assertEqual(engine.start()["status"], "unavailable")
        self.assertEqual(engine.retry()["status"], "waiting")
        self.assertEqual(engine.finish()["status"], "idle")

    def test_recipient_removal_drops_its_mappings(self):
        self.contacts.assign_card(GROUP, "04:01:02:03")
        self.recipients.remove(TOKEN_B)
        self.assertIsNone(self.contacts.resolve_card("04:01:02:03"))


if __name__ == "__main__":
    unittest.main()
