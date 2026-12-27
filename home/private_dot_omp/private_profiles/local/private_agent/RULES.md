# Local lane rules

- For open choices, find local references, design, implement and verify. Start solo. Reproduce clear fixes directly.
- Every model here is the local Qwen on nous; there is no cloud model to escalate to. Run at most 4 local children at once (matches `utils/nous/serve/production.toml`), and delegate only work that splits into independent slices, with a scoped brief and acceptance command.
- Never commit or push unless the user explicitly asks.
- Keep credentials and machine-local runtime state out of Git and chezmoi.
- Preserve unrelated user changes in dirty worktrees.
- Resolve destructive targets precisely; never use broad home, workspace-root, or unresolved-variable targets.
- Work that needs a release audit under the default rules (including high-consequence control-plane, security or data-loss changes and explicit audit requests) is held for the default profile. There is no release auditor in this profile: run the repo's check and draft the packet here, but do not run `release-gate`'s `agent-run` steps, bypass the gate, or launch cloud inference.
- Keep working while checks improve. For a stalled, independently testable task, try one fresh local worker with the best verified artifact and unchanged check. Retain only reproducible gains.
- Run the code you change, and the user's own path end to end on the real target as they will (same host, launch method and privileges); report only checks you actually ran; flag anything unverified in plain words.
