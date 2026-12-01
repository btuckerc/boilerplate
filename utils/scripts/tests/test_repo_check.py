import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import textwrap

import pytest


SCRIPT = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_repo-check"


def git(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def repo_check(*args, **kwargs):
    return subprocess.run([Path.home() / ".local/bin/repo-check", *args], capture_output=True, text=True, **kwargs)


@pytest.fixture
def repos(tmp_path, monkeypatch):
    home = tmp_path / "test home"
    bin_dir = home / ".local/bin"
    bin_dir.mkdir(parents=True)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    shutil.copy2(SCRIPT, bin_dir / "repo-check")
    fake = bin_dir / "mise"
    fake.write_text(textwrap.dedent('''\
        #!/usr/bin/env python3
        import json
        import os
        from pathlib import Path
        import subprocess
        import sys
        import time

        directory = Path.cwd()
        assert Path(sys.argv[0]).is_absolute()
        assert os.environ["PATH"].split(os.pathsep)[:2] == [
            str(Path.home() / ".local/bin"), str(Path.home() / ".local/share/mise/shims")
        ]
        if directory.parent == Path(os.environ["TMPDIR"]):
            assert os.environ["MISE_TRUSTED_CONFIG_PATHS"] == str(directory)
            assert "GIT_DIR" not in os.environ and "GIT_QUARANTINE_PATH" not in os.environ
            assert sys.stdin.read(1) == ""
        if sys.argv[1:] == ["tasks", "ls", "--json", "--hidden"]:
            time.sleep(float(os.environ.get("CHECK_TEST_LIST_DELAY", "0")))
            if (code := os.environ.get("CHECK_TEST_LIST_EXIT")) is not None:
                sys.exit(int(code))
            configs = [path for path in (directory / "mise.toml", directory / ".mise.toml")
                       if path.exists() and "[tasks.check]" in path.read_text()]
            host_config = os.environ.get("HOST_CHECK_CONFIG")
            source = str(configs[0]) if configs else host_config
            print(os.environ.get("CHECK_TEST_TASKS_JSON",
                                 json.dumps([{"name": "check", "source": source}] if source else [])))
        elif sys.argv[1:] == ["run", "check"]:
            result = Path("CHECK_EXIT").read_text().strip()
            if result == "partial":
                print("check stdout", end="", flush=True)
                print(" and stderr", end="", file=sys.stderr, flush=True)
                sys.exit(0)
            for line in range(1, 56):
                print(f"check output {line:02}", flush=True)
            if result == "timeout":
                subprocess.run([sys.executable, "-c", "import time; time.sleep(30)"])
            time.sleep(float(os.environ.get("CHECK_TEST_RUN_DELAY", "0")))
            sys.exit(int(result))
        else:
            sys.exit(f"unexpected mise arguments: {sys.argv[1:]}")
        '''), encoding="utf-8")
    fake.chmod(0o755)

    bare = tmp_path / "example.git"
    clone = tmp_path / "work"
    git("init", "--bare", "--initial-branch=main", str(bare), cwd=tmp_path)
    git("clone", str(bare), str(clone), cwd=tmp_path)
    git("config", "user.name", "Repo Check Test", cwd=clone)
    git("config", "user.email", "repo-check@example.invalid", cwd=clone)
    return home, bare, clone


def commit(clone, result, *, task=True):
    (clone / "mise.toml").write_text(
        '[tasks.check]\nrun = "true"\n' if task else '[tasks.other]\nrun = "true"\n',
        encoding="utf-8",
    )
    (clone / "CHECK_EXIT").write_text(str(result), encoding="utf-8")
    git("add", "mise.toml", "CHECK_EXIT", cwd=clone)
    git("commit", "--allow-empty", "-m", f"check {result}", cwd=clone)
    return git("rev-parse", "HEAD", cwd=clone).stdout.strip()


def log_rows(home):
    log = home / ".local/state/repo-check/log.tsv"
    return [line.split("\t") for line in log.read_text(encoding="utf-8").splitlines()]


def test_push_acceptance(repos, monkeypatch):
    home, bare, clone = repos
    repo_check("install", str(bare), check=True)
    destination = "refs/heads/release"
    git("symbolic-ref", "HEAD", destination, cwd=bare)
    expected = []
    accepted = None
    for result, task, skip, verdict in (
        (0, True, False, "pass"),
        (7, True, False, "fail"),
        (7, False, False, "unchecked"),
        (7, True, True, "skipped"),
    ):
        if not task:
            monkeypatch.setenv("HOST_CHECK_CONFIG", str(home / "mise.toml"))
        oid = commit(clone, result, task=task)
        options = ["-o", "another-option", "-o", "skip-check"] if skip else []
        push = git("push", *options, "origin", f"HEAD:{destination}", cwd=clone, check=False)
        assert verdict in push.stderr
        if verdict in ("fail", "unchecked"):
            assert push.returncode == 1
            assert f"{destination} rejected" in push.stderr
            assert "required" in push.stderr
            assert str(home / ".local/state/repo-check/log.tsv") in push.stderr
            assert "git push -o skip-check only for Tucker-approved exceptions" in push.stderr
        if verdict == "fail":
            assert "check output 15" not in push.stderr
            assert "check output 16" in push.stderr and "check output 55" in push.stderr
        elif verdict == "unchecked":
            assert "has no check task" in push.stderr
        else:
            assert push.returncode == 0, push.stderr
            accepted = oid
        assert git("rev-parse", destination, cwd=bare).stdout.strip() == accepted
        expected.append(["example", destination, oid, verdict])

    git("push", "origin", "HEAD:refs/tags/v1", cwd=clone)
    git("config", "receive.denyDeleteCurrent", "ignore", cwd=bare)
    git("push", "origin", f":{destination}", cwd=clone)
    rows = log_rows(home)
    assert [row[1:5] for row in rows] == expected
    assert all(float(row[5]) >= 0 for row in rows)
    assert list((home.parent / "scratch").iterdir()) == []
    assert repo_check("status", str(bare.parent), check=True).stdout == "example\tinstalled\trequired release\tskipped\n"


def test_advisory_branch_failure_allows_push(repos):
    home, bare, clone = repos
    repo_check("install", str(bare), check=True)
    commit(clone, 0)
    oid = commit(clone, 7)
    ref = "refs/heads/topic"
    push = git("push", "origin", f"HEAD:{ref}", cwd=clone)
    assert f"{ref} fail (advisory," in push.stderr
    assert git("rev-parse", ref, cwd=bare).stdout.strip() == oid
    assert [row[2:5] for row in log_rows(home)] == [[ref, oid, "fail"]]


@pytest.fixture
def minimal_path(repos, monkeypatch):
    home, _, _ = repos
    directory = home.parent / "sshd-bin"
    directory.mkdir()
    (directory / "git").symlink_to(shutil.which("git"))
    (directory / "python3").symlink_to(sys.executable)
    monkeypatch.setenv("PATH", str(directory))
    assert shutil.which("mise") is None


def test_mise_home_fallback_under_minimal_path(repos, minimal_path):
    home, bare, clone = repos
    repo_check("install", str(bare), check=True)
    oid = commit(clone, 0)
    git("push", "origin", "HEAD:main", cwd=clone)
    assert [row[2:5] for row in log_rows(home)] == [["refs/heads/main", oid, "pass"]]


def test_missing_mise_rejects_the_required_push(repos, minimal_path):
    home, bare, clone = repos
    if any(shutil.which(path) for path in ("/usr/local/bin/mise", "/usr/bin/mise")):
        pytest.skip("system mise is available as a fallback")
    (home / ".local/bin/mise").unlink()
    repo_check("install", str(bare), check=True)
    oid = commit(clone, 0)
    push = git("push", "origin", "HEAD:main", cwd=clone, check=False)
    assert "refs/heads/main error (mise not found)" in push.stderr
    assert push.returncode != 0 and "refs/heads/main rejected" in push.stderr
    assert [row[2:5] for row in log_rows(home)] == [["refs/heads/main", oid, "error"]]
    run = repo_check("run", cwd=clone)
    assert (run.returncode, run.stdout) == (2, "check: ERROR (mise not found)\n")


def test_mise_listing_failure_rejects_the_required_push(repos, monkeypatch):
    home, bare, clone = repos
    repo_check("install", str(bare), check=True)
    oid = commit(clone, 0)
    monkeypatch.setenv("CHECK_TEST_LIST_EXIT", "7")
    push = git("push", "origin", "HEAD:main", cwd=clone, check=False)
    assert "refs/heads/main error (mise tasks ls exited with status 7)" in push.stderr
    assert push.returncode != 0 and "refs/heads/main rejected" in push.stderr
    assert [row[2:5] for row in log_rows(home)] == [["refs/heads/main", oid, "error"]]
    run = repo_check("run", cwd=clone)
    assert (run.returncode, run.stdout) == (2, "check: ERROR (mise tasks ls exited with status 7)\n")


def test_local_run_status_lines(repos):
    _, _, clone = repos
    assert repo_check("run", cwd=clone, check=True).stdout == "check: NONE\n"
    commit(clone, 7)
    failed = repo_check("run", str(clone))
    assert failed.returncode == 1
    assert failed.stdout.splitlines()[0] == "check output 01"
    assert re.fullmatch(r"check: FAIL \(\d+s\)", failed.stdout.splitlines()[-1])
    (clone / "mise.toml").write_text('[tasks.check]\nhide = true\nrun = "true"\n', encoding="utf-8")
    (clone / "CHECK_EXIT").write_text("partial", encoding="utf-8")
    passed = repo_check("run", cwd=clone, check=True)
    assert re.fullmatch(r"check stdout and stderr\ncheck: PASS \(\d+s\)\n", passed.stdout)


@pytest.mark.parametrize("fields, found", [
    ({}, True),
    ({"source": None}, True),
    ({"source": "mise.toml"}, True),
    ({"source": ""}, False),
    ({"source": 42}, False),
    ({"source": "../host.toml"}, False),
    ({"source": "escape.toml"}, False),
])
def test_task_source_must_resolve_inside_repo(repos, monkeypatch, fields, found):
    _, _, clone = repos
    commit(clone, 0)
    (clone / "escape.toml").symlink_to(clone.parent / "host.toml")
    monkeypatch.setenv("CHECK_TEST_TASKS_JSON", json.dumps([dict(fields, name="check")]))
    output = repo_check("run", cwd=clone, check=True).stdout
    if found:
        assert re.fullmatch(r"check: PASS \(\d+s\)", output.splitlines()[-1])
    else:
        assert output == "check: NONE\n"


def test_local_run_shares_task_discovery_deadline(repos, monkeypatch):
    _, _, clone = repos
    commit(clone, 0)
    monkeypatch.setenv("CHECK_TEST_LIST_DELAY", "0.7")
    monkeypatch.setenv("CHECK_TEST_RUN_DELAY", "0.7")
    timed_out = repo_check("run", "--timeout", "1.2", cwd=clone, timeout=10)
    assert timed_out.returncode == 124
    assert re.fullmatch(r"check: TIMEOUT \(\d+s\)", timed_out.stdout.splitlines()[-1])


def test_discovery_timeout_is_error(repos, monkeypatch):
    _, _, clone = repos
    commit(clone, 0)
    monkeypatch.setenv("CHECK_TEST_LIST_DELAY", "30")
    run = repo_check("run", "--timeout", "0.5", cwd=clone, timeout=10)
    assert (run.returncode, run.stdout) == (2, "check: ERROR (mise tasks ls timed out)\n")


def test_hook_timeouts(repos):
    home, bare, clone = repos
    oid = commit(clone, "timeout")
    git("push", "origin", "HEAD:refs/heads/main", cwd=clone)
    refs = ("refs/heads/main", "refs/heads/second")
    updates = "".join(f"{'0' * len(oid)} {oid} {ref}\n" for ref in refs)
    timed_out = repo_check("hook", "--timeout", "0.5", cwd=bare, input=updates, timeout=10)
    assert timed_out.returncode == 1
    assert timed_out.stderr.count("check output 55") == len(refs)
    assert "refs/heads/main timeout (required," in timed_out.stderr
    assert "refs/heads/main rejected" in timed_out.stderr
    assert "refs/heads/second timeout (advisory," in timed_out.stderr
    assert "refs/heads/second rejected" not in timed_out.stderr
    assert [row[2:5] for row in log_rows(home)] == [[ref, oid, "timeout"] for ref in refs]


def test_install_refuses_existing_hook(repos):
    _, bare, _ = repos
    hook = bare / "hooks/pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    refused = repo_check("install", str(bare))
    assert refused.returncode == 1
    assert "--force" in refused.stderr
    assert hook.read_text(encoding="utf-8") == "#!/bin/sh\nexit 1\n"
    repo_check("install", "--force", str(bare), check=True)
    body = hook.read_text(encoding="utf-8")
    assert len(body.splitlines()) == 2
    assert hook.stat().st_mode & 0o777 == 0o755
    repo_check("install", str(bare), check=True)
    assert hook.read_text(encoding="utf-8") == body


def test_status_reports_hook_state(repos):
    _, bare, _ = repos
    hook = bare / "hooks/pre-receive"
    args = ("status", str(bare.parent))
    assert repo_check(*args, check=True).stdout == "example\tmissing\trequired main\tnone\n"
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    assert repo_check(*args, check=True).stdout == "example\tother hook\trequired main\tnone\n"
    repo_check("install", "--force", str(bare), check=True)
    hook.chmod(0o644)
    assert repo_check(*args, check=True).stdout == "example\tnot executable\trequired main\tnone\n"
    hook.chmod(0o755)
    assert repo_check(*args, check=True).stdout == "example\tinstalled\trequired main\tnone\n"


def test_help_describes_push_policy_and_log():
    help_text = subprocess.run([SCRIPT, "--help"], check=True, capture_output=True, text=True).stdout
    for phrase in ("new tip of each updated branch", "symbolic HEAD", "required", "advisory",
                   "~/.local/state/repo-check/log.tsv", "git push -o skip-check"):
        assert phrase in help_text


def test_has_check_reports_presence(repos):
    _, _, clone = repos
    assert repo_check("has-check", str(clone)).returncode == 1
    commit(clone, 0)
    assert repo_check("has-check", str(clone)).returncode == 0


def test_log_write_failure_never_changes_the_decision(repos):
    home, bare, clone = repos
    repo_check("install", str(bare), check=True)
    log = home / ".local/state/repo-check/log.tsv"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.mkdir()
    git("checkout", "-q", "-b", "topic", cwd=clone)
    commit(clone, 0)
    push = git("push", "origin", "HEAD:topic", cwd=clone, check=False)
    assert push.returncode == 0 and "could not write" in push.stderr


def test_export_ignore_cannot_hide_a_failing_file(repos):
    home, bare, clone = repos
    repo_check("install", str(bare), check=True)
    commit(clone, 3)
    (clone / ".gitattributes").write_text("CHECK_EXIT export-ignore\n", encoding="utf-8")
    git("add", ".gitattributes", cwd=clone)
    git("commit", "-m", "hide the failing marker from git archive", cwd=clone)
    push = git("push", "origin", "HEAD:main", cwd=clone, check=False)
    assert push.returncode != 0 and "refs/heads/main fail" in push.stderr
