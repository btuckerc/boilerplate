---
name: local-workers
description: For directors in the default OMP profile and native Codex only, not omp-local. Route checkable coding, research or log work to Luna or nous workers with a fresh brief.
---

# Local workers

Use this skill only in the default OMP profile or as a native Codex director. The zero-cloud `omp-local` profile follows its own `RULES.md`.

Choose routing without asking the user to pick a model. Run `agent-triage` only on a request the user explicitly supplies; never classify automatically. The director owns requirements, integration and acceptance and does trivial work directly. Use Luna (OMP's `task` agent) for bounded implementation, research, extraction, context >128K and images. Use `nous` for small mechanical edits and supplied-log summaries with clear contracts and runnable checks. `scout` and `sonic` also run on nous. Run at most 4 local children at once across clients, per `utils/nous/serve/production.toml`. Escalation, council and release audits follow `RULES.md`. Keep the parent model unless the session explicitly configures a different one.

For native Codex Luna workers, use a fresh brief (`fork_turns="none"`, `model="gpt-6-luna"`). Full-history forks inherit the parent model. Use medium for ordinary implementation and tests unless the user specifies model or effort. For a native OMP `nous` child, leave the task-item `tools` field unset unless naming `@tool` functions. It does not sandbox built-in file tools, and OMP may add messaging tools to a non-read-only child. Give exact paths and ask for results via `write` or `yield`. The parent inspects the artifact and runs acceptance checks the worker may not be able to run.

## Bounded local-worker protocol

Before delegation, agree on a runnable acceptance check. Give the worker owned files, the contract, risky invariants, observable edge cases, the acceptance command, non-goals and the expected handoff. Prefer roughly 100–150 words when sufficient. Group compatible edits and resolve design uncertainty without pre-solving routine implementation or launching an extra planner per slice.

When blocked solely on a bounded local OMP job, use native eval `agent(brief, {agent: "nous"})` and keep the handle. Use `await h.wait({timeout: 180})`, then run the parent check through `tool.bash` in the same cell and display both results. Inspect `await h.status()` when needed and call `await h.cancel()` on timeout. The eval cell timeout pauses during agent waits and does not bound them. Keep `blocking: false` and use background `task` and `wait` when independent work or steering is useful.

Run the targeted check in the parent. On failure, send a short correction (normally no more than 150 words) with the counterexample, expected and observed behavior, and the violated invariant. Rerun the full targeted check. Repair failed checks while each attempt makes progress; when a failure stops moving, cancel a stalled worker and reassess or escalate per `RULES.md`. Handle scope, context and budget blockers in the parent without model shopping.

OMP exposes per-task `effort` without an extra classifier call. Omit it for the default: medium, high for `sol` and `browser`, xhigh for `architect` and `auditor`. On cloud models `lo` maps to low, `med` to high and `hi` to max. Always omit it for `browser`, `architect` and `auditor` to preserve their pins. For Luna's `task` agent, use `lo` for read-only exploration, extraction and summaries, `med` for subtle logic, substantive review or after one failed check, and `hi` only for hard debugging or an explicit request. Keep local `nous` at its medium default. Recheck discovery after catalog upgrades.

Keep work direct if local queuing or delegation overhead outweighs the savings. Keep the default profile's `vision` role on Luna. Server image support does not establish OMP vision-worker acceptance. Never enable automatic cloud fallback.

At natural checkpoints, use `read proc://` for compact status, `write agent://<id>` to steer, and `write proc://<id>/kill` to cancel. Steering arrives at model or tool boundaries. Ordinary clarification and requirement steering are not repair attempts. Do not poll full transcripts or add a watchdog loop.

## OpenCode launcher

`nous-worker` runs `Qwen4-35B-A3B` on nous vLLM as a subprocess, not a native Codex `spawn_agent` or OMP task child. It has no smaller-model alias and can run from terminal-capable T3, Codex or OMP threads without changing their main model.

```sh
nous-worker --dir /absolute/task-directory 'Task, allowed files, constraints, expected output and acceptance checks.'
nous-worker --dir /absolute/task-directory --session SESSION_ID 'Bounded follow-up.'
```

Use `--read-only` for analysis. Prompts can come from stdin. Workers receive the task and directory, not the parent conversation. Supply any relevant input schema and project rules. Provide ordinary text or code files because file tools may truncate long JSON strings.

The launcher returns a summary, session ID and evidence directory. Full events stay on disk. Use `--format json` to print them. Defaults are `--timeout 180` and `--steps 12`. Increase them only for a justified bounded task. Provider and model pins keep auxiliary inference local. Inspect the changes and use the same parent checks and repair protocol as above.

The launcher holds four slots per workstation and returns 75 when full. Other clients share the endpoint. File tools run on the workstation. Workers can search and fetch public sources with `websearch` and `webfetch`. Shell commands and delegation stay disabled. OpenCode permissions are not an OS sandbox. Use a scoped directory or approved checkout with one writer. The parent handles builds.

If the launcher or host is unavailable, work directly or choose Luna yourself. Do not bootstrap a machine, switch services or interrupt inference just to delegate. For intentional backend switching or maintenance, use `platform-ops`.
