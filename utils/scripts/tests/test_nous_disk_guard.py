"""Unit tests for utils/nous/disk-guard drop-ins, install, and relocate-once."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
DISK_GUARD = REPO_ROOT / "utils/nous/disk-guard"
JOURNALD_DROPIN = DISK_GUARD / "journald.conf.d/99-nous-disk-guard.conf"
APT_DROPIN = DISK_GUARD / "apt.conf.d/90-nous-disk-guard.conf"
INSTALL_SCRIPT = DISK_GUARD / "install"
RELOCATE_SCRIPT = DISK_GUARD / "relocate-once"
TMP_CLEAN_SCRIPT = REPO_ROOT / "utils/nous/memory-guard/nous-tmp-clean"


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

    # Dry run prints actions and changes nothing.
    dry = subprocess.run([str(INSTALL_SCRIPT), "--dry-run"], env=env, capture_output=True, text=True, check=True)
    assert "[dry-run] would run: install -D -m 0644" in dry.stdout
    assert "[dry-run] would run: systemctl restart systemd-journald" in dry.stdout
    assert "[dry-run] would run: journalctl --vacuum-size=1G" in dry.stdout
    assert "[dry-run] would run: apt-get clean" in dry.stdout
    assert not (root / "etc").exists()
    assert not (root / "usr").exists()
    assert not cmd_log.exists()

    # Real install copies all 3 files with expected modes and runs commands.
    run1 = subprocess.run([str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True, check=True)
    assert "summary: 3 installed, 0 unchanged" in run1.stdout
    j_dst = root / "etc/systemd/journald.conf.d/99-nous-disk-guard.conf"
    a_dst = root / "etc/apt/apt.conf.d/90-nous-disk-guard.conf"
    t_dst = root / "usr/local/sbin/nous-tmp-clean"
    assert j_dst.read_bytes() == JOURNALD_DROPIN.read_bytes()
    assert a_dst.read_bytes() == APT_DROPIN.read_bytes()
    assert t_dst.read_bytes() == TMP_CLEAN_SCRIPT.read_bytes()
    assert (j_dst.stat().st_mode & 0o777) == 0o644
    assert (a_dst.stat().st_mode & 0o777) == 0o644
    assert (t_dst.stat().st_mode & 0o777) == 0o755
    assert cmd_log.read_text(encoding="utf-8").splitlines() == [
        "systemctl restart systemd-journald",
        "journalctl --vacuum-size=1G",
        "apt-get clean",
    ]

    # Second run is idempotent on all installed files.
    run2 = subprocess.run([str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True, check=True)
    assert "summary: 0 installed, 3 unchanged" in run2.stdout


def test_install_requires_root_for_real_root():
    if os.geteuid() == 0:
        pytest.skip("running as root")
    env = {k: v for k, v in os.environ.items() if k != "DISK_GUARD_ROOT"}
    res = subprocess.run([str(INSTALL_SCRIPT)], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "root" in res.stderr.lower()


def setup_fake_home(tmp_path):
    home = tmp_path / "home"
    models = tmp_path / "srv_models"
    archive = tmp_path / "srv_workspaces" / "archive" / "2026-12-09"
    home.mkdir()
    models.mkdir()
    (tmp_path / "srv_workspaces").mkdir()

    # HF cache with relative blob symlink + sibling token credential that must stay put.
    hf_hub = home / ".cache/huggingface/hub"
    (hf_hub / "models--demo/blobs").mkdir(parents=True)
    (hf_hub / "models--demo/snapshots/rev1").mkdir(parents=True)
    (hf_hub / "models--demo/blobs/abc123").write_bytes(b"weights" * 512)
    os.symlink("../../blobs/abc123", hf_hub / "models--demo/snapshots/rev1/model.bin")
    (home / ".cache/huggingface/token").write_text("hf_secret_token\n", encoding="utf-8")

    # Stale one-off state dirs.
    for rel, content in [
        (".local/state/winstream/results/run.dat", b"winstream-data"),
        (".local/state/council/2026-12-04-catan-video-v4/renders/out.mp4", b"render"),
        (".local/state/council/2026-12-04-catan-video-v4/v5/clip.mp4", b"v5"),
        (".local/state/council/2026-12-04-catan-video-v4/v6/clip.mp4", b"v6"),
        (".local/state/council/2026-12-04-catan-video-v4/audio/vo.wav", b"audio"),
        (".local/state/council/2026-12-04-catan-video-v4/frames/f001.png", b"frame"),
    ]:
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    # Live state dirs that must stay untouched.
    for rel, content in [
        (".local/state/gsq-eval/scores.json", b'{"ok":true}'),
        (".local/state/omp-audit/report.txt", b"audit-line"),
    ]:
        p = home / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(content)

    # Non-media council files must stay untouched.
    council = home / ".local/state/council/2026-12-04-catan-video-v4"
    (council / "meta.json").write_text('{"keep": true}\n', encoding="utf-8")
    (council / "notes.md").write_text("# Keep notes\n", encoding="utf-8")

    env = dict(
        os.environ,
        HOME=str(home),
        DISK_GUARD_MODELS_ROOT=str(models),
        DISK_GUARD_ARCHIVE_ROOT=str(archive),
        DISK_GUARD_MODELS_RESERVE_GIB="0",
        DISK_GUARD_WORKSPACES_RESERVE_GIB="0",
    )
    env.pop("DISK_GUARD_RESERVE_GIB", None)
    return home, models, archive, env


def test_relocate_once_dry_run_default_apply_and_idempotency(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)

    # Default (no args) is dry-run and modifies nothing.
    dry = subprocess.run([str(RELOCATE_SCRIPT)], env=env, capture_output=True, text=True, check=True)
    assert "(dry run" in dry.stdout
    assert not (home / ".cache/huggingface/hub").is_symlink()
    assert not (models / "hf-cache").exists()
    assert not archive.exists()

    # --apply executes verified copies, symlink, removals, and MANIFEST.
    res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True, check=True)
    assert "7 relocated, 0 already done, 0 absent" in res.stdout

    # HF hub symlinked, relative blob symlink preserved, token untouched.
    hf_src = home / ".cache/huggingface/hub"
    hf_dst = models / "hf-cache/hub"
    assert hf_src.is_symlink()
    assert os.readlink(hf_src) == str(hf_dst)
    snap_link = hf_dst / "models--demo/snapshots/rev1/model.bin"
    assert snap_link.is_symlink()
    assert os.readlink(snap_link) == "../../blobs/abc123"
    assert snap_link.read_bytes() == b"weights" * 512
    assert (home / ".cache/huggingface/token").read_text(encoding="utf-8") == "hf_secret_token\n"
    assert not (home / ".cache/huggingface/token").is_symlink()

    # Archive dirs moved with relative paths preserved; council non-media untouched.
    council = home / ".local/state/council/2026-12-04-catan-video-v4"
    assert (council / "meta.json").read_text(encoding="utf-8") == '{"keep": true}\n'
    assert (council / "notes.md").read_text(encoding="utf-8") == "# Keep notes\n"
    for sub in ("renders", "v5", "v6", "audio", "frames"):
        assert not (council / sub).exists()
        assert (archive / f".local/state/council/2026-12-04-catan-video-v4/{sub}").is_dir()
    assert not (home / ".local/state/winstream/results").exists()
    assert (archive / ".local/state/winstream/results/run.dat").read_bytes() == b"winstream-data"

    # Live state dirs remain untouched in $HOME and are not archived.
    assert (home / ".local/state/gsq-eval/scores.json").read_bytes() == b'{"ok":true}'
    assert (home / ".local/state/omp-audit/report.txt").read_bytes() == b"audit-line"
    assert not (archive / ".local/state/gsq-eval").exists()
    assert not (archive / ".local/state/omp-audit").exists()

    # MANIFEST lists all 6 archive entries with sizes.
    manifest = archive / "MANIFEST"
    assert manifest.is_file()
    data_lines = [l for l in manifest.read_text(encoding="utf-8").splitlines() if l and not l.startswith("#")]
    assert len(data_lines) == 6
    rels_in_manifest = [l.split("\t")[2] for l in data_lines]
    assert ".local/state/winstream/results" in rels_in_manifest
    assert ".local/state/council/2026-12-04-catan-video-v4/frames" in rels_in_manifest
    assert ".local/state/gsq-eval" not in rels_in_manifest
    assert ".local/state/omp-audit" not in rels_in_manifest

    # Re-running --apply is idempotent.
    res2 = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True, check=True)
    assert "0 relocated, 7 already done, 0 absent" in res2.stdout
    data_lines2 = [l for l in manifest.read_text(encoding="utf-8").splitlines() if l and not l.startswith("#")]
    assert len(data_lines2) == 6


def test_relocate_once_refuses_different_target_content(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    conflict = archive / ".local/state/winstream/results"
    conflict.mkdir(parents=True)
    (conflict / "run.dat").write_bytes(b"different-data")

    res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "different content" in res.stderr
    # Preflight aborted before modifying anything.
    assert not (home / ".cache/huggingface/hub").is_symlink()
    assert not (models / "hf-cache").exists()
    assert (home / ".local/state/winstream/results/run.dat").read_bytes() == b"winstream-data"


def test_relocate_once_finalizes_identical_existing_target(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    # Remove other archived items so only winstream/results is active.
    shutil.rmtree(home / ".cache")
    shutil.rmtree(home / ".local/state/council")

    dst = archive / ".local/state/winstream/results"
    shutil.copytree(home / ".local/state/winstream/results", dst)

    res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True, check=True)
    assert "finalized archive" in res.stdout
    assert not (home / ".local/state/winstream/results").exists()
    assert (dst / "run.dat").read_bytes() == b"winstream-data"
    assert (archive / "MANIFEST").is_file()


def test_relocate_once_refuses_open_source_by_live_process(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    target_file = home / ".cache/huggingface/hub/models--demo/blobs/abc123"
    ready_file = tmp_path / "holder_ready"
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import pathlib, sys, time; "
                "f = open(sys.argv[1], 'rb'); "
                "pathlib.Path(sys.argv[2]).write_text('ready'); "
                "time.sleep(30)"
            ),
            str(target_file),
            str(ready_file),
        ]
    )
    try:
        for _ in range(100):
            if ready_file.exists():
                break
            subprocess.run(["sleep", "0.05"], check=True)
        assert ready_file.exists()

        res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True)
        assert res.returncode != 0
        assert "in use by a live process" in res.stderr
        assert not (home / ".cache/huggingface/hub").is_symlink()
        assert not (models / "hf-cache").exists()
    finally:
        holder.terminate()
        holder.wait(timeout=5)


def test_relocate_once_refuses_below_reserve_floor(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    env["DISK_GUARD_MODELS_RESERVE_GIB"] = "9999999"

    res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "reserve floor" in res.stderr
    assert not (home / ".cache/huggingface/hub").is_symlink()
    assert not (models / "hf-cache").exists()


def test_relocate_once_per_destination_reserve_floors(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    workspaces_root = tmp_path / "srv_workspaces"

    # Remove reserve overrides so we exercise the real defaults (models=100 GiB, workspaces=50 GiB).
    for key in (
        "DISK_GUARD_MODELS_RESERVE_GIB",
        "DISK_GUARD_WORKSPACES_RESERVE_GIB",
        "DISK_GUARD_RESERVE_GIB",
    ):
        env.pop(key, None)

    stub_bin = tmp_path / "stub_bin"
    stub_bin.mkdir()
    real_stat = shutil.which("stat")
    real_df = shutil.which("df")
    assert real_stat and real_df

    stat_stub = stub_bin / "stat"
    stat_stub.write_text(
        f"""#!/usr/bin/env bash
