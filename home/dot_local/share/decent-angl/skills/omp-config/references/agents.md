# OMP models, profiles and agents

- Default OMP and `@slow` use Codex Sol high. `task` and `vision` run on Codex
  Luna medium. `commit`, `smol`, `tiny`, `scout`, `sonic` and `nous` run on
  nous Qwen. `browser` is pinned to Sol high via `@plan:high`. Use fresh
  compact briefs, not the full parent transcript or pre-solved implementations.
- Escalation uses GPT-6.1 Sol (`architect` read-only at xhigh, `sol`
  implementation at high, both from `@plan` without reserve models) and GPT-6
  Astra (the read-only `astra` agent, in `enabledModels`). The broker's mixed-plan catalog
  can return only Luna. The default profile declares the existing Sol and
  Astra IDs in `models.yml` using native Codex OAuth. Keep the local profile
  free of cloud models. Before removing those entries check a fresh catalog
  without them and verify both IDs serve requests with fallback off. Escalation
  delegates to a child without switching the parent model. See `RULES.md` for
  routing.

- Cloud inference is Codex-only; `cycleOrder` is default → task. Do not restore
  retired cloud providers or removed agents.
- Keep `task.enableEffort: true` in the default profile. Omit `effort` for the
  agent default (medium, high for `sol` and `browser`, xhigh for `architect`).
  Always omit it for `browser` and `architect` to preserve their pins. See
  `local-workers` for per-task choices.
- In the default profile, keep task defaults (`eager: default`, recursion depth
  1, 100-request soft budget, 30-minute runtime cap) and leave prewalk and
  background advisors off.
  Keep `task.structured: true` on both profiles or OMP drops `yield` and output
  schemas unless an agent opts in. Keep `task.perCallModel: off` or
  `omp-agent-policy` fails closed.
- The native `vllm` provider uses an OpenAI-compatible API. Nous serves
  `Swift-1.5-Flash-Next` or `Qwen4-35B-A3B`, one at a time; the id `nous` is
  whichever is loaded, so small roles use it and never cause a swap. Run at most 4
  local children at once, per `utils/nous/serve/production.toml`. Keep
  `retry.modelFallback: false` to prevent silent cloud fallback. Native `nous`
  and OpenCode `nous-worker` are separate bounded lanes under `local-workers`.
  Keep inference on nous or cloud, without Mac background inference or model
  downloads.
- `omp-local` (`omp --profile local`, source
  `home/private_dot_omp/private_profiles/local/`) is the zero-cloud local lane:
  all model inference runs on nous, every cloud provider is disabled, and it
  has its own `RULES.md`. Skills, extensions and themes symlink from the
  default profile, but `local-workers` does not apply to the local lane.
  Its bundled `scout` can use `ast_grep`.
  Keep its `models.yml` vLLM block in step with the default one. Cloud sessions
  do not route work to it.
- Keep local child agents background-capable for native steering (`wait`,
  `read proc://`, `write proc://<id>/kill`, `write agent://<id>`). Repair
  failed checks while each attempt makes progress; when a failure stops moving,
  cancel a stalled worker and reassess or escalate per `RULES.md`. Handle scope,
  context and budget blockers in the parent without model shopping. Ordinary
  clarification and requirement steering are not repair attempts. Avoid
  transcript polling, custom watchdogs and advisor loops. When the parent has no
  parallel work, use the finite eval wait in `local-workers`. Keep
  `blocking: false`.
- Treat `omp models` as authoritative before changing shared model IDs, and
  evaluate new models with `/skill:model-eval`. Keep cloud model IDs in
  `config.yml` roles/enabledModels; after a generation upgrade, run
  `omp-baseline validate` to check role families, effort and discovery, then
  confirm the exact `provider`/`model` in a fresh `omp -p --mode json` response.
  A Sol upgrade moves the `architect`, `sol` and `browser` contracts in
  `omp-agent-policy` together after `model-eval` admission controls pass. A Luna
  generation upgrade moves the `task` model contract in
  `home/dot_local/bin/executable_omp-agent-policy` alongside the `config.yml`
  role and `enabledModels` changes.
- Keep `private_models.yml` focused on catalog overrides plus tested custom
  providers, and retain the custom `ghostty` theme.
- User agents live in `home/private_dot_omp/private_agent/private_agents/`. Use
  `@smol` / `@task` aliases where possible, with local agents explicitly pinned
  to their discovered `vllm` model. A selector suffix outranks `thinkingLevel`,
  and bare `@default` inherits the parent's suffix, so write effort into the
  selector (`@default:medium`). Avoid unserved thinking levels that alias
  through `effortMap` (`omp-agent-policy` cannot see the alias and fails
  closed).
