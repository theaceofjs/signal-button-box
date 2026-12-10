"""Shutdown and reboot requested from the dashboard, applied by a root worker."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

from messagebox.runtime_paths import SETTINGS_DIR


REQUEST_FILE = SETTINGS_DIR / "power-request.json"
ACTIONS = {"shutdown": "poweroff", "reboot": "reboot"}
# A request older than this is never acted on. The path unit fires at boot if a
# request survived a power cut, and acting on it then would loop the box.
MAX_REQUEST_AGE_S = 60


class PowerError(ValueError):
    """A safe caregiver-facing power request error."""


def request_power(action, path=REQUEST_FILE, clock=time.time):
    if action not in ACTIONS:
        raise PowerError("Choose shutdown or reboot")
    path = Path(path)
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise PowerError("Button Box is already shutting down or restarting") from exc
    try:
        payload = json.dumps({"action": action, "requested_at": clock()}, sort_keys=True)
        os.write(descriptor, payload.encode("utf-8") + b"\n")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def take_request(path=REQUEST_FILE, clock=time.time):
    """Remove the request durably, then return its action if it is fresh and valid."""
    path = Path(path)
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError):
        document = None
    # Delete before acting so a request can run at most once, even across a reboot.
    path.unlink(missing_ok=True)
    directory = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)
    if not isinstance(document, dict) or set(document) != {"action", "requested_at"}:
        return None
    action = document["action"]
    requested_at = document["requested_at"]
    if action not in ACTIONS or not isinstance(requested_at, (int, float)):
        return None
    age = clock() - requested_at
    if not -5 <= age <= MAX_REQUEST_AGE_S:
        return None
    return action


def main(run=subprocess.run, path=REQUEST_FILE):
    action = take_request(path)
    if action is None:
        print("power request ignored: missing, stale or invalid", flush=True)
        return 0
    print(f"power request: {action}", flush=True)
    return run(["systemctl", ACTIONS[action]], check=False).returncode


if __name__ == "__main__":
    sys.exit(main())
