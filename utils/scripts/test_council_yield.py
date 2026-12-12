#!/usr/bin/env python3
import csv
import datetime as dt
import fcntl
import importlib.util
import json
from importlib.machinery import SourceFileLoader
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "home/dot_local/bin/executable_council-yield"
spec = importlib.util.spec_from_loader("council_yield", SourceFileLoader("council_yield", str(SCRIPT)))
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


@pytest.fixture
def receipts(tmp_path, monkeypatch):
    home = tmp_path / "runs"
    home.mkdir()
    council = tmp_path / "council"
    council.mkdir()
    monkeypatch.setenv("AGENT_RUN_HOME", str(home))
    monkeypatch.setattr(module, "COUNCIL_DIR", council)
    monkeypatch.setattr(module, "YIELD", tmp_path / "yield.tsv")
    created = []

    def create(name, *, score=9.0, verdict=None, seconds=30, harness="codex", cost=None, state="ok", model=None, effort=None):
        stamp = dt.datetime(2026, 11, 8, 10, tzinfo=dt.timezone.utc) + dt.timedelta(minutes=len(created))
        run = stamp.strftime("%Y%m%dT%H%M%S") + "-ask-" + name
        path = home / run
        path.mkdir()
        meta = {"run": run, "lane": "ask", "model": model or ("claude-fable-5-5" if harness == "claude" else "gpt-6.1-sol"),
                "effort": effort or ("high" if harness == "claude" else "xhigh"), "state": state,
                "started_at": stamp.isoformat(), "ended_at": (stamp + dt.timedelta(seconds=seconds)).isoformat(),
                "child": {"harness": harness},
                "verification": {"model_ok": True, "effort_ok": True, "sandbox_ok": True}}
        (path / "meta.json").write_text(json.dumps(meta))
        payload = {}
        if score is not None:
            payload["score"] = score
        if verdict is not None:
            payload["verdict"] = verdict
        (path / "result.json").write_text(json.dumps(payload))
        (path / "events.jsonl").write_text(json.dumps({"total_cost_usd": cost} if cost is not None else {}) + "\n")
        created.append(path)
        return path

    return home, create


def rows():
    with module.YIELD.open(newline="") as src:
        return list(csv.DictReader(src, delimiter="\t"))


def test_bounce_is_same_round_latest_score_and_all_active_time(receipts, capsys):
    home, create = receipts
    create("2026-11-08-demo-sol-r1", score=7.5, seconds=30)
    create("2026-11-08-demo-sol-r1-bounce", score=9.0, seconds=20)
    create("2026-11-08-demo-sol-r3", score=9.5, seconds=40)
    seat = module.read_seat(home, "2026-11-08-demo", "sol")
    assert list(seat["rounds"]) == [1, 3]
    assert seat["rounds"][1] == {"score": 9.0, "seconds": 50.0, "cost": None}
    assert seat["seconds"] == 90
    assert module.main(["add", "2026-11-08-demo", "100", "sol=2/1/3"]) == 0
    out = capsys.readouterr().out
    assert "round 1 | round 3" in out and "round 2" not in out
    assert "9.0 · 0m50s · $?" in out
    assert "gpt-6.1-sol:xhigh" in out
    assert rows()[0] == {"date": "2026-11-08", "slug": "demo", "seat": "sol", "model": "gpt-6.1-sol:xhigh",
                         "lines": "100", "rounds": "2", "alone": "2", "shared": "1", "declined": "3",
                         "cost_usd": "", "active_s": "90"}


