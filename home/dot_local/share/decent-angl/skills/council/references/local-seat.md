# Local seat: trial and measurements

Local (whatever nous serves through the local OMP profile) left the default
seats on 2026-12-04 after its trial with DaisyRose-27B: 13 councils, 1 verified
finding alone, 17 shared, 45% declined, about 15 active minutes each. It sits
only when named or under `AGENT_LOCAL_ONLY`. A new local model reruns the
admission pair and may be proposed for re-admission through `model-eval`.

Measured 2026-11-30 (`~/.local/state/council/measure-2026-11-30/numbers.md`):

- With the brief's 12-tool-call budget it finished 4 of 6 inputs of 1,300-2,500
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
`bash` inside its bwrap sandbox (no network but the model relay, read-only inputs,
cleared environment, a systemd user scope of 8 GiB/no swap/512 tasks, 128 MiB of
output). Its transcript, and so its model/effort attestation, is writable by those
commands: treat the receipt as the model's own record, not independent evidence.
