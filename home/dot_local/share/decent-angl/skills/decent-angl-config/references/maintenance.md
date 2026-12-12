# Capturing live files and maintaining publication checks

Capture only an intentional live-file change.

```sh
decent-angl-sync capture ~/.config/example/file
```

Like `omp-baseline upgrade`, `capture` writes into `~/src/boilerplate` itself,
so review, validate and commit its result there promptly, then run
`decent-angl-sync reconcile`. Never capture secrets or runtime state.

Publishing scans outgoing history for credential paths (raw names, any encoding) and signatures, refuses
if a scan errors or ripgrep does not work, and checks the committed source
skills. Runtime paths are whatever `private_agent/.chezmoiignore`,
`private_dot_codex/.chezmoiignore` and `private_dot_claude/.chezmoiignore`
declare (union with the published base, by chezmoi target name), plus
`GLOBAL_DENY` (which also covers Antigravity auth/DB/history/conversation
files; `private_dot_gemini/.chezmoiignore` excludes the rest of `~/.gemini/`
runtime state from chezmoi); keep new runtime files listed there.

Install the scheduled guard with `decent-angl-sync install-guard`. A
`~/.local/state/decent-angl/config-drift` marker requires review.

Mutating sync commands share a kernel lock. Nous publishes through a
repo-scoped deploy key and the Mac through its own SSH key.
