import json
import tempfile
import unittest
from pathlib import Path

from messagebox.power import MAX_REQUEST_AGE_S, PowerError, main, request_power, take_request


class PowerRequestTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "power-request.json"
        self.commands = []

    def run_command(self, command, check):
        self.commands.append(command)
        return type("Result", (), {"returncode": 0})()

    def test_dashboard_request_runs_exactly_once(self):
        request_power("shutdown", self.path, clock=lambda: 1000)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(PowerError):
            request_power("reboot", self.path, clock=lambda: 1000)

        self.assertEqual(take_request(self.path, clock=lambda: 1001), "shutdown")
        self.assertFalse(self.path.exists())
        self.assertIsNone(take_request(self.path, clock=lambda: 1002))

    def test_stale_request_left_over_at_boot_is_discarded(self):
        request_power("reboot", self.path, clock=lambda: 1000)
        self.assertIsNone(take_request(self.path, clock=lambda: 1001 + MAX_REQUEST_AGE_S))
        self.assertFalse(self.path.exists())

    def test_invalid_requests_are_rejected_and_removed(self):
        with self.assertRaises(PowerError):
            request_power("format", self.path)
        self.assertFalse(self.path.exists())
        for document in ("not json", json.dumps({"action": "halt", "requested_at": 1000})):
            self.path.write_text(document, encoding="utf-8")
            self.assertIsNone(take_request(self.path, clock=lambda: 1000))
            self.assertFalse(self.path.exists())

    def test_worker_maps_actions_to_systemctl(self):
        for action, verb in (("shutdown", "poweroff"), ("reboot", "reboot")):
            request_power(action, self.path)
            self.assertEqual(main(run=self.run_command, path=self.path), 0)
            self.assertEqual(self.commands.pop(), ["systemctl", verb])
        self.assertEqual(main(run=self.run_command, path=self.path), 0)
        self.assertEqual(self.commands, [])

    def test_units_watch_the_request_and_run_the_worker_as_root(self):
        root = Path(__file__).parents[1] / "systemd"
        path_unit = (root / "messagebox-power.path").read_text(encoding="utf-8")
        service = (root / "messagebox-power.service").read_text(encoding="utf-8")
        self.assertIn("PathExists=/var/lib/messagebox-settings/power-request.json", path_unit)
        self.assertIn("User=root", service)
        self.assertIn("ExecStart=/usr/bin/python3 -m messagebox.power", service)


if __name__ == "__main__":
    unittest.main()
