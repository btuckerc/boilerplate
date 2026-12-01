#!/usr/bin/env python3
"""Deterministic AI-tell gate for short social posts.

Rules are copied unchanged from voice_gate_v3/v4/v5 in
https://huggingface.co/poseljacob/Inkling-2-Mini-tweet-v5 (revision
78606e00a439956d47d68b356dc48cc2f5f215b0, MIT license, (c) Jacob Posel),
merged into one file. Only the CLI below is new.

Usage:
  post_gate.py [--spark TEXT] [--ignore PREFIX ...] [--split] [FILE ...]
  post_gate.py --self-test

Each FILE (or stdin) is one draft; --split treats lines of '---' as draft
separators. --spark is the source note the draft was written from: when it is
given, numbers, @handles, URLs and model names that are not in it are flagged
as invented. Exit status 1 when any draft gets a hard FAIL.
"""
from __future__ import annotations

import argparse
import re
import sys

# ---- voice_gate_v3 ----
ANTITHESIS_PATTERNS: list[tuple[str, str]] = [
    ("not_x_its_y", r"\b(?:it(?:'s|’s| is)|that(?:'s|’s| is)|this is|they(?:'re|’re| are))\s+not\s+[^.!?\n]{2,65}[.,;:\n]+\s*(?:it(?:'s|’s| is)|that(?:'s|’s| is)|this is|they(?:'re|’re| are))\b"),
    ("is_not_x_it_is_y", r"\b(?:is|are|was|were)\s+not\s+[^.!?\n]{2,60}[.,;:\n]+\s*(?:it|they|this|that)(?:\s+(?:is|are|was|were)|(?:'s|’s|'re|’re))\b"),
    ("isnt_x_its_y", r"\b(?:isn't|isn’t|aren't|aren’t|wasn't|wasn’t|weren't|weren’t)\s+[^.!?\n]{2,65}[.,;:\n]+\s*(?:it(?:'s|’s| is| was)|they(?:'re|’re| are| were)|that(?:'s|’s| is| was))\b"),
    ("never_x_it_was_y", r"\b(?:was|were|is|are)\s+never\s+[^.!?\n]{2,55}[.,;:\n]+\s*(?:it(?:'s|’s| is| was)|they(?:'re|’re| are| were)|that(?:'s|’s| is| was))\b"),
    ("not_about_x_about_y", r"\bnot\s+(?:just\s+)?about\s+[^.!?\n]{2,55}[.,;:\n]+\s*(?:it(?:'s|’s| is)\s+)?about\b"),
    ("not_x_comma_its_y", r"\bnot\s+(?:a\s+|an\s+|the\s+)?[A-Za-z0-9\s-]{2,40},\s*(?:it(?:'s|’s| is)|but\s+(?:a|an|the|it))\b"),
    ("double_not_fragments", r"\bnot\s+[A-Za-z0-9\s-]{2,22}\.\s*not\s+[A-Za-z0-9\s-]{2,22}\."),
    ("not_because_because", r"\bnot\s+because\s+[^.!?\n]{3,55}[.,;\n]+\s*(?:it(?:'s|’s| is)\s+)?because\b"),
    ("less_x_more_y", r"\bless\s+(?:about\s+)?[A-Za-z0-9\s-]{2,30},\s*more\s+(?:about\s+)?[A-Za-z0-9\s-]{2,30}"),
    ("stop_x_start_y", r"\bstop\s+[^.!?\n]{3,45}[.,;\n]+\s*start\s+"),
    ("x_not_y_closer", r"(?:^|\n)[A-Z][^.!\n]{2,28}\.\s+Not\s+[^.!\n]{2,28}\.(?:\s*$|\n)"),
]

