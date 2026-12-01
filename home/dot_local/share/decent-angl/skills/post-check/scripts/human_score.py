#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.11,<3.14"
# dependencies = ["torch>=2.5", "transformers>=4.48,<6", "safetensors", "huggingface_hub", "sentencepiece", "protobuf"]
# [[tool.uv.index]]
# name = "pytorch-cpu"
# url = "https://download.pytorch.org/whl/cpu"
# explicit = true
# [tool.uv.sources]
# torch = { index = "pytorch-cpu" }
# [tool.uv]
# exclude-newer = "2026-11-30T00:00:00Z"
# ///
"""Score short posts with the 3-model human-vs-AI detector ensemble (CPU).

Weights: human_detector_v5 from https://huggingface.co/poseljacob/Inkling-2-Mini-tweet-v5
(MIT, (c) Jacob Posel), pinned below; ensemble weights and pooling copied from
its train_human_detector_v5.py. First run downloads about 2.6 GB into the
Hugging Face cache.

Usage: human_score.py [--split] [FILE ...]   (stdin when no FILE)
Prints p_human per model and the weighted ensemble, 0..1.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import torch
import torch.nn as nn
from huggingface_hub import snapshot_download
from transformers import AutoConfig, AutoModel, AutoModelForSequenceClassification, AutoTokenizer

REPO = "poseljacob/Inkling-2-Mini-tweet-v5"
REV = "78606e00a439956d47d68b356dc48cc2f5f215b0"
DESKLIB = "desklib/ai-text-detector-v1.01"
DESKLIB_REV = "5fdea974cd4287c61674951ec78803aa274e2fb7"
WEIGHTS = {"modernbert_base": 0.40, "deberta_v3_large": 0.35, "roberta_base": 0.25}


class DebertaMeanPool(nn.Module):
    def __init__(self, cfg):
        super().__init__()
        self.model = AutoModel.from_config(cfg)
        self.classifier = nn.Linear(cfg.hidden_size, 1)

    def forward(self, input_ids, attention_mask):
        h = self.model(input_ids=input_ids, attention_mask=attention_mask)[0]
        m = attention_mask.unsqueeze(-1).expand(h.size()).float()
        return self.classifier((h * m).sum(1) / torch.clamp(m.sum(1), min=1e-9)).view(-1)


@torch.no_grad()
def score(texts: list[str]) -> dict[str, list[float]]:
    root = Path(snapshot_download(REPO, revision=REV, allow_patterns=["human_detector_v5/*"])) / "human_detector_v5"
    out: dict[str, list[float]] = {}
    for name in ("modernbert_base", "roberta_base"):
        d = root / name
        tok = AutoTokenizer.from_pretrained(d)
        model = AutoModelForSequenceClassification.from_pretrained(d).eval()
        enc = tok(texts, padding=True, truncation=True, max_length=256, return_tensors="pt")
        # Upstream trains index 1 as "human" (the saved id2label names are stale).
        out[name] = torch.softmax(model(**enc).logits, dim=-1)[:, 1].tolist()
    d = root / "deberta_v3_large"
    tok = AutoTokenizer.from_pretrained(d)
    model = DebertaMeanPool(AutoConfig.from_pretrained(DESKLIB, revision=DESKLIB_REV))
    model.load_state_dict(torch.load(d / "state_dict.pt", map_location="cpu", weights_only=True))
    model.eval()
    enc = tok(texts, padding=True, truncation=True, max_length=256, return_tensors="pt")
    out["deberta_v3_large"] = torch.sigmoid(model(enc["input_ids"], enc["attention_mask"])).tolist()
    out["ensemble"] = [sum(WEIGHTS[k] * out[k][i] for k in WEIGHTS) for i in range(len(texts))]
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="human-vs-AI detector ensemble for short posts")
    ap.add_argument("files", nargs="*")
    ap.add_argument("--split", action="store_true", help="split input on lines of '---'")
    a = ap.parse_args()
    raw = [open(f, encoding="utf-8").read() for f in a.files] if a.files else [sys.stdin.read()]
    texts: list[str] = []
    for t in raw:
        texts.extend(re.split(r"(?m)^\s*---\s*$", t) if a.split else [t])
    texts = [t.strip() for t in texts if t.strip()]
    if not texts:
        return 2
    torch.set_num_threads(max(1, min(8, torch.get_num_threads())))
    s = score(texts)
    for i, t in enumerate(texts):
        parts = " ".join(f"{k[:4]}={s[k][i]:.2f}" for k in WEIGHTS)
        print(f"[{i + 1}] human={s['ensemble'][i]:.2f} ({parts}) {t.splitlines()[0][:60]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
