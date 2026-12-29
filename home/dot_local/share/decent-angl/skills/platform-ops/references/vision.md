# Vision NAS (TrueNAS SCALE 25.10 + HexOS Local at elsie)

LincPlus LincStation N2 all-flash NAS at `elsie` (Intel N100 4C Quick Sync, 16 GB LPDDR5, 2.5GbE on Zyxel port 2, `3× 4 TB NVMe` RAIDZ1 pool `SSDs` = 7.13 TiB usable, 512 GB SK Hynix NVMe boot).

## Addressing & Exposure Boundary
- **Management IP (`10.77.78.122`, `vision.home.arpa`):** Private only (LAN / `wg0` / `elsie` Tailscale subnet router; **never** exposed on WAN).
  - TrueNAS UI/API: `http://10.77.78.122` (nginx pinned to `10.77.78.122:80/:443`).
  - HexOS Local: `https://1cb25a3d1938d46922e0484954116494bb1fde13.local.hexos.com:43705` (HTTPS) / `http://10.77.78.122:43706` (HTTP). Both `elsie` and `clt` Unbound exempt `local.hexos.com` in `privatedomain` so local TLS resolves without DNS rebind stripping.
  - SSH: `ssh vision` (`truenas_admin@10.77.78.122`, direct over `wg0` from `nous`, fleet key `~/.ssh/id_ed25519_fleet`).
