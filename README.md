# Boilerplate dotfiles

This repository is the shared chezmoi source for macOS and Linux hosts. It keeps
shell, editor, terminal, tool, and host-specific configuration in one reviewed
Git baseline.

## Fresh host

```sh
mkdir -p ~/src
git clone https://github.com/btuckerc/boilerplate.git ~/src/boilerplate
cd ~/src/boilerplate
./setup --plan
./setup
```

`setup` installs chezmoi if needed, links `~/.local/share/chezmoi` to this
checkout, initializes host data, runs prerequisite/tool hooks, and verifies OMP,
Codex, and shared skills. Account logins and OS permission prompts remain local.

## Daily workflow

1. Author in a worktree of this checkout:
   `git -C ~/src/boilerplate worktree add ~/src/boilerplate-wt/<task>`.
   Uncommitted edits in `~/src/boilerplate` itself hold back applies.
2. Preview: `chezmoi -S ~/src/boilerplate-wt/<task> diff`.
3. Review and commit there, then land with `git merge --ff-only` in
   `~/src/boilerplate`.
4. Publish and apply the committed baseline:
   ```sh
   decent-angl-sync reconcile
   ```

On another host, `decent-angl-sync reconcile` publishes reviewed local commits
when needed, fast-forwards, and applies committed state. The scheduled `guard`
converges without publishing. See [UPDATING.md](UPDATING.md) for the complete
publish/apply, recovery, and validation workflow.

## Tool ownership

`mise` owns language runtimes and CLI tools through exact pins in
[`home/dot_config/mise/config.toml`](home/dot_config/mise/config.toml). Homebrew
owns system packages, libraries, and GUI applications listed in
[`home/Brewfile`](home/Brewfile); do not duplicate mise tools there. Changed
pins install through `decent-angl-sync reconcile` and each host's guard.

## Agents and Herdr

