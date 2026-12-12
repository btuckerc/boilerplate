---
name: local-workers
description: Delegate checkable code, research or logs to Luna or nous from native Codex or default OMP only.
---

# Local workers

Use this skill only in the default OMP profile or as a native Codex director. The zero-cloud `omp-local` profile follows its own `RULES.md`.

Choose routing without asking the user to pick a model. Run `agent-triage` only on a request the user explicitly supplies; never classify automatically. The director owns requirements, integration and acceptance and does trivial work directly. Use Luna (OMP's `task` agent) for bounded implementation, research, extraction, context >128K and images. Use `nous` for small mechanical edits and supplied-log summaries with clear contracts and runnable checks. `scout` and `sonic` also run on nous. Run at most 4 local children at once across clients, per `utils/nous/serve/production.toml`. Escalation, council and release audits follow `RULES.md`. Keep the parent model unless the session explicitly configures a different one.

For native Codex Luna workers, use a fresh brief (`fork_turns="none"`, `model="gpt-6-luna"`). Full-history forks inherit the parent model. Use medium for ordinary implementation and tests unless the user specifies model or effort.
Before native OMP dispatch read [OMP supervision and effort](references/omp.md).
For the separate `nous-worker` OpenCode CLI first read [OpenCode](references/opencode.md).
Never switch host services or install software just to delegate.

## Bounded local-worker protocol

Before delegation, agree on a runnable acceptance check. Give the worker owned files, the contract, risky invariants, observable edge cases, the acceptance command, non-goals and the expected handoff. Prefer roughly 100–150 words when sufficient. Group compatible edits and resolve design uncertainty without pre-solving routine implementation or launching an extra planner per slice.

Run the targeted check in the parent. On failure, send a short correction (normally no more than 150 words) with the counterexample, expected and observed behavior, and the violated invariant. Rerun the full targeted check. Repair failed checks while each attempt makes progress; when a failure stops moving, cancel a stalled worker and reassess or escalate per `RULES.md`. Handle scope, context and budget blockers in the parent without model shopping.

Keep work direct if local queuing or delegation overhead outweighs the savings. Keep the default profile's `vision` role on Luna. Server image support does not establish OMP vision-worker acceptance. Never enable automatic cloud fallback.
