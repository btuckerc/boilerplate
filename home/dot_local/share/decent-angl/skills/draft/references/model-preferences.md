# Model preferences and capability checks

These are local starting preferences, not measured rankings.
Keep model-specific choices here so adding models/providers does not require
rewriting the drafting workflow. User choices override these defaults.

## Current candidates

| Candidate | Useful starting role | Effort guidance |
| --- | --- | --- |
| Luna | Interactive drafting; bounded work with clear verification | medium for implementation (the OMP agent default); high for subtle logic, substantive review or after one failed check; max for hard debugging or on user request; low only for read-only exploration |
| Terra | Everyday coding with manageable ambiguity | medium initially; increase when the reasoning burden warrants it |
| Sol | Cross-cutting professional work and synthesis | medium initially; choose greater effort for interdependent reasoning |
| Astra | Difficult architecture, uncertain diagnosis, or integration with costly errors | medium or high based on uncertainty; xhigh/max when justified by depth or observed failures |

There is no requirement to fail on medium before choosing high, or to escalate
through every model. A missing tool, stale evidence, or bad task contract needs
that problem fixed rather than more reasoning alone. Ultra is not a routine
recommendation: use only when explicitly requested and supported, after checking
its harness-specific behavior.

Official [model descriptions](https://developers.openai.com/api/docs/models)
describe Luna as cost-sensitive, Terra as balanced, and Astra as suited to complex
work; Luna supports max reasoning. These API facts do not establish subscription
usage, GUI availability, or performance on this user's tasks. Keep medium as the
default (`local-workers`, OMP's `task` agent definition) and reserve max for hard
debugging or an explicit request.

## Resolve capabilities, then map the role

Use the current harness's exposed model/effort list before recommending an exact
setting. Consult a local model inventory if exposed; check official provider
documentation for unfamiliar or changed capabilities. Do not inspect auth files.
If no inventory is available, identify the recommendation as conditional on the
receiving UI supporting it. Do not query every provider for each draft.

For a new candidate, record its exact provider/model ID, supported efforts, tools
and modalities, availability evidence/date, promising roles, limitations, and
local outcome evidence. Unknown performance remains unknown. A trial on a bounded,
verifiable task can establish suitability before assigning it critical work.
Model availability and observed quality are separate facts. If effort names
differ between providers, use their real controls; do not translate max blindly.

## Worker handoff

Use this compact contract when Luna implementation workers are appropriate:

> Use Luna subagents at reasoning effort `medium` for
> implementation, `high` for subtle logic, substantive review or after one
> failed check, and `max` only for hard debugging [or: the user's requested
> effort, verbatim]. Use `low` only for explicitly read-only exploration. Set
> both model and effort on each spawn; an exploration worker must be reassigned
> at medium or higher before editing or making substantive design decisions.
> Give each worker an outcome it can own through investigation,
> implementation, validation and correction, with relevant evidence and acceptance
> checks. Return a compact recommendation with artifacts, decisive evidence and
> remaining gaps. The lead owns integration and targeted acceptance review,
> and can revise the division of work or work directly where useful. If the
> chosen effort cannot be selected, report the limitation and use a supported
> capable fallback or let the lead do that work; do not silently lower it.

Adapt to the actual receiving tool schema:

- Codex `collaboration.spawn_agent`: set `model: "gpt-6-luna"` and
  `reasoning_effort` to the chosen effort (`"medium"` by default, `"max"` only
  as above). Set `fork_turns: "none"` and supply the necessary context in the
  brief. `"all"` inherits the parent's model. A task name such as `visual_review`
  is a label, not the model selector.
- Default OMP profile: `task.perCallModel` is off. The agent definition selects
  the model. Use the task `effort` field (`lo`/`med`/`hi`) when available.
  Omit it for Luna's medium default. On cloud models `med` gives high and
  `hi` gives max. Agent role IDs such as `task`,
  `scout`, and `reviewer` are not model IDs. Do not invent `agent: luna`, assume
  prose selects an effort, or retain an OMP-only role restriction in a Codex handoff.
  Pick an agent whose definition resolves to the wanted model or use the
  fallback above; do not mutate global agent defaults just to draft a prompt.

The receiving agent can revise decomposition and supported routes as evidence
changes, within explicit user constraints. Recommendations do not automatically
change the running lead's model or create a new GUI thread.
