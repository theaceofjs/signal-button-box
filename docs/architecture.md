# Architecture

Button Box runs as separate systemd services with constrained users and
permissions. Runtime services use the `messagebox` account, while the web
onboarding service uses `messagebox-onboarding`. systemd limits filesystem,
device, and capability access. Wi-Fi management and reset operations retain the
root access they require.

## Runtime services

`messagebox.target` groups the enabled runtime services:

| Unit | Role |
| --- | --- |
| `messagebox-button.service` | Record, play, and send voice messages |
| `messagebox-poller.service` | Receive from Signal: queue voice notes and ordinary video soundtracks from configured contacts, and record played receipts |
| `messagebox-sync.service` | Run the signal-cli daemon for the linked Signal account |
| `messagebox-nfc.service` | Read recipient cards and maintain NFC selection state |
| `messagebox-dash.service` | Serve the canonical household dashboard on the Wi-Fi interface |

One exact default recipient is stored with the private contact allow-list. A
recognized NFC selection has first priority for a standalone recording. With no
card and no claimed inbound message, the exact sender of the newest message
played within the last hour is preferred in both recording modes. An active
replay remains the newest played message even while the dashboard hides it in
the queue, in-flight, hold, or trash state. If that newest fresh route is invalid
or no longer allowed, recording fails closed; it never selects an older sender
or the default. The explicit default is used only when played history is absent
or expired. Unknown-card state and stale or missing NFC reader health also fail
closed before recent-sender routing.

`messagebox-sync.service` runs signal-cli as a linked (secondary) device of a
Signal account and serves JSON-RPC on `/run/messagebox-signal/socket`. The
button, receiver, dashboard and contact command each open short connections for
sends, reactions, typing indicators and contact discovery
(`messagebox/signal_backend.py`). The daemon runs in manual receive mode, so
Signal keeps messages queued on its server until the receiver subscribes, and
with `--no-receive-stdout`, so message contents never reach the journal.
signal-cli has no request for its own account in single-account mode; the
linked account is read from its `data/accounts.json` index.

Stored recipients are exact Signal IDs: a person's account ID (ACI UUID) or
`group:<base64 group id>`. Phone numbers are never stored as IDs; a typed
number is resolved once through Signal. Anything else fails validation, so
sends, replies and authorization never fall back to another recipient.

A send counts as delivered only when signal-cli reports at least one
recipient accepted it; its timestamp is the message identity used for played
receipts. When no recipient accepts it (for example, an unregistered account),
signal-cli answers with an error carrying the per-recipient results, reported as
`not_delivered`. Guided sends persist `sending` before crossing that boundary, so a
crash leaves an uncertain job for review, never an automatic duplicate.

The receiver accepts attachments whose content type is `audio/*` or `video/*`
from a configured chat, sent after the contact was added. It converts the first
audio track to the same mono 48 kHz WAV queue format and retains the exact
originating chat, sender and timestamp in the existing private routing sidecar.
Ordinary videos are bounded by `MSGBOX_VIDEO_MAX_BYTES` and
`MSGBOX_VIDEO_MAX_DURATION_S`. signal-cli has already downloaded the file, so
only local conversion can fail transiently; it is retried a bounded number of
times. Invalid media or a configured-limit rejection is recorded and skipped so
later messages continue in order. Because a linked device receives everything
the account receives, every attachment that is not queued is deleted when its
message is seen, and a periodic sweep removes anything older than an hour.

Signal "viewed" receipts arrive on the same stream and replace the WhatsApp
played-receipt webhook that the earlier wacli backend used. A direct message counts as played only when its own
recipient sends the receipt; group receipts count for any listener. The 🎧
reaction after playback is kept. Signal has no "recording audio" indicator, so
recording shows as typing.

The account the box links to may have no phone number (Signal's paid
"Signal Login" sign-up); it is then identified only by its account ID.
`tests/fixtures/signal/` holds redacted daemon output recorded on a Pi 4B with
signal-cli 0.14.10 linked to such an account (2026-11-18). There, incoming voice
notes arrived as AAC (44.1 kHz mono) and the daemon used about 160 MB at
startup and 250 MB after a short send and receive session, under its 256 MB
Java heap cap.

