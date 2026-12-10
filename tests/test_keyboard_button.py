import os
import sys
import threading
import time
import types
import unittest
from unittest import mock

from messagebox import keyboard_button
from messagebox.keyboard_button import EV_KEY, EVENT, KeyboardButton, apply_events

SPACE = 57
EV_SYN = 0


def event(code, value, kind=EV_KEY):
    return EVENT.pack(0, 0, kind, code, value)


def wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.005)
    return predicate()


class ApplyEventsTests(unittest.TestCase):
    def test_hold_is_down_through_autorepeat_until_key_up(self):
        self.assertTrue(apply_events(event(SPACE, 1) + event(0, 0, EV_SYN), SPACE, False))
        self.assertTrue(apply_events(event(SPACE, 2), SPACE, True))
        self.assertFalse(apply_events(event(SPACE, 0), SPACE, True))

    def test_other_keys_do_not_change_state(self):
        self.assertTrue(apply_events(event(28, 0), SPACE, True))
        self.assertFalse(apply_events(event(28, 1), SPACE, False))


class KeyboardButtonTests(unittest.TestCase):
    def setUp(self):
        self.opened = []
        self.writers = []
        self.allow_reopen = threading.Event()

    def opener(self, path, key, *, initially=False):
        if self.opened and not self.allow_reopen.wait(2):
            raise OSError("device absent")
        read_fd, write_fd = os.pipe()
        self.opened.append((path, key))
        self.writers.append(write_fd)
        self.addCleanup(self._close, write_fd)
        return read_fd, initially

    def _close(self, fd):
        try:
            os.close(fd)
        except OSError:
            pass

    def test_reports_held_key_and_partial_reads(self):
        button = KeyboardButton("/dev/input/test", SPACE, opener=self.opener, retry_s=0.01)
        self.assertFalse(button.is_pressed)
        down = event(SPACE, 1)
        os.write(self.writers[0], down[:10])
        time.sleep(0.05)
        self.assertFalse(button.is_pressed)
        os.write(self.writers[0], down[10:])
        self.assertTrue(wait_for(lambda: button.is_pressed))
        os.write(self.writers[0], event(SPACE, 0))
        self.assertTrue(wait_for(lambda: not button.is_pressed))

    def test_initial_held_state_is_reported(self):
        button = KeyboardButton(
            "/dev/input/test",
            SPACE,
            opener=lambda path, key: self.opener(path, key, initially=True),
        )
        self.assertTrue(button.is_pressed)

    def test_lost_device_reads_released_then_reconnects(self):
        button = KeyboardButton("/dev/input/test", SPACE, opener=self.opener, retry_s=0.01)
        os.write(self.writers[0], event(SPACE, 1))
        self.assertTrue(wait_for(lambda: button.is_pressed))
        os.close(self.writers[0])
        self.assertTrue(wait_for(lambda: not button.is_pressed))
        self.allow_reopen.set()
        self.assertTrue(wait_for(lambda: len(self.writers) == 2))
        os.write(self.writers[1], event(SPACE, 1))
        self.assertTrue(wait_for(lambda: button.is_pressed))

    def test_startup_open_failure_is_raised(self):
        def missing(path, key):
            raise FileNotFoundError(path)

        with self.assertRaises(FileNotFoundError):
            KeyboardButton("/dev/input/missing", SPACE, opener=missing)

    def test_rejects_out_of_range_key(self):
        with self.assertRaises(ValueError):
            KeyboardButton("/dev/input/test", keyboard_button.KEY_MAX + 1, opener=self.opener)


class ButtonSelectionTests(unittest.TestCase):
    def setUp(self):
        gpiozero = types.ModuleType("gpiozero")
        gpiozero.Button = mock.Mock(name="Button")
        gpiozero.LED = object
        with mock.patch.dict(sys.modules, {"gpiozero": gpiozero}):
            from messagebox import button_send
        self.button_send = button_send
        patcher = mock.patch.object(button_send, "log")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_gpio_is_default(self):
        with mock.patch.object(self.button_send, "BUTTON_INPUT", ""), \
                mock.patch.object(self.button_send, "Button") as gpio, \
                mock.patch.object(self.button_send, "KeyboardButton") as keyboard:
            self.button_send.make_button()
        gpio.assert_called_once_with(self.button_send.BUTTON_PIN)
        keyboard.assert_not_called()

    def test_keyboard_input_replaces_gpio(self):
        with mock.patch.object(self.button_send, "BUTTON_INPUT", "/dev/input/kbd"), \
                mock.patch.object(self.button_send, "BUTTON_KEY", 28), \
                mock.patch.object(self.button_send, "Button") as gpio, \
                mock.patch.object(self.button_send, "KeyboardButton") as keyboard:
            self.button_send.make_button()
        keyboard.assert_called_once_with("/dev/input/kbd", 28)
        gpio.assert_not_called()


if __name__ == "__main__":
    unittest.main()
