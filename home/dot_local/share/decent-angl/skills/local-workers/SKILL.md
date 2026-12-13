---
name: local-workers
description: Delegating implementation, research or review to native Codex subagents or default OMP workers, including nous.
---

# Local workers

Use this skill only in the default OMP profile or as a native Codex director. The zero-cloud `omp-local` profile follows its own `RULES.md`.

Choose routing without asking the user to pick a model. Run `agent-triage` only on a request the user explicitly supplies; never classify automatically. The director owns requirements, integration and acceptance and does trivial work directly. In default OMP use Luna (the `task` agent) for bounded implementation, research, extraction, context >128K and images. Use `nous` for small mechanical edits and supplied-log summaries with clear contracts and runnable checks. `scout` and `sonic` also run on nous. Run at most 4 local children at once across clients, per `utils/nous/serve/production.toml`. Escalation, council and release audits follow `RULES.md`. Keep the parent model unless the session explicitly configures a different one.

For native Codex subagents use the configured GPT-6.3 Astra medium defaults with a focused brief (`fork_turns="none"`). Use high for difficult investigations and substantive reviews. Honor explicit user choices. Full-history forks inherit the parent model.
Before native OMP dispatch read [OMP supervision and effort](references/omp.md).
For the separate `nous-worker` OpenCode CLI first read [OpenCode](references/opencode.md).
Never switch host services or install software just to delegate.

## Bounded local-worker protocol

Give each independent change one owner. Ask them to implement it and return the patch or edits with test results. Keep coupled edits together.

For research or review, request evidence for a specific decision. Reuse the investigator for an authorized fix when practical. Respect read-only scope.

Keep briefs focused (100–150 words when sufficient). For edits, name files, expected behavior, invariants, edge cases, non-goals and a runnable check. Avoid a planner per edit.

The parent reruns the full targeted check after integration and each repair. On failure, send the counterexample, expected and observed behavior and violated invariant (usually ≤150 words). Continue while making progress. Cancel stalled work and reassess or escalate per `RULES.md`. The parent handles scope, context and budget blockers without model shopping.

Keep work direct if local queuing or delegation overhead outweighs the savings. Keep the default profile's `vision` role on Luna. Server image support does not establish OMP vision-worker acceptance. Never enable automatic cloud fallback.
