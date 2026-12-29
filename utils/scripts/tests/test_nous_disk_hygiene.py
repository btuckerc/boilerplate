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


def test_shebang_is_system_python3_and_removed_steps_are_absent(tmp_path, monkeypatch):
    assert SCRIPT.read_text(encoding="utf-8").splitlines()[0] == "#!/usr/bin/python3"
    mod = load_module()
    for removed_attr in (
        "step_agy",
        "collect_expired_agy_uuids",
        "AGY_MAX_AGE_DAYS",
        "step_go_cache",
        "GO_CACHE_LIMIT_BYTES",
        "step_mise_prune",
        "step_omp",
        "OMP_MAX_AGE_DAYS",
        "step_codex",
        "CODEX_MAX_AGE_DAYS",
        "CODEX_KEEP_NEWEST",
        "step_claude",
        "CLAUDE_MAX_AGE_DAYS",
        "is_headless_claude_project",
        "is_claude_sdk_cli_transcript",
        "UUID_RE",
    ):
        assert not hasattr(mod, removed_attr), f"removed symbol still present: {removed_attr}"

    # Harness transcripts under ~/.omp, ~/.codex/sessions, ~/.claude/projects are never touched.
    home = tmp_path / "home"
    proc = tmp_path / "proc"
    empty_bin = tmp_path / "empty_bin"
    proc.mkdir()
    empty_bin.mkdir()
    omp_old = touch(home / ".omp/agent/sessions/p/old.jsonl", b"a" * 512, age_days=90)
    omp_blob = touch(home / ".omp/agent/blobs/aa/bb", b"b" * 512, age_days=90)
    codex_old = touch(home / ".codex/sessions/2026/01/01/rollout-old.jsonl", b"c" * 512, age_days=90)
    claude_old = touch(
        home / ".claude/projects/-tmp-headless/11111111-1111-4111-8111-111111111111.jsonl",
        b'{"entrypoint":"sdk-cli"}\n',
        age_days=90,
    )
    monkeypatch.setenv("PATH", str(empty_bin))
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    results = mod.run_all(dry_run=False, home=home, now=NOW, proc_root=proc)
    assert [r.name for r in results] == [
        "agent-run-gc", "council", "builds", "scratch-builds", "blood", "redapp-releases", "tool-versions", "uv-cache"]
    assert omp_old.exists() and omp_blob.exists() and codex_old.exists() and claude_old.exists()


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
    council_bytes = 1024**2  # 1.00 MiB
    old_tree = home / ".local/state/council/2026-10-01-summary/tree-r1"
    touch(old_tree / "blob.bin", b"x" * council_bytes, age_days=10, now=time.time())
    set_dir_age(old_tree, age_days=10, now=time.time())
    expected_total = mod.fmt_bytes(gc_bytes + council_bytes)
    assert expected_total == "21.00 MiB"

    env = make_env(tmp_path, bin_dir, proc_dir)
    res_dry = subprocess.run([sys.executable, str(SCRIPT), "--dry-run"], env=env, capture_output=True, text=True)
    assert res_dry.returncode == 0, res_dry.stderr
    assert f"[summary] 2 item(s), freed {expected_total} (dry-run)" in res_dry.stdout

    res_real = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert res_real.returncode == 0, res_real.stderr
    assert f"[summary] 2 item(s), freed {expected_total}" in res_real.stdout


