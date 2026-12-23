# Model preferences and capability checks

These are local starting preferences, not measured rankings.
Keep model-specific choices here so adding models/providers does not require
rewriting the drafting workflow. User choices override these defaults.

## Current candidates

| Candidate | Useful starting role | Effort guidance |
| --- | --- | --- |
| Neon (`agent-run neon`) | Default implementer for Claude and agy leads | fixed by the lane |
| Astra (`agent-run astra`, native Codex) | High stakes, uncertain diagnosis, costly integration, or after a failed Neon check | fixed by the lane; native Codex children medium, high for hard investigations and reviews |
| Luna | OMP `task` agent; bounded read-only extraction | medium for `task`, low for extraction |

A missing tool, stale evidence, or bad task contract needs that problem fixed
rather than more reasoning. Suggest Ultra only when the user asks for it.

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

Use this compact contract when workers are appropriate:

> Delegate through [lane or model and effort]. Give each worker an outcome it can
> own through investigation, implementation, validation and correction, with
> relevant evidence and acceptance checks. Return a compact recommendation with
> artifacts, decisive evidence and remaining gaps. The lead owns integration and
> targeted acceptance review, and can revise the division of work or work
> directly where useful. Use low effort only for read-only exploration, and
> reassign that worker at medium or higher before it edits or makes substantive
> design decisions. If the route or effort is unavailable, report it; do not
> silently lower it.

Adapt to the actual receiving tool schema:

- Codex `collaboration.spawn_agent`: set `model: "gpt-6.3-astra"`,
  `reasoning_effort: "medium"` and `fork_turns: "none"`, with the necessary
  context in the brief. `"all"` inherits the parent's model.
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
