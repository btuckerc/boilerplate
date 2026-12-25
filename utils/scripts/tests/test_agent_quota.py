"""agent-quota, claude-statusline and the agy wrapper: the usage figures agent-run admits work on."""
import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest


BIN = Path(__file__).resolve().parents[3] / "home/dot_local/bin"
QUOTA = BIN / "executable_agent-quota"
STATUS = BIN / "executable_claude-statusline"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


quota = load("agent_quota", QUOTA)


@pytest.fixture
def environment(tmp_path):
    """An environment with an empty quota store and an agy that reports 58% weekly use."""
    folder = tmp_path / "bin"
    folder.mkdir()
    usage = {"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": [
        {"id": "gemini-weekly", "remaining_fraction": 0.42}, {"id": "gemini-5h", "remaining_fraction": 1}]}]}}}
    (folder / "agy").write_text(f"#!/bin/sh\ncat <<'END'\n{json.dumps(usage)}\nEND\n")
    (folder / "agy").chmod(0o755)
    brief = tmp_path / "brief.md"
    env = {"PATH": f"{folder}:/usr/bin:/bin", "HOME": str(tmp_path), "CODEX_HOME": str(tmp_path / "codex"),
           "AGENT_QUOTA_HOME": str(tmp_path / "quota")}
    return env, brief


def test_quota_missing_stale_and_reset(tmp_path):
    now = 2_000_000_000
    assert quota.claude_snapshot(tmp_path, now)["seven_day"] is None
    assert quota.codex_snapshot(tmp_path, now)["seven_day"] is None
    assert quota.stale(now - 6 * 3600 - 1, now + 10, now)
    assert quota.stale(now - 10, now - 1, now)
    assert not quota.stale(now - 10, now + 1, now)
    (tmp_path / "claude.json").write_text(json.dumps({"captured_at": now - 1, "rate_limits": {
        "five_hour": {"used_percentage": 25, "resets_at": now + 1},
        "seven_day": {"used_percentage": 40, "resets_at": now + 1}}}))
    snapshot = quota.claude_snapshot(tmp_path, now)
    assert "five_hour" not in snapshot and snapshot["seven_day"] == 40
    assert snapshot["stale"] is False
    sessions = tmp_path / "sessions/2026/11/07"
    sessions.mkdir(parents=True)
    path = sessions / "rollout-test.jsonl"
    path.write_text(json.dumps({"type": "event_msg", "timestamp": now - 7 * 3600, "payload": {
        "type": "token_count", "rate_limits": {
            "primary": {"window_minutes": 300, "used_percent": 99},
            "secondary": {"window_minutes": 10080, "used_percent": 12, "resets_at": now + 100}}}}) + "\n")
    snapshot = quota.codex_snapshot(tmp_path, now)
    assert snapshot["seven_day"] == 12 and snapshot["stale"] is True


def test_claude_usage_comes_from_the_newest_job_or_status_line(tmp_path):
    now = 2_000_000_000
    def job(name, share, at, **window):
        run = tmp_path / "runs" / name
        run.mkdir(parents=True)
        (run / "events.jsonl").write_text('{"type":"system"}\ntorn "rate_limit_event"\n' + json.dumps(
            {"type": "rate_limit_event", "written_at": quota.iso(at), "rate_limit_info": {"unifiedWindows": {
                "seven_day": {"utilization": share, "resetsAt": now + 60, **window}}}}) + "\n")
    snapshot = lambda: quota.claude_snapshot(tmp_path, now, tmp_path / "runs")
    assert snapshot()["seven_day"] is None
    job("20330518T010000-ask-a", 0.45, now - 100)
    job("20330518T020000-ask-b", 0.44, now - 200)
    job("20330518T030000-ask-c", "none", now - 1)
    (tmp_path / "claude.json").write_text(json.dumps({"captured_at": now - 9999, "rate_limits": {
        "seven_day": {"used_percentage": 3, "resets_at": now + 60}}}))
    found = snapshot()
    assert found["seven_day"] == 45 and not found["stale"] and found["seven_day_resets_at"] == quota.iso(now + 60)
    (tmp_path / "claude.json").write_text(json.dumps({"captured_at": now - 1, "rate_limits": {
        "seven_day": {"used_percentage": 46, "resets_at": now + 60}}}))
    assert snapshot()["seven_day"] == 46


