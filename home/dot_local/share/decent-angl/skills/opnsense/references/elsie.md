# elsie site (Rhode Island)

## Summary

The Rhode Island house, LAN `10.77.78.0/24`, online since 2026-11-15. The household
(including Tucker's mother) depends on it, so any change that drops internet or Wi-Fi gets
the user's go-ahead first. Router hardware matches clt (GMKtec NucBox M8, Ryzen 5 PRO 6650H,
2x RTL8125 on `os-realtek-re`). The gaming PC `winbox` (Apollo host) sits in the barn.

## Inventory

| Device | Role | IP | MAC | Where | Switch port | Access from nous | Secret | Writes |
|---|---|---|---|---|---|---|---|---|
| Cox Technicolor CGM4981COM | Cable gateway in bridge mode | management `192.168.0.1` | - | - | port 4 to M8 WAN | local admin UI via mini | nous local secret `cox-elsie-admin.txt` | keep in bridge mode |
| elsie (M8) | OPNsense 26.7.9_1 router | `10.77.78.1` `elsie.home.arpa` | re0 `70:70:fc:09:0d:2d` | - | 1 (2.5G) | `opnsense-api`, tunnel below | `opnsense-api-elsie` (user `agent-api`) | API |
| xmg1915 | Zyxel XMG1915-10EP switch | `10.77.78.112` | `70:49:a2:21:1e:f5` | - | - | SSH CLI (read), HTTPS forms (write) via mini | `zyxel-elsie` (`admin`) | `zyxel-xmg1915.md` |
| be9700 | house AP, TP-Link (reports Archer BE600 v1.0) | `10.77.78.111` | `68:7f:f0:75:f4:5b` | house | 7 (2.5G) | `tplinkrouterc6u` via mini tunnel | `be9700-elsie` | verified `write_spf`, `tplink-archer.md` |
| barn-ap | barn AP, NETGEAR R7800 on OpenWrt 25.12.6 | `10.77.78.110` (static) | `b0:b9:8a:73:7a:5c` | barn | 5 (1G, barn cable) | `ssh barn-ap` | root password file on nous (see Open items) | `uci`, `openwrt-ap.md` |
| winbox | gaming PC, Apollo host; Tailscale `accept-routes=false` | `10.77.78.120` | `10:ff:e0:b9:a8:21` | barn, barn-ap `lan1` (1G) | 5 via barn-ap | `ssh winbox`, MCP `winbox` (Tailscale) | - | `platform-ops` `winbox-streaming.md` |
| glkvm | GL.iNet KVM, console/BIOS of the host it is cabled to (now vision: HDMI + USB-C) | `10.77.78.114` | `94:83:c4:bb:1f:25` | house | 6 (1G) | `glkvm` (`kvm` skill) | `glkvm-elsie` (`admin`) | `kvm` skill |
| macmini | Mac mini M4, jump host, wake sender; Tailscale exit node, `accept-routes=false` | `10.77.78.121` | USB en8 `ec:1a:c3:18:cc:91`, built-in en0 `d0:11:e5:81:01:6b` | - | 8 (2.5G) | `ssh mini` (Tailscale) | - | - |
| vision | LincPlus LincStation N2 all-flash NAS (TrueNAS SCALE 25.10.8 Goldeye + HexOS Local 1.4.10; Immich `:7772`, Nextcloud `:7771`, HexOS `:43705/:43706`, Caddy ingress `.124:443`) | `10.77.78.122` `vision.home.arpa` (mgmt) + `10.77.78.124` (Caddy HTTPS ingress) | `24:97:ed:3a:e5:9b` | house | 2 (2.5G) | `vision-ctl`, `ssh vision` (direct over `wg0`) | `truenas-vision` (`truenas_admin`) | `vision-ctl` / TrueNAS API / `midclt` |
| samsung-tv | Samsung QN55QN90AAFXZA 55" Neo QLED TV (2021, Tizen 6.0) | `10.77.78.173` (static DHCP) | `10:2b:41:56:53:4c` | house (BE9700 Wi-Fi) | - | `~/tv-tools/` on `mini` (ports 8001/8002, SDB 26101 when Dev Mode on) | - | TV remote / SDB |
| Arris TM3402 | Cox phone modem | - | - | - | - | - | - | leave alone |

## Access

- nous reaches the whole LAN directly over the clt-elsie site-to-site WireGuard (clt routes
  `10.77.78.0/24` into `wg0`; checked 2026-12-04: `opnsense-api status` with the elsie env file alone
  gives `tls_pin=ok api=ok`). Router API:
  `OPNSENSE_CONFIG_FILE=~/.config/decent-angl/opnsense-elsie.env opnsense-api ...`.
