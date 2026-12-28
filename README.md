# Boilerplate dotfiles

This repository is the shared chezmoi source for macOS and Linux hosts. It keeps
shell, editor, terminal, tool, and host-specific configuration in one reviewed
Git baseline.

## What should I run on a new or existing machine?

| Situation | Start here | What to expect |
| --- | --- | --- |
| Inspect a fresh Mac or Linux host | `./setup --plan` | Review the bootstrap steps before running setup. |
| Review changes in a worktree | `chezmoi -S "$PWD" diff` | Compare the proposed files with the current home directory. |
| Check a configured host | `decent-angl-sync status` | Check the source path, branch, pending changes and live drift. |

This is my personal configuration. Review the [setup script](setup) and
[update workflow](UPDATING.md) before adopting it on another machine.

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

[Relay](home/dot_local/share/decent-angl/skills/relay/SKILL.md) covers open
work across projects. Find references, design a check and verify the smallest
change. Start clear fixes at reproduction. For a stalled, measurable task,
ask for a relay to give a fresh worker the best verified candidate.
The [Council archive](https://github.com/btuckerc/boilerplate/tree/archive/council)
includes its skill, review formats and accounting tool.

Claude Code (`claude`, Opus 5.6 high on Tucker's Claude login) and Antigravity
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
`agent-run` (Neon and Astra workers in their own worktrees, read-only consults,
release audits, local Qwen runs), with receipts under
`~/.local/state/agent-runs/`. `agent-run --help` is the reference.

- A run is a directory holding the brief, the harness's raw output, `result.json`,
  a worker's `result.patch` and the receipt `meta.json`. It is alive exactly
  while its `runner.lock` is held. A guard process stops everything the harness
  started when it ends, is cancelled, times out or loses its runner.
- A receipt is `ok` only when the harness's own record shows the requested
  model, effort and sandbox and only the lane's tools. For local runs that
  record is writable by the worker, so it is not independent evidence.
- Workers edit a detached worktree with read-only Git. The director's checkout
  changes only through `accept`, which merges the patch, stages it and runs
  `repo-check`. Consults and audits cannot write to the repository. An audit
  reads the exported candidate, its packet and any repair diff.
- The sandboxes are the harnesses' own: Codex permission profiles, agy's
  terminal sandbox, Claude's tool list. On Linux `bwrap` also hides other
  credentials and agent sockets from Claude, and holds the local lanes to the
  committed worktree, the named inputs and the model relay.
- Codex workers write only their worktree and `RUN/child/tmp`. They can read
  the director's files except credential stores. An explicit `--net` opens the
  SSH identity and `op-secret` to them.
- `--setup` is director input and runs unsandboxed in the worktree first.
- `gc` removes a finished run's worktree and scratch and keeps its receipt. It
  saves changes made after the patch as `late.patch` and refuses what it cannot
  capture. `gc --scratch-only` (daily on nous) leaves worktrees alone and prunes
  a verified run's own transcripts after 7 days. Interactive sessions are never
  touched.

Cloud runs can search and fetch public sources. Keep private content and
secrets out of public requests. In `meta.json`, `network` records whether
sandboxed commands get network access. It does not prove a site is reachable.

- Codex uses live search. Astra workers' commands have network access by
  default, so use trusted tasks and dependencies. `--no-net` turns it off and
  leaves hosted search on.
- Claude consults offer WebSearch and WebFetch without a shell. Neon uses
  `search_web` and `read_url(*)` for URL reads and sandbox web requests.
  agy's transcript shows tool calls, not the effective network policy.
- Isolated `agent-run local` and `ask --model local` allow only the model
  relay. Interactive `omp-local` keeps inference local and can use third-party
  search and URL reads. OMP's `read` tool fetches URLs.

`agent-quota` prints the percent used of the Claude, Codex and agy Gemini quotas (rounded up to 0.1, so a figure over a threshold never displays under it); agy reports its own through `agy -p /usage`. `--json` adds each window's UTC reset time. The status line shows fleet guard markers (`fleet: config drift`,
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
`~/.local/bin/{agent-run,agent-quota,claude-statusline}`, drop the
skill links with
`find ~/.claude/skills -maxdepth 1 -type l -lname "$HOME/.local/share/decent-angl/*" -delete`,
and strip the owned settings keys:
`jq 'del(.model, .modelSettings["claude-opus-5-6"].effortLevel, .permissions.defaultMode, .skipDangerousModePermissionPrompt, .attribution, .cleanupPeriodDays, .statusLine, .env.DISABLE_AUTOUPDATER)' ~/.claude/settings.json`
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
