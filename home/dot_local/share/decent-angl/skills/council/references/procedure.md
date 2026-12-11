# Council procedure

## Freeze the decision

`<run>` is `<YYYY-MM-DD>-<slug>`, starting the slug with the project name.
Use absolute paths. Create `<run-path>` under `~/.local/state/council/` with
`mkdir` without `-p`. Pick a new slug on collision.

- Put the ask, acceptance criteria, constraints, exclusions, baseline, tree
  id, checks with raw output and untested paths in `packet.md`. Remove secrets,
  prior opinions, authorship, reviewer identities, scores and targets. Freeze
  it for the pass. If round 1 supplies optional pre-audit discovery, include
  the contract and the exact `Threat-Model:` line from the release procedure.
  Carry that line unchanged into the separate audit packet.
- Keep `ledger.md` private. Record the initial choice, questions, seat ids,
  tree per round, receipt ids and exits (including refusals without receipts).
  For each root cause track id, reporters, origin, severity, evidence, decision,
  change, check and independent confirmation if any. Include objections and
  what changed the outcome. Keep this short.
- Use the commit for committed work. For an uncommitted candidate, from the
  repo root build a tree with a fresh private index and explicit paths.

  ```sh
  tree=$(GIT_INDEX_FILE=<run-path>/index-rN sh -c 'git read-tree HEAD && git add -- "$@" && git write-tree' sh <paths>) \
    || { echo "tree build failed: do not export" >&2; tree=; false; }
  ```

- Stop on any failed step. Export from the repo root with `pipefail` enabled.

  ```sh
  mkdir <run-path>/tree-rN && git archive <tree> | tar -x -C <run-path>/tree-rN
  git diff <base> <tree> > <run-path>/diff-r1.patch
  ```

  Create the full diff for round 1. For each later reviewer use
  `git diff <last-tree-for-that-seat> <tree>` for its `delta.patch`. Give a
  fresh skeptic the repair delta and enough baseline context to test it.
- Create `<seat-dir>` = `<run-path>/seats/<seat>-rN/` per seat and round.
  Copy, never symlink, the packet, relevant diff, check output and evidence
  into it. Write `brief.md` inside it. Neon sees the whole brief folder.
  Keep schemas, ledger, results and peers' files outside. Never grant
  `<run-path>` itself via `--add-dir` or `--repo`.
- Render from the frozen candidate under `/srv/workspaces/media`. Record
  tree, viewport, state and concrete layout checks. Copy only the necessary
  captures to each seat, without identifying labels. Refresh on visual changes.

## Launch and reconcile

Save the chosen JSON schema under `<run-path>`. Launch independent asks
together, one unpiped background shell call each (Claude Code Bash with
`run_in_background` and `timeout` 7200000). Use the base model key and a
stable seat id throughout, e.g. `--model neon` with `<seat>` = `neon2`.

```
agent-run ask --model <model> --name <run>-<seat>-rN --repo <run-path>/tree-rN \
  --add-dir <seat-dir> --schema <run-path>/schema.json --brief <seat-dir>/brief.md
```

Use the phase-specific names and schemas below. When no tree is needed, use
an empty `tree-rN` as `--repo` (omission grants the current directory).
Tell Neon to write scratch files only in `$TMPDIR`, never `/tmp`.
Read results on completion. Leave launcher limits in place (3 Codex, 10 agy,
2 Claude, 4 Local). Leave space for workers and audits. Before optional
expansion check `agent-quota --json`. Avoid more than two seats on a pool above
75% usage or with stale or unknown quota. Preserve explicitly requested counts.

- On exit 75 retry once with the same name. A second 75, timeout, failed or
  unverified receipt makes the required seat unavailable. On 77 report quota
  refusal and reset time. Never automatically pass `--ignore-quota` or silently
  substitute another seat. See the Local exception below.
- Check the actual model, effort, state (`ok` or `blockers`), valid result
  and true `model_ok`, `effort_ok`, `sandbox_ok` in the receipt. Record
  `ask_state_isolated: false` as compromised blinding (Claude fell back to
  an unmasked home). Never count such a result as a blinded ruling.

## Design and research

Use `--name <run>-<seat>-design`, `seats/<seat>-r0/` and `schema-r0.json`.

```json
{"type":"object","additionalProperties":false,"required":["approach","objection","cut","experiment"],"properties":{"approach":{"type":"string","minLength":1},"objection":{"type":"string","minLength":1},"cut":{"type":"string","minLength":1},"experiment":{"type":"string","minLength":1}}}
```

Give each seat a different approach or hypothesis to investigate. Ask for
its best proposal, strongest objection, simplest cut preserving capabilities
(or "none") and a discriminating experiment with a predicted outcome and
rejection criterion. For research require primary links or local citations,
dates and uncertainty in the approach. Check the sources yourself. Test the
strongest competing explanations, including credible minority proposals.

## Artifact comparison

Use `--name <run>-<seat>-compare-rN`, `seats/<seat>-compare-rN/` and
`schema-compare.json` for a pair. Use a fresh directory per pair.

```json
{"type":"object","additionalProperties":false,"required":["choice","evidence","risk"],"properties":{"choice":{"type":"string","enum":["first","second","tie","neither"]},"evidence":{"type":"string","minLength":1},"risk":{"type":"string","minLength":1}}}
```