- Fallback when the site tunnel is down: elsie is on Tailscale as `elsie` (`100.114.139.94`), but the
  GUI/API does not listen there, so go through the Mac mini:
  `ssh -o ExitOnForwardFailure=yes -f -N -L 127.0.0.1:18443:10.77.78.1:443 mini`, then add
  `OPNSENSE_HOST=https://127.0.0.1:18443`. The TLS pin still applies. An empty fingerprint in
  `opnsense-api status` means that tunnel died: kill the old `ssh -L` (match `^ssh .*18443:`) and
  start it again.
- `ssh barn-ap` is a host-local `~/.ssh/config` entry on nous: `root@10.77.78.110`,
  `ProxyJump mini`, key `~/.ssh/id_ed25519_fleet` (`id_ed25519` also authorized). Key-only.
- Config backup: `opnsense-api get core/backup/download/this > elsie-config.xml` (0600; it
  holds password hashes). barn-ap: `ssh barn-ap 'sysupgrade -b -'`.

## Topology

```
Cox coax -> CGM4981COM (bridge, orange port 4 at 2.5 Gb/s) -> M8 re1 WAN (right port, power side), public DHCP
M8 re0 LAN (left port, HDMI side) -> xmg1915 port 1
  port 2 -> vision (2.5G)
  port 6 -> glkvm (KVM; HDMI-in + USB-C to vision)
  port 7 -> be9700 (house)
  port 8 -> macmini USB-C Ethernet (2.5G)
  port 5 -> barn cable -> barn-ap wan (yellow); barn-ap lan1 -> winbox
```

barn-ap bridges wan, lan1-4 and both radios, all on DSA conduit eth0 (`openwrt-ap.md`).
winbox <-> uplink is switched in the R7800's switch chip and never touches the AP CPU.

## Router

- Redapp uses the Unbound A override `macmini.tail4d5aec.ts.net` → `10.77.78.121` (TTL 60, no PTR).
  The override covers the whole hostname. MagicDNS can still select the tailnet IP.
  On the Mini, `dev.btuckerc.redapp-lan` runs Homebrew Caddy as the logged-in user.
  `~/Library/Application Support/RedappLAN/Caddyfile` binds TCP 8443 on the LAN IP.
  Caddy obtains TLS from local Tailscale and allows the two /24 home networks to read
  server identity and authenticated video routes. Sign-in uses the public server.
  To undo, remove this override on both routers and reconfigure Unbound. After a minute,
  boot out the Mini launch agent. Leave the separate Tailscale Serve listener intact.
- LAN `10.77.78.1/24`, dnsmasq DHCP pool `.41-.245`, domain `home.arpa`. Host entries:
  barn-ap .110, be9700 .111, xmg1915 .112, glkvm .114, winbox .120, macmini .121, vision .122, vision-ingress .124, samsung-tv .173.
- The M8 receives the public IPv4 lease directly. The Cox private Wi-Fi network
  is off. Use Cox port 4 (orange). Both re1 and re0 run at 2.5 Gb/s. Use
  Vision for multi-gigabit speed tests. The Mini uses 2.5 Gb/s USB-C Ethernet.
- The Mini's dnsmasq reservation (`d235ee8d-4288-4c08-880d-213e9e8abeab`) assigns
  `10.77.78.121` to either wired port. Connect only one at a time. To fall back,
  move the cable to the built-in 1 Gb/s port. Plex and Redapp rely on this address.
- Public DNS uses verified TLS to Cloudflare (`1.1.1.1`, `cloudflare-dns.com`) and
  Quad9 (`9.9.9.10`, `dns10.quad9.net`), DNSSEC on. On nous, `site-dns@elsie.timer`
  checks each minute. See `~/src/homenet/recovery` and its parent README for checks,
  limits and disable steps. It only restarts Unbound after LAN confirmation.
- Local DNS: dnsmasq on 53053, Unbound forwards `home.arpa` and `78.77.10.in-addr.arpa`
  to it, `private-domain home.arpa,plex.direct,local.hexos.com` (exempts `*.plex.direct` and
  `*.local.hexos.com` from DNS rebind protection so LAN Plex and HexOS Local TLS resolve),
  Unbound overrides `photos.weavedweb.com`, `drive.weavedweb.com` and `read.weavedweb.com` (`ceb12d7b`) and `surf.angl.gg` (`3896d3ae`) -> `10.77.78.124` (Split-DNS
  direct LAN HTTPS), DNSSEC, prefetch, aggressive NSEC, serve-expired (TTL 86400, client timeout
  1800 ms), msg/rrset cache 64m/128m.
