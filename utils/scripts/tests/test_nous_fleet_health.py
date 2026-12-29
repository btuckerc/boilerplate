"""No SSH or actual service calls. Simulate clock changes, errors, drift and live checks."""
from datetime import datetime, timezone
import io
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


ROOT = Path(__file__).resolve().parents[3]
health = runpy.run_path(str(ROOT / "home/dot_local/bin/executable_nous-fleet-health"))
main = health["main"]
env = main.__globals__
NOW = 1797000000
HOSTS = ("macbook", "macmini", "omarchy", "nous")


def stamp(age=0):
    return datetime.fromtimestamp(NOW - age * 3600, timezone.utc).isoformat()


def probes():
    for name in HOSTS:
        if name == "omarchy":
            yield {"machine": name, "unavailable": True, "issues": ["unreachable"]}
            continue
        pins = {key: dict(ok=True, source="1.2.3", applied="1.2.3", binary="1.2.3", version_ok=True)
                for key in ("codex", "claude", "omp", "chezmoi", "antigravity")}
        issues = []
        if name == "nous":
            pins["antigravity"].update(ok=False, binary="1.2.4")
            issues.append(env["AGY"])
        yield {"machine": name, "issues": issues, "checked_at": stamp(), "pins": pins, "sync": "private details"}


def records():
    data = {}
    for job in (*env["JOBS"], "nous-fleet-health"):
        data[job + ".timer"] = dict(LoadState="loaded", ActiveState="active")
        data[job + ".service"] = dict(LoadState="loaded", ActiveState="inactive", Result="success",
                                     ExecMainExitTimestamp="Thu 2026-12-10 22:40:00 UTC")
    return data


@pytest.fixture
def setup(tmp_path, monkeypatch):
    inv, cache = tmp_path / "fleet.json", tmp_path / "state/health.json"
    inv.write_text(json.dumps(dict(hosts=[dict(id=h) for h in HOSTS])))
    collect = Mock(return_value=list(probes()))
    units = records()
    for job in env["JOBS"]:
        units[job + ".service"]["ExecMainExitTimestamp"] = datetime.fromtimestamp(
            NOW-86400, timezone.utc).strftime("%a %Y-%m-%d %H:%M:%S UTC")
    for key, value in dict(INVENTORY=inv, CACHE=cache, disk_trend=lambda now: (0, ""), collect=collect, units=lambda: units,
                           time=SimpleNamespace(time=lambda: NOW), local_checks=lambda *a: None).items():
        monkeypatch.setitem(env, key, value)
    return cache, inv, collect, units


def test_hourly_snapshot_is_private_and_live_mode_does_not_replace_it(setup, capsys):
    cache, inv, collect, units = setup
    assert main(["--refresh"]) == 0
    assert cache.stat().st_mode & 0o777 == 0o600
    assert "private details" not in cache.read_text()
    before = cache.read_bytes()
    assert main(["--check"]) == 0
    assert capsys.readouterr().out == ""
    collect.assert_called_once()
    assert main([]) == 0
    text = capsys.readouterr().out
    assert "hourly sample" in text and "omarchy" in text and "install pin 1.2.3" in text
    collect.return_value[0]["issues"].append("missing backup")
    assert main(["--live", "--check"]) == 1
    assert "macbook · missing backup" in capsys.readouterr().out
    assert cache.read_bytes() == before
    assert collect.call_count == 2


@pytest.mark.parametrize("cause", ["age", "future", "bad", "missing", "partial", "mismatch", "stale_remote",
                                  "missing_pin", "updater_failed", "different_inventory", "bad_version"])
def test_invalid_cache_or_failed_update_reprobes(setup, cause):
    cache, inv, collect, units = setup
    assert main(["--refresh"]) == 0
    snapshot = json.loads(cache.read_text())
    if cause == "age":
        snapshot["start"] = NOW - 7201
    elif cause == "future":
        snapshot["start"] = NOW + 1
    elif cause == "partial":
        snapshot["rows"].pop()
    elif cause == "mismatch":
        snapshot["rows"][0]["machine"] = "macmini"
    elif cause == "stale_remote":
        snapshot["rows"][0]["checked_at"] = stamp(3)
    elif cause == "missing_pin":
        del snapshot["rows"][0]["pins"]["claude"]
    elif cause == "updater_failed":
        units["nous-fleet-health.service"]["Result"] = "timeout"
    elif cause == "different_inventory":
        inv.write_text(inv.read_text() + "\n")
    elif cause == "bad_version":
        snapshot["rows"][0]["pins"]["omp"]["binary"] = None
    cache.write_text(json.dumps(snapshot) if cause != "bad" else "{")
    if cause == "missing":
        cache.unlink()
    assert main(["--check"]) == 0
    assert collect.call_count == 2