A fresh valid NFC selection reserves the next button interaction for a new
outbound message before any unread incoming message is claimed. The incoming
queue stays intact for the following ordinary press. The selection is one-shot
and expires when that recording interaction completes or is abandoned. In
hold-to-record mode, releasing before the hold threshold cancels the selected
recording intent without playing the queue or saving a silent recording.

After successful playback, the private WAV and routing sidecar move into
`queue/.played`. The dashboard shows up to 20 metadata records from the last 14
days, newest first. Playable media is further bounded to the 10 newest files and
128 MiB; a retained record whose media was pruned remains visible as
unavailable. Requeueing gives the retained item a fresh queue-order filename so
it follows messages already waiting, while its sidecar keeps the original
history identity and reply route. The sidecar is published before the WAV. A
locked history record names the actual replay file, so repeated or concurrent
requests cannot create duplicate playable entries and an interrupted
pre-publication attempt can be retried immediately. The same lock covers replay
scans, player claim/release/recovery, and dashboard hold/trash moves. Archiving
keeps the replay marker until the WAV move commits, so restart recovery cannot
lose the marker and publish a duplicate. History reads, audio access, and
requeue all enforce expiry without a polling service. Active replays remain part
of routing history even though the dashboard suppresses their duplicate Recently
played row. This covers voice notes and ordinary video soundtracks only; it does
not add circular video-note support.

After Signal accepts a voice message from the box, its WAV is hard-linked into
`outbox/.sent` with a sidecar holding the send time, flow and recipients, before
the outbox job is removed. A Blast keeps one recording listing every recipient
it reached. The dashboard's Recently sent list and `/audio/<token>?sent=1` use
the same bounds as played history (20 records, 14 days, 10 playable files,
128 MiB). Keeping the recording is best effort and never blocks, retries or
reroutes a send.

## Setup services

