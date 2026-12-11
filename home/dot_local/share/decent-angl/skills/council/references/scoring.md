# Explicit score targets

Only Tucker's explicit target activates scored review. "To N" or "push a 9.5"
requires every non-excused review seat to reach that absolute score. "+D"
requires each to reach its own round-1 score plus D, capped at 10. Track seats
separately, including numbered seats. Only a reported mixed Local skip is
excused. Probes, proposals, comparisons and rulings never score.

Use `schema-scored.json` instead of `schema.json` from round 1. Append this
to every [review brief](procedure.md). Never reveal a target exists, prior
scores, prior results or director verdicts.

```
Score with one decimal. The integer sets the band. Use 10 for nothing to
fix or cut, 9 for shippable with nits only, 7–8 for open shoulds, 5–6 for
a blocker and below 5 for a wrong approach. The tenth ranks within the band.
In raise name the most valuable improvement, or "none".
```

```json
{"type":"object","additionalProperties":false,"required":["score","verdict","top_risk","findings","raise"],"properties":{"score":{"type":"number","minimum":0,"maximum":10},"verdict":{"type":"string","enum":["APPROVE","CHANGES"]},"top_risk":{"type":"string","minLength":1},"findings":{"type":"array","items":{"type":"object","additionalProperties":false,"required":["id","status","severity","location","claim","evidence","fix"],"properties":{"id":{"type":"string","minLength":1},"status":{"type":"string","enum":["new","resolved","open"]},"severity":{"type":"string","enum":["blocker","should","nit"]},"location":{"type":"string","minLength":1},"claim":{"type":"string","minLength":1},"evidence":{"type":"string","minLength":1},"fix":{"type":"string","minLength":1}}}},"raise":{"type":"string","minLength":1}}}
```

Check against the seat's own open findings before director dispositions.
A contradictory band or APPROVE with an open blocker or should makes the
score unusable. Record the target as unmet and **do not rerun that seat**.

Verify proposed improvements, give accepted ones ledger ids and batch them.
A decimal alone never justifies a change. Compute movement from receipts.
After a change re-seat every eligible reviewer missing a usable score on
the final tree, including every below-target seat and previously passing
seats on older trees. Include full current evidence for rescoring alongside
the delta. Selective follow-up cannot waive the target. Seek a new judgment
only on changed work or material new evidence. Never reroll for a higher
number. If any required score is unavailable, unusable, stale or below
target when evidence runs out, report the per-seat gaps and incomplete.
