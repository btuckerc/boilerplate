---
name: omp-config
description: Explicit OMP baseline changes only. Upgrades, providers, model defaults or auth broker.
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

- For models, routing, profiles, agents or task settings, first read
  [models and agents](references/agents.md). Keep cloud inference Codex-only,
  `omp-local` zero-cloud and automatic model fallback off. New models require
  `model-eval` before adoption.
- Publication needs an Astra `agent-run audit` (`release-gate`) from every
  director. `/review` and `omp-audit` review uncommitted trees only, per the
  [audit rules](references/audit.md). Never use a plain `task` call for either.
- Before any OMP version change or rollback, read [upgrade](references/upgrade.md),
  [models and agents](references/agents.md) and [audit rules](references/audit.md).
  Keep the agent policy mirror in step with the release.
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
