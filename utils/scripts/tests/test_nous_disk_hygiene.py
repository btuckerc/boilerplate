"""Focused tests for nous-disk-hygiene, its systemd units, and chezmoi deployment."""
from __future__ import annotations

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

SDK_CLI_LINE = (json.dumps({"type": "user", "entrypoint": "sdk-cli", "message": "hi"}) + "\n").encode()
CLI_LINE = (json.dumps({"type": "user", "entrypoint": "cli", "message": "hi"}) + "\n").encode()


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


def test_shebang_is_system_python3_and_removed_steps_are_absent():
    assert SCRIPT.read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/python3"
    mod = load_module()
    for removed_attr in (
        "step_agy",
        "collect_expired_agy_uuids",
        "AGY_MAX_AGE_DAYS",
        "step_go_cache",
        "GO_CACHE_LIMIT_BYTES",
        "step_mise_prune",
    ):
        assert not hasattr(mod, removed_attr), f"removed symbol still present: {removed_attr}"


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


def test_summary_counts_items_and_bytes_including_agent_run_gc(tmp_path):
    mod = load_module()
    assert mod.parse_agent_run_gc_summary([]) == (0, 0)
    assert mod.parse_agent_run_gc_summary(["gc scratch ok"]) == (0, 0)
    assert mod.parse_agent_run_gc_summary(["gc --scratch-only: 1 run, 512 B freed"]) == (1, 512)
    assert mod.parse_agent_run_gc_summary(
        [
            "gc r1: would remove child/tmp (20.3 GiB (21796959027 B))",
            "gc --scratch-only (dry-run): 150 runs, 20.3 GiB (21796959027 B) would be freed",
        ]
    ) == (150, 21796959027)
    assert mod.parse_agent_run_gc_summary(
        ["gc --scratch-only (dry-run): 3 runs, 2.5 MiB would be freed"]
    ) == (3, int(round(2.5 * 1024**2)))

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
    assert f"[summary] 2 item(s), freed {expected_total} (dry-run)" in res_dry.stdout

    res_real = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert res_real.returncode == 0, res_real.stderr
    assert f"[summary] 2 item(s), freed {expected_total}" in res_real.stdout


def test_omp_prunes_old_sessions_and_blobs_only_and_never_rmdirs_dirs(tmp_path):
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
    preexisting_empty = agent / "sessions/empty-dir"
    preexisting_empty.mkdir(parents=True)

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
    assert (agent / "sessions/proj-a").is_dir()  # OMP does not rmdir directories
    assert preexisting_empty.is_dir()
    assert new_sess.exists()
    assert not old_blob.exists()
    assert new_blob.exists()
    assert outside_file.exists() and outside_nested.exists()
    for p in protected:
        assert p.exists(), f"protected path was touched: {p}"


def test_codex_keeps_20_newest_and_prunes_only_date_dirs_emptied_by_run(tmp_path):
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
    # Pre-existing empty date dir (no file selected in this run) MUST stay.
    preexisting_empty = sessions / "2026" / "08" / "01"
    preexisting_empty.mkdir(parents=True)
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
        assert not p.parent.exists()  # date dirs emptied by this run were removed
    assert preexisting_empty.is_dir()  # untouched empty dir was NOT rmdir'd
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


