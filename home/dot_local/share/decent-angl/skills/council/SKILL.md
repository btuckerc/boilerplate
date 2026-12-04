---
name: council
description: Multi-model review or design council. Only when the user says "council", "full council" or "Sol high council" (verbatim in a handoff counts); never self-convene.
argument-hint: "[seat names] [to N | +D] [what to review or decide]"
---

# Council

Models from different families review the same frozen evidence independently.
You, the director, verify every finding, fix, and reconvene only while a round
can still change the outcome. Reviewer precision is low: verification is your
job, and agreement between seats is not proof. Exact commands, schemas and
brief templates are in [references/procedure.md](references/procedure.md);
read it when you build the packet.

If the user did not say "council", stop: your own consult is one
`agent-run ask` (see the director rules for which model).

## Seats

| Seat | `--model` | Emphasis (goes in the brief) |
| --- | --- | --- |
| Astra | `astra` | Lifecycle: walk real use end to end across modules and over time—handoffs, saved state, upgrades, relaunch and failure recovery |
| Sol | `sol` | Breaker: local invariants, boundary inputs and races, each with a concrete repro |
| Neon | `neon` | Prose & clarity: first-time reader or user view—copy, typography and visual/information hierarchy, docs/CLI clarity and blind spots |
| Opus | `opus` | Skeptic: packet assumptions, evidence gaps, scope drift and complexity the change adds without need |
| Fable | `fable` | Design & craft: visual, layout, interaction ergonomics and structural quality against existing patterns; improve intended capabilities rather than cutting them |
| Local | `local` | Fact-check: compare what the change says with what its code does |

- `council` seats Astra, Sol, Neon and Opus, plus Fable when the work is
  visual or interactive (the packet has captures). `full council` seats all
  five cloud seats. "Sol high council" seats Sol alone; named seats replace
  the set. Local sits only when named or under `AGENT_LOCAL_ONLY` (then it is
  the only seat); see [references/local-seat.md](references/local-seat.md).
- Seats are read-only and `agent-run` fixes model, effort and sandbox. A usable
  receipt has `model_ok`, `effort_ok` and `sandbox_ok` true.
- A seat `agent-run` refuses (quota, exit 75 after its wait) or whose receipt
  fails is reported with its reset time from `agent-quota --json`, never
  substituted; the council continues incomplete.

## Packet

Before round 1, fix known issues and run the checks. Build the run directory
`~/.local/state/council/<YYYY-MM-DD>-<slug>/` (refuse an existing one), a
frozen tree export per round, `diff-r1.patch` (later `delta-rN.patch`) and
`packet.md`: the ask, acceptance criteria, out of scope, tree id, checks with
raw output, and what stays untested. Freeze `packet.md` after round 1. Never
include your reasoning, earlier reviews or scores, a target, or secrets. For
visual work, add captures from the frozen tree and concrete layout checks. One
concern per council; for mixed work, suggest splitting it.

Round 0 is an optional design question before code exists: one independent
pass per seat with the round-0 schema (approach, objection, cut). A design-only
council ends there with the recommended approach, the objections that stand
and what to cut.

## Rounds

Launch every seat of a round together, each its own background shell call,
with the round-1 brief and schema from the reference. Each run is fresh, so a
later brief carries that seat's own previous result and ledger rows.

Check every finding yourself; you set the final severity. Agree: make the
smallest fix. Disagree: give counter-evidence (file:line, a test, raw output);
settle factual disputes with a test or counterexample. Nits: fix if cheap,
otherwise decline in one line. Keep `<run>/ledger.md`: round, id, seat,
severity, disposition, evidence.

**Next round** seats only the seats with an open blocker or should, a fix to
confirm, or (with a target) a score below it whose raise you accepted; a
returning seat gets the delta from the tree it last reviewed. Nit and wording
fixes need no round.

**Stop** when a scored round adds no verified blocker or should and any target
is met, or at the cap: 3 scored rounds, 4 with a target, confirmation included.
The last round re-seats every seat that has not approved the final tree. Stop
early when a fix oscillates (a behavior returns after a fix meant to keep
both): report both sides. If review grew the diff, cut first. Never agree just
to end the loop.

**Target.** "push a 9.5" or "to N" needs every seat at N or above; "+0.2"
needs every seat 0.2 above its own round-1 score (capped at 10). Seats never
learn that a target exists. A fix, evidence the seat accepts, or a ruling moves
a score; persuasion does not. With a target only, a score outside the band its
own open findings set goes back to the seat once (`<run>-<seat>-rN-bounce`).

**Tiebreak.** A blocker or should still disputed after one exchange of
counter-evidence goes to one fresh `agent-run ask --model opus --name
<run>-tiebreak-K` (Astra if Opus is unavailable) with only the claim, the
evidence and both arguments. You never rule on your own decline. If no model
is available, the item stays open in the report.

## Report

The council is **done** when every seat approves or holds only declined nits
or ruled items, no blocker or should is open and any target is met;
otherwise **incomplete**: show each open item with 2-3 lines per side and
never imply approval. Council approval is advice: a gated change still needs
the release audit, and nothing here overrides an auditor BLOCK or UNVERIFIED.

Report rounds, seat availability, fixed and declined findings with reasons,
dissent, open items, diff size before and after, and the checks rerun on the
final tree. Run `council-yield add` (syntax in the reference) before removing
the run's `tree-r*` exports. Put its table under `## Council review` with a
`Rounds: N` line: in the PR description only when the user asked to ship or
update the PR, otherwise in the final reply.

Seat, model and effort changes go through `model-eval`; Tucker decides.
