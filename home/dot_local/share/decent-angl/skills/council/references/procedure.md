# Council procedure

## Freeze the decision

Use absolute paths. Create `<run-path>` = `~/.local/state/council/<run>` with
`mkdir` without `-p`. Start the slug in `<YYYY-MM-DD>-<slug>` with the
project name. Pick another slug on collision.

- Freeze `packet.md` with the ask, criteria, constraints, exclusions, baseline,
  tree id, raw checks and untested paths. Strip secrets, opinions, authorship,
  reviewer identities, scores and targets. For optional round-1 pre-audit
  discovery include the contract and exact `Threat-Model:` line from the
  release procedure. Carry it unchanged into the separate audit packet.
- In private `ledger.md` record initial choice, questions, seats, tree per
  round, receipt ids and exits (even refusals without receipts). For each
  root cause track changes, checks, independent confirmation if any,
  objections and what changed the decision.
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

Copy the phase schema once per run, outside seat directories. Use `review`
for ordinary reviews and follow-ups, `scored` only for an explicit target,
or `design`, `compare` or `ruling`. Reuse that copy for every seat in the phase.

```sh
cp "$HOME/.local/share/decent-angl/skills/council/assets/<phase>.json" <run-path>/schema-<phase>.json
```

Launch together, one unpiped background call each (Claude Code Bash with
`run_in_background` and `timeout` 7200000). Keep seat ids stable and use
the base model key, e.g. `--model neon` for `neon2`.

```
agent-run ask --model <model> --name <run>-<seat>-rN --repo <run-path>/tree-rN \
  --add-dir <seat-dir> --schema <run-path>/schema-<phase>.json --brief <seat-dir>/brief.md
```

Without a tree, use an empty `tree-rN` as `--repo`. Omitting `--repo`
grants the current directory.
Tell Neon to write scratch files only in `$TMPDIR`, never `/tmp`.
Read results on completion. Leave launcher limits in place (3 Codex, 10 agy,
2 Claude, 4 Local). Leave space for workers and audits. Before optional
expansion check `agent-quota --json`. Avoid more than two seats on a pool above
75% usage or with stale or unknown quota. Preserve explicitly requested counts.

- On exit 75 retry once with the same name. A second 75, timeout, failed or
  unverified receipt makes the required seat unavailable. On 77 report quota
  refusal and reset time. Never automatically pass `--ignore-quota` or silently
  substitute another seat. See [Local exceptions](local.md).
- Check the actual model, effort, state (`ok` or `blockers`), valid result
  and true `model_ok`, `effort_ok`, `sandbox_ok` in the receipt. Record
  `ask_state_isolated: false` as compromised blinding (Claude fell back to
  an unmasked home). Never count such a result as a blinded ruling.

## Design and research

Use `--name <run>-<seat>-design`, `seats/<seat>-r0/` and the `design` schema.

Ask for a proposal, strongest objection, simplest cut preserving capabilities
(or "none") and an experiment with prediction and rejection criterion. For
research require primary links or local citations, dates and uncertainty.
Test credible minority proposals too.

## Review and targeted follow-up

Adapt this first-pass brief. Include the verification method in `fix`.

```
Council round 1, review only. Read <seat-dir>/packet.md and diff-r1.patch.
Investigate <distinct neutral scenario>. Check the shared contract and user
outcome. In top_risk cite an observed result or file:line trace for that
scenario and the remaining risk, or explain what prevented checking it.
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

## Yield

```
council-yield add <run> <lines> [<seat>=<alone>/<shared>/<declined> ...] [<name> ...]
```

Use round-1 insertions plus deletions (`git diff --shortstat <base> <tree>`)
or zero without a diff. Give counts once per verified review seat, including
numbered seats. Count each verified blocker or should once per reporter,
alone or shared by root cause. Count rejections and downgrades as declined.
Only explicit counts append to `yield.tsv`.

All run attempts in `AGENT_RUN_HOME` go to `<run-path>/receipts.jsonl`.
Bare names still work. Omit counts for design, comparison, probe, ruling
and failed-only runs. Check `--dry-run` against the ledger including exits
without receipts. Refresh after late probes by rerunning without counts.
The model on a failed attempt records the request and may be unverified.
Active and queued times sum across attempts. Wall span covers first start
to last finish, including gaps. Known spend includes retries. Unpriced
attempts stay unknown. Remove only this run's `tree-rN` exports after
accounting and pending reads. Disk hygiene also prunes leftover `tree-r*`
after three days.
