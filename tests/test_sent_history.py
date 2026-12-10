import json
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest import mock

from messagebox import sent_history
from messagebox.guided_reply import OutboxStore

gpiozero = types.ModuleType("gpiozero")
gpiozero.Button = object
gpiozero.LED = object
with mock.patch.dict(sys.modules, {"gpiozero": gpiozero}):
    from messagebox import button_send

ALICE = "11111111-2222-4333-8444-555555555555"
BOB = "66666666-7777-4888-9999-aaaaaaaaaaaa"


def write_wav(path, seconds=1.0, rate=8000):
    with wave.open(str(path), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(rate)
        audio.writeframes(b"\0\0" * int(rate * seconds))


class SentHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.outbox = Path(self.directory.name) / "outbox"
        self.outbox.mkdir()
        self.source = self.outbox / "audio.wav"
        write_wav(self.source, seconds=2.0)

    def test_records_audio_metadata_and_keeps_source(self):
        kept = sent_history.record_sent(
            self.outbox, self.source, ALICE, entry_id="abc", flow="reply", sent_at=1000
        )
        self.assertTrue(self.source.exists())
        self.assertEqual(kept.read_bytes(), self.source.read_bytes())
        [record] = sent_history.list_sent_history(self.outbox, now=1001)
        self.assertEqual(record["sent_at"], 1000)
        self.assertTrue(record["available"])
        self.assertEqual(record["metadata"]["recipients"], [ALICE])
        self.assertEqual(record["metadata"]["flow"], "reply")
        self.assertAlmostEqual(record["metadata"]["duration_s"], 2.0)
        self.assertEqual(
            sent_history.read_sent_file(self.outbox, record["file"], now=1001),
            self.source.read_bytes(),
        )

    def test_blast_children_share_one_entry(self):
        for recipient in (ALICE, BOB, ALICE):
            sent_history.record_sent(
                self.outbox, self.source, recipient, entry_id="blast1", flow="blast", sent_at=1000
            )
        [record] = sent_history.list_sent_history(self.outbox, now=1001)
        self.assertEqual(record["metadata"]["recipients"], [ALICE, BOB])

    def test_history_keeps_played_bounds(self):
        for index in range(25):
            sent_history.record_sent(
                self.outbox, self.source, ALICE, entry_id=f"m{index:02d}", flow="reply", sent_at=1000 + index
            )
        records = sent_history.list_sent_history(self.outbox, now=1100)
        self.assertEqual(len(records), sent_history.METADATA_LIMIT)
        self.assertEqual(records[0]["file"], "m24.wav")
        self.assertEqual(sum(record["available"] for record in records), sent_history.MEDIA_LIMIT)
        later = 1024 + sent_history.RETENTION_SECONDS + 1
        self.assertEqual(sent_history.list_sent_history(self.outbox, now=later), [])

    def test_read_enforces_expiry_and_names(self):
        sent_history.record_sent(self.outbox, self.source, ALICE, entry_id="old", flow="reply", sent_at=1000)
        with self.assertRaises(FileNotFoundError):
            sent_history.read_sent_file(
                self.outbox, "old.wav", now=1000 + sent_history.RETENTION_SECONDS + 1
            )
        self.assertFalse((sent_history.sent_dir(self.outbox) / "old.wav").exists())
        for name in ("../x.wav", ".lock", "x.json", "a/b.wav"):
            with self.assertRaises(ValueError):
                sent_history.read_sent_file(self.outbox, name)

    def test_history_dir_is_ignored_by_outbox_jobs(self):
        store = OutboxStore(str(self.outbox))
        job = store.approve(str(self.source), ALICE, "reply", 2.0)
        sent_history.record_sent(self.outbox, job.audio_path, ALICE, entry_id=job.message_id, flow="reply")
        store.complete(job)
        self.assertEqual(store.jobs(states=("pending", "sending", "failed", "uncertain")), [])
        self.assertEqual(store.recover_startup(), [])
        self.assertEqual(len(sent_history.list_sent_history(self.outbox)), 1)


class SendKeepsHistoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.outbox = Path(self.directory.name)
        for name, value in {
            "OUTBOX_DIR": str(self.outbox),
            "TEMP_DIR": str(self.outbox),
            "send_success_notices": button_send.queue.SimpleQueue(),
        }.items():
            patcher = mock.patch.object(button_send, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("log", "log_event", "track_sent_for_receipts"):
            patcher = mock.patch.object(button_send, name)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.store = OutboxStore(str(self.outbox))
        patcher = mock.patch.object(button_send, "outbox_store", self.store)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.source = self.outbox / "recorded.wav"
        write_wav(self.source)

    def send(self, job, outcome):
        with mock.patch.object(
            button_send.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)
        ), mock.patch.object(button_send.signal_backend, "send_voice", side_effect=[outcome]):
            return button_send.send_guided_job(job)

    def test_accepted_send_is_kept_and_failed_send_is_not(self):
        job = self.store.approve(str(self.source), ALICE, "reply", 1.0)
        self.send(job, button_send.SignalError("not_delivered"))
        self.assertEqual(sent_history.list_sent_history(self.outbox), [])
        self.send(self.store.load(job.path), 42)
        [record] = sent_history.list_sent_history(self.outbox)
        self.assertEqual(record["file"], f"{job.message_id}.wav")
        self.assertEqual(record["metadata"]["recipients"], [ALICE])
        self.assertFalse(job.path.exists())

    def test_blast_children_are_one_sent_entry(self):
        parent = "a" * 32
        for recipient in (ALICE, BOB):
            child = self.store.approve(
                str(self.source),
                recipient,
                "blast",
                1.0,
                message_id=button_send.blast_child_id(parent, recipient),
            )
            self.send(child, 7)
        [record] = sent_history.list_sent_history(self.outbox)
        self.assertEqual(record["file"], f"{parent}.wav")
        self.assertEqual(record["metadata"]["recipients"], [ALICE, BOB])

    def test_history_failure_never_blocks_the_send(self):
        job = self.store.approve(str(self.source), ALICE, "reply", 1.0)
        with mock.patch.object(sent_history, "record_sent", side_effect=OSError("disk")):
            self.assertTrue(self.send(job, 42))
        self.assertFalse(job.path.exists())
        self.assertNotIn(ALICE, json.dumps([str(call) for call in button_send.log.call_args_list]))


if __name__ == "__main__":
    unittest.main()
