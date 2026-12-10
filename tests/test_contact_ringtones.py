import subprocess
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

from messagebox import contact_ringtones

gpiozero = types.ModuleType("gpiozero")
gpiozero.Button = object
gpiozero.LED = object
with patch.dict(sys.modules, {"gpiozero": gpiozero}):
    import messagebox.button_send as button_send  # noqa: E402

MAJOR = {0, 2, 4, 5, 7, 9, 11}


class ChimeTests(unittest.TestCase):
    def test_chime_is_stable_per_contact_and_differs_between_contacts(self):
        first = contact_ringtones.chime_notes("person-a")
        self.assertEqual(first, contact_ringtones.chime_notes("person-a"))
        others = {tuple(contact_ringtones.chime_notes(f"person-{i}")) for i in range(20)}
        self.assertGreater(len(others), 10)

    def test_chime_is_short_phrases_in_one_major_key(self):
        lengths = set()
        for index in range(200):
            notes = contact_ringtones.chime_notes(f"contact-{index}")
            melody = [note for _onset, note, gain in notes if gain == 1.0]
            onsets = [onset for onset, _note, gain in notes if gain == 1.0]
            # Two phrases of 3 or 4 notes, played three times.
            self.assertIn(len(melody), {18, 21, 24})
            lengths.add(len(melody))
            self.assertTrue(all(67 <= note <= 81 for note in melody))
            bass = min(note for _onset, note, _gain in notes)
            self.assertTrue(
                any({(note - root) % 12 for _o, note, _g in notes} <= MAJOR for root in range(12)),
                notes,
            )
            # Last melody note lands on the home chord (root, third or fifth).
            self.assertIn((melody[-1] - bass) % 12, {0, 4, 7})
            gaps = [later - earlier for earlier, later in zip(onsets, onsets[1:])]
            self.assertTrue(all(0.4 <= gap <= 1.6 for gap in gaps), gaps)
            self.assertLess(contact_ringtones.chime_length(notes), 20)
            windows = contact_ringtones.lamp_windows(f"contact-{index}")
            self.assertEqual([start for start, _end in windows], onsets)
        self.assertEqual(lengths, {18, 21, 24})

    def test_generated_file_is_cached_and_custom_tone_wins_until_reset(self):
        with tempfile.TemporaryDirectory() as directory:
            windows = contact_ringtones.lamp_windows("person-a")
            path, lamp = contact_ringtones.contact_ringtone("person-a", directory)
            self.assertEqual(lamp, windows)
            length = contact_ringtones.chime_length(contact_ringtones.chime_notes("person-a"))
            with wave.open(str(path)) as audio:
                self.assertEqual((audio.getnchannels(), audio.getframerate()), (1, 48000))
                self.assertAlmostEqual(audio.getnframes() / 48000, length, places=2)
            self.assertNotIn("person-a", path.name)
            with patch.object(contact_ringtones, "chime_samples", side_effect=AssertionError):
                self.assertEqual(
                    contact_ringtones.contact_ringtone("person-a", directory), (path, windows)
                )

            def ffmpeg(command, **_kwargs):
                Path(command[-1]).write_bytes(b"RIFF" + b"\0" * 100)

            contact_ringtones.install_mp3("person-a", b"ID3 fake", directory, run=ffmpeg)
            custom, lamp = contact_ringtones.contact_ringtone("person-a", directory)
            self.assertEqual(custom, contact_ringtones.custom_path("person-a", directory))
            self.assertIsNone(lamp)
            self.assertTrue(contact_ringtones.has_custom("person-a", directory))
            self.assertTrue(contact_ringtones.reset("person-a", directory))
            self.assertEqual(contact_ringtones.contact_ringtone("person-a", directory), (path, windows))

    def test_unreadable_or_oversized_upload_keeps_the_current_tone(self):
        with tempfile.TemporaryDirectory() as directory:
            def failing(command, **_kwargs):
                raise subprocess.CalledProcessError(1, command)

            with self.assertRaises(contact_ringtones.RingtoneError):
                contact_ringtones.install_mp3("person-a", b"not audio", directory, run=failing)
            with self.assertRaises(contact_ringtones.RingtoneError):
                contact_ringtones.install_mp3(
                    "person-a", b"x" * (contact_ringtones.MAX_UPLOAD_BYTES + 1), directory
                )
            self.assertFalse(contact_ringtones.has_custom("person-a", directory))
            self.assertEqual(sorted(Path(directory).iterdir()), [])


class ArrivalRingtoneTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        root = Path(self.directory.name)
        self.queue = root / "queue"
        self.queue.mkdir()
        self.contacts = root / "contacts.json"
        self.tones = root / "ringtones"
        for target, value in (
            (button_send, ("QUEUE_DIR", str(self.queue))),
            (button_send, ("CONTACTS_FILE", self.contacts)),
            (contact_ringtones, ("RINGTONE_DIR", self.tones)),
        ):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(button_send, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def queue_message(self, name, chat):
        (self.queue / name).write_bytes(b"")
        (self.queue / f"{name}.json").write_text(f'{{"chat": "{chat}"}}')

    def test_known_sender_rings_their_own_tone(self):
        jid = "11111111-2222-4333-8444-555555555555"
        button_send.ContactStore(self.contacts).add_contact(jid, "Grandma")
        self.queue_message("1.wav", jid)
        with patch.object(
            contact_ringtones, "contact_ringtone", return_value=(self.tones / "x.wav", [(0.0, 0.3)])
        ) as tone:
            self.assertEqual(
                button_send.arrival_ringtone("1.wav"), (str(self.tones / "x.wav"), [(0.0, 0.3)])
            )
        self.assertEqual(tone.call_args.args, (jid,))

    def test_unknown_sender_or_missing_metadata_uses_the_box_ringtone(self):
        self.queue_message("1.wav", "99999999-2222-4333-8444-555555555555")
        (self.queue / "2.wav").write_bytes(b"")
        with patch.object(button_send, "EVENTS_FILE", str(self.queue / "none.jsonl")):
            self.assertIsNone(button_send.arrival_ringtone("1.wav"))
            self.assertIsNone(button_send.arrival_ringtone("2.wav"))

    def test_fresh_arrival_rings_with_the_newest_senders_tone(self):
        settings = {"arrival_signal": "ring_and_lamp"}
        with patch.object(button_send, "_known", set()), patch.object(
            button_send, "_seen_ever", set()
        ), patch.object(button_send, "_ring_last", 0.0), patch.object(
            button_send, "queued", return_value=["1.wav", "2.wav"]
        ), patch.object(button_send, "caregiver_settings", return_value=settings), patch.object(
            button_send, "quiet_hours", return_value=False
        ), patch.object(
            button_send, "arrival_ringtone", return_value=("/tone.wav", True)
        ) as chooser, patch.object(button_send, "ring_alert") as ring:
            button_send.maybe_ring()
        chooser.assert_called_once_with("2.wav")
        ring.assert_called_once_with(settings=settings, ringtone=("/tone.wav", True))


if __name__ == "__main__":
    unittest.main()
