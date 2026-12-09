"""Focused tests for nous-disk-hygiene, its systemd units, and chezmoi deployment."""
from __future__ import annotations

import datetime as dt
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "home/dot_local/bin/executable_nous-disk-hygiene"
SERVICE = REPO_ROOT / "home/dot_config/systemd/user/nous-disk-hygiene.service"
TIMER = REPO_ROOT / "home/dot_config/systemd/user/nous-disk-hygiene.timer"
COUNCIL_SKILL = REPO_ROOT / "home/dot_local/share/decent-angl/skills/council/SKILL.md"

DAY = 86400
NOW = 1_800_000_000.0


def load_module():
    loader = importlib.machinery.SourceFileLoader("nous_disk_hygiene", str(SCRIPT))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


def touch(path: Path, data: bytes = b"x" * 1024, age_days: float = 0.0, now: float = NOW) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    ts = now - age_days * DAY
    os.utime(path, (ts, ts))
    return path


def set_dir_age(path: Path, age_days: float, now: float = NOW) -> None:
    ts = now - age_days * DAY
    for root, dirs, files in os.walk(path, topdown=False, followlinks=False):
        for name in files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                os.utime(p, (ts, ts))
        for name in dirs:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                os.utime(p, (ts, ts))
    os.utime(path, (ts, ts))