- TV-only Unbound DNSBL & DNS enforcement (`samsung-tv`, `10.77.78.173/32` only; rest of LAN
  unaffected):
  - Unbound DNSBL policy (`99bbc481-29a2-484b-b4c5-623c3b1ba557`, `source_nets=10.77.78.173/32`):
    HaGeZi Multi NORMAL (`hgz002`), HaGeZi DoH/VPN/TOR/Proxy Bypass (`hgz014`), HaGeZi Native
    Samsung (`native.samsung-onlydomains.txt`), targeted Samsung Home-bar Sponsored-tile domains
    (`gpm.samsungqbe.com`, `osb-*.samsungqbe.com`, `tvx.adgrx.com`, `ads.samsung.com`,
    `samsungads.com`, `samsungadhub.com`, `samsungacr.com`, `samsungtvads.com`), with explicit
    allowlist for core Samsung Tizen 6.0 auth/app domains (`abtauthprd/amauthprd/oempprd/cdn`
    `samsungcloudsolution.*`, `lcprd1.samsungcloudsolution.net`, `samsungcloudplatform.com`).
  - LAN DNAT (`0e08983b-73ec-4c1e-ac63-3da5cefbbf11`): forces `10.77.78.173/32` outbound TCP/UDP
    `53` (`!lanip`) -> `10.77.78.1:53` (`pass=pass`, reflection disabled).
  - LAN filter block rules ahead of default allow (bumped `c96472b5-977a-489d-a5f2-d0483cb7eb2c`
    to seq `100`): seq `5` (`9b9c4011-4099-4bb1-ba19-8d49835e7dca`) blocks `10.77.78.173/32`
    TCP/UDP `853` (DoT); seq `6` (`9e764594-06fe-486d-bf8a-c77d0d8a5f5b`) blocks `10.77.78.173/32`
    TCP/UDP `443` to host alias `public_doh_resolvers` (`91e9fda4-aee7-4fcb-83be-4e910d333ccc`:
    `8.8.8.8`, `8.8.4.4`, `1.1.1.1`, `1.0.0.1`).
- Inbound DNAT:
  - WAN TCP `18721` -> `10.77.78.121:32400` (`Plex Remote Access (macmini)`,
    UUID `7039bc76-d5c9-43e0-a53a-458be5164954`, `pass=pass`, NAT reflection disabled, log on).
  - WAN UDP `41641` -> `10.77.78.120:41641` (`Tailscale direct UDP 41641 (winbox)`,
    UUID `daa8284c-fe36-4014-bbed-7b4fccbd0f28`, `pass=pass`, NAT reflection disabled, log off;
    enables direct Tailscale WireGuard from `clt` and cellular CGNAT without DERP).
  - *(WAN TCP/UDP `443` DNAT retired 2026-11-28: `photos`/`drive` HTTPS now arrives via outbound
    kernel WireGuard `wg1` from OCI Always Free relay `193.122.213.33` to `10.77.78.124:443`.)*
- Shaper: FQ-CoDel pipes 2350 down / 116 up Mbit, quantum 300, ECN, one maskless queue
  each, rules WAN in/out. Pipe UUIDs: down `596234c5-83d3-46b4-b2b4-646109c2d361`, up
  `42d53d14-a647-4f92-9029-c0c3685a2d2c`. Interactive queues and rules 10-15 exist,
  disabled. clt's per-host WFQ recipe made upload latency worse here (376 ms).
- Outbound NAT hybrid: UDP static port 41641 for winbox (Tailscale direct paths), LAN UDP
  endpoint-independent mapping. After a NAT change, delete old UDP states
  (`diagnostics/firewall/del_state/<id>`) or peers stay on DERP.
- Tunable `hw.re.flow_control=0` (boot time). Check that the WAN media string has no
  `rxpause,txpause`. Hardware offloads off.
- WAN: block private networks and bogons on. Gateway `WAN_DHCP` monitored (1.1.1.1, host
  route on, failover/failback states off); default gateway switching off and no rule sets a
  gateway, so a down status cannot move routes. Read `routes/gateway/status` (about 19 ms).
- Wired latency history on nous: `elsie-ping.timer` runs the Blood
  analyzer in `~/src/homenet/ping-window` every 15 minutes. Vision samples
  the router, first Cox hop, Cloudflare, Quad9 and a Virginia AWS proxy at
  1 Hz for 20 seconds. See `~/.local/state/elsie-ping` for 1,344 rotating
  quarter-hour slots. A missing SSH witness cannot diagnose a WAN outage.
  The timer never creates bulk traffic. Disable with
  `systemctl --user disable --now elsie-ping.timer`.
- Netflow as clt: LAN+WAN capture, WAN egress-only, v9, local collector only.
- IPv6: re0 gets a Cox PD prefix (track interface), but nothing advertises it, so LAN
  clients have no global IPv6 or IPv6 default route. On purpose until the Realtek IPv6
  concern is checked. Macs also hold a ULA from another source on the LAN (probably an Apple
  home hub; not identified).