BANNED_SLOP_PATTERNS: list[tuple[str, str]] = [
    ("em_dash", r"—"),
    # Fixed: hashtag MUST start with a letter so '#1' / '#2' never false-positives!
    ("hashtag", r"(?:^|\s)#[A-Za-z][A-Za-z0-9_]*"),
    ("ai_buzzword", r"\b(?:revolutionize|game[- ]changer|tapestry|delve|seamlessly|unlock the power|supercharge|elevate your|in today's fast[- ]paced|paradigm shift|synergy)\b"),
    ("meta_preamble", r"^(?:here(?:'s| is) (?:a |the )?(?:draft|tweet|post)|sure[,!:]|certainly[,!:])"),
    ("emoji_spam", r"[1-9]️⃣|🚨|👇"),
    ("unicode_math", r"[\U0001D400-\U0001D7FF]"),
    ("placeholder", r"@?\[(?:agent|link|name|company|handle|url|product|tool|insert)[^\]]*\]"),
]

MODEL_TOOL_RE = re.compile(
    r"\b(?:Qwen[\w.-]*|Llama[\w.-]*|Mistral[\w.-]*|DeepSeek[\w.-]*|Jarvis[\w.-]*|Mixtral[\w.-]*|Gemma[\w.-]*|"
    r"Phi-[\w.-]+|GPT-\d[\w.-]*|Claude(?:\s+Code|[\s-]?\d[\w.-]*)?|Gemini(?:[\s-]?\d[\w.-]*)?|"
    r"Opus(?:[\s-]?\d[\w.-]*)?|Sonnet(?:[\s-]?\d[\w.-]*)?|Haiku(?:[\s-]?\d[\w.-]*)?|Grok(?:[\s-]?\d[\w.-]*)?|"
    r"Codex|ChatGPT|Inkling[\w.-]*|SOTA)\b",
    flags=re.I,
)
HANDLE_RE = re.compile(r"(?<![A-Za-z0-9_])@([A-Za-z0-9_]{2,25})")
URL_RE = re.compile(r"(?:https?://\S+|\b[a-z0-9-]+\.(?:com|dev|ai|io|org|co|net|app)(?:/\S*)?)", flags=re.I)
NUM_RE = re.compile(r"(?<![A-Za-z0-9_])(\$?\d+(?:[.,]\d+)?(?:\s*(?:%|x|X|k|K|m|M|b|B|times))?)(?![A-Za-z0-9_])")

COMMON_SMALL_INTEGERS = {"0", "1", "2", "3", "4", "5", "6", "7", "8", "9", "10"}


def has_antithesis(text: str) -> list[str]:
    hits = []
    for name, pat in ANTITHESIS_PATTERNS:
        if re.search(pat, text, flags=re.I | re.S):
            hits.append(f"antithesis:{name}")
    return hits


def _extract_prompt_numbers(prompt_text: str) -> set[str]:
    nums = set()
    for raw in re.findall(r"\d+(?:\.\d+)?", prompt_text):
        nums.add(raw)
        if "." in raw:
            nums.add(raw.split(".")[0])
    # Also map common English number words in prompt ("one" -> 1, "two" -> 2, "three" -> 3, etc.)
    words = {
        "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5",
        "six": "6", "seven": "7", "eight": "8", "nine": "9", "ten": "10", "twelve": "12",
    }
    low = prompt_text.lower()
    for w, d in words.items():
        if re.search(rf"\b{w}\b", low):
            nums.add(d)
    return nums


