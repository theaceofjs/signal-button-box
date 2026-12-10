# Developer onboarding

## Consumer and developer boundaries

Consumer setup verifies Wi-Fi and messaging, selects an initial default
recipient, proves one received-and-replied voice exchange, and then exposes a
recipient manager where the default can be changed, optionally pairs NFC tags,
and then activates the normal runtime. Zero, partial, or full tag coverage is
valid.
During the proof it starts only the scoped setup sync, poller, and guided
button target; the normal `messagebox.target` remains gated. Consumer completion
enables button, sync, poller, NFC reader, and the canonical dashboard. With no
card mappings, NFC cannot affect the default-recipient route.

`messagebox-dev-onboard` is an independent prototype workflow. It links
Signal as a secondary device by QR code, configures contacts and the dashboard,
tests hardware, and can start
runtime services; it does not configure Wi-Fi. Development devices may use a
valid lowercase ID instead of the numbered shipping hostname defined in
[Installation](installation.md).

## Internet access for a fresh card

A fresh Pi needs temporary Wi-Fi, routed Ethernet, or macOS Internet Sharing
during setup. For a direct cable from a Mac, open **System Settings > General >
Sharing > Internet Sharing**, share Wi-Fi to the USB Ethernet adapter, and turn
sharing on. Reconnect the cable or reboot the Pi to request a DHCP lease.

Provision from the repository root on the development computer:

```sh
./scripts/provision.sh admin@button-box-001.local
```

Provisioning refuses to connect to the Pi if any required prompt is absent.
This keeps a clean card from reaching recipient onboarding with an unusable
button service. Pass `--guided-prompts DIR` to test an alternate licensed set.

Use the Pi's `.local` hostname instead of assuming a fixed address. Turn
Internet Sharing off before testing consumer Wi-Fi onboarding.

## Reprovision a test box

On a disposable test box reachable over SSH, run:

```sh
./scripts/dev/reprovision.sh admin@button-box-001.local
```

The helper requires confirmation. It preserves the operating system, packages,
users, NetworkManager profiles, contacts, incoming queue, and hardware
configuration. It deletes generated onboarding credentials and state, the linked
Signal account, and pending outbound recordings so they cannot be sent through
a newly linked account. Afterwards remove the old "Button Box" entry from
Signal > Settings > Linked devices on the phone. It is not a clean-card installation test.

## Reset consumer Wi-Fi

Follow [Installation](installation.md) for first-time initialization and
manufacturer handoff. To return an initialized test Pi to onboarding mode, run:

```sh
sudo messageboxctl reset-wifi
```

`reset-wifi` deletes every saved infrastructure Wi-Fi profile, stops runtime
services, resets onboarding state, enables onboarding for future boots, and
starts the setup hotspot. It does not delete contacts or queued incoming
messages.

## Standalone developer flow

Run locally as a non-root sudo-capable administrator:

```sh
messagebox-dev-onboard
```

Or run it remotely:

```sh
ssh -t admin@button-box-001.local messagebox-dev-onboard
```

The flow stops Button Box services before configuration and testing. If it
exits early, they may remain stopped. Signal people and groups are listed with
their exact IDs. To list them again later (the `sync` service must be running):

```sh
messagebox-contact chats
```

Use the exact ID shown. A person is their Signal account ID (a UUID such as
`11111111-2222-4333-8444-555555555555`); a group is `group:` followed by its
base64 ID. Phone numbers are never stored as IDs.

## Contacts and routing

These examples use a synthetic group ID:

```sh
messagebox-contact add "Family" group:RkFNSUxZRkFNSUxZRkFNSUxZRkFNSUxZRkFNSUxZRkE=
messagebox-contact enroll group:RkFNSUxZRkFNSUxZRkFNSUxZRkFNSUxZRkFNSUxZRkE=
messagebox-contact list
messagebox-contact remove group:RkFNSUxZRkFNSUxZRkFNSUxZRkFNSUxZRkFNSUxZRkE=
```

`add` arms enrollment for the first NFC card for five minutes. Both
`messagebox-nfc.service` and `messagebox-button.service` must be active, with
`MSGBOX_NFC_DETECTION_BEEP` enabled. Use `--no-card` only when deliberately
adding a contact without a card:

```sh
messagebox-contact add "Direct example" 11111111-2222-4333-8444-555555555555 --no-card
```

The contact store has an explicit default recipient. With no valid card
selection, standalone recordings route to that default. A recognized card can
override it within the selection window (30 seconds by default). A missing
default or an unknown or invalid card state blocks rather than guessing or
rerouting. Replies to incoming messages always use the exact originating chat.

## Service control

`messageboxctl` wraps common systemd and journal operations. Run
`messageboxctl --help` for the full command list. Common commands are:

```sh
messageboxctl services
messageboxctl status
messageboxctl logs poller
messageboxctl logs onboarding
sudo messageboxctl restart
sudo messageboxctl enable button sync poller nfc
sudo messageboxctl disable dashboard
```

Service names are `button`, `sync`, `poller`, `dashboard`, and `nfc`. Consumer
voice proof uses `messagebox-onboarding-voice.target` and
`messagebox-onboarding-button.service`; they are not operator-selectable runtime
services. Tag pairing uses `messagebox-onboarding-nfc.service`, not the normal
runtime NFC daemon.

## Hardware and dashboard

The hardware test checks network access, speaker, microphone, LED, button,
PN532/card detection, and that Signal is installed and linked. It does not send a message or
display NFC IDs. Run it directly only in an interactive terminal as the
`messagebox` service user:

```sh
sudo -u messagebox -H /opt/messagebox/dev/hardware-test.sh
```

The dashboard has no login. Prefer binding `MSGBOX_DASH_BIND` to the Pi's
Tailscale IPv4 address. Binding to `0.0.0.0` exposes it on every connected
network; use that setting only on a trusted network. An empty bind keeps the
dashboard unavailable.

## Keyboard stand-in for the button

On a development box without the arcade button, one USB keyboard key can act
as the button. Holding and releasing the key behaves like holding and
releasing the switch. The LED, NFC, and setup reset button still use GPIO, and
the hardware test still checks GPIO 17.

```sh
ls /dev/input/by-id/                      # find the *-event-kbd entry
sudoedit /etc/messagebox/env              # set MSGBOX_BUTTON_INPUT to that path
sudo systemctl edit messagebox-button.service
#   [Service]
#   SupplementaryGroups=input
sudo systemctl restart messagebox-button.service
```

`MSGBOX_BUTTON_KEY` selects the Linux key code (default 57, Space). The button
service grabs that keyboard exclusively, so it no longer types into the console
while the service runs. Unplugging it reads as a release, like an open switch,
and the service reconnects when it returns. A wrong path or missing `input`
group stops the service at startup. Do not add the `input` group on a consumer
box. During guided setup, add the same drop-in to
`messagebox-onboarding-button.service`.