def test_fd_relative_removals_and_swapped_parent_protection(tmp_path, monkeypatch):
    mod = load_module()
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    outside_secret = touch(outside / "tree-r1/secret.txt", b"keep-outside", age_days=60)
    in_use = mod.InUseIndex(set())

    council_dir = home / ".local/state/council"
    council_tree = council_dir / "2026-11-01-fd/tree-r1"
    touch(council_tree / "f.py", b"d" * 100, age_days=10)
    set_dir_age(council_tree, age_days=10)

    # A council run directory that is a symlink pointing outside must never be descended into.
    (council_dir / "2026-11-02-symlink-run").symlink_to(outside)

    rmtree_fds: list[tuple[str, object]] = []
    real_rmtree = shutil.rmtree

    def spy_rmtree(path, *args, **kwargs):
        rmtree_fds.append((str(path), kwargs.get("dir_fd")))
        return real_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(shutil, "rmtree", spy_rmtree)

    assert mod.step_council(council_dir, NOW, in_use, dry_run=False).removed == 1
    assert not council_tree.exists()
    assert outside_secret.exists() and outside_secret.read_bytes() == b"keep-outside"
    assert rmtree_fds and all(isinstance(fd, int) for _, fd in rmtree_fds)


def test_symlinked_roots_are_never_traversed(tmp_path):
    mod = load_module()
    home = tmp_path / "home"
    outside = tmp_path / "outside"
    tree_target = outside / "2026-01-01-run/tree-r1"
    touch(tree_target / "a.txt", b"y" * 100, age_days=90)
    set_dir_age(tree_target, age_days=90)

    (home / ".local/state").mkdir(parents=True)
    (home / ".local/state/council").symlink_to(outside)

    in_use = mod.InUseIndex(set())
    assert mod.step_council(home / ".local/state/council", NOW, in_use, dry_run=False).removed == 0
    assert tree_target.exists()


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

    tree_open_cwd = home / ".local/state/council/2026-11-01-x/tree-r1"
    touch(tree_open_cwd / "sub/file.py", b"3" * 300, age_days=10)
    set_dir_age(tree_open_cwd, age_days=10)
    tree_open_fd = home / ".local/state/council/2026-11-01-x/tree-r2"
    open_file = touch(tree_open_fd / "sub/open.log", b"4" * 300, age_days=10)
    set_dir_age(tree_open_fd, age_days=10)
    tree_free = home / ".local/state/council/2026-11-01-x/tree-r3"
    touch(tree_free / "a.py", b"5" * 400, age_days=10)
    set_dir_age(tree_free, age_days=10)

    # Populate fake /proc entries pointing to open files and cwds.
    (proc / "101").mkdir(parents=True)
    (proc / "101/cwd").symlink_to(tree_open_cwd / "sub")
    (proc / "102/fd").mkdir(parents=True)
    (proc / "102/fd/4").symlink_to(open_file)

    in_use = mod.InUseIndex.scan(proc)

    r_council = mod.step_council(home / ".local/state/council", NOW, in_use, dry_run=False)
    assert tree_open_cwd.exists() and tree_open_fd.exists() and not tree_free.exists()
    assert r_council.skipped_open == 2 and r_council.removed == 1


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
    # Even if go is on PATH, nous-disk-hygiene must never invoke it.
    for tool in ("uv", "go"):
        make_stub(bin_dir, tool, stub_body)

    home = tmp_path / "home"
    touch(home / ".cache/go-build/blob", b"g" * 4096, age_days=0, now=time.time())

    # 1) Failing uv does not write uv stamp; go is never called.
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
    touch(council_old / "f.txt", b"y" * 3072, age_days=10, now=now)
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

    # Real run: removes old council tree, leaves harness transcripts untouched, and logs freed bytes.
    r_real = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert r_real.returncode == 0, r_real.stderr
    assert omp_old.exists() and not council_old.exists()
    assert "3.00 KiB" in r_real.stdout

    # Second run immediately: idempotent (0 items, 0 B freed).
    r_again = subprocess.run([sys.executable, str(SCRIPT)], env=env, capture_output=True, text=True)
    assert r_again.returncode == 0, r_again.stderr
    assert "[summary] 0 item(s), freed 0 B" in r_again.stdout


