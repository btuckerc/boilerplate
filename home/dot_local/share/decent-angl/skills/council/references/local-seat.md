# Local seat: trial and measurements

Local (whatever nous serves through the local OMP profile) sits on trial. After
five scored councils on the current local model, put its `council-yield
summary` row (verified findings it alone found, declined rate) to Tucker for
keep or drop, with the councils that skipped it and why (`agent-run list`
shows each `-local-` run's state). A new local model reruns the admission pair
and restarts the trial.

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
