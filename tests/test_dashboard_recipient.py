import io
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlencode
from unittest.mock import patch


import messagebox.dashboard.app as dashboard


class DashboardContactTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        root = Path(self.temporary_directory.name)
        self.originals = {
            name: getattr(dashboard, name)
            for name in (
                "CONTACTS_FILE",
                "NFC_SELECTION_FILE",
                "EVENTS_FILE",
                "QUEUE_DIR",
                "HOLD_DIR",
                "TRASH_DIR",
                "LISTENED_DIR",
                "OUTBOX_DIR",
            )
        }
        dashboard.CONTACTS_FILE = root / "contacts.json"
        dashboard.NFC_SELECTION_FILE = root / "nfc-selection.json"
        dashboard.EVENTS_FILE = str(root / "events.jsonl")
        dashboard.QUEUE_DIR = str(root / "queue")
        dashboard.HOLD_DIR = str(root / "queue" / ".hold")
        dashboard.TRASH_DIR = str(root / "queue" / ".trash")
        dashboard.LISTENED_DIR = str(root / "listened")
        dashboard.OUTBOX_DIR = str(root / "outbox")
        ringtones = patch.multiple(
            dashboard,
            CONTACT_RINGTONE_DIR=root / "ringtones",
            start_ringtone_warmup=lambda jid: None,
        )
        ringtones.start()
        self.addCleanup(ringtones.stop)
        for path in (
            dashboard.QUEUE_DIR,
            dashboard.HOLD_DIR,
            dashboard.TRASH_DIR,
            dashboard.OUTBOX_DIR,
        ):
            Path(path).mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        for name, value in self.originals.items():
            setattr(dashboard, name, value)
        self.temporary_directory.cleanup()

    def post(self, path, payload, content_type="application/json"):
        body = json.dumps(payload).encode()
        handler = dashboard.Handler.__new__(dashboard.Handler)
        handler.path = path
        handler.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": content_type,
            "Host": "button-box.local",
        }
        handler.client_address = ("192.168.1.20", 12345)
        handler.local_host = "button-box.local"
        handler.rfile = io.BytesIO(body)
        responses = []
        handler._send = lambda code, data, ctype="application/json": responses.append(
            (code, json.loads(data))
        )
        handler.do_POST()
        return responses[0]

    def get(self, path):
        handler = dashboard.Handler.__new__(dashboard.Handler)
        handler.path = path
        handler.headers = {"Host": "button-box.local"}
        handler.client_address = ("192.168.1.20", 12345)
        handler.local_host = "button-box.local"
        responses = []
        handler._send = lambda code, data, ctype="application/json": responses.append(
            (code, json.loads(data))
        )
        handler.do_GET()
        return responses[0]

    def post_form(self, path, payload):
        body = urlencode(payload).encode()
        handler = dashboard.Handler.__new__(dashboard.Handler)
        handler.path = path
        handler.headers = {
            "Content-Length": str(len(body)),
            "Content-Type": "application/x-www-form-urlencoded",
            "Host": "button-box.local",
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

    def test_recipient_phone_form_accepts_optional_name_field(self):
        calls = []
        engine = SimpleNamespace(
            recipient_add_phone=lambda phone, name: calls.append((phone, name)) or {}
        )

        with patch.object(dashboard, "recipient_service", return_value=engine):
            code, result = self.post_form(
                "/recipients/add-number",
                {"phone": "+1 555 123 4567", "name": ""},
            )

        self.assertEqual(code, 200)
        self.assertEqual(result, {})
        self.assertEqual(calls, [("+15551234567", "")])

    def test_recipient_selection_rejects_name_field(self):
        engine = SimpleNamespace(recipient_select_phone=lambda phone: {})

        with patch.object(dashboard, "recipient_service", return_value=engine):
            code, result = self.post_form(
                "/recipients/select-number",
                {"phone": "+1 555 123 4567", "name": "Not accepted here"},
            )

        self.assertEqual(code, 409)
        self.assertEqual(result["error"], "phone number invalid")

    def test_runtime_pairing_requires_matching_success_receipt(self):
        store = SimpleNamespace(
            active=lambda: None,
            outcome=lambda attempt: {"status": "success"} if attempt == "confirmed" else None,
        )
        with patch.object(dashboard, "nfc_router", return_value=SimpleNamespace(enrollment=store)):
            code, result = self.get("/api/nfc-runtime?attempt=confirmed")
            self.assertEqual(code, 200)
            self.assertEqual(result["status"], "success")
            self.assertNotIn("request_id", result)
            self.assertEqual(self.get("/api/nfc-runtime?attempt=cancelled")[1]["status"], "idle")
            self.assertEqual(self.get("/api/nfc-runtime")[1]["status"], "idle")

    def test_missing_store_starts_empty_without_a_default_recipient_gate(self):
        with patch.object(dashboard, "discover_signal_chats", return_value=[]):
            settings = dashboard.contact_settings()

        self.assertEqual(settings["contacts"], {})
        self.assertEqual(settings["listeners"], {})
        self.assertEqual(settings["mode"], "empty")
        self.assertFalse(Path(dashboard.CONTACTS_FILE).exists())
        self.assertNotIn("default_recipient", dashboard.build_data())
        self.assertFalse(hasattr(dashboard, "DEFAULT_CHAT_JID"))

    def test_discovery_lists_signal_chats_and_hides_the_linked_account(self):
        own = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        chats = [
            {"jid": "bbbbbbbb-2222-4222-8222-222222222222", "name": "Grandma", "kind": "person"},
            {"jid": "group:Gcas1Fdx5BRy2tW2MXoGTGlmqg6rLyiVi6D0Bz/uf3k=", "name": "Family", "kind": "group"},
            {"jid": "group:sGmApstffO6/fkp6mh7Ktct0DFYmVGuktS5DoKM/cVQ=", "name": "", "kind": "group"},
            {"jid": own, "name": "This box", "kind": "person"},
        ]
        with patch.object(dashboard.signal_backend, "list_chats", return_value=chats), \
                patch.object(dashboard.signal_backend, "linked_account", return_value={"uuid": own, "number": None}):
            discovered = dashboard.discover_signal_chats()

        self.assertEqual(
            [(chat["jid"], chat["label"], chat["kind"]) for chat in discovered],
            [
                ("group:Gcas1Fdx5BRy2tW2MXoGTGlmqg6rLyiVi6D0Bz/uf3k=", "Family", "group"),
                ("bbbbbbbb-2222-4222-8222-222222222222", "Grandma", "person"),
                ("group:sGmApstffO6/fkp6mh7Ktct0DFYmVGuktS5DoKM/cVQ=", "Unnamed group", "group"),
            ],
        )
        self.assertTrue(all(chat["discovered"] for chat in discovered))

    def test_web_pairing_routes_point_to_terminal_linking(self):
        for path in ("/whatsapp/pair/start", "/whatsapp/pair/cancel", "/whatsapp/unlink"):
            with self.subTest(path=path):
                code, result = self.post_form(path, {})
                self.assertEqual(code, 409)
                self.assertIn("terminal", result["error"])

    def test_configured_contacts_are_preserved_when_not_discovered(self):
        dashboard.contacts_store().add_contact("bbbbbbbb-2222-4222-8222-222222222222", "Grandma")
        discovered = [
            {
                "jid": "group:sGmApstffO6/fkp6mh7Ktct0DFYmVGuktS5DoKM/cVQ=",
                "label": "Family from Signal",
                "kind": "group",
                "last_active": None,
                "discovered": True,
            }
        ]

        with patch.object(dashboard, "discover_signal_chats", return_value=discovered):
            code, settings = self.get("/api/contacts")

        self.assertEqual(code, 200)
        preserved = next(
            chat
            for chat in settings["discovered"]
            if chat["jid"] == "bbbbbbbb-2222-4222-8222-222222222222"
        )
        self.assertEqual(preserved["label"], "Grandma")
        self.assertTrue(preserved["configured"])
        self.assertFalse(preserved["discovered"])

        with patch.object(
            dashboard,
            "discover_signal_chats",
            side_effect=dashboard.signal_backend.SignalError("daemon_unavailable"),
        ):
            unavailable = dashboard.contact_settings()
        self.assertIn("bbbbbbbb-2222-4222-8222-222222222222", unavailable["contacts"])
        self.assertIsNotNone(unavailable["discovery_error"])

    def test_add_remove_one_multi_mode_and_uid_redaction(self):
        direct = "bbbbbbbb-2222-4222-8222-222222222222"
        group = "group:sGmApstffO6/fkp6mh7Ktct0DFYmVGuktS5DoKM/cVQ="
        discovered = [
            {"jid": direct, "label": "Grandma", "kind": "person"},
            {"jid": group, "label": "Family", "kind": "group"},
        ]
        with patch.object(dashboard, "discover_signal_chats", return_value=discovered):
            self.assertEqual(
                self.post(
                    "/api/contacts",
                    {"action": "add", "jid": direct, "label": "Grandma"},
                )[0],
                200,
            )
            one = dashboard.contact_settings()
            self.assertEqual(one["mode"], "default")
            self.assertFalse(one["contacts"][direct]["paired"])
            self.assertEqual(one["contacts"][direct]["card_count"], 0)

            private_uid = bytes(range(4))
            dashboard.contacts_store().assign_card(direct, private_uid)
            self.assertEqual(
                self.post(
                    "/api/contacts",
                    {"action": "add", "jid": group, "label": "Family"},
                )[0],
                200,
            )
            code, multiple = self.get("/api/contacts")
            self.assertEqual(code, 200)
            self.assertEqual(multiple["mode"], "default")
            self.assertTrue(multiple["contacts"][direct]["paired"])
            self.assertEqual(multiple["contacts"][direct]["card_count"], 1)
            rendered = json.dumps(multiple)
            self.assertNotIn("card_uids", rendered)
            self.assertNotIn(private_uid.hex().upper(), rendered.replace(":", ""))

            self.assertEqual(
                self.post("/api/contacts", {"action": "remove", "jid": direct})[0],
                200,
            )

        self.assertIsNone(dashboard.contacts_store().resolve_card(private_uid))
        self.assertEqual(dashboard.contacts_store().allowed_jids(), (group,))

    def test_presented_card_unpairs_with_an_empty_form_body(self):
        """The endpoint takes no fields, so the UI posts an empty body."""
        from messagebox.nfc_state import SelectionStore

        direct = "bbbbbbbb-2222-4222-8222-222222222222"
        uid = bytes(range(4))
        discovered = [{"jid": direct, "label": "Grandma", "kind": "person"}]
        with patch.object(dashboard, "discover_signal_chats", return_value=discovered):
            self.post("/api/contacts", {"action": "add", "jid": direct, "label": "Grandma"})
        store = dashboard.contacts_store()
        store.assign_card(direct, uid)
        SelectionStore(dashboard.NFC_SELECTION_FILE).select(
            uid, direct, store.public_view()["revision"]
        )

        code, _body = self.post_form("/nfc/unpair-presented", {})

        self.assertEqual(code, 200)
        after = dashboard.contacts_store()
        self.assertIsNone(after.resolve_card(uid))
        self.assertEqual(after.allowed_jids(), (direct,), "the person is kept")

    def test_empty_form_body_reaches_the_endpoint_rather_than_the_parser(self):
        code, body = self.post_form("/nfc/unpair-presented", {})
        self.assertEqual(code, 409)
        self.assertIn("Present a paired NFC card", body["error"])

    def test_add_rejects_malformed_and_undiscovered_jids(self):
        discovered = [
            {"jid": "bbbbbbbb-2222-4222-8222-222222222222", "label": "Grandma", "kind": "person"}
        ]
        with patch.object(dashboard, "discover_signal_chats", return_value=discovered):
            malformed = self.post(
                "/api/contacts",
                {"action": "add", "jid": "grandma@s.whatsapp.net", "label": "Grandma"},
            )
            undiscovered = self.post(
                "/api/contacts",
                {"action": "add", "jid": "db38b69c-fdb4-495c-8542-8abec77628af", "label": "Stranger"},
            )
            wrong_content_type = self.post(
                "/api/contacts",
                {"action": "add", "jid": "bbbbbbbb-2222-4222-8222-222222222222", "label": "Grandma"},
                content_type="text/plain",
            )

        self.assertEqual(malformed[0], 400)
        self.assertEqual(undiscovered[0], 400)
        self.assertEqual(wrong_content_type[0], 415)
        self.assertEqual(dashboard.contacts_store().allowed_jids(), ())

    def test_listener_profiles_support_upsert_empty_clip_and_remove(self):
        jid = "BBBBBBBB-2222-4222-8222-222222222222"
        code, _ = self.post(
            "/api/listeners",
            {"action": "upsert", "jid": jid, "name": "Mommy", "listened_clip": ""},
        )
        self.assertEqual(code, 200)
        settings = dashboard.contacts_store().public_view()
        canonical_jid = "bbbbbbbb-2222-4222-8222-222222222222"
        self.assertEqual(
            settings["listeners"][canonical_jid],
            {"name": "Mommy", "listened_clip": ""},
        )

        clip = "/var/lib/messagebox/assets/listened/mommy.wav"
        self.assertEqual(
            self.post(
                "/api/listeners",
                {
                    "action": "upsert",
                    "jid": canonical_jid,
                    "name": "Mom",
                    "listened_clip": clip,
                },
            )[0],
            200,
        )
        self.assertEqual(
            dashboard.contacts_store().listener_profiles()[canonical_jid],
            {"name": "Mom", "clip": clip},
        )
        self.assertEqual(
            self.post(
                "/api/listeners", {"action": "remove", "jid": canonical_jid}
            )[0],
            200,
        )
        self.assertEqual(dashboard.contacts_store().listener_profiles(), {})

    def test_historical_and_unknown_chats_never_render_raw_jids(self):
        removed = "group:OHw/716dcEVt3Ia6OmsbmrbsVQ/0z+l4z+ob+4QUvVI="
        unknown = "legacy-private-chat@g.us"
        Path(dashboard.EVENTS_FILE).write_text(
            "\n".join(
                json.dumps(event)
                for event in (
                    {"type": "received", "ts": 1, "chat": removed},
                    {"type": "sent", "ts": 2, "target": unknown},
                )
            )
            + "\n",
            encoding="utf-8",
        )

        data = dashboard.build_data()
        rendered = json.dumps(data)
        self.assertIn("Removed contact", rendered)
        self.assertIn("Unknown contact", rendered)
        self.assertNotIn(removed, rendered)
        self.assertNotIn(unknown, rendered)


if __name__ == "__main__":
    unittest.main()
