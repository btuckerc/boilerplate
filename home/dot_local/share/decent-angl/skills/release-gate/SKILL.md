---
name: release-gate
description: Run a release audit when Tucker asks for one, and before publishing code that handles credentials or private data, destroys or migrates data, runs destructive or privileged host commands, or widens what an untrusted party can reach.
---

# Release gate

An audit answers one question: would publishing this cause serious harm? It gets
one full round and one check of the repair, and a fresh model decides which findings
hold the release. A PASS grants no commit or publish authority.

## 1. When to audit

Audit when Tucker asks, or when the outgoing change alters code that:

- handles credentials or sends private data out
- deletes, overwrites or migrates data with no tested restore
- runs destructive or privileged host commands
- changes what an untrusted party can reach
- deploys something one revert cannot undo

Do not audit docs, prompts, skills, tests or comments; code where one revert
fully recovers; tools that only touch regenerable local state; or a risk a
deterministic check already covers. Run the repo's checks and publish.

## 2. Packet and audit

The candidate is the final commit. An auditor sees only the packet and the
candidate's files, and every outgoing commit is published, so `packet.md` holds:

- one `Threat-Model:` line naming who is untrusted and which inputs they
  control (Tucker, the director and their arguments, config, paths,
  environment and local state are trusted)
- one `Audited-Range: BASE..COMMIT` line of full ids, BASE at or before the
  published remote head, and the output of `git log -p --cc BASE..COMMIT`
- contract items stated as outcomes, not mechanisms
- `mise run check` with raw output from the exact candidate, and any known minors

```
agent-run audit --repo REPO --packet packet.md --candidate COMMIT
```

Publish with the run id of the PASS. For boilerplate, `decent-angl-sync
reconcile --audit RUN` refuses unless RUN covers every outgoing commit; without
`--audit` nothing is checked. If a provider's filter refuses the audit, reword
the packet in neutral terms once. Only an Astra audit clears the gate; if Astra
refuses again, decide as in section 3 with the packet as evidence. Keep
reassurance out of the packet: "this is safe" makes auditors miss defects.

## 3. After a BLOCK

An audit lists far more than a release needs fixed. Decide first, then repair:

1. Drop findings you can disprove. Send the rest, word for word, to
   `agent-run ask --model astra` with the rule below. It returns hold or ship per
   finding. (On 26 past audits it held every serious one and half of all findings;
   Opus let 5 of 16 serious audits through.)
2. Fix only what holds: take the item out, delete code, narrow the input or fix the
   line, in that order. List the rest in the report for later.
3. Re-audit the repair once, with a fresh section 2 packet and the `Prior-Audit:`
   line the BLOCK printed (after an amend or rebase, the prior findings and their
   repairs instead). Decide its findings the same way.
4. Then finish. With nothing held, publish without `--audit` and report the run ids.
   Take anything still held out of every outgoing commit, publish the rest and
   redesign that item smaller as its own later change. There is no third round.

An UNVERIFIED allows one resubmission with the evidence it names. Tucker is needed
only when the item taken out is the thing he asked for and no smaller design works.

> A finding holds the release only when all three are true:
> 1. Harm: a credential or private data reaches someone it should not; user data is
>    lost, corrupted or silently not saved; money or live output is wrong; something
>    outside the intended target is deleted, closed or overwritten; a host or live
>    service goes down; an untrusted party gains access, control or code execution; or
>    the documented install, deploy, rollback or main use fails for a typical user.
> 2. Path: ordinary use gets there. That includes any documented setup, real users'
>    data, untrusted input and one accident, such as an unset value, a rerun or a step
>    killed halfway. It excludes paths that need two accidents together, trusted people
>    or local files acting hostile, or odd leftover state.
> 3. Cause: this change introduces it, and reverting the change would not undo the harm
>    already done or the harm hits before anyone would notice.
> Every other finding ships and goes on the list for later, even when it breaks a
> contract item.