def test_systemd_units_and_chezmoi_allowlist(tmp_path):
    service_text = SERVICE.read_text(encoding="utf-8")
    assert "Type=oneshot" in service_text
    assert "TimeoutStartSec=infinity" in service_text
    assert "ExecStart=%h/.local/bin/nous-disk-hygiene" in service_text
    assert "Nice=19" in service_text
    assert "IOSchedulingClass=idle" in service_text

    timer_text = TIMER.read_text(encoding="utf-8")
    assert "OnCalendar=" in timer_text
    assert "Persistent=true" in timer_text
    assert "RandomizedDelaySec=" in timer_text
    assert "WantedBy=timers.target" in timer_text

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

    # 2. A second council tree becomes live AFTER step start, during tree_stats_fd, right before shutil.rmtree.
    council_r2 = home / ".local/state/council/2026-11-01-live/tree-r2"
    touch(council_r2 / "scene2.py", b"t" * 512, age_days=10)
    set_dir_age(council_r2, age_days=10)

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
        return res

    monkeypatch.setattr(mod, "tree_stats_fd", activate_during_walk)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    monkeypatch.delenv("XDG_STATE_HOME", raising=False)
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)

    results = {r.name: r for r in mod.run_all(dry_run=False, home=home, now=NOW, proc_root=proc)}
    assert set(results) == {
        "agent-run-gc", "council", "builds", "scratch-builds", "blood", "redapp-releases", "tool-versions", "uv-cache"}
    assert not any(r.failed for r in results.values())
    assert council_r1.exists() and council_r2.exists()
    assert results["council"].skipped_open == 2 and results["council"].removed == 0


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


def test_council_proc_scan_protects_exe_and_maps(tmp_path, monkeypatch):
    mod = load_module()
    home = tmp_path / "home"
    proc = tmp_path / "proc"
    council = home / ".local/state/council"
    run_dir = council / "2026-11-01-render"

    tree_exe = run_dir / "tree-r1"
    renderer = touch(tree_exe / "bin/renderer", b"e" * 512, age_days=10)
    set_dir_age(tree_exe, age_days=10)

    tree_maps = run_dir / "tree-r2"
    lib_file = touch(tree_maps / "lib/my lib.so", b"m" * 512, age_days=10)
    set_dir_age(tree_maps, age_days=10)

    tree_late_exe = run_dir / "tree-r3"
    late_bin = touch(tree_late_exe / "bin/late-runner", b"l" * 512, age_days=10)
    set_dir_age(tree_late_exe, age_days=10)

    tree_free = run_dir / "tree-r4"
    touch(tree_free / "unused.txt", b"u" * 512, age_days=10)
    set_dir_age(tree_free, age_days=10)

    # Process 201 runs renderer from tree-r1 with cwd/fds outside the export: only /proc/201/exe points in.
    (proc / "201").mkdir(parents=True)
    (proc / "201/cwd").symlink_to(tmp_path)
    (proc / "201/exe").symlink_to(renderer)

    # Process 202 maps a library from tree-r2 (path with spaces); deleted mapping in tree-r4 must NOT pin tree-r4.
    (proc / "202").mkdir(parents=True)
    (proc / "202/cwd").symlink_to(tmp_path)
    (proc / "202/maps").write_text(
        f"7f000000-7f001000 r-xp 00000000 fd:01 12345   {lib_file}\n"
        f"7f002000-7f003000 r--p 00000000 fd:01 12346   {tree_free / 'unused.txt'} (deleted)\n"
        "7f004000-7f005000 rw-p 00000000 00:00 0       [heap]\n",
        encoding="utf-8",
    )

    # Verify both InUseIndex.scan and fresh paths_in_use_in_proc detect exe and maps.
    in_use = mod.InUseIndex.scan(proc)
    assert in_use.is_in_use(tree_exe) is True
    assert in_use.is_in_use(tree_maps) is True
    assert in_use.is_in_use(tree_late_exe) is False
    assert in_use.is_in_use(tree_free) is False
    assert mod.paths_in_use_in_proc((tree_exe,), proc) is True
    assert mod.paths_in_use_in_proc((tree_maps,), proc) is True
    assert mod.paths_in_use_in_proc((tree_free,), proc) is False

    # Process 203 launches from tree-r3 AFTER scan(), during tree_stats_fd, right before shutil.rmtree.
    real_tree_stats_fd = mod.tree_stats_fd

    def activate_late_exe(parent_fd, name, root_dev):
        res = real_tree_stats_fd(parent_fd, name, root_dev)
        if name == "tree-r3" and not (proc / "203").exists():
            (proc / "203").mkdir(parents=True)
            (proc / "203/exe").symlink_to(late_bin)
        return res

    monkeypatch.setattr(mod, "tree_stats_fd", activate_late_exe)

    res = mod.step_council(council, NOW, in_use, dry_run=False)
    assert not res.failed
    assert res.skipped_open == 3
    assert res.removed == 1
    assert tree_exe.exists()
    assert tree_maps.exists()
    assert tree_late_exe.exists()
    assert not tree_free.exists()


