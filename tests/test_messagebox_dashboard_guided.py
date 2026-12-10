import json
import tempfile
import unittest
from pathlib import Path

import messagebox.dashboard.app as dashboard


class GuidedOutboxDashboardTests(unittest.TestCase):
    def test_partial_event_line_does_not_break_dashboard(self):
        with tempfile.TemporaryDirectory() as directory:
            original = dashboard.EVENTS_FILE
            dashboard.EVENTS_FILE = str(Path(directory) / "events.jsonl")
            try:
                Path(dashboard.EVENTS_FILE).write_text(
                    '{"type":"guided_session_started","ts":1}\n'
                    '{"type":"guided_review_played"',
                    encoding="utf-8",
                )
                self.assertEqual(
                    dashboard.load_events(),
                    [{"type": "guided_session_started", "ts": 1}],
                )
            finally:
                dashboard.EVENTS_FILE = original

    def test_counts_only_delivery_state_and_never_exposes_recipient(self):
        with tempfile.TemporaryDirectory() as directory:
            dashboard.OUTBOX_DIR = directory
            for name, state, recipient in (
                ("one", "pending", "2b82556e-76af-486f-882f-7c4d77a2e0e2"),
                ("two", "failed", "group:ZGTpyGyVnGcuJ8gMeqAZ276aKcaf2hBnqWjAmOPnf10="),
                ("three", "uncertain", "7384e822-ec82-4d3b-8d1c-a6c224673387"),
            ):
                path = Path(directory) / f"{name}.job"
                path.mkdir()
                (path / "job.json").write_text(
                    json.dumps({"state": state, "recipient": recipient}),
                    encoding="utf-8",
                )
            counts = dashboard.guided_outbox_counts()
            self.assertEqual(counts, {"pending": 1, "attention": 2})
            rendered = json.dumps(counts)
            self.assertNotIn("whatsapp", rendered)
            self.assertNotIn("private", rendered)

    def test_behavior_funnel_and_timeline_correlate_without_raw_identifiers(self):
        events = [
            {
                "type": "received",
                "ts": 100,
                "file": "100-private-message-id.wav",
                "chat": "group:ZGTpyGyVnGcuJ8gMeqAZ276aKcaf2hBnqWjAmOPnf10=",
                "sender": "Rachel",
            },
            {
                "type": "guided_session_started",
                "ts": 110,
                "session_id": "private-session-one",
                "flow": "reply",
                "source_file": "100-private-message-id.wav",
            },
            {
                "type": "guided_inbound_played",
                "ts": 130,
                "session_id": "private-session-one",
            },
            {
                "type": "guided_press",
                "ts": 136,
                "session_id": "private-session-one",
                "action": "stop_recording",
            },
            {
                "type": "guided_review_played",
                "ts": 140,
                "session_id": "private-session-one",
                "duration": 4.2,
            },
            {
                "type": "guided_approved",
                "ts": 145,
                "session_id": "private-session-one",
                "message_id": "private-outbox-one",
                "duration": 4.2,
            },
            {
                "type": "sent",
                "ts": 146,
                "message_id": "private-outbox-one",
                "remote_id": "private-remote-one",
                "flow": "reply",
            },
            {
                "type": "listen_receipt",
                "ts": 170,
                "remote_id": "private-remote-one",
                "listener": "Mommy",
            },
            {
                "type": "guided_session_started",
                "ts": 200,
                "session_id": "private-session-two",
                "flow": "standalone",
            },
            {
                "type": "guided_review_played",
                "ts": 220,
                "session_id": "private-session-two",
                "duration": 3.1,
            },
            {
                "type": "guided_deleted",
                "ts": 240,
                "session_id": "private-session-two",
                "flow": "standalone",
            },
        ]
        result = dashboard.build_guided_observability(
            events,
            {"group:ZGTpyGyVnGcuJ8gMeqAZ276aKcaf2hBnqWjAmOPnf10=": "Family"},
            now=300,
        )
        behavior = result["behavior"]
        self.assertEqual(behavior["reply_sessions"], 1)
        self.assertEqual(behavior["reply_approved"], 1)
        self.assertEqual(behavior["reply_rate"], 100)
        self.assertEqual(behavior["review_send_rate"], 50)
        self.assertEqual(behavior["not_sent"], 1)
        self.assertEqual(behavior["standalone_sessions"], 1)
        self.assertEqual(behavior["avg_wait_to_play_s"], 30)

        reply = result["interactions"][1]
        self.assertEqual(reply["sender"], "Rachel")
        self.assertEqual(reply["chat"], "Family")
        self.assertEqual(reply["outcome"], "delivered")
        self.assertEqual(
            reply["stages"],
            [
                {"label": "Received", "state": "done"},
                {"label": "Played", "state": "done"},
                {"label": "Recorded", "state": "done"},
                {"label": "Reviewed", "state": "done"},
                {"label": "Approved", "state": "done"},
                {"label": "Sent", "state": "done"},
            ],
        )
        self.assertIn("Stop pressed", reply["journey"])
        self.assertIn("Delivered", reply["journey"])
        self.assertIn("Mommy listened", reply["journey"])
        self.assertEqual(reply["listeners"], ["Mommy"])
        rendered = json.dumps(result)
        for private_value in (
            "group:ZGTpyGyVnGcuJ8gMeqAZ276aKcaf2hBnqWjAmOPnf10=",
            "private-session-one",
            "private-outbox-one",
            "private-remote-one",
            "100-private-message-id.wav",
        ):
            self.assertNotIn(private_value, rendered)

    def test_fifo_history_and_pending_outbox_remain_explainable(self):
        events = [
            {
                "type": "received",
                "ts": 300,
                "file": "old.wav",
                "chat": "group:GB/dRvxKcka59PHroxKbpdckARr18QIjs1iZVdHfEIo=",
                "sender": "Anael",
            },
            {
                "type": "guided_session_started",
                "ts": 310,
                "session_id": "old-session",
                "flow": "reply",
            },
            {
                "type": "guided_inbound_played",
                "ts": 330,
                "session_id": "old-session",
            },
            {
                "type": "guided_approved",
                "ts": 350,
                "session_id": "old-session",
                "message_id": "waiting-message",
                "duration": 2.5,
            },
        ]
        result = dashboard.build_guided_observability(
            events,
            {"group:GB/dRvxKcka59PHroxKbpdckARr18QIjs1iZVdHfEIo=": "Family"},
            {"waiting-message": "pending"},
            now=360,
        )
        interaction = result["interactions"][0]
        self.assertEqual(interaction["sender"], "Anael")
        self.assertEqual(interaction["source_confidence"], "oldest_first")
        self.assertEqual(interaction["outcome"], "queued")
        self.assertEqual(interaction["outcome_label"], "Approved · waiting")
        self.assertEqual(interaction["stages"][-1], {"label": "Waiting", "state": "current"})

    def test_playback_only_is_complete_and_excluded_from_reply_rate(self):
        events = [
            {
                "type": "received",
                "ts": 100,
                "file": "incoming.wav",
                "chat": "group:GB/dRvxKcka59PHroxKbpdckARr18QIjs1iZVdHfEIo=",
                "sender": "Rachel",
            },
            {
                "type": "guided_session_started",
                "ts": 110,
                "session_id": "playback-session",
                "flow": "reply",
                "source_file": "incoming.wav",
            },
            {
                "type": "guided_inbound_played",
                "ts": 120,
                "session_id": "playback-session",
            },
            {
                "type": "guided_playback_only",
                "ts": 121,
                "session_id": "playback-session",
            },
        ]
        result = dashboard.build_guided_observability(
            events, {"group:GB/dRvxKcka59PHroxKbpdckARr18QIjs1iZVdHfEIo=": "Family"}, now=400
        )
        self.assertEqual(result["behavior"]["reply_sessions"], 0)
        self.assertIsNone(result["behavior"]["reply_rate"])
        interaction = result["interactions"][0]
        self.assertEqual(interaction["outcome"], "played_only")
        self.assertEqual(interaction["outcome_label"], "Played")
        self.assertIn("Playback complete", interaction["journey"])
        self.assertEqual(len(result["interactions"]), 1)

    def test_hold_release_activity_appears_newest_first_without_raw_identifiers(self):
        family = "group:GB/dRvxKcka59PHroxKbpdckARr18QIjs1iZVdHfEIo="
        events = [
            {"type": "received", "ts": 100, "file": "100-private.wav", "chat": family, "sender": "Rachel"},
            {"type": "played", "ts": 200, "wait_s": 100},
            {"type": "sent", "ts": 300, "flow": "legacy", "target": family, "dur": 4.2, "remote_id": "private-remote"},
        ]
        result = dashboard.build_guided_observability(events, {family: "Family"}, now=400)
        self.assertEqual(
            [item["outcome_label"] for item in result["interactions"]],
            ["Message sent", "Message played", "Message received"],
        )
        self.assertEqual(result["interactions"][0]["chat"], "Family")
        rendered = json.dumps(result)
        for private in (family, "100-private.wav", "private-remote"):
            self.assertNotIn(private, rendered)


    def test_each_send_shows_its_latest_delivery_state_once(self):
        family = "group:GB/dRvxKcka59PHroxKbpdckARr18QIjs1iZVdHfEIo="
        grandma = "d588bf66-b91e-4000-80a2-027060724a2a"
        events = [
            {"type": "send_retry", "ts": 100, "flow": "legacy", "message_id": "100-2.0.wav", "target": family},
            {"type": "send_retry", "ts": 110, "flow": "legacy", "message_id": "100-2.0.wav", "target": family},
            {"type": "sent", "ts": 120, "flow": "legacy", "message_id": "100-2.0.wav", "target": family},
            {"type": "sent", "ts": 200, "flow": "blast", "message_id": "b-1", "target": family},
            {"type": "outbox_retry", "ts": 210, "flow": "blast", "message_id": "b-2", "target": grandma},
            {"type": "outbox_failed", "ts": 220, "flow": "legacy", "message_id": "x", "target": grandma, "reason": "convert"},
        ]
        result = dashboard.build_guided_observability(
            events, {family: "Family", grandma: "Grandma"}, now=300
        )
        rows = [(item["outcome_label"], item["chat"], item["flow"]) for item in result["interactions"]]
        self.assertEqual(rows, [
            ("Send failed", "Grandma", "hold_release"),
            ("Send failed · retrying", "Grandma", "blast"),
            ("Message sent", "Family", "blast"),
            ("Message sent", "Family", "hold_release"),
        ])
        self.assertNotIn(grandma, json.dumps(result))


if __name__ == "__main__":
    unittest.main()
