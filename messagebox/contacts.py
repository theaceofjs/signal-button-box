#!/usr/bin/env python3
"""Authoritative private contact, NFC card, and listener profile store."""

from __future__ import annotations

import argparse
import copy
import fcntl
import json
import math
import os
import posixpath
import pwd
import re
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from messagebox.runtime_paths import ASSET_DIR, CONTACTS_FILE, NFC_ENROLLMENT_FILE
from messagebox.signal_backend import SignalError, list_chats, recipient_kind


SCHEMA_VERSION = 3
ASSET_ROOT = str(ASSET_DIR)
MAX_LABEL_LENGTH = 80
MAX_NAME_LENGTH = 80
SERVICE_USER = "messagebox"
ENV_FILE = Path("/etc/messagebox/env")

# Stored chat IDs ("jid" fields) are exact Signal recipients: a person's ACI
# UUID or ``group:<base64 group id>``. Phone numbers are never stored.
_UID = re.compile(r"^[0-9A-F]+$")
_LEGACY_ROOT_KEYS = {"version", "revision", "contacts", "listeners"}
_V2_ROOT_KEYS = _LEGACY_ROOT_KEYS | {"default_recipient"}
_ROOT_KEYS = _V2_ROOT_KEYS | {"blast_card_uids"}
_ROOT_KEYS_BY_VERSION = {1: _LEGACY_ROOT_KEYS, 2: _V2_ROOT_KEYS, SCHEMA_VERSION: _ROOT_KEYS}
# A Blast card sends the next recording to every approved recipient. It is a
# routing target, never a stored chat, so it cannot collide with a Signal ID.
BLAST_JID = "blast:all"
BLAST_LABEL = "Everyone"
_CONTACT_KEYS = {
    "label",
    "kind",
    "receive_after",
    "card_uids",
    "card_clip",
}
_LISTENER_KEYS = {"name", "listened_clip"}
JsonObject = dict[str, Any]


class ContactError(ValueError):
    """A safe validation or persistence error suitable for callers to display."""


def _empty_document() -> JsonObject:
    return {
        "version": SCHEMA_VERSION,
        "revision": 0,
        "default_recipient": None,
        "blast_card_uids": [],
        "contacts": {},
        "listeners": {},
    }


def has_cards(document: JsonObject) -> bool:
    """True when any card, a recipient's or a Blast card, is paired."""
    return bool(document["blast_card_uids"]) or any(
        contact["card_uids"] for contact in document["contacts"].values()
    )


def blast_contact(document: JsonObject) -> JsonObject:
    """The synthetic contact a Blast card selects, shaped like a stored one."""
    return {
        "label": BLAST_LABEL,
        "kind": "blast",
        "receive_after": 0,
        "card_uids": list(document["blast_card_uids"]),
        "card_clip": "",
    }


def card_owner(document: JsonObject, uid: str):
    """Return ``(jid, contact)`` for the card's mapping, or ``(None, None)``."""
    if uid in document["blast_card_uids"]:
        return BLAST_JID, blast_contact(document)
    for jid, contact in document["contacts"].items():
        if uid in contact["card_uids"]:
            return jid, contact
    return None, None


def _unmap_card(document: JsonObject, uid: str, *, keep_jid=None) -> bool:
    changed = False
    if keep_jid != BLAST_JID and uid in document["blast_card_uids"]:
        document["blast_card_uids"].remove(uid)
        changed = True
    for jid, contact in document["contacts"].items():
        if jid != keep_jid and uid in contact["card_uids"]:
            contact["card_uids"].remove(uid)
            changed = True
    return changed


def _chat_kind(value: object) -> str:
    kind = recipient_kind(value)
    if kind is None:
        raise ContactError("contact ID is invalid")
    return kind


def _clean_chat_jid(value: object) -> str:
    if not isinstance(value, str):
        raise ContactError("contact ID is invalid")
    jid = value.strip()
    _chat_kind(jid)
    return jid


def _canonical_listener_jid(value: object) -> str:
    jid = value.strip().lower() if isinstance(value, str) else None
    if recipient_kind(jid) != "person":
        raise ContactError("listener ID is invalid")
    return jid


