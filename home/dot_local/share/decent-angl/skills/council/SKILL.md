---
name: council
description: Independent review, design or research only when Tucker authorizes council, full council or Sol high council directly or by verbatim handoff.
argument-hint: "[seat names] [to N | +D] [what to review or decide]"
---

# Council

Convene when Tucker asks. "Council at your disposal" gives discretion only
in his prompt or a verbatim attributed handoff (including /draft). Otherwise
stop here. Routine work gets checks. For one unresolved question the director
rules allow a focused `agent-run ask`.

You decide and verify. Follow the [procedure](references/procedure.md).

## Choose independent questions

- **council** starts with Astra 6.3 high (`astra`) on the whole solution,
  lifecycle and integration, and Neon high (`neon`) on independent validation,
  user experience and an alternative hypothesis. For consequential code add
  `astra2` to challenge invariants, races and recovery with concrete repros.
- **full council** uses `astra`, `astra2`, `neon` and `neon2`. Give `neon2` a
  separate workload, interaction path or competing simplification.
- **Sol high council** is a legacy request for one rigorous review. Use Astra
  6.3 high alone and disclose that mapping. Never launch Sol, even if named.
  Report any literal Sol requirement as unavailable.
- Named or numbered rosters replace the defaults. Honor explicit additions
  and counts (e.g. five Neons use `neon1` through `neon5`). Each repeat needs
  disjoint files/artifacts or a distinct hypothesis. Repeated models
  provide no extra family diversity.
- Only Tucker can add other seats by name, including Opus (assumptions),
  Fable (craft) or [Local](references/local.md) (reproduction). Local is a
  regular seat unless requested as a probe. `AGENT_LOCAL_ONLY=1` allows
  only Local. Never silently substitute. Use [trial history](references/local-seat.md)
  only for model evaluation.

## One broad parallel pass

Freeze one decision and record privately what would change your initial
choice. Keep media under `/srv/workspaces/media`. Launch fresh, read-only
seats together on isolated evidence without opinions or targets. Give each
a distinct scenario and the shared integration contract. Verify as they finish.

- **Design or research (round 0).** Test competing proposals with the cheapest
  discriminating check. Verify primary sources, counting repeats once.
  Report the choice and surviving objections. Continue into the work when it
  is part of the request.
- **[Compare artifacts](references/comparison.md).** Blind and balance order.
  Keep only demonstrated wins on the user path. Stop on regression, plateau
  or oscillation.
- **Review (round 1).** Fix known defects and run checks first. Accept zero
  findings and uncertainty. Only an explicit target ("to N", "push a 9.5",
  "+D") activates [scoring](references/scoring.md) from round 1 and requires
  scores on the final tree.

## Verify, repair and finish

1. Group by root cause in private `ledger.md`. Keep one stable id and all
   reporters. Mark pre-existing, introduced or repair-induced. Separate
   facts, hypotheses and preferences. Check claims against code, tests,
   sources or artifacts. Agreement proves nothing.
2. Set severity yourself. Record evidence, disposition and dissent. Use
   a check or counterexample to refute a factual claim. Explain declines
   and downgrades (unchanged lines, excluded scope or rare outside
   condition). Leave material disputes open.
3. Batch minimal fixes for verified blockers and shoulds. Fix cheap nits or
   decline them. Reproduce before and after. Keep regression tests. Compare
   against baseline and recheck the final candidate and real target. Drop
   regressions and changes that miss their criterion.
4. Skip follow-up for a localized repair covered by new automated tests or
   real-target checks with no material dispute. Reopen **only** if the
   architecture changed, a blocker or should remains disputed, or tests
   leave gaps around a new non-trivial control path, lock, rollback or
   trust boundary. Send the delta and neutral claim to **one specialist**.
   Add **one fresh cross-family skeptic** for cross-cutting risk when the
   roster permits. Reassess each new repair by the same rule. Use a
   [blinded ruling](references/tiebreak.md) for a material dispute surviving
   one evidence exchange. Only explicit scoring can require a whole-roster
   refresh.
5. Finish when material issues are settled and further checks would not
   change the decision. On oscillation or when evidence runs out, get one
   [blinded ruling](references/tiebreak.md), act on it and report both sides.
   Leave unverified work open.

## Report

Say **complete** or **incomplete**. Any unavailable required seat, failed
receipt without a valid retry, pending required check or follow-up, unresolved
blocker or should, or unmet target means incomplete. Apply the
[Local exceptions](references/local.md). Never imply a seat approved
a tree it did not see.

Report the decision, decisive evidence, rejected alternatives, coverage by
seat and tree, skips, isolation gaps, diff size before and after, final checks
and untested risks. Separate **check-verified** fixes from fixes **confirmed
by a follow-up seat**. Include declines with reasons, dissent and both sides
of each open issue. Run `council-yield add` before cleaning up `tree-rN`
exports. Put its table under `## Council review` with a `Rounds: N` line in
the PR description only when asked to ship or update the PR, otherwise in
the final reply.

Report product readiness and release status separately. Council is advisory.
Only an accepted Astra 6.3 `agent-run audit` PASS on the exact candidate can
clear the release gate. Council never overrides BLOCK or UNVERIFIED.

Take proposed roster, model and effort changes through `model-eval` for
Tucker to decide.
