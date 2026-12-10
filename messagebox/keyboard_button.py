"""USB keyboard key as a development stand-in for the GPIO button.

Exposes the one attribute the button service uses, ``is_pressed``, from Linux
evdev key-down/key-up events. Only the standard library is used.
"""

from __future__ import annotations

import fcntl
import os
import struct
import threading
import time

# struct input_event: struct timeval, __u16 type, __u16 code, __s32 value.
EVENT = struct.Struct("llHHi")
EV_KEY = 1
KEY_MAX = 0x2FF
_KEY_BYTES = KEY_MAX // 8 + 1
_IOC_WRITE, _IOC_READ = 1, 2


def _ioc(direction, number, size):
    return (direction << 30) | (size << 16) | (ord("E") << 8) | number


EVIOCGRAB = _ioc(_IOC_WRITE, 0x90, struct.calcsize("i"))
EVIOCGKEY = _ioc(_IOC_READ, 0x18, _KEY_BYTES)


def apply_events(data: bytes, key: int, pressed: bool) -> bool:
    """Return the key state after a run of whole input events."""
    for _sec, _usec, kind, code, value in EVENT.iter_unpack(data):
        if kind == EV_KEY and code == key:
            # 1 is down, 2 is autorepeat while held, 0 is up.
            pressed = value != 0
    return pressed


def open_device(path: str, key: int) -> tuple[int, bool]:
    """Open and grab the device; return its fd and the key's current state."""
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC)
    try:
        # Exclusive grab keeps held keys from typing into the console login.
        fcntl.ioctl(fd, EVIOCGRAB, 1)
        state = bytearray(_KEY_BYTES)
        fcntl.ioctl(fd, EVIOCGKEY, state)
    except OSError:
        os.close(fd)
        raise
    return fd, bool(state[key // 8] & (1 << (key % 8)))


class KeyboardButton:
    """Track one key. A lost device reads as released, like an open switch."""

    def __init__(self, path: str, key: int, *, opener=open_device, retry_s: float = 1.0):
        if not 0 <= key <= KEY_MAX:
            raise ValueError("key code is out of range")
        self.path = path
        self.key = key
        self._opener = opener
        self._retry_s = retry_s
        self._pressed = False
        # Fail at startup on a wrong path or missing permission, not silently.
        fd, self._pressed = opener(path, key)
        threading.Thread(target=self._run, args=(fd,), daemon=True).start()

    @property
    def is_pressed(self) -> bool:
        return self._pressed

    def _read(self, fd):
        pending = b""
        try:
            while True:
                chunk = os.read(fd, EVENT.size * 64)
                if not chunk:
                    return
                pending += chunk
                whole = len(pending) - len(pending) % EVENT.size
                self._pressed = apply_events(pending[:whole], self.key, self._pressed)
                pending = pending[whole:]
        except OSError:
            return
        finally:
            self._pressed = False
            os.close(fd)

    def _run(self, fd):
        while True:
            self._read(fd)
            while True:
                time.sleep(self._retry_s)
                try:
                    fd, self._pressed = self._opener(self.path, self.key)
                    break
                except OSError:
                    continue
