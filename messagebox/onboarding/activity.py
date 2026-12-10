"""Content-free event projection for the unprivileged setup portal."""
import json
import math
from collections import deque
from pathlib import Path


def setup_activity(events_path, names=None):
    """Read content-free history without opening Signal or mutating setup.

    names maps chat ids to the recipient labels the caregiver saved. Only those
    labels are returned; a chat id that is not saved shows as a generic label,
    never as the raw id.
    """
    names = names or {}
    labels = {
        "sent": "Accepted for sending",
        "received": "Voice message received",
        "played": "Message played",
        "ring": "Incoming message ring",
        "guided_session_started": "Voice session started",
        "guided_review_played": "Recording played back",
        "guided_approved": "Send approved",
        "outbox_retry": "Waiting to retry sending",
    }
    cards = dict.fromkeys(("sent_total", "recv_total", "plays", "rings"), 0)
    counters = {"sent": "sent_total", "received": "recv_total", "played": "plays", "ring": "rings"}
    recent = deque(maxlen=30)
    try:
        with Path(events_path).open(encoding="utf-8") as source:
            for line in source:
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind, ts = event.get("type"), event.get("ts")
                if not isinstance(kind, str) or kind not in labels:
                    continue
                if type(ts) not in (int, float) or not math.isfinite(ts):
                    continue
                if kind in counters:
                    cards[counters[kind]] += 1
                chat = event.get("target") if kind == "sent" else event.get("chat") if kind == "received" else None
                # In a direct chat the chat label already names the sender.
                sender = event.get("sender") if kind == "received" and isinstance(chat, str) and chat.startswith("group:") else None
                recent.append({
                    "ts": ts,
                    "outcome": kind,
                    "outcome_label": labels[kind],
                    "flow": event.get("flow") if event.get("flow") in ("reply", "standalone") else None,
                    "chat": (names.get(chat) or "Unknown recipient") if isinstance(chat, str) else None,
                    "sender": sender if isinstance(sender, str) and sender else None,
                })
    except FileNotFoundError:
        pass
    # No queue/audio/recipient identifiers (only saved labels) or mutation controls during setup.
    return {
        "cards": cards,
        "interactions": list(reversed(recent)),
        "queue": [],
        "recently_played": [],
        "hold": [],
        "trash": [],
    }
