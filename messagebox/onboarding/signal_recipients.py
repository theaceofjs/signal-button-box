"""Recipient management for a Signal-linked box (dashboard and setup).

Wraps RecipientSetup with Signal contact discovery. The box's own account is
always excluded so it can never be chosen as a recipient.
"""

from __future__ import annotations

from messagebox import signal_backend
from messagebox.contacts import ContactError
from messagebox.onboarding.activity import setup_activity
from messagebox.onboarding.recipients import RecipientError, RecipientSetup
from messagebox.runtime_paths import STATE_DIR

MAX_DISCOVERED = 50


class SignalRecipients:
    def __init__(self, recipients=None, *, account=None, chats=None, ready=None):
        self.recipients = recipients or RecipientSetup()
        self._account = account or signal_backend.linked_account
        self._chats = chats or signal_backend.list_chats
        self._ready = ready or signal_backend.daemon_ready

    def _own_id(self):
        account = self._account()
        if not account:
            raise RecipientError("signal_not_linked")
        return account["uuid"]

    def public_state(self):
        """Link status in the shape the existing setup screens read."""
        account = self._account()
        linked = account is not None and self._ready()
        number = (account or {}).get("number")
        hint = (
            f"Signal number ending in {number[-4:]}"
            if linked and isinstance(number, str) and len(number) > 4
            else ("Linked account" if linked else None)
        )
        return {
            "status": "ready" if linked else "failed",
            "pairing_code": None,
            "phone_hint": hint,
            "eligible_count": 0,
            "safe_error": None if linked else "PAIRING_UNAVAILABLE",
            "attempt": None,
        }

    def recipient_state(self):
        self._own_id()
        return self.recipients.public_state()

    def activity_state(self):
        try:
            contacts = self.recipients.contacts.load()["contacts"]
        except ContactError:
            contacts = {}
        names = {jid: contact["label"] for jid, contact in contacts.items()}
        return setup_activity(STATE_DIR / "events.jsonl", names)

    def recipient_list(self, *, refresh=False):
        own = self._own_id()
        if not refresh:
            return self.recipients.public_state()
        try:
            chats = self._chats()
        except signal_backend.SignalError as exc:
            raise RecipientError("recipient_refresh_failed") from exc
        # Signal gives no chat recency and the picker shows only a few rows, so
        # list groups (few, and usually the family) before individual contacts.
        # Anyone not shown can still be added by phone number.
        chats = sorted(chats, key=lambda chat: chat["kind"] != "group")
        rows = [
            {"jid": chat["jid"], "label": chat["name"] or f"Unnamed {chat['kind']}"}
            for chat in chats[:MAX_DISCOVERED]
        ]
        return self.recipients.reconcile(rows, excluded_jid=own)

    def recipient_defer(self):
        self._own_id()
        return self.recipients.defer()

    def recipient_select(self, token):
        return self.recipients.select_default(token, excluded_jid=self._own_id())

    def recipient_select_phone(self, phone, name=None):
        return self.recipients.select_phone(phone, name=name, excluded_jid=self._own_id())

    def recipient_add(self, token):
        return self.recipients.add(token, excluded_jid=self._own_id())

    def recipient_add_phone(self, phone, name=None):
        return self.recipients.add_phone(phone, name=name, excluded_jid=self._own_id())

    def recipient_remove(self, token):
        self._own_id()
        return self.recipients.remove(token)

    def recipient_default(self, token):
        return self.recipients.choose_default(token, excluded_jid=self._own_id())

    def recipient_rename(self, token, name):
        self._own_id()
        return self.recipients.rename(token, name)
