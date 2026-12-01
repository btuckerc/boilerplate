import os
from pathlib import Path
import shutil
import subprocess
import textwrap

import pytest


SCRIPT = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_repo-check"


def git(*args, cwd, check=True):
    return subprocess.run(["git", *args], cwd=cwd, check=check, capture_output=True, text=True)


def repo_check(*args, **kwargs):
    return subprocess.run(["repo-check", *args], capture_output=True, text=True, **kwargs)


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

        directory = Path.cwd()
        if directory.parent == Path(os.environ["TMPDIR"]):
            assert os.environ["MISE_TRUSTED_CONFIG_PATHS"] == str(directory)
            assert "GIT_DIR" not in os.environ and "GIT_QUARANTINE_PATH" not in os.environ
            assert sys.stdin.read(1) == ""
        listing = ["tasks", "ls", "--json"]
        if sys.argv[1:] in (listing, [*listing, "--hidden"]):
            configs = [path for path in (directory / "mise.toml", directory / ".mise.toml")
                       if path.exists() and "[tasks.check]" in path.read_text()
                       and ("--hidden" in sys.argv or "hide = true" not in path.read_text())]
            host_config = os.environ.get("HOST_CHECK_CONFIG")
            source = str(configs[0]) if configs else host_config
            print(json.dumps([{"name": "check", "source": source}] if source else []))
        elif sys.argv[1:] == ["run", "check"]:
            result = Path("CHECK_EXIT").read_text().strip()
            for line in range(1, 56):
                print(f"check output {line:02}", flush=True)
            if result == "timeout":
                subprocess.run([sys.executable, "-c", "import time; time.sleep(30)"])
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
    destination = "refs/heads/main"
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
        if verdict == "fail":
            assert push.returncode == 1
            assert "check output 15" not in push.stderr
            assert "check output 16" in push.stderr and "check output 55" in push.stderr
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
    assert repo_check("status", str(bare.parent), check=True).stdout == "example\tinstalled\tskipped\n"


def test_local_run_and_hook_timeout(repos):
    home, bare, clone = repos
    assert repo_check("run", cwd=clone, check=True).stdout == "check: none\n"
    commit(clone, 7)
    failed = repo_check("run", str(clone))
    assert failed.returncode == 7
    assert "check: FAIL (" in failed.stdout
    (clone / "mise.toml").write_text('[tasks.check]\nhide = true\nrun = "true"\n', encoding="utf-8")
    (clone / "CHECK_EXIT").write_text("0", encoding="utf-8")
    assert "check: PASS (" in repo_check("run", cwd=clone, check=True).stdout

    oid = commit(clone, "timeout")
    git("push", "origin", "HEAD:refs/heads/main", cwd=clone)
    refs = ("refs/heads/first", "refs/heads/second")
    updates = "".join(f"{'0' * len(oid)} {oid} {ref}\n" for ref in refs)
    timed_out = repo_check("hook", "--timeout", "0.5", cwd=bare, input=updates, timeout=10)
    assert timed_out.returncode == 1
    assert timed_out.stderr.count("check output 55") == len(refs)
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
