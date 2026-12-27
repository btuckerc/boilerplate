---
name: relay
description: Open-ended feature, tooling and performance work, including 'find reference, design, implement' and relay requests. Skip routine fixes.
---

# Relay

Follow project guidance, privacy and delivery gates. Stop at the requested deliverable. For clear fixes start with reproduction and the nearest check.

**Find references.** Try the current path. Read the closest test, code and prior decision. For research or unresolved choices compare primary examples, including contrary evidence. Cite what transfers and where it breaks down.

**Design.** Define excellent output and a counterexample. Reuse or remove before adding. If both cases already pass and the goal is met, show why and stop.

**Quality first.** For consequential choices, test the strongest plausible approach. Challenge it on an unseen case. Then simplify while the result holds. When comparing models, effort or tools such as Blood and Bloodshot, use [matched trials](references/quality.md).

**Implement.** Keep one writer per behavior and its tests. Make the smallest complete change. Verify both cases on the integrated target. Report evidence and gaps.

**Performance.** When it matters, compare like workloads before and after, including a slow case. Preserve quality. When requested, use Neon high at design and integration. Reuse existing checks, including Studio or a Neon high director unless independent review is required.

## When to hand off

Respect delegation limits, requested roles and zero-cloud rules. This skill grants no extra authority. Use independent read-only review for distinct material risks. Keep release audits separate.

- Keep a productive worker. Give it a failing example first. Split only independent questions that can change the decision. Reuse verified results. Avoid duplicate reads and long tool output.
- For an explicit relay or a plateau on a cheap repeatable check, default to one fresh worker in a clean workspace. Pass the best verified artifact, goal, constraints, check, baseline, target and remaining budget. Omit chat, theories and scratch tools.
- Use the exact commit for `agent-run --base`. Acceptance stages edits even if checks fail. T3 worktrees start at the parent commit. For pending edits supply a scoped patch including new files and have the worker apply it and verify the expected tree ID first. Never commit without permission. Skip and report an unverifiable handoff.
- Rerun the unchanged check and counterexample yourself. Keep only reproducible gains without regressions. Stop at target, plateau or budget.
