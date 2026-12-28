# OpenCode launcher

`nous-worker` runs the model nous has loaded as a subprocess, not a native Codex `spawn_agent` or OMP task child. `--model smart` or `fast` names one and may swap it in first (1-2 minutes). It can run from terminal-capable T3, Codex or OMP threads without changing their main model.

```sh
nous-worker --dir /absolute/task-directory 'Task, allowed files, constraints, expected output and acceptance checks.'
nous-worker --dir /absolute/task-directory --session SESSION_ID 'Bounded follow-up.'
```

Use `--read-only` for analysis. Prompts can come from stdin. Workers receive the task and directory, not the parent conversation. Supply any relevant input schema and project rules. Provide ordinary text or code files because file tools may truncate long JSON strings.

The launcher returns a summary, session ID and evidence directory. Full events stay on disk. Use `--format json` to print them. Defaults are `--timeout 180` and `--steps 12`. Increase them only for a justified bounded task. Provider and model pins keep auxiliary inference local. Inspect the changes and use the same parent checks and repair protocol in the local-workers skill.

The launcher holds four slots per workstation and returns 75 when full. Other clients share the endpoint. File tools run on the workstation. Workers can search and fetch public sources with `websearch` and `webfetch`. Shell commands and delegation stay disabled. OpenCode permissions are not an OS sandbox. Use a scoped directory or approved checkout with one writer. The parent handles builds.

If the launcher or host is unavailable, work directly or use the parent harness’s configured workers. Do not bootstrap a machine, switch services or interrupt inference just to delegate. For intentional backend switching or maintenance, use `platform-ops`.
