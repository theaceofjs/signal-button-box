import tempfile
import unittest
from pathlib import Path

from messagebox.contacts import ContactStore
from messagebox.listened_receipts import (
    AnnouncementGate,
    ReceiptStore,
    load_listener_profiles,
)

GROUP = "group:00pWmreqpU2s1xWuZJU0VdhrdohGzQCF706edHFIm3s="
OTHER_GROUP = "group:2SmKENGwc1g33EvYXaxkGw887yekfl1TpU8vP1svz/o="
GRANDMA = "dddddddd-4444-4444-8444-444444444444"
MOMMY = "bbbbbbbb-2222-4222-8222-222222222222"
STRANGER = "8b0a4404-8f58-488b-886b-dd0d245b22a8"


class AnnouncementGateTests(unittest.TestCase):
    def test_idle_checks_are_prompt_throttled_and_busy_audio_is_skipped(self):
        gate = AnnouncementGate(poll_seconds=0.2, retry_seconds=30)
        self.assertFalse(gate.ready(busy=True, now=10))
        self.assertTrue(gate.ready(busy=False, now=10))
        self.assertFalse(gate.ready(busy=False, now=10.19))
        self.assertTrue(gate.ready(busy=False, now=10.2))

    def test_failed_audio_backs_off_until_retry_window_or_success(self):
        gate = AnnouncementGate(poll_seconds=0.2, retry_seconds=30)
        self.assertTrue(gate.ready(busy=False, now=10))
        gate.blocked(now=10)
        self.assertFalse(gate.ready(busy=False, now=39.99))
        self.assertTrue(gate.ready(busy=False, now=40))
        gate.blocked(now=40)
        gate.succeeded()
        self.assertTrue(gate.ready(busy=False, now=40.2))


class ListenerProfileTests(unittest.TestCase):
    def test_profiles_load_from_unified_store_and_are_isolated_from_contacts(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.json"
            store = ContactStore(path)
            store.add_contact(
                "dddddddd-4444-4444-8444-444444444444", "Grandma", receive_after=0
            )
            store.upsert_listener(
                "BBBBBBBB-2222-4222-8222-222222222222",
                "  Mommy  ",
                listened_clip="/var/lib/messagebox/assets/mommy.wav",
            )
            profiles = load_listener_profiles(str(path))
            self.assertEqual(
                profiles,
                {
                    "bbbbbbbb-2222-4222-8222-222222222222": {
                        "name": "Mommy",
                        "clip": "/var/lib/messagebox/assets/mommy.wav",
                    }
                },
            )
            self.assertNotIn("dddddddd-4444-4444-8444-444444444444", profiles)

    def test_missing_and_corrupt_contacts_have_no_listener_profiles(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "contacts.json"
            self.assertEqual(load_listener_profiles(str(path)), {})
            path.write_text("{broken", encoding="utf-8")
            self.assertEqual(load_listener_profiles(str(path)), {})


class ReceiptStoreTests(unittest.TestCase):
    def test_tracked_group_receipt_queues_once_per_listener_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReceiptStore(directory)
            self.assertTrue(
                store.track_sent("1700000000001", GROUP, local_message_id="local-1", flow="reply", sent_at=100)
            )
            receipt = {"listener": MOMMY, "timestamps": [1700000000001, 1700000000999]}
            profiles = {MOMMY: {"name": "Mommy", "clip": "/private/prompts/mommy.wav"}}
            notices = store.ingest_viewed(receipt, profiles, "/private/prompts/someone.wav", received_at=120)
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0].listener_name, "Mommy")
            self.assertEqual(notices[0].remote_id, "1700000000001")
            self.assertEqual(store.pending_count(), 1)
            self.assertEqual(store.ingest_viewed(receipt, profiles, "fallback.wav"), [])

            claimed = store.claim_next()
            self.assertIsNotNone(claimed)
            self.assertEqual(ReceiptStore(directory).recover_inflight(), 1)
            claimed = store.claim_next()
            store.complete(claimed, announced_at=130)
            self.assertEqual(store.pending_count(), 0)
            self.assertEqual(store.ingest_viewed(receipt, profiles, "fallback.wav"), [])

    def test_direct_receipt_uses_generic_clip_without_profile(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReceiptStore(directory)
            store.track_sent("42", GRANDMA)
            notices = store.ingest_viewed({"listener": GRANDMA, "timestamps": [42]}, {}, "/private/prompts/someone.wav")
            self.assertEqual(len(notices), 1)
            self.assertEqual(notices[0].listener_name, "Someone")
            self.assertEqual(notices[0].clip, "/private/prompts/someone.wav")

    def test_wrong_listener_untracked_and_malformed_receipts_do_not_queue(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ReceiptStore(directory)
            store.track_sent("42", GRANDMA)
            store.track_sent("43", OTHER_GROUP)
            # A direct message only counts when its own recipient played it.
            self.assertEqual(store.ingest_viewed({"listener": STRANGER, "timestamps": [42]}, {}, "f.wav"), [])
            self.assertEqual(store.ingest_viewed({"listener": GRANDMA, "timestamps": [99, "42", True]}, {}, "f.wav"), [])
            for bad in ({"listener": "+15551234567", "timestamps": [42]}, {"listener": GRANDMA}, None):
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    store.ingest_viewed(bad, {}, "f.wav")
            self.assertFalse(store.track_sent("44", "15551234567@s.whatsapp.net"))


if __name__ == "__main__":
    unittest.main()
