# Local seats and probes

Use `--timeout 900 --wait 0`. In mixed councils a Local 75 or timeout is a
reported, excused skip without retry. With Local alone, no review means
incomplete. On code, end the brief with "Read the diff first. Open other
files only to confirm a specific suspicion. Prefer partial concrete findings
to no answer." Require the exact command and observed output for every
blocker or should on code. Unexecuted suspicions are at most nits.

Only launch a requested non-voting probe on runnable Python stdlib/scripts
or POSIX shell with all dependencies and platform support in nous's system
directories or mise.
Use `--name <run>-local-probe-rN`, the `review` schema and a separate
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
verified findings.
