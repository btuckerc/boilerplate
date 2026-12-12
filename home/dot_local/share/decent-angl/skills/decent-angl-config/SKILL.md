---
name: decent-angl-config
description: Required workflow for shared ~/src/boilerplate config changes, publication, sync and fleet drift. Excludes app repos.
---

# Decent Angl config

Published `master` is authoritative. Use `~/src/boilerplate` as the canonical
checkout. Never author or apply from exported validation snapshots.

## Change shared config

1. Start with `decent-angl-sync status` or `decent-angl-doctor --fleet`.
   `~/.local/share/chezmoi` must resolve to the checkout. For `source=split`
   run `decent-angl-sync adopt-source`, which preserves the old source.
2. Author in a worktree (`git -C ~/src/boilerplate worktree add
   ~/src/boilerplate-wt/<task>`). Keep secrets and runtime state outside Git.
   Use `machine-secrets` for credentials and `shared-skills` for skills.
3. Preview `chezmoi -S <worktree> diff`. Validate affected platforms there.
   Sync changes need `python3 utils/scripts/check_baseline.py` and sync tests,
   OMP needs `omp-baseline validate --strict` and Omarchy needs
   `omarchy-roaming-sync validate --strict`.
4. Stage only finished paths or hunks, inspect the staged diff, commit
   intentionally and land via `git merge --ff-only` in the checkout.
   Never auto-commit, auto-stash or reset local work. Resolve divergence explicitly.
5. Review all outgoing commits before `decent-angl-sync reconcile`, which
   publishes, applies and installs pins. For gated releases follow `release-gate`.
   Set `DECENT_ANGL_PUBLISH_RECEIPT` to the accepted `agent-run audit` or
   `omp-audit` result.json and `DECENT_ANGL_PUBLISH_PACKET` to its packet
   with one `Audited-Range: BASE..COMMIT`. PASS must cover that exact commit and range.
6. Verify clean `decent-angl-sync status` on nous and via `ssh mac`.
   Mini and T14 are optional. Mark offline hosts unverified.

## Sync behavior

- `publish` alone validates and pushes exported HEAD, leaving index, files and
  live state untouched. It checks OMP policy with the commit's pinned release,
  installing it in mise if necessary. Unrelated dirty work can stay.
- The 15-minute guard never publishes. It and `reconcile` fast-forward and
  apply committed state only. Dirty targets are held. Overlap with incoming
  edits or dirty shared inputs defer the entire apply. `apply=` previews scope.
  `config-pending` means held work. Investigate `config-drift` on failure.
- Full apply runs live `omp-baseline apply` once per revision. Scripts are
  excluded by default. Use `reconcile --with-scripts` only for reviewed hooks.
  Executables still deploy, so check PATH and destination.
- For `skills=invalid` check dest references and projections, run
  `decent-angl-skills sync` and revalidate.
- Only live captures and `omp-baseline upgrade` write directly to the checkout.
  Review and commit promptly. Read [maintenance](references/maintenance.md)
  before capture, guard installation or changes to runtime exclusions or publication scans.