def test_agent_run_gc_runs_without_short_timeout(tmp_path, monkeypatch):
    mod = load_module()
    assert mod.AGENT_RUN_GC_TIMEOUT_SEC is None

    bin_dir = tmp_path / "bin"
    make_stub(bin_dir, "agent-run", 'print("gc --scratch-only: 0 runs, 0 B freed")')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin")

    seen_timeouts: list[object] = []
    real_run = subprocess.run

    def spy_run(*args, **kwargs):
        seen_timeouts.append(kwargs.get("timeout", "<omitted>"))
        return real_run(*args, **kwargs)

    monkeypatch.setattr(subprocess, "run", spy_run)
    res = mod.step_agent_run_gc(dry_run=False)
    assert not res.failed
    assert seen_timeouts == [None]


def test_uv_cache_lock_timeout_skips_without_stamp_and_exits_zero(tmp_path, monkeypatch):
    import fcntl

    mod = load_module()
    assert 0 < mod.UV_LOCK_TIMEOUT_SEC <= 120

    bin_dir = tmp_path / "bin"
    proc_dir = tmp_path / "proc"
    calls_log = tmp_path / "uv_calls.jsonl"
    make_stub(
        bin_dir,
        "uv",
        f"""
import json, os, sys
with open({str(calls_log)!r}, "a") as f:
    f.write(json.dumps({{"argv": sys.argv[1:], "timeout": os.environ.get("UV_LOCK_TIMEOUT")}}) + "\\n")
mode = os.environ.get("UV_MODE", "ok")
if mode == "lock_single":
    print("Cache is currently in-use, waiting for other uv processes to finish (use `--force` to override)", file=sys.stderr)
    print("error: Timeout (60s) when waiting for lock on `/home/tux/.cache/uv` at `.cache/uv/.lock`, is another uv process running? You can set `UV_LOCK_TIMEOUT` to increase the timeout.", file=sys.stderr)
    sys.exit(2)
if mode == "lock_wrapped":
    print("Cache is currently in-use, waiting for other uv processes to finish (use `--force` to override)", file=sys.stderr)
    print("error: Timeout (60s) when waiting for lock on\\n       `/home/tux/.cache/uv`\\n       at\\n       `/home/tux/.cache/uv/.lock`,\\n       is another uv process running? You can set `UV_LOCK_TIMEOUT` to increase\\n       the timeout.", file=sys.stderr)
    sys.exit(2)
if mode == "wait_then_real_error":
    print("Cache is currently in-use, waiting for other uv processes to finish (use `--force` to override)", file=sys.stderr)
    print("error: Failed to remove cache entry: Permission denied (os error 13)", file=sys.stderr)
    sys.exit(2)
if mode == "other_error":
    print("error: unexpected disk error", file=sys.stderr)
    sys.exit(2)
""",
    )

    home = tmp_path / "home"
    stamps = home / ".local/state/nous-disk-hygiene"
    stamp_file = stamps / "uv-cache-prune.stamp"

    # 1) Single-line lock timeout: UV_LOCK_TIMEOUT overridden to 60, skipped, no stamp, exit 0.
    env_lock = make_env(tmp_path, bin_dir, proc_dir, UV_MODE="lock_single", UV_LOCK_TIMEOUT="300")
    r_lock = subprocess.run([sys.executable, str(SCRIPT)], env=env_lock, capture_output=True, text=True)
    assert r_lock.returncode == 0, r_lock.stderr
    assert "[uv-cache] skipped (cache in use by another uv process)" in r_lock.stdout
    assert "failed:" not in r_lock.stdout
    assert r_lock.stderr == ""
    assert not stamp_file.exists()
    calls = [json.loads(line) for line in calls_log.read_text().splitlines()]
    assert calls == [{"argv": ["cache", "prune"], "timeout": str(mod.UV_LOCK_TIMEOUT_SEC)}]

    # 2) Wrapped multiline lock timeout (as emitted by uv on long paths): also skipped, no stamp, exit 0.
    calls_log.unlink()
    env_wrap = make_env(tmp_path, bin_dir, proc_dir, UV_MODE="lock_wrapped")
    r_wrap = subprocess.run([sys.executable, str(SCRIPT)], env=env_wrap, capture_output=True, text=True)
    assert r_wrap.returncode == 0, r_wrap.stderr
    assert "[uv-cache] skipped (cache in use by another uv process)" in r_wrap.stdout
    assert "failed:" not in r_wrap.stdout
    assert not stamp_file.exists()

    # 3) Waiting message followed by an unrelated error must stay a real failure (rc=1, no stamp).
    env_real = make_env(tmp_path, bin_dir, proc_dir, UV_MODE="wait_then_real_error")
    r_real = subprocess.run([sys.executable, str(SCRIPT)], env=env_real, capture_output=True, text=True)
    assert r_real.returncode == 1
    assert "Permission denied" in r_real.stderr
    assert "failed: uv-cache" in r_real.stdout
    assert not stamp_file.exists()

    # 4) Generic non-lock error stays a failure (rc=1, no stamp).
    env_other = make_env(tmp_path, bin_dir, proc_dir, UV_MODE="other_error")
    r_other = subprocess.run([sys.executable, str(SCRIPT)], env=env_other, capture_output=True, text=True)
    assert r_other.returncode == 1
    assert "unexpected disk error" in r_other.stderr
    assert "failed: uv-cache" in r_other.stdout
    assert not stamp_file.exists()

    # 5) Next run after lock clears retries immediately (no stamp was written), succeeds, and writes stamp.
    calls_log.unlink()
    env_ok = make_env(tmp_path, bin_dir, proc_dir, UV_MODE="ok")
    r_ok = subprocess.run([sys.executable, str(SCRIPT)], env=env_ok, capture_output=True, text=True)
    assert r_ok.returncode == 0, r_ok.stderr
    assert stamp_file.exists()
    assert [json.loads(line)["argv"] for line in calls_log.read_text().splitlines()] == [["cache", "prune"]]

    # 6) End-to-end check against real uv if installed: flock on .lock triggers clean skip without stamp.
    real_uv = shutil.which("uv")
    if real_uv:
        real_home = tmp_path / "real_uv_home"
        real_cache = tmp_path / "real_uv_cache"
        real_stamps = tmp_path / "real_uv_stamps"
        real_home.mkdir()
        real_cache.mkdir()
        lock_file = real_cache / ".lock"
        monkeypatch.setattr(mod, "UV_LOCK_TIMEOUT_SEC", 1)
        monkeypatch.setenv("UV_CACHE_DIR", str(real_cache))
        with open(lock_file, "w") as lf:
            fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
            res = mod.step_uv_cache(real_home, tmp_path, real_stamps, NOW, dry_run=False)
        assert not res.failed
        assert res.note == "skipped (cache in use by another uv process)"
        assert not (real_stamps / "uv-cache-prune.stamp").exists()