- Plugins: `os-realtek-re`, `os-tailscale`.
- Tailscale `elsie` (`elsie.tail4d5aec.ts.net`, `100.114.139.94`), key expiry off: listen port
  set to 41642 (WAN 41641 belongs to winbox's static NAT), acceptDNS off, accept routes off, SSH
  on, SNAT on, route `10.77.78.0/24` approved. Peers see it on port 31642 (why not 41642: not
  checked; no shell on elsie yet). winbox keeps its direct path on 41641.
- Site-to-site kernel WireGuard (`if_wg`, `wg0`, MTU `1420`, UDP `51820`): server `s2s-clt`
  (UUID `a9a3d0fa-32a5-48ec-9fb1-6d3e9090e6d4`, `10.77.254.2/30`), peer `clt-s2s`
  (UUID `ca6f590f-d7f9-4a10-8c83-e3dd599f60b5`, endpoint `98.26.202.87:51820`, `keepalive=25`,
  allowed `10.77.254.1/32,10.77.77.0/24`). Firewall rules: WAN UDP `51820` pass
  (`3837b6e8-d76f-4092-a3f4-7ef434c47d8a`), `wireguard` group pass `10.77.77.0/24 -> 10.77.78.0/24`
  (`2d12c5c4-680a-4546-b3b6-965d9a1b27a7`), transit ICMP (`5400dc2e-fc43-482d-9faf-ef701ed3807d`).
- OCI Always Free HTTPS relay kernel WireGuard (`if_wg`, `wg1`, MTU `1420`, local UDP `51821`,
  outbound-only): server `oci-relay` (UUID `6bd0526a-91b7-43b4-856b-c400bc7d790b`,
  `10.77.254.6/30`), peer `oci-relay` (UUID `4ac089ce-c046-47dc-ab3e-35226109df20`, endpoint
  `193.122.213.33:51820`, `keepalive=25`, allowed `10.77.254.5/32`). Firewall rules on
  `wireguard` group: pass TCP/UDP `10.77.254.5/32 -> 10.77.78.124/32` port `443`
  (`e2bb1605-0ea5-48dd-88fa-876455445a11`), pass UDP `10.77.254.5/32 -> 10.77.78.124/32` port `27015`
  (CS2 surf, max 256 states, `b7a17888-08f1-44f2-a203-b849cc81db6e`) and transit ICMP `10.77.254.4/30`
  (`2c073121-4412-4ad4-a52d-5405d5668c61`). Zero WAN port open on `elsie` for HTTPS.
- Static neighbor (Interfaces > Neighbors): winbox `10.77.78.120` = `10:ff:e0:b9:a8:21`, so a
  routed magic packet reaches it asleep (its NIC does not answer ARP in S3).

## Wi-Fi

Plan and rules: `wifi.md` (elsie rows). The house BE9700 reaches the barn at -72 dBm
(5 GHz) and -67 to -82 dBm (2.4 GHz), so barn clients can stick to it. Barn-ap is
configured from `homenet/openwrt-ap/sites/elsie-barn-ap.env`.

## Switch

xmg1915, firmware V4.80(ACGP.0) 07/2023. Ports in the inventory; 3-4, 9, 10 empty.
Flow control, EEE and auto power down off; loop guard on all ports; RSTP and IGMP snooping
off; telnet/FTP/HTTP/SNMP off. All counters clean on 2026-11-16 (0 CRC, pause, collisions).

## Open items

| Item | Who | Notes |
|---|---|---|
| Phones with Tailscale on this LAN | agent | Not checked whether iOS keeps LAN traffic local once the route is approved (macOS does). |
| Delete root's two GUI-made API keys on elsie | user (GUI: System > Access > Users > root) | The API cannot delete them. Also delete `lcri.home.arpa_root_apikey.txt` from the MacBook's Downloads. |
| Store barn-ap secrets in 1Password | user | `! op-secret add barn-ap-r7800 password=@/home/tux/.local/share/decent-angl/secrets/barn-ap-root.txt` and `! op-secret add wifi-elsie password`. Then the AP can be rebuilt without the live AP. |
| Firmware: BE9700 update offered; switch ACGP.0 -> ACGP.3 | user decides when | Each drops Wi-Fi or the whole site for minutes. |
| `agent` SSH user on elsie; automatic recovery from a re1 TX stall | agent | Not built. |

## Gotchas

- Craig WiFi comes from the house and barn APs behind the M8. To undo bridge
  mode, use Gateway > At a Glance with local help. Expect the M8 to get a
  private lease again and direct Plex to need forwarding on the Cox gateway.
- A TP-Link AP in Router mode with its uplink in a LAN port runs a second DHCP server.
- The Orbi satellite left powered on beacons a hidden network on 2.4 GHz ch 5 and 5 GHz
  ch 157 next to barn-ap. Keep it unplugged.
- The R7800's stock web server died after a firmware update; it runs OpenWrt now (`openwrt-ap.md`).
- winbox ignores ping (Windows firewall, Public profile). Measure from winbox outwards, or
  `wget -qO- http://10.77.78.120:47989/serverinfo` (Apollo). BusyBox `nc` on barn-ap cannot test ports.
- Asleep, winbox's Realtek NIC does not answer ARP (ARP offload on, still nothing). Same-LAN
  wake must be broadcast (Moonlight and `wake winbox` send broadcasts); routed wake needs the
  static neighbor on elsie.
- A Windows host on this LAN with `accept-routes=true` would send its LAN traffic through the
  tunnel (Tailscale route metric 0 beats Ethernet 256); winbox and macmini have it off. macOS is
  fine: the tunnel route is interface-scoped (`UCSI`), and the MacBook stays on en0 (checked).
- vision's BIOS (AMI Aptio 5.27, LincStation N2, 07/30/2025) is reachable only through glkvm
  (the OS has no `Setup` EFI variable at runtime). Power settings are on the `Fast` tab (OEM ITEM
  Settings), not Chipset: `Restore AC Power Loss By IO` = Power On (set 2026-12-04), EUP Mode
  Disabled, Wake from LAN Enabled. Wake-on-LAN from off still works as a manual fallback.

## Change log

- 2027-01-01 Added wired latency history on nous. In four early-morning
  pairs, a paced 20 Mbit/s Vision → nous TCP stream reduced the median of
  Virginia block medians from 28.2 to 21.6 ms and p95s from 32.4 to 25.45 ms.
  No standing transfer. Restored the default upload CoDel target after a
  2 ms trial (109.1 vs 110.5–111.2 Mbit/s, no consistent TLS latency win).
  Verified 2350/116 active. Mini ↔ Vision reached 2.35 Gbit/s simultaneously.

- 2027-01-01 Lowered upload shaping from 119 to 116 Mbit/s. During simultaneous
  four-stream uploads and eight-stream downloads on Vision, pooled 1.1.1.1
  median/p95/peak went from 17.9/36.1/49.5 to 17.7/22.3/32.4 ms. Mean
  down/up went from 2198/106 to 2176/103 Mbps (2 vs 3 short trials).
  Tested 117 and 118 as well. Restored download quantum 300 after 1500
  showed no speed advantage. To undo, restore 119 on Upload and reconfigure.
  ID 160 added 74,430 uncorrectables in 332s, mirrored on ID 21.
  See ~/hearth/inbox/2027-01-01-elsie-network.md for methods and limits.

- 2026-12-31 Moved macmini from 1 Gb/s en0 to 2.5 Gb/s full-duplex en8.
  Added the USB adapter to the existing reservation and renewed DHCP from
  .65 to .121. Verified SSH over Tailscale and HTTP 200 from Plex and Redapp from CLT.

- 2026-12-29 Raised upload shaping from 118 to 119 Mbit/s after seven mixed
  load tests. Four 64 MB HTTPS uploads on Vision with a 303 Mbps download
  during the middle of each run averaged 112.5 and 113.3 Mbps end to end at
  119 vs 101.3 and 108.5 at 118. Mixed-load peak ping was 25 and 37 ms
  at 119 vs 42 and 58 ms at 120. Earlier upload-only tests showed no gain
  at 119. Revert to 118 if responsiveness suffers. Cox downstream counter
  for ID 160 rose by 32,677 uncorrectable codewords in 308 seconds.
- 2026-12-29 Retested upload at 118, 200, 118, 119 and 118 Mbit/s with
  four 64 MB HTTPS uploads from Vision per run. At 118, throughput was
  105.1–106.2 Mbps and mini ping peaked at 22–24 ms. At 200, throughput
  was 106.7 Mbps and ping peaked at 73 ms. Kept 118. Removed the 20 Mbps
  limit on the Jellyfin adult invite profile and verified a new user policy.
- 2026-12-29 Raised upload shaping from 105 to 118 Mbit/s. A 144 MB pair
  of HTTPS uploads from Vision measured 89.4 then 94.0 Mbps. Four uploads
  totaling 208 MB delivered 105.3 Mbps at 118 with 15.4 ms median ping
  and 21 ms peak. At 250 a separate mini upload test drove Vision ping
  to 130 ms vs 25.3 ms at 118. Plex total upload limit 80 Mbps to unlimited,
  per-stream still unlimited. Verified public HTTPS. No client limits added.
- 2026-12-29 Moved the Cox cable from port 1 to port 4. WAN link 1 to
  2.5 Gb/s, download shaper 920 to 2350 Mbit/s, upload held at 105.
  Wired Vision to Apple measured 2171 Mbps down (8 flows, 7 seconds),
  90–98 Mbps up. Median ping under download 19 ms, 33/33 replies.
  Public Plex TLS and both tunnels checked again.
- 2026-12-29 Enabled Cox bridge mode once. WAN DHCP 192.168.0.28 to public,
  LAN stayed up, both tunnels recovered. Public Plex went from three timeouts
  to verified HTTPS on TCP 18721 with the local server identity. On port 1,
  FQ-CoDel 800/90 to 920/105 Mbit/s improved wired mini throughput from
  731/92 to 842/97 Mbps. Peak concurrent ping was 44 ms vs 136 ms with
  250 Mbit/s upload setting. Vision measured 722 Mbps to Cloudflare.
- 2026-12-29 Cox gateway replaced the Orbi. M8 WAN DHCP changed from
  192.168.1.2 to 192.168.0.28 at 1 Gb/s. Both tunnels recovered after
  intermittent connectivity. Confirmed two-way internet traffic on both APs
  and onsite internet on both SSIDs. No router or AP settings changed.
- 2026-12-27 Added Redapp LAN override `efe7a631-ab96-489e-86d7-ed709de378f8`. This resolver changed from NXDOMAIN to `10.77.78.121`. From CLT the returned address served HTTP/2 200 with a valid certificate.
- 2026-12-15 Orbi factory reset changed the M8 WAN from public to 192.168.1.2.
  Public recursion failed on 3/3 names even after Unbound restart. Added two TLS
  upstreams and bounded DNS recovery on nous. All three resolved, split DNS intact,
  Apple HTTPS success on mini and barn-ap. No radio changes.

- 2026-12-11 CS2 surf server (`surf.angl.gg`, repo `src/cs2-surf`): added `wireguard` pass UDP `10.77.254.5/32 -> 10.77.78.124/32:27015` max 256 states (`b7a17888`), Unbound override `surf.angl.gg -> 10.77.78.124` (`3896d3ae`); relay gained UDP 27015 DNAT ahead of per-source (1000 pkt/s) and total (3000 pkt/s, 4 MB/s) caps, an OCI ingress rule, and Cloudflare DNS-only `A surf.angl.gg -> 193.122.213.33` (after release audit `20261211T195602-audit-5aff` PASS). Verified `dig +short @10.77.78.1 surf.angl.gg` `(none) -> 10.77.78.124`, A2S via `193.122.213.33:27015` from nous (p50 105 ms), and a winbox CS2 client joined through the relay (`active`, 46 ms); photos/drive still 200.
- 2026-12-04 vision BIOS `Fast` > `Restore AC Power Loss By IO`: Power Off -> Power On, through glkvm (reboot via TrueNAS API, Delete during POST, F4). vision down 21:22-21:28:40 UTC; apps RUNNING and photos/drive/HexOS HTTP 200 after. Not tested by pulling power.
- 2026-12-04 GL.iNet KVM `glkvm` added on switch port 6, cabled to vision; dnsmasq host `glkvm` 10.77.78.114 (`7b34cee1`). Verified: login, live 1080p screen of vision's TrueNAS console, Caps Lock LED round trip.
- 2026-12-04 Power cut 02:46 EST rebooted elsie; the Orbi handed out `192.168.100.21` (no Cox sync) until 08:26:56, so the site was offline ~5h40m. vision stayed off afterwards; a broadcast magic packet from macmini woke it in ~80 s. Added `com.homelab.vision-wake` on macmini (ping every 5 min, wake on no answer); removed the same day: recovery belongs on vision (BIOS power-on after AC loss, open item).
- 2026-11-30 Added Unbound Split-DNS override `read.weavedweb.com -> 10.77.78.124` (`ceb12d7b-c982-49b0-9f34-b8fc39be29a0`, Storyteller on `macmini` behind Vision Caddy). Verified `dig +short @10.77.78.1 read.weavedweb.com` `(none) -> 10.77.78.124`; LAN and relay (`193.122.213.33`) HTTPS `/api/health` 200; `photos`/`drive` still 200.
- 2026-11-28 Cut `photos.weavedweb.com` & `drive.weavedweb.com` over to OCI Always Free `$0/mo` stateless WireGuard TCP/UDP `:443` relay (`193.122.213.33`, `us-ashburn-1` `AD-3`, `VM.Standard.E2.1.Micro`, `nftables` DNAT + BBR + MSS clamping, zero certs on OCI): added outbound `wg1` (`6bd0526a`, peer `4ac089ce`, `10.77.254.6/30 <-> 10.77.254.5/30`) + scoped `wireguard` pass `10.77.254.5/32 -> 10.77.78.124/32:443` (`e2bb1605`), moved Cloudflare `A` records to `193.122.213.33`, disabled `elsie-ddns-sync.timer`, deleted WAN `443` DNAT (`2009e3c3`) and hairpin SNAT (`5ef9fe24`), and shipped `oci-auth-sync` + `vision-ctl relay`. Verified cold reboot of `vision-relay`: `193.122.213.33:443` HTTP/2 200 on `photos` & `drive`, old residential `70.175.223.206:443` closed (timeout), `elsie`/`clt` Split-DNS HTTP/2 200.

- 2026-11-28 Fixed stale-browser Cloudflare `522` and `elsie` LAN DoH hairpin for `photos.weavedweb.com` & `drive.weavedweb.com`: switched Cloudflare `weavedweb.com` SSL/TLS mode `flexible -> full` (Cloudflare edge `104.21.24.200` coalesced/cached requests went from `HTTP/2 522` on Cox-blocked `:80` -> `HTTP/2 200` via `:443`, `LC_WebWeaver` tunnel unaffected), enabled `natreflection=purenat` on WAN 443 DNAT `2009e3c3-55c5-405b-af47-cd838c2e66f1`, and added scoped LAN outbound SNAT `5ef9fe24-3397-4951-86f1-2bca50252dd4` (`lan -> 10.77.78.124:443` -> `lanip`; `elsie` LAN curl to `70.175.223.206:443` went from OPNsense self-signed cert error -> `HTTP/2 200`).

- 2026-11-28 Direct Plex-style HTTPS ingress for `photos.weavedweb.com` (Immich) & `drive.weavedweb.com` (Nextcloud): pinned `Vision` `enp1s0` static `.122` (mgmt, TrueNAS UI pinned) + `.124` (Caddy custom app `:443`, TLS-ALPN-01 Let's Encrypt certs auto-issued), added WAN TCP/UDP `443 -> 10.77.78.124:443` DNAT (`2009e3c3-55c5-405b-af47-cd838c2e66f1`), Unbound Split-DNS overrides (`17b962da`, `c948324b`) + `local.hexos.com` in `privatedomain`, switched Cloudflare DNS to unproxied `A 70.175.223.206` (deleted `LC_Vision` tunnel), enabled ZFS `autotrim=on` and `recordsize=1M` on media/backup datasets, and shipped `vision-ctl` + `vision.md`. Verified valid HTTPS from `elsie` LAN, `clt` `wg0`, and external WAN (`70.175.223.206:443` HTTP 200; unknown WAN host TLS-rejected).

- 2026-11-28 Static DHCP reservation for `vision` (LincPlus LincStation N2 NAS, `24:97:ed:3a:e5:9b`, switch port 2 at 2.5G) pinned from dynamic `.134` to `10.77.78.122` (dnsmasq host UUID `e130dca6-f330-4ed4-875d-9209d0d07a1c`, `vision.home.arpa`). Modernized `Vision` sequentially `24.10.2.4 -> 25.04.2.6 -> 25.10.8` (Goldeye), installed fresh Immich `v3.4.2` (`:7772`, Postgres 18/VectorChord, Quick Sync), Nextcloud `35.0.3` (`:7771`, Postgres 18), and HexOS Local `1.4.10` (`:43706`), retired on-box `cloudflared` (`LC_Vision`) in favor of private LAN / `wg0` / `elsie` Tailscale subnet access, and configured ZFS snapshots, NVMe SMART cronjobs, and fail-closed `macmini <-> Vision <-> nous` backups. Verified `dig +short @10.77.78.1 vision.home.arpa` -> `10.77.78.122` and HTTP 200 on `:7772`, `:7771`, `:43706`.

- 2026-11-26 Site-to-site kernel WireGuard (`if_wg`, `wg0`, UDP `51820`, MTU `1420`, `10.77.254.2/30` <-> `clt` `10.77.254.1/30`, allowed `10.77.77.0/24`) enabled hitlessly with WAN UDP `51820` pass (`3837b6e8-d76f-4092-a3f4-7ef434c47d8a`) and scoped `wireguard` pass (`2d12c5c4-680a-4546-b3b6-965d9a1b27a7`). Verified DF `1392 B` payload (`47.5-50.2 ms`, 0% loss) and 4-rep ABBA `wire_bench` (`winbox -> nous`, 30 Mbps + 256 KiB IDR): at 120 FPS frame-complete RTT `55.67 -> 54.42 ms` p50, `77.07 -> 71.01 ms` p95, `128.68 -> 106.05 ms` p99 (`-22.63 ms`), completion `98.80% -> 99.64%`; at 240 FPS p50 `52.85 -> 51.82 ms`, IDR max `115.69 -> 104.34 ms`, completion `98.91% -> 99.45%`.

- 2026-11-26 `be9700` channels pinned (`5 GHz -> ch 149 / 80 MHz`, `2.4 GHz -> ch 11 / 20 MHz`, `6 GHz` left `auto (69) / 320 MHz`, `Smart Connect` on) via verified full-form AES-encrypted `application/x-www-form-urlencoded` `operation=write_spf` after `0600` backup and harmless `ledgeneral` round-trip test. Verified readback on all 3 bands (SSIDs, `psk_sae`/`4`, PSKs, `airtime_fairness=on`, `smart_enable=on` unchanged) and confirmed house clients (`iPad`, `iPhone`, `samsung-tv`, etc.) rejoined cleanly (`HP992747` drifted to `barn-ap`).

- 2026-11-26 TV-only Samsung ad/Sponsored-tile blocking and DNS bypass enforcement for `samsung-tv` (`10.77.78.173/32`): enabled Unbound DNSBL policy `99bbc481-29a2-484b-b4c5-623c3b1ba557` (`hgz002`, `hgz014`, HaGeZi Native Samsung, targeted Samsung Sponsored-tile blocks, core Samsung app/auth allowlist), added LAN DNAT `0e08983b-73ec-4c1e-ac63-3da5cefbbf11` (port `53` -> `10.77.78.1:53` for `10.77.78.173/32`), and added LAN block rules seq `5`/`6` (`9b9c4011-4099-4bb1-ba19-8d49835e7dca` port `853` DoT, `9e764594-06fe-486d-bf8a-c77d0d8a5f5b` port `443` to alias `public_doh_resolvers`) ahead of default allow (seq `100`). Verified end-to-end: temporarily scoped to `macmini` (`ads.samsungads.com`, `gpm.samsungqbe.com`, `config.samsungads.com`, `dns.google` -> `0.0.0.0`; `lcprd1.samsungcloudsolution.net` -> `34.160.212.185`), then re-scoped strictly to `10.77.78.173/32` and confirmed `macmini` resolves `config.samsungads.com` and direct `@1.1.1.1` normally.

- 2026-11-26 Static DHCP reservation for `samsung-tv` (Samsung QN55QN90AAFXZA, `10:2b:41:56:53:4c`) pinned to its existing IP `10.77.78.173` (dnsmasq host UUID `1df10c02-4780-4a63-9004-40c4761a39b1`). Verified hitless via `opnsense-api get dnsmasq/settings/searchHost` and from `macmini` (`dig +short @10.77.78.1 samsung-tv.home.arpa` -> `10.77.78.173`, PTR -> `samsung-tv.`).

- 2026-11-25 Tailscale direct UDP 41641 for `winbox`: added hitless WAN UDP `41641` -> `10.77.78.120:41641` DNAT rule (`daa8284c-fe36-4014-bbed-7b4fccbd0f28`, `pass=pass`, NAT reflection disabled, log off) so remote/cellular Tailscale peers punch direct WireGuard to `winbox` without DERP. Verified live via `opnsense-api get firewall/d_nat/search_rule` and `tailscale ping winbox` from `nous` (`via 70.175.223.206:41641`). `barn-ap` live AQL test (`2000/4000`) regressed drops/latency and was reverted to stock `5000/12000`.

- 2026-11-22 Plex direct delivery: added `plex.direct` to Unbound `privatedomain` (`dig @10.77.78.1 10-77-78-121.<cert>.plex.direct` went from empty to `10.77.78.121`) and added WAN TCP `18721` -> `10.77.78.121:32400` DNAT rule (`7039bc76-d5c9-43e0-a53a-458be5164954`, `pass=pass`, reflection disabled). Verified from `nous` (`https://70.175.223.206:18721/identity` went from timeout to HTTP 200 XML; MyPlex `mappingState` went from `unknown` to `mapped`).

- 2026-11-17 elsie joined Tailscale (user login, key expiry off, route approved). MacBook on barn Wi-Fi still reaches winbox over en0 (connect median 4.3 ms before and after). Routed wake verified: unicast-only magic from the MacBook bound to utun4 woke winbox in 6 s via elsie.

- 2026-11-17 Tailscale on elsie configured (port 41642, route 10.77.78.0/24, SSH on), waiting for login; old auth key rejected. `accept-routes=false` on winbox and macmini first. Static neighbor for winbox. LAN ping during the Tailscale start: 40/40, max 0.47 ms.
- 2026-11-17 Wake verified with real sleeps: broadcast from barn-ap's bridge (Wi-Fi side) wakes winbox in 8 s; unicast-only fails (no ARP reply while asleep). Moonlight sends broadcasts and has the right MAC.
- 2026-11-17 barn-ap: Wi-Fi clients and the AP could not reach winbox (lan1 -> CPU unicast dropped: lan ports on conduit eth1, wan on eth0, one bridge). All lan ports moved to conduit eth0 (`network.lanN_dev`), reload with 0/45 pings lost. Moving the uplink to lan2 first had taken barn Wi-Fi offline; moved back to the yellow port.

- 2026-11-16 Switch: telnet/FTP/HTTP off, loop guard on all ports, saved to config 1. Latency across it unchanged (elsie 0.4 ms, barn-ap 0.5 ms from macmini).
- 2026-11-16 barn-ap: 802.11k/v on, 2.4 GHz 20 dBm (was 30), packet steering on, ULA removed. Reloading the radios moved 3 of 4 barn clients to the house AP; 2 came back on their own.
- 2026-11-16 Shaper download 860 -> 800: winbox ping under download med 22 -> 24, p95 33 -> 29, max 58 -> 34 ms; 816 -> 765 Mbit (one run each). Upload-only 88 Mbit with ping med 20 ms; idle 16 ms.
- 2026-11-16 barn-ap online: R7800 on OpenWrt 25.12.6 (stock web server dead after update). Barn clients went from 16-51 Mbit links to 433-867 Mbit at -45 to -60 dBm. winbox moved behind it (lan1, 1G).
- 2026-11-15 Gateway monitoring on (GUI). Netflow on. DNS serve-expired and larger caches. Hostname lcri -> elsie.
- 2026-11-15 Cut-over: Orbi to bridge mode, M8 on the WAN, BE9700 in AP mode. `hw.re.flow_control=0` after a 19-minute re1 TX watchdog stall.