def factual_grounding_violations(prompt_text: str, draft: str) -> list[str]:
    if not prompt_text:
        return []
    viols: list[str] = []
    p_low = prompt_text.lower()

    # 1. @handles
    p_handles = {m.lower() for m in HANDLE_RE.findall(prompt_text)}
    for h in HANDLE_RE.findall(draft):
        if h.lower() not in p_handles:
            viols.append(f"invented_handle:@{h}")

    # 2. URLs / domains
    p_urls = {u.lower().rstrip(".,)") for u in URL_RE.findall(prompt_text)}
    for u in URL_RE.findall(draft):
        u_clean = u.lower().rstrip(".,)")
        if u_clean not in p_urls and u_clean not in p_low:
            viols.append(f"invented_url:{u_clean}")

    # 3. Model & tool names
    for m in MODEL_TOOL_RE.findall(draft):
        m_low = m.lower().replace("-", " ")
        stem = m_low.split()[0]
        if m_low not in p_low and stem not in p_low:
            viols.append(f"invented_model:{m}")

    # 4. Full numeric grounding (catches %, $, multipliers like 5x / 1000 times, durations like 3 months, large counts)
    p_nums = _extract_prompt_numbers(prompt_text)
    # Identify sequential list numbering lines (e.g. "1. ", "2. ", "3. ", "4. ") so list indices are allowed
    list_indices: set[str] = set()
    for ln in draft.split("\n"):
        ml = re.match(r"^\s*([1-9])\.\s+", ln)
        if ml:
            list_indices.add(ml.group(1))

    for m in NUM_RE.finditer(draft):
        full = m.group(1).strip()
        num_core = re.sub(r"[^0-9.]", "", full)
        if not num_core:
            continue
        is_mult_or_unit = bool(re.search(r"(?:%|x|X|times|\$|k|K|m|M|b|B)", full))
        is_duration = bool(re.match(r"^\s*(?:sec|second|min|minute|hour|hr|day|week|wk|month|mo|year|yr)s?\b", draft[m.end():], flags=re.I))
        # Allow bare small list index "1." .. "5." at line start
        if not is_mult_or_unit and not is_duration and num_core in list_indices and re.match(r"^\.\s", draft[m.end():]):
            continue
        # Allow tiny natural prose words like "1" ("day 1" if 1 in prompt, or single "1" if not a multiplier/duration)
        if num_core in p_nums or num_core.split(".")[0] in p_nums:
            # Even if the digit exists (e.g., "5" in "50"), check multiplier/percentage suffix wasn't invented!
            if is_mult_or_unit and re.search(r"(?:x|X|times)", full) and not re.search(rf"\b{re.escape(num_core)}\s*(?:x|times)\b", p_low):
                viols.append(f"invented_multiplier:{full}")
            elif "%" in full and f"{num_core}%" not in p_low and f"{num_core.split('.')[0]}%" not in p_low:
                viols.append(f"invented_pct:{full}")
            elif "$" in full and f"${num_core}" not in p_low:
                viols.append(f"invented_dollar:{full}")
            continue
        # Number NOT in prompt at all:
        if is_mult_or_unit or is_duration or num_core not in {"1", "2"}:
            viols.append(f"invented_num:{full}")

    return viols



# ---- voice_gate_v4 ----
COPYWRITER_PATTERNS: list[tuple[str, str]] = [
    ("num1_reason", r"(?:^|\n)\s*the\s+#?1\s+(?:reason|mistake|thing|way)\b"),
    ("heres_how_why", r"(?:^|\n)\s*here(?:'s|’s| is)\s+(?:how|why|what|the\s+\d+[- ]step)\b"),
    ("what_if_pitch", r"(?:^|\n)\s*what\s+if\s+you\s+(?:could|gave|had|stopped|built)\b"),
    ("one_thing_in_common", r"\ball\s+have\s+one\s+thing\s+in\s+common\b"),
    ("takeaway_label", r"(?:^|\n)\s*(?:the\s+)?takeaway(?:\s+changed|\s*:|\s+is)\b"),
    ("let_that_sink", r"\b(?:let\s+that\s+sink\s+in|read\s+that\s+again|think\s+about\s+that)\b"),
    ("the_secret_is", r"(?:^|\n)\s*the\s+(?:secret|truth|reality)\s+(?:is|isn't|wasn't)\b"),
]


