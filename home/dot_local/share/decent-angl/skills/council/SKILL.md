---
name: council
description: Multi-model review or design council that loops until the seats are satisfied or progress plateaus. Use only when the user says "council", "full council" or "Sol high council" (a request quoted verbatim as theirs in a handoff counts); seat names or a target ("push a 9.5", "+0.2") in that request shape it. Never self-convene.
argument-hint: "[seat names] [to N | +D] [what to review or decide]"
---

# Council

Models from different families review the same evidence independently. You,
the director, verify each finding, fix, and reconvene until every seat is
satisfied or progress plateaus (see Confirmation and stop). Adapted from Theo
Browne's tstack `council` and `sol-loop`. Independent first opinions carry
most of the value and reviewer precision is low, so verification is your job.

First check the trigger. If the user did not say "council", stop: your own
consult is one `agent-run ask --model sol`. Seats run through `agent-run`; where
it is unavailable, say so and stop. Under `AGENT_LOCAL_ONLY` only Local can sit.

## Seats

| Seat | `agent-run ask --model` / runner | Emphasis (goes in the brief) |
| --- | --- | --- |
| Sol | `sol` (GPT-6.2 Sol xhigh) | Breaker: local invariants, boundary inputs and races, each with a concrete repro |
| Fable | `fable` | Design & craft: visual, layout, interaction ergonomics and structural quality against existing patterns; improve intended capabilities rather than cutting them |
| Astra | `astra` (GPT-6.2 Astra high) | Lifecycle: walk real use end to end across modules and over time—handoffs, saved state, upgrades, relaunch and failure recovery |
| Opus | `opus` (fresh Opus 5.5 high) | Skeptic: packet assumptions, evidence gaps, scope drift and complexity the change adds without need |
| Local | `local` (nous vLLM model, medium; trial) | Fact-check: compare what the change says (docs, help text, comments, test names, acceptance criteria) with what its code does; trust tool output in the packet (counts, hashes, test runs) unless the files contradict it |
| Neon | `agy` built-in `research` subagent (`Model: "inherit"`) | Prose & clarity: first-time reader or user view—copy, typography and visual/information hierarchy, docs/CLI clarity and blind spots |

- `council` and `full council` both seat every seat the current director can
  run. "Sol high council" seats Sol alone; named seats replace the set.
- Seats are read-only: Codex seats run in a read-only sandbox, Claude seats
  with Read/Grep/Glob/WebSearch/WebFetch only and no MCP, Local in bwrap with
  read/grep/glob only on a local slot. `agent-run` fixes model and effort; no
  seat takes a temperature: diversity is model family, effort and emphasis.
- Availability: Local needs Linux bwrap and the nous endpoint (on a GPU lease
  the endpoint answers 503 and the seat is skipped). It runs with
  `--timeout 900 --wait 0` (trial settings) so it never holds a round: exit 75
  (local slots busy) or a timeout is a skip. With the brief's 12-tool-call
  budget it finished 4 of 6 inputs of 1,300-2,500 lines in 6-10 minutes; the
  failures were its 16,384-token output cap and whole-file design reads, so
  give it a diff and keep its findings few. Expect high precision, low recall. A Local skip, for any reason here or below, is reported under seat
  availability but does not by itself make the council incomplete. Neon sits only when `agy`
  directs, via Antigravity's built-in `research` subagent (`Model: "inherit"`,
  read-only sandbox, no network, fresh conversation per round); never launch or
  drive `agy` from another director or the shell. Under any other director an
  unnamed Neon is outside the roster: note it under seat availability; it does
  not make the council incomplete. Any other seat that is unavailable (Neon
  included when named), is reported under seat availability, never substituted,
  and the council continues incomplete.
- A usable `agent-run` receipt has `model_ok`, `effort_ok` and `sandbox_ok` all
  true: Codex uses rollout evidence; Claude uses API-request effort/model and
  prompt-snapshot tool evidence; Local uses session changes plus runner-attested
  bwrap (worker-writable, not independent attestation). Missing evidence is
  unverified, not assumed. Neon has no receipt (model and effort inherited);
  validate its JSON against the round schema before accepting it.
- Run `agent-quota` before each round and skip a seat whose pool is under 10%
  (Fable and Opus share the Claude 7-day pool with Claude Code; Claude has no
  5-hour limit; Local has no quota). Also skip a seat whose run ends other than
  `ok`, times out, or reports a verification issue (another model served).
  Report each skip and never substitute; a skip other than Local's leaves the
  council incomplete.
  `claude no-snapshot` means the Claude pool is unknown: say so rather than
  treating it as measured. Neon's Google AI pool is unmeasured: say so.
