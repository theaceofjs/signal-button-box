"""Private Signal device-linking worker and onboarding client.

The web portal talks to this worker over a group-restricted Unix socket. Only
the worker runs as the ``messagebox`` runtime user and can reach the Signal
account store. Responses contain only a short-lived link QR code, a masked
account hint, counts and fixed error codes.
"""

from __future__ import annotations

import argparse
import base64
import grp
import json
import math
import os
import re
import shutil
import signal
import socket
import socketserver
import subprocess
import tempfile
import threading
import time
from pathlib import Path

from messagebox import signal_backend
from messagebox.onboarding.recipients import RecipientError, RecipientSetup
from messagebox.onboarding.signal_recipients import SignalRecipients
from messagebox.onboarding.paths import (
    MESSAGEBOX_HOME,
    SIGNAL_PAIRING_ROOT,
    SIGNAL_PAIRING_SOCKET_PATH,
)

SOCKET_PATH = str(SIGNAL_PAIRING_SOCKET_PATH)
PAIRING_ROOT = str(SIGNAL_PAIRING_ROOT)
DEVICE_NAME = "Button Box"
MAX_ELIGIBLE_CONVERSATIONS = 10
MAX_REQUEST_BYTES = 4096
# A QR code SVG is far larger than any other worker response.
MAX_RESPONSE_BYTES = 256 * 1024
MAX_QR_BYTES = 192 * 1024
LINK_TIMEOUT_S = 180
SYNC_TIMEOUT_S = 60
ACCOUNT_CLEANUP_CLIENT_TIMEOUT = 45
ACTIVE_STATUSES = frozenset({"starting", "code_pending", "bootstrapping", "verifying"})
PUBLIC_STATUSES = frozenset(
    {"idle", "starting", "code_pending", "bootstrapping", "verifying", "expired", "failed", "ready"}
)
SAFE_ERRORS = frozenset(
    {
        "PAIRING_INTERRUPTED",
        "PAIRING_UNAVAILABLE",
        "AUTHENTICATION_FAILED",
        "CONVERSATIONS_UNAVAILABLE",
        "STORE_CONFLICT",
        "CLEANUP_FAILED",
        "UNLINK_FAILED",
    }
)
_PHONE = re.compile(r"\+[1-9][0-9]{7,14}\Z")
_LINK_URI = re.compile(r"sgnl://linkdevice\?[A-Za-z0-9%=&._~+/-]{10,1024}\Z")
QR_PREFIX = "data:image/svg+xml;base64,"
_QR = re.compile(r"data:image/svg\+xml;base64,[A-Za-z0-9+/]+={0,2}\Z")
_PHONE_HINT = re.compile(r"Signal number ending in [0-9]{4}\Z")


class PairingError(RuntimeError):
    """A safe failure at the worker boundary."""


def normalize_phone(value):
    """Return a strict E.164 phone number."""
    if not isinstance(value, str):
        raise PairingError("phone_number_invalid")
    phone = value.strip().replace(" ", "").replace("-", "")
    if not _PHONE.fullmatch(phone):
        raise PairingError("phone_number_invalid")
    return phone


def valid_link_qr(value):
    return isinstance(value, str) and len(value) <= MAX_QR_BYTES and bool(_QR.fullmatch(value))


def phone_hint(account):
    number = (account or {}).get("number")
    if isinstance(number, str) and _PHONE.fullmatch(number):
        return f"Signal number ending in {number[-4:]}"
    return "Linked account"


def link_command(config_dir):
    return [signal_backend.SIGNAL_CLI, "--config", str(config_dir), "link", "-n", DEVICE_NAME]


def render_qr(uri, *, run=subprocess.run):
    """Encode the single-use link URI as an SVG data URI; the URI itself is never returned."""
    if not isinstance(uri, str) or not _LINK_URI.fullmatch(uri):
        raise PairingError("link_uri_invalid")
    result = run(
        ["qrencode", "-t", "SVG", "-o", "-", "-m", "2", "-s", "6", uri],
        capture_output=True,
        timeout=10,
    )
    if result.returncode != 0 or not result.stdout.lstrip().startswith((b"<?xml", b"<svg")):
        raise PairingError("qr_render_failed")
    encoded = QR_PREFIX + base64.b64encode(result.stdout).decode("ascii")
    if not valid_link_qr(encoded):
        raise PairingError("qr_render_failed")
    return encoded


def _environment():
    return {
        "HOME": str(MESSAGEBOX_HOME),
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    }


