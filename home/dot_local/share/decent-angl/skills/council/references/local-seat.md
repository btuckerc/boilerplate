# Local seat: trial and measurements

Local (whatever nous serves through the local OMP profile) left the default
seats on 2026-12-04 after its trial with DaisyRose-27B: 13 councils, 1 verified
finding alone, 17 shared, 45% declined, about 15 active minutes each. As a
voting seat it sits only when named or under `AGENT_LOCAL_ONLY`. The historical
probe trial below now requires Tucker to request a Local probe explicitly.
A new local model reruns the admission pair and may be proposed for
re-admission through `model-eval`.

Measured 2026-11-30 (`~/.local/state/council/measure-2026-11-30/numbers.md`):

- With a former 12-tool-call prompt budget (removed 2026-12-09) it finished 4 of 6 inputs of 1,300-2,500
  lines in 6-10 minutes. Failures: the 16,384-token output cap on a 2,531-line
  review and the 900 s timeout on a whole-file 2,451-line design read.
- Precise, lower recall: seeded defect found 2/2 with zero false positives; on
  a real council diff it found 2 of about 18 verified findings.
- Its receipt evidence (session changes plus runner-attested bwrap) is
  worker-writable, not independent attestation.
- Cost of admitting it: about 16 h and 42 release audits (2026-11-30), mostly
  hardening its sandbox against director-supplied paths.

Readmission rerun with Qwen4-35B-A3B, 2026-12-05 (same packets plus two
director-built controls; `~/.local/state/council/2026-12-05-local-seat-readmission/`):
seeded defect 2/2 with file:line; 0 of 5 verified defects on pk-5e1 (twice);
approved a control with a real blocker; 2 false shoulds in 8 usable runs
(stdlib behaviour guessed without execution); one run hit the 16,384-token
output cap twice and answered with a blank placeholder, which the round
schemas now reject (non-empty `top_risk`, round-0 fields). Council (Astra,
Sol, Neon, Opus) unanimous: keep opt-in. Reconsider on real opt-in councils
with repeated verified findings the default seats missed, at most about 10%
false blockers or shoulds, and a 1,000+ line packet completed.

Light rerun at a 65,536-token cap with the server thinking budget (2026-12-05, one run
each): pk-c0a now returns a full review (the 16K run was blank) but misses the
symlink-hop blocker and repeats a false should (claims `send_error` writes a body on
HEAD; CPython guards it); pk-5e1 still 0/5 at should level (one root cause flagged as a
nit). The cap removed the blank answers; recall and execution-free stdlib guesses remain.

Execution in the consult (2026-12-05): `agent-run ask --model local` now offers
`bash` inside its bwrap sandbox (the host's system directories read-only since
2026-12-23, a built rootfs before that; no network but the model relay, private
writable copies of the inputs whose changes are discarded and never touch the
host, cleared environment, a systemd user scope of 8 GiB/no swap/512 tasks, files
capped at 256 MiB). Its transcript, and so its model/effort attestation, is command-writable: treat the receipt as the
model's own record, not independent evidence.

Rootfs reruns (2026-12-05): pk-7f3 seeded blocker found and verified live, 23 bash calls, no false findings; pk-5e1 0/5 known defects, one should (EACCES on an in-root file reported as 404; plausible, the packet contract is silent on unreadable files) and nits, 48 bash calls.

## Probe seat (2026-12-05)

Decision (promotion council `2026-12-05-local-seat-promotion`, round 0: Astra,
Opus and Neon for a default non-voting seat, Sol for an opt-in trial): Local
originally sat by default in `council` and `full council` as a non-voting probe only when
the change is code the probe image can run (Python stdlib/scripts or POSIX
shell), with the probe emphasis and rules in SKILL.md and the procedure
(`--timeout 900`, `--wait 0`, diff-first triage and sandboxed reproduction,
with no tool-call cap in the prompt). Evidence: with execution, 0 false blockers or shoulds in 9 admission
runs (before: 2 in 8), one new verified should (`GET http://[::1` crashes the
pk-5e1 server), the 2,531-line reaper diff completed; recall on subtle
path-semantics blockers is still low (pk-c0a blocker missed twice), so its
APPROVE carries no signal.

Graduation to a voting seat: on a predeclared sample of the next 10 probe
councils, at least 2 distinct councils with a verified blocker or should the
cloud seats missed, and at most about 10% of its reported blockers and shoulds
false (counted per finding, from the ledgers' `probe-*` rows). Back to opt-in if
those 10 councils yield nothing unique or its findings cost more director time
than they return.

Dissent (Sol): keep Local opt-in and trial it only on councils that opt in, so a
default seat cannot add latency or noise before real-council evidence exists.