def test_claude_prunes_only_sdk_cli_uuid_transcripts_and_exact_sibling_dirs(tmp_path):
    mod = load_module()
    claude_home = tmp_path / "home/.claude"
    projects = claude_home / "projects"
    in_use = mod.InUseIndex(set())

    # Headless project dirs (all 4 matching patterns).
    p1 = projects / "-home-tux--local-state-agent-runs-r1"
    p2 = projects / "-tmp-scratch-123"
    p3 = projects / "-var-custom-agent-runs-x"
    p4 = projects / "-srv-workspaces-repos-worktrees-agent-w1"

    # Interactive project dirs (must never be touched even with sdk-cli entrypoint).
    interactive1 = projects / "-home-tux-hearth"
    interactive2 = projects / "-srv-workspaces-repos-boilerplate"

    u1 = "11111111-1111-4111-8111-111111111111"
    u2 = "22222222-2222-4222-8222-222222222222"
    u3 = "33333333-3333-4333-8333-333333333333"
    u4 = "44444444-4444-4444-8444-444444444444"
    u_active_sib = "55555555-5555-4555-8555-555555555555"
    u_young = "66666666-6666-4666-8666-666666666666"
    u_cli_ep = "77777777-7777-4777-8777-777777777777"
    u_late_ep = "88888888-8888-4888-8888-888888888888"
    u_no_ep = "99999999-9999-4999-8999-999999999999"
    u_int = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"

    # Eligible old sdk-cli transcript (line 1) + old exact-UUID sibling dir.
    t1 = touch(p1 / f"{u1}.jsonl", SDK_CLI_LINE, age_days=10)
    t1_sib = touch(p1 / u1 / "subagents/a.jsonl", b"b" * 2000, age_days=10)
    set_dir_age(p1 / u1, age_days=10)

    # Eligible old sdk-cli transcript where entrypoint appears on line 10.
    prelude = b'{"type":"queue-operation"}\n' * 9 + SDK_CLI_LINE
    t2_old = touch(p2 / f"{u2}.jsonl", prelude, age_days=8)
    t3_old = touch(p3 / f"{u3}.jsonl", SDK_CLI_LINE, age_days=9)
    t4_old = touch(p4 / f"{u4}.jsonl", SDK_CLI_LINE, age_days=12)

    # Old sdk-cli transcript whose sibling dir has a RECENT file -> skip both.
    t_active_sib = touch(p1 / f"{u_active_sib}.jsonl", SDK_CLI_LINE, age_days=10)
    t_active_sib_file = touch(p1 / u_active_sib / "tool.txt", b"d" * 500, age_days=2)

    # Young sdk-cli transcript + old sibling dir -> skip both.
    t_young = touch(p2 / f"{u_young}.jsonl", SDK_CLI_LINE, age_days=3)
    t_young_sib = touch(p2 / u_young / "old.txt", b"f" * 500, age_days=15)
    set_dir_age(p2 / u_young, age_days=15)

    # First record carrying "entrypoint" is "cli" (even if a later record says "sdk-cli") -> KEEP.
    t_cli = touch(p1 / f"{u_cli_ep}.jsonl", CLI_LINE + SDK_CLI_LINE, age_days=20)
    t_cli_sib = touch(p1 / u_cli_ep / "keep.txt", b"k" * 100, age_days=20)
    set_dir_age(p1 / u_cli_ep, age_days=20)

    # Entrypoint only appears on line 51 (full-file scan) with no other entrypoint -> PRUNE.
    late_bytes = b'{"type":"note"}\n' * 50 + SDK_CLI_LINE
    t_late = touch(p1 / f"{u_late_ep}.jsonl", late_bytes, age_days=20)

    # Starts with sdk-cli then later records an interactive resume with entrypoint "cli" -> KEEP both.
    u_resumed = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    t_resumed = touch(
        p1 / f"{u_resumed}.jsonl",
        SDK_CLI_LINE + b'{"type":"note"}\n' * 60 + CLI_LINE,
        age_days=20,
    )
    t_resumed_sib = touch(p1 / u_resumed / "keep.txt", b"r" * 100, age_days=20)
    set_dir_age(p1 / u_resumed, age_days=20)

    # Starts with sdk-cli then carries a non-sdk-cli entrypoint (e.g. null) -> KEEP.
    u_other_ep = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
    t_other_ep = touch(
        p1 / f"{u_other_ep}.jsonl",
        SDK_CLI_LINE + b'{"type":"user","entrypoint":null}\n',
        age_days=20,
    )

    # No entrypoint field at all -> KEEP.
    t_no_ep = touch(p1 / f"{u_no_ep}.jsonl", b'{"type":"summary"}\n', age_days=20)

    # Non-UUID .jsonl files and unrelated dirs in headless project dirs MUST stay even with sdk-cli.
    mem_jsonl = touch(p1 / "memory.jsonl", SDK_CLI_LINE, age_days=30)
    non_uuid = touch(p1 / "sess-old.jsonl", SDK_CLI_LINE, age_days=30)
    dot_jsonl = touch(p3 / "..jsonl", SDK_CLI_LINE, age_days=30)
    dotdot_jsonl = touch(p3 / "...jsonl", SDK_CLI_LINE, age_days=30)
    idx = touch(p1 / "sessions-index.json", b"{}", age_days=30)
    mem_dir = touch(p1 / "memory/notes.md", b"m", age_days=30)
    extra_dir = touch(p1 / f"{u1}-extra/keep.txt", b"e", age_days=30)
    set_dir_age(p1 / f"{u1}-extra", age_days=30)

    # Interactive transcripts stay even when UUID + sdk-cli + very old.
    int1 = touch(interactive1 / f"{u_int}.jsonl", SDK_CLI_LINE, age_days=100)
    int1_sib = touch(interactive1 / u_int / "data.txt", b"2" * 1000, age_days=100)
    set_dir_age(interactive1 / u_int, age_days=100)
    int2 = touch(interactive2 / f"{u_int}.jsonl", SDK_CLI_LINE, age_days=100)

    assert not hasattr(mod, "CLAUDE_ENTRYPOINT_SCAN_LINES")
    res = mod.step_claude(claude_home, NOW, in_use, dry_run=False)
    assert not res.failed
    assert not t1.exists() and not (p1 / u1).exists() and not t1_sib.exists()
    assert not t2_old.exists() and not t3_old.exists() and not t4_old.exists()
    assert not t_late.exists()

    for kept in (
        t_active_sib, t_active_sib_file, t_young, t_young_sib,
        t_cli, t_cli_sib, t_resumed, t_resumed_sib, t_other_ep, t_no_ep,
        mem_jsonl, non_uuid, dot_jsonl, dotdot_jsonl, idx, mem_dir, extra_dir,
        int1, int1_sib, int2,
    ):
        assert kept.exists(), f"should have been kept: {kept}"
    assert p3.exists() and projects.exists()
    expected_bytes = len(SDK_CLI_LINE) * 3 + len(prelude) + len(late_bytes) + 2000
    assert res.freed_bytes == expected_bytes