def _clean_text(value: object, field: str, maximum: int) -> str:
    if not isinstance(value, str):
        raise ContactError(f"{field} must be text")
    cleaned = value.strip()
    if not cleaned or len(cleaned) > maximum or "\x00" in cleaned:
        raise ContactError(f"{field} is invalid")
    return cleaned


def _clean_clip(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ContactError(f"{field} must be text")
    clip = value.strip()
    if not clip:
        return ""
    if "\x00" in clip or not clip.startswith("/") or not clip.endswith(".wav"):
        raise ContactError(f"{field} is invalid")
    normalized = posixpath.normpath(clip)
    if not normalized.startswith(f"{ASSET_ROOT}/"):
        raise ContactError(f"{field} is invalid")
    return normalized


def _clean_receive_after(value: object) -> int | float:
    if type(value) is int:
        if value >= 0:
            return value
    elif type(value) is float and math.isfinite(value) and value >= 0:
        return value
    raise ContactError("receive_after must be a finite nonnegative number")


def _normalize_uid(value: object) -> str:
    if isinstance(value, bytes):
        raw = value.hex().upper()
    elif isinstance(value, str):
        raw = re.sub(r"[\s:\-]", "", value).upper()
    else:
        raise ContactError("card UID must be bytes or hexadecimal text")
    if len(raw) < 8 or len(raw) > 20 or len(raw) % 2 or not _UID.fullmatch(raw):
        raise ContactError("card UID must contain 4 to 10 hexadecimal bytes")
    return ":".join(raw[index : index + 2] for index in range(0, len(raw), 2))


def normalize_card_uid(value: object) -> str:
    """Return the canonical UID stored for a physical card."""
    return _normalize_uid(value)


def validate_contact(jid, label, *, card_clip="") -> JsonObject:
    """Validate contact input without reading or changing the store."""
    jid = _clean_chat_jid(jid)
    return {
        "jid": jid,
        "label": _clean_text(label, "label", MAX_LABEL_LENGTH),
        "kind": _chat_kind(jid),
        "card_clip": _clean_clip(card_clip, "card clip"),
    }


def _validate_document(document: object) -> JsonObject:
    if not isinstance(document, dict):
        raise ContactError("contact store has an invalid schema")
    version = document.get("version")
    if type(version) is not int or version not in _ROOT_KEYS_BY_VERSION:
        raise ContactError("contact store version is unsupported")
    if set(document) != _ROOT_KEYS_BY_VERSION[version]:
        raise ContactError("contact store has an invalid schema")
    revision = document["revision"]
    if type(revision) is not int or revision < 0:
        raise ContactError("contact store has an invalid revision")
    contacts = document["contacts"]
    listeners = document["listeners"]
    if not isinstance(contacts, dict) or not isinstance(listeners, dict):
        raise ContactError("contact store has an invalid schema")

    seen_uids: set[str] = set()
    for jid, contact in contacts.items():
        kind = _chat_kind(jid)
        if not isinstance(contact, dict) or set(contact) != _CONTACT_KEYS:
            raise ContactError("contact store contains an invalid contact")
        if contact["kind"] != kind:
            raise ContactError("contact store contains an invalid contact kind")
        if _clean_text(contact["label"], "label", MAX_LABEL_LENGTH) != contact["label"]:
            raise ContactError("contact store contains an invalid label")
        _clean_receive_after(contact["receive_after"])
        if _clean_clip(contact["card_clip"], "card clip") != contact["card_clip"]:
            raise ContactError("contact store contains an invalid card clip")
        card_uids = contact["card_uids"]
        if not isinstance(card_uids, list):
            raise ContactError("contact store contains invalid card UIDs")
        for uid in card_uids:
            if not isinstance(uid, str) or _normalize_uid(uid) != uid or uid in seen_uids:
                raise ContactError("contact store contains invalid card UIDs")
            seen_uids.add(uid)
    blast_card_uids = document.get("blast_card_uids", [])
    if not isinstance(blast_card_uids, list):
        raise ContactError("contact store contains invalid card UIDs")
    for uid in blast_card_uids:
        if not isinstance(uid, str) or _normalize_uid(uid) != uid or uid in seen_uids:
            raise ContactError("contact store contains invalid card UIDs")
        seen_uids.add(uid)

    for jid, listener in listeners.items():
        if _canonical_listener_jid(jid) != jid:
            raise ContactError("contact store contains an invalid listener ID")
        if not isinstance(listener, dict) or set(listener) != _LISTENER_KEYS:
            raise ContactError("contact store contains an invalid listener")
        if _clean_text(listener["name"], "name", MAX_NAME_LENGTH) != listener["name"]:
            raise ContactError("contact store contains an invalid listener name")
        if _clean_clip(listener["listened_clip"], "listened clip") != listener["listened_clip"]:
            raise ContactError("contact store contains an invalid listened clip")
    upgraded = copy.deepcopy(document)
    upgraded["version"] = SCHEMA_VERSION
    if version == 1:
        upgraded["default_recipient"] = (
            next(iter(contacts)) if len(contacts) == 1 else None
        )
    upgraded.setdefault("blast_card_uids", [])
    default_recipient = upgraded["default_recipient"]
    if default_recipient is not None:
        try:
            default_recipient = _clean_chat_jid(default_recipient)
        except ContactError as exc:
            raise ContactError("contact store has an invalid default recipient") from exc
        if default_recipient not in contacts:
            raise ContactError("contact store has an invalid default recipient")
        upgraded["default_recipient"] = default_recipient
    return upgraded


def _contact_result(jid: str, contact: JsonObject) -> JsonObject:
    return {"jid": jid, **copy.deepcopy(contact)}


class ContactStore:
    def __init__(self, path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        self.lock_path = self.path.with_name(f".{self.path.name}.lock")

    def _read(self) -> JsonObject:
        try:
            with open(self.path, encoding="utf-8") as handle:
                document = json.load(handle)
        except FileNotFoundError:
            return _empty_document()
        except (OSError, ValueError) as exc:
            raise ContactError("contact store could not be read") from exc
        return _validate_document(document)

    @contextmanager
    def _locked(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(self.lock_path, "a+b") as lock:
                os.fchmod(lock.fileno(), 0o600)
                fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        except ContactError:
            raise
        except OSError as exc:
            raise ContactError("contact store could not be locked") from exc

    def _write(self, document: JsonObject) -> None:
        temporary: str | None = None
        descriptor: int | None = None
        try:
            descriptor, temporary = tempfile.mkstemp(
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
            )
            os.fchmod(descriptor, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                descriptor = None
                json.dump(
                    document,
                    handle,
                    ensure_ascii=False,
                    indent=2,
                    sort_keys=True,
                    allow_nan=False,
                )
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
            temporary = None
            directory = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        except (OSError, TypeError, ValueError) as exc:
            raise ContactError("contact store could not be saved") from exc
        finally:
            if descriptor is not None:
                os.close(descriptor)
            if temporary is not None:
                try:
                    os.unlink(temporary)
                except FileNotFoundError:
                    pass

    def _mutate(self, mutation):
        with self._locked():
            document = self._read()
            changed, result = mutation(document)
            if changed:
                document["revision"] += 1
                self._write(document)
            return result

    def load(self) -> JsonObject:
        """Return a validated snapshot without creating a missing store."""
        return copy.deepcopy(self._read())

    def clear_for_relink(self) -> JsonObject:
        """Erase account-scoped contacts, listeners, defaults, and card mappings."""

        def clear(document):
            if (
                not document["contacts"]
                and not document["listeners"]
                and not document["blast_card_uids"]
            ):
                return False, copy.deepcopy(document)
            document["default_recipient"] = None
            document["blast_card_uids"] = []
            document["contacts"] = {}
            document["listeners"] = {}
            return True, copy.deepcopy(document)

        return self._mutate(clear)

    def add_contact(
        self,
        jid,
        label,
        *,
        card_clip="",
        receive_after=None,
        make_default=False,
    ) -> JsonObject:
        jid = _clean_chat_jid(jid)
        label = _clean_text(label, "label", MAX_LABEL_LENGTH)
        card_clip = _clean_clip(card_clip, "card clip")
        if not isinstance(make_default, bool):
            raise ContactError("make_default must be true or false")

        def add(document):
            if jid in document["contacts"]:
                raise ContactError("contact already exists")
            if make_default and document["default_recipient"] is not None:
                raise ContactError("default recipient already exists")
            if receive_after is None:
                try:
                    effective_receive_after = self.clock()
                except Exception as exc:
                    raise ContactError("clock did not return a valid time") from exc
            else:
                effective_receive_after = receive_after
            effective_receive_after = _clean_receive_after(effective_receive_after)
            contact = {
                "label": label,
                "kind": _chat_kind(jid),
                "receive_after": effective_receive_after,
                "card_uids": [],
                "card_clip": card_clip,
            }
            document["contacts"][jid] = contact
            if make_default or (
                len(document["contacts"]) == 1
                and document["default_recipient"] is None
            ):
                document["default_recipient"] = jid
            return True, _contact_result(jid, contact)

        return self._mutate(add)

    def remove_contact(self, jid) -> bool:
        jid = _clean_chat_jid(jid)

        def remove(document):
            if jid not in document["contacts"]:
                return False, False
            del document["contacts"][jid]
            if document["default_recipient"] == jid:
                document["default_recipient"] = None
            return True, True

        return self._mutate(remove)

    def rename_contact(self, jid, label) -> JsonObject:
        """Change only a contact's display label, preserving routing and cards."""
        jid = _clean_chat_jid(jid)
        label = _clean_text(label, "label", MAX_LABEL_LENGTH)

        def rename(document):
            contact = document["contacts"].get(jid)
            if contact is None:
                raise ContactError("contact does not exist")
            if contact["label"] == label:
                return False, _contact_result(jid, contact)
            contact["label"] = label
            return True, _contact_result(jid, contact)

        return self._mutate(rename)

    def set_default_recipient(self, jid) -> JsonObject:
        """Set the first explicit default without replacing an existing one."""
        jid = _clean_chat_jid(jid)

        def set_default(document):
            contact = document["contacts"].get(jid)
            if contact is None:
                raise ContactError("contact does not exist")
            existing = document["default_recipient"]
            if existing is not None:
                if existing == jid:
                    return False, _contact_result(jid, contact)
                raise ContactError("default recipient already exists")
            document["default_recipient"] = jid
            return True, _contact_result(jid, contact)

        return self._mutate(set_default)

    def choose_default_recipient(self, jid) -> JsonObject:
        """Choose any configured contact as the current default recipient."""
        jid = _clean_chat_jid(jid)

        def choose_default(document):
            contact = document["contacts"].get(jid)
            if contact is None:
                raise ContactError("contact does not exist")
            if document["default_recipient"] == jid:
                return False, _contact_result(jid, contact)
            document["default_recipient"] = jid
            return True, _contact_result(jid, contact)

        return self._mutate(choose_default)

    def replace_default_contact(self, current_jid, new_jid, label) -> JsonObject:
        """Atomically replace an unpaired onboarding default contact."""
        current_jid = _clean_chat_jid(current_jid)
        candidate = validate_contact(new_jid, label)
        new_jid = candidate["jid"]

        def replace(document):
            if document["default_recipient"] != current_jid:
                raise ContactError("default recipient changed")
            current = document["contacts"].get(current_jid)
            if current is None:
                raise ContactError("default contact does not exist")
            if current["card_uids"]:
                raise ContactError("paired default recipient cannot be replaced during onboarding")
            if new_jid == current_jid:
                return False, _contact_result(new_jid, current)
            replacement = document["contacts"].get(new_jid)
            if replacement is None:
                replacement = {
                    "label": candidate["label"],
                    "kind": candidate["kind"],
                    "receive_after": _clean_receive_after(self.clock()),
                    "card_uids": [],
                    "card_clip": candidate["card_clip"],
                }
                document["contacts"][new_jid] = replacement
            del document["contacts"][current_jid]
            document["default_recipient"] = new_jid
            return True, _contact_result(new_jid, replacement)

        return self._mutate(replace)

    def assign_card(self, jid, uid) -> JsonObject:
        jid = _clean_chat_jid(jid)
        uid = _normalize_uid(uid)

        def assign(document):
            contacts = document["contacts"]
            if jid not in contacts:
                raise ContactError("contact does not exist")
            if uid in contacts[jid]["card_uids"]:
                return False, _contact_result(jid, contacts[jid])
            _unmap_card(document, uid)
            contacts[jid]["card_uids"].append(uid)
            return True, _contact_result(jid, contacts[jid])

        return self._mutate(assign)

    def enroll_card(
        self,
        jid,
        uid,
        *,
        label,
        card_clip="",
        create_contact=True,
    ) -> JsonObject:
        """Assign a card, optionally creating its contact in the same revision."""
        if jid == BLAST_JID:
            return self._enroll_blast_card(uid)
        candidate = validate_contact(jid, label, card_clip=card_clip)
        jid = candidate["jid"]
        uid = _normalize_uid(uid)
        if not isinstance(create_contact, bool):
            raise ContactError("create_contact must be true or false")

        def enroll(document):
            contacts = document["contacts"]
            changed = False
            if jid not in contacts:
                if not create_contact:
                    raise ContactError("contact no longer exists")
                try:
                    receive_after = _clean_receive_after(self.clock())
                except ContactError:
                    raise
                except Exception as exc:
                    raise ContactError("clock did not return a valid time") from exc
                contacts[jid] = {
                    "label": candidate["label"],
                    "kind": candidate["kind"],
                    "receive_after": receive_after,
                    "card_uids": [],
                    "card_clip": candidate["card_clip"],
                }
                if len(contacts) == 1 and document["default_recipient"] is None:
                    document["default_recipient"] = jid
                changed = True
            changed = _unmap_card(document, uid, keep_jid=jid) or changed
            if uid not in contacts[jid]["card_uids"]:
                contacts[jid]["card_uids"].append(uid)
                changed = True
            return changed, {
                "contact": _contact_result(jid, contacts[jid]),
                "contact_count": len(contacts),
                "revision": document["revision"] + (1 if changed else 0),
            }

        return self._mutate(enroll)

    def _enroll_blast_card(self, uid) -> JsonObject:
        uid = _normalize_uid(uid)

        def enroll(document):
            changed = _unmap_card(document, uid, keep_jid=BLAST_JID)
            if uid not in document["blast_card_uids"]:
                document["blast_card_uids"].append(uid)
                changed = True
            return changed, {
                "contact": _contact_result(BLAST_JID, blast_contact(document)),
                "contact_count": len(document["contacts"]),
                "revision": document["revision"] + (1 if changed else 0),
            }

        return self._mutate(enroll)

    def remove_card(self, uid) -> bool:
        uid = _normalize_uid(uid)

        def remove(document):
            changed = _unmap_card(document, uid)
            return changed, changed

        return self._mutate(remove)

    def clear_blast_cards(self) -> int:
        def clear(document):
            count = len(document["blast_card_uids"])
            document["blast_card_uids"] = []
            return bool(count), count

        return self._mutate(clear)

    def clear_cards(self, jid) -> int:
        jid = _clean_chat_jid(jid)

        def clear(document):
            contact = document["contacts"].get(jid)
            if contact is None:
                raise ContactError("contact does not exist")
            count = len(contact["card_uids"])
            if not count:
                return False, 0
            contact["card_uids"] = []
            return True, count

        return self._mutate(clear)

    def resolve_card(self, uid) -> JsonObject | None:
        jid, contact = card_owner(self._read(), _normalize_uid(uid))
        return _contact_result(jid, contact) if contact is not None else None

    def contact(self, jid) -> JsonObject | None:
        jid = _clean_chat_jid(jid)
        contact = self._read()["contacts"].get(jid)
        return _contact_result(jid, contact) if contact is not None else None

    def allowed_jids(self) -> tuple[str, ...]:
        return tuple(sorted(self._read()["contacts"]))

    def upsert_listener(self, jid, name, *, listened_clip="") -> JsonObject:
        jid = _canonical_listener_jid(jid)
        name = _clean_text(name, "name", MAX_NAME_LENGTH)
        listened_clip = _clean_clip(listened_clip, "listened clip")
        listener = {"name": name, "listened_clip": listened_clip}

        def upsert(document):
            if document["listeners"].get(jid) == listener:
                return False, {"jid": jid, **copy.deepcopy(listener)}
            document["listeners"][jid] = listener
            return True, {"jid": jid, **copy.deepcopy(listener)}

        return self._mutate(upsert)

    def remove_listener(self, jid) -> bool:
        jid = _canonical_listener_jid(jid)

        def remove(document):
            if jid not in document["listeners"]:
                return False, False
            del document["listeners"][jid]
            return True, True

        return self._mutate(remove)

    def listener_profiles(self) -> dict[str, dict[str, str]]:
        listeners = self._read()["listeners"]
        return {
            jid: {"name": listener["name"], "clip": listener["listened_clip"]}
            for jid, listener in listeners.items()
        }

    def public_view(self) -> JsonObject:
        document = self._read()
        contacts = {}
        for jid, contact in document["contacts"].items():
            public_contact = {
                key: copy.deepcopy(value)
                for key, value in contact.items()
                if key != "card_uids"
            }
            public_contact["card_count"] = len(contact["card_uids"])
            public_contact["paired"] = bool(contact["card_uids"])
            contacts[jid] = public_contact
        return {
            "version": document["version"],
            "revision": document["revision"],
            "default_recipient": document["default_recipient"],
            "blast_card_count": len(document["blast_card_uids"]),
            "contacts": contacts,
            "listeners": copy.deepcopy(document["listeners"]),
        }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="messagebox-contact",
        description="Manage Button Box contacts and NFC cards.",
        epilog=(
            "CHAT_ID must be exact, as printed by the chats command: a person's "
            "Signal ID or group:<id>."
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)

    add = commands.add_parser(
        "add", help="add a contact and arm enrollment for its first card"
    )
    add.add_argument("label", metavar="LABEL")
    add.add_argument(
        "chat_jid",
        metavar="CHAT_ID",
        help="exact Signal person or group ID from the chats command",
    )
    add.add_argument(
        "--no-card",
        action="store_true",
        help="add immediately without enrolling an NFC card",
    )
    add.add_argument("--card-clip", default="", metavar="WAV")

    enroll = commands.add_parser(
        "enroll", help="arm enrollment for an additional card"
    )
    enroll.add_argument(
        "chat_jid",
        metavar="CHAT_ID",
        help="exact Signal person or group ID from the chats command",
    )

    remove = commands.add_parser("remove", help="remove a contact and all its cards")
    remove.add_argument(
        "chat_jid",
        metavar="CHAT_ID",
        help="exact Signal person or group ID from the chats command",
    )
    commands.add_parser("list", help="list contacts without exposing card IDs")
    commands.add_parser("chats", help="list Signal people and groups that can be added")
    commands.add_parser("count", help="print only the number of contacts")
    return parser


def _reexec_as_service_user(argv: list[str]) -> None:
    try:
        service_uid = pwd.getpwnam(SERVICE_USER).pw_uid
    except KeyError as exc:
        raise ContactError(f"service user {SERVICE_USER} does not exist") from exc
    if os.geteuid() == service_uid:
        return
    command = [
        "sudo",
        "-u",
        SERVICE_USER,
        "-H",
        "--",
        sys.executable,
        "-m",
        "messagebox.contacts",
        *argv,
    ]
    try:
        os.execvp(command[0], command)
    except OSError as exc:
        raise ContactError(f"could not run contact as {SERVICE_USER}") from exc
    raise ContactError(f"could not run contact as {SERVICE_USER}")


def _detection_beep_enabled(path=ENV_FILE) -> bool:
    enabled = {"1", "true", "yes", "on"}
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                key, separator, value = line.partition("=")
                if separator and key.strip() == "MSGBOX_NFC_DETECTION_BEEP":
                    return value.strip().lower() in enabled
    except OSError as exc:
        raise ContactError(f"could not read {path}") from exc
    return False


def _verify_enrollment_services() -> None:
    for unit in ("messagebox-nfc.service", "messagebox-button.service"):
        try:
            result = subprocess.run(
                ["systemctl", "is-active", "--quiet", unit], check=False
            )
        except OSError as exc:
            raise ContactError("could not query Button Box services") from exc
        if result.returncode != 0:
            raise ContactError(f"{unit} must be active before enrolling a card")
    if not _detection_beep_enabled():
        raise ContactError(
            "MSGBOX_NFC_DETECTION_BEEP must be enabled in /etc/messagebox/env"
        )


def _stage_enrollment(contact, *, create_contact, enrollment_factory=None) -> None:
    if enrollment_factory is None:
        from messagebox.nfc_state import EnrollmentStore

        enrollment = EnrollmentStore(NFC_ENROLLMENT_FILE)
    else:
        enrollment = enrollment_factory(NFC_ENROLLMENT_FILE)
    try:
        enrollment.begin(
            label=contact["label"],
            jid=contact["jid"],
            card_clip=contact["card_clip"],
            create_contact=create_contact,
            ttl_s=300,
        )
    except ValueError as exc:
        raise ContactError(str(exc)) from exc
    print(f"Card enrollment for {contact['label']} is armed for five minutes.")
    print("This helper now exits; the NFC service continues listening asynchronously.")
    print("Present one card. A beep confirms enrollment.")


def main(
    argv=None,
    *,
    store=None,
    enrollment_factory=None,
    service_check=None,
    chat_lister=None,
    reexec=True,
):
    arguments = list(sys.argv[1:] if argv is None else argv)
    args = _parser().parse_args(arguments)
    if reexec and store is None:
        try:
            _reexec_as_service_user(arguments)
        except ContactError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
    contacts = store if store is not None else ContactStore(CONTACTS_FILE)
    check_services = service_check or _verify_enrollment_services

    try:
        if args.command == "count":
            print(len(contacts.load()["contacts"]))
            return 0
        if args.command == "list":
            public = contacts.public_view()["contacts"]
            if not public:
                print("No contacts configured.")
            for jid, contact in sorted(public.items()):
                cards = contact["card_count"]
                noun = "card" if cards == 1 else "cards"
                print(f"{contact['label']}: {jid} ({cards} {noun})")
            return 0
        if args.command == "chats":
            try:
                chats = (chat_lister or list_chats)()
            except SignalError as exc:
                raise ContactError("Signal is unavailable; is messagebox-signal running?") from exc
            configured = contacts.load()["contacts"]
            if not chats:
                print("No Signal contacts or groups found.")
            for chat in chats:
                mark = " [added]" if chat["jid"] in configured else ""
                name = chat["name"] or f"Unnamed {chat['kind']}"
                print(f"{name} ({chat['kind']}): {chat['jid']}{mark}")
            return 0
        if args.command == "remove":
            contact = contacts.contact(args.chat_jid)
            if contact is None:
                raise ContactError("contact does not exist")
            contacts.remove_contact(args.chat_jid)
            print(f"Removed {contact['label']} and all enrolled cards.")
            return 0
        if args.command == "add":
            candidate = validate_contact(
                args.chat_jid, args.label, card_clip=args.card_clip
            )
            if contacts.contact(candidate["jid"]) is not None:
                raise ContactError("contact already exists")
            if args.no_card:
                contacts.add_contact(
                    candidate["jid"],
                    candidate["label"],
                    card_clip=candidate["card_clip"],
                )
                count = len(contacts.load()["contacts"])
                print(f"Added {candidate['label']} without an NFC card.")
                if count > 1:
                    print(
                        "The existing default remains active; an enrolled card can "
                        "temporarily select another contact."
                    )
                return 0
            check_services()
            _stage_enrollment(
                candidate,
                create_contact=True,
                enrollment_factory=enrollment_factory,
            )
            return 0
        if args.command == "enroll":
            contact = contacts.contact(args.chat_jid)
            if contact is None:
                raise ContactError("contact does not exist")
            check_services()
            _stage_enrollment(
                contact,
                create_contact=False,
                enrollment_factory=enrollment_factory,
            )
            return 0
    except ContactError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
