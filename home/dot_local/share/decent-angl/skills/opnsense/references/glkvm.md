# GL.iNet KVM (GLKVM)

Remote screen and keyboard for whatever machine its HDMI-in and USB-C are cabled to,
from power-on: BIOS/UEFI setup, boot menus, OS consoles. One per site; it moves between
machines by moving those two cables. Network and power stay on the KVM.

- Firmware: kvmd 4.82 (PiKVM API) on Rockchip RV1126, web app "GLKVM". Video is H.264 only:
  `/api/streamer/snapshot` returns a raw H.264 P-frame, not a JPEG. Screenshots come from
  `/api/media/ws` (first binary byte 1 = video, second = keyframe flag) decoded with ffmpeg.
- Auth: user `admin` (fixed in the web app), password in the site's item (`glkvm-<site>`).
  Headers `X-KVMD-User`/`X-KVMD-Passwd` work on every endpoint, including the websocket.
- TLS: self-signed cert (CN localhost, dated 1970-1979, so browsers warn). `glkvm` pins its
  SHA-256; a factory reset or firmware update may regenerate it: confirm, then update the pin.
- No ATX board: `/api/atx` reports `enabled=false`, so it cannot press a power button.
  Power on with Wake-on-LAN or the machine's power-on-after-AC-loss setting.

## Agent use

`glkvm [--site S] info|screen OUT.png|key KEY...|combo A+B|spam KEY SECONDS|type TEXT`
(`~/.local/bin/glkvm`, uv script). Keys are browser `KeyboardEvent.code` names (`Delete`,
`F4`, `Enter`, `ArrowDown`). Look at `screen` after every step; never type blind.

- Harmless keyboard check: `key CapsLock` twice and read `info` leds (the target reports
  its Caps Lock LED back).
- Entering BIOS: reboot the target (its own API or OS), then `spam Delete 40` (AMI; others
  use F2), then `screen`.
- Text consoles (TrueNAS menu): every digit is a menu choice. Some reset or shut down.

## Adding one at a site

1. Cable: network to a switch port, power from its own adapter, HDMI-in and USB-C to the target.
2. The user sets the password in its web UI and stores it:
   `op-secret add --scope general glkvm-<site> password`.
3. dnsmasq host entry in the site's infra range; add the site to `SITES` in `glkvm` with
   host, item and cert SHA-256
   (`openssl s_client -connect IP:443 </dev/null | openssl x509 -noout -fingerprint -sha256`).
4. Inventory row on the site page; check with `glkvm --site S info` and `screen`.