def test_fd_relative_removals_and_swapped_parent_protection(tmp_path, monkeypatch):
    mod = load_module()
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside_rollout = touch(outside / "rollout-old.jsonl", b"keep-outside", age_days=60)
    in_use = mod.InUseIndex(set())

    # Seed one eligible item in each of OMP, Codex, Claude, Council.
    omp_file = touch(home / ".omp/agent/sessions/p/old.jsonl", b"a" * 100, age_days=45)
    codex_dir = home / ".codex/sessions/2026/01/01"
    codex_file = touch(codex_dir / "rollout-old.jsonl", b"b" * 100, age_days=30)
    u = "12345678-1234-4123-8123-123456789abc"
    claude_proj = home / ".claude/projects/-tmp-fdtest"
    claude_file = touch(claude_proj / f"{u}.jsonl", SDK_CLI_LINE, age_days=10)
    claude_sib = touch(claude_proj / u / "x.txt", b"c" * 100, age_days=10)
    set_dir_age(claude_proj / u, age_days=10)
    council_tree = home / ".local/state/council/2026-11-01-fd/tree-r1"
    touch(council_tree / "f.py", b"d" * 100, age_days=10)
    set_dir_age(council_tree, age_days=10)

    unlink_fds: list[tuple[str, object]] = []
    rmtree_fds: list[tuple[str, object]] = []
    real_unlink = os.unlink
    real_rmtree = shutil.rmtree

    def spy_unlink(path, *args, **kwargs):
        unlink_fds.append((str(path), kwargs.get("dir_fd")))
        return real_unlink(path, *args, **kwargs)

    def spy_rmtree(path, *args, **kwargs):
        rmtree_fds.append((str(path), kwargs.get("dir_fd")))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", spy_unlink)
    monkeypatch.setattr(shutil, "rmtree", spy_rmtree)

    assert mod.step_omp(home, NOW, in_use, dry_run=False).removed == 1
    assert mod.step_claude(home / ".claude", NOW, in_use, dry_run=False).removed == 2
    assert mod.step_council(home / ".local/state/council", NOW, in_use, dry_run=False).removed == 1

    # Also test Codex with 21 files where one parent date dir is swapped to a symlink before unlink.
    for i in range(20):
        touch(home / ".codex/sessions/2026/12/08" / f"rollout-new-{i:02d}.jsonl", b"n" * 50, age_days=1)

    real_is_in_use = in_use.is_in_use

    def swap_codex_parent(path):
        if Path(path) == codex_file and codex_dir.is_dir() and not codex_dir.is_symlink():
            real_rmtree(codex_dir)
            codex_dir.symlink_to(outside)
        return real_is_in_use(path)

    monkeypatch.setattr(in_use, "is_in_use", swap_codex_parent)
    codex_res = mod.step_codex(home / ".codex", NOW, in_use, dry_run=False)
    assert codex_res.failed  # O_NOFOLLOW caught the swapped parent symlink
    assert outside_rollout.exists() and outside_rollout.read_bytes() == b"keep-outside"

    assert not omp_file.exists()
    assert not claude_file.exists() and not claude_sib.exists()
    assert not council_tree.exists()
    assert unlink_fds and all(isinstance(fd, int) for _, fd in unlink_fds)
    assert rmtree_fds and all(isinstance(fd, int) for _, fd in rmtree_fds)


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

    # Seed old targets across OMP, council, and claude.
    omp_open = touch(home / ".omp/agent/sessions/p/open.jsonl", b"1" * 100, age_days=60)
    omp_free = touch(home / ".omp/agent/sessions/p/free.jsonl", b"2" * 200, age_days=60)

    tree_open = home / ".local/state/council/2026-11-01-x/tree-r1"
    touch(tree_open / "sub/file.py", b"3" * 300, age_days=10)
    set_dir_age(tree_open, age_days=10)
    tree_free = home / ".local/state/council/2026-11-01-x/tree-r2"
    touch(tree_free / "a.py", b"4" * 400, age_days=10)
    set_dir_age(tree_free, age_days=10)

    u_open = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    claude_dir = home / ".claude/projects/-tmp-run"
    cl_jsonl = touch(claude_dir / f"{u_open}.jsonl", SDK_CLI_LINE, age_days=20)
    cl_sib_file = touch(claude_dir / u_open / "sub.log", b"6" * 100, age_days=20)
    set_dir_age(claude_dir / u_open, age_days=20)

    # Populate fake /proc entries pointing to open files and cwds.
    (proc / "100/fd").mkdir(parents=True)
    (proc / "100/fd/3").symlink_to(omp_open)
    (proc / "101").mkdir(parents=True)
    (proc / "101/cwd").symlink_to(tree_open / "sub")
    (proc / "102/fd").mkdir(parents=True)
    (proc / "102/fd/4").symlink_to(cl_sib_file)

    in_use = mod.InUseIndex.scan(proc)

    r_omp = mod.step_omp(home, NOW, in_use, dry_run=False)
    assert omp_open.exists() and not omp_free.exists() and r_omp.skipped_open == 1

    r_council = mod.step_council(home / ".local/state/council", NOW, in_use, dry_run=False)
    assert tree_open.exists() and not tree_free.exists() and r_council.skipped_open == 1

    r_claude = mod.step_claude(home / ".claude", NOW, in_use, dry_run=False)
    assert cl_jsonl.exists() and cl_sib_file.exists() and r_claude.skipped_open == 1


