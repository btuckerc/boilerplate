---
name: release-gate
description: Release audit procedure for a gated change - discovery pass, audit packet, agent-run audit, BLOCK handling and the stop rule. Use before publishing a change Tucker asked to audit, or one that handles secrets, writes, deletes or publishes user data, runs destructive host operations, or widens what an untrusted party can reach.
---

# Release gate

An audit is a gate, not a discovery tool: find defects before it. Only an
accepted PASS on the exact candidate clears the gate; any BLOCK or UNVERIFIED
holds it. The gate is required before publishing, not before committing, and
neither audits nor tests grant commit or publish authority.

## 1. Discovery (once per change)

- One council round with at least three seats on the candidate counts. Otherwise
  run three `agent-run ask --model sol --repo DIR --schema FILE` reviewers in
  parallel, DIR being a clean checkout of the exact candidate commit
  (`git worktree add --detach DIR COMMIT`), not a working tree with local edits,
  the schema from `agent-discover schema`,
  each brief being `agent-discover brief` plus the contract.
- The contract opens with one `Threat-Model:` line: who is untrusted and which
  inputs they control. Tucker, the director, and their arguments, config, paths
  and environment are trusted.
- Merge findings by root cause and set severity on the `agent-discover brief`
  scale. Fix every verified blocker and major in one batch with the smallest
  change, deleting or narrowing code before adding guards. List minors; do not
  fix them or add tests for them. Drop false positives with a reason.
- One Sol reviewer checks the repair delta with its callers and callees; fix
  what it verifies, then stop reviewing.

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
audit, reword the packet in neutral terms once; if it is refused again, hold
the change and ask Tucker. Only a Sol audit clears the gate.

## 3. After a BLOCK

- Check each finding. A finding you disprove goes into the next packet as
  evidence, not into code.
- An accepted BLOCK: repair it as in step 1 (smallest change, one delta
  review), then audit the whole new candidate.
- A second accepted BLOCK on the same change: replace the blocked mechanism
  with a smaller surface (an allowlist, a refusal, deleted code), or take that
  item out of the change and publish the rest on its own receipt.
- A third accepted BLOCK, or a finding whose remedy needs Tucker's decision or
  would drop requested scope: hold the change and ask Tucker, with the receipts.
