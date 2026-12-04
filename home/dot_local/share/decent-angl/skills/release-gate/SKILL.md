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

- The repo's `mise run check` passes on the exact candidate.
- One focused review of the concrete risk: a council round if Tucker asked for
  one, otherwise one `agent-run ask --model sol --repo DIR --schema FILE` on a
  clean checkout of the candidate (`git worktree add --detach DIR COMMIT`), the
  schema from `agent-discover schema`, briefed with `agent-discover brief` and a
  contract opening with one `Threat-Model:` line
  (who is untrusted and which inputs they control; Tucker, the director and
  their arguments, config, paths and environment are trusted).
- Fix every verified blocker and major in one batch with the smallest change,
  deleting or narrowing code before adding guards. List minors; do not fix them
  or add tests for them.

## 2. Packet and audit

`packet.md` holds one `Audited-Range: BASE..COMMIT` line, where BASE is at or
before the published remote head so the range covers every outgoing commit;
the contract's `Threat-Model:` line unchanged; contract items stated as
outcomes (not mechanisms); the checks with raw output; and the known minors.
Paste `git log -p --cc BASE..COMMIT` (merge resolutions included) into the
packet: an auditor sees only the
packet and the candidate's files, not its history, and every outgoing commit
is published, not just the final tree. Then:

```
agent-run audit --repo REPO --packet packet.md --candidate COMMIT
```

Its `result.json` is the publish receipt. Publish with it enforced: for
boilerplate, `DECENT_ANGL_PUBLISH_RECEIPT=<run>/result.json
DECENT_ANGL_PUBLISH_PACKET=packet.md decent-angl-sync reconcile` (without the
variables the receipt is not checked). If a provider's filter refuses the
audit, reword the packet in neutral terms once; if Sol refuses again, run the
same packet with `--model astra`. Only a Sol or Astra audit clears the gate; if
both refuse, hold the change and ask Tucker.

## 3. After a BLOCK

- Check each finding. A finding you disprove goes into the next packet as
  evidence, not into code.
- Repair an accepted BLOCK with the smallest change, preferring a smaller
  surface (an allowlist, a refusal, deleted code, or taking the item out of the
  change).
- Re-audit with a fresh section 2 packet (same Audited-Range base, the new
  COMMIT, fresh checks and `git log -p`) plus a
  `Prior-Audit: <run id of the BLOCK>` line and each prior blocker or major's
  repair or disproof. Repair with new commits on top; when only the
  evidence changed, re-audit the same COMMIT. agent-run computes the repair
  diff from the prior candidate. When the blocked commit is no longer in the
  candidate's history (an amend or rebase of it), audit without
  `Prior-Audit:` and put the prior findings and their dispositions in the
  packet. A re-auditor blocks on any blocker, and on a major only when it is a
  prior one that still reproduces or the repair introduced it; it reports
  other majors as minors prefixed `Non-blocking major:`. Fix a verified one
  and re-audit, naming the last BLOCK in `Prior-Audit:` even after a PASS; a
  disproved one needs nothing more on a PASS and otherwise goes into the next
  packet as evidence. A contract item you narrow is a scope change, not
  evidence: name it to Tucker when you report the release.
- Repair and re-audit after every BLOCK. When a prior counterexample survives
  a second repair, stop and ask Tucker with the receipts.