def test_uv_cache_weekly_stamp_and_missing_tools(tmp_path):
    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    calls_log = tmp_path / "cache_calls.jsonl"

    stub_body = f"""
import json, os, sys
from pathlib import Path
with open({str(calls_log)!r}, "a") as f:
    f.write(json.dumps([Path(sys.argv[0]).name, *sys.argv[1:]]) + "\\n")
if Path(sys.argv[0]).name == "uv" and os.environ.get("FAIL_UV") == "1":
    print("uv boom", file=sys.stderr)
    sys.exit(1)
"""
    # Even if go and mise are on PATH, nous-disk-hygiene must never invoke them.
    for tool in ("uv", "go", "mise"):
        make_stub(bin_dir, tool, stub_body)

    home = tmp_path / "home"
    touch(home / ".cache/go-build/blob", b"g" * 4096, age_days=0, now=time.time())

    # 1) Failing uv does not write uv stamp; go and mise are never called.
    env_fail = make_env(tmp_path, bin_dir, proc_dir, FAIL_UV="1")
    r1 = subprocess.run([sys.executable, str(SCRIPT)], env=env_fail, capture_output=True, text=True)
    assert r1.returncode == 1
    calls1 = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert calls1 == [["uv", "cache", "prune"]]
    assert not any("--force" in c for c in calls1)
    stamps = home / ".local/state/nous-disk-hygiene"
    assert not (stamps / "uv-cache-prune.stamp").exists()

    # 2) Next run: uv succeeds and writes its stamp.
    calls_log.unlink()
    env_ok = make_env(tmp_path, bin_dir, proc_dir)
    r2 = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stderr
    calls2 = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert calls2 == [["uv", "cache", "prune"]]
    assert (stamps / "uv-cache-prune.stamp").exists()

    # 3) Immediate third run: fresh stamp -> zero calls.
    calls_log.unlink()
    r3 = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r3.returncode == 0, r3.stderr
    assert not calls_log.exists()

    # 4) Backdate stamp >7 days -> uv runs again.
    old_ts = time.time() - 8 * DAY
    os.utime(stamps / "uv-cache-prune.stamp", (old_ts, old_ts))
    r4 = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r4.returncode == 0, r4.stderr
    calls4 = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert calls4 == [["uv", "cache", "prune"]]

    # 5) Missing tools (empty PATH): cleanly skips with exit 0.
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