- Local is on trial: after five scored councils on the current local model,
  put its `council-yield summary` row (verified findings it alone found,
  declined rate) to Tucker for keep or drop, with the councils that skipped
  it and why (`agent-run list` shows each `-local-` run's state).

## Packet

Before round 1, fix known issues and run the checks: seats review the current
work, never known-broken code. Seats read from the run directory
`~/.local/state/council/<YYYY-MM-DD>-<slug>/` and, for context, a tree export:
`mkdir <run>/tree-rN && git archive <tree> | tar -x -C <run>/tree-rN`. Seats
start in that export (`--repo <run>/tree-rN`), so later edits to your working
tree cannot leak into a round.

- Candidate: a commit, or for uncommitted work a tree built without touching
  the user's index: `export GIT_INDEX_FILE=$(mktemp -u); git read-tree HEAD;
  git add <paths>; git write-tree; rm -f "$GIT_INDEX_FILE"; unset
  GIT_INDEX_FILE`. Write `git diff <base> <tree>` to `diff-r1.patch`; from
  round 2, rebuild the tree and write `git diff <previous tree> <tree>` to
  `delta-rN.patch`.
- `packet.md`, frozen after round 1: the ask, acceptance criteria, what is out
  of scope, the tree id, the checks with raw output, and what stays untested.
  Pointers are labelled as pointers. Never include your reasoning, earlier
  reviews or scores, the target, or secrets.
- For visual or UI changes, render captures from the frozen candidate tree at
  the key viewports/states into `<run>/captures-rN/` using self-describing
  filenames (`<tree7>-<viewport>-<state>.png`, never burned onto the image) and
  list round-1 capture paths (with tree id, viewport and state) plus concrete
  layout/style checks in `packet.md`. Seats can inspect renders directly
  (Fable and Opus via `Read`, Sol and Astra via `view_image`, Local via `read`,
  Neon via `read_file`, all with absolute paths); still keep concrete
  layout/style checks for verifiable measurements and list uncaptured states
  under untested. If appearance changes in a later round, render
  `<run>/captures-rN/` from that round's tree and rerun affected layout/style
  checks (later briefs: see Next round).
- One concern per council. For mixed work, tell the user and suggest
  splitting the work itself; never clip a diff silently.
- Round 0 is an optional design question before any code exists: the packet
  holds the question, constraints and options. Give each seat its emphasis from
  the table above (no score schema); name `agent-run` runs
  `<run>-<seat>-design` (outside the scored `-rN` pattern) and save Neon's
  reply to `<run>/neon-r0.json`. Seats answer with their best approach,
  strongest objection, and what—if anything—to simplify or cut while preserving
  requested capabilities (`"none"` if nothing should be cut), using
  `{"type":"object","additionalProperties":false,"required":["approach","objection","cut"],"properties":{"approach":{"type":"string"},"objection":{"type":"string"},"cut":{"type":"string"}}}`.
  A design-only council ends there with the recommended approach, the
  objections that stand and what to simplify or cut; scores and targets start
  in round 1.

## Rounds

Write `<run>/schema.json` (below) and one brief per seat,
`<run>/brief-<seat>-rN.md`; in run names `<run>` is the full directory name
`<YYYY-MM-DD>-<slug>`. Start every seat in one message, each as its own shell
call (in Claude Code, Bash with `run_in_background` and `timeout` >= 3600 s; in
`agy`, separate `run_command` calls that continue in the background). `agent-run`
queues a seat for a slot; relaunch one that still exits 75, never skip it
(Local excepted: its 75 is a skip, see Availability).

```
agent-run ask --model <seat> --name <run>-<seat>-rN --repo <run>/tree-rN \
  --add-dir <run> --schema <run>/schema.json --brief <run>/brief-<seat>-rN.md --timeout 1800
```

For Local, use `--timeout 900 --wait 0` instead (see Availability), and end its
brief with: `Budget: answer within 12 tool calls. Read the diff first and open
other files only to confirm a specific suspicion; a partial review with
concrete findings beats no answer.`

For round 0 (design question), use `--name <run>-<seat>-design` and
`--schema <run>/schema-r0.json` (containing the round-0 schema above), passing
`--repo <run>/tree-r0` only when the question reviews an existing repo export
(otherwise omit `--repo` and keep `--add-dir <run>`).

When `agy` directs and Neon sits, invoke
`invoke_subagent(TypeName="research", Model="inherit", Role="Council Neon rN")`
in the same turn with the same brief (passing absolute paths to `<run>/packet.md`,
`<run>/schema.json` or the inline round-0 schema, and any
tree/diff/captures/prior-result files) plus:
`Return ONLY a single JSON object matching the round schema (no markdown fences, no prose).`
Validate the reply against the schema and save it to `<run>/neon-rN.json` (or
`<run>/neon-rN-bounce.json` on a bounce, using a fresh subagent).

Each run is fresh and keeps nothing between rounds, so a seat's later brief
carries its own previous result. The run prints its id and result path; read
the result JSON from there. Round-1 brief, with a distinct id letter per seat:

```
Council seat, round 1. Review only.
Packet: ~/.local/state/council/<run>/packet.md and diff-r1.patch.
Emphasis: <emphasis>. Still cover correctness, scope and user outcome.
Judge from the code and evidence, not from other reviewers' findings.
In top_risk, name the single most likely way this ships broken or fails the
user.
Each finding (ids <letter>-01, -02, ...): exact location, the concrete
failure, and the evidence that would change your mind. blocker = the intended
case is wrong or the contract is broken. should = a real defect within the
intent, plausible in normal use or reachable by an attacker. nit = anything
else, including states that need rare outside conditions and extra scope.
Score with one decimal, e.g. 8.6. The integer is the band: 10 nothing to fix
or cut; 9 ship, nits only; 7-8 shoulds open; 5-6 a blocker; below 5 wrong
approach. The tenth ranks the work within its band. APPROVE means no blocker
or should. In raise, name the change that would most raise your score, or
none. From round 2, list in basis the ids behind any score change.
```

`schema.json`:

```json
{"type":"object","additionalProperties":false,"required":["score","verdict","top_risk","raise","basis","findings"],"properties":{"score":{"type":"number","minimum":0,"maximum":10},"verdict":{"type":"string","enum":["APPROVE","CHANGES"]},"top_risk":{"type":"string"},"raise":{"type":"string"},"basis":{"type":["array","null"],"items":{"type":"string"}},"findings":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["id","status","severity","location","claim","fix"],"properties":{"id":{"type":"string"},"status":{"type":["string","null"],"enum":["new","resolved","open",null]},"severity":{"type":"string","enum":["blocker","should","nit"]},"location":{"type":"string"},"claim":{"type":"string"},"fix":{"type":"string"}}}}}}
```

Check every finding yourself; you set the final severity. Agreement between
seats is not proof.

- Agree: make the smallest fix.
- Disagree: give counter-evidence (file:line, a test, raw output). Settle a
  factual dispute by writing the test or the counterexample.
- Nit: fix it if cheap; otherwise decline it in one line and list it as
  follow-up. Out of scope: decline it the same way.

Keep one ledger in `<run>/ledger.md`: id, seat, severity, disposition, evidence
(when Neon sits, record the `agy` director model, or `unknown` if unavailable).

**Next round.** Hold one while a seat has an open blocker or should or a fix
to confirm, or while it is below a target and its raise names a change you
accept. Seat those, plus any seat below a target; a seat that approved and
meets any target sits out until the confirmation round. Nit fixes, and
wording fixes that keep the meaning, need no round. On visual work, whenever
appearance changed since `packet.md`, carry the newest applicable capture paths
(tree id, viewport, state) and refreshed layout/style checks into every
later-round brief—including for returning seats when the current round itself
is non-visual. Each brief carries only the following (a Local brief, in every
round and bounce, also ends with the budget line from Rounds):

```
Council seat, round N. Review only. Packet: ~/.local/state/council/<run>/packet.md.
Emphasis: <emphasis>. Still cover correctness, scope and user outcome.
Tree <id> in <run>/tree-rN; delta: <run>/delta-rN.patch (a seat returning
from sitting out gets `git diff <tree it last reviewed> <tree>` instead).
Checks: <raw output or path>; captures: <latest applicable paths + layout checks, if appearance changed since packet.md>.
Your last result: <run>/<that seat's previous result.json, copied>.
Your rows: <id, disposition, evidence>.
Mark each of your ids resolved or open, raise new findings on changed code or
any blocker or should you missed in scope, and re-score, listing in basis
the ids behind any change.
```

Never restate the question, add a verdict or scale, or send other seats'
findings.

A score outside the band its own open findings set, APPROVE with a blocker or
should open, or a score change with no ids in basis goes back to the seat once
(a run named `<run>-<seat>-rN-bounce` carrying the mismatch); if it stands,
that seat is not satisfied.

**Target.** "push a 9.5" or "to N" needs every seat at N or above; "+0.2"
needs every seat 0.2 above its own round-1 score (10 counts as met). A seat
re-scores against its own earlier result, so the step is a comparison, not a
fresh guess. A fix, evidence the seat accepts, or a ruling can move a score;
persuasion cannot. A raise is a finding like any other. Seats never learn that
a target exists: no packet, brief or message names it, the stop rule, a seat's
distance from it, or another seat's score, and every round asks every seat the
same thing.

**Tiebreak.** A blocker or should the seat still holds after answering your
counter-evidence once, or one the seats disagree on, goes to one fresh
`agent-run ask --model opus --name <run>-tiebreak-K`, never a seat, with only
the claim, the evidence and both arguments. You wrote the code, so never rule
on your own decline. A ruling closes its item; new evidence makes a new
finding. Pass the ruling to the seat in its next brief. Applying it needs no
round unless it changes behavior outside that item. If Opus is unavailable
(`AGENT_LOCAL_ONLY`, quota), the item stays open and goes to the user in the
report.

**Confirmation and stop.** Confirm when no seat holds an open item, when two
scored rounds in a row each add at most one verified should, no blocker and no
accepted raise, or after round 2 without a target (round 6 with one): fix what
is open and seat every seat that sat a scored round once on the final tree
(skip this when those seats already approved that exact tree and meet any
target). If confirmation finds a verified blocker or should, fix it; with a
target, or when a below-target seat raises a change you accept, confirm once
more with those seats. Anything still open after that is reported as
incomplete. Declined and ruled items add nothing. Stop early when a behavior
comes back a second time after a fix meant to keep both items: the fixes are
oscillating, so report both sides. If review grew the diff, cut first. Never
agree just to end the loop.

## Stop and report

A seat is satisfied when it approves, or when all it still holds are declined
nits or ruled items (record that dissent); with a target it must also meet
it. The council is **done** when every seated member is satisfied (a Local
seat skipped in the last round it was due is reported, not required) and no
blocker or should is open, and **incomplete** when it stops before
then: show each open item with 2-3 lines per side and never imply approval.
Council approval is advice: a change under the release gate still needs the
release audit, and nothing here overrides an auditor BLOCK or UNVERIFIED.

Report rounds, seat availability, fixed and declined findings with reasons,
dissent, open items, the diff size before and after, and the fixes made
after the last round, with the checks rerun on the final tree. Remove the
run's `tree-r*` exports. Then, when at least one seat has a verified scored
round (Neon: a saved `neon-rN.json`) or a bare run exists, run

```
council-yield add <run> <lines> <seat>=<alone>/<shared>/<declined> ... [<name> ...]
```

where `<run>` is the run directory name, with one counted entry per seat that
sat a scored round and bare run names (`<run>-tiebreak-1`,
`<run>-<seat>-design` for `agent-run` round-0 runs; report Neon's local
`neon-r0.json` separately since `council-yield` resolves bare names only from
`agent-run` receipts) for the rest. lines is insertions plus deletions from
`git diff --shortstat <base> <tree>` for round 1; alone and shared count the
seat's verified blockers and shoulds; declined counts its findings you rejected or downgraded. It reads model,
rounds, time and cost from the `agent-run` receipts (falling back to
`<run>/neon-rN.json` for `agy`'s `research` subagent), appends to the
machine-local `~/.local/state/council/yield.tsv`, and prints the per-round
table (score, duration, cost). Put that table under `## Council review` with a `Rounds: N`
line: in the PR description (never a comment) only when the user asked to
ship or update the PR, otherwise in the final reply.

## Changing seats

Seats are added, dropped or upgraded only through the council lane in
`model-eval`, and the user decides. Each `agent-run` seat is one
`agent-run ask --model` choice: changing its model or effort is a change to
`agent-run`'s model map and this table. Neon inherits `agy`'s director model;
Local is whatever nous serves (the local OMP profile, promoted through
`nous-eval`), so a new local model reruns the admission pair and restarts the
trial.
