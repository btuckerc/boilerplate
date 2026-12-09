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

    sess_live = proj_a / "11111111-1111-4111-8111-111111111111"
    sess_old = proj_a / "22222222-2222-4222-8222-222222222222"
    sess_young = proj_a / "33333333-3333-4333-8333-333333333333"
    sess_other_old = proj_b / "44444444-4444-4444-8444-444444444444"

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
    s1 = pinned_proj / "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    s2 = other_proj / "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
    s1.mkdir(parents=True)
    s2.mkdir(parents=True)
    (s1 / "f").write_text("a")
    (s2 / "f").write_text("b")

    add_proc_ref(fake_proc, 2001, cwd=pinned_proj)
    now = os.lstat(s2).st_ctime + 15 * 3600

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
    assert s1.exists()
    assert not s2.exists()


def test_claude_container_ignores_runtime_dirs_and_non_uuid_entries(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    external = tmp_path / "outside"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    external.mkdir()
    (external / "precious.txt").write_text("keep")
    mem = write_meminfo(tmp_path / "meminfo")

    uid = os.getuid()
    claude_root = fake_tmp / f"claude-{uid}"

    # Claude Code runtime dirs and loose files in claude-<uid>/ must never be touched,
    # even when their mtimes are days old or they contain UUID-named children.
    bundled_ver = claude_root / "bundled-skills" / "2.1.319"
    bundled_ver.mkdir(parents=True)
    (bundled_ver / "skill.md").write_text("extracted skill")
    bundled_uuid = claude_root / "bundled-skills" / "55555555-5555-4555-8555-555555555555"
    bundled_uuid.mkdir(parents=True)
    (bundled_uuid / "data").write_text("keep")

    edit_diff = claude_root / "bash-edit-diff" / "sub"
    edit_diff.mkdir(parents=True)
    (edit_diff / "diff.patch").write_text("diff")

    loose_in_container = claude_root / "runtime.lock"
    loose_in_container.write_text("lock")
    dash_loose_in_container = claude_root / "-loose-file"
    dash_loose_in_container.write_text("loose")
    dash_symlink_proj = claude_root / "-symlink-proj"
    os.symlink(external, dash_symlink_proj)

    # Inside a real "-<cwd>" project dir, only UUID session dirs are candidates.
    proj = claude_root / "-home-tux-hearth"
    valid_sess = proj / "caa8ae52-20fa-4b3f-88aa-ab56c3f34ad0"
    (valid_sess / "tasks").mkdir(parents=True)
    (valid_sess / "tasks" / "out.log").write_bytes(b"x" * 4096)

    non_uuid_dir = proj / "tasks"
    non_uuid_dir.mkdir(parents=True)
    (non_uuid_dir / "old.log").write_text("keep")

    almost_uuid_dir = proj / "caa8ae52-20fa-4b3f-88aa-ab56c3f34ad0-extra"
    almost_uuid_dir.mkdir(parents=True)
    (almost_uuid_dir / "data").write_text("keep")

    loose_in_proj = proj / "state.json"
    loose_in_proj.write_text("{}")

    uuid_named_file = proj / "66666666-6666-4666-8666-666666666666"
    uuid_named_file.write_text("not a dir")

    uuid_named_symlink = proj / "77777777-7777-4777-8777-777777777777"
    os.symlink(external, uuid_named_symlink)

    now = os.lstat(valid_sess).st_ctime + 72 * 3600

    removed, freed = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 1
    assert freed > 0
    assert not valid_sess.exists()

    # Everything else in claude-<uid>/ and inside the project dir stays untouched.
    assert (bundled_ver / "skill.md").exists()
    assert (bundled_uuid / "data").exists()
    assert (edit_diff / "diff.patch").exists()
    assert loose_in_container.exists()
    assert dash_loose_in_container.exists()
    assert dash_symlink_proj.is_symlink()
    assert (non_uuid_dir / "old.log").exists()
    assert (almost_uuid_dir / "data").exists()
    assert loose_in_proj.exists()
    assert uuid_named_file.exists()
    assert uuid_named_symlink.is_symlink()
    assert (external / "precious.txt").read_text() == "keep"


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
    sock_sess = claude_proj / "88888888-8888-4888-8888-888888888888"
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
    os.symlink(external, fake_tmp / f"claude-{uid}" / "-symlink-proj")

    # Symlink session entry in project dir is left untouched and never deletes external target.
    sess_link = claude_proj / "99999999-9999-4999-8999-999999999999"
    os.symlink(external, sess_link)

    # Top-level symlink only unlinks the symlink, never deletes external target.
    top_link = fake_tmp / "top-link"
    os.symlink(external, top_link)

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
    assert removed == 2  # top_link (symlink itself) + dir_with_link
    assert not top_link.is_symlink()
    assert not dir_with_link.exists()
    assert sess_link.is_symlink()
    assert (external / "precious.txt").read_text() == "keep me"
    assert sock_sess.exists()
    assert fifo_run.exists()
    assert (fake_tmp / f"claude-{uid}" / "-symlink-proj").is_symlink()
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


def test_pytest_run_with_dot_lock_is_skipped(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    pt = fake_tmp / "pytest-of-tux"
    locked = pt / "pytest-10"
    unlocked = pt / "pytest-11"
    locked.mkdir(parents=True)
    unlocked.mkdir(parents=True)
    (locked / ".lock").write_text("99999")
    (locked / "data").write_bytes(b"a" * 4096)
    (unlocked / "data").write_bytes(b"b" * 4096)

    now = os.lstat(locked).st_ctime + 24 * 3600

    # Dry run skips locked pytest-10 and would remove unlocked pytest-11.
    dry_removed, _ = mod.clean(
        dry_run=True,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert dry_removed == 1

    removed, _ = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 1
    assert locked.exists() and (locked / ".lock").exists()
    assert not unlocked.exists()


def test_fd_relative_removal_refuses_swapped_parent_and_uses_dir_fd(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    outside = tmp_path / "outside"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    outside.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    uuid_name = "11111111-2222-4333-8444-555555555555"
    (outside / uuid_name).mkdir()
    (outside / uuid_name / "precious.txt").write_text("keep")

    proj = fake_tmp / f"claude-{uid}" / "-swapped-proj"
    sess = proj / uuid_name
    sess.mkdir(parents=True)
    (sess / "tmp.log").write_bytes(b"x" * 4096)

    pt = fake_tmp / "pytest-of-tux"
    pt_run = pt / "pytest-3"
    pt_run.mkdir(parents=True)
    (pt_run / "tmp.log").write_bytes(b"y" * 4096)
    (outside / "pytest-3").mkdir()
    (outside / "pytest-3" / "precious.txt").write_text("keep-pytest")

    top_file = fake_tmp / "loose.txt"
    top_file.write_bytes(b"z" * 4096)

    ok_dir = fake_tmp / "valid-dir"
    ok_dir.mkdir()
    (ok_dir / "f").write_bytes(b"k" * 4096)

    # Swap both parent directories to symlinks pointing outside right before removal
    # (when the fresh /proc rescan runs after building the eligible list).
    real_refs = mod.referenced_paths
    real_rmtree = mod.shutil.rmtree
    real_unlink = os.unlink
    calls = []

    def swap_on_second_scan(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            real_rmtree(proj)
            os.symlink(outside, proj)
            real_rmtree(pt)
            os.symlink(outside, pt)
        return real_refs(*args, **kwargs)

    rmtree_dir_fds = []
    unlink_dir_fds = []

    def spy_rmtree(path, *args, **kwargs):
        rmtree_dir_fds.append((path, kwargs.get("dir_fd")))
        return real_rmtree(path, *args, **kwargs)

    def spy_unlink(path, *args, **kwargs):
        unlink_dir_fds.append((path, kwargs.get("dir_fd")))
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(mod, "referenced_paths", swap_on_second_scan)
    monkeypatch.setattr(mod.shutil, "rmtree", spy_rmtree)
    monkeypatch.setattr(os, "unlink", spy_unlink)

    now = os.lstat(ok_dir).st_ctime + 24 * 3600
    err = io.StringIO()
    removed, _ = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
        err=err,
    )
    assert len(calls) == 2
    assert removed == 2  # loose.txt and valid-dir removed; both swapped parents refused
    assert not top_file.exists()
    assert not ok_dir.exists()
    assert len(unlink_dir_fds) >= 1 and all(isinstance(fd, int) for _, fd in unlink_dir_fds)
    assert len(rmtree_dir_fds) == 1 and rmtree_dir_fds[0][0] == "valid-dir" and isinstance(rmtree_dir_fds[0][1], int)
    assert (outside / uuid_name / "precious.txt").read_text() == "keep"
    assert (outside / "pytest-3" / "precious.txt").read_text() == "keep-pytest"
    assert "skip " in err.getvalue()


def test_fresh_proc_rescan_skips_newly_referenced_candidate(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    cand_raced = fake_tmp / "raced-dir"
    cand_idle = fake_tmp / "idle-dir"
    cand_raced.mkdir()
    cand_idle.mkdir()
    (cand_raced / "a").write_bytes(b"a" * 4096)
    (cand_idle / "b").write_bytes(b"b" * 4096)

    real_refs = mod.referenced_paths
    calls = []

    def add_ref_before_second_scan(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            add_proc_ref(fake_proc, 4001, fds={3: cand_raced / "a"})
        return real_refs(*args, **kwargs)

    monkeypatch.setattr(mod, "referenced_paths", add_ref_before_second_scan)
    now = os.lstat(cand_idle).st_ctime + 24 * 3600

    removed, _ = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert len(calls) == 2
    assert removed == 1
    assert cand_raced.exists()
    assert not cand_idle.exists()


def test_cli_dry_run_invocation():
    import subprocess
    res = subprocess.run([str(SCRIPT_PATH), "--dry-run"], capture_output=True, text=True, check=True)
    assert "(dry run)" in res.stdout


def test_removal_binds_dev_ino_and_rechecks_tree_state(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    # 1. Replaced directory (different inode, same owner/dev) containing a socket/FIFO -> skipped.
    swapped = fake_tmp / "swapped"
    swapped.mkdir()
    (swapped / "old").write_bytes(b"a" * 4096)

    # 2. Same directory inode, but a FIFO/socket is created inside before removal -> skipped.
    mutated_sock = fake_tmp / "mutated-sock"
    mutated_sock.mkdir()
    (mutated_sock / "old").write_bytes(b"b" * 4096)

    # 3. Same directory inode, but a fresh file is written inside before removal -> skipped.
    mutated_fresh = fake_tmp / "mutated-fresh"
    mutated_fresh.mkdir()
    (mutated_fresh / "old").write_bytes(b"c" * 4096)

    # 4. Control directory remains untouched and idle -> removed.
    control = fake_tmp / "control"
    control.mkdir()
    (control / "old").write_bytes(b"d" * 4096)

    now = os.lstat(control).st_ctime + 24 * 3600
    real_refs = mod.referenced_paths
    calls = []
    parked = tmp_path / "parked-swapped"

    def race_before_removal(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            # Replace swapped with a brand-new same-owner, same-dev dir holding a FIFO.
            swapped.rename(parked)
            swapped.mkdir()
            os.mkfifo(swapped / "live.sock")
            touch_tree(swapped, now - 48 * 3600)

            # Mutate mutated_sock in place (same dev/ino) to add a FIFO with old timestamps.
            os.mkfifo(mutated_sock / "live.fifo")
            os.utime(mutated_sock / "live.fifo", (now - 48 * 3600, now - 48 * 3600), follow_symlinks=False)
            os.utime(mutated_sock, (now - 48 * 3600, now - 48 * 3600))

            # Mutate mutated_fresh in place (same dev/ino) with a fresh mtime.
            fresh_file = mutated_fresh / "fresh.txt"
            fresh_file.write_text("active")
            os.utime(fresh_file, (now - 60, now - 60))
        return real_refs(*args, **kwargs)

    monkeypatch.setattr(mod, "referenced_paths", race_before_removal)

    removed, _ = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert len(calls) == 2
    assert removed == 1
    assert not control.exists()
    assert (swapped / "live.sock").exists()
    assert (mutated_sock / "live.fifo").exists()
    assert (mutated_fresh / "fresh.txt").exists()


def test_nested_pytest_current_and_locked_pytest_run_are_unsafe(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    # Nested workspace containing pytest-of-tux/pytest-current -> pytest-42: entire tree is unsafe.
    ws_cur = fake_tmp / "test-workspace"
    pt_cur = ws_cur / "pytest-of-tux"
    (pt_cur / "pytest-42").mkdir(parents=True)
    (pt_cur / "pytest-42" / "data").write_bytes(b"a" * 4096)
    os.symlink("pytest-42", pt_cur / "pytest-current")

    # Nested workspace containing pytest-of-tux/pytest-9/.lock (no pytest-current): unsafe.
    ws_lock = fake_tmp / "test-workspace-locked"
    pt_lock = ws_lock / "pytest-of-tux" / "pytest-9"
    pt_lock.mkdir(parents=True)
    (pt_lock / ".lock").write_text("12345")
    (pt_lock / "data").write_bytes(b"b" * 4096)

    # Nested workspace containing pytest-of-tux/pytest-7 with NO pytest-current and NO .lock: safe to remove.
    ws_clean = fake_tmp / "test-workspace-clean"
    pt_clean = ws_clean / "pytest-of-tux" / "pytest-7"
    pt_clean.mkdir(parents=True)
    (pt_clean / "data").write_bytes(b"c" * 4096)

    # Nested workspace where .lock appears between scan and removal -> recheck catches it.
    ws_raced = fake_tmp / "test-workspace-raced"
    pt_raced = ws_raced / "pytest-of-tux" / "pytest-8"
    pt_raced.mkdir(parents=True)
    (pt_raced / "data").write_bytes(b"d" * 4096)

    now = os.lstat(ws_raced).st_ctime + 24 * 3600
    real_refs = mod.referenced_paths
    calls = []

    def plant_lock_before_removal(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            lock_file = pt_raced / ".lock"
            lock_file.write_text("54321")
            os.utime(lock_file, (now - 48 * 3600, now - 48 * 3600))
            os.utime(pt_raced, (now - 48 * 3600, now - 48 * 3600))
        return real_refs(*args, **kwargs)

    monkeypatch.setattr(mod, "referenced_paths", plant_lock_before_removal)

    removed, _ = mod.clean(
        dry_run=False,
        tmp_root=str(fake_tmp),
        disk_check_path=str(fake_tmp),
        proc_dir=str(fake_proc),
        meminfo_path=str(mem),
        owner_uid=uid,
        now=now,
        out=io.StringIO(),
    )
    assert removed == 1
    assert not ws_clean.exists()
    assert (pt_cur / "pytest-42" / "data").exists()
    assert (pt_cur / "pytest-current").is_symlink()
    assert (pt_lock / ".lock").exists()
    assert (pt_raced / ".lock").exists()


def test_non_utf8_maps_path_does_not_abort_sweep(tmp_path, monkeypatch):
    mod = load_module()
    monkeypatch.setattr(os, "statvfs", make_fake_statvfs(0.40))

    fake_tmp = tmp_path / "tmp"
    fake_proc = tmp_path / "proc"
    fake_tmp.mkdir()
    fake_proc.mkdir()
    mem = write_meminfo(tmp_path / "meminfo")
    uid = os.getuid()

    idle_dir = fake_tmp / "idle-clean"
    idle_dir.mkdir()
    (idle_dir / "f").write_bytes(b"a" * 4096)

    raw_name_bytes = b"mapped-\xff\xfe-dir"
    mapped_dir = os.path.join(str(fake_tmp), os.fsdecode(raw_name_bytes))
    os.mkdir(mapped_dir)
    mapped_file = os.path.join(mapped_dir, "buf.bin")
    with open(mapped_file, "wb") as f:
        f.write(b"m" * 4096)

    unmapped_raw = os.path.join(str(fake_tmp), os.fsdecode(b"orphan-\xff-file"))
    with open(unmapped_raw, "wb") as f:
        f.write(b"u" * 4096)

    pdir = fake_proc / "5001"
    pdir.mkdir()
    (pdir / "maps").write_bytes(
        b"7f000000-7f001000 r--p 00000000 08:01 1234 /var/tmp/unrelated-\xfe\xff.so\n"
        + b"7f001000-7f002000 rw-p 00000000 08:01 5678 "
        + os.fsencode(mapped_file)
        + b"\n"
    )

    now = os.lstat(idle_dir).st_ctime + 24 * 3600
    out = io.StringIO()
    removed, _ = mod.clean(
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
    assert not idle_dir.exists()
    assert not os.path.lexists(unmapped_raw)
    assert os.path.exists(mapped_file)
