---
name: omp-config
description: Change the shared OMP baseline - upgrades, omp-baseline, provider/model defaults, auth-broker login. Explicit requests only.
---

# OMP config

## Boundary

- Source: `~/src/boilerplate/home/`
- Live config: `~/.omp/agent/`
- Version pin: `home/dot_config/mise/config.toml`
- Runtime databases, tokens, sessions, caches, logs, usage state, installation
  IDs, and tiny-model weights stay machine-local.

## Invariants

- Pin OMP to the exact reviewed mise release. Use `omp-baseline upgrade` to
  move both pin sites together. `omp update` bypasses the shared pin.
- Prefer native OMP config and features. Keep native Pi skills on and foreign
  `~/.cursor`, `~/.codex`, `~/.claude`, and `~/.gemini` configs opt-in.
- OMP's Codex OAuth logins live on the auth broker on nous
  (`omp-auth-broker.service`, tailnet port 8747). Other hosts connect via
  host-local `OMP_AUTH_BROKER_URL` in `~/.omp/agent/.env` and
  `~/.omp/auth-broker.token`, copied from nous and never committed. Never log
  in locally or copy OAuth tokens between machines: two holders of one refresh
  token rotate it away from each other, so `omp-baseline validate` fails on any
  local OAuth row. Add accounts on the broker (see the `platform-ops` nous
  reference); move a stray local login with
  `omp auth-broker migrate --from-local --include-oauth`, then delete the local
  `oauth` rows. The Codex pool is session-sticky and quota-aware; use
  `/session pin` when needed.
- Default OMP and `@slow` use Codex Sol high. `task` and `vision` run on Codex
  Luna medium. `commit`, `smol`, `tiny`, `scout`, `sonic` and `nous` run on
  nous Qwen. `browser` is pinned to Sol high via `@plan:high`. Use fresh
  compact briefs, not the full parent transcript or pre-solved implementations.
- Escalation uses GPT-6.1 Sol (`architect` read-only at xhigh, `sol`
  implementation at high, both from `@plan` without reserve models) and GPT-6
  Astra (the read-only `astra` agent, in `enabledModels`). OMP's Codex client
  version does not discover 6.2. Move these pins only once
  `omp models openai-codex` discovers their replacements. Escalation
  delegates to a child without switching the parent model. See `RULES.md` for
  routing and `council` for seat lifecycle.