class PairingEngine:
    """Serialize QR linking of this box as a Signal secondary device."""

    VERSION = 2

    def __init__(
        self,
        *,
        pairing_root=PAIRING_ROOT,
        config_dir=signal_backend.CONFIG_DIR,
        clock=time.time,
        popen=subprocess.Popen,
        run=subprocess.run,
        recipient_setup=None,
        account=None,
        chats=None,
        recover=True,
    ):
        self.root = Path(pairing_root)
        self.state_path = self.root / "state.json"
        self.config_dir = Path(config_dir)
        self.clock = clock
        self.popen = popen
        self.run = run
        self._account = account or (lambda: signal_backend.linked_account(str(self.config_dir)))
        self.recipients = recipient_setup or RecipientSetup()
        self.service = SignalRecipients(
            self.recipients, account=self._account, chats=chats, ready=lambda: True
        )
        self._lock = threading.RLock()
        self._process = None
        self._cancel_requested = False
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)
        if not self.state_path.exists():
            self._write_state(self._default_state())
        if recover:
            self._recover()
            try:
                self.recipients.ensure_voice_request()
            except RecipientError:
                pass

    def _default_state(self):
        return {
            "version": self.VERSION,
            "status": "idle",
            "pairing_code": None,
            "phone_hint": None,
            "eligible_count": 0,
            "safe_error": None,
            "attempt": 0,
            "updated_at": self.clock(),
        }

    def _load_state(self):
        try:
            document = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise PairingError("pairing_state_unavailable") from exc
        if not isinstance(document, dict) or set(document) != set(self._default_state()):
            raise PairingError("pairing_state_unavailable")
        if document["version"] != self.VERSION or document["status"] not in PUBLIC_STATUSES:
            raise PairingError("pairing_state_unavailable")
        if document["safe_error"] is not None and document["safe_error"] not in SAFE_ERRORS:
            raise PairingError("pairing_state_unavailable")
        code = document["pairing_code"]
        if (document["status"] == "code_pending") != (code is not None):
            raise PairingError("pairing_state_unavailable")
        if code is not None and not valid_link_qr(code):
            raise PairingError("pairing_state_unavailable")
        hint, count = document["phone_hint"], document["eligible_count"]
        if document["status"] == "ready":
            if (
                not isinstance(hint, str)
                or (hint != "Linked account" and not _PHONE_HINT.fullmatch(hint))
                or type(count) is not int
                or not 0 <= count <= MAX_ELIGIBLE_CONVERSATIONS
            ):
                raise PairingError("pairing_state_unavailable")
        elif hint is not None or count != 0:
            raise PairingError("pairing_state_unavailable")
        attempt, updated_at = document["attempt"], document["updated_at"]
        if type(attempt) is not int or attempt < 0:
            raise PairingError("pairing_state_unavailable")
        if type(updated_at) not in (int, float) or not math.isfinite(updated_at) or updated_at < 0:
            raise PairingError("pairing_state_unavailable")
        return document

    def _write_state(self, document):
        document = dict(document)
        document["updated_at"] = self.clock()
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(
                "w", encoding="utf-8", dir=self.root, prefix=".state-", delete=False
            ) as handle:
                temporary = Path(handle.name)
                os.chmod(temporary, 0o600)
                json.dump(document, handle, sort_keys=True, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.state_path)
            temporary = None
            directory = os.open(self.root, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    def _set_state(self, status, *, code=None, hint=None, eligible_count=0, error=None):
        state = self._load_state()
        state.update(
            status=status,
            pairing_code=code,
            phone_hint=hint,
            eligible_count=eligible_count,
            safe_error=error,
        )
        self._write_state(state)
        return self.public_state()

    def public_state(self):
        with self._lock:
            state = self._load_state()
            return {
                "status": state["status"],
                "pairing_code": state["pairing_code"] if state["status"] == "code_pending" else None,
                "phone_hint": state["phone_hint"] if state["status"] == "ready" else None,
                "eligible_count": state["eligible_count"] if state["status"] == "ready" else 0,
                "safe_error": state["safe_error"],
                "attempt": state["attempt"],
            }

    def _recover(self):
        """Reconcile the saved state with the account store after a restart."""
        with self._lock:
            state = self._load_state()
            account = self._account()
            if account is not None:
                if state["status"] != "ready":
                    self._set_state("ready", hint=phone_hint(account), eligible_count=0)
                return
            if state["status"] == "ready":
                self._set_state("idle")
            elif state["status"] in ACTIVE_STATUSES:
                self._set_state("expired", error="PAIRING_INTERRUPTED")

    def start(self):
        with self._lock:
            state = self._load_state()
            if state["status"] in ACTIVE_STATUSES:
                return self.public_state()
            if state["status"] == "ready":
                raise PairingError("unlink_current_account_first")
            if state["safe_error"] == "CLEANUP_FAILED":
                raise PairingError("cleanup_required")
            if self._account() is not None:
                return self._set_state("failed", error="STORE_CONFLICT")
            state.update(
                status="starting",
                pairing_code=None,
                phone_hint=None,
                eligible_count=0,
                safe_error=None,
                attempt=state["attempt"] + 1,
            )
            self._write_state(state)
            self._cancel_requested = False
            threading.Thread(target=self._pair, daemon=True).start()
            return self.public_state()

    def cancel(self):
        with self._lock:
            if self._load_state()["status"] not in ACTIVE_STATUSES:
                return self.public_state()
            self._cancel_requested = True
            process = self._process
            if process is not None and process.poll() is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except (OSError, ProcessLookupError):
                    process.terminate()
            return self.public_state()

    def _pair(self):
        process = None
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            process = self.popen(
                link_command(self.config_dir),
                env=_environment(),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                start_new_session=True,
            )
            with self._lock:
                self._process = process
            timer = threading.Timer(LINK_TIMEOUT_S, self._expire, args=(process,))
            timer.daemon = True
            timer.start()
            try:
                for line in process.stdout:
                    line = line.strip()
                    if line.startswith("sgnl://"):
                        code = render_qr(line, run=self.run)
                        with self._lock:
                            if not self._cancel_requested:
                                self._set_state("code_pending", code=code)
                returncode = process.wait()
            finally:
                timer.cancel()
            with self._lock:
                cancelled = self._cancel_requested
            if cancelled:
                with self._lock:
                    self._set_state("idle")
                return
            if returncode != 0 or self._account() is None:
                with self._lock:
                    self._set_state("expired", error="PAIRING_INTERRUPTED")
                return
            self._finish_link()
        except (OSError, PairingError, subprocess.SubprocessError):
            with self._lock:
                if self._cancel_requested:
                    self._set_state("idle")
                elif self._account() is not None:
                    self._set_state("failed", error="CONVERSATIONS_UNAVAILABLE")
                else:
                    self._set_state("failed", error="PAIRING_UNAVAILABLE")
        finally:
            # Never leave a link waiting for a scan after this attempt has ended.
            if process is not None and process.poll() is None:
                self._expire(process)
            with self._lock:
                if self._process is process:
                    self._process = None

    def _expire(self, process):
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
            except (OSError, ProcessLookupError):
                process.terminate()

    def _finish_link(self):
        """Fetch contacts and groups from the phone, then mark the link ready."""
        with self._lock:
            self._set_state("bootstrapping")
        base = [signal_backend.SIGNAL_CLI, "--config", str(self.config_dir)]
        for command in (
            [*base, "sendSyncRequest"],
            # Message contents are discarded; this only lets contact and group sync arrive.
            [*base, "receive", "-t", "20", "--ignore-attachments"],
        ):
            self.run(command, env=_environment(), capture_output=True, timeout=SYNC_TIMEOUT_S)
        with self._lock:
            self._set_state("verifying")
        account = self._account()
        if account is None:
            raise PairingError("account_missing")
        try:
            count = len(self.service._chats())
        except signal_backend.SignalError as exc:
            raise PairingError("conversation_list_failed") from exc
        with self._lock:
            self._set_state(
                "ready",
                hint=phone_hint(account),
                eligible_count=min(count, MAX_ELIGIBLE_CONVERSATIONS),
            )

    def _remove_account(self):
        if self.config_dir.exists():
            shutil.rmtree(self.config_dir)
        self.config_dir.mkdir(parents=True, mode=0o700)

    def unlink(self):
        with self._lock:
            if self._load_state()["status"] != "ready":
                raise PairingError("signal_not_ready")
            try:
                if self.recipients.public_state()["default"] is not None:
                    raise PairingError("recipient_setup_started")
            except RecipientError as exc:
                raise PairingError("recipient_state_failed") from exc
            try:
                self._remove_account()
            except OSError:
                return self._set_state("failed", error="UNLINK_FAILED")
            return self._set_state("idle")

    def relink(self):
        """Forget the linked account and every account-scoped route and setup proof.

        The phone keeps listing the old device until it is removed under
        Signal > Settings > Linked devices.
        """
        with self._lock:
            state = self._load_state()
            retry_cleanup = state["status"] == "failed" and state["safe_error"] == "CLEANUP_FAILED"
            if state["status"] != "ready" and not retry_cleanup:
                raise PairingError("signal_not_ready")
            try:
                self._remove_account()
                self.recipients.reset_for_relink()
            except (OSError, RecipientError) as exc:
                self._set_state("failed", error="CLEANUP_FAILED")
                raise PairingError("cleanup_required") from exc
            return self._set_state("idle")

    def _require_ready(self):
        if self._load_state()["status"] != "ready":
            raise PairingError("signal_not_ready")

    def _recipient_call(self, name, *args, **kwargs):
        self._require_ready()
        try:
            return getattr(self.service, name)(*args, **kwargs)
        except RecipientError as exc:
            raise PairingError(str(exc)) from exc

    def recipient_state(self):
        return self._recipient_call("recipient_state")

    def activity_state(self):
        return self.service.activity_state()

    def recipient_list(self, *, refresh=False):
        return self._recipient_call("recipient_list", refresh=refresh)

    def recipient_defer(self):
        return self._recipient_call("recipient_defer")

    def recipient_select(self, token):
        return self._recipient_call("recipient_select", token)

    def recipient_select_phone(self, phone, name=None):
        return self._recipient_call("recipient_select_phone", normalize_phone(phone), name)

    def recipient_add(self, token):
        return self._recipient_call("recipient_add", token)

    def recipient_add_phone(self, phone, name=None):
        return self._recipient_call("recipient_add_phone", normalize_phone(phone), name)

    def recipient_remove(self, token):
        return self._recipient_call("recipient_remove", token)

    def recipient_default(self, token):
        return self._recipient_call("recipient_default", token)

    def recipient_rename(self, token, name):
        return self._recipient_call("recipient_rename", token, name)


class SignalPairingClient:
    """Small request/response client used by the unprivileged web portal."""

    def __init__(self, socket_path=SOCKET_PATH, *, timeout=5):
        self.socket_path = socket_path
        self.timeout = timeout

    def _request(self, document, *, timeout=None):
        encoded = json.dumps(document, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(encoded) > MAX_REQUEST_BYTES:
            raise PairingError("pairing_request_too_large")
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            connection.settimeout(self.timeout if timeout is None else timeout)
            connection.connect(self.socket_path)
            connection.sendall(encoded)
            response = bytearray()
            while b"\n" not in response:
                chunk = connection.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)
                if len(response) > MAX_RESPONSE_BYTES:
                    raise PairingError("pairing_response_too_large")
        try:
            result = json.loads(bytes(response).split(b"\n", 1)[0])
        except (ValueError, json.JSONDecodeError) as exc:
            raise PairingError("pairing_response_invalid") from exc
        if not isinstance(result, dict):
            raise PairingError("pairing_response_invalid")
        if result.get("ok") is not True:
            raise PairingError(str(result.get("error") or "pairing_worker_failed"))
        state = result.get("state")
        if not isinstance(state, dict):
            raise PairingError("pairing_response_invalid")
        return state

    def status(self):
        return self._request({"action": "status"})

    def start(self):
        return self._request({"action": "start"})

    def cancel(self):
        return self._request({"action": "cancel"}, timeout=25)

    def unlink(self):
        return self._request(
            {"action": "unlink"}, timeout=ACCOUNT_CLEANUP_CLIENT_TIMEOUT
        )

    def relink(self):
        return self._request(
            {"action": "relink"}, timeout=ACCOUNT_CLEANUP_CLIENT_TIMEOUT
        )

    def recipient_state(self):
        return self._request({"action": "recipient_state"})

    def activity_state(self):
        return self._request({"action": "activity_state"})

    def recipient_list(self, *, refresh=False):
        return self._request(
            {"action": "recipient_list", "refresh": bool(refresh)},
            timeout=35 if refresh else None,
        )

    def recipient_defer(self):
        return self._request({"action": "recipient_defer"})

    def recipient_select(self, token):
        return self._request({"action": "recipient_select", "token": token})

    def recipient_select_phone(self, phone, name=None):
        return self._request(
            {
                "action": "recipient_select_phone",
                "phone": normalize_phone(phone),
                "name": name or "",
            }
        )

    def recipient_add(self, token):
        return self._request({"action": "recipient_add", "token": token})

    def recipient_add_phone(self, phone, name=None):
        return self._request(
            {
                "action": "recipient_add_phone",
                "phone": normalize_phone(phone),
                "name": name or "",
            }
        )

    def recipient_remove(self, token):
        return self._request({"action": "recipient_remove", "token": token})

    def recipient_default(self, token):
        return self._request({"action": "recipient_default", "token": token})

    def recipient_rename(self, token, name):
        return self._request(
            {"action": "recipient_rename", "token": token, "name": name}
        )


class _PairingHandler(socketserver.StreamRequestHandler):
    def handle(self):
        raw = self.rfile.readline(MAX_REQUEST_BYTES + 1)
        if len(raw) > MAX_REQUEST_BYTES:
            return self._respond({"ok": False, "error": "request_too_large"})
        try:
            request = json.loads(raw)
            if not isinstance(request, dict):
                raise ValueError
            action = request.get("action")
            if action == "status" and set(request) == {"action"}:
                state = self.server.engine.public_state()
            elif action == "start" and set(request) == {"action"}:
                state = self.server.engine.start()
            elif action == "cancel" and set(request) == {"action"}:
                state = self.server.engine.cancel()
            elif action == "unlink" and set(request) == {"action"}:
                state = self.server.engine.unlink()
            elif action == "relink" and set(request) == {"action"}:
                state = self.server.engine.relink()
            elif action == "recipient_state" and set(request) == {"action"}:
                state = self.server.engine.recipient_state()
            elif action == "activity_state" and set(request) == {"action"}:
                state = self.server.engine.activity_state()
            elif action == "recipient_list" and set(request) == {"action", "refresh"}:
                if not isinstance(request["refresh"], bool):
                    raise PairingError("invalid_action")
                state = self.server.engine.recipient_list(refresh=request["refresh"])
            elif action == "recipient_defer" and set(request) == {"action"}:
                state = self.server.engine.recipient_defer()
            elif action == "recipient_select" and set(request) == {"action", "token"}:
                state = self.server.engine.recipient_select(request["token"])
            elif action == "recipient_select_phone" and set(request) == {
                "action", "phone", "name"
            }:
                state = self.server.engine.recipient_select_phone(
                    request["phone"], request["name"]
                )
            elif action == "recipient_add" and set(request) == {"action", "token"}:
                state = self.server.engine.recipient_add(request["token"])
            elif action == "recipient_add_phone" and set(request) == {
                "action", "phone", "name"
            }:
                state = self.server.engine.recipient_add_phone(
                    request["phone"], request["name"]
                )
            elif action == "recipient_remove" and set(request) == {"action", "token"}:
                state = self.server.engine.recipient_remove(request["token"])
            elif action == "recipient_default" and set(request) == {"action", "token"}:
                state = self.server.engine.recipient_default(request["token"])
            elif action == "recipient_rename" and set(request) == {
                "action", "token", "name"
            }:
                state = self.server.engine.recipient_rename(
                    request["token"], request["name"]
                )
            else:
                raise PairingError("invalid_action")
            return self._respond({"ok": True, "state": state})
        except PairingError as exc:
            error = str(exc)
            if error not in {
                "phone_number_invalid",
                "pairing_already_in_progress",
                "unlink_current_account_first",
                "signal_not_ready",
                "recipient_setup_started",
                "recipient_matches_linked_account",
                "recipient name is invalid",
                "that phone number is not on Signal",
            }:
                error = "pairing_request_failed"
            return self._respond({"ok": False, "error": error})
        except (OSError, ValueError, json.JSONDecodeError):
            return self._respond({"ok": False, "error": "pairing_request_failed"})

    def _respond(self, document):
        self.wfile.write(
            json.dumps(document, separators=(",", ":")).encode("utf-8") + b"\n"
        )


class _PairingServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def __init__(self, path, engine):
        self.engine = engine
        super().__init__(path, _PairingHandler)


def serve(socket_path=SOCKET_PATH):
    socket_path = Path(socket_path)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.is_symlink():
        raise PairingError("symlinked_socket_rejected")
    socket_path.unlink(missing_ok=True)
    server = _PairingServer(str(socket_path), PairingEngine())
    os.chmod(socket_path, 0o660)
    group_name = os.environ.get("MSGBOX_PAIRING_SOCKET_GROUP", "messagebox-onboarding")
    os.chown(socket_path, -1, grp.getgrnam(group_name).gr_gid)
    try:
        server.serve_forever(poll_interval=0.25)
    finally:
        server.server_close()
        socket_path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Button Box Signal linking worker")
    parser.add_argument("--serve", action="store_true")
    arguments = parser.parse_args(argv)
    if not arguments.serve:
        parser.error("--serve is required")
    serve()


if __name__ == "__main__":
    main()