def coherence_violations_v4(draft: str, prompt_text: str = "") -> list[str]:
    viols: list[str] = []
    t = draft.strip()
    low = t.lower()

    if len(re.findall(r"\bis the\b", low)) >= 3:
        viols.append("coherence:is_the_chain")
    if len(re.findall(r"\bare the\b", low)) >= 3:
        viols.append("coherence:are_the_chain")

    toks = re.findall(r"[a-z0-9']+", low)
    if len(toks) >= 12:
        trigrams: dict[tuple[str, str, str], int] = {}
        for i in range(len(toks) - 2):
            tg = (toks[i], toks[i + 1], toks[i + 2])
            trigrams[tg] = trigrams.get(tg, 0) + 1
            if trigrams[tg] >= 3:
                viols.append(f"coherence:repeat_3gram:{' '.join(tg)}")
                break

    m_dup = re.search(r"\b([a-z]{3,})\s+\1\b", low)
    if m_dup and m_dup.group(1) not in ("very", "really", "had", "that"):
        viols.append(f"coherence:dup_word:{m_dup.group(1)}")

    if t.endswith(":"):
        viols.append("coherence:dangling_colon")

    # NOTE: Intentionally do NOT ban casual lowercase X posts! Real human tweets use lowercase freely.
    if prompt_text:
        p_low = prompt_text.lower()
        if "lora" in p_low and re.search(r"\blores?\b", low):
            viols.append("coherence:typo_lores")
        if "agent" in p_low and re.search(r"\bagnets?\b", low):
            viols.append("coherence:typo_agnets")
        if "kernel" in p_low and re.search(r"\bkernal\b", low):
            viols.append("coherence:typo_kernal")

    return viols



# ---- voice_gate_v5 ----
V5_AI_CRUTCH_PATTERNS: list[tuple[str, str]] = [
    ("why_because_qa", r"(?:^|\n)\s*why\?\s+because\b"),
    ("heres_how_to_do_it", r"\bhere(?:'s|’s| is)\s+how\s+to\s+do\s+it\b"),
    ("label_colon_line", r"(?:^|\n)\s*(?:fix|result|verdict|moral|lesson|tl;?dr)\s*:\s"),
    ("thats_it_closer", r"\bthat(?:'s|’s)\s+it\.\s*that(?:'s|’s)\s+the\b"),
    ("still_underrated_closer", r"\bis\s+still\s+underrated\.?\s*$"),
    ("not_a_closer", r"\bis\s+a\s+[a-z -]{2,24},\s*not\s+a\s+[a-z -]{2,24}\.?\s*$"),
    ("swarm_of_multi_agents", r"\bswarm\s+of\s+multi[- ]agents?\b"),
    ("double_etc", r"\betc\.?\b.*\betc\.?\b"),
]


def v5_crutch_violations(draft: str) -> list[str]:
    viols: list[str] = []
    for name, pat in COPYWRITER_PATTERNS:
        if re.search(pat, draft, flags=re.I | re.M):
            viols.append(f"copywriter:{name}")
    for name, pat in V5_AI_CRUTCH_PATTERNS:
        if re.search(pat, draft, flags=re.I | re.M | re.S):
            viols.append(f"ai_crutch:{name}")
    return viols


def voice_gate_v5(draft: str, prompt_text: str = "") -> tuple[float, list[str]]:
    """Return (score in {0.0, 0.5, 1.0}, violations)."""
    t = draft.strip()
    viols: list[str] = []
    if len(t) < 35:
        viols.append("too_short")
    if len(t) > 650:
        viols.append("too_long")
    if t.startswith('"') and t.endswith('"') and t.count('"') == 2:
        viols.append("wrapped_in_quotes")

    viols.extend(has_antithesis(t))
    viols.extend(v5_crutch_violations(t))
    for name, pat in BANNED_SLOP_PATTERNS:
        if re.search(pat, t, flags=re.I):
            viols.append(f"slop:{name}")
    viols.extend(coherence_violations_v4(t, prompt_text))
    viols.extend(factual_grounding_violations(prompt_text, t))

    if len(t) > 360 and "\n" not in t:
        viols.append("wall_of_text")

    if not viols:
        return 1.0, []
    hard = any(
        v.startswith(("antithesis:", "copywriter:", "ai_crutch:", "slop:", "coherence:", "invented_"))
        or v in ("too_short", "wrapped_in_quotes")
        for v in viols
    )
    return (0.0 if hard else 0.5), viols



# ---- local additions (not upstream) ----