Claude Code (`claude`, Opus 5.5 high on Tucker's Claude login) and Antigravity
CLI (`agy`, Gemini 4 Neon on Tucker's personal Google login, pinned via
`http:antigravity` and launched through the `agy` wrapper) are the peer
directors. One shared template
([`home/.chezmoitemplates/director-rules.md`](home/.chezmoitemplates/director-rules.md))
renders `~/.claude/CLAUDE.md` and `~/.gemini/GEMINI.md`. User settings and
hooks are merged non-destructively from
[`home/private_dot_claude/`](home/private_dot_claude) and
[`home/private_dot_gemini/`](home/private_dot_gemini), preserving Herdr hooks
and local choices while installing `agent-launch-guard` (`PreToolUse` in both
harnesses) to refuse detached or grouped `agent-run` calls. Since Google's
2026-12-01 Antigravity terms (clause 6) allow calling the unmodified harness
headless or from another harness, agents may run `agy`; they still never use its
OAuth token outside agy. Both directors delegate through
`agent-run` (Neon, Sol and Astra workers in their own worktrees, read-only consults,
release audits, local Qwen runs), with receipts under
`~/.local/state/agent-runs/`. A receipt is `ok` only when the child's own
transcript shows the expected model and effort on every request, only the
lane's tools, and no subagent or MCP call. `attestation_evidence` identifies
Codex's `rollout`, Claude's `transcript`, or local
`omp-session-worker-writable` evidence: local model/effort evidence is not an
independent attestation. Local Qwen workers have only read, edit, write, grep
and glob tools; the director runs acceptance checks. They run under `bwrap`
(the runner attests it) on a minimal root: system directories, the OMP and
Python installs, the detached worktree (writable, without Git metadata) and the OMP
launch inputs (read-only), and no host network except a relay to the model.
The caller's checkout is not visible, so anything a worker needs must be
committed or in the brief. `/tmp`, `/run` and `~/.cache` are private scratch
discarded at exit. Every `.omp` directory from OMP's working directory up to
HOME shows as empty inside (a linked `.omp` there, or an input inside one, is
refused), so a reviewed repository cannot add OMP plugin tools. Local inputs may not be HOME, an ancestor of it, or inside a
hidden directory directly under it other than `~/.local/state/{council,model-eval,briefs}`. Codex Sol and Astra
workers exclude implicit `/tmp` and `$TMPDIR` writes; their only writable
roots are the worktree and `RUN/child/tmp`, also their `TMPDIR`, `TMP` and
`TEMP`; other lanes retain their temporary-directory environment, with local
workers using private `/tmp`. Runs remove `RUN/child/tmp` (and audit `tree/` and leftover `candidate.tar`)
automatically on finish before writing the finished receipt (skipped if child stop is unconfirmed or any recorded child pid/pgid is alive). `gc --scratch-only [--older-than DAYS] [--dry-run]`
prunes scratch (`child/tmp`, audit `tree/` and `candidate.tar`, local temp artifacts) and, for verified finished runs ended >7 days ago, that run's own child harness artifacts (Codex rollout, Claude `<uuid>.jsonl` + `<uuid>/`, Antigravity `conversations/<uuid>.db*` + `brain/<uuid>`, recording `transcripts_pruned_at`); it never removes interactive harness sessions, `~/.omp`, pre-upgrade runs lacking `transcript_verified`, top-level harness files, worktrees, receipts, or `events.jsonl` (used daily by `nous-disk-hygiene.timer` on nous). Plain `gc` (a manual director action) removes
the worker worktree and temporary files, keeping sessions and receipts. Every `gc` mode checks recorded child pid/pgid liveness (for any run) and `/proc` references (`cwd`/`root`/`exe`/`fd`/`maps`; unavailable `/proc` reports unknown and skips/refuses) before settling or rewriting any receipt. `accept` checks `runner.lock` and all `gc` preconditions up front before staging (unless `--keep`).
GC persists worktree-removal progress before temporary cleanup. If cleanup
fails, `gc_tmp_error` records the error; rerun `agent-run gc ID` to retry
without repeating worktree removal. Temporary cleanup walks relative to
directory descriptors without recursion or following symlinks.
BSD user flags are cleared on directories via `dir_fd` where supported (non-directories are never chmodded or chflagged; there is no absolute-path `lchflags` fallback, and ACL entries are not cleared automatically). Any entry that cannot be removed is logged and cleanup continues with remaining entries.
`gc --older-than 0` considers all finished runs without `gc_at`, continues after
individual failures and exits 1 if any fail. A missing caller repository does not prevent
removal of its safely named worktree; `worktree_removed_without_repo` records
that cleanup mode.
As a backstop, `sol` and `local` still refuse a caller checkout under
`/tmp` or `$TMPDIR`. Every launch also refuses state, slot-lock or run
directories overlapping those temporary roots or the worker-worktree root;
only the designated `RUN/child` subtree is writable inside a local run.
`result.patch` applies to the advertised base and is saved before transcript
verification. Runner Git commands ignore worktree attributes and disable
filters, hooks, fsmonitor, external diffs and textconv regardless of Git
version; `GIT_ATTR_SOURCE` requires Git 2.40+ (nous has 2.53, mac has 2.56).
Trusted global excludes are preserved. Worker outputs must be regular,
non-symlink files; FIFOs cannot block settlement. Verification reads are
bounded to 512 MiB total and 16 MiB per JSONL line; `worker_bytes_read` records
the total in `meta.json`. Exceeding a limit leaves the patch intact and the
receipt unverified. Workers cannot launch
`agent-run` recursively. `meta.json` lists files a `--setup` step changed.
`--setup` is director input: it runs unsandboxed in the worktree with the
director's own rights before the worker starts. Setup keeps director SSH,
IPC and temporary-directory settings, but drops session identity and provider
credential variables; it is not marked as an agent-run child.

Cloud runs can search and fetch public sources. Keep private content and
secrets out of public requests. In `meta.json`, `web` lists configured web
grants and `network` records whether sandbox commands get network access.
Neither guarantees a site is reachable.

- Codex uses live search and checks command networking on every rollout
  turn. Consults and audits use read-only profiles. Audit inputs are the
  exported candidate, packet and any repair diff. Sol and Astra workers
  have network access by default while commands can read the director's
  files. Use trusted tasks and dependencies. `--no-net` disables worker
  command networking while leaving hosted search on. `--net` still works.
- Claude consults offer WebSearch and WebFetch without a shell. Neon uses
  `search_web` and `read_url(*)` for URL reads and sandbox web requests.
  agy's transcript shows tool calls, not the effective network policy.
- Isolated `agent-run local` and `ask --model local` allow only the model
  relay. Interactive `omp-local` keeps inference local and can use third-party
  search and URL reads. OMP's `read` tool fetches URLs.

`agent-quota` prints the percent used of the Claude, Codex and agy Gemini quotas (rounded up to 0.1, so a figure over a threshold never displays under it); agy reports its own through `agy -p /usage`. `--json` adds each window's UTC reset time. `agent-triage`
(formerly `omp-triage`) is an optional advisory that names the lane a request
fits. The status line shows fleet guard markers (`fleet: config drift`,
`nous inference down`) as OMP's does, and `omp-board` accepts a Claude Code
session as a board lock owner. OMP remains for the zero-cloud `omp-local`
session and legacy Codex-only roles.

Herdr is pinned through mise and configured at `~/.config/herdr/config.toml`.
Run `herdr` once, start each `claude`, `agy` (or `omp`) session in its own workspace
or tab, and detach with `Ctrl-b q`; running sessions stay attached to the local
Herdr server. `herdr integration install claude|codex|antigravity-cli` supplies
working/blocked/idle state and native session restore. `agent-run` strips
`HERDR_*` from its children, so workers never report into the director's pane.
Runtime sessions and saved SSH-machine profiles remain machine-local.

Reverting the director commit returns `.claude` to the global ignore list, so
chezmoi stops managing it but leaves deployed files behind. After the revert
reconciles, on each agent host remove `~/.claude/CLAUDE.md` and
`~/.local/bin/{agent-run,agent-quota,agent-triage,claude-statusline,council-yield}`, drop the
skill links with
`find ~/.claude/skills -maxdepth 1 -type l -lname "$HOME/.local/share/decent-angl/*" -delete`,
and strip the owned settings keys:
`jq 'del(.model, .modelSettings["claude-opus-5-5"].effortLevel, .permissions.defaultMode, .skipDangerousModePermissionPrompt, .attribution, .cleanupPeriodDays, .statusLine, .env.DISABLE_AUTOUPDATER)' ~/.claude/settings.json`
(write the result back). Receipts under `~/.local/state/agent-runs/` stay as
history.

## Terminal font

macOS Ghostty uses [Obel Mono](https://typographic.systems/obel-mono) 1.000
(SIL OFL 1.1): regular at 400, bold at the ExtraBold instance, and cell height
16% to keep Meslo's line rhythm. `run_onchange_after_07-install-obel-mono`
installs pinned, hash-checked TTFs on macOS and Linux desktops, into
`~/Library/Fonts` or `~/.local/share/fonts/obel-mono`; existing hosts get it
through `decent-angl-sync reconcile --with-scripts` (the reviewed font hook).
The always-masked "Obel Mono Masked" family is installed for apps without font
feature settings. Linux Ghostty and kitty stay on JetBrains Mono until Obel
Mono is verified on screen there. macOS kitty keeps Meslo because CoreText does
not flag Obel Mono as monospace, so kitty there falls back to Menlo.

Feature `ss01` masks recognised secrets (`ghp_`, `sk-`, `TOKEN=`,
`Authorization: Bearer`, …) after their first four characters. Only pixels
change: copy, paste, files, and history keep the real value. The part of a key
that wraps onto the next line, and unrecognised formats, stay visible. For one
unmasked window, run `open -na Ghostty --args --font-feature=-ss01`.

## Where things live

| Path | Contents |
| --- | --- |
| [`setup`](setup) | Fresh-host bootstrap and plan mode |
| [`home/`](home) | Chezmoi source tree (`.chezmoiroot` points here) |
| `home/dot_config/` | XDG configuration: shell, mise, terminals, editors, and tools |
| `home/dot_local/bin/` | Installed local commands, including `decent-angl-sync` |
| `home/.chezmoidata/` | Fleet roles, package managers, and UI data |
| `home/private_dot_claude/` | Claude Code director settings and rules |
| `home/private_dot_codex/` | Codex configuration and baseline README |
| `home/private_dot_gemini/` | Antigravity CLI (`agy`) director settings, hooks, skills manifest, and rules |
| `home/private_dot_omp/` | OMP configuration |
| [`utils/`](utils) | Baseline checks and maintenance scripts |
| [`docs/`](docs) | Reference and operational notes |
| [`UPDATING.md`](UPDATING.md) | Publish, reconcile, guard, recovery, and validation |

Host names, fleet roles, and package managers are in
`home/.chezmoidata/decentangl.yaml`.

## Troubleshooting

Start with the sync and health summaries:

```sh
decent-angl-sync status
decent-angl-doctor
decent-angl-doctor --fleet
chezmoi diff
mise doctor
```

Useful verified gotchas:

- `~/.local/share/chezmoi` must point to `~/src/boilerplate`; on an existing
  host, `decent-angl-sync adopt-source` preserves the old source before linking.
- The guard excludes `run_*` hooks but runs `omp-baseline apply` once per revision,
  installing OMP and companion mise pins. Use `decent-angl-sync reconcile --with-scripts`
  only for reviewed hook installations, such as fonts or native prerequisites.
- Working edits are never deployed: ordinary targets are held back, while edits
  to shared chezmoi inputs defer the whole apply. Inspect `decent-angl-sync status`.
- Secrets, auth, history, caches, and databases stay machine-local; do not add
  them to the source checkout.

## References

- [Shell cheatsheet](docs/reference/shell-cheatsheet.md)
- [VS Code shortcuts](docs/reference/vscode-shortcuts.pdf)
- [macOS development storage](docs/macos-development-storage.md)
- [Codex baseline](home/private_dot_codex/README.md)
