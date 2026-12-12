import json
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


SCRIPT = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_agent-report"


@pytest.fixture
def report_env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    state = tmp_path / "state"
    root = state / "agent-runs"
    root.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_RUN_HOME", str(root))
    monkeypatch.delenv("AGENT_REPORT_TOOLING", raising=False)
    return home, root


def receipt(root, run, repo, lane, hours, *, age=0.5, result=None, **overrides):
    directory = root / run
    directory.mkdir(parents=True)
    ended = datetime.now(timezone.utc) - timedelta(days=age)
    started = ended - timedelta(hours=hours)
    meta = {
        "run": run, "lane": lane, "model": "test-model", "repo": str(repo),
        "started_at": started.isoformat(), "ended_at": ended.isoformat(), "state": "ok",
        **overrides,
    }
    (directory / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
    if result is not None:
        (directory / "result.json").write_text(json.dumps(result), encoding="utf-8")


def invoke(*args):
    process = subprocess.run([str(SCRIPT), *args], capture_output=True, text=True, check=True)
    assert process.stderr == ""
    return process.stdout


def test_grouping_verdicts_and_tooling_split(report_env, monkeypatch):
    home, root = report_env
    monkeypatch.setenv("AGENT_REPORT_TOOLING", " external-support, , internal-tools ")
    receipt(root, "ask", home / "src/boilerplate", "ask", 1.5)
    receipt(root, "sol", home / "src/boilerplate-wt/task", "sol", 1.5)
    receipt(root, "pass", "/srv/workspaces/repos/boilerplate", "audit", 0.5,
            result={"verdict": "PASS", "accepted": True})
    receipt(root, "block", "/srv/workspaces/repos/worktrees/agent/boilerplate-20261130T160000-sol-task",
            "audit", 0.5, state="blockers", result={"verdict": "BLOCK", "accepted": True})
    receipt(root, "unaccepted", home / ".local/state/council/session/input", "audit", 2,
            state="unverified", result={"verdict": "PASS", "accepted": False})
    receipt(root, "unverified", home / ".local/state/council/another-session", "audit", 1,
            state="unverified", result={"verdict": "UNVERIFIED", "accepted": False})
    receipt(root, "product", "/srv/workspaces/repos/worktrees/agent/flight-plan-20261130T180000-local-task",
            "local", 6)
    receipt(root, "support", "/other/projects/external-support", "sol", 1)
    receipt(root, "scratch", "/tmp/tree2", "ask", 2)
    (home / "src/flight-plan").mkdir(parents=True)

    formatted = invoke()
    assert "| Project | Runs (ask/audit/sol/astra/neon/local) | Wall hours | Audits (PASS/BLOCK/UNVERIFIED) |" in formatted
    assert "| boilerplate | 1/2/1/0/0/0 | 4.00 | 1/1/0 |" in formatted
    assert "| council | 0/2/0/0/0/0 | 3.00 | 0/0/2 |" in formatted
    assert "| flight-plan | 0/0/0/0/0/1 | 6.00 | 0/0/0 |" in formatted
    assert "| **Total** | 2/4/2/0/0/1 | 16.00 | 1/1/2 |" in formatted
    assert "All dates · 0 running, 0 abandoned, 0 unreadable receipts" in formatted
    assert "Summed runtime · workers 8.50 h, consults 3.50 h, audits 4.00 h" in formatted
    assert ("Product: 6.00 h (1 runs); tooling: 8.00 h (7 runs); unattributed: 2.00 h (1 runs). "
            "Product share: 37.5% of wall hours.") in formatted

    data = json.loads(invoke("--json"))
    assert set(data["projects"]) == {"boilerplate", "council", "other:external-support", "flight-plan", "other:tree2"}
    assert data["totals"] == {
        "runs_by_lane": {"ask": 2, "audit": 4, "sol": 2, "astra": 0, "neon": 0, "local": 1},
        "wall_hours": 16.0,
        "audits": {"PASS": 1, "BLOCK": 1, "UNVERIFIED": 2},
    }
    assert data["tooling_vs_product"] == {
        "tooling": {"runs": 7, "wall_hours": 8.0},
        "product": {"runs": 1, "wall_hours": 6.0},
        "unattributed": {"runs": 1, "wall_hours": 2.0},
        "product_share_percent": pytest.approx(100 * 6 / 16),
    }


def test_day_window_and_skipped_receipts(report_env):
    home, root = report_env
    receipt(root, "recent", home / "src/recent", "ask", 24, age=1.5)
    receipt(root, "this-week", home / "src/this-week", "sol", 2, age=5)
    receipt(root, "old", home / "src/old", "sol", 3, age=8)
    receipt(root, "future", home / "src/future", "ask", 1, age=-1)
    receipt(root, "running", home / "src/recent", "local", 1, state="running", ended_at=None)
    receipt(root, "stale", home / "src/recent", "local", 1, state="running", ended_at=None)
    import fcntl
    held = open(root / "running" / "runner.lock", "w")
    fcntl.flock(held, fcntl.LOCK_EX)
    receipt(root, "no-verdict", home / "src/recent", "audit", 1)
    receipt(root, "non-boolean", home / "src/recent", "audit", 1,
            result={"verdict": "PASS", "accepted": 1})
    corrupt = root / "corrupt"
    corrupt.mkdir()
    (corrupt / "meta.json").write_text("{broken", encoding="utf-8")
    (root / "index.jsonl").touch()
    (root / ".slots").mkdir()

    weekly = json.loads(invoke("--json"))
    assert weekly["days"] == 7
    assert set(weekly["projects"]) == {"recent", "this-week"}
    assert weekly["totals"]["wall_hours"] == 26.0
    assert weekly["skipped_receipts"] == 3
    assert weekly["running"] == 1 and weekly["abandoned"] == 1

    two_days = json.loads(invoke("--days", "2", "--json"))
    assert two_days["days"] == 2
    assert set(two_days["projects"]) == {"recent"}
    assert two_days["totals"]["wall_hours"] == 24.0
    assert two_days["skipped_receipts"] == 3


def test_default_state_path_and_empty_report(report_env, monkeypatch):
    home, _ = report_env
    monkeypatch.delenv("AGENT_RUN_HOME")

    data = json.loads(invoke("--json"))
    assert data["projects"] == {}
    assert data["totals"]["wall_hours"] == 0.0
    assert data["tooling_vs_product"]["product_share_percent"] == 0.0
    assert data["skipped_receipts"] == 0

    receipt(home / ".local/state/agent-runs", "local", home / "src/hearth", "local", 1)
    data = json.loads(invoke("--json"))
    assert data["tooling_vs_product"]["tooling"] == {"runs": 1, "wall_hours": 1.0}


def test_councils_credit_their_source_project_and_worktrees_their_repo(report_env):
    home, root = report_env
    (home / "src/herdwick").mkdir(parents=True)
    (home / "src/herd").mkdir(parents=True)
    (home / "src/trivrdy").mkdir(parents=True)
    receipt(root, "seat", home / ".local/state/council/2026-12-01-herdwick-thread-calm/tree-r1", "ask", 1)
    receipt(root, "other", home / ".local/state/council/2026-12-01-setup-review", "ask", 1)
    receipt(root, "wt", "/srv/workspaces/repos/trivrdy-wt/scalability-hillclimb", "audit", 1,
            result={"verdict": "BLOCK", "accepted": True})
    receipt(root, "scratch", "/tmp/runner-fixtures/herdwick", "ask", 1)
    receipt(root, "unlisted", "/srv/workspaces/repos/flight-plan", "sol", 1)
    receipt(root, "container", home / "src", "ask", 1)
    (home / "src/herdwick/.git").mkdir()
    (home / "src/herdwick/docs").mkdir()
    receipt(root, "nested", home / "src/herdwick/docs", "ask", 1)
    data = json.loads(invoke("--json"))
    names = set(data["projects"])
    assert {"herdwick", "council", "trivrdy", "other:herdwick"} <= names and "docs" not in names, data
    assert data["projects"]["herdwick"]["runs_by_lane"]["ask"] == 2
    assert data["tooling_vs_product"]["unattributed"]["runs"] == 2  # the scratch export and ~/src itself
    assert "flight-plan" in data["projects"] and data["tooling_vs_product"]["product"]["runs"] == 4


def test_markdown_never_prints_control_bytes_from_paths(report_env):
    _, root = report_env
    receipt(root, "escape", "/tmp/x/\x1b[2Jcleared", "ask", 1)
    formatted = invoke()
    assert "\x1b" not in formatted and "?[2Jcleared" in formatted


def test_queue_wait_and_accept_checks(report_env):
    _, root = report_env
    receipt(root, "q1", "/srv/workspaces/repos/a", "ask", 1, pool="claude", queued_seconds=30)
    receipt(root, "q2", "/srv/workspaces/repos/a", "ask", 1, pool="claude", queued_seconds=90)
    receipt(root, "w", "/srv/workspaces/repos/a", "sol", 1, pool="codex", queued_seconds=0,
            accept={"check": "pass", "applied": True})
    receipt(root, "w2", "/srv/workspaces/repos/a", "sol", 1, accept={"check": None, "applied": False})
    data = json.loads(invoke("--json"))
    assert data["queue_seconds"]["claude"] == {"runs": 2, "median": 60.0, "max": 90.0}
    assert data["accept_checks"]["pass"] == 1 and sum(data["accept_checks"].values()) == 1
    assert "Slot wait by pool" in invoke() and "check pass 1" in invoke()


def test_astra_lane_counts_as_worker(report_env):
    _, root = report_env
    receipt(root, "astra-run", "/srv/workspaces/repos/worktrees/agent/flight-plan-20261211T120000-astra-task",
            "astra", 2.5, pool="codex")
    formatted = invoke()
    assert "| flight-plan | 0/0/0/1/0/0 | 2.50 | 0/0/0 |" in formatted
    assert "Summed runtime · workers 2.50 h, consults 0.00 h, audits 0.00 h" in formatted
    data = json.loads(invoke("--json"))
    assert data["totals"]["runs_by_lane"]["astra"] == 1
    assert data["hours_by_kind"] == {"workers": 2.5, "review": 0.0}
    assert data["tooling_vs_product"]["product"] == {"runs": 1, "wall_hours": 2.5}


def test_worker_outcomes_and_checks_are_independent(report_env):
    home, root = report_env
    repo = home / "src/example"
    for run, applied, outcome, check in [
        ("clean", True, "accepted", "pass"), ("late", True, "rejected", "timeout"),
        ("bad", True, "rejected", "fail"), ("conflict", False, "rejected", None),
        ("pending", True, None, None), ("changed", True, "rejected", "pass"),
    ]:
        receipt(root, run, repo, "neon", 1,
                accept=dict(applied=applied, check=check, outcome=outcome))
    receipt(root, "lost", repo, "astra", 2, state="timeout")
    receipt(root, "manual", repo, "sol", 1)
    receipt(root, "old", repo, "local", 1, age=10)
    receipt(root, "consult", repo, "ask", 1)
    receipt(root, "audit", home / ".local/state/model-eval/project", "audit", 2,
            state="cancelled", result={"verdict": "PASS", "accepted": False})
    data = json.loads(invoke("--json"))
    assert data["worker_outcomes"] == {
        "accepted": 1, "rejected_before_apply": 1, "rejected_after_apply": 3,
        "incomplete": 1, "unrecorded": 2,
    }
    assert data["check_results"]["pass"] == 2
    assert data["check_results"]["fail"] == data["check_results"]["timeout"] == 1
    assert sum(data["check_results"].values()) == 4
    assert data["accept_checks"]["rejected"] == 3  # compatibility, applied only
    assert data["states_by_lane"]["astra"]["timeout"] == 1
    assert data["states_by_lane"]["audit"]["cancelled"] == 1
    assert data["hours_by_lane"]["ask"] == 1 and data["hours_by_lane"]["audit"] == 2
    assert data["model_eval_runs"] == 1
    assert sum(sum(row.values()) for row in data["states_by_lane"].values()) == 10
    brief = invoke("--brief")
    assert "| Project |" not in brief and "8 workers" in brief and "2 unrecorded" in brief
    assert "fail 1" in brief and "timeout 1" in brief and "1 model-eval" in brief
    filtered = json.loads(invoke("--json", "--exclude-evals"))
    assert filtered["model_eval_runs"] == 1 and filtered["exclude_evals"]
    assert filtered["totals"]["runs_by_lane"]["audit"] == 0
    assert filtered["totals"]["wall_hours"] == 10
    assert filtered["worker_outcomes"] == data["worker_outcomes"]
    assert "9 completed runs excluding 1 model-eval" in invoke("--brief", "--exclude-evals")


def test_queue_tail_is_windowed_and_separate_from_execution(report_env):
    home, root = report_env
    for n, wait in enumerate([0] * 18 + [60, 600]):
        receipt(root, str(n), home / "src/a", "ask", 1, pool="agy", queued_seconds=wait)
    receipt(root, "old", home / "src/a", "ask", 1, age=9, pool="agy", queued_seconds=999)
    for n, wait in enumerate([-1, True, float("inf"), None, "x"]):
        receipt(root, "bad" + str(n), home / "src/a", "ask", 1, pool="agy", queued_seconds=wait)
    data = json.loads(invoke("--json"))
    assert data["queue_seconds"]["agy"] == {"runs": 20, "median": 0, "max": 600}
    assert data["queue_delays"]["agy"] == {"waited": 2, "p95": 60, "total": 660}
    assert data["totals"]["wall_hours"] == 25
    assert "2/20 waited" in invoke("--brief")


def test_checkout_lookup_reused_only_within_one_report(report_env, monkeypatch):
    import runpy
    home, root = report_env
    repo = home / "src/app/backend"
    for i in range(15):
        receipt(root, f"r{i}", str(repo), "ask", 0.5)
    (root / "unrelated-file").write_text("irrelevant")
    (root / ".slots").mkdir()
    module = runpy.run_path(str(SCRIPT))
    calls = []
    def lookup(path, user):
        calls.append(path)
        return module["project_name"](path, user)
    monkeypatch.setitem(module["report"].__globals__, "project_name", lookup)
    args = root, home, 7, datetime.now(timezone.utc), set()
    before = module["report"](*args)
    assert before["projects"]["backend"]["runs_by_lane"]["ask"] == 15
    assert before["skipped_receipts"] == 0 and calls == [repo]
    (repo.parent / ".git").mkdir(parents=True)
    assert module["report"](*args)["projects"]["app"]["runs_by_lane"]["ask"] == 15
    assert calls == [repo, repo]


def test_historical_index_invalidates_on_meta_result_and_window_changes(report_env, monkeypatch):
    import runpy
    home, root = report_env
    receipt(root, "old", home / "src/product-name", "ask", 1, age=10)
    receipt(root, "review", home / "src/product-name", "audit", 1, age=9,
            result={"verdict": "PASS", "accepted": True})
    receipt(root, "active", home / "src/live", "neon", 1, state="running", ended_at=None)
    module = runpy.run_path(str(SCRIPT))
    reads = []
    def count(run):
        reads.append(run.name)
        return module["read_receipt"](run)
    report = module["report"]
    monkeypatch.setitem(report.__globals__, "read_receipt", count)
    now = datetime.now(timezone.utc)
    def weekly():
        return report(root, home, 7, now, set())
    baseline = weekly()
    cache = root / ".report-history-v1.json"
    assert cache.stat().st_mode & 0o777 == 0o600
    assert not any(s in cache.read_text() for s in ("review", "product-name", "PASS"))
    reads.clear()
    assert weekly() == baseline and reads == ["active"]
    assert report(root, home, 12, now, set())["totals"]["wall_hours"] == 2
    reads.clear()
    assert weekly() == baseline and reads == ["active"]
    (root / "review/result.json").write_text("{")
    assert weekly()["skipped_receipts"] == 1
    path = root / "old/meta.json"
    data = json.loads(path.read_bytes())
    data.update(started_at=now.isoformat(), ended_at=now.isoformat())
    path.write_text(json.dumps(data))
    assert weekly()["totals"]["runs_by_lane"]["ask"] == 1
    cache.write_text("{")
    assert weekly()["skipped_receipts"] == 1
    cache.unlink()
    cache.mkdir()
    assert weekly()["totals"]["runs_by_lane"]["ask"] == 1


def test_project_lookup_stops_at_source_root(report_env):
    home, root = report_env
    # The enclosing directory can be a separate dotfiles checkout.
    (home / ".git").mkdir(parents=True)
    receipt(root, "product", home / "src/fact-check", "ask", 1)
    data = json.loads(invoke("--json"))
    assert set(data["projects"]) == {"fact-check"}