def make_target(root: Path, name: str, age_days: float, tag: str = "CACHEDIR.TAG") -> Path:
    target = root / name
    touch(target / tag)
    for part in (".fingerprint", "incremental", "build", "deps"):
        touch(target / "debug" / part / "x", b"x" * 100)
    touch(target / "debug/kinfolio", b"program")
    touch(target / "debug/.cargo-lock", b"")
    set_dir_age(target, age_days)
    return target


def test_builds_clears_only_idle_cargo_output(tmp_path, capsys):
    mod = load_module()
    root = tmp_path / "builds"
    idle = make_target(root, "idle", 4)
    kept = [
        make_target(root, "recent", 2),
        make_target(root, "linked-part", 9),
        make_target(root, "next28-rollback-3208/target", 9),
        make_target(root, "not-cargo", 9, tag="notes.txt"),
        make_target(root, "checkout", 9),
        make_target(root, "wanted", 9),
        make_target(root, "building", 9),
        make_target(root, "open", 9),
        make_target(tmp_path, "outside", 9),
    ]
    (root / "checkout/.git").mkdir()
    touch(root / "wanted/.keep")
    (root / "link").symlink_to(tmp_path / "outside")
    touch(root / "loose.patch")
    (root / "linked-part/release").symlink_to(tmp_path / "outside/debug")
    lock_file = tmp_path / "release.lock"
    proc = tmp_path / "proc"
    (proc / "7/fd").mkdir(parents=True)
    (proc / "7/fd/3").symlink_to(root / "open/debug/deps/x")
    in_use = mod.InUseIndex.scan(proc)

    with open(root / "building/debug/.cargo-lock", "r+") as lock:
        mod.fcntl.flock(lock, mod.fcntl.LOCK_EX)
        dry = mod.step_builds("builds", [root], NOW - 3 * DAY, in_use, True, lock_file, set)
        assert (idle / "debug/deps/x").exists() and dry.removed == 4
        with open(lock_file, "w") as busy:
            mod.fcntl.flock(busy, mod.fcntl.LOCK_EX)
            held = mod.step_builds("builds", [root], NOW - 3 * DAY, in_use, False, lock_file, set)
            assert held.removed == 0 and "running" in held.note
        res = mod.step_builds("builds", [root], NOW - 3 * DAY, in_use, False, lock_file, set)

    assert not res.failed and res.removed == 4 and res.freed_bytes == 400 and res.skipped_open == 2
    assert sorted(p.name for p in (idle / "debug").iterdir()) == [".cargo-lock", "CLEARED.txt", "kinfolio"]
    for target in kept:
        assert (target / "debug/deps/x").exists(), target
    logged = capsys.readouterr().out
    assert "linked-part: release is a link" in logged


