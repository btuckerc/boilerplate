"""Unit tests for utils/nous/disk-guard drop-ins and install."""

import os
from pathlib import Path
import shutil
import subprocess

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
DISK_GUARD = REPO_ROOT / "utils/nous/disk-guard"
JOURNALD_DROPIN = DISK_GUARD / "journald.conf.d/99-nous-disk-guard.conf"
APT_DROPIN = DISK_GUARD / "apt.conf.d/90-nous-disk-guard.conf"
INSTALL_SCRIPT = DISK_GUARD / "install"
TMP_CLEAN_SCRIPT = REPO_ROOT / "utils/nous/memory-guard/nous-tmp-clean"
TMP_CLEAN_SERVICE = REPO_ROOT / "utils/nous/memory-guard/nous-tmp-clean.service"


def test_dropin_configs_and_apt_override(tmp_path):
    jtxt = JOURNALD_DROPIN.read_text(encoding="utf-8")
    assert "[Journal]" in jtxt
    assert "SystemMaxUse=1G" in jtxt
    assert "SystemKeepFree=10G" in jtxt
    assert "MaxRetentionSec=30day" in jtxt

    atxt = APT_DROPIN.read_text(encoding="utf-8")
    assert 'APT::Periodic::AutocleanInterval "7";' in atxt
    assert 'APT::Periodic::MaxAge "14";' in atxt
    assert 'APT::Periodic::MaxSize "300";' in atxt

    if shutil.which("apt-config"):
        parts = tmp_path / "apt.conf.d"
        parts.mkdir()
        (parts / "10periodic").write_text('APT::Periodic::AutocleanInterval "0";\n', encoding="utf-8")
        (parts / "20archive").write_text(
            'APT::Archives::MaxAge "30";\nAPT::Archives::MinAge "2";\nAPT::Archives::MaxSize "500";\n',
            encoding="utf-8",
        )
        shutil.copy2(APT_DROPIN, parts / APT_DROPIN.name)
        main_conf = tmp_path / "apt.conf"
        main_conf.write_text(
            f'Dir::Etc::main "/dev/null";\nDir::Etc::parts "{parts}";\n',
            encoding="utf-8",
        )
        res = subprocess.run(
            ["apt-config", "dump"],
            env=dict(os.environ, APT_CONFIG=str(main_conf)),
            capture_output=True,
            text=True,
            check=True,
        )
        assert 'APT::Periodic::AutocleanInterval "7";' in res.stdout
        assert 'APT::Periodic::MaxAge "14";' in res.stdout
        assert 'APT::Periodic::MaxSize "300";' in res.stdout


def test_install_dry_run_apply_and_idempotency(tmp_path):
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    cmd_log = tmp_path / "cmds.log"
    for tool in ("systemctl", "journalctl", "apt-get"):
        p = stub_bin / tool
        p.write_text(f'#!/usr/bin/env bash\necho "{tool} $*" >> "{cmd_log}"\n', encoding="utf-8")
        p.chmod(0o755)

    root = tmp_path / "root"
    root.mkdir()
    env = dict(
        os.environ,
        DISK_GUARD_ROOT=str(root),
        PATH=f"{stub_bin}{os.pathsep}{os.environ['PATH']}",
    )

    # Dry run prints actions and changes nothing; never mentions journalctl vacuum, apt-get clean, or nous-tmp-clean.
    dry = subprocess.run([str(INSTALL_SCRIPT), "--dry-run"], env=env, capture_output=True, text=True, check=True)
    assert "[dry-run] would run: install -D -m 0644" in dry.stdout
    assert "[dry-run] would run: systemctl restart systemd-journald" in dry.stdout
    assert "journalctl" not in dry.stdout
    assert "apt-get" not in dry.stdout
    assert "nous-tmp-clean" not in dry.stdout
    assert "summary: 2 to install, 0 unchanged; would restart systemd-journald (dry run)" in dry.stdout
    assert not (root / "etc").exists()
    assert not (root / "usr").exists()
    assert not cmd_log.exists()

    # Real install copies only the 2 drop-ins with expected modes and restarts systemd-journald.
    run1 = subprocess.run([str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True, check=True)
    assert "summary: 2 installed, 0 unchanged; restarted systemd-journald" in run1.stdout
    j_dst = root / "etc/systemd/journald.conf.d/99-nous-disk-guard.conf"
    a_dst = root / "etc/apt/apt.conf.d/90-nous-disk-guard.conf"
    assert j_dst.read_bytes() == JOURNALD_DROPIN.read_bytes()
    assert a_dst.read_bytes() == APT_DROPIN.read_bytes()
    assert not (root / "usr").exists()
    assert (j_dst.stat().st_mode & 0o777) == 0o644
    assert (a_dst.stat().st_mode & 0o777) == 0o644
    assert cmd_log.read_text(encoding="utf-8").splitlines() == [
        "systemctl restart systemd-journald",
    ]

    # Second run is idempotent on all installed files and reports truthful summary.
    run2 = subprocess.run([str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True, check=True)
    assert "summary: 0 installed, 2 unchanged; restarted systemd-journald" in run2.stdout
    assert cmd_log.read_text(encoding="utf-8").splitlines() == [
        "systemctl restart systemd-journald",
        "systemctl restart systemd-journald",
    ]


def test_nous_tmp_clean_docstring_and_service_reflect_ext4():
    txt = TMP_CLEAN_SCRIPT.read_text(encoding="utf-8")
    assert "RAM-backed /tmp" not in txt
    assert "/tmp is tmpfs" not in txt
    assert "tmpfs" not in txt
    assert "ext4 on /" in txt
    assert "tmp.mount" in txt
    svc = TMP_CLEAN_SERVICE.read_text(encoding="utf-8")
    assert "Description=Remove idle, unreferenced scratch from /tmp" in svc


def test_install_requires_root_for_real_root():
    if os.geteuid() == 0:
        pytest.skip("running as root")
    env = {k: v for k, v in os.environ.items() if k != "DISK_GUARD_ROOT"}
    res = subprocess.run([str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "root" in res.stderr.lower()