| Unit | Role |
| --- | --- |
| `comitup.service` | Use [Comitup](https://github.com/davesteele/comitup) to manage Wi-Fi and the setup hotspot through NetworkManager |
| `comitup-web.service` | Serve the setup portal on the setup hotspot |
| `messagebox-onboarding-home.service` | Serve the portal after Wi-Fi setup |
| `messagebox-signal-pairing.service` | Isolate Signal device linking and recipient discovery |
| `messagebox-onboarding-nfc.service` | Read tags and own private tag-first pairing state |
| `messagebox-onboarding-complete.path` | Watch for the content-free completion request |
| `messagebox-onboarding-complete.service` | Validate setup and perform the fixed runtime handoff |
| `messagebox-onboarding-voice.path` | Watch for the private fixed voice-proof request |
| `messagebox-onboarding-voice-gate.service` | Validate the request and default before activating hardware |
| `messagebox-onboarding-voice.target` | Run sync, polling, and the guided setup button without the normal runtime target |
| `messagebox-mode-reconcile.path` | Reconcile current process state after the onboarding marker changes or an interrupted transition |

Both setup portals use Gunicorn 23's `gthread` worker: one process, four request
threads and at most 64 accepted connections. Its selector waits for request
bytes before assigning a thread, so browsers' speculative empty connections
cannot occupy the application's request slots. The previous direct-to-browser
`sync` worker could wait on one empty socket and block unrelated pages and
state requests until that socket closed. Adding more sync workers only moved
that limit; it did not remove the blocking behavior.

The four request threads also let pages and state requests proceed while a
bounded Wi-Fi or pairing operation is waiting. Comitup proxy calls are
serialized inside the adapter; state and settings retain their file locks and
atomic writes. Ringtone preview uses the single process's nonblocking speaker
lock. Connectivity proof runs on state requests, not application construction,
so external network checks cannot prevent the HTML or static assets loading.
This is a private LAN/hotspot portal, not a public Internet endpoint.

## Boot-mode selection

The root-owned `/etc/messagebox-onboarding/enabled` marker is the only
persistent mode authority. At every manager start and daemon reload,
`messagebox-mode-generator` validates that marker without following links and
generates one ephemeral `multi-user.target` dependency: Comitup when the marker
contains the trusted setup value, or `messagebox.target` when the marker is
absent. An unsafe marker fails closed and selects neither mode. Neither
entrypoint is persistently enabled under `multi-user.target`.

Completion and intentional Wi-Fi reset share one transition lock. Each actor
records a transient reconciliation request before its first side effect, then
commits its mode with one atomic marker unlink or replacement. The reconciler
waits for the actor lock, reads the marker, stops the opposite entrypoint and
starts the selected entrypoint. It never deletes Wi-Fi profiles, rewrites
recipients, or repeats another transition side effect. The path watcher observes
only atomic marker creation and unlink, so unrelated onboarding configuration
writes cannot change process mode. Its `/run` request is consumed once
before convergence, so a command failure is bounded and a later actor or marker
event can request a fresh attempt.

During the voice proof, Comitup continues to own connectivity and the
setup portal while the shared sync and poller services run. The normal
`messagebox.target`, button, dashboard, and NFC services remain conflicted and
inactive.

Choosing the same default recipient is retry-safe. The private voice-proof
request is persisted before recipient setup publishes the `testing` state, so
an interrupted selection can be retried without choosing or routing to a
different recipient.

The NFC setup worker runs as `messagebox`, owns I2C and tone playback, and
offers only a group-restricted Unix socket to the isolated web portal. A read
tag UID is held privately for at most two minutes while the caregiver chooses
an opaque recipient token. Browser responses contain labels, kinds, default
state, counts, and progress only. Assignment reuses the contact store's atomic
one-tag/one-recipient transaction; tags are never written.

Skip or Done creates a fixed, content-free completion request. The root gate
validates the completed recipient state and default, enables the button, sync,
poller, canonical dashboard, and NFC reader under `messagebox.target`, removes
the setup gate, reloads the boot selector, stops
Comitup, restarts Avahi, and starts `messagebox.target`. Comitup publishes mDNS
records during setup; stopping it can remove the hostname's IPv4 record after
a collision with Avahi's own registration. Restarting Avahi after Comitup exits
republishes the local hostname for runtime. The restart must succeed before
runtime starts. A failed handoff restores the setup gate and requests Comitup
restart, preserving the completion request for retry.

`messagebox-wifi-reset.service` is a one-shot boot check for the physical Wi-Fi
reset gesture. The setup portal accesses Comitup through a restricted
D-Bus policy. NetworkManager and Avahi provide network management and local name
resolution.

Signal linking, recipient identities, message IDs, tag identifiers, and voice-proof
correlation remain behind a group-restricted Unix socket owned by the private
worker (`messagebox/onboarding/signal_pairing.py`). Linking runs `signal-cli
link`; the single-use `sgnl://` link never leaves the worker and reaches the
browser only as a QR code SVG rendered by `qrencode`. After the phone scans
it, the worker requests a contact sync and briefly receives (discarding message
contents) so contacts and groups arrive, then counts them. Before the Signal
daemon runs, discovery and phone lookups use the signal-cli command line
instead of the daemon socket. The browser receives only opaque recipient
tokens, labels, kinds, and content-free progress booleans. Labels are Signal
contact and group names. Exact Signal IDs, message IDs, and tag UIDs never
cross the worker boundary. Unlinking deletes the local account store; the phone
keeps listing the device until it is removed under Linked devices.
Same-origin manual-number mutations accept a strict international number. The
private worker converts it to the exact direct-chat identity and persists it in
the same contact allow-list. A manual first choice starts the normal voice
proof, while later manual additions do not replace the default unless the user
explicitly chooses **Make default** in the completed recipient manager. The
authoritative contact-store change takes effect immediately for no-card routing;
a valid mapped NFC card still overrides it.

A Blast card is mapped in the contact store's `blast_card_uids` list (schema
version 3; version 1 and 2 stores load unchanged and gain an empty list). A card
belongs to exactly one recipient or to Blast, never both. Presenting it selects
the synthetic `blast:all` target, which is never a Signal ID. The recording
becomes a single guided-outbox job for that target. Before sending anything,
the sender replaces it with one pending job per allowed recipient. Each child
job's ID derives from the parent ID and a hash of the recipient, so a split
repeated after a crash creates no duplicates. An unreadable contact store keeps
the Blast waiting rather than guessing, and an empty one marks it failed. A
Blast card is refused before recording starts when no recipient is allowed.
Each child sends, retries and reports on its own, so Activity shows one row per
recipient with its latest state.

