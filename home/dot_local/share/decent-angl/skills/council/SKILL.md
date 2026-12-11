---
name: council
description: Independent review, design, research or artifact comparison. Only when Tucker explicitly requests or authorizes "council", "full council" or "Sol high council" (verbatim in a handoff counts). Never self-convene.
argument-hint: "[seat names] [to N | +D] [what to review or decide]"
---

# Council

Honor a request to convene. "Council at your disposal" permits discretion only
when Tucker grants that authority in this prompt or a verbatim, attributed
handoff (including /draft). Otherwise stop here. Routine work gets checks,
and one unresolved question can get a focused `agent-run ask` under the
director rules.

You own the decision and its verification. Read the
[procedure](references/procedure.md) for the packet, launch, schemas and yield.

## Choose independent questions

- **council** starts with Astra 6.3 high (`astra`) on the whole solution,
  lifecycle and integration, and Neon high (`neon`) on independent validation,
  user experience and an alternative hypothesis. For consequential code add
  `astra2` to challenge invariants, races and recovery with concrete repros.
- **full council** uses `astra`, `astra2`, `neon` and `neon2`. Give the fourth
  seat a separate workload, visual/interaction path or competing simplification.
  Adapt these questions to the decision.
- **Sol high council** is a legacy request for one rigorous review. Use Astra
  6.3 high alone and disclose that mapping. Never launch Sol, even if named.
  Report any literal Sol requirement as unavailable.
- Named or numbered rosters replace the defaults. Honor explicit additions
  and counts (e.g. five Neons use `neon1` through `neon5`). Each repeat needs
  disjoint files/artifacts or a distinct hypothesis. Share one integration
  contract. Repeated models provide no extra family diversity.
- Only Tucker can add other seats by name, including Opus (assumptions),
  Fable (craft) or [Local](references/local-seat.md) (reproduction). A named
  Local is a regular seat unless requested as a non-voting probe.
  `AGENT_LOCAL_ONLY=1` restricts council to Local alone. Never silently
  replace a requested seat.

## One broad parallel pass

Frame one decision. Freeze the baseline, acceptance criteria, constraints,
raw checks and untested paths in `~/.local/state/council/<YYYY-MM-DD>-<slug>/`.
Keep renders and media under `/srv/workspaces/media`. Privately record your
initial choice and what would change it. Launch all seats together as fresh
read-only consults on isolated evidence, with no prior opinions or targets.
Verify answers as they arrive.

- **Design or research (round 0).** Solicit competing approaches, objections,
  simpler alternatives and experiments. Check primary sources, counting a
  repeated source once. Run the cheapest test that distinguishes the options.
  Report the choice and surviving objections. A design request ends here
  unless Tucker also authorized further work.
- **Compare artifacts.** Judge real candidates against the baseline on the
  user path. Balance blind A/B and B/A order across seats. Check repeated
  measurements or representative renders yourself. Keep a winner only on
  demonstrated improvement. Stop on a plateau, regression or oscillation.
- **Review (round 1).** Fix known defects and run checks first. Seek specific
  failures, evidence, minimal fixes and verification methods. Accept zero
  findings and uncertainty. An explicit score target ("to N", "push a 9.5",
  "+D") activates [scoring](references/scoring.md) from round 1 and requires
  final-tree coverage. Otherwise omit scores.

## Verify, repair and finish

1. Group findings by root cause in private `ledger.md`. Assign one stable id,
   retain all reporters and distinguish facts, hypotheses and preferences.
   Mark pre-existing, introduced or repair-induced. Verify each claim against
   code, tests, sources or actual artifacts. Agreement proves nothing.
2. Set severity yourself. Record evidence, disposition and dissent. Disprove
   factual claims with a check or counterexample. Explain declines and any
   downgrade (cite unchanged lines, excluded scope or rare outside condition).
   Keep unresolved material disagreements open.
3. Batch the smallest fixes for verified blockers and shoulds. Fix cheap nits
   or decline them. Reproduce before and after, keep regression tests, compare
   the diff with the baseline and rerun checks on the final candidate and real
   target. Drop changes that fail their criterion or make the product worse.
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
   change the decision. Stop and report both sides on oscillation or when
   evidence runs out. Leave unverified work open.

## Report

Say **complete** or **incomplete**. Any unavailable required seat, failed
receipt without a valid retry, pending required check or follow-up, unresolved
blocker or should, or unmet target means incomplete. Apply the Local exceptions
in the procedure. Never imply a seat approved a tree it did not see.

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
clear the release gate. Council supplies no `DECENT_ANGL_PUBLISH_RECEIPT`
and never overrides BLOCK or UNVERIFIED.

Take proposed roster, model and effort changes through `model-eval` for
Tucker to decide.