def test_failed_probe_does_not_renew_evidence_or_hide_faults(setup, capsys):
    cache, inv, collect, units = setup
    assert main(["--refresh"]) == 0
    before = cache.stat().st_ino
    collect.side_effect = OSError
    assert main(["--refresh"]) == 2
    assert cache.stat().st_ino == before
    units["nous-git-mirror.service"]["Result"] = "exit-code"
    units["nous-disk-hygiene.timer"]["ActiveState"] = "inactive"
    units["vision-backup-check.service"]["ExecMainExitTimestamp"] = "Mon 2026-01-05 10:00:00 UTC"
    assert main(["--live", "--check"]) == 1
    output = capsys.readouterr().out
    assert all(s in output for s in ["mirror failed", "hygiene.timer inactive", "check overdue", "UNKNOWN"])


def test_required_host_and_malformed_live_records_never_pass(setup):
    cache, inv, collect, units = setup
    collect.return_value[0] = dict(machine="macbook", unavailable=True, issues=["unreachable"])
    assert main(["--check"]) == 2
    collect.return_value[0] = dict(machine="macbook", issues=[], pins={})
    assert main(["--refresh"]) == 2
    assert not cache.exists()
    inv.write_text('{"hosts":[{"id":"nous"}]}')
    assert main(["--check"]) == 2


@pytest.mark.parametrize("change", [dict(applied="1.2.0"), dict(binary=None), dict(binary="1.2.0"),
                                    dict(binary="bad"), dict(version_ok=False)])
def test_only_successful_self_update_can_be_advisory(setup, change):
    setup[2].return_value[-1]["pins"]["antigravity"].update(change)
    assert main(["--check"]) == 1


def test_local_probes_and_thresholds(monkeypatch):
    monkeypatch.setattr(env["os"].path, "ismount", lambda p: True)
    monkeypatch.setattr(env["shutil"], "disk_usage", lambda p: SimpleNamespace(free=110 * 2**30))
    state = SimpleNamespace(stdout="active\ninactive\ninactive\n")
    monkeypatch.setattr(env["subprocess"], "run", lambda *a, **kw: state)
    def fetch(url, timeout):
        stream = io.BytesIO(b"" if url.endswith("health") else b'{"data":[{"id":"model"}]}')
        stream.status = 200
        return stream
    monkeypatch.setitem(env, "urlopen", fetch)
    bad, missing = [], []
    health["local_checks"](NOW, bad, missing)
    assert not bad and not missing
    monkeypatch.setattr(env["os"].path, "ismount", lambda p: p != "/srv/workspaces")
    monkeypatch.setattr(env["shutil"], "disk_usage", lambda p: SimpleNamespace(free=109 * 2**30))
    state.stdout = "inactive\nactive\ninactive\n"
    fetch = Mock(side_effect=OSError)
    monkeypatch.setitem(env, "urlopen", fetch)
    health["local_checks"](NOW, bad, missing)
    assert len(bad) == 2 and not missing
    assert any("unmounted" in f for f in bad)
    fetch.assert_not_called()
    state.stdout = "active\ninactive\ninactive\n"
    health["local_checks"](NOW, [], missing)
    assert len(missing) == 1 and "inference" in missing[-1]

@pytest.mark.parametrize("outcome", ["healthy", "http", "ssh", "both"])
def test_remote_inference_preserves_coverage_and_uses_cache(setup, outcome, capsys):
    cache, inv, collect, units = setup
    hosts = json.loads(inv.read_text())["hosts"]
    hosts[-1]["role"] = "inference"  # Nous remains the local workstation probe.
    hosts.append({"id": "compute", "role": "inference"})
    inv.write_text(json.dumps({"hosts": hosts}))
    probe = {"machine": "compute", "role": "inference", "checked_at": stamp(), "ssh_ok": True,
             "services": {"inference": "active"}, "models": [{"id": "private-model"}],
             "inference_url": "private-host", "issues": []}
    if outcome in ("ssh", "both"):
        probe = dict(machine="compute", role="inference", checked_at=stamp(),
                     ssh_ok=False, issues=["SSH or inference host inspection failed"])
    if outcome == "http":
        probe.pop("models")
        probe["issues"].append("inference HTTP health or model inventory unavailable")
    if outcome == "both":
        collect.return_value[0]["issues"].append("unrelated fault")
    collect.return_value.append(probe)
    code = {"healthy": 0, "http": 1, "ssh": 2, "both": 1}[outcome]
    assert main(["--refresh"]) == code
    assert "private-" not in cache.read_text()
    assert main(["--check"]) == code
    text = capsys.readouterr().out
    assert ("FAULT compute" in text) == (outcome == "http")
    assert ("UNKNOWN compute" in text) == (outcome in ("ssh", "both"))
    assert ("FAULT macbook" in text) == (outcome == "both")
    collect.assert_called_once()
    state = json.loads(cache.read_text())
    state["rows"][0] = dict(state["rows"][-1], machine="macbook")
    cache.write_text(json.dumps(state))
    assert main(["--check"]) == code
    assert collect.call_count == 2