def test_quota_reset_times_and_threshold_rounding(tmp_path, monkeypatch, capsys):
    now = 2_000_000_000
    assert quota.used(90.04) == 90.1 and quota.used(90) == 90 and quota.used(46) == 46
    assert quota.used(100 - 0.993 * 100) == 0.7
    assert quota.iso(now) == "2033-05-18T03:33:20Z" and quota.iso("2026-12-08T10:00:41Z") == "2026-12-08T10:00:41Z"
    for bad in (10**400, float("inf"), float("nan"), True, "r1", None):
        assert quota.iso(bad) is None and quota.timestamp(bad) is None
    (tmp_path / "claude.json").write_text(json.dumps({"captured_at": now - 1, "rate_limits": {
        "seven_day": {"used_percentage": 96, "resets_at": 10**400}}}))
    snapshot = quota.claude_snapshot(tmp_path, now)
    assert snapshot["seven_day"] == 96 and snapshot["seven_day_resets_at"] is None
    sessions = tmp_path / "sessions/2026/11/07"
    sessions.mkdir(parents=True)
    (sessions / "rollout-a.jsonl").write_text(json.dumps({"type": "event_msg", "timestamp": now - 5, "payload": {
        "type": "token_count", "rate_limits": {"secondary": {"window_minutes": 10080, "used_percent": 12,
                                                             "resets_at": now + 3600}}}}) + "\n")
    snapshot = quota.codex_snapshot(tmp_path, now)
    assert snapshot["seven_day_resets_at"] == quota.iso(now + 3600) and snapshot["stale"] is False
    # The clock is read after the slow agy lookup: a reset passing during it marks the receipt stale.
    (tmp_path / "claude.json").write_text(json.dumps({"captured_at": now - 1, "rate_limits": {
        "seven_day": {"used_percentage": 96, "resets_at": now + 1}}}))
    clock = [now]
    monkeypatch.setattr(quota.time, "time", lambda: clock[0])
    monkeypatch.setattr(quota, "agy_snapshot", lambda: clock.__setitem__(0, now + 2) or {})
    monkeypatch.setenv("AGENT_QUOTA_HOME", str(tmp_path))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "none"))
    monkeypatch.delenv("AGENT_LOCAL_ONLY", raising=False)
    assert quota.main([]) == 0
    assert capsys.readouterr().out.startswith("claude 7d 96% stale |")


def test_quota_scans_at_most_twenty_newest_files(tmp_path):
    sessions = tmp_path / "sessions/2026/11/07"
    sessions.mkdir(parents=True)
    for i in range(21):
        path = sessions / f"rollout-{i}.jsonl"
        path.write_text(json.dumps({"type": "event_msg", "payload": {"type": "token_count", "rate_limits": {
            "primary": {"window_minutes": 10080, "used_percent": 20}}}}) + "\n" if i == 0 else "{}\n")
        os.utime(path, (1000 + i, 1000 + i))
    assert quota.codex_snapshot(tmp_path, 1100)["seven_day"] is None