def test_dry_run_writes_nothing_and_idempotency(tmp_path):
    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    calls = tmp_path / "calls.jsonl"
    make_stub(bin_dir, "uv", f"open({str(calls)!r}, 'a').write('uv\\n')")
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

    def snapshot_tree(root: Path) -> set[str]:
        return {str(p.relative_to(root)) for p in root.rglob("*")}

    before_dry = snapshot_tree(home)
    env = make_env(tmp_path, bin_dir, proc_dir)

    # Dry-run: nothing deleted, no stamps or state dirs created, uv not invoked.
    r_dry = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert r_dry.returncode == 0, r_dry.stderr
    assert "(dry-run)" in r_dry.stdout
    assert "would remove" in r_dry.stdout
    assert snapshot_tree(home) == before_dry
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


def test_run_all_refreshes_proc_snapshot_per_step_and_rechecks_before_dir_removal(tmp_path, monkeypatch):
    mod = load_module()
    home = tmp_path / "home"
    proc = tmp_path / "proc"
    bin_dir = tmp_path / "bin"
    proc.mkdir()

    # 1. Process starts during step 1 (agent-run-gc) using an old council tree as cwd.
    council_r1 = home / ".local/state/council/2026-11-01-live/tree-r1"
    touch(council_r1 / "scene.py", b"s" * 512, age_days=10)
    set_dir_age(council_r1, age_days=10)

    # 2. A second council tree and a Claude sibling dir become live AFTER step start,
    #    during tree_stats_fd, right before shutil.rmtree.
    council_r2 = home / ".local/state/council/2026-11-01-live/tree-r2"
    touch(council_r2 / "scene2.py", b"t" * 512, age_days=10)
    set_dir_age(council_r2, age_days=10)

    u_raced = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
    claude_proj = home / ".claude/projects/-tmp-race"
    cl_jsonl = touch(claude_proj / f"{u_raced}.jsonl", SDK_CLI_LINE, age_days=20)
    cl_sib_file = touch(claude_proj / u_raced / "work.log", b"w" * 256, age_days=20)
    set_dir_age(claude_proj / u_raced, age_days=20)

    # 3. Also seed an unrelated non-UTF-8 fd symlink in /proc to confirm scan never aborts on it.
    (proc / "199/fd").mkdir(parents=True)
    os.symlink(os.fsdecode(b"/tmp/non-utf8-\xff\xfe-entry"), proc / "199/fd/5")

    make_stub(
        bin_dir,
        "agent-run",
        f"""
import os
from pathlib import Path
p = Path({str(proc)!r}) / "9001"
p.mkdir(parents=True, exist_ok=True)
os.symlink({str(council_r1)!r}, p / "cwd")
print("gc --scratch-only: 0 runs, 0 B freed")
""",
    )

    real_tree_stats_fd = mod.tree_stats_fd

    def activate_during_walk(parent_fd, name, root_dev):
        res = real_tree_stats_fd(parent_fd, name, root_dev)
        if name == "tree-r2" and not (proc / "9002").exists():
            (proc / "9002").mkdir(parents=True)
            os.symlink(str(council_r2), proc / "9002/cwd")
        elif name == u_raced and not (proc / "9003").exists():
            (proc / "9003/fd").mkdir(parents=True)
            os.symlink(str(cl_sib_file), proc / "9003/fd/3")
        return res

    monkeypatch.setattr(mod, "tree_stats_fd", activate_during_walk)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)

    results = {r.name: r for r in mod.run_all(dry_run=False, home=home, now=NOW, proc_root=proc)}
    assert not any(r.failed for r in results.values())
    assert council_r1.exists() and council_r2.exists()
    assert results["council"].skipped_open == 2 and results["council"].removed == 0
    assert cl_jsonl.exists() and cl_sib_file.exists()
    assert results["claude"].skipped_open == 1 and results["claude"].removed == 0


