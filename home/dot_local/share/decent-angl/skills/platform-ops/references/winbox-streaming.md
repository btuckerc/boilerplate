# Game streaming from winbox

winbox is the second Apollo host: a gaming PC in the barn at the Rhode Island house (Ryzen 9
9950X3D, RTX 4090, NVENC), on the same LAN as the Mac mini. The full record is in
`~/hearth/src/game-streaming/winbox/README.md`, with its setup script and measurements.
Client settings follow `wincube-streaming.md` except the bitrates below.

## Host facts

- LAN `10.77.78.120` (dnsmasq reservation on elsie), MAC `10:FF:E0:B9:A8:21`. Wired at 1 Gbps
  into barn-ap `lan1` (OpenWrt R7800), which bridges in hardware to the barn cable and switch
  port 5; it was 2.5 Gbps straight into the switch before 2026-11-16. Network facts: `opnsense`
  skill, `references/elsie.md`. Tailscale `winbox.tail4d5aec.ts.net`, `100.99.42.94`,
  unattended; path from nous direct via `70.175.223.206:41641` (verified 2026-11-16).
- NIC (Realtek 2.5GbE): EEE, Green Ethernet, flow control, interrupt moderation and power
  saving all off. Latency to elsie med 0.35 ms, p95 0.64 ms. Windows firewall drops inbound
  ping (Public profile), so measure from winbox outwards.
- `ssh winbox` from nous (user `brigg`, PowerShell). Keys from nous only, tailnet only. While a
  session is open, the Apollo watchdog holds the system awake.
- Wake: `wake winbox` (in `~/hearth/bin`, from the game-streaming repo). It sends the magic
  packet from the Mac mini and winbox is up in 6-8 s (verified). Wake from shutdown: untested.
  Same-LAN wake must be broadcast: asleep, the NIC does not answer ARP (2026-11-17, ARP offload
  on). Moonlight broadcasts (255.255.255.255, subnet broadcast, ff02::1) and has the right MAC;
  a broadcast from barn-ap's bridge woke it in 8 s. Never sleeps on its own (AC standby 0).
  Off-site: Moonlight's unicast to `10.77.78.120` goes through elsie's Tailscale route and its
  static neighbor entry (verified 6 s); the client must accept subnet routes.
- Pairing: `apollo-pair winbox pin PIN NAME` (Moonlight shows the PIN), or
  `apollo-pair winbox otp NAME` for Artemis. It grants launch, input and clipboard.
  wincube needs SSH first (`winbox/setup/wincube-ssh-setup.cmd`).
- Computer use: Claude Code MCP server `winbox` on nous (windows-mcp over HTTP, bearer key,
  nous only). Someone has to be signed in to Windows. `~\.windows-mcp\start-server.cmd` runs
  `winbox_serve.py` beside it, which hands AI control back after 120 s without a tool call
  (upstream keeps it until release). `windows-mcp install` rewrites that line; restore it.
- Balanced power plan on purpose: the X3D V-Cache optimizer needs core parking.

## Bitrate & latency profiles (re-measured 2026-11-25 on elsie + barn-ap)

Full A/B tables, profiles, and tools live in `~/hearth/src/game-streaming` (`profiles.toml`,
`bench/RESULTS.md`, `bin/moonlight-play`, `bin/stream-verify`):

- **Dream LAN (`elsie` / `barn-ap` 5 GHz Ch 36 VHT80 -> `btc-mbp14`):** `50 Mbps HEVC 1080p240`
  (`--fps 120` optional fallback), `Vulkan (libplacebo)` (`renderer=1`, pinned), `fullscreen`
  (`windowmode=0`), V-Sync & frame pacing off, `double_refreshrate = enabled`, stock
  `fec_percentage = 20`, `barn-ap` kept 100% stock OpenWrt (AQL `5000/12000`, stock IRQ/RPS `3/1/1`).
  Cut derived 1-way from `7.9 ms` (`80M borderless 120 FPS`) -> `6.8 ms` (`50M fullscreen 120 FPS`)
  -> `5.3 ms` (`50M fullscreen 240 FPS`, paired `-1.3 ms`, decode `2.50 -> 1.50 ms`, `0.00%` median
  net drops), and held `239.85 FPS` / `5.5 ms` / `0.05%` drops in a 60 s soak with zero thermal
  warnings. Apollo tags 100% of LAN video DSCP 40 (`WMM VI`) via `qWave`. Quit any paused Apollo
  app before switching FPS so SudoVDA recreates the virtual display at the new refresh rate.
- **Cross-site WAN (`elsie` -> `clt` over direct Tailscale `100.99.42.94`):** `30 Mbps HEVC 1080p120`,
  `1160B` packet size. Direct Tailscale saves ~14 ms RTT vs `elsie` subnet router (`46` vs `60 ms`).
  `moonlight-play` (installed on `mac` as `moonlight-play`, `moonlight-lan`, `moonlight-wan`)
  auto-selects LAN vs WAN across active interfaces and updates `hosts.<N>.localaddress` so travel
  neither poisons LAN nor lets Moonlight hijack WAN back through `elsie`'s subnet router.
- **Mobile cellular (`iphone181`, provisional / untested on live cellular):** `15 Mbps HEVC 1080p60`,
  `1024B` packet size, direct Tailscale `100.99.42.94`.
- Since 2026-11-15 RI runs OPNsense (`elsie`) with FQ-CoDel SQM (800/90 Mbit since 2026-11-16),
  outbound static port 41641 for `winbox`, endpoint-independent UDP mapping, and (2026-11-25)
  inbound WAN UDP `41641 -> 10.77.78.120:41641` DNAT (`daa8284c`) for direct Tailscale from
  `clt` and cellular CGNAT. Check drift anytime with `~/hearth/src/game-streaming/bin/stream-verify`.
