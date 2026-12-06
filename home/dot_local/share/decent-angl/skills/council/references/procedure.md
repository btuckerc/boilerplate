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
  `git diff <previous tree> <tree> > <run-path>/delta-rN.patch`; a seat whose
  last reviewed tree is older gets its own
  `git diff <tree it last reviewed> <tree> > <run-path>/delta-<seat>-rN.patch`.
- Captures (visual work): render from the frozen tree into
  `<run-path>/captures-rN/<tree7>-<viewport>-<state>.png` (never burn labels
  onto the image) and list paths, tree id, viewport and state in `packet.md`
  with concrete layout checks; list uncaptured states under untested. When
  appearance changes later, render that round's captures and carry the newest
  ones into every later brief.

## Launch

One background shell call per seat (in Claude Code: Bash with
`run_in_background` and `timeout` of at least 3060000 ms):

```
agent-run ask --model <model> --name <run>-<seat>-rN --repo <run-path>/tree-rN \
  --add-dir <run-path> --schema <run-path>/schema.json --brief <run-path>/brief-<seat>-rN.md --timeout 1800
```

`<seat>` is the model's name, or for a second seat of the same model in a
round its name plus a number (`--model neon --name <run>-neon2-rN`, counted as
`neon2=...`; `council-yield summary` merges it under `neon`).

Round 0: `--name <run>-<seat>-design --schema <run-path>/schema-r0.json`, and
`--repo <run-path>/tree-r0` only when the question reviews existing code.
Local: `--timeout 900 --wait 0` (exit 75 or any non-ok receipt — timeout, unverified, failed — is a skip) and end its
brief with `Budget: answer within 12 tool calls. Read the diff first and open
other files only to confirm a specific suspicion; a partial review with
concrete findings beats no answer.`
As the non-voting probe (`--name <run>-local-probe-rN`), add before the budget
line: `Non-voting probe: run the changed code to check concrete behaviour. Report
a blocker or should only with the exact command you ran and its observed
output; anything you could not run is a nit. Your score and verdict are not
counted.` The command-and-output rule applies to probe and code reviews, not
when Local sits as the sole seat on prose or design. Launch the probe with the
cloud seats; do not wait for it to close a round.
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

Round-0 brief: the packet path, the seat's emphasis, and "Answer with your
best approach, strongest objection, and what (if anything) to simplify or cut
while keeping requested capabilities ("none" if nothing)."

`schema.json`:

```json
{"type":"object","additionalProperties":false,"required":["score","verdict","top_risk","raise","basis","findings"],"properties":{"score":{"type":"number","minimum":0,"maximum":10},"verdict":{"type":"string","enum":["APPROVE","CHANGES"]},"top_risk":{"type":"string","minLength":1},"raise":{"type":"string"},"basis":{"type":["array","null"],"items":{"type":"string"}},"findings":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["id","status","severity","location","claim","fix"],"properties":{"id":{"type":"string"},"status":{"type":["string","null"],"enum":["new","resolved","open",null]},"severity":{"type":"string","enum":["blocker","should","nit"]},"location":{"type":"string"},"claim":{"type":"string"},"fix":{"type":"string"}}}}}}
```

## Briefs

Round 1, with a distinct id letter per seat:

```
Council seat, round 1. Review only.
Packet: <run-path>/packet.md and <run-path>/diff-r1.patch.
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

Later rounds carry only this (never restate the question, add a verdict or
scale, or send other seats' findings or any target):

```
Council seat, round N. Review only. Packet: <run-path>/packet.md.
Emphasis: <emphasis>. Still cover correctness, scope and user outcome.
Tree <id> in <run-path>/tree-rN; delta: <run-path>/delta-rN.patch (or delta-<seat>-rN.patch).
Checks: <raw output or path>; captures: <latest paths + layout checks, if appearance changed>.
Your last result: <run-path>/<that seat's previous result.json, copied>.
Your rows: <id, disposition, evidence>.
Mark each of your ids resolved or open; reopen a closed id only with new
evidence. Raise new findings on the delta and what it touches; elsewhere, only
a blocker you missed. For each blocker or should, give the failing input or
sequence and who it affects. Re-score, listing in basis the ids behind any
change.
```

## Bounce and tiebreak

Bounce (targeted councils only): rerun the seat as `<run>-<seat>-rN-bounce`
with its result, the mismatch in one line, and the same schema.

Tiebreak: write `<run-path>/tiebreak-K.md` with only the claim, the evidence
(file:line, test output) and both arguments, and
`<run-path>/schema-ruling.json`:

```json
{"type":"object","additionalProperties":false,"required":["ruling","reason"],"properties":{"ruling":{"type":"string","enum":["upheld","rejected"]},"reason":{"type":"string"}}}
```

```
agent-run ask --model <opus, or astra when Opus raised the claim or is unavailable> --name <run>-tiebreak-K --repo <run-path>/tree-rN \
  --add-dir <run-path> --schema <run-path>/schema-ruling.json --brief <run-path>/tiebreak-K.md --timeout 1800
```

Record the ruling in `ledger.md` against the item and pass it to the seat in
its next brief.

## Yield

When at least one seat has a verified scored round or a bare run exists:

```
council-yield add <run> <lines> <seat>=<alone>/<shared>/<declined> ... [<name> ...]
```

One counted entry per seat that sat a scored round; bare run names
(`<run>-tiebreak-1`, `<run>-<seat>-design`, `<run>-local-probe-rN` — never
`local=...` for a non-voting probe) for the rest. `lines` is
insertions plus deletions from `git diff --shortstat <base> <tree>` for round
1; alone and shared count the seat's verified blockers and shoulds; declined
counts its findings you rejected or downgraded. It appends to
`~/.local/state/council/yield.tsv` and prints the per-round table.
