# Local seat: trial and measurements

Local (whatever nous serves through the local OMP profile) left the default
seats on 2026-12-04 after its trial: 0.1 verified unique findings per run, 44%
declined, 15 active minutes (14 scored runs, `council-yield summary`). It sits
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