def test_builds_clears_untagged_copies_and_gives_shared_folders_a_day(tmp_path):
    mod = load_module()
    root = tmp_path / "builds"
    names = ("repo-target", "release-target", "product", "aside", "someone/next24b/target", "next22")
    old = [make_target(root, f"{name}", 1.5) for name in names]
    old.append(make_target(root, "copy", 0.2, tag=".rustc_info.json"))
    young = [make_target(root, "side", 0.5), make_target(root, "next23", 0.5)]

    res = mod.step_builds("builds", [root], NOW - 2 * 3600, mod.InUseIndex(set()), False,
                          tmp_path / "no-lock", set, NOW - DAY)
    assert not res.failed and res.removed == 4 * len(old)
    for target in old:
        assert not (target / "debug/deps").exists() and (target / "debug/kinfolio").exists(), target
    for target in young:
        assert (target / "debug/deps/x").exists(), target


def test_builds_list_only_removes_nothing(tmp_path, monkeypatch, capsys):
    mod = load_module()
    idle = make_target(tmp_path / "builds", "idle", 4)
    bin_dir, proc = tmp_path / "bin", tmp_path / "proc"
    make_stub(bin_dir, "agent-run", "")
    make_stub(bin_dir, "uv", "")
    for key, value in make_env(tmp_path, bin_dir, proc).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NOUS_DISK_HYGIENE_BUILDS", str(tmp_path / "builds"))
    monkeypatch.setenv("NOUS_DISK_HYGIENE_BUILDS_LIST_ONLY", "1")
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    results = {r.name: r for r in mod.run_all(home=tmp_path / "home", now=NOW, proc_root=proc)}
    assert results["builds"].removed == 4 and results["builds"].items[0].startswith("would remove")
    assert (idle / "debug/deps/x").exists()
    logged = capsys.readouterr().out
    assert "[builds] would remove 4" in logged and "[summary] 0 item(s)" in logged


