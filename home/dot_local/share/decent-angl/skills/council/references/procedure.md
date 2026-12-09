# Council procedure

`<run>` is the run directory name `<YYYY-MM-DD>-<slug>`; `<run-path>` is its
expanded absolute path (never `~`). Create it with `mkdir` (no `-p`): if it
exists, pick another slug.

## Candidate and exports

- Committed work: the candidate is the commit. Uncommitted work: build a tree
  without touching the user's index:

  ```sh
  # The index lives in the run folder, never the user's; a failed step leaves tree empty.
  tree=$(GIT_INDEX_FILE=<run-path>/index-rN sh -c 'git read-tree HEAD && git add -- "$@" && git write-tree' sh <paths>) \
    || { echo "tree build failed: do not export" >&2; tree=; false; }
  ```

- Export per round, from the repository root (a subdirectory archives only its subtree):
  `mkdir <run-path>/tree-rN && git -C "$(git rev-parse --show-toplevel)" archive <tree> | tar -x -C <run-path>/tree-rN`.
- Round 1: `git diff <base> <tree> > <run-path>/diff-r1.patch`. Later rounds:
  for each returning seat, diff from the tree it last reviewed to `<tree>` into
  that seat's directory (`<seat-dir>/delta.patch`).
- Seat directories: for each seat in round N, create
  `<seat-dir>` = `<run-path>/seats/<seat>-rN` (round 0:
  `<run-path>/seats/<seat>-design`). Copy — do not symlink — `packet.md`,
  `diff-r1.patch` (round 1) or `delta.patch` (round 2+), any latest captures,
  and any raw counter-evidence files for that seat into `<seat-dir>`, and write
  `<seat-dir>/brief.md` there. Keep `ledger.md`, schemas and other seats' files
  outside `<seat-dir>` so a seat cannot read them.
- Captures (visual work): render from the frozen tree into
  `<run-path>/captures-rN/<tree7>-<viewport>-<state>.png` (never burn labels
  onto the image) and list paths, tree id, viewport and state in `packet.md`
  with concrete layout checks; list uncaptured states under untested. When
  appearance changes later, render that round's captures and copy the newest
  ones into each returning seat's directory.

## Launch

One background shell call per seat (in Claude Code: Bash with
`run_in_background` and `timeout` 7200000):

```
agent-run ask --model <model> --name <run>-<seat>-rN --repo <run-path>/tree-rN \
  --add-dir <run-path>/seats/<seat>-rN --schema <run-path>/schema.json \
  --brief <run-path>/seats/<seat>-rN/brief.md
```

Use `--schema <run-path>/schema-scored.json` only when the user asked for a
target score. Never pass `<run-path>` itself to `--add-dir`.

`<seat>` is the model's name, or for a second seat of the same model in a
round its name plus a number (`--model neon --name <run>-neon2-rN`, counted as
`neon2=...`; `council-yield summary` merges it under `neon`).

Round 0: `--name <run>-<seat>-design --add-dir <run-path>/seats/<seat>-design --schema <run-path>/schema-r0.json --brief <run-path>/seats/<seat>-design/brief.md`,
and `--repo <run-path>/tree-r0` only when the question reviews existing code.
Local: `--timeout 900 --wait 0` (its exit 75 or timeout is a skip) and end its
brief with `Read the diff first and open other files only to confirm a specific
suspicion; a partial review with concrete findings beats no answer.`
As the non-voting probe (`--name <run>-local-probe-rN`), add before that triage
line: `Non-voting probe: run the changed code to check concrete behaviour.
Report a blocker or should only with the exact command you ran and its observed
output in evidence; anything you could not run is a nit. Your verdict (and
score, if any) are not counted.` The command-and-output rule applies to probe
and code reviews, not when Local sits as the sole seat on prose or design.
Launch the probe with the cloud seats; do not wait for it to close a round.
Verify each repro before adopting a finding: read the command, then rerun it in
a Local consult (same sandbox and limits) whose brief asks it to run that exact
command and report the exit code and output — never directly on the host or in a
worker, since it runs the reviewed code. Compare the `bash` tool result in that
rerun's `events.jsonl`, not the model's prose. Record it in the ledger under
seat `local` with disposition `probe-verified`, `probe-false` or
`probe-unverifiable`.

## Schemas

`schema-r0.json`:

```json
{"type":"object","additionalProperties":false,"required":["approach","objection","cut"],"properties":{"approach":{"type":"string","minLength":1},"objection":{"type":"string","minLength":1},"cut":{"type":"string","minLength":1}}}
```

Round-0 brief: the packet path in `<seat-dir>`, the seat's emphasis, and "Answer
with your best approach, strongest objection, and what (if anything) to simplify
or cut while keeping requested capabilities ("none" if nothing)."

`schema.json` (default review rounds, no numeric score):

```json
{"type":"object","additionalProperties":false,"required":["verdict","top_risk","findings"],"properties":{"verdict":{"type":"string","enum":["APPROVE","CHANGES"]},"top_risk":{"type":"string","minLength":1},"findings":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["id","status","severity","location","claim","evidence","fix"],"properties":{"id":{"type":"string"},"status":{"type":["string","null"],"enum":["new","resolved","open",null]},"severity":{"type":"string","enum":["blocker","should","nit"]},"location":{"type":"string"},"claim":{"type":"string"},"evidence":{"type":"string"},"fix":{"type":"string"}}}}}}
```