def test_claude_costs_sum_bounces_codex_cost_stays_unknown(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1", cost=999)
    create("2026-11-08-demo-fable-r1", harness="claude", cost=0.12, seconds=15)
    create("2026-11-08-demo-fable-r1-bounce", harness="claude", cost=0.03, score=9.5, seconds=5)
    assert module.main(["add", "2026-11-08-demo", "0", "sol=1/0/0", "fable=0/1/0"]) == 0
    output = capsys.readouterr().out
    assert "9.5 · 0m20s · $0.15" in output
    assert "Total seat cost: $?" in output
    assert [row["cost_usd"] for row in rows()] == ["", "0.15"]
    assert module.main(["summary"]) == 0
    output = capsys.readouterr().out
    assert "| sol | gpt-6.1-sol | 1 | 1 | 1 | 0 | ? | 1 | - |" in output
    assert "| fable | claude-fable-5-5 | 1 | 0 | 1 | 0 | 0.15 | 0 | 0.15 |" in output


def test_missing_claude_cost_does_not_abort_and_dry_run_writes_nothing(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-fable-r1", harness="claude")
    assert module.main(["add", "2026-11-08-demo", "0", "fable=0/0/0", "--dry-run"]) == 0
    assert "$?" in capsys.readouterr().out
    assert not module.YIELD.exists()


@pytest.mark.parametrize("state", [None, "running"])
def test_missing_or_still_running_counted_seat_fails_without_rows(receipts, capsys, state):
    _, create = receipts
    create("2026-11-08-demo-fable-r1", harness="claude", cost=0.1)
    if state:
        path = create("2026-11-08-demo-sol-r1", state=state)
        with (path / "runner.lock").open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            result = module.main(["add", "2026-11-08-demo", "0", "fable=1/0/0", "sol=0/0/0"])
    else:
        result = module.main(["add", "2026-11-08-demo", "0", "fable=1/0/0", "sol=0/0/0"])
    assert result == 1
    error = capsys.readouterr().err
    assert ("still running" if state else "no agent-run runs") in error
    assert not module.YIELD.exists()


def test_bare_names_report_all_exact_matches_but_append_no_rows(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1")
    create("2026-11-08-demo-tiebreak-1", harness="claude", cost=0.1, score=None, seconds=10)
    create("2026-11-08-demo-tiebreak-1", harness="claude", cost=0.2, score=None, seconds=20)
    create("other-2026-11-08-demo-tiebreak-1", harness="claude", cost=100, seconds=60)
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0", "2026-11-08-demo-tiebreak-1"]) == 0
    output = capsys.readouterr().out
    assert "Unscored run 2026-11-08-demo-tiebreak-1 (claude-fable-5-5:high): 0m30s · $0.30" in output
    assert len(rows()) == 1 and rows()[0]["seat"] == "sol"


def test_duplicate_guard_reads_existing_uppercase_seat_rows(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1")
    with module.YIELD.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=module.HEADER, delimiter="\t")
        writer.writeheader()
        writer.writerow({"date": "2026-11-08", "slug": "demo", "seat": "Sol"})
    original = module.YIELD.read_bytes()
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0"]) == 1
    assert "already has a row" in capsys.readouterr().err
    assert module.YIELD.read_bytes() == original


def test_summary_sorts_dates_and_keeps_current_model_semantics(receipts, capsys):
    with module.YIELD.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=module.HEADER, delimiter="\t")
        writer.writeheader()
        for date, model, alone, shared, declined, cost in [
            ("2026-11-08", "gpt-6.1-sol:xhigh", 0, 2, 1, "0.40"),
            ("2026-11-07", "openai-codex/gpt-6.1-sol:xhigh", 2, 0, 1, "0.20"),
            ("2026-11-01", "old-model:xhigh", 99, 0, 0, "99"),
        ]:
            writer.writerow(dict(date=date, slug=date, seat="Sol", model=model, lines="0", rounds="1",
                                 alone=alone, shared=shared, declined=declined, cost_usd=cost, active_s="30"))
    assert module.main(["summary", "--last", "1"]) == 0
    assert "| sol | gpt-6.1-sol | 2 | 0 | 4 | 33 | 0.60 | 0 | 0.15 |" in capsys.readouterr().out


def test_unknown_old_cost_disables_per_verified_even_with_known_recent_cost(receipts, capsys):
    _, create = receipts
    create("2026-11-07-demo-sol-r1")
    assert module.main(["add", "2026-11-07-demo", "0", "sol=1/0/0"]) == 0
    # Existing yield.tsv rows remain readable without any migration.
    with module.YIELD.open("a") as out:
        out.write("2026-11-08\tnew\tsol\tgpt-6.1-sol:xhigh\t0\t1\t1\t0\t0\t0.25\t30\n")
    capsys.readouterr()
    assert module.main(["summary", "--last", "1"]) == 0
    assert "| sol | gpt-6.1-sol | 2 | 1 | 2 | 0 | 0.25 | 1 | - |" in capsys.readouterr().out


@pytest.mark.parametrize("spec", ["architect=1/0/0", "Sol=1/0/0", "sol=wrong", "sol=1/0/0 sol=1/0/0"])
def test_bad_or_duplicate_seat_arguments_are_clear_errors(receipts, capsys, spec):
    _, create = receipts
    create("2026-11-08-demo-sol-r1")
    assert module.main(["add", "2026-11-08-demo", "0", *spec.split()]) == 1
    assert capsys.readouterr().err
    assert not module.YIELD.exists()


def test_rejects_model_changes_instead_of_mislabeling_yield(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1")
    create("2026-11-08-demo-sol-r2", model="gpt-6.2-sol")
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0"]) == 1
    assert "model/effort changed" in capsys.readouterr().err


def test_same_slug_different_dates_stay_independent(receipts, capsys):
    _, create = receipts
    create("2026-11-01-x-fable-r1", harness="claude", cost=0.1, seconds=10)
    create("2026-11-08-x-fable-r1", harness="claude", cost=0.2, seconds=20)
    create("2026-11-08-x-fable-r2", harness="claude", cost=0.3, seconds=30)
    assert module.main(["add", "2026-11-01-x", "0", "fable=1/0/0"]) == 0
    assert module.main(["add", "2026-11-08-x", "0", "fable=1/0/0"]) == 0
    assert [(r["rounds"], r["cost_usd"], r["active_s"]) for r in rows()] == [
        ("1", "0.10", "10"), ("2", "0.50", "50")]


def test_yield_settles_orphaned_run(receipts):
    _, create = receipts
    path = create("2026-11-08-demo-fable-r1", harness="claude", state="running")
    meta = json.loads((path / "meta.json").read_text())
    meta["started_at"] = "2026-11-01T10:00:00+00:00"
    (path / "meta.json").write_text(json.dumps(meta))
    # Settled to abandoned; with no verified score the seat is not counted.
    assert module.main(["add", "2026-11-08-demo", "0", "fable=0/0/0"]) == 1
    assert json.loads((path / "meta.json").read_text())["state"] == "abandoned"


def test_neon_reads_agent_run_receipts_and_ignores_saved_results(receipts, capsys):
    _, create = receipts
    create("2026-11-22-demo-neon-r1", score=9.1, seconds=45, model="gemini-4-neon-high", effort="high", harness="agy")
    run_dir = module.COUNCIL_DIR / "2026-11-22-demo"
    run_dir.mkdir()
    (run_dir / "neon-r1.json").write_text(json.dumps({"score": 1.0}))  # the retired research-subagent path
    assert module.main(["add", "2026-11-22-demo", "10", "neon=1/0/0"]) == 0
    out = capsys.readouterr().out
    assert "9.1 · 0m45s · $?" in out
    assert rows()[0]["model"] == "gemini-4-neon-high:high"
    assert rows()[0]["active_s"] == "45"


@pytest.mark.parametrize("retry", [False, True])
def test_failed_local_preflight_keeps_the_scored_model_and_rounds(receipts, capsys, retry):
    home, create = receipts
    create("2026-11-08-demo-local-r1", harness="omp", model="DaisyRose", effort="medium", seconds=60)
    create("2026-11-08-demo-local-r2", harness="omp", model="vllm", effort="medium", score=None, state="failed", seconds=1)
    if retry:
        create("2026-11-08-demo-local-r2", harness="omp", model="DaisyRose", effort="medium", score=8.0, seconds=60)
    seat = module.read_seat(home, "2026-11-08-demo", "local")
    assert seat["model"] == "DaisyRose:medium"
    assert seat["rounds"][1]["score"] == 9.0
    assert seat["rounds"].get(2, {}).get("score") == (8.0 if retry else None)
    assert seat["seconds"] == (120 if retry else 60)
    assert (2 in seat["rounds"]) == retry


def test_unverified_bounce_never_displaces_a_verified_score(receipts):
    home, create = receipts
    create("2026-11-08-demo-local-r1", harness="omp", model="DaisyRose", effort="medium", score=8.0)
    create("2026-11-08-demo-local-r1-bounce", harness="omp", model="DaisyRose", effort="medium", score=4.0, state="unverified")
    create("2026-11-08-demo-local-r2", harness="omp", model="other", effort="medium", score=9.0, state="failed")
    seat = module.read_seat(home, "2026-11-08-demo", "local")
    assert seat["model"] == "DaisyRose:medium" and seat["rounds"][1]["score"] == 8.0
    assert 2 not in seat["rounds"]  # a failed run of another model is not this seat's round


def test_unreadable_unverified_result_does_not_block_its_verified_bounce(receipts):
    home, create = receipts
    first = create("2026-11-08-demo-sol-r1", state="unverified")
    (first / "result.json").write_text("")
    create("2026-11-08-demo-sol-r1-bounce", score=9.2)
    assert module.read_seat(home, "2026-11-08-demo", "sol")["rounds"][1]["score"] == 9.2


def test_seat_with_no_verified_score_is_not_counted(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-local-r1", harness="omp", model="DaisyRose", effort="medium", score=None, state="timeout")
    create("2026-11-08-demo-local-r2", harness="omp", model="DaisyRose", effort="medium", score=None, state="timeout")
    assert module.main(["add", "2026-11-08-demo", "0", "local=0/0/0"]) == 1
    assert "no verified review round" in capsys.readouterr().err
    assert not module.YIELD.exists()


def test_seat_runs_must_come_from_the_seat_harness(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-local-r1", harness="codex", model="gpt-6.2-sol")
    assert module.main(["add", "2026-11-08-demo", "0", "local=0/0/0", "--dry-run"]) == 1
    assert "must use the omp harness" in capsys.readouterr().err


def test_seat_runs_must_serve_the_seat_model(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1", model="gpt-6.2-astra", effort="high")
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0", "--dry-run"]) == 1
    assert "served gpt-6.2-astra:high" in capsys.readouterr().err


def test_neon_credit_requires_a_neon_receipt(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-neon-r1", model="gpt-6.2-sol")
    assert module.main(["add", "2026-11-08-demo", "5", "neon=1/0/0", "--dry-run"]) == 1
    assert "a neon seat run must use the agy harness" in capsys.readouterr().err


def test_failed_launch_of_another_model_does_not_block_the_verified_retry(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1", model="gpt-6.2-astra", effort="high", score=None, state="timeout")
    create("2026-11-08-demo-sol-r1", model="gpt-6.2-sol", score=8.2)
    create("2026-11-08-demo-fable-r1", harness="claude", cost=0.1)
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0", "fable=0/0/0", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "8.2" in out and "gpt-6.2-sol:xhigh" in out and "astra" not in out


def test_unverified_run_of_another_local_model_adds_no_time(receipts):
    home, create = receipts
    create("2026-11-08-demo-local-r1", harness="omp", model="DaisyRose", effort="medium", seconds=60)
    create("2026-11-08-demo-local-r2", harness="omp", model="Other", effort="medium", score=None, state="timeout", seconds=900)
    seat = module.read_seat(home, "2026-11-08-demo", "local")
    assert seat["model"] == "DaisyRose:medium" and list(seat["rounds"]) == [1] and seat["seconds"] == 60


@pytest.mark.parametrize("model_ok", [True, False])
def test_unscored_runs_add_no_rounds_or_time(receipts, model_ok):
    home, create = receipts
    create("2026-11-08-demo-local-r1", harness="omp", model="DaisyRose", effort="medium", seconds=60)
    path = create("2026-11-08-demo-local-r2", harness="omp", model="DaisyRose", effort="medium",
                  score=None, state="timeout", seconds=900)
    meta = json.loads((path / "meta.json").read_text())
    meta["verification"] = {"model_ok": model_ok}
    (path / "meta.json").write_text(json.dumps(meta))
    seat = module.read_seat(home, "2026-11-08-demo", "local")
    assert seat["seconds"] == 60 and 2 not in seat["rounds"]  # receipt flags are not trusted


def test_local_model_named_neon_is_not_neon(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-neon-r1", harness="omp", model="Neon-27B", effort="medium")
    assert module.main(["add", "2026-11-08-demo", "5", "neon=1/0/0", "--dry-run"]) == 1
    assert "must use the agy harness" in capsys.readouterr().err


def test_verified_run_reporting_blockers_keeps_its_score(receipts):
    home, create = receipts
    create("2026-11-08-demo-sol-r1", score=7.5, state="blockers")
    assert module.read_seat(home, "2026-11-08-demo", "sol")["rounds"][1]["score"] == 7.5


def test_seat_lookup_ignores_runs_whose_name_only_ends_with_the_seat(receipts, capsys):
    _, create = receipts
    create("extra-ask-2026-11-08-demo-sol-r1", score=9.9)
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0", "--dry-run"]) == 1


def test_summary_keeps_local_model_namespaces_apart(receipts, capsys):
    _, create = receipts
    with module.YIELD.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=module.HEADER, delimiter="\t")
        writer.writeheader()
        for day, model in [("01", "lab-a/DaisyRose:medium"), ("02", "lab-a/DaisyRose:medium"), ("03", "lab-b/DaisyRose:medium")]:
            writer.writerow(dict(date=f"2026-11-{day}", slug="x" + day, seat="local", model=model, lines="0",
                                 rounds="1", alone=1, shared=0, declined=0, cost_usd="", active_s=""))
    assert module.main(["summary"]) == 0
    assert "| local | lab-b/DaisyRose | 1 |" in capsys.readouterr().out


def test_summary_keeps_tagged_local_models_apart(receipts, capsys):
    with module.YIELD.open("w", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=module.HEADER, delimiter="\t")
        writer.writeheader()
        for day, model in [("01", "lab/DaisyRose:trial:medium"), ("02", "lab/DaisyRose:trial:medium"), ("03", "lab/DaisyRose:prod:medium")]:
            writer.writerow(dict(date=f"2026-11-{day}", slug="x" + day, seat="local", model=model, lines="0",
                                 rounds="1", alone=1, shared=0, declined=0, cost_usd="", active_s=""))
    assert module.main(["summary"]) == 0
    assert "| local | lab/DaisyRose:prod | 1 |" in capsys.readouterr().out


def test_seat_name_in_a_model_namespace_does_not_match(receipts, capsys):
    _, create = receipts
    create("2026-11-08-demo-sol-r1", model="sol-lab/gpt-6.2-astra", effort="high")
    assert module.main(["add", "2026-11-08-demo", "0", "sol=0/0/0", "--dry-run"]) == 1
    assert "served sol-lab/gpt-6.2-astra:high" in capsys.readouterr().err


def test_numbered_seat_reads_exact_receipts_and_writes_exact_row(receipts, capsys):
    _, create = receipts
    create("2026-11-22-demo-neon-r1", score=7.0, seconds=25, model="gemini-4-neon-high", effort="high", harness="agy")
    create("2026-11-22-demo-neon2-r1", score=8.0, seconds=30, model="gemini-4-neon-high", effort="high", harness="agy")
    create("2026-11-22-demo-neon2-r1-bounce", score=9.0, seconds=15, model="gemini-4-neon-high", effort="high", harness="agy")
    create("2026-11-22-demo-neon2-r2", score=9.5, seconds=45, model="gemini-4-neon-high", effort="high", harness="agy")
    assert module.main(["add", "2026-11-22-demo", "50", "neon2=1/2/0"]) == 0
    out = capsys.readouterr().out
    assert "| neon2 | gemini-4-neon-high:high | 9.0 · 0m45s · $? | 9.5 · 0m45s · $? | 1m30s · $? |" in out
    assert rows() == [{
        "date": "2026-11-22", "slug": "demo", "seat": "neon2", "model": "gemini-4-neon-high:high",
        "lines": "50", "rounds": "2", "alone": "1", "shared": "2", "declined": "0",
        "cost_usd": "", "active_s": "90",
    }]
    # Duplicate-row check works per exact name: neon is distinct from neon2, but a second neon2 is refused.
    assert module.main(["add", "2026-11-22-demo", "50", "neon=2/0/1"]) == 0
    capsys.readouterr()
    assert [row["seat"] for row in rows()] == ["neon2", "neon"]
    assert module.main(["add", "2026-11-22-demo", "50", "neon2=0/0/0"]) == 1
    assert "2026-11-22 demo neon2 already has a row" in capsys.readouterr().err


@pytest.mark.parametrize(("harness", "model", "expected"), [
    ("codex", "gemini-4-neon-high", "a neon2 seat run must use the agy harness, not codex"),
    ("agy", "gemini-4-pro-high", "a neon2 seat run served gemini-4-pro-high:high"),
])
def test_numbered_seat_validates_base_harness_and_model(receipts, capsys, harness, model, expected):
    _, create = receipts
    create("2026-11-22-demo-neon2-r1", harness=harness, model=model, effort="high")
    assert module.main(["add", "2026-11-22-demo", "10", "neon2=1/0/0"]) == 1
    assert expected in capsys.readouterr().err
    assert not module.YIELD.exists()


@pytest.mark.parametrize("spec", ["neon0=1/0/0", "neon01=1/0/0", "foo2=1/0/0", "Neon2=1/0/0", "neon-2=1/0/0"])
def test_invalid_numbered_seats_are_refused(receipts, capsys, spec):
    _, create = receipts
    create("2026-11-22-demo-neon2-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    assert module.main(["add", "2026-11-22-demo", "10", spec]) == 1
    assert "positive integer" in capsys.readouterr().err
    assert not module.YIELD.exists()


def test_summary_merges_numbered_seats_under_base_seat(receipts, capsys):
    _, create = receipts
    create("2026-11-22-demo-neon-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    create("2026-11-22-demo-neon2-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    create("2026-11-22-demo-neon3-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    create("2026-11-22-demo-fable-r1", harness="claude", cost=0.20)
    create("2026-11-22-demo-fable2-r1", harness="claude", cost=0.30)
    create("2026-11-22-demo-local-r1", harness="omp", model="lab-a/DaisyRose", effort="medium")
    create("2026-11-22-demo-local2-r1", harness="omp", model="lab-a/DaisyRose", effort="medium")
    assert module.main([
        "add", "2026-11-22-demo", "40",
        "neon=1/1/1", "neon2=1/2/0", "neon3=2/0/1",
        "fable=1/0/0", "fable2=0/1/0",
        "local=1/0/0", "local2=0/1/0",
    ]) == 0
    capsys.readouterr()
    assert module.main(["summary"]) == 0
    out = capsys.readouterr().out
    assert "reporter credits" in out and "known review $" in out and "$ per credit" in out
    assert "| neon | gemini-4-neon-high | 1 | 4 | 7 | 22 | ? | 3 | - |" in out
    assert "| fable | claude-fable-5-5 | 1 | 1 | 2 | 0 | 0.50 | 0 | 0.25 |" in out
    assert "| local | lab-a/DaisyRose | 1 | 1 | 2 | 0 | ? | 2 | - |" in out
    for numbered in ("neon2", "neon3", "fable2", "local2"):
        assert f"| {numbered} |" not in out
    assert [row["seat"] for row in rows()] == ["neon", "neon2", "neon3", "fable", "fable2", "local", "local2"]


@pytest.mark.parametrize("specs", [
    ("neon=9/0/0", "neon2=1/0/0"),
    ("neon2=1/0/0", "neon=9/0/0"),
])
def test_summary_last_window_groups_by_council_regardless_of_entry_order(receipts, capsys, specs):
    _, create = receipts
    create("2026-11-22-demo-neon-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    create("2026-11-22-demo-neon2-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    assert module.main(["add", "2026-11-22-demo", "20", *specs]) == 0
    capsys.readouterr()
    assert module.main(["summary", "--last", "1"]) == 0
    assert "| neon | gemini-4-neon-high | 1 | 10 | 10 | 0 | ? | 2 | - |" in capsys.readouterr().out
    create("2026-11-21-earlier-neon-r1", harness="agy", model="gemini-4-neon-high", effort="high")
    assert module.main(["add", "2026-11-21-earlier", "15", "neon=4/0/0"]) == 0
    capsys.readouterr()
    assert module.main(["summary", "--last", "1"]) == 0
    assert "| neon | gemini-4-neon-high | 2 | 10 | 14 | 0 | ? | 3 | - |" in capsys.readouterr().out
    assert module.main(["summary", "--last", "2"]) == 0
    assert "| neon | gemini-4-neon-high | 2 | 14 | 14 | 0 | ? | 3 | - |" in capsys.readouterr().out


def test_scoreless_review_rounds_count_in_rounds_time_cost_and_yield(receipts, capsys):
    home, create = receipts
    create("2026-12-09-demo-fable-r1", harness="claude", score=None, verdict="CHANGES", cost=0.12, seconds=30)
    create("2026-12-09-demo-fable-r2", harness="claude", score=None, verdict="APPROVE", cost=0.08, seconds=20)
    create("2026-12-09-demo-sol-r1", score=None, verdict="APPROVE", seconds=45)
    fable = module.read_seat(home, "2026-12-09-demo", "fable")
    assert list(fable["rounds"]) == [1, 2]
    assert fable["rounds"][1] == {"score": None, "verdict": "CHANGES", "seconds": 30.0, "cost": 0.12}
    assert fable["rounds"][2] == {"score": None, "verdict": "APPROVE", "seconds": 20.0, "cost": 0.08}
    assert fable["seconds"] == 50.0 and fable["cost"] == pytest.approx(0.20)
    assert module.main(["add", "2026-12-09-demo", "80", "fable=2/1/1", "sol=1/1/0"]) == 0
    out = capsys.readouterr().out
    assert "CHANGES · 0m30s · $0.12" in out
    assert "APPROVE · 0m20s · $0.08" in out
    assert "APPROVE · 0m45s · $?" in out
    assert rows() == [
        {"date": "2026-12-09", "slug": "demo", "seat": "fable", "model": "claude-fable-5-5:high",
         "lines": "80", "rounds": "2", "alone": "2", "shared": "1", "declined": "1",
         "cost_usd": "0.20", "active_s": "50"},
        {"date": "2026-12-09", "slug": "demo", "seat": "sol", "model": "gpt-6.1-sol:xhigh",
         "lines": "80", "rounds": "1", "alone": "1", "shared": "1", "declined": "0",
         "cost_usd": "", "active_s": "45"},
    ]
    assert module.main(["summary"]) == 0
    summary = capsys.readouterr().out
    assert "| fable | claude-fable-5-5 | 1 | 2 | 3 | 25 | 0.20 | 0 | 0.07 |" in summary
    assert "| sol | gpt-6.1-sol | 1 | 1 | 2 | 0 | ? | 1 | - |" in summary


def test_scoreless_review_validates_harness_model_and_rejects_unverified_or_empty(receipts, capsys):
    _, create = receipts
    create("2026-12-09-bad-harness-sol-r1", harness="claude", score=None, verdict="APPROVE")
    assert module.main(["add", "2026-12-09-bad-harness", "10", "sol=0/0/0", "--dry-run"]) == 1
    assert "must use the codex harness" in capsys.readouterr().err

    create("2026-12-09-bad-model-sol-r1", model="gpt-6.2-astra", effort="high", score=None, verdict="APPROVE")
    assert module.main(["add", "2026-12-09-bad-model", "10", "sol=0/0/0", "--dry-run"]) == 1
    assert "served gpt-6.2-astra:high" in capsys.readouterr().err

    create("2026-12-09-empty-sol-r1", score=None, verdict=None, state="ok")
    assert module.main(["add", "2026-12-09-empty", "10", "sol=0/0/0", "--dry-run"]) == 1
    assert "no verified review round" in capsys.readouterr().err

    create("2026-12-09-timeout-sol-r1", score=None, verdict="APPROVE", state="timeout")
    assert module.main(["add", "2026-12-09-timeout", "10", "sol=0/0/0", "--dry-run"]) == 1
    assert "no verified review round" in capsys.readouterr().err


def test_historical_scored_bounce_and_scoreless_councils_coexist(receipts, capsys):
    _, create = receipts
    create("2026-11-08-old-fable-r1", harness="claude", score=8.0, cost=0.10, seconds=25)
    create("2026-11-08-old-fable-r1-bounce", harness="claude", score=9.2, cost=0.05, seconds=10)
    create("2026-12-09-new-fable-r1", harness="claude", score=None, verdict="APPROVE", cost=0.15, seconds=35)
    assert module.main(["add", "2026-11-08-old", "40", "fable=1/1/0"]) == 0
    old_out = capsys.readouterr().out
    assert "9.2 · 0m35s · $0.15" in old_out
    assert module.main(["add", "2026-12-09-new", "60", "fable=2/0/1"]) == 0
    new_out = capsys.readouterr().out
    assert "APPROVE · 0m35s · $0.15" in new_out
    assert module.main(["summary"]) == 0
    assert "| fable | claude-fable-5-5 | 2 | 3 | 4 | 20 | 0.30 | 0 | 0.07 |" in capsys.readouterr().out


def attempts(run):
    path = module.COUNCIL_DIR / run / "receipts.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()]


def update_meta(path, **fields):
    meta = path / "meta.json"
    meta.write_text(json.dumps({**json.loads(meta.read_text()), **fields}))


def test_discover_numbered_seats_even_if_only_one_seat_gets_counts(receipts, capsys):
    _, create = receipts
    run = "2026-12-04-publish"
    neon = dict(model="gemini-4-neon-high", effort="high", harness="agy", score=None)
    create(run + "-neon1-r1", verdict="CHANGES", **neon)
    create(run + "-neon2-r1", verdict="CHANGES", **neon)
    create(run + "-fable-r1", harness="claude", cost=0.10)
    create(run + "-neon1-r3", verdict="APPROVE", **neon)
    create("extra-ask-" + run + "-neon1-r2", **neon)
    create("2026-12-03-publish-neon2-r1", **neon)
    create(run + "er-neon2-r1", **neon)
    (module.COUNCIL_DIR / (run + "-review")).mkdir()
    create(run + "-review-neon1-r1", **neon)

    assert module.main(["add", run, "20", "fable=1/0/0"]) == 0
    out = capsys.readouterr().out
    assert "Uncounted review " + run + "-neon2-r1" in out
    assert [row["seat"] for row in rows()] == ["fable"]
    snapshot = attempts(run)
    assert [(r["seat"], r["phase"], r["round"]) for r in snapshot] == [
        ("neon1", "review", 1), ("neon2", "review", 1), ("fable", "review", 1), ("neon1", "follow-up", 3)]
    assert module.main(["add", run, "20", "neon1=1/1/0", "neon2=0/1/0"]) == 0
    assert "Existing seat row for " + run + "-fable-r1" in capsys.readouterr().out
    assert [row["rounds"] for row in rows()] == ["1", "2", "1"]
    assert attempts(run) == snapshot


def test_uncounted_review_after_non_review_with_same_name(receipts, capsys):
    _, create = receipts
    run = "2026-12-04-retry"
    name = run + "-sol-r1"
    create(name, score=None)
    create(name, score=None, verdict="APPROVE")
    assert module.main(["add", run, "20"]) == 0
    assert "Uncounted review " + name in capsys.readouterr().out


def test_design_only_parallel_usage_and_unknown_cost(receipts, capsys):
    _, create = receipts
    run = "2026-12-11-decision"
    first = create(run + "-astra-design", model="gpt-6.3-astra", effort="high", score=None, seconds=150, cost=99)
    second = create(run + "-neon-design", model="gemini-4-neon-high", effort="high", harness="agy",
                    score=None, seconds=30)
    update_meta(first, queued_seconds=15, tokens={"total_tokens": 100}, pool="codex")
    update_meta(second, queued_seconds=0, pool="agy")
    assert module.main(["add", run, "0", "--dry-run"]) == 0
    assert not (module.COUNCIL_DIR / run).exists()
    capsys.readouterr()
    assert module.main(["add", run, "0"]) == 0
    assert not module.YIELD.exists()
    one, two = attempts(run)
    assert one["run"] == first.name and one["phase"] == two["phase"] == "design"
    assert one["round"] == two["round"] == 0
    assert one["model"] == "gpt-6.3-astra:high" and one["pool"] == "codex"
    assert one["tokens"] == {"total_tokens": 100} and two["tokens"] is None
    assert one["queued_seconds"] == 15 and two["queued_seconds"] == 0
    assert one["active_s"] == 150 and two["active_s"] == 30
    assert one["wall_s"] == two["wall_s"] == 150
    assert one["cost_usd"] is two["cost_usd"] is one["ask_state_isolated"] is None
    expected = f"| {run} | 2 | 3m00s | 2m30s | 0m15s | $? | 2 |"
    assert expected in capsys.readouterr().out
    with (module.COUNCIL_DIR / run / "receipts.jsonl").open("a") as snapshot:
        snapshot.write("\n  \n")
    assert module.main(["summary", "--last", "1"]) == 0
    assert expected in capsys.readouterr().out


def test_probe_comparison_and_unmasked_tiebreak_are_never_review_credit(receipts, capsys):
    _, create = receipts
    run = "2026-12-11-compare"
    local = dict(harness="omp", model="lab/Qwen", effort="medium", score=None, verdict="CHANGES")
    create(run + "-local-probe-r1", **local)
    check = create(run + "-local-probe-r1-check-1", **local)
    update_meta(check, tokens=234)
    create(run + "-neon2-compare-r2", score=None, harness="agy", model="gemini-4-neon-high")
    judge = create(run + "-tiebreak-3", harness="claude", score=None, cost=0.3)
    update_meta(judge, ask_state_isolated=False)
    create(run + "-tiebreak-4", harness="claude", score=None)
    assert module.main(["add", run, "0", run + "-tiebreak-3"]) == 0
    out = capsys.readouterr().out
    assert "ask_state_isolated=false" in out and "Total seat cost: $?" in out
    assert not module.YIELD.exists()
    snapshot = attempts(run)
    assert not any(r["review"] for r in snapshot)
    assert [(r["phase"], r["round"]) for r in snapshot] == [
        ("probe", 1), ("probe", 1), ("comparison", 2), ("tiebreak", None), ("tiebreak", None)]
    assert snapshot[1]["tokens"] == 234
    assert snapshot[3]["ask_state_isolated"] is False and snapshot[3]["cost_usd"] == 0.3
    assert snapshot[4]["cost_usd"] is None


def test_failed_attempts_and_retries_contribute_usage_but_never_verified_time(receipts, capsys):
    _, create = receipts
    run = "2026-12-11-retry"
    for state in ("failed", "timeout", "unverified"):
        path = create(run + "-astra-r1", state=state, model="gpt-6.2-astra", seconds=10)
        (path / "result.json").write_text("partial")
    create(run + "-astra-r1-retry", state="cancelled", seconds=10)
    assert module.main(["add", run, "10"]) == 0
    assert not module.YIELD.exists()
    assert [r["state"] for r in attempts(run)] == ["failed", "timeout", "unverified", "cancelled"]
    capsys.readouterr()
    create(run + "-astra-r1", model="gpt-6.3-astra", effort="high", seconds=20, score=None, verdict="APPROVE")
    assert module.main(["add", run, "10", "astra=0/0/0"]) == 0
    snapshot = attempts(run)
    assert len({r["run"] for r in snapshot}) == 5
    assert [r["review"] for r in snapshot] == [False] * 4 + [True]
    assert all(r["score"] is None and r["phase"] == "review" for r in snapshot)
    assert f"| {run} | 5 | 1m00s | 4m20s | ? |" in capsys.readouterr().out
    row, = rows()
    assert (row["active_s"], row["rounds"], row["model"]) == ("20", "1", "gpt-6.3-astra:high")


def test_running_probe_does_not_hold_review_and_refresh_does_not_duplicate(receipts):
    _, create = receipts
    run = "2026-12-11-async"
    create(run + "-astra-r1", model="gpt-6.3-astra", effort="high")
    probe = create(run + "-local-probe-r1", harness="omp", model="Qwen", state="running")
    with (probe / "runner.lock").open("a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        assert module.main(["add", run, "1", "astra=1/0/0"]) == 0
        _, active = attempts(run)
        assert active["state"] == "running" and active["wall_s"] is active["active_s"] is None
    update_meta(probe, state="timeout")
    assert module.main(["add", run, "1"]) == 0
    _, done = attempts(run)
    assert done["state"] == "timeout" and done["wall_s"] == 90
    assert len(rows()) == 1


def test_explicit_bare_name_cannot_supply_missing_review_or_double_count(receipts, capsys):
    _, create = receipts
    run = "2026-12-11-legacy"
    create("neon-r1", harness="agy", model="gemini-4-neon-high")
    assert module.main(["add", run, "0", "neon-r1", "neon=1/0/0"]) == 1
    assert "no verified review round" in capsys.readouterr().err
    assert not module.YIELD.exists() and not (module.COUNCIL_DIR / run).exists()
    create(run + "-fable-r1", harness="claude", cost=0.12)
    assert module.main(["add", run, "0", run + "-fable-r1", "fable=0/0/0"]) == 0
    assert "Total seat cost: $0.12" in capsys.readouterr().out
    assert len(attempts(run)) == 1


def test_invalid_refresh_keeps_previous_snapshot_and_yield(receipts, capsys):
    _, create = receipts
    run = "2026-12-11-atomic"
    create(run + "-astra-design", model="gpt-6.3-astra", score=None)
    assert module.main(["add", run, "0"]) == 0
    snapshot = attempts(run)
    path = create(run + "-astra-r1", model="gpt-6.3-astra")
    update_meta(path, queued_seconds=-1)
    assert module.main(["add", run, "20", "astra=0/0/0"]) == 1
    assert "queued_seconds" in capsys.readouterr().err
    assert attempts(run) == snapshot and not module.YIELD.exists()


@pytest.mark.parametrize("failed_cost, expected", [(0.20, "$0.30 | 0"), (None, "$0.10 | 1")])
def test_attempt_spend_includes_failed_retry_without_credit_or_double_count(receipts, capsys, failed_cost, expected):
    _, create = receipts
    run = "2026-12-12-costs"
    create(run + "-fable-r1", state="failed", seconds=10, harness="claude", cost=failed_cost)
    create(run + "-fable-r1", seconds=20, harness="claude", cost=0.10)
    for args in (["add", run, "15", "fable=1/0/0"], ["add", run, "15"], ["summary"]):
        assert module.main(args) == 0
        assert f"| {run} | 2 | 0m30s | 1m20s | ? | {expected} |" in capsys.readouterr().out
    row, = rows()
    assert (row["active_s"], row["rounds"], row["cost_usd"]) == ("20", "1", "0.10")


def test_known_zero_and_shared_reporter_credits(receipts, capsys):
    _, create = receipts
    run = "2026-12-12-shared"
    for seat in ("fable", "fable2"):
        create(f"{run}-{seat}-r1", harness="claude", cost=0.0)
    assert module.main(["add", run, "15", "fable=0/1/0", "fable2=0/1/0"]) == 0
    assert module.main(["summary"]) == 0
    out = capsys.readouterr().out
    assert "reporter credits" in out and "unpriced attempts" in out
    assert "| fable | claude-fable-5-5 | 1 | 0 | 2 | 0 | 0.00 | 0 | 0.00 |" in out
    assert "| $0.00 | 0 |" in out


@pytest.mark.parametrize("flag", ["model_ok", "effort_ok", "sandbox_ok", None])
def test_missing_or_failed_verification_never_earns_credit(receipts, capsys, flag):
    _, create = receipts
    run = "2026-12-12-incomplete"
    path = create(run + "-astra-r1", model="gpt-6.3-astra")
    flags = {"model_ok": True, "effort_ok": True, "sandbox_ok": True}
    if flag:
        flags[flag] = False
    update_meta(path, verification=flags if flag else None)
    assert module.main(["add", run, "12", "astra=1/0/0"]) == 1
    assert not module.YIELD.exists()
    assert module.main(["add", run, "12"]) == 0
    assert "unverified" in capsys.readouterr().out
    attempt, = attempts(run)
    assert attempt["active_s"] == 30 and not attempt["review"] and attempt["score"] is None


def test_last_snapshot_uses_first_start_within_day_even_after_refresh(receipts, capsys):
    _, create = receipts
    early, late = "2026-12-11-z", "2026-12-11-a"
    for run in (early, late):
        create(run + "-astra-design", model="gpt-6.3-astra", score=None)
        assert module.main(["add", run, "0"]) == 0
    assert module.main(["add", early, "0"]) == 0
    capsys.readouterr()
    assert module.main(["summary", "--last", "1"]) == 0
    out = capsys.readouterr().out
    assert late in out and early not in out
