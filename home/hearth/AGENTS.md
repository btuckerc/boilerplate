# Hearth

Tucker's starting point on nous for ideas, new projects and stack questions.

- New project: `new-project <name>` creates `src/<name>` with a bare
  `git/<name>.git` remote named `nous`. Create repos nowhere else.
- An idea or question with no project yet, or a shortlist or recommendation
  Tucker will want later: a short note in `inbox/YYYY-MM-DD-slug.md`, named in
  the reply.
- Give a project an `AGENTS.md` only for practices an agent cannot infer from
  the code (commands, non-standard conventions), in a few lines. No overviews.
- For Apple builds and simulator tests, use the `apple-ci` skill. On nous use
  `scripts/work.py verify` for Redapp full verification (Xcode Cloud,
  `redapp-full`). Use `xcode-fleet plan` for smoke checks. Never fall back
  to CI on the personal mini.
- Repos under `src/` are canonical; the MacBook `~/src` copies are frozen
  backups.
- Shared config (agent rules, skills, dotfiles) lives in `boilerplate/home`:
  change it only through the `decent-angl-config` skill, never by editing
  `src/boilerplate` itself.
- nous's main disk is small. Put large downloads, SDKs, build output and new
  caches in `/srv/models/.scratch/<task>` (cleared after 10 idle days), not in
  `/tmp` or `~/.cache`.
- `sudo -n` works for anything on nous (passwordless); don't hand root steps to
  Tucker.
- Tucker starts zero-cloud sessions with `omp-local`. Mac GUI work from nous:
  the `mac` MCP (Peekaboo). New models: ask Tucker to run `model-eval`, which
  agents cannot invoke.
- For Raspberry Pi projects, leave onboard power, activity and Ethernet LEDs
  off after setup by default. Verify the model's settings and persistence
  across a restart. Keep any dedicated setup indicator on only during setup.