def test_builds_does_nothing_without_a_configured_folder():
    mod = load_module()
    assert mod.step_builds("builds", [], NOW, mod.InUseIndex(set()), False, Path("/none"), set).removed == 0
    assert "NOUS_DISK_HYGIENE_BUILDS=/srv/models/.kinfolio-build" in SERVICE.read_text()


def test_scratch_builds_respects_links_waiting_jobs_and_running_work(tmp_path):
    mod = load_module()
    root = tmp_path / "scratch"
    idle = make_target(root, "a/b/target", 2)
    kept = {
        "recent": make_target(root, "recent/target", 0.5),
        "waiting": make_target(root, "shared", 2),
        "running": make_target(root, "running/target", 2),
        "building": make_target(root, "building", 2),
        "outside": make_target(tmp_path, "outside", 2),
    }
    waiting = tmp_path / "checkout"  # its target is a link to the shared folder
    waiting.mkdir()
    (waiting / "target").symlink_to(root / "shared")
    (root / "link").symlink_to(tmp_path / "outside")
    queue, proc = tmp_path / "queue", tmp_path / "proc"
    (queue / "away/wait").mkdir(parents=True)
    (queue / "away/wait/1").write_text(f"{waiting} -- node tests/x.cjs\nabc\n")
    (root / "running/tests").mkdir()
    (proc / "9").mkdir(parents=True)
    (proc / "9/cwd").symlink_to(root / "running/tests")

    (proc / "10").mkdir()
    (proc / "10/environ").write_bytes(b"A=1\0CARGO_TARGET_DIR=" + os.fsencode(root / "building") + b"\0")

    res = mod.step_builds("scratch-builds", [root], NOW - DAY, mod.InUseIndex.scan(proc), False,
                          tmp_path / "no-lock", lambda: mod.busy_targets(proc, queue))
    assert not res.failed and res.removed == 4 and res.skipped_open == 3
    assert not (idle / "debug/deps").exists() and (idle / "debug/kinfolio").exists()
    assert "cargo build" in (idle / "debug/CLEARED.txt").read_text()
    for name, target in kept.items():
        assert (target / "debug/deps/x").exists(), name


def test_unreadable_queue_clears_nothing(tmp_path, monkeypatch):
    mod = load_module()
    idle = make_target(tmp_path / "scratch", "target", 9)
    bin_dir, proc = tmp_path / "bin", tmp_path / "proc"
    make_stub(bin_dir, "agent-run", "")
    make_stub(bin_dir, "uv", "")
    for key, value in make_env(tmp_path, bin_dir, proc).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("NOUS_DISK_HYGIENE_SCRATCH", str(tmp_path / "scratch"))
    monkeypatch.setenv("NOUS_DISK_HYGIENE_QUEUE", str(tmp_path / "missing"))
    results = {r.name: r for r in mod.run_all(home=tmp_path / "home", now=NOW, proc_root=proc)}
    assert results["scratch-builds"].failed and (idle / "debug/deps/x").exists()


