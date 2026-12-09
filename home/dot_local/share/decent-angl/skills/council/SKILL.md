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
| Local | `local` | Probe: run the changed code to reproduce or refute concrete behaviour (crashes, types, modes, stdlib and runtime claims); in probe and code reviews, every blocker or should carries the command and its observed output (not required when Local sits alone on prose or design) |

- `council` seats Astra, Sol, Neon and Opus, plus Fable when the work is
  visual or interactive (UI design, or a packet with captures). `full council` seats all
  five cloud seats. "Sol high council" seats Sol alone; named seats replace
  the set. `council` and `full council` also seat Local as a non-voting probe
  only when the change is code the probe image can run (Python stdlib/scripts
  or POSIX shell; not a design question, prose-only work, code for another
  platform, or code needing packages or runtimes absent from the probe image).
  The probe's verdict (and score, if any) never count;
  only its reproduced findings do, after the director reruns each repro in a
  sandbox. It never
  holds a round, and it never counts toward current, done, incomplete or a
  target. Local is a regular seat only when named or under `AGENT_LOCAL_ONLY`
  (then it is the only seat). See [references/local-seat.md](references/local-seat.md).
- Seats are read-only and `agent-run` fixes model, effort and sandbox. A usable
  receipt has `model_ok`, `effort_ok` and `sandbox_ok` true.
- Exit 75 (no slot within `--wait`): relaunch the seat once; a second 75 makes
  it unavailable. An unavailable seat, exit 77 (quota, with its reset time from
  `agent-quota --json`), a timeout or a failed receipt is reported and never
  substituted, and the council is incomplete. Local is the exception: its 75 or
  timeout is a reported skip that does not make a mixed council incomplete (a
  Local-only council with no review is incomplete).

## Packet

Before round 1, fix known issues and run the checks. Build the run directory
`~/.local/state/council/<YYYY-MM-DD>-<slug>/` (refuse an existing one), a
frozen tree export per round, `diff-r1.patch` (later per-seat deltas) and
`packet.md`: the ask, acceptance criteria, out of scope, tree id, checks with
raw output, and what stays untested. Freeze `packet.md` after round 1. Never
include your reasoning, earlier reviews or scores, a target, or secrets. Put
each seat's brief and evidence in its own directory under `<run>/seats/<seat>-rN/`
(and each tiebreak in `<run>/tiebreak-K/`), never passing `<run>` itself as
`--add-dir`, so no seat can read `ledger.md`, other seats' files, or prior
results. For visual work, add captures from the frozen tree and concrete layout
checks. One concern per council; for mixed work, suggest splitting it. Put renders and media
under `/srv/workspaces/media`, not `~/.local/state/council/`.

Round 0 is an optional design question before code exists: one independent
pass per seat with the round-0 schema (approach, objection, cut). A design-only
council ends there with the recommended approach, the objections that stand
and what to cut.

## Rounds

Launch every seat of a round together, each its own background shell call,
with the round-1 brief and schema from the reference (`schema.json` by default;
`schema-scored.json` only when the user asked for a target score). Each run is
fresh. A round 2+ brief carries the frozen `packet.md`, the delta since that
seat's last review, current check output, neutral ids plus claims for fixes it
must confirm, and for disputed findings only, the raw counter-evidence. Never
send a returning seat its prior score, its prior `result.json`, or director
verdict labels.

Check every finding yourself; you set the final severity. Without a target
score, seats return findings and a verdict, and you derive the verdict band
from the open verified severities (clean, nits only, shoulds open, or blockers
open). Agree: make the smallest fix. Disagree: give counter-evidence
(file:line, a test, raw output); settle factual disputes with a test or
counterexample. Nits: fix if cheap, otherwise decline in one line. You may
close a blocker or should as a declined nit, recording the reason and the
seat's dissent, with no exchange or tiebreak, for three reasons only: the diff
leaves it untouched (cite the lines), it is outside the packet's scope or
threat model, or it needs a rare outside condition. Keep `<run>/ledger.md`
(director-only, outside seat directories): round, id, seat, severity,
disposition, evidence.

