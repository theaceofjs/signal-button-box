import subprocess
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

gpiozero = types.ModuleType("gpiozero")
gpiozero.Button = object
gpiozero.LED = object
with mock.patch.dict(sys.modules, {"gpiozero": gpiozero}):
    from messagebox import button_send

GROUP = "group:" + "F" * 43 + "="
SENDER = "11111111-2222-4333-8444-555555555555"


class SendSuccessTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.notices = button_send.queue.SimpleQueue()
        for name, value in {
            "send_success_notices": self.notices,
            "OUTBOX_DIR": self.directory.name,
            "TEMP_DIR": self.directory.name,
            "_recording": False,
            "_guided_active": False,
            "button": types.SimpleNamespace(is_pressed=False),
        }.items():
            patcher = mock.patch.object(button_send, name, value, create=True)
            patcher.start()
            self.addCleanup(patcher.stop)
        for name in ("log", "log_event", "track_sent_for_receipts"):
            patcher = mock.patch.object(button_send, name)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_legacy_cue_only_after_successful_send_and_cleanup(self):
        for accepted in (False, True):
            with self.subTest(accepted=accepted):
                path = Path(self.directory.name) / "1000-2.0.wav"
                path.write_bytes(b"audio")
                button_send.bind_legacy_job_recipient(str(path), GROUP)
                convert = types.SimpleNamespace(returncode=0)
                outcome = 1700000000999 if accepted else button_send.SignalError("not_delivered")
                with mock.patch.object(button_send.subprocess, "run", return_value=convert), \
                        mock.patch.object(button_send.signal_backend, "send_voice", side_effect=[outcome]) as send:
                    button_send.send_legacy_outbox_file(path.name)
                self.assertEqual(send.call_args.args[1], GROUP)
                self.assertEqual(self.notices.empty(), not accepted)
                self.assertEqual(path.exists(), not accepted)

    def test_legacy_job_without_valid_bound_recipient_is_never_sent(self):
        path = Path(self.directory.name) / "1000-2.0.wav"
        path.write_bytes(b"audio")
        button_send.bind_legacy_job_recipient(str(path), "15551234567@s.whatsapp.net")
        with mock.patch.object(button_send.signal_backend, "send_voice") as send:
            self.assertFalse(button_send.send_legacy_outbox_file(path.name))
        send.assert_not_called()
        self.assertTrue(path.exists())

    def test_guided_cue_only_after_success_and_outbox_completion(self):
        job = types.SimpleNamespace(audio_path="sample.wav", recipient=GROUP, message_id="local-test", flow_kind="reply", duration=2)
        for accepted, completion_error in ((False, None), (True, OSError("disk")), (True, None)):
            with self.subTest(accepted=accepted, completion_error=completion_error):
                store = mock.Mock()
                store.set_state.return_value = job
                store.complete.side_effect = completion_error
                outcome = 42 if accepted else button_send.SignalError("timeout")
                with mock.patch.object(button_send, "outbox_store", store), \
                        mock.patch.object(button_send.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)), \
                        mock.patch.object(button_send.signal_backend, "send_voice", side_effect=[outcome]) as send:
                    if completion_error:
                        with self.assertRaises(OSError):
                            button_send.send_guided_job(job)
                    else:
                        button_send.send_guided_job(job)
                self.assertEqual(send.call_args.args[1], GROUP)
                # "sending" is persisted before the external send is attempted.
                self.assertEqual(store.set_state.call_args_list[0].args[1], "sending")
                if not accepted:
                    self.assertEqual(store.set_state.call_args_list[-1].args[1], "pending")
                self.assertEqual(self.notices.empty(), not accepted or completion_error is not None)

    def test_guided_send_that_may_have_been_delivered_is_never_retried(self):
        job = types.SimpleNamespace(audio_path="sample.wav", recipient=GROUP, message_id="local-test", flow_kind="reply", duration=2)
        store = mock.Mock()
        store.set_state.return_value = job
        ambiguous = button_send.SignalError("timeout", maybe_sent=True)
        with mock.patch.object(button_send, "outbox_store", store), \
                mock.patch.object(button_send.subprocess, "run", return_value=types.SimpleNamespace(returncode=0)), \
                mock.patch.object(button_send.signal_backend, "send_voice", side_effect=[ambiguous]):
            self.assertTrue(button_send.send_guided_job(job))
        self.assertEqual([c.args[1] for c in store.set_state.call_args_list], ["sending", "uncertain"])
        store.complete.assert_not_called()
        self.assertTrue(self.notices.empty())

    def test_presence_and_played_reactions_run_in_background(self):
        calls = []
        done = threading.Event()

        def record(name):
            def action(*args, **kwargs):
                calls.append((name, args, kwargs))
                if len(calls) == 3:
                    done.set()
            return action

        with mock.patch.object(button_send.signal_backend, "send_typing", record("typing")), \
                mock.patch.object(button_send.signal_backend, "send_reaction", record("react")):
            button_send.presence("recording", GROUP)
            button_send.presence("paused", GROUP)
            button_send.react_played({"chat": GROUP, "msgid": "1700000000123", "sender_jid": SENDER})
            button_send.react_played({"chat": GROUP, "msgid": "not-a-timestamp", "sender_jid": SENDER})
            button_send.react_played({"chat": GROUP, "msgid": "1700000000123"})
            self.assertTrue(done.wait(2))
        self.assertCountEqual(
            calls,
            [
                ("typing", (GROUP,), {"stop": False}),
                ("typing", (GROUP,), {"stop": True}),
                ("react", (GROUP, SENDER, 1700000000123, "🎧"), {}),
            ],
        )

    def test_cue_waits_until_idle_and_is_played_only_once(self):
        self.notices.put(button_send.time.monotonic())
        with mock.patch.object(button_send, "play_send_success_cue") as play:
            for field in ("_recording", "_guided_active"):
                with mock.patch.object(button_send, field, True):
                    self.assertFalse(button_send.maybe_play_send_success())
            with mock.patch.object(button_send.button, "is_pressed", True):
                self.assertFalse(button_send.maybe_play_send_success())
            play.assert_not_called()
            self.assertTrue(button_send.maybe_play_send_success())
            self.assertFalse(button_send.maybe_play_send_success())
            play.assert_called_once_with()

    def test_stale_and_failed_audio_cues_are_not_retried(self):
        self.notices.put(button_send.time.monotonic() - 31)
        with mock.patch.object(button_send, "play_send_success_cue") as play:
            self.assertFalse(button_send.maybe_play_send_success())
            play.assert_not_called()
        self.notices.put(button_send.time.monotonic())
        with mock.patch.object(button_send, "play_send_success_cue", side_effect=subprocess.CalledProcessError(1, "aplay")):
            self.assertFalse(button_send.maybe_play_send_success())
        self.assertTrue(self.notices.empty())

    def test_new_press_interrupts_success_cue_without_being_consumed(self):
        self.notices.put(button_send.time.monotonic())
        process = mock.Mock()
        process.poll.return_value = None

        def press(_seconds):
            button_send.button.is_pressed = True

        with mock.patch.object(button_send.subprocess, "Popen", return_value=process) as spawn, mock.patch.object(button_send.time, "sleep", side_effect=press), mock.patch.object(button_send, "wait_for_stable_open") as discard:
            self.assertTrue(button_send.maybe_play_send_success())
        spawn.assert_called_once_with(["aplay", "-q", "-D", button_send.SPK_DEV, button_send.SEND_SUCCESS_WAV])
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=0.2)
        discard.assert_not_called()
        self.assertTrue(button_send.button.is_pressed)
        self.assertTrue(self.notices.empty())

    def test_success_cue_releases_speaker_even_if_termination_stalls(self):
        process = mock.Mock()
        process.poll.return_value = None
        process.wait.side_effect = [subprocess.TimeoutExpired("aplay", 0.2), 0]
        button_send.button.is_pressed = True
        with mock.patch.object(button_send.subprocess, "Popen", return_value=process):
            button_send.play_send_success_cue()
        self.assertEqual(process.method_calls, [
            mock.call.poll(), mock.call.poll(), mock.call.terminate(),
            mock.call.wait(timeout=0.2), mock.call.kill(), mock.call.wait(timeout=0.2),
        ])

    def test_success_cue_finishes_normally_without_killing_player(self):
        process = mock.Mock()
        process.poll.side_effect = [None, 0, 0]
        with mock.patch.object(button_send.subprocess, "Popen", return_value=process), mock.patch.object(button_send.time, "sleep"):
            button_send.play_send_success_cue()
        process.terminate.assert_not_called()
        process.kill.assert_not_called()

    def test_success_cue_player_failure_or_timeout_does_not_retry_send(self):
        for status in (1, None):
            with self.subTest(status=status):
                self.notices.put(100)
                process = mock.Mock()
                process.poll.return_value = status
                with mock.patch.object(button_send.subprocess, "Popen", return_value=process), mock.patch.object(button_send.time, "monotonic", side_effect=[100, 100, 106]):
                    self.assertFalse(button_send.maybe_play_send_success())
                self.assertTrue(self.notices.empty())
                if status is None:
                    process.terminate.assert_called_once_with()
                    process.wait.assert_called_once_with(timeout=0.2)
