# OMP upgrade and rollback

Move both pin sites together with `omp-baseline upgrade`:

- `home/dot_config/decent-angl/omp-baseline-manifest.tsv` (`# omp-version`)
- `home/dot_config/mise/config.toml`

Authority rule for upgrades and rollbacks:

- Commit and publish authority: commit, then run `decent-angl-sync reconcile`,
  which publishes (with any required release receipt).
- Commit-only authority: commit locally, apply locally with `chezmoi apply` and
  `omp-baseline apply`, and report as local and unpublished.
- No commit authority: leave uncommitted, apply locally, and report as local and
  unpublished.

Preconditions: both pin files are Git-clean. `upgrade` edits `~/src/boilerplate`
directly (like `decent-angl-sync capture`, an exception to the worktree rule)
so it can apply pins live; other dirty work there is preserved, and `upgrade`
refuses dirty pin files. Auth, `agent.db`, `.env`, and sessions stay
machine-local.

```sh
omp-baseline check-upstream
omp-baseline upgrade --dry-run
omp-baseline upgrade            # or pass an explicit version
omp --version                   # new shells; the running session stays old
omp-baseline validate --strict  # commit gate, not a pin-install rollback
```

`upgrade` rewrites both pin sites, applies the mise file and manifest, runs
`mise install` and reshim, writes `~/.omp/agent/last-changelog-version`,
refreshes the hourly guard, and runs OMP config/discovery checks. It does not
commit, reconcile, or fail closed on an unrelated skill audit. A failed install
or `check_omp_config` restores the previous pin.

After a green pin install, review the two-file diff in `~/src/boilerplate` (and
any config changes required by the release notes), validate that canonical
checkout (`omp-baseline check-source ~/src/boilerplate` and
`omp-baseline validate --strict`), and finish the reviewed paths in
`~/src/boilerplate` under the authority rule above.
Scheduled apply defers dirty source files without stashing them. OMP and
companion mise pins install without `run_*` hooks. Other hosts converge through
their own 15-minute guard. `omp-baseline fleet` checks t14, macbook, and macmini.

To roll back a committed upgrade, revert the upgrade commit in a worktree
(moving the pins and the version-pinned `omp-agent-policy`/`omp-agent-smoke`
mirror together), preview with `chezmoi -S <worktree> diff`, and finish under
the authority rule above (land committed reverts into `~/src/boilerplate` with
`git merge --ff-only` first). Where a rollback applies locally from a worktree,
run `chezmoi -S <worktree> apply` and `omp-baseline apply`. A rollback applied
only from a worktree is temporary: the scheduled guard re-applies the canonical
checkout, so it lasts only until committed in `~/src/boilerplate` (or held
there); verify the old pin after the next guard cycle before calling it durable.

To roll back an upgrade that was never committed, inspect and reverse only the
upgrade's canonical pin and mirror edits in `~/src/boilerplate` (preserving any
unrelated dirty work), apply the restored targets locally (`chezmoi apply` and
`omp-baseline apply`, reinstalling the old pin with `mise` if needed), and
verify the old `omp --version` and `omp-baseline validate --strict` in a fresh
process. After every pin move, treat live `omp models` as authoritative and
recheck callers before changing provider compatibility.