- **Public HTTPS Ingress (`10.77.78.124:443` via OCI Always Free Relay `193.122.213.33`):**
  - Dedicated static alias `10.77.78.124` on `enp1s0` runs native TrueNAS custom Compose app `caddy` (`caddy:2-alpine`, `/mnt/SSDs/apps/caddy`), terminating Let's Encrypt TLS-ALPN-01 directly on `Vision` (true end-to-end TLS, zero 100 MB cap, HTTP/2 + HTTP/3 QUIC).
  - **OCI Always Free Relay (`vision-relay`, `$0/mo`, `us-ashburn-1` `AD-3`):**
    - Instance: `ocid1.instance.oc1.iad.anuwcljtno6dmzic632lp7lnbh552apxm462ilyyxzg2uthkk6tvdomaql6q` (`VM.Standard.E2.1.Micro`, Ubuntu 24.04 Minimal, `skip-source-dest-check=true`, `netfilter-persistent`/`iptables-persistent` purged).
    - VCN: `homelab-relay-vcn` (`10.88.0.0/16`, `ocid1.vcn.oc1.iad.amaaaaaano6dmzia3alpw7leicnm7c2v4cq4y6z62e5qfgur3q6cg4mzt73q`), Subnet `10.88.1.0/24` (`ocid1.subnet.oc1.iad.aaaaaaaackt2nfapkiceyctst52j52a2tcfnasvw42xvgzz4mk7rk4w4kcfq`), Security List (`ocid1.securitylist.oc1.iad.aaaaaaaankqh54skayaxnke2ygvrnib2la2fzoxsd2gxcz4ksslafwrxtgta`: TCP/UDP `443` + UDP `27015` + UDP `51820` `0.0.0.0/0`, TCP `22` restricted to `nous` + `elsie` WAN IPs).
    - Reserved Public IPv4: `193.122.213.33` (`vision-relay-ip`, `ocid1.publicip.oc1.iad.amaaaaaano6dmziafit6y4wnciyfy6u3gtihkiwtpr66y2akgjdndsyrnriq`, survives VM rebuilds).
    - Stateless forwarding: `nftables` DNATs TCP/UDP `443 -> 10.77.78.124:443` and UDP `27015 -> 10.77.78.124:27015` (CS2; per-source 1000 pkt/s and total 3000 pkt/s + 4 MB/s caps before the established accept) + masquerades on `wg0` (`10.77.254.5/30`, MTU `1420`, TCP MSS clamped to PMTU, BBR enabled). Zero certs or secrets live on OCI.
    - Outbound WireGuard from `elsie` OPNsense `wg1` (`10.77.254.6/30 -> 193.122.213.33:51820`, `keepalive=25`); `elsie` WAN `:443` is closed and `elsie-ddns-sync.timer` is disabled. OPNsense `wireguard` group only allows `10.77.254.5/32 -> 10.77.78.124/32:443` TCP/UDP and `:27015` UDP (cannot reach `.122` mgmt or any other LAN host).
    - Agentic OCI control: `oci-auth-sync` materializes `~/.oci/{config,oci_api_key.pem}` (`0600`) from 1Password item `oci-api` (`scope: general`) for `oci` CLI (`uv tool install oci-cli`); `ssh relay` (`ubuntu@193.122.213.33`, `~/.ssh/id_ed25519_fleet`); `vision-ctl relay` checks WireGuard + WAN probes.
  - Cloudflare `weavedweb.com` DNS-only (`proxied=false`) `A` records point `photos.weavedweb.com` and `drive.weavedweb.com` to `193.122.213.33` (residential `elsie` IP is absent from DNS).
  - `elsie` and `clt` Unbound Split-DNS resolve both hostnames directly to `10.77.78.124` (full LAN / `wg0` speed).
  - Services: `https://photos.weavedweb.com` -> Immich (`:7772`, `go/photos`), `https://drive.weavedweb.com` -> Nextcloud (`:7771`, `go/drive`), `https://read.weavedweb.com` -> Storyteller on `macmini` (`10.77.78.121:8002`), `https://surf.angl.gg` -> CS2 surf map page (surfctl `:8088`; Steam sign-in with an allowlist managed in its Admin Panel, owner SteamID64 in `/mnt/SSDs/apps/cs2-surf/surfctl.env`; Caddy injects `X-Surf-Proxy` from `SURF_PROXY_SECRET` in `/mnt/SSDs/apps/caddy/caddy.env` (0600, the app's `env_file`) and surfctl 404s anything without it; scripts on nous use the ops token in `~/.config/cs2-surf/ops-token`; repo `src/cs2-surf`, our cs2surf plugin build from `src/cs2surf-fork` pinned in `plugins/cs2surf.lock`) with the game on UDP `10.77.78.124:27015`. The `cs2-surf` custom app and the root cron job `cs2-surf host tuning` (EPP performance + C-states off only while the game runs) (TrueNAS cronjob id 36, runs `bin/vision-tune sync --cstates` every minute) come from `src/cs2-surf` (`bin/deploy`; see its PERF.md).
  - `read.weavedweb.com` hardening (Storyteller has no login lockout): `/init` and `/opds*` 404; any `Authorization: Basic` 401; reader routes `^/api/v2/books/[^/]+/read/` gated by `forward_auth` to `/api/v2/user` and served `private, no-store`; two global `rate_limit` buckets (the relay masquerades every client to one source, so no per-IP key): credential POSTs 10/min, secret-key lookups (invites, reset, device codes, app-token exchange) 120/min. Signed-in apps keep working while a bucket is full.

## Agentic Operations (`vision-ctl`)
For delegated SSH work, use `agent-run astra --net --repo DIR --brief FILE` on a host
with a route to Vision, a verified host key and the fleet identity. Scope the brief to
the required operations. Check with `timeout 15 ssh -o BatchMode=yes vision true`.
Only an explicit `--net` lets a Codex worker read the SSH identity and `op-secret`'s
token. Default networking hides them. Codex workers use the identity file directly.
The runner strips `SSH_AUTH_SOCK`.
In a Linux user namespace, OpenSSH can reject a root-owned include under
`/etc/ssh/ssh_config.d` because the owner appears as `nobody`. The runner supplies
a worker-only `ssh` on PATH for this case, including calls from `vision-ctl`.
For an older worker use `timeout 15 ssh -F ~/.ssh/config -o BatchMode=yes vision true`.
Keep host key verification enabled.

For Neon use `agent-run neon --net --repo DIR --brief FILE` or, for read-only checks,
`agent-run ask --model neon --net --repo DIR --brief FILE`. This runs all commands
outside agy's terminal sandbox as the host user, in a bwrap mount that keeps the repo
read-only, hides other providers' credentials and agent sockets, and has no `sudo`. Scope the brief to the required
operations, such as `ssh vision true` and `vision-ctl status`. Without `--net`,
Neon has web access only. Supply sanitized results to other consults. A 401 from
`http://10.77.78.122/api/v2.0/system/info` confirms HTTP reachability only.

HexOS Local is the human Command Deck UI layer on top of TrueNAS SCALE; automated and agentic operations run against TrueNAS's official API via `vision-ctl` (reads 1Password item `truenas-vision` via `op-secret`):
- `vision-ctl status` — OS, uptime, pool health/space, app states, HexOS Local & HTTPS probes.
- `vision-ctl apps` / `pools` / `backups` / `smart` — focused operational views.
- `vision-ctl api GET|POST|PUT|DELETE <endpoint> [json]` — direct TrueNAS `/api/v2.0/` calls.
- `vision-ctl immich status|config|jobs` and `vision-ctl immich api <METHOD> <endpoint> [json]` — Immich service-account API via 1Password item `immich-agent` (`scope: general`, field `password`, direct `http://10.77.78.122:7772/api/`). Supports both JSON and binary asset/thumbnail reads. Admin config/job tuning uses the dedicated service account promoted via `immich-admin grant-admin`; future image access uses opt-in Album / Partner Sharing with the service account.
- Never pass `-job` to non-job `midclt` calls (like `service.restart`), and always wrap SSH commands in `timeout`.

## Storage, Performance & Backups
- **ZFS tuning:** `SSDs` has `autotrim=on`, `atime=off`, `compression=lz4`; `recordsize=1M` on `SSDs/pool/{photos,drive}` and bulk `SSDs/backup/*` datasets; `recordsize=16K` on Postgres datasets `SSDs/apps/{immich-pg,nextcloud-pg}`.
- **Apps:** `immich` (`v3.4.2`, PG18 + VectorChord, Quick Sync `h264_qsv` + OpenVINO `v3.4.1-openvino` iGPU ML on `/dev/dri/renderD128`, `externalDomain=https://photos.weavedweb.com`, `publicUsers=false`), `nextcloud` (`35.0.3`, PG18, 5-min cron, 16 GiB upload cap), `hexos` (`1.4.10`, Local Command Deck), `caddy` (custom Compose, built locally as `local/caddy-ratelimit:2.11.9-5625512f` from `/mnt/SSDs/apps/caddy/build/Dockerfile` = caddy 2.11.9 + `mholt/caddy-ratelimit@5625512f24f6`; strips `Server`/`Via`/`X-Powered-By`, no ACME personal email, `Referrer-Policy: same-origin`). Change it through the TrueNAS API in this order: switch image on the existing Caddyfile, then write the new Caddyfile and recreate (a Caddyfile-hash label forces recreation); rollback restores `/mnt/SSDs/apps/caddy/Caddyfile.original` first, then the image. Talk to the API over HTTPS with the management cert pinned (SHA-256 `9EEE2C10...43BBA7`).
- **Maintenance:** Weekly `SSDs` scrub (Sun 00:00); 5 recursive ZFS snapshot tasks (`SSDs/pool` hourly/daily/weekly, `SSDs/backup` & `SSDs/apps` daily); NVMe SMART weekly short & monthly extended TrueNAS cronjobs.
- **Backups (3-2-1, fail-closed):**
  - `02:30` Vision cronjob: `/mnt/SSDs/backup/vision-db/run-vision-db-backup.sh` (atomic `pg_dumpall` + TrueNAS config DB + SHA-256 manifest, 14d retention).
  - `03:00` and `03:30` Vision root cronjobs: `/root/vision-r2/r2-backup photos run`, then `drive run`. Encrypted restic copies of photo originals + `vision-db`, and of Nextcloud's files, straight to the locked R2 bucket `vision-backup`. Never prune. Repo `~/src/vision-backup` (README: restore, rules). `vision-backup-check.timer` on `nous` mails about failed, stale or unlocked copies. There is no copy on `nous`.
  - `04:00` Vision cronjob: `/mnt/SSDs/backup/vision-db/sync-macmini-backups.sh` pulls `macmini`'s `srv/restic`, non-media `Backups`, `vault`, and `photos` staging over 1GbE LAN (fail-closed on `/Volumes/webweaver-HD` APFS UUID + sentinel; excludes cold `Media/` and `Docker.raw`) and pushes Copy 2 (`vision-db` + `pool/photos` originals) back to `macmini:/Volumes/webweaver-HD/Backups/vision-mirror/`.
  - `05:00` `nous` `nous-codex-history.timer`: Codex sessions to `/mnt/SSDs/backup/nous-codex` (zstd, 300 GiB quota). The only copy of sessions older than 7 days.
  - `04:30` `nous` `nous-git-mirror.timer`: mirrors all canonical bare repos to both `macmini` and `Vision:/mnt/SSDs/backup/nous-git`.
- **App auto-update:** `vision-app-autoupdate.timer` on `nous` (05:15 Eastern, after the nightly backups) upgrades Nextcloud and Immich whenever TrueNAS offers an update (majors included): `autoupdate-*` snapshots (kept 14 days), HTTPS health check, automatic rollback of the app and its Postgres dataset, `alert-mail` only on failure. `vision-app-autoupdate --dry-run` shows the plan.
- **Cloudflare Access (`weavedweb.com`):** Browser-only internal/admin subdomains (`sonarr`, `radarr`, `lidarr`, `bazarr`, `prowlarr`, `qb`, `tautulli`, `dash`, `home`, `pi`, `f1`, `pinchflat`, `tubesync`) are gated by Access app `weavedweb-admin` (`716a621d-2329-4046-9c7e-b786b12b7b9e`, policy `Only Tucker`), matching `grafana` and `teslamate`. Family & native-app endpoints (`photos`, `drive`, `plex`, `tv`, `requests`, `list`, `join`, `abs`, `audiobooks`, `lib`, `booklist`, `vault`, `notes`, `pebble`) remain directly accessible.
