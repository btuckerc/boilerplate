"""Unit tests for utils/nous/memory-guard/nous-tmp-clean using temp dirs and stubs."""

import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest


SCRIPT_PATH = Path(__file__).resolve().parents[3] / "utils/nous/memory-guard/nous-tmp-clean"


def load_module():
    loader = importlib.machinery.SourceFileLoader("nous_tmp_clean", str(SCRIPT_PATH))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


def write_meminfo(path: Path, *, avail_kb: int = 80_000_000, total_kb: int = 100_000_000) -> Path:
    path.write_text(f"MemTotal:       {total_kb} kB\nMemAvailable:   {avail_kb} kB\n", encoding="utf-8")
    return path


def make_fake_statvfs(used_fraction: float):
    total = 1000
    used = int(round(total * used_fraction))
    avail = total - used
    return lambda _path: SimpleNamespace(f_blocks=total, f_bfree=avail, f_bavail=avail)


def add_proc_ref(proc_dir: Path, pid: int, *, cwd=None, fds=None, cmdline=None, environ=None):
    pdir = proc_dir / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    if cwd is not None:
        os.symlink(str(cwd), pdir / "cwd")
    if fds:
        fd_dir = pdir / "fd"
        fd_dir.mkdir(exist_ok=True)
        for fd_num, target in fds.items():
            os.symlink(str(target), fd_dir / str(fd_num))
    if cmdline is not None:
        (pdir / "cmdline").write_bytes(b"\0".join(s.encode() for s in cmdline) + b"\0")
    if environ is not None:
        (pdir / "environ").write_bytes(b"\0".join(s.encode() for s in environ) + b"\0")


def touch_tree(path: Path, ts: float):
    for root, dirs, files in os.walk(path):
        for name in files:
            os.utime(os.path.join(root, name), (ts, ts), follow_symlinks=False)
        os.utime(root, (ts, ts), follow_symlinks=False)


def test_docstring_reflects_ext4_not_tmpfs():
    text = SCRIPT_PATH.read_text(encoding="utf-8")
    assert "RAM-backed /tmp" not in text
    assert "/tmp is tmpfs" not in text
    assert "ext4 on /" in text


def test_claude_container_descends_and_isolates_sessions(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.50))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")

    uid = os.getuid()
    proj_a = fake_tmp / f"claude-{uid}" / "-home-tux-hearth"
    proj_b = fake_tmp / f"claude-{uid}" / "-home-tux-other"

    sess_live = proj_a / "sess-live"
    sess_old = proj_a / "sess-old"
    sess_young = proj_a / "sess-young"
    sess_other_old = proj_b / "sess-other-old"

    for d in (sess_live, sess_old, sess_young, sess_other_old):
        (d / "tasks").mkdir(parents=True)
        (d / "tasks" / "out.log").write_bytes(b"x" * 4096)

    # One live session fd + a depth-1 container reference in argv must NOT pin sibling old sessions.
    add_proc_ref(fake_proc, 1001, fds={3: sess_live / "tasks" / "out.log"})
    add_proc_ref(fake_proc, 1002, cmdline=["ls", str(fake_tmp / f"claude-{uid}")])

    now = os.lstat(sess_old).st_ctime + 15 * 3600
    touch_tree(sess_young, now - 1 * 3600)

    # Dry run reports removals without modifying disk.
    dry_out = io.StringIO()
    removed, freed = mod.clean(
        dry_run=True,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=dry_out,
    )
    assert removed == 2
    assert freed > 0
    assert sess_old.exists() and sess_other_old.exists()
    assert "(dry run)" in dry_out.getvalue()

    # Real run removes only idle, unreferenced sessions.
    out = io.StringIO()
    removed, freed = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=out,
    )
    assert removed == 2
    assert freed > 0
    assert not sess_old.exists()
    assert not sess_other_old.exists()
    assert sess_live.exists()
    assert sess_young.exists()
    assert (fake_tmp / f"claude-{uid}").exists()

    # Second run is idempotent.
    removed2, freed2 = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert (removed2, freed2) == (0, 0)


