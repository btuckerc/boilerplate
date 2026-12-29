# Nous agent host and inference appliance

`nous` is the default host for director (`claude`, `agy`), OMP and Herdr sessions
and serves local inference. It is chezmoi machine `nous`, role `agent-host`: an
allowlist applies only `~/.claude`, `~/.gemini`, `~/.omp/agent`, skills, the mise
pin file and hook, Herdr config, `.gitconfig` and the
`agent-*`/`agy`/`omp-*`/`decent-angl-*`/`op-secret`/`opnsense-*` helpers. Its
shell rc files, services and packages stay host-owned. `omp-baseline apply`
installs only the agent toolchain there; the host-local
`~/.config/mise/conf.d/agent-host.toml` disables the workstation tools.

- Home base: `~/hearth` (chezmoi `home/hearth`, agent-host only). Its
  `AGENTS.md` holds only non-inferable instructions (where projects go, the
  inbox, per-project `AGENTS.md` policy); overviews stay here, because context
  files that summarize a repo raise cost without raising success
  (arXiv 2602.11988). `inbox/` holds ideas, `bin/new-project` creates a repo
  plus bare remote, and `src`/`git`/`boilerplate`/`evals`/`models` are
  shortcuts. Interactive shells that start in `~` land there (host-local
  `.bashrc`).
- Repos: `~/src` → `/srv/workspaces/repos`. Active entries are symlinks into
  `mac-20260923/` (the MacBook `~/src` mirror, including uncommitted work);
  09-20 imports stay under `imported-*` and replaced real directories under
  `.pre-mac-20260923/`. Bare repos: `/srv/workspaces/git/<name>.git`
  (`nous` remote, local path on this host). Migration scripts and the resumable
  transfer live in the MacBook's `~/.local/state/nous-migration/`.
  `nous-git-mirror.timer` (chezmoi, enabled once by hand) pushes `--mirror`
  copies of every bare repo to the mini's `/Users/admin/srv/git` nightly at
  04:30; there is no other backup of nous. Machine-local git settings (the gh
  credential helper) live in `~/.gitconfig.local`.
- Auth: the CLI is a broker client via host-local `~/.omp/agent/.env`
  (`OMP_AUTH_BROKER_URL`) and `~/.omp/auth-broker.token`. The broker
  (`omp-auth-broker.service`) stores credentials under
  `~/.local/share/omp-serve-pilot/agent`. OMP cloud inference uses only Codex.
  Add a Codex OAuth account from the MacBook with
  `ssh -t -L 1455:127.0.0.1:1455 nous omp-broker-login openai-codex`.
