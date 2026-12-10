import functools
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from urllib.parse import quote
from unittest.mock import patch

import messagebox.dashboard.app as dashboard
from messagebox import contact_ringtones

GRANDMA = "bbbbbbbb-2222-4222-8222-222222222222"
STRANGER = "eeeeeeee-5555-4555-8555-555555555555"


def fake_ffmpeg(args, **_kwargs):
    Path(args[-1]).write_bytes(b"RIFF" + bytes(100))
    return subprocess.CompletedProcess(args, 0)


def broken_ffmpeg(args, **_kwargs):
    raise subprocess.CalledProcessError(1, args)


class DashboardContactRingtoneTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.ringtones = root / "ringtones"
        self.events = root / "events.jsonl"
        warmups = []
        self.warmups = warmups
        patcher = patch.multiple(
            dashboard,
            CONTACTS_FILE=root / "contacts.json",
            EVENTS_FILE=str(self.events),
            CONTACT_RINGTONE_DIR=self.ringtones,
            start_ringtone_warmup=warmups.append,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        # A tiny chime keeps first-use generation instant.
        chime = patch.object(contact_ringtones, "chime_samples", return_value=[0.0] * 10)
        chime.start()
        self.addCleanup(chime.stop)
        dashboard.contacts_store().add_contact(GRANDMA, "Grandma")

    def post(self, path, body, content_type="application/json", headers=None):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        handler = dashboard.Handler.__new__(dashboard.Handler)
        handler.path = path
        handler.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": content_type,
            "Host": "button-box.local",
            **(headers or {}),
        }
        handler.client_address = ("192.168.1.20", 12345)
        handler.local_host = "button-box.local"
        handler.tailscale_host = None
        handler.rfile = io.BytesIO(body)
        responses = []
        handler._send = lambda code, data, ctype="application/json": responses.append(
            (code, json.loads(data))
        )
        handler.do_POST()
        return responses[0]

    def upload(self, jid, data=b"ID3 fake mp3", run=fake_ffmpeg, **kwargs):
        install = functools.partial(contact_ringtones.install_mp3, run=run)
        with patch.object(dashboard.contact_ringtones, "install_mp3", install):
            return self.post(
                f"/api/contact-ringtone/upload?jid={quote(jid, safe='')}",
                data,
                kwargs.pop("content_type", "audio/mpeg"),
                **kwargs,
            )

    def ringtone_state(self):
        with patch.object(dashboard, "discover_signal_chats", return_value=[]):
            return dashboard.contact_settings()["contacts"][GRANDMA]["ringtone"]

    def test_upload_and_reset_switch_between_custom_mp3_and_chime(self):
        self.assertEqual(self.ringtone_state(), "chime")
        self.assertEqual(self.upload(GRANDMA), (200, {"ok": True}))
        self.assertEqual(self.ringtone_state(), "custom")

        self.assertEqual(
            self.post("/api/contact-ringtone/reset", {"jid": GRANDMA}), (200, {"ok": True})
        )
        self.assertEqual(self.ringtone_state(), "chime")
        log = self.events.read_text()
        self.assertIn("dash_contact_ringtone_uploaded", log)
        self.assertNotIn(GRANDMA, log)

    def test_upload_rejects_bad_requests_without_installing(self):
        code, body = self.upload(GRANDMA, run=broken_ffmpeg)
        self.assertEqual((code, body["error"]), (400, "that file could not be read as an MP3"))
        self.assertEqual(self.upload(STRANGER)[0], 400)
        self.assertEqual(self.upload(GRANDMA, content_type="application/json")[0], 415)
        self.assertEqual(self.upload(GRANDMA, data=b"")[0], 400)
        oversize = {"Content-Length": str(contact_ringtones.MAX_UPLOAD_BYTES + 1)}
        self.assertEqual(self.upload(GRANDMA, headers=oversize)[0], 400)
        cross_site = {"Origin": "http://evil.example"}
        self.assertEqual(self.upload(GRANDMA, headers=cross_site)[0], 403)
        self.assertEqual(self.ringtone_state(), "chime")
        self.assertFalse(self.events.exists())

    def test_preview_plays_the_contacts_ringtone_on_the_box_speaker(self):
        with patch.object(dashboard.subprocess, "run") as run:
            self.assertEqual(
                self.post("/api/contact-ringtone/preview", {"jid": GRANDMA}), (200, {"ok": True})
            )
            self.assertEqual(self.post("/api/contact-ringtone/preview", {"jid": STRANGER})[0], 400)
        command = run.call_args.args[0]
        self.assertEqual(command[0], "aplay")
        self.assertEqual(Path(command[-1]), contact_ringtones.generated_path(GRANDMA, self.ringtones))
        self.assertEqual(run.call_args.kwargs["timeout"], 30)
        self.assertEqual(run.call_count, 1)

        self.assertTrue(dashboard.RINGTONE_PREVIEW_LOCK.acquire(blocking=False))
        try:
            code, body = self.post("/api/contact-ringtone/preview", {"jid": GRANDMA})
        finally:
            dashboard.RINGTONE_PREVIEW_LOCK.release()
        self.assertEqual((code, body["error"]), (409, "Button Box audio is busy"))

    def test_adding_warms_the_chime_and_removing_deletes_the_tones(self):
        self.upload(GRANDMA)
        contact_ringtones.ensure_generated(GRANDMA, self.ringtones)
        discovered = [{"jid": STRANGER, "label": "Grandpa", "kind": "person"}]
        with patch.object(dashboard, "discover_signal_chats", return_value=discovered):
            self.post("/api/contacts", {"action": "add", "jid": STRANGER, "label": "Grandpa"})
        self.assertEqual(self.warmups, [STRANGER])

        self.assertEqual(self.post("/api/contacts", {"action": "remove", "jid": GRANDMA})[0], 200)
        self.assertEqual(list(self.ringtones.glob("*.wav")), [])


if __name__ == "__main__":
    unittest.main()
