---
name: post-check
description: Check short public social posts (X, Threads, Bluesky, captions, video hooks) and public website copy for AI-writing tells before Tucker publishes them. Use when drafting or reviewing such copy; not for docs, READMEs, commits, emails or chat replies.
argument-hint: "[draft text or file, plus the facts it is based on]"
---

# Post check

A deterministic gate for the tells that make a post read as machine-written,
plus an optional detector score. It checks copy; it does not set the voice.
For Tucker's voice, `/tucker-voice` stays explicit-only; when both apply,
draft with the voice reference, then run this check.

## Check a draft

1. Keep a spark: a one-line note of the facts the post is built on (numbers,
   names, links). Drafting from that note, not from a "write a viral post"
   brief, is what kept the upstream model out of growth-bro openers.
2. Run the gate, one draft per file or `---`-separated with `--split`:

   ```sh
   python3 <this-skill-directory>/scripts/post_gate.py --spark "hinge v4, 4 tries, 0.3 mm clearance" draft.txt
   ```

   `FAIL` lines name the rule (`antithesis:`, `copywriter:`, `ai_crutch:`,
   `slop:`, `invented_*`). Rewrite the sentence rather than dodging the
   pattern. With `--spark`, numbers, @handles, URLs and model names missing
   from it are flagged; add the fact to the spark if it is real, cut it if not.
   Rules are tuned for X: for TikTok or Instagram captions pass
   `--ignore slop:hashtag --ignore too_long`; check each thread post separately.
3. The gate is a floor. Also read for what regex cannot see: a line break
   after every sentence (97.7% of stock Opus drafts vs 59% of human posts
   upstream), uniform sentence lengths, forced all-lowercase, a closing
   slogan, and claims the spark does not support.

## Website copy

Run the gate per paragraph (`--split`) with
`--ignore too_short --ignore too_long --ignore wall_of_text`. Page-title and
list separators (`About — Tucker Craig`, `Name — description`) and UI labels
are typography, not prose: leave them unless Tucker asks. Check superlatives
and comparisons against what the page actually measures. Skip the detector on
page copy: on btuckerc.dev it scored UI labels as human and plain personal
sentences as AI.

## Detector score (optional)

Only when Tucker asks for a score or wants variants ranked:

```sh
uv run --script <this-skill-directory>/scripts/human_score.py --split drafts.txt
```

It runs on CPU and downloads about 2.6 GB on first use. Treat it as a weak
signal: it was trained on 619 tech/AI posts from 64 accounts, and on its own
held-out set only 65% of real human posts scored above 0.5. Use it to compare
variants of one post, never as proof of authorship, a judgment on someone
else's writing, or a target to rewrite toward.

## Limits

The rules and detector come from
[poseljacob/Inkling-2-Mini-tweet-v5](https://huggingface.co/poseljacob/Inkling-2-Mini-tweet-v5)
(MIT), pinned by revision in each script. Its writer LoRA is only served on
Tinker and is not wired in. Checking a post is not authorization to post,
schedule or publish it.