- `~/.omp/agent/host.yml` (via `PI_CONFIG_FILES`) disables the `computer`
  prelude: nous has no desktop. Mac computer use goes through the `mac` MCP
  server (Peekaboo over SSH, background-only) in `~/.omp/agent/mcp.json`. The
  Mac's forced command must be `env PEEKABOO_DISABLE_TOOLS=browser peekaboo
  mcp --bridge-socket <Peekaboo.app bridge.sock>`: the env var alone falls back
  to an ungranted local host, and the browser tool breaks Bridge startup.
  Peekaboo.app must be running (login item) for screenshots; if the bridge
  reports `bridge.sock` unavailable while the app runs, quit and reopen it.
  Keep the entry's ssh `ConnectTimeout=3` because `omp -p` waits for MCP
  startup before its first request, even when the Mac is asleep. Claude Code
  registers the same server at user scope in host-local `~/.claude.json`
  (`claude mcp add-json -s user mac '{"type":"stdio","command":"ssh","args":[…]}'`
  with the `mcp.json` args); check with `claude mcp get mac`.
- `xdg-desktop-portal{,-gtk}.service` are user-masked (host-local, not
  chezmoi). `libwebkit2gtk-4.1-0` (Tauri builds) pulls them in, but with no
  display the GTK backend exits and the portal times out on every D-Bus
  activation (headless Chrome, Node CLIs). Masked, activation fails immediately.
- Mac shell: `ssh mac` (host-local `~/.ssh/config`, key
  `~/.ssh/id_ed25519_fleet`, authorized on the Mac with `from=` nous's
  tailnet IP). nous publishes boilerplate to GitHub through a repo-scoped
  deploy key (`~/.ssh/boilerplate_deploy`, host alias `github-boilerplate`,
  the push URL of `origin`); `master` refuses force-pushes and deletion.

OMP Serve runs from `~/.local/share/omp-serve-pilot/` using the active
`~/.local/share/omp-serve-central/agent` profile. Preserve its cloud roles,
independent auth and sessions. Read `~/src/omp-serve/README.md` and
`docs/omp-workspace-hosting-2026-09-19.md` for deployment details.

- SSH: `ssh tux@nous`; MacBook also has a local `ssh nous` alias using its
  existing `~/.ssh/id_rsa`, with agent forwarding disabled. Link other
  hosts with `fleet-ssh` (wizard, or `link HOST --direction both|to|from`,
  `status`, `unlink`), run on the new host: one password prompt for the
  target; afterwards `ssh <tailnet name>` works. Keys are each account's
  `~/.ssh/id_ed25519`; authorized lines are `from=`-pinned and tagged
  `decent-angl-fleet:<user>@<fqdn>`; names get only `User`/`HostKeyAlias`
  blocks generated into `~/.ssh/config.d/decent-angl-fleet.conf`; records in
  `~/.local/state/decent-angl/fleet-ssh.json`. Never copy private keys.
- API: `http://nous:8080/v1`; health: `http://nous:8080/health`.
- OMP uses the built-in, no-auth `vllm` provider at
  `http://100.83.125.83:8080/v1`, configured in
  `~/.omp/agent/models.yml` and `~/.omp/agent/config.yml` (chezmoi sources
  `private_models.yml` and `private_config.yml` under
  `home/private_dot_omp/private_agent/`). That address is `nous-router`, which
  loads the model a request names: `Swift-1.5-Flash-Next` (smart, default),
  `Qwen4-35B-A3B` (fast), or `nous` for whichever is loaded. `nous-model` lists
  and swaps them (`docs/nous-inference.md` § Two models behind one address).
  `llama.service` itself answers on loopback 8080. The fast model runs on
  vLLM (`vllm-rdna4`) through `nous-serve`. The model takes text and image
  input and has a 262,144-token context. `utils/nous/serve/production.toml`
  pins the rootfs, GPTQ INT4 dense checkpoint, cache home and sampling. The
  build uses upstream PR #71659 with extensions rebuilt for gfx1201 and the
  overlay in `/srv/workspaces/repos/vllm-rdna4`, which documents each
  `VLLM_RDNA4_*` knob. To roll back, install the rollback spec as
  `/etc/nous-inference/serve.toml` and restart. For a vLLM rollback, recalibrate
  once the service has settled and is idle (`sudo -n llama-speedcheck --calibrate`).
  For `utils/nous/serve/qwen4-llamacpp-1579b0254.toml` (llama.cpp Qwen4, one slot),
  also disable `llama-speedcheck.timer`. For `utils/nous/serve/daisyrose-1.13.4.toml`
  (DaisyRose-27B on radiance), also revert the client rename.
- Service: `llama.service`; unit source `utils/nous/llama.service`; serve CLI
  source `utils/nous/serve/`, installed as `/usr/local/bin/nous-serve` and
  configured by `/etc/nous-inference/serve.toml` (synced from
  `utils/nous/serve/production.toml`). Model weights live under
  `/srv/models/vllm`. Service configuration is machine-local under
  `/etc/systemd/system`, not workstation chezmoi state. No Mesa drop-in is
  used: vLLM runs ROCm/HIP.