## Canonical dashboard and settings

Setup and runtime serve the same mobile-first HTML, CSS, and JavaScript bundle.
The bundle uses Home, Setup, Settings, Activity, and Advanced routes. Setup is a
resumable task list; successful task boundaries remain in the existing atomic
setup, recipient, voice-proof, and NFC stores. Runtime enables the same
dashboard at port 80, bound specifically to `wlan0`'s current IPv4 address.
When optional remote support is provisioned, runtime also opens the same port
on loopback for private Tailscale Serve HTTPS proxying.

Caregiver behavior is stored in `/var/lib/messagebox-settings/settings.json`.
The document is versioned, validated, revision checked, locked, and replaced
atomically. A last-good snapshot is retained. The shared
`messagebox-settings` group and setgid data directory allow the restricted
setup and runtime accounts to use the same document without widening access to
the private Signal or recipient stores. The hardware loop snapshots settings
at a confirmed interaction boundary, so a browser save never interrupts active
playback, recording, or sending.

Each contact has its own arrival ringtone (`messagebox/contact_ringtones.py`),
stored in `/var/lib/messagebox/ringtones` under a hash of the chat ID so no
Signal identifier appears in a filename. The default is a piano chime
generated from the chat ID: a random but stable major-key melody of two 3- or
4-note phrases played three times, with the lamp flashing on each note. A caregiver can
upload an MP3 from the dashboard; ffmpeg converts it to a 30-second mono WAV
and it replaces the chime until reset. The button service generates any
missing chimes in the background at startup, and a fresh arrival rings the
newest sender's tone. If the sender is unknown or its tone cannot be prepared,
the box-wide ringtone from settings rings instead; this choice never affects
routing. Dashboard on-demand rings and previews still use the box-wide tone.

The dashboard deliberately has no login or physical confirmation. Anyone on
the household Wi-Fi, on the protected setup hotspot while setup is active, or
authorized to reach an optionally configured private tailnet origin can change
caregiver settings and play queued audio. The runtime listener binds to Wi-Fi
and, only when configured, loopback rather than every interface. The tailnet
path accepts one device-local MagicDNS hostname through the loopback proxy and
requires HTTPS same-origin mutations; Tailscale Funnel remains disabled. This
is an accepted household-device risk; do not publish port 80 through a router
or public tunnel. Browser queue operations use process-local opaque handles, so
queue filenames, raw NFC identifiers, and internal message identifiers do not
cross the browser boundary.

Wi-Fi changes cross a narrow root boundary through a private mode-0600 request
watched by `messagebox-wifi-change.path`. The root worker keeps the old
NetworkManager profile while it connects to the candidate and repeats the
association, address, route, DNS, and HTTPS proof. Only a proven candidate
replaces the old profile. A failed candidate restores and rechecks the old
profile; if that also fails, the worker reopens the protected setup hotspot.
The password is supplied to `nmcli --ask` over stdin and is never placed in a
process argument, response, status document, or log.

Shutdown and restart from the Advanced page use the same kind of boundary. The
dashboard writes a mode-0600 `power-request.json` in the settings directory,
and `messagebox-power.path` starts a root oneshot that deletes the request and
syncs the directory before running `systemctl poweroff` or `reboot`. A request
older than 60 seconds is discarded rather than acted on, so a request that
survives a power cut cannot shut the box down again at the next boot.
