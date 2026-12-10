#!/bin/sh
# Standalone developer workflow for configuring an installed prototype.
# Installed command: messagebox-dev-onboard
set -eu

ENV_FILE=/etc/messagebox/env
ENV_EXAMPLE=/etc/messagebox/env.example
SIGNAL_CONFIG=/var/lib/messagebox/signal-cli
SIGNAL_BIN=/usr/local/bin/signal-cli
MESSAGEBOXCTL=/usr/local/bin/messageboxctl
CONTACT=/usr/local/bin/messagebox-contact
HARDWARE_TEST=/opt/messagebox/dev/hardware-test.sh

usage() {
  cat <<'EOF'
Usage: messagebox-dev-onboard

Standalone dev workflow. Links Signal as a secondary device, configures the
prototype, tests its hardware, and optionally enables and starts its services.

This script does not configure Wi-Fi and is not a continuation of the consumer
web onboarding flow.
EOF
}

die() {
  echo "error: $1" >&2
  exit 1
}

confirm() {
  prompt=$1
  default=${2:-yes}
  while true; do
    if [ "$default" = "yes" ]; then
      printf '%s [Y/n] ' "$prompt"
    else
      printf '%s [y/N] ' "$prompt"
    fi
    IFS= read -r answer || exit 1
    case "$answer" in
      "") [ "$default" = "yes" ] && return 0 || return 1 ;;
      y|Y|yes|YES|Yes) return 0 ;;
      n|N|no|NO|No) return 1 ;;
      *) echo "Please answer yes or no." ;;
    esac
  done
}

run_signal() {
  sudo -u messagebox -H "$SIGNAL_BIN" --config "$SIGNAL_CONFIG" "$@"
}

run_python() {
  sudo -u messagebox -H env PYTHONPATH=/opt/messagebox /usr/bin/python3 "$@"
}

run_contact() {
  sudo -u messagebox -H "$CONTACT" "$@"
}

signal_linked() {
  run_python -c 'import sys
from messagebox.signal_backend import linked_account
sys.exit(0 if linked_account() else 1)'
}

link_signal() {
  LINK_OUTPUT=$(mktemp)
  # The link URI is single-use; it is shown only as a QR code.
  run_signal link -n "Button Box $(hostname)" >"$LINK_OUTPUT" 2>&1 &
  LINK_PID=$!
  URI=""
  for _ in $(seq 1 60); do
    URI=$(grep -m1 '^sgnl://' "$LINK_OUTPUT" || true)
    [ -n "$URI" ] && break
    kill -0 "$LINK_PID" 2>/dev/null || break
    sleep 1
  done
  if [ -z "$URI" ]; then
    kill "$LINK_PID" 2>/dev/null || true
    rm -f "$LINK_OUTPUT"
    die "signal-cli did not produce a link code"
  fi
  printf '%s\n' "$URI" | qrencode -t ansiutf8
  echo "On your phone: Signal > Settings > Linked devices > Link new device, then scan this code."
  if ! wait "$LINK_PID"; then
    rm -f "$LINK_OUTPUT"
    die "Signal linking did not complete"
  fi
  rm -f "$LINK_OUTPUT"
  echo "Fetching contacts and groups from your phone..."
  run_signal sendSyncRequest >/dev/null 2>&1 || true
  # Message contents are discarded; this only lets contact and group sync arrive.
  run_signal receive -t 20 --ignore-attachments >/dev/null 2>&1 || true
}

wait_for_signal_daemon() {
  sudo systemctl start messagebox-sync.service
  for _ in $(seq 1 90); do
    if run_python -c 'import sys
from messagebox.signal_backend import daemon_ready
sys.exit(0 if daemon_ready() else 1)'; then
      return 0
    fi
    sleep 1
  done
  die "the Signal daemon did not start; check: journalctl -u messagebox-sync.service"
}

set_env_value() {
  key=$1
  value=$2
  temporary=$(mktemp)
  # sudo grants awk read access; the redirect intentionally writes our temp file.
  # shellcheck disable=SC2024
  if ! sudo awk -v key="$key" -v value="$value" '
    BEGIN { updated = 0 }
    $0 ~ "^" key "=" { print key "=" value; updated = 1; next }
    { print }
    END { if (!updated) print key "=" value }
  ' "$ENV_FILE" >"$temporary"; then
    rm -f "$temporary"
    die "could not update $ENV_FILE"
  fi
  sudo install -o root -g messagebox -m 0640 "$temporary" "$ENV_FILE"
  rm -f "$temporary"
}

validate_bind_address() {
  case "$1" in
    ""|::|*[!A-Za-z0-9._:-]*)
      die "dashboard bind address must be one address without whitespace or shell syntax"
      ;;
  esac
}

finish_instructions() {
  printf '%s\n' \
    '' \
    'Onboarding finished.' \
    'To list Signal people and groups with their IDs:' \
    '  messagebox-contact chats' \
    'To add a second contact and enroll its card:' \
    '  messagebox-contact add LABEL CHAT_ID' \
    'To enroll a spare card for an existing contact:' \
    '  messagebox-contact enroll CHAT_ID'
}

case "${1:-}" in
  -h|--help) usage; exit 0 ;;
  "") ;;
  *) usage >&2; exit 2 ;;
esac

[ -t 0 ] && [ -t 1 ] || die "onboarding requires an interactive terminal"
[ "$(id -u)" -ne 0 ] || die "run as a sudo-capable administrator, not root"
sudo test -f "$ENV_EXAMPLE" || die "installation is incomplete; missing $ENV_EXAMPLE"
for path in \
  "$SIGNAL_BIN" \
  /usr/bin/qrencode \
  "$MESSAGEBOXCTL" \
  "$CONTACT" \
  "$HARDWARE_TEST" \
  /opt/messagebox/venv-nfc/bin/python \
  /etc/systemd/system/messagebox-nfc.service; do
  [ -e "$path" ] || die "installation is incomplete; missing $path"