`schema-scored.json` (targeted councils only, when the user asks for `to N` or `+D`):

```json
{"type":"object","additionalProperties":false,"required":["score","verdict","top_risk","raise","findings"],"properties":{"score":{"type":"number","minimum":0,"maximum":10},"verdict":{"type":"string","enum":["APPROVE","CHANGES"]},"top_risk":{"type":"string","minLength":1},"raise":{"type":"string"},"findings":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["id","status","severity","location","claim","evidence","fix"],"properties":{"id":{"type":"string"},"status":{"type":["string","null"],"enum":["new","resolved","open",null]},"severity":{"type":"string","enum":["blocker","should","nit"]},"location":{"type":"string"},"claim":{"type":"string"},"evidence":{"type":"string"},"fix":{"type":"string"}}}}}}
```

## Briefs

Round 1, with a distinct id letter per seat, written to `<seat-dir>/brief.md`:

```
Council seat, round 1. Review only.
Packet: <seat-dir>/packet.md and <seat-dir>/diff-r1.patch.
Emphasis: <emphasis>. Still cover correctness, scope and user outcome.
Judge from the code and evidence, not from other reviewers' findings.
In top_risk, name the single most likely way this ships broken or fails the
user.
Each finding (ids <letter>-01, -02, ...): exact location, the concrete
failure, evidence (failing input, command and observed output, or empty
string when none), and the fix. blocker = the intended case is wrong or the
contract is broken. should = a real defect within the intent, plausible in
normal use or reachable by an attacker. nit = anything else, including states
that need rare outside conditions and extra scope.
`APPROVE` means no blocker or should.
```

Targeted councils only (with `schema-scored.json`), append this to the round-1
and round-2+ briefs (never mention that a target exists; compute score movement
from the receipts):

```
Score with one decimal, e.g. 8.6. The integer is the band: 10 nothing to fix
or cut; 9 ship, nits only; 7-8 shoulds open; 5-6 a blocker; below 5 wrong
approach. The tenth ranks the work within its band. In raise, name the change
that would most raise your score, or none.
```

Later rounds carry only this in `<seat-dir>/brief.md` (never include the seat's
prior score, prior `result.json`, director verdict labels, other seats'
findings, or any target):

```
Council seat, round N. Review only.
Packet: <seat-dir>/packet.md.
Emphasis: <emphasis>. Still cover correctness, scope and user outcome.
Tree <id> in <run-path>/tree-rN; delta since your last review: <seat-dir>/delta.patch.
Checks: <raw output or path in <seat-dir>>; captures: <latest paths in <seat-dir> + layout checks, if appearance changed>.
Fixes to confirm: <id: original claim> (omit if none).
Disputed items (raw counter-evidence): <id: original claim — file:line, test output or path in <seat-dir>> (omit if none).
Mark each listed id resolved or open. Raise new findings on the delta and
what it touches; elsewhere, only a blocker you missed. For each finding,
give exact location, concrete failure, evidence (failing input, command and
observed output, or empty string when none), and fix. `APPROVE` means no
open blocker or should.
```

## Tiebreak

Create `<run-path>/tiebreak-K/` and write `<run-path>/tiebreak-K/brief.md` with
only the claim, the raw evidence (file:line, test output; copy any evidence
files into `<run-path>/tiebreak-K/`), and both arguments without seat names,
scores or ledger rows. Write `<run-path>/schema-ruling.json`:

```json
{"type":"object","additionalProperties":false,"required":["ruling","reason"],"properties":{"ruling":{"type":"string","enum":["upheld","rejected"]},"reason":{"type":"string"}}}
```

Choose a fresh cloud model from a model family other than both the claimant's
and the director's where one is eligible (OpenAI: `astra`, `sol`; Anthropic:
`opus`, `fable`; Google: `neon`; prefer `opus`, `astra` or `neon`):

```
agent-run ask --model <eligible model outside claimant and director families> \
  --name <run>-tiebreak-K --repo <run-path>/tree-rN \
  --add-dir <run-path>/tiebreak-K --schema <run-path>/schema-ruling.json \
  --brief <run-path>/tiebreak-K/brief.md
```

Record the ruling in `ledger.md` against the item (upheld goes back to fixing;
rejected closes with its reason and recorded dissent). If no model outside both
families can judge independently, record the dissent and leave the item open.

## Yield

When at least one seat has a verified review round or a bare run exists:

```
council-yield add <run> <lines> <seat>=<alone>/<shared>/<declined> ... [<name> ...]
```

One counted entry per seat that sat a verified review round (scoreless or
scored); bare run names (`<run>-tiebreak-1`, `<run>-<seat>-design`,
`<run>-local-probe-rN` — never `local=...` for a non-voting probe) for the
rest. `lines` is insertions plus deletions from `git diff --shortstat <base> <tree>`
for round 1; alone and shared count the seat's verified blockers and shoulds;
declined counts its findings you rejected or downgraded. It appends to
`~/.local/state/council/yield.tsv` and prints the per-round table.