if [[ "${{1:-}}" == "-c" && "${{2:-}}" == "%d" ]]; then
    case "${{3:-}}" in
        "$FAKE_MODELS_DIR"*) echo 10001; exit 0 ;;
        "$FAKE_WORKSPACES_DIR"*) echo 10002; exit 0 ;;
    esac
fi
exec "{real_stat}" "$@"
""",
        encoding="utf-8",
    )
    stat_stub.chmod(0o755)

    df_stub = stub_bin / "df"
    df_stub.write_text(
        f"""#!/usr/bin/env bash
last="${{@: -1}}"
case "$last" in
    "$FAKE_MODELS_DIR"*) printf 'Avail\\n%s\\n' "$FAKE_MODELS_AVAIL" ;;
    "$FAKE_WORKSPACES_DIR"*) printf 'Avail\\n%s\\n' "$FAKE_WORKSPACES_AVAIL" ;;
    *) exec "{real_df}" "$@" ;;
esac
""",
        encoding="utf-8",
    )
    df_stub.chmod(0o755)

    gib = 1024 ** 3
    base_env = dict(
        env,
        PATH=f"{stub_bin}{os.pathsep}{env['PATH']}",
        FAKE_MODELS_DIR=str(models),
        FAKE_WORKSPACES_DIR=str(workspaces_root),
    )

    # 1. Default floors: workspaces at 70 GiB (>= 50, < 100) and models at 120 GiB (>= 100) PASS.
    env_ok = dict(base_env, FAKE_MODELS_AVAIL=str(120 * gib), FAKE_WORKSPACES_AVAIL=str(70 * gib))
    res_ok = subprocess.run([str(RELOCATE_SCRIPT), "--dry-run"], env=env_ok, capture_output=True, text=True, check=True)
    assert f"space check: {models}" in res_ok.stdout
    assert "reserve=100 GiB" in res_ok.stdout
    assert f"space check: {workspaces_root}" in res_ok.stdout
    assert "reserve=50 GiB" in res_ok.stdout

    # 2. Default workspaces floor refuses when workspaces < 50 GiB even if models >= 100 GiB.
    env_ws_low = dict(base_env, FAKE_MODELS_AVAIL=str(120 * gib), FAKE_WORKSPACES_AVAIL=str(40 * gib))
    res_ws_low = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env_ws_low, capture_output=True, text=True)
    assert res_ws_low.returncode != 0
    assert f"destination filesystem {workspaces_root} would drop to" in res_ws_low.stderr
    assert "(< 50 GiB reserve floor)" in res_ws_low.stderr
    assert not (home / ".cache/huggingface/hub").is_symlink()
    assert not (models / "hf-cache").exists()

    # 3. Default models floor refuses when models < 100 GiB even if workspaces >= 50 GiB.
    env_models_low = dict(base_env, FAKE_MODELS_AVAIL=str(80 * gib), FAKE_WORKSPACES_AVAIL=str(70 * gib))
    res_models_low = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env_models_low, capture_output=True, text=True)
    assert res_models_low.returncode != 0
    assert f"destination filesystem {models} would drop to" in res_models_low.stderr
    assert "(< 100 GiB reserve floor)" in res_models_low.stderr
    assert not (home / ".cache/huggingface/hub").is_symlink()

    # 4. Env overrides adjust models and workspaces floors independently.
    env_models_override = dict(env_models_low, DISK_GUARD_MODELS_RESERVE_GIB="75")
    res_models_override = subprocess.run(
        [str(RELOCATE_SCRIPT), "--dry-run"], env=env_models_override, capture_output=True, text=True, check=True
    )
    assert "reserve=75 GiB" in res_models_override.stdout
    assert "reserve=50 GiB" in res_models_override.stdout

    env_ws_override = dict(env_ok, DISK_GUARD_WORKSPACES_RESERVE_GIB="80")
    res_ws_override = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env_ws_override, capture_output=True, text=True)
    assert res_ws_override.returncode != 0
    assert f"destination filesystem {workspaces_root} would drop to" in res_ws_override.stderr
    assert "(< 80 GiB reserve floor)" in res_ws_override.stderr

    # 5. Invalid override values are rejected with exit code 2.
    for var in ("DISK_GUARD_MODELS_RESERVE_GIB", "DISK_GUARD_WORKSPACES_RESERVE_GIB"):
        res_bad = subprocess.run(
            [str(RELOCATE_SCRIPT), "--dry-run"],
            env=dict(env_ok, **{var: "not-a-number"}),
            capture_output=True,
            text=True,
        )
        assert res_bad.returncode == 2
        assert f"invalid {var}" in res_bad.stderr


def test_relocate_once_refuses_symlink_archive_source(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("safe", encoding="utf-8")
    shutil.rmtree(home / ".local/state/winstream/results")
    os.symlink(outside, home / ".local/state/winstream/results")

    res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True)
    assert res.returncode != 0
    assert "refusing to follow symlink source" in res.stderr
    assert (outside / "keep.txt").read_text(encoding="utf-8") == "safe"


def test_relocate_once_handles_readonly_subdirs_in_source(tmp_path):
    home, models, archive, env = setup_fake_home(tmp_path)
    ro_dir = home / ".cache/huggingface/hub/models--demo/readonly"
    ro_dir.mkdir(parents=True)
    (ro_dir / "pinned.bin").write_bytes(b"immutable")
    ro_dir.chmod(0o555)

    try:
        res = subprocess.run([str(RELOCATE_SCRIPT), "--apply"], env=env, capture_output=True, text=True, check=True)
        assert "relocated (symlinked):" in res.stdout
        assert (home / ".cache/huggingface/hub").is_symlink()
        assert (models / "hf-cache/hub/models--demo/readonly/pinned.bin").read_bytes() == b"immutable"
    finally:
        # Ensure pytest tmp_path teardown can clean destination read-only dirs.
        for p in (ro_dir, models / "hf-cache/hub/models--demo/readonly"):
            if p.exists():
                p.chmod(0o755)

