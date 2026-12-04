---
name: kvm
description: A machine's BIOS/UEFI, boot menu or text console through a site's GL.iNet KVM (glkvm CLI) - firmware settings, a machine that won't boot or is off the network. Not the KVM's web UI.
---

# KVM console (glkvm)

A GL.iNet KVM shows and types into the machine its HDMI-in and USB-C are cabled to, from
power-on. `glkvm` drives it for agents. `glkvm daemon` (systemd user unit `glkvm` on nous)
holds each KVM's connections, so a command costs milliseconds once a device is warm.
Code: `~/hearth/src/glkvm` (Go). Devices: `~/.config/decent-angl/glkvm.toml` (chezmoi).

## Before typing anything

1. `glkvm list`: devices, the machine each one is cabled to (`attached_to`), the lease holder.
2. `glkvm screen DEVICE`: read the PNG it prints. Make sure it is the machine you expect.
3. `export GLKVM_LEASE=$(glkvm lease acquire DEVICE --owner "<agent>: <task>")`. Input
   without the device's lease fails. Another agent's lease fails with its owner and TTL;
   wait for it. Use `--force` only when Tucker says the holder is gone.
4. Take a screenshot after every step. Never send a sequence without seeing the result.
5. `glkvm lease release DEVICE` when done. Release and expiry let go of any held keys.

Text consoles are menus: one digit can reboot, reset or shut down a machine (the TrueNAS
console's 6, 9 and 10 do). Read the menu first. A reboot or power change needs Tucker's go-ahead,
the same as any other outage.

## Commands

```
glkvm [--json] list | info DEVICE | screen DEVICE [OUT.png] | wait-screen DEVICE [--timeout S]
glkvm lease acquire DEVICE --owner TEXT [--ttl S] [--force] | lease release DEVICE
glkvm key DEVICE KEY... [--delay-ms N]       press and release in order
glkvm combo DEVICE ControlLeft+AltLeft+Delete
glkvm type DEVICE TEXT                        ASCII only, no newline: send Enter with key
glkvm spam DEVICE KEY --seconds N [--until-change]
```

Keys are browser `KeyboardEvent.code` names (`Enter`, `Escape`, `Delete`, `F2`, `F10`,
`ArrowDown`, `KeyY`, `Digit1`); aliases `Ctrl`, `Alt`, `Shift`, `Del`, `Esc`, `Up`, `Down`.
A wrong name fails with a suggestion. Errors print a `next:` command. Exit codes: 2 usage or
bad input, 3 daemon not running (`systemctl --user start glkvm`), 4 unknown device, 5 no lease,
6 leased by someone else, 7 no HDMI signal, 8 certificate pin mismatch, 9 KVM unreachable or
login failed, 10 timeout.

## Entering BIOS setup

The KVM cannot press a power button (no ATX board). Take the lease, reboot the target through
its own OS or API, poll `glkvm --json info DEVICE` until `hdmi_signal` is false (the firmware
reset; about 8 s for vision), then `glkvm spam DEVICE Delete --seconds 50` (AMI firmware; many
others use F2) and `screen`. Don't use `--until-change` here: the OS shutdown text changes the
screen first. If the OS console comes back instead, the key was too late: try again. Vendors
hide settings in odd tabs (vision's are listed in its site page), so read every tab before
changing anything, and read the `Save & Exit` dialog before answering it.

## Devices and sites

| Device | KVM | Secret | Cabled to | Site page |
|---|---|---|---|---|
| elsie | `10.77.78.114`, switch port 6 | `glkvm-elsie` | vision | opnsense skill, `elsie.md` |

Moving a KVM to another machine: move HDMI-in and USB-C, update `attached_to` in
`glkvm.toml` (boilerplate), `glkvm reload`, then check with `screen`.

Adding a KVM:
1. Network to a switch port, its own power adapter, HDMI-in and USB-C to the target.
2. Tucker sets the password in its web UI and runs
   `op-secret add --scope general glkvm-<site> password` (user is always `admin`).
3. dnsmasq host entry in the site's infra range (opnsense skill, `sites.md`).
4. Add `[devices.<id>]` to `glkvm.toml` with host, `secret_item`, `tls_sha256`
   (`openssl s_client -connect IP:443 </dev/null | openssl x509 -noout -fingerprint -sha256`)
   and `attached_to`; apply, `glkvm reload`, then `glkvm info` and `screen`.
5. A row in this table and in the site page's inventory.

## Facts about the hardware

- GLKVM firmware, kvmd 4.82 (PiKVM API) on a Rockchip RV1126. Video is H.264 only.
- Self-signed certificate (CN localhost, dated 1970-1979): browsers warn. `glkvm` pins it; a
  factory reset or firmware update may replace it (pin mismatch, exit 8): confirm, then update
  `tls_sha256`.
- The video streamer runs only while a client is connected, so the first `screen` on a cold
  device takes about a second and the first `info` may show `hdmi_signal=unknown`.
- The web UI at `https://<kvm>/` stays for humans. Its sessions and glkvm can be connected at
  the same time; what happens when both type is untested.