LOCAL_PATTERNS: list[tuple[str, str]] = [
    # "It's not. It's about iteration." escapes upstream's not_x_its_y (needs 2+ chars after "not").
    ("local_bare_not", r"\b(?:it|that|this)(?:(?:'s|’s| is)\s+not|\s+(?:isn't|isn’t))[.!]\s+(?:it|that|this)(?:'s|’s| is)\b"),
]


# ---- CLI (new) ----

def _filter(viols: list[str], ignore: list[str]) -> list[str]:
    return [v for v in viols if not any(v == p or v.startswith(p) for p in ignore)]


def check(draft: str, spark: str = "", ignore: list[str] | None = None) -> tuple[str, list[str]]:
    _, viols = voice_gate_v5(draft, spark)
    viols += [f"antithesis:{n}" for n, pat in LOCAL_PATTERNS if re.search(pat, draft, flags=re.I)]
    viols = _filter(viols, ignore or [])
    if not viols:
        return "PASS", []
    hard = any(
        v.startswith(("antithesis:", "copywriter:", "ai_crutch:", "slop:", "coherence:", "invented_"))
        or v in ("too_short", "wrapped_in_quotes")
        for v in viols
    )
    return ("FAIL" if hard else "SOFT"), viols


def _self_test() -> None:
    bad = [
        ("Why? Because every workflow dies in a tab. Put marketing, ops, etc. with shared files, etc.", "50 seats only 3 build workflows"),
        ("Fix: put marketing and ops in one harness.", "shared agent harness"),
        ("Small model + your own data is still underrated.", "3.4B model trained on 45 screenshots"),
        ("Swapping models is a config change, not a migration.", "multi-model orchestration"),
        ("The fix isn't more seats. It's a shared agent harness.", "Use a shared agent harness."),
        ("What if you could get scoped permissions and secrets on day 1?", "give agents scoped permissions on day 1"),
        ("It runs 1000 times faster than a frontier model and better than SOTA.", "Runs faster than a frontier model at close to $0."),
        ("Most people think 3D printing is about the printer. It's not. It's about iteration.", ""),
        ("Printed the new hinge last night — it finally clicks shut without flexing.", ""),
    ]
    for txt, spark in bad:
        verdict, v = check(txt, spark)
        assert verdict == "FAIL", f"missed: {txt!r} -> {verdict} {v}"
    good = [
        ("half the multi-agent demos i see are 12 agents talking to each other with zero tests. one agent with a real check beats all of them", "12 agents vs 1 agent with a basic test"),
        ("printed the new hinge last night and it finally clicks shut without flexing. took 4 tries to get the clearance right", "hinge print, 4 tries, clearance"),
    ]
    for txt, spark in good:
        verdict, v = check(txt, spark)
        assert verdict == "PASS", f"false positive: {txt!r} -> {verdict} {v}"
    assert check("Great thread #3dprinting yes", ignore=["slop:hashtag", "too_short"])[0] == "PASS"
    print(f"post_gate self-test OK: {len(bad)} bad caught, {len(good)} clean passed")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("files", nargs="*", help="draft files (default: stdin)")
    ap.add_argument("--spark", default="", help="source note; enables invented-fact checks")
    ap.add_argument("--ignore", action="append", default=[], metavar="PREFIX",
                    help="drop violations starting with PREFIX (e.g. slop:hashtag, too_long)")
    ap.add_argument("--split", action="store_true", help="split input on lines of '---'")
    ap.add_argument("--self-test", action="store_true")
    a = ap.parse_args()
    if a.self_test:
        _self_test()
        return 0
    texts = [open(f, encoding="utf-8").read() for f in a.files] if a.files else [sys.stdin.read()]
    drafts: list[str] = []
    for t in texts:
        drafts.extend(re.split(r"(?m)^\s*---\s*$", t) if a.split else [t])
    drafts = [d.strip() for d in drafts if d.strip()]
    failed = False
    for i, d in enumerate(drafts, 1):
        verdict, viols = check(d, a.spark, a.ignore)
        failed |= verdict == "FAIL"
        head = d.splitlines()[0][:60]
        print(f"[{i}] {verdict} chars={len(d)} {head!r}")
        for v in viols:
            print(f"    {v}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