def test_refresh_mails_low_disks_only(setup, monkeypatch, capsys):
    low = "/srv/models below 110 GiB free"
    monkeypatch.setitem(env, "local_checks", lambda now, bad, missing: bad.extend([low, "/ unmounted", "llama.service inactive"]))
    monkeypatch.setattr(env["shutil"], "disk_usage", lambda p: SimpleNamespace(free=100 * 2**30))
    run = Mock()
    monkeypatch.setattr(env["subprocess"], "run", run)
    assert main(["--check"]) == 1
    run.assert_not_called()
    assert main(["--refresh"]) == 1
    assert run.call_count == 1
    assert run.call_args.args[0][1:] == ["--once-per", "disk-low-srv-models:1d", "nous disk low: " + low]
    assert "100 GiB" in run.call_args.kwargs["input"]
    run.side_effect = OSError
    assert main(["--refresh"]) == 1
    assert "disk alert not sent" in capsys.readouterr().err


def test_low_main_disk_starts_the_cleanup(setup, monkeypatch):
    monkeypatch.setitem(env, "local_checks", lambda now, bad, missing: bad.append("/ below 25 GiB free"))
    run = Mock()
    monkeypatch.setattr(env["subprocess"], "run", run)
    main(["--refresh"])
    assert run.call_args_list[0].args[0] == ["systemctl", "--user", "start", "--no-block", "nous-disk-hygiene.service"]
    assert "disk-low-:1d" in run.call_args_list[1].args[0]


@pytest.mark.parametrize("free, starts", [(99, True), (110, False)])
def test_models_disk_starts_the_cleanup_below_100(setup, monkeypatch, free, starts):
    monkeypatch.setitem(env, "local_checks", lambda now, bad, missing: bad.append("/srv/models below 110 GiB free"))
    monkeypatch.setattr(env["shutil"], "disk_usage", lambda p: SimpleNamespace(free=free * 2**30))
    run = Mock()
    monkeypatch.setattr(env["subprocess"], "run", run)
    main(["--refresh"])
    assert (run.call_args_list[0].args[0][0] == "systemctl") is starts


def test_fast_drop_mails_what_grew(tmp_path, monkeypatch):
    monkeypatch.setitem(env, "TREND", tmp_path / "disk.json")
    free = SimpleNamespace(free=90 * 2**30)
    monkeypatch.setattr(env["shutil"], "disk_usage", lambda p: free)
    gib = 2**20
    monkeypatch.setitem(env, "folder_sizes", lambda: {"/": 60 * gib, "/tmp": gib})
    assert health["disk_trend"](NOW) == (0, "")
    free.free = 78 * 2**30
    monkeypatch.setitem(env, "folder_sizes", lambda: {"/": 72 * gib, "/tmp": 13 * gib, "/tmp/sdk": 12 * gib})
    lost, grew = health["disk_trend"](NOW + 3600)
    assert lost == 12 and "+12.0 GiB  /tmp/sdk" in grew and "GiB  /tmp\n" not in grew
    run = Mock()
    monkeypatch.setattr(env["subprocess"], "run", run)
    health["alert"]([], lost, grew)
    assert run.call_args.args[0][1:] == ["--once-per", "disk-drop:1d", "nous disk: / lost 12 GiB in a day"]
    assert "/tmp/sdk" in run.call_args.kwargs["input"]
    assert health["disk_trend"](NOW + 86400 + 7200)[0] == 0  # The old peak ages out.
    run.reset_mock()
    health["alert"]([], 9, "")
    run.assert_not_called()