def make_stub(bin_dir: Path, name: str, body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    stub = bin_dir / name
    stub.write_text(f"#!/usr/bin/env python3\n{body}\n", encoding="utf-8")
    stub.chmod(0o755)
    return stub


def make_env(tmp_path: Path, bin_dir: Path, proc_dir: Path, **extra: str) -> dict[str, str]:
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    proc_dir.mkdir(exist_ok=True)
    env = {
        "HOME": str(home),
        "PATH": f"{bin_dir}{os.pathsep}{os.path.dirname(sys.executable)}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "TMPDIR": os.environ.get("TMPDIR", str(tmp_path)),
        "NOUS_DISK_HYGIENE_PROC": str(proc_dir),
    }
    env.update(extra)
    return env


def write_meta(
    agent_runs: Path,
    run_name: str,
    *,
    harness: str = "agy",
    lane: str = "neon",
    session_id: str | None = None,
    state: str = "completed",
    ended_days_ago: float | None = 10.0,
    started_days_ago: float = 10.1,
    parent_harness: str = "none",
    parent_session_id: str | None = None,
    now: float = NOW,
) -> Path:
    run_dir = agent_runs / run_name
    run_dir.mkdir(parents=True, exist_ok=True)
    ended_at = (
        dt.datetime.fromtimestamp(now - ended_days_ago * DAY, dt.timezone.utc).isoformat()
        if ended_days_ago is not None
        else None
    )
    started_at = dt.datetime.fromtimestamp(now - started_days_ago * DAY, dt.timezone.utc).isoformat()
    meta = {
        "schema_version": 1,
        "run": run_name,
        "lane": lane,
        "state": state,
        "started_at": started_at,
        "ended_at": ended_at,
        "parent": {"harness": parent_harness, "session_id": parent_session_id},
        "child": {"harness": harness, "session_id": session_id, "transcript_path": None},
    }
    meta_path = run_dir / "meta.json"
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    return meta_path


def test_agent_run_gc_invokes_scratch_only_and_continues_on_failure(tmp_path):
    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    log_file = tmp_path / "calls.jsonl"
    make_stub(
        bin_dir,
        "agent-run",
        f"""
import json, os, sys
with open({str(log_file)!r}, "a") as f:
    f.write(json.dumps(sys.argv[1:]) + "\\n")
if os.environ.get("FAIL_AGENT_RUN") == "1":
    print("simulated gc failure", file=sys.stderr)
    sys.exit(2)
print("gc scratch ok")
""",
    )
    home = tmp_path / "home"
    old_tree = home / ".local/state/council/2026-11-01-demo/tree-r1"
    touch(old_tree / "a.py", b"a" * 512, age_days=10, now=time.time())
    set_dir_age(old_tree, age_days=10, now=time.time())

    # Dry-run passes --dry-run to agent-run gc and leaves tree-r1 intact.
    env = make_env(tmp_path, bin_dir, proc_dir)
    res_dry = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert res_dry.returncode == 0, res_dry.stderr
    assert json.loads(log_file.read_text().splitlines()[0]) == ["gc", "--scratch-only", "--older-than", "1", "--dry-run"]
    assert old_tree.exists()

    # Failing agent-run exits 1 overall, logs failure, AND still cleans council tree-r1.
    env_fail = make_env(tmp_path, bin_dir, proc_dir, FAIL_AGENT_RUN="1")
    res_fail = subprocess.run([sys.executable, str(SCRIPT)], env=env_fail, capture_output=True, text=True)
    assert res_fail.returncode == 1
    assert "simulated gc failure" in res_fail.stderr
    assert json.loads(log_file.read_text().splitlines()[1]) == ["gc", "--scratch-only", "--older-than", "1"]
    assert not old_tree.exists()


def test_summary_includes_agent_run_gc_freed_bytes(tmp_path):
    mod = load_module()
    assert mod.parse_agent_run_gc_freed([]) == 0
    assert mod.parse_agent_run_gc_freed(["gc scratch ok"]) == 0
    assert mod.parse_agent_run_gc_freed(["gc --scratch-only: 1 run, 512 B freed"]) == 512
    assert mod.parse_agent_run_gc_freed(
        [
            "gc r1: would remove child/tmp (20.3 GiB (21796959027 B))",
            "gc --scratch-only (dry-run): 150 runs, 20.3 GiB (21796959027 B) would be freed",
        ]
    ) == 21796959027
    assert mod.parse_agent_run_gc_freed(
        ["gc --scratch-only (dry-run): 3 runs, 2.5 MiB would be freed"]
    ) == int(round(2.5 * 1024**2))

    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    gc_bytes = 20 * 1024**2  # 20.00 MiB
    make_stub(
        bin_dir,
        "agent-run",
        f"""
import sys
dry = "--dry-run" in sys.argv
verb = "would remove" if dry else "removed"
label = "gc --scratch-only (dry-run)" if dry else "gc --scratch-only"
action = "would be freed" if dry else "freed"
print(f"gc r1: {{verb}} child/tmp (20.0 MiB ({gc_bytes} B))")
print(f"{{label}}: 1 run, 20.0 MiB ({gc_bytes} B) {{action}}")
""",
    )
    home = tmp_path / "home"
    omp_bytes = 1024**2  # 1.00 MiB
    touch(home / ".omp/agent/blobs/old", b"x" * omp_bytes, age_days=40, now=time.time())
    expected_total = mod.fmt_bytes(gc_bytes + omp_bytes)
    assert expected_total == "21.00 MiB"

    env = make_env(tmp_path, bin_dir, proc_dir)
    res_dry = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert res_dry.returncode == 0, res_dry.stderr
    assert f"[summary] 1 item(s), freed {expected_total} (dry-run)" in res_dry.stdout

    res_real = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert res_real.returncode == 0, res_real.stderr
    assert f"[summary] 1 item(s), freed {expected_total}" in res_real.stdout


def test_omp_prunes_old_sessions_and_blobs_only_and_ignores_symlinks(tmp_path):
    mod = load_module()
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside_file = touch(outside / "precious.txt", b"keep", age_days=90)
    outside_dir = outside / "precious_dir"
    outside_nested = touch(outside_dir / "inner.txt", b"keep", age_days=90)

    agent = home / ".omp/agent"
    old_sess = touch(agent / "sessions/proj-a/old.jsonl", b"x" * 2048, age_days=45)
    new_sess = touch(agent / "sessions/proj-b/new.jsonl", b"y" * 1024, age_days=10)
    old_blob = touch(agent / "blobs/aa/bb", b"z" * 4096, age_days=31)
    new_blob = touch(agent / "blobs/cc/dd", b"w" * 512, age_days=29)

    # Symlinks inside sessions/blobs pointing outside must never be followed.
    (agent / "sessions/escape_dir").symlink_to(outside_dir)
    (agent / "blobs/escape_file").symlink_to(outside_file)

    # Sibling entries under ~/.omp/agent must never be touched regardless of age.
    protected = [
        touch(agent / "agent.db", b"db", age_days=120),
        touch(agent / "auth.json", b"tok", age_days=120),
        touch(agent / ".env", b"KEY=1", age_days=120),
        touch(agent / "config.yml", b"cfg", age_days=120),
        touch(agent / "agents/custom.md", b"a", age_days=120),
        touch(agent / "extensions/ext.ts", b"e", age_days=120),
        touch(agent / "skills/s/SKILL.md", b"s", age_days=120),
    ]

    in_use = mod.InUseIndex(set())
    res = mod.step_omp(home, NOW, in_use, dry_run=False)
    assert not res.failed
    assert res.removed == 2
    assert res.freed_bytes == 2048 + 4096
    assert not old_sess.exists()
    assert not (agent / "sessions/proj-a").exists()  # empty subdir cleaned
    assert new_sess.exists()
    assert not old_blob.exists()
    assert new_blob.exists()
    assert outside_file.exists() and outside_nested.exists()
    for p in protected:
        assert p.exists(), f"protected path was touched: {p}"


def test_codex_keeps_20_newest_and_prunes_old_rollouts_and_empty_date_dirs(tmp_path):
    mod = load_module()
    codex_home = tmp_path / "home/.codex"
    sessions = codex_home / "sessions"
    in_use = mod.InUseIndex(set())

    # Create 25 rollout files all older than 14 days (ages 20..44 days).
    files = []
    for i in range(25):
        day_dir = sessions / "2026" / "10" / f"{(i % 28) + 1:02d}"
        p = touch(day_dir / f"rollout-2026-10-{i:02d}-uuid{i}.jsonl", b"r" * 1000, age_days=20 + i)
        files.append(p)
    # Non-rollout file and sibling auth.json must stay.
    other = touch(sessions / "2026/09/01/notes.txt", b"note", age_days=60)
    auth = touch(codex_home / "auth.json", b"secret", age_days=60)

    res = mod.step_codex(codex_home, NOW, in_use, dry_run=False)
    assert not res.failed
    assert res.removed == 5
    assert res.freed_bytes == 5000
    # 20 newest kept (indices 0..19), 5 oldest deleted (indices 20..24).
    for p in files[:20]:
        assert p.exists()
    for p in files[20:]:
        assert not p.exists()
        assert not p.parent.exists()  # empty date dirs removed
    assert sessions.exists()
    assert other.exists()
    assert auth.exists()


def test_codex_respects_14_day_threshold_when_many_young_files_exist(tmp_path):
    mod = load_module()
    codex_home = tmp_path / "home/.codex"
    sessions = codex_home / "sessions"
    in_use = mod.InUseIndex(set())

    young = [
        touch(sessions / "2026/12/08" / f"rollout-young-{i:02d}.jsonl", b"y" * 500, age_days=1 + i * 0.1)
        for i in range(22)
    ]
    old = [
        touch(sessions / "2026/11/01" / f"rollout-old-{i:02d}.jsonl", b"o" * 700, age_days=30 + i)
        for i in range(3)
    ]

    res = mod.step_codex(codex_home, NOW, in_use, dry_run=False)
    assert not res.failed
    assert res.removed == 3
    assert res.freed_bytes == 2100
    assert all(p.exists() for p in young)
    assert all(not p.exists() for p in old)
    assert not (sessions / "2026/11").exists()


def test_claude_prunes_only_headless_projects_and_sibling_session_dirs(tmp_path):
    mod = load_module()
    claude_home = tmp_path / "home/.claude"
    projects = claude_home / "projects"
    in_use = mod.InUseIndex(set())

    # Headless project dirs (all 4 matching patterns).
    p1 = projects / "-home-tux--local-state-agent-runs-r1"
    p2 = projects / "-tmp-scratch-123"
    p3 = projects / "-var-custom-agent-runs-x"
    p4 = projects / "-srv-workspaces-repos-worktrees-agent-w1"

    # Interactive project dirs (must never be touched).
    interactive1 = projects / "-home-tux-hearth"
    interactive2 = projects / "-srv-workspaces-repos-boilerplate"

    # Eligible old transcript + old sibling dir.
    t1 = touch(p1 / "sess-old.jsonl", b"a" * 1000, age_days=10)
    t1_sib = touch(p1 / "sess-old/subagents/a.jsonl", b"b" * 2000, age_days=10)
    set_dir_age(p1 / "sess-old", age_days=10)

    # Old transcript whose sibling dir has a RECENT file -> skip both.
    t1_active_sib_jsonl = touch(p1 / "sess-active-sib.jsonl", b"c" * 500, age_days=10)
    t1_active_sib_file = touch(p1 / "sess-active-sib/tool.txt", b"d" * 500, age_days=2)

    # Young transcript + old sibling dir -> skip both.
    t2_young = touch(p2 / "sess-young.jsonl", b"e" * 500, age_days=3)
    t2_sib = touch(p2 / "sess-young/old.txt", b"f" * 500, age_days=15)
    set_dir_age(p2 / "sess-young", age_days=15)

    # Eligible old transcripts in p2, p3, p4.
    t2_old = touch(p2 / "gone.jsonl", b"g" * 800, age_days=8)
    t3_old = touch(p3 / "gone3.jsonl", b"h" * 900, age_days=9)
    t4_old = touch(p4 / "gone4.jsonl", b"i" * 600, age_days=12)

    # Edge-case filenames "..jsonl" / "...jsonl" must never delete "." or ".." as sibling dir.
    dot_jsonl = touch(p3 / "..jsonl", b"j" * 100, age_days=20)
    dotdot_jsonl = touch(p3 / "...jsonl", b"k" * 100, age_days=20)

    # Non-jsonl files & unrelated dirs inside headless project dirs stay.
    idx = touch(p1 / "sessions-index.json", b"{}", age_days=30)
    mem = touch(p1 / "memory/notes.md", b"m", age_days=30)

    # Interactive transcripts stay even when very old.
    int1 = touch(interactive1 / "keep1.jsonl", b"1" * 1000, age_days=100)
    int1_sib = touch(interactive1 / "keep1/data.txt", b"2" * 1000, age_days=100)
    int2 = touch(interactive2 / "keep2.jsonl", b"3" * 1000, age_days=100)

    res = mod.step_claude(claude_home, NOW, in_use, dry_run=False)
    assert not res.failed
    assert not t1.exists() and not (p1 / "sess-old").exists() and not t1_sib.exists()
    assert not t2_old.exists() and not t3_old.exists() and not t4_old.exists()
    assert not dot_jsonl.exists() and not dotdot_jsonl.exists()
    assert p3.exists() and projects.exists()  # "." and ".." were never deleted
    assert t1_active_sib_jsonl.exists() and t1_active_sib_file.exists()
    assert t2_young.exists() and t2_sib.exists()
    assert idx.exists() and mem.exists()
    assert int1.exists() and int1_sib.exists() and int2.exists()
    assert res.freed_bytes == 1000 + 2000 + 800 + 900 + 600 + 100 + 100


def test_antigravity_prunes_only_expired_agent_run_uuids(tmp_path):
    mod = load_module()
    agent_runs = tmp_path / "home/.local/state/agent-runs"
    agy_home = tmp_path / "home/.gemini/antigravity-cli"
    in_use = mod.InUseIndex(set())

    u_expired_neon = "11111111-1111-1111-1111-111111111111"
    u_expired_ask = "22222222-2222-2222-2222-222222222222"
    u_recent = "33333333-3333-3333-3333-333333333333"
    u_running = "44444444-4444-4444-4444-444444444444"
    u_parent = "55555555-5555-5555-5555-555555555555"
    u_interactive = "66666666-6666-6666-6666-666666666666"
    u_codex = "77777777-7777-7777-7777-777777777777"

    write_meta(agent_runs, "r-exp-neon", lane="neon", harness="agy", session_id=u_expired_neon, ended_days_ago=10,
               parent_harness="agy", parent_session_id=u_parent)
    write_meta(agent_runs, "r-exp-ask", lane="ask", harness="agy", session_id=u_expired_ask, ended_days_ago=8)
    write_meta(agent_runs, "r-recent", lane="neon", harness="agy", session_id=u_recent, ended_days_ago=3)
    write_meta(agent_runs, "r-running", lane="neon", harness="agy", session_id=u_running, state="running", ended_days_ago=None)
    # Even if a bogus old run listed u_parent as child, parent protection keeps it safe.
    write_meta(agent_runs, "r-parent-clash", lane="neon", harness="agy", session_id=u_parent, ended_days_ago=20)
    write_meta(agent_runs, "r-codex", lane="sol", harness="codex", session_id=u_codex, ended_days_ago=30)
    write_meta(agent_runs, "r-bad-id", lane="neon", harness="agy", session_id="../settings.json", ended_days_ago=30)

    # Seed conversations and brain entries for all UUIDs.
    for u in (u_expired_neon, u_expired_ask, u_recent, u_running, u_parent, u_interactive, u_codex):
        touch(agy_home / "conversations" / f"{u}.pb", b"p" * 1000, age_days=1)
        touch(agy_home / "brain" / u / ".system_generated/logs/transcript.jsonl", b"t" * 2000, age_days=1)
    # Extra suffix file for expired neon conversation.
    touch(agy_home / "conversations" / f"{u_expired_neon}.pb.bak", b"b" * 500, age_days=1)

    # Top-level files in ~/.gemini/antigravity-cli must never be touched.
    top_files = [
        touch(agy_home / "antigravity-oauth-token", b"secret", age_days=100),
        touch(agy_home / "settings.json", b"{}", age_days=100),
        touch(agy_home / "state.db", b"sqlite", age_days=100),
        touch(agy_home / "history.jsonl", b"hist", age_days=100),
    ]

    # Symlinks inside conversations/ and brain/ must never be followed or delete targets.
    outside = tmp_path / "outside_agy"
    outside_file = touch(outside / "keep.txt", b"keep", age_days=100)
    outside_dir = outside / "keep_dir"
    outside_inner = touch(outside_dir / "inner.txt", b"keep", age_days=100)
    u_symlink = "88888888-8888-8888-8888-888888888888"
    write_meta(agent_runs, "r-sym", lane="neon", harness="agy", session_id=u_symlink, ended_days_ago=20)
    (agy_home / "conversations" / f"{u_symlink}.pb").symlink_to(outside_file)
    (agy_home / "brain" / u_symlink).symlink_to(outside_dir)
    (agy_home / "brain" / u_expired_neon / "escape").symlink_to(outside_dir)

    res = mod.step_agy(agent_runs, agy_home, NOW, in_use, dry_run=False)
    assert not res.failed
    assert res.freed_bytes == (1000 + 500 + 2000) + (1000 + 2000)
    for gone in (u_expired_neon, u_expired_ask):
        assert not (agy_home / "conversations" / f"{gone}.pb").exists()
        assert not (agy_home / "brain" / gone).exists()
    assert not (agy_home / "conversations" / f"{u_expired_neon}.pb.bak").exists()
    for kept in (u_recent, u_running, u_parent, u_interactive, u_codex):
        assert (agy_home / "conversations" / f"{kept}.pb").exists(), kept
        assert (agy_home / "brain" / kept).exists(), kept
    for f in top_files:
        assert f.exists()
    assert outside_file.exists() and outside_inner.exists()


def test_symlinked_roots_are_never_traversed(tmp_path):
    mod = load_module()
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    target = touch(outside / "2026/01/01/rollout-old.jsonl", b"x" * 100, age_days=90)
    tree_target = outside / "2026-01-01-run/tree-r1"
    touch(tree_target / "a.txt", b"y" * 100, age_days=90)
    set_dir_age(tree_target, age_days=90)

    (home / ".omp/agent").mkdir(parents=True)
    (home / ".omp/agent/sessions").symlink_to(outside)
    (home / ".codex").mkdir(parents=True)
    (home / ".codex/sessions").symlink_to(outside)
    (home / ".claude").mkdir(parents=True)
    (home / ".claude/projects").symlink_to(outside)
    (home / ".local/state").mkdir(parents=True)
    (home / ".local/state/council").symlink_to(outside)

    in_use = mod.InUseIndex(set())
    assert mod.step_omp(home, NOW, in_use, dry_run=False).removed == 0
    assert mod.step_codex(home / ".codex", NOW, in_use, dry_run=False).removed == 0
    assert mod.step_claude(home / ".claude", NOW, in_use, dry_run=False).removed == 0
    assert mod.step_council(home / ".local/state/council", NOW, in_use, dry_run=False).removed == 0
    assert target.exists() and tree_target.exists()


def test_council_prunes_old_tree_exports_only_and_never_follows_symlinks(tmp_path):
    mod = load_module()
    council = tmp_path / "home/.local/state/council"
    outside = tmp_path / "outside"
    outside_secret = touch(outside / "secret.txt", b"keep", age_days=30)
    in_use = mod.InUseIndex(set())

    run = council / "2026-12-01-demo"
    old_tree = run / "tree-r1"
    touch(old_tree / "src/a.py", b"a" * 1500, age_days=5)
    (old_tree / "escape_link").symlink_to(outside)
    set_dir_age(old_tree, age_days=5)

    young_tree = run / "tree-r2"
    touch(young_tree / "src/b.py", b"b" * 1000, age_days=1)
    set_dir_age(young_tree, age_days=1)

    # Dir mtime old, nested file young -> must be kept.
    mixed_tree = run / "tree-r3"
    touch(mixed_tree / "src/c.py", b"c" * 1000, age_days=1)
    os.utime(mixed_tree, (NOW - 10 * DAY, NOW - 10 * DAY))

    # Symlinked tree-r9 pointing outside -> must never be followed or delete target.
    (run / "tree-r9").symlink_to(outside)

    # Non-tree council artifacts must stay even when very old.
    kept = [
        touch(council / "yield.tsv", b"y", age_days=60),
        touch(run / "packet.md", b"p", age_days=60),
        touch(run / "ledger.md", b"l", age_days=60),
        touch(run / "diff-r1.patch", b"d", age_days=60),
        touch(run / "captures-r1/img.png", b"i", age_days=60),
    ]

    res = mod.step_council(council, NOW, in_use, dry_run=False)
    assert not res.failed
    assert res.removed == 1
    assert res.freed_bytes == 1500
    assert not old_tree.exists()
    assert young_tree.exists()
    assert mixed_tree.exists()
    assert outside_secret.exists()
    for p in kept:
        assert p.exists()


def test_skip_if_open_protects_fd_and_cwd_targets(tmp_path):
    mod = load_module()
    home = tmp_path / "home"
    proc = tmp_path / "proc"

    # Seed old targets across OMP, council, claude, antigravity, and go-build.
    omp_open = touch(home / ".omp/agent/sessions/p/open.jsonl", b"1" * 100, age_days=60)
    omp_free = touch(home / ".omp/agent/sessions/p/free.jsonl", b"2" * 200, age_days=60)

    tree_open = home / ".local/state/council/2026-11-01-x/tree-r1"
    touch(tree_open / "sub/file.py", b"3" * 300, age_days=10)
    set_dir_age(tree_open, age_days=10)
    tree_free = home / ".local/state/council/2026-11-01-x/tree-r2"
    touch(tree_free / "a.py", b"4" * 400, age_days=10)
    set_dir_age(tree_free, age_days=10)

    claude_dir = home / ".claude/projects/-tmp-run"
    cl_jsonl = touch(claude_dir / "s1.jsonl", b"5" * 100, age_days=20)
    cl_sib_file = touch(claude_dir / "s1/sub.log", b"6" * 100, age_days=20)
    set_dir_age(claude_dir / "s1", age_days=20)

    u_open = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    agent_runs = home / ".local/state/agent-runs"
    agy_home = home / ".gemini/antigravity-cli"
    write_meta(agent_runs, "r1", harness="agy", session_id=u_open, ended_days_ago=20)
    agy_brain_file = touch(agy_home / "brain" / u_open / "log.jsonl", b"7" * 500, age_days=20)

    go_cache = home / ".cache/go-build"
    go_file = touch(go_cache / "00/obj", b"8" * 2048, age_days=1)

    # Populate fake /proc entries pointing to open files and cwds.
    (proc / "100/fd").mkdir(parents=True)
    (proc / "100/fd/3").symlink_to(omp_open)
    (proc / "101").mkdir(parents=True)
    (proc / "101/cwd").symlink_to(tree_open / "sub")
    (proc / "102/fd").mkdir(parents=True)
    (proc / "102/fd/4").symlink_to(cl_sib_file)
    (proc / "103/fd").mkdir(parents=True)
    (proc / "103/fd/5").symlink_to(agy_brain_file)
    (proc / "104/fd").mkdir(parents=True)
    (proc / "104/fd/6").symlink_to(go_file)

    in_use = mod.InUseIndex.scan(proc)

    r_omp = mod.step_omp(home, NOW, in_use, dry_run=False)
    assert omp_open.exists() and not omp_free.exists() and r_omp.skipped_open == 1

    r_council = mod.step_council(home / ".local/state/council", NOW, in_use, dry_run=False)
    assert tree_open.exists() and not tree_free.exists() and r_council.skipped_open == 1

    r_claude = mod.step_claude(home / ".claude", NOW, in_use, dry_run=False)
    assert cl_jsonl.exists() and cl_sib_file.exists() and r_claude.skipped_open == 1

    r_agy = mod.step_agy(agent_runs, agy_home, NOW, in_use, dry_run=False)
    assert agy_brain_file.exists() and r_agy.skipped_open == 1

    # Stub go and verify go clean -cache is skipped when a file inside go-build is open.
    bin_dir = tmp_path / "bin"
    go_log = tmp_path / "go.log"
    make_stub(bin_dir, "go", f"open({str(go_log)!r}, 'a').write('ran\\n')")
    old_path = os.environ.get("PATH", "")
    os.environ["PATH"] = f"{bin_dir}{os.pathsep}{old_path}"
    try:
        r_go = mod.step_go_cache(home, home / ".cache", in_use, dry_run=False, limit_bytes=100)
        assert not r_go.failed and r_go.skipped_open == 1 and not go_log.exists()
    finally:
        os.environ["PATH"] = old_path


def test_caches_weekly_stamps_size_threshold_and_missing_tools(tmp_path):
    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    calls_log = tmp_path / "cache_calls.jsonl"

    stub_body = f"""
import json, os, shutil, sys
from pathlib import Path
with open({str(calls_log)!r}, "a") as f:
    f.write(json.dumps([Path(sys.argv[0]).name, *sys.argv[1:]]) + "\\n")
if Path(sys.argv[0]).name == "uv" and os.environ.get("FAIL_UV") == "1":
    print("uv boom", file=sys.stderr)
    sys.exit(1)
if Path(sys.argv[0]).name == "go" and sys.argv[1:] == ["clean", "-cache"]:
    go_cache = Path(os.environ["HOME"]) / ".cache/go-build"
    if go_cache.exists():
        shutil.rmtree(go_cache)
"""
    for tool in ("uv", "go", "mise"):
        make_stub(bin_dir, tool, stub_body)

    home = tmp_path / "home"
    go_cache = home / ".cache/go-build"
    touch(go_cache / "blob", b"g" * 4096, age_days=0, now=time.time())

    # 1) Failing uv does not write uv stamp, but go and mise still run!
    env_fail = make_env(tmp_path, bin_dir, proc_dir, NOUS_DISK_HYGIENE_GO_CACHE_LIMIT_BYTES="1024", FAIL_UV="1")
    r1 = subprocess.run([sys.executable, str(SCRIPT)], env=env_fail, capture_output=True, text=True)
    assert r1.returncode == 1
    calls1 = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert ["uv", "cache", "prune"] in calls1
    assert not any("--force" in c for c in calls1)
    assert ["go", "clean", "-cache"] in calls1
    assert ["mise", "prune", "--yes"] in calls1
    stamps = home / ".local/state/nous-disk-hygiene"
    assert not (stamps / "uv-cache-prune.stamp").exists()
    assert (stamps / "mise-prune.stamp").exists()

    # 2) Next run (uv now succeeds; mise skipped due to fresh stamp; go skipped because cache emptied).
    calls_log.unlink()
    env_ok = make_env(tmp_path, bin_dir, proc_dir, NOUS_DISK_HYGIENE_GO_CACHE_LIMIT_BYTES="1024")
    r2 = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    calls2 = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert calls2 == [["uv", "cache", "prune"]]
    assert (stamps / "uv-cache-prune.stamp").exists()

    # 3) Immediate third run: all weekly stamps fresh and go cache below threshold -> zero calls.
    calls_log.unlink()
    touch(go_cache / "small", b"s" * 512, age_days=0, now=time.time())
    r3 = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r3.returncode == 0, r3.stderr
    assert not calls_log.exists()

    # 4) Backdate both stamps >7 days -> both uv and mise run again.
    old_ts = time.time() - 8 * DAY
    os.utime(stamps / "uv-cache-prune.stamp", (old_ts, old_ts))
    os.utime(stamps / "mise-prune.stamp", (old_ts, old_ts))
    r4 = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r4.returncode == 0, r4.stderr
    calls4 = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert calls4 == [["uv", "cache", "prune"], ["mise", "prune", "--yes"]]

    # 5) Missing tools (empty PATH except python): cleanly skips with exit 0.
    empty_bin = tmp_path / "empty_bin"
    empty_bin.mkdir()
    env_missing = {
        "HOME": str(tmp_path / "home_empty"),
        "PATH": str(empty_bin),
        "TMPDIR": os.environ.get("TMPDIR", str(tmp_path)),
        "NOUS_DISK_HYGIENE_PROC": str(proc_dir),
    }
    (tmp_path / "home_empty").mkdir()
    r5 = subprocess.run([sys.executable, str(SCRIPT)], env=env_missing, capture_output=True, text=True)
    assert r5.returncode == 0, r5.stderr
    assert "not installed" in r5.stdout


def test_dry_run_and_idempotency(tmp_path):
    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    calls = tmp_path / "calls.jsonl"
    make_stub(
        bin_dir,
        "uv",
        f"open({str(calls)!r}, 'a').write('uv\\n')",
    )
    make_stub(
        bin_dir,
        "mise",
        f"open({str(calls)!r}, 'a').write('mise\\n')",
    )
    make_stub(
        bin_dir,
        "go",
        f"open({str(calls)!r}, 'a').write('go\\n')",
    )
    make_stub(
        bin_dir,
        "agent-run",
        f"import json, sys; open({str(calls)!r}, 'a').write(json.dumps(sys.argv[1:]) + '\\n')",
    )

    home = tmp_path / "home"
    now = time.time()
    omp_old = touch(home / ".omp/agent/blobs/old", b"x" * 2048, age_days=40, now=now)
    council_old = home / ".local/state/council/2026-10-01-x/tree-r1"
    touch(council_old / "f.txt", b"y" * 1024, age_days=10, now=now)
    set_dir_age(council_old, age_days=10, now=now)
    touch(home / ".cache/go-build/big", b"z" * 4096, age_days=0, now=now)

    env = make_env(tmp_path, bin_dir, proc_dir, NOUS_DISK_HYGIENE_GO_CACHE_LIMIT_BYTES="1024")

    # Dry-run: nothing deleted, no stamps written, uv/go/mise not invoked.
    r_dry = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert r_dry.returncode == 0, r_dry.stderr
    assert "(dry-run)" in r_dry.stdout
    assert "would remove" in r_dry.stdout
    assert omp_old.exists() and council_old.exists()
    assert not (home / ".local/state/nous-disk-hygiene").exists()
    assert calls.read_text().splitlines() == [json.dumps(["gc", "--scratch-only", "--older-than", "1", "--dry-run"])]

    # Real run: removes old items and logs freed bytes.
    r_real = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert r_real.returncode == 0, r_real.stderr
    assert not omp_old.exists() and not council_old.exists()
    assert "3.00 KiB" in r_real.stdout

    # Second run immediately: idempotent (0 items, 0 B freed).
    r_again = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert r_again.returncode == 0, r_again.stderr
    assert "[summary] 0 item(s), freed 0 B" in r_again.stdout


def test_systemd_units_council_skill_and_chezmoi_allowlist(tmp_path):
    service_text = SERVICE.read_text(encoding="utf-8")
    assert "Type=oneshot" in service_text
    assert "ExecStart=%h/.local/bin/nous-disk-hygiene" in service_text
    assert "Nice=" in service_text
    assert "IOSchedulingClass=idle" in service_text

    timer_text = TIMER.read_text(encoding="utf-8")
    assert "OnCalendar=" in timer_text
    assert "Persistent=true" in timer_text
    assert "RandomizedDelaySec=" in timer_text
    assert "WantedBy=timers.target" in timer_text

    assert "/srv/workspaces/media" in COUNCIL_SKILL.read_text(encoding="utf-8")

    # Verify chezmoi deploys the 3 files on agent-host (nous) and ignores them on non-agent-host.
    binary = os.environ.get("CHEZMOI_TEST_BIN")
    if not binary and shutil.which("mise"):
        res = subprocess.run(["mise", "which", "chezmoi"], capture_output=True, text=True)
        if res.returncode == 0:
            binary = res.stdout.strip()
    binary = binary or shutil.which("chezmoi")
    if not binary:
        pytest.skip("chezmoi unavailable")

    expected = {
        ".local/bin/nous-disk-hygiene",
        ".config/systemd/user/nous-disk-hygiene.service",
        ".config/systemd/user/nous-disk-hygiene.timer",
    }

    dest = tmp_path / "dest"
    dest.mkdir()

    nous_cfg = tmp_path / "nous.toml"
    nous_cfg.write_text('[data.decentangl]\nmachine_id = "nous"\n', encoding="utf-8")
    nous_managed = set(
        subprocess.run(
            [binary, "--source", str(REPO_ROOT), "--destination", str(dest),
             "--config", str(nous_cfg), "--persistent-state", str(tmp_path / "nous.db"),
             "managed", "--include=files"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.splitlines()
    )
    assert expected <= nous_managed

    ws_cfg = tmp_path / "workstation.toml"
    ws_cfg.write_text('[data.decentangl]\nmachine_id = "workstation"\n', encoding="utf-8")
    ws_managed = set(
        subprocess.run(
            [binary, "--source", str(REPO_ROOT), "--destination", str(dest),
             "--config", str(ws_cfg), "--persistent-state", str(tmp_path / "ws.db"),
             "managed", "--include=files"],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
        ).stdout.splitlines()
    )
    assert expected.isdisjoint(ws_managed)
