#!/usr/bin/env python3
from __future__ import annotations

import ast
import base64
from importlib.machinery import SourceFileLoader
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple
import urllib.error
import urllib.parse

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "home/dot_local/bin/executable_vision-app-autoupdate"
SERVICE = ROOT / "home/dot_config/systemd/user/vision-app-autoupdate.service"
TIMER = ROOT / "home/dot_config/systemd/user/vision-app-autoupdate.timer"
CHEZMOIIGNORE = ROOT / "home/.chezmoiignore.tmpl"

spec = importlib.util.spec_from_loader(
    "vision_app_autoupdate", SourceFileLoader("vision_app_autoupdate", str(SCRIPT))
)
assert spec and spec.loader
mod = importlib.util.module_from_spec(spec)
sys.modules["vision_app_autoupdate"] = mod
spec.loader.exec_module(mod)

BASE_TIME = 1796879700.0  # 2026-12-10T05:15:00Z
BASE_STAMP = "20261210T051500Z"
SECRET_PASS = "VisionSuperSecretPass99!"


class FakeClock:
    def __init__(self, start: float = BASE_TIME) -> None:
        self.t = start
        self.sleeps: List[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.t += seconds


class MailRecorder:
    def __init__(self, returncode: int = 0, stderr: str = "", exc: Optional[Exception] = None) -> None:
        self.calls: List[Dict[str, Any]] = []
        self.returncode = returncode
        self.stderr = stderr
        self.exc = exc

    def __call__(self, cmd: Sequence[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append({"cmd": list(cmd), **kwargs})
        if self.exc is not None:
            raise self.exc
        return subprocess.CompletedProcess(
            args=list(cmd),
            returncode=self.returncode,
            stdout="",
            stderr=self.stderr,
        )


def make_env(extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env = {"TN_PASS": SECRET_PASS, "PATH": "/usr/bin:/bin"}
    if extra:
        env.update(extra)
    return env


def run_main(
    argv: Sequence[str],
    *,
    env: Optional[Mapping[str, str]] = None,
    api: Optional[Callable[..., Any]] = None,
    http_get: Optional[Callable[[str, int], Tuple[int, str]]] = None,
    mail: Optional[MailRecorder] = None,
    clock: Optional[FakeClock] = None,
) -> Tuple[int, str, str, MailRecorder, FakeClock]:
    out = io.StringIO()
    err = io.StringIO()
    recorder = mail if mail is not None else MailRecorder()
    clk = clock if clock is not None else FakeClock()
    code = mod.main(
        list(argv),
        make_env() if env is None else env,
        api=api,
        http_get=http_get,
        run=recorder,
        sleep=clk.sleep,
        now=clk.now,
        stdout=out,
        stderr=err,
    )
    return code, out.getvalue(), err.getvalue(), recorder, clk


def _app_record(
    name: str,
    *,
    state: str = "RUNNING",
    version: str = "2.3.117",
    human_version: str = "35.0.3_2.3.117",
    upgrade_available: bool = False,
) -> Dict[str, Any]:
    return {
        "name": name,
        "state": state,
        "version": version,
        "human_version": human_version,
        "upgrade_available": upgrade_available,
    }


def _healthy_http_get(url: str, timeout: int) -> Tuple[int, str]:
    assert timeout == 10
    if "drive.weavedweb.com/status.php" in url:
        return 200, json.dumps(
            {
                "installed": True,
                "maintenance": False,
                "needsDbUpgrade": False,
                "version": "35.0.4.1",
            }
        )
    if "photos.weavedweb.com/api/server/ping" in url:
        return 200, json.dumps({"res": "pong"})
    raise AssertionError(f"unexpected health URL: {url}")


def test_usage_and_missing_tn_pass() -> None:
    # --help exits 0 without TN_PASS
    code, out, err, mail, _ = run_main(["--help"], env={})
    assert code == 0
    assert "vision-app-autoupdate" in out
    assert err == ""
    assert mail.calls == []

    # Invalid flag -> exit 2
    code, out, err, mail, _ = run_main(["--nope"], env=make_env())
    assert code == 2
    assert out == ""
    assert err.strip() != ""
    assert mail.calls == []

    # Unknown --app -> exit 2
    code, out, err, mail, _ = run_main(["--app", "plex"], env=make_env())
    assert code == 2
    assert out == ""
    assert "unknown app" in err
    assert mail.calls == []

    # Missing TN_PASS -> exit 3
    code, out, err, mail, _ = run_main([], env={})
    assert code == 3
    assert out == ""
    assert "TN_PASS" in err
    assert mail.calls == []

    # Empty TN_PASS -> exit 3
    code, out, err, mail, _ = run_main([], env={"TN_PASS": ""})
    assert code == 3
    assert "TN_PASS" in err


def test_up_to_date_noop_no_mail() -> None:
    calls: List[Tuple[str, str, Any]] = []

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record("nextcloud", upgrade_available=False)
        if method == "GET" and path == "app/id/immich":
            return _app_record("immich", version="1.9.0", human_version="v3.4.2_1.9.0", upgrade_available=False)
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected API call: {method} {path} {data!r}")

    def unexpected_http(url: str, timeout: int) -> Tuple[int, str]:
        raise AssertionError(f"unexpected health check: {url}")

    code, out, err, mail, _ = run_main([], api=api, http_get=unexpected_http)
    assert code == 0
    assert err == ""
    assert mail.calls == []
    assert "nextcloud: up to date" in out
    assert "immich: up to date" in out
    assert all(m == "GET" for m, _, _ in calls)
    assert SECRET_PASS not in out and SECRET_PASS not in err


def test_dry_run_prints_plan_with_zero_write_post_or_delete() -> None:
    calls: List[Tuple[str, str, Any]] = []

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record(
                "nextcloud",
                version="2.3.117",
                human_version="35.0.3_2.3.117",
                upgrade_available=True,
            )
        if method == "GET" and path == "app/id/immich":
            return _app_record(
                "immich",
                version="1.9.0",
                human_version="v3.4.2_1.9.0",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            if data == {"app_name": "nextcloud"}:
                return {
                    "upgrade_version": "2.3.118",
                    "upgrade_human_version": "35.0.4_2.3.118",
                }
            if data == {"app_name": "immich"}:
                return {
                    "upgrade_version": "2.0.0",
                    "upgrade_human_version": "v4.0.0_2.0.0",
                }
        raise AssertionError(f"unexpected API call in dry-run: {method} {path} {data!r}")

    code, out, err, mail, _ = run_main(["--dry-run"], api=api)
    assert code == 0
    assert err == ""
    assert mail.calls == []

    # No DELETE calls, no mutating POST calls, no prune queries
    mutating = [
        (m, p)
        for m, p, _ in calls
        if m == "DELETE" or (m == "POST" and p != "app/upgrade_summary")
    ]
    assert mutating == []
    assert not any(p.startswith("pool/snapshot") for _, p, _ in calls)

    assert "35.0.3_2.3.117 -> 35.0.4_2.3.118" in out
    assert f"autoupdate-nextcloud-2.3.118-{BASE_STAMP}" in out
    assert "SSDs/pool/drive,SSDs/apps/nextcloud-pg,SSDs/ix-apps/app_mounts/nextcloud" in out
    assert "restore_datasets=SSDs/apps/nextcloud-pg" in out

    assert "v3.4.2_1.9.0 -> v4.0.0_2.0.0" in out
    assert f"autoupdate-immich-2.0.0-{BASE_STAMP}" in out
    assert "SSDs/pool/photos,SSDs/apps/immich-pg,SSDs/ix-apps/app_mounts/immich" in out
    assert "restore_datasets=SSDs/apps/immich-pg" in out


def test_happy_path_nextcloud_and_immich_including_major_upgrade() -> None:
    calls: List[Tuple[str, str, Any]] = []
    job_polls: Dict[int, int] = {101: 0, 202: 0}
    health_state_polls: Dict[str, int] = {"nextcloud": 0, "immich": 0}
    http_polls: Dict[str, int] = {"nextcloud": 0, "immich": 0}

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            if job_polls[101] == 0:
                return _app_record(
                    "nextcloud",
                    version="2.3.117",
                    human_version="35.0.3_2.3.117",
                    upgrade_available=True,
                )
            health_state_polls["nextcloud"] += 1
            if health_state_polls["nextcloud"] == 1:
                return _app_record("nextcloud", state="DEPLOYING", version="3.0.0", human_version="36.0.0_3.0.0")
            return _app_record("nextcloud", state="RUNNING", version="3.0.0", human_version="36.0.0_3.0.0")

        if method == "GET" and path == "app/id/immich":
            if job_polls[202] == 0:
                return _app_record(
                    "immich",
                    version="1.9.0",
                    human_version="v3.4.2_1.9.0",
                    upgrade_available=True,
                )
            health_state_polls["immich"] += 1
            return _app_record("immich", state="RUNNING", version="2.0.0", human_version="v4.0.0_2.0.0")

        if method == "POST" and path == "app/upgrade_summary":
            if data == {"app_name": "nextcloud"}:
                # Major version jump: 35 -> 36
                return {
                    "upgrade_version": "3.0.0",
                    "upgrade_human_version": "36.0.0_3.0.0",
                }
            if data == {"app_name": "immich"}:
                # Major version jump: v3 -> v4
                return {
                    "upgrade_version": "2.0.0",
                    "upgrade_human_version": "v4.0.0_2.0.0",
                }

        if method == "POST" and path == "pool/snapshot":
            return {"id": f"{data['dataset']}@{data['name']}"}

        if method == "POST" and path == "app/upgrade":
            if data["app_name"] == "nextcloud":
                return 101
            if data["app_name"] == "immich":
                return 202

        if method == "GET" and path == "core/get_jobs?id=101":
            job_polls[101] += 1
            return [{"id": 101, "state": "RUNNING" if job_polls[101] < 2 else "SUCCESS"}]

        if method == "GET" and path == "core/get_jobs?id=202":
            job_polls[202] += 1
            return [{"id": 202, "state": "SUCCESS"}]

        if method == "GET" and path.startswith("pool/snapshot?"):
            return []

        raise AssertionError(f"unexpected API call: {method} {path} {data!r}")

    def http_get(url: str, timeout: int) -> Tuple[int, str]:
        assert timeout == 10
        if "drive.weavedweb.com" in url:
            http_polls["nextcloud"] += 1
            if http_polls["nextcloud"] == 1:
                return 503, "maintenance"
            if http_polls["nextcloud"] == 2:
                return 200, json.dumps({"installed": True, "maintenance": True, "needsDbUpgrade": False})
            if http_polls["nextcloud"] == 3:
                return 200, "not-json"
            if http_polls["nextcloud"] == 4:
                return 200, json.dumps({"installed": True, "maintenance": False, "needsDbUpgrade": True})
            return 200, json.dumps({"installed": True, "maintenance": False, "needsDbUpgrade": False})

        if "photos.weavedweb.com" in url:
            http_polls["immich"] += 1
            if http_polls["immich"] == 1:
                raise OSError("connection refused")
            if http_polls["immich"] == 2:
                return 200, json.dumps({"res": "starting"})
            return 200, json.dumps({"res": "pong"})

        raise AssertionError(f"unexpected URL: {url}")

    code, out, err, mail, clock = run_main([], api=api, http_get=http_get)
    assert code == 0
    assert err == ""
    assert mail.calls == []  # silent on success!

    # Verify exact snapshot bodies for nextcloud and immich
    snap_calls = [(p, d) for m, p, d in calls if m == "POST" and p == "pool/snapshot"]
    assert len(snap_calls) == 6
    nc_snap_name = snap_calls[0][1]["name"]
    assert nc_snap_name == f"autoupdate-nextcloud-3.0.0-{BASE_STAMP}"
    assert [d for _, d in snap_calls[:3]] == [
        {"dataset": "SSDs/pool/drive", "name": nc_snap_name, "recursive": True},
        {"dataset": "SSDs/apps/nextcloud-pg", "name": nc_snap_name, "recursive": True},
        {"dataset": "SSDs/ix-apps/app_mounts/nextcloud", "name": nc_snap_name, "recursive": True},
    ]

    im_snap_name = snap_calls[3][1]["name"]
    assert im_snap_name.startswith("autoupdate-immich-2.0.0-")
    assert [d for _, d in snap_calls[3:]] == [
        {"dataset": "SSDs/pool/photos", "name": im_snap_name, "recursive": True},
        {"dataset": "SSDs/apps/immich-pg", "name": im_snap_name, "recursive": True},
        {"dataset": "SSDs/ix-apps/app_mounts/immich", "name": im_snap_name, "recursive": True},
    ]

    # Verify exact upgrade bodies
    upgrade_calls = [d for m, p, d in calls if m == "POST" and p == "app/upgrade"]
    assert upgrade_calls == [
        {"app_name": "nextcloud", "options": {"app_version": "3.0.0"}},
        {"app_name": "immich", "options": {"app_version": "2.0.0"}},
    ]

    # Job polled at 10s, health polled at 15s
    assert 10 in clock.sleeps
    assert 15 in clock.sleeps
    assert "nextcloud: upgraded 35.0.3_2.3.117 -> 36.0.0_3.0.0 (healthy)" in out
    assert "immich: upgraded v3.4.2_1.9.0 -> v4.0.0_2.0.0 (healthy)" in out


def test_snapshot_failure_aborts_before_upgrade_and_mails() -> None:
    calls: List[Tuple[str, str, Any]] = []

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record("nextcloud", upgrade_available=True)
        if method == "POST" and path == "app/upgrade_summary":
            return {"upgrade_version": "2.3.118", "upgrade_human_version": "35.0.4_2.3.118"}
        if method == "POST" and path == "pool/snapshot":
            if data["dataset"] == "SSDs/apps/nextcloud-pg":
                raise mod.ApiError(f"out of space (leaked {SECRET_PASS})")
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    code, out, err, mail, _ = run_main(["--app", "nextcloud"], api=api)
    assert code == 1
    assert not any(p == "app/upgrade" for _, p, _ in calls)
    assert not any(p == "app/rollback" for _, p, _ in calls)
    assert not any(m == "DELETE" for m, _, _ in calls)

    assert len(mail.calls) == 1
    cmd = mail.calls[0]["cmd"]
    assert cmd[:3] == ["alert-mail", "--from-name", "Vision auto-update"]
    assert "nextcloud" in cmd[-1]
    assert "snapshot" in cmd[-1].lower()
    body = mail.calls[0]["input"]
    assert "SSDs/apps/nextcloud-pg" in body
    assert "out of space" in body
    assert SECRET_PASS not in out
    assert SECRET_PASS not in err
    assert SECRET_PASS not in body
    assert "TN_PASS" not in mail.calls[0]["env"]


def test_upgrade_job_failed_triggers_ordered_rollback_and_recovers() -> None:
    calls: List[Tuple[str, str, Any]] = []
    app_state = {"nextcloud": "RUNNING"}
    long_error = f"migration exploded with {SECRET_PASS} " + ("x" * 700)

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record(
                "nextcloud",
                state=app_state["nextcloud"],
                version="2.3.117",
                human_version="35.0.3_2.3.117",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            return {"upgrade_version": "2.3.118", "upgrade_human_version": "35.0.4_2.3.118"}
        if method == "POST" and path == "pool/snapshot":
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "POST" and path == "app/upgrade":
            return 301
        if method == "GET" and path == "core/get_jobs?id=301":
            return [{"id": 301, "state": "FAILED", "error": long_error}]
        if method == "POST" and path == "app/stop":
            app_state["nextcloud"] = "STOPPED"
            return 302
        if method == "GET" and path == "core/get_jobs?id=302":
            return [{"id": 302, "state": "SUCCESS"}]
        if method == "POST" and path == "pool/snapshot/rollback":
            return None
        if method == "POST" and path == "app/rollback":
            # Remains STOPPED so step 8d must call app/start
            app_state["nextcloud"] = "STOPPED"
            return 303
        if method == "GET" and path == "core/get_jobs?id=303":
            return [{"id": 303, "state": "SUCCESS"}]
        if method == "POST" and path == "app/start":
            app_state["nextcloud"] = "RUNNING"
            return 304
        if method == "GET" and path == "core/get_jobs?id=304":
            return [{"id": 304, "state": "SUCCESS"}]
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    code, out, err, mail, _ = run_main(["--app", "nextcloud"], api=api, http_get=_healthy_http_get)
    assert code == 1
    assert err == ""

    # Verify rollback order: stop -> snapshot/rollback -> app/rollback -> app/start
    post_seq = [(p, d) for m, p, d in calls if m == "POST"]
    idx_upgrade = [p for p, _ in post_seq].index("app/upgrade")
    rb_posts = post_seq[idx_upgrade + 1 :]
    snap_name = f"autoupdate-nextcloud-2.3.118-{BASE_STAMP}"
    assert rb_posts == [
        ("app/stop", "nextcloud"),
        (
            "pool/snapshot/rollback",
            {"id": f"SSDs/apps/nextcloud-pg@{snap_name}", "options": {"recursive": True}},
        ),
        (
            "app/rollback",
            {
                "app_name": "nextcloud",
                "options": {"app_version": "2.3.117", "rollback_snapshot": True},
            },
        ),
        ("app/start", "nextcloud"),
    ]

    # Never delete snapshots on failure
    assert not any(m == "DELETE" for m, _, _ in calls)

    # Verify alert mail subject & body
    assert len(mail.calls) == 1
    assert mail.calls[0]["cmd"] == [
        "alert-mail",
        "--from-name",
        "Vision auto-update",
        "Vision: nextcloud auto-update to 35.0.4_2.3.118 failed; rolled back to 35.0.3_2.3.117",
    ]
    body = mail.calls[0]["input"]
    assert "Failing step: upgrade" in body
    assert "a. app/stop: ok" in body
    assert f"b. snapshot rollback SSDs/apps/nextcloud-pg@{snap_name}: ok" in body
    assert "c. app/rollback (2.3.117): ok" in body
    assert "d. app/start: ok" in body
    assert "e. health check: ok" in body
    assert snap_name in body
    assert SECRET_PASS not in body
    assert SECRET_PASS not in out
    # Error line is trimmed (<= 500 chars for error payload)
    error_line = [ln for ln in body.splitlines() if ln.startswith("Error: ")][0]
    assert len(error_line) <= len("Error: ") + 500


def test_rollback_skips_db_restore_when_stop_fails_and_skips_start_when_already_running() -> None:
    calls: List[Tuple[str, str, Any]] = []

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/immich":
            return _app_record(
                "immich",
                state="RUNNING",
                version="1.9.0",
                human_version="v3.4.2_1.9.0",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            return {"upgrade_version": "1.10.0", "upgrade_human_version": "v3.5.0_1.10.0"}
        if method == "POST" and path == "pool/snapshot":
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "POST" and path == "app/upgrade":
            return 401
        if method == "GET" and path == "core/get_jobs?id=401":
            return [{"id": 401, "state": "ABORTED", "error": "aborted by system"}]
        if method == "POST" and path == "app/stop":
            raise mod.ApiError("already stopped")
        if method == "POST" and path == "pool/snapshot/rollback":
            return None
        if method == "POST" and path == "app/rollback":
            return 402
        if method == "GET" and path == "core/get_jobs?id=402":
            return [{"id": 402, "state": "SUCCESS"}]
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    code, _, _, mail, _ = run_main(["--app", "immich"], api=api, http_get=_healthy_http_get)
    assert code == 1
    assert not any(p == "app/start" for _, p, _ in calls)
    # The database is never rolled back under an app that did not confirm it stopped.
    assert not any(p == "pool/snapshot/rollback" for _, p, _ in calls)
    assert len(mail.calls) == 1
    assert "b. snapshot rollback: skipped (app did not stop" in mail.calls[0]["input"]
    assert (
        mail.calls[0]["cmd"][-1]
        == "Vision: immich auto-update to v3.5.0_1.10.0 failed; rolled back to v3.4.2_1.9.0"
    )
    assert "a. app/stop: failed" in mail.calls[0]["input"]
    assert "d. app/start: skipped (already RUNNING)" in mail.calls[0]["input"]


def test_health_never_ok_triggers_rollback_and_recovers() -> None:
    calls: List[Tuple[str, str, Any]] = []
    rolled_back = False

    def api(method: str, path: str, data: Any = None) -> Any:
        nonlocal rolled_back
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record(
                "nextcloud",
                state="RUNNING",
                version="2.3.117",
                human_version="35.0.3_2.3.117",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            return {"upgrade_version": "2.3.118", "upgrade_human_version": "35.0.4_2.3.118"}
        if method == "POST" and path == "pool/snapshot":
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "POST" and path == "app/upgrade":
            return 501
        if method == "GET" and path == "core/get_jobs?id=501":
            return [{"id": 501, "state": "SUCCESS"}]
        if method == "POST" and path == "app/stop":
            return 502
        if method == "GET" and path == "core/get_jobs?id=502":
            return [{"id": 502, "state": "SUCCESS"}]
        if method == "POST" and path == "pool/snapshot/rollback":
            return None
        if method == "POST" and path == "app/rollback":
            rolled_back = True
            return 503
        if method == "GET" and path == "core/get_jobs?id=503":
            return [{"id": 503, "state": "SUCCESS"}]
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    def http_get(url: str, timeout: int) -> Tuple[int, str]:
        if not rolled_back:
            return 200, json.dumps({"installed": True, "maintenance": True, "needsDbUpgrade": True})
        return _healthy_http_get(url, timeout)

    code, _, _, mail, clock = run_main(["--app", "nextcloud"], api=api, http_get=http_get)
    assert code == 1
    assert sum(clock.sleeps) == 15 * 60
    assert len(mail.calls) == 1
    assert (
        mail.calls[0]["cmd"][-1]
        == "Vision: nextcloud auto-update to 35.0.4_2.3.118 failed; rolled back to 35.0.3_2.3.117"
    )
    assert "Failing step: health" in mail.calls[0]["input"]
    assert any(p == "pool/snapshot/rollback" for _, p, _ in calls)
    assert any(p == "app/rollback" for _, p, _ in calls)


def test_rollback_not_recovering_sends_distinct_subject() -> None:
    def api(method: str, path: str, data: Any = None) -> Any:
        if method == "GET" and path == "app/id/immich":
            return _app_record(
                "immich",
                state="RUNNING",
                version="1.9.0",
                human_version="v3.4.2_1.9.0",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            return {"upgrade_version": "1.10.0", "upgrade_human_version": "v3.5.0_1.10.0"}
        if method == "POST" and path == "pool/snapshot":
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "POST" and path == "app/upgrade":
            return 601
        if method == "GET" and path == "core/get_jobs?id=601":
            return [{"id": 601, "state": "FAILED", "error": "boom"}]
        if method == "POST" and path == "app/stop":
            return 602
        if method == "GET" and path == "core/get_jobs?id=602":
            return [{"id": 602, "state": "SUCCESS"}]
        if method == "POST" and path == "pool/snapshot/rollback":
            return None
        if method == "POST" and path == "app/rollback":
            return 603
        if method == "GET" and path == "core/get_jobs?id=603":
            return [{"id": 603, "state": "SUCCESS"}]
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    def always_bad_http(url: str, timeout: int) -> Tuple[int, str]:
        return 502, "bad gateway"

    code, _, _, mail, _ = run_main(["--app", "immich"], api=api, http_get=always_bad_http)
    assert code == 1
    assert len(mail.calls) == 1
    assert mail.calls[0]["cmd"] == [
        "alert-mail",
        "--from-name",
        "Vision auto-update",
        "Vision: immich auto-update failed and rollback did not recover it",
    ]
    body = mail.calls[0]["input"]
    assert "e. health check: failed" in body
    assert f"autoupdate-immich-1.10.0-{BASE_STAMP}" in body


def test_nextcloud_failure_does_not_prevent_immich_from_upgrading() -> None:
    upgraded: List[str] = []

    def api(method: str, path: str, data: Any = None) -> Any:
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record("nextcloud", upgrade_available=True)
        if method == "GET" and path == "app/id/immich":
            return _app_record(
                "immich",
                version="1.9.0",
                human_version="v3.4.2_1.9.0",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            if data["app_name"] == "nextcloud":
                return {"upgrade_version": "2.3.118", "upgrade_human_version": "35.0.4_2.3.118"}
            return {"upgrade_version": "1.10.0", "upgrade_human_version": "v3.5.0_1.10.0"}
        if method == "POST" and path == "pool/snapshot":
            if data["dataset"] == "SSDs/pool/drive":
                raise mod.ApiError("zfs busy")
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "POST" and path == "app/upgrade":
            upgraded.append(data["app_name"])
            return 701
        if method == "GET" and path == "core/get_jobs?id=701":
            return [{"id": 701, "state": "SUCCESS"}]
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    code, out, _, mail, _ = run_main([], api=api, http_get=_healthy_http_get)
    assert code == 1  # nextcloud failed
    assert upgraded == ["immich"]  # immich still upgraded!
    assert "immich: upgraded v3.4.2_1.9.0 -> v3.5.0_1.10.0 (healthy)" in out
    assert len(mail.calls) == 1  # only nextcloud emailed
    assert "nextcloud" in mail.calls[0]["cmd"][-1]


def test_app_not_running_skips_and_sends_once_per_mail() -> None:
    calls: List[Tuple[str, str, Any]] = []

    def api(method: str, path: str, data: Any = None) -> Any:
        calls.append((method, path, data))
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record("nextcloud", state="STOPPED", upgrade_available=True)
        if method == "GET" and path == "app/id/immich":
            return _app_record("immich", state="RUNNING", upgrade_available=False)
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    code, out, err, mail, _ = run_main([], api=api)
    assert code == 0
    assert err == ""
    assert not any(m == "POST" for m, _, _ in calls)
    assert "not RUNNING" in out
    assert len(mail.calls) == 1
    assert mail.calls[0]["cmd"] == [
        "alert-mail",
        "--from-name",
        "Vision auto-update",
        "--once-per",
        "vision-autoupdate-nextcloud-notrunning:1d",
        "Vision: nextcloud not running, auto-update skipped",
    ]


def test_prune_deletes_only_old_autoupdate_snapshots_on_exact_dataset_url_encoded() -> None:
    deleted_paths: List[str] = []
    queried_paths: List[str] = []

    old_epoch = str(int(BASE_TIME - 15 * 86400))
    boundary_epoch = str(int(BASE_TIME - 14 * 86400))  # not strictly older than 14 days
    recent_epoch = str(int(BASE_TIME - 3 * 86400))

    snapshots_by_ds: Dict[str, List[Dict[str, Any]]] = {
        "SSDs/apps/nextcloud-pg": [
            # Eligible: exact dataset, autoupdate-, 15 days old
            {
                "id": "SSDs/apps/nextcloud-pg@autoupdate-nextcloud-2.3.100-20261125T051500Z",
                "dataset": "SSDs/apps/nextcloud-pg",
                "snapshot_name": "autoupdate-nextcloud-2.3.100-20261125T051500Z",
                "properties": {"creation": {"rawvalue": old_epoch}},
            },
            # Child dataset returned by TrueNAS: MUST NOT delete
            {
                "id": "SSDs/apps/nextcloud-pg/child@autoupdate-nextcloud-2.3.100-20261125T051500Z",
                "dataset": "SSDs/apps/nextcloud-pg/child",
                "snapshot_name": "autoupdate-nextcloud-2.3.100-20261125T051500Z",
                "properties": {"creation": {"rawvalue": old_epoch}},
            },
            # Non-autoupdate snapshot (hourly/daily task): MUST NOT delete
            {
                "id": "SSDs/apps/nextcloud-pg@auto-2026-11-20_00-00",
                "dataset": "SSDs/apps/nextcloud-pg",
                "snapshot_name": "auto-2026-11-20_00-00",
                "properties": {"creation": {"rawvalue": old_epoch}},
            },
            # Recent autoupdate snapshot (3 days old): MUST NOT delete
            {
                "id": "SSDs/apps/nextcloud-pg@autoupdate-nextcloud-2.3.116-20261207T051500Z",
                "dataset": "SSDs/apps/nextcloud-pg",
                "snapshot_name": "autoupdate-nextcloud-2.3.116-20261207T051500Z",
                "properties": {"creation": {"rawvalue": recent_epoch}},
            },
            # Exactly 14 days old: MUST NOT delete
            {
                "id": "SSDs/apps/nextcloud-pg@autoupdate-nextcloud-2.3.110-20261126T051500Z",
                "dataset": "SSDs/apps/nextcloud-pg",
                "snapshot_name": "autoupdate-nextcloud-2.3.110-20261126T051500Z",
                "properties": {"creation": {"rawvalue": boundary_epoch}},
            },
        ],
        "SSDs/pool/photos": [
            # Eligible on immich dataset (even when running --app nextcloud)
            {
                "id": "SSDs/pool/photos@autoupdate-immich-1.8.0-20261120T051500Z",
                "dataset": "SSDs/pool/photos",
                "snapshot_name": "autoupdate-immich-1.8.0-20261120T051500Z",
                "properties": {"creation": {"rawvalue": old_epoch}},
            },
        ],
    }

    def api(method: str, path: str, data: Any = None) -> Any:
        if method == "GET" and path == "app/id/nextcloud":
            return _app_record("nextcloud", upgrade_available=False)
        if method == "GET" and path.startswith("pool/snapshot?"):
            queried_paths.append(path)
            qs = urllib.parse.parse_qs(path.split("?", 1)[1])
            ds = qs["dataset"][0]
            assert qs["limit"] == ["1000"]
            if ds == "SSDs/pool/drive":
                raise mod.ApiError("transient prune list error")
            return snapshots_by_ds.get(ds, [])
        if method == "DELETE" and path.startswith("pool/snapshot/id/"):
            deleted_paths.append(path)
            return True
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    code, out, err, mail, _ = run_main(["--app", "nextcloud"], api=api)
    # Prune failure only logs: exit 0 and no mail
    assert code == 0
    assert err == ""
    assert mail.calls == []
    assert "transient prune list error" in out

    # All 6 table datasets queried
    assert len(queried_paths) == 6
    expected_ids = [
        "SSDs/apps/nextcloud-pg@autoupdate-nextcloud-2.3.100-20261125T051500Z",
        "SSDs/pool/photos@autoupdate-immich-1.8.0-20261120T051500Z",
    ]
    assert deleted_paths == [
        f"pool/snapshot/id/{urllib.parse.quote(i, safe='')}" for i in expected_ids
    ]
    # Verify slashes and @ are URL-encoded
    for p in deleted_paths:
        encoded = p.removeprefix("pool/snapshot/id/")
        assert "/" not in encoded
        assert "@" not in encoded
        assert "%2F" in encoded and "%40" in encoded


def test_job_timeout_and_alert_mail_failure_resilience() -> None:
    def api(method: str, path: str, data: Any = None) -> Any:
        if method == "GET" and path == "app/id/immich":
            return _app_record(
                "immich",
                version="1.9.0",
                human_version="v3.4.2_1.9.0",
                upgrade_available=True,
            )
        if method == "POST" and path == "app/upgrade_summary":
            return {"upgrade_version": "1.10.0", "upgrade_human_version": "v3.5.0_1.10.0"}
        if method == "POST" and path == "pool/snapshot":
            return {"id": f"{data['dataset']}@{data['name']}"}
        if method == "POST" and path == "app/upgrade":
            return 801
        if method == "GET" and path == "core/get_jobs?id=801":
            return [{"id": 801, "state": "RUNNING"}]
        if method == "POST" and path == "app/stop":
            return 802
        if method == "GET" and path == "core/get_jobs?id=802":
            return [{"id": 802, "state": "SUCCESS"}]
        if method == "POST" and path == "pool/snapshot/rollback":
            return None
        if method == "POST" and path == "app/rollback":
            return 803
        if method == "GET" and path == "core/get_jobs?id=803":
            return [{"id": 803, "state": "SUCCESS"}]
        if method == "GET" and path.startswith("pool/snapshot?"):
            return []
        raise AssertionError(f"unexpected call: {method} {path} {data!r}")

    failing_mail = MailRecorder(returncode=1, stderr=f"smtp failed {SECRET_PASS}")
    code, out, err, _, clock = run_main(
        ["--app", "immich"],
        api=api,
        http_get=_healthy_http_get,
        mail=failing_mail,
    )
    assert code == 1
    assert sum(clock.sleeps) == 40 * 60
    assert "alert-mail exited 1" in err
    assert SECRET_PASS not in out
    assert SECRET_PASS not in err


def test_make_api_client_requests_and_redaction() -> None:
    captured: List[Dict[str, Any]] = []

    class FakeResp:
        def __init__(self, body: bytes) -> None:
            self._body = body

        def __enter__(self) -> "FakeResp":
            return self

        def __exit__(self, *args: object) -> bool:
            return False

        def read(self) -> bytes:
            return self._body

    def fake_urlopen(req: Any, timeout: int = 0) -> FakeResp:
        captured.append(
            {
                "url": req.full_url,
                "method": req.get_method(),
                "data": req.data,
                "headers": dict(req.header_items()),
                "timeout": timeout,
            }
        )
        if req.full_url.endswith("/app/stop"):
            return FakeResp(b"42")
        if req.full_url.endswith("/fail"):
            raise urllib.error.HTTPError(
                req.full_url,
                500,
                "Internal Error",
                hdrs={},  # type: ignore[arg-type]
                fp=io.BytesIO(f"secret={SECRET_PASS}".encode("utf-8")),
            )
        return FakeResp(b"")

    client = mod.make_api_client(
        "10.77.78.122",
        "truenas_admin",
        SECRET_PASS,
        urlopen=fake_urlopen,
    )
    res = client("POST", "app/stop", "nextcloud")
    assert res == 42
    assert captured[0]["url"] == "http://10.77.78.122/api/v2.0/app/stop"
    assert captured[0]["method"] == "POST"
    assert captured[0]["data"] == b'"nextcloud"'
    expected_auth = "Basic " + base64.b64encode(
        f"truenas_admin:{SECRET_PASS}".encode("utf-8")
    ).decode("ascii")
    assert captured[0]["headers"]["Authorization"] == expected_auth

    assert client("DELETE", "pool/snapshot/id/a%2Fb%40c") is None

    try:
        client("GET", "fail")
    except mod.ApiError as exc:
        assert "HTTP 500" in str(exc)
        assert SECRET_PASS not in str(exc)
        assert "[REDACTED]" in str(exc)
    else:
        raise AssertionError("expected ApiError")


def test_chezmoiignore_systemd_units_and_python312_syntax() -> None:
    text = CHEZMOIIGNORE.read_text(encoding="utf-8")
    marker = '{{- if eq (get $machine "role" | default "") "agent-host" }}'
    _, found_marker, role_block = text.partition(marker)
    assert found_marker, "agent-host block not found in .chezmoiignore.tmpl"
    agent_section, sep, else_section = role_block.partition("{{- else }}")
    assert sep
    targets = (
        ".local/bin/vision-app-autoupdate",
        ".config/systemd/user/vision-app-autoupdate.service",
        ".config/systemd/user/vision-app-autoupdate.timer",
    )
    for target in targets:
        assert f"\n!{target}\n" in agent_section, f"missing allowlist entry !{target}"
        assert f"\n{target}\n" in else_section, f"missing ignore entry {target}"

    service_text = SERVICE.read_text(encoding="utf-8")
    assert "Type=oneshot" in service_text
    assert "Environment=PATH=%h/.local/bin:/usr/local/bin:/usr/bin:/bin" in service_text
    assert (
        "ExecStart=%h/.local/bin/op-secret exec truenas-vision password TN_PASS "
        "-- %h/.local/bin/vision-app-autoupdate"
    ) in service_text
    assert "TimeoutStartSec=90min" in service_text

    timer_text = TIMER.read_text(encoding="utf-8")
    assert "OnCalendar=*-*-* 05:15:00" in timer_text
    assert "RandomizedDelaySec=10m" in timer_text
    assert "Persistent=true" in timer_text
    assert "WantedBy=timers.target" in timer_text

    # Parse script against Python 3.12 grammar (nous target)
    ast.parse(SCRIPT.read_text(encoding="utf-8"), filename=str(SCRIPT), feature_version=(3, 12))

    # Subprocess CLI smoke tests (no network)
    proc_help = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_help.returncode == 0
    assert "vision-app-autoupdate" in proc_help.stdout

    proc_missing = subprocess.run(
        [sys.executable, str(SCRIPT)],
        env={"PATH": "/usr/bin:/bin"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc_missing.returncode == 3
    assert "TN_PASS" in proc_missing.stderr
