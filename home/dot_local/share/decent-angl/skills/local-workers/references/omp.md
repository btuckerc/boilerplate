# Default OMP dispatch

In default OMP use Luna (the `task` agent) for bounded implementation, research, extraction, context >128K and images. Use `nous` for small mechanical edits and supplied-log summaries with clear contracts and runnable checks. `scout` and `sonic` also run on nous. Keep the default profile's `vision` role on Luna. Server image support does not establish OMP vision-worker acceptance.

For a native OMP `nous` child, leave the task-item `tools` field unset unless naming `@tool` functions. It does not sandbox built-in file tools, and OMP may add messaging tools to a non-read-only child. Give exact paths and ask for results via `write` or `yield`. The parent inspects the artifact and runs acceptance checks the worker may not be able to run.

When blocked solely on a bounded local OMP job, use native eval `agent(brief, {agent: "nous"})` and keep the handle. Use `await h.wait({timeout: 180})`, then run the parent check through `tool.bash` in the same cell and display both results. Inspect `await h.status()` when needed and call `await h.cancel()` on timeout. The eval cell timeout pauses during agent waits and does not bound them. Keep `blocking: false` and use background `task` and `wait` when independent work or steering is useful.

OMP exposes per-task `effort` without an extra classifier call. Omit it for the default: medium, high for `sol` and `browser`, xhigh for `architect` and `auditor`. On cloud models `lo` maps to low, `med` to high and `hi` to max. Always omit it for `browser`, `architect` and `auditor` to preserve their pins. For Luna's `task` agent, use `lo` for read-only exploration, extraction and summaries, `med` for subtle logic, substantive review or after one failed check, and `hi` only for hard debugging or an explicit request. Keep local `nous` at its medium default. Recheck discovery after catalog upgrades.

At natural checkpoints, use `read proc://` for compact status, `write agent://<id>` to steer, and `write proc://<id>/kill` to cancel. Steering arrives at model or tool boundaries. Ordinary clarification and requirement steering are not repair attempts. Do not poll full transcripts or add a watchdog loop.