- Release `auditor` (read-only, strict verdict schema) uses `@plan:xhigh`, like
  `architect` (`plan`'s `:high` suffix beats frontmatter `thinkingLevel`). In a
  native OMP director session, run release audits through `/review` or
  `omp-audit NAME PACKET CANDIDATE`, never a plain `task` call: an ordinary
  child inherits MCP servers and the `xd://` write transport. (Claude and `agy`
  directors use `agent-run audit` via `release-gate`, not `/review` or
  `omp-audit`.) A native OMP director publishing a committed candidate uses
  `/review` or `omp-audit` with the same final commit, `Audited-Range`, outgoing
  history, checks and receipt requirements as `release-gate`'s publication path;
  the uncommitted-tree route is only for non-publication reviews. `omp-audit`
  dispatches from a hardened project (no MCP, no
  device write, structured results) with a single read-only project agent
  copied from `~/.omp/agent/agents/AGENT.md`, which takes precedence over other
  definitions of that name. It validates the strict verdict schema, the child
  model (`openai-codex/gpt-6.1-sol` at xhigh), the five read-only tools, the
  hashed definition body in the prompt, the candidate ID and both unchanged
  read-only copies. A `PASS` cannot list a blocker, major or missing evidence.
  Check the serving model even without a reserve, since auth fallback can
  still substitute one. `omp-audit` refuses to run with `PI_CODING_AGENT_DIR`,
  `OMP_PROFILE`, `PI_PROFILE` or `PI_CONFIG_DIR` set. `--agent-file`/`--model`
  runs are admission controls (`release: false`; see `model-eval`), never
  release verdicts. Results live under `~/.local/state/omp-audit/runs/`.
- Cloud inference is Codex-only; `cycleOrder` is default → task. Do not restore
  retired cloud providers or removed agents. `agent-triage` is separate from
  OMP model routing and keeps its OpenRouter key plumbing (`omp-env`).
- Keep `task.enableEffort: true` in the default profile. Omit `effort` for the
  agent default (medium, high for `sol` and `browser`, xhigh for `architect`
  and `auditor`). Always omit it for `browser`, `architect` and `auditor` to
  preserve their pins. See `local-workers` for per-task choices.
- In the default profile, keep task defaults (`eager: default`, recursion depth
  1, 100-request soft budget, 30-minute runtime cap) and leave prewalk and
  background advisors off.
  Keep `task.structured: true` on both profiles or OMP drops `yield` and output
  schemas unless an agent opts in. Keep `task.perCallModel: off` or
  `omp-agent-policy` fails closed.
- The native `vllm` provider uses an OpenAI-compatible API. Nous serves only
  `Qwen4-35B-A3B` on vLLM, with llama.cpp reserved for rollback. Run at most 4
  local children at once, per `utils/nous/serve/production.toml`. Keep
  `retry.modelFallback: false` to prevent silent cloud fallback. Native `nous`
  and OpenCode `nous-worker` are separate bounded lanes under `local-workers`.
  Keep inference on nous or cloud, without Mac background inference or model
  downloads.
- `omp-local` (`omp --profile local`, source
  `home/private_dot_omp/private_profiles/local/`) is the zero-cloud local lane:
  all model inference uses Qwen4-35B-A3B, every cloud provider is disabled, and it
  has its own `RULES.md`. Skills, extensions and themes symlink from the
  default profile, but `local-workers` does not apply to the local lane.
  Its bundled `scout` can use `ast_grep`.
  Keep its `models.yml` vLLM block in step with the default one. Cloud sessions
  do not route work to it.
- Keep local child agents background-capable for native steering (`wait`,
  `read proc://`, `write proc://<id>/kill`, `write agent://<id>`). Repair
  failed checks while each attempt makes progress; when a failure stops moving,
  cancel a stalled worker and reassess or escalate per `RULES.md`. Handle scope,
  context and budget blockers in the parent without model shopping. Ordinary
  clarification and requirement steering are not repair attempts. Avoid
  transcript polling, custom watchdogs and advisor loops. When the parent has no
  parallel work, use the finite eval wait in `local-workers`. Keep
  `blocking: false`.
- Treat `omp models` as authoritative before changing shared model IDs, and
  evaluate new models with `/skill:model-eval`. Keep cloud model IDs in
  `config.yml` roles/enabledModels; after a generation upgrade, run
  `omp-baseline validate` to check role families, effort and discovery, then
  confirm the exact `provider`/`model` in a fresh `omp -p --mode json` response.
  A Sol upgrade moves the `architect`, `auditor`, `sol` and `browser` contracts
  in `omp-agent-policy`, `RELEASE_MODEL` in `omp-audit` and the audit lane text
  above together after `model-eval` admission controls pass. A Luna generation
  upgrade moves the `task` model contract in
  `home/dot_local/bin/executable_omp-agent-policy` alongside the `config.yml`
  role and `enabledModels` changes.
- Keep `private_models.yml` focused on catalog overrides plus tested custom
  providers, and retain the custom `ghostty` theme.
- User agents live in `home/private_dot_omp/private_agent/private_agents/`. Use
  `@smol` / `@task` aliases where possible, with local agents explicitly pinned
  to their discovered `vllm` model. A selector suffix outranks `thinkingLevel`,
  and bare `@default` inherits the parent's suffix, so write effort into the
  selector (`@default:medium`). Avoid unserved thinking levels that alias
  through `effortMap` (`omp-agent-policy` cannot see the alias and fails
  closed).
- `omp-baseline validate` runs `omp-agent-policy` with the pinned OMP version
  and `omp models --json` and `omp config list --json` evidence. `--root .`
  alone leaves contract efforts and settings merges unverified. Static policy
  covers fresh depth-1 dispatch. Paid `omp-agent-smoke` checks actual serving
  models under auth fallback and identifies MCP proxy servers at runtime.
- `omp-agent-policy` fails closed on unreviewed hooks, tools or extensions
  (`REVIEWED_EXTENSIONS`), custom command modules (`REVIEWED_COMMANDS`), a
  missing `/review` override (`commands/review/index.ts`), and unmirrored
  `OMP_*` or `PI_*` variables or launch-dir dotenv keys, settings or MCP
  sources. It also rejects contract agents with prewalk, retry fallback or
  a model inherited only from the parent. Native probes use a scratch HOME
  and fail if `bwrap` or `sandbox-exec` is unavailable on its platform or a
  settings layer or models file contains a `!command` value. Re-verify the
  checker mirror before adopting a new OMP version.

## Workflow

1. Inspect Git state, the mise pin, `omp --version`, and source/live paths.
2. Review release and provider compatibility, then edit in a worktree of the
   canonical checkout (`decent-angl-config`); preview with
   `chezmoi -S <worktree> diff`.
3. Check the candidate: `omp-baseline check-source <worktree>` runs the agent
   policy and native probes with the candidate's own pinned omp.
4. Follow the session's commit and publish rules. Land with `git merge --ff-only`,
   then run `decent-angl-sync reconcile` (with publish authority) to publish,
   apply and install a moved pin. Other hosts converge through their own guard.
5. Validate parsed config, native Codex and local-provider discovery, Python
   setup, and native skill discovery in a new OMP session, then run
   `omp-baseline validate --strict`. Validate only observes;
   `omp-baseline repair` (or apply) fixes runtime permissions. The native guard
   defers dirty source files and never publishes or stashes them.

The hourly OMP guard checks the focused baseline without overwriting source and
writes `~/.local/state/decent-angl/omp-upstream` when a newer GitHub tag exists
(a reminder, not drift). Investigate
`~/.local/state/decent-angl/omp-baseline-drift` before declaring convergence.
The whole-tree guard owns Git reconciliation.

## Upgrade

Move both pin sites together with `omp-baseline upgrade`:

- `home/dot_config/decent-angl/omp-baseline-manifest.tsv` (`# omp-version`)
- `home/dot_config/mise/config.toml`

Authority rule for upgrades and rollbacks:

- Commit and publish authority: commit, then run `decent-angl-sync reconcile`,
  which publishes (with any required release receipt).
- Commit-only authority: commit locally, apply locally with `chezmoi apply` and
  `omp-baseline apply`, and report as local and unpublished.
- No commit authority: leave uncommitted, apply locally, and report as local and
  unpublished.

Preconditions: both pin files are Git-clean. `upgrade` edits `~/src/boilerplate`
directly (like `decent-angl-sync capture`, an exception to the worktree rule)
so it can apply pins live; other dirty work there is preserved, and `upgrade`
refuses dirty pin files. Auth, `agent.db`, `.env`, and sessions stay
machine-local.

```sh
omp-baseline check-upstream
omp-baseline upgrade --dry-run
omp-baseline upgrade            # or pass an explicit version
omp --version                   # new shells; the running session stays old
omp-baseline validate --strict  # commit gate, not a pin-install rollback
```

`upgrade` rewrites both pin sites, applies the mise file and manifest, runs
`mise install` and reshim, writes `~/.omp/agent/last-changelog-version`,
refreshes the hourly guard, and runs OMP config/discovery checks. It does not
commit, reconcile, or fail closed on an unrelated skill audit. A failed install
or `check_omp_config` restores the previous pin.

After a green pin install, review the two-file diff in `~/src/boilerplate` (and
any config changes required by the release notes), validate that canonical
checkout (`omp-baseline check-source ~/src/boilerplate` and
`omp-baseline validate --strict`), and finish the reviewed paths in
`~/src/boilerplate` under the authority rule above.
Scheduled apply defers dirty source files without stashing them. OMP and
companion mise pins install without `run_*` hooks. Other hosts converge through
their own 15-minute guard. `omp-baseline fleet` checks t14, macbook, and macmini.

To roll back a committed upgrade, revert the upgrade commit in a worktree
(moving the pins and the version-pinned `omp-agent-policy`/`omp-agent-smoke`
mirror together), preview with `chezmoi -S <worktree> diff`, and finish under
the authority rule above (land committed reverts into `~/src/boilerplate` with
`git merge --ff-only` first). Where a rollback applies locally from a worktree,
run `chezmoi -S <worktree> apply` and `omp-baseline apply`. A rollback applied
only from a worktree is temporary: the scheduled guard re-applies the canonical
checkout, so it lasts only until committed in `~/src/boilerplate` (or held
there); verify the old pin after the next guard cycle before calling it durable.

To roll back an upgrade that was never committed, inspect and reverse only the
upgrade's canonical pin and mirror edits in `~/src/boilerplate` (preserving any
unrelated dirty work), apply the restored targets locally (`chezmoi apply` and
`omp-baseline apply`, reinstalling the old pin with `mise` if needed), and
verify the old `omp --version` and `omp-baseline validate --strict` in a fresh
process. After every pin move, treat live `omp models` as authoritative and
recheck callers before changing provider compatibility.