A seat is **current** when its latest result is on the current tree and either
approves it or holds only declined nits and claims a ruling rejected (its
dissent is recorded); with a target, its usable score on that tree also meets
the target. Nit and wording fixes made after a seat's result keep it current
(and keep its score, when scored): they need no round and are covered by the
checks rerun on the final tree. A seat is **excused** when it is a reported
Local skip; it is **unavailable** after exit 77 before its reset, a second 75,
a timeout or a failed receipt. Then decide, in order, after each review round:

1. **Fix** every verified blocker and should, every accepted raise (when
   targeted; give it a ledger id) and every claim a ruling upheld; fix nits if
   cheap or decline them.
2. **Settle disputes.** A seat whose blocker or should you dispute gets your
   raw counter-evidence in its next brief; if it still holds after that one
   exchange, take it to the tiebreak before deciding below. A rejected claim
   closes with its reason; an upheld one goes back to step 1.
3. **Done** when every seat that is neither excused nor unavailable is current,
   no seat is unavailable, and nothing is pending (no open item, unconfirmed
   fix, or unanswered counter-evidence).
4. **Incomplete now** when nothing is pending and the only seats keeping step 3
   from firing are unavailable, or when a target is unmet although every
   available seat has a result on the current tree and nothing is pending
   (including when a seat's score was marked unusable).
5. **Next round** otherwise, within the cap of 3 review rounds (4 with a
   target). It seats every available seat with an open item, a fix or
   counter-evidence to answer, or (when targeted) an accepted raise. When no
   blocker or should is open, or in the last round allowed, it also seats every
   available seat that is not current. A returning seat gets the delta from the
   tree it last reviewed.
6. **At the cap**, fix what the last round verified and report any blocker or
   should fix no seat confirmed, open item or unmet target as incomplete.

Stop early when a fix oscillates (a behavior returns after a fix meant to keep
both): report both sides. If review grew the diff, cut first. Never agree just
to end the loop.

**Target.** Numeric scores are requested only when the user asks for a target
score: "push a 9.5" or "to N" needs every seat that is not excused at N or
above; "+0.2" needs each such seat 0.2 above its own round-1 score (capped at
10). Seats never learn that a target exists. Compute score movement from the
receipts; never show a seat its prior score. A fix, evidence the seat accepts,
or a ruling moves a score; persuasion does not. When a seat's score contradicts
its own open findings (outside the band its own open findings set, or `APPROVE`
with a blocker or should open), mark that score unusable and report the target
as unmet; do not rerun the seat.

**Tiebreak.** A material dispute (a blocker or should still disputed after one
exchange of counter-evidence) that survives a reproducible check or turns on
interpretation goes to one fresh, blinded adjudicator in its own directory
(`<run>/tiebreak-K/`), with only the claim, the raw evidence and both
arguments; the invocation, brief and ruling schema are in the reference. Choose
the adjudicator from a cloud model family other than both the claimant's and
the director's where one is eligible (OpenAI: `astra`, `sol`; Anthropic:
`opus`, `fable`; Google: `neon`; prefer `opus`, `astra` or `neon`). Apart from
the three nit reasons above you never rule on your own decline. If no eligible
model from another family can judge independently, record the dissent and leave
the item open in the report.

## Report

The council is **done** as defined in step 3;
otherwise **incomplete**: show each open item with 2-3 lines per side and
never imply approval. Council approval is advice: a gated change still needs
the release audit, and nothing here overrides an auditor BLOCK or UNVERIFIED.

Report rounds, seat availability, fixed and declined findings with reasons,
dissent, open items, diff size before and after, and the checks rerun on the
final tree. Run `council-yield add` (syntax in the reference) before removing
the run's `tree-r*` exports (leftover `tree-r*` dirs are also pruned after 3 d
by `nous-disk-hygiene.timer`). Put its table under `## Council review` with a
`Rounds: N` line: in the PR description only when the user asked to ship or
update the PR, otherwise in the final reply.

Seat, model and effort changes go through `model-eval`; Tucker decides.
