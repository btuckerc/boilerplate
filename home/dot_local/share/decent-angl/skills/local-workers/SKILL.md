---
name: local-workers
description: Delegating to native Codex subagents or default OMP workers, including nous.
---

Only for native Codex directors and default OMP. Zero-cloud `omp-local` follows its own `RULES.md`. The director owns routing, requirements, integration and acceptance. Choose routing without asking the user to pick a model. Keep the parent model unless explicitly configured otherwise. Handle trivial work directly or when delegation costs outweigh savings. Run `agent-triage` only on explicitly supplied requests, never automatically.

- Native Codex defaults to GPT-6.3 Astra medium with focused briefs (`fork_turns="none"`). Use high for difficult investigations and substantive reviews. Full-history forks inherit the parent model. Honor explicit choices.
- Before default OMP dispatch read [routing and supervision](references/omp.md). Keep the default profile's `vision` role on Luna. Server image support does not establish OMP vision-worker acceptance. For the separate `nous-worker` CLI read [OpenCode](references/opencode.md) first.
- Limit concurrent local children to four across clients per `utils/nous/serve/production.toml`. Follow `RULES.md` for escalation, council and release audits. Never enable automatic cloud fallback. Don’t switch services or install software just to delegate.

Give each independent change one owner. Keep coupled edits together. In 100–150 words when sufficient, specify files, behavior, invariants, edge cases, exclusions and a runnable check. Request tested edits or a patch with results. Avoid per-edit planners. For research or review request decision-specific evidence. Respect read-only scope. Reuse investigators for authorized fixes when practical.

The parent reruns the full targeted check after integration and every repair. On failure send the counterexample, expected and actual behavior and broken invariant (usually ≤150 words). Continue while progressing. Cancel stalled work and reassess or escalate per `RULES.md`. Resolve scope, context and budget blockers without model shopping.
