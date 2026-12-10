#!/usr/bin/env python3
from __future__ import annotations

import argparse
import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "home/dot_local/bin/executable_ideogram"
WORKER = ROOT / "home/dot_local/share/decent-angl/bin/ideogram-worker.py"
SKILL = ROOT / "home/dot_local/share/decent-angl/skills/nano-banana/SKILL.md"

spec = importlib.util.spec_from_loader("ideogram_cli", SourceFileLoader("ideogram_cli", str(SCRIPT)))
assert spec and spec.loader
ig = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ig)


def ns(**kw) -> argparse.Namespace:
  base = dict(prompt="a cat", output=None, image=[], aspect=None, size=None, seed=0,
              no_magic_prompt=False, batch=None)
  base.update(kw)
  return argparse.Namespace(**base)


def test_sizes_are_multiples_of_16_and_about_one_megapixel():
  for w, h in ig.SIZES.values():
    assert w % 16 == 0 and h % 16 == 0
    assert 0.9e6 <= w * h <= 1.1e6


def test_text_to_image_defaults_to_square(tmp_path, monkeypatch):
  monkeypatch.chdir(tmp_path)
  job = ig.build_job(ns(output="out.png"))
  (j,) = job["jobs"]
  assert (j["width"], j["height"]) == (1024, 1024)
  assert j["out"] == str(tmp_path / "out.png")
  assert job["magic_prompt"] is True


def test_edit_keeps_reference_size_unless_asked(tmp_path, monkeypatch):
  monkeypatch.chdir(tmp_path)
  (j,) = ig.build_job(ns(image=["ref.jpg"], output="e.png"))["jobs"]
  assert "width" not in j and j["refs"] == [str(tmp_path / "ref.jpg")]
  (j,) = ig.build_job(ns(image=["ref.jpg"], aspect="16:9"))["jobs"]
  assert (j["width"], j["height"]) == (1344, 752)
  (j,) = ig.build_job(ns(size="640x480", no_magic_prompt=True))["jobs"]
  assert (j["width"], j["height"]) == (640, 480)


def test_batch_paths_resolve_and_seed_defaults(tmp_path, monkeypatch):
  monkeypatch.chdir(tmp_path)
  (tmp_path / "job.json").write_text(json.dumps({"jobs": [{"prompt": "x", "out": "o/a.png"}]}))
  job = ig.build_job(ns(prompt=None, batch="job.json"))
  assert job["jobs"][0] == {"prompt": "x", "out": str(tmp_path / "o/a.png"), "seed": 0, "refs": []}
  assert job["magic_prompt"] is True


def test_sandbox_binds_outputs_writable_and_keeps_image_env(tmp_path):
  argv = ig.sandbox_argv(tmp_path / "job.json", {tmp_path}, ["PATH=/x/bin", "LD_LIBRARY_PATH=/x/lib"])
  assert argv[:4] == ["/usr/bin/bwrap", "--ro-bind", str(ig.ENGINE), "/"]
  i = argv.index("--bind")
  assert argv[i + 1:i + 3] == [str(tmp_path.resolve()), "/mnt" + str(tmp_path.resolve())]
  assert argv.index("--clearenv") > i
  pairs = {argv[k + 1]: argv[k + 2] for k, a in enumerate(argv) if a == "--setenv"}
  assert pairs["PATH"] == "/x/bin" and pairs["LD_LIBRARY_PATH"] == "/x/lib"
  assert pairs["HF_HUB_OFFLINE"] == "1"
  assert pairs["PYTHONPATH"].startswith("/mnt/srv/models/ideogram/code/src")
  assert argv[-3:] == ["python3", "/mnt" + str(ig.WORKER), "/mnt" + str((tmp_path / "job.json").resolve())]


def test_worker_and_skill_ship_together():
  assert WORKER.exists()
  assert ig.WORKER.name == WORKER.name
  text = SKILL.read_text()
  assert "ideogram" in text.split("---")[1]  # the description routes to it
  assert "(references/ideogram.md)" in text
  assert (SKILL.parent / "references/ideogram.md").read_text().startswith("# Ideogram 4.6 dev")
