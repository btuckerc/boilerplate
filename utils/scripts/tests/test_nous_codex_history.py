"""nous-codex-history against a local folder standing in for Vision."""
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_nous-codex-history"
ID = "01a2be7b-ca8c-7912-b336-6f8e44af2f1f"
OLD = f"sessions/2026/12/01/rollout-2026-12-01T00-00-00-{ID}.jsonl"
pytestmark = pytest.mark.skipif(not shutil.which("rsync") or not Path("/proc/self/fd").exists(), reason="needs Linux and rsync")


@pytest.fixture
def box(tmp_path):
    codex, vision = tmp_path / "codex", tmp_path / "vision"
    (vision / "state").mkdir(parents=True)
    (vision / ".nous-codex").touch()
    for name, age in ((OLD, 9), ("sessions/2026/12/28/rollout-new.jsonl", 1), ("archived_sessions/rollout-arch.jsonl", 8)):
        path = codex / name
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"type": "session_meta", "payload": {"name": name}}) + "\n")
        os.utime(path, (time.time() - age * 86400,) * 2)
    with sqlite3.connect(codex / "state_5.sqlite") as db:
        db.execute("create table threads (id)")

    # Stands in for root: the real check needs uid 0 to see every process.
    (tmp_path / "bin").mkdir()
    (tmp_path / "bin/sudo").write_text('#!/bin/sh\nshift\nexec "$1" "$2" "id() { echo ${FAKE_UID:-0}; }\n$3"\n')
    (tmp_path / "bin/sudo").chmod(0o755)

    def run(*argv, **extra):
        env = {**os.environ, **extra, "PATH": f"{tmp_path / 'bin'}:{os.environ['PATH']}", "CODEX_HOME": str(codex), "NOUS_CODEX_DEST": str(vision), "XDG_STATE_HOME": str(tmp_path / "state")}
        return subprocess.run([sys.executable, str(SCRIPT), *argv], env=env, capture_output=True, text=True)
    return codex, vision, run


def files(root):
    return {str(p.relative_to(root)) for t in ("sessions", "archived_sessions") for p in (root / t).rglob("*") if p.is_file()}


def test_sync_copies_all_then_keeps_a_week_and_restores(box):
    codex, vision, run = box
    everything = files(codex)
    assert run("sync", "--dry-run").returncode == 0 and files(codex) == everything and not files(vision)
    done = run("sync")
    assert done.returncode == 0, done.stderr
    assert files(vision) == everything and files(codex) == {"sessions/2026/12/28/rollout-new.jsonl"}
    assert sqlite3.connect(vision / "state/state_5.sqlite").execute("select count(*) from threads").fetchone() == (0,)
    assert run("sync").returncode == 0 and files(vision) == everything  # Nothing leaves Vision.
    assert run("restore", ID).returncode == 0
    assert (codex / OLD).read_text() == (vision / OLD).read_text()
    assert run("sync").returncode == 0 and (codex / OLD).exists()


def test_open_records_stay(box):
    codex, vision, run = box
    with open(codex / OLD, "a"):
        assert run("sync").returncode == 0
    assert (codex / OLD).exists() and (vision / OLD).exists()


def test_unseen_processes_stop_the_removal(box):
    codex, _, run = box
    everything = files(codex)
    assert run("sync", FAKE_UID="1000").returncode != 0 and files(codex) == everything


def test_a_fork_keeps_and_brings_back_its_base(box):
    codex, vision, run = box
    fork = codex / f"sessions/2026/12/28/rollout-2026-12-28T00-00-00-{ID[:-1]}a.jsonl"
    fork.write_text(json.dumps({"payload": {"forked_from_id": ID}}) + "\n")
    assert run("sync").returncode == 0 and (codex / OLD).exists()
    os.utime(fork, (time.time() - 9 * 86400,) * 2)
    with open(fork):  # An open old fork still needs its base.
        assert run("sync").returncode == 0 and fork.exists() and (codex / OLD).exists()
    assert run("sync").returncode == 0 and not fork.exists() and not (codex / OLD).exists()
    assert run("restore", f"{ID[:-1]}a").returncode == 0 and fork.exists() and (codex / OLD).exists()


def test_restore_takes_the_longer_archived_copy_and_every_part(box):
    codex, vision, run = box
    assert run("sync").returncode == 0
    name = OLD.rsplit("/", 1)[-1]
    longer = vision / "archived_sessions" / name
    longer.write_text((vision / OLD).read_text())
    assert run("restore", ID).returncode == 0
    assert (codex / "archived_sessions" / name).exists() and not (codex / OLD).exists()  # Archived last.
    (codex / "archived_sessions" / name).unlink()
    longer.write_text((vision / OLD).read_text() + "{}\n")
    part = vision / "sessions/2026/12/02" / name.replace("-01T", "-02T").replace(ID, f"{ID}_{ID[:-1]}b")
    part.parent.mkdir(parents=True)
    part.write_text("{}\n")
    done = run("restore", ID)
    assert done.returncode == 0, done.stderr
    assert (codex / "archived_sessions" / name).read_text() == longer.read_text() and not (codex / OLD).exists()
    assert (codex / part.relative_to(vision)).exists()


def test_a_missing_or_failing_vision_removes_nothing(box):
    codex, vision, run = box
    everything = files(codex)
    (vision / ".nous-codex").unlink()
    assert run("sync").returncode != 0 and files(codex) == everything
    (vision / ".nous-codex").touch()
    vision.chmod(0o500)  # Mounted, but nothing can be written.
    assert run("sync").returncode != 0 and files(codex) == everything
    vision.chmod(0o700)
