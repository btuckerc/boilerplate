# Native OMP release audit

- These routes review uncommitted trees. Publishing needs `agent-run audit`
  (`release-gate`), whichever harness directs.
- `auditor` (read-only, strict verdict schema) uses `@plan:xhigh`, like
  `architect` (`plan`'s `:high` suffix beats frontmatter `thinkingLevel`). In a
  native OMP director session, run these reviews through `/review` or
  `omp-audit NAME PACKET CANDIDATE`, never a plain `task` call: an ordinary
  child inherits MCP servers and the `xd://` write transport. `omp-audit`
  dispatches from a hardened project (no MCP, no
  device write, structured results) with a single read-only project agent
  copied from `~/.omp/agent/agents/AGENT.md`, which takes precedence over other
  definitions of that name. It validates the strict verdict schema, the child
  model (`openai-codex/gpt-6.1-sol` at xhigh), the five read-only tools, the
  hashed definition body in the prompt, the candidate ID and both unchanged
  read-only copies. A `PASS` cannot list a blocker, major or missing evidence.
  Check the serving model even without a reserve, since auth fallback can
  still substitute one. `omp-audit` refuses to run with `PI_CODING_AGENT_DIR`,
  `OMP_PROFILE`, `PI_PROFILE` or `PI_CONFIG_DIR` set. `--agent-file`/`--model`
  runs are admission controls (`release: false`; see `model-eval`), never
  release verdicts. Results live under `~/.local/state/omp-audit/runs/`.