done
if ! sudo test -f "$ENV_FILE"; then
  sudo install -o root -g messagebox -m 0640 "$ENV_EXAMPLE" "$ENV_FILE"
fi

# Ghostty's terminfo is not present on a default Raspberry Pi OS image.
case "${TERM:-}" in
  ""|xterm-ghostty) TERM=xterm-256color; export TERM ;;
esac

# Stop every unit so authentication, configuration, and hardware tests have exclusive use.
sudo "$MESSAGEBOXCTL" stop

echo ""
echo "1. Link Signal"
if signal_linked; then
  echo "Signal is already linked."
else
  link_signal
  signal_linked || die "Signal linking did not complete"
  echo "Signal is linked."
fi

echo ""
echo "2. Configure Button Box"
wait_for_signal_daemon
CONTACT_COUNT=$(run_contact count)
case "$CONTACT_COUNT" in
  *[!0-9]*|"") die "contact count returned an invalid result" ;;
esac
if [ "$CONTACT_COUNT" -eq 0 ]; then
  echo "Signal people and groups are shown below with their exact IDs."
  run_contact chats || die "could not list Signal chats"
  printf 'Label for the first contact (for example, Family): '
  IFS= read -r CONTACT_LABEL || exit 1
  [ -n "$CONTACT_LABEL" ] || die "contact label cannot be blank"
  printf 'Exact ID shown above (a Signal ID or group:...): '
  IFS= read -r CONTACT_ID || exit 1
  run_contact add "$CONTACT_LABEL" "$CONTACT_ID" --no-card ||
    die "could not add the first contact"
else
  echo "Existing contacts:"
  run_contact list
fi
sudo systemctl stop messagebox-sync.service

if confirm "Enable the private dashboard on this device?" yes; then
  DASHBOARD=1
  TAILSCALE_IP=""
  if command -v tailscale >/dev/null 2>&1; then
    CANDIDATE=$(tailscale ip -4 2>/dev/null || true)
    case "$CANDIDATE" in
      ""|0.0.0.0|*[!0-9.]*) ;;
      *) TAILSCALE_IP=$CANDIDATE ;;
    esac
  fi
  if [ -n "$TAILSCALE_IP" ]; then
    echo "Detected Tailscale address: $TAILSCALE_IP"
    printf 'Dashboard bind address [%s] (use 0.0.0.0 for LAN access): ' "$TAILSCALE_IP"
    IFS= read -r DASH_BIND || exit 1
    DASH_BIND=${DASH_BIND:-$TAILSCALE_IP}
  else
    printf 'Dashboard bind address [0.0.0.0 for LAN access]: '
    IFS= read -r DASH_BIND || exit 1
    DASH_BIND=${DASH_BIND:-0.0.0.0}
  fi
  validate_bind_address "$DASH_BIND"
  if [ "$DASH_BIND" = 0.0.0.0 ]; then
    echo "Warning: the dashboard has no login and will be reachable on every connected network."
  fi
  set_env_value MSGBOX_DASH_BIND "$DASH_BIND"
else
  DASHBOARD=0
  set_env_value MSGBOX_DASH_BIND ""
fi

echo ""
echo "3. Test hardware"
HARDWARE_OVERRIDE=0
if confirm "Run the interactive hardware test now?" yes; then
  if ! sudo -u messagebox -H "$HARDWARE_TEST"; then
    printf '%s\n' \
      '' \
      'One or more hardware checks failed.' \
      'Signal and contact configuration were saved, but failed hardware may prevent services from starting.'
    if confirm "Continue and allow service startup despite failed hardware checks?" no; then
      HARDWARE_OVERRIDE=1
    else
      echo "Services were left stopped. Connect the missing hardware and rerun messagebox-dev-onboard."
      finish_instructions
      exit 0
    fi
  fi
fi

echo ""
echo "4. Start Button Box"
if [ "$HARDWARE_OVERRIDE" -ne 1 ] &&
   ! confirm "Enable the selected services and start Button Box?" yes; then
  echo "Services were not enabled or started."
  finish_instructions
  exit 0
fi

SELECTED="button sync poller"
if [ "$DASHBOARD" -eq 1 ]; then
  SELECTED="$SELECTED dashboard"
else
  sudo "$MESSAGEBOXCTL" disable dashboard
fi
# The NFC reader is optional: with no enrolled cards, recordings use the default.
if confirm "Is an NFC reader (PN532) fitted? Answer no to run without NFC" yes; then
  SELECTED="$SELECTED nfc"
else
  sudo "$MESSAGEBOXCTL" disable nfc
fi
# shellcheck disable=SC2086
sudo "$MESSAGEBOXCTL" enable $SELECTED
sudo "$MESSAGEBOXCTL" start
sleep 2

FAILED_UNITS=""
for service in $SELECTED; do
  case "$service" in
    dashboard) unit=messagebox-dash.service ;;
    *) unit=messagebox-$service.service ;;
  esac
  if ! systemctl is-active --quiet "$unit"; then
    FAILED_UNITS="$FAILED_UNITS $unit"
  fi
done
if [ -n "$FAILED_UNITS" ]; then
  "$MESSAGEBOXCTL" status
  # shellcheck disable=SC2086
  sudo "$MESSAGEBOXCTL" disable $SELECTED
  die "services failed to start:$FAILED_UNITS"
fi
"$MESSAGEBOXCTL" services
finish_instructions
