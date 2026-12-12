# Native OMP release audit

- Release `auditor` (read-only, strict verdict schema) uses `@plan:xhigh`, like
  `architect` (`plan`'s `:high` suffix beats frontmatter `thinkingLevel`). In a
  native OMP director session, run release audits through `/review` or
  `omp-audit NAME PACKET CANDIDATE`, never a plain `task` call: an ordinary
  child inherits MCP servers and the `xd://` write transport. (Claude and `agy`
  directors use `agent-run audit` via `release-gate`, not `/review` or
  `omp-audit`.) A native OMP director publishing a committed candidate uses
  `/review` or `omp-audit` with the same final commit, `Audited-Range`, outgoing
  history, checks and receipt requirements as `release-gate`'s publication path;
  the uncommitted-tree route is only for non-publication reviews. `omp-audit`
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