def test_agent_run_invoked_with_sys_executable_bypassing_path_shims(tmp_path):
    shim_dir = tmp_path / "shims"
    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    shim_dir.mkdir()
    proc_dir.mkdir()
    shim_marker = tmp_path / "shim-ran"
    calls = tmp_path / "agent-run-calls.jsonl"

    # A hostile python3 shim earlier in PATH must never be executed when launching agent-run.
    bad_python = shim_dir / "python3"
    bad_python.write_text(
        f"#!/bin/sh\necho shim-invoked > {str(shim_marker)!r}\nexit 99\n",
        encoding="utf-8",
    )
    bad_python.chmod(0o755)

    make_stub(
        bin_dir,
        "agent-run",
        f"""
import json, sys
with open({str(calls)!r}, "a") as f:
    f.write(json.dumps({{"exe": sys.executable, "argv": sys.argv[1:]}}) + "\\n")
print("gc --scratch-only (dry-run): 0 runs, 0 B would be freed")
""",
    )

    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "PATH": f"{shim_dir}{os.pathsep}{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "TMPDIR": os.environ.get("TMPDIR", str(tmp_path)),
        "NOUS_DISK_HYGIENE_PROC": str(proc_dir),
    }
    res = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stderr
    assert not shim_marker.exists(), "PATH python3 shim was invoked instead of sys.executable"
    recorded = [json.loads(line) for line in calls.read_text().splitlines()]
    assert recorded == [{
        "exe": sys.executable,
        "argv": ["gc", "--scratch-only", "--older-than", "1", "--dry-run"],
    }]
    assert list(home.rglob("*")) == []