def test_quota_index_rescans_only_changed_files_and_rechecks_resets(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions/2026/11/07"
    sessions.mkdir(parents=True)
    index = tmp_path / "quota/readings.json"
    now = 2_000_000_000
    def row(captured, used):
        return json.dumps({"timestamp": captured, "type": "event_msg", "payload": {
            "type": "token_count", "rate_limits": {"primary": {
                "window_minutes": 10080, "used_percent": used, "resets_at": now + 10}}}}) + "\n"
    first = sessions / "rollout-one.jsonl"
    second = sessions / "rollout-two.jsonl"
    first.write_text(row(now - 1, 75) + row(now - 100, 95))
    second.write_bytes(b'{"text":"private message"}\n\xff\n' +
                       row(now, 80).replace("token_count", r"token_\u0063ount").encode())
    scan = quota.rollout_reading
    scans = []
    def count(src, mtime):
        scans.append(Path(src.name))
        return scan(src, mtime)
    monkeypatch.setattr(quota, "rollout_reading", count)
    assert quota.codex_snapshot(tmp_path, now, index)["seven_day"] == 80
    assert index.stat().st_mode & 0o777 == 0o600
    assert all(x not in index.read_text() for x in ("private", "rollout", "sessions", "event_msg"))
    before = index.stat().st_ino
    assert quota.codex_snapshot(tmp_path, now+10, index)["stale"]
    assert len(scans) == 2 and index.stat().st_ino == before
    mtime = second.stat().st_mtime_ns
    replacement = sessions / "tmp"
    replacement.write_bytes(second.read_bytes().replace(b": 80,", b": 93,"))
    os.utime(replacement, ns=(mtime, mtime))
    os.replace(replacement, second)
    assert quota.codex_snapshot(tmp_path, now, index)["seven_day"] == 93
    assert len(scans) == 3 and scans[-1] == second
    second.unlink()
    assert quota.codex_snapshot(tmp_path, now, index)["seven_day"] == 75
    assert len(scans) == 3 and len(json.loads(index.read_bytes())) == 1
    with first.open("a") as f:
        f.write(row(now + 2, 90.04))
    assert quota.codex_snapshot(tmp_path, now + 2, index)["seven_day"] == 90.1
    assert len(scans) == 4 and scans[-1] == first
    index.write_text("{")
    assert quota.codex_snapshot(tmp_path, now+2, index)["seven_day"] == 90.1
    assert len(scans) == 5
    # A read-only or unavailable index must not make quota unknown.
    index.unlink()
    index.mkdir()
    assert quota.codex_snapshot(tmp_path, now+2, index)["seven_day"] == 90.1
    assert len(scans) == 6 and list(index.parent.iterdir()) == [index]


def test_quota_does_not_cache_a_changing_rollout(tmp_path, monkeypatch):
    sessions = tmp_path / "sessions/2026/11/07"
    sessions.mkdir(parents=True)
    index = tmp_path / "index.json"
    p = sessions / "rollout-one.jsonl"
    p.write_text("{}\n")
    def grow(src, mtime):
        p.write_text("{}\n{}\n")
        return []
    monkeypatch.setattr(quota, "rollout_reading", grow)
    assert quota.codex_snapshot(tmp_path, 0, index)["seven_day"] is None
    assert not index.exists()


def test_statusline_coalesces_repeats_but_refreshes_changed_stale_and_corrupt(tmp_path):
    status = load("statusline", STATUS)
    path = tmp_path / "claude.json"
    limits = {"seven_day": {"used_percentage": 4}}
    status.save_limits(tmp_path, "one", limits)
    stamp = path.stat().st_ino
    for _ in range(25):
        status.save_limits(tmp_path, "one", limits)
        assert path.stat().st_ino == stamp
    assert path.stat().st_mode & 0o777 == 0o600
    status.save_limits(tmp_path, "two", limits)
    assert json.loads(path.read_bytes())["session_id"] == "two"
    limits["seven_day"]["used_percentage"] = 91
    status.save_limits(tmp_path, "two", limits)
    fresh = json.loads(path.read_bytes())
    assert fresh["rate_limits"] == limits
    for broken in ("{", json.dumps(dict(fresh, captured_at="2020-01-01T00:00:00+00:00")),
                   json.dumps(dict(fresh, captured_at="2100-01-01T00:00:00+00:00"))):
        path.write_text(broken)
        status.save_limits(tmp_path, "two", limits)
        assert path.read_text() != broken
        assert quota.claude_snapshot(tmp_path, time.time())["seven_day"] == 91
    assert list(tmp_path.iterdir()) == [path]


def test_statusline_snapshot_omission_and_bad_input(environment):
    env, _ = environment
    data = {"model": {"display_name": "Opus 5.5"}, "workspace": {"current_dir": "/tmp/project"},
            "session_id": "test", "rate_limits": {"five_hour": {"used_percentage": 25}, "seven_day": {"used_percentage": 40}}}
    p = subprocess.run([sys.executable, str(STATUS)], input=json.dumps(data), env=env, capture_output=True, text=True)
    assert p.returncode == 0
    path = Path(env["AGENT_QUOTA_HOME"]) / "claude.json"
    previous = path.read_bytes()
    for value in ('{"model":{"display_name":"Opus"}}', "invalid"):
        p = subprocess.run([sys.executable, str(STATUS)], input=value, env=env, capture_output=True, text=True)
        assert p.returncode == 0
        assert path.read_bytes() == previous
    p = subprocess.run([sys.executable, str(QUOTA)], env=env, capture_output=True, text=True)
    assert p.returncode == 0
    assert p.stdout.strip() == "claude 7d 40% | codex 7d unknown | agy gemini 7d 58% 5h 0% used"
    p = subprocess.run([sys.executable, str(QUOTA)], env=dict(env, AGENT_LOCAL_ONLY="1"), capture_output=True, text=True)
    assert p.stdout.strip() == "claude 7d 40% | codex 7d unknown used"
    p = subprocess.run([sys.executable, str(QUOTA)], env=dict(env, PATH="/usr/bin:/bin"), capture_output=True, text=True)
    assert p.stdout.strip() == "claude 7d 40% | codex 7d unknown | agy unknown used"


def test_statusline_shows_fleet_markers(environment, tmp_path, monkeypatch):
    env, _ = environment
    env = dict(env, XDG_STATE_HOME=str(tmp_path / "state"))
    markers = tmp_path / "state/decent-angl"
    markers.mkdir(parents=True)
    data = json.dumps({"model": {"display_name": "Opus"}, "workspace": {"current_dir": "/x/repo"}})
    run = lambda: subprocess.run([sys.executable, str(STATUS)], input=data, env=env, capture_output=True, text=True).stdout.strip()
    assert run() == "Opus · repo"
    (markers / "config-drift").write_text("")  # empty markers do not count
    assert run() == "Opus · repo"
    (markers / "config-drift").write_text("x\n")
    (markers / "config-pending").write_text("held\n")
    assert run() == "Opus · repo · fleet: config drift, config pending"
    status = load("claude_statusline", STATUS)
    production = tmp_path / "production-down"
    production.write_text("lost\n")
    monkeypatch.setattr(status, "FLEET_MARKERS", (*status.FLEET_MARKERS[:3], (str(production), "nous inference down")))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert status.fleet() == "fleet: config drift, config pending, nous inference down"


def test_quota_explicit_no_snapshot(environment):
    env, _ = environment
    p = subprocess.run([sys.executable, str(QUOTA)], env=env, capture_output=True, text=True)
    assert p.returncode == 0
    assert p.stdout.startswith("claude no-snapshot |")


@pytest.mark.parametrize("pool", ["codex", "claude"])
def test_agent_quota_pool_does_not_probe_agy(environment, pool):
    env, brief = environment
    agy = Path(env["PATH"].split(os.pathsep)[0]) / "agy"
    called = brief.with_name("agy-called")
    env["AGY_MARKER"] = str(called)
    agy.write_text('#!/bin/sh\ntouch "$AGY_MARKER"\nexit 1\n')
    p = subprocess.run([sys.executable, str(QUOTA), "--json", "--pool", pool], env=env,
                       capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    assert json.loads(p.stdout).keys() == {pool}
    assert not called.exists()


def test_agy_wrapper_refuses_zero_cloud_sessions(tmp_path):
    wrapper = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_agy"
    p = subprocess.run(["sh", str(wrapper), "-p", "hi"], env={"PATH": "/usr/bin:/bin", "AGENT_LOCAL_ONLY": "1"},
                       capture_output=True, text=True)
    assert p.returncode == 3 and "AGENT_LOCAL_ONLY" in p.stderr


@pytest.mark.parametrize("stdout, code", [
    ('{"status":"ERROR","command":{"data":{"groups":[{"buckets":[{"id":"gemini-weekly","remaining_fraction":0.7}]}]}}}', 0),
    ('{"status":"SUCCESS","command":{"data":{"groups":[{"buckets":[{"id":"gemini-weekly","remaining_fraction":0.7}]}]}}}', 7),
    ("[" * 100000, 0)])
def test_agy_quota_is_unknown_when_usage_fails(tmp_path, monkeypatch, stdout, code):
    agy = tmp_path / "agy"
    (tmp_path / "out.txt").write_text(stdout)
    agy.write_text(f"#!/bin/sh\ncat '{tmp_path / 'out.txt'}'\nexit {code}\n")
    agy.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/usr/bin:/bin")
    assert quota.agy_snapshot() == {}


def test_agy_quota_reports_only_gemini_used(monkeypatch, capsys):
    usage = {"status": "SUCCESS", "command": {"data": {"groups": [{"buckets": [
        {"id": "gemini-weekly", "remaining_fraction": 0.25, "reset_time": "r1"},
        {"id": "3p-weekly", "remaining_fraction": 0.5}, {"id": "3p-5h", "remaining_fraction": 1}]}]}}}
    monkeypatch.setattr(quota.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(usage), ""))
    monkeypatch.delenv("AGENT_LOCAL_ONLY", raising=False)
    assert quota.main(["--json"]) == 0
    agy = {
        "gemini": {"seven_day": 75, "seven_day_resets_at": "r1"},
        "buckets": [
            {"group": None, "id": "gemini-weekly", "window": None, "remaining_fraction": 0.25, "reset_time": "r1"},
            {"group": None, "id": "3p-weekly", "window": None, "remaining_fraction": 0.5, "reset_time": None},
            {"group": None, "id": "3p-5h", "window": None, "remaining_fraction": 1, "reset_time": None},
        ],
    }
    assert json.loads(capsys.readouterr().out)["agy"] == agy
    assert quota.main(["--json", "--pool", "agy"]) == 0
    assert json.loads(capsys.readouterr().out) == {"agy": agy}
    assert quota.main([]) == 0
    line = capsys.readouterr().out
    assert "agy gemini 7d 75% 5h unknown" in line and "agy claude" not in line and line.rstrip().endswith("used")



def test_agent_quota_json_includes_raw_agy_buckets_unrounded(monkeypatch, capsys):
    usage = {
        "status": "SUCCESS",
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "id": "gemini-weekly",
                                "window": "weekly",
                                "remaining_fraction": 0.8719227313995361,
                                "reset_time": "2026-12-16T17:45:27Z",
                            },
                            {
                                "id": "gemini-5h",
                                "window": "5h",
                                "remaining_fraction": 0.9355595707893372,
                                "reset_time": "2026-12-10T03:45:27Z",
                            },
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [
                            {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1},
                            {"id": "3p-5h", "window": "5h", "remaining_fraction": 1},
                        ],
                    },
                ]
            },
        },
    }
    monkeypatch.setattr(quota.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(usage), ""))
    monkeypatch.delenv("AGENT_LOCAL_ONLY", raising=False)
    assert quota.main(["--json"]) == 0
    agy = json.loads(capsys.readouterr().out)["agy"]
    assert agy["gemini"] == {
        "seven_day": 12.9,
        "seven_day_resets_at": "2026-12-16T17:45:27Z",
        "five_hour": 6.5,
        "five_hour_resets_at": "2026-12-10T03:45:27Z",
    }
    assert agy["buckets"] == [
        {
            "group": "Gemini Models",
            "id": "gemini-weekly",
            "window": "weekly",
            "remaining_fraction": 0.8719227313995361,
            "reset_time": "2026-12-16T17:45:27Z",
        },
        {
            "group": "Gemini Models",
            "id": "gemini-5h",
            "window": "5h",
            "remaining_fraction": 0.9355595707893372,
            "reset_time": "2026-12-10T03:45:27Z",
        },
        {
            "group": "Claude and GPT models",
            "id": "3p-weekly",
            "window": "weekly",
            "remaining_fraction": 1,
            "reset_time": None,
        },
        {
            "group": "Claude and GPT models",
            "id": "3p-5h",
            "window": "5h",
            "remaining_fraction": 1,
            "reset_time": None,
        },
    ]

    # When agy is skipped (AGENT_LOCAL_ONLY=1), buckets is [].
    monkeypatch.setenv("AGENT_LOCAL_ONLY", "1")
    assert quota.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agy"] == {"buckets": []}

    # When agy is unknown (failed /usage), buckets is [].
    monkeypatch.delenv("AGENT_LOCAL_ONLY", raising=False)
    monkeypatch.setattr(quota.subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, 1, "", "boom"))
    assert quota.main(["--json"]) == 0