def test_claude_project_cwd_pins_only_that_project(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")

    uid = os.getuid()
    pinned_proj = fake_tmp / f"claude-{uid}" / "-pinned"
    other_proj = fake_tmp / f"claude-{uid}" / "-other"
    (pinned_proj / "s1").mkdir(parents=True)
    (other_proj / "s2").mkdir(parents=True)
    (pinned_proj / "s1" / "f").write_text("a")
    (other_proj / "s2" / "f").write_text("b")

    add_proc_ref(fake_proc, 2001, cwd=pinned_proj)
    now = os.lstat(other_proj / "s2").st_ctime + 15 * 3600

    removed, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 1
    assert (pinned_proj / "s1").exists()
    assert not (other_proj / "s2").exists()


def test_pytest_container_preserves_current_target_and_live_run(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")

    uid = os.getuid()
    pt1 = fake_tmp / "pytest-of-tux"
    for n in (0, 1, 2):
        (pt1 / f"pytest-{n}").mkdir(parents=True)
        (pt1 / f"pytest-{n}" / "data").write_bytes(b"z" * 4096)
    os.symlink("pytest-2", pt1 / "pytest-current")
    (pt1 / "keep.lock").write_text("lock")

    # Also test absolute pytest-current target in a second container.
    pt2 = fake_tmp / "pytest-of-other"
    for n in (4, 5):
        (pt2 / f"pytest-{n}").mkdir(parents=True)
        (pt2 / f"pytest-{n}" / "data").write_bytes(b"z" * 4096)
    os.symlink(str(pt2 / "pytest-5"), pt2 / "pytest-current")

    add_proc_ref(fake_proc, 3001, cwd=pt1 / "pytest-1")
    now = os.lstat(pt1 / "pytest-0").st_ctime + 15 * 3600

    removed, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 2
    assert not (pt1 / "pytest-0").exists()
    assert not (pt2 / "pytest-4").exists()
    assert (pt1 / "pytest-1").exists()
    assert (pt1 / "pytest-2").exists()
    assert (pt1 / "pytest-current").is_symlink()
    assert (pt1 / "keep.lock").exists()
    assert (pt2 / "pytest-5").exists()
    assert (pt2 / "pytest-current").is_symlink()


def test_high_disk_triggers_short_idle_threshold(tmp_path, monkeypatch):
    mod = load_module()
    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo", avail_kb=80_000_000, total_kb=100_000_000)

    uid = os.getuid()
    three_h = fake_tmp / "scratch-3h"
    one_h = fake_tmp / "scratch-1h"
    three_h.mkdir()
    one_h.mkdir()
    (three_h / "a").write_bytes(b"a" * 4096)
    (one_h / "b").write_bytes(b"b" * 4096)

    now = os.lstat(three_h).st_ctime + 3 * 3600
    touch_tree(one_h, now - 1 * 3600)

    # At 84% full, normal 12h threshold applies -> 3h entry kept.
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.84))
    out_normal = io.StringIO()
    removed, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=out_normal,
    )
    assert removed == 0
    assert "normal threshold 12 h" in out_normal.getvalue()
    assert three_h.exists()

    # At 85% full, short 2h threshold applies -> 3h entry removed, 1h kept.
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.85))
    out_high = io.StringIO()
    removed, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=out_high,
    )
    assert removed == 1
    assert "high-disk(85%) threshold 2 h" in out_high.getvalue()
    assert not three_h.exists()
    assert one_h.exists()


def test_safety_checks_sockets_fifos_symlinks_prefixes_and_owner(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    external = tmp_path / "outside"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    external.mkdir()
    (external / "precious.txt").write_text("keep me")

    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    # Skip prefixes stay untouched.
    for prefix_dir in (".hidden", "tmux-1000", "ssh-agent", "systemd-private-x", "snap-private-tmp"):
        (fake_tmp / prefix_dir).mkdir()

    # Session containing a unix socket stays untouched.
    claude_proj = fake_tmp / f"claude-{uid}" / "-proj"
    sock_sess = claude_proj / "sess-sock"
    sock_sess.mkdir(parents=True)
    # Keep socket path short enough for AF_UNIX sun_path limit.
    sock_path = sock_sess / "s"
    if len(str(sock_path)) < 100:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(str(sock_path))
        s.close()
    else:
        os.mkfifo(sock_path)

    # Pytest run containing a FIFO stays untouched.
    pt = fake_tmp / "pytest-of-tux"
    fifo_run = pt / "pytest-9"
    fifo_run.mkdir(parents=True)
    os.mkfifo(fifo_run / "pipe")

    # Symlink project dir must never be descended into.
    os.symlink(external, fake_tmp / f"claude-{uid}" / "symlink-proj")

    # Symlink session dir only unlinks the symlink, never deletes external target.
    sess_link = claude_proj / "sess-link"
    os.symlink(external, sess_link)

    # Directory containing a symlink pointing outside deletes dir without following symlink.
    dir_with_link = fake_tmp / "dir-with-ext-link"
    dir_with_link.mkdir()
    os.symlink(external, dir_with_link / "escape")

    now = os.lstat(dir_with_link).st_ctime + 15 * 3600

    # Wrong owner UID removes nothing.
    removed_wrong_uid, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid + 1,
        now=now,
        out=io.StringIO(),
    )
    assert removed_wrong_uid == 0

    # Matching owner UID removes only safe entries and never touches external target.
    removed, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 2  # sess-link (symlink itself) + dir_with_link
    assert not sess_link.is_symlink()
    assert not dir_with_link.exists()
    assert (external / "precious.txt").read_text() == "keep me"
    assert sock_sess.exists()
    assert fifo_run.exists()
    assert (fake_tmp / f"claude-{uid}" / "symlink-proj").is_symlink()
    for prefix_dir in (".hidden", "tmux-1000", "ssh-agent", "systemd-private-x", "snap-private-tmp"):
        assert (fake_tmp / prefix_dir).exists()


def test_foreign_device_tree_is_skipped(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    foreign = fake_tmp / "has-bind-mount"
    mount_sub = foreign / "mounted"
    mount_sub.mkdir(parents=True)
    (mount_sub / "data").write_text("important")

    real_lstat = os.lstat

    def fake_lstat(path):
        st = real_lstat(path)
        if os.path.normpath(str(path)) == os.path.normpath(str(mount_sub)):
            return SimpleNamespace(
                st_mode=st.st_mode,
                st_dev=st.st_dev + 999,
                st_uid=st.st_uid,
                st_mtime=st.st_mtime,
                st_ctime=st.st_ctime,
                st_blocks=st.st_blocks,
            )
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)
    now = real_lstat(foreign).st_ctime + 15 * 3600

    removed, _ = mod.clean(
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 0
    assert (mount_sub / "data").exists()


def test_cli_dry_run_invocation():
    import subprocess
    res = subprocess.run([str(SCRIPT_PATH), "--dry-run"], capture_output=True, text=True, check=True)
    assert "(dry run)" in res.stdout