- Run at most 4 local children at once (`--max-num-seqs 4` in
  `utils/nous/serve/production.toml`). The spec enables prefix caching without
  an extensible KV cache or host prompt cache. `llama-speedcheck.timer` restarts
  production when ROCm decode is stuck in its slow state (ROCm/ROCm#6347). A stop
  drains in-flight replies for up to 120 s. New requests meanwhile get HTTP 500.
- CPUs 8-11 belong to `llama.slice` (the production service). `system.slice`
  and `user.slice`, including agents and GPU leases without `--slice`, run on
  0-7,12-31 (`utils/nous/cpu-reserve/`). Do not widen them without measuring decode under load.
- Exclusive GPU experiments must use the root-owned helper (source and install
  steps: `utils/nous/gpu-lease/`, `docs/nous-inference.md` § GPU lease):
  `llama-yield --runtime 3600 [--slice llama.slice] -- COMMAND [ARG...]` (from
  the desired working directory). It runs as `tux` in the singleton
  `llama-yield-gpu.service`, refuses concurrent leases or active Bonsai, orders
  production shutdown before the command, and uses systemd `ExecStopPost` to
  restore production after success, failure, caller death or timeout; a
  TERM/INT/HUP to the caller stops the lease under its lock once the start job
  is done, and the caller restores production again after every lease. Default
  runtime is one hour; `--runtime` accepts 1–86400 seconds. `--slice
  llama.slice` puts the lease on production's CPUs 8-11 (benchmarks need it).
  `--env NAME=VALUE` passes additional environment; HOME/USER/LOGNAME/PATH are
  preserved/set automatically. Never manually stop production for benchmarks
  or detach GPU work from the lease.
- Inference candidates (engines, builds, quants, settings) are measured with
  `utils/nous/eval/nous-eval` (`docs/nous-eval.md`), which leases the GPU
  itself and checks production health afterwards.
- During leases, `llama-placeholder.service` owns loopback 8080.
  Every path/method returns HTTP 503 with `Content-Type: application/json`,
  integer `Retry-After` seconds remaining and
  `{"error":{"code":503,"type":"unavailable_error","message":"nous GPU is in use by LABEL; inference resumes when it finishes, by HH:MM UTC at the latest.","resume_at":UNIX_SECONDS}}`.
  The public label defaults to the command basename; `--label LABEL` overrides
  it (1–80 printable characters, no secrets). Deadline/label come from the
  actual lease into root-written `/run/llama-yield/lease.json`. Tailscale Serve
  preserves this response. Benchmarks use separate ports, never 8080.
  The lease's `PropagatesStopTo` stops the placeholder, and cleanup also
  synchronously stops it; llama's `Conflicts`/`After` drop-in orders production
  starts after port release. Reverse `BindsTo`/`PartOf` bindings would pin the
  transient lease name and prevent subsequent leases, so are not used.
  No ordering edge to the lease avoids a cleanup deadlock. The watchdog repairs
  missing placeholders for active leases and
  stops stale ones; HTTP 503 does not count as production being up.
- `llama-watchdog.timer` checks every two minutes; after more than
  five inactive minutes it starts enabled llama only without an active lease
  or active/transitioning Bonsai. Both lease cleanup and watchdog respect
  disabled llama. Intentional long stops must use
  `sudo systemctl disable --now llama.service`; resume using
  `sudo systemctl enable --now llama.service`. Inspect
  `journalctl -u llama-watchdog.service -u llama-yield-gpu.service`.
  Policy probes: `llama-yield --watchdog --dry-run --assume-bonsai-active`
  and `llama-yield --watchdog --dry-run --assume-llama-disabled`.
  After a lease, verify `systemctl is-active llama.service` and HTTP 200 from
  `curl -f http://127.0.0.1:8080/v1/models`; restore starts asynchronously.
- GPU power: `/etc/udev/rules.d/80-nous-r9700-runpm.rules` pins
  `power/control=on` for 0000:03:00.0. Without it the R9700 enters BACO
  runtime suspend when idle, which evicts the loaded model to system RAM/swap
  (dmesg "SMU is resumed successfully!"). `vm.swappiness = 10` lives in
  `/etc/sysctl.d/90-nous-inference.conf`. OverDrive/undervolt is unavailable
  (ppfeaturemask bit 0x4000 clear); decode already runs at the 300 W cap.
- NIC: onboard I226-V (`igc`, `eno2`, 0000:09:00.0) can stop receiving with
  carrier and tx up. The `81-nous-i226-aspm.rules` udev rule disables its
  PCIe ASPM L1. `nous-nic-watchdog.timer`
  (every minute) bounces `eno2` after 3 min of frozen `rx_packets` plus
  unreachable gateway, rebinds `igc` after 6. Unreachable nous: check sysstat
  `sar -n DEV` and `journalctl -u nous-nic-watchdog` before assuming a hang.
  Sources: `utils/nous/nic-guard/`, `docs/nous-inference.md` § NIC guard.
- Docker is rootless only (user `docker.service`, context `rootless`, data
  `/srv/workspaces/docker`). Rootful docker/containerd are masked and `tux` is
  not in the `docker` group. Never unmask them, re-add the group or point
  `data-root` at the small `/` filesystem. Containers cannot touch `eno2`,
  host routes or firewall. § Rootless Docker in `docs/nous-inference.md`.
- Memory (128 GB DDR5 since 2026-10-01; was 32 GB). Guard added after the
  2026-09-28 OOM freeze (then RAM-backed `/tmp` held ~10 GiB of agent scratch,
  plus 11 agent sessions and llama's then 8 GiB host prompt cache):
  `nous-tmp-clean.timer` (see Disk and retention below) sweeps idle `/tmp`
  scratch; `earlyoom` (`-m 5,3 -s 10,5`) kills single
  processes before the kernel OOM path thrashes the host, preferring
  chrome/pytest/compilers and avoiding vLLM (`vllm`, `VLLM::EngineCor`),
  llama-server, sshd, tailscaled, herdr, omp and claude. llama has `OOMScoreAdjust=-500`; swap is a 32 GiB swapfile at
  `/srv/models/.swap/swapfile` (keep that directory 0755); zswap (lzo, 10%) is
  on via GRUB; `tmp.mount` is masked, so `/tmp` is ext4 on `/`. Never cap the
  whole herdr/agent tree or set llama `MemorySwapMax=0` (rejected:
  performance/capability cost). A long build loop may get its own scope at ~2x
  measured peak `MemoryMax`, no CPU quota (Emerald hill-climb:
  `emerald-hill-dev.scope`, 16G). `omp-chrome-reaper.timer` stops an OMP
  headless Chrome after 30 min of zero tree CPU (`browser.idleCloseSec` closes
  tabs only; OMP relaunches Chrome on next use). Sources and install:
  `utils/nous/memory-guard/`, `docs/nous-inference.md` § Memory guard.
- Fleet inventory: `~/.config/decent-angl/fleet.json`, role `inference`.
  `decent-angl-doctor --fleet` uses stock SSH commands plus HTTP checks and
  does not expect the workstation doctor or baseline on nous.
- Read-only inspection: `ssh tux@nous 'systemctl status llama.service;
  systemctl --failed'`. Logs: `journalctl -u llama.service`.

## Disk and retention

- **Partitions**: `/` 160G ext4 (`/dev/nvme0n1p2`); `/srv/models` 1T xfs
  (`/dev/nvme0n1p3`, keep ≥100 GiB free);
  `/srv/workspaces` 678G btrfs (`/dev/nvme0n1p4`, keep ≥50 GiB free reserve).
  `/tmp` is ext4 on `/` (`tmp.mount` masked), not tmpfs.
- **Automated cleanup and caps**:
  - `nous-tmp-clean.timer` (system, every 15 min, `/usr/local/sbin/nous-tmp-clean`,
    source `utils/nous/memory-guard/`): deletes idle, unreferenced top-level
    `/tmp` entries owned by `tux` (uid 1000) after 12 h unmodified (2 h when
    `MemAvailable < 25%`), skipping live process refs, sockets/FIFOs, foreign
    mounts, and `.`/`tmux-`/`ssh-`/`systemd-private-`/`snap-private-tmp`.
    `/tmp/claude-1000` is a bind mount (fstab) of `/srv/models/.from-root/claude-scratch`.
    The `/tmp` rule skips mounts, so `/etc/tmpfiles.d/claude-scratch.conf` ages it per file (10 d).
  - Also bind mounts from `/srv/models/.from-root/`: `~/.cache/{kinfolio-check,blood,blood-lab,blood-lab-suite}`.
    Undo: unmount, copy back, remove the fstab line.
  - `/srv/models/.scratch`: the place for large downloads, SDKs, builds and new caches (same file, 10 d).
  - `agent-run`: removes `child/tmp`, audit `tree/` and leftover `candidate.tar`
    when a run ends. `agent-run gc --scratch-only [--older-than DAYS] [--dry-run]` removes
    what is left of them and, for verified runs that ended >7 d ago, that run's
    own harness transcripts (Claude `<uuid>.jsonl` + `<uuid>/`,
    Antigravity `conversations/<uuid>.db*` + `brain/<uuid>`), recording
    `transcripts_pruned_at` in `meta.json`. A run is alive exactly while its
    `runner.lock` is held; `gc` skips those. `events.jsonl` is kept.
  - `nous-disk-hygiene.timer` (chezmoi user timer on `agent-host`, daily `03:30`
    + up to 30 min jitter, `Persistent=true`, `TimeoutStartSec=infinity`,
    `Nice=19`, `IOSchedulingClass=idle`; `~/.local/bin/nous-disk-hygiene`,
    skips open/cwd/exe/mapped paths via `/proc`, removes fd-relative via
    `O_NOFOLLOW`):
    1. `agent-run gc --scratch-only --older-than 1` (no subprocess timeout;
       scratch >1 d; verified run-owned child transcripts >7 d)
    2. `~/.local/state/council/*/tree-r*`: export dirs >3 d (put renders/media
       in `/srv/workspaces/media`, not council state)
    3. `/srv/models/.kinfolio-build`: Cargo target folders (`CACHEDIR.TAG` or
       `.rustc_info.json`) where nothing was written for 2 h lose
       `debug|release/{.fingerprint,incremental,build,deps}`. Shared and release
       folders (`next*`, `release-target`, `repo-target`, `product`, `aside`,
       `side`, `spread`) wait 24 h. Built programs, `*rollback*` folders and any
       folder holding a `.keep` file stay.
       Never a target that a process has open, builds into
       (`CARGO_TARGET_DIR`) or works beside, or that a job waits for
       (`NOUS_DISK_HYGIENE_QUEUE`). Linked, shared targets are resolved first.
       Stops while a Kinfolio check or release holds its lock. `CLEARED.txt` is
       left in each cleared folder. Undo is the next `cargo build`.
    4. The same for target folders idle >1 d in agent scratch (`/tmp/claude-1000`),
       `~/.t3/worktrees`, `/srv/workspaces` (its top-level checkouts, not `repos`),
       `/srv/workspaces/repos/worktrees` and `/srv/workspaces/media/kinfolio`.
    5. Blood: `blood cache prune` to 6 GB (2 GB per lab cache). Lab stores idle >14 d go.
    6. `~/.local/lib/redapp/releases`: keeps the live one, the newest 5 and the last day.
    7. Superseded versions of the agent CLIs, except the highest one of each and running ones.
    8. Caches: `uv cache prune` weekly (`UV_LOCK_TIMEOUT=60`, never `--force`,
       stamp in `~/.local/state/nous-disk-hygiene/`; skips without stamping if
       the cache lock is busy so it retries next day)
  - Low space: hourly `nous-fleet-health --refresh` mails once a day per part
    below its limit (`/` 40, `/srv/models` 110, `/srv/workspaces` 60 GiB), and when `/`
    loses 10 GiB in a day. Mail about `/` lists what grew (samples in `~/.local/state/nous-fleet/disk.json`).
    Under 40 GiB on `/` or 100 on `/srv/models` it also starts
    `nous-disk-hygiene` at once.
  - Agent session records (grow up to 20 GB a day, screenshots are stored as
    text): `~/.claude/projects` is a bind mount (fstab) of
    `/srv/workspaces/home-tux/.claude/projects`, zstd-compressed.
    `~/.omp/agent/sessions` and `~/.local/state/agent-runs` are links to the same place.
  - Codex history: `nous-codex-history.timer` (05:00) copies every session to
    `vision:/mnt/SSDs/backup/nous-codex`, then removes local records idle >7 d whose checksum
    matches there, that nothing has open and that no newer fork reads. Nothing else removes them. Vision is then the only copy (daily snapshots, 14 d).
    `nous-codex-history list|restore ID`. Codex's own SQLite files stay on nous.
  - Cold folders: `nous-cold put|get|list` (host-local) keeps encrypted copies
    in the private R2 bucket `nous-cold`. A `MOVED-TO-R2.md` marks each one.
  - journald (`/etc/systemd/journald.conf.d/99-nous-disk-guard.conf`):
    `SystemMaxUse=1G`, `SystemKeepFree=10G`, `MaxRetentionSec=30day`.
  - apt (`/etc/apt/apt.conf.d/90-nous-disk-guard.conf`):
    `APT::Periodic::AutocleanInterval "7"`, `MaxAge "14"`, `MaxSize "300"`
    (rsyslog logrotate stays distro-owned).
- **Never auto-removed (and remaining manual items)**: interactive harness
  sessions (`~/.omp`, `~/.claude/projects`,
  `~/.gemini/antigravity-cli`, `cleanupPeriodDays` 3650 stays) and top-level
  harness files (tokens, settings, non-conversation DBs, history); unverified or
  failed `agent-run` transcripts; `agent-run`
  receipts (`meta.json`, `result.json`, `result.patch`, `brief.md`, `packet.md`,
  `prompt.md`, `schema.json`, `events.jsonl`); agent worktrees (`agent-run gc ID`
  / `agent-run gc --older-than DAYS` stays a manual director action); credentials
  and archives.
- **One-time actions done 2026-12-09**:
  - Hugging Face hub cache relocated to `/srv/models/hf-cache/hub`, symlinked
    from `~/.cache/huggingface/hub` (HF tools follow the symlink;
    `~/.cache/huggingface/token` and siblings stay on `/`).
  - Archived one-off state to `/srv/workspaces/archive/2026-12-09/` with
    `MANIFEST` (`$HOME`-relative): `.local/state/winstream/results`,
    `.local/state/council/2026-12-04-catan-video-v4/{renders,v5,v6,audio,frames}`.
  - Ran one-time `journalctl --vacuum-size=1G` and `apt-get clean`.
- **Install / enable / inspect** (from `~/src/boilerplate` on nous;
  `utils/nous/disk-guard/install` installs only the journald/apt drop-ins and
  restarts `systemd-journald`; `nous-tmp-clean` and its unit are installed from
  `utils/nous/memory-guard/`):
  ```sh
  decent-angl-sync reconcile
  sudo utils/nous/disk-guard/install --dry-run
  sudo utils/nous/disk-guard/install
  sudo install -m 0644 utils/nous/memory-guard/nous-tmp-clean.service /etc/systemd/system/ && sudo systemctl daemon-reload
  systemctl --user daemon-reload && systemctl --user enable --now nous-disk-hygiene.timer
  nous-disk-hygiene --dry-run; nous-tmp-clean --dry-run
  journalctl --user -u nous-disk-hygiene; journalctl -u nous-tmp-clean
  ```

Current host hardware is an AMD Radeon R9700; preserve the existing loopback
API and Tailscale Serve exposure boundary.


The host manager is `/home/tux/ai-stack.sh`; `/usr/local/sbin/ai-stack` is a
symlink to it. Use `ssh nous 'ai-stack status'` or
`doctor`, and `ssh -t nous ai-stack` for its menu. Edit the home script;
do not install a second copy.

Bonsai is retired from the active catalog and launcher. Historical weights and
evaluation records remain on the host/repository, but ordinary clients must
not start or select `bonsai.service`; the active endpoint is the
address on port 8080. Swap models only with `nous-model`.

The root-owned service-control policy remains historical host state; broad sudo
requires the user. Preserve the existing manager rather than reinstalling it.

The MacBook T3 Nous instance uses `~/.local/bin/opencode-baseline` (mise-pinned
OpenCode) and managed `~/.config/opencode/opencode.json`. It offers both nous
models with text and image input. See `opencode.json` for client
limits and `utils/nous/serve/production.toml` for the server spec. Selecting a T3
model that is not loaded swaps it in (1-2 minutes).

For tested harness compatibility, measured tool calls, and the Pokémon
experiment integration plan, read
`~/src/boilerplate/docs/nous-inference.md`. A responding `/v1/responses`
endpoint alone does not establish Codex tool compatibility.

Expanded results and established-benchmark research:
`~/src/boilerplate/docs/nous-model-evaluation-2026-09-19.md`. DeepSeek V4.1 Flash
is too large for practical local inference on this host. Keep the distinction
between model screening and verified project performance.

`omp-local` (profile `local`) runs all model inference on nous (Swift 1.5 by default)
with cloud model providers disabled, while web search uses the profile's
third-party web providers. It shares the built-in vLLM endpoint.

Local models are opt-in: the managed OpenCode config does not force a model,
restrict other providers or tune global build/plan agents. `nous-worker`
launches the loaded nous model with per-process settings, JSON events and
resumable session IDs. This works from a T3 terminal-capable main thread as a
subprocess; it is not native Codex `spawn_agent` support. Read
`docs/nous-inference.md` for invocation and tested limits. The `local-workers`
skill carries the concise cross-thread recommendation: use a bounded worker
when useful. Do not change main-thread model defaults merely because local
models are available.

Laya has an isolated CPU evaluation environment at
`~/.local/share/nous-triage-eval/` on nous. It is not a service or default
router: both tested checkpoints missed important escalation cases. Keep all
model execution on nous. Results and reproduction material are in
`docs/omp-execution-policy-2026-09-19.md` and `utils/nous/triage-eval/`.