Define observable criteria before comparing. Produce alternatives separately
using isolated worker worktrees if implementation is authorized. Include
the baseline. Randomize the first pair's order, then balance (A, B) and
(B, A) across seats, mixing families when available. Use neutral filenames
and keep each order key private. Ask which actual output wins on the assigned
criterion, what observation decides it and what risk remains. Decode choices
before synthesis. Treat position-dependent preferences as uncertain.

For visuals inspect representative sizes, motion, interaction states and
accessibility. For performance repeat the same workload with correctness
and resource limits held fixed. Integrate one winner and recheck on the
user path. With an explicit score target, score the chosen candidate in a
separate review run using [scoring](scoring.md).

## Review and targeted follow-up

Use `schema.json` for all ordinary reviews, including follow-ups.

```json
{"type":"object","additionalProperties":false,"required":["verdict","top_risk","findings"],"properties":{"verdict":{"type":"string","enum":["APPROVE","CHANGES"]},"top_risk":{"type":"string","minLength":1},"findings":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["id","status","severity","location","claim","evidence","fix"],"properties":{"id":{"type":"string","minLength":1},"status":{"type":"string","enum":["new","resolved","open"]},"severity":{"type":"string","enum":["blocker","should","nit"]},"location":{"type":"string","minLength":1},"claim":{"type":"string","minLength":1},"evidence":{"type":"string","minLength":1},"fix":{"type":"string","minLength":1}}}}}}
```

Adapt this first-pass brief. Include the verification method in `fix`.

```
Council round 1, review only. Read <seat-dir>/packet.md and diff-r1.patch.
Primary question: <specific risk>. Check the shared integration contract and
user outcome. Name the most likely failure in top_risk, or explain uncertainty.
For each finding give a distinct id, status new, exact location, concrete
failure, evidence (input, trace or observed output), minimal fix and how to
verify it. A blocker breaks the intended case or contract. A should is a real
in-scope defect plausible in normal use or within the threat model. Other
concerns are nits. State uncertainty explicitly. An empty findings list is OK.
APPROVE means no open blocker or should. Otherwise return CHANGES.
```

For a triggered follow-up keep the same review naming with N increasing.
Give a disputed claim and the counter-evidence to its original reporter.
Keep the finding format and severity definitions. Replace the assignment
with the following. Omit unused lines. Never include prior results, scores,
director labels or other reviewers' prose.

```
Council round N, review only. Test <specific repair risk or disputed claim>.
Read <seat-dir>/packet.md. Current tree <id>. Inspect <seat-dir>/delta.patch,
<latest checks and captures>. Claims to check: <stable ids and neutral claims>.
Raw counter-evidence: <file and lines, test or output in seat directory>.
Mark each listed id resolved or open with evidence. Check the delta and its
interactions for new failures. Elsewhere report only a missed blocker.
```

## Local by request

Use `--timeout 900 --wait 0`. In mixed councils a Local 75 or timeout is a
reported, excused skip without retry. With Local alone, no review means
incomplete. On code, end the brief with "Read the diff first. Open other
files only to confirm a specific suspicion. Prefer partial concrete findings
to no answer." Require the exact command and observed output for every
blocker or should on code. Unexecuted suspicions are at most nits.

Only launch a requested non-voting probe on runnable Python stdlib/scripts
or POSIX shell with all dependencies and platform support in the image.
Use `--name <run>-local-probe-rN`, the ordinary review schema and a separate
`seats/local-probe-rN/`. Ask it to run the changed code to reproduce or refute
concrete behavior. Launch alongside reviewers. Its verdict, score and
availability never count or hold up the round. Report skips and failures.

Inspect every probe command and independently rerun each repro in a fresh
sandboxed `agent-run ask --model local` with identical limits and inputs,
a separate seat directory and `--name <run>-local-probe-rN-check-K`. Ask for
the exact command, exit code and output. Never run it on the host or in a
worker. Check the rerun's **bash tool result in `events.jsonl`**. Prose or
the original run alone cannot verify it. Record `probe-verified`,
`probe-false` or `probe-unverifiable` under Local in the ledger. Adopt only
verified findings. See [trial measurements](local-seat.md).

## Yield

```
council-yield add <run> <lines> [<seat>=<alone>/<shared>/<declined> ...] [<name> ...]
```

Use insertions plus deletions from `git diff --shortstat <base> <tree>` at
round 1 (zero without a diff). Give counts once per exact seat with a verified
review, including numbered seats. Count each verified blocker or should once
per reporter, alone or shared by root cause. Count rejected or downgraded
findings as declined. Only those explicit counts append to `yield.tsv`.

Every ask attempt for the run is discovered under `AGENT_RUN_HOME` and
recorded in `<run-path>/receipts.jsonl`. Bare names still work. Omit counts
for design, comparison, probe, ruling and failed-only runs. Reconcile against
the ledger, including pre-launch exits with no receipt. Use `--dry-run` to
preview. Rerun without counts to refresh telemetry after a late probe.
The model on a failed attempt records the request and may be unverified.
Active time sums attempts, wall span runs from first start to last finish
including gaps, and queue time is recorded separately. Unknown values stay
unknown. Remove only this run's `tree-rN` exports after accounting and any
pending reads. Disk hygiene also prunes leftover `tree-r*` after three days.
