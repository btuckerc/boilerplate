---
name: release-gate
description: Run a release audit whenever Tucker asks for one, and before publishing a change that handles secrets, writes, deletes or publishes user data, or runs destructive host operations.
---

# Release gate

An audit is a gate, not a discovery tool: find defects before it. Only an
accepted PASS on the exact candidate clears the gate; any BLOCK or UNVERIFIED
holds it. The gate is required before publishing, not before committing, and
neither audits nor tests grant commit or publish authority.

## 1. Before the audit

- Optional pre-audit discovery: run only when a specific unresolved risk is
  named (for example, a new data lifecycle, concurrent writers, a changed trust
  boundary, or a migration without a rollback test), not by diff size. An
  already-requested council round can stand in. Otherwise skip straight to the
  packet and audit.
- When running discovery, run one
  `agent-run ask --model MODEL --repo DIR --brief BRIEF --schema FILE` on a clean
  checkout of the candidate (`git worktree add --detach DIR COMMIT`) with
  `--model neon`, outside the auditor's family (Astra). `FILE` holds the output of
  `agent-discover schema`, and `BRIEF` holds the `agent-discover brief` preamble
  followed by the contract with its `Threat-Model:` line. Fix every verified
  blocker and major in one batch with the smallest change, deleting or narrowing
  code before adding guards. List minors; do not fix them or add tests for them.
- Run the repo's `mise run check` on the exact candidate commit. Rerun checks
  after any discovery repair; never reuse green output from an earlier
  candidate.

## 2. Packet and audit

The candidate is the final commit. An auditor sees only the packet and the
candidate's files, and every outgoing commit is published, so `packet.md` holds:

- one `Threat-Model:` line naming who is untrusted and which inputs they
  control (Tucker, the director and their arguments, config, paths,
  environment and local `agent-run` state are trusted; carry a discovery `Threat-Model:` line unchanged)
- one `Audited-Range: BASE..COMMIT` line of full ids, BASE at or before the
  published remote head, and the output of `git log -p --cc BASE..COMMIT`
- contract items stated as outcomes, not mechanisms
- the checks with raw output from the exact candidate, and any known minors

```
agent-run audit --repo REPO --packet packet.md --candidate COMMIT
```

Publish with the run id of the PASS. For boilerplate, `decent-angl-sync
reconcile --audit RUN` refuses unless RUN covers every outgoing commit; without
`--audit` nothing is checked. If a provider's filter refuses the audit, reword
the packet in neutral terms once. Only an Astra audit clears the gate; if Astra
refuses again, hold the change and ask Tucker.

## 3. After a BLOCK

- Check each finding. A finding you disprove goes into the next packet as
  evidence, not into code.
- Repair with the smallest new commit on top, preferring a smaller surface (an
  allowlist, a refusal, deleted code, or taking the item out of the change).
- Re-audit with a fresh section 2 packet (same BASE), the `Prior-Audit:` line
  the BLOCK printed, and each prior blocker or major's repair or disproof. When
  only the evidence changed, re-audit the same COMMIT. After an amend or rebase
  of the blocked commit, leave out `Prior-Audit:` and put the prior findings
  and their dispositions in the packet.
- A PASS ends the audit. Fix a verified `Non-blocking major:` in a later change.
- When a second audit blocks on the same code, whether or not the finding is
  new, stop patching it: redesign it smaller, remove it or take it out of the
  change. If the redesign also blocks, stop and ask Tucker with the run ids.
- A contract item you narrow is a scope change, not evidence: name it to Tucker
  when you report the release.

## Native OMP /review of an uncommitted tree

Only when Tucker explicitly requests it; it never clears a publication gate.
Follow the `/review` prompt instead of sections 1-3, with these additions: export
the exact files into a frozen snapshot directory, run the repo's checks there,
and put its absolute path and digest in the packet. After a BLOCK, repeat with a
fresh snapshot and the prior findings and their dispositions; the stop rule
above applies.
