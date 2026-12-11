# Blinded tiebreak

Use a reproducible check to settle facts first. For a blocker or should
still disputed after one exchange of raw counter-evidence, use one fresh
cloud adjudicator outside both claimant and director families. Respect the authorized
roster and local-only restrictions. Astra is OpenAI, Neon is Google, and
Opus and Fable are Anthropic and eligible only if Tucker named them. Never
use Sol. Without an eligible independent judge, record dissent and leave
the issue open.

Create `<run-path>/tiebreak-K/`. Copy only the neutral claim, raw evidence
and both arguments into that directory, omitting identities, scores, prior
results and ledger rows. Ask for the decisive reason and any better third
option in `brief.md`. Save `<run-path>/schema-ruling.json`.

```json
{"type":"object","additionalProperties":false,"required":["ruling","reason"],"properties":{"ruling":{"type":"string","enum":["upheld","rejected"]},"reason":{"type":"string","minLength":1}}}
```

```
agent-run ask --model <eligible-model> --name <run>-tiebreak-K \
  --repo <run-path>/tree-rN --add-dir <run-path>/tiebreak-K \
  --schema <run-path>/schema-ruling.json --brief <run-path>/tiebreak-K/brief.md
```

Apply the [launch and receipt rules](procedure.md). Leave the issue open on
a failed or compromised ruling. Verify the reason yourself and record it
against the id. Repair an upheld claim. Close a rejected one with evidence
and dissent. Test any new alternative before adopting it.