def test_blood_caps_each_cache_and_drops_only_idle_lab_stores(tmp_path, monkeypatch):
    mod, cache = load_module(), tmp_path / "cache"
    calls = tmp_path / "calls"
    make_stub(tmp_path / "bin", "blood",
              f"import os, sys; open({str(calls)!r}, 'a').write(os.environ['XDG_CACHE_HOME'] + ' ' + ' '.join(sys.argv[1:]) + '\\n')")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.path.dirname(sys.executable)}:/usr/bin:/bin")
    touch(cache / "blood/objs/a.o")
    touch(cache / "blood-lab-suite/pack-cache/blood/objs/a.o")
    for name, age in (("old-store", 15), ("new-store", 13), ("busy-store", 15)):
        touch(cache / "blood-lab" / name / "x", age_days=age)
        set_dir_age(cache / "blood-lab" / name, age)
    in_use = mod.InUseIndex({str(cache / "blood-lab/busy-store")})
    assert mod.step_blood(cache, NOW, in_use, True).removed == 1
    assert (cache / "blood-lab/old-store").exists()
    res = mod.step_blood(cache, NOW, in_use, False)
    assert (res.removed, res.skipped_open, res.failed) == (1, 1, False)
    assert sorted(p.name for p in (cache / "blood-lab").iterdir()) == ["busy-store", "new-store"]
    assert calls.read_text().splitlines()[2:] == [
        f"{cache} cache prune --max-gb 6", f"{cache}/blood-lab-suite/pack-cache cache prune --max-gb 2"]


def test_redapp_keeps_live_newest_and_todays_releases(tmp_path):
    mod, releases = load_module(), tmp_path / "releases"
    ages = {"web.live": 20, "web.a": 2, "web.b": 3, "web.c": 4, "web.d": 5, "web.e": 6, "web.f": 7, "notes": 30}
    for name, age in ages.items():
        touch(releases / name / "server.js")
        set_dir_age(releases / name, age)
    nothing = mod.InUseIndex(set())
    assert mod.step_redapp(releases, nothing, False, NOW).removed == 0  # No live release: touch nothing.
    (tmp_path / "current").symlink_to(releases / "web.live")
    assert mod.step_redapp(releases, nothing, False, NOW).removed == 1
    assert {p.name for p in releases.iterdir()} == set(ages) - {"web.f"}
    for name in ("web.x", "web.y", "web.z"):  # A burst of releases today pushes nothing out before a day passes.
        touch(releases / name / "server.js")
        set_dir_age(releases / name, 0.5)
    set_dir_age(releases / "web.c", 0.9)
    mod.step_redapp(releases, nothing, False, NOW)
    assert (releases / "web.c").exists() and (releases / "web.live").exists()


def test_tools_keep_the_newest_old_version_and_running_ones(tmp_path, monkeypatch):
    mod, installs = load_module(), tmp_path / "installs"
    calls = tmp_path / "calls"
    listing = {}
    for tool, versions in {"codex": {"0.9.0": 3, "0.10.0": 6, "0.8.0": 1, "0.10.0-alpha.1": 2}, "node": {"20.1.0": 90, "22.1.0": 9}}.items():
        listing[tool] = [dict(version=v, install_path=str(installs / tool / v)) for v in versions]
        for version, age in versions.items():
            touch(installs / tool / version / "bin")
            set_dir_age(installs / tool / version, age)
    make_stub(tmp_path / "bin", "mise", f"import sys\nif sys.argv[1] == 'ls': print({json.dumps(json.dumps(listing))})\n"
              f"else: open({str(calls)!r}, 'a').write(sys.argv[2] + '\\n')")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.path.dirname(sys.executable)}:/usr/bin:/bin")
    monkeypatch.setattr(mod, "running_paths", lambda: f"/usr/bin/x\n{installs}/codex/0.9.0/bin\n")
    assert mod.step_tools(tmp_path, True).removed == 1 and not calls.exists()
    res = mod.step_tools(tmp_path, False)
    assert (res.removed, res.skipped_open) == (1, 1)
    assert calls.read_text() == "codex@0.8.0\n"  # 0.10.0 is the way back, whenever it was installed.
    make_stub(tmp_path / "bin", "sudo", "raise SystemExit(1)")
    monkeypatch.undo()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:/usr/bin:/bin")
    with pytest.raises(OSError):
        mod.running_paths()
