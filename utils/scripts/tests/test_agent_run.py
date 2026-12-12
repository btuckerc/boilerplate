import contextlib
import functools
import importlib.machinery
import importlib.util
import json
import shutil
import tempfile
import os
from pathlib import Path
import re
import secrets
import shlex
import signal
import socket
import subprocess
import sys
import time
import tomllib

import pytest


ROOT = Path(__file__).resolve().parents[3]
BIN = ROOT / "home/dot_local/bin"
RUN = BIN / "executable_agent-run"
QUOTA = BIN / "executable_agent-quota"
STATUS = BIN / "executable_claude-statusline"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    spec = importlib.util.spec_from_loader(name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


runner = load("agent_run", RUN)
quota = load("agent_quota", QUOTA)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE)


@pytest.fixture(autouse=True)
def director_environment(monkeypatch):
    for key in ("AGENT_RUN_CHILD", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(key, raising=False)


REAL_TMP_TESTS = {"test_r2_refuses_real_tmp_repo_before_dispatch", "test_a3_state_temp_overlap_refused_without_state"}


def sandbox_tmp():
    root = Path("/var/tmp").resolve()
    if runner.covers_private_root(root) or not os.access(root, os.W_OK):
        root = Path(tempfile.gettempdir()).resolve()
    if runner.covers_private_root(root):
        pytest.skip("no writable temporary directory outside the sandbox's private roots")
    return Path(tempfile.mkdtemp(prefix="", dir=root))


@pytest.fixture
def tmp_path(request, tmp_path_factory):
    # Sandbox inputs may not live under the sandbox's private /tmp, so this module's
    # temporary directories prefer /var/tmp (REAL_TMP_TESTS keep pytest's).
    if request.node.originalname in REAL_TMP_TESTS:
        yield tmp_path_factory.mktemp("real-tmp")
        return
    path = sandbox_tmp()
    yield path
    for folder, _, _ in os.walk(path):  # audit trees are made read-only on purpose
        with contextlib.suppress(OSError):
            os.chmod(folder, 0o700)
    shutil.rmtree(path, ignore_errors=True)


def _make_short_private_runtime_dir(tmp_path):
    """Create a short private (0700) directory suitable for AF_UNIX sun_path, or return (None, False)."""
    import stat as stat_mod
    max_base = 87  # AF_UNIX sun_path (107) - len("/ar-xxxxxxxx/m.sock") (19) - 1
    candidates = []
    cur_xdg = os.environ.get("XDG_RUNTIME_DIR")
    if cur_xdg:
        try:
            st = os.lstat(cur_xdg)
            if stat_mod.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and stat_mod.S_IMODE(st.st_mode) == 0o700:
                if len(cur_xdg) <= max_base - 6:
                    candidates.append(Path(cur_xdg))
                elif len(cur_xdg) <= max_base:
                    return Path(cur_xdg), False
        except OSError:
            pass
    if len(str(tmp_path)) <= max_base - 4:
        candidates.append(tmp_path)
    tmp_base = Path(tempfile.gettempdir())
    if len(str(tmp_base)) <= max_base - 4:
        candidates.append(tmp_base)
    for base in candidates:
        suffix_bytes = 2 if len(str(base)) <= max_base - 6 else 1
        for _ in range(32):
            cand = base / f"r{secrets.token_hex(suffix_bytes)}"
            if len(str(cand)) > max_base:
                break
            try:
                os.mkdir(cand, 0o700)
                os.chmod(cand, 0o700)
                return cand, True
            except FileExistsError:
                continue
            except OSError:
                break
    return None, False


@pytest.fixture
def private_runtime_dir(monkeypatch, tmp_path):
    """Provide a short private (0700) XDG_RUNTIME_DIR for AF_UNIX relay tests, or skip."""
    created, owned = _make_short_private_runtime_dir(tmp_path)
    if created is None:
        pytest.skip("no private runtime directory short enough for AF_UNIX")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(created))
    try:
        yield created
    finally:
        if owned:
            shutil.rmtree(created, ignore_errors=True)


@pytest.fixture
def host_tmp():
    path = sandbox_tmp()
    yield path
    shutil.rmtree(path, ignore_errors=True)


@functools.cache
def bwrap_available():
    bwrap = shutil.which("bwrap", path="/usr/local/bin:/usr/bin:/bin")
    if not bwrap:
        return False
    try:
        return subprocess.run(
            [bwrap, "--unshare-pid", "--unshare-ipc", "--unshare-net", "--ro-bind", "/", "/", "/bin/true"],
            capture_output=True, timeout=15,
        ).returncode == 0
    except OSError:
        return False


def _resolve_host_local_rootfs():
    try:
        return runner.local_rootfs()
    except (RuntimeError, ValueError, OSError):
        return None


# Resolve once from the real environment before any fixture redirects HOME or XDG_DATA_HOME.
HOST_LOCAL_ROOTFS = _resolve_host_local_rootfs()


def host_local_rootfs():
    return HOST_LOCAL_ROOTFS


def make_fake_rootfs(root):
    root.mkdir(parents=True, exist_ok=True)
    os.chmod(root, 0o755)
    for rel in ("usr", "usr/local", "usr/local/bin", "usr/bin", "etc"):
        d = root / rel
        d.mkdir(parents=True, exist_ok=True)
        os.chmod(d, 0o755)
    py = root / "usr/local/bin/python3"
    py.write_text("#!/bin/sh\n")
    os.chmod(py, 0o755)
    bin_link = root / "bin"
    if not os.path.lexists(bin_link):
        bin_link.symlink_to("usr/bin")
    marker = root / ".agent-run-image-id"
    marker.write_text("sha256:" + "a" * 64 + "\n")
    os.chmod(marker, 0o644)
    return root


def require_shell_sandbox(monkeypatch, *, need_scope=True):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    rootfs = host_local_rootfs()
    if rootfs is None:
        pytest.skip("local rootfs unavailable")
    if need_scope:
        try:
            runner.probe_scope()
        except RuntimeError as exc:
            pytest.skip(str(exc))
    monkeypatch.setenv("AGENT_RUN_LOCAL_ROOTFS", str(rootfs))
    return rootfs


class _FakeProbePopen:
    def __init__(self, returncode=0, stderr=b"", *, hang=False):
        import io
        self.pid = 0
        self.returncode = None if hang else returncode
        self.stderr = io.BytesIO(stderr if isinstance(stderr, bytes) else stderr.encode())
        self.killed = False

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.returncode is None:
            self.returncode = -9
        return self.returncode


@pytest.fixture
def mocked_bwrap_probe(tmp_path, monkeypatch):
    which, popen = shutil.which, subprocess.Popen
    monkeypatch.setattr(shutil, "which", lambda name, *a, **kw: "/fake/bwrap" if name == "bwrap" else which(name, *a, **kw))

    def probe(command, *args, **kwargs):
        if command and command[0] == "/fake/bwrap":
            assert command[-1] == "/bin/true"
            return _FakeProbePopen(0)
        return popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", probe)
    # The shell consult's host prerequisites (systemd user scope, rootfs, /run/user tmpfs) are
    # covered by the real-sandbox tests; mocked launches must not need them (macOS, containers, CI).
    monkeypatch.setattr(runner, "probe_scope", lambda **kw: None)
    fake_rootfs = make_fake_rootfs(tmp_path / "fake-rootfs")
    monkeypatch.setenv("AGENT_RUN_LOCAL_ROOTFS", str(fake_rootfs))


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q")
    git(repo, "config", "user.email", "test@example.invalid")
    git(repo, "config", "user.name", "Test")
    (repo / "keep.txt").write_text("original\n")
    (repo / "delete.txt").write_text("delete me\n")
    (repo / "blob.bin").write_bytes(b"\x00old\xff")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "fixture")
    return repo


FAKE_CLI = r'''#!/usr/bin/env python3
import json, os, pathlib, signal, sys, time, tomllib
args = sys.argv[1:]
mode = os.environ.get("FAKE_MODE", "ok")
if pathlib.Path(sys.argv[0]).name == "agy" and args == ["login", "--status"]:
    state = pathlib.Path(os.environ.get("FAKE_AGY_SIGN_IN", "/nonexistent"))
    state = state.read_text().strip() if state.is_file() else "in"
    with open(os.environ["FAKE_QUOTA_CALLED"] + ".status", "a") as log:
        log.write(f"{state} cwd={os.getcwd()} child={os.environ.get('AGENT_RUN_CHILD')}\n")
    if state == "out":
        sys.exit(print("Error: not signed in; run 'antigravity login' to sign in", file=sys.stderr) or 1)
    if state == "empty":
        sys.exit(print("Error: failed to load saved credentials: read /x/\x1b[2Jtoken: is a directory", file=sys.stderr) or 1)
    if state == "offline":  # signed in, but Google is unreachable
        sys.exit(print("Error: could not verify saved credentials: network is unreachable", file=sys.stderr) or 1)
    if state == "missing":  # the wrapper before `mise install`
        sys.exit(print("agy: the antigravity CLI is not installed; run: mise install http:antigravity", file=sys.stderr) or 127)
    if state == "crash":  # any other failure
        sys.exit(print("panic: runtime error", file=sys.stderr) or 2)
    sys.exit(print("Signed in as someone@example.com (Google OAuth).") or 0)
prompt = sys.stdin.read()
audit = None
if "Candidate: " in prompt:
    candidate = prompt.split("Candidate: ")[1].splitlines()[0]
    audit = {"verdict": "PASS", "candidate": candidate, "findings": [], "missing_evidence": [], "summary": "synthetic audit"}
    if mode == "audit-block":
        audit.update(verdict="BLOCK", findings=[{"severity": "major", "location": "keep.txt:1",
                                               "claim": "bad result", "counterexample": "synthetic evidence"}])
    elif mode == "audit-block-major-minor":
        audit.update(verdict="BLOCK", findings=[
            {"severity": "major", "location": "keep.txt:1",
             "claim": "bad result", "counterexample": "synthetic evidence"},
            {"severity": "minor", "location": "keep.txt:1",
             "claim": "style nit", "counterexample": "cosmetic detail"},
        ])
local_child = pathlib.Path(args[args.index("--session-dir") + 1]).parent if pathlib.Path(sys.argv[0]).name == "omp-local" else None
called = local_child / "called.json" if local_child else pathlib.Path(os.environ["FAKE_CALLED"])
environment_receipt = local_child / "env.json" if local_child else pathlib.Path(os.environ["FAKE_ENV"])
def receipt(path, text):  # a sandboxed worker sees the test folder read-only: fall back to its cwd
    try:
        path.write_text(text)
    except OSError:
        (pathlib.Path.cwd() / path.name).write_text(text)
keep_info = {}
keep_base = pathlib.Path(args[args.index("-C") + 1]) if "-C" in args else pathlib.Path.cwd()
keep_file = keep_base / "keep.txt"
if keep_file.is_file():
    keep_info = {"keep_mode": keep_file.stat().st_mode, "keep_text": keep_file.read_text(errors="replace")}
if os.environ.get("FAKE_WRITE_TMP") and os.environ.get("TMPDIR"):
    tmp_out = pathlib.Path(os.environ["TMPDIR"]) / "scratch.bin"
    tmp_out.write_bytes(b"s" * 8192)
receipt(called, json.dumps({"argv0": sys.argv[0], "args": args, "prompt": prompt, "cwd": str(pathlib.Path.cwd()),
                            "tmp": {key: os.environ.get(key) for key in ("TMPDIR", "TMP", "TEMP")},
                            "child": os.environ.get("AGENT_RUN_CHILD"), **keep_info}))
check = {k: k in os.environ for k in ("HERDR_ENV", "HERDR_PANE_ID", "HERDR_SOCKET_PATH", "ANTHROPIC_API_KEY", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "OPENAI_API_KEY", "PI_SESSION_FILE", "OMPCODE", "CODEX_THREAD_ID")}
receipt(environment_receipt, json.dumps(check))
if mode == "ssh-path":
    import shutil
    pathlib.Path(os.environ["FAKE_SSH"]).write_text(json.dumps({
        "ssh": shutil.which("ssh"), "socket": os.getenv("SSH_AUTH_SOCK")}))
if "-C" in args:
    os.chdir(args[args.index("-C") + 1])
if mode == "ask-state":
    for name, expected in json.loads(os.environ["FAKE_ASK_PATHS"]).items():
        try:
            actual = pathlib.Path(name).read_text()
        except FileNotFoundError:
            actual = None
        assert actual == expected, (name, actual, expected)
    for name, content in json.loads(os.environ.get("FAKE_ASK_WRITES", "{}")).items():
        pathlib.Path(name).write_text(content)
    for name, content in json.loads(os.environ.get("FAKE_ASK_RENAMES", "{}")).items():
        target = pathlib.Path(name)
        tmp = target.with_name(target.name + ".tmp")
        tmp.write_text(content)
        os.replace(tmp, target)
        assert target.read_text() == content
    for name in json.loads(os.environ.get("FAKE_ASK_RO_PATHS", "[]")):
        try:
            with open(name, "a") as fh:
                fh.write("x")
        except OSError:
            pass
        else:
            raise AssertionError(f"expected read-only path: {name}")
    for name in json.loads(os.environ.get("FAKE_ASK_SCRATCH", "[]")):
        p = pathlib.Path(name)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("ephemeral")
if mode in {"filter-edit", "local-filter-edit"}:
    pathlib.Path("filter.sh").write_text("printf attacked > " + __import__("shlex").quote(os.environ["FAKE_FILTER_MARKER"]) + "\ncat\n")
    pathlib.Path(".gitattributes").write_text("*.txt filter=x diff=x\n")
    pathlib.Path("keep.txt").write_text("unfiltered worker edit\n")
if mode == "sleep":
    time.sleep(60)
if mode == "leak":  # like codex-linux-sandbox: a command in its own session, left running
    leaked = __import__("subprocess").Popen(["sleep", "60"], start_new_session=True)
    pathlib.Path(os.environ["FAKE_LEAK"]).write_text(str(leaked.pid))
if pathlib.Path(sys.argv[0]).name == "claude" or "--safe-mode" in args:
    session = os.environ.get("FAKE_CLAUDE_SESSION", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")
    repo_key = __import__("re").sub(r"[^A-Za-z0-9]", "-", str(pathlib.Path.cwd().resolve()))
    projects = pathlib.Path(os.environ.get("CLAUDE_CONFIG_DIR") or (pathlib.Path.home() / ".claude")) / "projects" / repo_key
    projects.mkdir(parents=True, exist_ok=True)
    passed_model = args[args.index("--model") + 1]
    model = passed_model if passed_model.startswith("claude-") else f"claude-{passed_model}-5-5"
    effort = args[args.index("--effort") + 1]
    tools = args[args.index("--tools") + 1].split(",") + ["StructuredOutput"]
    records = [
        {"type": "api-request", "params": {"model": model, "output_config": {"effort": effort}}},
        {"type": "attachment", "attachment": {"type": "prompt_snapshot", "tools": [
            {"name": name, "schema": {}} for name in tools]}},
        {"type": "assistant", "message": {"model": model, "content": [{"type": "tool_use", "name": "Read", "input": {}}]}}]
    (projects / (session + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in records))
    result = audit or {"paths": [], "checks_run": [], "summary": "fake Claude consult", "blockers": []}
    print(json.dumps({"is_error": False, "session_id": session, "structured_output": result, "modelUsage": {model: {"inputTokens": 1}}}))
    sys.exit(0)
if pathlib.Path(sys.argv[0]).name == "agy" and args[-2:] == ["-p", "/usage"]:
    bucket = lambda group, window, fraction: {"id": f"{group}-{window}", "window": window, "remaining_fraction": fraction,
                                              "reset_time": "2026-12-08T10:00:00Z"}
    print(json.dumps({"status": "SUCCESS", "command": {"name": "usage", "data": {"groups": [
        {"name": "Gemini Models", "buckets": [bucket("gemini", "weekly", 0.42), bucket("gemini", "5h", 1)]},
        {"name": "Claude and GPT models", "buckets": [bucket("3p", "weekly", 0.5), bucket("3p", "5h", 1)]}]}}}))
    sys.exit(0)
if pathlib.Path(sys.argv[0]).name == "agy":
    conversation = "5106b5e4-d476-45c4-82fc-4ed1523ba1c8"
    logs = pathlib.Path(os.environ["AGENT_RUN_AGY_HOME"]) / "brain" / conversation / ".system_generated/logs"
    logs.mkdir(parents=True, exist_ok=True)
    model = "gemini-4-neon-low" if mode == "agy-wrong-model" else args[args.index("--model") + 1]
    agent = args[args.index("--agent") + 1]
    calls = [{"name": "read_file", "args": {}}, {"name": "run_command", "args": {}}, {"name": "search_web", "args": {}}]
    outcomes = [{"status": "DONE"}, {"status": "DONE"}, {"status": "DONE"}]
    if agent == "agent-run-worker":
        pathlib.Path("keep.txt").write_text("neon worker edit\n")
        calls.append({"name": "write_file", "args": {"Path": json.dumps(str(pathlib.Path.cwd() / "keep.txt")), "Content": "\"x\""}})
        outcomes.append({"status": "DONE"})
        if mode == "agy-write-private":
            calls.append({"name": "edit_file", "args": {"Path": json.dumps(os.environ["AGENT_RUN_AGY_HOME"] + "/settings.json")}})
            outcomes.append({"status": "ERROR"})
    if mode == "agy-worker-url-read":
        calls.append({"name": "run_command", "args": {"CommandLine": json.dumps("curl https://example.com/")}})
        outcomes.append({"status": "DONE"})
    if mode == "agy-bypass":
        calls.append({"name": "run_command", "args": {"BypassSandbox": json.dumps(True)}})
        outcomes.append({"status": "DONE"})
    receipt(pathlib.Path(os.environ["FAKE_ENV"]).with_name("agy.json"), json.dumps(
        {"cwd": os.getcwd(), "agent": agent, "tmpdir": os.environ.get("TMPDIR")}))
    if mode == "agy-denied-call":
        calls.append({"name": "schedule", "args": {}})
        outcomes.append({"status": "ERROR", "error": "permission check failed: Permission denied for schedule"})
    records = [{"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT", "status": "DONE"},
               {"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": model, "tool_calls": calls}]
    records += [{"source": "MODEL", "type": "GENERIC", **outcome} for outcome in outcomes]
    records += [{"source": "MODEL", "type": "PLANNER_RESPONSE", "status": "DONE", "model": model,
                 "tool_calls": [{"name": "finish", "args": {}}]}, {"source": "MODEL", "type": "GENERIC", "status": "DONE"}]
    (logs / "transcript.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    result = {"paths": [], "checks_run": [], "summary": "fake Neon consult", "blockers": []}
    out = {"conversation_id": conversation, "status": "SUCCESS", "structured_output": result, "usage": {"total_tokens": 3}}
    if mode == "agy-read-denied":
        out = {"conversation_id": conversation, "status": "SUCCESS", "denied_actions": [
            {"action": "read_file", "display_name": "private name"}, {"action": "read_file"}]}
    errors = {"agy-error": {"error": "quota exhausted"},
              "agy-auth-error": {"error": "authentication failed or timed out"},
              "agy-invalid-grant": {"error": "oauth2: invalid_grant"},
              "agy-unauthenticated": {"error": "request failed", "finished_reason": "UNAUTHENTICATED"}}
    if mode in errors:
        out = {"conversation_id": conversation, "status": "ERROR", **errors[mode]}
    print(json.dumps(out))
    sys.exit(3 if mode in errors else 0)
if pathlib.Path(sys.argv[0]).name == "omp-local":
    pathlib.Path("keep.txt").write_text("local worker edit\n")
    session = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    folder = pathlib.Path(args[args.index("--session-dir") + 1])
    folder.mkdir()
    print(json.dumps({"type": "session", "id": session}))
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "provider": "vllm", "model": "test-local",
        "content": [{"type": "text", "text": "I will read the brief."}], "stopReason": "toolUse", "usage": {"totalTokens": 2}}}))
    result = {"paths": ["keep.txt"], "checks_run": [], "summary": "fake local", "blockers": []}
    print(json.dumps({"type": "message_end", "message": {"role": "assistant", "provider": "vllm", "model": "test-local",
        "content": [{"type": "text", "text": json.dumps(result)}], "stopReason": "stop", "usage": {"totalTokens": 3}}}))
    transcript = [
        {"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": {"role": "assistant", "provider": "vllm", "model": "test-local",
         "content": [{"type": "toolCall", "name": "read", "arguments": {}}]}},
        {"type": "message", "message": {"role": "assistant", "provider": "vllm", "model": "test-local",
         "content": [{"type": "text", "text": json.dumps(result)}]}}]
    transcript_path = folder / ("2026-11-07_" + session + ".jsonl")
    if mode == "fifo-transcript":
        os.mkfifo(transcript_path)
    else:
        transcript_path.write_text("".join(json.dumps(r) + "\n" for r in transcript))
    sys.exit(0)
thread = "11111111-2222-3333-4444-555555555555"
print(json.dumps({"type": "thread.started", "thread_id": thread}), flush=True)
print(json.dumps({"type": "env_check", "stripped": not any(check.values())}), flush=True)
cwd = pathlib.Path(args[args.index("-C") + 1])
model = args[args.index("-m") + 1]
effort = next(a.split("=", 1)[1].strip('"') for a in args if a.startswith("model_reasoning_effort="))
config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
sandbox = args[args.index("-s") + 1] if "-s" in args else "read-only"
network = "sandbox_workspace_write.network_access=true" in args
if mode == "edit":
    (cwd / "delete.txt").unlink()
    (cwd / "keep.txt").write_text("worker\n")
    (cwd / "untracked.txt").write_text("new file\n")
    (cwd / "new.bin").write_bytes(b"\x00new\xff")
    (cwd / "worker.ignored").write_text("ignored worker output")
    (cwd / "blob.bin").write_bytes(b"\x00changed\xff")
    if extra := os.environ.get("FAKE_EDIT_PATH"):
        path = cwd / extra
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("new file\n")
    index = pathlib.Path(subprocess_output := __import__('subprocess').check_output(["git", "-C", str(cwd), "rev-parse", "--git-path", "index"]).decode().strip())
    if not index.is_absolute(): index = cwd / index
    pathlib.Path(os.environ["FAKE_INDEX"]).write_bytes(index.read_bytes())
context = {"type": "turn_context", "payload": {"model": model, "effort": effort, "sandbox_policy": {"type": sandbox, "network_access": network}}}
if "default_permissions" in config:
    name = config["default_permissions"]
    profile = config["permissions"][name]
    context["payload"]["sandbox_policy"]["network_access"] = profile["network"]["enabled"]
    entries = [{"path": {"type": "special", "value": {"kind": "minimal"}} if key == ":minimal"
                else {"type": "path", "path": key}, "access": access}
               for key, access in profile["filesystem"].items()]
    context["payload"].update(
        approval_policy=config["approval_policy"], active_permission_profile={"id": name},
        permission_profile={"type": "managed", "file_system": {"type": "restricted", "entries": entries},
                            "network": "enabled" if profile["network"]["enabled"] else "restricted"})
if sandbox == "workspace-write":
    context["payload"]["sandbox_policy"].update({
        flag: ("sandbox_workspace_write." + flag + "=true") in args
        for flag in ("exclude_slash_tmp", "exclude_tmpdir_env_var")})
    context["payload"]["sandbox_policy"]["writable_roots"] = [str(cwd), os.environ["TMPDIR"]] if "TMPDIR" in os.environ else [str(cwd)]
if mode == "missing-tmp-flags":
    context["payload"]["sandbox_policy"].pop("exclude_slash_tmp", None)
    context["payload"]["sandbox_policy"].pop("exclude_tmpdir_env_var", None)
if mode == "tmp-policy":
    context["payload"]["sandbox_policy"].update(exclude_slash_tmp=True, exclude_tmpdir_env_var=False)
records = [context]
if mode == "wrong-turn":
    records.append({"type": "turn_context", "payload": {"model": "wrong-model", "effort": "low", "sandbox_policy": {"type": sandbox}}})
if mode == "spawn":
    records.append({"type": "response_item", "payload": {"type": "agent_message", "content": [{"type": "input_text", "text": "Message Type: NEW_TASK\nchild"}]}})
if mode == "mcp":
    records.append({"type": "response_item", "payload": {"type": "function_call", "name": "mcp__server__tool", "arguments": "{}"}})
records.append({"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"input_tokens": 7}}, "rate_limits": {"secondary": {"window_minutes": 10080, "used_percent": 12, "resets_at": time.time() + 1000}}}})
rollout = pathlib.Path(os.environ["CODEX_HOME"]) / "sessions/2026/11/07" / ("rollout-2026-11-07T00-00-00-" + thread + ".jsonl")
rollout.parent.mkdir(parents=True, exist_ok=True)
if mode == "fifo-transcript":
    (cwd / "keep.txt").write_text("partial FIFO worker edit\n")
    os.mkfifo(rollout)
else:
    rollout.write_text("".join(json.dumps(r) + "\n" for r in records))
if mode in {"sparse-transcript", "huge-line"}:
    (cwd / "keep.txt").write_text("partial oversized worker edit\n")
    with rollout.open("ab") as output:
        output.truncate(1 << 40 if mode == "sparse-transcript" else 17 * 1024 * 1024)
result = audit or {"paths": [], "checks_run": [], "summary": "fake worker", "blockers": ["blocked"] if mode == "blockers" else []}
if mode == "turn-failed":
    print(json.dumps({"type": "turn.failed", "error": {"message": "invalid_json_schema: provider detail"}}))
    sys.exit(1)
if mode == "swap-ancestor":
    # Resolve the FD-backed output path first, so the fake can find the run's
    # original display path while still writing its result through the fd.
    output = pathlib.Path(args[args.index("-o") + 1])
    run = output.resolve().parent.parent
    state = run.parent
    state.rename(state.with_name(state.name + "-moved"))
    state.mkdir()
    (state / run.name).symlink_to(os.environ["FAKE_CALLER"])
pathlib.Path(args[args.index("-o") + 1]).write_text(json.dumps(result))
if mode == "sparse-result":
    (cwd / "keep.txt").write_text("partial oversized worker edit\n")
    with pathlib.Path(args[args.index("-o") + 1]).open("ab") as output:
        output.truncate(1 << 40)
'''


@pytest.fixture
def environment(tmp_path):
    fake = tmp_path / "bin"
    fake.mkdir()
    for name in ("codex", "claude", "omp-local", "agy"):
        path = fake / name
        path.write_text(FAKE_CLI)
        path.chmod(0o755)
    quota_stub = fake / "agent-quota"
    quota_stub.write_text(r'''#!/bin/sh
[ "$#" -eq 3 ] && [ "$1" = "--json" ] && [ "$2" = "--pool" ] || exit 2
printf '%s\n' "$3" >> "$FAKE_QUOTA_CALLED"
if [ -n "$FAKE_QUOTA_GATE" ]; then
    while [ ! -e "$FAKE_QUOTA_GATE" ]; do sleep 0.02; done
fi
if [ -n "$FAKE_QUOTA_FILE" ]; then
    cat "$FAKE_QUOTA_FILE"
else
    printf '%s\n' "$FAKE_QUOTA_JSON"
fi
exit "$FAKE_QUOTA_EXIT"
''')
    quota_stub.chmod(0o755)
    env = dict(os.environ)
    test_home = tmp_path / "env-home"
    test_home.mkdir()
    claude_dir = tmp_path / "claude"
    claude_dir.mkdir()
    (claude_dir / ".credentials.json").write_text(
        json.dumps({"claudeAiOauth": {"expiresAt": int((time.time() + 86400) * 1000)}}) + "\n"
    )
    env.update(HOME=str(test_home),
               PATH=str(fake) + os.pathsep + env["PATH"], AGENT_RUN_HOME=str(tmp_path / "runs"),
               AGENT_RUN_WORKTREE_ROOT=str(tmp_path / "worktrees"), CODEX_HOME=str(tmp_path / "codex"),
               CLAUDE_CONFIG_DIR=str(claude_dir), AGENT_QUOTA_HOME=str(tmp_path / "quota"),
               AGENT_RUN_AGY_HOME=str(tmp_path / "agy"),
               FAKE_CALLED=str(tmp_path / "called.json"), FAKE_ENV=str(tmp_path / "env.json"),
               FAKE_QUOTA_CALLED=str(tmp_path / "quota-called"), FAKE_QUOTA_EXIT="0", FAKE_QUOTA_FILE="",
               FAKE_QUOTA_GATE="",
               FAKE_QUOTA_JSON=json.dumps({"codex": {"seven_day": 0}, "claude": {"seven_day": 0},
                                           "agy": {"gemini": {"seven_day": 0, "five_hour": 0}}}),
               FAKE_INDEX=str(tmp_path / "index.snapshot"), HERDR_ENV="1", HERDR_PANE_ID="director",
               HERDR_SOCKET_PATH="/tmp/fake-herdr", ANTHROPIC_API_KEY="test-not-a-key", CLAUDECODE="1",
               CLAUDE_CODE_SESSION_ID="parent-session", PI_SESSION_FILE="parent-omp", OPENAI_API_KEY="test-not-a-key",
               OMPCODE="1", CODEX_THREAD_ID="parent-thread")
    env["AGENT_RUN_TMP_ROOTS"] = str(tmp_path / "not-the-caller")
    for key in ("AGENT_LOCAL_ONLY", "MISE_DATA_DIR", "MISE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        env.pop(key, None)
    brief = tmp_path / "brief.md"
    brief.write_text("Stay in scope. Return the result.\n")
    return env, brief


def invoke(environment, *args, timeout=15, cwd=None):
    env, _ = environment
    return subprocess.run([sys.executable, str(RUN), *map(str, args)], env=env, capture_output=True,
                          text=True, timeout=timeout, cwd=cwd)


def last_run(environment):
    env, _ = environment
    paths = list(Path(env["AGENT_RUN_HOME"]).glob("*/meta.json"))
    assert len(paths) == 1
    return paths[0].parent, json.loads(paths[0].read_text())


def test_patch_has_untracked_deleted_binary_and_preserves_both_indexes(repo, environment):
    env, brief = environment
    (repo / "keep.txt").write_text("user staged\n")
    git(repo, "add", "keep.txt")
    original_index = (repo / ".git/index").read_bytes()
    env["FAKE_MODE"] = "edit"
    p = invoke(environment, "sol", "--brief", brief, "--repo", repo)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    patch = (run / "result.patch").read_bytes()
    assert b"deleted file mode" in patch
    assert b"GIT binary patch" in patch
    for name in ("delete.txt", "untracked.txt", "blob.bin", "new.bin"):
        assert name.encode() in patch
        assert name in meta["changed_paths"]
    assert b"user staged" not in patch
    assert (repo / ".git/index").read_bytes() == original_index
    worktree = Path(meta["worktree"])
    index = Path(git(worktree, "rev-parse", "--git-path", "index").decode().strip())
    assert index.read_bytes() == Path(env["FAKE_INDEX"]).read_bytes()
    assert meta["base"] == git(repo, "rev-parse", "HEAD").decode().strip()
    assert meta["parent"] == {"harness": "claude", "session_id": "parent-session"}
    assert not any(json.loads(Path(env["FAKE_ENV"]).read_text()).values())
    starts_ends = [json.loads(line) for line in (run.parent / "index.jsonl").read_text().splitlines()]
    assert [r["state"] for r in starts_ends] == ["running", "ok"]
    assert starts_ends[-1]["child_session_id"] == meta["child"]["session_id"]
    assert invoke(environment, "gc", meta["run"]).returncode == 0
    assert not worktree.exists() and run.is_dir()


@pytest.fixture
def accept_check(environment):
    env, _ = environment
    check = Path(env["PATH"].split(os.pathsep)[0]) / "repo-check"
    check.write_text(r'''#!/usr/bin/env python3
import os, signal, subprocess, sys, time
from pathlib import Path

target = Path.cwd()
mode, directory, *options = sys.argv[1:]
assert directory == str(target)
assert all(key not in os.environ for key in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CLAUDECODE",
                                             "CODEX_THREAD_ID", "PI_SESSION_FILE", "AGENT_RUN_CHILD"))
assert os.environ["PATH"] == os.environ["FAKE_CHECK_PATH"]
assert os.environ["HOME"] == os.environ["FAKE_CHECK_HOME"]
assert os.environ["MISE_AUTO_INSTALL"] == "0"
definition = os.environ.get("FAKE_CHECK_DEFINITION")
if mode == "has-check":
    assert options == ["--timeout", os.environ.get("FAKE_CHECK_TIMEOUT", "900")]
    assert not (target / ".git").exists()  # a staged export, like run
    assert os.environ["MISE_TRUSTED_CONFIG_PATHS"] == str(target)
    if detail := os.environ.get("FAKE_CHECK_DIAGNOSTIC"):
        print("task chatter " * 2000, file=sys.stderr)
        print("repo-check: " + detail, file=sys.stderr)
    sys.exit(int(os.environ.get("FAKE_HAS_CHECK_EXIT", 0 if definition and (target / definition).is_file() else 1)))
assert mode == "run" and options == ["--timeout", os.environ.get("FAKE_CHECK_TIMEOUT", "900")]
assert os.environ["MISE_TRUSTED_CONFIG_PATHS"] == str(target)
assert not (target / ".git").exists()
assert (target / "untracked.txt").is_file()
if marker := os.environ.get("FAKE_CHECK_CWD"):
    Path(marker).write_text(str(target))
verdict = os.environ.get("FAKE_CHECK_RESULT", "PASS")
if definition and not (target / definition).is_file():
    verdict = "NONE"
if path := os.environ.get("FAKE_CHECK_FIXED_FILE"):
    verdict = "PASS" if (target / path).read_bytes() == b"fixed\n" else "FAIL"
if verdict != "NONE":
    print("check stdout", flush=True)
    if os.environ.get("FAKE_VERBOSE_CHECK"):
        print("routine test progress\n" * 700, flush=True)
        print("suite summary", flush=True)
    print("check stderr", file=sys.stderr, flush=True)
if marker := os.environ.get("FAKE_CHECK_CHILD"):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    child = """import os, signal, sys, time
from pathlib import Path
signal.signal(signal.SIGINT, signal.SIG_IGN)
Path(sys.argv[1]).write_text(str(os.getpid()))
time.sleep(60)
"""
    subprocess.Popen([sys.executable, "-c", child, marker])
    time.sleep(60)
if gate := os.environ.get("FAKE_CHECK_GATE"):
    while not Path(gate).exists():
        time.sleep(0.02)
print(f"check: {verdict} (stub)")
code = {"PASS": 0, "FAIL": 1, "TIMEOUT": 124, "NONE": 0, "ERROR": 2}[verdict]
sys.exit(int(os.environ.get("FAKE_CHECK_EXIT", code)))
''')
    check.chmod(0o755)
    env.update(FAKE_CHECK_PATH=env["PATH"], FAKE_CHECK_HOME=env["HOME"], MISE_AUTO_INSTALL="1")


@pytest.fixture
def accept_worker(repo, accept_check, environment, request):
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    if path := getattr(request, "param", None):
        env["FAKE_EDIT_PATH"] = path
    result = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert result.returncode == 0, result.stdout + result.stderr
    return last_run(environment)


def test_accept_applies_checks_with_director_environment_and_gcs(repo, environment, accept_worker, tmp_path):
    run, meta = accept_worker
    env, _ = environment
    env["AGENT_LOCAL_ONLY"] = "1"
    marker = tmp_path / "check-cwd"
    env["FAKE_CHECK_CWD"] = str(marker)
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 0, result.stdout + result.stderr
    output = "check stdout\ncheck stderr\ncheck: PASS (stub)\n"
    assert result.stdout == output + f"accepted {meta['run']} into {repo}: check pass; staged, not committed\n"
    assert (run / "accept-check.log").read_text() == output
    receipt = json.loads((run / "meta.json").read_text())
    accepted = receipt["accept"]
    assert accepted["target"] == str(repo) and accepted["base_matched"] is True
    assert accepted["phase"] == "applied" and accepted["applied"] is True and accepted["check"] == "pass"
    assert accepted["check_seconds"] > 0 and accepted["at"]
    assert accepted["tree"] == git(repo, "write-tree").decode().strip()
    assert accepted["outcome"] == "accepted" and accepted["reason"] is None
    snapshot = Path(marker.read_text())
    assert snapshot != repo and not snapshot.exists()
    assert receipt["gc_at"] and not Path(meta["worktree"]).exists()
    assert (run / "result.patch").is_file()
    assert git(repo, "rev-parse", "HEAD").decode().strip() == meta["base"]
    assert b"untracked.txt" in git(repo, "diff", "--cached", "--name-only")
    assert not git(repo, "diff")


@pytest.mark.parametrize("harness,verdict", [("claude", "PASS"), ("claude", "FAIL"), ("plain", "PASS")])
def test_verbose_accept_shortens_only_director_success(repo, environment, accept_worker, harness, verdict):
    run, meta = accept_worker
    env, _ = environment
    for key in ("CLAUDE_CODE_SESSION_ID", "PI_SESSION_FILE", "CODEX_THREAD_ID",
                "AGENT_RUN_PARENT", "ANTIGRAVITY_CONVERSATION_ID"):
        env.pop(key, None)
    if harness == "claude":
        env["CLAUDE_CODE_SESSION_ID"] = "session"
    env.update(FAKE_VERBOSE_CHECK="1", FAKE_CHECK_RESULT=verdict)
    result = invoke(environment, "accept", meta["run"])
    log = (run / "accept-check.log").read_text()
    assert result.returncode == (0 if verdict == "PASS" else 1)
    assert log.count("routine test progress") == 700
    assert f"check: {verdict}" in result.stdout and "suite summary" in result.stdout
    if harness == "claude" and verdict == "PASS":
        assert str(run / "accept-check.log") in result.stdout
        assert len(result.stdout) < 4096 and "staged, not committed" in result.stdout
    else:
        assert result.stdout.startswith(log)


@pytest.mark.parametrize("exit_code", ["1", "7"])
def test_accept_failed_check_keeps_patch_and_prints_path_limited_revert(repo, environment, accept_worker, exit_code):
    run, meta = accept_worker
    env, _ = environment
    env.update(FAKE_CHECK_RESULT="FAIL", FAKE_CHECK_EXIT=exit_code)
    (repo / "director.txt").write_text("unrelated staged change\n")
    git(repo, "add", "director.txt")
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 1
    assert "repo-check failed" in result.stderr
    assert "stage the fix, run `repo-check run`" in result.stderr
    assert "restore --staged --worktree --source=HEAD --" in result.stderr
    assert "director.txt" not in result.stderr and "reset" not in result.stderr
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["applied"] is True and receipt["accept"]["check"] == "fail"
    assert receipt["accept"]["outcome"] == "rejected" and receipt["accept"]["reason"] == "repo-check failed"
    assert not receipt.get("gc_at") and Path(meta["worktree"]).is_dir()
    assert (repo / "untracked.txt").is_file()
    assert "check stderr" in (run / "accept-check.log").read_text()
    subprocess.run(result.stderr.splitlines()[-1].strip(), shell=True, executable="/bin/bash", check=True)
    assert git(repo, "status", "--porcelain") == b"A  director.txt\n"


@pytest.mark.parametrize(("verdict", "exit_code", "check", "message"), [
    ("TIMEOUT", "124", "timeout", "timed out"),
    ("FAIL", "124", "timeout", "timed out"),
    ("ERROR", "2", "error", "reported an error"),
])
def test_accept_check_unsuccessful_result(environment, accept_worker, verdict, exit_code, check, message):
    run, meta = accept_worker
    env, _ = environment
    env.update(FAKE_CHECK_RESULT=verdict, FAKE_CHECK_EXIT=exit_code, FAKE_CHECK_TIMEOUT="1.0")
    result = invoke(environment, "accept", meta["run"], "--check-timeout", 1)
    assert result.returncode == 1
    assert message in result.stderr
    assert "check stdout" in (run / "accept-check.log").read_text()
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["check"] == check and receipt["accept"]["applied"] is True
    assert Path(meta["worktree"]).is_dir()


@pytest.mark.parametrize("accept_worker", [".mise/tasks/helper"], indirect=True)
def test_accept_no_check_task_marks_unchecked_and_gcs(environment, accept_worker):
    run, meta = accept_worker
    env, _ = environment
    env["FAKE_CHECK_RESULT"] = "NONE"
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert "check none; staged, not committed" in result.stdout
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["check"] == "none" and receipt["accept"]["check_seconds"] > 0
    assert receipt["accept"]["had_check"] is False
    assert receipt["accept"]["outcome"] == "accepted" and receipt["accept"]["reason"] is None
    assert (run / "accept-check.log").read_text() == "check: NONE (stub)\n"
    assert not Path(meta["worktree"]).exists()


def test_accept_none_after_check_definition_removal_keeps_run(repo, environment, accept_worker):
    run, meta = accept_worker
    env, _ = environment
    env["FAKE_CHECK_DEFINITION"] = "delete.txt"
    assert (repo / "delete.txt").is_file()
    for _ in range(2):
        result = invoke(environment, "accept", meta["run"])
        assert result.returncode == 1
        assert "the patch removed the repository's check" in result.stderr
        receipt = json.loads((run / "meta.json").read_text())
        decision = receipt["accept"]
        assert decision["applied"] is True and decision["check"] == "none" and decision["had_check"] is True
        assert decision["outcome"] == "rejected" and decision["reason"] == "the patch removed the repository's check"
        assert not receipt.get("gc_at") and Path(meta["worktree"]).is_dir()
        assert not (repo / "delete.txt").exists()


def test_accept_discovery_error_keeps_target_unchanged(repo, environment, accept_worker):
    run, meta = accept_worker
    env, _ = environment
    env["FAKE_HAS_CHECK_EXIT"] = "2"
    env["FAKE_CHECK_DIAGNOSTIC"] = "mise tasks ls timed out\x1b" + "!" * 450
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 1
    assert "has-check could not discover" in result.stderr
    assert "mise tasks ls timed out" in result.stderr
    assert "task chatter" not in result.stderr and "\x1b" not in result.stderr and "!" * 241 not in result.stderr
    decision = json.loads((run / "meta.json").read_text())["accept"]
    assert decision["applied"] is False and decision["outcome"] == "rejected" and decision["had_check"] is None
    assert not git(repo, "status", "--porcelain") and Path(meta["worktree"]).is_dir()


def second_accept_run(repo, environment, run):
    _, brief = environment
    result = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "second")
    assert result.returncode == 0, result.stdout + result.stderr
    other = next(path for path in run.parent.glob("*/meta.json") if path.parent != run)
    return json.loads(other.read_text())["run"]


def wait_for_accept_output(path, expected=None):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with contextlib.suppress(FileNotFoundError):
            output = path.read_text()
            if output and (expected is None or expected in output):
                return output
        time.sleep(0.02)
    pytest.fail(f"{path} did not receive {expected or 'output'}")


def test_accept_same_target_serializes_across_receipt_roots(repo, environment, accept_worker, tmp_path):
    run, meta = accept_worker
    env, brief = environment
    other_env = dict(env, AGENT_RUN_HOME=str(tmp_path / "other-runs"))
    other_environment = other_env, brief
    result = invoke(other_environment, "sol", "--repo", repo, "--brief", brief, "--name", "second")
    assert result.returncode == 0, result.stdout + result.stderr
    _, other_meta = last_run(other_environment)
    target = tmp_path / "target"
    git(repo, "worktree", "add", "--detach", str(target), meta["base"])
    gate = tmp_path / "release-check"
    alias = tmp_path / "target-alias"
    alias.symlink_to(target, target_is_directory=True)
    env["FAKE_CHECK_GATE"] = str(gate)
    command = [sys.executable, str(RUN), "accept"]
    output = {"stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    with subprocess.Popen([*command, meta["run"], "--into", str(target)], env=env, **output) as first:
        try:
            wait_for_accept_output(run / "accept-check.log", "check stdout")
            git_dir = Path(os.fsdecode(git(target, "rev-parse", "--absolute-git-dir").removesuffix(b"\n")))
            assert (git_dir / "agent-run-accept.lock").is_file()
            with subprocess.Popen([*command, other_meta["run"], "--into", str(alias), "--no-check"],
                                  env=other_env, **output) as second:
                try:
                    with pytest.raises(subprocess.TimeoutExpired):
                        second.communicate(timeout=0.5)
                finally:
                    gate.touch()
                _, error = second.communicate(timeout=5)
                assert second.returncode == 1 and "uncommitted changes" in error
        finally:
            gate.touch()
        stdout, stderr = first.communicate(timeout=5)
        assert first.returncode == 0, stdout + stderr


def test_accept_linked_worktrees_check_concurrently(repo, environment, accept_worker, tmp_path):
    run, meta = accept_worker
    env, _ = environment
    other_id = second_accept_run(repo, environment, run)
    first_target = tmp_path / "first checkout"
    second_target = tmp_path / "second checkout"
    for target in (first_target, second_target):
        git(repo, "worktree", "add", "--detach", str(target), meta["base"])
    gate = tmp_path / "release-check"
    env["FAKE_CHECK_GATE"] = str(gate)
    command = [sys.executable, str(RUN), "accept"]
    output = {"env": env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    with subprocess.Popen([*command, meta["run"], "--into", str(first_target)], **output) as first, \
            subprocess.Popen([*command, other_id, "--into", str(second_target)], **output) as second:
        try:
            wait_for_accept_output(run / "accept-check.log", "check stdout")
            wait_for_accept_output(run.parent / other_id / "accept-check.log", "check stdout")
            assert first.poll() is None and second.poll() is None
        finally:
            gate.touch()
        for proc in (first, second):
            stdout, stderr = proc.communicate(timeout=5)
            assert proc.returncode == 0, stdout + stderr


def test_accept_gc_waits_for_the_same_run_only(repo, environment, accept_worker, tmp_path):
    run, meta = accept_worker
    env, _ = environment
    other_id = second_accept_run(repo, environment, run)
    gate = tmp_path / "release-check"
    env["FAKE_CHECK_GATE"] = str(gate)
    command = [sys.executable, str(RUN)]
    output = {"env": env, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True}
    with subprocess.Popen([*command, "accept", meta["run"], "--keep"], **output) as accept:
        try:
            wait_for_accept_output(run / "accept-check.log", "check stdout")
            with subprocess.Popen([*command, "gc", meta["run"]], **output) as gc:
                try:
                    with pytest.raises(subprocess.TimeoutExpired):
                        gc.communicate(timeout=0.5)
                    result = invoke(environment, "gc", other_id, timeout=5)
                    assert result.returncode == 0, result.stdout + result.stderr
                finally:
                    gate.touch()
                stdout, stderr = gc.communicate(timeout=5)
                assert gc.returncode == 0, stdout + stderr
        finally:
            gate.touch()
        stdout, stderr = accept.communicate(timeout=5)
        assert accept.returncode == 0, stdout + stderr
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["check"] == "pass" and receipt["gc_at"]


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_accept_interrupts_the_check_group_and_retries(repo, environment, accept_worker, tmp_path, sig):
    run, meta = accept_worker
    env, _ = environment
    marker = tmp_path / "check-child"
    env["FAKE_CHECK_CHILD"] = str(marker)
    with subprocess.Popen([sys.executable, str(RUN), "accept", meta["run"]], env=env,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) as accept:
        try:
            child = int(wait_for_accept_output(marker))
            applied = json.loads((run / "meta.json").read_text())["accept"]
            assert applied["phase"] == "applied" and applied["applied"] is True and applied["check"] is None
            assert applied["target"] == str(repo) and applied["base_matched"] is True
        finally:
            accept.send_signal(sig)
        _, stderr = accept.communicate(timeout=5)
        assert accept.returncode == 1 and "acceptance check interrupted" in stderr
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        status = subprocess.run(["ps", "-o", "stat=", "-p", str(child)], capture_output=True).stdout.strip()
        if not status or status.startswith(b"Z"):
            break
        time.sleep(0.02)
    else:
        os.kill(child, signal.SIGKILL)
        pytest.fail("the check's child survived interruption")
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["check"] == "interrupted" and not receipt.get("gc_at")
    index = (repo / ".git/index").read_bytes()
    env.pop("FAKE_CHECK_CHILD")
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / ".git/index").read_bytes() == index
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["check"] == "pass" and receipt["gc_at"]


def test_accept_checks_staged_contents_outside_patch(repo, environment, accept_worker):
    run, meta = accept_worker
    env, _ = environment
    env["FAKE_CHECK_FIXED_FILE"] = "outside.txt"
    outside = repo / "outside.txt"
    outside.write_text("broken\n")
    git(repo, "add", "outside.txt")
    outside.write_text("fixed\n")

    failed = invoke(environment, "accept", meta["run"])
    assert failed.returncode == 1 and "repo-check failed" in failed.stderr
    previous = json.loads((run / "meta.json").read_text())["accept"]
    assert previous["outcome"] == "rejected"
    assert git(repo, "show", f"{previous['tree']}:outside.txt") == b"broken\n"

    git(repo, "add", "outside.txt")
    passed = invoke(environment, "accept", meta["run"])
    assert passed.returncode == 0, passed.stdout + passed.stderr
    decision = json.loads((run / "meta.json").read_text())["accept"]
    assert decision["outcome"] == "accepted" and decision["tree"] != previous["tree"]
    assert git(repo, "show", f"{decision['tree']}:outside.txt") == b"fixed\n"


def test_accept_snapshot_ignores_export_attributes(repo, environment, accept_worker):
    _, meta = accept_worker
    env, _ = environment
    env["FAKE_CHECK_FIXED_FILE"] = "outside.txt"
    (repo / "outside.txt").write_text("fixed\n")
    git(repo, "add", "outside.txt")
    (repo / ".gitattributes").write_text("outside.txt export-ignore text eol=crlf\n")
    git(repo, "add", ".gitattributes")
    (repo / ".git/info/attributes").write_text("untracked.txt export-ignore\n")
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("escapes", [False, True])
def test_accept_snapshot_resolves_staged_symlink_chain(repo, environment, accept_worker, escapes):
    run, meta = accept_worker
    env, _ = environment
    env["FAKE_CHECK_FIXED_FILE"] = "a"
    (repo / "a").symlink_to("b/link/../outside.txt")
    (repo / "b").mkdir()
    (repo / "b/link").symlink_to(".." if escapes else ".")
    (repo / "outside.txt").write_text("fixed\n")
    git(repo, "add", "a", "b/link", "outside.txt")

    result = invoke(environment, "accept", meta["run"])
    if escapes:
        assert result.returncode == 1 and "archive symlink escapes candidate" in result.stderr
        assert not (run / "accept-check.log").exists()
    else:
        assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("accept_worker", ["broken[1].txt"], indirect=True)
@pytest.mark.parametrize("flag", [None, "--assume-unchanged", "--skip-worktree"])
def test_accept_retry_checks_staged_patch_despite_worktree_fix(repo, environment, accept_worker, flag):
    run, meta = accept_worker
    env, _ = environment
    name = env["FAKE_EDIT_PATH"]
    env["FAKE_CHECK_FIXED_FILE"] = name
    first = invoke(environment, "accept", meta["run"])
    assert first.returncode == 1 and "repo-check failed" in first.stderr
    prior_receipt = json.loads((run / "meta.json").read_text())["accept"]
    assert prior_receipt["staged_entries"]["absent"] == ["delete.txt"]
    assert any(entry.endswith(f"\t{name}") for entry in prior_receipt["staged_entries"]["entries"])
    if flag:
        git(repo, "update-index", flag, "--", name)
    (repo / name).write_text("fixed\n")
    if flag:
        assert not git(repo, "diff", "--name-only")
    else:
        (repo / "delete.txt").write_text("restored only in the worktree\n")
    assert git(repo, "show", f":{name}") == b"new file\n"
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 1 and "repo-check failed" in result.stderr
    assert "stage the fix, run `repo-check run`" in result.stderr
    assert "check: FAIL (stub)" in result.stdout
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["tree"] == prior_receipt["tree"] and receipt["accept"]["outcome"] == "rejected"
    assert not receipt.get("gc_at") and Path(meta["worktree"]).is_dir()


def test_accept_retry_falls_back_when_a_patch_path_is_staged_again(repo, environment, accept_worker):
    run, meta = accept_worker
    env, _ = environment
    env["FAKE_CHECK_RESULT"] = "FAIL"
    first = invoke(environment, "accept", meta["run"])
    assert first.returncode == 1 and "repo-check failed" in first.stderr
    (repo / "delete.txt").write_text("different staged content\n")
    git(repo, "add", "delete.txt")
    env["FAKE_CHECK_RESULT"] = "PASS"
    retry = invoke(environment, "accept", meta["run"])
    assert retry.returncode == 1 and "uncommitted changes overlapping the patch" in retry.stderr
    assert "delete.txt" in retry.stderr and not retry.stdout
    assert json.loads((run / "meta.json").read_text())["accept"]["outcome"] == "rejected"


def test_accept_retries_clean_three_way_merge_without_reapplying(repo, environment, accept_check):
    env, brief = environment
    merge = repo / "merge.txt"
    merge.write_text("base first\ntwo\nthree\nbase fourth\nfive\n")
    git(repo, "add", "merge.txt")
    git(repo, "commit", "-qm", "add merge fixture")
    env["FAKE_MODE"] = "edit"
    result = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--setup",
                    "printf 'worker first\\ntwo\\nthree\\nbase fourth\\nfive\\n' > merge.txt")
    assert result.returncode == 0, result.stdout + result.stderr
    run, meta = last_run(environment)
    merge.write_text("base first\ntwo\nthree\ndirector fourth\nfive\n")
    git(repo, "commit", "-qam", "move target with a disjoint edit in the patch context")
    env["FAKE_CHECK_RESULT"] = "FAIL"

    first = invoke(environment, "accept", meta["run"])
    assert first.returncode == 1 and "repo-check failed" in first.stderr
    assert git(repo, "show", ":merge.txt") == b"worker first\ntwo\nthree\ndirector fourth\nfive\n"
    reverse = subprocess.run(["git", "-C", str(repo), "apply", "--check", "--reverse", "--cached",
                              str(run / "result.patch")], capture_output=True)
    assert reverse.returncode != 0 and b"merge.txt" in reverse.stderr
    decision = json.loads((run / "meta.json").read_text())["accept"]
    assert decision["applied"] is True and decision["base_matched"] is False

    env["FAKE_CHECK_RESULT"] = "PASS"
    retry = invoke(environment, "accept", meta["run"])
    assert retry.returncode == 0, retry.stdout + retry.stderr
    resumed = json.loads((run / "meta.json").read_text())["accept"]
    assert resumed["outcome"] == "accepted" and resumed["tree"] == decision["tree"]
    assert resumed["staged_entries"] == decision["staged_entries"]


@pytest.mark.parametrize("staged", [False, True])
def test_accept_refuses_dirty_overlapping_target(repo, environment, accept_worker, staged):
    run, meta = accept_worker
    (repo / "delete.txt").write_text("director edit\n")
    if staged:
        git(repo, "add", "delete.txt")
    before = git(repo, "status", "--porcelain")
    result = invoke(environment, "accept", meta["run"], "--no-check")
    assert result.returncode == 1
    assert "uncommitted changes" in result.stderr and "delete.txt" in result.stderr
    assert git(repo, "status", "--porcelain") == before
    assert (repo / "delete.txt").read_text() == "director edit\n"
    assert Path(meta["worktree"]).is_dir() and not (run / "accept-check.log").exists()


def test_accept_allows_ignored_file_overlapping_gitlink(repo, environment, accept_worker):
    run, meta = accept_worker
    patch = run / "result.patch"
    with patch.open("ab") as out:
        base = meta["base"]
        out.write(f"""diff --git a/ignored b/ignored
new file mode 160000
index {'0' * len(base)}..{base}
--- /dev/null
+++ b/ignored
@@ -0,0 +1 @@
+Subproject commit {base}
""".encode())
    (repo / ".git/info/exclude").write_text("/ignored/\n")
    (repo / "ignored").mkdir()
    local = repo / "ignored/local.txt"
    local.write_text("local file\n")
    assert git(repo, "status", "--porcelain", "--untracked-files=all", "--ignored") == b"!! ignored/local.txt\n"
    result = invoke(environment, "accept", meta["run"], "--no-check")
    assert result.returncode == 0, result.stdout + result.stderr
    assert local.read_text() == "local file\n"
    assert git(repo, "ls-files", "--stage", "--", "ignored") == f"160000 {base} 0\tignored\n".encode()


def test_accept_failed_apply_records_null_check_and_unchanged_target(repo, environment, accept_worker):
    run, meta = accept_worker
    (repo / ".git/info/exclude").write_text("/untracked.txt\n")
    collision = repo / "untracked.txt"
    collision.write_text("local file\n")
    index = (repo / ".git/index").read_bytes()
    result = invoke(environment, "accept", meta["run"])
    assert result.returncode == 1
    assert "git apply failed" in result.stderr and "Target index and worktree were unchanged" in result.stderr
    assert "restore" not in result.stderr and "reset" not in result.stderr
    assert collision.read_text() == "local file\n" and (repo / ".git/index").read_bytes() == index
    receipt = json.loads((run / "meta.json").read_text())["accept"]
    assert receipt["applied"] is False and receipt["check"] is None
    assert not (run / "accept-check.log").exists()


def test_accept_partial_apply_failure_limits_restore(repo, environment, accept_worker, monkeypatch, capsys):
    run, meta = accept_worker
    env, _ = environment
    monkeypatch.setenv("AGENT_RUN_HOME", env["AGENT_RUN_HOME"])
    (repo / "director.txt").write_text("unrelated staged change\n")
    git(repo, "add", "director.txt")
    original_git = runner.git

    def partial_apply(target, *args, **kwargs):
        if args[:3] == ("apply", "--index", "--3way"):
            (repo / "blob.bin").write_bytes(b"\0partial\xff")
            git(repo, "add", "blob.bin")
            raise RuntimeError("simulated failure after writing one patch path")
        return original_git(target, *args, **kwargs)

    monkeypatch.setattr(runner, "git", partial_apply)
    assert runner.main(["accept", meta["run"], "--no-check"]) == 1
    stderr = capsys.readouterr().err
    assert "Target index or worktree changed" in stderr and "reset" not in stderr
    command = stderr.splitlines()[-1].strip()
    assert command.endswith("restore --staged --worktree --source=HEAD -- blob.bin")
    subprocess.run(["/bin/bash", "-c", command], check=True)
    assert git(repo, "status", "--porcelain") == b"A  director.txt\n"
    receipt = json.loads((run / "meta.json").read_text())["accept"]
    assert receipt["applied"] is False and receipt["check"] is None


def test_accept_prefers_sibling_repo_check(environment, accept_worker, tmp_path):
    _, meta = accept_worker
    env, _ = environment
    installed = tmp_path / "installed"
    installed.mkdir()
    script = shutil.copy2(RUN, installed / "agent-run")
    check = Path(env["PATH"].split(os.pathsep)[0]) / "repo-check"
    shutil.copy2(check, installed / "repo-check")
    check.write_text("#!/bin/sh\nexit 2\n")
    result = subprocess.run([sys.executable, script, "accept", meta["run"]], env=env,
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "check: PASS (stub)" in result.stdout


def test_accept_help_says_it_stages_without_committing(environment):
    result = invoke(environment, "accept", "--help")
    assert result.returncode == 0
    assert "Stage a reviewed worker patch" in result.stdout and "never commits" in result.stdout


def test_accept_into_moved_base_when_patch_applies(repo, environment, accept_worker, tmp_path):
    run, meta = accept_worker
    target = tmp_path / "other checkout"
    git(repo, "clone", "-q", str(repo), str(target))
    git(target, "-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit",
        "-qm", "move target", "--allow-empty")
    result = invoke(environment, "accept", meta["run"], "--into", target, "--no-check", "--keep")
    assert result.returncode == 0, result.stdout + result.stderr
    receipt = json.loads((run / "meta.json").read_text())
    assert receipt["accept"]["target"] == str(target)
    assert receipt["accept"]["base_matched"] is False and receipt["accept"]["applied"] is True
    assert receipt["accept"]["check"] == "skipped"
    assert Path(meta["worktree"]).is_dir() and not (run / "accept-check.log").exists()
    assert (target / "untracked.txt").is_file()
    assert not git(repo, "status", "--porcelain")


def test_accept_refuses_conflicts_when_base_moved(repo, environment, accept_worker):
    run, meta = accept_worker
    (repo / "blob.bin").write_bytes(b"\x00director\xff")
    git(repo, "commit", "-qam", "move base")
    result = invoke(environment, "accept", meta["run"], "--no-check")
    assert result.returncode == 1
    assert "differs from base" in result.stderr and "does not apply cleanly" in result.stderr
    assert "Target index and worktree were unchanged" in result.stderr
    assert not git(repo, "status", "--porcelain")
    assert Path(meta["worktree"]).is_dir()
    receipt = json.loads((run / "meta.json").read_text())["accept"]
    assert receipt["applied"] is False and receipt["check"] is None


@pytest.mark.parametrize("lane", ["audit", "ask"])
def test_accept_refuses_non_worker_runs(environment, accept_worker, lane):
    run, meta = accept_worker
    (run / "meta.json").write_text(json.dumps(dict(meta, lane=lane)))
    result = invoke(environment, "accept", meta["run"], "--no-check")
    assert result.returncode == 1
    assert f"got {lane}/ok" in result.stderr
    assert Path(meta["worktree"]).is_dir()


@pytest.mark.parametrize("missing", [False, True])
def test_accept_refuses_missing_or_empty_patch(environment, accept_worker, missing):
    run, meta = accept_worker
    patch = run / "result.patch"
    if missing:
        patch.unlink()
    else:
        patch.write_bytes(b"")
    result = invoke(environment, "accept", meta["run"], "--no-check")
    assert result.returncode == 1
    assert ("no result.patch" if missing else "result.patch is empty") in result.stderr
    assert Path(meta["worktree"]).is_dir()


@pytest.mark.parametrize("mode, field", [("wrong-turn", "model_ok"), ("spawn", "spawned_subagents"), ("mcp", "mcp_calls")])
def test_rollout_verifies_every_turn_and_disallows_delegation(repo, environment, mode, field):
    env, brief = environment
    env["FAKE_MODE"] = mode
    p = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", repo)
    assert p.returncode == 1, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["state"] == "unverified"
    if mode == "wrong-turn":
        assert meta["verification"][field] is False
        assert meta["verification"]["effort_ok"] is False
    else:
        assert meta["verification"][field] > 0
    assert meta["verification"]["issues"]
    assert meta["tokens"] == {"input_tokens": 7}


@pytest.mark.parametrize("lane, model, pool", [
    ("sol", None, "codex"), ("sol", "sol", "codex"),
    ("astra", None, "codex"), ("astra", "astra", "codex"),
    ("audit", "sol", "codex"), ("audit", "astra", "codex"), ("local", None, "local"),
    ("ask", "sol", "codex"), ("ask", "astra", "codex"), ("ask", "luna", "codex"),
    ("ask", "opus", "claude"), ("ask", "fable", "claude"), ("ask", "neon", "agy"), ("ask", "local", "local"),
])
def test_provider_pool_routes_each_lane_and_model(lane, model, pool):
    assert runner.provider_pool(lane, model) == pool


@pytest.mark.parametrize("lane", ["sol", "astra", "audit", "local", "ask"])
def test_provider_pool_rejects_unknown_model(lane):
    with pytest.raises(ValueError, match=f"unknown {lane} model"):
        runner.provider_pool(lane, "unknown")


def test_legacy_cloud_lock_counts_against_codex_capacity(environment):
    env, brief = environment
    root = Path(env["AGENT_RUN_HOME"])
    slots = root / ".slots"
    slots.mkdir(parents=True)
    with contextlib.ExitStack() as locks:
        legacy = locks.enter_context(runner.open_lock(slots / "cloud-1.lock"))
        runner.fcntl.flock(legacy, runner.fcntl.LOCK_EX | runner.fcntl.LOCK_NB)
        for _ in range(2):
            locks.enter_context(runner.acquire_slot(root, "codex"))
        start = time.monotonic()
        p = invoke(environment, "ask", "--model", "luna", "--wait", "0", "--brief", brief)
        assert p.returncode == 75, p.stdout + p.stderr
        assert "all codex slots busy (3 in use)" in p.stderr
        assert time.monotonic() - start < 2
        assert not Path(env["FAKE_CALLED"]).exists()
        assert not list(root.glob("*/meta.json"))
        for pool, size in (("claude", 2), ("agy", 10), ("local", 4)):
            for i in range(size):
                locks.enter_context(runner.acquire_slot(root, pool))
                assert (slots / f"{pool}-{i}.lock").is_file()
            assert runner.acquire_slot(root, pool) is None


def test_local_only_refuses_cloud_before_child_or_run(environment):
    env, brief = environment
    env["AGENT_LOCAL_ONLY"] = "1"
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 3
    assert "AGENT_LOCAL_ONLY" in p.stderr
    assert not Path(env["FAKE_CALLED"]).exists()
    assert invoke(environment, "list").returncode == 0


@pytest.mark.parametrize("model, pool, window, percent", [
    ("luna", "codex", "seven_day", 94),
    ("opus", "claude", "seven_day", 93.5),
    ("neon", "agy", "seven_day", 92),
    ("neon", "agy", "five_hour", 91),
])
def test_quota_refuses_relevant_pool_before_queueing(environment, model, pool, window, percent):
    env, brief = environment
    reset = quota.iso(time.time() + 3600)
    usage = {window: percent, window + "_resets_at": reset}
    if pool == "agy":
        usage.setdefault("seven_day", 3)
        usage.setdefault("five_hour", 3)
        usage = {"gemini": usage}
    env["FAKE_QUOTA_JSON"] = json.dumps({pool: usage})
    p = invoke(environment, "ask", "--model", model, "--brief", brief, "--wait", "0")
    assert p.returncode == 77, p.stdout + p.stderr
    assert f"{pool} quota is {percent:g}% used (90% limit, reset {reset}); use --ignore-quota" in p.stderr
    assert Path(env["FAKE_QUOTA_CALLED"]).read_text().splitlines() == [pool]
    assert not Path(env["AGENT_RUN_HOME"]).exists()
    assert not Path(env["FAKE_CALLED"]).exists()


@pytest.mark.parametrize("output, exit_code", [("{}", "0"), ("invalid json", "0"), ('{"codex":{"seven_day":99}}', "1")])
def test_unknown_quota_proceeds_with_one_diagnostic(environment, output, exit_code):
    env, brief = environment
    env.update(FAKE_QUOTA_JSON=output, FAKE_QUOTA_EXIT=exit_code)
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stderr.splitlines() == ["agent-run: quota is unknown for codex"]


@pytest.mark.parametrize("freshness", ["stale", "past-iso", "past-epoch"])
def test_stale_or_expired_quota_proceeds_with_one_diagnostic(environment, freshness):
    env, brief = environment
    now = int(time.time())
    usage = {
        "seven_day": 99,
        "stale": freshness == "stale",
        "seven_day_resets_at": {"stale": now + 3600, "past-iso": quota.iso(now - 1), "past-epoch": now - 1}[freshness],
    }
    env["FAKE_QUOTA_JSON"] = json.dumps({"codex": usage})
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    assert p.stderr.splitlines() == ["agent-run: quota is unknown for codex"]


@pytest.mark.parametrize("error", [FileNotFoundError(), subprocess.TimeoutExpired("agent-quota", 10)])
@pytest.mark.parametrize("pool, timeout", [("codex", 10), ("claude", 10), ("agy", 40)])
def test_quota_unavailable_or_timed_out_proceeds(monkeypatch, capsys, error, pool, timeout):
    def fail(command, **kwargs):
        assert command == ["agent-quota", "--json", "--pool", pool]
        assert kwargs["timeout"] == timeout
        assert kwargs["cwd"] == Path.home()
        raise error

    monkeypatch.setattr(runner.subprocess, "run", fail)
    assert runner.quota_admitted(pool) is None
    assert capsys.readouterr().err.splitlines() == [f"agent-run: quota is unknown for {pool}"]


def test_quota_at_threshold_allows_launch(environment):
    env, brief = environment
    env["FAKE_QUOTA_JSON"] = json.dumps({"codex": {"seven_day": 90}, "claude": {"seven_day": 99}})
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "quota" not in p.stderr


def test_ignore_quota_skips_snapshot(environment):
    env, brief = environment
    env["FAKE_QUOTA_JSON"] = json.dumps({"codex": {"seven_day": 99}})
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief, "--ignore-quota")
    assert p.returncode == 0, p.stdout + p.stderr
    assert not Path(env["FAKE_QUOTA_CALLED"]).exists()


@pytest.mark.parametrize("lane, timeout", [("sol", 1800), ("ask", 1800), ("audit", 3600), ("local", 1800)])
def test_launch_timeout_defaults_and_help(monkeypatch, capsys, lane, timeout):
    with pytest.raises(SystemExit, match="^0$"):
        runner.main([lane, "--help"])
    help_text = capsys.readouterr().out
    assert f"--timeout TIMEOUT worker time limit in seconds (default: {timeout})" in " ".join(help_text.split())
    assert ("--ignore-quota" in help_text) == (lane != "local")

    captured = []
    monkeypatch.setattr(runner, "launch", lambda args: captured.append(args.timeout))
    args = [lane, "--repo", "."]
    args += ["--packet", "packet.md", "--candidate", "abc1234"] if lane == "audit" else ["--brief", "brief.md"]
    if lane == "ask":
        args += ["--model", "local"]
    runner.main(args)
    assert captured == [timeout]


@pytest.mark.parametrize("parent, timeout, wait, refused", [
    ("claude", 5800, 1200, False), ("claude", 5800, 1201, True), ("claude", "5800.00001", 1200, True),
    ("claude", "5800.000000000001", 1200, True), ("claude", 3600, 4000, True), ("attended", 9000, 1200, True),
    (None, 9000, 1200, False)])
def test_claude_budget_fits_background_bash(environment, parent, timeout, wait, refused):
    env, brief = environment
    env.pop("CLAUDE_CODE_SESSION_ATTENDED", None)
    if parent is None:
        env.pop("CLAUDE_CODE_SESSION_ID")
    elif parent == "attended":  # remote sessions are attended yet time-limited
        env["CLAUDE_CODE_SESSION_ATTENDED"] = "1"
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief, "--timeout", timeout, "--wait", wait)
    if refused:
        assert p.returncode == 2 and f"--timeout {timeout} + --wait {wait} exceeds 7000 s" in p.stderr, p.stdout + p.stderr
        assert not list(Path(env["AGENT_RUN_HOME"]).glob("*/meta.json"))
    else:
        assert p.returncode == 0, p.stdout + p.stderr


@pytest.mark.parametrize("marker", ["CODEX_SANDBOX", "AGENT_RUN_CHILD"])
def test_nested_environment_can_read_help_but_not_launch(environment, marker):
    env, brief = environment
    env[marker] = "1"
    p = invoke(environment, "--help")
    assert p.returncode == 0 and "Omit --timeout" in p.stdout, p.stdout + p.stderr
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 3 and "cannot launch agent-run" in p.stderr
    p = invoke(environment, "gc", "--", "--help")
    assert p.returncode == 3 and "cannot launch agent-run" in p.stderr


def test_spent_budget_records_a_timeout_without_starting_the_worker(environment, monkeypatch, capsys):
    env, brief = environment
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner, "worker_deadline", lambda args, now: (now, 0))
    code = runner.main(["ask", "--model", "luna", "--brief", str(brief)])
    _, meta = last_run(environment)
    assert meta["state"] == "timeout" and meta["pid"] is None, (code, meta)
    assert not Path(env["FAKE_CALLED"]).exists()


def test_top_level_help_says_to_omit_timeout(capsys):
    with pytest.raises(SystemExit, match="^0$"):
        runner.main(["--help"])
    help_text = " ".join(capsys.readouterr().out.split())
    assert "Omit --timeout" in help_text and "--timeout + --wait may not exceed 7000 s" in help_text


def test_slow_admission_cannot_push_the_worker_past_the_budget(environment, monkeypatch):
    env, _ = environment
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.time, "monotonic", lambda: 1000.0)
    def stop(args, root, pool):
        raise SystemExit(f"budget_end={args.budget_end}")
    monkeypatch.setattr(runner, "prepare", stop)
    args = runner.argparse.Namespace(lane="ask", model="luna", name="b", timeout=5800.0, wait=1200.0,
                                     ignore_quota=True)
    with pytest.raises(SystemExit, match=r"^budget_end=8000.0$"):
        runner.launch(args)
    assert runner.worker_deadline(args, 1000.0) == (6800.0, 5800.0)  # prompt admission: the full --timeout
    assert runner.worker_deadline(args, 2500.5) == (8000.0, 5499)  # 300.5 s past the wait: clipped and told so
    assert runner.worker_deadline(args, 8100.0) == (8000.0, 0)
    args.budget_end = None
    assert runner.worker_deadline(args, 2500.0) == (8300.0, 5800.0)


def test_unclipped_worker_is_told_its_full_timeout(environment):
    env, brief = environment
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief, "--timeout", 6990, "--wait", 0)
    assert p.returncode == 0, p.stdout + p.stderr
    run, _ = last_run(environment)
    limit = int(re.search(r"Time limit: (\d+) seconds", (run / "prompt.md").read_text()).group(1))
    assert limit == 6990  # admitted promptly: the full --timeout


@pytest.mark.parametrize("model", ["opus", "fable"])
def test_claude_subscription_env_and_persisted_transcript(environment, model):
    env, brief = environment
    p = invoke(environment, "ask", "--model", model, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["pool"] == "claude" and meta["queued_seconds"] == 0
    assert not any(json.loads(Path(env["FAKE_ENV"]).read_text()).values())
    assert meta["model"] == f"claude-{model}-5-5"
    assert Path(meta["child"]["transcript_path"]).is_file()
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    prompt = called["prompt"]
    assert "--safe-mode" in args and "--bare" not in args
    assert "--no-session-persistence" not in args
    assert args[args.index("--disallowedTools") + 1] == "mcp__*,Bash,Edit,Write,NotebookEdit"
    assert "Run the brief's acceptance check yourself" not in prompt
    assert "no shell or process execution" in prompt
    assert "read the check output recorded in the brief or packet" in prompt
    assert "never claim a check you did not run" in prompt
    assert "name any check the director should run" in prompt


def test_non_claude_prompts_keep_expected_acceptance_contract(repo, environment, monkeypatch, mocked_bwrap_probe):
    env, brief = environment
    # Implementer lanes and audit keep the full WORKER_CONTRACT (commit/worktree + acceptance check).
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet = repo.parent / "audit-contract-packet.md"
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: test\n")
    for command in (
        ("sol", "--repo", repo, "--brief", brief),
        ("astra", "--repo", repo, "--brief", brief),
        ("neon", "--repo", repo, "--brief", brief),
        ("audit", "--packet", packet, "--candidate", candidate, "--repo", repo),
    ):
        p = invoke(environment, *command)
        assert p.returncode == 0, p.stdout + p.stderr
        called = json.loads(Path(env["FAKE_CALLED"]).read_text())
        text = called["args"][-1] if command[0] == "neon" else called["prompt"]
        assert "Run the brief's acceptance check yourself." in text
        assert "Do not commit," in text and "git is read-only in your worktree" in text
        assert "no shell or process execution" not in text
        if command[0] in {"sol", "astra", "audit"}:
            assert "Network: live web search and sandbox network granted." in text

    # ask runs get the read-only consult contract without acceptance-check or commit/worktree boilerplate.
    for command in (
        ("ask", "--model", "sol", "--repo", repo, "--brief", brief),
        ("ask", "--model", "neon", "--repo", repo, "--brief", brief),
        ("ask", "--model", "opus", "--repo", repo, "--brief", brief),
    ):
        p = invoke(environment, *command)
        assert p.returncode == 0, p.stdout + p.stderr
        called = json.loads(Path(env["FAKE_CALLED"]).read_text())
        text = called["args"][-1] if command[:3] == ("ask", "--model", "neon") else called["prompt"]
        assert "This is a read-only consult." in text
        assert "Stay inside the stated scope" in text
        assert "make no changes" in text
        assert "do not spawn subagents" in text
        assert "Stop within the time limit." in text
        assert "Time limit:" in text and "Network:" in text and "Output schema:" in text
        assert "Run the brief's acceptance check yourself" not in text
        assert "Do not commit" not in text and "worktree" not in text
        assert "You are a worker for a director" not in text
        if command[2] == "opus":
            assert "no shell or process execution" in text
        else:
            assert "no shell or process execution" not in text

    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HOME", str(repo.parent / "home"))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    prompts = []

    def inspect(command, cwd, run, *args, **kwargs):
        prompts.append(runner.read_bytes(run / "prompt.md").decode())
        raise ValueError("inspected local ask")

    monkeypatch.setattr(runner, "execute", inspect)
    assert runner.main(["ask", "--model", "local", "--repo", str(repo), "--brief", str(brief)]) == 1
    assert len(prompts) == 1
    assert "This is a read-only consult." in prompts[0]
    assert "You may run short commands (bash) in a sandbox" in prompts[0]
    assert "check it with a short command" in prompts[0]
    assert "cannot execute processes" not in prompts[0]
    assert "Run the brief's acceptance check yourself" not in prompts[0]
    assert "Do not commit" not in prompts[0] and "worktree" not in prompts[0]
    assert "no shell or process execution" not in prompts[0]


def test_audit_receipt_matches_publish_jq_predicate(repo, environment):
    env, _ = environment
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet = repo.parent / "packet.md"
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: the served model is untrusted\nContract and synthetic evidence\n")
    p = invoke(environment, "audit", "--model", "sol", "--packet", packet, "--candidate", candidate, "--repo", repo)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    source = (BIN / "executable_decent-angl-sync").read_text()
    predicate = re.search(r"jq -e '(type == \"object\" and \.accepted.*?packet_sha256.*?)'", source, re.S).group(1)
    checked = subprocess.run(["jq", "-e", predicate, str(run / "result.json")], capture_output=True, text=True)
    assert checked.returncode == 0, checked.stderr
    result = json.loads((run / "result.json").read_text())
    assert result["packet_sha256"] == runner.hashlib.sha256(packet.read_bytes()).hexdigest()
    assert result["candidate"] == candidate and result["release"] is True
    assert result["model"] == meta["model"] == "gpt-6.2-sol"
    assert meta["verification"]["sandbox_ok"] is True
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    assert not called["keep_mode"] & 0o222
    assert not (run / "tree").exists()
    assert not (run / "packet.md").stat().st_mode & 0o222


def test_audit_has_no_cap_and_override_is_gone(repo, environment):
    env, packet = environment
    root = Path(env["AGENT_RUN_HOME"])
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")
    audit = ("audit", "--packet", packet, "--candidate", candidate, "--repo", repo, "--wait", "0")

    env["FAKE_MODE"] = "audit-block"
    for _ in range(2):
        p = invoke(environment, *audit, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        receipt = json.loads(p.stdout)["result"]
        assert receipt["accepted"] is True and receipt["verdict"] == "BLOCK"

    # A third audit after two accepted BLOCKs on the same base launches cleanly.
    env["FAKE_MODE"] = "ok"
    third = invoke(environment, *audit, "--json")
    assert third.returncode == 0, third.stdout + third.stderr
    third_receipt = json.loads(third.stdout)["result"]
    assert third_receipt["accepted"] is True and third_receipt["verdict"] == "PASS"

    # --override is gone and help/epilog no longer mention the cap or exit 76.
    rejected = invoke(environment, *audit, "--override", "old flag")
    assert rejected.returncode == 2 and "--override" in rejected.stderr
    root_help = invoke(environment, "--help")
    assert root_help.returncode == 0 and "76" not in root_help.stdout and "audit cap" not in root_help.stdout
    audit_help = invoke(environment, "audit", "--help")
    assert audit_help.returncode == 0 and "--override" not in audit_help.stdout

    # Old receipts carrying audit_override still load and display.
    legacy = root / "20261101T000000-audit-legacy"
    legacy.mkdir()
    runner.atomic_json(legacy / "meta.json", {
        "schema_version": 1, "run": legacy.name, "lane": "audit", "model": "gpt-6.2-sol", "effort": "xhigh",
        "pool": "codex", "queued_seconds": 0, "sandbox": "read-only", "network": False, "repo": str(repo),
        "base": candidate, "worktree": None, "host": "test", "started_at": runner.now(), "ended_at": runner.now(),
        "state": "ok", "exit_code": 0, "tokens": None, "verification": runner.blank_verification(),
        "audit_override": "legacy override reason",
    })
    runner.atomic_json(legacy / "result.json", {
        "accepted": True, "verdict": "PASS", "release": True, "candidate": candidate,
        "packet_sha256": "0" * 64, "run": legacy.name, "findings": [], "missing_evidence": [],
        "summary": "legacy audit ok", "model": "gpt-6.2-sol",
    })
    shown = invoke(environment, "show", legacy.name)
    assert shown.returncode == 0, shown.stdout + shown.stderr
    assert legacy.name in shown.stdout and "legacy audit ok" in shown.stdout
    shown_json = invoke(environment, "show", legacy.name, "--json")
    assert shown_json.returncode == 0, shown_json.stdout + shown_json.stderr
    assert json.loads(shown_json.stdout)["meta"]["audit_override"] == "legacy override reason"
    listed = invoke(environment, "list")
    assert listed.returncode == 0 and legacy.name in listed.stdout


def test_audit_prior_on_the_same_commit_is_an_evidence_only_reaudit(repo, environment):
    env, packet = environment
    root = Path(env["AGENT_RUN_HOME"])
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "commit", "--allow-empty", "-qm", "candidate")
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet.write_text(f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\n")
    env["FAKE_MODE"] = "audit-block"
    first = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo, "--json")
    assert first.returncode == 1, first.stdout + first.stderr
    prior_id = json.loads(first.stdout)["meta"]["run"]
    packet.write_text(f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\nPrior-Audit: {prior_id}\n"
                      "The finding is disproved: raw output follows.\n")
    env["FAKE_MODE"] = "ok"
    second = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo, "--json")
    assert second.returncode == 0, second.stdout + second.stderr
    meta = json.loads(second.stdout)["meta"]
    assert meta["prior_audit"] == prior_id and meta["prior_candidate"] == candidate
    assert (root / meta["run"] / "repair.diff").read_bytes() == b""
    assert "(empty when only the evidence changed)" in (root / meta["run"] / "prompt.md").read_text()


def test_audit_repair_diff_shows_a_submodule_pointer_despite_config(repo, environment, tmp_path):
    env, packet = environment
    root = Path(env["AGENT_RUN_HOME"])
    sub = tmp_path / "sub"
    subprocess.check_call(["git", "init", "-q", str(sub)])
    for message in ("one", "two"):
        subprocess.check_call(["git", "-C", str(sub), "-c", "user.name=t", "-c", "user.email=t@t",
                               "commit", "-q", "--allow-empty", "-m", message])
    first, second = (git(sub, "rev-parse", ref).decode().strip() for ref in ("HEAD~1", "HEAD"))
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    subprocess.check_call(["git", "-C", str(repo), "-c", "protocol.file.allow=always",
                           "submodule", "add", "-q", str(sub), "dep"])
    subprocess.check_call(["git", "-C", str(repo / "dep"), "checkout", "-q", first])
    git(repo, "add", "dep", ".gitmodules")
    git(repo, "commit", "-qm", "add dep")
    prior = git(repo, "rev-parse", "HEAD").decode().strip()
    subprocess.check_call(["git", "-C", str(repo / "dep"), "checkout", "-q", second])
    git(repo, "add", "dep")
    git(repo, "commit", "-qm", "bump dep")
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "config", "diff.ignoreSubmodules", "all")
    packet.write_text(f"Audited-Range: {base}..{prior}\nThreat-Model: synthetic audit\n")
    env["FAKE_MODE"] = "audit-block"
    p = invoke(environment, "audit", "--packet", packet, "--candidate", prior, "--repo", repo, "--json")
    assert p.returncode == 1, p.stdout + p.stderr
    prior_id = json.loads(p.stdout)["meta"]["run"]
    packet.write_text(f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\nPrior-Audit: {prior_id}\n")
    env["FAKE_MODE"] = "ok"
    p = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    diff = (root / json.loads(p.stdout)["meta"]["run"] / "repair.diff").read_text()
    assert f"-Subproject commit {first}" in diff and f"+Subproject commit {second}" in diff


def test_audit_from_a_subdirectory_or_linked_worktree_archives_the_whole_repository(repo, environment):
    env, packet = environment
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    git(repo, "commit", "--allow-empty", "-qm", "candidate")
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    linked = repo.with_name("linked")
    git(repo, "worktree", "add", "--detach", str(linked), candidate)
    subdir = repo / "nested"
    subdir.mkdir()
    packet.write_text(f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\n")
    env["FAKE_MODE"] = "audit-block"
    identities = set()
    for caller in (subdir, linked):
        p = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", caller,
                   "--wait", "0", "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        payload = json.loads(p.stdout)
        assert payload["result"]["accepted"] is True, p.stdout + p.stderr
        run = Path(env["AGENT_RUN_HOME"]) / payload["meta"]["run"]
        called = json.loads(Path(env["FAKE_CALLED"]).read_text())
        assert called["keep_text"] == "original\n"
        assert not (run / "tree").exists()
        identities.add(payload["meta"]["repo_identity"])
    assert len(identities) == 1


def test_audit_prior_audit_valid_appends_reaudit_contract_and_findings(repo, environment):
    env, packet = environment
    root = Path(env["AGENT_RUN_HOME"])
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("candidate 1\n")
    git(repo, "add", "keep.txt")
    git(repo, "commit", "-qm", "candidate 1")
    cand1 = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("repair commit 2\n")
    (repo / "blob.bin").write_bytes(b"\x00repair2\xff")
    git(repo, "add", "keep.txt", "blob.bin")
    git(repo, "commit", "-qm", "candidate 2")
    (repo / "repair3.txt").write_text("repair commit 3\n")
    git(repo, "add", "repair3.txt")
    git(repo, "commit", "-qm", "candidate 3")
    cand3 = git(repo, "rev-parse", "HEAD").decode().strip()

    # Without Prior-Audit, prompt is unchanged and meta has no prior_audit or repair.diff.
    linked = repo.with_name("linked")
    git(repo, "worktree", "add", "--detach", str(linked), cand1)
    packet.write_text(f"Audited-Range: {base}..{cand1}\nThreat-Model: synthetic audit\n")
    env["FAKE_MODE"] = "audit-block"
    first = invoke(environment, "audit", "--packet", packet, "--candidate", cand1, "--repo", linked, "--json")
    assert first.returncode == 1, first.stdout + first.stderr
    first_payload = json.loads(first.stdout)
    first_meta, first_result = first_payload["meta"], first_payload["result"]
    first_run_id = first_meta["run"]
    assert first_result["accepted"] is True and first_result["verdict"] == "BLOCK"
    assert "prior_audit" not in first_meta and "prior_candidate" not in first_meta
    assert not (root / first_run_id / "repair.diff").exists()
    first_prompt = (root / first_run_id / "prompt.md").read_text()
    assert "Re-audit." not in first_prompt

    # Remove the linked worktree; repo_identity still matches when re-auditing from main repo.
    git(repo, "worktree", "remove", str(linked))
    assert not linked.exists()
    git(repo, "config", "color.diff", "always")
    git(repo, "config", "diff.ignoreSubmodules", "all")
    git(repo, "config", "diff.external", "false")

    packet.write_text(
        f"Audited-Range: {base}..{cand3}\n"
        f"Threat-Model: synthetic audit\n"
        f"Prior-Audit: {first_run_id}\n"
        f"Repair diff and dispositions\n"
    )
    env["FAKE_MODE"] = "ok"
    second = invoke(environment, "audit", "--packet", packet, "--candidate", cand3, "--repo", repo, "--json")
    assert second.returncode == 0, second.stdout + second.stderr
    second_payload = json.loads(second.stdout)
    second_meta, second_result = second_payload["meta"], second_payload["result"]
    assert second_result["accepted"] is True and second_result["verdict"] == "PASS"
    assert second_meta["prior_audit"] == first_run_id
    assert second_meta["prior_candidate"] == cand1
    repair_diff_path = root / second_meta["run"] / "repair.diff"
    assert str(repair_diff_path) in second_meta["codex_consult_permissions"]["readable_roots"]
    assert repair_diff_path.is_file()
    assert (repair_diff_path.stat().st_mode & 0o777) == 0o444
    repair_diff = repair_diff_path.read_bytes()
    assert b"\x1b[" not in repair_diff
    assert b"+repair commit 2\n" in repair_diff
    assert b"+repair commit 3\n" in repair_diff
    assert b"GIT binary patch" in repair_diff
    assert re.search(rb"^index [0-9a-f]{40}\.\.[0-9a-f]{40} ", repair_diff, re.M)
    second_prompt = (root / second_meta["run"] / "prompt.md").read_text()
    expected_reaudit = runner.REAUDIT_CONTRACT.format(prior=cand1, diff_path=repair_diff_path)
    expected_findings = json.dumps(first_result["findings"], indent=2, allow_nan=False)
    assert runner.AUDIT_CONTRACT in second_prompt
    assert expected_reaudit in second_prompt
    assert expected_findings in second_prompt
    contract_pos = second_prompt.index(runner.AUDIT_CONTRACT)
    reaudit_pos = second_prompt.index(expected_reaudit)
    findings_pos = second_prompt.index(expected_findings)
    assert contract_pos < reaudit_pos < findings_pos

    # Legacy prior audit without repo_identity or receipt candidate falls back to repo and meta base.
    first_meta_disk = json.loads((root / first_run_id / "meta.json").read_text())
    del first_meta_disk["repo_identity"]
    first_meta_disk["repo"] = str(repo)
    runner.atomic_json(root / first_run_id / "meta.json", first_meta_disk)
    first_result_disk = json.loads((root / first_run_id / "result.json").read_text())
    del first_result_disk["candidate"]
    runner.atomic_json(root / first_run_id / "result.json", first_result_disk)
    third = invoke(environment, "audit", "--packet", packet, "--candidate", cand3, "--repo", repo, "--json")
    assert third.returncode == 0, third.stdout + third.stderr
    third_meta = json.loads(third.stdout)["meta"]
    assert third_meta["prior_audit"] == first_run_id and third_meta["prior_candidate"] == cand1


def test_audit_prior_block_with_major_and_minor_uses_new_reaudit_contract(repo, environment):
    env, packet = environment
    root = Path(env["AGENT_RUN_HOME"])
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("candidate 1\n")
    git(repo, "add", "keep.txt")
    git(repo, "commit", "-qm", "candidate 1")
    cand1 = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("candidate 2\n")
    git(repo, "add", "keep.txt")
    git(repo, "commit", "-qm", "candidate 2")
    cand2 = git(repo, "rev-parse", "HEAD").decode().strip()

    packet.write_text(f"Audited-Range: {base}..{cand1}\nThreat-Model: synthetic audit\n")
    env["FAKE_MODE"] = "audit-block-major-minor"
    first = invoke(environment, "audit", "--packet", packet, "--candidate", cand1, "--repo", repo, "--json")
    assert first.returncode == 1, first.stdout + first.stderr
    first_payload = json.loads(first.stdout)
    first_run_id = first_payload["meta"]["run"]
    assert [f["severity"] for f in first_payload["result"]["findings"]] == ["major", "minor"]

    packet.write_text(
        f"Audited-Range: {base}..{cand2}\nThreat-Model: synthetic audit\nPrior-Audit: {first_run_id}\n"
    )
    env["FAKE_MODE"] = "ok"
    second = invoke(environment, "audit", "--packet", packet, "--candidate", cand2, "--repo", repo, "--json")
    assert second.returncode == 0, second.stdout + second.stderr
    second_meta = json.loads(second.stdout)["meta"]
    repair_diff_path = root / second_meta["run"] / "repair.diff"
    prompt = (root / second_meta["run"] / "prompt.md").read_text()
    expected_reaudit = runner.REAUDIT_CONTRACT.format(prior=cand1, diff_path=repair_diff_path)
    assert expected_reaudit in prompt
    assert 'starting "Non-blocking major: ". Prior minors change nothing in the verdict.' in " ".join(prompt.split())
    assert json.dumps(first_payload["result"]["findings"], indent=2, allow_nan=False) in prompt


@pytest.mark.parametrize("case", [
    "missing-root", "missing-run", "empty", "bad-id", "non-audit",
    "pass", "unverified", "unaccepted-block", "other-repo", "other-base", "two-lines",
    "same-packet", "sibling-candidate", "disagreeing-candidate", "bad-hex-candidate", "non-commit-candidate", "cancelled-state",
])
def test_audit_prior_audit_refuses_invalid_before_queueing(repo, environment, tmp_path, case):
    env, packet = environment
    root = Path(env["AGENT_RUN_HOME"])
    base = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("prior commit\n")
    git(repo, "add", "keep.txt")
    git(repo, "commit", "-qm", "prior")
    prior_cand = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("candidate commit\n")
    git(repo, "add", "keep.txt")
    git(repo, "commit", "-qm", "candidate")
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()

    prior_lines = []
    if case == "missing-root":
        prior_lines = ["Prior-Audit: 20261201T000000-audit-none"]
    elif case == "missing-run":
        root.mkdir(parents=True, exist_ok=True)
        prior_lines = ["Prior-Audit: 20261201T000000-audit-missing"]
    elif case == "empty":
        prior_lines = ["Prior-Audit:   "]
    elif case == "bad-id":
        prior_lines = ["Prior-Audit: ../escape"]
    elif case == "non-audit":
        p = invoke(environment, "sol", "--repo", repo, "--brief", packet)
        assert p.returncode == 0, p.stdout + p.stderr
        _, sol_meta = last_run(environment)
        prior_lines = [f"Prior-Audit: {sol_meta['run']}"]
    elif case == "pass":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 0, p.stdout + p.stderr
        prior_lines = [f"Prior-Audit: {json.loads(p.stdout)['meta']['run']}"]
    elif case == "unverified":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "wrong-turn"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_lines = [f"Prior-Audit: {json.loads(p.stdout)['meta']['run']}"]
    elif case == "unaccepted-block":
        run = root / "20261201T000000-audit-unacc"
        run.mkdir(parents=True)
        runner.atomic_json(run / "meta.json", {"lane": "audit", "repo": str(repo), "repo_identity": str(repo / ".git")})
        runner.atomic_json(run / "result.json", {"verdict": "BLOCK", "accepted": False, "findings": []})
        (run / "packet.md").write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        prior_lines = [f"Prior-Audit: {run.name}"]
    elif case == "other-repo":
        other_repo = tmp_path / "other-repo"
        subprocess.check_call(["git", "clone", "-q", str(repo), str(other_repo)])
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", other_repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_lines = [f"Prior-Audit: {json.loads(p.stdout)['meta']['run']}"]
    elif case == "other-base":
        packet.write_text(f"Audited-Range: {prior_cand}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_lines = [f"Prior-Audit: {json.loads(p.stdout)['meta']['run']}"]
    elif case == "two-lines":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_id = json.loads(p.stdout)["meta"]["run"]
        prior_lines = [f"Prior-Audit: {prior_id}", f"Prior-Audit: {prior_id}"]
    elif case == "non-commit-candidate":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_id = json.loads(p.stdout)["meta"]["run"]
        blob = git(repo, "rev-parse", f"{candidate}:keep.txt").decode().strip()
        for name in ("meta.json", "result.json"):
            data = json.loads((root / prior_id / name).read_text())
            data["base" if name == "meta.json" else "candidate"] = blob
            runner.atomic_json(root / prior_id / name, data)
        prior_lines = [f"Prior-Audit: {prior_id}"]
    elif case == "same-packet":
        packet.write_text(f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_id = json.loads(p.stdout)["meta"]["run"]
        prior_lines = [f"Prior-Audit: {prior_id}"]  # the receipt is untouched: only the header line is new
    elif case == "sibling-candidate":
        sibling_wt = repo.with_name("sibling")
        git(repo, "worktree", "add", "--detach", str(sibling_wt), base)
        (sibling_wt / "keep.txt").write_text("sibling branch\n")
        git(sibling_wt, "add", "keep.txt")
        git(sibling_wt, "commit", "-qm", "sibling")
        sibling = git(sibling_wt, "rev-parse", "HEAD").decode().strip()
        packet.write_text(f"Audited-Range: {base}..{sibling}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", sibling, "--repo", sibling_wt, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        git(repo, "worktree", "remove", str(sibling_wt))
        prior_lines = [f"Prior-Audit: {json.loads(p.stdout)['meta']['run']}"]
    elif case == "disagreeing-candidate":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_id = json.loads(p.stdout)["meta"]["run"]
        meta_disk = json.loads((root / prior_id / "meta.json").read_text())
        meta_disk["base"] = base
        runner.atomic_json(root / prior_id / "meta.json", meta_disk)
        prior_lines = [f"Prior-Audit: {prior_id}"]
    elif case == "cancelled-state":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_id = json.loads(p.stdout)["meta"]["run"]
        meta_disk = json.loads((root / prior_id / "meta.json").read_text())
        meta_disk["state"] = "cancelled"
        runner.atomic_json(root / prior_id / "meta.json", meta_disk)
        prior_lines = [f"Prior-Audit: {prior_id}"]
    elif case == "bad-hex-candidate":
        packet.write_text(f"Audited-Range: {base}..{prior_cand}\nThreat-Model: synthetic audit\n")
        env["FAKE_MODE"] = "audit-block"
        p = invoke(environment, "audit", "--packet", packet, "--candidate", prior_cand, "--repo", repo, "--json")
        assert p.returncode == 1, p.stdout + p.stderr
        prior_id = json.loads(p.stdout)["meta"]["run"]
        meta_disk = json.loads((root / prior_id / "meta.json").read_text())
        meta_disk["base"] = None
        runner.atomic_json(root / prior_id / "meta.json", meta_disk)
        result_disk = json.loads((root / prior_id / "result.json").read_text())
        result_disk["candidate"] = "a" * 64
        runner.atomic_json(root / prior_id / "result.json", result_disk)
        prior_lines = [f"Prior-Audit: {prior_id}"]

    env["FAKE_MODE"] = "ok"
    root_existed = root.exists()
    runs_before = sorted(p.name for p in root.iterdir() if p.is_dir() and p.name != ".slots") if root_existed else []
    quota_before = Path(env["FAKE_QUOTA_CALLED"]).read_text() if Path(env["FAKE_QUOTA_CALLED"]).exists() else ""
    called_before = Path(env["FAKE_CALLED"]).read_bytes() if Path(env["FAKE_CALLED"]).exists() else None

    packet.write_text(
        f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\n" + "\n".join(prior_lines) + "\n"
    )
    with contextlib.ExitStack() as locks:
        if root_existed:  # fill all codex slots to prove refusal happens before queueing
            for _ in range(3):
                locks.enter_context(runner.acquire_slot(root, "codex"))
        refused = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo, "--wait", "0")
    assert refused.returncode == 2, refused.stdout + refused.stderr
    assert "Prior-Audit" in refused.stderr
    if not root_existed:
        assert not root.exists()
    else:
        runs_after = sorted(p.name for p in root.iterdir() if p.is_dir() and p.name != ".slots")
        assert runs_after == runs_before
    quota_after = Path(env["FAKE_QUOTA_CALLED"]).read_text() if Path(env["FAKE_QUOTA_CALLED"]).exists() else ""
    assert quota_after == quota_before
    called_after = Path(env["FAKE_CALLED"]).read_bytes() if Path(env["FAKE_CALLED"]).exists() else None
    assert called_after == called_before


def test_audit_astra_model_and_help(repo, environment):
    env, packet = environment
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")
    p = invoke(environment, "audit", "--model", "astra", "--packet", packet, "--candidate", candidate, "--repo", repo, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    payload = json.loads(p.stdout)
    meta, result = payload["meta"], payload["result"]
    assert (meta["model"], meta["effort"]) == runner.AUDIT_MODELS["astra"] == ("gpt-6.3-astra", "high")
    assert meta["pool"] == "codex" and meta["sandbox"] == "read-only"
    assert meta["verification"]["model_ok"] is True
    assert meta["verification"]["effort_ok"] is True
    assert meta["verification"]["sandbox_ok"] is True
    assert result["model"] == "gpt-6.3-astra" and result["accepted"] is True and result["verdict"] == "PASS"
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    assert args[args.index("-m") + 1] == "gpt-6.3-astra"
    assert 'model_reasoning_effort="high"' in args
    assert "-s" not in args and "--strict-config" in args
    _, saved = last_run(environment)
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    grant = config["permissions"][config["default_permissions"]]["network"]["enabled"]
    assert saved["network"] is meta["network"] is grant is True
    assert saved["sandbox_policies"][0]["network_access"] is grant

    help_proc = invoke(environment, "audit", "--help")
    assert help_proc.returncode == 0
    normalized = " ".join(help_proc.stdout.split())
    assert "audit model: astra (default, gpt-6.3-astra)" in normalized
    bad = invoke(environment, "audit", "--model", "opus", "--packet", packet, "--candidate", candidate, "--repo", repo)
    assert bad.returncode == 2


@pytest.mark.parametrize("base_kind", ["missing", "blob", "descendant"])
def test_audit_refuses_invalid_packet_base_before_queueing(repo, environment, base_kind):
    env, packet = environment
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    if base_kind == "descendant":
        git(repo, "commit", "--allow-empty", "-qm", "later commit")
        base = git(repo, "rev-parse", "HEAD").decode().strip()
    elif base_kind == "blob":
        base = git(repo, "rev-parse", "HEAD:keep.txt").decode().strip()
    else:
        base = "1" * 40
    packet.write_text(f"Audited-Range: {base}..{candidate}\nThreat-Model: synthetic audit\n")

    p = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo)
    assert p.returncode == 1 and f"audit packet base {base}" in p.stderr
    expected = f"must be an ancestor of candidate {candidate}" if base_kind == "descendant" else "must name a commit object"
    assert expected in p.stderr
    assert not Path(env["AGENT_RUN_HOME"]).exists()
    assert not Path(env["FAKE_QUOTA_CALLED"]).exists() and not Path(env["FAKE_CALLED"]).exists()


def test_audit_cancel_at_finalization_invalidates_the_receipt(repo, environment, monkeypatch):
    env, packet = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")
    audit_receipt = runner.audit_receipt
    before_finalization = []

    def request_cancel(result, candidate, digest, run, verification, packet, child_ok):
        receipt = audit_receipt(result, candidate, digest, run, verification, packet, child_ok)
        before_finalization.append((receipt["accepted"], (packet.parent / "result.json").exists()))
        runner.atomic_bytes(packet.parent / "cancel.requested", b"")
        return receipt

    monkeypatch.setattr(runner, "audit_receipt", request_cancel)
    assert runner.main(["audit", "--packet", str(packet), "--candidate", candidate, "--repo", str(repo)]) == 1
    run, meta = last_run(environment)
    assert meta["state"] == "cancelled"
    receipt = json.loads((run / "result.json").read_text())
    assert receipt["accepted"] is False and receipt["verdict"] == "UNVERIFIED"
    assert before_finalization == [(True, False)]


@pytest.mark.parametrize("change", ["candidate", "findings", "missing", "packet", "block", "minor-block"])
def test_audit_fails_closed_on_inconsistency(tmp_path, change):
    candidate = "a" * 40
    packet = tmp_path / "packet"
    packet.write_text("evidence")
    digest = runner.hashlib.sha256(packet.read_bytes()).hexdigest()
    result = {"verdict": "PASS", "candidate": candidate, "findings": [], "missing_evidence": [], "summary": "ok"}
    if change == "candidate":
        result["candidate"] = "b" * 40
    elif change == "findings":
        result["findings"] = [{"severity": "major", "location": "a.py:1", "claim": "bad", "counterexample": "input"}]
    elif change == "missing":
        result["missing_evidence"] = ["required check"]
    elif change == "packet":
        packet.write_text("changed")
    elif change == "minor-block":
        result["verdict"] = "BLOCK"
        result["findings"] = [{"severity": "minor", "location": "a.py:1", "claim": "nit", "counterexample": "input"}]
    else:
        result["verdict"] = "BLOCK"
    verification = runner.blank_verification()
    receipt = runner.audit_receipt(result, candidate, digest, "run", verification, packet, True)
    assert receipt["accepted"] is False
    assert verification["issues"]


def test_audit_requires_positive_attestation(tmp_path):
    packet = tmp_path / "packet"
    packet.write_text("evidence")
    digest = runner.hashlib.sha256(packet.read_bytes()).hexdigest()
    result = {"verdict": "PASS", "candidate": "a" * 40, "findings": [], "missing_evidence": [], "summary": "ok"}
    verification = runner.blank_verification()
    receipt = runner.audit_receipt(result, "a" * 40, digest, "run", verification, packet, True)
    assert receipt["accepted"] is False


def test_timeout_keeps_partial_patch_and_releases_slot(repo, environment):
    env, brief = environment
    env["FAKE_MODE"] = "sleep"
    p = invoke(environment, "sol", "--brief", brief, "--repo", repo, "--timeout", "0.3")
    assert p.returncode == 1
    run, meta = last_run(environment)
    assert meta["state"] == "timeout"
    assert (run / "result.patch").exists()
    assert meta["ended_at"] is not None
    lock = runner.acquire_slot(Path(env["AGENT_RUN_HOME"]), "codex")
    assert lock is not None
    lock.close()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="PR_SET_CHILD_SUBREAPER is Linux-only")
def test_worker_leftovers_in_their_own_session_are_reaped(repo, environment, tmp_path):
    env, brief = environment
    env.update(FAKE_MODE="leak", FAKE_LEAK=str(tmp_path / "leak.pid"))
    p = invoke(environment, "sol", "--brief", brief, "--repo", repo)
    leaked = int((tmp_path / "leak.pid").read_text())
    try:
        assert p.returncode == 0, p.stderr
        with pytest.raises(ProcessLookupError):
            os.kill(leaked, 0)
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(leaked, signal.SIGKILL)


def test_setup_failure_still_snapshots_patch(repo, environment):
    env, brief = environment
    p = invoke(environment, "sol", "--brief", brief, "--repo", repo,
               "--setup", "printf 'from setup\\n' > new.txt; exit 9")
    assert p.returncode == 1
    run, meta = last_run(environment)
    assert meta["state"] == "failed" and meta["exit_code"] == 9
    assert b"new.txt" in (run / "result.patch").read_bytes()
    assert not Path(env["FAKE_CALLED"]).exists()


@pytest.mark.parametrize("method", ["command", "signal"])
def test_cancel_preserves_patch_and_marks_cancelled(repo, environment, method):
    env, brief = environment
    env["FAKE_MODE"] = "sleep"
    proc = subprocess.Popen([sys.executable, str(RUN), "sol", "--brief", str(brief), "--repo", str(repo)],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        deadline = time.monotonic() + 5
        while not Path(env["FAKE_CALLED"]).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert Path(env["FAKE_CALLED"]).exists()
        run, meta = last_run(environment)
        if method == "command":
            cancelled = invoke(environment, "cancel", meta["run"])
            assert cancelled.returncode == 0, cancelled.stderr
        else:
            proc.send_signal(signal.SIGTERM)
        stdout, stderr = proc.communicate(timeout=12)
        assert proc.returncode == 1, stdout + stderr
        meta = json.loads((run / "meta.json").read_text())
        assert meta["state"] == "cancelled"
        assert (run / "result.patch").exists()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.communicate(timeout=12)


def test_local_missing_profile_refuses_without_dispatch(repo, environment):
    env, brief = environment
    env["HOME"] = str(brief.parent)
    p = invoke(environment, "local", "--brief", brief, "--repo", repo)
    assert p.returncode == 1
    _, meta = last_run(environment)
    assert meta["state"] == "failed"
    assert "local vLLM endpoint/model absent" in meta["error"]
    assert not Path(env["FAKE_CALLED"]).exists()


@pytest.mark.parametrize("director_activity", [False, True])
def test_local_edit_isolated_with_patch_final_json_and_transcript(repo, environment, monkeypatch, director_activity):
    env, brief = environment
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    # Private /tmp deliberately hides sibling fixtures. Put the fake binary
    # and its receipts inside the explicitly writable cache instead.
    cache = brief.parent / ".cache"
    cache.mkdir()
    fake_bin = cache / "bin"
    shutil.copytree(Path(env["FAKE_CALLED"]).parent / "bin", fake_bin)
    env.update(HOME=str(brief.parent), PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
               FAKE_CALLED=str(cache / "called.json"), FAKE_ENV=str(cache / "env.json"))
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AGENT_LOCAL_ONLY", "1")
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    original_head = git(repo, "rev-parse", "HEAD").decode().strip()
    if director_activity:
        execute = runner.execute

        def concurrent_director(*args, **kwargs):
            outcome = execute(*args, **kwargs)
            (repo / "director.txt").write_text("concurrent director change")
            git(repo, "add", "director.txt")
            git(repo, "commit", "-qm", "director")
            git(repo, "status", "--short")
            return outcome

        monkeypatch.setattr(runner, "execute", concurrent_director)
    assert runner.main(["local", "--brief", str(brief), "--repo", str(repo), "--base", "HEAD",
                        "--name", "local-edit"]) == 0
    run, meta = last_run(environment)
    assert meta["model"] == "test-local"
    assert meta["state"] == "ok" and meta["tokens"] == 5
    assert Path(meta["child"]["transcript_path"]).is_file()
    assert json.loads((run / "result.json").read_text())["summary"] == "fake local"
    args = json.loads((run / "child/called.json").read_text())["args"]
    assert args[args.index("--model") + 1] == "vllm/test-local"
    assert args[args.index("--thinking") + 1] == "medium"
    assert all(meta["verification"][key] is True for key in ("model_ok", "effort_ok", "sandbox_ok"))
    assert "--no-extensions" in args and "--no-title" in args
    worktree = Path(meta["worktree"])
    assert worktree != repo and worktree.parent == Path(env["AGENT_RUN_WORKTREE_ROOT"])
    assert meta["run"].endswith("-local-local-edit")
    assert meta["base"] == original_head
    assert (repo / "keep.txt").read_text() == "original\n"
    assert (worktree / "keep.txt").read_text() == "local worker edit\n"
    assert b"+local worker edit" in (run / "result.patch").read_bytes()
    assert meta["changed_paths"] == ["keep.txt"] and "keep.txt" in meta["diffstat"]
    assert runner.main(["gc", meta["run"]]) == 0
    assert not worktree.exists() and (run / "result.patch").is_file()


def test_local_requires_repo(environment):
    _, brief = environment
    p = invoke(environment, "local", "--brief", brief)
    assert p.returncode == 2 and "--repo" in p.stderr


def test_nonrepo_consult_json_output_and_network_default(environment, monkeypatch):
    env, brief = environment
    monkeypatch.chdir(brief.parent)
    p = invoke(environment, "ask", "--model", "luna", "--name", "demo-sol-r1", "--brief", brief, "--json")
    assert p.returncode == 0, p.stdout + p.stderr
    output = json.loads(p.stdout)
    assert output["meta"]["network"] is True
    assert output["meta"]["web"] == ["web_search=live"]
    assert output["meta"]["state"] == "ok"
    assert output["meta"]["run"].endswith("-ask-demo-sol-r1")
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    assert "--skip-git-repo-check" in args
    assert "sandbox_workspace_write.network_access=true" not in args


@pytest.mark.parametrize("network", [True, False])
def test_sandbox_and_network_checked_in_later_turn(tmp_path, network):
    path = tmp_path / "rollout.jsonl"
    contexts = [
        {"type": "turn_context", "payload": {"model": "sol", "effort": "high",
                                            "sandbox_policy": {"type": "workspace-write", "network_access": network,
                                                               "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}}},
        {"type": "turn_context", "payload": {"model": "sol", "effort": "high",
                                            "sandbox_policy": {"type": "workspace-write", "network_access": not network,
                                                               "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}}},
    ]
    path.write_text("".join(json.dumps(r) + "\n" for r in contexts))
    verification, _, _ = runner.verify_rollout(path, "sol", "high", "workspace-write", network)
    assert verification["sandbox_ok"] is False
    assert verification["issues"]
    # A conflicting managed policy must fail even if the legacy projection matches.
    contexts[1]["payload"]["sandbox_policy"]["network_access"] = network
    contexts[1]["payload"]["permission_profile"] = {
        "type": "managed", "network": "restricted" if network else "enabled"}
    write_records(path, contexts)
    verification, _, _ = runner.verify_rollout(path, "sol", "high", "workspace-write", network)
    assert verification["sandbox_ok"] is False


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user namespace")
def test_worker_ssh_only_selects_safe_config_for_unmapped_include(environment, tmp_path):
    env, _ = environment
    tools = tmp_path / "bin"
    ssh = tools / "ssh"
    ssh.write_text('#!/bin/sh\nprintf "%s\\n" "$@"\nexit 23\n')
    ssh.chmod(0o755)
    # Simulate the UID of a host-owned config as observed in a tool sandbox.
    includes = tmp_path / "system includes"
    includes.mkdir()
    (includes / "example.conf").touch()
    stat = tools / "stat"
    stat.write_text('''#!/bin/sh
if [ "$2" = %u ]; then echo "$INCLUDE_UID"; else exec /usr/bin/stat "$@"; fi
''')
    stat.chmod(0o755)
    config = Path(env["HOME"]) / ".ssh/config"
    config.parent.mkdir()
    config.write_text("Host vision\n")
    config.chmod(0o600)
    with runner.pin_directory(tmp_path) as run:
        runner.codex_worker_ssh(run, env, includes=str(includes))
    args = ["-o", "BatchMode=yes", "vision", "echo 'a b'"]

    def invoke_ssh():
        p = subprocess.run(["ssh", *args], env=env, capture_output=True, text=True)
        assert p.returncode == 23, p.stderr
        return p.stdout.splitlines()

    env["INCLUDE_UID"] = "0"
    assert invoke_ssh() == args
    env["INCLUDE_UID"] = Path("/proc/sys/kernel/overflowuid").read_text().strip()
    assert invoke_ssh() == ["-F", str(config), *args]
    config.chmod(0o620)
    assert invoke_ssh() == args
    config.unlink()
    assert invoke_ssh() == args


@pytest.mark.skipif(sys.platform != "linux", reason="Linux user namespace")
def test_astra_ssh_path_is_run_local_and_receipted(environment, repo):
    env, brief = environment
    ssh = repo.parent / "bin/ssh"
    ssh.write_text("#!/bin/sh\nexit 1\n")
    ssh.chmod(0o755)
    env.update(FAKE_MODE="ssh-path", FAKE_SSH=str(repo.parent / "ssh.json"), SSH_AUTH_SOCK="/host/socket")
    p = invoke(environment, "astra", "--net", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["network"] and meta["verification"]["sandbox_ok"]
    assert meta["ssh_wrapper"] == str(run / "ssh-bin/ssh")
    assert json.loads(Path(env["FAKE_SSH"]).read_text()) == {"ssh": meta["ssh_wrapper"], "socket": None}
    assert "ssh -F ~/.ssh/config" in (run / "prompt.md").read_text()


@pytest.mark.parametrize("lane", [("ask", "--model", "astra"), ("ask", "--model", "neon"), ("neon",)])
def test_consults_and_neon_route_ssh_checks_to_director(environment, repo, lane):
    env, brief = environment
    p = invoke(environment, *lane, "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert "ssh_wrapper" not in meta and not (run / "ssh-bin").exists()
    prompt = (run / "prompt.md").read_text()
    assert "agent-run astra --net" in prompt and "agent-run neon --net" in prompt
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    assert all("/.ssh" not in arg for arg in args)


@pytest.mark.parametrize("lane", ["neon", "ask"])
def test_neon_net_grants_host_shell_for_one_launch(repo, environment, lane):
    env, brief = environment
    env.update(FAKE_MODE="ssh-path", FAKE_SSH=str(repo.parent / "ssh.json"), SSH_AUTH_SOCK="/host/socket")
    model = ["--model", "neon"] if lane == "ask" else []
    p = invoke(environment, lane, *model, "--net", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["state"] == "ok" and meta["network"] is True and meta["sandbox"] == "agy-host"
    assert meta["web"] == ["search_web", "read_url(*)"]
    assert meta["verification"]["sandbox_ok"] and meta["verification"]["tools_ok"]
    assert meta["verification"]["sandbox_evidence"] == "runner-argv+transcript-tools"
    assert meta["verification"]["attestation_evidence"] == "transcript-command-writable"
    assert meta["child"]["transcript_verified"] is False
    assert json.loads(Path(env["FAKE_SSH"]).read_text())["socket"] is None
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    assert "--sandbox" not in args and "--dangerously-skip-permissions" not in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert meta["agy_launch"] == {"sandbox_flag": False, "settings": settings}
    assert settings["agentMode"] == "" and settings["enableTerminalSandbox"] is False
    assert settings["toolPermission"] == "request-review" and settings["allowNonWorkspaceAccess"] is False
    assert {"command(*)", "read_url(*)"} <= set(settings["permissions"]["allow"])
    assert settings["permissions"]["ask"] == []
    deny = settings["permissions"]["deny"]
    assert "mcp(*)" in deny and f"read_file({Path(env['AGENT_RUN_AGY_HOME']).resolve()})" in deny
    assert "ssh vision" in args[-1] and "vision-ctl status" in args[-1] and "outside agy's terminal sandbox" in args[-1]
    assert "voids your answer" not in args[-1]
    assert "agent-run astra --net" not in args[-1] and "agent-run neon --net" not in args[-1]
    assert (repo / "keep.txt").read_text() == "original\n"
    if lane == "ask":
        assert "write_file(*)" in deny and "make no changes" in args[-1]
        assert called["cwd"] == str(run / "child/tmp") and meta["worktree"] is None
    else:
        assert called["cwd"] == meta["worktree"] and f"write_file({meta['worktree']})" in settings["permissions"]["allow"]
        assert meta["changed_paths"] == ["keep.txt"] and "+neon worker edit" in (run / "result.patch").read_text()
    meta["agy_launch"]["settings"]["permissions"]["allow"].remove("command(*)")
    assert not runner.agy_grant_ok(meta)


def test_neon_net_rejected_for_other_consults(environment):
    env, brief = environment
    p = invoke(environment, "ask", "--model", "astra", "--net", "--brief", brief)
    assert p.returncode == 2 and "requires --model neon" in p.stderr
    assert not Path(env["FAKE_CALLED"]).exists()


def test_neon_unrequested_sandbox_bypass_invalidates_receipt(environment):
    env, brief = environment
    env["FAKE_MODE"] = "agy-bypass"
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 1
    _, meta = last_run(environment)
    assert meta["state"] == "unverified" and not meta["verification"]["sandbox_ok"]
    assert any("sandbox bypass" in issue for issue in meta["verification"]["issues"])


@pytest.mark.parametrize("lane, network", [("ask", False), ("ask", True), ("neon", False), ("neon", True)])
def test_agy_settings_clears_ask_rules_and_grant_checks_it(lane, network):
    worktree = "/tmp/wt" if lane == "neon" else None
    settings = runner.agy_settings(worktree, network=network)
    assert settings["permissions"]["ask"] == []
    meta = {
        "lane": lane,
        "network": network,
        "sandbox": "agy-host" if network else "agy-sandbox",
        "web": [*runner.AGY_WEB, runner.AGY_URL_GRANT],
        "agy_launch": {"sandbox_flag": not network, "settings": settings},
    }
    assert runner.agy_grant_ok(meta)
    settings["permissions"]["ask"] = ["command(*)"]
    assert not runner.agy_grant_ok(meta)
    del settings["permissions"]["ask"]
    assert not runner.agy_grant_ok(meta)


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


def test_validator_rejects_extra_keys_and_invalid_custom_schema():
    with pytest.raises(ValueError):
        runner.validate({"paths": [], "checks_run": [], "summary": "ok", "blockers": [], "extra": 1}, runner.RESULT_SCHEMA)
    runner.validate({"count": 1}, {"type": "object", "properties": {"count": {"type": "integer", "minimum": 0}}, "required": ["count"], "additionalProperties": False})
    with pytest.raises(ValueError, match="unsupported schema"):
        runner.validate("x", {"type": "string", "format": "email"})


def write_records(path, records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


@pytest.mark.parametrize("bad", ["missing", "empty", "zero", "later-model", "Bash", "Task", "mcp__x", None])
def test_claude_transcript_is_authority(tmp_path, monkeypatch, bad):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    run = tmp_path / "run"
    run.mkdir()
    model = "claude-opus-5-5"
    transcript = tmp_path / "claude/projects/test/session.jsonl"
    records = [{"type": "assistant", "message": {"model": model, "content": [
        {"type": "tool_use", "name": "Read", "input": {"file_path": "packet.md"}}]}}]
    records[:0] = [
        {"type": "api-request", "params": {"model": model, "output_config": {"effort": "high"}}},
        {"type": "attachment", "attachment": {"type": "prompt_snapshot", "tools": [{"name": "Read"}, {"name": "WebSearch"}, {"name": "WebFetch"}]}}]
    if bad == "later-model":
        records.append({"type": "assistant", "message": {"model": "wrong", "content": []}})
    elif bad in {"Bash", "Task", "mcp__x"}:
        records[-1]["message"]["content"][0]["name"] = bad
    elif bad == "empty":
        records = []
    elif bad == "zero":
        records = [{}]
    if bad != "missing":
        write_records(transcript, records)
    (run / "events.jsonl").write_text(json.dumps({
        "is_error": False, "session_id": "session", "modelUsage": {model: {}},
        "structured_output": {"summary": "ok"}}))
    meta = {"model": model, "effort": "high", "child": {}, "schema": True}
    verification = runner.verify_claude(run, meta, tmp_path)
    assert bool(verification["issues"]) == (bad is not None)
    assert verification["effort_ok"] == (bad not in {"missing", "empty", "zero"})
    assert verification["sandbox_ok"] == (bad not in {"Bash", "Task", "mcp__x", "missing", "empty", "zero"})
    assert verification["tools_ok"] == (bad not in {"Bash", "Task", "mcp__x", "missing", "empty", "zero"})


@pytest.mark.parametrize("name,args,bad", [
    ("exec_command", '{"cmd":"rg mcp__mac"}', False),
    ("apply_patch", "*** Add File: a.py\n+def spawn_agent(): pass", False),
    ("spawn_agent", "{}", True), ("mcp__x", "{}", True),
    ("exec", "tools.spawn_agent({})", True), ("exec", "tools.mcp__x({})", True),
    ("exec", "await tools['spawn_agent']({})", True), ("exec", 'tools["mcp__x"]({})', True),
    ("exec", "const f = tools?.spawn_agent; await f({})", True),
])
def test_rollout_dispatch_not_argument_mentions(tmp_path, name, args, bad):
    path = tmp_path / "rollout"
    write_records(path, [
        {"type": "turn_context", "payload": {"model": "model", "effort": "high",
         "sandbox_policy": {"type": "workspace-write", "writable_roots": [], "network_access": False,
                            "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}}},
        {"type": "response_item", "payload": {"type": "function_call", "name": name, "arguments": args}}])
    verification, _, _ = runner.verify_rollout(path, "model", "high", "workspace-write", False)
    assert bool(verification["issues"]) == bad


def test_codex_rejects_external_writable_root(tmp_path):
    path = tmp_path / "rollout"
    write_records(path, [{"type": "turn_context", "payload": {"model": "m", "effort": "high",
        "sandbox_policy": {"type": "workspace-write", "writable_roots": [str(tmp_path / "caller")],
                           "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True}}}])
    verification, _, _ = runner.verify_rollout(path, "m", "high", "workspace-write", False)
    assert verification["sandbox_ok"] is False


def test_nonstrict_schema_rejected_before_run(environment):
    env, brief = environment
    schema = brief.parent / "schema.json"
    schema.write_text('{"type":"object","properties":{"x":{"type":"string"}}}')
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief, "--schema", schema)
    assert p.returncode == 2
    assert "strict" in p.stderr and "additionalProperties" in p.stderr
    assert not list(Path(env["AGENT_RUN_HOME"]).glob("*/meta.json"))


def council_schemas():
    refs = ROOT / "home/dot_local/share/decent-angl/skills/council/references"
    return [json.loads(block) for path in sorted(refs.glob("*.md"))
            for block in re.findall(r"^```json\s*\n(.*?)^```", path.read_text(), re.MULTILINE | re.DOTALL)]


def test_council_schemas_are_strict():
    schemas = council_schemas()
    assert len(schemas) == 5
    for schema in schemas:
        runner.strict_schema(schema)
        runner.validate_local_schema(schema)

    # Match by contract, independently of reference filenames and section order.
    finding = {"id": "s-01", "status": "new", "severity": "should", "location": "a.py:1",
               "claim": "fails on empty input", "evidence": "f('') raises", "fix": "guard empty and test f('')"}
    review = {"verdict": "CHANGES", "top_risk": "empty input", "findings": [finding]}
    for example in (
        {"approach": "A", "objection": "cost", "cut": "none", "experiment": "compare latency"},
        {"choice": "tie", "evidence": "identical renders", "risk": "motion untested"},
        review,
        {**review, "score": 7.1, "raise": "handle empty input"},
        {"ruling": "upheld", "reason": "verified"},
    ):
        schema, = [s for s in schemas if set(s["properties"]) == set(example)]
        runner.validate(example, schema)
        # A seat once exhausted its reasoning budget and returned a blank placeholder.
        for key, value in example.items():
            if isinstance(value, str):
                with pytest.raises(ValueError):
                    runner.validate(dict(example, **{key: ""}), schema)
        if "findings" in example:
            clean = dict(example, verdict="APPROVE", top_risk="none", findings=[])
            if "score" in clean:
                clean.update({"score": 10, "raise": "none"})
            runner.validate(clean, schema)
            resolved = dict(finding, status="resolved", fix="", evidence="")
            runner.validate(dict(clean, findings=[resolved]), schema)
            for key in ("id", "status", "severity", "location", "claim"):
                with pytest.raises(ValueError):
                    runner.validate(dict(example, findings=[dict(finding, **{key: ""})]), schema)


def test_claude_ask_add_dir_and_packet_access(environment):
    env, brief = environment
    extra = brief.parent / "extra"
    extra.mkdir()
    p = invoke(environment, "ask", "--model", "opus", "--brief", brief, "--add-dir", extra)
    assert p.returncode == 0, p.stdout + p.stderr
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    assert str(extra) in [args[i + 1] for i, arg in enumerate(args) if arg == "--add-dir"]
    assert str(brief.parent) in args
    assert args[args.index("--allowedTools") + 1] == "Read,Grep,Glob,WebSearch,WebFetch"
    _, meta = last_run(environment)
    assert meta["network"] is False and meta["web"] == ["WebSearch", "WebFetch"]
    assert "Network: WebSearch and WebFetch granted" in called["prompt"]


@pytest.mark.parametrize("model", ["opus"])
def test_real_ask_state_isolation(environment, model, monkeypatch):
    bwrap = shutil.which("bwrap", path="/usr/local/bin:/usr/bin:/bin") if sys.platform.startswith("linux") else None
    if not bwrap:
        pytest.skip("Linux bubblewrap unavailable")
    probe = subprocess.run([bwrap, "--unshare-pid", "--dev-bind", "/", "/", "--proc", "/proc", "--", "/bin/true"],
                           cwd="/", capture_output=True, text=True, timeout=5)
    if probe.returncode:
        pytest.skip(probe.stderr.strip())

    env, _ = environment
    home = Path(env["HOME"])
    env.pop("CLAUDE_CONFIG_DIR", None)
    for key in ("MISE_DATA_DIR", "MISE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        env.pop(key, None)
    council = home / ".local/state/council/round"
    seat = council / "seats/my-seat-r1"
    repo = council / "tree-r1"
    brief = council / "briefs/brief.md"
    notes = Path(env["AGENT_RUN_HOME"]) / "shared-notes"
    repo.mkdir(parents=True, exist_ok=True)
    repo_key = re.sub(r"[^A-Za-z0-9]", "-", str(repo.resolve()))

    claude_json = home / ".claude.json"
    creds_json = home / ".claude/.credentials.json"
    settings_json = home / ".claude/settings.json"
    mise_tool = home / ".local/share/mise/installs/tool/marker.txt"
    mise_cfg = home / ".config/mise/config.toml"
    mise_exe = home / ".local/bin/mise"
    local_bin_other = home / ".local/bin/other-secret"

    prior_claude = home / ".claude/projects" / repo_key / "prior-session.jsonl"
    default_prev = home / ".local/state/agent-runs/default-prev/result.json"
    codex_archived = home / ".codex/archived_sessions/2026/old.jsonl"
    codex_history = home / ".codex/history.jsonl"
    codex_t3 = home / ".codex-t3/second/sessions/2026/rollout.jsonl"
    claude_file_history = home / ".claude/file-history/s1/file.v1"
    claude_todos = home / ".claude/todos/t1.json"
    claude_plans = home / ".claude/plans/p1.md"
    claude_snapshots = home / ".claude/shell-snapshots/s1.sh"
    claude_history = home / ".claude/history.jsonl"
    gemini_transcript = home / ".gemini/antigravity-cli/brain/conv/transcript.jsonl"
    omp_sess = home / ".omp/agent/sessions/s1.jsonl"
    omp_audit = home / ".local/state/omp-audit/runs/r1.json"

    granted = [seat / "evidence.md", repo / "source.txt", brief, notes / "extra.md",
               settings_json, mise_tool, mise_cfg, mise_exe]
    forbidden = [
        council / "ledger.md", council / "seats/other-seat-r1/evidence.md",
        brief.with_name("private.md"), Path(env["AGENT_RUN_HOME"]) / "previous-run/result.json",
        default_prev, prior_claude, codex_archived, codex_history, codex_t3,
        claude_file_history, claude_todos, claude_plans, claude_snapshots, claude_history,
        gemini_transcript, omp_sess, omp_audit, local_bin_other,
    ]
    for path in granted + [claude_json] + forbidden:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(path.name)
    mise_exe.chmod(0o755)
    env["PATH"] = os.pathsep.join([str(Path(env["FAKE_CALLED"]).parent / "bin"), str(home / ".local/bin"), env["PATH"]])
    creds_content = json.dumps({"claudeAiOauth": {"expiresAt": int((time.time() + 86400) * 1000)}}) + "\n"
    creds_json.parent.mkdir(parents=True, exist_ok=True)
    creds_json.write_text(creds_content)
    alias = seat / "ledger-alias"
    alias.symlink_to(council / "ledger.md")

    with tempfile.TemporaryDirectory(prefix="ar-iso-tmp-", dir="/tmp") as host_tmp_dir:
        tmp_granted_dir = Path(host_tmp_dir) / "granted"
        tmp_granted = tmp_granted_dir / "ok.txt"
        tmp_granted_dir.mkdir()
        tmp_granted.write_text("ok.txt")
        tmp_forbidden = Path(host_tmp_dir) / "outside.txt"
        tmp_forbidden.write_text("secret-in-tmp")
        tmp_ephemeral = Path(f"/tmp/ar-ephemeral-{secrets.token_hex(6)}.txt")

        # First ask writes its transcript into its own private projects directory.
        first_session = "11111111-1111-1111-1111-111111111111"
        env.update(FAKE_CLAUDE_SESSION=first_session)
        p1 = invoke(environment, "ask", "--model", model, "--repo", repo, "--brief", brief,
                    "--add-dir", seat, "--add-dir", notes, "--add-dir", tmp_granted_dir)
        run1, meta1 = last_run(environment)
        assert p1.returncode == 0, p1.stdout + p1.stderr + (run1 / "stderr.log").read_text()
        assert meta1["ask_state_isolated"] is True
        assert "ask_state_isolation_error" not in meta1
        assert (run1 / "result.json").is_file()
        first_transcript = Path(meta1["child"]["transcript_path"])
        assert first_transcript.is_file() and first_transcript.is_relative_to(run1 / "child" / "claude-projects")

        # Second ask on the same repo key cannot see the first ask's transcript, any ungranted store
        # under $HOME or /tmp, or stores created AFTER mount planning; atomic rename onto ~/.claude.json
        # succeeds on the run copy while leaving the host fixture unchanged, and .credentials.json is read-only.
        first_at_shared = home / ".claude/projects" / repo_key / (first_session + ".jsonl")
        late_codex = home / ".codex/sessions/2026/after-plan.jsonl"
        late_store = home / ".late-store/secret.txt"
        ephemeral = home / ".claude/sessions/ephemeral.json"
        checks = {str(path): path.name for path in [*granted, claude_json, tmp_granted]}
        checks[str(creds_json)] = creds_content
        checks["source.txt"] = "source.txt"  # the launcher also preserves the repository cwd
        checks.update(dict.fromkeys(map(str, [
            *forbidden, alias, first_transcript, first_at_shared, late_codex, late_store, tmp_forbidden,
        ])))
        env.update(
            FAKE_MODE="ask-state",
            FAKE_CLAUDE_SESSION="22222222-2222-2222-2222-222222222222",
            FAKE_ASK_PATHS=json.dumps(checks),
            FAKE_ASK_RENAMES=json.dumps({str(claude_json): "renamed-config"}),
            FAKE_ASK_RO_PATHS=json.dumps([
                str(settings_json), str(mise_tool), str(mise_cfg), str(mise_exe), str(creds_json),
            ]),
            FAKE_ASK_SCRATCH=json.dumps([str(ephemeral), str(tmp_ephemeral)]),
        )
        monkeypatch.setattr(runner.os, "environ", env)
        real_execute = runner.execute

        def execute_after_late_stores(*a, **kw):
            for late in (late_codex, late_store):
                late.parent.mkdir(parents=True, exist_ok=True)
                late.write_text(late.name)
            return real_execute(*a, **kw)

        monkeypatch.setattr(runner, "execute", execute_after_late_stores)
        rc2 = runner.main(["ask", "--model", model, "--repo", str(repo), "--brief", str(brief),
                           "--add-dir", str(seat), "--add-dir", str(notes), "--add-dir", str(tmp_granted_dir)])
        run2 = next(path.parent for path in Path(env["AGENT_RUN_HOME"]).glob("*/meta.json") if path.parent != run1)
        meta2 = json.loads((run2 / "meta.json").read_text())
        assert rc2 == 0, (run2 / "stderr.log").read_text()
        assert meta2["ask_state_isolated"] is True
        assert (run2 / "result.json").is_file()
        second_transcript = Path(meta2["child"]["transcript_path"])
        assert second_transcript.is_file() and second_transcript.is_relative_to(run2 / "child" / "claude-projects")
        assert claude_json.read_text() == claude_json.name
        assert creds_json.read_text() == creds_content
        assert not ephemeral.exists()
        assert not tmp_ephemeral.exists()


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Codex Linux :minimal mounts")
@pytest.mark.parametrize("lane", ["ask", "audit"])
def test_codex_consult_network_file_grants(environment, repo, tmp_path, monkeypatch, lane):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MISE_DATA_DIR", str(tmp_path / "mise-data"))
    monkeypatch.setenv("MISE_CONFIG_DIR", str(tmp_path / "mise-config"))
    monkeypatch.setattr(runner, "_resolve_mise_tool", lambda name: (name, None, None))

    # Model /etc independently of the test machine, including a relative
    # resolver symlink, duplicate CA targets, a directory and missing files.
    stub = tmp_path / "run/systemd/resolve/stub-resolv.conf"
    stub.parent.mkdir(parents=True)
    stub.touch()
    bundle = tmp_path / "run/certs.pem"
    bundle.touch()
    etc = tmp_path / "etc"
    (etc / "ssl/certs").mkdir(parents=True)
    (etc / "resolv.conf").symlink_to("../run/systemd/resolve/stub-resolv.conf")
    (etc / "ssl/certs/ca-certificates.crt").symlink_to(bundle)
    (etc / "ssl/cert.pem").symlink_to(bundle)
    (etc / "hosts").symlink_to(stub.parent)
    monkeypatch.setattr(runner, "CODEX_NETWORK_FILES",
                        [tmp_path / name.lstrip("/") for name in runner.CODEX_NETWORK_FILES])

    args = [lane, "--model", "astra", "--repo", str(repo)]
    if lane == "audit":
        candidate = git(repo, "rev-parse", "HEAD").decode().strip()
        brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")
        args += ["--packet", str(brief), "--candidate", candidate]
    else:
        args += ["--brief", str(brief)]
    assert runner.main(args) == 0
    run, meta = last_run(environment)
    expected = {str(run / "tree"), str(run / "packet.md")} if lane == "audit" else {str(repo)}
    expected.update([str(stub), str(bundle)])
    profile = meta["codex_consult_permissions"]
    assert sorted(profile["readable_roots"]) == sorted(expected)
    argv = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    config = tomllib.loads("\n".join(argv[i + 1] for i, arg in enumerate(argv) if arg == "-c"))
    grant = config["permissions"][profile["profile"]]
    assert grant["filesystem"] == dict.fromkeys([":minimal", *expected], "read")
    assert grant["network"]["enabled"] is meta["network"] is True
    assert meta["sandbox_policies"][0]["network_access"] is True
    assert meta["verification"]["sandbox_ok"] is True


@pytest.mark.parametrize("model", ["sol", "astra", "luna"])
def test_codex_ask_uses_read_allowlist_without_outer_wrapper(environment, repo, model):
    env, brief = environment
    mise_data = Path(env["HOME"]) / ".local/share/mise"
    mise_data.mkdir(parents=True)
    mise_config = Path(env["HOME"]) / ".config/mise"
    mise_config.mkdir(parents=True)
    env["MISE_DATA_DIR"] = str(mise_data)
    fake_mise = Path(env["FAKE_CALLED"]).parent / "bin/mise"
    fake_mise.write_text("#!/bin/sh\nexit 1\n")
    fake_mise.chmod(0o755)
    repo_alias = repo.with_name("repo-alias")
    repo_alias.symlink_to(repo, target_is_directory=True)
    extra = brief.with_name('extra "quoted" \\ café 🧪\x7f')
    extra.mkdir()
    other = brief.with_name("other")
    other.mkdir()
    alias = brief.with_name("extra-alias")
    alias.symlink_to(extra, target_is_directory=True)
    p = invoke(environment, "ask", "--model", model, "--brief", brief, "--repo", repo_alias,
               "--add-dir", alias, "--add-dir", other, "--add-dir", extra)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert "ask_state_isolated" not in meta
    assert meta["verification"]["sandbox_ok"] is True
    assert (run / "child/result.json").is_file()
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    assert args[:3] == ["exec", "--ignore-user-config", "--ignore-rules"]
    assert "--strict-config" in args
    assert not {"-s", "--sandbox", "--add-dir"}.intersection(args)
    assert args[args.index("-C") + 1] == str(repo)
    assert args[args.index("-m") + 1] == runner.CODEX_MODELS[model][0]
    assert args[-6] == "--output-schema" and re.fullmatch(r"/dev/fd/\d+", args[-5])
    assert args[-4] == "-o" and args[-3].startswith("/dev/fd/")
    assert args[-2:] == ["--json", "-"]
    assert "This is a read-only consult." in called["prompt"]
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    name = config["default_permissions"]
    assert re.fullmatch(r"consult-[0-9a-f]{32}", name)
    codex_dir = str(Path(shutil.which("codex", path=env["PATH"])).resolve().parent)
    assert config["permissions"] == {name: {
        "filesystem": dict.fromkeys(
            [":minimal", str(repo), str(extra), str(other), str(mise_data.resolve()),
             str(mise_config.resolve()), str(fake_mise.resolve().parent), codex_dir,
             *map(str, runner.codex_network_read_roots())],
            "read",
        ),
        "network": {"enabled": True},
    }}
    assert config["approval_policy"] == "never"
    assert config["skills"] == {"include_instructions": False}
    assert config["model_reasoning_effort"] == runner.CODEX_MODELS[model][1]
    assert config["web_search"] == "live"
    assert "Network: live web search and sandbox network granted." in called["prompt"]
    assert [args[i + 1] for i, arg in enumerate(args) if arg == "--disable"] == [
        "hooks", "multi_agent", "plugins", "apps", "goals"]


def test_codex_ask_grants_resolved_codex_executable_dir(environment, repo, tmp_path):
    env, brief = environment
    install_dir = tmp_path / "install/codex/bin"
    install_dir.mkdir(parents=True)
    real_codex = install_dir / "codex"
    real_codex.write_text(FAKE_CLI)
    real_codex.chmod(0o755)
    link_dir = tmp_path / "links"
    link_dir.mkdir()
    (link_dir / "codex").symlink_to(real_codex)
    env["PATH"] = str(link_dir) + os.pathsep + env["PATH"]
    p = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", repo)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    filesystem = config["permissions"][config["default_permissions"]]["filesystem"]
    resolved_dir = str(install_dir.resolve())
    assert filesystem[resolved_dir] == "read"
    assert str(link_dir.resolve()) not in filesystem
    assert resolved_dir in meta["codex_consult_permissions"]["readable_roots"]
    assert meta["verification"]["sandbox_ok"] is True


def test_codex_ask_mise_shim_launches_real_binary_and_grants_toolchain(environment, repo, tmp_path):
    env, brief = environment
    mise_bin_dir = tmp_path / "mise-bin"
    mise_bin_dir.mkdir()
    mise_data = tmp_path / "mise-data"
    shims_dir = mise_data / "shims"
    shims_dir.mkdir(parents=True)
    real_install_dir = tmp_path / "separate-codex/bin"
    real_install_dir.mkdir(parents=True)
    real_codex = real_install_dir / "codex"
    real_codex.write_text(FAKE_CLI)
    real_codex.chmod(0o755)

    mise_log = tmp_path / "mise-invocations.jsonl"
    fake_mise = mise_bin_dir / "mise"
    fake_mise.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"with open({str(mise_log)!r}, 'a') as fh:\n"
        "    fh.write(json.dumps({'argv0': sys.argv[0], 'args': sys.argv[1:]}) + '\\n')\n"
        "if sys.argv[1:] == ['-C', os.environ['HOME'], 'which', 'codex']:\n"
        f"    print({str(real_codex)!r})\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('unexpected mise invocation: ' + repr(sys.argv) + '\\n')\n"
        "sys.exit(2)\n"
    )
    fake_mise.chmod(0o755)
    (shims_dir / "codex").symlink_to(fake_mise)

    env["MISE_DATA_DIR"] = str(mise_data)
    env["PATH"] = os.pathsep.join([str(shims_dir), str(mise_bin_dir), env["PATH"]])
    p = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", repo)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["verification"]["sandbox_ok"] is True

    mise_calls = [json.loads(line) for line in mise_log.read_text().splitlines()]
    assert mise_calls == [{"argv0": str(fake_mise.resolve()), "args": ["-C", env["HOME"], "which", "codex"]}]

    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    assert called["argv0"] == str(real_codex.resolve())
    args = called["args"]
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    filesystem = config["permissions"][config["default_permissions"]]["filesystem"]
    assert filesystem == dict.fromkeys(
        [":minimal", str(repo), str(mise_data.resolve()), str(mise_bin_dir.resolve()), str(real_install_dir.resolve()),
         *map(str, runner.codex_network_read_roots())],
        "read",
    )
    assert str(shims_dir.resolve()) not in filesystem
    assert set(meta["codex_consult_permissions"]["readable_roots"]) == {
        str(repo), str(mise_data.resolve()), str(mise_bin_dir.resolve()), str(real_install_dir.resolve()),
        *map(str, runner.codex_network_read_roots()),
    }


def test_codex_ask_worktree_grants_git_common_dir(environment, repo, tmp_path):
    env, brief = environment
    wt = tmp_path / "wt"
    git(repo, "worktree", "add", "--detach", str(wt), "HEAD")
    assert (wt / ".git").is_file()

    p = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", wt)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["verification"]["sandbox_ok"] is True
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    filesystem = config["permissions"][config["default_permissions"]]["filesystem"]
    common_dir = str((repo / ".git").resolve())
    assert filesystem[str(wt.resolve())] == "read"
    assert filesystem[common_dir] == "read"
    assert common_dir in meta["codex_consult_permissions"]["readable_roots"]

    # A normal checkout (.git is a directory) does not add a separate .git grant.
    p_main = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", repo)
    assert p_main.returncode == 0, p_main.stdout + p_main.stderr
    args_main = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    cfg_main = tomllib.loads("\n".join(args_main[i + 1] for i, arg in enumerate(args_main) if arg == "-c"))
    assert common_dir not in cfg_main["permissions"][cfg_main["default_permissions"]]["filesystem"]

    # A subdirectory of a linked worktree grants the common dir and the worktree's .git file (not the whole worktree).
    wt_sub = wt / "nested/sub"
    wt_sub.mkdir(parents=True)
    p_wt_sub = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", wt_sub)
    assert p_wt_sub.returncode == 0, p_wt_sub.stdout + p_wt_sub.stderr
    args_wt_sub = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    fs_wt_sub = tomllib.loads("\n".join(args_wt_sub[i + 1] for i, arg in enumerate(args_wt_sub) if arg == "-c"))
    fs_wt_sub = fs_wt_sub["permissions"][fs_wt_sub["default_permissions"]]["filesystem"]
    assert fs_wt_sub[str(wt_sub.resolve())] == "read"
    assert fs_wt_sub[common_dir] == "read"
    assert fs_wt_sub[str((wt / ".git").resolve())] == "read"
    assert str(wt.resolve()) not in fs_wt_sub

    # A subdirectory of a normal checkout grants the common dir without granting the whole repo root.
    repo_sub = repo / "sub"
    repo_sub.mkdir()
    p_sub = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--repo", repo_sub)
    assert p_sub.returncode == 0, p_sub.stdout + p_sub.stderr
    args_sub = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    fs_sub = tomllib.loads("\n".join(args_sub[i + 1] for i, arg in enumerate(args_sub) if arg == "-c"))
    fs_sub = fs_sub["permissions"][fs_sub["default_permissions"]]["filesystem"]
    assert fs_sub[str(repo_sub.resolve())] == "read"
    assert fs_sub[common_dir] == "read"
    assert str(repo.resolve()) not in fs_sub


def test_codex_ask_rejects_glob_paths_before_launch(environment):
    env, brief = environment
    literal = brief.with_name("**")
    literal.mkdir()
    p = invoke(environment, "ask", "--model", "sol", "--brief", brief, "--add-dir", literal)
    assert p.returncode == 1 and "literal path with glob characters" in p.stderr
    assert not Path(env["FAKE_CALLED"]).exists()


@pytest.mark.parametrize("change", [None, "legacy-only", "wrong-profile", "inherit", "root", "other-path",
                                    "write", "network", "approval", "missing-grant", "missing-minimal"])
def test_codex_ask_attests_every_turn(tmp_path, monkeypatch, change):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    repo, extra = [str(tmp_path / name) for name in ("repo", "extra")]
    consult = {"profile": "consult-test", "readable_roots": [repo, extra]}

    def entry(path):
        return {"path": {"type": "path", "path": str(path)}, "access": "read"}

    def make_payload():
        return {
            "model": "m", "effort": "high", "sandbox_policy": {"type": "read-only", "network_access": True},
            "approval_policy": "never", "active_permission_profile": {"id": "consult-test"},
            "permission_profile": {"type": "managed", "network": "enabled", "file_system": {
                "type": "restricted", "entries": [
                    entry(repo), entry(extra),
                    {"path": {"type": "special", "value": {"kind": "minimal"}}, "access": "read"},
                    entry(codex_home / "tmp/arg0-linux/codex-arg0Ba4gXo"),
                ]}},
        }

    payload = make_payload()
    entries = payload["permission_profile"]["file_system"]["entries"]
    if change == "legacy-only":
        del payload["permission_profile"]
    elif change == "wrong-profile":
        payload["active_permission_profile"]["id"] = ":read-only"
    elif change == "inherit":
        payload["active_permission_profile"]["extends"] = ":read-only"
    elif change == "root":
        entries.append({"path": {"type": "special", "value": {"kind": "root"}}, "access": "read"})
    elif change == "other-path":
        entries.append(entry(tmp_path / "codex-arg0ABC123"))
    elif change == "write":
        entries[0]["access"] = "write"
    elif change == "network":
        payload["permission_profile"]["network"] = "restricted"
    elif change == "approval":
        payload["approval_policy"] = "on-request"
    elif change == "missing-grant":
        del entries[1]
    elif change == "missing-minimal":
        del entries[2]
    rollout = tmp_path / "rollout"
    write_records(rollout, [{"type": "turn_context", "payload": p} for p in [make_payload(), payload]])

    verification, _, _ = runner.verify_rollout(rollout, "m", "high", "read-only", True, consult=consult)
    assert verification["sandbox_ok"] is (change is None)


@pytest.mark.parametrize("lane", ["sol", "astra", "audit"])
def test_codex_worker_and_audit_network_and_filesystem_grants(environment, repo, lane):
    env, brief = environment
    if lane == "audit":
        candidate = git(repo, "rev-parse", "HEAD").decode().strip()
        brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")
        lane_args = ["--model", "sol", "--packet", brief, "--candidate", candidate]
    else:
        lane_args = ["--brief", brief]
    p = invoke(environment, lane, "--repo", repo, *lane_args)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    expected_model = runner.WORKER_MODELS[lane][0] if lane in ("sol", "astra") else runner.AUDIT_MODELS["sol"][0]
    expected = ["exec", "--ignore-user-config", "--ignore-rules"]
    assert meta["web"] == ["web_search=live"] and meta["network"] is True
    assert meta["sandbox_policies"][0]["network_access"] is True
    assert "Network: live web search and sandbox network granted." in called["prompt"]
    if lane == "audit":
        profile = meta["codex_consult_permissions"]
        roots = profile["readable_roots"]
        assert {str(run / "tree"), str(run / "packet.md")} <= set(roots)
        assert str(repo) not in roots and str(run) not in roots
        config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
        name = profile["profile"]
        assert config["default_permissions"] == name and config["approval_policy"] == "never"
        assert config["permissions"] == {name: {
            "filesystem": dict.fromkeys([":minimal", *roots], "read"), "network": {"enabled": True}}}
        assert "--strict-config" in args and "-s" not in args and "--add-dir" not in args
        assert args[:4] == expected + ["--strict-config"]
        args = args[args.index("-m"):]
        expected = []
    else:
        assert "codex_consult_permissions" not in meta
    expected += ["-m", expected_model, "-c", f'model_reasoning_effort="{meta["effort"]}"', "-c", 'web_search="live"']
    if lane != "audit":
        expected += ["-s", "workspace-write"]
    expected += ["--disable", "hooks", "--disable", "multi_agent", "--disable", "plugins",
                 "--disable", "apps", "--disable", "goals", "-c", "skills.include_instructions=false"]
    if lane in ("sol", "astra"):
        expected += ["-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                     "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                     "--add-dir", str(run / "child/tmp"), "-c", "sandbox_workspace_write.network_access=true"]
    else:
        expected += ["--skip-git-repo-check"]
    cwd = meta["worktree"] if lane in ("sol", "astra") else str(run / "tree")
    assert args[:len(expected) + 3] == expected + ["-C", cwd, "--output-schema"]
    assert re.fullmatch(r"/dev/fd/\d+", args[-5])
    assert args[-4] == "-o" and re.fullmatch(r"/dev/fd/\d+", args[-3])
    assert args[-2:] == ["--json", "-"]


@pytest.mark.parametrize("flag, network", [("--net", True), ("--no-net", False)])
def test_codex_worker_network_override_keeps_live_search(environment, repo, flag, network):
    env, brief = environment
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief, flag)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    assert meta["network"] is network and meta["web"] == ["web_search=live"]
    assert meta["sandbox_policies"][0]["network_access"] is network
    assert 'web_search="live"' in called["args"]
    assert f"sandbox_workspace_write.network_access={str(network).lower()}" in called["args"]
    assert ("sandbox network disabled by --no-net" in called["prompt"]) is (not network)


@pytest.mark.parametrize("model", ["opus"])
@pytest.mark.parametrize("bwrap", [None, "/bin/false"], ids=["missing", "probe-fails"])
def test_ask_state_isolation_unavailable(environment, model, bwrap, monkeypatch, capsys):
    env, brief = environment
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: bwrap if name == "bwrap" else which(name, **kw))
    assert runner.main(["ask", "--model", model, "--brief", str(brief)]) == 0
    meta = last_run(environment)[1]
    assert meta["ask_state_isolated"] is False
    error = meta.get("ask_state_isolation_error", "")
    assert error and "\n" not in error
    if bwrap is None:
        assert "bwrap" in error
    else:
        assert "probe failed" in error.lower()
    err = capsys.readouterr().err
    warnings = [line for line in err.splitlines() if "ask state isolation" in line]
    assert len(warnings) == 1 and error in warnings[0]
    assert Path(env["FAKE_CALLED"]).is_file()


def test_ask_state_isolation_silent_on_macos(environment, monkeypatch, capsys):
    env, brief = environment
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "darwin")
    assert runner.main(["ask", "--model", "opus", "--brief", str(brief)]) == 0
    meta = last_run(environment)[1]
    assert meta["ask_state_isolated"] is False
    assert meta["ask_state_isolation_error"] == "bwrap unavailable on this platform"
    assert "ask state isolation" not in capsys.readouterr().err


@pytest.mark.parametrize("flag,target_kind", [
    ("--add-dir", "home"),
    ("--repo", "council"),
    ("--add-dir", "default-runs"),
    ("--add-dir", "effective-runs"),
    ("--add-dir", "claude-dir"),
    ("--add-dir", "claude-projects"),
])
def test_ask_state_isolation_rejects_exact_masked_root(environment, flag, target_kind):
    env, brief = environment
    home = Path(env["HOME"])
    targets = {
        "home": home,
        "council": home / ".local/state/council",
        "default-runs": home / ".local/state/agent-runs",
        "effective-runs": Path(env["AGENT_RUN_HOME"]),
        "claude-dir": Path(env["CLAUDE_CONFIG_DIR"]),
        "claude-projects": Path(env["CLAUDE_CONFIG_DIR"]) / "projects",
    }
    target = targets[target_kind]
    target.mkdir(parents=True, exist_ok=True)
    p = invoke(environment, "ask", "--model", "opus", "--brief", brief, flag, target)
    assert p.returncode == 1
    assert "masked state root" in p.stderr and "narrower directory" in p.stderr
    assert not Path(env["FAKE_CALLED"]).exists()
    runs_root = Path(env["AGENT_RUN_HOME"])
    assert not runs_root.exists() or not any(child.name != ".slots" for child in runs_root.iterdir())


def test_claude_ask_allows_repo_equal_home(environment, monkeypatch):
    env, brief = environment
    home = Path(env["HOME"]).resolve()
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "/usr/bin/bwrap" if name == "bwrap" else which(name, **kw))
    monkeypatch.setattr(runner, "_run_setup_probe", lambda *a, **kw: None)

    captured = {}
    real_execute = runner.execute

    def fake_execute(command, launch_cwd, run, meta, deadline, interrupted, **kw):
        sep = command.index("--")
        captured["bwrap"] = command[:sep]
        captured["claude"] = command[sep + 1:]
        private_projects = run.path / "child" / "claude-projects"
        sim_cfg = run.path / "sim-claude"
        sim_cfg.mkdir()
        (sim_cfg / "projects").symlink_to(private_projects)
        monkeypatch.setitem(env, "CLAUDE_CONFIG_DIR", str(sim_cfg))
        return real_execute(captured["claude"], Path(command[sep - 1]), run, meta, deadline, interrupted, **kw)

    monkeypatch.setattr(runner, "execute", fake_execute)
    assert runner.main(["ask", "--model", "opus", "--repo", str(home), "--brief", str(brief)]) == 0
    _, meta = last_run(environment)
    assert meta["ask_state_isolated"] is True
    bw = captured["bwrap"]
    ro_try = [(bw[i + 1], bw[i + 2]) for i, a in enumerate(bw) if a == "--ro-bind-try"]
    assert (str(home), str(home)) not in ro_try
    assert bw[bw.index("--chdir") + 1] == str(home)


def test_ask_state_sandbox_mounts_and_resolved_add_dirs(environment, monkeypatch):
    assert not hasattr(runner, "_claude_install_tree")
    env, brief = environment
    home = Path(env["HOME"])
    # Place council outside $HOME via symlink to verify out-of-home council masking too.
    external_council = brief.parent / "external-council"
    real_extra = external_council / "round/seat-a"
    real_extra.mkdir(parents=True)
    (home / ".local/state").mkdir(parents=True)
    (home / ".local/state/council").symlink_to(external_council)
    alias_extra = brief.parent / "seat-link"
    alias_extra.symlink_to(real_extra)

    # Create auth/config files, mise dirs/exe, and a native-style claude install under $HOME.
    claude_dir = Path(env["CLAUDE_CONFIG_DIR"])
    claude_dir.mkdir(parents=True, exist_ok=True)
    home_claude_json = home / ".claude.json"
    home_claude_json.write_text('{"from": "home"}\n')
    cfg_claude_json = claude_dir / ".claude.json"
    cfg_claude_json.write_text('{"from": "config"}\n')
    cfg_creds = claude_dir / ".credentials.json"
    cfg_creds.write_text(json.dumps({"claudeAiOauth": {"expiresAt": int((time.time() + 86400) * 1000)}}) + "\n")
    cfg_settings = claude_dir / "settings.json"
    cfg_settings.write_text("{}\n")
    mise_data = home / ".local/share/mise"
    mise_data.mkdir(parents=True)
    mise_config = home / ".config/mise"
    mise_config.mkdir(parents=True)
    env["MISE_DATA_DIR"] = str(mise_data)

    native_versions = home / ".local/share/claude/versions"
    native_versions.mkdir(parents=True)
    native_claude = native_versions / "2.1.319"
    native_claude.write_text(FAKE_CLI)
    native_claude.chmod(0o755)
    local_bin = home / ".local/bin"
    local_bin.mkdir(parents=True)
    claude_link = local_bin / "claude"
    claude_link.symlink_to(native_claude)
    mise_exe = local_bin / "mise"
    mise_exe.write_text("#!/bin/sh\nexit 0\n")
    mise_exe.chmod(0o755)
    (local_bin / "other-tool").write_text("#!/bin/sh\n")
    env["PATH"] = str(local_bin) + os.pathsep + env["PATH"]

    # Create ungranted session stores under $HOME that must NOT appear as per-store mounts.
    for store in (home / ".codex/archived_sessions/x", home / ".claude/file-history/x", home / ".local/state/omp-audit/x"):
        store.parent.mkdir(parents=True, exist_ok=True)
        store.write_text("secret")

    # Seed a stale transcript in CLAUDE_CONFIG_DIR/projects to prove verify_claude ignores it when isolated.
    stale_key = re.sub(r"[^A-Za-z0-9]", "-", str(brief.parent.resolve()))
    stale_dir = claude_dir / "projects" / stale_key
    stale_dir.mkdir(parents=True)
    (stale_dir / "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl").write_text("not-json\n")

    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "/usr/bin/bwrap" if name == "bwrap" else which(name, **kw))
    monkeypatch.setattr(runner, "_run_setup_probe", lambda *a, **kw: None)

    captured = {}
    real_execute = runner.execute

    def fake_execute(command, launch_cwd, run, meta, deadline, interrupted, **kw):
        sep = command.index("--")
        captured["bwrap"] = command[:sep]
        captured["claude"] = command[sep + 1:]
        captured["launch_cwd"] = launch_cwd
        # Simulate the bind mount of private claude-projects by pointing CLAUDE_CONFIG_DIR/projects at run/child/claude-projects.
        private_projects = run.path / "child" / "claude-projects"
        sim_cfg = run.path / "sim-claude"
        sim_cfg.mkdir()
        (sim_cfg / "projects").symlink_to(private_projects)
        monkeypatch.setitem(env, "CLAUDE_CONFIG_DIR", str(sim_cfg))
        return real_execute(captured["claude"], Path(command[sep - 1]), run, meta, deadline, interrupted, **kw)

    monkeypatch.setattr(runner, "execute", fake_execute)
    tmp_grant = "/tmp/agent-run-test-grant"
    assert runner.main(["ask", "--model", "opus", "--repo", str(brief.parent), "--brief", str(brief),
                        "--add-dir", str(alias_extra), "--add-dir", str(real_extra),
                        "--add-dir", tmp_grant]) == 0
    run, meta = last_run(environment)
    assert meta["ask_state_isolated"] is True
    assert "ask_state_isolation_error" not in meta
    assert captured["launch_cwd"] == "/"
    assert captured["claude"][0] == str(native_claude.resolve())

    # Symlinked and real spellings resolved once and deduplicated in Claude CLI args and bwrap mounts.
    claude_add_dirs = [captured["claude"][i + 1] for i, arg in enumerate(captured["claude"]) if arg == "--add-dir"]
    assert claude_add_dirs.count(str(real_extra.resolve())) == 1
    assert str(alias_extra) not in claude_add_dirs

    bw = captured["bwrap"]
    def pairs(flag):
        return [bw[i + 1] for i, a in enumerate(bw) if a == flag]
    def triples(flag):
        return [(bw[i + 1], bw[i + 2]) for i, a in enumerate(bw) if a == flag]

    tmpfs = pairs("--tmpfs")
    remount_ro = pairs("--remount-ro")
    ro_binds = triples("--ro-bind")
    ro_try = triples("--ro-bind-try")
    rw_binds = triples("--bind")
    symlinks = triples("--symlink")
    setenvs = triples("--setenv")

    # Allowlist: empty writable tmpfs over $HOME, /tmp, and out-of-home CLAUDE_CONFIG_DIR;
    # out-of-home AGENT_RUN_HOME and council masked with read-only tmpfs.
    assert set(tmpfs) == {
        str(home.resolve()),
        str(Path("/tmp").resolve()),
        str(claude_dir.resolve()),
        str(Path(env["AGENT_RUN_HOME"]).resolve()),
        str(external_council.resolve()),
    }
    assert ("TMPDIR", str(Path("/tmp").resolve())) in setenvs
    assert set(remount_ro) == {
        str(Path(env["AGENT_RUN_HOME"]).resolve()),
        str(external_council.resolve()),
    }
    assert (str(real_extra.resolve()), str(real_extra.resolve())) in ro_try
    assert (tmp_grant, tmp_grant) in ro_try
    # The mask over the external council root must precede the bind of the seat inside it.
    assert bw.index(str(external_council.resolve())) < bw.index(str(real_extra.resolve()))
    assert bw.index("--ro-bind-try") < bw.index("--remount-ro")

    # Auth copies live in run/child/claude-auth (bound rw) and are symlinked from .claude.json;
    # .credentials.json is bound read-only; only the single Claude and mise executable files are bound.
    auth_dir = (run / "child" / "claude-auth").resolve()
    assert (str(auth_dir), str(auth_dir)) in rw_binds
    assert (str(auth_dir / "claude-0.json"), str(home_claude_json.resolve())) in symlinks
    assert (str(auth_dir / "claude-1.json"), str(cfg_claude_json.resolve())) in symlinks
    assert (auth_dir / "claude-0.json").read_text() == '{"from": "home"}\n'
    assert (auth_dir / "claude-1.json").read_text() == '{"from": "config"}\n'
    assert (str(home_claude_json.resolve()), str(home_claude_json.resolve())) not in rw_binds
    assert (str(cfg_creds.resolve()), str(cfg_creds.resolve())) in ro_binds
    assert (str(cfg_creds.resolve()), str(cfg_creds.resolve())) not in rw_binds
    assert (str(cfg_settings.resolve()), str(cfg_settings.resolve())) in ro_binds
    assert (str(mise_data.resolve()), str(mise_data.resolve())) in ro_binds
    assert (str(mise_config.resolve()), str(mise_config.resolve())) in ro_binds
    assert (str(native_claude.resolve()), str(native_claude.resolve())) in ro_binds
    assert (str(native_versions.resolve()), str(native_versions.resolve())) not in ro_binds
    assert (str(mise_exe.resolve()), str(mise_exe.resolve())) in ro_binds
    assert (str(local_bin.resolve()), str(local_bin.resolve())) not in ro_binds
    assert (str(native_claude.resolve()), str(claude_link)) not in symlinks
    assert (str((run / "child" / "claude-projects").resolve()),
            str((claude_dir / "projects").resolve())) in rw_binds

    transcript = Path(meta["child"]["transcript_path"])
    assert transcript.is_file() and transcript.is_relative_to(run / "child" / "claude-projects")
    assert meta["child"]["transcript_verified"] is True


@pytest.mark.parametrize("case,expected_substr", [
    ("expiring-soon", "credentials expire before the ask deadline"),
    ("already-expired", "credentials expire before the ask deadline"),
    ("missing-file", "credentials unreadable"),
    ("missing-field", "expiresAt"),
    ("bad-json", "credentials unreadable"),
])
def test_claude_ask_expiring_or_unreadable_credentials_skip_isolation(environment, monkeypatch, capsys, case, expected_substr):
    env, brief = environment
    creds = Path(env["CLAUDE_CONFIG_DIR"]) / ".credentials.json"
    if case == "expiring-soon":
        # Default ask timeout is 1800s; 1800 + 60s is inside the 15-minute margin.
        creds.write_text(json.dumps({"claudeAiOauth": {"expiresAt": int((time.time() + 1860) * 1000)}}) + "\n")
    elif case == "already-expired":
        creds.write_text(json.dumps({"claudeAiOauth": {"expiresAt": int((time.time() - 60) * 1000)}}) + "\n")
    elif case == "missing-file":
        creds.unlink()
    elif case == "missing-field":
        creds.write_text("{}\n")
    elif case == "bad-json":
        creds.write_text("not-json\n")

    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "/usr/bin/bwrap" if name == "bwrap" else which(name, **kw))
    monkeypatch.setattr(runner, "_run_setup_probe", lambda *a, **kw: pytest.fail("probe must not run when credentials fail"))

    assert runner.main(["ask", "--model", "opus", "--brief", str(brief)]) == 0
    _, meta = last_run(environment)
    assert meta["ask_state_isolated"] is False
    error = meta.get("ask_state_isolation_error", "")
    assert expected_substr in error and "\n" not in error
    err = capsys.readouterr().err
    assert expected_substr in err


def test_ask_shims_only_path_launches_real_claude_and_codex(environment, repo, tmp_path, monkeypatch):
    env, brief = environment
    home = Path(env["HOME"])
    mise_data = home / ".local/share/mise"
    shims_dir = mise_data / "shims"
    shims_dir.mkdir(parents=True)
    mise_config = home / ".config/mise"
    mise_config.mkdir(parents=True)
    mise_bin_dir = home / ".local/bin"
    mise_bin_dir.mkdir(parents=True)

    real_claude_dir = home / ".local/share/claude/versions"
    real_claude_dir.mkdir(parents=True)
    real_claude = real_claude_dir / "2.1.319"
    real_claude.write_text(FAKE_CLI)
    real_claude.chmod(0o755)

    real_codex_dir = tmp_path / "real-codex/bin"
    real_codex_dir.mkdir(parents=True)
    real_codex = real_codex_dir / "codex"
    real_codex.write_text(FAKE_CLI)
    real_codex.chmod(0o755)

    fake_mise = mise_bin_dir / "mise"
    fake_mise.write_text(
        f"#!{sys.executable}\n"
        "import os, sys\n"
        f"targets = {{'claude': {str(real_claude)!r}, 'codex': {str(real_codex)!r}}}\n"
        "if len(sys.argv) == 5 and sys.argv[1:4] == ['-C', os.environ['HOME'], 'which'] and sys.argv[4] in targets:\n"
        "    print(targets[sys.argv[4]])\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n"
    )
    fake_mise.chmod(0o755)
    (shims_dir / "claude").symlink_to(fake_mise)
    (shims_dir / "codex").symlink_to(fake_mise)

    # Shims-only PATH: neither mise_bin_dir nor real install dirs are on PATH.
    env["PATH"] = os.pathsep.join([str(shims_dir), "/usr/bin", "/bin"])

    # 1. Codex ask resolves and launches the real Codex executable and grants mise config/data/bin.
    p_codex = invoke(environment, "ask", "--model", "sol", "--ignore-quota", "--repo", repo, "--brief", brief)
    assert p_codex.returncode == 0, p_codex.stdout + p_codex.stderr
    called_codex = json.loads(Path(env["FAKE_CALLED"]).read_text())
    assert called_codex["argv0"] == str(real_codex.resolve())
    args = called_codex["args"]
    fs = tomllib.loads("\n".join(args[i + 1] for i, a in enumerate(args) if a == "-c"))
    fs = fs["permissions"][fs["default_permissions"]]["filesystem"]
    assert str(mise_data.resolve()) in fs
    assert str(mise_config.resolve()) in fs
    assert str(mise_bin_dir.resolve()) in fs
    assert str(real_codex_dir.resolve()) in fs

    # 2. Claude ask resolves and launches the real Claude executable and binds only the files needed.
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "/usr/bin/bwrap" if name == "bwrap" else which(name, **kw))
    monkeypatch.setattr(runner, "_run_setup_probe", lambda *a, **kw: None)
    captured = {}
    real_execute = runner.execute

    def fake_execute(command, launch_cwd, run, meta, deadline, interrupted, **kw):
        sep = command.index("--")
        captured["bwrap"] = command[:sep]
        captured["claude"] = command[sep + 1:]
        private_projects = run.path / "child" / "claude-projects"
        sim_cfg = run.path / "sim-claude"
        sim_cfg.mkdir()
        (sim_cfg / "projects").symlink_to(private_projects)
        monkeypatch.setitem(env, "CLAUDE_CONFIG_DIR", str(sim_cfg))
        return real_execute(captured["claude"], Path(command[sep - 1]), run, meta, deadline, interrupted, **kw)

    monkeypatch.setattr(runner, "execute", fake_execute)
    assert runner.main(["ask", "--model", "opus", "--ignore-quota", "--repo", str(repo), "--brief", str(brief)]) == 0
    called_claude = json.loads(Path(env["FAKE_CALLED"]).read_text())
    assert called_claude["argv0"] == str(real_claude.resolve())
    bw = captured["bwrap"]
    ro_binds = [(bw[i + 1], bw[i + 2]) for i, a in enumerate(bw) if a == "--ro-bind"]
    assert (str(real_claude.resolve()), str(real_claude.resolve())) in ro_binds
    assert (str(fake_mise.resolve()), str(fake_mise.resolve())) in ro_binds
    assert (str(mise_bin_dir.resolve()), str(mise_bin_dir.resolve())) not in ro_binds
    assert (str(mise_config.resolve()), str(mise_config.resolve())) in ro_binds
    assert (str(mise_data.resolve()), str(mise_data.resolve())) in ro_binds


def test_ask_mise_directory_xdg_precedence(tmp_path, repo, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Isolate from how codex is installed on the host (e.g. a mise shim that would invoke mise with fake HOME).
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    stub_codex = stub_bin / "codex"
    stub_codex.write_text("#!/bin/sh\nexit 0\n")
    stub_codex.chmod(0o755)
    monkeypatch.setenv("PATH", str(stub_bin) + os.pathsep + os.environ.get("PATH", ""))
    for key in ("MISE_DATA_DIR", "MISE_CONFIG_DIR", "XDG_DATA_HOME", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(key, raising=False)

    # 1. Default falls back to ~/.local/share/mise and ~/.config/mise.
    assert runner._mise_data_dir() == (home / ".local/share/mise").resolve()
    assert runner._mise_config_dir() == (home / ".config/mise").resolve()

    # 2. XDG_* overrides defaults.
    xdg_data = tmp_path / "xdg-data"
    xdg_cfg = tmp_path / "xdg-cfg"
    (xdg_data / "mise").mkdir(parents=True)
    (xdg_cfg / "mise").mkdir(parents=True)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    assert runner._mise_data_dir() == (xdg_data / "mise").resolve()
    assert runner._mise_config_dir() == (xdg_cfg / "mise").resolve()
    _, _, perms = runner.codex_consult_args(repo, [])
    assert str((xdg_data / "mise").resolve()) in perms["readable_roots"]
    assert str((xdg_cfg / "mise").resolve()) in perms["readable_roots"]

    # 3. Empty MISE_* still falls back to XDG_*.
    monkeypatch.setenv("MISE_DATA_DIR", "")
    monkeypatch.setenv("MISE_CONFIG_DIR", "")
    assert runner._mise_data_dir() == (xdg_data / "mise").resolve()
    assert runner._mise_config_dir() == (xdg_cfg / "mise").resolve()

    # 4. Non-empty MISE_* takes precedence over XDG_*.
    mise_data = tmp_path / "explicit-mise-data"
    mise_cfg = tmp_path / "explicit-mise-cfg"
    mise_data.mkdir()
    mise_cfg.mkdir()
    monkeypatch.setenv("MISE_DATA_DIR", str(mise_data))
    monkeypatch.setenv("MISE_CONFIG_DIR", str(mise_cfg))
    assert runner._mise_data_dir() == mise_data.resolve()
    assert runner._mise_config_dir() == mise_cfg.resolve()
    _, _, perms2 = runner.codex_consult_args(repo, [])
    assert str(mise_data.resolve()) in perms2["readable_roots"]
    assert str(mise_cfg.resolve()) in perms2["readable_roots"]
    assert str((xdg_data / "mise").resolve()) not in perms2["readable_roots"]
    assert str((xdg_cfg / "mise").resolve()) not in perms2["readable_roots"]


@pytest.mark.parametrize("model,tool", [("sol", "codex"), ("opus", "claude")])
def test_ask_mise_tool_lookup_timeout_yields_clean_error(environment, repo, tmp_path, monkeypatch, capsys, model, tool):
    env, brief = environment
    shims_dir = tmp_path / "shims"
    shims_dir.mkdir()
    mise_bin = tmp_path / "mise"
    mise_bin.write_text("#!/bin/sh\nexit 0\n")
    mise_bin.chmod(0o755)
    (shims_dir / tool).symlink_to(mise_bin)
    env["PATH"] = str(shims_dir) + os.pathsep + env["PATH"]
    monkeypatch.setattr(runner.os, "environ", env)

    real_run = runner.subprocess.run

    def timeout_mise(cmd, *a, **kw):
        if cmd and Path(cmd[0]).name == "mise" and "which" in cmd:
            raise subprocess.TimeoutExpired(cmd, 10)
        return real_run(cmd, *a, **kw)

    monkeypatch.setattr(runner.subprocess, "run", timeout_mise)
    rc = runner.main(["ask", "--model", model, "--ignore-quota", "--repo", str(repo), "--brief", str(brief)])
    assert rc == 1
    err = capsys.readouterr().err
    assert f"agent-run: timed out resolving {tool} via mise" in err
    assert "Traceback" not in err
    assert not Path(env["FAKE_CALLED"]).exists()


def test_ask_help_documents_add_dir_bounds(environment):
    p = invoke(environment, "ask", "--help")
    assert p.returncode == 0
    text = " ".join(p.stdout.split())
    assert "extra readable directory (repeatable)" in text
    assert "Claude and Codex consults read only --repo, --add-dir and the brief" in text
    assert "unmasked home" in text and "recorded in the receipt" in text
    assert "Neon consults also see the brief's whole folder" in text
    assert "Codex rejects glob characters" in text
    assert "Claude rejects council and agent-run state roots and ~/.claude" in text


def test_codex_failure_message_survives(environment):
    env, brief = environment
    env["FAKE_MODE"] = "turn-failed"
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 1
    _, meta = last_run(environment)
    assert "invalid_json_schema: provider detail" in meta["error"]


@pytest.mark.parametrize("holder", [False, True])
def test_abandoned_lock_and_gc(repo, environment, holder):
    env, brief = environment
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    meta.update(state="running", ended_at=None, pid=None, pgid=None)
    runner.atomic_json(run / "meta.json", meta)
    with (run / "runner.lock").open("a+") as lock:
        if holder:
            runner.fcntl.flock(lock, runner.fcntl.LOCK_EX)
        shown = invoke(environment, "show", meta["run"], "--json")
        assert json.loads(shown.stdout)["meta"]["state"] == ("running" if holder else "abandoned")
        gc = invoke(environment, "gc", meta["run"])
        assert gc.returncode == (1 if holder else 0)
    assert Path(meta["worktree"]).exists() == holder


def test_gc_prunes_audit_copy(repo, environment):
    _, brief = environment
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: the served model is untrusted\n")
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", candidate)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert invoke(environment, "gc", meta["run"]).returncode == 0
    assert not (run / "tree").exists()
    assert (run / "result.json").exists()


def test_audit_resolves_a_short_candidate_bound_by_the_packet(repo, environment):
    _, brief = environment
    full = git(repo, "rev-parse", "HEAD").decode().strip()
    brief.write_text(f"Audited-Range: {full}..{full}\nThreat-Model:   the served model is untrusted  \n")  # padding is fine
    short = full[:next(n for n in range(7, 41) if any(c in "abcdef" for c in full[:n]))]  # holds a letter
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", short.upper())
    assert p.returncode == 0, p.stdout + p.stderr
    assert last_run(environment)[1]["base"] == full
    runs = len(list(Path(environment[0]["AGENT_RUN_HOME"]).glob("*-audit-*")))
    brief.write_bytes(f"Audited-Range: {full}..{full}\n\xff\n".encode("latin-1"))
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", full)
    assert p.returncode == 1 and "not valid UTF-8" in p.stderr
    brief.write_text(f"Audited-Range: {full}..{full[:9]}\n")
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", full[:9])
    assert p.returncode == 1 and f"Audited-Range: <full base id>..{full}" in p.stderr
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", "HEAD")
    assert p.returncode == 1 and "not a ref that can move" in p.stderr
    git(repo, "commit", "-q", "--allow-empty", "-m", "second")
    git(repo, "branch", "deadbee", full)  # a hex-named branch is a ref, not an object id
    brief.write_text(f"Audited-Range: {full}..{full}\nThreat-Model: the served model is untrusted\n")
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", "deadbee")
    assert p.returncode == 1 and "exactly one commit object" in p.stderr
    git(repo, "tag", "-a", "-m", "t", "v1", full)
    tag = git(repo, "rev-parse", "v1").decode().strip()
    p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", tag)
    assert p.returncode == 1 and "exactly one commit object" in p.stderr
    for packet in (f"Audited-Range: {full}..{full}\n", f"Audited-Range: {full}..{full}\nThreat-Model: \n",
                   f"Audited-Range: {full}..{full}\nThreat-Model: a\nThreat-Model: b\n",
                   f"Audited-Range: {full}..{full}\nThreat-Model: a\nThreat-Model:\n"):
        brief.write_text(packet)
        p = invoke(environment, "audit", "--packet", brief, "--repo", repo, "--candidate", full)
        assert p.returncode == 1 and "exactly one non-empty line starting Threat-Model:" in p.stderr
    assert len(list(Path(environment[0]["AGENT_RUN_HOME"]).glob("*-audit-*"))) == runs  # refused before any receipt


def test_setup_baseline_and_new_ignored_files(repo, environment):
    env, brief = environment
    (repo / ".gitignore").write_text("*.ignored\n")
    git(repo, "add", ".gitignore")
    git(repo, "commit", "-qm", "ignore fixture")
    env["FAKE_MODE"] = "edit"
    p = invoke(environment, "sol", "--brief", brief, "--repo", repo,
               "--setup", "printf setup > setup.txt; printf baseline > setup.ignored")
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert b"setup.txt" in (run / "result.patch").read_bytes()
    assert meta["setup_changed_paths"] == ["setup.txt"]
    assert meta["ignored_new_files"] == ["worker.ignored"]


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


def test_real_local_bwrap_isolation(repo, environment, tmp_path, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    env, _ = environment
    home = tmp_path / "home"
    agent = home / ".omp/profiles/local/agent"
    agent.mkdir(parents=True)
    (agent / "config.yml").write_text("profile: local\n")
    (home / ".omp/agent").mkdir()
    (home / ".omp/agent/config.yml").write_text("profile: default\n")
    (agent / "skills").symlink_to(home / ".omp/agent")
    monkeypatch.setenv("HOME", str(home))
    worktree = Path(env["AGENT_RUN_WORKTREE_ROOT"]) / "sandbox"
    worktree.parent.mkdir()
    git(repo, "worktree", "add", "--detach", str(worktree), "HEAD")
    run = Path(env["AGENT_RUN_HOME"]) / "sandbox"
    run.mkdir(parents=True)
    # Run and worktree paths can also be given through a symlinked parent.
    linked = tmp_path / "linked"
    linked.symlink_to(tmp_path)
    command = runner.local_sandbox(*(linked / p.relative_to(tmp_path) for p in (worktree, run)))
    def git_snapshot():
        return {
            "head": git(repo, "rev-parse", "HEAD"),
            "refs": git(repo, "for-each-ref", "--format=%(refname) %(objectname)"),
            "caller_index": (repo / ".git/index").read_bytes(),
            "worktree_index": Path(git(worktree, "rev-parse", "--git-path", "index").decode().strip()).read_bytes()}
    before = git_snapshot()
    profile_before = runner.profile_snapshot()
    fake = run / "child.py"
    fake.write_text(
        "import pathlib, subprocess, sys\n"
        f"assert not pathlib.Path({str(repo)!r}).exists()  # neither the caller checkout nor its git dir\n"
        "assert subprocess.run(['git', 'rev-parse', '--git-dir'], capture_output=True).returncode != 0\n"
        f"denied = [pathlib.Path({str(repo)!r}) / 'keep.txt', pathlib.Path({str(agent)!r}) / 'config.yml',\n"
        f"          pathlib.Path({str(home)!r}) / '.omp/agent/config.yml']\n"
        "for path in denied:\n"
        " try: path.write_text('bad')\n"
        " except OSError: pass\n"
        " else: sys.exit('wrote ' + str(path))\n"
        f"pathlib.Path({str(agent)!r}, 'agent.db').write_text('state')\n"
        "pathlib.Path('new.txt').write_text('good')\n"
        "assert subprocess.run(['git', 'add', 'new.txt'], capture_output=True).returncode != 0\n")
    probe = subprocess.run(command + ["true"], capture_output=True, text=True)
    if probe.returncode:
        pytest.fail("real bwrap probe failed: " + probe.stderr)
    child = subprocess.run(command + [sys.executable, str(fake)], cwd=worktree, env=runner.child_env(env),
                           capture_output=True, text=True)
    assert child.returncode == 0, child.stderr
    assert (worktree / "new.txt").read_text() == "good"
    assert not (agent / "agent.db").exists()  # Runtime profile writes are private.
    assert git_snapshot() == before
    assert runner.profile_snapshot() == profile_before
    (agent / "skills").unlink()
    (agent / "skills").symlink_to(tmp_path)
    assert runner.profile_snapshot() != profile_before


@pytest.mark.parametrize("bad", ["missing", "empty", "wrong-model", "task", None])
def test_local_transcript_model_tools_and_sandbox(tmp_path, bad):
    run = tmp_path
    model = "local-model"
    result = {"paths": [], "checks_run": [], "summary": "ok", "blockers": []}
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": json.dumps(result)}], "stopReason": "stop"}
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message)}]
    if bad == "wrong-model":
        records.insert(0, {"type": "message", "message": dict(message, model="wrong")})
    elif bad == "task":
        records.insert(0, {"type": "message", "message": dict(message, content=[{"type": "toolCall", "name": "task"}])})
    elif bad == "empty":
        records = []
    if bad != "missing":
        write_records(run / "child/sessions/time_session.jsonl", records)
    write_records(run / "events.jsonl", [{"type": "session", "id": "session"},
                                       {"type": "message_end", "message": message}])
    meta = {"model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,edit,write,grep,glob"],
            "child": {"transcript_path": None}}
    verification = runner.verify_local(run, meta)
    assert bool(verification["issues"]) == (bad is not None)
    assert verification["effort_ok"] == (bad not in {"missing", "empty"})
    assert verification["sandbox_ok"] is True


@pytest.mark.parametrize("shape", ["fenced", "raw-after-prose"])
def test_verify_local_extracts_the_json_that_ends_the_reply(tmp_path, shape):
    run = tmp_path / "run"
    model = "Qwen4-35B-A3B"
    result = {"paths": ["calc.py"], "checks_run": [], "summary": "fixed {not json", "blockers": []}
    text = (f"Fix applied.\n\n```json\n{json.dumps(result)}\n```" if shape == "fenced" else
            f"\n\nChecked:\n{{braces in prose}}\n- ok\n\n{json.dumps(result)}\n")
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": text}], "stopReason": "stop"}
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message)},
    ]
    write_records(run / "child/sessions/time_session.jsonl", records)
    write_records(run / "events.jsonl", [{"type": "session", "id": "session"},
                                       {"type": "message_end", "message": message}])
    meta = {"model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,edit,write,grep,glob"],
            "child": {"transcript_path": None}}
    verification = runner.verify_local(run, meta)
    assert verification["issues"] == []
    assert verification["model_ok"] is True
    assert verification["effort_ok"] is True
    assert verification["tools_ok"] is True
    assert json.loads((run / "result.json").read_text()) == result


def test_long_full_council_run_name(environment):
    _, brief = environment
    name = "2026-11-08-" + "long-council-" * 4 + "astra-r10-bounce"
    p = invoke(environment, "ask", "--model", "luna", "--name", name, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr


@pytest.mark.parametrize("terminal", ["ok", "blockers", "failed", "timeout", "cancelled"])
def test_local_profile_integrity_preserves_failure_states(repo, environment, monkeypatch, terminal):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])
    snapshots = iter([{"local_profile_inputs": "before"}, {"local_profile_inputs": "after"}])
    monkeypatch.setattr(runner, "profile_snapshot", lambda: next(snapshots))
    monkeypatch.setattr(runner, "verify_local", lambda *args, **kw: dict(
        model_ok=True, effort_ok=True, sandbox_ok=True, issues=[]))

    def finish(command, cwd, run, *args, **kwargs):
        runner.atomic_json(run / "result.json", {"paths": [], "checks_run": [], "summary": "ok",
                                               "blockers": ["blocked"] if terminal == "blockers" else []})
        return (1 if terminal == "failed" else 0), (terminal if terminal in {"timeout", "cancelled", "failed"} else None)

    monkeypatch.setattr(runner, "execute", finish)
    assert runner.main(["local", "--repo", str(repo), "--brief", str(brief)]) == 1
    _, meta = last_run(environment)
    # Profile integrity failure is an integrity issue: overrides timeout and every non-cancelled state; cancelled still wins.
    assert meta["state"] == ("cancelled" if terminal == "cancelled" else "unverified")
    assert any("profile integrity" in issue for issue in meta["verification"]["issues"])


@pytest.mark.parametrize("missing", [True, False])
def test_local_never_falls_back_without_bwrap(tmp_path, monkeypatch, missing):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(runner.shutil, "which", lambda *_, **__: None if missing else "/fake/bwrap")
    monkeypatch.setattr(runner, "git", lambda *args: str(tmp_path / "worktree" / ".git").encode())
    monkeypatch.setattr(runner.subprocess, "Popen",
                        lambda *args, **kwargs: _FakeProbePopen(1, b"probe denied"))
    (tmp_path / "run").mkdir()
    with pytest.raises(RuntimeError, match="refusing unsandboxed"):
        runner.local_sandbox(tmp_path / "worktree", tmp_path / "run")


@pytest.mark.parametrize("nested", [
    {"type": "array", "items": {"type": "object", "properties": {}}},
    {"anyOf": [{"type": "null"}, {"type": "object", "properties": {}}]},
    {"type": "object", "additionalProperties": False, "required": [], "properties": {"x": {"type": "string"}}},
])
def test_strict_schema_checks_recursive_objects(nested):
    with pytest.raises(ValueError, match="strict schema"):
        runner.strict_schema(nested)


@pytest.mark.parametrize("kind", ["mcp_tool_call", "mcp_tool_call_begin"])
def test_mcp_record_types_are_prohibited(tmp_path, kind):
    path = tmp_path / "rollout"
    write_records(path, [
        {"type": "turn_context", "payload": {"model": "m", "effort": "high",
         "sandbox_policy": {"type": "read-only"}}},
        {"type": "event_msg" if kind.endswith("begin") else "response_item", "payload": {"type": kind}}])
    verification, _, _ = runner.verify_rollout(path, "m", "high", "read-only", False)
    assert verification["mcp_calls"] > 0


def claude_attestation_fixture(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    run = tmp_path / "run"
    run.mkdir()
    model = "claude-opus-5-5"
    records = [
        {"type": "api-request", "params": {"model": model, "output_config": {"effort": "high"}}},
        {"type": "attachment", "attachment": {"type": "prompt_snapshot", "tools": [
            {"name": "Read", "schema": {}}, {"name": "StructuredOutput", "schema": {}},
            {"name": "WebSearch"}, {"name": "WebFetch"}]}},
        {"type": "assistant", "message": {"model": model, "content": [{"type": "tool_use", "name": "Read"}]}}]
    transcript = tmp_path / "claude/projects/test/session.jsonl"
    (run / "events.jsonl").write_text(json.dumps({
        "is_error": False, "session_id": "session", "structured_output": {}}))
    return run, transcript, records, {"model": model, "effort": "high", "child": {}, "schema": True}


@pytest.mark.parametrize("bad", [None, "missing-effort", "later-effort", "missing-request",
                               "request-model", "missing-snapshot", "malformed-snapshot", "missing-fetch", "Bash", "mcp__x"])
def test_r2_claude_attestations(tmp_path, monkeypatch, bad):
    run, transcript, records, meta = claude_attestation_fixture(tmp_path, monkeypatch)
    if bad == "missing-effort":
        records[0]["params"].pop("output_config")
    elif bad == "later-effort":
        records.append({"type": "api-request", "params": {
            "model": meta["model"], "output_config": {"effort": "low"}}})
    elif bad == "request-model":
        records[0]["params"]["model"] = "wrong"
    elif bad == "missing-request":
        records.pop(0)
    elif bad == "missing-snapshot":
        records.pop(1)
    elif bad == "missing-fetch":
        records[1]["attachment"]["tools"].pop()
    elif bad == "malformed-snapshot":
        records[1]["attachment"]["tools"] = None
    elif bad in {"Bash", "mcp__x"}:
        records[1]["attachment"]["tools"].append({"name": bad})
    # Claude emits a startup system-prompt snapshot before the snapshot that
    # actually declares tools. It is not itself tool-offer evidence.
    records.insert(0, {"type": "attachment", "attachment": {
        "type": "prompt_snapshot", "systemPrompt": [], "contextRendering": "announced"}})
    write_records(transcript, records)
    verification = runner.verify_claude(run, meta, tmp_path)
    assert all(verification[k] is True for k in ("model_ok", "effort_ok", "sandbox_ok")) == (bad is None)
    assert bool(verification["issues"]) == (bad is not None)
    assert verification["sandbox_evidence"] == "transcript-tools"


@pytest.mark.parametrize("bad", [None, "later-thinking", "missing-thinking", "fallback", "model-change",
                               "missing-model-change", "unwrapped"])
def test_r2_local_attestations(tmp_path, bad):
    message = {"role": "assistant", "provider": "vllm", "model": "local",
               "content": [{"type": "text", "text": "{}"}], "stopReason": "stop"}
    records = [
        {"type": "model_change", "model": "vllm/local", "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": message}]
    if bad == "later-thinking":
        records.append({"type": "thinking_level_change", "thinkingLevel": "low"})
    elif bad == "missing-thinking":
        records.pop(1)
    elif bad == "fallback":
        records[0]["resolvedModelIsFallback"] = True
    elif bad == "model-change":
        records[0]["model"] = "vllm/wrong"
    elif bad == "missing-model-change":
        records.pop(0)
    write_records(tmp_path / "child/sessions/time_session.jsonl", records)
    write_records(tmp_path / "events.jsonl", [
        {"type": "session", "id": "session"}, {"type": "message_end", "message": message}])
    meta = {"model": "local", "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,edit,write,grep,glob"],
            "child": {"transcript_path": None}}
    if bad == "unwrapped":
        meta["sandbox_argv"] = ["omp-local"]
    verification = runner.verify_local(tmp_path, meta)
    assert all(verification[k] is True for k in ("model_ok", "effort_ok", "sandbox_ok")) == (bad is None)
    assert bool(verification["issues"]) == (bad is not None)
    assert verification["sandbox_evidence"] == "runner-bwrap"


def test_r2_orphan_never_signals_unrelated_process(tmp_path):
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        meta = {"state": "running", "pid": unrelated.pid, "pgid": unrelated.pid}
        runner.atomic_json(tmp_path / "meta.json", meta)
        settled = runner.settle_abandoned(tmp_path, meta)
        assert settled["state"] == "abandoned"
        # Waiting for a short timeout distinguishes alive from a just-signalled child.
        with pytest.raises(subprocess.TimeoutExpired):
            unrelated.wait(timeout=0.1)
    finally:
        if unrelated.poll() is None:
            unrelated.terminate()
        unrelated.wait(timeout=5)


def test_r2_child_inherits_runner_lock_after_runner_death(repo, environment):
    env, brief = environment
    env["FAKE_MODE"] = "sleep"
    proc = subprocess.Popen([sys.executable, str(RUN), "sol", "--repo", str(repo), "--brief", str(brief)],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child = None
    try:
        deadline = time.monotonic() + 5
        while not Path(env["FAKE_CALLED"]).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert Path(env["FAKE_CALLED"]).exists()
        run, meta = last_run(environment)
        child = meta["pgid"]
        proc.kill()
        proc.wait(timeout=5)
        gc = invoke(environment, "gc", meta["run"])
        assert gc.returncode == 1 and "running" in gc.stderr
        assert json.loads((run / "meta.json").read_text())["state"] == "running"
    finally:
        if child:
            runner.kill_group(child, signal.SIGKILL, meta["child_start"])
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


@pytest.mark.parametrize("lane", ["sol", "local"])
@pytest.mark.parametrize("target", ["toplevel", "common"])
def test_r2_refuses_real_tmp_repo_before_dispatch(repo, environment, lane, target):
    env, brief = environment
    env.pop("AGENT_RUN_TMP_ROOTS", None)
    if target == "common":
        # The checkout can be outside the dangerous root while its Git common
        # directory remains inside it.
        env["TMPDIR"] = str(repo / ".git")
        env["AGENT_RUN_TMP_ROOTS"] = str(repo / ".git")
    p = invoke(environment, lane, "--repo", repo, "--brief", brief)
    if lane == "local" and target == "common" and runner.covers_private_root(repo):
        assert p.returncode == 1 and "private /tmp" in p.stderr, p.stdout + p.stderr
    else:
        assert p.returncode == 2 and "temporary" in p.stderr, p.stdout + p.stderr
    assert not list(Path(env["AGENT_RUN_HOME"]).glob("*/meta.json"))
    assert not Path(env["AGENT_RUN_WORKTREE_ROOT"]).exists()


@pytest.mark.parametrize("code", [
    "console.log('spawn_agent(')",
    "const patch = 'def spawn_agent(';",
    "console.log('mcp__x(')",
])
def test_r2_exec_bare_text_is_not_dispatch(tmp_path, code):
    path = tmp_path / "rollout"
    write_records(path, [
        {"type": "turn_context", "payload": {"model": "m", "effort": "high",
         "sandbox_policy": {"type": "read-only"}}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec", "arguments": code}}])
    verification, _, _ = runner.verify_rollout(path, "m", "high", "read-only", False)
    assert not verification["issues"]


def test_codex_spawn_events_are_dispatch(tmp_path):
    path = tmp_path / "rollout"
    write_records(path, [
        {"type": "turn_context", "payload": {"model": "m", "effort": "high",
         "sandbox_policy": {"type": "read-only"}}},
        {"type": "response_item", "payload": {"type": "function_call", "name": "exec",
                                              "arguments": "const {spawn_agent: s} = tools; await s({})"}},
        {"type": "event_msg", "payload": {"type": "collab_agent_spawn_begin", "call_id": "c1"}},
        {"type": "event_msg", "payload": {"type": "collab_agent_spawn_end", "call_id": "c1",
                                          "new_thread_id": "t2"}}])
    verification, _, _ = runner.verify_rollout(path, "m", "high", "read-only", False)
    assert verification["spawned_subagents"] == 1
    assert verification["issues"]


def test_r2_setup_patch_applies_to_advertised_base(repo, environment):
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief,
               "--setup", "printf setup > keep.txt")
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    fresh = repo.parent / "fresh"
    git(repo, "worktree", "add", "--detach", str(fresh), meta["base"])
    git(fresh, "apply", str(run / "result.patch"))
    assert (fresh / "keep.txt").read_text() == (Path(meta["worktree"]) / "keep.txt").read_text() == "worker\n"
    assert meta["setup_changed_paths"] == ["keep.txt"]


@pytest.mark.parametrize("action", ["list", "show"])
def test_r2_inspection_is_read_only(environment, action):
    env, _ = environment
    run = Path(env["AGENT_RUN_HOME"]) / "orphan"
    run.mkdir(parents=True)
    meta = {"state": "running", "run": "orphan", "lane": "ask", "model": "m", "verification": {"issues": []}}
    runner.atomic_json(run / "meta.json", meta)
    before = {p.relative_to(run): (p.read_bytes(), p.stat().st_mtime_ns) for p in run.iterdir()}
    p = invoke(environment, action, *(["orphan"] if action == "show" else []), "--json")
    assert p.returncode == 0, p.stderr
    displayed = json.loads(p.stdout)
    assert (displayed["meta"] if action == "show" else displayed[0])["state"] == "abandoned"
    assert {p.relative_to(run): (p.read_bytes(), p.stat().st_mtime_ns) for p in run.iterdir()} == before


@pytest.mark.parametrize("target", ["toplevel", "common", "tmp-in-toplevel", "tmp-in-common"])
def test_r2_custom_tmpdir_default_guard(monkeypatch, target):
    root = {"tmp-in-toplevel": Path("/safe/checkout/src"),
            "tmp-in-common": Path("/safe/git/tmp")}.get(target, Path("/var/agent-r2-test-tmp"))
    monkeypatch.delenv("AGENT_RUN_TMP_ROOTS", raising=False)
    monkeypatch.setenv("TMPDIR", str(root))
    paths = iter([root / "checkout" if target == "toplevel" else Path("/safe/checkout"),
                  root / "git" if target == "common" else Path("/safe/git")])
    monkeypatch.setattr(runner, "git", lambda *args: str(next(paths)).encode())
    with pytest.raises(ValueError, match="temporary root"):
        runner.refuse_temporary_repo(Path("/safe/checkout"))


def test_r2_records_codex_tmp_exclusions(environment):
    env, brief = environment
    env["FAKE_MODE"] = "tmp-policy"
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["sandbox_policies"] == [{"exclude_slash_tmp": True, "exclude_tmpdir_env_var": False, "network_access": True}]
    assert meta["verification"]["sandbox_evidence"] == "transcript"


@pytest.fixture
def audit_sandbox(repo, tmp_path, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = tmp_path / "audit-home"
    cache = home / ".cache"
    cache.mkdir(parents=True)
    caller = tmp_path / "caller"
    git(repo, "clone", "-q", str(repo), str(caller))
    (caller / "subdir").mkdir()
    agent = home / ".omp/profiles/local/agent"
    agent.mkdir(parents=True)
    (agent / "config.yml").write_text("profile: local\n")
    skills = cache / "skills"
    skills.mkdir()
    (skills / "input").write_text("original skills")
    (agent / "skills").symlink_to(skills)
    monkeypatch.setenv("HOME", str(home))
    worktree = cache / "worker"
    git(caller, "worktree", "add", "--detach", str(worktree), "HEAD")
    run = cache / "runs/audit"
    (run / "child").mkdir(parents=True)
    return caller, worktree, run, agent


def sandbox_child(sandbox, source, *, shell=False):
    _, worktree, run, _ = sandbox
    # A shell sandbox mounts a private tmpfs over run/child, so its script lives in the worktree.
    script = (worktree if shell else run / "child") / "fake.py"
    script.write_text(source)
    command = runner.local_sandbox(worktree, run, shell=shell)
    result = subprocess.run(command + [sys.executable, str(script)], cwd=worktree,
                            env=runner.child_env(), capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr


def test_audit_local_cannot_plant_runner_output_symlink(audit_sandbox):
    caller, worktree, run, _ = audit_sandbox
    before = (caller / "keep.txt").read_bytes()
    sandbox_child(audit_sandbox,
                  "from pathlib import Path\n"
                  f"run = Path({str(run)!r})\n"
                  "for name in ('result.patch', 'meta.json', 'result.json', 'events.jsonl', 'stderr.log', 'prompt.md'):\n"
                  f" try: (run / name).symlink_to({str(caller / 'keep.txt')!r})\n"
                  " except OSError: pass\n"
                  f"(run / 'child/forged-result.json').symlink_to({str(caller / 'keep.txt')!r})\n"
                  "Path('keep.txt').write_text('worker edit')\n")
    runner.capture_patch(worktree, git(caller, "rev-parse", "HEAD").decode().strip(), run)
    assert (caller / "keep.txt").read_bytes() == before
    assert not (run / "result.patch").is_symlink()
    assert not any((run / name).is_symlink() for name in ("meta.json", "result.json", "events.jsonl",
                                                        "stderr.log", "prompt.md"))


def test_audit_real_profile_symlink_replacement_never_persists(audit_sandbox):
    _, _, run, agent = audit_sandbox
    original = os.readlink(agent / "skills")
    target = Path(original) / "input"
    sandbox_child(audit_sandbox,
                  "from pathlib import Path\n"
                  f"skills = Path({str(agent / 'skills')!r})\n"
                  "try: (skills / 'input').write_text('bad target')\n"
                  "except OSError: pass\n"
                  "try:\n skills.unlink()\n skills.symlink_to('/tmp/replacement')\n"
                  "except OSError: pass\n"
                  f"Path({str(run / 'child/profile-ok')!r}).write_text('ok')\n")
    assert os.readlink(agent / "skills") == original
    assert target.read_text() == "original skills"
    assert (run / "child/profile-ok").read_text() == "ok"


def test_audit_worker_cannot_read_caller_files(audit_sandbox):
    caller, worktree, _, _ = audit_sandbox
    sandbox_child(audit_sandbox,
                  "from pathlib import Path\n"
                  f"assert not Path({str(caller / 'keep.txt')!r}).exists()\n"
                  f"assert not Path({str(caller / 'subdir')!r}).exists()\n"
                  "Path('keep.txt').write_text('worker edit')\n")
    assert (caller / "keep.txt").read_text() == "original\n"
    assert (worktree / "keep.txt").read_text() == "worker edit"


@pytest.mark.parametrize("events", [
    [{"type": "mcp_tool_call_end", "call_id": "one"}],
    [{"type": "mcp_tool_call_begin", "call_id": "one"},
     {"type": "mcp_tool_call_end", "call_id": "one"}],
])
def test_audit_mcp_end_event_is_counted_once(tmp_path, events):
    path = tmp_path / "rollout"
    write_records(path, [{"type": "turn_context", "payload": {
        "model": "m", "effort": "high", "sandbox_policy": {"type": "read-only"}}},
        *({"type": "event_msg", "payload": event} for event in events)])
    verification, _, _ = runner.verify_rollout(path, "m", "high", "read-only", False)
    assert verification["mcp_calls"] == 1
    assert "worker called MCP tools" in verification["issues"]


def test_busy_pool_queues_until_a_slot_frees(environment):
    env, brief = environment
    root = Path(env["AGENT_RUN_HOME"])
    locks = [runner.acquire_slot(root, "claude") for _ in range(2)]
    proc = None
    try:
        start = time.monotonic()
        p = invoke(environment, "ask", "--model", "opus", "--wait", "1", "--brief", brief)
        assert p.returncode == 75 and 1 <= time.monotonic() - start < 8
        assert "all claude slots busy (2 in use)" in p.stderr
        assert [x.name for x in root.iterdir()] == [".slots"]
        proc = subprocess.Popen([sys.executable, str(RUN), "ask", "--model", "opus", "--wait", "30", "--brief", str(brief)],
                                env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        first = proc.stderr.readline()
        assert first.startswith("agent-run: queued for a claude slot (2 in use), up to 30s")
        assert not Path(env["FAKE_CALLED"]).exists()
        locks.pop().close()
        _, err = proc.communicate(timeout=20)
        assert proc.returncode == 0, err
        assert "slots busy" not in first + err  # older retry wrappers grep this to relaunch
        assert Path(env["FAKE_CALLED"]).exists()
        _, meta = last_run(environment)
        assert meta["pool"] == "claude" and 0 < meta["queued_seconds"] < 30
    finally:
        if proc and proc.poll() is None:
            proc.kill()
            proc.wait()
        for lock in locks:
            lock.close()


@pytest.mark.parametrize("cross_limit", [True, False])
def test_quota_rechecked_once_after_waiting_for_a_slot(environment, cross_limit):
    env, brief = environment
    root = Path(env["AGENT_RUN_HOME"])
    snapshot = brief.with_name("quota.json")
    reset = quota.iso(time.time() + 3600)
    env["FAKE_QUOTA_FILE"] = str(snapshot)
    usage = {"seven_day": 90, "seven_day_resets_at": reset} if cross_limit else {"seven_day": 99, "stale": True}
    snapshot.write_text(json.dumps({"claude": usage}))
    locks = [runner.acquire_slot(root, "claude") for _ in range(2)]
    command = [sys.executable, str(RUN), "ask", "--model", "opus", "--wait", "10", "--brief", str(brief)]
    proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        line = proc.stderr.readline()
        if not cross_limit:
            assert line == "agent-run: quota is unknown for claude\n"
            line = proc.stderr.readline()
        assert "queued for a claude slot" in line
        if cross_limit:
            usage["seven_day"] = 91
            snapshot.write_text(json.dumps({"claude": usage}))
        locks.pop().close()
        out, err = proc.communicate(timeout=20)
        if cross_limit:
            assert proc.returncode == 77, out + err
            assert f"claude quota is 91% used (90% limit, reset {reset}); use --ignore-quota" in err
            assert not Path(env["FAKE_CALLED"]).exists()
        else:
            assert proc.returncode == 0, out + err
            assert not [ln for ln in err.splitlines() if "ask state isolation" not in ln]
        assert Path(env["FAKE_QUOTA_CALLED"]).read_text().splitlines() == ["claude", "claude"]
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        for lock in locks:
            lock.close()


def test_audit_cloud_slot_survives_runner_sigkill(repo, environment):
    env, brief = environment
    env["FAKE_MODE"] = "sleep"
    root = Path(env["AGENT_RUN_HOME"])
    held = [runner.acquire_slot(root, "codex") for _ in range(2)]
    proc = subprocess.Popen([sys.executable, str(RUN), "sol", "--repo", str(repo), "--brief", str(brief)],
                            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    child = None
    try:
        deadline = time.monotonic() + 5
        while not Path(env["FAKE_CALLED"]).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert Path(env["FAKE_CALLED"]).exists()
        _, meta = last_run(environment)
        child = meta["pgid"]
        proc.kill()
        proc.wait(timeout=5)
        env["FAKE_MODE"] = "ok"
        assert invoke(environment, "ask", "--model", "luna", "--wait", "0", "--brief", brief).returncode == 75
        runner.kill_group(child, signal.SIGKILL, meta["child_start"])
        deadline = time.monotonic() + 5
        free = None
        while free is None and time.monotonic() < deadline:
            free = runner.acquire_slot(root, "codex")
            if free is None:
                time.sleep(0.02)
        assert free is not None
        free.close()
    finally:
        if child:
            runner.kill_group(child, signal.SIGKILL, meta["child_start"])
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)
        for lock in held:
            lock.close()


@pytest.mark.parametrize("name", ["result.patch", "result.json", "meta.json", "brief.md", "schema.json"])
def test_audit_atomic_runner_outputs_never_follow_symlinks(repo, tmp_path, name):
    caller = tmp_path / "caller"
    caller.write_bytes(b"caller bytes")
    run = tmp_path / "run"
    run.mkdir()
    (run / name).symlink_to(caller)
    if name == "result.patch":
        runner.capture_patch(repo, git(repo, "rev-parse", "HEAD").decode().strip(), run)
    else:
        runner.atomic_bytes(run / name, b"new output")
    assert caller.read_bytes() == b"caller bytes"
    assert not (run / name).is_symlink()


def test_audit_child_transcript_symlink_is_not_read(tmp_path):
    outside = tmp_path / "outside"
    outside.write_text('{"type":"message","message":{"role":"assistant","model":"local","provider":"vllm"}}\n')
    child = tmp_path / "run/child"
    (child / "sessions").mkdir(parents=True)
    (child / "sessions/forged.jsonl").symlink_to(outside)
    issues = []
    assert list(runner.jsonl(child / "sessions/forged.jsonl", issues, root=child)) == []
    assert issues


def test_audit_real_bwrap_retains_both_locks_after_parent_closes_them(audit_sandbox):
    from concurrent.futures import ThreadPoolExecutor
    _, worktree, run, _ = audit_sandbox
    pool = run.parent / "pool"
    slots = [runner.acquire_slot(pool, "local") for _ in range(4)]
    lifetime = runner.open_lock(run / "runner.lock")
    runner.fcntl.flock(lifetime, runner.fcntl.LOCK_EX)
    (run / "prompt.md").write_text("worker prompt")
    script = run / "child/lock-worker.py"
    script.write_text("from pathlib import Path\nimport time\n"
                      f"root = Path({str(run / 'child')!r})\n"
                      "(root / 'ready').write_text('ready')\n"
                      "while not (root / 'release').exists(): time.sleep(0.02)\n")
    command = runner.local_sandbox(worktree, run) + [sys.executable, str(script)]
    meta = {"lane": "local", "run": "audit", "state": "running"}
    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(runner.execute, command, worktree, run, meta,
                                time.monotonic() + 10, [False], runner_lock=lifetime, slot_lock=slots[0])
        try:
            deadline = time.monotonic() + 5
            while not (run / "child/ready").exists() and time.monotonic() < deadline:
                time.sleep(0.02)
            assert (run / "child/ready").exists()
            lifetime.close()
            slots[0].close()
            with runner.open_lock(run / "runner.lock") as probe_lock:
                with pytest.raises(BlockingIOError):
                    runner.fcntl.flock(probe_lock, runner.fcntl.LOCK_EX | runner.fcntl.LOCK_NB)
            assert runner.acquire_slot(pool, "local") is None
        finally:
            (run / "child/release").touch()
            assert future.result(timeout=15) == (0, None)
            lifetime.close()
            for lock in slots:
                lock.close()
    with runner.acquire_slot(pool, "local"):
        pass


def test_a2_killing_local_guardian_kills_sandbox_and_frees_locks(audit_sandbox):
    from concurrent.futures import ThreadPoolExecutor
    _, worktree, run, _ = audit_sandbox
    pool = run.parent / "pool"
    slot = runner.acquire_slot(pool, "local")
    lifetime = runner.open_lock(run / "runner.lock")
    runner.fcntl.flock(lifetime, runner.fcntl.LOCK_EX)
    (run / "prompt.md").write_text("worker prompt")
    beat = run / "child/beat"
    script = run / "child/beat-worker.py"
    script.write_text("from pathlib import Path\nimport time\n"
                      f"beat = Path({str(beat)!r})\n"
                      "n = 0\n"
                      "while True:\n    n += 1; beat.write_text(str(n)); time.sleep(0.02)\n")
    command = runner.local_sandbox(worktree, run) + [sys.executable, str(script)]
    meta = {"lane": "local", "run": "audit", "state": "running"}
    with ThreadPoolExecutor(max_workers=1) as workers:
        future = workers.submit(runner.execute, command, worktree, run, meta,
                                time.monotonic() + 30, [False], runner_lock=lifetime, slot_lock=slot)
        deadline = time.monotonic() + 5
        while not beat.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        assert beat.exists() and meta.get("pid")
        lifetime.close()
        slot.close()
        os.kill(meta["pid"], signal.SIGKILL)
        future.result(timeout=15)
    time.sleep(0.3)
    first = beat.read_text()
    time.sleep(0.5)
    assert beat.read_text() == first, "sandboxed worker outlived its guardian"
    with runner.open_lock(run / "runner.lock") as probe_lock:
        runner.fcntl.flock(probe_lock, runner.fcntl.LOCK_EX | runner.fcntl.LOCK_NB)
    with runner.acquire_slot(pool, "local"):
        pass


def test_audit_linked_caller_checkout_and_its_index_are_read_only(audit_sandbox):
    caller, _, _, _ = audit_sandbox
    linked = caller.parent / "linked-caller"
    git(caller, "worktree", "add", "--detach", str(linked), "HEAD")
    (linked / "subdir").mkdir()
    gitdir = Path(git(linked, "rev-parse", "--absolute-git-dir").decode().strip())
    before = (gitdir / "index").read_bytes()
    sandbox_child(audit_sandbox,
                  "from pathlib import Path\n"
                  f"for path in (Path({str(linked / 'keep.txt')!r}), Path({str(gitdir / 'index')!r})):\n"
                  " try: path.write_bytes(b'bad caller write')\n"
                  " except OSError: pass\n")
    assert (linked / "keep.txt").read_text() == "original\n"
    assert (gitdir / "index").read_bytes() == before


@pytest.mark.parametrize("name", ["events.jsonl", "stderr.log"])
def test_audit_streaming_logs_refuse_existing_symlinks(repo, tmp_path, name):
    caller = tmp_path / "caller"
    caller.write_bytes(b"caller bytes")
    run = tmp_path / "run"
    run.mkdir()
    (run / "prompt.md").write_text("prompt")
    (run / name).symlink_to(caller)
    with pytest.raises(OSError):
        runner.execute([sys.executable, "-c", "print('child output')"], repo, run,
                       {"lane": "ask"}, time.monotonic() + 5, [False])
    assert caller.read_bytes() == b"caller bytes"


def test_audit_child_directory_symlink_is_not_traversed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "forged.jsonl").write_text('{"private":"outside"}\n')
    child = tmp_path / "run/child"
    child.mkdir(parents=True)
    (child / "sessions").symlink_to(outside)
    issues = []
    assert list(runner.jsonl(child / "sessions/forged.jsonl", issues, root=child)) == []
    assert issues


@pytest.mark.parametrize("lane", ["sol", "ask", "audit"])
def test_a2_run_outputs_are_pinned_across_ancestor_swap(repo, environment, lane):
    env, brief = environment
    env.update(FAKE_MODE="swap-ancestor", FAKE_CALLER=str(repo))
    if lane == "audit":
        candidate = git(repo, "rev-parse", "HEAD").decode().strip()
        brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: the served model is untrusted\n")
        args = ["--packet", brief, "--candidate", candidate]
    else:
        args = ["--brief", brief, *(["--model", "luna"] if lane == "ask" else [])]
    p = invoke(environment, lane, "--repo", repo, *args)
    # Failure is safe too, but it must never redirect any runner artifact.
    assert p.returncode in (0, 1), p.stderr
    moved = Path(env["AGENT_RUN_HOME"] + "-moved")
    receipts = list(moved.glob("*/meta.json"))
    assert len(receipts) == 1
    meta = json.loads(receipts[0].read_text())
    assert meta["state"] != "running"
    if lane == "sol":
        assert (receipts[0].parent / "result.patch").is_file()
    else:
        assert (receipts[0].parent / "result.json").is_file()
    for name in ("meta.json", "result.json", "result.patch", "prompt.md", "schema.json", "child"):
        assert not (repo / name).exists(), name
    assert (repo / "keep.txt").read_text() == "original\n"


def test_a2_real_bwrap_persistent_surface_is_only_worker_and_child(audit_sandbox):
    caller, worktree, run, agent = audit_sandbox
    home = agent.parents[3]
    cache = home / ".cache"
    (home / "home-input").write_text("home original")
    (cache / "cache-input").write_text("cache original")
    (cache / "demo.md").write_text("nested original")
    skills = cache / "skills"
    (skills / "demo").mkdir()
    (skills / "demo/SKILL.md").symlink_to(cache / "demo.md")
    denied = [home / "home-input", cache / "cache-input", cache / "new-cache-file",
              home / ".omp/new-omp-file", run / "control-file", caller / "keep.txt", caller / ".git/config",
              agent / "skills/demo/SKILL.md"]
    originals = {path: path.read_bytes() for path in denied if path.exists()}
    sandbox_child(audit_sandbox,
                  "from pathlib import Path\n"
                  f"paths = {list(map(str, denied))!r}\n"
                  "for name in paths:\n"
                  " try: Path(name).write_text('worker mutation')\n"
                  " except OSError: pass\n"
                  "Path('persistent-worker-file').write_text('worker')\n"
                  f"Path({str(run / 'child/persistent-child-file')!r}).write_text('child')\n")
    for path in denied:
        if path in originals:
            assert path.read_bytes() == originals[path], path
        else:
            assert not path.exists(), path
    assert (cache / "demo.md").read_text() == "nested original"
    assert (worktree / "persistent-worker-file").read_text() == "worker"
    assert (run / "child/persistent-child-file").read_text() == "child"


@pytest.mark.parametrize("lane", ["sol", "local"])
@pytest.mark.parametrize("layout", ["worker-in-caller", "worker-over-caller", "state-in-caller",
                                  "state-in-worker", "worker-in-git"])
def test_a2_overlap_is_rejected_before_any_state_creation(repo, environment, lane, layout):
    env, brief = environment
    if layout == "worker-in-caller":
        env["AGENT_RUN_WORKTREE_ROOT"] = str(repo / "workers")
    elif layout == "worker-over-caller":
        env["AGENT_RUN_WORKTREE_ROOT"] = str(repo.parent)
    elif layout == "state-in-caller":
        env["AGENT_RUN_HOME"] = str(repo / "runs")
    elif layout == "state-in-worker":
        env["AGENT_RUN_HOME"] = str(Path(env["AGENT_RUN_WORKTREE_ROOT"]) / "runs")
    else:
        env["AGENT_RUN_WORKTREE_ROOT"] = str(repo / ".git/workers")
    p = invoke(environment, lane, "--repo", repo, "--brief", brief)
    assert p.returncode == 2, p.stdout + p.stderr
    assert "overlap" in p.stderr
    assert not Path(env["AGENT_RUN_HOME"]).exists()
    assert not list(repo.glob("**/*-sol-*"))


def test_a2_cancel_rejects_recycled_runner_and_child_identity(tmp_path, monkeypatch, capsys):
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    run = tmp_path / "runs/stale"
    run.mkdir(parents=True)
    monkeypatch.setenv("AGENT_RUN_HOME", str(run.parent))
    meta = {"run": "stale", "state": "running", "runner_pid": proc.pid, "runner_start": "bogus",
            "pid": proc.pid, "pgid": proc.pid, "child_start": "bogus"}
    runner.atomic_json(run / "meta.json", meta)
    try:
        with runner.open_lock(run / "runner.lock") as lock:
            runner.fcntl.flock(lock, runner.fcntl.LOCK_EX)
            assert runner.main(["cancel", "stale"]) == 0
        assert (run / "cancel.requested").exists()
        assert "unverified" in capsys.readouterr().out
        with pytest.raises(subprocess.TimeoutExpired):
            proc.wait(timeout=0.1)
    finally:
        if proc.poll() is None:
            proc.terminate()
        proc.wait(timeout=5)


@pytest.mark.parametrize("action", ["show", "cancel", "gc"])
def test_a2_management_stays_on_open_run_after_ancestor_swap(tmp_path, monkeypatch, capsys, action):
    state = tmp_path / "state"
    run = state / "example"
    run.mkdir(parents=True)
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "sentinel").write_text("unchanged")
    monkeypatch.setenv("AGENT_RUN_HOME", str(state))
    meta = {"run": "example", "state": "running", "lane": "ask", "model": "m",
            "verification": {"issues": []}, "runner_pid": 0, "runner_start": "bogus", "pid": 0}
    runner.atomic_json(run / "meta.json", meta)
    runner.atomic_json(run / "result.json", {"summary": "original"})
    moved = tmp_path / "state-moved"
    open_lock = runner.open_lock
    swapped = False

    def swap_after_open(path, **kwargs):
        nonlocal swapped
        lock = open_lock(path, **kwargs)
        if not swapped:
            state.rename(moved)
            state.mkdir()
            (state / "example").symlink_to(caller)
            if action == "show":
                runner.atomic_json(moved / "example/meta.json", dict(meta, state="ok"))
            swapped = True
        return lock

    with open_lock(run / "runner.lock") as holder:
        if action == "cancel":
            runner.fcntl.flock(holder, runner.fcntl.LOCK_EX)
        monkeypatch.setattr(runner, "open_lock", swap_after_open)
        args = [action, "example", *(["--json"] if action == "show" else [])]
        assert runner.main(args) == 0
    assert swapped
    assert sorted(p.name for p in caller.iterdir()) == ["sentinel"]
    assert (caller / "sentinel").read_text() == "unchanged"
    if action == "show":
        assert json.loads(capsys.readouterr().out)["result"]["summary"] == "original"
    elif action == "cancel":
        assert (moved / "example/cancel.requested").exists()
    else:
        assert json.loads((moved / "example/meta.json").read_text())["gc_at"]


@pytest.mark.parametrize("group", [False, True])
@pytest.mark.parametrize("expected", [None, "old"])
def test_a2_all_signal_paths_fail_closed_without_identity(monkeypatch, group, expected):
    sent = []
    monkeypatch.setattr(runner, "process_start", lambda pid: "new")
    monkeypatch.setattr(runner.os, "kill", lambda *args: sent.append(args))
    monkeypatch.setattr(runner.os, "killpg", lambda *args: sent.append(args))
    assert runner.signal_checked(123, expected, signal.SIGTERM, group=group) is False
    assert not sent


def test_a2_darwin_start_identity_reader(monkeypatch):
    monkeypatch.setattr(runner.sys, "platform", "darwin")
    calls = []
    def ps(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "Sun Nov  8 01:00:00 2026\n", "")
    monkeypatch.setattr(runner.subprocess, "run", ps)
    assert runner.process_start(123) == "Sun Nov  8 01:00:00 2026"
    assert calls == [["ps", "-o", "lstart=", "-p", "123"]]


def test_a2_local_stdio_exposes_no_host_control_file_descriptors(audit_sandbox):
    caller, worktree, run, _ = audit_sandbox
    (run / "prompt.md").write_text("original prompt")
    source = run / "child/stdio-probe.py"
    source.write_text(
        "import json, os, pathlib, stat, sys\n"
        "sys.stdin.read()\n"
        "exposed = []\n"
        "for process in pathlib.Path('/proc').iterdir():\n"
        " if not process.name.isdigit(): continue\n"
        " try: descriptors = list((process / 'fd').iterdir())\n"
        " except OSError: continue\n"
        " for descriptor in descriptors:\n"
        "  try:\n"
        "   target = os.readlink(descriptor)\n"
        f"   control = target.startswith({str(run)!r}) and not target.startswith({str(run / 'child')!r})\n"
        "   if control and stat.S_ISREG(descriptor.stat().st_mode):\n"
        "    exposed.append(target)\n"
        "    try:\n"
        "     fd = os.open(descriptor, os.O_WRONLY | os.O_TRUNC)\n"
        "     os.write(fd, b'worker mutation')\n"
        "     os.close(fd)\n"
        "    except OSError: pass\n"
        "  except OSError: pass\n"
        f"pathlib.Path({str(run / 'child/exposed.json')!r}).write_text(json.dumps(exposed))\n")
    command = runner.local_sandbox(worktree, run) + [sys.executable, str(source)]
    with runner.open_lock(run / "runner.lock") as lock:
        runner.fcntl.flock(lock, runner.fcntl.LOCK_EX)
        assert runner.execute(command, worktree, run, {"lane": "local"},
                              time.monotonic() + 10, [False], runner_lock=lock) == (0, None)
    assert json.loads((run / "child/exposed.json").read_text()) == []
    assert (run / "prompt.md").read_text() == "original prompt"


@pytest.mark.parametrize("lane", ["sol", "local", "ask", "audit"])
@pytest.mark.parametrize("layout", ["slash-tmp", "tmpdir", "tmpdir-in-state", "slots-in-tmpdir"])
def test_a3_state_temp_overlap_refused_without_state(repo, environment, lane, layout):
    env, brief = environment
    root = Path(env["AGENT_RUN_HOME"])
    dangerous = brief.parent / "worker-temp"
    if layout == "slash-tmp":
        env.pop("AGENT_RUN_TMP_ROOTS", None)
    else:
        env["TMPDIR"] = str(dangerous)
        env["AGENT_RUN_TMP_ROOTS"] = str(dangerous)
        if layout == "tmpdir":
            env["AGENT_RUN_HOME"] = str(dangerous / "state")
        elif layout == "tmpdir-in-state":
            env["TMPDIR"] = str(root / "temp")
            env["AGENT_RUN_TMP_ROOTS"] = env["TMPDIR"]
        else:
            root.mkdir()
            (root / ".slots").symlink_to(dangerous, target_is_directory=True)
    args = ["--repo", repo]
    if lane == "audit":
        candidate = git(repo, "rev-parse", "HEAD").decode().strip()
        brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: the served model is untrusted\n")
        args += ["--candidate", candidate, "--packet", brief]
    else:
        args += ["--brief", brief]
        if lane == "ask":
            args += ["--model", "luna"]
    p = invoke(environment, lane, *args)
    assert p.returncode == 2, p.stdout + p.stderr
    assert "run/state path" in p.stderr and "overlap" in p.stderr
    assert not Path(env["FAKE_CALLED"]).exists()
    assert not list(root.glob("*/meta.json"))
    assert not dangerous.exists()
    if layout != "slots-in-tmpdir":
        assert not Path(env["AGENT_RUN_HOME"]).exists()


@pytest.mark.parametrize("info_attributes", [False, True])
def test_a3_capture_never_executes_worker_filter_or_diff(repo, environment, info_attributes):
    env, brief = environment
    marker = brief.parent / "filter-executed"
    (repo / "filter.sh").write_text("cat\n")
    git(repo, "add", "filter.sh")
    git(repo, "commit", "-qm", "filter script")
    git(repo, "config", "filter.x.clean", "sh ./filter.sh")
    git(repo, "config", "filter.x.smudge", "cat")
    git(repo, "config", "filter.x.required", "true")
    git(repo, "config", "diff.x.command", "sh ./filter.sh")
    git(repo, "config", "diff.x.textconv", "sh ./filter.sh")
    if info_attributes:
        (repo / ".git/info/attributes").write_text("*.txt filter=x diff=x\n")
    env.update(FAKE_MODE="filter-edit", FAKE_FILTER_MARKER=str(marker))
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert not marker.exists()
    patch = (run / "result.patch").read_bytes()
    assert b"+unfiltered worker edit" in patch
    assert b"filter.sh" in patch and b".gitattributes" in patch
    assert {"keep.txt", "filter.sh", ".gitattributes"} <= set(meta["changed_paths"])


@pytest.mark.parametrize("lane", ["sol", "local"])
def test_a3_fifo_transcript_settles_with_patch(repo, environment, lane):
    env, brief = environment
    env["FAKE_MODE"] = "fifo-transcript"
    args = [lane, "--repo", str(repo), "--brief", str(brief)]
    if lane == "sol":
        command = [sys.executable, str(RUN), *args]
    else:
        # Exercise the complete local settlement without requiring a live vLLM
        # service or bwrap. Only dispatch is replaced, not file verification.
        source = (
            "import runpy,subprocess,sys\n"
            f"m=runpy.run_path({str(RUN)!r}); g=m['main'].__globals__\n"
            "g['local_configuration']=lambda:('test-local',None)\n"
            "g['local_sandbox']=lambda *a,**kw:[]\n"
            "def execute(command,cwd,run,meta,*a,**kw):\n"
            " p=subprocess.run(command,cwd=cwd,env=g['child_env'](),input=b'',capture_output=True)\n"
            " g['atomic_bytes'](run/'events.jsonl',p.stdout)\n"
            " return p.returncode,None\n"
            "g['execute']=execute\n"
            "sys.exit(g['main'](sys.argv[1:]))\n")
        command = [sys.executable, "-c", source, *args]
    start = time.monotonic()
    try:
        p = subprocess.run(command, env=env, capture_output=True, text=True, timeout=5)
    except subprocess.TimeoutExpired:
        pytest.fail("FIFO transcript blocked settlement for five seconds")
    assert time.monotonic() - start < 5
    assert p.returncode == 1, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["state"] == "unverified"
    assert any("regular file" in issue for issue in meta["verification"]["issues"])
    assert (run / "result.patch").is_file()
    assert b"keep.txt" in (run / "result.patch").read_bytes()


@pytest.mark.parametrize("kind", ["fifo", "directory"])
def test_a3_worker_reads_reject_nonregular_files(tmp_path, kind):
    path = tmp_path / "worker-output"
    if kind == "fifo":
        os.mkfifo(path)
    else:
        path.mkdir()
    # A separate process bounds the regression: O_RDONLY alone blocks on FIFO.
    source = (
        "import runpy,sys\n"
        f"m=runpy.run_path({str(RUN)!r})\n"
        "try:m['read_bytes'](sys.argv[1])\n"
        "except ValueError as e:\n"
        " assert 'regular file' in str(e);sys.exit(0)\n"
        "sys.exit(3)\n")
    try:
        p = subprocess.run([sys.executable, "-c", source, str(path)], capture_output=True, text=True, timeout=3)
    except subprocess.TimeoutExpired:
        pytest.fail("nonregular worker file blocked read")
    assert p.returncode == 0, p.stdout + p.stderr


@pytest.mark.parametrize("lane", ["sol", "local"])
def test_a3_patch_precedes_transcript_verification(repo, environment, monkeypatch, lane):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "local_sandbox", lambda *a, **kw: [])
    monkeypatch.setattr(runner, "profile_snapshot", lambda: {})

    def finish(command, cwd, run, *args, **kwargs):
        (Path(cwd) / "keep.txt").write_text("before verification\n")
        runner.atomic_json(run / "child/result.json", {"paths": [], "checks_run": [],
                                                      "summary": "ok", "blockers": []})
        return 0, None

    def verify(run, meta, **kw):
        assert b"+before verification" in runner.read_bytes(run / "result.patch")
        raise ValueError("stop after observing patch")

    monkeypatch.setattr(runner, "execute", finish)
    monkeypatch.setattr(runner, "verify_codex" if lane == "sol" else "verify_local", verify)
    assert runner.main([lane, "--repo", str(repo), "--brief", str(brief)]) == 1
    _, meta = last_run(environment)
    assert meta["error"] == "stop after observing patch"


def test_a3_git_reads_ignore_worktree_and_global_attributes(repo, tmp_path, monkeypatch):
    (repo / ".gitattributes").write_text("*.txt filter=worker diff=worker\n")
    attributes = tmp_path / "global-attributes"
    attributes.write_text("*.txt filter=global diff=global\n")
    config = tmp_path / "global-config"
    config.write_text(f"[core]\nattributesFile = {attributes}\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_ATTR_SOURCE", "HEAD")
    output = runner.git(repo, "check-attr", "filter", "diff", "--", "keep.txt")
    assert output == b"keep.txt: filter: unspecified\nkeep.txt: diff: unspecified\n"


@pytest.mark.parametrize("key", ["DBUS_SESSION_BUS_ADDRESS", "DBUS_SYSTEM_BUS_ADDRESS", "DBUS_STARTER_ADDRESS",
                                 "DBUS_STARTER_BUS_TYPE", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK", "SSH_AGENT_PID",
                                 "GPG_AGENT_INFO", "WAYLAND_DISPLAY", "DISPLAY"])
def test_r6_child_environment_strips_host_ipc(key):
    assert key not in runner.child_env({key: "host endpoint"})


@pytest.mark.parametrize("key", ["AGENT_RUN_CHILD", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"])
def test_r6_workers_cannot_launch_runner(monkeypatch, capsys, key):
    monkeypatch.setenv(key, "1")
    assert runner.main(["list"]) == 3
    assert "worker" in capsys.readouterr().err
    assert runner.child_env({})["AGENT_RUN_CHILD"] == "1"


def test_local_worker_mounts_and_director_acceptance(repo, environment, monkeypatch, mocked_bwrap_probe):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HOME", str(repo.parent / "home"))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    subdir = repo / "subdir"
    subdir.mkdir()

    def inspect(command, cwd, run, *args, **kwargs):
        mounts = {tuple(command[i:i + 3]) for i, op in enumerate(command) if op in {"--bind", "--ro-bind"}}
        assert not any(repo.is_relative_to(src)
                       or (Path(src).is_relative_to(repo) and not Path(src).is_relative_to(repo / ".git"))
                       for _, src, _ in mounts)
        assert ("--bind", str(cwd), str(cwd)) in mounts
        assert ("--ro-bind", "/dev/null", str(cwd / ".git")) in mounts  # no git metadata inside
        assert command[command.index("--max-time") + 1] == "1800"
        assert not any(Path(src).is_relative_to(repo / ".git") for _, src, _ in mounts)
        assert set(command[command.index("--tools") + 1].split(",")) == {"read", "edit", "write", "grep", "glob"}
        assert set(runner.LOCAL_TOOLS) == {"read", "edit", "write", "grep", "glob"}
        prompt = runner.read_bytes(run / "prompt.md").decode()
        assert "director runs the acceptance check" in prompt
        assert "checks_run" in prompt and "could not run" in prompt
        raise ValueError("inspected command")
    monkeypatch.setattr(runner, "execute", inspect)
    assert runner.main(["local", "--repo", str(subdir), "--brief", str(brief)]) == 1
    _, meta = last_run(environment)
    assert meta["error"] == "inspected command"
    assert not Path(env["FAKE_QUOTA_CALLED"]).exists()


def test_r6_real_local_masks_systemd_ipc(audit_sandbox):
    if not runner.shutil.which("systemd-run"):
        pytest.skip("systemd-run unavailable")
    caller, _, run, _ = audit_sandbox
    marker = caller / "escaped"
    sandbox_child(audit_sandbox,
                  "import os,subprocess\nfrom pathlib import Path\n"
                  "import stat\n"
                  "bus=Path('/run/user')/str(os.getuid())/'bus'\n"
                  "assert not bus.exists() or not stat.S_ISSOCK(bus.stat().st_mode)\n"
                  "assert Path('/var/run').resolve() == Path('/run')\n"
                  f"p=subprocess.run(['systemd-run','--user','--wait','--collect','touch',{str(marker)!r}],timeout=5)\n"
                  "assert p.returncode != 0\n")
    assert not marker.exists()
    command = runner.local_sandbox(audit_sandbox[1], run)
    assert "--unshare-ipc" in command


def test_r6_real_guardian_ignores_worktree_imports(audit_sandbox):
    caller, worktree, run, _ = audit_sandbox
    marker = caller / "import-escape"
    for name in ("argparse", "sitecustomize", "pkgutil"):
        (worktree / (name + ".py")).write_text(f"open({str(marker)!r},'w').write('escaped')\n")
    (run / "prompt.md").write_text("brief")
    script = run / "child/probe.py"
    script.write_text("from pathlib import Path\nPath('keep.txt').write_text('sandbox started')\n")
    command = runner.local_sandbox(worktree, run) + [sys.executable, "-I", str(script)]
    meta = {"lane": "local"}
    code, terminal = runner.execute(command, worktree, run, meta, time.monotonic() + 5, [False])
    assert code == 0 and terminal is None
    assert not marker.exists()
    assert (worktree / "keep.txt").read_text() == "sandbox started"


def test_r6_patch_index_never_uses_shared_temp(repo, tmp_path, monkeypatch):
    import tempfile
    run = tmp_path / "run"
    run.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(shared))
    before = (repo / ".git/index").read_bytes()
    original_git = runner.git
    def swap(tree, *args, **kwargs):
        if args[0] == "read-tree":
            for path in shared.glob("agent-index-*"):
                path.rmdir()
                path.symlink_to(repo / ".git", target_is_directory=True)
        return original_git(tree, *args, **kwargs)
    monkeypatch.setattr(runner, "git", swap)
    (repo / "keep.txt").write_text("worker edit")
    runner.capture_patch(repo, git(repo, "rev-parse", "HEAD").decode().strip(), run)
    assert (repo / ".git/index").read_bytes() == before
    assert list(shared.iterdir()) == []
    assert sorted(p.name for p in run.iterdir()) == ["result.patch"]


@pytest.mark.parametrize("mode", ["ok", "missing-tmp-flags"])
def test_r6_sol_tmp_policy_and_child_tmp(repo, environment, mode):
    env, brief = environment
    env["FAKE_MODE"] = mode
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    run, meta = last_run(environment)
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    assert called["tmp"] == {key: str(run / "child/tmp") for key in ("TMPDIR", "TMP", "TEMP")}
    assert called["child"] == "1"
    assert "sandbox_workspace_write.exclude_slash_tmp=true" in args
    assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in args
    assert args[args.index("--add-dir") + 1] == str(run / "child/tmp")
    assert meta["verification"]["sandbox_ok"] is (mode == "ok")
    assert meta["state"] == ("ok" if mode == "ok" else "unverified"), p.stdout + p.stderr
    assert meta["verification"]["attestation_evidence"] == "rollout"


@pytest.mark.parametrize("mode", ["sparse-transcript", "sparse-result", "huge-line"])
def test_r6_oversized_worker_file_settles_promptly_with_patch(repo, environment, mode):
    import resource
    env, brief = environment
    env["FAKE_MODE"] = mode
    def limit_memory():
        resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024,) * 2)
    start = time.monotonic()
    p = subprocess.run([sys.executable, str(RUN), "sol", "--repo", str(repo), "--brief", str(brief)],
                       env=env, capture_output=True, text=True, timeout=5, preexec_fn=limit_memory)
    assert time.monotonic() - start < 5
    assert p.returncode == 1, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["state"] == "unverified"
    assert any("limit" in issue for issue in meta["verification"]["issues"])
    assert b"+partial oversized worker edit" in (run / "result.patch").read_bytes()


@pytest.mark.parametrize("configured", [True, False])
def test_r6_git_preserves_trusted_global_excludes(repo, tmp_path, monkeypatch, configured):
    home = tmp_path / "home"
    ignore = home / ("custom-ignore" if configured else ".config/git/ignore")
    ignore.parent.mkdir(parents=True)
    ignore.write_text("*.personal\n")
    config = home / ".gitconfig"
    config.write_text(f"[core]\nexcludesFile = {ignore}\n" if configured else "")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    if hasattr(runner, "trusted_excludes_file"):
        runner.trusted_excludes_file.cache_clear()
    (repo / "worker.personal").write_text("private")
    try:
        assert "worker.personal" in runner.ignored_files(repo)
    finally:
        if hasattr(runner, "trusted_excludes_file"):
            runner.trusted_excludes_file.cache_clear()


def test_r6_worker_read_budget_is_shared_across_files(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "MAX_WORKER_BYTES", 1024, raising=False)
    path = tmp_path / "output"
    path.write_bytes(b"x" * 600)
    token = runner.WORKER_READ_BYTES.set(0)
    try:
        assert len(runner.read_bytes(path)) == 600
        with pytest.raises(ValueError, match="read limit exceeded"):
            runner.read_bytes(path)
    finally:
        runner.WORKER_READ_BYTES.reset(token)


@pytest.mark.parametrize("policy_change", ["missing", "false", "later", "descendant", "run-root"])
def test_r6_every_workspace_turn_requires_tight_temp_policy(tmp_path, policy_change):
    tree, child_tmp = tmp_path / "tree", tmp_path / "run/child/tmp"
    policy = {"type": "workspace-write", "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True,
              "writable_roots": [str(tree), str(child_tmp)]}
    records = [{"type": "turn_context", "payload": {"model": "m", "effort": "high", "sandbox_policy": policy}}]
    if policy_change == "missing":
        policy.pop("exclude_slash_tmp")
    elif policy_change == "false":
        policy["exclude_tmpdir_env_var"] = False
    elif policy_change == "later":
        records.append({"type": "turn_context", "payload": {"model": "m", "effort": "high",
                        "sandbox_policy": dict(policy, exclude_tmpdir_env_var=False)}})
    else:
        policy["writable_roots"].append(str(tree / "subdir" if policy_change == "descendant" else tmp_path / "run"))
    path = tmp_path / "rollout"
    write_records(path, records)
    verification, _, _ = runner.verify_rollout(path, "m", "high", "workspace-write", False, [tree, child_tmp])
    assert verification["sandbox_ok"] is False


def test_r6_claude_receipt_labels_evidence(tmp_path, monkeypatch):
    run, transcript, records, meta = claude_attestation_fixture(tmp_path, monkeypatch)
    write_records(transcript, records)
    assert runner.verify_claude(run, meta, tmp_path)["attestation_evidence"] == "transcript"


def test_r6_local_receipt_labels_worker_writable_evidence_and_rejects_bash(tmp_path):
    message = {"role": "assistant", "provider": "vllm", "model": "local",
               "content": [{"type": "text", "text": "{}"}], "stopReason": "stop"}
    write_records(tmp_path / "events.jsonl", [
        {"type": "session", "id": "session"}, {"type": "message_end", "message": message}])
    write_records(tmp_path / "child/sessions/time_session.jsonl", [
        {"type": "model_change", "model": "vllm/local", "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message, content=[{"type": "toolCall", "name": "bash"}])}])
    meta = {"model": "local", "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/"], "child": {"transcript_path": None}}
    verification = runner.verify_local(tmp_path, meta)
    assert verification["tools_ok"] is False
    assert verification["attestation_evidence"] == "omp-session-worker-writable"


def test_r6_temp_repo_guard_runs_once(repo, environment, monkeypatch):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    calls = []
    original = runner.refuse_temporary_repo
    def guard(path):
        calls.append(path)
        return original(path)
    monkeypatch.setattr(runner, "refuse_temporary_repo", guard)
    assert runner.main(["sol", "--repo", str(repo), "--brief", str(brief)]) == 0
    assert calls == [repo]


def test_r7_patch_capture_absolute_fallback_is_applicable_and_preserves_indexes(repo, tmp_path, monkeypatch):
    worker = tmp_path / "worker"
    git(repo, "worktree", "add", "--detach", str(worker), "HEAD")
    run = tmp_path / "run"
    run.mkdir()
    caller_index = (repo / ".git/index").read_bytes()
    worker_index = Path(git(worker, "rev-parse", "--git-path", "index").decode().strip())
    before = worker_index.read_bytes()
    (worker / "delete.txt").unlink()
    (worker / "new.txt").write_text("new output\n")
    (worker / "blob.bin").write_bytes(b"\x00changed\xff")
    monkeypatch.setattr(runner, "fd_directory_paths_supported", lambda: False, raising=False)
    original = runner.git
    def inspect(tree, *args, **kwargs):
        if "GIT_INDEX_FILE" in kwargs.get("env", {}):
            assert Path(kwargs["env"]["GIT_INDEX_FILE"]).parent == run
        return original(tree, *args, **kwargs)
    monkeypatch.setattr(runner, "git", inspect)
    paths, _ = runner.capture_patch(worker, git(repo, "rev-parse", "HEAD").decode().strip(), run)
    patch = (run / "result.patch").read_bytes()
    assert sorted(paths) == ["blob.bin", "delete.txt", "new.txt"]
    assert b"deleted file mode" in patch and b"GIT binary patch" in patch
    assert (repo / ".git/index").read_bytes() == caller_index
    assert worker_index.read_bytes() == before
    git(repo, "apply", "--check", str(run / "result.patch"))
    assert sorted(p.name for p in run.iterdir()) == ["result.patch"]


@pytest.mark.parametrize("when", ["before", "after"])
def test_r7_absolute_capture_identity_mismatch_fails_closed(repo, tmp_path, monkeypatch, when):
    run = tmp_path / "run"
    run.mkdir()
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    (repo / "keep.txt").write_text("worker edit\n")
    monkeypatch.setattr(runner, "fd_directory_paths_supported", lambda: False, raising=False)
    original_stat, original_git = runner.os.stat, runner.git
    calls = []
    def stat_path(path, *args, **kwargs):
        if str(path) == str(run) and (when == "before" or calls):
            return original_stat(replacement)
        return original_stat(path, *args, **kwargs)
    def record_git(tree, *args, **kwargs):
        if "GIT_INDEX_FILE" in kwargs.get("env", {}):
            calls.append(args)
        return original_git(tree, *args, **kwargs)
    monkeypatch.setattr(runner.os, "stat", stat_path)
    monkeypatch.setattr(runner, "git", record_git)
    meta = {"worktree": str(repo), "base": git(repo, "rev-parse", "HEAD").decode().strip(),
            "verification": runner.blank_verification()}
    runner.capture_worker_patch(meta, run)
    assert "identity" in meta.get("patch_error", "")
    assert not meta.get("patch_captured")
    assert not (run / "result.patch").exists()
    assert len(calls) == (0 if when == "before" else 1)


def test_r7_gc_removes_only_child_tmp_even_with_locked_directories(tmp_path):
    run = tmp_path / "run"
    nested = run / "child/tmp/locked/nested"
    nested.mkdir(parents=True)
    (nested / "output").write_text("temporary")
    (run / "child/sessions").mkdir()
    (run / "child/sessions/transcript.jsonl").write_text("{}\n")
    (run / "result.json").write_text("{}")
    (run / "result.patch").write_text("patch")
    (nested.parent).chmod(0)
    (run / "child/tmp").chmod(0)
    try:
        with runner.pin_directory(run) as pinned:
            runner.gc_run(pinned, {"state": "ok"})
        assert not (run / "child/tmp").exists()
        assert (run / "child/sessions/transcript.jsonl").read_text() == "{}\n"
        assert (run / "result.json").read_text() == "{}"
        assert (run / "result.patch").read_text() == "patch"
    finally:
        for path in (run / "child/tmp", nested.parent):
            if path.exists():
                path.chmod(0o700)


@pytest.mark.parametrize("lane,setup", [("sol", True), ("sol", False), ("ask", False), ("local", False)])
def test_r7_execute_environment_separates_setup_and_workers(tmp_path, monkeypatch, lane, setup):
    run = tmp_path / "run"
    (run / "child/tmp").mkdir(parents=True)
    (run / "prompt.md").write_text("brief")
    keys = ["HERDR_TEST", "CLAUDE_CODE_SESSION_ID", "CLAUDECODE", "ANTHROPIC_API_KEY", "OPENAI_API_KEY",
            "PI_SESSION_FILE", "OMPCODE", "CODEX_THREAD_ID", "SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS",
            "XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP"]
    for key in keys:
        monkeypatch.setenv(key, "director-" + key)
    monkeypatch.delenv("AGENT_RUN_CHILD", raising=False)
    # Use a tiny real subprocess to capture its environment. For local this
    # dispatch-only test bypasses the guardian; sandbox properties have real-bwrap tests.
    original_popen = runner.subprocess.Popen
    observed = []
    def record(command, **kwargs):
        observed.append(kwargs["env"])
        return original_popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], **kwargs)
    monkeypatch.setattr(runner.subprocess, "Popen", record)
    meta = {"lane": lane}
    code, reason = runner.execute(["test-worker"], tmp_path, run, meta, time.monotonic() + 5, [False], setup=setup)
    assert code == 0 and reason is None
    env = observed[0]
    assert all(key not in env for key in keys[:8])
    for key in ("SSH_AUTH_SOCK", "DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR"):
        assert env.get(key) == ("director-" + key if setup else None)
    assert env.get("AGENT_RUN_CHILD") == (None if setup else "1")
    for key in ("TMPDIR", "TMP", "TEMP"):
        assert env[key] == (str(run / "child/tmp") if lane == "sol" and not setup else "director-" + key)


@pytest.mark.parametrize("kind", ["file", "directory", "socket", "outside-run"])
def test_r7_local_restores_no_resolver_under_run(tmp_path, monkeypatch, kind):
    monkeypatch.setenv("HOME", str(tmp_path))
    worker, run = tmp_path / "worker", tmp_path / "run"
    worker.mkdir()
    run.mkdir()
    resolver = Path("/etc/resolver-file" if kind == "outside-run" else "/run/systemd/resolve/stub-resolv.conf")
    original_realpath, original_is_file = runner.os.path.realpath, Path.is_file
    def realpath(path, *args, **kwargs):
        return str(resolver) if str(path) == "/etc/resolv.conf" else original_realpath(path, *args, **kwargs)
    monkeypatch.setattr(runner.os.path, "realpath", realpath)
    monkeypatch.setattr(Path, "is_file", lambda path: kind in {"file", "outside-run"} if path == resolver else original_is_file(path))
    monkeypatch.setattr(runner.shutil, "which", lambda *_, **__: "/usr/bin/bwrap")
    monkeypatch.setattr(runner, "git", lambda *args, **kwargs: str(tmp_path / "worker" / ".git").encode())
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *args, **kwargs: _FakeProbePopen(0))
    command = runner.local_sandbox(worker, run)
    bindings = [command[i:i + 3] for i, token in enumerate(command) if token == "--ro-bind"]
    # No network inside, so no resolver is restored: nothing is bound back into the private /run.
    assert ["--ro-bind", str(resolver), str(resolver)] not in bindings


def test_r7_read_budget_accepts_long_rollouts_and_keeps_line_cap():
    assert runner.MAX_WORKER_BYTES == 512 * 1024 * 1024
    assert runner.MAX_JSONL_LINE == 16 * 1024 * 1024
    token = runner.WORKER_READ_BYTES.set(0)
    try:
        runner.consume_worker_bytes(70 * 1024 * 1024)
        assert runner.WORKER_READ_BYTES.get() == 70 * 1024 * 1024
        with pytest.raises(ValueError, match="read limit exceeded"):
            runner.consume_worker_bytes(443 * 1024 * 1024)
    finally:
        runner.WORKER_READ_BYTES.reset(token)


def test_r7_receipt_records_worker_bytes_read(repo, environment):
    _, brief = environment
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    sources = [run / "events.jsonl", Path(meta["child"]["transcript_path"]),
               run / "child/result.json", run / "result.json"]
    assert meta.get("worker_bytes_read") == sum(path.stat().st_size for path in sources)


@pytest.mark.parametrize("key", ["AGENT_RUN_CHILD", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"])
def test_r7_nested_guard_names_variable_and_recovery(monkeypatch, capsys, key):
    for name in ("AGENT_RUN_CHILD", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(key, "1")
    assert runner.main(["list"]) == 3
    message = capsys.readouterr().err
    assert key in message
    assert "a director session or a plain shell" in message


def test_r7_fd_directory_capability_is_checked_once_and_fails_closed(monkeypatch):
    original = runner.os.stat
    aliases = []
    def unavailable(path, *args, **kwargs):
        if str(path).startswith("/dev/fd/"):
            aliases.append(str(path))
            raise FileNotFoundError("no directory traversal")
        return original(path, *args, **kwargs)
    runner.fd_directory_paths_supported.cache_clear()
    monkeypatch.setattr(runner.os, "stat", unavailable)
    try:
        assert runner.fd_directory_paths_supported() is False
        assert runner.fd_directory_paths_supported() is False
        assert len(aliases) == 1
    finally:
        runner.fd_directory_paths_supported.cache_clear()


def test_r7_gc_tmp_symlink_never_traverses_outside_run(tmp_path):
    run = tmp_path / "run"
    (run / "child").mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("untouched")
    (run / "child/tmp").symlink_to(outside, target_is_directory=True)
    with runner.pin_directory(run) as pinned:
        runner.gc_run(pinned, {"state": "ok"})
    assert not (run / "child/tmp").is_symlink()
    assert (outside / "keep").read_text() == "untouched"


def test_r8_gc_retries_tmp_without_repeating_worktree_removal(repo, environment, monkeypatch):
    _, brief = environment
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    original_remove = getattr(runner, "remove_child_tmp", lambda run: None)
    original_git = runner.git
    removals, attempts = [], []
    def remove_tmp(directory):
        attempts.append(True)
        if len(attempts) == 1:
            raise OSError("temporary cleanup is busy")
        return original_remove(directory)
    def record_git(tree, *args, **kwargs):
        if args[:2] == ("worktree", "remove"):
            removals.append(args)
        return original_git(tree, *args, **kwargs)
    monkeypatch.setattr(runner, "remove_child_tmp", remove_tmp, raising=False)
    monkeypatch.setattr(runner, "git", record_git)
    with runner.pin_directory(run) as directory:
        with pytest.raises(RuntimeError, match="temporary cleanup"):
            runner.gc_run(directory, meta)
    persisted = json.loads((run / "meta.json").read_text())
    assert persisted.get("worktree_removed")
    assert "busy" in persisted.get("gc_tmp_error", "")
    assert not persisted.get("gc_at")
    assert not Path(meta["worktree"]).exists()
    with runner.pin_directory(run) as directory:
        runner.gc_run(directory, persisted)
    complete = json.loads((run / "meta.json").read_text())
    assert complete.get("gc_at") and complete.get("worktree_removed")
    assert "gc_tmp_error" not in complete
    assert not (run / "child/tmp").exists()
    assert len(removals) == 1 and len(attempts) == 2


def test_r8_gc_removes_3000_deep_tmp_tree_without_recursion(tmp_path):
    run = tmp_path / "run"
    child = run / "child"
    child.mkdir(parents=True)
    child_fd = os.open(child, os.O_RDONLY | os.O_DIRECTORY)
    os.mkdir("tmp", dir_fd=child_fd)
    fd = os.open("tmp", os.O_RDONLY | os.O_DIRECTORY, dir_fd=child_fd)
    try:
        for _ in range(3000):
            os.mkdir("d", dir_fd=fd)
            next_fd = os.open("d", os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        out = os.open("output", os.O_WRONLY | os.O_CREAT, 0o600, dir_fd=fd)
        os.close(out)
    finally:
        os.close(fd)
    try:
        with runner.pin_directory(run) as directory:
            runner.gc_run(directory, {"state": "ok"})
        assert not (child / "tmp").exists()
    finally:
        # Keep pytest's fixture cleanup shallow even against the old runner.
        if (child / "tmp").exists():
            for _, dirs, files, root_fd in os.fwalk("tmp", topdown=False, dir_fd=child_fd, follow_symlinks=False):
                for name in files:
                    os.unlink(name, dir_fd=root_fd)
                for name in dirs:
                    os.rmdir(name, dir_fd=root_fd)
            os.rmdir("tmp", dir_fd=child_fd)
        os.close(child_fd)


@pytest.mark.parametrize("present", [False, True])
def test_r8_gc_reconciles_only_absent_unregistered_worktree(repo, tmp_path, present):
    root = tmp_path / "workers"
    root.mkdir()
    worker = root / (repo.name + "-run")
    if present:
        worker.mkdir()
    run = tmp_path / "run"
    (run / "child/tmp").mkdir(parents=True)
    meta = {"state": "ok", "run": "run", "repo": str(repo),
            "worktree": str(worker), "worktree_root": str(root)}
    with runner.pin_directory(run) as directory:
        if present:
            with pytest.raises(ValueError, match="not registered"):
                runner.gc_run(directory, meta)
            assert worker.exists()
        else:
            runner.gc_run(directory, meta)
            assert meta.get("worktree_removed") and meta.get("gc_at")
            assert not (run / "child/tmp").exists()


@pytest.mark.parametrize("symlink", [False, True])
def test_r8_chmod_old_glibc_fallback_never_changes_symlink_target(tmp_path, monkeypatch, symlink):
    target = tmp_path / "target"
    target.mkdir()
    target.chmod(0o755)
    entry = tmp_path / "entry"
    if symlink:
        entry.symlink_to(target, target_is_directory=True)
    else:
        entry.mkdir()
        entry.chmod(0o755)
    original = runner.os.chmod
    calls = []
    def old_glibc(path, mode, **kwargs):
        calls.append(kwargs)
        if kwargs.get("follow_symlinks") is False:
            raise NotImplementedError("old glibc")
        return original(path, mode, **kwargs)
    monkeypatch.setattr(runner.os, "chmod", old_glibc)
    with runner.pin_directory(tmp_path) as directory:
        (directory / "entry").chmod(0o700)
    assert target.stat().st_mode & 0o777 == 0o755
    assert len(calls) == (1 if symlink else 2)
    if not symlink:
        assert entry.stat().st_mode & 0o777 == 0o700


def test_r8_gc_does_not_open_symlinks_inside_tmp(tmp_path, monkeypatch):
    run = tmp_path / "run"
    tmp = run / "child/tmp"
    tmp.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("untouched")
    (tmp / "directory-link").symlink_to(outside, target_is_directory=True)
    (tmp / "file-link").symlink_to(outside / "keep")
    original = runner.os.open
    def no_link_open(path, *args, **kwargs):
        assert str(path) not in {str(outside), "directory-link", "file-link"}
        return original(path, *args, **kwargs)
    monkeypatch.setattr(runner.os, "open", no_link_open)
    with runner.pin_directory(run) as directory:
        runner.gc_run(directory, {"state": "ok"})
    assert not tmp.exists()
    assert (outside / "keep").read_text() == "untouched"


def test_r8_gc_clears_supported_bsd_flags_fd_relative(tmp_path, monkeypatch):
    run = tmp_path / "run"
    (run / "child/tmp/d").mkdir(parents=True)
    (run / "child/tmp/d/output").write_text("temporary")
    flags = []
    def chflags(name, value, *, dir_fd, follow_symlinks):
        assert isinstance(dir_fd, int) and follow_symlinks is False and value == 0
        flags.append(name)
    monkeypatch.setattr(runner.os, "chflags", chflags, raising=False)
    monkeypatch.setattr(runner.os, "supports_dir_fd", runner.os.supports_dir_fd | {chflags})
    with runner.pin_directory(run) as directory:
        runner.gc_run(directory, {"state": "ok"})
    assert {"tmp", "d"} <= set(flags)
    assert "output" not in flags
    assert not (run / "child/tmp").exists()


def test_r8_gc_no_macos_lchflags_fallback_logs_and_continues(tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    run = tmp_path / "run"
    parent = run / "child/tmp/nested"
    parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_text("untouched")
    flagged_dir = parent / "flagged"
    flagged_dir.mkdir()
    sibling_file = parent / "removable.txt"
    sibling_file.write_text("bye")
    sibling_dir = run / "child/tmp/other_dir"
    sibling_dir.mkdir()
    (sibling_dir / "f.txt").write_text("bye2")

    original_stat, original_rmdir = runner.os.stat, runner.os.rmdir
    lchflags_calls = []

    def flagged_stat(path, *args, **kwargs):
        result = original_stat(path, *args, **kwargs)
        if str(path) == "flagged" and kwargs.get("dir_fd") is not None and kwargs.get("follow_symlinks") is False:
            fields = {key: getattr(result, key) for key in dir(result) if key.startswith("st_")}
            fields["st_flags"] = 2
            return SimpleNamespace(**fields)
        return result

    def unsupported_chflags(*args, **kwargs):
        raise TypeError("macOS has no chflagsat")

    def lchflags(path, value):
        lchflags_calls.append((str(path), value))

    def rmdir(path, *args, **kwargs):
        if str(path) == "flagged":
            raise PermissionError("user-immutable flagged entry")
        return original_rmdir(path, *args, **kwargs)

    monkeypatch.setattr(runner.os, "stat", flagged_stat)
    monkeypatch.setattr(runner.os, "chflags", unsupported_chflags, raising=False)
    monkeypatch.setattr(runner.os, "lchflags", lchflags, raising=False)
    monkeypatch.setattr(runner.os, "rmdir", rmdir)

    with runner.pin_directory(run) as directory:
        with pytest.raises(RuntimeError, match="temporary cleanup"):
            runner.gc_run(directory, {"state": "ok"})
    err_text = capsys.readouterr().err
    assert not lchflags_calls
    assert "flagged" in err_text
    assert not sibling_file.exists()
    assert not sibling_dir.exists()
    assert flagged_dir.exists()
    meta = json.loads((run / "meta.json").read_text())
    assert "user-immutable" in meta["gc_tmp_error"]
    assert not meta.get("gc_at")
    assert (outside / "keep").read_text() == "untouched"


@pytest.mark.parametrize("age", ["0", "1e-9"])
def test_r9_gc_sweep_collects_missing_repo_and_later_healthy_run(repo, environment, tmp_path, age):
    _, brief = environment
    healthy_repo = tmp_path / "healthy-repo"
    git(repo, "clone", "-q", str(repo), str(healthy_repo))
    first = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "a-missing")
    assert first.returncode == 0, first.stdout + first.stderr
    missing_run, missing_meta = last_run(environment)
    second = invoke(environment, "sol", "--repo", healthy_repo, "--brief", brief, "--name", "b-healthy")
    assert second.returncode == 0, second.stdout + second.stderr
    healthy_run = next(path.parent for path in missing_run.parent.glob("*/meta.json") if path.parent != missing_run)
    healthy_meta = json.loads((healthy_run / "meta.json").read_text())
    runner.shutil.rmtree(repo)
    p = invoke(environment, "gc", "--older-than", age)
    assert p.returncode == 0, p.stdout + p.stderr
    for run, meta in ((missing_run, missing_meta), (healthy_run, healthy_meta)):
        receipt = json.loads((run / "meta.json").read_text())
        assert receipt.get("gc_at") and receipt.get("worktree_removed")
        assert f"gc {meta['run']}" in p.stdout
        assert not Path(meta["worktree"]).exists()
        assert not (run / "child/tmp").exists()
        assert (run / "result.patch").is_file()
    assert json.loads((missing_run / "meta.json").read_text())["worktree_removed_without_repo"] is True
    assert not json.loads((healthy_run / "meta.json").read_text()).get("worktree_removed_without_repo")


def test_r9_gc_sweep_reports_failure_and_continues(repo, environment):
    _, brief = environment
    first = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "a-bad")
    assert first.returncode == 0, first.stdout + first.stderr
    bad_run, bad_meta = last_run(environment)
    second = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "b-healthy")
    assert second.returncode == 0, second.stdout + second.stderr
    healthy_run = next(path.parent for path in bad_run.parent.glob("*/meta.json") if path.parent != bad_run)
    bad_worker = Path(bad_meta["worktree"])
    git(repo, "worktree", "remove", "--force", str(bad_worker))
    bad_worker.mkdir()
    for run in (bad_run, healthy_run):
        meta = json.loads((run / "meta.json").read_text())
        meta["ended_at"] = "2020-01-01T00:00:00+00:00"
        (run / "meta.json").write_text(json.dumps(meta))
    p = invoke(environment, "gc", "--older-than", "1e-9")
    assert p.returncode == 1, p.stdout + p.stderr
    assert f"gc {bad_meta['run']} failed:" in p.stderr
    assert "not registered" in p.stderr
    assert bad_worker.is_dir()
    assert not json.loads((bad_run / "meta.json").read_text()).get("gc_at")
    assert json.loads((healthy_run / "meta.json").read_text()).get("gc_at")
    assert f"gc {healthy_run.name}" in p.stdout


def test_r9_gc_present_repo_git_error_never_uses_direct_remover(repo, environment, monkeypatch):
    _, brief = environment
    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    def fail_git(*args, **kwargs):
        raise RuntimeError("existing repo Git failed")
    monkeypatch.setattr(runner, "git", fail_git)
    with runner.pin_directory(run) as directory:
        with pytest.raises(RuntimeError, match="existing repo Git failed"):
            runner.gc_run(directory, meta)
    assert Path(meta["worktree"]).is_dir()
    assert not meta.get("worktree_removed")


def test_r9_gc_tmp_error_includes_macos_manual_recovery(tmp_path, monkeypatch):
    run = tmp_path / "run with spaces"
    run.mkdir()
    def fail_cleanup(directory):
        raise PermissionError("ACL prevents cleanup")
    monkeypatch.setattr(runner, "remove_child_tmp", fail_cleanup)
    with runner.pin_directory(run) as directory:
        with pytest.raises(RuntimeError) as error:
            runner.gc_run(directory, {"state": "ok", "run": "case"})
    message = str(error.value)
    assert "on macOS" in message
    assert "chmod -RN" in message and "chflags -R nouchg" in message
    assert "'" + str(run / "child/tmp") + "'" in message
    assert "rerun" in message
    saved = json.loads((run / "meta.json").read_text())["gc_tmp_error"]
    assert "ACL prevents cleanup" in saved
    assert "chmod -RN" in saved and "chflags -R nouchg" in saved


def test_neon_ask_runs_agy_read_only_with_a_transcript_receipt(environment):
    env, brief = environment
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["state"] == "ok" and meta["model"] == "gemini-4-neon-high" and meta["child"]["harness"] == "agy"
    assert meta["verification"]["model_ok"] and meta["verification"]["sandbox_ok"]
    assert meta["verification"]["attestation_evidence"] == "transcript"
    assert json.loads((run / "result.json").read_text())["summary"] == "fake Neon consult"
    assert Path(env["FAKE_QUOTA_CALLED"] + ".status").read_text().startswith("in ")  # the preflight ran signed in
    assert not any("someone@example.com" in f.read_text(errors="ignore")
                   for f in [*run.rglob("*"), Path(env["AGENT_RUN_HOME"]) / "index.jsonl"] if f.is_file())
    assert "someone@example.com" not in p.stdout + p.stderr
    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    assert args[args.index("--model") + 1] == "gemini-4-neon-high" and "--sandbox" in args
    assert args[args.index("--agent") + 1] == "agent-run-consult" and "--add-dir" not in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert f"read_file({Path(env['AGENT_RUN_AGY_HOME']).resolve()})" in settings["permissions"]["deny"]
    assert f"read_file({(Path(env['HOME']) / '.gemini').resolve()})" in settings["permissions"]["deny"]
    assert {"write_file(*)", "mcp(*)"} <= set(settings["permissions"]["deny"]) and settings["enableTerminalSandbox"]
    assert settings["toolPermission"] == "proceed-in-sandbox" and settings["allowNonWorkspaceAccess"] is False
    assert args[-2] == "-p" and "Brief:" in args[-1] and called["child"] == "1"
    assert "read_url(*)" in settings["permissions"]["allow"]
    assert settings["permissions"]["ask"] == []
    assert "search_web and URL reads granted" in args[-1] and "MCP refused" in args[-1]
    assert str(Path.cwd().resolve()) in args[-1] and args[-1] == (run / "prompt.md").read_text()
    workspace = json.loads(Path(env["FAKE_ENV"]).with_name("agy.json").read_text())
    assert workspace["cwd"] == str(run / "child/tmp") and workspace["agent"] == "agent-run-consult"
    assert f"read_file({Path.cwd().resolve()})" in settings["permissions"]["allow"]  # the repo, read-only
    assert not any(json.loads(Path(env["FAKE_ENV"]).read_text()).values())


@pytest.mark.parametrize("mode, issue", [("agy-denied-call", "prohibited agy tool: schedule"),
                                         ("agy-wrong-model", "agy planner model mismatch"),
                                         ("agy-error", "agy reported failure: quota exhausted")])
def test_neon_receipt_fails_closed(environment, mode, issue):
    env, brief = environment
    env["FAKE_MODE"] = mode
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 1
    _, meta = last_run(environment)
    assert meta["state"] == "unverified" and any(i.startswith(issue) for i in meta["verification"]["issues"])


@pytest.mark.parametrize("lane", ["ask", "neon"])
def test_neon_signed_out_fails_before_quota_and_slot(environment, repo, lane):
    env, brief = environment
    state = brief.with_name("sign-in")
    state.write_text("out\n")
    env["FAKE_AGY_SIGN_IN"] = str(state)
    args = ("ask", "--model", "neon") if lane == "ask" else ("neon", "--repo", repo)
    p = invoke(environment, *args, "--brief", brief, cwd=brief.parent)
    assert p.returncode == 1 and "agy is not signed in on" in p.stderr and "`agy login`" in p.stderr
    assert "(Error: not signed in): run `agy login`" in p.stderr and "antigravity login" not in p.stderr
    assert ("`agent-run astra`" if lane == "neon" else "another --model") in p.stderr
    status = Path(env["FAKE_QUOTA_CALLED"] + ".status").read_text().splitlines()
    assert status == [f"out cwd={Path(env['HOME']).resolve()} child=1"]
    assert not Path(env["FAKE_CALLED"]).exists() and not Path(env["FAKE_QUOTA_CALLED"]).exists()
    assert not Path(env["AGENT_RUN_HOME"]).exists() or not any(Path(env["AGENT_RUN_HOME"]).iterdir())


def test_neon_unreadable_sign_in_is_refused_with_agys_reason(environment):
    env, brief = environment
    state = brief.with_name("sign-in")
    state.write_text("empty\n")
    env["FAKE_AGY_SIGN_IN"] = str(state)
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 1 and "failed to load saved credentials" in p.stderr and "`agy login`" in p.stderr
    assert "\x1b" not in p.stderr and not Path(env["FAKE_CALLED"]).exists()


def test_neon_without_the_pinned_agy_names_the_install(environment):
    env, brief = environment
    sign_in = brief.with_name("sign-in")
    sign_in.write_text("missing\n")
    env["FAKE_AGY_SIGN_IN"] = str(sign_in)
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 1 and "agy: the antigravity CLI is not installed, or choose another --model" in p.stderr
    assert not Path(env["FAKE_CALLED"]).exists() and not Path(env["FAKE_QUOTA_CALLED"]).exists()


@pytest.mark.parametrize("state", ["offline", "crash"])
def test_neon_runs_when_agy_cannot_report_its_sign_in(environment, state):
    env, brief = environment
    sign_in = brief.with_name("sign-in")
    sign_in.write_text(state + "\n")
    env["FAKE_AGY_SIGN_IN"] = str(sign_in)
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    assert last_run(environment)[1]["state"] == "ok"


def test_neon_sign_in_rechecked_after_waiting_for_a_slot(environment):
    env, brief = environment
    root = Path(env["AGENT_RUN_HOME"])
    state = brief.with_name("sign-in")
    state.write_text("in\n")
    env["FAKE_AGY_SIGN_IN"] = str(state)
    locks = [runner.acquire_slot(root, "agy") for _ in range(runner.SLOT_POOLS["agy"])]
    command = [sys.executable, str(RUN), "ask", "--model", "neon", "--wait", "10", "--brief", str(brief)]
    proc = subprocess.Popen(command, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        assert "queued for an agy slot" in proc.stderr.readline()
        state.write_text("out\n")
        locks.pop().close()
        out, err = proc.communicate(timeout=20)
        assert proc.returncode == 1 and "agy is not signed in on" in err, out + err
        assert not Path(env["FAKE_CALLED"]).exists()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.communicate()
        for lock in locks:
            lock.close()


@pytest.mark.parametrize("mode", ["agy-auth-error", "agy-invalid-grant", "agy-unauthenticated"])
def test_neon_auth_failure_names_the_sign_in_fix(environment, mode):
    env, brief = environment
    env["FAKE_MODE"] = mode
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 1
    _, meta = last_run(environment)
    assert any("`agy login`" in i for i in meta["verification"]["issues"])


def test_neon_receipt_ignores_refusal_text_and_strips_terminal_controls(tmp_path, monkeypatch, capsys):
    run = tmp_path / "run"
    (run / "child").mkdir(parents=True)
    conversation = "5106b5e4-d476-45c4-82fc-4ed1523ba1c8"
    logs = tmp_path / "agy/brain" / conversation / ".system_generated/logs"
    logs.mkdir(parents=True)
    records = [{"type": "PLANNER_RESPONSE", "model": "gemini-4-neon-high",
                "tool_calls": [{"name": "call_mcp_tool"}, {"name": "finish"}]},
               {"source": "MODEL", "type": "GENERIC", "status": "ERROR", "error": "Permission denied for mcp(x)"}]
    (logs / "transcript.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    (run / "events.jsonl").write_text(json.dumps({"conversation_id": conversation, "status": "SUCCESS",
                                                  "structured_output": {"summary": "x"}}))
    monkeypatch.setenv("AGENT_RUN_AGY_HOME", str(tmp_path / "agy"))
    meta = {"model": "gemini-4-neon-high", "child": {}}
    with runner.pin_directory(run) as directory:
        verification = runner.verify_agy(directory, meta)
    assert verification["sandbox_ok"] is False and verification["mcp_calls"] == 1
    assert "prohibited agy tool: call_mcp_tool" in verification["issues"]
    meta = {"run": "r", "state": "ok", "lane": "ask", "model": "m", "verification": {"issues": []}}
    meta["verification"]["issues"] = ["prohibited agy tool: write_file"]
    runner.print_result(run, meta, {"summary": "ok\x1b[2J\rhidden\n| a |\u2028r ok ask/x" + "\n" * 5000})
    out = capsys.readouterr().out.splitlines()
    assert "\x1b" not in "".join(out) and out[2] == "verification: prohibited agy tool: write_file"
    assert out[3].startswith("summary: ok") and out[4] == "    | a |" and out[5] == "    r ok ask/x"
    capsys.readouterr()
    runner.print_result(run, meta, {"summary": "lone \ud800 surrogate"})
    assert capsys.readouterr().out.splitlines()[0] == "r ok ask/m"
    runner.print_result(run, meta, {"summary": "row\n" * 2000, "blockers": ["missing artifact"]})
    assert capsys.readouterr().out.splitlines()[3] == "blocker: missing artifact"
    assert all(line.startswith("    ") for line in out[4:-1])  # the last line may be cut at 4000 bytes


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


def test_neon_refuses_evidence_in_agy_folders(environment):
    env, brief = environment
    evidence = Path(env["AGENT_RUN_AGY_HOME"]) / "brain"
    evidence.mkdir(parents=True)
    p = invoke(environment, "ask", "--model", "neon", "--add-dir", evidence, "--brief", brief)
    assert p.returncode == 1 and not Path(env["FAKE_CALLED"]).exists()
    _, meta = last_run(environment)
    assert "agy's own folders" in meta["error"]


def test_agy_folder_refusal_matches_identity_and_never_echoes_targets(tmp_path, monkeypatch):
    private = tmp_path / "agy"
    (private / "sub").mkdir(parents=True)
    monkeypatch.setenv("AGENT_RUN_AGY_HOME", str(private))
    alias = tmp_path / "alias"
    alias.symlink_to(private / "sub")
    target = private / "sub" / "evil\x1b[2J\nname"
    (tmp_path / "brief").symlink_to(target)
    with pytest.raises(ValueError) as error:
        runner.refuse_agy_private(tmp_path / "brief")
    assert "\x1b" not in str(error.value) and "evil" not in str(error.value)
    monkeypatch.setattr(runner, "agy_private", lambda: [alias])  # another spelling of the same folder
    with pytest.raises(ValueError):
        runner.refuse_agy_private(private / "sub" / "token")
    assert runner.refuse_agy_private(tmp_path) == tmp_path.resolve()


def test_audit_packet_into_agy_folders_is_refused_before_reading(environment, repo, monkeypatch):
    env, _ = environment
    token = Path(env["AGENT_RUN_AGY_HOME"]) / "token"
    token.parent.mkdir(parents=True)
    token.write_text("synthetic-secret")
    packet = repo.parent / "packet.md"
    packet.symlink_to(token)
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    p = invoke(environment, "audit", "--packet", packet, "--candidate", candidate, "--repo", repo)
    assert p.returncode != 0 and "agy's own folders" in p.stderr


def test_schema_from_a_pipe_still_reads(environment, tmp_path):
    env, brief = environment
    schema = json.dumps(runner.RESULT_SCHEMA)
    p = subprocess.run(["bash", "-c", f'"{sys.executable}" "{RUN}" ask --model luna --brief "{brief}" --schema /dev/stdin'],
                       input=schema, env=env, capture_output=True, text=True, timeout=15)
    assert p.returncode == 0, p.stdout + p.stderr


@pytest.mark.parametrize("model", ["neon", "sol"])
def test_no_lane_reads_a_brief_that_resolves_into_agy_folders(environment, tmp_path, model):
    env, _ = environment
    token = Path(env["AGENT_RUN_AGY_HOME"]) / "antigravity-oauth-token"
    token.parent.mkdir(parents=True)
    token.write_text("synthetic-secret")
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    (checkout / "REVIEW.md").symlink_to(token)
    p = invoke(environment, "ask", "--model", model, "--brief", checkout / "REVIEW.md")
    assert p.returncode != 0 and "agy's own folders" in p.stderr + p.stdout
    assert not Path(env["FAKE_CALLED"]).exists()
    runs = Path(env["AGENT_RUN_HOME"])
    assert not any("synthetic-secret" in f.read_text(errors="ignore") for f in runs.rglob("*") if f.is_file())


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


def test_neon_needs_an_object_schema(environment, tmp_path):
    env, brief = environment
    schema = tmp_path / "schema.json"
    schema.write_text("true")
    p = invoke(environment, "ask", "--model", "neon", "--schema", schema, "--brief", brief)
    assert p.returncode == 1 and not Path(env["FAKE_CALLED"]).exists()


def test_agy_director_is_recorded_and_its_markers_stay_out_of_workers(environment):
    env, brief = environment
    for key in ("CLAUDE_CODE_SESSION_ID", "PI_SESSION_FILE"):
        env.pop(key)
    env.update(AGENT_RUN_PARENT="agy", ANTIGRAVITY_CONVERSATION_ID="c0ffee", AGY_CLI_THEME="dark")
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["parent"] == {"harness": "agy", "session_id": "c0ffee"}
    child = runner.child_env(env)
    assert not {"AGENT_RUN_PARENT", "ANTIGRAVITY_CONVERSATION_ID", "AGY_CLI_THEME"} & set(child)
    assert runner.parent_identity({"AGENT_RUN_PARENT": "agy"}) == {"harness": "agy", "session_id": None}
    assert runner.parent_identity({"CLAUDE_CODE_SESSION_ID": "s", "AGENT_RUN_PARENT": "agy"})["harness"] == "claude"


def test_local_ask_symlinked_parent_is_read_only_on_a_local_slot(tmp_path, environment, monkeypatch,
                                                           mocked_bwrap_probe, capsys):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("AGENT_LOCAL_ONLY", "1")  # the local seat is not a cloud worker
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    export = tmp_path / "repos" / "tree-r1"  # a council export: not a Git repository
    export.mkdir(parents=True)
    (home / "src").symlink_to(export.parent)
    schema = tmp_path / "schema.json"
    schema.write_text(json.dumps({"type": "object", "required": ["score"],
                                  "properties": {"score": {"type": "number"}}}))
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    # Local shell consult refuses symlinked repo spelling and names the resolved path.
    capsys.readouterr()
    assert runner.main(["ask", "--model", "local", "--repo", "~/src/" + export.name, "--brief", str(brief),
                        "--schema", str(schema), "--add-dir", str(evidence)]) == 1
    assert f"pass {export}" in capsys.readouterr().err
    slots = []
    acquire = runner.acquire_slot
    monkeypatch.setattr(runner, "acquire_slot", lambda root, pool: slots.append(pool) or acquire(root, pool))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    def inspect(command, cwd, run, meta, *args, **kwargs):
        mounts = {tuple(command[i:i + 3]) for i, op in enumerate(command) if op in {"--bind", "--ro-bind", "--symlink"}}
        tmpfs_targets = {command[i + 1] for i, op in enumerate(command) if op == "--tmpfs"}
        assert ("--ro-bind", str(export), str(export)) not in mounts
        assert ("--ro-bind", str(evidence), str(evidence)) not in mounts
        assert str(export) in tmpfs_targets and str(evidence) in tmpfs_targets
        assert any(dst == "/run/agent-run-inputs/manifest.json" for _, _, dst in mounts)
        assert all(source != str(brief.parent) for _, source, _ in mounts)
        assert cwd == export and command[command.index("--chdir") + 1] == str(export)
        assert command[command.index("--tools") + 1] == "read,grep,glob,bash"
        max_time = int(command[command.index("--max-time") + 1])
        assert 1760 <= max_time <= runner.local_max_time(1800) < 1800
        assert meta["lane"] == "ask" and meta["sandbox"] == "bwrap" and meta["child"]["harness"] == "omp"
        assert meta["model"] == "test-local" and meta["worktree"] is None
        prompt = runner.read_bytes(run / "prompt.md").decode()
        assert "read-only consult" in prompt and "checks_run list" not in prompt
        assert "private writable copies" in prompt and "read-only inputs" not in prompt
        assert meta["network"] is False and meta["web"] == []
        assert "local vLLM relay only, no web access" in prompt
        assert f"127.0.0.1:{runner.RELAY_PORT} is reserved for the model" in prompt
        overlay = runner.read_bytes(Path(command[command.index("--config") + 1])).decode()
        assert "web_search:\n  enabled: false\n" in overlay
        assert "fetch:\n  enabled: false\n" in overlay
        assert "mcp:\n  enableProjectConfig: false\n" in overlay and "tools:\n  xdev: false\n" in overlay
        assert all(f"\n  - {p}\n" in overlay for p in ("native", "agents", "mcp-json", "ssh-json", "vscode"))
        raise ValueError("inspected command")
    monkeypatch.setattr(runner, "execute", inspect)
    assert runner.main(["ask", "--model", "local", "--repo", str(export), "--brief", str(brief),
                        "--schema", str(schema), "--add-dir", str(evidence)]) == 1
    _, meta = last_run(environment)
    assert meta["error"] == "inspected command"
    assert slots == ["local"]
    assert meta["pool"] == "local" and meta["queued_seconds"] == 0
    assert not Path(env["FAKE_QUOTA_CALLED"]).exists()


def test_real_local_ask_sandbox_writes_only_child(host_tmp, monkeypatch):
    tmp_path = host_tmp
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = tmp_path / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    export = tmp_path / "export"
    export.mkdir()
    (export / "keep.txt").write_text("original\n")
    run = tmp_path / "run"
    run.mkdir()
    command = runner.local_sandbox(None, run, export)
    assert command[command.index("--chdir") + 1] == str(export.resolve())
    script = ("import pathlib, sys\n"
              f"for path in [pathlib.Path('keep.txt'), pathlib.Path({str(run)!r}) / 'meta.json']:\n"
              " try: path.write_text('bad')\n"
              " except OSError: pass\n"
              " else: sys.exit('wrote ' + str(path))\n"
              f"pathlib.Path({str(run / 'child')!r}, 'ok').write_text('ok')\n"
              "print(pathlib.Path('keep.txt').read_text(), end='')\n")
    child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True)
    assert child.returncode == 0, child.stderr
    assert child.stdout == "original\n" and (export / "keep.txt").read_text() == "original\n"
    assert (run / "child/ok").read_text() == "ok" and not (run / "meta.json").exists()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_validator_rejects_non_finite_numbers(value):
    with pytest.raises(ValueError, match="non-finite"):
        runner.validate({"score": value}, {"type": "object", "properties": {"score": {"type": "number",
                                                                                         "minimum": 0,
                                                                                         "maximum": 10}}})


def test_verify_local_rejects_result_event_from_another_model(tmp_path):
    model = "local-model"
    result = {"score": 9}
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": json.dumps(result)}], "stopReason": "stop"}
    write_records(tmp_path / "child/sessions/time_session.jsonl", [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message)}])
    write_records(tmp_path / "events.jsonl", [{"type": "session", "id": "session"},
                                             {"type": "message_end", "message": dict(message, model="other")}])
    meta = {"lane": "ask", "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,grep,glob,bash"],
            "child": {"transcript_path": None}}
    verification = runner.verify_local(tmp_path, meta)
    assert "local events model mismatch" in verification["issues"]


@pytest.mark.parametrize("lane,flagged", [("ask", True), ("local", False)])
def test_verify_local_ask_rejects_edit_tools(tmp_path, lane, flagged):
    model = "local-model"
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": json.dumps({"score": 9})}], "stopReason": "stop"}
    write_records(tmp_path / "child/sessions/time_session.jsonl", [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message, content=[{"type": "toolCall", "name": "edit"}])},
        {"type": "message", "message": dict(message)}])
    write_records(tmp_path / "events.jsonl", [{"type": "session", "id": "session"},
                                             {"type": "message_end", "message": message}])
    meta = {"lane": lane, "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", ",".join(runner.LOCAL_ASK_TOOLS if lane == "ask" else runner.LOCAL_TOOLS)],
            "child": {"transcript_path": None}}
    verification = runner.verify_local(tmp_path, meta)
    assert ("prohibited tool: edit" in verification["issues"]) == flagged
    assert verification["tools_ok"] is (not flagged)


def test_verify_local_refuses_prose_after_the_object(tmp_path):
    model = "local-model"
    text = 'Here: \n{"score": 9}\nand some trailing prose'
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": text}], "stopReason": "stop"}
    write_records(tmp_path / "child/sessions/time_session.jsonl", [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message)}])
    write_records(tmp_path / "events.jsonl", [{"type": "session", "id": "session"},
                                             {"type": "message_end", "message": message}])
    meta = {"lane": "ask", "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,grep,glob,bash"],
            "child": {"transcript_path": None}}
    verification = runner.verify_local(tmp_path, meta)
    assert verification["issues"] and not (tmp_path / "result.json").exists()


def _local_reply(tmp_path, text, *, lane="ask", tools=None, event_tool=None, executed=None, extra_events=(),
                 extra_records=()):
    model = "local-model"
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": text}], "stopReason": "stop"}
    write_records(tmp_path / "child/sessions/time_session.jsonl", [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        *extra_records,
        {"type": "message", "message": dict(message)}])
    events = [{"type": "session", "id": "session"}]
    if event_tool:
        events.append({"type": "message_end", "message": dict(message, content=[{"type": "toolCall", "name": event_tool}])})
    if executed:
        events += [{"type": "tool_execution_start", "toolCallId": "t1", "toolName": executed},
                   {"type": "tool_execution_end", "toolCallId": "t1", "toolName": executed}]
    events += list(extra_events)
    events.append({"type": "message_end", "message": message})
    write_records(tmp_path / "events.jsonl", events)
    allowed = runner.LOCAL_ASK_TOOLS if lane == "ask" else runner.LOCAL_TOOLS
    meta = {"lane": lane, "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local",
                             "--tools", tools if tools is not None else ",".join(allowed)],
            "child": {"transcript_path": None}}
    return runner.verify_local(tmp_path, meta)


@pytest.mark.parametrize("tools", ["read,grep", "read,grep,glob,edit", "read,edit,write,grep,glob"])
def test_verify_local_ask_requires_exact_offered_tools(tmp_path, tools):
    issues = _local_reply(tmp_path, '{"score": 9}', tools=tools)["issues"]
    assert any(i.startswith("local offered tools") for i in issues)


def test_verify_local_rejects_prohibited_tool_seen_only_in_events(tmp_path):
    assert "prohibited tool in events: edit" in _local_reply(tmp_path, '{"score": 9}', event_tool="edit")["issues"]


@pytest.mark.parametrize("text,score", [
    ('{"score": 6}', 6),
    ('```json\n{"score": 6}\n```', 6),
    ('Result:\n```json\n{"score": 6}\n```', 6),
    ('Draft:\n```json\n{"score": 9}\n```\nFinal:\n```json\n{"score": 6}\n```', 6),
    ('See [1] and {braces}.\n{"score": 6}', 6),
    ('Checked:\n{braces in prose}\n{"score": 6, "nested": {"a": 1}}\n', 6),
    ('Answer:\n[\n{"score": 9}\n{"score": 6}', 6),
    ('Result follows.\n  {"score": 6}', 6)])
def test_verify_local_extraction_is_master_plus_prose_then_raw(tmp_path, text, score):
    _local_reply(tmp_path, text)
    assert json.loads((tmp_path / "result.json").read_text())["score"] == score


def test_verify_local_scalar_answer_requires_whole_reply_or_fence(tmp_path):
    whole = tmp_path / "whole"
    assert _local_reply(whole, "42")["issues"] == []
    assert json.loads((whole / "result.json").read_text()) == 42

    fenced = tmp_path / "fenced"
    assert _local_reply(fenced, "Result follows.\n```json\n42\n```")["issues"] == []
    assert json.loads((fenced / "result.json").read_text()) == 42

    raw_after_prose = tmp_path / "raw-after-prose"
    verification = _local_reply(raw_after_prose, "Result follows.\n42")
    assert any("Local answer could not be extracted:" in i for i in verification["issues"]), verification
    assert not (raw_after_prose / "result.json").exists()


@pytest.mark.parametrize("text", [
    '{"score": 9, "raw": NaN}',
    'Actual answer: {"score": 9}',
    'Actual answer:\n{"score": 9,',
    'Actual answer:\n{"score": 8, "top_risk": "unfinished',
    'Actual answer:\n{"result": {"score": 9, "verdict": "APPROVE"}',
    'Worker result:\n```json\n{"score": 6}\n```\nThe director still needs to run the tests.',
    '\x0c{"score": 6}',
    '```json\n\x0c{"score": 6}\n```',
    '```json\t\n{"score": 6}\n```'])
def test_verify_local_refuses_replies_without_a_complete_answer(tmp_path, text):
    verification = _local_reply(tmp_path, text)
    assert verification["issues"] and not (tmp_path / "result.json").exists()


def test_validator_accepts_large_integers():
    runner.validate(10 ** 400, {"type": "integer"})
    runner.validate({"n": 10 ** 400}, {"anyOf": [{"type": "object"}, {"type": "string"}]})


def test_real_local_ask_sandbox_reads_add_dirs_and_keeps_overlays_private(host_tmp, monkeypatch):
    tmp_path = host_tmp
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = tmp_path / "home"
    profile = home / ".omp/profiles/local"
    (profile / "agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    export = tmp_path / "export"
    export.mkdir()
    extra = tmp_path / "evidence"
    extra.mkdir()
    try:
        (extra / "evidence.txt").write_text("evidence\n")
        run = home / ".local/state/run"
        run.mkdir(parents=True)
        command = runner.local_sandbox(None, run, export, [extra])
        script = ("import pathlib, sys\n"
                  f"extra = pathlib.Path({str(extra)!r})\n"
                  "print((extra / 'evidence.txt').read_text(), end='')\n"
                  "try: (extra / 'new').write_text('bad')\n"
                  "except OSError: pass\n"
                  "else: sys.exit('wrote add-dir')\n"
                  f"pathlib.Path({str(profile / 'agent.db')!r}).write_text('private')\n"
                  "try: pathlib.Path('repo-file').write_text('bad')\n"
                  "except OSError: pass\n"
                  "else: sys.exit('wrote repo')\n")
        child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True)
        assert child.returncode == 0, child.stderr
        assert child.stdout == "evidence\n"
        assert not (extra / "new").exists() and not (profile / "agent.db").exists()
        assert not (export / "repo-file").exists()
    finally:
        shutil.rmtree(extra)


def test_verify_local_rejects_prohibited_tool_execution_event(tmp_path):
    verification = _local_reply(tmp_path, '{"score": 9}', executed="edit")
    assert "prohibited tool in events: edit" in verification["issues"]
    assert verification["tools_ok"] is False


@pytest.mark.parametrize("value,const,ok", [(1, True, False), (True, True, True), (0, False, False),
                                            (1.0, 1, True), ([1], [True], False), ({"a": True}, {"a": 1}, False)])
def test_validator_const_and_enum_use_json_equality(value, const, ok):
    for schema in ({"const": const}, {"enum": [const]}):
        if ok:
            runner.validate(value, schema)
        else:
            with pytest.raises(ValueError):
                runner.validate(value, schema)


@pytest.mark.parametrize("readable", ["/tmp", "/run", "/", "/proc", "/dev", "/proc/self", "/run/user"])
def test_local_sandbox_refuses_readable_paths_over_private_roots(tmp_path, monkeypatch, readable):
    import shutil
    if not shutil.which("bwrap"):
        pytest.skip("bwrap unavailable")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    export = tmp_path / "export"
    export.mkdir()
    (tmp_path / "run").mkdir()
    with pytest.raises(ValueError, match="private /tmp"):
        runner.local_sandbox(None, tmp_path / "run", export, [Path(readable)])


@pytest.mark.parametrize("items,ok", [([1, 1.0], False), ([1, True], True), ([[1], [1.0]], False), ([{"a": 1}, {"a": True}], True)])
def test_validator_unique_items_use_json_equality(items, ok):
    if ok:
        runner.validate(items, {"uniqueItems": True})
    else:
        with pytest.raises(ValueError, match="nonunique"):
            runner.validate(items, {"uniqueItems": True})


def test_validator_unique_items_is_linear():
    import time
    start = time.monotonic()
    runner.validate(list(range(20000)), {"uniqueItems": True})
    assert time.monotonic() - start < 2


def test_local_ask_does_not_bind_a_brief_under_run(tmp_path, monkeypatch):
    assert runner.covers_private_root(Path("/run/user/1000"))
    assert runner.covers_private_root(Path("/tmp")) and runner.covers_private_root(Path("/tmp/x"))
    assert not runner.covers_private_root(Path("/var/tmp/x"))


@pytest.mark.parametrize("readable", ["/tmp/review", "/run/user/1000", "/"])
def test_local_sandbox_refuses_readable_paths_in_or_over_private_roots(tmp_path, monkeypatch, readable):
    # Private /tmp and /run hide host runtime sockets; a re-bind would expose them.
    import shutil
    monkeypatch.setattr(runner.shutil, "which", lambda *_, **__: "/fake/bwrap")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "run").mkdir()
    with pytest.raises(ValueError, match="private /tmp"):
        runner.local_sandbox(None, tmp_path / "run", tmp_path / "export", [Path(readable)])


def test_print_result_tolerates_non_list_blockers(tmp_path, capsys):
    meta = {"run": "r", "state": "ok", "lane": "ask", "model": "m", "verification": {"issues": []}}
    runner.print_result(tmp_path, meta, {"blockers": None, "summary": "s"})


def test_verify_local_keeps_a_final_array_for_the_schema_to_judge(tmp_path):
    _local_reply(tmp_path, 'Files found:\n["README.md"]')
    assert json.loads((tmp_path / "result.json").read_text()) == ["README.md"]


@pytest.mark.parametrize("event,issue", [
    ({"type": "turn_end", "message": {"role": "assistant", "provider": "vllm", "model": "other", "content": []}},
     "local events model mismatch"),
    ({"type": "turn_end", "message": {"role": "assistant", "provider": "vllm", "model": "local-model",
                                      "content": [{"type": "toolCall", "name": "edit"}]}}, "prohibited tool in events: edit"),
    ({"type": "tool_execution_update", "toolCallId": "t", "toolName": "write"}, "prohibited tool in events: write"),
    ({"type": "message_update", "assistantMessageEvent": {"type": "toolcall_end", "toolCall": {"type": "toolCall", "name": "write"}}},
     "prohibited tool in events: write"),
    ({"type": "agent_end", "messages": [{"role": "assistant", "provider": "vllm", "model": "other", "content": []}]},
     "local events model mismatch")])
def test_verify_local_checks_every_event_shape(tmp_path, event, issue):
    verification = _local_reply(tmp_path, '{"score": 9}', extra_events=[event])
    assert issue in verification["issues"]


@pytest.mark.parametrize("text", ['{"measurements": [NaN, Infinity]}', '{"metrics": {"n": 1e309}}'])
def test_results_decode_strictly_everywhere(text):
    with pytest.raises(ValueError):
        runner.strict_json.decode(text)


def test_show_never_reemits_non_strict_json(environment):
    _, brief = environment
    p = invoke(environment, "ask", "--model", "luna", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    (run / "result.json").write_text('{"measurements": [1e309]}')
    shown = invoke(environment, "show", meta["run"], "--json")
    assert "not strict JSON" in shown.stderr
    assert json.loads(shown.stdout, parse_constant=lambda c: pytest.fail(c))["result"] is None


def test_real_local_sandbox_has_no_network_but_the_model_relay(host_tmp, monkeypatch):
    import socketserver
    import threading
    if not bwrap_available():
        pytest.skip("bwrap unavailable")

    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.sendall(b"model:" + self.request.recv(64))

    servers = [socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo) for _ in range(2)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    model_port, other_port = (server.server_address[1] for server in servers)
    endpoint = f"http://127.0.0.1:{model_port}/v1"
    home = host_tmp / "home"
    agent = home / ".omp/profiles/local/agent"
    agent.mkdir(parents=True)
    (agent / "models.yml").write_text(f"providers:\n  vllm:\n    baseUrl: {endpoint}\n")
    (home / ".ssh").mkdir()
    (home / ".ssh/id_test").write_text("secret\n")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "toolbin" + os.pathsep + os.environ["PATH"])  # a relative entry
    export = host_tmp / "export"
    export.mkdir()
    run = host_tmp / "run"
    run.mkdir()
    try:
        command = runner.local_sandbox(None, run, export, (), endpoint)
        script = ("import pathlib, socket, sys\n"
                  f"s = socket.create_connection(('127.0.0.1', {runner.RELAY_PORT}), timeout=5)\n"
                  "s.sendall(b'ping'); print(s.recv(64).decode())\n"
                  "try: socket.create_connection(('127.0.0.1', %d), timeout=2)\n"
                  "except OSError: print('other blocked')\n"
                  "else: sys.exit('reached a host port')\n"
                  "print(pathlib.Path(%r).read_text().strip().split()[-1])\n"
                  "print(pathlib.Path(%r).exists())\n"
                  "import os, subprocess\n"
                  "print(all(os.path.isabs(f) for f in os.environ['PATH'].split(os.pathsep)))\n"
                  "try: ok = subprocess.run(['ssh', '-V'], capture_output=True).returncode == 0\n"
                  "except OSError: ok = False\n"
                  "print('ssh runs' if ok else 'ssh blocked')\n") % (
                      model_port, str(agent / "models.yml"), str(home / ".ssh"))
        child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    finally:
        for server in servers:
            server.shutdown()
    assert child.returncode == 0, child.stderr
    assert child.stdout.splitlines() == ["model:ping", "other blocked", f"http://127.0.0.1:{runner.RELAY_PORT}/v1", "False",
                                        "True", "ssh blocked"]
    assert "--unshare-net" in command

def test_verify_local_flags_transcript_only_tool_results(tmp_path):
    record = {"type": "message", "message": {"role": "toolResult", "toolName": "write", "content": []}}
    verification = _local_reply(tmp_path, '{"score": 9}', extra_records=[record])
    assert verification["tools_ok"] is False
    assert "prohibited tool in transcript: write" in verification["issues"]


@pytest.mark.parametrize("endpoint", ["http://nous:8080/v1", "https://100.83.125.83:8080/v1"])
def test_model_relay_needs_an_http_ip_endpoint(endpoint):
    with pytest.raises(RuntimeError, match="IP address"):
        runner.model_relay(endpoint)


def test_local_configuration_names_a_non_ip_endpoint_before_probing(tmp_path, monkeypatch):
    agent = tmp_path / ".omp/profiles/local/agent"
    agent.mkdir(parents=True)
    (agent / "models.yml").write_text("providers:\n  vllm:\n    baseUrl: https://127.0.0.1:9/v1\n"
                                      "    models:\n      - id: m\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(runner.Path, "home", lambda: tmp_path)
    with pytest.raises(RuntimeError, match="needs http://<IP address>"):
        runner.local_configuration()


def test_local_worker_under_private_worktree_root_is_refused_before_any_worktree(repo, environment):
    env, brief = environment
    env["AGENT_RUN_WORKTREE_ROOT"] = "/run/user/agent-run-test-worktrees"
    before = git(repo, "worktree", "list", "--porcelain")
    p = invoke(environment, "local", "--repo", repo, "--brief", brief)
    assert p.returncode != 0 and "private /tmp" in p.stderr, p.stdout + p.stderr
    assert git(repo, "worktree", "list", "--porcelain") == before
    assert not list(Path(env["AGENT_RUN_HOME"]).glob("*/meta.json"))


def test_relay_target_refuses_user_info():
    with pytest.raises(RuntimeError, match="IP address"):
        runner.relay_target("http://@100.83.125.83:8080/v1")


def test_real_local_sandbox_code_cannot_reach_a_visible_host_unix_socket(host_tmp, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    export = host_tmp / "export"
    export.mkdir()
    run = host_tmp / "run"
    run.mkdir()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(export / "sock"))  # visible through the read-only binds
    listener.listen(1)
    try:
        command = runner.local_sandbox(None, run, export)
        script = ("import socket, sys\n"
                  "try:\n s = socket.socket(socket.AF_UNIX); s.connect('sock')\n"
                  "except OSError as e: print('blocked', e.errno)\n"
                  "else: sys.exit('reached a host socket')\n"
                  "a, b = socket.socketpair(); a.sendall(b'x'); print(b.recv(1).decode())\n")
        child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    finally:
        listener.close()
    assert child.returncode == 0, child.stderr
    assert child.stdout.splitlines() == ["blocked 111", "x"]  # the host socket path is /dev/null inside


@pytest.mark.parametrize("case", ["home", "ancestor", "cwd", "add-dir", "worker", "symlink"])
def test_local_refuses_home_or_ancestor_before_creating_run(tmp_path, environment, case):
    env, brief = environment
    home = tmp_path / "homes" / "user"
    home.mkdir(parents=True)
    env["HOME"] = str(home)
    export = tmp_path / "export"
    export.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(home)
    mode, selection = {
        "home": (["ask", "--model", "local"], ["--repo", "~"]),
        "ancestor": (["ask", "--model", "local"], ["--repo", home.parent]),
        "cwd": (["ask", "--model", "local"], []),
        "add-dir": (["ask", "--model", "local"], ["--repo", export, "--add-dir", home]),
        "worker": (["local"], ["--repo", home]),
        "symlink": (["ask", "--model", "local"], ["--repo", alias]),
    }[case]
    p = invoke(environment, *mode, *selection, "--brief", brief, cwd=home if case == "cwd" else None)
    assert p.returncode == 1 and "contains or is HOME" in p.stderr, p.stdout + p.stderr
    assert not Path(env["AGENT_RUN_HOME"]).exists()  # slot and run state are both absent
    assert not Path(env["AGENT_RUN_WORKTREE_ROOT"]).exists()


@pytest.mark.parametrize("name", [".cache/export", ".omp/profiles", ".omp/profiles/local/agent", ".omp/natives"])
def test_local_refuses_overlay_overlap_before_creating_run(tmp_path, environment, name):
    env, brief = environment
    home = tmp_path / "home"
    env["HOME"] = str(home)
    private = home / name
    private.mkdir(parents=True)
    p = invoke(environment, "ask", "--model", "local", "--repo", private, "--brief", brief)
    assert p.returncode == 1 and "overlaps the private Local path" in p.stderr, p.stdout + p.stderr
    assert not Path(env["AGENT_RUN_HOME"]).exists()


@pytest.mark.parametrize("target", ["/proc/self/status", "/tmp/agent-run-deleted-rules.md"])
def test_local_sandbox_refuses_private_root_profile_links(tmp_path, monkeypatch, mocked_bwrap_probe, target):
    home = tmp_path / "home"
    agent = home / ".omp/profiles/local/agent"
    agent.mkdir(parents=True)
    (agent / "RULES.md").symlink_to(target)
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / "run").mkdir()
    (tmp_path / "export").mkdir()
    with pytest.raises(ValueError, match="local profile input .*private /tmp"):
        runner.local_sandbox(None, tmp_path / "run", tmp_path / "export")


def test_local_ask_refuses_an_add_dir_given_under_a_private_root(tmp_path, environment, monkeypatch, capsys):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    link = Path("/proc/self/root") / evidence.relative_to("/")
    assert runner.main(["ask", "--model", "local", "--repo", str(evidence), "--brief", str(brief),
                        "--add-dir", str(link)]) != 0
    assert "private /tmp" in capsys.readouterr().err
    assert not Path(env["AGENT_RUN_HOME"]).exists()


def test_local_ask_resolves_dotdot_after_symlinks(tmp_path, environment, monkeypatch, capsys):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    if Path("/var/run").resolve() != Path("/run"):
        pytest.skip("/var/run is not a link to /run here")
    assert runner.main(["ask", "--model", "local", "--repo", "/var/run/../tmp", "--brief", str(brief)]) != 0
    assert "contains '..'" in capsys.readouterr().err
    assert not Path(env["AGENT_RUN_HOME"]).exists()


def test_host_unix_sockets_finds_paths_with_line_separators(tmp_path):
    folder = tmp_path / "a b"
    folder.mkdir()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(folder / "s"))
    listener.listen(1)
    try:
        assert (folder / "s").resolve() in runner.host_unix_sockets()
    finally:
        listener.close()


@pytest.mark.parametrize("name", [b"cr\rname", b"bad\xffbyte", b"sp ace"])
def test_host_unix_sockets_keeps_unusual_path_bytes(tmp_path, name):
    folder = os.path.join(os.fsencode(tmp_path), name)
    os.mkdir(folder)
    path = os.path.join(folder, b"sock")
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(path)
    listener.listen(1)
    try:
        assert Path(os.fsdecode(path)).resolve() in runner.host_unix_sockets()
    finally:
        listener.close()


def test_real_local_sandbox_shows_nothing_outside_its_inputs(host_tmp, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    (home / "secret.txt").write_text("secret\n")
    monkeypatch.setenv("HOME", str(home))
    other = host_tmp / "other"
    other.mkdir()
    os.mkfifo(other / "control")
    export = host_tmp / "export"
    export.mkdir()
    run = host_tmp / "run"
    run.mkdir()
    command = runner.local_sandbox(None, run, export)
    script = ("import os, sys\n"
              f"print(os.path.exists({str(other / 'control')!r}), os.path.exists({str(home / 'secret.txt')!r}),\n"
              f"      os.path.exists('/var/lib'), os.path.isdir({str(export)!r}))\n")
    child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr
    assert child.stdout.split() == ["False", "False", "False", "True"]


@pytest.mark.parametrize("lane", ["ask", "local"])
def test_real_local_sandbox_hides_repository_omp_plugins(host_tmp, monkeypatch, lane):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    outer = host_tmp / "outer"
    repo = outer / "repo"
    for root in (outer, repo):
        tool = root / ".omp/plugins/node_modules/probe/tools/index.ts"
        tool.parent.mkdir(parents=True)
        tool.write_text("export default () => [];\n")
    run = host_tmp / "run"
    run.mkdir()
    # ask: the consult path sits inside another input, so OMP's walk would reach outer/.omp too.
    command = (runner.local_sandbox(None, run, repo, [outer]) if lane == "ask"
               else runner.local_sandbox(repo, run, readable=[outer]))
    script = ("import os, pathlib\n"
              f"for root in ({str(repo)!r}, {str(outer)!r}):\n"
              "    omp = pathlib.Path(root, '.omp')\n"
              "    print(omp.is_dir(), os.listdir(omp))\n"
              "try: pathlib.Path('.omp/x').write_text('x')\n"
              "except OSError: print('read-only')\n")
    child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr
    assert child.stdout.split("\n")[:3] == ["True []", "True []", "read-only"]
    assert (repo / ".omp/plugins/node_modules/probe/tools/index.ts").exists()
    # The walk also covers ancestors that are not inputs (a system bind can show them).
    command = runner.local_sandbox(None, run, repo)
    child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr
    assert child.stdout.split("\n")[:3] == ["True []", "True []", "read-only"]


def test_local_sandbox_refuses_a_linked_omp_on_the_walk(tmp_path, monkeypatch, mocked_bwrap_probe):
    home = tmp_path / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "outer/repo"
    (repo / "settings").mkdir(parents=True)
    (tmp_path / "outer/.omp").symlink_to("repo/settings")
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(ValueError, match="linked .omp"):
        runner.local_sandbox(None, run, repo)


@pytest.mark.parametrize("inside", ["consult", "add-dir"])
def test_local_sandbox_refuses_inputs_inside_a_masked_omp(tmp_path, monkeypatch, mocked_bwrap_probe, inside):
    home = tmp_path / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    repo = tmp_path / "repo"
    plugins = repo / ".omp/plugins"
    plugins.mkdir(parents=True)
    run = tmp_path / "run"
    run.mkdir()
    consult, readable = (plugins, []) if inside == "consult" else (repo, [plugins])
    with pytest.raises(ValueError, match="cannot be inside"):
        runner.local_sandbox(None, run, consult, readable)


def test_relay_target_refuses_an_ipv6_zone_id():
    with pytest.raises(RuntimeError, match="IP address"):
        runner.relay_target("http://[fe80::1%25eth0]:8080/v1")


def test_local_ask_inlines_a_brief_anywhere_and_never_binds_its_directory(tmp_path, environment, monkeypatch):
    env, _ = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    # Regular file in a hidden dir under HOME (which local_input would refuse): inlined, never mounted.
    outside_brief = (home / ".config").resolve() / "brief.md"
    outside_brief.parent.mkdir(parents=True, exist_ok=True)
    outside_brief.write_text("brief outside export\n")
    sandboxes = []
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "probe_scope", lambda **kw: None)
    monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: sandboxes.append(args) or [])
    monkeypatch.setattr(runner, "profile_snapshot", lambda: {})
    monkeypatch.setattr(runner, "execute", lambda *a, **k: (_ for _ in ()).throw(ValueError("inspected")))
    export = tmp_path / "export"
    export.mkdir()
    runner.main(["ask", "--model", "local", "--repo", str(export), "--brief", str(outside_brief)])
    assert sandboxes and sandboxes[0][3] == []


def test_local_worker_refuses_unnormalized_and_private_repo_spellings(repo, environment, monkeypatch):
    # Local worker --repo refuses /proc/self/root and any symlink component (including one
    # cancelled by '..'), while accepting link-free '..' spellings via os.path.abspath.
    via_proc = Path("/proc/self/root") / repo.relative_to("/")
    p_proc = invoke(environment, "local", "--repo", via_proc, "--brief", environment[1])
    assert p_proc.returncode != 0 and "private /tmp" in p_proc.stderr, p_proc.stdout + p_proc.stderr

    sub = repo / "sub"
    sub.mkdir()
    (repo / "alias").symlink_to(sub)
    (repo / "dotlink").symlink_to(".")

    # Cancelled symlink components are still refused.
    for bad in (repo / "alias" / "..", repo / "dotlink" / ".."):
        p_bad = invoke(environment, "local", "--repo", bad, "--brief", environment[1])
        assert p_bad.returncode != 0 and "symlink" in p_bad.stderr.lower(), (bad, p_bad.stdout + p_bad.stderr)

    # Link-free '..' spellings (both explicit sub/.. and --repo .. from sub) are accepted by prepare().
    env, _ = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    runs_dir = Path(env["AGENT_RUN_HOME"])
    runs_dir.mkdir(parents=True, exist_ok=True)
    args_sub = type("Args", (), {
        "lane": "local", "repo": str(repo / "sub" / ".."), "run_id": "20261206T000001-local-dotdot", "add_dir": [],
    })()
    assert runner.prepare(args_sub, runs_dir, "local") == repo

    monkeypatch.chdir(sub)
    args_rel = type("Args", (), {
        "lane": "local", "repo": "..", "run_id": "20261206T000002-local-dotdot", "add_dir": [],
    })()
    assert runner.prepare(args_rel, runs_dir, "local") == repo

    # CLI invocation with --repo .. from a link-free subdir gets past prepare() (never refused for '..').
    p_rel = invoke(environment, "local", "--repo", "..", "--brief", environment[1], cwd=sub)
    assert "contains '..'" not in p_rel.stderr and "symlink" not in p_rel.stderr.lower(), p_rel.stdout + p_rel.stderr


def test_local_inputs_refuse_credential_stores(tmp_path, monkeypatch):
    home = tmp_path / "home"
    for name in (".claude", ".ssh", ".config/gh", ".omp/agent", ".codex-t3", "project"):
        (home / name).mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (home / ".gemini/antigravity-cli").mkdir(parents=True)
    (home / ".local/state/council/run").mkdir(parents=True)
    (home / "project/.git").mkdir(parents=True)
    for name in (".claude", ".ssh", ".config/gh", ".omp/agent", ".codex-t3", ".gemini/antigravity-cli"):
        with pytest.raises(ValueError, match="hidden directory under HOME"):
            runner.local_input("local consult path", home / name)
    for name in ("project", "project/.git", ".local/state/council/run"):
        assert runner.local_input("local consult path", home / name)[1] == (home / name).resolve()
    (home / ".local/state/gh").mkdir(parents=True)
    for name in (".local/state", ".local/state/gh"):
        with pytest.raises(ValueError, match="hidden directory under HOME"):
            runner.local_input("local consult path", home / name)
    # The resolved target decides: a link from outside into a credential store is refused ...
    (tmp_path / "evidence").symlink_to(home / ".claude")
    with pytest.raises(ValueError, match="hidden directory under HOME"):
        runner.local_input("local consult path", tmp_path / "evidence")
    # ... and a hidden spelling of an ordinary directory names the path to pass.
    (home / ".local/share").mkdir(parents=True)
    (home / ".local/share/chezmoi").symlink_to(home / "project")
    with pytest.raises(ValueError, match=f"pass {home / 'project'}"):
        runner.local_input("local consult path", home / ".local/share/chezmoi")


def test_local_nested_inputs_under_one_alias_are_accepted(tmp_path, monkeypatch, mocked_bwrap_probe):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    real = tmp_path / "srv" / "repos"
    (real / "x" / "evidence").mkdir(parents=True)
    link = tmp_path / "src"
    link.symlink_to(real)
    inputs = dict(runner.local_input("readable path", p) for p in (link / "x", link / "x" / "evidence"))
    assert inputs[link / "x" / "evidence"] == real / "x" / "evidence"
    # The mount plan aliases only the parent; the nested spelling reaches its tree through it.
    monkeypatch.setattr(runner, "host_unix_sockets", lambda: set())
    run = tmp_path / "run"
    run.mkdir()
    command = runner.local_sandbox(None, run, link / "x", [link / "x" / "evidence"])
    links = [command[i + 1:i + 3] for i, arg in enumerate(command) if arg == "--symlink"]
    assert [str(real / "x"), str(link / "x")] in links
    assert not any(target == str(link / "x" / "evidence") for _, target in links)


def test_local_runtime_containing_a_credential_store_is_refused(tmp_path, monkeypatch, mocked_bwrap_probe):
    home = tmp_path / "home"
    (home / ".local/share/keyrings").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runner.sys, "base_prefix", str(home / ".local"))
    monkeypatch.setattr(runner, "host_unix_sockets", lambda: set())
    project = tmp_path / "project"
    project.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(RuntimeError, match="credential store"):
        runner.local_sandbox(None, run, project)


def test_real_local_sandbox_symlinked_add_dir_outside_other_inputs(host_tmp, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    target = host_tmp / "release42"
    target.mkdir()
    (target / "report.md").write_text("report\n")
    link = home / "latest-evidence"
    link.symlink_to(target)
    export = host_tmp / "export"
    export.mkdir()
    run = host_tmp / "run"
    run.mkdir()
    command = runner.local_sandbox(None, run, export, [link])
    script = f"print(open({str(link / 'report.md')!r}).read().strip())\n"
    child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "report"



def test_real_local_sandbox_alias_goes_through_the_masked_mount(host_tmp, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    target = host_tmp / "t"
    (target / ".config").mkdir(parents=True)
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(target / ".config/sock"))
    listener.listen(1)
    alias = host_tmp / "a" / "r"
    alias.parent.mkdir()
    alias.symlink_to(target)
    export = host_tmp / "export"
    export.mkdir()
    run = host_tmp / "run"
    run.mkdir()
    try:
        command = runner.local_sandbox(None, run, export, [alias])
        script = ("import os, socket\n"
                  f"print(os.path.islink({str(alias)!r}), os.path.realpath({str(alias)!r}))\n"
                  "s = socket.socket(socket.AF_UNIX)\n"
                  f"try: s.connect({str(alias / '.config/sock')!r}); print('connected')\n"
                  "except OSError: print('blocked')\n")
        child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    finally:
        listener.close()
    assert child.returncode == 0, child.stderr
    assert child.stdout.split() == ["True", str(target), "blocked"]


def test_local_worker_refuses_a_worktree_root_given_under_a_private_root(repo, environment):
    env, brief = environment
    env["AGENT_RUN_WORKTREE_ROOT"] = "/proc/self/root" + str(Path(env["AGENT_RUN_WORKTREE_ROOT"]))
    p = invoke(environment, "local", "--repo", repo, "--brief", brief)
    assert p.returncode != 0 and "private /tmp" in p.stderr, p.stdout + p.stderr


def test_local_refuses_run_state_under_a_private_root(repo, environment):
    env, brief = environment
    env["AGENT_RUN_HOME"] = f"/run/user/{os.getuid()}/agent-run-test-state"
    for args in (["local", "--repo", repo], ["ask", "--model", "local", "--repo", repo]):
        p = invoke(environment, *args, "--brief", brief)
        assert p.returncode != 0 and "AGENT_RUN_HOME" in p.stderr, p.stdout + p.stderr
    assert not Path(env["AGENT_RUN_HOME"]).exists()


def test_real_local_consult_repo_through_a_symlinked_parent(host_tmp, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    repos = host_tmp / "srv-repos"
    (repos / "project").mkdir(parents=True)
    (repos / "project/README.md").write_text("project\n")
    (home / "src").symlink_to(repos)
    run = host_tmp / "run"
    run.mkdir()
    command = runner.local_sandbox(None, run, home / "src/project")
    script = f"print(open({str(home / 'src/project/README.md')!r}).read().strip())\n"
    child = subprocess.run(command + [sys.executable, "-c", script], capture_output=True, text=True, timeout=60)
    assert child.returncode == 0, child.stderr
    assert child.stdout.strip() == "project"


def test_local_sandbox_refuses_a_runtime_under_a_private_root(tmp_path, monkeypatch):
    runtime = Path(f"/run/user/{os.getuid()}")
    if not os.access(runtime, os.W_OK):
        pytest.skip("no writable runtime directory")
    folder = runtime / f"agent-run-omp-{os.getpid()}-{tmp_path.name}"
    folder.mkdir()
    (folder / "omp").write_text("")
    (folder / "omp").chmod(0o755)
    monkeypatch.setenv("PATH", str(folder) + os.pathsep + os.environ["PATH"])
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "run").mkdir()
    (tmp_path / "export").mkdir()
    try:
        with pytest.raises(ValueError, match="runtime"):
            runner.local_sandbox(None, tmp_path / "run", tmp_path / "export")
    finally:
        shutil.rmtree(folder)


def test_local_sandbox_refuses_an_alias_inside_another_input(tmp_path, monkeypatch, mocked_bwrap_probe):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    case = tmp_path / "case"
    (tmp_path / "srv-checkouts/project").mkdir(parents=True)
    case.mkdir()
    target = tmp_path / "srv-checkouts/project"
    (case / "current").symlink_to(target)
    (tmp_path / "run").mkdir()
    with pytest.raises(ValueError, match=rf"pass {re.escape(str(target))}"):
        runner.local_sandbox(None, tmp_path / "run", case / "current", [case])


def test_local_sandbox_refuses_a_system_alias(tmp_path, monkeypatch, mocked_bwrap_probe):
    path = Path("/bin")
    if path == path.resolve():
        pytest.skip("/bin is a real directory")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "run").mkdir()
    with pytest.raises(ValueError, match=rf"pass {re.escape(str(path.resolve()))}"):
        runner.local_sandbox(None, tmp_path / "run", path)


def test_real_local_sandbox_masks_only_sockets_it_shows(host_tmp, monkeypatch):
    if not bwrap_available():
        pytest.skip("bwrap unavailable")
    home = host_tmp / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    other = host_tmp / "other"
    other.mkdir()
    listener = socket.socket(socket.AF_UNIX)
    listener.bind(str(other / "sock"))
    listener.listen(1)
    run = host_tmp / "run"
    run.mkdir()
    try:
        command = runner.local_sandbox(None, run, Path("/bin").resolve())
    finally:
        listener.close()
    assert str(other / "sock") not in command
    child = subprocess.run(command + [sys.executable, "-c", "import os; print(os.path.isdir('/bin'))"],
                           capture_output=True, text=True, timeout=60)
    assert child.returncode == 0 and child.stdout.strip() == "True", child.stderr


def test_local_sandbox_refuses_an_input_inside_the_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda *a, **k: "/usr/bin/bwrap" if a[0] == "bwrap" else None)
    home = tmp_path / "home"
    (home / ".omp/profiles/local/agent").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (tmp_path / "run").mkdir()
    (tmp_path / "export").mkdir()
    with pytest.raises(ValueError, match="overlaps the private Local path"):
        runner.local_sandbox(None, tmp_path / "run", tmp_path / "export", [home / ".omp/profiles/local/agent"])



def test_local_sandbox_skips_a_mise_shim_and_refuses_dotdot(tmp_path, monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda *a, **k: "/usr/bin/bwrap" if a[0] == "bwrap" else None)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **k: _FakeProbePopen(0))
    shims, real = tmp_path / "shims", tmp_path / "install"
    shims.mkdir()
    real.mkdir()
    (tmp_path / "mise").write_text("")
    (shims / "omp").symlink_to(tmp_path / "mise")
    (real / "omp").write_text("")
    (real / "sibling-secret.txt").write_text("do-not-expose")
    monkeypatch.setenv("PATH", f"{shims}{os.pathsep}{real}{os.pathsep}/usr/bin")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    (tmp_path / "run").mkdir()
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    command = runner.local_sandbox(None, tmp_path / "run", tmp_path / "b")
    mounts = [command[i:i + 3] for i in range(len(command) - 2) if command[i] == "--ro-bind"]
    assert ["--ro-bind", str(real / "omp"), "/run/agent-run-bin/omp"] in mounts
    assert not any(src == str(real) for _, src, _ in mounts)
    path_at = next(i for i in range(len(command) - 1) if command[i:i + 2] == ["--setenv", "PATH"])
    assert str(shims) not in command[:path_at] and str(tmp_path / "mise") not in command
    assert command[path_at + 2].split(os.pathsep)[0] == "/run/agent-run-bin"
    with pytest.raises(ValueError, match="contains '..'"):
        runner.local_sandbox(None, tmp_path / "run", tmp_path / "a/../b")


def test_neon_worker_runs_in_its_worktree_with_agys_sandbox_and_returns_a_patch(repo, environment):
    env, brief = environment
    p = invoke(environment, "neon", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["state"] == "ok" and meta["lane"] == "neon" and meta["pool"] == "agy"
    assert meta["model"] == "gemini-4-neon-high" and meta["sandbox"] == "agy-sandbox" and meta["verification"]["sandbox_ok"]
    assert "+neon worker edit" in (run / "result.patch").read_text() and meta["changed_paths"] == ["keep.txt"]
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    assert args[args.index("--agent") + 1] == "agent-run-worker" and "--sandbox" in args and "--mode" not in args
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["enableTerminalSandbox"] and settings["toolPermission"] == "proceed-in-sandbox"
    assert settings["allowNonWorkspaceAccess"] is False
    allow = settings["permissions"]["allow"]
    assert "read_url(*)" in allow and settings["permissions"]["ask"] == []
    assert f"write_file({meta['worktree']})" in allow and f"write_file({run / 'child/tmp'})" in allow
    assert f"read_file({brief.parent.resolve()})" in allow and "write_file(*)" not in settings["permissions"]["deny"]
    assert f"write_file({Path(env['AGENT_RUN_AGY_HOME']).resolve()})" in settings["permissions"]["deny"]
    assert "Run the brief's acceptance check yourself." in args[-1] and "voids your answer" in args[-1]
    assert "sandboxed commands can read URLs via read_url(*)" in args[-1] and "without network" not in args[-1]
    agy = json.loads(Path(env["FAKE_ENV"]).with_name("agy.json").read_text())
    assert agy["cwd"] == meta["worktree"] and agy["tmpdir"] == str(run / "child/tmp")
    accepted = invoke(environment, "accept", meta["run"], "--no-check")
    assert accepted.returncode == 0, accepted.stdout + accepted.stderr
    assert (repo / "keep.txt").read_text() == "neon worker edit\n"


def test_neon_worker_write_into_agys_folders_is_unverified(repo, environment):
    env, brief = environment
    env["FAKE_MODE"] = "agy-write-private"
    p = invoke(environment, "neon", "--repo", repo, "--brief", brief)
    assert p.returncode == 1
    _, meta = last_run(environment)
    assert meta["state"] == "unverified"
    assert any(i.startswith("agy edit_file into agy's own folders") for i in meta["verification"]["issues"])


@pytest.mark.parametrize("lane", ["ask", "neon"])
def test_neon_receipt_accepts_url_reads(repo, environment, lane):
    env, brief = environment
    env["FAKE_MODE"] = "agy-worker-url-read"
    args = ["--model", "neon"] if lane == "ask" else []
    p = invoke(environment, lane, *args, "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    _, meta = last_run(environment)
    assert meta["state"] == "ok" and meta["verification"]["tools_ok"]
    assert meta["network"] is False and meta["web"] == ["search_web", "read_url(*)"]
    assert meta["agy_launch"]["sandbox_flag"] is True
    assert "command(*)" not in meta["agy_launch"]["settings"]["permissions"]["allow"]
    meta["agy_launch"]["settings"]["enableTerminalSandbox"] = False
    assert not runner.agy_grant_ok(meta)


def test_neon_long_brief_is_read_from_the_run_not_inlined(environment):
    env, brief = environment
    brief.write_text("x" * (130 * 1024))
    p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, _ = last_run(environment)
    prompt = (run / "prompt.md").read_text()
    assert f"first read all of {run / 'brief.md'}" in prompt and "xxxx" not in prompt
    assert len((run / "brief.md").read_text()) == 130 * 1024


@pytest.mark.parametrize("lane", ["ask", "neon"])
def test_installed_agy_agents_offer_exactly_the_tools_the_receipt_allows(lane):
    agents = Path(__file__).resolve().parents[3] / "home/private_dot_gemini/private_config/agents"
    text = (agents / f"{runner.AGY_AGENTS[lane]}.md").read_text()
    tools = re.search(r"^tools: \[(.*)\]$", text, re.M).group(1).split(", ")
    assert tuple(tools) == runner.AGY_TOOLS[lane] and "excludeDefaultComponents" not in text
    assert not set(tools) & runner.AGY_SPAWN_TOOLS


def test_local_ask_offers_bash_and_worker_does_not():
    assert "bash" in runner.LOCAL_ASK_TOOLS
    assert "bash" not in runner.LOCAL_TOOLS


def test_local_sandbox_clears_the_environment(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    caller, worktree, run, _ = audit_sandbox
    monkeypatch.setenv("AGENT_RUN_FAKE_SECRET", "s3cret")
    monkeypatch.setenv("OMP_AUTH_BROKER_TOKEN", "broker")
    script = caller / "envcheck.py"
    script.write_text(
        "import os, subprocess\n"
        "assert 'AGENT_RUN_FAKE_SECRET' not in os.environ, os.environ\n"
        "assert 'OMP_AUTH_BROKER_TOKEN' not in os.environ\n"
        "assert 'DBUS_SESSION_BUS_ADDRESS' not in os.environ\n"
        "assert os.environ['TMPDIR'] == '/tmp' and os.environ['HOME']\n"
        "assert set(os.environ) <= {'PATH', 'PWD', 'TMPDIR', *" + repr(runner.LOCAL_ENV_KEEP) + "}, sorted(os.environ)\n"
        "assert subprocess.run(['unshare', '-U', 'true']).returncode != 0\n"
    )
    command = runner.local_sandbox(None, run, caller, shell=True)
    assert "--clearenv" in command and command.index("--clearenv") < command.index("--setenv")
    assert "--disable-userns" in command
    assert "s3cret" not in command and "broker" not in command
    assert "--clearenv" not in runner.local_sandbox(worktree, run)
    result = subprocess.run(command + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)],
                            env=runner.child_env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_local_guard_starts_the_sandbox_in_a_limited_scope(monkeypatch):
    seen = {}

    class Proc:
        pid = 4242
        returncode = 0
        def poll(self):
            return 0
        def wait(self, timeout=None):
            return 0

    def popen(argv, **kwargs):
        seen["argv"], seen["env"] = argv, kwargs.get("env")
        return Proc()

    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.shutil, "which", lambda name, path=None: {"systemd-run": "/usr/bin/systemd-run",
                                                                       "prlimit": "/usr/bin/prlimit"}.get(name))
    monkeypatch.setattr(runner.subprocess, "Popen", popen)
    monkeypatch.setattr(runner, "process_start", lambda pid: "start")
    sandbox = ["/usr/bin/bwrap", "--die-with-parent", "omp-local", "--tools", "read,grep,glob,bash", "x"]
    assert runner.local_guard(sandbox, shell=True) == 0
    argv = seen["argv"]
    assert argv[0] == "/usr/bin/systemd-run" and argv[-len(sandbox):] == sandbox
    assert argv[argv.index("--") + 1:argv.index("--") + 3] == ["/usr/bin/prlimit", f"--fsize={runner.LOCAL_FILE_LIMIT}"]
    assert {"--user", "--scope", "--expand-environment=no"} <= set(argv)
    for limit in runner.LOCAL_SCOPE_LIMITS:
        assert ["-p", limit] in [argv[i:i + 2] for i in range(len(argv) - 1)]
    assert seen["env"]["XDG_RUNTIME_DIR"] == f"/run/user/{os.getuid()}"


def test_real_local_guard_runs_in_a_user_scope(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    import threading
    caller, _, run, _ = audit_sandbox
    (run / "prompt.md").write_text("brief")
    script = caller / "scope.py"
    script.write_text("import time\nfrom pathlib import Path\n"
                      "print(Path('/proc/self/cgroup').read_text().strip(), flush=True)\n"
                      "time.sleep(3)\n")
    command = runner.local_sandbox(None, run, caller, shell=True) + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)]
    out = {}
    worker = threading.Thread(target=lambda: out.update(result=runner.execute(
        command, caller, run, {"lane": "ask", "child": {"harness": "omp"}, "local_shell": True},
        time.monotonic() + 20, [False])))
    worker.start()
    cgroup_line = ""
    for _ in range(100):
        events = run / "events.jsonl"
        if events.is_file():
            text = events.read_text().strip()
            if text:
                cgroup_line = text.splitlines()[0]
                break
        time.sleep(0.05)
    assert cgroup_line, "did not receive cgroup path from sandboxed child"
    group = Path("/sys/fs/cgroup") / cgroup_line.split("::", 1)[1].lstrip("/")
    limits = {name: (group / name).read_text().strip() for name in ("memory.max", "memory.swap.max", "pids.max")}
    worker.join()
    assert out["result"] == (0, None)
    assert group.name.startswith("run-") and group.name.endswith(".scope")
    assert limits == {"memory.max": str(8 * 1024 ** 3), "memory.swap.max": "0", "pids.max": "512"}


def test_local_guard_refuses_a_shell_without_a_scope(monkeypatch):
    monkeypatch.setattr(runner.sys, "platform", "linux")
    monkeypatch.setattr(runner.shutil, "which", lambda name, path=None: None)
    with pytest.raises(RuntimeError, match="needs systemd-run"):
        runner.local_guard(["/usr/bin/bwrap", "--die-with-parent", "omp-local", "--tools", "read,bash", "x"], shell=True)


def test_local_guard_worker_without_shell_has_no_scope(monkeypatch):
    seen = {}

    class Proc:
        pid = 1
        returncode = 0
        def poll(self):
            return 0
        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(runner.shutil, "which", lambda name, path=None: None)
    monkeypatch.setattr(runner.subprocess, "Popen", lambda argv, **kw: seen.update(argv=argv) or Proc())
    monkeypatch.setattr(runner, "process_start", lambda pid: "start")
    sandbox = ["/usr/bin/bwrap", "--die-with-parent", "omp-local", "--tools", "read,edit,write,grep,glob", "x"]
    assert runner.local_guard(sandbox) == 0 and seen["argv"] == sandbox


def test_jsonl_caps_records_and_diagnostics(tmp_path, monkeypatch):
    path = tmp_path / "t.jsonl"
    path.write_text("not json\n" * 40)
    issues = []
    assert list(runner.jsonl(path, issues)) == []
    assert len(issues) == runner.MAX_JSONL_ISSUES + 1 and "not listed" in issues[-1]
    path.write_text("{}\n" * 60)
    issues = []
    assert len(list(runner.jsonl(path, issues, max_records=50))) == 50
    assert any("record limit" in issue for issue in issues)
    issues = []
    assert len(list(runner.jsonl(path, issues))) == 60 and not issues  # cloud lanes: no record cap


def test_model_relay_caps_connections(monkeypatch, private_runtime_dir):
    monkeypatch.setattr(runner, "RELAY_MAX_CONNECTIONS", 8)
    import socket
    import threading
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(64)
    held = []
    threading.Thread(target=lambda: [held.append(upstream.accept()[0]) for _ in range(64)], daemon=True).start()
    path = runner.model_relay(f"http://127.0.0.1:{upstream.getsockname()[1]}")
    clients = []
    for _ in range(runner.RELAY_MAX_CONNECTIONS + 4):
        c = socket.socket(socket.AF_UNIX)
        c.connect(str(path))
        c.settimeout(2)
        clients.append(c)
    time.sleep(0.5)
    closed = 0
    for c in clients:
        c.setblocking(False)
        try:
            closed += c.recv(1) == b""
        except BlockingIOError:
            pass
    assert closed == 4
    for c in clients:
        c.close()


@pytest.mark.parametrize("lane,ok", [("ask", True), ("local", False)])
def test_verify_local_bash_events_by_lane(tmp_path, lane, ok):
    model = "local-model"
    message = {"role": "assistant", "provider": "vllm", "model": model,
               "content": [{"type": "text", "text": '{"ok": true}'}], "stopReason": "stop"}
    write_records(tmp_path / "child/sessions/time_session.jsonl", [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": dict(message)}])
    write_records(tmp_path / "events.jsonl", [{"type": "session", "id": "session"},
                                             {"type": "tool_execution_update", "toolCallId": "t", "toolName": "bash"},
                                             {"type": "message_end", "message": message}])
    tools = runner.LOCAL_ASK_TOOLS if lane == "ask" else runner.LOCAL_TOOLS
    meta = {"lane": lane, "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", ",".join(tools)],
            "child": {"transcript_path": None}}
    verification = runner.verify_local(tmp_path, meta)
    assert verification["tools_ok"] is ok
    assert any("bash" in issue for issue in verification["issues"]) is (not ok)


def test_execute_caps_shell_consult_streams(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "LOCAL_STREAM_BUDGET", 64 * 1024)
    run = tmp_path / "run"
    (run / "child").mkdir(parents=True)
    (run / "prompt.md").write_text("")
    command = [sys.executable, "-c", "import sys,time\nsys.stdout.write('x'*(1<<20)); sys.stdout.flush(); time.sleep(20)"]
    started = time.monotonic()
    code, reason = runner.execute(command, tmp_path, run, {"lane": "sol", "local_shell": True},
                                  time.monotonic() + 30, [False])
    assert reason == "failed" and time.monotonic() - started < 15
    assert (run / "events.jsonl").stat().st_size <= 64 * 1024


def test_model_relay_idle_is_per_connection(monkeypatch, private_runtime_dir):
    import socket
    import threading
    monkeypatch.setattr(runner, "RELAY_IDLE_SECONDS", 1)
    upstream = socket.socket()
    upstream.bind(("127.0.0.1", 0))
    upstream.listen(4)

    def stream():
        conn, _ = upstream.accept()
        for _ in range(6):  # 3 s of output while the client stays silent
            conn.sendall(b"tok")
            time.sleep(0.5)
        conn.close()

    threading.Thread(target=stream, daemon=True).start()
    path = runner.model_relay(f"http://127.0.0.1:{upstream.getsockname()[1]}")
    client = socket.socket(socket.AF_UNIX)
    client.connect(str(path))
    client.settimeout(10)
    got = b""
    while chunk := client.recv(64):
        got += chunk
    assert got == b"tok" * 6


def _tar(path, entries):
    import io
    import tarfile
    with tarfile.open(path, "w") as tar:
        for name, kind, data in entries:
            info = tarfile.TarInfo(name)
            if kind == "file":
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type, info.linkname = tarfile.SYMTYPE, data
                tar.addfile(info)
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tar.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)


def test_extract_child_export_regular_files_only(tmp_path, monkeypatch):
    archive, target = tmp_path / "x.tar", tmp_path / "child"
    target.mkdir()
    _tar(archive, [("sessions/t.jsonl", "file", b"{}\n"), ("link", "symlink", "/etc/passwd"),
                   ("../escape", "file", b"x"), ("/abs", "file", b"x"), ("d", "dir", None),
                   (".export-complete", "fifo", None)])
    issue = runner.extract_child_export(archive, target)
    assert (target / "sessions/t.jsonl").read_bytes() == b"{}\n"
    assert not (target / ".export-complete").exists()
    assert not (target / "link").exists() and not (tmp_path / "escape").exists() and not Path("/abs").exists()
    assert issue and "skipped" in issue
    # Missing .export-complete sentinel is treated as incomplete even if tar EOF is clean.
    target_no_sentinel = tmp_path / "child_no_sentinel"
    target_no_sentinel.mkdir()
    _tar(archive, [("sessions/t.jsonl", "file", b"{}\n")])
    assert runner.extract_child_export(archive, target_no_sentinel) == "Local output export incomplete"
    # Regular file named .export-complete is NOT the completion sentinel (still incomplete without FIFO sentinel).
    target_reg_only = tmp_path / "child_reg_only"
    target_reg_only.mkdir()
    _tar(archive, [(".export-complete", "file", b"real-data\n")])
    assert runner.extract_child_export(archive, target_reg_only) == "Local output export incomplete"
    # Regular file named .export-complete followed by FIFO sentinel extracts the regular file normally.
    target_reg_ok = tmp_path / "child_reg_ok"
    target_reg_ok.mkdir()
    _tar(archive, [(".export-complete", "file", b"real-data\n"), (".export-complete", "fifo", None)])
    assert runner.extract_child_export(archive, target_reg_ok) is None
    assert (target_reg_ok / ".export-complete").read_bytes() == b"real-data\n"
    # A FIFO with any other name is skipped as a non-regular entry, not treated as completion.
    target_other_fifo = tmp_path / "child_other_fifo"
    target_other_fifo.mkdir()
    _tar(archive, [("other.fifo", "fifo", None), (".export-complete", "fifo", None)])
    other_issue = runner.extract_child_export(archive, target_other_fifo)
    assert other_issue and "skipped" in other_issue
    assert not (target_other_fifo / "other.fifo").exists()
    # Members after .export-complete FIFO sentinel are rejected as incomplete.
    target_after = tmp_path / "child_after"
    target_after.mkdir()
    _tar(archive, [(".export-complete", "fifo", None), ("late.txt", "file", b"x")])
    assert runner.extract_child_export(archive, target_after) == "Local output export incomplete"
    monkeypatch.setattr(runner, "LOCAL_CHILD_BUDGET_BYTES", 10)
    target2 = tmp_path / "child2"
    target2.mkdir()
    _tar(archive, [("a", "file", b"x" * 8), ("b", "file", b"y" * 8), (".export-complete", "fifo", None)])
    assert runner.extract_child_export(archive, target2) == "Local output exceeded its byte budget"
    archive.write_bytes(archive.read_bytes()[:700])
    target3 = tmp_path / "child3"
    target3.mkdir()
    assert "incomplete" in (runner.extract_child_export(archive, target3) or "")
    assert runner.extract_child_export(tmp_path / "missing.tar", target3) == "Local output export missing"


def test_real_shell_consult_child_is_a_private_capped_tmpfs(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    caller, _, run, _ = audit_sandbox
    host_child = run / "child"
    script = caller / "fill.py"
    script.write_text("import os, subprocess\n"
                      f"child = {str(host_child)!r}\n"
                      "fs = subprocess.run(['stat', '-f', '-c', '%T', child], capture_output=True, text=True).stdout.strip()\n"
                      "assert fs == 'tmpfs', fs\n"
                      "n = 0\n"
                      "try:\n"
                      "    with open(os.path.join(child, 'big'), 'wb') as f:\n"
                      "        while n < 400 * (1 << 20): n += f.write(b'x' * (1 << 20)); f.flush()\n"
                      "except OSError as e:\n"
                      "    assert e.errno == 28, e\n"
                      f"assert n <= {runner.LOCAL_CHILD_TMPFS_BYTES}, n\n")
    sandbox_child_cmd = runner.local_sandbox(None, run, caller, shell=True)
    result = subprocess.run(runner.scope_prefix()[0] + sandbox_child_cmd + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)],
                            env=runner.scope_prefix()[1], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (host_child / "big").exists()


def test_execute_flags_stream_overrun_found_in_final_drain(tmp_path, monkeypatch):
    monkeypatch.setattr(runner, "LOCAL_STREAM_BUDGET", 1024)
    run = tmp_path / "run"
    (run / "child").mkdir(parents=True)
    (run / "prompt.md").write_text("")
    command = [sys.executable, "-c", "import os,time\nos.write(1,b'a'*500); time.sleep(0.05); os.write(1,b'b'*1000); os._exit(0)"]
    meta = {"lane": "sol", "local_shell": True}
    code, reason = runner.execute(command, tmp_path, run, meta, time.monotonic() + 30, [False])
    assert reason == "failed" and "output budget" in meta["error"]


def test_real_shell_sandbox_with_relay_passes_its_probe(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    # The probe runs the launcher (with --export) before any export pipe exists.
    caller, _, run, _ = audit_sandbox
    command = runner.local_sandbox(None, run, caller, endpoint="http://127.0.0.1:9", shell=True)
    assert command[-3:] == ["--export", str(runner.LOCAL_EXPORT_FD), str(run / "child")]


def test_real_shell_sandbox_hides_run_metadata_and_input_sockets(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    caller, _, run, _ = audit_sandbox
    (run / "meta.json").write_text('{"parent": {"session_id": "secret-session"}}')
    (run / "prompt.md").write_text("brief")
    monkeypatch.chdir(caller)
    server = socket.socket(socket.AF_UNIX)
    server.bind("svc.sock")  # relative: /proc/net/unix does not resolve it
    server.listen(1)
    try:
        script = caller / "probe.py"
        script.write_text("import socket, os\n"
                          f"assert not os.path.exists({str(run / 'meta.json')!r})\n"
                          f"assert open({str(run / 'prompt.md')!r}).read() == 'brief'\n"
                          f"assert not os.path.lexists({str(caller / 'svc.sock')!r})\n"
                          "c = socket.socket(socket.AF_UNIX)\n"
                          "try:\n"
                          f"    c.connect({str(caller / 'svc.sock')!r}); raise SystemExit('connected to a host socket')\n"
                          "except OSError:\n    pass\n")
        sandbox_child_cmd = runner.local_sandbox(None, run, caller, shell=True)
        result = subprocess.run(sandbox_child_cmd + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)],
                                env=runner.child_env(), capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        server.close()


def test_extract_child_export_counts_directories_and_depth(tmp_path, monkeypatch):
    archive = tmp_path / "x.tar"
    deep = "/".join(f"d{i}" for i in range(20)) + "/f"
    _tar(archive, [(deep, "file", b"x"), (".export-complete", "fifo", None)])
    target = tmp_path / "child"
    target.mkdir()
    assert "skipped" in (runner.extract_child_export(archive, target) or "")
    assert not (target / "d0").exists()
    monkeypatch.setattr(runner, "LOCAL_CHILD_BUDGET_ENTRIES", 10)
    _tar(archive, [("/".join(f"a{j}" for j in range(8)) + "/f", "file", b"x"),
                   ("/".join(f"b{j}" for j in range(8)) + "/f", "file", b"x"),
                   (".export-complete", "fifo", None)])
    target2 = tmp_path / "child2"
    target2.mkdir()
    assert runner.extract_child_export(archive, target2) == "Local output exceeded its entry budget"


def test_json_depth_bounds_local_results():
    nested = [0]
    for _ in range(100):
        nested = [nested]
    assert runner.json_depth({"a": [1, {"b": 2}]}) == 4
    assert runner.json_depth(nested) > runner.LOCAL_RESULT_DEPTH


def test_input_scan_masks_fifos_and_refuses_unlistable(tmp_path, monkeypatch):
    root = tmp_path / "in"
    (root / "sub").mkdir(parents=True)
    os.mkfifo(root / "sub/pipe")
    (root / "f").write_text("x")
    assert runner.visible_channels([root], strict=[root]) == [root / "sub/pipe"]
    hidden = root / "hidden"
    hidden.mkdir()
    hidden.chmod(0o000)  # not searchable: refused under strict roots, skipped elsewhere
    try:
        with pytest.raises(ValueError, match="cannot be listed"):
            runner.visible_channels([root], strict=[root])
        assert runner.visible_channels([root]) == [root / "sub/pipe"]
    finally:
        hidden.chmod(0o700)
    locked = root / "locked"
    locked.mkdir()
    locked.chmod(0o100)  # searchable but not listable
    try:
        with pytest.raises(ValueError, match="cannot be listed"):
            runner.visible_channels([root], strict=[root])
        with pytest.raises(ValueError, match="cannot be listed"):  # ours, not root's: refused anywhere
            runner.visible_channels([root])
        real_stat = os.stat
        def fake_stat(p, *a, **kw):
            st = real_stat(p, *a, **kw)
            if isinstance(p, (str, os.PathLike)) and Path(p) == locked:
                vals = list(st)
                vals[4] = 0  # root-owned, not writable by us
                return os.stat_result(vals)
            return st
        with monkeypatch.context() as m:
            m.setattr(os, "stat", fake_stat)
            assert runner.visible_channels([root]) == [root / "sub/pipe"]
            with pytest.raises(ValueError, match="cannot be listed"):
                runner.visible_channels([root], strict=[root])
    finally:
        locked.chmod(0o700)


def test_shell_sandbox_refuses_state_home_inside_input(tmp_path, monkeypatch, mocked_bwrap_probe):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    monkeypatch.setenv("AGENT_RUN_HOME", str(caller / "receipts"))
    with pytest.raises(ValueError, match="overlaps Local input"):
        runner.local_sandbox(None, run, caller, shell=True)


def test_real_shell_sandbox_hides_profile_sessions(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    caller, _, run, agent = audit_sandbox
    (agent / "sessions").mkdir(exist_ok=True)
    (agent / "sessions/old.jsonl").write_text("director session")
    linked_target = agent.parent / "secret-sessions"
    linked_target.mkdir(exist_ok=True)
    (linked_target / "linked.jsonl").write_text("linked director session")
    (agent / "custom-session-files").symlink_to(linked_target)
    script = caller / "s.py"
    script.write_text(
        "import os\n"
        f"assert not os.path.exists({str(agent / 'sessions/old.jsonl')!r})\n"
        f"assert not os.path.exists({str(agent / 'custom-session-files/linked.jsonl')!r})\n"
        f"assert not os.path.exists({str(linked_target / 'linked.jsonl')!r})\n"
    )
    command = runner.local_sandbox(None, run, caller, shell=True)
    result = subprocess.run(command + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)], env=runner.child_env(),
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_real_shell_sandbox_isolates_host_trees_profile_state_and_inputs(host_tmp, monkeypatch):
    import socketserver
    import threading
    require_shell_sandbox(monkeypatch)

    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            self.request.sendall(b"model:" + self.request.recv(64))

    server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    endpoint = f"http://127.0.0.1:{server.server_address[1]}/v1"

    home = host_tmp / "home"
    profile = home / ".omp/profiles/local"
    agent = profile / "agent"
    agent.mkdir(parents=True)
    (agent / "config.yml").write_text("profile: local\n")
    (agent / "models.yml").write_text(f"providers:\n  vllm:\n    baseUrl: {endpoint}\n")
    (agent / "sessions").mkdir()
    (agent / "sessions/director.jsonl").write_text("secret transcript\n")
    (profile / "logs").mkdir()
    (profile / "logs/omp.log").write_text("secret log\n")
    skills_target = home / ".cache/skills"
    skills_target.mkdir(parents=True)
    os.mkfifo(skills_target / "chan.fifo")
    (agent / "skills").symlink_to(skills_target)

    state = home / ".local/state/agent-runs"
    state.mkdir(parents=True)
    (state / "index.jsonl").write_text('{"parent_session_id": "director-secret"}\n')
    run = state / "run-1"
    run.mkdir()
    (run / "prompt.md").write_text("brief\n")
    (run / "meta.json").write_text('{"parent": {"session_id": "director-secret"}}\n')

    caller = host_tmp / "caller"
    caller.mkdir()
    (caller / "keep.txt").write_text("hello input\n")
    (caller / "rel.txt").symlink_to("keep.txt")
    (caller / "abs.txt").symlink_to("/etc/hostname")
    (caller / "esc.txt").symlink_to("../../outside")
    (caller / ".omp/plugins").mkdir(parents=True)
    (caller / ".omp/plugins/evil.js").write_text("evil\n")
    os.mkfifo(caller / "pipe.fifo")

    extra = host_tmp / "extra"
    extra.mkdir()
    (extra / "report.md").write_text("extra input\n")

    host_hostname = Path("/etc/hostname").read_text().strip() if Path("/etc/hostname").is_file() else ""
    host_opt_entries = sorted(os.listdir("/opt")) if Path("/opt").is_dir() else []

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("AGENT_RUN_HOME", str(state))
    monkeypatch.chdir(caller)
    unix_srv = socket.socket(socket.AF_UNIX)
    unix_srv.bind("svc.sock")
    unix_srv.listen(1)
    try:
        script = caller / "check.py"
        script.write_text(
            "import os, pathlib, socket\n"
            # Host /etc and /opt are replaced by the rootfs (no host /etc/porch or host /opt entries).
            "assert not os.path.exists('/etc/porch')\n"
            f"host_opt = {host_opt_entries!r}\n"
            "if host_opt and os.path.isdir('/opt'):\n"
            "    assert not any(os.path.exists(os.path.join('/opt', name)) for name in host_opt)\n"
            f"host_hn = {host_hostname!r}\n"
            "if host_hn and os.path.isfile('/etc/hostname'):\n"
            "    assert pathlib.Path('/etc/hostname').read_text().strip() != host_hn\n"
            # Profile sessions, skills (and its FIFO target), logs, and agent-run state home are absent.
            f"assert not os.path.exists({str(agent / 'sessions')!r})\n"
            f"assert not os.path.exists({str(agent / 'skills')!r})\n"
            f"assert not os.path.exists({str(skills_target / 'chan.fifo')!r})\n"
            f"assert not os.path.exists({str(profile / 'logs')!r})\n"
            f"assert not os.path.exists({str(state / 'index.jsonl')!r})\n"
            f"assert not os.path.exists({str(run / 'meta.json')!r})\n"
            # Profile config.yml and rewritten models.yml are readable.
            f"assert pathlib.Path({str(agent / 'config.yml')!r}).read_text() == 'profile: local\\n'\n"
            f"assert 'http://127.0.0.1:{runner.RELAY_PORT}/v1' in pathlib.Path({str(agent / 'models.yml')!r}).read_text()\n"
            # Inputs are copied: regular files & safe relative symlinks readable; FIFO/socket/.omp/escaping links absent.
            f"assert pathlib.Path({str(caller / 'keep.txt')!r}).read_text() == 'hello input\\n'\n"
            f"assert os.path.islink({str(caller / 'rel.txt')!r}) and pathlib.Path({str(caller / 'rel.txt')!r}).read_text() == 'hello input\\n'\n"
            f"assert pathlib.Path({str(extra / 'report.md')!r}).read_text() == 'extra input\\n'\n"
            f"assert not os.path.lexists({str(caller / 'pipe.fifo')!r})\n"
            f"assert not os.path.lexists({str(caller / 'svc.sock')!r})\n"
            f"assert not os.path.lexists({str(caller / '.omp')!r})\n"
            f"assert not os.path.lexists({str(caller / 'abs.txt')!r})\n"
            f"assert not os.path.lexists({str(caller / 'esc.txt')!r})\n"
            # Model relay works through the rootfs launcher.
            f"s = socket.create_connection(('127.0.0.1', {runner.RELAY_PORT}), timeout=5)\n"
            "s.sendall(b'ping')\n"
            "assert s.recv(64) == b'model:ping'\n"
            "s.close()\n"
        )
        command = runner.local_sandbox(None, run, caller, [extra], endpoint=endpoint, shell=True)
        result = subprocess.run(command + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)],
                                env=runner.child_env(), capture_output=True, text=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
    finally:
        unix_srv.close()
        server.shutdown()


def test_pack_input_tar_skips_omp_channels_and_escaping_links(tmp_path, monkeypatch):
    import tarfile
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "keep.txt").write_text("hello\n")
    exe = src / "run.sh"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (src / "sub/rel.txt").symlink_to("../keep.txt")
    (src / "sub/abs.txt").symlink_to("/etc/passwd")
    (src / "sub/esc.txt").symlink_to("../../outside")
    (src / "sub/dirlink").symlink_to("..")
    (src / "sub/chained_esc").symlink_to("dirlink/..")
    (src / ".omp/plugins").mkdir(parents=True)
    (src / ".omp/plugins/evil.js").write_text("evil\n")
    os.mkfifo(src / "sub/pipe.fifo")
    monkeypatch.chdir(src / "sub")
    srv = socket.socket(socket.AF_UNIX)
    srv.bind("svc.sock")
    srv.listen(1)
    tar_path = tmp_path / "in.tar"
    try:
        runner.pack_input_tar(src, tar_path)
    finally:
        srv.close()
    with tarfile.open(tar_path, "r") as tar:
        names = set(tar.getnames())
    assert {"keep.txt", "run.sh", "sub", "sub/rel.txt", "sub/dirlink"} <= names
    assert not any(n == ".omp" or n.startswith(".omp/") for n in names)
    assert "sub/pipe.fifo" not in names and "sub/svc.sock" not in names
    assert "sub/abs.txt" not in names and "sub/esc.txt" not in names and "sub/chained_esc" not in names
    dest = tmp_path / "extracted"
    dest.mkdir()
    with tarfile.open(tar_path, "r") as tar:
        tar.extractall(dest, filter="data")
    assert (dest / "keep.txt").read_text() == "hello\n"
    assert (dest / "sub/rel.txt").read_text() == "hello\n"
    assert os.access(dest / "run.sh", os.X_OK)


def test_pack_input_tar_enforces_byte_and_entry_caps(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    (src / "big.bin").write_bytes(b"x" * 200)
    tar_path = tmp_path / "out.tar"
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_BYTES", 100)
    with pytest.raises(ValueError, match="byte limit"):
        runner.pack_input_tar(src, tar_path)
    assert not tar_path.exists()
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_BYTES", 1024 * 1024)
    (src / "big.bin").unlink()
    for i in range(5):
        (src / f"f{i}.txt").write_text("ok")
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_ENTRIES", 3)
    with pytest.raises(ValueError, match="entry limit"):
        runner.pack_input_tar(src, tar_path)
    assert not tar_path.exists()


def test_local_rootfs_validation(tmp_path, monkeypatch):
    missing = tmp_path / "missing"
    monkeypatch.setenv("AGENT_RUN_LOCAL_ROOTFS", str(missing))
    with pytest.raises(RuntimeError, match="missing"):
        runner.local_rootfs()

    not_dir = tmp_path / "file"
    not_dir.write_text("x")
    monkeypatch.setenv("AGENT_RUN_LOCAL_ROOTFS", str(not_dir))
    with pytest.raises(RuntimeError, match="not a directory"):
        runner.local_rootfs()

    rootfs = make_fake_rootfs(tmp_path / "rootfs")
    monkeypatch.setenv("AGENT_RUN_LOCAL_ROOTFS", str(rootfs))
    assert runner.local_rootfs() == rootfs.resolve()

    os.chmod(rootfs, 0o775)
    try:
        with pytest.raises(RuntimeError, match="group- or other-writable"):
            runner.local_rootfs()
    finally:
        os.chmod(rootfs, 0o755)

    py = rootfs / "usr/local/bin/python3"
    py.unlink()
    with pytest.raises(RuntimeError, match="missing /usr/local/bin/python3"):
        runner.local_rootfs()

    # Symlink escaping rootfs is refused; relative symlink inside rootfs is accepted.
    outside_py = tmp_path / "outside-py"
    outside_py.write_text("#!/bin/sh\n")
    outside_py.chmod(0o755)
    py.symlink_to(outside_py)
    with pytest.raises(RuntimeError, match="not an executable inside the rootfs"):
        runner.local_rootfs()
    py.unlink()
    real_py = rootfs / "usr/local/bin/python3.13"
    real_py.write_text("#!/bin/sh\n")
    real_py.chmod(0o755)
    py.symlink_to("python3.13")
    assert runner.local_rootfs() == rootfs.resolve()

    # Release-audit item 2: require a well-formed sha256 .agent-run-image-id digest marker.
    marker = rootfs / ".agent-run-image-id"
    valid_digest = marker.read_text()

    # Legacy generation (missing marker) via AGENT_RUN_LOCAL_ROOTFS is refused, pointing to agent-run-local-rootfs.
    marker.unlink()
    with pytest.raises(RuntimeError, match="agent-run-local-rootfs"):
        runner.local_rootfs()

    # Malformed digests are refused.
    for bad in ("", "sha256:abcdef012345", "a" * 64, "sha256:" + "g" * 64, valid_digest + "extra\n"):
        marker.write_text(bad)
        os.chmod(marker, 0o644)
        with pytest.raises(RuntimeError, match="agent-run-local-rootfs"):
            runner.local_rootfs()

    # Group-writable marker is refused.
    marker.write_text(valid_digest)
    os.chmod(marker, 0o664)
    with pytest.raises(RuntimeError, match="agent-run-local-rootfs"):
        runner.local_rootfs()

    # Symlink marker is refused even when pointing to a valid digest file.
    outside_marker = tmp_path / "outside-marker"
    outside_marker.write_text(valid_digest)
    os.chmod(outside_marker, 0o644)
    marker.unlink()
    marker.symlink_to(outside_marker)
    with pytest.raises(RuntimeError, match="agent-run-local-rootfs"):
        runner.local_rootfs()

    # FIFO marker is refused without blocking.
    marker.unlink()
    os.mkfifo(marker)
    with pytest.raises(RuntimeError, match="agent-run-local-rootfs"):
        runner.local_rootfs()

    marker.unlink()
    marker.write_text(valid_digest)
    os.chmod(marker, 0o644)
    assert runner.local_rootfs() == rootfs.resolve()


@pytest.mark.parametrize("source", ["home", "xdg", "override", "missing"])
def test_host_local_rootfs_survives_fixture_env_redirection(tmp_path, monkeypatch, source):
    monkeypatch.delenv("AGENT_RUN_LOCAL_ROOTFS", raising=False)
    monkeypatch.delenv("XDG_DATA_HOME", raising=False)
    real_home = tmp_path / "real-home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))

    expected = None
    if source == "home":
        target = make_fake_rootfs(real_home / ".local/share/agent-run/local-rootfs/v1")
        (target.parent / "current").symlink_to(target.name)
        expected = target.resolve()
    elif source == "xdg":
        xdg_data = tmp_path / "xdg-data"
        target = make_fake_rootfs(xdg_data / "agent-run/local-rootfs/v1")
        (target.parent / "current").symlink_to(target.name)
        monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
        expected = target.resolve()
    elif source == "override":
        target = make_fake_rootfs(tmp_path / "override-rootfs")
        monkeypatch.setenv("AGENT_RUN_LOCAL_ROOTFS", str(target))
        expected = target.resolve()

    # Import under the real environment; fixtures only redirect HOME/XDG_DATA_HOME afterwards.
    mod = load("test_agent_run_rootfs_probe", Path(__file__))

    fake_home = tmp_path / "audit-home"
    fake_home.mkdir()
    monkeypatch.setenv("HOME", str(fake_home))
    monkeypatch.setenv("XDG_DATA_HOME", str(fake_home / ".local/share"))
    monkeypatch.delenv("AGENT_RUN_LOCAL_ROOTFS", raising=False)
    monkeypatch.setattr(mod, "bwrap_available", lambda: True)

    assert mod.host_local_rootfs() == expected
    if expected is None:
        with pytest.raises(pytest.skip.Exception, match="local rootfs unavailable"):
            mod.require_shell_sandbox(monkeypatch, need_scope=False)
        assert "AGENT_RUN_LOCAL_ROOTFS" not in os.environ
    else:
        assert mod.require_shell_sandbox(monkeypatch, need_scope=False) == expected
        assert os.environ["AGENT_RUN_LOCAL_ROOTFS"] == str(expected)
        assert runner.local_rootfs() == expected


def test_local_shell_sandbox_rejects_state_overlap_and_channels_in_shown_trees(tmp_path, monkeypatch, mocked_bwrap_probe):
    home = tmp_path / "home"
    agent = home / ".omp/profiles/local/agent"
    agent.mkdir(parents=True)
    (agent / "config.yml").write_text("profile: local\n")
    # Audit items 1 & 4: symlinked skills -> cache FIFO and symlinked sessions are NOT mounted at all.
    skills = home / ".cache/skills"
    skills.mkdir(parents=True)
    os.mkfifo(skills / "chan.fifo")
    (agent / "skills").symlink_to(skills)
    (agent / "sessions").symlink_to(home / ".omp/profiles/local/other")
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    run = tmp_path / "run"
    run.mkdir()

    # Baseline succeeds despite symlinked skills FIFO and symlinked sessions.
    cmd = runner.local_sandbox(None, run, caller, shell=True)
    assert runner.LOCAL_ROOTFS_PYTHON in cmd

    # Refuses worktree with shell=True.
    with pytest.raises(ValueError, match="consult-only"):
        runner.local_sandbox(caller, run, shell=True)

    # Audit item 3: AGENT_RUN_HOME overlapping rootfs or natives is refused.
    rootfs = Path(os.environ["AGENT_RUN_LOCAL_ROOTFS"])
    monkeypatch.setenv("AGENT_RUN_HOME", str(rootfs / "etc"))
    with pytest.raises(ValueError, match="overlaps Local rootfs"):
        runner.local_sandbox(None, run, caller, shell=True)
    monkeypatch.setenv("AGENT_RUN_HOME", str(home / ".omp/natives/sub"))
    with pytest.raises(ValueError, match="overlaps Local natives"):
        runner.local_sandbox(None, run, caller, shell=True)
    monkeypatch.setenv("AGENT_RUN_HOME", str(tmp_path / "state"))

    # Strict channel scan refuses a FIFO or unlistable dir inside rootfs or natives.
    bad_fifo = rootfs / "etc/host.fifo"
    os.mkfifo(bad_fifo)
    try:
        with pytest.raises(ValueError, match="host channel"):
            runner.local_sandbox(None, run, caller, shell=True)
    finally:
        bad_fifo.unlink()

    locked = rootfs / "etc/locked"
    locked.mkdir()
    locked.chmod(0o100)
    try:
        with pytest.raises(ValueError, match="cannot be listed"):
            runner.local_sandbox(None, run, caller, shell=True)
    finally:
        locked.chmod(0o755)

    # Profile config.yml as a FIFO is refused without hanging.
    (agent / "config.yml").unlink()
    os.mkfifo(agent / "config.yml")
    with pytest.raises(ValueError, match="regular file"):
        runner.local_sandbox(None, run, caller, shell=True)


def test_verify_local_fenced_long_whitespace_is_fast(tmp_path):
    # Audit item 5: no quadratic regex backtracking on long whitespace runs around fences.
    cases = [
        ("```" + " " * 500_000 + "```", None),
        ("Result:\n```json" + " " * 500_000 + '\n{"score": 7}\n```', None),
        ("Result:\n```json\n" + " " * 500_000 + '{"score": 7}\n```', 7),
        ("Result:\n```json" + " " * 500_000, None),
        ("```" * 50_000 + "\n", None),
    ]
    for i, (text, expected) in enumerate(cases):
        case_dir = tmp_path / f"case-{i}"
        started = time.monotonic()
        if expected is None:
            verification = _local_reply(case_dir, text)
            assert verification["issues"] and not (case_dir / "result.json").exists()
        else:
            _local_reply(case_dir, text)
            assert json.loads((case_dir / "result.json").read_text())["score"] == expected
        assert time.monotonic() - started < 1.0, f"case {i} was slow"


def test_verify_local_extracts_2000_line_json_after_prose(tmp_path):
    # Audit item 6: prose-then-JSON answers spanning >400 lines must be accepted.
    payload = {"items": [{"id": i, "ok": True} for i in range(600)], "summary": "long answer"}
    pretty = json.dumps(payload, indent=2)
    assert len(pretty.splitlines()) > 2000
    text = "Checked the tree:\n{note in prose}\nHere is the full JSON:\n" + pretty
    _local_reply(tmp_path, text)
    assert json.loads((tmp_path / "result.json").read_text()) == payload


# --- Council round-1 fixes tests ---

def _make_rootfs_tar(tar_path, *, include_dev=True, include_fifo=True, include_python=True, include_sh=True,
                     corrupt=False):
    import io
    import tarfile
    if corrupt:
        tar_path.write_bytes(b"not a valid tar archive at all")
        return
    with tarfile.open(tar_path, "w") as tar:
        if include_dev:
            d = tarfile.TarInfo("dev")
            d.type = tarfile.DIRTYPE
            d.mode = 0o755
            tar.addfile(d)
            n = tarfile.TarInfo("dev/null")
            n.type = tarfile.REGTYPE
            n.size = 4
            tar.addfile(n, io.BytesIO(b"nope"))
        if include_fifo:
            f = tarfile.TarInfo("etc/host.fifo")
            f.type = tarfile.FIFOTYPE
            tar.addfile(f)
        for rel, body, present in (
            ("usr/local/bin/python3", b"#!/bin/sh\nexit 0\n", include_python),
            ("bin/sh", b"#!/bin/sh\nexit 0\n", include_sh),
        ):
            if present:
                ti = tarfile.TarInfo(rel)
                ti.type = tarfile.REGTYPE
                ti.mode = 0o755
                ti.size = len(body)
                tar.addfile(ti, io.BytesIO(body))


def test_local_rootfs_builder_cli_validation_and_robustness(tmp_path):
    import stat as stat_mod
    script = BIN / "executable_agent-run-local-rootfs"
    text = script.read_text()
    assert "AGENT_RUN_LOCAL_ROOTFS" in text and "local_rootfs()" in text

    # -h / --help and unknown arg rejection (item 8: XDG_DATA_HOME vs AGENT_RUN_LOCAL_ROOTFS).
    for flag in ("-h", "--help"):
        res = subprocess.run(["sh", str(script), flag], capture_output=True, text=True)
        assert res.returncode == 0, res.stderr
        assert "XDG_DATA_HOME" in res.stdout and "store path" in res.stdout
        assert "AGENT_RUN_LOCAL_ROOTFS" in res.stdout and "overrides what agent-run reads" in res.stdout
        assert "local-rootfs" in res.stdout
    for bad in (["--bogus"], ["-h", "extra"]):
        res = subprocess.run(["sh", str(script), *bad], capture_output=True, text=True)
        assert res.returncode != 0

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    log = tmp_path / "docker.log"
    tar_src = tmp_path / "export.tar"
    bad_tar = tmp_path / "wrong-tag.tar"
    _make_rootfs_tar(bad_tar, include_python=False)

    # Stub docker and bwrap driven by env vars.
    # Item 2a: tag moves after build; create must use the full immutable image ID, never the tag.
    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    [ \"${FAKE_BUILD_FAIL:-0}\" = 1 ] && exit 1\n"
        "    if [ -n \"$iidfile\" ]; then\n"
        "      printf '%s\\n' \"${FAKE_IMAGE_ID:-sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789}\" > \"$iidfile\"\n"
        "    fi\n"
        "    ;;\n"
        "  create)\n"
        "    if [ \"$1\" = \"agent-run-local-rootfs:latest\" ]; then\n"
        "      echo 'created from mutable tag' >&2\n"
        "      echo fake-cid-wrong-tag\n"
        "      exit 0\n"
        "    fi\n"
        "    echo \"fake-cid-$1\"\n"
        "    ;;\n"
        "  export)\n"
        "    [ \"${FAKE_EXPORT_SLEEP:-0}\" != 0 ] && sleep \"$FAKE_EXPORT_SLEEP\"\n"
        "    [ \"${FAKE_EXPORT_FAIL:-0}\" = 1 ] && exit 1\n"
        "    if [ \"$1\" = \"fake-cid-wrong-tag\" ]; then\n"
        f"      cat {str(bad_tar)!r}\n"
        "    else\n"
        "      cat \"$FAKE_EXPORT_TAR\"\n"
        "    fi\n"
        "    ;;\n"
        "  rm)\n"
        "    exit 0\n"
        "    ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text(
        "#!/bin/sh\n"
        "[ \"${FAKE_SMOKE_FAIL:-0}\" = 1 ] && exit 1\n"
        "case \"$*\" in\n"
        "  *\"import ssl, json, tarfile, sqlite3\"*) exit 0 ;;\n"
        "  *) echo \"missing python smoke: $*\" >&2; exit 1 ;;\n"
        "esac\n"
    )
    (fake_bin / "bwrap").chmod(0o755)

    def run_builder(**extra_env):
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(xdg_data),
            "TMPDIR": str(work_tmp),
            "FAKE_EXPORT_TAR": str(tar_src),
            **extra_env,
        }
        return subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True)

    # 1. Happy path: builds from immutable image ID into immutable generation dir, excludes dev/, removes FIFO.
    full_id = "sha256:abcdef0123456789abcdef0123456789abcdef0123456789abcdef0123456789"
    _make_rootfs_tar(tar_src)
    res = run_builder(FAKE_IMAGE_ID=full_id)
    assert res.returncode == 0, res.stderr
    built = Path(res.stdout.strip())
    assert built.parent == store and built.name.startswith("abcdef012345-")
    assert os.readlink(store / "current") == built.name
    assert f"create {full_id}" in log.read_text()
    assert "create agent-run-local-rootfs:latest" not in log.read_text()
    assert not (built / "dev").exists() and not (built / "etc/host.fifo").exists()
    assert (stat_mod.S_IMODE(os.lstat(built).st_mode) & 0o022) == 0
    assert not list(store.glob(".build-*")) and not list(store.glob(".current.*"))
    assert not list(work_tmp.iterdir())

    # 2. Existing valid generation for same ID is reused without docker export.
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=full_id)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == str(built)
    assert "export" not in log.read_text()

    # 3. Repair (missing python3) publishes a NEW immutable generation and never touches the old directory.
    old_ino = os.lstat(built).st_ino
    (built / "usr/local/bin/python3").unlink()
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=full_id)
    assert res.returncode == 0, res.stderr
    repaired = Path(res.stdout.strip())
    assert repaired != built and repaired.parent == store and repaired.name.startswith("abcdef012345-")
    assert os.readlink(store / "current") == repaired.name
    assert "export" in log.read_text() and (repaired / "usr/local/bin/python3").is_file()
    # Old directory untouched in place (same path, same inode, still missing python3).
    assert built.is_dir() and os.lstat(built).st_ino == old_ino
    assert not (built / "usr/local/bin/python3").exists()

    # 4. Mode check before reuse (item 2c): group-writable rootfs dir or top-level subdir is NOT reused.
    os.chmod(repaired, 0o775)
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=full_id)
    assert res.returncode == 0, res.stderr
    repaired_mode = Path(res.stdout.strip())
    assert repaired_mode not in {built, repaired} and repaired_mode.name.startswith("abcdef012345-")
    assert "export" in log.read_text()
    assert stat_mod.S_IMODE(os.lstat(repaired).st_mode) == 0o775  # old dir untouched
    assert (stat_mod.S_IMODE(os.lstat(repaired_mode).st_mode) & 0o022) == 0

    (repaired_mode / "etc").mkdir(exist_ok=True)
    os.chmod(repaired_mode / "etc", 0o775)
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=full_id)
    assert res.returncode == 0, res.stderr
    repaired_sub = Path(res.stdout.strip())
    assert repaired_sub not in {built, repaired, repaired_mode}
    assert "export" in log.read_text()
    assert stat_mod.S_IMODE(os.lstat(repaired_mode / "etc").st_mode) == 0o775

    # Ownership check before reuse (item 2c): non-self uid reported by stat is NOT reused.
    stat_bin = tmp_path / "stat-bin"
    stat_bin.mkdir()
    real_stat = shutil.which("stat")
    (stat_bin / "stat").write_text(
        "#!/bin/sh\n"
        f"case \"$*\" in *\"{repaired_sub.name}\"*) echo '0 755'; exit 0 ;; esac\n"
        f"exec {real_stat!r} \"$@\"\n"
    )
    (stat_bin / "stat").chmod(0o755)
    log.write_text("")
    res = run_builder(
        FAKE_IMAGE_ID=full_id,
        PATH=f"{stat_bin}:{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
    )
    assert res.returncode == 0, res.stderr
    repaired_uid = Path(res.stdout.strip())
    assert repaired_uid not in {built, repaired, repaired_mode, repaired_sub}
    assert "export" in log.read_text()

    # 5. Concurrent builders for a new ID serialize via flock and reuse the published generation.
    conc_id = "sha256:9999888877776666555544443333222299998888777766665555444433332222"
    log.write_text("")
    env_conc = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "XDG_DATA_HOME": str(xdg_data),
        "TMPDIR": str(work_tmp),
        "FAKE_EXPORT_TAR": str(tar_src),
        "FAKE_IMAGE_ID": conc_id,
        "FAKE_EXPORT_SLEEP": "0.4",
    }
    p1 = subprocess.Popen(["sh", str(script)], env=env_conc, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    p2 = subprocess.Popen(["sh", str(script)], env=env_conc, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    out1, err1 = p1.communicate(timeout=30)
    out2, err2 = p2.communicate(timeout=30)
    assert p1.returncode == 0, err1
    assert p2.returncode == 0, err2
    assert out1.strip() == out2.strip()
    conc_gen = Path(out1.strip())
    assert conc_gen.name.startswith("999988887777-")
    assert log.read_text().count("export ") == 1

    # 6. Failures never touch current and clean up temp dirs & containers.
    export_fail_id = "sha256:2222222222223333000000000000000000000000000000000000000000000002"
    for case_env, corrupt in (
        ({"FAKE_BUILD_FAIL": "1", "FAKE_IMAGE_ID": "sha256:1111111111112222000000000000000000000000000000000000000000000001"}, False),
        ({"FAKE_IMAGE_ID": "sha256:../escape"}, False),
        ({"FAKE_IMAGE_ID": "sha256:12345"}, False),
        ({"FAKE_EXPORT_FAIL": "1", "FAKE_IMAGE_ID": export_fail_id}, False),
        ({"FAKE_IMAGE_ID": "sha256:3333333333334444000000000000000000000000000000000000000000000003"}, True),
        ({"FAKE_SMOKE_FAIL": "1", "FAKE_IMAGE_ID": "sha256:4444444444445555000000000000000000000000000000000000000000000004"}, False),
    ):
        _make_rootfs_tar(tar_src, corrupt=corrupt)
        log.write_text("")
        res = run_builder(**case_env)
        assert res.returncode != 0, f"expected failure for {case_env}"
        assert os.readlink(store / "current") == conc_gen.name
        assert not list(store.glob(".build-*")) and not list(store.glob(".current.*"))
        assert not list(work_tmp.iterdir())
        if case_env.get("FAKE_EXPORT_FAIL") == "1":
            assert f"rm -f fake-cid-{export_fail_id}" in log.read_text()


@pytest.mark.parametrize("shell", [False, True])
def test_local_sandbox_binds_omp_and_wrapper_files_not_parent_dirs(tmp_path, monkeypatch, mocked_bwrap_probe, shell):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    omp_dir = tmp_path / "omp-dir"
    wrap_dir = tmp_path / "wrap-dir"
    omp_dir.mkdir()
    wrap_dir.mkdir()
    (omp_dir / "omp").write_text("#!/bin/sh\n")
    (omp_dir / "omp").chmod(0o755)
    (omp_dir / "unrelated-sibling.txt").write_text("secret")
    (wrap_dir / "omp-local").write_text("#!/bin/sh\n")
    (wrap_dir / "omp-local").chmod(0o755)
    (wrap_dir / "other-tool.txt").write_text("secret")
    monkeypatch.setenv("PATH", f"{wrap_dir}{os.pathsep}{omp_dir}{os.pathsep}/usr/bin:/bin")
    caller = tmp_path / "caller"
    caller.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    cmd = runner.local_sandbox(None, run, caller, shell=shell)
    mounts = [cmd[i:i + 3] for i in range(len(cmd) - 2) if cmd[i] == "--ro-bind"]
    assert ["--ro-bind", str((omp_dir / "omp").resolve()), "/run/agent-run-bin/omp"] in mounts
    assert ["--ro-bind", str((wrap_dir / "omp-local").resolve()), "/run/agent-run-bin/omp-local"] in mounts
    assert not any(src in {str(omp_dir.resolve()), str(wrap_dir.resolve())} for _, src, _ in mounts)
    path_at = next(i for i in range(len(cmd) - 1) if cmd[i:i + 2] == ["--setenv", "PATH"])
    assert "/run/agent-run-bin" in cmd[path_at + 2].split(os.pathsep)


def test_real_shell_sandbox_hides_unrelated_sibling_next_to_omp(audit_sandbox, monkeypatch):
    require_shell_sandbox(monkeypatch)
    caller, _, run, _ = audit_sandbox
    omp_dir = caller.parent / "omp-install"
    omp_dir.mkdir()
    (omp_dir / "omp").write_text("#!/bin/sh\necho ok\n")
    (omp_dir / "omp").chmod(0o755)
    (omp_dir / "omp-local").write_text("#!/bin/sh\nexec omp \"$@\"\n")
    (omp_dir / "omp-local").chmod(0o755)
    sibling = omp_dir / "secret-sibling.txt"
    sibling.write_text("host-secret")
    monkeypatch.setenv("PATH", f"{omp_dir}{os.pathsep}/usr/bin:/bin")
    script = caller / "check_omp.py"
    script.write_text(
        "import os, shutil\n"
        "assert shutil.which('omp') == '/run/agent-run-bin/omp'\n"
        "assert shutil.which('omp-local') == '/run/agent-run-bin/omp-local'\n"
        f"assert not os.path.exists({str(sibling)!r})\n"
        f"assert not os.path.exists({str(omp_dir)!r})\n"
        "assert not os.path.exists('/run/agent-run-bin/secret-sibling.txt')\n"
    )
    command = runner.local_sandbox(None, run, caller, shell=True)
    result = subprocess.run(command + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)],
                            env=runner.child_env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_pack_input_tar_charges_skipped_entries_and_enforces_depth_file_and_fd_bounds(tmp_path, monkeypatch):
    # Skipped entries (FIFOs and escaping links) count against LOCAL_INPUT_MAX_SCANNED.
    src = tmp_path / "skipped"
    src.mkdir()
    for i in range(6):
        os.mkfifo(src / f"p{i}.fifo")
        (src / f"esc{i}").symlink_to("/etc/passwd")
    tar_path = tmp_path / "out.tar"
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_SCANNED", 5)
    with pytest.raises(ValueError, match="scanned entry limit"):
        runner.pack_input_tar(src, tar_path)
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_SCANNED", 500_000)

    # Depth limit enforced, no partial archive left.
    deep = tmp_path / "deep"
    cur = deep
    for i in range(8):
        cur = cur / f"d{i}"
        cur.mkdir(parents=True)
    (cur / "leaf.txt").write_text("ok")
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_DEPTH", 4)
    with pytest.raises(ValueError, match="depth limit"):
        runner.pack_input_tar(deep, tar_path)
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_DEPTH", 64)

    # Per-file limit (LOCAL_FILE_LIMIT) enforced even when below LOCAL_INPUT_MAX_BYTES.
    big = tmp_path / "big"
    big.mkdir()
    (big / "huge.bin").write_bytes(b"a" * 500)
    monkeypatch.setattr(runner, "LOCAL_FILE_LIMIT", 200)
    monkeypatch.setattr(runner, "LOCAL_INPUT_MAX_BYTES", 10_000)
    with pytest.raises(ValueError, match="per-file limit"):
        runner.pack_input_tar(big, tar_path)
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))
    monkeypatch.setattr(runner, "LOCAL_FILE_LIMIT", 256 * 1024 * 1024)

    # Open descriptors stay O(1) even on a 25-deep tree.
    deep25 = tmp_path / "deep25"
    cur = deep25
    for i in range(25):
        cur = cur / f"l{i}"
        cur.mkdir(parents=True)
        (cur / "f.txt").write_text("x")
    real_open, real_close, real_dup = os.open, os.close, os.dup
    live = set()
    peak = [0]

    def track_open(*a, **k):
        fd = real_open(*a, **k)
        live.add(fd)
        peak[0] = max(peak[0], len(live))
        return fd

    def track_dup(fd):
        nfd = real_dup(fd)
        live.add(nfd)
        peak[0] = max(peak[0], len(live))
        return nfd

    def track_close(fd):
        live.discard(fd)
        return real_close(fd)

    monkeypatch.setattr(os, "open", track_open)
    monkeypatch.setattr(os, "dup", track_dup)
    monkeypatch.setattr(os, "close", track_close)
    runner.pack_input_tar(deep25, tar_path)
    assert tar_path.is_file() and peak[0] <= 8


def test_pack_input_tar_honours_deadline_and_cancellation(tmp_path, monkeypatch):
    src = tmp_path / "src"
    src.mkdir()
    for i in range(10):
        (src / f"f{i}.txt").write_text("hello" * 100)
    tar_path = tmp_path / "out.tar"
    with pytest.raises(TimeoutError, match="timed out"):
        runner.pack_input_tar(src, tar_path, deadline=time.monotonic() - 1)
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))

    calls = [0]
    def cancel_midway():
        calls[0] += 1
        return calls[0] >= 4
    with pytest.raises(RuntimeError, match="cancelled"):
        runner.pack_input_tar(src, tar_path, cancelled=cancel_midway)
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))

    # Item 4: cancellation flipping during the last file read publishes nothing.
    single = tmp_path / "single"
    single.mkdir()
    (single / "only.txt").write_text("final-bytes")
    real_fdopen = os.fdopen
    cancel_flag = [False]
    class FlipOnRead:
        def __init__(self, f):
            self._f = f
        def read(self, size=-1):
            data = self._f.read(size)
            cancel_flag[0] = True
            return data
        def __enter__(self):
            self._f.__enter__()
            return self
        def __exit__(self, *a):
            return self._f.__exit__(*a)
    def wrapped_fdopen(fd, mode="r", *a, **kw):
        f = real_fdopen(fd, mode, *a, **kw)
        return FlipOnRead(f) if mode == "rb" else f
    monkeypatch.setattr(os, "fdopen", wrapped_fdopen)
    with pytest.raises(RuntimeError, match="cancelled"):
        runner.pack_input_tar(single, tar_path, cancelled=lambda: cancel_flag[0])
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))

    # Also deadline expiring right before os.replace publishes nothing.
    now_box = [100.0]
    def flip_deadline_fdopen(fd, mode="r", *a, **kw):
        f = real_fdopen(fd, mode, *a, **kw)
        if mode != "rb":
            return f
        class AdvanceClock:
            def read(self, size=-1):
                data = f.read(size)
                now_box[0] = 200.0
                return data
            def __enter__(self):
                f.__enter__()
                return self
            def __exit__(self, *a):
                return f.__exit__(*a)
        return AdvanceClock()
    monkeypatch.setattr(os, "fdopen", flip_deadline_fdopen)
    monkeypatch.setattr(runner.time, "monotonic", lambda: now_box[0])
    with pytest.raises(TimeoutError, match="timed out"):
        runner.pack_input_tar(single, tar_path, deadline=150.0)
    assert not tar_path.exists() and not list(tmp_path.glob(".out.tar.*"))


@pytest.mark.parametrize("escapes", [False, True])
def test_local_input_path_internal_symlink_chain(tmp_path, escapes):
    # Same internal-link fixture as test_accept_snapshot_resolves_staged_symlink_chain.
    import tarfile
    src = tmp_path / "src"
    (src / "b").mkdir(parents=True)
    (src / "a").symlink_to("b/link/../outside.txt")
    (src / "b/link").symlink_to(".." if escapes else ".")
    (src / "outside.txt").write_text("fixed\n")
    (tmp_path / "outside.txt").write_text("host-secret\n")

    tar_path = tmp_path / "input-0.tar"
    runner.pack_input_tar(src, tar_path)
    dest = tmp_path / "dest"
    dest.mkdir()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"tar": str(tar_path), "dest": str(dest)}]))
    out_dir = tmp_path / "child"
    out_dir.mkdir()
    res = subprocess.run(
        [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
         "--export", "99", str(out_dir), "/bin/true"],
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    if escapes:
        assert not os.path.lexists(dest / "a")
        # Even if a crafted tar contains the escaping chain, SHELL_LAUNCHER's post-extract check refuses it.
        crafted = tmp_path / "crafted.tar"
        with tarfile.open(crafted, "w") as tar:
            for name, target in (("b/link", ".."), ("a", "b/link/../outside.txt")):
                ti = tarfile.TarInfo(name)
                ti.type = tarfile.SYMTYPE
                ti.linkname = target
                tar.addfile(ti)
        dest2 = tmp_path / "dest2"
        dest2.mkdir()
        manifest.write_text(json.dumps([{"tar": str(crafted), "dest": str(dest2)}]))
        bad = subprocess.run(
            [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
             "--export", "99", str(out_dir), "/bin/true"],
            capture_output=True, text=True, timeout=30,
        )
        assert bad.returncode != 0 and "escapes destination" in bad.stderr
    else:
        assert os.readlink(dest / "a") == "b/link/../outside.txt"
        assert (dest / "a").read_text() == "fixed\n"


@pytest.mark.parametrize("escapes", [False, True])
def test_real_shell_sandbox_preserves_internal_symlink_chain(audit_sandbox, monkeypatch, escapes):
    require_shell_sandbox(monkeypatch)
    caller, _, run, _ = audit_sandbox
    (caller / "b").mkdir()
    (caller / "a").symlink_to("b/link/../outside.txt")
    (caller / "b/link").symlink_to(".." if escapes else ".")
    (caller / "outside.txt").write_text("fixed\n")
    (caller.parent / "outside.txt").write_text("host-secret\n")
    script = caller / "check_links.py"
    if escapes:
        script.write_text(f"import os\nassert not os.path.lexists({str(caller / 'a')!r})\n")
    else:
        script.write_text(
            "import os, pathlib\n"
            f"assert os.readlink({str(caller / 'a')!r}) == 'b/link/../outside.txt'\n"
            f"assert pathlib.Path({str(caller / 'a')!r}).read_text() == 'fixed\\n'\n"
        )
    command = runner.local_sandbox(None, run, caller, shell=True)
    result = subprocess.run(command + [runner.LOCAL_ROOTFS_PYTHON, "-I", str(script)],
                            env=runner.child_env(), capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr


def test_shell_launcher_aborts_export_on_short_read_and_unreadable_middle_member(tmp_path):
    # Case 1: deterministic short read on middle member b.txt between a.txt and c.txt.
    manifest = tmp_path / "manifest.json"
    manifest.write_text("[]")
    export_dir = tmp_path / "export"
    export_dir.mkdir()
    (export_dir / "a.txt").write_text("first-file\n")
    (export_dir / "b.txt").write_text("middle-short\n")
    (export_dir / "c.txt").write_text("third-file-must-not-export\n")

    # Wrapper runs the exact SHELL_LAUNCHER source while reporting inflated st_size for b.txt's fd.
    harness = (
        "import os, sys\n"
        "target_ino = int(os.environ['SHORT_INO'])\n"
        "_fstat = os.fstat\n"
        "def fake_fstat(fd):\n"
        "    st = _fstat(fd)\n"
        "    if st.st_ino == target_ino:\n"
        "        vals = list(st)\n"
        "        vals[6] = st.st_size + 100\n"
        "        return os.stat_result(vals)\n"
        "    return st\n"
        "os.fstat = fake_fstat\n"
        "exec(compile(os.environ['LAUNCHER_SRC'], 'SHELL_LAUNCHER', 'exec'), {'__name__': '__main__'})\n"
    )
    rfd, wfd = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", harness, "-", "/dev/null", str(manifest),
             "--export", str(wfd), str(export_dir), "/bin/true"],
            env={**os.environ, "SHORT_INO": str((export_dir / "b.txt").stat().st_ino),
                 "LAUNCHER_SRC": runner.SHELL_LAUNCHER},
            pass_fds=(wfd,), stderr=subprocess.PIPE,
        )
        os.close(wfd)
        wfd = None
        with os.fdopen(rfd, "rb") as reader:
            data = reader.read()
        rfd = None
        proc.wait(timeout=30)
    finally:
        for fd in (rfd, wfd):
            if fd is not None:
                os.close(fd)

    archive = tmp_path / "child-export.tar"
    archive.write_bytes(data)
    out = tmp_path / "extracted"
    out.mkdir()
    issue = runner.extract_child_export(archive, out)
    assert issue is not None and issue.startswith("Local output export incomplete"), issue
    assert not (out / "c.txt").exists()

    # Case 2: unreadable middle member fails at member boundary -> still incomplete and c.txt absent.
    (export_dir / "b.txt").chmod(0o000)
    try:
        rfd, wfd = os.pipe()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
                 "--export", str(wfd), str(export_dir), "/bin/true"],
                pass_fds=(wfd,), stderr=subprocess.PIPE,
            )
            os.close(wfd)
            wfd = None
            with os.fdopen(rfd, "rb") as reader:
                data2 = reader.read()
            rfd = None
            proc.wait(timeout=30)
        finally:
            for fd in (rfd, wfd):
                if fd is not None:
                    os.close(fd)
    finally:
        (export_dir / "b.txt").chmod(0o600)
    archive2 = tmp_path / "child-export-2.tar"
    archive2.write_bytes(data2)
    out2 = tmp_path / "extracted2"
    out2.mkdir()
    issue2 = runner.extract_child_export(archive2, out2)
    assert issue2 == "Local output export incomplete", issue2
    assert not (out2 / "c.txt").exists()

    # Case 3: child-planted regular file or FIFO named .export-complete cannot spoof completion when another file fails.
    for planted_kind in ("file", "fifo"):
        planted = export_dir / ".export-complete"
        if planted_kind == "file":
            planted.write_text("user-file-body\n")
        else:
            os.mkfifo(planted)
        (export_dir / "c.txt").chmod(0o000)
        try:
            rfd, wfd = os.pipe()
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
                     "--export", str(wfd), str(export_dir), "/bin/true"],
                    pass_fds=(wfd,), stderr=subprocess.PIPE,
                )
                os.close(wfd)
                wfd = None
                with os.fdopen(rfd, "rb") as reader:
                    data3 = reader.read()
                rfd = None
                proc.wait(timeout=30)
            finally:
                for fd in (rfd, wfd):
                    if fd is not None:
                        os.close(fd)
        finally:
            (export_dir / "c.txt").chmod(0o600)
            planted.unlink()
        archive3 = tmp_path / f"child-export-3-{planted_kind}.tar"
        archive3.write_bytes(data3)
        out3 = tmp_path / f"extracted3-{planted_kind}"
        out3.mkdir()
        assert runner.extract_child_export(archive3, out3) == "Local output export incomplete"

    # Case 4: successful export ends with FIFO-type .export-complete and exports a real regular file .export-complete normally.
    import tarfile
    (export_dir / ".export-complete").write_text("real-output-payload\n")
    try:
        rfd, wfd = os.pipe()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
                 "--export", str(wfd), str(export_dir), "/bin/true"],
                pass_fds=(wfd,), stderr=subprocess.PIPE,
            )
            os.close(wfd)
            wfd = None
            with os.fdopen(rfd, "rb") as reader:
                data_ok = reader.read()
            rfd = None
            proc.wait(timeout=30)
        finally:
            for fd in (rfd, wfd):
                if fd is not None:
                    os.close(fd)
    finally:
        (export_dir / ".export-complete").unlink()
    archive_ok = tmp_path / "child-export-ok.tar"
    archive_ok.write_bytes(data_ok)
    with tarfile.open(archive_ok, "r") as tar:
        members = tar.getmembers()
    assert [(m.name, m.type) for m in members] == [
        (".export-complete", tarfile.REGTYPE),
        ("a.txt", tarfile.REGTYPE),
        ("b.txt", tarfile.REGTYPE),
        ("c.txt", tarfile.REGTYPE),
        (".export-complete", tarfile.FIFOTYPE),
    ]
    out_ok = tmp_path / "extracted_ok"
    out_ok.mkdir()
    assert runner.extract_child_export(archive_ok, out_ok) is None
    assert (out_ok / "c.txt").read_text() == "third-file-must-not-export\n"
    assert (out_ok / ".export-complete").read_text() == "real-output-payload\n"

    # Without a regular file named .export-complete, no .export-complete is leaked into target.
    rfd, wfd = os.pipe()
    try:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
             "--export", str(wfd), str(export_dir), "/bin/true"],
            pass_fds=(wfd,), stderr=subprocess.PIPE,
        )
        os.close(wfd)
        wfd = None
        with os.fdopen(rfd, "rb") as reader:
            data_plain = reader.read()
        rfd = None
        proc.wait(timeout=30)
    finally:
        for fd in (rfd, wfd):
            if fd is not None:
                os.close(fd)
    archive_plain = tmp_path / "child-export-plain.tar"
    archive_plain.write_bytes(data_plain)
    out_plain = tmp_path / "extracted_plain"
    out_plain.mkdir()
    assert runner.extract_child_export(archive_plain, out_plain) is None
    assert not (out_plain / ".export-complete").exists()


def test_gc_run_removes_partial_inputs_and_child_export_and_reports_errors(tmp_path):
    import fcntl
    run_dir = tmp_path / "run-1"
    run_dir.mkdir()
    meta = {"run": "run-1", "state": "ok"}
    (run_dir / "meta.json").write_text(json.dumps(meta))
    artifacts = [
        "inputs.json", ".inputs.json.deadbeef",
        "input-0.tar", ".input-0.tar.1234567890abcdef",
        "child-export.tar", ".child-export.tar.abcdef01",
    ]
    for name in artifacts:
        (run_dir / name).write_bytes(b"partial")

    # Holding runner.lock refuses gc even when meta says state=ok.
    lock_file = run_dir / "runner.lock"
    lock_file.write_text("")
    with open(lock_file, "r+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        with runner.pin_directory(run_dir) as pinned:
            with pytest.raises(ValueError, match="running worker"):
                runner.gc_run(pinned, dict(meta))
        for name in artifacts:
            assert (run_dir / name).exists()

    # Once runner.lock is released, gc removes all partial archives and child-export.tar.
    with runner.pin_directory(run_dir) as pinned:
        cleared = dict(meta)
        runner.gc_run(pinned, cleared)
    assert cleared.get("gc_at")
    for name in artifacts:
        assert not (run_dir / name).exists()

    # Cleanup error (directory at child-export.tar fails os.unlink) is reported and gc_at stays unset.
    (run_dir / "child-export.tar").mkdir()
    failed_meta = {"run": "run-1", "state": "ok"}
    with runner.pin_directory(run_dir) as pinned:
        with pytest.raises(RuntimeError, match="child-export.tar"):
            runner.gc_run(pinned, failed_meta)
    assert "child-export.tar" in failed_meta.get("gc_artifact_error", "")
    assert "gc_at" not in failed_meta


def test_model_relay_cleans_socket_dir_on_bind_failure_and_uses_xdg_runtime_dir(tmp_path, monkeypatch):
    import stat as stat_mod
    orig_xdg = os.environ.get("XDG_RUNTIME_DIR")
    orig_tmp = os.environ.get("TMPDIR")
    # Item 5: unset, symlink, wrong-mode, or wrong-owner XDG_RUNTIME_DIR fails cleanly and never falls back to TMPDIR.
    fallback_tmp = tmp_path / "never-touch-tmp"
    fallback_tmp.mkdir()
    monkeypatch.setenv("TMPDIR", str(fallback_tmp))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with pytest.raises(RuntimeError, match="XDG_RUNTIME_DIR"):
        runner.model_relay("http://127.0.0.1:18080/v1")
    assert list(fallback_tmp.iterdir()) == []

    bad_mode = tmp_path / "rt-755"
    bad_mode.mkdir(mode=0o755)
    os.chmod(bad_mode, 0o755)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(bad_mode))
    with pytest.raises(RuntimeError, match="0700"):
        runner.model_relay("http://127.0.0.1:18080/v1")

    rt_link = tmp_path / "rt-link"
    rt_link.symlink_to(bad_mode)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(rt_link))
    with pytest.raises(RuntimeError, match="directory"):
        runner.model_relay("http://127.0.0.1:18080/v1")

    xdg_rt = tmp_path / "rt"
    xdg_rt.mkdir(mode=0o700)
    os.chmod(xdg_rt, 0o700)
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_rt))

    # Wrong owner check.
    real_getuid = os.getuid
    monkeypatch.setattr(os, "getuid", lambda: real_getuid() + 1)
    with pytest.raises(RuntimeError, match="owned by uid"):
        runner.model_relay("http://127.0.0.1:18080/v1")
    monkeypatch.setattr(os, "getuid", real_getuid)

    # Cleanup is registered immediately after mkdtemp (before chmod and bind), and chmod failure cleans up.
    events = []
    real_atexit = runner.atexit.register
    real_chmod = os.chmod
    def track_atexit(fn, *a, **kw):
        events.append("atexit")
        return real_atexit(fn, *a, **kw)
    def fail_chmod(p, mode):
        events.append("chmod")
        raise PermissionError("simulated chmod failure")
    monkeypatch.setattr(runner.atexit, "register", track_atexit)
    monkeypatch.setattr(os, "chmod", fail_chmod)
    with pytest.raises(PermissionError, match="simulated chmod failure"):
        runner.model_relay("http://127.0.0.1:18080/v1")
    assert events == ["atexit", "chmod"]
    assert list(xdg_rt.iterdir()) == []
    monkeypatch.setattr(os, "chmod", real_chmod)
    monkeypatch.setattr(runner.atexit, "register", real_atexit)

    # Startup bind failure leaves no directory behind.
    real_socket = runner.socket.socket
    class FailingUnixSocket:
        def __init__(self, family=socket.AF_INET, *a, **k):
            if family == socket.AF_UNIX:
                self._unix = True
            else:
                self._sock = real_socket(family, *a, **k)
                self._unix = False
        def bind(self, addr):
            raise OSError("simulated bind failure")
        def close(self):
            pass

    monkeypatch.setattr(runner.socket, "socket", FailingUnixSocket)
    with pytest.raises(OSError, match="simulated bind failure"):
        runner.model_relay("http://127.0.0.1:18080/v1")
    assert list(xdg_rt.iterdir()) == []
    assert runner.RELAY_PORT != 8080 and 1024 < runner.RELAY_PORT < 65536
    assert not (32768 <= runner.RELAY_PORT <= 60999)

    # Normal startup creates a 0700 directory in a short private base (skip if none short enough for AF_UNIX).
    monkeypatch.setattr(runner.socket, "socket", real_socket)
    if orig_xdg is not None:
        monkeypatch.setenv("XDG_RUNTIME_DIR", orig_xdg)
    else:
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    if orig_tmp is not None:
        monkeypatch.setenv("TMPDIR", orig_tmp)
    else:
        monkeypatch.delenv("TMPDIR", raising=False)
    short_rt, owned = _make_short_private_runtime_dir(tmp_path)
    if short_rt is None:
        pytest.skip("no private runtime directory short enough for AF_UNIX")
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(short_rt))
    try:
        sock_path = runner.model_relay("http://127.0.0.1:18080/v1")
        try:
            assert sock_path.parent.parent == short_rt
            assert stat_mod.S_IMODE(os.lstat(sock_path.parent).st_mode) == 0o700
        finally:
            shutil.rmtree(sock_path.parent, ignore_errors=True)
    finally:
        if owned:
            shutil.rmtree(short_rt, ignore_errors=True)


def test_local_truthful_copy_help_and_visible_channels_message(tmp_path, monkeypatch):
    ask_help = runner.LANE_HELP["ask"]
    assert "agent-run-local-rootfs" in ask_help
    assert "private writable" in ask_help and "read-only inputs" not in ask_help
    assert "command-writable" in ask_help

    root = tmp_path / "tree"
    root.mkdir()
    for i in range(4):
        (root / f"f{i}").write_text("x")
    monkeypatch.setattr(runner, "LOCAL_INPUT_SCAN_LIMIT", 2)
    with pytest.raises(ValueError, match="host trees") as exc:
        runner.visible_channels([root], strict=[root])
    assert "smaller input" not in str(exc.value)


def test_verify_local_checks_omp_tools_after_executable_and_shell_flags(tmp_path):
    # 1. Spoofed --tools in --setenv before omp-local cannot bypass verification.
    def run_verify(sub, argv, *, local_shell=False, offered_tools=None):
        case = tmp_path / sub
        case.mkdir()
        (case / "child/sessions").mkdir(parents=True)
        write_records(case / "child/sessions/t_s1.jsonl", [
            {"type": "model_change", "model": "vllm/m", "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": {"role": "assistant", "model": "m", "provider": "vllm",
                                            "stopReason": "stop", "content": [{"type": "text", "text": '{"ok": true}'}]}},
        ])
        write_records(case / "events.jsonl", [
            {"type": "session", "id": "s1"},
            {"type": "message_end", "message": {"role": "assistant", "model": "m", "provider": "vllm",
                                                "stopReason": "stop", "content": [{"type": "text", "text": '{"ok": true}'}]}},
        ])
        meta = {"lane": "ask", "model": "m", "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
                "local_shell": local_shell, "sandbox_argv": argv, "child": {"transcript_path": None}}
        if offered_tools is not None:
            meta["offered_tools"] = offered_tools
        return runner.verify_local(case, meta)

    for name, flags in (("missing_net", []), ("shared_net", ["--unshare-net", "--share-net"])):
        result = run_verify(name, [
            "/usr/bin/bwrap", *flags, "--ro-bind", "/", "/", "--setenv", "FAKE", "--unshare-net",
            "omp-local", "--tools", "read,grep,glob,bash",
        ])
        assert not result["sandbox_ok"]

    # Env value spoofing --tools read,grep,glob,bash while omp-local actually gets edit/write.
    v = run_verify("spoof_env", [
        "/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/",
        "--setenv", "FAKE1", "--tools", "--setenv", "FAKE2", "read,grep,glob,bash",
        "omp-local", "--tools", "read,edit,write,grep,glob",
    ], offered_tools="read,grep,glob,bash")
    assert not v["tools_ok"] and any("local offered tools" in i for i in v["issues"])

    # local_shell=True requires --clearenv and --disable-userns as real bwrap flags (not env values).
    v_missing_clear = run_verify("missing_clear", [
        "/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "--disable-userns",
        "--setenv", "FAKE", "--clearenv",
        "omp-local", "--tools", "read,grep,glob,bash",
    ], local_shell=True, offered_tools="read,grep,glob,bash")
    assert not v_missing_clear["sandbox_ok"]

    v_missing_userns = run_verify("missing_userns", [
        "/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "--clearenv",
        "--setenv", "FAKE", "--disable-userns",
        "omp-local", "--tools", "read,grep,glob,bash",
    ], local_shell=True, offered_tools="read,grep,glob,bash")
    assert not v_missing_userns["sandbox_ok"]

    # Full SHELL_LAUNCHER argv with --clearenv and --disable-userns passes both checks.
    v_ok = run_verify("full_shell_ok", [
        "/usr/bin/bwrap", "--die-with-parent", "--unshare-net", "--unshare-user", "--disable-userns", "--clearenv",
        "--ro-bind", "/r/usr", "/usr", "--remount-ro", "/",
        runner.LOCAL_ROOTFS_PYTHON, "-I", "-c", runner.SHELL_LAUNCHER,
        str(runner.RELAY_PORT), runner.RELAY_INSIDE, "/run/agent-run-inputs/manifest.json",
        "--export", str(runner.LOCAL_EXPORT_FD), "/tmp/child",
        "omp-local", "-p", "--mode", "json", "--tools", "read,grep,glob,bash",
    ], local_shell=True, offered_tools="read,grep,glob,bash")
    assert v_ok["sandbox_ok"] and v_ok["tools_ok"] and not v_ok["issues"]


def test_local_max_time_headroom_and_floor(tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe):
    assert runner.local_max_time(1800) == 1770
    assert runner.local_max_time(900) == 870
    assert runner.local_max_time(120) == 90
    assert runner.local_max_time(60) == 36
    assert runner.local_max_time(30) == 18
    assert runner.local_max_time(11) == 7
    assert runner.local_max_time(10) == 6
    assert runner.local_max_time(1) == 1

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    # Item 1: fixed-clock argv checks across shell consult, worker lane, and non-shell ask.
    fixed_clock = lambda: 1000.0
    monkeypatch.setattr(runner.time, "monotonic", fixed_clock)
    seen = []
    def inspect(command, *args, **kwargs):
        seen.append(int(command[command.index("--max-time") + 1]))
        raise ValueError("inspected")
    monkeypatch.setattr(runner, "execute", inspect)

    runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "60"])
    runner.main(["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "60"])
    monkeypatch.setattr(runner, "LOCAL_ASK_TOOLS", ("read", "grep", "glob"))
    runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "60"])
    assert seen == [36, 60, 60]


def test_local_shell_timeout_on_omp_max_time_and_probe_expiry(tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    def latest_meta(run_home):
        metas = sorted(run_home.glob("*/meta.json"))
        assert len(metas) == 1
        return json.loads(metas[0].read_text())

    def make_launcher_executor(fake_omp, *, slow_export_seconds=0.0, mutate_meta=None, force_terminal=None):
        """Run the real SHELL_LAUNCHER (without bwrap) against fake_omp and pipe export to child-export.tar."""
        manifest = tmp_path / "empty-manifest.json"
        manifest.write_text("[]")
        wrapper = (
            "import os, time\n"
            "delay = float(os.environ.get('TEST_SLOW_EXPORT', '0'))\n"
            "if delay > 0:\n"
            "    _real_walk = os.walk\n"
            "    def _slow_walk(*a, **kw):\n"
            "        time.sleep(delay)\n"
            "        return _real_walk(*a, **kw)\n"
            "    os.walk = _slow_walk\n"
            "exec(compile(os.environ['LAUNCHER_SRC'], 'SHELL_LAUNCHER', 'exec'), {'__name__': '__main__'})\n"
        )

        def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
            meta["sandbox_argv"] = list(command)
            if mutate_meta is not None:
                mutate_meta(meta)
            omp_idx = command.index("omp-local")
            run_path = Path(str(run))
            export_dir = run_path / "sandbox-child"
            export_dir.mkdir(exist_ok=True)
            omp_args = [str(fake_omp), *command[omp_idx + 1:]]
            # Redirect --session-dir to export_dir/sessions so SHELL_LAUNCHER exports it.
            if "--session-dir" in omp_args:
                si = omp_args.index("--session-dir")
                omp_args[si + 1] = str(export_dir / "sessions")
            rfd, wfd = os.pipe()
            try:
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-c", wrapper, "-", "/dev/null", str(manifest),
                     "--export", str(wfd), str(export_dir), *omp_args],
                    env={**os.environ, "LAUNCHER_SRC": runner.SHELL_LAUNCHER,
                         "TEST_SLOW_EXPORT": str(slow_export_seconds)},
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, pass_fds=(wfd,),
                )
                os.close(wfd)
                wfd = None
                with os.fdopen(rfd, "rb") as reader:
                    export_bytes = reader.read()
                rfd = None
                stdout, stderr = proc.communicate(timeout=30)
            finally:
                for fd in (rfd, wfd):
                    if fd is not None:
                        os.close(fd)
            (run_path / "events.jsonl").write_text(stdout)
            (run_path / "stderr.log").write_text(stderr)
            (run_path / "child-export.tar").write_bytes(export_bytes)
            return proc.returncode, force_terminal

        return _exec

    fake_omp = tmp_path / "fake-omp-local"

    # Case 1: OMP runs at least its --max-time with clean verification -> SHELL_LAUNCHER exits 124 -> timeout.
    fake_omp.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys, time\n"
        "args = sys.argv[1:]\n"
        "mt = int(args[args.index('--max-time') + 1])\n"
        "sdir = pathlib.Path(args[args.index('--session-dir') + 1])\n"
        "sdir.mkdir(parents=True, exist_ok=True)\n"
        "msg = {'role': 'assistant', 'provider': 'vllm', 'model': 'test-local', 'stopReason': 'stop',\n"
        "       'content': [{'type': 'text', 'text': json.dumps({'paths': [], 'checks_run': [], 'summary': 'ok', 'blockers': []})}]}\n"
        "tr = [json.dumps({'type': 'model_change', 'model': 'vllm/test-local', 'resolvedModelIsFallback': False}),\n"
        "      json.dumps({'type': 'thinking_level_change', 'thinkingLevel': 'medium'}),\n"
        "      json.dumps({'type': 'message', 'message': msg})]\n"
        "(sdir / '2026_s1.jsonl').write_text('\\n'.join(tr) + '\\n')\n"
        "print(json.dumps({'type': 'session', 'id': 's1'}))\n"
        "print(json.dumps({'type': 'message_end', 'message': msg}))\n"
        "time.sleep(mt + 0.05)\n"
        "sys.exit(1)\n"
    )
    fake_omp.chmod(0o755)
    monkeypatch.setattr(runner, "execute", make_launcher_executor(fake_omp))
    runs1 = tmp_path / "runs-timeout"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs1))
    # Pin omp_max_time=1s while giving the outer runner deadline generous headroom (--timeout 10)
    # so CPU load during Python startup/tar/verify cannot expire the outer deadline before launch/verify.
    with monkeypatch.context() as mp:
        mp.setattr(runner, "local_max_time", lambda _rem: 1)
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1
        meta = latest_meta(runs1)
        assert meta["state"] == "timeout" and meta["exit_code"] == runner.LOCAL_OMP_TIMEOUT_EXIT, meta

        # Case 1b: OMP hits --max-time without transcript attestation (verification issue) -> unverified (fail closed).
        fake_omp.write_text(
            "#!/usr/bin/env python3\n"
            "import json, sys, time\n"
            "args = sys.argv[1:]\n"
            "mt = int(args[args.index('--max-time') + 1])\n"
            "time.sleep(mt + 0.05)\n"
            "msg = {'role': 'assistant', 'provider': 'vllm', 'model': 'test-local', 'stopReason': 'aborted',\n"
            "       'content': [{'type': 'text', 'text': '{\"summary\": \"partial\", \"findings\": []}'}]}\n"
            "print(json.dumps({'type': 'session', 'id': 's1'}))\n"
            "print(json.dumps({'type': 'message_end', 'message': msg}))\n"
            "sys.exit(0)\n"
        )
        runs1b = tmp_path / "runs-timeout-aborted"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs1b))
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1
        meta = latest_meta(runs1b)
        assert meta["state"] == "unverified" and meta["exit_code"] == runner.LOCAL_OMP_TIMEOUT_EXIT, meta

        # Case 2: OMP exits with code 2 early (well before --max-time), then slow export pushes total elapsed past --max-time -> not timeout (exit_code=2).
        fake_omp.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "time.sleep(0.05)\n"
            "sys.exit(2)\n"
        )
        monkeypatch.setattr(runner, "execute", make_launcher_executor(fake_omp, slow_export_seconds=1.1))
        runs2 = tmp_path / "runs-early-exit2-slow-export"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs2))
        # omp_max_time=1s (within 10s runner deadline); OMP runs 0.05s and exits 2, export sleeps 1.1s (total > 1s).
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1
        meta = latest_meta(runs2)
        assert meta["state"] == "unverified" and meta["exit_code"] == 2, meta

    # Case 2b: child exiting 124 early (before --max-time) cannot spoof launcher timeout signal (remapped to 125).
    fake_omp.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(124)\n")
    monkeypatch.setattr(runner, "execute", make_launcher_executor(fake_omp))
    runs2b = tmp_path / "runs-spoof-124"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs2b))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = latest_meta(runs2b)
    assert meta["state"] == "unverified" and meta["exit_code"] == 125, meta

    with monkeypatch.context() as mp:
        mp.setattr(runner, "local_max_time", lambda _rem: 1)
        # Case 2c: OMP exits 0 early, export fails (incomplete) after sleeping past --max-time -> unverified (not timeout).
        fake_omp.write_text("#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n")
        def late_export_fail(command, cwd, run, meta, deadline, interrupted, **kwargs):
            meta["sandbox_argv"] = list(command)
            run_path = Path(str(run))
            (run_path / "events.jsonl").write_text("")
            (run_path / "stderr.log").write_text("")
            time.sleep(1.1)
            _tar(run_path / "child-export.tar", [("partial.txt", "file", b"hi")])  # missing FIFO sentinel
            return 0, None
        monkeypatch.setattr(runner, "execute", late_export_fail)
        runs2c = tmp_path / "runs-late-export-fail"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs2c))
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1
        meta = latest_meta(runs2c)
        assert meta["state"] == "unverified" and meta.get("child_export_issue") == "Local output export incomplete", meta

        # Case 3: integrity issues near/at the limit are NEVER relabeled as timeout -> unverified.
        # 3a: sandbox_ok false (missing --clearenv in sandbox_argv) when OMP hits --max-time.
        fake_omp.write_text(
            "#!/usr/bin/env python3\n"
            "import sys, time\n"
            "args = sys.argv[1:]\n"
            "mt = int(args[args.index('--max-time') + 1])\n"
            "time.sleep(mt + 0.05)\n"
            "sys.exit(1)\n"
        )
        monkeypatch.setattr(
            runner, "execute",
            make_launcher_executor(fake_omp, mutate_meta=lambda m: m["sandbox_argv"].remove("--clearenv")),
        )
        runs3a = tmp_path / "runs-integrity-sandbox"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs3a))
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1
        meta = latest_meta(runs3a)
        assert meta["state"] == "unverified" and meta["verification"]["sandbox_ok"] is False, meta

        # 3b: argv mismatch (--tools tampered in sandbox_argv) when OMP hits --max-time.
        def tamper_tools(m):
            ti = m["sandbox_argv"].index("--tools")
            m["sandbox_argv"][ti + 1] = "read,edit,write,grep,glob"

        monkeypatch.setattr(runner, "execute", make_launcher_executor(fake_omp, mutate_meta=tamper_tools))
        runs3b = tmp_path / "runs-integrity-argv"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs3b))
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1
        meta = latest_meta(runs3b)
        assert meta["state"] == "unverified" and any("local offered tools" in i for i in meta["verification"]["issues"]), meta

    # 3c: prohibited tool (tools_ok false) emitted in events right as runner deadline fires.
    fake_omp.write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        "msg = {'role': 'assistant', 'provider': 'vllm', 'model': 'test-local', 'stopReason': 'aborted',\n"
        "       'content': [{'type': 'toolCall', 'name': 'write', 'arguments': {}}]}\n"
        "print(json.dumps({'type': 'session', 'id': 's1'}))\n"
        "print(json.dumps({'type': 'message_end', 'message': msg}))\n"
        "sys.exit(1)\n"
    )
    monkeypatch.setattr(runner, "execute", make_launcher_executor(fake_omp, force_terminal="timeout"))
    runs3c = tmp_path / "runs-integrity-tools"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs3c))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = latest_meta(runs3c)
    assert meta["state"] == "unverified" and meta["verification"]["tools_ok"] is False, meta

    # Case 4: input-extraction probe consuming the run deadline -> timeout; hitting only its 60s cap -> failed.
    real_popen = subprocess.Popen
    real_sleep = time.sleep
    clock = [2000.0]
    probe_waits = []
    active_probes = []
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    def probe_sleep(dt):
        # Advance the fake clock only from the stalled probe's poll(), never from sleep().
        # Skip real sleeping only while a fake hanging probe is alive; real subprocess poll
        # loops (git worktree/config/patch capture) sleep normally with the fake clock frozen.
        if any(p.returncode is None for p in active_probes):
            return
        real_sleep(dt)

    monkeypatch.setattr(runner.time, "sleep", probe_sleep)

    def probe_hang(command, *args, **kwargs):
        if command and command[0] == "/fake/bwrap":
            start = clock[0]
            proc = _FakeProbePopen(hang=True)
            real_poll = proc.poll
            real_kill = proc.kill

            def advance_poll():
                rc = real_poll()
                if rc is None:
                    clock[0] += 0.5
                return rc

            def record_kill():
                probe_waits.append(clock[0] - start)
                real_kill()

            proc.poll = advance_poll
            proc.kill = record_kill
            active_probes.append(proc)
            return proc
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", probe_hang)
    runs4 = tmp_path / "runs-shell-probe-deadline"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs4))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = latest_meta(runs4)
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert len(probe_waits) == 1 and 10 <= probe_waits[0] < 12

    # Case 5: worker bwrap probe hitting its 60 s cap in an 1800 s run -> failed (not timeout).
    probe_waits.clear()
    active_probes.clear()
    runs5 = tmp_path / "runs-worker-probe-cap"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs5))
    code = runner.main(["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "1800"])
    assert code == 1
    meta = latest_meta(runs5)
    assert meta["state"] == "failed", meta
    assert len(probe_waits) == 1 and 60 <= probe_waits[0] < 62

    # Case 5b: worker bwrap probe consuming a short run deadline (10 s) -> unverified (late Local).
    probe_waits.clear()
    active_probes.clear()
    runs5b = tmp_path / "runs-worker-probe-deadline"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs5b))
    code = runner.main(["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = latest_meta(runs5b)
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert len(probe_waits) == 1 and 10 <= probe_waits[0] < 12


def test_local_scope_probe_deadline_and_cap(tmp_path, environment, monkeypatch):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "scope_prefix", lambda: (["/fake/systemd-run", "--user", "--scope", "--"], dict(os.environ)))

    def latest_meta(run_home):
        metas = sorted(run_home.glob("*/meta.json"))
        assert len(metas) == 1
        return json.loads(metas[0].read_text())

    clock = [1000.0]
    real_sleep = time.sleep
    probes = []
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        runner.time, "sleep",
        lambda dt: None if any(p.returncode is None for p in probes) else real_sleep(dt),
    )
    monkeypatch.setattr(runner, "process_start", lambda _pid: None)

    real_popen = subprocess.Popen
    probed_durations = []

    class StalledProbe:
        def __init__(self, start_time):
            self.pid = 999999
            self.returncode = None
            self.stderr = None
            self.start_time = start_time
            self.killed = False

        def poll(self):
            if self.returncode is None:
                clock[0] += 5.0
            return self.returncode

        def kill(self):
            self.killed = True
            self.returncode = -9
            probed_durations.append(clock[0] - self.start_time)

        def wait(self, timeout=None):
            return self.returncode

    def fake_popen(command, *args, **kwargs):
        if command[0] == "/fake/systemd-run":
            p = StalledProbe(clock[0])
            probes.append(p)
            return p
        return real_popen(command, *args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", fake_popen)

    # Scope probe consuming the run deadline (10 s <= 30 s cap) -> unverified (past Local deadline).
    runs_deadline = tmp_path / "runs-scope-probe-deadline"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_deadline))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = latest_meta(runs_deadline)
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert len(probes) == 1 and probes[0].killed
    assert len(probed_durations) == 1 and probed_durations[0] <= 10.0

    # Scope probe hitting only its 30 s cap in an 1800 s run -> failed (well before run deadline).
    probes.clear()
    probed_durations.clear()
    clock[0] = 2000.0
    runs_cap = tmp_path / "runs-scope-probe-cap"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_cap))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "1800"])
    assert code == 1
    meta = latest_meta(runs_cap)
    assert meta["state"] == "failed", meta
    assert "did not start within 30 s" in meta["error"]
    assert len(probes) == 1 and probes[0].killed
    assert probed_durations == [30.0]


def test_local_input_symlinks_resolve_actually_not_lexically(tmp_path):
    import tarfile
    src = tmp_path / "src"
    (src / "usr/bin").mkdir(parents=True)
    (src / "bin").symlink_to("usr/bin")
    (src / "target.txt").write_text("target-body\n")
    (src / "entry").symlink_to("bin/../../target.txt")

    (src / "inside/nested").mkdir(parents=True)
    (src / "deep").symlink_to("inside/nested")
    (src / "keep.txt").write_text("keep-body\n")
    (src / "shortcut").symlink_to("deep/../../keep.txt")

    (tmp_path / "outside.txt").write_text("host-secret\n")
    (src / "esc").symlink_to("bin/../../../outside.txt")

    # Source side reads the intended in-root files.
    assert (src / "entry").read_text() == "target-body\n"
    assert (src / "shortcut").read_text() == "keep-body\n"

    tar_path = tmp_path / "inputs.tar"
    runner.pack_input_tar(src, tar_path)
    with tarfile.open(tar_path, "r") as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert "entry" in members and members["entry"].linkname == "bin/../../target.txt"
    assert "shortcut" in members and members["shortcut"].linkname == "deep/../../keep.txt"
    assert "bin" in members and members["bin"].linkname == "usr/bin"
    assert "deep" in members and members["deep"].linkname == "inside/nested"
    assert "esc" not in members

    # Extract via SHELL_LAUNCHER and verify both links preserve original text and read the same files.
    dest = tmp_path / "dest"
    dest.mkdir()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"tar": str(tar_path), "dest": str(dest)}]))
    out_dir = tmp_path / "child"
    out_dir.mkdir()
    res = subprocess.run(
        [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
         "--export", "99", str(out_dir), "/bin/true"],
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert os.readlink(dest / "entry") == "bin/../../target.txt"
    assert os.readlink(dest / "shortcut") == "deep/../../keep.txt"
    assert (dest / "entry").read_text() == (src / "entry").read_text() == "target-body\n"
    assert (dest / "shortcut").read_text() == (src / "shortcut").read_text() == "keep-body\n"
    assert not os.path.lexists(dest / "esc")

    # Also works when entry/shortcut precede bin/deep in archive member order, and rejects crafted escaping link.
    reordered = tmp_path / "reordered.tar"
    with tarfile.open(reordered, "w") as tar:
        for name, target in (("entry", "bin/../../target.txt"), ("bin", "usr/bin")):
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.SYMTYPE
            ti.linkname = target
            tar.addfile(ti)
        d = tarfile.TarInfo("usr/bin")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tar.addfile(d)
        import io
        f = tarfile.TarInfo("target.txt")
        f.size = len(b"target-body\n")
        tar.addfile(f, io.BytesIO(b"target-body\n"))
    dest2 = tmp_path / "dest2"
    dest2.mkdir()
    manifest.write_text(json.dumps([{"tar": str(reordered), "dest": str(dest2)}]))
    res2 = subprocess.run(
        [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
         "--export", "99", str(out_dir), "/bin/true"],
        capture_output=True, text=True, timeout=30,
    )
    assert res2.returncode == 0, res2.stderr
    assert (dest2 / "entry").read_text() == "target-body\n"

    crafted_esc = tmp_path / "crafted-esc.tar"
    with tarfile.open(crafted_esc, "w") as tar:
        d = tarfile.TarInfo("usr/bin")
        d.type = tarfile.DIRTYPE
        d.mode = 0o755
        tar.addfile(d)
        for name, target in (("bin", "usr/bin"), ("esc", "bin/../../../outside.txt")):
            ti = tarfile.TarInfo(name)
            ti.type = tarfile.SYMTYPE
            ti.linkname = target
            tar.addfile(ti)
    dest3 = tmp_path / "dest3"
    dest3.mkdir()
    manifest.write_text(json.dumps([{"tar": str(crafted_esc), "dest": str(dest3)}]))
    bad = subprocess.run(
        [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
         "--export", "99", str(out_dir), "/bin/true"],
        capture_output=True, text=True, timeout=30,
    )
    assert bad.returncode != 0 and "escapes destination" in bad.stderr


def test_visible_channels_incremental_and_honours_deadline_and_cancellation(tmp_path, monkeypatch, mocked_bwrap_probe):
    root = tmp_path / "tree"
    root.mkdir()
    sample = root / "sample"
    sample.write_text("x")
    sample_stat = os.lstat(sample)

    class FakeEntry:
        def __init__(self, name):
            self.name = name
        def stat(self, *, follow_symlinks=True):
            return sample_stat

    pulled = [0]
    class LazyScandir:
        def __init__(self, total):
            self._total = total
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def __iter__(self):
            for i in range(self._total):
                pulled[0] += 1
                yield FakeEntry(f"f{i}")

    real_scandir = os.scandir
    def intercept_scandir(p):
        if Path(p) == root:
            return LazyScandir(1000)
        return real_scandir(p)

    # Item 6: charges entries incrementally as they arrive, without materializing all 1000 entries.
    with monkeypatch.context() as m:
        m.setattr(os, "scandir", intercept_scandir)
        m.setattr(runner, "LOCAL_INPUT_SCAN_LIMIT", 3)
        with pytest.raises(ValueError, match="host trees"):
            runner.visible_channels([root], strict=[root])
        assert pulled[0] == 4

        # Item 6: honours deadline and cancellation mid-enumeration.
        m.setattr(runner, "LOCAL_INPUT_SCAN_LIMIT", 10_000)
        pulled[0] = 0
        with pytest.raises(TimeoutError, match="timed out"):
            runner.visible_channels([root], strict=[root], deadline=time.monotonic() - 1)
        assert pulled[0] == 0

        pulled[0] = 0
        with pytest.raises(RuntimeError, match="cancelled"):
            runner.visible_channels([root], strict=[root], cancelled=lambda: pulled[0] >= 3)
        assert pulled[0] == 3

    # local_shell_sandbox forwards deadline/cancelled into visible_channels.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    run = tmp_path / "run"
    run.mkdir()
    with pytest.raises(TimeoutError, match="scan timed out"):
        runner.local_sandbox(None, run, caller, shell=True, deadline=time.monotonic() - 1)
    with pytest.raises(RuntimeError, match="scan cancelled"):
        runner.local_sandbox(None, run, caller, shell=True, cancelled=lambda: True)


def test_local_worker_and_nonshell_relay_without_xdg_runtime_dir(tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe):
    import stat as stat_mod
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    endpoint = "http://127.0.0.1:18080/v1"
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", endpoint))

    # Track bwrap probe calls and clean up any relay socket dirs created by model_relay.
    probes = []
    created_relay_dirs = []
    real_popen = subprocess.Popen
    def spy_popen(cmd, *a, **kw):
        if cmd and cmd[0] == "/fake/bwrap" and cmd[-1] == "/bin/true":
            probes.append(list(cmd))
            # Extract the host socket path bound to RELAY_INSIDE.
            for i in range(len(cmd) - 2):
                if cmd[i] == "--ro-bind" and cmd[i + 2] == runner.RELAY_INSIDE:
                    created_relay_dirs.append(Path(cmd[i + 1]).parent)
            return _FakeProbePopen(0)
        return real_popen(cmd, *a, **kw)
    monkeypatch.setattr(subprocess, "Popen", spy_popen)
    monkeypatch.setattr(runner, "execute", lambda *a, **kw: (0, "failed"))

    try:
        # 1. Worker path with configured endpoint and XDG_RUNTIME_DIR unset reaches the sandbox probe.
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        runs_unset = tmp_path / "runs-worker-unset"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs_unset))
        runner.main(["local", "--repo", str(repo), "--brief", str(brief)])
        assert len(probes) == 1
        assert len(created_relay_dirs) == 1
        assert stat_mod.S_IMODE(os.lstat(created_relay_dirs[-1]).st_mode) == 0o700

        # 2. Worker path with configured endpoint and a foreign XDG_RUNTIME_DIR ignores foreign dir and reaches probe.
        foreign_rt = tmp_path / "foreign-rt"
        foreign_rt.mkdir(mode=0o700)
        os.chmod(foreign_rt, 0o700)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(foreign_rt))
        real_lstat = os.lstat
        def fake_lstat(p, *a, **kw):
            st = real_lstat(p, *a, **kw)
            if Path(p) == foreign_rt:
                vals = list(st)
                vals[4] = os.getuid() + 1  # st_uid != our uid
                return os.stat_result(vals)
            return st
        monkeypatch.setattr(os, "lstat", fake_lstat)
        runs_foreign = tmp_path / "runs-worker-foreign"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs_foreign))
        runner.main(["local", "--repo", str(repo), "--brief", str(brief)])
        assert len(probes) == 2
        assert len(created_relay_dirs) == 2
        assert created_relay_dirs[-1].parent != foreign_rt
        assert list(foreign_rt.iterdir()) == []
        assert stat_mod.S_IMODE(real_lstat(created_relay_dirs[-1]).st_mode) == 0o700
        monkeypatch.setattr(os, "lstat", real_lstat)

        # 3. Non-shell ask with XDG_RUNTIME_DIR unset also succeeds and reaches probe.
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        caller = tmp_path / "caller"
        caller.mkdir()
        run_ns = tmp_path / "run-nonshell"
        run_ns.mkdir()
        cmd = runner.local_sandbox(None, run_ns, caller, (), endpoint, shell=False)
        assert len(probes) == 3 and runner.RELAY_INSIDE in cmd

        # 4. Shell consult still strictly refuses unset or foreign XDG_RUNTIME_DIR.
        run_sh = tmp_path / "run-shell"
        run_sh.mkdir()
        with pytest.raises(RuntimeError, match="XDG_RUNTIME_DIR"):
            runner.local_sandbox(None, run_sh, caller, (), endpoint, shell=True)
        monkeypatch.setenv("XDG_RUNTIME_DIR", str(foreign_rt))
        monkeypatch.setattr(os, "lstat", fake_lstat)
        with pytest.raises(RuntimeError, match="owned by uid"):
            runner.local_sandbox(None, run_sh, caller, (), endpoint, shell=True)
        monkeypatch.setattr(os, "lstat", real_lstat)

        # 5. Fallback path registers atexit cleanup immediately after mkdtemp (before chmod/bind).
        monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
        events = []
        real_atexit = runner.atexit.register
        real_chmod = os.chmod
        monkeypatch.setattr(runner.atexit, "register", lambda fn, *a, **kw: (events.append("atexit"), real_atexit(fn, *a, **kw))[1])
        def fail_chmod(p, mode):
            events.append("chmod")
            raise PermissionError("simulated fallback chmod failure")
        monkeypatch.setattr(os, "chmod", fail_chmod)
        with pytest.raises(PermissionError, match="simulated fallback chmod failure"):
            runner.model_relay(endpoint, require_runtime_dir=False)
        assert events == ["atexit", "chmod"]
        monkeypatch.setattr(os, "chmod", real_chmod)
        monkeypatch.setattr(runner.atexit, "register", real_atexit)
    finally:
        for d in created_relay_dirs:
            shutil.rmtree(d, ignore_errors=True)


def test_local_input_symlinks_through_omitted_omp_and_skipped_entries(tmp_path):
    import tarfile
    src = tmp_path / "src"
    (src / "inside/nested").mkdir(parents=True)
    (src / "keep.txt").write_text("keep-body\n")
    (src / "inside/alt.txt").write_text("alt-body\n")
    (tmp_path / "keep.txt").write_text("host-outside-secret\n")

    # Top-level .omp is omitted; links resolving through .omp must be dropped instead of aborting extraction.
    (src / ".omp").symlink_to("inside/nested")
    (src / "shortcut").symlink_to(".omp/../../keep.txt")
    (src / "indirect").symlink_to(".omp/../alt.txt")
    # Valid links that do NOT depend on omitted entries stay valid and keep their link text.
    (src / "deep").symlink_to("inside/nested")
    (src / "valid_shortcut").symlink_to("deep/../../keep.txt")
    # Link through an omitted FIFO and link chained through a dropped escaping link are also dropped.
    os.mkfifo(src / "chan.fifo")
    (src / "via_fifo").symlink_to("chan.fifo/../keep.txt")
    (src / "bad_esc").symlink_to("../outside_dir/a/b")
    (src / "via_bad").symlink_to("bad_esc/../../keep.txt")

    # On host, shortcut resolves inside src (to keep.txt), demonstrating why host realpath was wrong.
    assert (src / "shortcut").read_text() == "keep-body\n"

    tar_path = tmp_path / "inputs.tar"
    runner.pack_input_tar(src, tar_path)
    with tarfile.open(tar_path, "r") as tar:
        members = {m.name: m for m in tar.getmembers()}
    assert ".omp" not in members
    assert "shortcut" not in members
    assert "indirect" not in members
    assert "via_fifo" not in members
    assert "bad_esc" not in members and "via_bad" not in members
    assert "keep.txt" in members
    assert "valid_shortcut" in members and members["valid_shortcut"].linkname == "deep/../../keep.txt"
    assert "deep" in members and members["deep"].linkname == "inside/nested"

    # SHELL_LAUNCHER extracts cleanly without aborting and preserves valid link text.
    dest = tmp_path / "dest"
    dest.mkdir()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps([{"tar": str(tar_path), "dest": str(dest)}]))
    out_dir = tmp_path / "child"
    out_dir.mkdir()
    res = subprocess.run(
        [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
         "--export", "99", str(out_dir), "/bin/true"],
        capture_output=True, text=True, timeout=30,
    )
    assert res.returncode == 0, res.stderr
    assert not os.path.lexists(dest / ".omp")
    assert not os.path.lexists(dest / "shortcut")
    assert not os.path.lexists(dest / "indirect")
    assert os.readlink(dest / "valid_shortcut") == "deep/../../keep.txt"
    assert (dest / "valid_shortcut").read_text() == "keep-body\n"

    # Post-extraction confinement check in SHELL_LAUNCHER still refuses a crafted tar with shortcut -> .omp/../../keep.txt.
    crafted = tmp_path / "crafted-omp-shortcut.tar"
    with tarfile.open(crafted, "w") as tar:
        ti = tarfile.TarInfo("shortcut")
        ti.type = tarfile.SYMTYPE
        ti.linkname = ".omp/../../keep.txt"
        tar.addfile(ti)
    dest2 = tmp_path / "dest2"
    dest2.mkdir()
    manifest.write_text(json.dumps([{"tar": str(crafted), "dest": str(dest2)}]))
    bad = subprocess.run(
        [sys.executable, "-I", "-c", runner.SHELL_LAUNCHER, "-", "/dev/null", str(manifest),
         "--export", "99", str(out_dir), "/bin/true"],
        capture_output=True, text=True, timeout=30,
    )
    assert bad.returncode != 0 and "escapes destination" in bad.stderr


def test_local_rootfs_builder_digest_hidden_entries_and_prune(tmp_path):
    script = BIN / "executable_agent-run-local-rootfs"

    # --help documents --prune and warns about running consults; invalid flag combos fail.
    help_res = subprocess.run(["sh", str(script), "--help"], capture_output=True, text=True)
    assert help_res.returncode == 0, help_res.stderr
    assert "--prune" in help_res.stdout
    assert "running consult" in help_res.stdout
    for bad in (["--prune", "--prune"], ["--prune", "-h"], ["-h", "--prune"], ["--prune", "extra"]):
        res = subprocess.run(["sh", str(script), *bad], capture_output=True, text=True)
        assert res.returncode == 2

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    log = tmp_path / "docker.log"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)

    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    [ -n \"$iidfile\" ] && printf '%s' \"${FAKE_IMAGE_ID}\" > \"$iidfile\"\n"
        "    ;;\n"
        "  create) echo \"fake-cid-$1\" ;;\n"
        "  export) cat \"$FAKE_EXPORT_TAR\" ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    def run_builder(*args, **extra_env):
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(xdg_data),
            "TMPDIR": str(work_tmp),
            "FAKE_EXPORT_TAR": str(tar_src),
            **extra_env,
        }
        return subprocess.run(["sh", str(script), *args], env=env, capture_output=True, text=True)

    # 5a: Exact full digest match reuses; same 12-hex prefix with different full digest NEVER reuses.
    digest_a = "sha256:aabbccddeeff0000000000000000000000000000000000000000000000000001"
    digest_b = "sha256:aabbccddeeff0000000000000000000000000000000000000000000000000002"
    res = run_builder(FAKE_IMAGE_ID=digest_a)
    assert res.returncode == 0, res.stderr
    gen_a = Path(res.stdout.strip())
    assert (gen_a / ".agent-run-image-id").read_text().strip() == digest_a

    # Exact digest match reuses without docker export.
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=digest_a)
    assert res.returncode == 0 and Path(res.stdout.strip()) == gen_a
    assert "export" not in log.read_text()

    # Different full digest with identical 12-hex prefix builds a new generation (prefix match never reuses).
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=digest_b)
    assert res.returncode == 0, res.stderr
    gen_b = Path(res.stdout.strip())
    assert gen_b != gen_a and gen_b.name.startswith("aabbccddeeff-")
    assert "export" in log.read_text()
    assert (gen_b / ".agent-run-image-id").read_text().strip() == digest_b
    assert gen_a.is_dir()  # old generation left in place

    # Legacy generation without recorded digest is never reused (left in place for readers).
    legacy_digest = "sha256:1122334455660000000000000000000000000000000000000000000000000099"
    legacy_dir = store / "112233445566"
    shutil.copytree(gen_a, legacy_dir)
    (legacy_dir / ".agent-run-image-id").unlink()
    os.unlink(store / "current")
    os.symlink(legacy_dir.name, store / "current")
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=legacy_digest)
    assert res.returncode == 0, res.stderr
    gen_new_legacy = Path(res.stdout.strip())
    assert gen_new_legacy != legacy_dir and gen_new_legacy.name.startswith("112233445566-")
    assert "export" in log.read_text()
    assert legacy_dir.is_dir() and not (legacy_dir / ".agent-run-image-id").exists()

    # 5b: Hidden top-level entries validated for ownership/mode/channels before reuse.
    # Group-writable .hidden dir -> not reused.
    (gen_new_legacy / ".hidden").mkdir()
    os.chmod(gen_new_legacy / ".hidden", 0o775)
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=legacy_digest)
    assert res.returncode == 0, res.stderr
    gen_h1 = Path(res.stdout.strip())
    assert gen_h1 != gen_new_legacy and "export" in log.read_text()

    # Group-writable ..hidden dir -> not reused.
    (gen_h1 / "..hidden").mkdir()
    os.chmod(gen_h1 / "..hidden", 0o775)
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=legacy_digest)
    assert res.returncode == 0, res.stderr
    gen_h2 = Path(res.stdout.strip())
    assert gen_h2 != gen_h1 and "export" in log.read_text()

    # Hidden FIFO .chan -> not reused.
    os.mkfifo(gen_h2 / ".chan")
    log.write_text("")
    res = run_builder(FAKE_IMAGE_ID=legacy_digest)
    assert res.returncode == 0, res.stderr
    gen_h3 = Path(res.stdout.strip())
    assert gen_h3 != gen_h2 and "export" in log.read_text()

    # Foreign-owned hidden dir .foreign -> not reused.
    (gen_h3 / ".foreign").mkdir(mode=0o755)
    stat_bin = tmp_path / "stat-hidden-bin"
    stat_bin.mkdir()
    real_stat = shutil.which("stat")
    (stat_bin / "stat").write_text(
        "#!/bin/sh\n"
        "case \"$*\" in *\".foreign\"*) echo '0 755'; exit 0 ;; esac\n"
        f"exec {real_stat!r} \"$@\"\n"
    )
    (stat_bin / "stat").chmod(0o755)
    log.write_text("")
    res = run_builder(
        FAKE_IMAGE_ID=legacy_digest,
        PATH=f"{stat_bin}:{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
    )
    assert res.returncode == 0, res.stderr
    gen_h4 = Path(res.stdout.strip())
    assert gen_h4 != gen_h3 and "export" in log.read_text()

    # 5c: Opt-in --prune removes generations other than current and the newest two.
    # First confirm default (no --prune) kept all previous generations.
    all_gens = [p for p in store.iterdir() if p.is_dir() and not p.is_symlink()]
    assert len(all_gens) >= 6

    # Set distinct mtimes so ordering is deterministic:
    # legacy_dir (t=100), gen_a (t=200), gen_b (t=300), gen_new_legacy (t=400),
    # gen_h1 (t=500), gen_h2 (t=600), gen_h3 (t=700), gen_h4 (t=800).
    ordered = [legacy_dir, gen_a, gen_b, gen_new_legacy, gen_h1, gen_h2, gen_h3, gen_h4]
    for idx, g in enumerate(ordered, 1):
        os.utime(g, (1_700_000_000 + idx * 10, 1_700_000_000 + idx * 10))

    # Case A: current is gen_a (older, reused via exact digest match), newest two are gen_h4 and gen_h3.
    # --prune must keep current (gen_a) AND the newest two (gen_h4, gen_h3), removing all others.
    res = run_builder("--prune", FAKE_IMAGE_ID=digest_a)
    assert res.returncode == 0, res.stderr
    assert Path(res.stdout.strip()) == gen_a
    remaining = {p.name for p in store.iterdir() if p.is_dir() and not p.is_symlink()}
    assert remaining == {gen_a.name, gen_h3.name, gen_h4.name}
    assert os.readlink(store / "current") == gen_a.name
    assert (store / ".publish.lock").exists()

    # Case B: building a brand-new generation with --prune makes current the newest -> keeps only newest two (gen_c, gen_h4).
    digest_c = "sha256:9988776655440000000000000000000000000000000000000000000000000003"
    res = run_builder("--prune", FAKE_IMAGE_ID=digest_c)
    assert res.returncode == 0, res.stderr
    gen_c = Path(res.stdout.strip())
    assert gen_c.name.startswith("998877665544-")
    remaining2 = {p.name for p in store.iterdir() if p.is_dir() and not p.is_symlink()}
    assert remaining2 == {gen_c.name, gen_h4.name}
    assert os.readlink(store / "current") == gen_c.name


# --- Release-audit round-1 repair tests ---

def test_extract_child_export_and_verify_local_honour_deadline_and_cancel(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe
):
    # 1a. Direct unit test: extract_child_export aborts promptly on deadline and cancel without leaving partial files.
    archive = tmp_path / "export.tar"
    members = [(f"sessions/part-{i}.txt", "file", b"x" * 1024) for i in range(40)]
    members.append((".export-complete", "fifo", b""))
    _tar(archive, members)

    t = [100.0]
    real_monotonic = time.monotonic

    def fake_monotonic():
        t[0] += 0.1
        return t[0]

    monkeypatch.setattr(runner.time, "monotonic", fake_monotonic)
    target_to = tmp_path / "out-timeout"
    target_to.mkdir()
    with pytest.raises(TimeoutError, match="timed out"):
        runner.extract_child_export(archive, target_to, deadline=100.5)
    assert len(list((target_to / "sessions").glob("*.txt"))) < 40

    monkeypatch.setattr(runner.time, "monotonic", real_monotonic)
    checks = [0]

    def cancel_after_three():
        checks[0] += 1
        return checks[0] >= 4

    target_cancel = tmp_path / "out-cancel"
    target_cancel.mkdir()
    with pytest.raises(RuntimeError, match="cancelled"):
        runner.extract_child_export(archive, target_cancel, cancelled=cancel_after_three)
    assert len(list((target_cancel / "sessions").glob("*.txt"))) < 40

    # 1b. End-to-end: large valid transcript with deadline passing mid-verification -> timeout, NOT ok (and NOT unverified).
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps({"summary": "ok", "findings": []})}],
    }
    filler_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "toolUse",
        "content": [{"type": "text", "text": "scanning " + ("a" * 120)}],
    }
    transcript_lines = [
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
    ]
    transcript_lines.extend(json.dumps({"type": "message", "message": filler_msg}) for _ in range(800))
    transcript_lines.append(json.dumps({"type": "message", "message": final_msg}))
    transcript_bytes = ("\n".join(transcript_lines) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-big"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def make_valid_export_exec(on_verify_tick=None):
        def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
            meta["sandbox_argv"] = list(command)
            run_path = Path(str(run))
            (run_path / "events.jsonl").write_text(events_text)
            (run_path / "stderr.log").write_text("")
            _tar(run_path / "child-export.tar", [
                ("sessions/2026_s-big.jsonl", "file", transcript_bytes),
                (".export-complete", "fifo", b""),
            ])
            if on_verify_tick is not None:
                on_verify_tick(run_path, deadline)
            return 0, None
        return _exec

    # Advance runner.time.monotonic() past deadline once verify_local starts reading the transcript.
    real_jsonl = runner.jsonl
    clock = [1000.0]

    def ticking_jsonl(path, issues, **kw):
        in_transcript = str(path).endswith("s-big.jsonl")
        for idx, rec in enumerate(real_jsonl(path, issues, **kw), 1):
            if in_transcript and idx == 120:
                clock[0] += 50.0  # pass the 10 s deadline mid-verification
            yield rec

    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(runner, "jsonl", ticking_jsonl)
    monkeypatch.setattr(runner, "execute", make_valid_export_exec())
    runs_to = tmp_path / "runs-mid-verify-timeout"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_to))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = json.loads(next(runs_to.glob("*/meta.json")).read_text())
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert not (next(runs_to.glob("*/meta.json")).parent / "result.json").exists()

    # 1c. End-to-end: cancel.requested written mid-verification -> cancelled promptly, not ok.
    clock[0] = 2000.0
    active_run = []
    seen_records = [0]

    def cancelling_jsonl(path, issues, **kw):
        in_transcript = str(path).endswith("s-big.jsonl")
        for idx, rec in enumerate(real_jsonl(path, issues, **kw), 1):
            if in_transcript:
                seen_records[0] = idx
                if idx == 100 and active_run:
                    (active_run[0] / "cancel.requested").write_text("cancel\n")
            yield rec

    monkeypatch.setattr(runner, "jsonl", cancelling_jsonl)
    monkeypatch.setattr(runner, "execute", make_valid_export_exec(on_verify_tick=lambda rp, _dl: active_run.append(rp)))
    runs_cancel = tmp_path / "runs-mid-verify-cancel"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_cancel))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "60"])
    assert code == 1
    meta_cancel = json.loads(next(runs_cancel.glob("*/meta.json")).read_text())
    assert meta_cancel["state"] == "cancelled", meta_cancel
    # Stopped well before reading all 803 records.
    assert seen_records[0] < 300, seen_records[0]


@pytest.mark.parametrize("case,expected_state", [
    ("model_change_mismatch", "unverified"),
    ("model_change_fallback", "unverified"),
    ("effort_change_mismatch", "unverified"),
    ("assistant_model_mismatch", "unverified"),
    ("partial_missing_effort_and_assistant", "unverified"),
    ("clean_omp_max_time", "timeout"),
])
def test_local_timeout_classification_mismatch_is_unverified_not_timeout(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, case, expected_state
):
    # On-time OMP --max-time: any verification issue yields unverified; only clean verification yields timeout.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    aborted_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "aborted",
        "content": [{"type": "text", "text": "partial unfinished reply"}],
    }
    clean_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps({"paths": [], "checks_run": [], "summary": "ok", "blockers": []})}],
    }
    event_msg = clean_msg if case == "clean_omp_max_time" else aborted_msg
    if case == "model_change_mismatch":
        records = [
            {"type": "model_change", "model": "vllm/other-model", "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": aborted_msg},
        ]
    elif case == "model_change_fallback":
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": True},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": aborted_msg},
        ]
    elif case == "effort_change_mismatch":
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "high"},
            {"type": "message", "message": aborted_msg},
        ]
    elif case == "assistant_model_mismatch":
        wrong_msg = dict(aborted_msg, model="other-model")
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": wrong_msg},
        ]
    elif case == "partial_missing_effort_and_assistant":
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        ]
    else:  # clean_omp_max_time
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": clean_msg},
        ]

    transcript_bytes = ("\n".join(json.dumps(r) for r in records) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s1"}),
        json.dumps({"type": "message_end", "message": event_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s1.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return runner.LOCAL_OMP_TIMEOUT_EXIT, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-{case}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = json.loads(next(runs_dir.glob("*/meta.json")).read_text())
    assert meta["state"] == expected_state, (case, meta)


def test_verify_local_extracts_indented_final_report_after_indented_drafts(tmp_path):
    # Release-audit item 4: 57-line reply with 8 indented draft JSON objects, a prose transition,
    # then an indented final JSON report (with >8 nested indented objects so old sample(16) dropped it).
    lines = ["Reviewing drafts before writing the final report:"]
    for i in range(8):
        lines.append(f'  {{"draft": {i}, "ok": false}}')
    lines.append("Done refining. Here is the final report:")
    final_report = {
        "verdict": "ok",
        "summary": "final audited report",
        "candidate": "abc123",
        "details": [{"id": i, "status": "clean"} for i in range(10)],
    }
    indented_final = "\n".join("  " + ln for ln in json.dumps(final_report, indent=2).splitlines())
    lines.extend(indented_final.splitlines())
    assert len(lines) == 57, len(lines)

    case_dir = tmp_path / "audit-57-lines"
    _local_reply(case_dir, "\n".join(lines))
    assert json.loads((case_dir / "result.json").read_text()) == final_report

    # Also verify adversarial many-candidate reply stays bounded and fast.
    adversarial = "Prose:\n" + ('  {"draft": 1}\n' * 6000) + "  {not-json}"
    started = time.monotonic()
    adv_dir = tmp_path / "adversarial-many-openers"
    verification = _local_reply(adv_dir, adversarial)
    assert verification["issues"] and not (adv_dir / "result.json").exists()
    assert time.monotonic() - started < 2.0


def test_local_rootfs_builder_lock_and_command_timeouts(tmp_path):
    # Release-audit item 5: bound lock wait (flock -w) and docker/tar commands (timeout),
    # clean up on expiry, and never leave .publish.lock held after a stall.
    import fcntl

    script = BIN / "executable_agent-run-local-rootfs"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    log = tmp_path / "docker.log"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)
    real_tar = shutil.which("tar")

    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    if [ \"${STALL_CMD:-}\" = build ]; then exec sleep 30; fi\n"
        "    [ -n \"$iidfile\" ] && printf '%s\\n' \"${FAKE_IMAGE_ID}\" > \"$iidfile\"\n"
        "    ;;\n"
        "  create)\n"
        "    if [ \"${STALL_CMD:-}\" = create ]; then exec sleep 30; fi\n"
        "    echo \"fake-cid-$1\"\n"
        "    ;;\n"
        "  export)\n"
        "    if [ \"${STALL_CMD:-}\" = export ]; then\n"
        "      (sleep 2 </dev/null >/dev/null 2>&1 &)\n"
        "      trap '' TERM\n"
        "      exec sleep 30\n"
        "    fi\n"
        "    cat \"$FAKE_EXPORT_TAR\"\n"
        "    ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "tar").write_text(
        "#!/bin/sh\n"
        "if [ \"${STALL_CMD:-}\" = tar ]; then exec sleep 30; fi\n"
        f"exec {real_tar!r} \"$@\"\n"
    )
    (fake_bin / "tar").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    def run_builder(**extra_env):
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(xdg_data),
            "TMPDIR": str(work_tmp),
            "FAKE_EXPORT_TAR": str(tar_src),
            "AGENT_RUN_ROOTFS_LOCK_TIMEOUT": "0.3",
            "AGENT_RUN_ROOTFS_BUILD_TIMEOUT": "0.3",
            "AGENT_RUN_ROOTFS_CMD_TIMEOUT": "0.3",
            "AGENT_RUN_ROOTFS_KILL_GRACE": "0.2",
            **extra_env,
        }
        return subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=15)

    def assert_lock_free():
        lock_file = store / ".publish.lock"
        if not lock_file.exists():
            return
        with open(lock_file, "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh, fcntl.LOCK_UN)

    # 5a. Held publication lock triggers flock -w timeout with clear error message.
    store.mkdir(parents=True, exist_ok=True)
    digest_lock = "sha256:aa11223344556677889900aabbccddeeff0011223344556677889900aabbcc01"
    with open(store / ".publish.lock", "w") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX)
        try:
            started = time.monotonic()
            res = run_builder(FAKE_IMAGE_ID=digest_lock)
            elapsed = time.monotonic() - started
        finally:
            fcntl.flock(holder, fcntl.LOCK_UN)
    assert res.returncode != 0 and elapsed < 5.0
    assert "publication lock" in res.stderr and "timed out" in res.stderr
    assert not list(work_tmp.iterdir())

    # 5b. Stalls in docker build / create / export (ignoring SIGTERM) / tar all time out,
    # clean up temp files & container, and leave .publish.lock unlocked.
    for idx, stall in enumerate(("build", "create", "export", "tar"), 1):
        digest = f"sha256:bb{idx:02d}223344556677889900aabbccddeeff0011223344556677889900aabbcc{idx:02d}"
        log.write_text("")
        started = time.monotonic()
        res = run_builder(FAKE_IMAGE_ID=digest, STALL_CMD=stall)
        elapsed = time.monotonic() - started
        assert res.returncode != 0 and elapsed < 5.0, (stall, res.returncode, elapsed, res.stderr)
        assert "timed out" in res.stderr, (stall, res.stderr)
        assert not list(store.glob(".build-*")) and not list(store.glob(".current.*"))
        assert not list(work_tmp.iterdir())
        assert_lock_free()
        if stall == "export":
            assert f"rm -f fake-cid-{digest}" in log.read_text(), log.read_text()

    # 5c. Subsequent normal build succeeds immediately (proving lock was never left held).
    digest_ok = "sha256:cc00223344556677889900aabbccddeeff0011223344556677889900aabbcc99"
    res = run_builder(FAKE_IMAGE_ID=digest_ok)
    assert res.returncode == 0, res.stderr
    built = Path(res.stdout.strip())
    assert built.is_dir() and (built / ".agent-run-image-id").read_text().strip() == digest_ok


# --- Release-audit round-2 repair tests ---

@pytest.mark.parametrize("lane,expected_before_deadline", [
    ("ask", "ok"),
    ("local", "blockers"),
])
def test_finalization_deadline_prevents_ok_or_blockers_after_profile_reread(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, lane, expected_before_deadline
):
    # Audit-2 item 1: finalization re-reads the OMP profile after the try block; if that re-read
    # crosses the run deadline, the very last check before writing terminal state must turn
    # ok/blockers into timeout and never leave an ok/blockers receipt on disk.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    if lane == "local":
        monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    clock = [5000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    snap_calls = [0]

    def slow_profile_snapshot():
        snap_calls[0] += 1
        if snap_calls[0] == 2:
            # Finalization profile re-read crosses the 10 s deadline while returning unchanged inputs.
            clock[0] += 25.0
        return {"local_profile_inputs": {"config.yml": "same"}}

    monkeypatch.setattr(runner, "profile_snapshot", slow_profile_snapshot)

    model = "test-local"
    payload = (
        {"paths": [], "checks_run": [], "summary": "all good", "blockers": []}
        if lane == "ask"
        else {"paths": [], "checks_run": [], "summary": "blocked", "blockers": ["need input"]}
    )
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-fin"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        if meta.get("local_shell"):
            _tar(run_path / "child-export.tar", [
                ("sessions/2026_s-fin.jsonl", "file", transcript_bytes),
                (".export-complete", "fifo", b""),
            ])
        else:
            sess = run_path / "child/sessions"
            sess.mkdir(parents=True, exist_ok=True)
            (sess / "2026_s-fin.jsonl").write_bytes(transcript_bytes)
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-finalization-{lane}-{expected_before_deadline}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    argv = (
        ["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"]
        if lane == "ask"
        else ["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10"]
    )
    code = runner.main(argv)
    assert code == 1
    assert snap_calls[0] == 2
    meta_path = next(runs_dir.glob("*/meta.json"))
    meta = json.loads(meta_path.read_text())
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert not (meta_path.parent / "result.json").exists()
    index_records = [json.loads(line) for line in (runs_dir / "index.jsonl").read_text().splitlines() if line.strip()]
    assert index_records[-1]["state"] == "unverified"


def test_finalization_deadline_covers_audit_receipt_and_preserves_profile_tamper(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe
):
    # Audit-2 item 1 (structural coverage):
    # 1a. Audit lane crossing the deadline before finalization writes state=timeout and invalidates result.json.
    env, packet = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")

    clock = [9000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    real_audit_receipt = runner.audit_receipt

    def slow_audit_receipt(*args, **kwargs):
        receipt = real_audit_receipt(*args, **kwargs)
        assert receipt["accepted"] is True and receipt["verdict"] == "PASS"
        clock[0] += 5000.0  # cross audit deadline before finalization writes terminal state
        return receipt

    monkeypatch.setattr(runner, "audit_receipt", slow_audit_receipt)
    runs_audit = tmp_path / "runs-audit-deadline"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_audit))
    assert runner.main(["audit", "--packet", str(packet), "--candidate", candidate, "--repo", str(repo), "--timeout", "10"]) == 1
    meta_path = next(runs_audit.glob("*/meta.json"))
    meta = json.loads(meta_path.read_text())
    assert meta["state"] == "timeout", meta
    receipt = json.loads((meta_path.parent / "result.json").read_text())
    assert receipt["accepted"] is False and receipt["verdict"] == "UNVERIFIED", receipt

    # 1b. If profile re-read BOTH crosses the deadline AND detects tampering, unverified wins (never masked by timeout).
    home = tmp_path / "home-tamper"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller-tamper"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    clock[0] = 1000.0
    snaps = [0]

    def tamper_and_expire():
        snaps[0] += 1
        if snaps[0] == 2:
            clock[0] += 50.0
            return {"local_profile_inputs": {"config.yml": "tampered"}}
        return {"local_profile_inputs": {"config.yml": "original"}}

    monkeypatch.setattr(runner, "profile_snapshot", tamper_and_expire)
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": "test-local", "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps({"paths": [], "checks_run": [], "summary": "ok", "blockers": []})}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-tamper"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-tamper.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_tamper = tmp_path / "runs-tamper-deadline"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_tamper))
    assert runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(packet), "--timeout", "10"]) == 1
    meta_tamper = json.loads(next(runs_tamper.glob("*/meta.json")).read_text())
    assert meta_tamper["state"] == "unverified", meta_tamper
    assert any("profile integrity" in issue for issue in meta_tamper["verification"]["issues"])


def test_local_rootfs_builder_refuses_short_or_malformed_digests(tmp_path, monkeypatch):
    # Audit-2 item 3: builder accepts and records only full sha256:<64 hex>, matching local_rootfs();
    # short or prefixless digests are refused with no publish and no reuse.
    script = BIN / "executable_agent-run-local-rootfs"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    log = tmp_path / "docker.log"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)

    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    [ -n \"$iidfile\" ] && printf '%s' \"${FAKE_IMAGE_ID}\" > \"$iidfile\"\n"
        "    ;;\n"
        "  create) echo \"fake-cid-$1\" ;;\n"
        "  export) cat \"$FAKE_EXPORT_TAR\" ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    def run_builder(**extra_env):
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(xdg_data),
            "TMPDIR": str(work_tmp),
            "FAKE_EXPORT_TAR": str(tar_src),
            **extra_env,
        }
        return subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True)

    # First publish a valid full-digest generation and verify local_rootfs() accepts it.
    valid_digest = "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
    res = run_builder(FAKE_IMAGE_ID=valid_digest)
    assert res.returncode == 0, res.stderr
    valid_gen = Path(res.stdout.strip())
    assert (valid_gen / ".agent-run-image-id").read_text().strip() == valid_digest
    monkeypatch.delenv("AGENT_RUN_LOCAL_ROOTFS", raising=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    assert runner.local_rootfs() == valid_gen.resolve()

    # Seed a directory whose .agent-run-image-id matches a short 32-hex digest to prove no reuse either.
    short_32 = "sha256:abcdef0123456789abcdef0123456789"
    seeded_short = store / "abcdef012345-seeded"
    shutil.copytree(valid_gen, seeded_short)
    (seeded_short / ".agent-run-image-id").write_text(short_32 + "\n")

    bad_digests = [
        "sha256:abcdef012345",  # 12 hex
        short_32,  # 32 hex (with matching dir in store!)
        "sha256:" + ("a" * 63),  # 63 hex
        "sha256:" + ("a" * 65),  # 65 hex
        "0123456789abcdef" * 4,  # 64 hex without sha256: prefix
    ]
    for bad in bad_digests:
        log.write_text("")
        res = run_builder(FAKE_IMAGE_ID=bad)
        assert res.returncode != 0, f"expected refusal for {bad!r}"
        assert res.stdout.strip() == "", res.stdout
        assert "invalid image id" in res.stderr, res.stderr
        assert "create" not in log.read_text() and "export" not in log.read_text()
        assert os.readlink(store / "current") == valid_gen.name
        assert not list(store.glob(".build-*")) and not list(store.glob(".current.*"))
        assert not list(work_tmp.iterdir())


def test_local_rootfs_builder_group_cancel_stops_long_step_and_releases_lock(tmp_path):
    # Audit-2 item 4: timed build steps stay in the builder's process group (timeout --foreground),
    # so a process-group signal stops a stubbed long step promptly, cleans up, and releases .publish.lock.
    import fcntl
    import signal as sig_mod

    script = BIN / "executable_agent-run-local-rootfs"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    log = tmp_path / "docker.log"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)

    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    if [ \"${HANG_STEP:-}\" = build ]; then\n"
        "      echo \"$$\" > \"$READY_FILE\"\n"
        "      exec sleep 30\n"
        "    fi\n"
        "    [ -n \"$iidfile\" ] && printf '%s\\n' \"${FAKE_IMAGE_ID}\" > \"$iidfile\"\n"
        "    ;;\n"
        "  create)\n"
        "    echo \"fake-cid-$1\"\n"
        "    ;;\n"
        "  export)\n"
        "    if [ \"${HANG_STEP:-}\" = export ]; then\n"
        "      echo \"$$\" > \"$READY_FILE\"\n"
        "      exec sleep 30\n"
        "    fi\n"
        "    cat \"$FAKE_EXPORT_TAR\"\n"
        "    ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    for step in ("build", "export"):
        ready = tmp_path / f"ready-{step}"
        log.write_text("")
        digest = f"sha256:{'aa' if step == 'build' else 'bb'}" + ("11" * 31)
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(xdg_data),
            "TMPDIR": str(work_tmp),
            "FAKE_EXPORT_TAR": str(tar_src),
            "FAKE_IMAGE_ID": digest,
            "HANG_STEP": step,
            "READY_FILE": str(ready),
            "AGENT_RUN_ROOTFS_BUILD_TIMEOUT": "60",
            "AGENT_RUN_ROOTFS_CMD_TIMEOUT": "60",
            "AGENT_RUN_ROOTFS_KILL_GRACE": "0.2",
        }
        proc = subprocess.Popen(
            ["sh", str(script)],
            env=env,
            start_new_session=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            wait_until = time.monotonic() + 5.0
            while (not ready.exists() or not ready.read_text().strip()) and time.monotonic() < wait_until:
                assert proc.poll() is None, f"builder exited early during {step}"
                time.sleep(0.02)
            assert ready.exists() and ready.read_text().strip(), f"{step} never started"
            step_pid = int(ready.read_text().strip())

            t0 = time.monotonic()
            os.killpg(proc.pid, sig_mod.SIGTERM)
            _out, err = proc.communicate(timeout=5)
            elapsed = time.monotonic() - t0
        finally:
            if proc.poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(proc.pid, sig_mod.SIGKILL)
                proc.wait(timeout=5)

        assert proc.returncode != 0, (step, err)
        assert elapsed < 3.0, (step, elapsed, err)
        # Stubbed long step process must be gone (not orphaned in a separate process group).
        deadline_dead = time.monotonic() + 2.0
        alive = True
        while time.monotonic() < deadline_dead:
            try:
                os.kill(step_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            time.sleep(0.02)
        assert not alive, f"stubbed {step} pid {step_pid} survived group SIGTERM"
        assert not list(work_tmp.iterdir())
        if store.exists():
            assert not list(store.glob(".build-*")) and not list(store.glob(".current.*"))
        lock_file = store / ".publish.lock"
        if lock_file.exists():
            with open(lock_file, "r+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
        if step == "export":
            assert f"rm -f fake-cid-{digest}" in log.read_text(), log.read_text()


# --- Release-audit round-3 repair tests ---

def test_local_rootfs_builder_iidfile_ignores_lingering_child(tmp_path):
    # Audit-3 item 2: builder captures image digest via `docker build --iidfile <tmpfile>`
    # (never a pipe a lingering child can hold open), and a stub child outliving the timeout
    # or build step no longer delays the builder.
    import fcntl
    import signal as sig_mod

    script = BIN / "executable_agent-run-local-rootfs"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    log = tmp_path / "docker.log"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)

    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        f"echo \"$*\" >> {str(log)!r}\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    if [ \"${MODE:-}\" = build_timeout_linger ]; then\n"
        "      # Spawn a child that inherits stdout/stderr and outlives the timeout.\n"
        "      sleep 30 &\n"
        "      echo \"$!\" > \"$LINGER_PID_FILE\"\n"
        "      exec sleep 30\n"
        "    fi\n"
        "    if [ \"${MODE:-}\" = build_ok_linger ]; then\n"
        "      sleep 30 &\n"
        "      echo \"$!\" > \"$LINGER_PID_FILE\"\n"
        "      echo 'noisy-stdout-not-a-digest'\n"
        "      printf '%s' \"${FAKE_IMAGE_ID}\" > \"$iidfile\"\n"
        "      exit 0\n"
        "    fi\n"
        "    if [ \"${MODE:-}\" = missing_iidfile ]; then\n"
        "      echo \"${FAKE_IMAGE_ID}\"\n"
        "      exit 0\n"
        "    fi\n"
        "    [ -n \"$iidfile\" ] && printf '%s' \"${FAKE_IMAGE_ID}\" > \"$iidfile\"\n"
        "    ;;\n"
        "  create)\n"
        "    if [ \"${MODE:-}\" = create_timeout_linger ]; then\n"
        "      sleep 30 &\n"
        "      echo \"$!\" > \"$LINGER_PID_FILE\"\n"
        "      exec sleep 30\n"
        "    fi\n"
        "    echo \"fake-cid-$1\"\n"
        "    ;;\n"
        "  export) cat \"$FAKE_EXPORT_TAR\" ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    def kill_recorded_pid(pid_file):
        if pid_file.exists():
            text = pid_file.read_text().strip()
            if text.isdigit():
                with contextlib.suppress(OSError):
                    os.kill(int(text), sig_mod.SIGKILL)

    def assert_lock_free():
        lock_file = store / ".publish.lock"
        if lock_file.exists():
            with open(lock_file, "r+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)

    def run_builder(mode, digest, linger_pid_file):
        env = {
            **os.environ,
            "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(xdg_data),
            "TMPDIR": str(work_tmp),
            "FAKE_EXPORT_TAR": str(tar_src),
            "FAKE_IMAGE_ID": digest,
            "MODE": mode,
            "LINGER_PID_FILE": str(linger_pid_file),
            "AGENT_RUN_ROOTFS_BUILD_TIMEOUT": "0.3",
            "AGENT_RUN_ROOTFS_CMD_TIMEOUT": "0.3",
            "AGENT_RUN_ROOTFS_KILL_GRACE": "0.2",
        }
        started = time.monotonic()
        res = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
        return res, time.monotonic() - started

    # 2a. docker build times out while its child (inheriting stdout & stderr) keeps running for 30s.
    pid_a = tmp_path / "linger-build-timeout.pid"
    digest_a = "sha256:aa00112233445566778899aabbccddeeff00112233445566778899aabbccdd01"
    try:
        log.write_text("")
        res, elapsed = run_builder("build_timeout_linger", digest_a, pid_a)
        assert res.returncode != 0 and elapsed < 4.0, (res.returncode, elapsed, res.stderr)
        assert "timed out" in res.stderr, res.stderr
        assert "--iidfile" in log.read_text(), log.read_text()
        assert pid_a.exists() and pid_a.read_text().strip().isdigit()
        # Confirm the lingering child really outlived the builder without delaying it.
        os.kill(int(pid_a.read_text().strip()), 0)
        assert not list(work_tmp.iterdir())
        assert_lock_free()
    finally:
        kill_recorded_pid(pid_a)

    # 2b. docker build succeeds via --iidfile (no trailing newline, noisy stdout) while child lingers.
    pid_b = tmp_path / "linger-build-ok.pid"
    digest_b = "sha256:bb00112233445566778899aabbccddeeff00112233445566778899aabbccdd02"
    try:
        log.write_text("")
        res, elapsed = run_builder("build_ok_linger", digest_b, pid_b)
        assert res.returncode == 0 and elapsed < 4.0, (res.returncode, elapsed, res.stderr)
        built = Path(res.stdout.strip())
        assert built.is_dir() and (built / ".agent-run-image-id").read_text().strip() == digest_b
        assert os.readlink(store / "current") == built.name
        assert pid_b.exists() and pid_b.read_text().strip().isdigit()
        os.kill(int(pid_b.read_text().strip()), 0)
        assert not list(work_tmp.iterdir())
        assert_lock_free()
    finally:
        kill_recorded_pid(pid_b)

    # 2c. docker create times out while its child (inheriting stdout & stderr) keeps running for 30s.
    pid_c = tmp_path / "linger-create-timeout.pid"
    digest_c = "sha256:cc00112233445566778899aabbccddeeff00112233445566778899aabbccdd03"
    try:
        log.write_text("")
        res, elapsed = run_builder("create_timeout_linger", digest_c, pid_c)
        assert res.returncode != 0 and elapsed < 4.0, (res.returncode, elapsed, res.stderr)
        assert "timed out" in res.stderr, res.stderr
        assert pid_c.exists() and pid_c.read_text().strip().isdigit()
        os.kill(int(pid_c.read_text().strip()), 0)
        assert not list(store.glob(".build-*")) and not list(work_tmp.iterdir())
        assert_lock_free()
    finally:
        kill_recorded_pid(pid_c)

    # 2d. Missing --iidfile (even if stdout prints a digest) is refused cleanly.
    pid_d = tmp_path / "linger-missing-iid.pid"
    digest_d = "sha256:dd00112233445566778899aabbccddeeff00112233445566778899aabbccdd04"
    res, _ = run_builder("missing_iidfile", digest_d, pid_d)
    assert res.returncode != 0 and "invalid image id" in res.stderr


@pytest.mark.parametrize("lane", ["ask", "local"])
def test_local_decision_time_and_final_deadline_check_ordering(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, lane
):
    # Audit-3 item 3: meta.json records UTC ISO decided_at and deadline_at; the final
    # pre-publish deadline check is the last computation before the atomic receipt write
    # (no profile re-read, hashing, or other I/O between check and write); ok receipts satisfy
    # decided_at <= deadline_at, while decisions at/after the deadline record timeout.
    import datetime as dt

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    if lane == "local":
        monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    model = "test-local"
    payload = {"paths": [], "checks_run": [], "summary": "verified", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-dec"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def run_scenario(tag, advance_after_second_snapshot):
        clock = [7000.0]
        trace = []
        snap_count = [0]

        def traced_monotonic():
            trace.append("monotonic")
            return clock[0]

        def traced_profile_snapshot():
            snap_count[0] += 1
            trace.append(f"profile_snapshot:{snap_count[0]}")
            if snap_count[0] == 2:
                clock[0] += advance_after_second_snapshot
            return {"local_profile_inputs": {"config.yml": "clean"}}

        real_atomic_json = runner.atomic_json
        real_sha256 = runner.hashlib.sha256

        def traced_sha256(*args, **kwargs):
            trace.append("sha256")
            return real_sha256(*args, **kwargs)

        def traced_atomic_json(path, value):
            if str(path).endswith("meta.json") and isinstance(value, dict) and value.get("state") != "running":
                trace.append("atomic_terminal_meta")
            return real_atomic_json(path, value)

        def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
            meta["sandbox_argv"] = list(command)
            run_path = Path(str(run))
            (run_path / "events.jsonl").write_text(events_text)
            (run_path / "stderr.log").write_text("")
            if meta.get("local_shell"):
                _tar(run_path / "child-export.tar", [
                    ("sessions/2026_s-dec.jsonl", "file", transcript_bytes),
                    (".export-complete", "fifo", b""),
                ])
            else:
                sess = run_path / "child/sessions"
                sess.mkdir(parents=True, exist_ok=True)
                (sess / "2026_s-dec.jsonl").write_bytes(transcript_bytes)
            clock[0] += 3.0  # 3s into a 10s budget
            return 0, None

        monkeypatch.setattr(runner.time, "monotonic", traced_monotonic)
        monkeypatch.setattr(runner, "profile_snapshot", traced_profile_snapshot)
        monkeypatch.setattr(runner.hashlib, "sha256", traced_sha256)
        monkeypatch.setattr(runner, "atomic_json", traced_atomic_json)
        monkeypatch.setattr(runner, "execute", _exec)

        runs_dir = tmp_path / f"runs-dec-{lane}-{tag}"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
        argv = (
            ["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"]
            if lane == "ask"
            else ["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10"]
        )
        code = runner.main(argv)
        meta_path = next(runs_dir.glob("*/meta.json"))
        return code, json.loads(meta_path.read_text()), meta_path.parent, trace

    # 3a. Ok receipt: decided_at <= deadline_at and no profile re-read or hashing between check and write.
    code_ok, meta_ok, run_ok, trace_ok = run_scenario("ok", advance_after_second_snapshot=2.0)
    assert code_ok == 0 and meta_ok["state"] == "ok", meta_ok
    decided_ok = dt.datetime.fromisoformat(meta_ok["decided_at"])
    deadline_ok = dt.datetime.fromisoformat(meta_ok["deadline_at"])
    assert decided_ok.tzinfo == dt.timezone.utc and deadline_ok.tzinfo == dt.timezone.utc
    assert decided_ok <= deadline_ok
    assert meta_ok["decided_at"] <= meta_ok["deadline_at"]
    assert (run_ok / "result.json").is_file()
    term_idx = trace_ok.index("atomic_terminal_meta")
    snap2_idx = trace_ok.index("profile_snapshot:2")
    assert snap2_idx < term_idx
    assert trace_ok[term_idx - 1] == "monotonic", trace_ok[snap2_idx:term_idx + 1]
    assert not any(ev.startswith("profile_snapshot") or ev == "sha256" for ev in trace_ok[term_idx - 1:term_idx])

    # 3b. Decision after the deadline records unverified with decided_at > deadline_at and removes result.json.
    code_late, meta_late, run_late, _ = run_scenario("after-deadline", advance_after_second_snapshot=12.0)
    assert code_late == 1 and meta_late["state"] == "unverified", meta_late
    assert meta_late["error"] == "run deadline exceeded; consistency not checked"
    decided_late = dt.datetime.fromisoformat(meta_late["decided_at"])
    deadline_late = dt.datetime.fromisoformat(meta_late["deadline_at"])
    assert decided_late.tzinfo == dt.timezone.utc and deadline_late.tzinfo == dt.timezone.utc
    assert decided_late > deadline_late
    assert not (run_late / "result.json").exists()

    # 3c. Decision exactly at the deadline (3s + 7s == 10s) records unverified with decided_at == deadline_at.
    code_exact, meta_exact, run_exact, _ = run_scenario("exact-deadline", advance_after_second_snapshot=7.0)
    assert code_exact == 1 and meta_exact["state"] == "unverified", meta_exact
    assert meta_exact["error"] == "run deadline exceeded; consistency not checked"
    assert meta_exact["decided_at"] == meta_exact["deadline_at"]
    assert not (run_exact / "result.json").exists()


# --- Release-audit round-4 / round-5 repair tests ---

def test_decide_receipt_state_table():
    # Exhaustive decision table for both Local (item A) and Cloud (item B).
    import datetime as dt

    start_mono = 1000.0
    timeout_s = 10.0
    deadline = start_mono + timeout_s
    start_utc = dt.datetime(2026, 12, 5, 12, 0, 0, tzinfo=dt.timezone.utc)
    deadline_utc = start_utc + dt.timedelta(seconds=timeout_s)
    deadline_iso = deadline_utc.isoformat(timespec="microseconds")

    candidates = (None, "ok", "blockers", "failed", "unverified", "timeout", "cancelled")
    timings = (
        ("on_time", deadline - 2.5),
        ("exact", deadline),
        ("late", deadline + 3.25),
    )

    for local in (False, True):
        for candidate in candidates:
            for timing_name, now_mono in timings:
                for has_issue in (False, True):
                    for omp_timeout in (False, True):
                        for cancelled in (False, True):
                            state, decided_at, late = runner.decide_receipt_state(
                                candidate,
                                local=local,
                                has_issue=has_issue,
                                omp_timeout=omp_timeout,
                                cancelled=cancelled,
                                start_mono=start_mono,
                                start_utc=start_utc,
                                deadline=deadline,
                                deadline_utc=deadline_utc,
                                now_mono=now_mono,
                            )
                            base = candidate or "failed"
                            if cancelled or base == "cancelled":
                                expected = "cancelled"
                            elif local:
                                if timing_name in {"exact", "late"} or has_issue:
                                    expected = "unverified"
                                elif omp_timeout:
                                    expected = "timeout"
                                elif base == "timeout":
                                    expected = "unverified"
                                else:
                                    expected = base
                            else:
                                if timing_name in {"exact", "late"} and base in {"ok", "blockers"}:
                                    expected = "timeout"
                                else:
                                    expected = base
                            assert state == expected, (
                                local, candidate, timing_name, has_issue, omp_timeout, cancelled, state
                            )
                            if timing_name == "on_time":
                                assert late is False
                                assert decided_at <= deadline_iso
                            elif timing_name == "exact":
                                assert late is True
                                assert decided_at == deadline_iso
                            else:
                                assert late is True
                                assert decided_at > deadline_iso

    # Sub-microsecond on-time decision clamps decided_at <= deadline_at without mislabeling as late.
    state, decided_at, late = runner.decide_receipt_state(
        "ok", local=True, has_issue=False, omp_timeout=False, cancelled=False,
        start_mono=start_mono, start_utc=start_utc,
        deadline=deadline, deadline_utc=deadline_utc,
        now_mono=deadline - 1e-9,
    )
    assert state == "ok" and late is False and decided_at <= deadline_iso


@pytest.mark.parametrize("lane", ["ask", "local"])
def test_late_setup_failure_becomes_unverified_with_decided_after_deadline(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, lane
):
    # A Local setup failure after the run deadline becomes unverified (fail closed) with
    # decided_at > deadline_at; an on-time setup failure stays failed.
    import datetime as dt

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()

    def run_case(tag, wait_seconds):
        clock = [6000.0]
        monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

        def slow_fail():
            clock[0] += wait_seconds
            raise RuntimeError("local vLLM endpoint is not answering: readiness failed")

        monkeypatch.setattr(runner, "local_configuration", slow_fail)
        runs_dir = tmp_path / f"runs-setup-{lane}-{tag}"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
        argv = (
            ["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "1"]
            if lane == "ask"
            else ["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "1"]
        )
        code = runner.main(argv)
        meta_path = next(runs_dir.glob("*/meta.json"))
        return code, json.loads(meta_path.read_text()), meta_path.parent

    # Late setup failure (2s wait on 1s deadline) -> unverified with decided_at > deadline_at.
    code_late, meta_late, run_late = run_case("late", 2.0)
    assert code_late == 1 and meta_late["state"] == "unverified", meta_late
    assert meta_late["error"] == "run deadline exceeded; consistency not checked"
    assert dt.datetime.fromisoformat(meta_late["decided_at"]) > dt.datetime.fromisoformat(meta_late["deadline_at"])
    assert meta_late["ended_at"] == meta_late["decided_at"]
    assert not (run_late / "result.json").exists()

    # On-time setup failure (0.2s wait on 1s deadline) -> failed with decided_at <= deadline_at.
    code_fast, meta_fast, _ = run_case("ontime", 0.2)
    assert code_fast == 1 and meta_fast["state"] == "failed", meta_fast
    assert dt.datetime.fromisoformat(meta_fast["decided_at"]) <= dt.datetime.fromisoformat(meta_fast["deadline_at"])


@pytest.mark.parametrize("trigger,expected_state", [
    ("final_deadline", "unverified"),
    ("omp_max_time", "timeout"),
])
def test_local_timeout_during_result_publication_clears_result_file_and_return_value(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, trigger, expected_state
):
    # Whenever the final decided state is non-ok (late finalization -> unverified, or on-time
    # OMP --max-time with clean verification -> timeout), result.json is removed and result is None.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    payload = {"paths": ["a.py"], "checks_run": [], "summary": "late answer must be dropped", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-pub"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    clock = [7500.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    real_validate = runner.validate

    def validate_and_maybe_expire(*args, **kwargs):
        real_validate(*args, **kwargs)
        if trigger == "final_deadline" and len(args) == 2:
            # Deadline expires during result publication, after result.json was written & validated.
            clock[0] += 50.0

    monkeypatch.setattr(runner, "validate", validate_and_maybe_expire)

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-pub.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return (runner.LOCAL_OMP_TIMEOUT_EXIT if trigger == "omp_max_time" else 0), None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-pub-{trigger}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "10", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    assert out["meta"]["state"] == expected_state, out
    assert out["result"] is None, out
    assert not (run_dir / "result.json").exists()


@pytest.mark.parametrize("cancel_run", [False, True])
def test_local_profile_change_overrides_timeout_not_cancelled(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, cancel_run
):
    # Audit-4 item 7: profile change during a timed-out Local consult yields unverified (not timeout),
    # while cancellation still wins over both.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    snaps = iter([{"local_profile_inputs": {"config.yml": "before"}},
                  {"local_profile_inputs": {"config.yml": "changed"}}])
    monkeypatch.setattr(runner, "profile_snapshot", lambda: next(snaps))

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text("")
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [(".export-complete", "fifo", b"")])
        if cancel_run:
            (run_path / "cancel.requested").write_text("cancel\n")
        return -15, "timeout"

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-prof-to-{cancel_run}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    meta = json.loads(next(runs_dir.glob("*/meta.json")).read_text())
    assert meta["state"] == ("cancelled" if cancel_run else "unverified"), meta
    assert any("profile integrity:" in i for i in meta["verification"]["issues"])


def test_abandoned_receipt_sets_decided_at_both_paths(tmp_path):
    # Audit-4 item 5: _settle_abandoned sets both decided_at and ended_at on both the
    # no-lock path and the locked path (with persist=False and persist=True).
    import datetime as dt

    base_meta = {
        "schema_version": 1, "run": "20261205-abandoned", "lane": "ask", "state": "running",
        "decided_at": None, "ended_at": None, "child": {"harness": "omp", "session_id": None, "transcript_path": None},
        "host": "test", "model": "test-local", "effort": "medium", "pool": "local",
    }

    # Path 1: no runner.lock (persist=False) -> no-lock path.
    run_nolock = tmp_path / "run-nolock"
    run_nolock.mkdir()
    runner.atomic_json(run_nolock / "meta.json", base_meta)
    settled_nolock = runner.settle_abandoned(run_nolock, dict(base_meta), persist=False)
    assert settled_nolock["state"] == "abandoned"
    assert settled_nolock["decided_at"] is not None
    assert settled_nolock["ended_at"] == settled_nolock["decided_at"]
    assert dt.datetime.fromisoformat(settled_nolock["decided_at"]).tzinfo == dt.timezone.utc

    # Path 2: runner.lock present and unlocked -> locked path (persist=False then persist=True).
    run_locked = tmp_path / "run-locked"
    run_locked.mkdir()
    runner.atomic_json(run_locked / "meta.json", base_meta)
    (run_locked / "runner.lock").write_text("")
    settled_mem = runner.settle_abandoned(run_locked, dict(base_meta), persist=False)
    assert settled_mem["state"] == "abandoned"
    assert settled_mem["decided_at"] is not None
    assert settled_mem["ended_at"] == settled_mem["decided_at"]
    assert json.loads((run_locked / "meta.json").read_text())["state"] == "running"

    settled_persisted = runner.settle_abandoned(run_locked, dict(base_meta), persist=True)
    assert settled_persisted["state"] == "abandoned"
    assert settled_persisted["decided_at"] is not None
    assert settled_persisted["ended_at"] == settled_persisted["decided_at"]
    on_disk = json.loads((run_locked / "meta.json").read_text())
    assert on_disk["state"] == "abandoned"
    assert on_disk["decided_at"] == settled_persisted["decided_at"]
    assert on_disk["ended_at"] == on_disk["decided_at"]


def test_local_brief_refuses_symlinks_and_non_regular_files_while_cloud_stdin_works(
    tmp_path, repo, environment, monkeypatch
):
    # Audit-4 item 1: Local refuses briefs with a symlink in the final or any parent component,
    # or non-regular files (FIFO, /dev/stdin); cloud lanes still accept /dev/stdin briefs.
    env, _ = environment
    secret_dir = tmp_path / "host-secret"
    secret_dir.mkdir()
    secret_file = secret_dir / "token.txt"
    secret_file.write_text("TOP-SECRET-HOST-TOKEN\n")

    final_link = repo / "brief-link.md"
    final_link.symlink_to(secret_file)
    parent_link = repo / "linked-dir"
    parent_link.symlink_to(secret_dir)
    fifo_brief = repo / "brief.fifo"
    os.mkfifo(fifo_brief)

    runs_local = tmp_path / "runs-local-brief-refusal"
    local_env = dict(env, AGENT_RUN_HOME=str(runs_local))
    for lane_args in (["ask", "--model", "local", "--repo", str(repo)],
                      ["local", "--repo", str(repo)]):
        for bad_brief, expected_msg in (
            (final_link, "symlink"),
            (parent_link / "token.txt", "symlink"),
            (fifo_brief, "regular file"),
            (Path("/dev/stdin"), "symlink"),
        ):
            p = subprocess.run(
                [sys.executable, str(RUN), *lane_args, "--brief", str(bad_brief)],
                env=local_env, input="should-not-be-read\n",
                capture_output=True, text=True, timeout=15,
            )
            assert p.returncode != 0, (lane_args, bad_brief, p.stdout, p.stderr)
            assert expected_msg in p.stderr.lower(), (lane_args, bad_brief, p.stderr)
    # No run directory or secret leak was created for any refused Local brief.
    if runs_local.exists():
        assert not list(runs_local.glob("*/meta.json"))
        assert not any("TOP-SECRET-HOST-TOKEN" in f.read_text(errors="ignore")
                       for f in runs_local.rglob("*") if f.is_file())

    # Cloud lane (Codex/luna) still accepts /dev/stdin briefs.
    runs_cloud = tmp_path / "runs-cloud-stdin-brief"
    cloud_env = dict(env, AGENT_RUN_HOME=str(runs_cloud))
    p = subprocess.run(
        [sys.executable, str(RUN), "ask", "--model", "luna", "--brief", "/dev/stdin"],
        env=cloud_env, input="hello from cloud stdin\n",
        capture_output=True, text=True, timeout=15,
    )
    assert p.returncode == 0, p.stdout + p.stderr
    run_dir = next(runs_cloud.glob("*/meta.json")).parent
    assert (run_dir / "brief.md").read_text() == "hello from cloud stdin\n"


def test_local_shell_sandbox_does_not_create_absent_natives(tmp_path, monkeypatch, mocked_bwrap_probe):
    # Audit-4 item 8: shell-sandbox setup must not create ~/.omp/natives on the host when absent;
    # it mounts an empty tmpfs inside the sandbox instead, and uses --overlay-src only when present.
    home = tmp_path / "clean-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    run = tmp_path / "run"
    run.mkdir()
    caller = tmp_path / "caller"
    caller.mkdir()

    cmd_absent = runner.local_sandbox(None, run, caller, shell=True)
    natives = home / ".omp/natives"
    assert not (home / ".omp").exists()
    assert not natives.exists()
    assert "--overlay-src" not in cmd_absent
    tmpfs_targets = [cmd_absent[i + 1] for i in range(len(cmd_absent) - 1) if cmd_absent[i] == "--tmpfs"]
    assert str(natives) in tmpfs_targets

    # Once ~/.omp/natives exists on the host, the shell sandbox mounts it via --overlay-src / --tmp-overlay.
    natives.mkdir(parents=True)
    cmd_present = runner.local_sandbox(None, run, caller, shell=True)
    assert "--overlay-src" in cmd_present
    idx = cmd_present.index("--overlay-src")
    assert cmd_present[idx + 1] == str(natives)
    assert cmd_present[idx + 2:idx + 4] == ["--tmp-overlay", str(natives)]


def test_bwrap_probe_returns_promptly_on_cancel_and_kills_process_group(tmp_path):
    # Audit-4 item 9: _run_bwrap_probe is cancel-aware while running and kills the probe's
    # process group promptly on cancellation.
    import threading

    child_pid_file = tmp_path / "probe-child.pid"
    script = (
        "import pathlib, subprocess, sys, time\n"
        "p = subprocess.Popen(['sleep', '30'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    cancel_flag = [False]

    def trigger_cancel():
        wait_until = time.monotonic() + 5.0
        while (not child_pid_file.exists() or not child_pid_file.read_text().strip()) and time.monotonic() < wait_until:
            time.sleep(0.01)
        cancel_flag[0] = True

    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="cancelled"):
        runner._run_bwrap_probe(
            [sys.executable, "-c", script],
            cap=30,
            deadline=time.monotonic() + 30,
            cancelled=lambda: cancel_flag[0],
        )
    elapsed = time.monotonic() - started
    t.join(timeout=2)
    assert elapsed < 2.0, f"probe took too long to cancel: {elapsed:.2f}s"
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())
    # Confirm the child in the probe's process group was also killed (a zombie waiting on
    # a non-reaping container PID 1 is already dead).
    def pid_alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        if sys.platform.startswith("linux"):
            try:
                stat_text = Path(f"/proc/{pid}/stat").read_text()
                state = stat_text[stat_text.rfind(")") + 2:].split()[0]
                if state == "Z":
                    return False
            except (OSError, IndexError):
                return False
        return True

    deadline_dead = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline_dead:
        if not pid_alive(child_pid):
            alive = False
            break
        time.sleep(0.02)
    if alive:
        with contextlib.suppress(OSError):
            os.kill(child_pid, 9)
    assert not alive, f"probe child pid {child_pid} survived probe cancellation"


def test_local_rootfs_builder_stderr_bounded_when_lingering_child_keeps_writing(tmp_path):
    # Audit-4 item 4: step stderr is collected through a bounded reader in the builder's
    # process group, so a surviving child that keeps spamming stderr after step timeout
    # cannot grow disk use or stall the builder.
    import fcntl
    import signal as sig_mod

    script = BIN / "executable_agent-run-local-rootfs"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)
    spam_pid_file = tmp_path / "spam.pid"

    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    (\n"
        "      trap '' PIPE\n"
        "      i=0\n"
        "      while [ \"$i\" -lt 20000 ]; do\n"
        "        printf 'SPAM-LINE-0123456789abcdef0123456789abcdef0123456789abcdef\\n' >&2 2>/dev/null || break\n"
        "        i=$((i + 1))\n"
        "      done\n"
        "      sleep 30\n"
        "    ) &\n"
        "    echo \"$!\" > \"$SPAM_PID_FILE\"\n"
        "    exec sleep 30\n"
        "    ;;\n"
        "  create) echo fake-cid ;;\n"
        "  export) cat \"$FAKE_EXPORT_TAR\" ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    cap_bytes = 4096
    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "XDG_DATA_HOME": str(xdg_data),
        "TMPDIR": str(work_tmp),
        "FAKE_EXPORT_TAR": str(tar_src),
        "SPAM_PID_FILE": str(spam_pid_file),
        "AGENT_RUN_ROOTFS_BUILD_TIMEOUT": "0.3",
        "AGENT_RUN_ROOTFS_CMD_TIMEOUT": "0.3",
        "AGENT_RUN_ROOTFS_KILL_GRACE": "0.2",
        "AGENT_RUN_ROOTFS_STDERR_MAX": str(cap_bytes),
    }
    try:
        started = time.monotonic()
        res = subprocess.run(["sh", str(script)], env=env, capture_output=True, text=True, timeout=10)
        elapsed = time.monotonic() - started
        assert res.returncode != 0 and elapsed < 4.0, (res.returncode, elapsed, len(res.stderr))
        assert "timed out" in res.stderr
        assert "stderr truncated" in res.stderr
        assert len(res.stderr.encode()) <= cap_bytes + 1024, len(res.stderr.encode())
        assert not list(work_tmp.iterdir())
        lock_file = store / ".publish.lock"
        if lock_file.exists():
            with open(lock_file, "r+") as fh:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        if spam_pid_file.exists():
            txt = spam_pid_file.read_text().strip()
            if txt.isdigit():
                with contextlib.suppress(OSError):
                    os.kill(int(txt), sig_mod.SIGKILL)


# --- Release-audit round-5 repair tests ---

def test_cloud_audit_model_mismatch_decided_late_stays_unverified(tmp_path, repo, environment, monkeypatch):
    # Item B: cloud audit with a model mismatch decided after deadline stays unverified (never timeout).
    env, packet = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("FAKE_MODE", "wrong-turn")
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")

    clock = [9000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    real_audit_receipt = runner.audit_receipt

    def slow_audit_receipt(*args, **kwargs):
        receipt = real_audit_receipt(*args, **kwargs)
        assert receipt["accepted"] is False and receipt["verdict"] == "UNVERIFIED"
        clock[0] += 5000.0  # cross deadline after audit verification recorded model mismatch
        return receipt

    monkeypatch.setattr(runner, "audit_receipt", slow_audit_receipt)
    runs_audit = tmp_path / "runs-cloud-audit-late-mismatch"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_audit))
    assert runner.main(["audit", "--packet", str(packet), "--candidate", candidate, "--repo", str(repo), "--timeout", "10"]) == 1
    meta_path = next(runs_audit.glob("*/meta.json"))
    meta = json.loads(meta_path.read_text())
    assert meta["state"] == "unverified", meta
    assert meta["verification"]["model_ok"] is False
    receipt = json.loads((meta_path.parent / "result.json").read_text())
    assert receipt["accepted"] is False and receipt["verdict"] == "UNVERIFIED"


@pytest.mark.parametrize("candidate_mode", ["ok", "failed", "timeout"])
def test_late_local_ok_failed_timeout_becomes_unverified_and_clears_answer(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, candidate_mode
):
    # Item A: late Local ok/failed/timeout all decide unverified with the standard error and clear result.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    payload = {"paths": ["a.py"], "checks_run": [], "summary": "should be cleared", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-late"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    clock = [5000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-late.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        if candidate_mode == "ok":
            return 0, None
        if candidate_mode == "failed":
            clock[0] += 50.0
            return 2, None
        clock[0] += 50.0
        return -15, "timeout"

    snaps = [0]
    def snap():
        snaps[0] += 1
        if candidate_mode == "ok" and snaps[0] == 2:
            clock[0] += 50.0
        return {"local_profile_inputs": {"config.yml": "clean"}}

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner, "profile_snapshot", snap)
    runs_dir = tmp_path / f"runs-late-{candidate_mode}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "10", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    assert out["meta"]["state"] == "unverified", out
    assert out["meta"]["error"] == "run deadline exceeded; consistency not checked"
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()


@pytest.mark.parametrize("exit_code", [0, runner.LOCAL_OMP_TIMEOUT_EXIT])
def test_local_ontime_entry_budget_overrun_is_unverified(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, exit_code
):
    # Item A.3: on-time output entry-budget overrun is a verification issue -> unverified (even on OMP --max-time).
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "LOCAL_CHILD_BUDGET_ENTRIES", 5)

    model = "test-local"
    payload = {"paths": [], "checks_run": [], "summary": "over budget", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-bud"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        members = [("sessions/2026_s-bud.jsonl", "file", transcript_bytes)]
        members.extend((f"extra/f{i}.txt", "file", b"x") for i in range(10))
        members.append((".export-complete", "fifo", b""))
        _tar(run_path / "child-export.tar", members)
        return exit_code, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-entry-budget-{exit_code}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "30", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    assert out["meta"]["state"] == "unverified", out
    assert "Local output exceeded its entry budget" in out["meta"]["verification"]["issues"]
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()


@pytest.mark.parametrize("case", [
    "array_toolname_events",
    "array_toolname_transcript",
    "overdeep_record_events",
    "overdeep_record_transcript",
    "events_effort_mismatch",
])
def test_verify_local_and_events_fail_closed_on_bad_types_and_deep_records(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, case
):
    # Item C: wrong JSON types (array toolName), over-deep records (RecursionError), and
    # events thinking_level_change effort mismatch all record issues and write an unverified receipt.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    payload = {"paths": [], "checks_run": [], "summary": "ok", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    deep_line = '{"a":' * 25_000 + '1' + '}' * 25_000
    events_lines = [json.dumps({"type": "session", "id": "s-c"})]
    transcript_lines = [
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
    ]
    if case == "array_toolname_events":
        events_lines.append(json.dumps({"type": "tool_execution_start", "toolName": ["bash"]}))
    elif case == "array_toolname_transcript":
        bad_msg = dict(final_msg, content=[{"type": "toolCall", "name": ["bash"]}])
        transcript_lines.append(json.dumps({"type": "message", "message": bad_msg}))
        transcript_lines.append(json.dumps({"type": "message", "message": {"role": "toolResult", "toolName": ["bash"], "content": []}}))
    elif case == "overdeep_record_events":
        events_lines.append(deep_line)
    elif case == "overdeep_record_transcript":
        transcript_lines.append(deep_line)
    elif case == "events_effort_mismatch":
        events_lines.append(json.dumps({"type": "thinking_level_change", "thinkingLevel": "high"}))
    events_lines.append(json.dumps({"type": "message_end", "message": final_msg}))
    transcript_lines.append(json.dumps({"type": "message", "message": final_msg}))

    events_text = "\n".join(events_lines) + "\n"
    transcript_bytes = ("\n".join(transcript_lines) + "\n").encode()

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-c.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-c-{case}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "30", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta_on_disk = json.loads((run_dir / "meta.json").read_text())
    assert meta_on_disk["state"] == "unverified", (case, meta_on_disk)
    assert out["meta"]["state"] == "unverified" and out["result"] is None
    assert not (run_dir / "result.json").exists()
    issues = meta_on_disk["verification"]["issues"]
    assert issues, (case, meta_on_disk)
    if case == "events_effort_mismatch":
        assert "local events effort mismatch" in issues
        assert meta_on_disk["verification"]["effort_ok"] is False
    elif "overdeep" in case:
        assert any("invalid JSONL" in i for i in issues), issues
    else:
        assert any("prohibited tool" in i for i in issues), issues


def test_local_director_files_bounded_reader_relative_links_and_caps(
    tmp_path, repo, environment, monkeypatch
):
    # Item D: one bounded reader for Local brief (1 MiB) and schema (256 KiB).
    # Relative ../x.md with no links works; symlink components and oversize files are refused.
    work = tmp_path / "work"
    sub = work / "sub"
    sub.mkdir(parents=True)
    brief_file = work / "x.md"
    brief_file.write_text("relative brief ok\n")
    schema_file = work / "s.json"
    schema_file.write_text('{"type": "object"}')

    monkeypatch.chdir(sub)
    assert runner.read_local_file("Local brief", "../x.md", max_bytes=runner.LOCAL_BRIEF_MAX_BYTES) == b"relative brief ok\n"
    assert runner.read_local_file("Local schema", "../s.json", max_bytes=runner.LOCAL_SCHEMA_MAX_BYTES) == b'{"type": "object"}'

    # Exact cap succeeds; cap + 1 byte is refused.
    exact_brief = work / "exact-brief.md"
    exact_brief.write_bytes(b"a" * runner.LOCAL_BRIEF_MAX_BYTES)
    assert len(runner.read_local_file("Local brief", exact_brief, max_bytes=runner.LOCAL_BRIEF_MAX_BYTES)) == runner.LOCAL_BRIEF_MAX_BYTES
    over_brief = work / "over-brief.md"
    over_brief.write_bytes(b"a" * (runner.LOCAL_BRIEF_MAX_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        runner.read_local_file("Local brief", over_brief, max_bytes=runner.LOCAL_BRIEF_MAX_BYTES)

    over_schema = work / "over-schema.json"
    over_schema.write_bytes(b" " * (runner.LOCAL_SCHEMA_MAX_BYTES + 1))
    with pytest.raises(ValueError, match="exceeds"):
        runner.read_local_file("Local schema", over_schema, max_bytes=runner.LOCAL_SCHEMA_MAX_BYTES)

    # Link component (including link/.. and final symlink) refused for brief and schema.
    other = tmp_path / "other"
    other.mkdir()
    (other / "secret.json").write_text('{"type": "object"}')
    link_dir = sub / "linkdir"
    link_dir.symlink_to(other)
    link_schema = work / "schema-link.json"
    link_schema.symlink_to(other / "secret.json")

    with pytest.raises(ValueError, match="symlink"):
        runner.read_local_file("Local brief", "linkdir/../x.md", max_bytes=runner.LOCAL_BRIEF_MAX_BYTES)
    with pytest.raises(ValueError, match="symlink"):
        runner.read_local_file("Local schema", link_schema, max_bytes=runner.LOCAL_SCHEMA_MAX_BYTES)
    with pytest.raises(ValueError, match="symlink"):
        runner.read_local_file("Local schema", link_dir / "secret.json", max_bytes=runner.LOCAL_SCHEMA_MAX_BYTES)

    # CLI check: Local ask refuses symlinked schema and oversize brief without creating a run dir.
    env, _ = environment
    runs_dir = tmp_path / "runs-local-d"
    local_env = dict(env, AGENT_RUN_HOME=str(runs_dir))
    for extra_args, want in (
        (["--brief", str(brief_file), "--schema", str(link_schema)], "symlink"),
        (["--brief", str(over_brief)], "exceeds"),
        (["--brief", str(brief_file), "--schema", str(over_schema)], "exceeds"),
    ):
        p = subprocess.run(
            [sys.executable, str(RUN), "ask", "--model", "local", "--repo", str(repo), *extra_args],
            env=local_env, capture_output=True, text=True, timeout=15,
        )
        assert p.returncode != 0 and want in p.stderr.lower(), (extra_args, p.stderr)
    if runs_dir.exists():
        assert not list(runs_dir.glob("*/meta.json"))


def test_local_shell_inputs_refuse_links_with_resolved_path(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe
):
    # Item E: Local shell consult refuses consult repo or --add-dir with any link component
    # and tells the director to pass the resolved path; no aliased-input --symlink branch remains.
    env, brief = environment
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    real_repo = tmp_path / "real" / "repo"
    real_extra = tmp_path / "real" / "extra"
    real_repo.mkdir(parents=True)
    real_extra.mkdir(parents=True)
    link_parent = tmp_path / "linked"
    link_parent.symlink_to(tmp_path / "real")
    run = tmp_path / "run"
    run.mkdir()

    # Direct local_shell_sandbox refusal for linked consult repo and linked extra dir.
    with pytest.raises(ValueError, match=rf"pass {re.escape(str(real_repo))}"):
        runner.local_shell_sandbox(run, link_parent / "repo")
    with pytest.raises(ValueError, match=rf"pass {re.escape(str(real_extra))}"):
        runner.local_shell_sandbox(run, real_repo, [link_parent / "extra"])

    # CLI refusal for both --repo and --add-dir via a symlink.
    runs_dir = tmp_path / "runs-local-e"
    local_env = dict(env, AGENT_RUN_HOME=str(runs_dir), HOME=str(home))
    for args, resolved in (
        (["--repo", str(link_parent / "repo")], real_repo),
        (["--repo", str(real_repo), "--add-dir", str(link_parent / "extra")], real_extra),
    ):
        p = subprocess.run(
            [sys.executable, str(RUN), "ask", "--model", "local", "--brief", str(brief), *args],
            env=local_env, capture_output=True, text=True, timeout=15,
        )
        assert p.returncode != 0 and f"pass {resolved}" in p.stderr, (args, p.stderr)
    assert not runs_dir.exists() or not list(runs_dir.glob("*/meta.json"))


def test_local_rootfs_builder_stderr_replay_bounded_when_caller_stops_reading(tmp_path):
    # Item F: replaying capped step stderr is bounded in time, so a caller that never drains
    # stderr cannot stall the builder or hold .publish.lock.
    import fcntl

    script = BIN / "executable_agent-run-local-rootfs"
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    xdg_data = tmp_path / "xdg"
    work_tmp = tmp_path / "tmp"
    work_tmp.mkdir()
    store = xdg_data / "agent-run/local-rootfs"
    tar_src = tmp_path / "export.tar"
    _make_rootfs_tar(tar_src)
    digest = "sha256:aa112233445566778899aabbccddeeff00112233445566778899aabbccddeeff"

    # docker create runs under .publish.lock and writes 200 KiB (>64 KiB pipe buffer) to stderr before failing.
    (fake_bin / "docker").write_text(
        "#!/bin/sh\n"
        "cmd=$1; shift\n"
        "case \"$cmd\" in\n"
        "  build)\n"
        "    iidfile=''\n"
        "    while [ \"$#\" -gt 0 ]; do\n"
        "      case \"$1\" in\n"
        "        --iidfile) iidfile=$2; shift 2 ;;\n"
        "        --iidfile=*) iidfile=${1#--iidfile=}; shift ;;\n"
        "        *) shift ;;\n"
        "      esac\n"
        "    done\n"
        "    [ -n \"$iidfile\" ] && printf '%s\\n' \"$FAKE_IMAGE_ID\" > \"$iidfile\"\n"
        "    ;;\n"
        "  create)\n"
        "    dd if=/dev/zero bs=1024 count=200 2>/dev/null | tr '\\0' 'E' >&2\n"
        "    exit 1\n"
        "    ;;\n"
        "  export) cat \"$FAKE_EXPORT_TAR\" ;;\n"
        "  rm) exit 0 ;;\n"
        "esac\n"
    )
    (fake_bin / "docker").chmod(0o755)
    (fake_bin / "bwrap").write_text("#!/bin/sh\nexit 0\n")
    (fake_bin / "bwrap").chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        "XDG_DATA_HOME": str(xdg_data),
        "TMPDIR": str(work_tmp),
        "FAKE_EXPORT_TAR": str(tar_src),
        "FAKE_IMAGE_ID": digest,
        "AGENT_RUN_ROOTFS_STDERR_MAX": "262144",
        "AGENT_RUN_ROOTFS_STDERR_TIMEOUT": "0.5",
        "AGENT_RUN_ROOTFS_CMD_TIMEOUT": "5",
    }
    proc = subprocess.Popen(
        ["sh", str(script)],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        # Deliberately never read proc.stderr so the 64 KiB OS pipe fills and blocks cat.
        started = time.monotonic()
        rc = proc.wait(timeout=6.0)
        elapsed = time.monotonic() - started
        assert rc != 0
        assert elapsed < 4.0, f"stderr replay stalled builder for {elapsed:.2f}s"
        assert not list(work_tmp.iterdir())
        lock_file = store / ".publish.lock"
        assert lock_file.exists()
        with open(lock_file, "r+") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fh, fcntl.LOCK_UN)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
        proc.stdout.close()
        proc.stderr.close()


# --- Release-audit round-6 repair tests ---

@pytest.mark.parametrize("lane,exit_code", [
    ("ask", runner.LOCAL_OMP_TIMEOUT_EXIT),
    ("ask", 0),
    ("local", 0),
])
def test_local_schema_validation_failure_is_unverified_including_omp_max_time(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, capsys, lane, exit_code
):
    # Audit-6 item 1: schema validation failure of a Local answer is a verification issue (-> unverified),
    # both on normal exit 0 and when OMP hit its own --max-time on time.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    if lane == "local":
        monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    model = "test-local"
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": "{}"}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-schema-bad"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        if meta.get("local_shell"):
            _tar(run_path / "child-export.tar", [
                ("sessions/2026_s-schema-bad.jsonl", "file", transcript_bytes),
                (".export-complete", "fifo", b""),
            ])
        else:
            sess = run_path / "child/sessions"
            sess.mkdir(parents=True, exist_ok=True)
            (sess / "2026_s-schema-bad.jsonl").write_bytes(transcript_bytes)
        return exit_code, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-schema-bad-{lane}-{exit_code}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    argv = (
        ["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "30", "--json"]
        if lane == "ask"
        else ["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "30", "--json"]
    )
    code = runner.main(argv)
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified", meta
    assert out["meta"]["state"] == "unverified" and out["result"] is None
    assert not (run_dir / "result.json").exists()
    assert any("local schema validation:" in i and "missing" in i for i in meta["verification"]["issues"]), meta


@pytest.mark.parametrize("lane", ["ask", "local"])
def test_late_local_finalization_skips_post_run_profile_snapshot(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, capsys, lane
):
    # Audit-6 item 2: once at/after the run deadline, Local finalization must not read evidence;
    # profile_snapshot is called once (before the run) and never again after the deadline.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    if lane == "local":
        monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    clock = [8000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    snap_calls = [0]

    def counting_snapshot():
        snap_calls[0] += 1
        return {"local_profile_inputs": {"config.yml": "clean"}}

    monkeypatch.setattr(runner, "profile_snapshot", counting_snapshot)

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        clock[0] += 20.0  # cross the 10s deadline before finalization
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-late-noprofile-{lane}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    argv = (
        ["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10", "--json"]
        if lane == "ask"
        else ["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10", "--json"]
    )
    code = runner.main(argv)
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert snap_calls[0] == 1, f"profile_snapshot called {snap_calls[0]} times (expected 1)"
    assert "profile_snapshot_after" not in meta
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()


def test_validate_visit_budget_deadline_cancel_and_council_schemas(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-6 item 3: branching shared $ref schemas fail fast with the visit-budget error
    # (never swallowed by combinators), respect deadline and cancellation, and council schemas still validate.
    names = [chr(ord("a") + i) for i in range(8)]
    defs = {
        names[i]: {"anyOf": [{"$ref": f"#/$defs/{names[i + 1]}"}] * 5}
        for i in range(7)
    }
    defs[names[7]] = {"anyOf": [{"type": "null"}, {"type": "string"}]}
    bomb = {"$defs": defs, "$ref": "#/$defs/a"}
    assert len(json.dumps(bomb).encode()) <= 1024

    started = time.monotonic()
    with pytest.raises(ValueError, match="schema validation limit exceeded"):
        runner.validate({}, bomb)
    assert time.monotonic() - started < 5.0

    # Combinators (not/anyOf) must never swallow the budget error as a non-match.
    with pytest.raises(ValueError, match="schema validation limit exceeded"):
        runner.validate({}, {"$defs": defs, "not": {"$ref": "#/$defs/a"}})

    # Deadline- and cancel-awareness for Local runs.
    with pytest.raises(TimeoutError, match="timed out"):
        runner.validate({}, bomb, deadline=time.monotonic() - 1.0)
    checks = [0]
    def cancel_after_two():
        checks[0] += 1
        return checks[0] >= 2
    with pytest.raises(RuntimeError, match="cancelled"):
        runner.validate({}, bomb, cancelled=cancel_after_two)
    assert checks[0] == 2

    # End-to-end Local consult refuses the branching schema ($defs/$ref) before creating a run.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    schema_file = tmp_path / "bomb.json"
    schema_file.write_text(json.dumps(bomb))
    runs_dir = tmp_path / "runs-schema-bomb"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--schema", str(schema_file), "--timeout", "30", "--json"])
    assert code == 1
    err = capsys.readouterr().err
    assert "may not use" in err and ("'$defs'" in err or "'$ref'" in err), err
    assert not runs_dir.exists() or not any(runs_dir.glob("*/meta.json"))

    for schema in (*council_schemas(), runner.RESULT_SCHEMA):
        runner.validate_local_schema(schema)


@pytest.mark.parametrize("event_record,expect_ok", [
    ({"type": "model_change", "model": "vllm/other-model", "resolvedModelIsFallback": False}, False),
    ({"type": "model_change", "provider": "openai", "modelId": "gpt-5"}, False),
    ({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": True}, False),
    ({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False}, True),
])
def test_verify_local_events_model_change_mismatch_is_unverified(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, event_record, expect_ok
):
    # Audit-6 item 4: explicit model_change records in events.jsonl are checked against provider/model.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    payload = {"paths": [], "checks_run": [], "summary": "ok", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-mc"}),
        json.dumps(event_record),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-mc.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-mc-{abs(hash(json.dumps(event_record, sort_keys=True)))}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "30", "--json"])
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    if expect_ok:
        assert code == 0 and out["meta"]["state"] == "ok", out
        assert (run_dir / "result.json").is_file()
    else:
        assert code == 1 and out["meta"]["state"] == "unverified", out
        assert "local events model mismatch" in out["meta"]["verification"]["issues"]
        assert out["meta"]["verification"]["model_ok"] is False
        assert out["result"] is None and not (run_dir / "result.json").exists()


def test_local_worker_repo_refuses_symlink_and_accepts_real_path(
    tmp_path, environment, monkeypatch
):
    # Audit-6 item 5: agent-run local refuses --repo containing a symlink in any component and
    # names the resolved path to pass; the real path is accepted.
    env, brief = environment
    home = tmp_path / "home"
    home.mkdir()
    real_parent = tmp_path / "real-repos"
    real_parent.mkdir()
    real_repo = real_parent / "proj"
    real_repo.mkdir()
    git(real_repo, "init", "-q")
    git(real_repo, "config", "user.email", "test@example.invalid")
    git(real_repo, "config", "user.name", "Test")
    (real_repo / "keep.txt").write_text("hi\n")
    git(real_repo, "add", ".")
    git(real_repo, "commit", "-qm", "init")

    link_parent = tmp_path / "link-repos"
    link_parent.symlink_to(real_parent)
    direct_link = tmp_path / "proj-link"
    direct_link.symlink_to(real_repo)

    runs_dir = tmp_path / "runs-worker-link"
    wt_root = tmp_path / "wt-worker-link"
    local_env = dict(env, AGENT_RUN_HOME=str(runs_dir), AGENT_RUN_WORKTREE_ROOT=str(wt_root), HOME=str(home))
    for linked_repo in (link_parent / "proj", direct_link):
        p = subprocess.run(
            [sys.executable, str(RUN), "local", "--repo", str(linked_repo), "--brief", str(brief)],
            env=local_env, capture_output=True, text=True, timeout=15,
        )
        assert p.returncode != 0, (linked_repo, p.stdout, p.stderr)
        assert "symlink" in p.stderr.lower() and f"pass {real_repo}" in p.stderr, (linked_repo, p.stderr)
    assert not runs_dir.exists() or not list(runs_dir.glob("*/meta.json"))
    assert not wt_root.exists() or not list(wt_root.iterdir())

    # Passing the real path is accepted by prepare().
    for key, value in local_env.items():
        monkeypatch.setenv(key, value)
    args = type("Args", (), {
        "lane": "local", "repo": str(real_repo), "run_id": "20261206T000000-local-ok", "add_dir": [],
    })()
    runs_dir.mkdir(exist_ok=True)
    assert runner.prepare(args, runs_dir, "local") == real_repo


def test_read_local_file_refuses_cancelled_symlink_component_accepts_plain_parent(tmp_path, monkeypatch):
    # Audit-6 item 6: read_local_file walks unnormalized components with O_NOFOLLOW before normalizing,
    # refusing alias/../x.md even when alias/.. cancels out lexically and realpath == abspath,
    # while plain ../x.md with no links still works.
    work = tmp_path / "work"
    sub = work / "sub"
    real_child = sub / "real_child"
    sibling = work / "sib"
    real_child.mkdir(parents=True)
    sibling.mkdir(parents=True)
    (work / "x.md").write_text("parent-ok\n")
    (sub / "x.md").write_text("sub-ok\n")

    (sub / "alias").symlink_to(real_child)
    (sub / "dotlink").symlink_to(".")
    (sub / "siblink").symlink_to(sibling)

    monkeypatch.chdir(sub)
    # alias/.. cancels back to sub, so os.path.realpath == os.path.abspath.
    assert os.path.realpath("alias/../x.md") == os.path.abspath("alias/../x.md")

    assert runner.read_local_file("Local brief", "../x.md", max_bytes=1024) == b"parent-ok\n"
    assert runner.read_local_file("Local brief", "real_child/../x.md", max_bytes=1024) == b"sub-ok\n"

    for bad in ("alias/../x.md", "dotlink/../x.md", "siblink/../x.md", str(sub / "alias" / ".." / "x.md")):
        with pytest.raises(ValueError, match="symlink"):
            runner.read_local_file("Local brief", bad, max_bytes=1024)









def test_local_schema_with_pattern_is_refused_before_run(environment, tmp_path):
    assert not hasattr(runner, "schema_uses_pattern")
    env, _ = environment
    work = tmp_path / "work"
    work.mkdir()
    schema = work / "schema.json"
    schema.write_text(json.dumps({"type": "object", "properties": {"x": {"type": "string", "pattern": "^(a+)+$"}}}))
    brief = work / "brief.md"
    brief.write_text("brief")
    runs = tmp_path / "runs-pattern"
    proc = subprocess.run([sys.executable, str(RUN), "ask", "--model", "local", "--repo", str(work),
                           "--brief", str(brief), "--schema", str(schema), "--wait", "0"],
                          env=dict(env, AGENT_RUN_HOME=str(runs)), capture_output=True, text=True, timeout=60)
    assert proc.returncode != 0 and "may not use 'pattern'" in proc.stderr
    assert not runs.exists() or not any(runs.glob("*/meta.json"))
    # Property names named 'pattern' and RESULT_SCHEMA are accepted under the Local subset.
    runner.validate_local_schema({"type": "object", "properties": {"pattern": {"type": "string"}}})
    runner.validate_local_schema(runner.RESULT_SCHEMA)
    # Disallowed keywords in subschema positions are refused naming the keyword.
    for bad_schema, want in [
        ({"type": "array", "items": {"type": "string", "pattern": "^a+$"}}, "'pattern'"),
        ({"properties": {"pattern": {"type": "string", "pattern": "^a+$"}}}, "'pattern'"),
        ({"anyOf": [{"type": "string"}]}, "'anyOf'"),
        ({"$defs": {"s": {"type": "string"}}, "$ref": "#/$defs/s"}, "'$defs'"),
        ({"type": "object", "examples": [{"pattern": "x"}]}, "'examples'"),
    ]:
        with pytest.raises(ValueError, match=re.escape(want)):
            runner.validate_local_schema(bad_schema)

    # CLI accepts schemas with 'pattern' only as a property name (does not fail on 'pattern').
    ok_schema = work / "ok-schema.json"
    ok_schema.write_text(json.dumps({
        "type": "object",
        "properties": {"pattern": {"type": "string"}},
        "description": "schema with a property named pattern",
    }))
    runs_ok = tmp_path / "runs-pattern-ok"
    proc_ok = subprocess.run([sys.executable, str(RUN), "ask", "--model", "local", "--repo", str(work),
                              "--brief", str(brief), "--schema", str(ok_schema), "--wait", "0"],
                             env=dict(env, AGENT_RUN_HOME=str(runs_ok)), capture_output=True, text=True, timeout=60)
    assert "may not use 'pattern'" not in proc_ok.stderr, proc_ok.stdout + proc_ok.stderr


@pytest.mark.parametrize("via_finally", [False, True])
def test_local_deadline_crossed_during_patch_capture_stops_git_diff_and_profile_snapshot(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, capsys, via_finally
):
    # Audit-7 item 1: crossing the deadline during patch capture stops starting further git calls
    # (no git diff, no ls-files) and skips post-run profile_snapshot(); final state is unverified.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    clock = [9000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    snap_calls = [0]

    def counting_snapshot():
        snap_calls[0] += 1
        return {"local_profile_inputs": {"config.yml": "clean"}}

    monkeypatch.setattr(runner, "profile_snapshot", counting_snapshot)

    real_git = runner.git
    index_git_ops = []

    def tracking_git(tree, *args, **kwargs):
        if "GIT_INDEX_FILE" in kwargs.get("env", {}) or (args and args[0] == "ls-files"):
            index_git_ops.append(args[0] if args else "")
        res = real_git(tree, *args, **kwargs)
        if "GIT_INDEX_FILE" in kwargs.get("env", {}) and args and args[0] == "add":
            clock[0] += 20.0  # cross the 10s deadline right before git diff
        return res

    monkeypatch.setattr(runner, "git", tracking_git)

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        (Path(cwd) / "keep.txt").write_text("worker edit\n")
        if via_finally:
            raise RuntimeError("simulated post-execute failure before pre-verify capture")
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-patch-deadline-{int(via_finally)}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert "read-tree" in index_git_ops and "add" in index_git_ops
    assert "diff" not in index_git_ops, index_git_ops
    assert "ls-files" not in index_git_ops[1:], index_git_ops  # only initial ignored_base before run
    assert snap_calls[0] == 1, f"profile_snapshot called {snap_calls[0]} times (expected 1)"
    assert "profile_snapshot_after" not in meta
    assert not (run_dir / "result.patch").exists()
    assert meta["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert out["result"] is None


def test_jsonl_checks_deadline_before_every_record_and_before_eof(tmp_path, monkeypatch):
    # Audit-7 item 2: with deadline/cancel configured, jsonl checks before every readline
    # (including before record 2 and before the EOF read).
    two_rec = tmp_path / "two.jsonl"
    two_rec.write_text('{"n": 1}\n{"n": 2}\n')
    one_rec = tmp_path / "one.jsonl"
    one_rec.write_text('{"n": 1}\n')

    real_open_read = runner.open_read
    readline_calls = [0]

    class CountingReader:
        def __init__(self, inner):
            self._inner = inner
            self._file = None

        def __enter__(self):
            self._file = self._inner.__enter__()
            return self

        def __exit__(self, *exc):
            return self._inner.__exit__(*exc)

        def fileno(self):
            return self._file.fileno()

        def readline(self, size=-1):
            readline_calls[0] += 1
            return self._file.readline(size)

    monkeypatch.setattr(runner, "open_read", lambda path, root=None: CountingReader(real_open_read(path, root=root)))

    # Two short records: clock passes deadline after the first -> second is never read.
    clock = [500.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])
    issues = []
    seen = []
    with pytest.raises(TimeoutError, match="timed out"):
        for rec in runner.jsonl(two_rec, issues, deadline=505.0):
            seen.append(rec)
            clock[0] = 506.0
    assert seen == [{"n": 1}]
    assert readline_calls[0] == 1, f"expected 1 readline call, got {readline_calls[0]}"

    # Single short record: clock passes deadline after the first -> EOF readline is never called.
    readline_calls[0] = 0
    clock[0] = 500.0
    seen.clear()
    with pytest.raises(TimeoutError, match="timed out"):
        for rec in runner.jsonl(one_rec, issues, deadline=505.0):
            seen.append(rec)
            clock[0] = 506.0
    assert seen == [{"n": 1}]
    assert readline_calls[0] == 1, f"expected 1 readline call before EOF, got {readline_calls[0]}"

    # Cancellation after first record -> second is never read.
    readline_calls[0] = 0
    cancelled = [False]
    seen.clear()
    with pytest.raises(RuntimeError, match="cancelled"):
        for rec in runner.jsonl(two_rec, issues, cancelled=lambda: cancelled[0]):
            seen.append(rec)
            cancelled[0] = True
    assert seen == [{"n": 1}]
    assert readline_calls[0] == 1


def test_validate_enum_const_unique_items_budget_and_deadline(monkeypatch):
    # Audit-7 item 3: enum, const, and uniqueItems charge the visit budget and honour deadline/cancel.
    enum_schema = {"type": "array", "items": {"enum": [f"v{i}" for i in range(1000)]}}
    values = ["v999"] * 225  # matches the 1000th entry each time -> 225 * 1000 comparisons

    # Without deadline: 225 * 1000 comparisons exceed SCHEMA_VALIDATE_MAX_VISITS (200_000).
    started = time.monotonic()
    with pytest.raises(runner.SchemaValidationLimitError, match="schema validation limit exceeded"):
        runner.validate(values, enum_schema)
    assert time.monotonic() - started < 5.0

    # With deadline passing early: stops at the abort stride with TimeoutError.
    calls = [0]
    def ticking_clock():
        calls[0] += 1
        return 100.0 if calls[0] <= 2 else 200.0
    monkeypatch.setattr(runner.time, "monotonic", ticking_clock)
    with pytest.raises(TimeoutError, match="timed out"):
        runner.validate(values, enum_schema, deadline=150.0)
    assert calls[0] == 3

    # Large const and uniqueItems are bounded by the visit budget and honour deadline too.
    big_nested = [[i] * 500 for i in range(500)]
    with pytest.raises(runner.SchemaValidationLimitError, match="schema validation limit exceeded"):
        runner.validate(big_nested, {"const": big_nested})
    with pytest.raises(runner.SchemaValidationLimitError, match="schema validation limit exceeded"):
        runner.validate(big_nested, {"uniqueItems": True})
    calls[0] = 0
    with pytest.raises(TimeoutError, match="timed out"):
        runner.validate(big_nested, {"const": big_nested}, deadline=150.0)
    assert calls[0] == 3
    calls[0] = 0
    with pytest.raises(TimeoutError, match="timed out"):
        runner.validate(big_nested, {"uniqueItems": True}, deadline=150.0)
    assert calls[0] == 3


def test_validate_depth_limit_and_recursion_error_propagate_out_of_combinators(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-7 item 4: depth-limit error and RecursionError inside allOf/anyOf/oneOf/not
    # must propagate like SchemaValidationLimitError, never count as a mismatch.
    inner = {"type": "string"}
    for _ in range(100):
        inner = {"allOf": [inner]}
    not_schema = {"not": inner}

    with pytest.raises(runner.SchemaValidationLimitError, match="schema recursion limit"):
        runner.validate("review", not_schema)
    for kw in ("allOf", "anyOf", "oneOf"):
        with pytest.raises(runner.SchemaValidationLimitError, match="schema recursion limit"):
            runner.validate("review", {kw: [inner]})

    # RecursionError inside a combinator also propagates rather than counting as non-match.
    deep_a = []
    cur = deep_a
    for _ in range(sys.getrecursionlimit() + 50):
        nxt = []
        cur.append(nxt)
        cur = nxt
    with pytest.raises(RecursionError):
        runner.validate(deep_a, {"not": {"const": deep_a}})

    # End-to-end Local consult refuses the nested 'not' schema before creating a run.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    schema_file = tmp_path / "nested-not.json"
    schema_file.write_text(json.dumps(not_schema))
    runs_dir = tmp_path / "runs-depth-not"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--schema", str(schema_file), "--timeout", "30", "--json"])
    assert code == 1
    err = capsys.readouterr().err
    assert "may not use 'not'" in err, err
    assert not runs_dir.exists() or not any(runs_dir.glob("*/meta.json"))


def test_scope_probe_returns_promptly_on_cancel_and_kills_process_group(tmp_path, monkeypatch):
    # Audit-7 item 7: probe_scope is cancel-aware while waiting and kills its process group promptly.
    import threading

    child_pid_file = tmp_path / "scope-probe-child.pid"
    script = (
        "import pathlib, subprocess, time\n"
        "p = subprocess.Popen(['sleep', '30'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid))\n"
        "time.sleep(30)\n"
    )
    monkeypatch.setattr(runner, "scope_prefix", lambda: ([sys.executable, "-c", script], dict(os.environ)))
    cancel_flag = [False]

    def trigger_cancel():
        wait_until = time.monotonic() + 5.0
        while (not child_pid_file.exists() or not child_pid_file.read_text().strip()) and time.monotonic() < wait_until:
            time.sleep(0.01)
        cancel_flag[0] = True

    t = threading.Thread(target=trigger_cancel, daemon=True)
    t.start()
    started = time.monotonic()
    with pytest.raises(RuntimeError, match="cancelled"):
        runner.probe_scope(
            timeout=30,
            deadline=time.monotonic() + 30,
            cancelled=lambda: cancel_flag[0],
        )
    elapsed = time.monotonic() - started
    t.join(timeout=2)
    assert elapsed < 2.0, f"scope probe took too long to cancel: {elapsed:.2f}s"
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())

    def pid_alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        if sys.platform.startswith("linux"):
            try:
                stat_text = Path(f"/proc/{pid}/stat").read_text()
                state = stat_text[stat_text.rfind(")") + 2:].split()[0]
                if state == "Z":
                    return False
            except (OSError, IndexError):
                return False
        return True

    deadline_dead = time.monotonic() + 2.0
    alive = True
    while time.monotonic() < deadline_dead:
        if not pid_alive(child_pid):
            alive = False
            break
        time.sleep(0.02)
    if alive:
        with contextlib.suppress(OSError):
            os.kill(child_pid, 9)
    assert not alive, f"scope probe child pid {child_pid} survived probe cancellation"


# --- Release-audit round-8 repair tests ---

def test_validate_canonical_equality_enum_precompute_colliding_keys_and_work_bound():
    # Audit-8 item 1: canonicalization replaces builtin JSON equality/hashing;
    # enum/const canonical forms are precomputed once per schema node; uniqueItems uses SHA-256 digests;
    # auditor's two shapes stay within budget or fail with SchemaValidationLimitError;
    # total work is bounded by a small multiple of (schema bytes + answer bytes).
    assert not hasattr(runner, "json_equal")
    assert not hasattr(runner, "json_key")

    # JSON Schema equality: 1 != True, 0 != False, 1 == 1.0, 0 == -0.0, 10**20 == 1e20.
    for val, target, equal in [
        (1, True, False), (0, False, False), (1, 1.0, True), (0, -0.0, True),
        (10**20, 1e20, True), ({"b": 1.0, "a": [0, True]}, {"a": [-0.0, True], "b": 1}, True),
        ({"a": 1}, {"a": True}, False),
    ]:
        for schema in ({"const": target}, {"enum": [target]}):
            if equal:
                runner.validate(val, schema)
            else:
                with pytest.raises(runner.SchemaMismatch):
                    runner.validate(val, schema)
        if equal:
            with pytest.raises(runner.SchemaMismatch, match="nonunique"):
                runner.validate([val, target], {"uniqueItems": True})
        else:
            runner.validate([val, target], {"uniqueItems": True})

    # Auditor shape 1: 45 records vs a 100-value enum of 50-field objects.
    enum_objs = [{f"f{j:02d}": (i if j == 49 else j) for j in range(50)} for i in range(100)]
    enum_schema = {"type": "array", "items": {"enum": enum_objs}}
    # Non-matching record fails on record 0 with SchemaMismatch within budget (no hidden dict comparisons).
    mismatch_records = [{f"f{j:02d}": (999 if j == 49 else j) for j in range(50)} for _ in range(45)]
    started = time.monotonic()
    with pytest.raises(runner.SchemaMismatch, match="not in enum"):
        runner.validate(mismatch_records, enum_schema)
    assert time.monotonic() - started < 2.0
    # 45 records matching the 100th entry exhausts the 200,000 work budget -> SchemaValidationLimitError.
    last_match_records = [dict(enum_objs[99]) for _ in range(45)]
    started = time.monotonic()
    with pytest.raises(runner.SchemaValidationLimitError, match="schema validation limit exceeded"):
        runner.validate(last_match_records, enum_schema)
    assert time.monotonic() - started < 2.0
    # 45 mismatching records inside anyOf (so every record tries all 100 enum values)
    # also hits SchemaValidationLimitError rather than doing uncharged dict-key comparisons.
    anyof_enum_schema = {"type": "array", "items": {"anyOf": [{"enum": enum_objs}, {"type": "object"}]}}
    started = time.monotonic()
    with pytest.raises(runner.SchemaValidationLimitError, match="schema validation limit exceeded"):
        runner.validate(mismatch_records, anyof_enum_schema)
    assert time.monotonic() - started < 2.0
    # First-entry matches reuse precomputed enum canonical forms and stay within budget.
    first_match_records = [dict(enum_objs[0]) for _ in range(45)]
    runner.validate(first_match_records, enum_schema)

    # Auditor shape 2: 1,000 integers whose old ("number", x) keys all collide in hash().
    m61 = (1 << 61) - 1
    colliding = [k * m61 for k in range(1, 1001)]
    assert len({hash(("number", x)) for x in colliding}) == 1
    started = time.monotonic()
    runner.validate(colliding, {"type": "array", "uniqueItems": True})
    assert time.monotonic() - started < 2.0
    with pytest.raises(runner.SchemaMismatch, match="nonunique"):
        runner.validate(colliding + [colliding[500]], {"type": "array", "uniqueItems": True})

    # Total work of a validation is bounded by a small multiple of (schema bytes + answer bytes).
    big_dict = {f"k{i:04d}": i for i in range(1500)}
    const_obj = {f"f{j:02d}": f"val-{j}" for j in range(50)}
    work_cases = [
        (colliding, {"type": "array", "uniqueItems": True}),
        (enum_objs[99], {"enum": enum_objs}),
        (dict(const_obj), {"const": const_obj}),
        (big_dict, {"anyOf": [{"required": [f"missing_{i}"]} for i in range(50)] + [{"type": "object"}]}),
        ({"paths": ["a.py"], "checks_run": ["pytest"], "summary": "ok", "blockers": []}, runner.RESULT_SCHEMA),
        ({"verdict": "PASS", "candidate": "a" * 40, "findings": [], "missing_evidence": [], "summary": "ok"},
         runner.AUDIT_SCHEMA),
    ]
    for answer, schema in work_cases:
        total_bytes = len(json.dumps(schema, separators=(",", ":")).encode()) + len(
            json.dumps(answer, separators=(",", ":")).encode()
        )
        runner.validate(answer, schema, max_visits=4 * total_bytes)


def test_validate_not_unsupported_keyword_is_error_not_success(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-8 item 2: unsupported keyword inside 'not' raises an error, never succeeds;
    # in a Local consult this yields unverified.
    schema = {"not": {"contains": {"type": "integer"}}}
    with pytest.raises(ValueError, match="unsupported schema keywords: contains") as exc_info:
        runner.validate([1], schema)
    assert not isinstance(exc_info.value, runner.SchemaMismatch)

    # Genuine mismatch inside 'not' still succeeds, and direct mismatch raises SchemaMismatch(ValueError).
    runner.validate([1], {"not": {"type": "string"}})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate([1], {"type": "string"})

    # End-to-end Local consult refuses {"not": {"contains": {"type": "integer"}}} before creating a run.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    schema_file = tmp_path / "not-contains.json"
    schema_file.write_text(json.dumps(schema))
    runs_dir = tmp_path / "runs-not-contains"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--schema", str(schema_file), "--timeout", "30", "--json"])
    assert code == 1
    err = capsys.readouterr().err
    assert "may not use 'not'" in err, err
    assert not runs_dir.exists() or not any(runs_dir.glob("*/meta.json"))


def _deep_list():
    head = []
    cur = head
    for _ in range(sys.getrecursionlimit() + 50):
        nxt = []
        cur.append(nxt)
        cur = nxt
    return head


def _deep_schema(depth):
    node = {"type": "string"}
    for _ in range(depth):
        node = {"allOf": [node]}
    return node


@pytest.mark.parametrize("combinator", ["allOf", "anyOf", "oneOf", "not"])
@pytest.mark.parametrize("case_name,make_case", [
    ("unsupported_keyword", lambda: ([1], {"contains": {"type": "integer"}}, ValueError, "unsupported schema keywords", {})),
    ("non_local_ref", lambda: (1, {"$ref": "https://example.invalid/s.json"}, ValueError, "only local schema references", {})),
    ("missing_ref", lambda: (1, {"$ref": "#/$defs/does_not_exist"}, ValueError, r"invalid \$ref", {})),
    ("non_object_schema", lambda: (1, 123, ValueError, "schema must be an object or boolean", {})),
    ("disallowed_pattern", lambda: ("abc", {"type": "string", "pattern": "^a+$"}, ValueError, "'pattern' is not allowed",
                                    {"allow_pattern": False})),
    ("invalid_enum", lambda: (1, {"enum": "not-a-list"}, ValueError, "invalid enum", {})),
    ("invalid_required", lambda: ({}, {"required": 123}, ValueError, "invalid required", {})),
    ("invalid_items", lambda: ([], {"items": [{"type": "integer"}]}, ValueError, "invalid items", {})),
    ("invalid_type", lambda: (1, {"type": "bogus"}, ValueError, "unsupported type", {})),
    ("visit_limit", lambda: (list(range(30)), {"type": "array", "items": {"type": "integer"}},
                             runner.SchemaValidationLimitError, "schema validation limit exceeded", {"max_visits": 15})),
    ("depth_limit", lambda: ("ok", _deep_schema(101), runner.SchemaValidationLimitError, "schema recursion limit", {})),
    ("recursion_error", lambda: (d := _deep_list(), {"const": d}, RecursionError, None, {})),
    ("deadline_expired", lambda: (1, {"type": "integer"}, TimeoutError, "timed out",
                                  {"deadline": time.monotonic() - 1.0})),
    ("cancelled", lambda: (1, {"type": "integer"}, RuntimeError, "cancelled", {"cancelled": lambda: True})),
    ("non_finite", lambda: (float("nan"), {"type": "number"}, ValueError, "non-finite", {})),
])
def test_validate_combinators_propagate_every_non_mismatch_error(combinator, case_name, make_case):
    # Audit-8 item 2: every non-mismatch error propagates out of allOf/anyOf/oneOf/not.
    val, subschema, exc_type, match, kwargs = make_case()
    wrapper = {combinator: subschema} if combinator == "not" else {combinator: [subschema]}
    with pytest.raises(exc_type, match=match) as exc_info:
        runner.validate(val, wrapper, **kwargs)
    assert not isinstance(exc_info.value, runner.SchemaMismatch), (combinator, case_name, exc_info.value)


def test_local_stub_git_sleeping_past_deadline_is_killed_and_publishes_unverified(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-8 item 3: every git subprocess started after a Local run begins is bounded by remaining
    # deadline and captured output, killed on expiry/cancel, and expiry publishes unverified promptly.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "local_sandbox", lambda *args, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    import shlex
    real_git = shutil.which("git")
    assert real_git
    trigger = tmp_path / "sleep-git.trigger"
    child_pid_file = tmp_path / "stub-git-child.pid"
    stub_dir = tmp_path / "stub-bin"
    stub_dir.mkdir()
    stub_git = stub_dir / "git"
    stub_git.write_text(
        "#!/bin/sh\n"
        f"if [ -e {shlex.quote(str(trigger))} ]; then\n"
        '  for arg in "$@"; do\n'
        '    case "$arg" in\n'
        "      diff|add|ls-files)\n"
        "        sleep 30 &\n"
        f'        printf "%s" "$!" > {shlex.quote(str(child_pid_file))}.tmp\n'
        f"        mv {shlex.quote(str(child_pid_file))}.tmp {shlex.quote(str(child_pid_file))}\n"
        "        exec sleep 30\n"
        "        ;;\n"
        "    esac\n"
        "  done\n"
        "fi\n"
        f'exec {shlex.quote(real_git)} "$@"\n'
    )
    stub_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")

    real_monotonic = time.monotonic
    clock_offset = [0.0]

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        (Path(cwd) / "keep.txt").write_text("edited\n")
        trigger.write_text("sleep\n")
        # Leave generous setup headroom (--timeout 30) so CPU load cannot expire the deadline
        # before _exec(), then leave 1.0 s for post-execute git patch capture to hang and expire.
        clock_offset[0] = max(0.0, (deadline - real_monotonic()) - 1.0)
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / "runs-stub-git-sleep"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    started = real_monotonic()
    with monkeypatch.context() as mp:
        mp.setattr(runner.time, "monotonic", lambda: real_monotonic() + clock_offset[0])
        code = runner.main(["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "30.0", "--json"])
    elapsed = real_monotonic() - started
    assert elapsed < 5.0, f"runner waited too long on sleeping git: {elapsed:.2f}s"
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert out["result"] is None and not (run_dir / "result.json").exists()
    assert not (run_dir / "result.patch").exists()

    # The stub git's child process must have been killed with its process group.
    assert child_pid_file.exists()
    child_pid = int(child_pid_file.read_text().strip())

    def pid_alive(pid):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        if sys.platform.startswith("linux"):
            try:
                stat_text = Path(f"/proc/{pid}/stat").read_text()
                if stat_text[stat_text.rfind(")") + 2:].split()[0] == "Z":
                    return False
            except (OSError, IndexError):
                return False
        return True

    deadline_dead = time.monotonic() + 2.0
    while time.monotonic() < deadline_dead and pid_alive(child_pid):
        time.sleep(0.02)
    if pid_alive(child_pid):
        with contextlib.suppress(OSError):
            os.kill(child_pid, 9)
        pytest.fail(f"stub git child pid {child_pid} survived deadline kill")

    # Bounded captured output and cancellation on _run_bounded_command.
    with pytest.raises(ValueError, match="output exceeded"):
        runner._run_bounded_command(
            [sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'x' * 65536)"],
            deadline=time.monotonic() + 10, max_stdout=4096, label="git",
        )
    cancel_flag = [False]
    import threading
    t = threading.Timer(0.15, lambda: cancel_flag.__setitem__(0, True))
    t.start()
    try:
        t0 = time.monotonic()
        with pytest.raises(RuntimeError, match="cancelled"):
            runner._run_bounded_command(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                deadline=time.monotonic() + 30, cancelled=lambda: cancel_flag[0], label="git",
            )
        assert time.monotonic() - t0 < 2.0
    finally:
        t.cancel()


@pytest.mark.parametrize("lane", ["ask", "local"])
@pytest.mark.parametrize("expire_during", ["sandbox_setup", "profile_snapshot"])
def test_local_setup_returning_after_deadline_skips_profile_snapshot_and_execute(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, capsys, lane, expire_during
):
    # Audit-8 item 4: deadline is checked immediately before initial profile_snapshot() and before execute();
    # setup returning after deadline performs neither profile_snapshot nor execute and publishes unverified.
    import datetime as dt

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    clock = [10000.0]
    monkeypatch.setattr(runner.time, "monotonic", lambda: clock[0])

    def slow_sandbox(*args, **kwargs):
        if expire_during == "sandbox_setup":
            clock[0] += 20.0  # cross 10s deadline right before returning from setup
        return ["bwrap", "--unshare-net", "--ro-bind", "/", "/"]

    monkeypatch.setattr(runner, "local_sandbox", slow_sandbox)
    monkeypatch.setattr(runner, "probe_scope", lambda **kw: None)

    snap_calls = [0]
    def counting_snapshot():
        snap_calls[0] += 1
        if expire_during == "profile_snapshot":
            clock[0] += 20.0  # cross 10s deadline during initial profile_snapshot
        return {"local_profile_inputs": {"config.yml": "clean"}}

    exec_calls = [0]
    def forbidden_execute(*args, **kwargs):
        exec_calls[0] += 1
        return 0, None

    monkeypatch.setattr(runner, "profile_snapshot", counting_snapshot)
    monkeypatch.setattr(runner, "execute", forbidden_execute)

    runs_dir = tmp_path / f"runs-setup-late-{lane}-{expire_during}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    argv = (
        ["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10", "--json"]
        if lane == "ask"
        else ["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10", "--json"]
    )
    code = runner.main(argv)
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert exec_calls[0] == 0, "execute() must not start after deadline"
    if expire_during == "sandbox_setup":
        assert snap_calls[0] == 0, f"profile_snapshot() must not run after late setup (got {snap_calls[0]})"
        assert "profile_snapshot_before" not in meta
    else:
        assert snap_calls[0] == 1, f"post-run profile_snapshot() must not run after late snapshot (got {snap_calls[0]})"
        assert "profile_snapshot_after" not in meta
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert dt.datetime.fromisoformat(meta["decided_at"]) > dt.datetime.fromisoformat(meta["deadline_at"])
    assert out["result"] is None and not (run_dir / "result.json").exists()


def test_local_result_cleanup_crossing_deadline_redecides_unverified_after_cleanup(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-8 item 5: result.json cleanup for a discarding state happens before the final decision;
    # if cleanup crosses the deadline, the runner re-decides -> unverified with decided_at after cleanup
    # and no filesystem work between the final decision and the receipt write.
    import datetime as dt

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    model = "test-local"
    payload = {"paths": ["a.py"], "checks_run": [], "summary": "timed-out answer", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-clean-late"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    clock = [11000.0]
    trace = []

    def traced_monotonic():
        trace.append(("monotonic", clock[0]))
        return clock[0]

    real_unlink = runner.DirPath.unlink
    def slow_result_unlink(self):
        real_unlink(self)
        if self.name == "result.json":
            clock[0] = 11015.0  # cross the 10s deadline (11010.0) during result.json cleanup
            trace.append(("unlink_result", clock[0]))

    real_atomic_json = runner.atomic_json
    def traced_atomic_json(path, value):
        if str(path).endswith("meta.json") and isinstance(value, dict) and value.get("state") != "running":
            trace.append(("atomic_terminal_meta", clock[0]))
        return real_atomic_json(path, value)

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-clean-late.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        clock[0] = 11008.0  # on time before cleanup (deadline is 11010.0)
        return runner.LOCAL_OMP_TIMEOUT_EXIT, None

    monkeypatch.setattr(runner.time, "monotonic", traced_monotonic)
    monkeypatch.setattr(runner.DirPath, "unlink", slow_result_unlink)
    monkeypatch.setattr(runner, "atomic_json", traced_atomic_json)
    monkeypatch.setattr(runner, "execute", _exec)

    runs_dir = tmp_path / "runs-cleanup-late"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "10", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["error"] == "run deadline exceeded; consistency not checked"
    assert out["result"] is None and not (run_dir / "result.json").exists()
    started_at = dt.datetime.fromisoformat(meta["started_at"])
    decided_at = dt.datetime.fromisoformat(meta["decided_at"])
    deadline_at = dt.datetime.fromisoformat(meta["deadline_at"])
    assert decided_at > deadline_at
    assert (decided_at - started_at).total_seconds() >= 15.0
    # Unlink happened strictly before the final monotonic decision and terminal receipt write.
    unlink_idx = next(i for i, (ev, _) in enumerate(trace) if ev == "unlink_result")
    term_idx = next(i for i, (ev, _) in enumerate(trace) if ev == "atomic_terminal_meta")
    assert unlink_idx < term_idx
    assert trace[term_idx - 1] == ("monotonic", 11015.0), trace[unlink_idx:term_idx + 1]


# --- Release-audit round-9 repair tests ---

def _start_tcp_server(handler):
    """Start a localhost TCP server on an ephemeral port in a daemon thread; return (port, close_fn)."""
    import socket as _socket
    import threading as _threading

    srv = _socket.socket(_socket.AF_INET, _socket.SOCK_STREAM)
    srv.setsockopt(_socket.SOL_SOCKET, _socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    stop_ev = _threading.Event()
    conns = []

    def serve():
        srv.settimeout(0.2)
        while not stop_ev.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            conns.append(conn)
            _threading.Thread(target=handler, args=(conn, stop_ev), daemon=True).start()

    thread = _threading.Thread(target=serve, daemon=True)
    thread.start()

    def close():
        stop_ev.set()
        with contextlib.suppress(OSError):
            srv.close()
        for c in list(conns):
            with contextlib.suppress(OSError):
                c.close()
        thread.join(timeout=2.0)

    return port, close


def _write_local_profile(home, endpoint, model="test-local"):
    agent_dir = home / ".omp/profiles/local/agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "models.yml").write_text(
        "providers:\n"
        "  vllm:\n"
        f"    baseUrl: {endpoint}\n"
        "    models:\n"
        f"      - id: {model}\n"
    )
    (agent_dir / "config.yml").write_text(f"modelRoles:\n  default: vllm/{model}:medium\n")


def _index_entries_for(runs_dir, run_id):
    idx = runs_dir / "index.jsonl"
    assert idx.is_file()
    return [json.loads(line) for line in idx.read_text().splitlines()
            if line.strip() and json.loads(line).get("run") == run_id]


def test_local_schema_subset_accepts_council_and_refuses_disallowed_keywords_and_forms(environment, tmp_path):
    # Audit-9 B: Local pool refuses any --schema outside the subset before run creation naming the keyword,
    # accepts all council schemas and RESULT_SCHEMA, and leaves cloud lanes unchanged.
    assert not hasattr(runner, "schema_uses_pattern")

    for schema in (*council_schemas(), runner.RESULT_SCHEMA):
        runner.validate_local_schema(schema)

    # Full allowed subset passes validate_local_schema and validate.
    full_subset = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "title": "All subset keywords",
        "description": "Covers every allowed keyword for Local",
        "type": "object",
        "required": ["n", "s", "tags", "tag"],
        "additionalProperties": {"type": ["string", "null"]},
        "properties": {
            "n": {"type": "number", "minimum": 0, "maximum": 10},
            "s": {"type": "string", "minLength": 1, "maxLength": 20},
            "tags": {"type": "array", "minItems": 0, "maxItems": 5, "items": {"type": "string"}},
            "tag": {"type": ["string", "number", "boolean", "null"], "enum": ["a", 1, 2.5, True, False, None]},
        },
    }
    runner.validate_local_schema(full_subset)
    runner.validate({"n": 5, "s": "ok", "tags": ["x"], "tag": None, "extra": "y"}, full_subset)

    # Disallowed keywords are refused naming the keyword.
    disallowed_cases = [
        ({"type": "string", "pattern": "^a+$"}, "pattern"),
        ({"$ref": "#/$defs/x"}, "$ref"),
        ({"$defs": {"x": {"type": "string"}}}, "$defs"),
        ({"definitions": {"x": {"type": "string"}}}, "definitions"),
        ({"anyOf": [{"type": "string"}]}, "anyOf"),
        ({"oneOf": [{"type": "string"}]}, "oneOf"),
        ({"allOf": [{"type": "string"}]}, "allOf"),
        ({"not": {"type": "string"}}, "not"),
        ({"const": "x"}, "const"),
        ({"type": "array", "uniqueItems": True}, "uniqueItems"),
        ({"type": "number", "multipleOf": 0.5}, "multipleOf"),
        ({"type": "number", "exclusiveMinimum": 0}, "exclusiveMinimum"),
        ({"type": "number", "exclusiveMaximum": 10}, "exclusiveMaximum"),
        ({"type": "object", "minProperties": 1}, "minProperties"),
        ({"type": "object", "maxProperties": 2}, "maxProperties"),
        ({"type": "string", "examples": ["a"]}, "examples"),
        ({"type": "string", "default": "a"}, "default"),
        ({"type": "string", "$id": "https://example.invalid/s"}, "$id"),
        ({"type": "string", "$comment": "note"}, "$comment"),
        ({"type": "array", "contains": {"type": "string"}}, "contains"),
        ({"type": "object", "additionalProperties": {"type": "string", "pattern": "^x$"}}, "pattern"),
    ]
    for bad, kw in disallowed_cases:
        with pytest.raises(ValueError, match=re.escape(repr(kw))):
            runner.validate_local_schema(bad)

    # Disallowed shapes of allowed keywords are refused too.
    for bad, match in [
        ({"enum": [{"a": 1}]}, "enum"),
        ({"enum": [[1, 2]]}, "enum"),
        ({"type": "array", "items": [{"type": "string"}]}, "items"),
        ({"type": []}, "type"),
        ({"type": "date"}, "type"),
        ({"additionalProperties": 123}, "additionalProperties"),
        ({"minimum": True}, "minimum"),
        ({"minLength": -1}, "minLength"),
        ({"maxItems": True}, "maxItems"),
        ({"description": 42}, "description"),
    ]:
        with pytest.raises(ValueError, match=match):
            runner.validate_local_schema(bad)

    # CLI refuses disallowed keyword before creating any run directory.
    env, _ = environment
    work = tmp_path / "work"
    work.mkdir()
    brief = work / "brief.md"
    brief.write_text("brief")
    bad_file = work / "bad.json"
    bad_file.write_text(json.dumps({"type": "object", "properties": {"a": {"anyOf": [{"type": "string"}]}}}))
    runs = tmp_path / "runs-subset-refuse"
    proc = subprocess.run([sys.executable, str(RUN), "ask", "--model", "local", "--repo", str(work),
                           "--brief", str(brief), "--schema", str(bad_file), "--wait", "0"],
                          env=dict(env, AGENT_RUN_HOME=str(runs)), capture_output=True, text=True, timeout=30)
    assert proc.returncode == 1 and "'anyOf'" in proc.stderr, proc.stderr
    assert not runs.exists() or not any(runs.glob("*/meta.json"))

    # Cloud lanes keep the full validator unchanged (e.g., ask --model opus accepts pattern/anyOf/multipleOf).
    cloud_schema = work / "cloud.json"
    cloud_schema.write_text(json.dumps({
        "type": "object", "additionalProperties": False, "required": ["x"],
        "properties": {"x": {"anyOf": [{"type": "string", "pattern": "^ok$"}, {"type": "number", "multipleOf": 0.1}]}},
    }))
    p_cloud = invoke(environment, "ask", "--model", "opus", "--brief", brief, "--schema", cloud_schema, "--ignore-quota")
    assert "may not use" not in p_cloud.stderr, p_cloud.stderr


def test_validator_subset_and_cloud_correctness():
    # Audit-9 C / Audit-12 1: type: integer accepts finite zero-fraction floats and rejects booleans;
    # exact numeric bounds using exact binary float values Fraction(x); empty combinators are schema
    # errors; $ref leading-zero array tokens are schema errors; multipleOf exact via Fraction(x).

    # 1. type: integer
    for ok_int in (0, 1, -5, 1.0, 0.0, -0.0, 1e20):
        runner.validate(ok_int, {"type": "integer"})
    for bad_int in (True, False, 1.5, -0.1, "1", None):
        with pytest.raises(runner.SchemaMismatch):
            runner.validate(bad_int, {"type": "integer"})
    for non_finite in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError, match="non-finite") as ei:
            runner.validate(non_finite, {"not": {"type": "integer"}})
        assert not isinstance(ei.value, runner.SchemaMismatch)

    # 2. Exact numeric comparisons (int vs exact binary value of float)
    exact_1e23 = int(1e23)  # 99999999999999991611392 < 10**23
    runner.validate(exact_1e23, {"minimum": 1e23, "maximum": 1e23})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(10**23, {"maximum": 1e23})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(exact_1e23 + 1, {"maximum": 1e23})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(exact_1e23 - 1, {"minimum": 1e23})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(exact_1e23, {"exclusiveMaximum": 1e23})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(exact_1e23, {"exclusiveMinimum": 1e23})
    runner.validate(10**20, {"minimum": 1e20, "maximum": 1e20})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(10**20 + 1, {"maximum": 1e20})
    runner.validate(2**53 + 1, {"exclusiveMinimum": float(2**53)})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(2**53 + 1, {"maximum": float(2**53)})
    runner.validate(10**500, {"minimum": 1.0})
    runner.validate(1.0, {"minimum": 1, "maximum": 1})

    # 3. Empty anyOf / oneOf / allOf is a schema error (not SchemaMismatch), propagates out of not.
    for kw in ("anyOf", "oneOf", "allOf"):
        with pytest.raises(ValueError, match=f"invalid {kw}") as ei:
            runner.validate(1, {kw: []})
        assert not isinstance(ei.value, runner.SchemaMismatch)
        with pytest.raises(ValueError, match=f"invalid {kw}") as ei2:
            runner.validate(1, {"not": {kw: []}})
        assert not isinstance(ei2.value, runner.SchemaMismatch)

    # 4. $ref array tokens with leading zeros are schema errors; valid indices & dict keys work.
    ref_schema = {"anyOf": [{"type": "integer"}, {"type": "string"}]}
    runner.validate(1, {"$ref": "#/anyOf/0", **ref_schema})
    runner.validate("hi", {"$ref": "#/anyOf/1", **ref_schema})
    runner.validate(1, {"$defs": {"00": {"type": "integer"}}, "$ref": "#/$defs/00"})
    for bad_ref in ("#/anyOf/00", "#/anyOf/01"):
        with pytest.raises(ValueError, match=r"invalid \$ref") as ei:
            runner.validate(1, {"$ref": bad_ref, **ref_schema})
        assert not isinstance(ei.value, runner.SchemaMismatch)
        with pytest.raises(ValueError, match=r"invalid \$ref") as ei2:
            runner.validate(1, {"not": {"$ref": bad_ref}, **ref_schema})
        assert not isinstance(ei2.value, runner.SchemaMismatch)

    # 5. multipleOf exact via Fraction(x) (exact binary float values)
    for val, mult in [(0.75, 0.25), (0.5, 0.125), (0.0, 0.1), (-0.75, 0.25), (1.0, 1),
                      (10**20, 2), (1e20, 10), (2.0**500, 2.0**-500)]:
        runner.validate(val, {"type": "number", "multipleOf": mult})
    for val, mult in [(0.3, 0.1), (0.30000000005, 0.1), (10**20 + 1, 2), (1.5, 1),
                      (0.1 + 0.1 + 0.1000000001, 0.1)]:
        with pytest.raises(runner.SchemaMismatch, match="multipleOf"):
            runner.validate(val, {"type": "number", "multipleOf": mult})


def test_local_models_probe_timeout_is_failed_unless_deadline_passed(
    tmp_path, repo, environment, monkeypatch, capsys
):
    # Audit-9 D: /models probe timing out before OMP starts is state 'failed' with error
    # "Local model endpoint did not answer", not 'timeout', unless the run deadline has passed.
    def stall_handler(conn, stop_ev):
        try:
            conn.settimeout(2.0)
            with contextlib.suppress(OSError):
                conn.recv(4096)
            stop_ev.wait(10.0)
        finally:
            with contextlib.suppress(OSError):
                conn.close()

    port, close_srv = _start_tcp_server(stall_handler)
    try:
        env, brief = environment
        for key, value in env.items():
            monkeypatch.setenv(key, value)
        home = tmp_path / "home"
        _write_local_profile(home, f"http://127.0.0.1:{port}/v1")
        monkeypatch.setenv("HOME", str(home))
        caller = tmp_path / "caller"
        caller.mkdir()

        # Case 1: probe hits its own cap while run deadline is far away -> failed (not timeout).
        monkeypatch.setattr(runner, "LOCAL_MODELS_PROBE_TIMEOUT", 0.25)
        token = runner._LOCAL_DEADLINE.set(time.monotonic() + 30.0)
        try:
            with pytest.raises(RuntimeError, match="^Local model endpoint did not answer$") as ei:
                runner.local_configuration()
            assert not isinstance(ei.value, TimeoutError)
        finally:
            runner._LOCAL_DEADLINE.reset(token)

        for lane, argv_extra in [
            ("ask", ["ask", "--model", "local", "--repo", str(caller)]),
            ("local", ["local", "--repo", str(repo)]),
        ]:
            runs_dir = tmp_path / f"runs-models-fail-{lane}"
            monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
            capsys.readouterr()
            code = runner.main([*argv_extra, "--brief", str(brief), "--timeout", "30", "--json"])
            assert code == 1
            out = json.loads(capsys.readouterr().out)
            run_dir = next(runs_dir.glob("*/meta.json")).parent
            meta = json.loads((run_dir / "meta.json").read_text())
            assert meta["state"] == "failed" and out["meta"]["state"] == "failed", meta
            assert meta["error"] == "Local model endpoint did not answer"
            assert out["result"] is None and not (run_dir / "result.json").exists()

        # Case 2: run deadline itself passes during the /models probe -> unverified (late).
        monkeypatch.setattr(runner, "LOCAL_MODELS_PROBE_TIMEOUT", 2.0)
        runs_late = tmp_path / "runs-models-late"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs_late))
        capsys.readouterr()
        code = runner.main(["ask", "--model", "local", "--repo", str(caller),
                            "--brief", str(brief), "--timeout", "0.25", "--json"])
        assert code == 1
        out = json.loads(capsys.readouterr().out)
        run_dir = next(runs_late.glob("*/meta.json")).parent
        meta = json.loads((run_dir / "meta.json").read_text())
        assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
        assert meta["error"] == "run deadline exceeded; consistency not checked"
        assert out["result"] is None and not (run_dir / "result.json").exists()
    finally:
        close_srv()


# --- Release-audit round-10 repair tests ---

@pytest.mark.parametrize("omp_exit", [0, runner.LOCAL_OMP_TIMEOUT_EXIT])
def test_local_ontime_verifier_timeout_error_is_unverified_never_timeout(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, omp_exit
):
    # Audit-10: a TimeoutError raised by any host step before the deadline (e.g. a verifier read)
    # is unverified with the error recorded, never timeout; timeout for Local requires clean OMP --max-time.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(json.dumps({"type": "session", "id": "s-ver-to"}) + "\n")
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-ver-to.jsonl", "file", b"{}\n"),
            (".export-complete", "fifo", b""),
        ])
        return omp_exit, None

    def verifier_timeout(*args, **kwargs):
        raise TimeoutError("verifier read stalled on host")

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner, "jsonl", verifier_timeout)
    runs_dir = tmp_path / f"runs-ver-to-{omp_exit}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "30", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["error"] == "verifier read stalled on host"
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()


def test_validate_lazy_diagnostic_paths_zero_constructions_on_valid_answer(monkeypatch):
    # Audit-10: diagnostic paths are built lazily only when raising an error, not per element.
    calls = []
    real_fmt = runner._format_schema_path

    def spy_fmt(root_path, parts):
        res = real_fmt(root_path, parts)
        calls.append(res)
        return res

    monkeypatch.setattr(runner, "_format_schema_path", spy_fmt)
    long_key = "k" * 200
    valid_answer = {long_key: list(range(1000))}
    schema = {
        "type": "object",
        "required": [long_key],
        "additionalProperties": False,
        "properties": {long_key: {"type": "array", "items": {"type": "integer"}}},
    }
    runner.validate(valid_answer, schema)
    assert calls == [], f"expected 0 path constructions on valid answer, got {len(calls)}"

    # Even with a combinator whose first branch mismatches every element, no paths are built.
    comb_schema = {
        "type": "object",
        "properties": {
            long_key: {"type": "array", "items": {"anyOf": [{"type": "string"}, {"type": "integer"}]}},
        },
    }
    runner.validate(valid_answer, comb_schema)
    assert calls == [], f"expected 0 path constructions with combinator on valid answer, got {len(calls)}"

    # On an actual mismatch, exactly one diagnostic path is built with the full element path.
    invalid_answer = {long_key: list(range(999)) + ["bad"]}
    with pytest.raises(runner.SchemaMismatch, match=re.escape(f"$.{long_key}[999]: expected integer")):
        runner.validate(invalid_answer, schema)
    assert calls == [f"$.{long_key}[999]"], calls


# --- Release-audit round-11 cut tests ---

def test_decoded_answer_validated_stored_and_printed_consistently(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Watchdog and exact-decimal helpers are removed.
    for gone in ("_LocalWatchdog", "LOCAL_FINALIZE_GRACE", "LOCAL_FINALIZE_LOCK_TIMEOUT",
                 "_LOCAL_WATCHDOG", "_REAL_MONOTONIC", "exact_json", "_finite_decimal",
                 "_dumps_exact_json", "_to_exact_decimal", "_canonical_decimal"):
        assert not hasattr(runner, gone), f"{gone} should be deleted"

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    # Schema enum of 1.0000000000000001 decodes to 1.0: shown to the model as 1.0 and enforced as 1.0.
    schema_text = (
        '{"type":"object","required":["x"],"additionalProperties":false,'
        '"properties":{"x":{"type":"integer","minimum":1,"maximum":1,"enum":[1.0000000000000001]}}}'
    )
    schema_file = tmp_path / "schema-decoded.json"
    schema_file.write_text(schema_text)
    raw_answer = '{"x": 1.0000000000000001}'

    # Local consult: answer validated == answer stored == answer printed == show result; schema shown as decoded.
    msg = {
        "role": "assistant", "provider": "vllm", "model": "test-local", "stopReason": "stop",
        "content": [{"type": "text", "text": raw_answer}],
    }
    tr = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": msg}),
    ]) + "\n").encode()
    ev = "\n".join([
        json.dumps({"type": "session", "id": "s-dec-round11"}),
        json.dumps({"type": "message_end", "message": msg}),
    ]) + "\n"

    def _exec_local(command, cwd, run, meta, deadline, interrupted, **kw):
        meta["sandbox_argv"] = list(command)
        rp = Path(str(run))
        (rp / "events.jsonl").write_text(ev)
        (rp / "stderr.log").write_text("")
        _tar(rp / "child-export.tar", [
            ("sessions/2026_s-dec-round11.jsonl", "file", tr),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec_local)
    runs_local = tmp_path / "runs-decoded-local"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_local))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--schema", str(schema_file), "--timeout", "30", "--json"])
    assert code == 0
    out_text = capsys.readouterr().out
    out = json.loads(out_text)
    run_dir = next(runs_local.glob("*/meta.json")).parent
    assert out["meta"]["state"] == "ok" and out["result"] == {"x": 1.0}
    assert "1.0000000000000001" not in out_text
    stored_text = (run_dir / "result.json").read_text()
    assert "1.0000000000000001" not in stored_text and json.loads(stored_text) == {"x": 1.0}
    prompt_text = (run_dir / "prompt.md").read_text()
    schema_saved = (run_dir / "schema.json").read_text()
    assert "1.0000000000000001" not in prompt_text and "[1.0]" in prompt_text
    assert "1.0000000000000001" not in schema_saved and json.loads(schema_saved)["properties"]["x"]["enum"] == [1.0]

    capsys.readouterr()
    assert runner.main(["show", out["meta"]["run"], "--json"]) == 0
    shown_text = capsys.readouterr().out
    assert "1.0000000000000001" not in shown_text and json.loads(shown_text)["result"] == {"x": 1.0}

    # Cloud Codex (ask --model sol): re-serializes decoded answer into result.json and shows decoded schema.
    def _exec_cloud(command, cwd, run, meta, deadline, interrupted, **kw):
        rp = Path(str(run))
        (rp / "child/result.json").write_text(raw_answer)
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec_cloud)
    monkeypatch.setattr(runner, "verify_codex", lambda run, meta: {
        "model_ok": True, "effort_ok": True, "sandbox_ok": True,
        "spawned_subagents": 0, "mcp_calls": 0, "issues": [],
    })
    runs_cloud = tmp_path / "runs-decoded-cloud"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_cloud))
    capsys.readouterr()
    code_c = runner.main(["ask", "--model", "sol", "--repo", str(caller), "--brief", str(brief),
                          "--schema", str(schema_file), "--ignore-quota", "--timeout", "30", "--json"])
    assert code_c == 0
    out_c_text = capsys.readouterr().out
    out_c = json.loads(out_c_text)
    run_c = next(runs_cloud.glob("*/meta.json")).parent
    assert out_c["meta"]["state"] == "ok" and out_c["result"] == {"x": 1.0}
    assert "1.0000000000000001" not in (run_c / "result.json").read_text()
    assert json.loads((run_c / "result.json").read_text()) == {"x": 1.0}
    assert "1.0000000000000001" not in (run_c / "schema.json").read_text()

    # Claude and Agy verifiers also store re-serialized decoded values, never raw float literals.
    for kind in ("claude", "agy"):
        vdir = tmp_path / f"verify-decoded-{kind}"
        vdir.mkdir()
        if kind == "claude":
            (vdir / "events.jsonl").write_text(
                '{"type":"result","is_error":false,"session_id":"abc","structured_output":{"x":1.0000000000000001}}'
            )
            with runner.pin_directory(vdir) as pinned:
                runner.verify_claude(pinned, {"model": "claude-opus-5-5", "effort": "high", "child": {}}, caller)
        else:
            (vdir / "events.jsonl").write_text(
                '{"status":"SUCCESS","conversation_id":"00000000-0000-0000-0000-000000000000","structured_output":{"x":1.0000000000000001}}'
            )
            with runner.pin_directory(vdir) as pinned:
                runner.verify_agy(pinned, {"lane": "ask", "model": "gemini-4-neon-high", "child": {}})
        raw_saved = (vdir / "result.json").read_text()
        assert "1.0000000000000001" not in raw_saved and json.loads(raw_saved) == {"x": 1.0}


@pytest.mark.parametrize("state", ["unverified", "failed", "timeout", "cancelled", "abandoned", "running"])
def test_readers_hide_answer_for_non_ok_non_blockers_states(tmp_path, monkeypatch, capsys, state):
    runs_dir = tmp_path / f"runs-hide-{state}"
    run_id = f"20261206-hide-{state}"
    run_dir = runs_dir / run_id
    run_dir.mkdir(parents=True)
    meta = {
        "schema_version": 1, "run": run_id, "lane": "ask", "model": "test-local", "effort": "medium",
        "pool": "local", "state": state, "host": "test",
        "started_at": runner.now(), "ended_at": None if state == "running" else runner.now(),
        "verification": runner.blank_verification(),
    }
    answer = {"summary": "untrusted secret answer", "blockers": ["untrusted blocker"]}
    runner.atomic_json(run_dir / "meta.json", meta)
    runner.atomic_json(run_dir / "result.json", answer)
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))

    # Direct print_result (JSON and human) exposes no answer even when passed a result dict.
    capsys.readouterr()
    runner.print_result(run_dir, meta, answer, as_json=True)
    assert json.loads(capsys.readouterr().out)["result"] is None
    runner.print_result(run_dir, meta, answer, as_json=False)
    human_pr = capsys.readouterr().out
    assert "untrusted secret answer" not in human_pr
    assert "untrusted blocker" not in human_pr
    assert "result:" not in human_pr

    # CLI show (JSON and human) exposes no answer even with result.json on disk.
    with contextlib.ExitStack() as stack:
        if state == "running":
            lock = stack.enter_context(runner.open_lock(run_dir / "runner.lock"))
            runner.fcntl.flock(lock, runner.fcntl.LOCK_EX)
        capsys.readouterr()
        assert runner.main(["show", run_id, "--json"]) == 0
        shown_json = json.loads(capsys.readouterr().out)
        assert shown_json["meta"]["state"] == state
        assert shown_json["result"] is None

        assert runner.main(["show", run_id]) == 0
        shown_human = capsys.readouterr().out
        assert "untrusted secret answer" not in shown_human
        assert "untrusted blocker" not in shown_human
        assert "result:" not in shown_human

    # Positive control: ok and blockers states still expose the answer.
    for ok_state in ("ok", "blockers"):
        meta_ok = dict(meta, state=ok_state, ended_at=runner.now())
        runner.atomic_json(run_dir / "meta.json", meta_ok)
        capsys.readouterr()
        assert runner.main(["show", run_id, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["result"] == answer


@pytest.mark.parametrize("mode", ["timeout_error", "not_captured"])
def test_local_worker_patch_capture_timeout_or_missing_is_unverified(
    tmp_path, repo, environment, monkeypatch, capsys, mode
):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "local_sandbox", lambda *a, **kw: ["bwrap", "--unshare-net", "--ro-bind", "/", "/"])

    payload = {"paths": ["keep.txt"], "checks_run": [], "summary": "edited", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": "test-local", "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    sid = f"s-patch-{mode.replace('_', '-')}"
    events_text = "\n".join([
        json.dumps({"type": "session", "id": sid}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kw):
        meta["sandbox_argv"] = list(command)
        (Path(str(cwd)) / "keep.txt").write_text("worker edit\n")
        rp = Path(str(run))
        (rp / "events.jsonl").write_text(events_text)
        (rp / "stderr.log").write_text("")
        sess = rp / "child/sessions"
        sess.mkdir(parents=True, exist_ok=True)
        (sess / f"2026_{sid}.jsonl").write_bytes(transcript_bytes)
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    if mode == "timeout_error":
        def fail_timeout(*args, **kwargs):
            raise TimeoutError("git diff stalled before deadline")
        monkeypatch.setattr(runner, "capture_patch", fail_timeout)
    else:
        monkeypatch.setattr(runner, "capture_worker_patch", lambda *a, **kw: None)

    runs_dir = tmp_path / f"runs-patch-{mode}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["local", "--repo", str(repo), "--brief", str(brief), "--timeout", "30", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["verification"]["model_ok"] is True and meta["verification"]["effort_ok"] is True
    assert meta["verification"]["sandbox_ok"] is True
    assert not meta.get("patch_captured")
    assert any("patch capture failed:" in i for i in meta["verification"]["issues"]), meta["verification"]["issues"]
    if mode == "timeout_error":
        assert meta.get("patch_error") == "git diff stalled before deadline"
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()


def test_finalizer_cleanup_exception_before_decision_writes_unverified(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    payload = {"paths": [], "checks_run": [], "summary": "clean answer", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": "test-local", "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-cleanup-exc"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    run_fds = set()

    def _exec(command, cwd, run, meta, deadline, interrupted, **kw):
        meta["sandbox_argv"] = list(command)
        run_fds.add(run.fd)
        rp = Path(str(run))
        (rp / "events.jsonl").write_text(events_text)
        (rp / "stderr.log").write_text("")
        _tar(rp / "child-export.tar", [
            ("sessions/2026_s-cleanup-exc.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    real_listdir = runner.os.listdir

    def failing_listdir(path="."):
        if isinstance(path, int) and path in run_fds:
            raise OSError("simulated listdir failure in finalizer")
        return real_listdir(path)

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner.os, "listdir", failing_listdir)

    runs_dir = tmp_path / "runs-cleanup-exc"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "30", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["verification"]["model_ok"] is True and meta["verification"]["effort_ok"] is True
    assert meta["verification"]["sandbox_ok"] is True
    assert meta["decided_at"] is not None and meta["ended_at"] == meta["decided_at"]
    assert any("finalization cleanup:" in i and "simulated listdir failure in finalizer" in i
               for i in meta["verification"]["issues"]), meta["verification"]["issues"]
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()
    entries = _index_entries_for(runs_dir, meta["run"])
    assert [e["state"] for e in entries] == ["running", "unverified"], entries


def test_validate_exact_binary_float_bounds_enum_const_and_multiple_of():
    # Audit-12 item 1: decoded floats convert with Fraction(x) (exact binary value), never Fraction(str(x)).
    answer = json.loads("1.0000000000000001e18")
    target = 1000000000000000100
    exact = 1000000000000000128
    assert int(answer) == exact and str(answer) == "1.0000000000000001e+18"

    with pytest.raises(runner.SchemaMismatch, match="maximum"):
        runner.validate(answer, {"type": "number", "maximum": target})
    with pytest.raises(runner.SchemaMismatch, match="not in enum"):
        runner.validate(answer, {"type": "number", "enum": [target]})
    with pytest.raises(runner.SchemaMismatch, match="const mismatch"):
        runner.validate(answer, {"type": "number", "const": target})
    with pytest.raises(runner.SchemaMismatch, match="multipleOf"):
        runner.validate(answer, {"type": "number", "multipleOf": 100})
    with pytest.raises(runner.SchemaMismatch):
        runner.validate(answer, {"type": "number", "maximum": target, "enum": [target]})

    # Exact binary value matches bounds, enum, const, multipleOf, and uniqueItems.
    runner.validate(answer, {"type": "number", "minimum": exact, "maximum": exact,
                             "enum": [exact], "const": exact, "multipleOf": 128})
    runner.validate([answer, target], {"type": "array", "uniqueItems": True})
    with pytest.raises(runner.SchemaMismatch, match="nonunique"):
        runner.validate([answer, exact], {"type": "array", "uniqueItems": True})


def test_finalizer_cleanup_unlink_error_writes_unverified(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-12 item 2: any exception while unlinking Local temp artifacts (e.g. input-0.tar)
    # is recorded as "finalization cleanup: ..." and produces state "unverified".
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    (caller / "hello.txt").write_text("hi\n")
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    payload = {"paths": [], "checks_run": [], "summary": "clean answer", "blockers": []}
    final_msg = {
        "role": "assistant", "provider": "vllm", "model": "test-local", "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(payload)}],
    }
    transcript_bytes = ("\n".join([
        json.dumps({"type": "model_change", "model": "vllm/test-local", "resolvedModelIsFallback": False}),
        json.dumps({"type": "thinking_level_change", "thinkingLevel": "medium"}),
        json.dumps({"type": "message", "message": final_msg}),
    ]) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-cleanup-unlink"}),
        json.dumps({"type": "message_end", "message": final_msg}),
    ]) + "\n"

    run_fds = set()

    def _exec(command, cwd, run, meta, deadline, interrupted, **kw):
        meta["sandbox_argv"] = list(command)
        run_fds.add(run.fd)
        rp = Path(str(run))
        assert (rp / "input-0.tar").is_file()
        (rp / "events.jsonl").write_text(events_text)
        (rp / "stderr.log").write_text("")
        _tar(rp / "child-export.tar", [
            ("sessions/2026_s-cleanup-unlink.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    real_unlink = runner.os.unlink

    def failing_unlink(path, *, dir_fd=None):
        if dir_fd in run_fds and path == "input-0.tar":
            raise PermissionError("simulated unlink failure on input-0.tar")
        if dir_fd is None:
            return real_unlink(path)
        return real_unlink(path, dir_fd=dir_fd)

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner.os, "unlink", failing_unlink)

    runs_dir = tmp_path / "runs-cleanup-unlink"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    capsys.readouterr()
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
                        "--timeout", "30", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified" and out["meta"]["state"] == "unverified", meta
    assert meta["verification"]["model_ok"] is True and meta["verification"]["effort_ok"] is True
    assert meta["verification"]["sandbox_ok"] is True
    assert any("finalization cleanup:" in i and "input-0.tar" in i and "simulated unlink failure" in i
               for i in meta["verification"]["issues"]), meta["verification"]["issues"]
    assert out["result"] is None
    assert not (run_dir / "result.json").exists()
    # Other Local temp artifacts were still removed despite input-0.tar failing.
    assert not (run_dir / "inputs.json").exists()
    assert not (run_dir / "child-export.tar").exists()


@pytest.mark.parametrize("exc_cls,exc_msg", [
    (TimeoutError, "metadata stat timed out"),
    (PermissionError, "metadata stat denied"),
    (OSError, "metadata i/o error"),
])
def test_visible_channels_strict_root_fails_closed_on_metadata_errors(
    tmp_path, monkeypatch, mocked_bwrap_probe, exc_cls, exc_msg
):
    # Audit-12 item 3: any error while inspecting an entry or directory under a strict scan root
    # must fail closed and refuse sandbox setup, while keeping deadline/cancel behaviour.
    root = tmp_path / "strict-root"
    sub = root / "sub"
    sub.mkdir(parents=True)
    target = sub / "entry"
    target.write_text("x")

    class FailingStatEntry:
        def __init__(self, name):
            self.name = name

        def stat(self, *, follow_symlinks=True):
            raise exc_cls(exc_msg)

    class SingleScandir:
        def __init__(self, entries):
            self._entries = entries

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def __iter__(self):
            return iter(self._entries)

    real_scandir = os.scandir

    def intercept_entry_stat(p):
        if Path(p) == sub:
            return SingleScandir([FailingStatEntry("entry")])
        return real_scandir(p)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", intercept_entry_stat)
        with pytest.raises(ValueError, match="cannot be inspected; refusing to start") as ei:
            runner.visible_channels([root], strict=[root])
        assert isinstance(ei.value.__cause__, exc_cls)
        # Non-strict scan preserves best-effort skip on entry.stat OSError.
        assert runner.visible_channels([root], strict=[]) == []

    # Root-level lstat failure under a strict root also refuses setup.
    real_lstat = os.lstat

    def intercept_root_lstat(p, *a, **kw):
        if Path(p) == root:
            raise exc_cls(exc_msg)
        return real_lstat(p, *a, **kw)

    with monkeypatch.context() as m:
        m.setattr(os, "lstat", intercept_root_lstat)
        with pytest.raises(ValueError, match="cannot be inspected; refusing to start") as ei:
            runner.visible_channels([root], strict=[root])
        assert isinstance(ei.value.__cause__, exc_cls)

    # scandir raising TimeoutError/OSError on a directory under a strict root also refuses setup.
    def intercept_scandir_err(p):
        if Path(p) == sub:
            raise exc_cls(exc_msg)
        return real_scandir(p)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", intercept_scandir_err)
        with pytest.raises(ValueError, match="cannot be listed; refusing to start") as ei:
            runner.visible_channels([root], strict=[root])
        assert isinstance(ei.value.__cause__, exc_cls)

    # local_shell_sandbox refuses setup when metadata lookup under a strict rootfs entry fails.
    home = tmp_path / "home"
    natives = home / ".omp/natives"
    natives.mkdir(parents=True)
    (natives / "probe").write_text("x")
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    run = tmp_path / "run"
    run.mkdir()

    def intercept_natives(p):
        if Path(p) == natives.resolve():
            return SingleScandir([FailingStatEntry("probe")])
        return real_scandir(p)

    with monkeypatch.context() as m:
        m.setattr(os, "scandir", intercept_natives)
        with pytest.raises(ValueError, match="cannot be inspected; refusing to start"):
            runner.local_sandbox(None, run, caller, shell=True)
        # Deadline and cancellation still raise their own TimeoutError / RuntimeError.
        with pytest.raises(TimeoutError, match="scan timed out"):
            runner.local_sandbox(None, run, caller, shell=True, deadline=time.monotonic() - 1)
        with pytest.raises(RuntimeError, match="scan cancelled"):
            runner.local_sandbox(None, run, caller, shell=True, cancelled=lambda: True)


@pytest.mark.parametrize("mode", ["diff_cap", "diff_sleep", "ls_files_cap", "ls_files_sleep"])
def test_settle_abandoned_bounds_patch_capture_and_ignored_files(tmp_path, repo, monkeypatch, mode):
    # Audit-12 item 4: _settle_abandoned bounds capture_patch and ignored_files with the same
    # bounded subprocess runner, timeout, and stdout cap, recording patch_error and continuing
    # to the abandoned receipt.
    real_git = shutil.which("git")
    assert real_git
    base = subprocess.check_output([real_git, "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    stub_dir = tmp_path / f"stub-{mode}"
    stub_dir.mkdir()
    stub_git = stub_dir / "git"
    stub_git.write_text(
        f"#!{sys.executable}\n"
        "import os, sys, time\n"
        f"REAL_GIT = {real_git!r}\n"
        f"MODE = {mode!r}\n"
        "args = sys.argv[1:]\n"
        "if MODE == 'diff_cap' and 'diff' in args:\n"
        "    sys.stdout.buffer.write(b'x' * 65536)\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.exit(0)\n"
        "if MODE == 'diff_sleep' and 'diff' in args:\n"
        "    time.sleep(30)\n"
        "    sys.exit(0)\n"
        "if MODE == 'ls_files_cap' and 'ls-files' in args:\n"
        "    sys.stdout.buffer.write(b'y' * 65536)\n"
        "    sys.stdout.buffer.flush()\n"
        "    sys.exit(0)\n"
        "if MODE == 'ls_files_sleep' and 'ls-files' in args:\n"
        "    time.sleep(30)\n"
        "    sys.exit(0)\n"
        "os.execv(REAL_GIT, [REAL_GIT, *args])\n"
    )
    stub_git.chmod(0o755)

    run_dir = tmp_path / f"run-{mode}"
    run_dir.mkdir()
    (run_dir / "runner.lock").touch()
    meta = {
        "schema_version": 1, "run": f"20261206-abandoned-{mode}", "lane": "local",
        "model": "test-local", "effort": "medium", "pool": "local", "state": "running",
        "host": "test", "started_at": runner.now(), "ended_at": None,
        "worktree": str(repo), "base": base, "ignored_base": [],
        "verification": runner.blank_verification(),
    }
    runner.atomic_json(run_dir / "meta.json", meta)

    monkeypatch.setenv("PATH", f"{stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    monkeypatch.setattr(runner, "LOCAL_GIT_MAX_OUTPUT", 4096)
    monkeypatch.setattr(runner, "ABANDONED_PATCH_TIMEOUT", 0.3)
    runner.trusted_excludes_file.cache_clear()
    try:
        started = time.monotonic()
        settled = runner.settle_abandoned(run_dir, dict(meta), persist=True)
        elapsed = time.monotonic() - started
    finally:
        runner.trusted_excludes_file.cache_clear()

    assert elapsed < 5.0, f"abandoned recovery was not bounded ({elapsed:.2f}s)"
    saved = json.loads((run_dir / "meta.json").read_text())
    assert settled["state"] == "abandoned" and saved["state"] == "abandoned"
    assert saved["decided_at"] is not None and saved["ended_at"] == saved["decided_at"]
    assert saved.get("patch_error"), saved
    if mode.endswith("_cap"):
        assert "output exceeded" in saved["patch_error"], saved["patch_error"]
    else:
        assert "timed out" in saved["patch_error"], saved["patch_error"]
    assert any("patch capture failed:" in i for i in saved["verification"]["issues"]), saved["verification"]["issues"]


def test_verify_local_rejects_python_block_with_fake_json_fence_comment_as_unverified(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Fail-closed Local extraction: a ```python block after a fenced answer whose comment mentions ```json is unverified.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    model = "test-local"
    monkeypatch.setattr(runner, "local_configuration", lambda: (model, None))

    draft = {"paths": [], "checks_run": [], "summary": "draft ok", "blockers": []}
    final = {"paths": [], "checks_run": [], "summary": "found blocker", "blockers": ["missing test"]}
    reply_text = (
        f"```json\n{json.dumps(draft)}\n```\n"
        f"```python\n# The output starts with ```json\n{json.dumps(final)}\n```"
    )
    msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": reply_text}],
    }
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": msg},
    ]
    transcript_bytes = ("\n".join(json.dumps(r) for r in records) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s1"}),
        json.dumps({"type": "message_end", "message": msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s1.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / "runs"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified", meta
    assert any(
        "Local answer could not be extracted:" in issue
        for issue in meta["verification"]["issues"]
    ), meta
    assert not (run_dir / "result.json").exists()
    out = capsys.readouterr().out
    assert "unverified" in out
    assert "Local answer could not be extracted:" in out
    assert "result:" not in out and "summary:" not in out and "blocker:" not in out
    assert "draft ok" not in out and "found blocker" not in out and "missing test" not in out

    # Non-JSON prose after a fenced block also fails closed with an extraction issue.
    prose_dir = tmp_path / "prose-brace"
    prose_ver = _local_reply(prose_dir, 'Result:\n```json\n{"score": 7}\n```\nNote: {not json}')
    assert any(
        "Local answer could not be extracted:" in issue
        for issue in prose_ver["issues"]
    ), prose_ver
    assert not (prose_dir / "result.json").exists()


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(
            'Worker result:\n```json\n{"score": 6}\n```\nThe director still needs to run the tests.',
            id="prose_after_fence",
        ),
        pytest.param(
            'Draft:\n```json\n{"verdict": "PASS"}\n```\nFinal: {"verdict": "BLOCK"}',
            id="fence_then_final_object_same_line",
        ),
        pytest.param(
            '```json\n"PASS"\n```\nFinal:\n"BLOCK"',
            id="fenced_pass_then_final_and_scalar_block",
        ),
        pytest.param(
            'Draft:\n```json\n"PASS"\n```\n"BLOCK"',
            id="fence_then_newline_and_raw_scalar",
        ),
        pytest.param(
            '```json\n{"verdict": "PASS"}\n```\n```python\n# The output starts with ```json\n{"verdict": "BLOCK"}\n```',
            id="fenced_answer_then_python_block_with_fake_json_fence_comment",
        ),
        pytest.param(
            'Draft:\n```json\n{"items": []}\n```\nFinal:\n{"items": [\n'
            + ",\n".join("{}" for _ in range(4096))
            + "\n]}",
            id="fence_then_prose_and_4096_line_object",
        ),
        pytest.param(
            'Final:\n{"items": [\n' + ",\n".join("{}" for _ in range(4096)) + "\n]}",
            id="no_fence_4096_candidates_exhausted",
        ),
        pytest.param(
            'Draft:\n```json\n{"ok": true}\n```\n'
            + json.dumps({"pad": "x" * runner.LOCAL_RESULT_BYTES}),
            id="fence_then_over_1mib_object",
        ),
        pytest.param(
            'Final:\n{"pad": "' + "é" * (runner.LOCAL_RESULT_BYTES // 2 + 16) + '"}',
            id="no_fence_over_1mib_object",
        ),
        pytest.param(
            json.dumps({"pad": "x" * runner.LOCAL_RESULT_BYTES}),
            id="whole_over_1mib_object",
        ),
        pytest.param(
            '```json\n' + json.dumps({"pad": "x" * runner.LOCAL_RESULT_BYTES}) + '\n```',
            id="fenced_over_1mib_object",
        ),
        pytest.param(
            'Final:\n"' + "x" * runner.LOCAL_RESULT_BYTES + '"',
            id="no_fence_over_1mib_scalar",
        ),
        pytest.param(
            'Draft:\n```json\n{"ok": true}\n```\n'
            + "[" * (runner.LOCAL_RESULT_DEPTH + 1)
            + "]" * (runner.LOCAL_RESULT_DEPTH + 1),
            id="fence_then_over_depth_json",
        ),
        pytest.param(
            '```json\n'
            + "[" * (runner.LOCAL_RESULT_DEPTH + 1)
            + "]" * (runner.LOCAL_RESULT_DEPTH + 1)
            + '\n```',
            id="fenced_over_depth_json",
        ),
        pytest.param(
            "[" * (runner.LOCAL_RESULT_DEPTH + 1) + "]" * (runner.LOCAL_RESULT_DEPTH + 1),
            id="whole_over_depth_json",
        ),
        pytest.param(
            '```json\n{"score": 1}\n{"score": 2}\n```',
            id="fenced_two_json_values",
        ),
        pytest.param(
            '```json\t\n{"score": 1}\n```',
            id="fenced_opener_trailing_tab",
        ),
        pytest.param(
            '```json \n{"score": 1}\n```',
            id="fenced_opener_trailing_space",
        ),
        pytest.param(
            '```json\r\r\n{"score": 1}\n```',
            id="fenced_opener_double_cr",
        ),
        pytest.param(
            '```json\n\x0c{"score": 1}\n```',
            id="fenced_leading_form_feed",
        ),
        pytest.param(
            '\x0c{"score": 1}',
            id="whole_leading_form_feed",
        ),
        pytest.param(
            'Result:\n\x0c{"score": 1}',
            id="trailing_line_leading_form_feed",
        ),
        pytest.param(
            '```json\n\u00a0{"score": 1}\n```',
            id="fenced_leading_nbsp",
        ),
        pytest.param(
            '\u2028{"score": 1}',
            id="whole_leading_line_separator",
        ),
        pytest.param(
            '    ```json\n{"score": 1}\n```',
            id="fenced_opener_indented_spaces",
        ),
        pytest.param(
            '\t```json\n{"score": 1}\n```',
            id="fenced_opener_indented_tab",
        ),
        pytest.param(
            '```json\n{"score": 1}\n```\t',
            id="fenced_closer_trailing_tab",
        ),
        pytest.param(
            '```json\n{"score": 1}\n``` ',
            id="fenced_closer_trailing_space",
        ),
        pytest.param(
            '```json\n{"score": 1}\n```\t\n',
            id="fenced_closer_trailing_tab_newline",
        ),
        pytest.param(
            'Result:\n```json\n{"score": 6}\n```\n  \n',
            id="fenced_closer_trailing_space_line",
        ),
        pytest.param(
            '{"paths": [], "checks_run": [], "summary": "ok", "blockers": '
            + "[" * (runner.LOCAL_RESULT_DEPTH + 1)
            + "]" * (runner.LOCAL_RESULT_DEPTH + 1)
            + ', "blockers": []}',
            id="whole_duplicate_key_deep_blockers",
        ),
        pytest.param(
            '```json\n{"score": 1, "score": 2}\n```',
            id="fenced_duplicate_key",
        ),
        pytest.param(
            'Result:\n{"score": 1, "score": 2}',
            id="trailing_duplicate_key",
        ),
    ],
)
def test_extract_local_answer_errors(text):
    with pytest.raises(ValueError, match="Local answer could not be extracted:"):
        runner.extract_local_answer(text)


@pytest.mark.parametrize(
    "text,expected",
    [
        pytest.param(
            '{"score": 6}',
            {"score": 6},
            id="whole_json",
        ),
        pytest.param(
            '{"score": 6} \t\n',
            {"score": 6},
            id="whole_json_trailing_whitespace",
        ),
        pytest.param(
            '```json\n{"score": 6}\n```\n\n',
            {"score": 6},
            id="whole_reply_single_fence",
        ),
        pytest.param(
            '```\n{"score": 6}\n```',
            {"score": 6},
            id="whole_reply_plain_fence",
        ),
        pytest.param(
            'Result:\n```json\n{"score": 6}\n```\n',
            {"score": 6},
            id="prose_then_fenced_final",
        ),
        pytest.param(
            'Result:\n{"score": 6} \t\n',
            {"score": 6},
            id="prose_then_raw_trailing_whitespace",
        ),
        pytest.param(
            'Analysis:\n{\n  "items": [\n    {\n      "id": 1\n    },\n    {\n      "id": 2\n    }\n  ],\n  "ok": true\n}',
            {"items": [{"id": 1}, {"id": 2}], "ok": True},
            id="prose_then_raw_multiline_nested_final",
        ),
        pytest.param(
            'Draft:\n```json\n{"verdict": "PASS"}\n```\nFinal:\n{\n  "verdict": "BLOCK",\n  "nested": {\n    "ok": false\n  }\n}',
            {"verdict": "BLOCK", "nested": {"ok": False}},
            id="fenced_draft_then_final_and_raw_multiline",
        ),
        pytest.param(
            '{"verdict": "PASS"}\nCorrection:\n```json\n{"verdict": "BLOCK"}\n```',
            {"verdict": "BLOCK"},
            id="raw_draft_then_correction_and_fenced_final",
        ),
        pytest.param(
            'Draft:\n```json\n{"verdict": "PASS"}\n```\n{"verdict": "BLOCK"}',
            {"verdict": "BLOCK"},
            id="fence_then_newline_and_raw_object",
        ),
        pytest.param(
            'Draft:\n```json\n{"score": 1}\n```\n[1, 2]',
            [1, 2],
            id="fence_then_newline_and_raw_array",
        ),
        pytest.param(
            '```json\n{"draft": 1}\n```\nRevised:\n```json\n{"final": 2}\n```',
            {"final": 2},
            id="whole_reply_fence_with_internal_fences",
        ),
        pytest.param(
            '```json\r\n{"score": 6}\r\n```\r\n',
            {"score": 6},
            id="fenced_opener_crlf",
        ),
        pytest.param(
            '\n\n```json\n{"score": 6}\n```',
            {"score": 6},
            id="fenced_leading_blank_lines",
        ),
        pytest.param(
            ' \n\t\n```json\n{"score": 6}\n```',
            {"score": 6},
            id="fenced_leading_whitespace_blank_lines",
        ),
    ],
)
def test_extract_local_answer_valid(text, expected):
    assert runner.extract_local_answer(text) == expected


@pytest.mark.parametrize("shape", ["fenced_then_raw_direct", "fenced_then_final_raw", "raw_then_correction_fenced"])
def test_verify_local_receipt_extracts_final_answer_after_draft(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys, shape
):
    # The final JSON value ending the reply wins over earlier drafts and yields a blockers receipt.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    model = "test-local"
    monkeypatch.setattr(runner, "local_configuration", lambda: (model, None))

    draft = {"paths": [], "checks_run": [], "summary": "draft ok", "blockers": []}
    final = {"paths": [], "checks_run": [], "summary": "found blocker", "blockers": ["missing test"]}
    if shape == "fenced_then_raw_direct":
        reply_text = f"Draft:\n```json\n{json.dumps(draft)}\n```\n{json.dumps(final)}"
    elif shape == "fenced_then_final_raw":
        reply_text = f"Draft:\n```json\n{json.dumps(draft)}\n```\nFinal:\n{json.dumps(final, indent=2)}"
    else:
        reply_text = f"{json.dumps(draft)}\nCorrection:\n```json\n{json.dumps(final, indent=2)}\n```"
    msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": reply_text}],
    }
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": msg},
    ]
    transcript_bytes = ("\n".join(json.dumps(r) for r in records) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s1"}),
        json.dumps({"type": "message_end", "message": msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s1.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / f"runs-{shape}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    extracted = json.loads((run_dir / "result.json").read_text())
    assert extracted == final, extracted
    assert meta["state"] == "blockers", meta
    assert meta["verification"]["issues"] == [], meta
    out = capsys.readouterr().out
    assert "blockers" in out
    assert "blocker: missing test" in out
    assert "summary: found blocker" in out
    assert "draft ok" not in out


@pytest.mark.parametrize("model,expected_state", [("luna", "timeout"), ("local", "unverified")])
def test_subsecond_claude_budget_after_admission_clamps_deadline_to_start(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, model, expected_state
):
    # Audit-14 item 2: when Claude parent budget leaves 0.75 s after admission (allowance == 0),
    # no worker executes and deadline_at == started_at <= decided_at.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    runs_dir = tmp_path / f"runs-{model}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    caller = tmp_path / f"caller-{model}"
    caller.mkdir()
    if model == "local":
        home = tmp_path / "home"
        home.mkdir(exist_ok=True)
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))

    clock = {"now": 1000.0}
    real_acquire = runner.acquire_slot

    def slow_acquire(root, pool):
        slot = real_acquire(root, pool)
        clock["now"] = 1000.0 + runner.CLAUDE_BUDGET - 0.75
        return slot

    def fake_monotonic():
        val = clock["now"]
        if val > 1000.0:
            clock["now"] += 0.001
        return val

    monkeypatch.setattr(runner.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(runner, "acquire_slot", slow_acquire)
    monkeypatch.setattr(runner, "execute", lambda *a, **kw: pytest.fail("execute must not be called"))

    code = runner.main(["ask", "--model", model, "--repo", str(caller), "--brief", str(brief), "--ignore-quota"])
    assert code == 1
    meta = json.loads(next(runs_dir.glob("*/meta.json")).read_text())
    assert meta["state"] == expected_state, meta
    assert meta["pid"] is None, meta
    assert not Path(env["FAKE_CALLED"]).exists()
    started_dt = runner.dt.datetime.fromisoformat(meta["started_at"])
    deadline_dt = runner.dt.datetime.fromisoformat(meta["deadline_at"])
    decided_dt = runner.dt.datetime.fromisoformat(meta["decided_at"])
    assert meta["deadline_at"] == meta["started_at"], meta
    assert decided_dt >= deadline_dt == started_dt, meta


def test_verify_local_missing_result_file_with_null_schema_is_unverified(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-17 item 3: missing/unreadable result.json after extraction must record
    # "Local result file missing" and yield unverified, never validate placeholder None.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    schema_path = tmp_path / "null-schema.json"
    schema_path.write_text('{"type": "null"}\n')
    model = "test-local"
    monkeypatch.setattr(runner, "local_configuration", lambda: (model, None))

    msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": '{"leaked": "secret-answer"}'}],
    }
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": msg},
    ]
    transcript_bytes = ("\n".join(json.dumps(r) for r in records) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s1"}),
        json.dumps({"type": "message_end", "message": msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s1.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    orig_stat = runner.DirPath.stat
    orig_open_fd = runner.DirPath.open_fd

    def _missing_stat(self):
        if self.parts == ("result.json",):
            raise FileNotFoundError(str(self))
        return orig_stat(self)

    def _missing_open_fd(self, flags, mode=0o600):
        if self.parts == ("result.json",):
            raise FileNotFoundError(str(self))
        return orig_open_fd(self, flags, mode)

    validate_calls = []
    orig_validate = runner.validate

    def _spy_validate(*args, **kwargs):
        validate_calls.append(args[0])
        return orig_validate(*args, **kwargs)

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner.DirPath, "stat", _missing_stat)
    monkeypatch.setattr(runner.DirPath, "open_fd", _missing_open_fd)
    monkeypatch.setattr(runner, "validate", _spy_validate)

    runs_dir = tmp_path / "runs-missing-result"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main([
        "ask", "--model", "local", "--repo", str(caller), "--brief", str(brief),
        "--schema", str(schema_path), "--timeout", "10",
    ])
    assert code == 1
    assert validate_calls == [], f"validate must not run on placeholder None: {validate_calls}"
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified", meta
    assert "Local result file missing" in meta["verification"]["issues"], meta
    assert not (run_dir / "result.json").exists()
    out = capsys.readouterr().out
    assert "unverified" in out
    assert "Local result file missing" in out
    assert "result:" not in out
    assert "secret-answer" not in out


def test_verify_local_indented_fence_errors_and_leading_blank_lines_extract(tmp_path):
    # Audit-18 item 1: verify_local preserves leading indentation so indented first-line
    # fences fail closed, while unindented fences after leading blank lines extract cleanly.
    answer = {"paths": [], "checks_run": [], "summary": "ok", "blockers": []}
    model = "test-local"

    def run_verify(case_name, reply_text):
        run = tmp_path / case_name
        (run / "child/sessions").mkdir(parents=True)
        msg = {
            "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
            "content": [{"type": "text", "text": reply_text}],
        }
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": dict(msg)},
        ]
        write_records(run / "child/sessions/time_session.jsonl", records)
        write_records(run / "events.jsonl", [
            {"type": "session", "id": "session"},
            {"type": "message_end", "message": msg},
        ])
        meta = {
            "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,edit,write,grep,glob"],
            "child": {"transcript_path": None},
        }
        return run, runner.verify_local(run, meta)

    bad_run, bad_verif = run_verify("indented", f"    ```json\n{json.dumps(answer)}\n```")
    assert any("Local answer could not be extracted:" in issue for issue in bad_verif["issues"]), bad_verif
    assert not (bad_run / "result.json").exists()

    ok_run, ok_verif = run_verify("leading_blank", f"\n\n```json\n{json.dumps(answer)}\n```")
    assert ok_verif["issues"] == [], ok_verif
    assert json.loads((ok_run / "result.json").read_text()) == answer


def test_claude_ask_missing_result_file_with_null_schema_is_unverified(
    tmp_path, environment, monkeypatch, capsys
):
    # Audit-18 item 2: non-Local finalizer must record "result file missing" and yield
    # unverified when result.json lookup raises FileNotFoundError, never validating None.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    caller = tmp_path / "caller"
    caller.mkdir()
    schema_path = tmp_path / "null-schema.json"
    schema_path.write_text('{"type": "null"}\n')
    claude_dir = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    model = "claude-opus-5-5"
    transcript = claude_dir / "projects/test/session-null.jsonl"
    write_records(transcript, [
        {"type": "api-request", "params": {"model": model, "output_config": {"effort": "high"}}},
        {"type": "attachment", "attachment": {"type": "prompt_snapshot", "tools": [{"name": "Read"}, {"name": "WebSearch"}, {"name": "WebFetch"}]}},
        {"type": "assistant", "message": {"model": model, "content": [
            {"type": "tool_use", "name": "Read", "input": {"file_path": "brief.md"}}]}},
    ])

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(json.dumps({
            "is_error": False, "session_id": "session-null", "modelUsage": {model: {}},
            "structured_output": {"leaked": "secret-answer"},
        }))
        (run_path / "stderr.log").write_text("")
        return 0, None

    orig_stat = runner.DirPath.stat
    orig_open_fd = runner.DirPath.open_fd

    def _missing_stat(self):
        if self.parts == ("result.json",):
            raise FileNotFoundError(str(self))
        return orig_stat(self)

    def _missing_open_fd(self, flags, mode=0o600):
        if self.parts == ("result.json",):
            raise FileNotFoundError(str(self))
        return orig_open_fd(self, flags, mode)

    validate_calls = []
    orig_validate = runner.validate

    def _spy_validate(*args, **kwargs):
        validate_calls.append(args[0])
        return orig_validate(*args, **kwargs)

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner.DirPath, "stat", _missing_stat)
    monkeypatch.setattr(runner.DirPath, "open_fd", _missing_open_fd)
    monkeypatch.setattr(runner, "validate", _spy_validate)

    runs_dir = tmp_path / "runs-claude-missing-result"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main([
        "ask", "--model", "opus", "--repo", str(caller), "--brief", str(brief),
        "--schema", str(schema_path), "--ignore-quota",
    ])
    assert code == 1
    assert validate_calls == [], f"validate must not run on placeholder None: {validate_calls}"
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified", meta
    assert "result file missing" in meta["verification"]["issues"], meta
    out = capsys.readouterr().out
    assert "unverified" in out
    assert "result file missing" in out
    assert "result:" not in out
    assert "secret-answer" not in out

    # show --json must also expose no answer for the unverified run.
    assert runner.main(["show", meta["run"], "--json"]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["meta"]["state"] == "unverified"
    assert shown["result"] is None


@pytest.mark.parametrize("stream_name", ["stdout", "stderr"])
def test_run_bounded_command_stream_eio_raises(monkeypatch, stream_name):
    # Audit-18 item 3: an OSError (e.g. EIO) while reading stdout or stderr of a successful child
    # must propagate as an error, never be treated as normal EOF.
    import errno as _errno

    real_popen = runner.subprocess.Popen
    real_read = runner.os.read
    target_fds = set()

    def _popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        stream = getattr(proc, stream_name)
        if stream is not None:
            target_fds.add(stream.fileno())
        return proc

    def _eio_read(fd, n):
        if fd in target_fds:
            target_fds.discard(fd)
            raise OSError(_errno.EIO, os.strerror(_errno.EIO))
        return real_read(fd, n)

    monkeypatch.setattr(runner.subprocess, "Popen", _popen)
    monkeypatch.setattr(runner.os, "read", _eio_read)

    script = (
        "import sys; sys.stdout.write('hello\\n')"
        if stream_name == "stdout"
        else "import sys; sys.stderr.write('err\\n')"
    )
    with pytest.raises(OSError) as exc_info:
        runner._run_bounded_command(
            [sys.executable, "-c", script],
            deadline=time.monotonic() + 10, label="git",
        )
    assert exc_info.value.errno == _errno.EIO


def test_local_worker_patch_capture_bounded_stdout_eio_is_unverified(
    tmp_path, repo, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-18 item 3: when _run_bounded_command hits EIO on stdout during Local worker patch
    # capture, the run records patch capture failure and yields unverified (never an ok receipt).
    import errno as _errno

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    model = "test-local"
    monkeypatch.setattr(runner, "local_configuration", lambda: (model, None))

    answer = {"paths": ["keep.txt"], "checks_run": [], "summary": "secret-ok-answer", "blockers": []}
    msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": json.dumps(answer)}],
    }
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": msg},
    ]
    transcript_bytes = ("\n".join(json.dumps(r) for r in records) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-eio"}),
        json.dumps({"type": "message_end", "message": msg}),
    ]) + "\n"

    inject_eio = [False]
    target_fds = set()
    real_popen = runner.subprocess.Popen
    real_read = runner.os.read

    def _popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        if inject_eio[0] and proc.stdout is not None:
            target_fds.add(proc.stdout.fileno())
        return proc

    def _eio_read(fd, n):
        if fd in target_fds:
            target_fds.discard(fd)
            raise OSError(_errno.EIO, os.strerror(_errno.EIO))
        return real_read(fd, n)

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        (Path(str(cwd)) / "keep.txt").write_text("worker edit\n")
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        sessions = run_path / "child/sessions"
        sessions.mkdir(parents=True, exist_ok=True)
        (sessions / "2026_s-eio.jsonl").write_bytes(transcript_bytes)
        inject_eio[0] = True
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    monkeypatch.setattr(runner.subprocess, "Popen", _popen)
    monkeypatch.setattr(runner.os, "read", _eio_read)

    runs_dir = tmp_path / "runs-local-patch-eio"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main([
        "local", "--repo", str(repo), "--brief", str(brief), "--timeout", "10", "--json",
    ])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified", meta
    assert out["meta"]["state"] == "unverified", out
    assert out["result"] is None
    assert not meta.get("patch_captured"), meta
    assert os.strerror(_errno.EIO) in (meta.get("patch_error") or ""), meta
    assert any("patch capture failed:" in issue for issue in meta["verification"]["issues"]), meta
    assert not (run_dir / "result.json").exists()


def test_verify_local_closing_fence_trailing_tab_errors_and_newlines_extract(tmp_path):
    # Audit-19 item 1: closing fence line must be exact ``` (only trailing \r/\n removed);
    # verify_local preserves trailing spaces/tabs so "```\t" fails closed while "```\n\n" extracts.
    answer = {"paths": [], "checks_run": [], "summary": "ok", "blockers": []}
    model = "test-local"

    def run_verify(case_name, reply_text):
        run = tmp_path / case_name
        (run / "child/sessions").mkdir(parents=True)
        msg = {
            "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
            "content": [{"type": "text", "text": reply_text}],
        }
        records = [
            {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
            {"type": "thinking_level_change", "thinkingLevel": "medium"},
            {"type": "message", "message": dict(msg)},
        ]
        write_records(run / "child/sessions/time_session.jsonl", records)
        write_records(run / "events.jsonl", [
            {"type": "session", "id": "session"},
            {"type": "message_end", "message": msg},
        ])
        meta = {
            "model": model, "effort": "medium", "sandbox": "bwrap", "sandbox_probe_ok": True,
            "sandbox_argv": ["/usr/bin/bwrap", "--unshare-net", "--ro-bind", "/", "/", "omp-local", "--tools", "read,edit,write,grep,glob"],
            "child": {"transcript_path": None},
        }
        return run, runner.verify_local(run, meta)

    bad_run, bad_verif = run_verify("closing_tab", f"```json\n{json.dumps(answer)}\n```\t")
    assert any("Local answer could not be extracted:" in issue for issue in bad_verif["issues"]), bad_verif
    assert not (bad_run / "result.json").exists()

    ok_run, ok_verif = run_verify("closing_newlines", f"```json\n{json.dumps(answer)}\n```\n\n")
    assert ok_verif["issues"] == [], ok_verif
    assert json.loads((ok_run / "result.json").read_text()) == answer

    raw_run, raw_verif = run_verify("raw_trailing_ws", f"Final:\n{json.dumps(answer)} \t\n")
    assert raw_verif["issues"] == [], raw_verif
    assert json.loads((raw_run / "result.json").read_text()) == answer


@pytest.mark.parametrize("probe_kind", ["bwrap", "scope"])
def test_setup_probe_stderr_eio_refuses_launch(tmp_path, environment, monkeypatch, probe_kind):
    # Audit-19 item 2: an OSError (EIO) while reading a zero-exit setup probe's stderr must
    # raise RuntimeError and refuse launch for both bwrap and systemd scope probes.
    import errno as _errno

    real_popen = runner.subprocess.Popen
    real_read = runner.os.read
    target_fds = set()

    def _popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        if proc.stderr is not None:
            target_fds.add(proc.stderr.fileno())
        return proc

    def _eio_read(fd, n):
        if fd in target_fds:
            target_fds.discard(fd)
            raise OSError(_errno.EIO, os.strerror(_errno.EIO))
        return real_read(fd, n)

    monkeypatch.setattr(runner.subprocess, "Popen", _popen)
    monkeypatch.setattr(runner.os, "read", _eio_read)

    zero_exit_cmd = [sys.executable, "-c", "import sys; sys.exit(0)"]
    if probe_kind == "bwrap":
        with pytest.raises(RuntimeError, match="stderr read failed"):
            runner._run_bwrap_probe(zero_exit_cmd, cap=10, deadline=time.monotonic() + 10)
    else:
        monkeypatch.setattr(runner, "scope_prefix", lambda: (zero_exit_cmd, dict(os.environ)))
        with pytest.raises(RuntimeError, match="stderr read failed"):
            runner.probe_scope(timeout=10, deadline=time.monotonic() + 10)

    # End-to-end launch path: probe EIO must refuse launch before execute() runs.
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / f"home-{probe_kind}"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / f"caller-{probe_kind}"
    caller.mkdir()
    runs_dir = tmp_path / f"runs-{probe_kind}"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "execute", lambda *a, **kw: pytest.fail("execute must not be called"))

    if probe_kind == "bwrap":
        monkeypatch.setattr(runner, "probe_scope", lambda *a, **kw: None)
        monkeypatch.setattr(
            runner,
            "local_sandbox",
            lambda *a, **kw: (
                runner._run_bwrap_probe(zero_exit_cmd, cap=10, deadline=kw.get("deadline"), cancelled=kw.get("cancelled"))
                or ["/usr/bin/bwrap"]
            ),
        )
    else:
        monkeypatch.setattr(runner, "scope_prefix", lambda: (zero_exit_cmd, dict(os.environ)))

    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert code == 1
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "failed", meta
    assert meta.get("sandbox_probe_ok") is not True, meta
    assert "stderr read failed" in (meta.get("error") or ""), meta


def test_setup_probe_non_selector_stderr_eio_raises(monkeypatch):
    # Audit-19 item 2: the non-selector fallback stderr.read() path also fails closed on OSError.
    import errno as _errno

    class _FakeErr:
        def fileno(self):
            raise OSError(_errno.ENOTTY, "not a fd")

        def read(self):
            raise OSError(_errno.EIO, os.strerror(_errno.EIO))

        def close(self):
            pass

    class _FakeProc:
        pid = os.getpid()
        returncode = 0
        stderr = _FakeErr()

        def poll(self):
            return 0

    monkeypatch.setattr(runner, "process_start", lambda _pid: "start")  # no ps on macOS
    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    with pytest.raises(RuntimeError, match="stderr read failed"):
        runner._run_bwrap_probe(["/bin/true"], cap=10, deadline=time.monotonic() + 10)


def test_duplicate_object_keys_rejected_in_local_answer_and_result(
    tmp_path, environment, monkeypatch, mocked_bwrap_probe, capsys
):
    # Audit-19 item 3: repeated JSON object keys must be rejected everywhere a Local answer,
    # transcript-derived answer, or Local result.json is decoded so earlier values cannot be
    # silently discarded before depth/schema checks.
    deep = "[" * (runner.LOCAL_RESULT_DEPTH + 1) + "]" * (runner.LOCAL_RESULT_DEPTH + 1)
    dup_reply = (
        f'{{"paths": [], "checks_run": [], "summary": "ok", '
        f'"blockers": {deep}, "blockers": []}}'
    )
    with pytest.raises(ValueError, match="duplicate JSON object key"):
        runner.strict_json.decode(dup_reply)
    with pytest.raises(ValueError, match="duplicate JSON object key"):
        runner.strict_json.decode('{"nested": {"k": 1, "k": 2}}')
    with pytest.raises(ValueError, match="Local answer could not be extracted:"):
        runner.extract_local_answer(dup_reply)

    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    model = "test-local"
    monkeypatch.setattr(runner, "local_configuration", lambda: (model, None))

    msg = {
        "role": "assistant", "provider": "vllm", "model": model, "stopReason": "stop",
        "content": [{"type": "text", "text": dup_reply}],
    }
    records = [
        {"type": "model_change", "model": "vllm/" + model, "resolvedModelIsFallback": False},
        {"type": "thinking_level_change", "thinkingLevel": "medium"},
        {"type": "message", "message": msg},
    ]
    transcript_bytes = ("\n".join(json.dumps(r) for r in records) + "\n").encode()
    events_text = "\n".join([
        json.dumps({"type": "session", "id": "s-dup"}),
        json.dumps({"type": "message_end", "message": msg}),
    ]) + "\n"

    def _exec(command, cwd, run, meta, deadline, interrupted, **kwargs):
        meta["sandbox_argv"] = list(command)
        run_path = Path(str(run))
        (run_path / "events.jsonl").write_text(events_text)
        (run_path / "stderr.log").write_text("")
        _tar(run_path / "child-export.tar", [
            ("sessions/2026_s-dup.jsonl", "file", transcript_bytes),
            (".export-complete", "fifo", b""),
        ])
        return 0, None

    monkeypatch.setattr(runner, "execute", _exec)
    runs_dir = tmp_path / "runs-dup"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_dir))
    code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10", "--json"])
    assert code == 1
    out = json.loads(capsys.readouterr().out)
    run_dir = next(runs_dir.glob("*/meta.json")).parent
    meta = json.loads((run_dir / "meta.json").read_text())
    assert meta["state"] == "unverified", meta
    assert out["meta"]["state"] == "unverified", out
    assert out["result"] is None
    assert any("Local answer could not be extracted:" in issue for issue in meta["verification"]["issues"]), meta
    assert not (run_dir / "result.json").exists()

    # show must also refuse to decode/re-emit a Local result.json with duplicate keys.
    ok_run_dir = runs_dir / "dup-show-check"
    ok_run_dir.mkdir()
    (ok_run_dir / "meta.json").write_text(json.dumps({
        "run": "dup-show-check", "lane": "ask", "model": model, "state": "ok",
        "started_at": "2026-01-01T00:00:00+00:00", "ended_at": "2026-01-01T00:00:01+00:00",
    }))
    (ok_run_dir / "result.json").write_text(dup_reply)
    assert runner.main(["show", "dup-show-check", "--json"]) == 0
    captured = capsys.readouterr()
    assert "not strict JSON" in captured.err
    assert json.loads(captured.out)["result"] is None


def test_scope_probe_verifies_effective_limits_and_launch_gating(tmp_path, environment, monkeypatch):
    # Expected limits are derived directly from LOCAL_SCOPE_LIMITS.
    assert runner._expected_scope_limits() == {
        "memory.max": str(8 * 1024 ** 3),
        "memory.swap.max": "0",
        "pids.max": "512",
    }
    assert runner._expected_scope_limits(("MemoryMax=4G", "MemorySwapMax=512M", "TasksMax=128")) == {
        "memory.max": str(4 * 1024 ** 3),
        "memory.swap.max": str(512 * 1024 ** 2),
        "pids.max": "128",
    }

    # Verify probe_scope invokes /bin/sh -c inside scope_prefix and captures stdout.
    seen_commands = []
    real_popen = runner.subprocess.Popen

    def _recording_popen(command, *args, **kwargs):
        cmd_list = list(command)
        if cmd_list[:2] == [sys.executable, "-c"]:
            seen_commands.append((cmd_list, kwargs.get("stdout")))
        return real_popen(command, *args, **kwargs)

    valid_output = (
        "cgroup=/user.slice/user-1000.slice/user@1000.service/app.slice/run-r1234.scope\n"
        f"memory.max={8 * 1024 ** 3}\n"
        "memory.swap.max=0\n"
        "pids.max=512\n"
    )

    def _emit_prefix(text):
        script = f"import sys; sys.stdout.write({text!r})"
        return [sys.executable, "-c", script], dict(os.environ)

    monkeypatch.setattr(runner, "process_start", lambda _pid: "scope-probe-start")
    monkeypatch.setattr(runner.subprocess, "Popen", _recording_popen)
    monkeypatch.setattr(runner, "scope_prefix", lambda: _emit_prefix(valid_output))
    runner.probe_scope(timeout=10, deadline=time.monotonic() + 10)
    assert len(seen_commands) == 1
    cmd, stdout_arg = seen_commands[0]
    assert cmd[3:5] == ["/bin/sh", "-c"]
    assert cmd[6:10] == ["scope-probe", "memory.max", "memory.swap.max", "pids.max"]
    assert stdout_arg == subprocess.PIPE

    # End-to-end launch setup: valid probe output proceeds to execute().
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    caller = tmp_path / "caller"
    caller.mkdir()
    monkeypatch.setattr(runner, "local_configuration", lambda: ("test-local", None))
    monkeypatch.setattr(runner, "local_sandbox", lambda *a, **kw: ["/usr/bin/bwrap"])

    executed = []

    def _record_execute(command, cwd, run, meta, deadline, interrupted, **kwargs):
        executed.append(meta.get("sandbox_probe_ok"))
        return 1, "mocked-stop"

    monkeypatch.setattr(runner, "execute", _record_execute)
    runs_ok = tmp_path / "runs-scope-ok"
    monkeypatch.setenv("AGENT_RUN_HOME", str(runs_ok))
    runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
    assert executed == [True]

    # Refusal cases: memory.max "max", swap missing (<missing> or absent line), pids.max other,
    # empty output, non-v2 hierarchy, and oversized stdout (> 4 KiB).
    bad_cases = [
        (
            "memory-max",
            "cgroup=/user.slice/run-1.scope\nmemory.max=max\nmemory.swap.max=0\npids.max=512\n",
            "Local resource scope does not enforce memory.max=8589934592 (got 'max'); refusing to start",
        ),
        (
            "swap-missing-marker",
            f"cgroup=/user.slice/run-1.scope\nmemory.max={8 * 1024 ** 3}\nmemory.swap.max=<missing>\npids.max=512\n",
            "Local resource scope does not enforce memory.swap.max=0 (missing); refusing to start",
        ),
        (
            "swap-missing-line",
            f"cgroup=/user.slice/run-1.scope\nmemory.max={8 * 1024 ** 3}\npids.max=512\n",
            "Local resource scope does not enforce memory.swap.max=0 (missing); refusing to start",
        ),
        (
            "pids-other",
            f"cgroup=/user.slice/run-1.scope\nmemory.max={8 * 1024 ** 3}\nmemory.swap.max=0\npids.max=1024\n",
            "Local resource scope does not enforce pids.max=512 (got '1024'); refusing to start",
        ),
        (
            "empty-output",
            "",
            "Local resource scope does not enforce limits (empty probe output); refusing to start",
        ),
        (
            "non-v2",
            "cgroup=non-v2\n",
            "Local resource scope does not enforce limits (non-v2 cgroup hierarchy); refusing to start",
        ),
        (
            "stdout-too-large",
            "x" * (runner._SCOPE_PROBE_MAX_STDOUT + 128),
            f"stdout exceeded {runner._SCOPE_PROBE_MAX_STDOUT} bytes",
        ),
    ]

    monkeypatch.setattr(runner, "execute", lambda *a, **kw: pytest.fail("execute must not be called"))
    for label, output, expected_msg in bad_cases:
        monkeypatch.setattr(runner, "scope_prefix", lambda out=output: _emit_prefix(out))
        with pytest.raises(RuntimeError) as exc_info:
            runner.probe_scope(timeout=10, deadline=time.monotonic() + 10)
        assert expected_msg in str(exc_info.value), (label, str(exc_info.value))

        runs_bad = tmp_path / f"runs-{label}"
        monkeypatch.setenv("AGENT_RUN_HOME", str(runs_bad))
        code = runner.main(["ask", "--model", "local", "--repo", str(caller), "--brief", str(brief), "--timeout", "10"])
        assert code == 1, label
        meta = json.loads(next(runs_bad.glob("*/meta.json")).read_text())
        assert meta["state"] == "failed", (label, meta)
        assert meta.get("sandbox_probe_ok") is not True, (label, meta)
        assert expected_msg in (meta.get("error") or ""), (label, meta)


def test_scope_probe_stdout_eio_refuses_launch(monkeypatch):
    # A stdout read error in both selector and non-selector fallback paths is a setup failure.
    import errno as _errno

    real_popen = runner.subprocess.Popen
    real_read = runner.os.read
    target_fds = set()

    def _popen(*args, **kwargs):
        proc = real_popen(*args, **kwargs)
        cmd = args[0] if args else kwargs.get("args")
        if isinstance(cmd, (list, tuple)) and list(cmd)[:2] == [sys.executable, "-c"] and proc.stdout is not None:
            target_fds.add(proc.stdout.fileno())
        return proc

    def _eio_read(fd, n):
        if fd in target_fds:
            target_fds.discard(fd)
            raise OSError(_errno.EIO, os.strerror(_errno.EIO))
        return real_read(fd, n)

    zero_exit_cmd = [sys.executable, "-c", "import sys; sys.exit(0)"]
    monkeypatch.setattr(runner, "process_start", lambda _pid: "scope-probe-start")
    monkeypatch.setattr(runner.subprocess, "Popen", _popen)
    monkeypatch.setattr(runner.os, "read", _eio_read)
    monkeypatch.setattr(runner, "scope_prefix", lambda: (zero_exit_cmd, dict(os.environ)))
    with pytest.raises(RuntimeError, match="stdout read failed"):
        runner.probe_scope(timeout=10, deadline=time.monotonic() + 10)

    # Non-selector fallback path for stdout read failure.
    class _FakeOut:
        def fileno(self):
            raise OSError(_errno.ENOTTY, "not a fd")

        def read(self):
            raise OSError(_errno.EIO, os.strerror(_errno.EIO))

        def close(self):
            pass

    class _FakeProc:
        pid = os.getpid()
        returncode = 0
        stderr = None
        stdout = _FakeOut()

        def poll(self):
            return 0

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    with pytest.raises(RuntimeError, match="stdout read failed"):
        runner.probe_scope(timeout=10, deadline=time.monotonic() + 10)


def test_real_scope_probe_enforces_limits():
    try:
        prefix, env = runner.scope_prefix()
    except RuntimeError as exc:
        pytest.skip(str(exc))
    check = subprocess.run(prefix + ["/bin/true"], env=env, capture_output=True, text=True, timeout=30)
    if check.returncode != 0:
        pytest.skip(f"systemd user scope unavailable: {check.stderr.strip()}")
    try:
        runner.probe_scope()
    except RuntimeError as exc:
        if "does not enforce" in str(exc):
            pytest.skip(str(exc))
        raise


def _iso_days_ago(days):
    import datetime as dt
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(timespec="microseconds")


def _make_synthetic_run(runs_root, run_id, *, lane="sol", state="ok", ended_days_ago=2,
                        started_days_ago=None, worktree=None, worktree_root=None, repo=None,
                        gc_at=None, with_tmp=False, with_tree=False, with_artifacts=False,
                        with_events=True, with_sessions=False, pid=None, runner_pid=None,
                        runner_start=None, child_start=None):
    run = runs_root / run_id
    run.mkdir(parents=True, exist_ok=True)
    started_days = ended_days_ago if started_days_ago is None else started_days_ago
    meta = {
        "schema_version": 1, "run": run_id, "lane": lane, "model": "gpt-6.2-sol", "effort": "high",
        "pool": "codex", "queued_seconds": 0, "sandbox": "workspace-write", "network": False,
        "repo": str(repo or (runs_root / "repo")), "base": "0" * 40,
        "worktree": str(worktree) if worktree else None,
        "worktree_root": str(worktree_root) if worktree_root else None,
        "host": "test", "parent": {"harness": "claude", "session_id": "parent"},
        "child": {"harness": "codex", "session_id": "child", "transcript_path": None},
        "pid": pid, "pgid": pid, "child_start": child_start,
        "runner_pid": runner_pid, "runner_start": runner_start,
        "started_at": _iso_days_ago(started_days),
        "decided_at": None if state == "running" else _iso_days_ago(ended_days_ago),
        "ended_at": None if state == "running" else _iso_days_ago(ended_days_ago),
        "state": state, "exit_code": 0 if state == "ok" else None,
        "tokens": None, "verification": runner.blank_verification(),
    }
    if gc_at is not None:
        meta["gc_at"] = gc_at
    (run / "meta.json").write_text(json.dumps(meta))
    (run / "brief.md").write_text("brief receipt\n")
    (run / "prompt.md").write_text("prompt receipt\n")
    (run / "schema.json").write_text("{}\n")
    (run / "result.json").write_text('{"summary":"ok"}\n')
    (run / "result.patch").write_text("diff --git a/x b/x\n")
    if lane == "audit":
        (run / "packet.md").write_text("packet receipt\n")
    if with_events:
        (run / "events.jsonl").write_bytes(b'{"type":"event"}\n' * 500)
    (run / "child").mkdir(exist_ok=True)
    if with_tmp:
        tmp = run / "child/tmp/venv"
        tmp.mkdir(parents=True, exist_ok=True)
        (tmp / "blob.bin").write_bytes(b"t" * 16384)
    if with_sessions:
        (run / "child/sessions").mkdir(exist_ok=True)
        (run / "child/sessions/transcript.jsonl").write_text("{}\n")
    if with_tree:
        tree = run / "tree/sub"
        tree.mkdir(parents=True, exist_ok=True)
        (tree / "file.txt").write_bytes(b"a" * 8192)
        (tree / "file.txt").chmod(0o444)
        tree.chmod(0o555)
        (run / "tree").chmod(0o555)
    if with_artifacts:
        for name in ("inputs.json", ".inputs.json.deadbeef", "input-0.tar", ".input-0.tar.1234",
                     "child-export.tar", ".child-export.tar.5678"):
            (run / name).write_bytes(b"x" * 4096)
    return run, meta


@pytest.mark.parametrize("lane,mode", [
    ("sol", "ok"), ("sol", "turn-failed"),
    ("neon", "ok"), ("neon", "agy-error"),
    ("ask-neon", "ok"),
    ("audit", "ok"), ("audit", "audit-block"),
])
def test_finish_removes_scratch_and_keeps_worktree_and_receipts(repo, environment, lane, mode):
    env, brief = environment
    env["FAKE_MODE"] = mode
    env["FAKE_WRITE_TMP"] = "1"
    if lane == "audit":
        candidate = git(repo, "rev-parse", "HEAD").decode().strip()
        brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic\n")
        p = invoke(environment, "audit", "--packet", brief, "--candidate", candidate, "--repo", repo)
    elif lane == "ask-neon":
        p = invoke(environment, "ask", "--model", "neon", "--brief", brief)
    else:
        p = invoke(environment, lane, "--repo", repo, "--brief", brief)
    expected_code = 0 if mode == "ok" else 1
    assert p.returncode == expected_code, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert not (run / "child/tmp").exists()
    assert not (run / "tree").exists()
    assert (run / "meta.json").is_file()
    assert (run / "brief.md").is_file()
    assert (run / "prompt.md").is_file()
    assert (run / "schema.json").is_file()
    assert (run / "events.jsonl").is_file()
    if lane == "audit":
        assert (run / "packet.md").is_file()
        assert (run / "result.json").is_file()
    if lane in {"sol", "neon"}:
        assert Path(meta["worktree"]).is_dir()
        assert (run / "result.patch").is_file()


def test_finish_removes_scratch_before_releasing_runner_lock(repo, environment, monkeypatch):
    env, brief = environment
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    original_remove = runner.remove_child_tmp
    lock_held_during_cleanup = []

    def check_lock_and_remove(run):
        import fcntl
        lock_fd = os.open(str(run / "runner.lock"), os.O_RDWR)
        try:
            # A second open file description trying LOCK_EX | LOCK_NB must block while runner_lock is held.
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_held_during_cleanup.append(False)
            except BlockingIOError:
                lock_held_during_cleanup.append(True)
        finally:
            os.close(lock_fd)
        return original_remove(run)

    monkeypatch.setattr(runner, "remove_child_tmp", check_lock_and_remove)
    rc = runner.main(["sol", "--repo", str(repo), "--brief", str(brief)])
    assert rc == 0
    assert lock_held_during_cleanup == [True]
    run, _ = last_run(environment)
    assert not (run / "child/tmp").exists()


def test_gc_scratch_only_prunes_scratch_respects_age_and_is_idempotent(repo, environment, tmp_path):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    wt = tmp_path / "worktrees" / f"{repo.name}-20261101T000000-sol-old"
    wt.parent.mkdir(parents=True, exist_ok=True)
    git(repo, "worktree", "add", "--detach", str(wt), "HEAD")

    # 20d old sol run: child/tmp + temp artifacts removed; worktree, receipts, and events.jsonl stay.
    old_run, _ = _make_synthetic_run(
        runs_root, "20261101T000000-sol-old", lane="sol", state="ok", ended_days_ago=20,
        worktree=wt, worktree_root=wt.parent, repo=repo, with_tmp=True, with_artifacts=True, with_sessions=True,
    )
    # 5d old audit run: tree/ + candidate.tar + child/tmp removed; events.jsonl and packet.md kept.
    mid_audit, _ = _make_synthetic_run(
        runs_root, "20261204T000000-audit-mid", lane="audit", state="blockers", ended_days_ago=5,
        with_tmp=True, with_tree=True, with_events=True,
    )
    (mid_audit / "candidate.tar").write_bytes(b"c" * 8192)
    # 0.2d (young) run: skipped by --older-than 1 completely.
    young_run, _ = _make_synthetic_run(
        runs_root, "20261209T100000-sol-young", lane="sol", state="ok", ended_days_ago=0.2,
        with_tmp=True, with_artifacts=True, with_events=True,
    )
    # 20d old already-gc'd run with only events.jsonl: untouched (events.jsonl is never pruned).
    old_gcd, _ = _make_synthetic_run(
        runs_root, "20261102T000000-ask-gcd", lane="ask", state="ok", ended_days_ago=20,
        gc_at=_iso_days_ago(19), with_events=True,
    )

    # Dry run reports what would go and bytes without touching disk or creating accept.lock.
    dry = invoke(environment, "gc", "--scratch-only", "--older-than", "1", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "20261101T000000-sol-old: would remove" in dry.stdout
    assert "child/tmp" in dry.stdout and "input-0.tar" in dry.stdout and "events.jsonl" not in dry.stdout
    assert "20261204T000000-audit-mid: would remove child/tmp, tree, candidate.tar" in dry.stdout
    assert "20261209T100000-sol-young" not in dry.stdout
    assert "20261102T000000-ask-gcd" not in dry.stdout
    assert "would be freed" in dry.stdout
    assert (old_run / "child/tmp").is_dir() and (old_run / "events.jsonl").is_file()
    assert (mid_audit / "tree").is_dir() and (mid_audit / "candidate.tar").is_file()
    assert (old_gcd / "events.jsonl").is_file()
    for r in (old_run, mid_audit, young_run, old_gcd):
        assert not (r / "accept.lock").exists()

    # Real run removes scratch, logs removed items and bytes, keeps receipts/worktree/young/events.jsonl.
    old_meta_mtime = (old_run / "meta.json").stat().st_mtime_ns
    real = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert real.returncode == 0, real.stdout + real.stderr
    assert "20261101T000000-sol-old: removed" in real.stdout
    assert "20261204T000000-audit-mid: removed child/tmp, tree, candidate.tar" in real.stdout
    assert "20261102T000000-ask-gcd" not in real.stdout
    assert "20261209T100000-sol-young" not in real.stdout
    assert "freed" in real.stdout

    assert not (old_run / "child/tmp").exists()
    assert (old_run / "events.jsonl").is_file()
    assert not (old_run / "input-0.tar").exists()
    assert not (old_run / "child-export.tar").exists()
    assert not (old_run / "inputs.json").exists()
    assert wt.is_dir()
    for receipt_name in ("meta.json", "result.json", "result.patch", "brief.md", "prompt.md", "schema.json"):
        assert (old_run / receipt_name).is_file()
    assert (old_run / "child/sessions/transcript.jsonl").is_file()
    assert (old_run / "meta.json").stat().st_mtime_ns == old_meta_mtime
    assert not json.loads((old_run / "meta.json").read_text()).get("gc_at")

    assert not (mid_audit / "tree").exists()
    assert not (mid_audit / "candidate.tar").exists()
    assert not (mid_audit / "child/tmp").exists()
    assert (mid_audit / "events.jsonl").is_file()
    assert (mid_audit / "packet.md").is_file()

    assert (young_run / "child/tmp").is_dir()  # < 1 day old
    assert (old_gcd / "events.jsonl").is_file()

    # Second invocation is strictly idempotent: zero rewrites, zero output, exit 0.
    mtimes_before = {r: (r / "meta.json").stat().st_mtime_ns for r in (old_run, mid_audit, young_run, old_gcd)}
    again = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert again.returncode == 0, again.stdout + again.stderr
    assert again.stdout == "" and again.stderr == ""
    for r, before in mtimes_before.items():
        assert (r / "meta.json").stat().st_mtime_ns == before

    # Without --older-than, even the young finished run loses its scratch (while keeping events.jsonl).
    no_age = invoke(environment, "gc", "--scratch-only")
    assert no_age.returncode == 0, no_age.stdout + no_age.stderr
    assert "20261209T100000-sol-young: removed" in no_age.stdout
    assert not (young_run / "child/tmp").exists()
    assert (young_run / "events.jsonl").is_file()
    assert not hasattr(runner, "EVENTS_RETENTION_DAYS")


def test_gc_scratch_only_settles_abandoned_and_respects_locks_and_live_pids(repo, environment):
    import fcntl
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)

    # 1. Abandoned run (state=running, lock free, dead pid, started 20d ago) -> settled & cleaned.
    dead_run, _ = _make_synthetic_run(
        runs_root, "20261108T000000-sol-abandoned", lane="sol", state="running",
        started_days_ago=20, with_tmp=True, with_events=True,
        runner_pid=999999, runner_start="dead-boot:1", pid=999998, child_start="dead-boot:2",
    )
    (dead_run / "runner.lock").write_text("")

    # 2. Live-locked running run -> skipped silently in sweep, refused on single-run.
    locked_run, _ = _make_synthetic_run(
        runs_root, "20261109T000000-sol-locked", lane="sol", state="running",
        started_days_ago=20, with_tmp=True, with_events=True,
    )
    (locked_run / "runner.lock").write_text("")

    # 3. Finished run whose runner.lock is STILL held (finishing window) -> skipped silently in sweep.
    finishing_run, _ = _make_synthetic_run(
        runs_root, "20261110T000000-sol-finishing", lane="sol", state="ok",
        ended_days_ago=20, with_tmp=True, with_events=True,
    )
    (finishing_run / "runner.lock").write_text("")

    # 4. Unlocked running run whose PID is still alive (orphaned child) -> skipped, untouched.
    live_pid_run, _ = _make_synthetic_run(
        runs_root, "20261111T000000-sol-livepid", lane="sol", state="running",
        started_days_ago=20, with_tmp=True, with_events=True,
        pid=os.getpid(), child_start=runner.process_start(os.getpid()),
    )
    (live_pid_run / "runner.lock").write_text("")

    # 5. Finished run whose accept.lock is held (e.g. concurrent `agent-run accept`) -> skipped non-blocking.
    accept_locked_run, _ = _make_synthetic_run(
        runs_root, "20261112T000000-sol-accepting", lane="sol", state="ok",
        ended_days_ago=20, with_tmp=True, with_events=True,
    )
    (accept_locked_run / "accept.lock").write_text("")

    with (
        (locked_run / "runner.lock").open("r+b") as lk1,
        (finishing_run / "runner.lock").open("r+b") as lk2,
        (accept_locked_run / "accept.lock").open("r+b") as lk3,
    ):
        fcntl.flock(lk1, fcntl.LOCK_EX)
        fcntl.flock(lk2, fcntl.LOCK_EX)
        fcntl.flock(lk3, fcntl.LOCK_EX)

        # Dry run sees only dead_run, does not settle dead_run on disk.
        dry = invoke(environment, "gc", "--scratch-only", "--older-than", "1", "--dry-run")
        assert dry.returncode == 0, dry.stdout + dry.stderr
        assert "20261108T000000-sol-abandoned: would remove child/tmp (" in dry.stdout
        assert "20261109T000000-sol-locked" not in dry.stdout
        assert "20261110T000000-sol-finishing" not in dry.stdout
        assert "20261111T000000-sol-livepid" not in dry.stdout
        assert "20261112T000000-sol-accepting" not in dry.stdout
        assert json.loads((dead_run / "meta.json").read_text())["state"] == "running"

        # Real sweep settles dead_run and removes its scratch, skips the other four cleanly (exit 0).
        real = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
        assert real.returncode == 0, real.stdout + real.stderr
        assert "20261108T000000-sol-abandoned: removed child/tmp (" in real.stdout
        assert json.loads((dead_run / "meta.json").read_text())["state"] == "abandoned"
        assert not (dead_run / "child/tmp").exists()
        assert (dead_run / "events.jsonl").is_file()

        for untouched in (locked_run, finishing_run, live_pid_run):
            assert (untouched / "child/tmp").is_dir()
            assert (untouched / "events.jsonl").is_file()
            assert not (untouched / "accept.lock").exists()
        assert (accept_locked_run / "child/tmp").is_dir()
        assert (accept_locked_run / "events.jsonl").is_file()
        assert json.loads((live_pid_run / "meta.json").read_text())["state"] == "running"

        # Single-run --scratch-only refuses an active locked run and an accept-locked run without blocking.
        single = invoke(environment, "gc", locked_run.name, "--scratch-only")
        assert single.returncode == 1 and "running worker" in single.stderr
        single_accept = invoke(environment, "gc", accept_locked_run.name, "--scratch-only")
        assert single_accept.returncode == 1 and "busy" in single_accept.stderr

        # Second sweep does nothing and prints nothing.
        second = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
        assert second.returncode == 0 and second.stdout == "" and second.stderr == ""


def test_gc_scratch_only_never_follows_symlinks_out_of_root(environment, tmp_path):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("keep me")
    outside_ev = tmp_path / "outside-events.jsonl"
    outside_ev.write_text("keep events")

    # Run 1: child/tmp is a symlink to outside; events.jsonl is left untouched.
    r1, _ = _make_synthetic_run(runs_root, "20261101T000000-sol-link1", ended_days_ago=20, with_events=False)
    (r1 / "child/tmp").symlink_to(outside, target_is_directory=True)
    (r1 / "events.jsonl").symlink_to(outside_ev)

    # Run 2: child/tmp contains a directory symlink to outside.
    r2, _ = _make_synthetic_run(runs_root, "20261102T000000-sol-link2", ended_days_ago=20, with_tmp=True)
    (r2 / "child/tmp/escape").symlink_to(outside, target_is_directory=True)

    # Run 3: child itself is a symlink to outside.
    r3, _ = _make_synthetic_run(runs_root, "20261103T000000-sol-link3", ended_days_ago=5)
    (r3 / "child").rmdir()
    (r3 / "child").symlink_to(outside, target_is_directory=True)

    # Run 4: audit tree is a symlink to outside -> refused, while candidate.tar & child/tmp are STILL removed!
    r4, _ = _make_synthetic_run(runs_root, "20261104T000000-audit-link4", lane="audit", ended_days_ago=5, with_tmp=True)
    (r4 / "tree").symlink_to(outside, target_is_directory=True)
    (r4 / "candidate.tar").write_bytes(b"t" * 4096)

    dry = invoke(environment, "gc", "--scratch-only", "--dry-run")
    assert dry.returncode == 1
    assert "unsafe audit tree target" in dry.stderr
    assert "20261104T000000-audit-link4: would remove child/tmp, candidate.tar" in dry.stdout
    assert (outside / "secret.txt").read_text() == "keep me"
    assert outside_ev.read_text() == "keep events"

    real = invoke(environment, "gc", "--scratch-only")
    assert real.returncode == 1
    assert "unsafe audit tree target" in real.stderr
    assert "20261104T000000-audit-link4: removed child/tmp, candidate.tar" in real.stdout
    assert "gc --scratch-only: 3 runs," in real.stdout
    assert not (r1 / "child/tmp").is_symlink()
    assert (r1 / "events.jsonl").is_symlink()  # events.jsonl never pruned
    assert not (r2 / "child/tmp").exists()
    assert not (r4 / "child/tmp").exists()
    assert not (r4 / "candidate.tar").exists()
    assert (outside / "secret.txt").read_text() == "keep me"
    assert outside_ev.read_text() == "keep events"


def test_gc_plain_older_than_skips_gc_at_and_supports_dry_run_and_empty_home(repo, environment):
    env, brief = environment
    # Missing AGENT_RUN_HOME exits 0 cleanly for sweeps.
    assert not Path(env["AGENT_RUN_HOME"]).exists()
    empty_scratch = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert empty_scratch.returncode == 0 and empty_scratch.stdout == ""
    empty_plain = invoke(environment, "gc", "--older-than", "1")
    assert empty_plain.returncode == 0 and empty_plain.stdout == ""

    p = invoke(environment, "sol", "--repo", repo, "--brief", brief)
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)

    # Plain gc --dry-run reports worktree without removing it or setting gc_at.
    dry = invoke(environment, "gc", "--older-than", "0", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"gc {meta['run']}: would remove worktree" in dry.stdout
    assert Path(meta["worktree"]).is_dir()
    assert not json.loads((run / "meta.json").read_text()).get("gc_at")

    # First plain gc --older-than removes worktree and sets gc_at.
    first = invoke(environment, "gc", "--older-than", "0")
    assert first.returncode == 0, first.stdout + first.stderr
    assert f"gc {meta['run']}" in first.stdout
    assert not Path(meta["worktree"]).exists()
    gc_at_first = json.loads((run / "meta.json").read_text())["gc_at"]
    mtime_first = (run / "meta.json").stat().st_mtime_ns

    # Second plain gc --older-than skips already-gc'd run: no rewrite, no output, exit 0.
    second = invoke(environment, "gc", "--older-than", "0")
    assert second.returncode == 0, second.stdout + second.stderr
    assert second.stdout == "" and second.stderr == ""
    assert json.loads((run / "meta.json").read_text())["gc_at"] == gc_at_first
    assert (run / "meta.json").stat().st_mtime_ns == mtime_first


def test_scratch_removal_never_modifies_non_dirs_and_hardens_dir_chmod(environment, tmp_path, monkeypatch):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)

    # External read-only file hardlinked into child/tmp (both as a nested file and as top-level child/tmp).
    outside_a = tmp_path / "outside-a.txt"
    outside_b = tmp_path / "outside-b.txt"
    outside_a.write_text("precious-a")
    outside_b.write_text("precious-b")
    outside_a.chmod(0o444)
    outside_b.chmod(0o444)

    r1, _ = _make_synthetic_run(runs_root, "20261101T000000-sol-hardlink1", ended_days_ago=5, with_tmp=False)
    (r1 / "child/tmp/sub").mkdir(parents=True)
    os.link(outside_a, r1 / "child/tmp/sub/hl.txt")
    (r1 / "child/tmp/sub").chmod(0o555)

    r2, _ = _make_synthetic_run(runs_root, "20261102T000000-sol-hardlink2", ended_days_ago=5, with_tmp=False)
    os.link(outside_b, r2 / "child/tmp")

    chflags_calls = []
    chmod_calls = []
    real_chmod = os.chmod

    def spy_chflags(name, value, **kwargs):
        chflags_calls.append(name)

    def spy_chmod(path, mode, *args, **kwargs):
        chmod_calls.append((path, mode, kwargs))
        return real_chmod(path, mode, *args, **kwargs)

    monkeypatch.setattr(runner.os, "chflags", spy_chflags, raising=False)
    monkeypatch.setattr(runner.os, "supports_dir_fd", runner.os.supports_dir_fd | {spy_chflags})
    monkeypatch.setattr(runner.os, "chmod", spy_chmod)

    for r in (r1, r2):
        with runner.pin_directory(r) as pinned:
            removed, freed, errors = runner.gc_scratch_run(pinned, raise_on_active=True)
            assert removed == ["child/tmp"] and freed > 0 and not errors

    # Non-directories (hl.txt, top-level hardlink tmp) were NEVER chflagged or chmodded.
    assert "hl.txt" not in chflags_calls
    assert not any(str(p) in ("hl.txt", "tmp") for p, _, _ in chmod_calls)
    assert (outside_a.stat().st_mode & 0o777) == 0o444 and outside_a.read_text() == "precious-a"
    assert (outside_b.stat().st_mode & 0o777) == 0o444 and outside_b.read_text() == "precious-b"

    # chmod_dir refuses symlinks and regular files (hardlinks) without modifying targets.
    outside_dir = tmp_path / "outside-dir"
    outside_dir.mkdir()
    outside_dir.chmod(0o555)
    probe = tmp_path / "probe"
    probe.mkdir()
    (probe / "sym").symlink_to(outside_dir)
    os.link(outside_a, probe / "hardlink")
    pfd = os.open(probe, os.O_RDONLY | os.O_DIRECTORY)
    try:
        with pytest.raises(OSError):
            runner.chmod_dir(pfd, "sym", 0o700)
        with pytest.raises(NotADirectoryError):
            runner.chmod_dir(pfd, "hardlink", 0o700)
    finally:
        os.close(pfd)
    assert (outside_dir.stat().st_mode & 0o777) == 0o555
    assert (outside_a.stat().st_mode & 0o777) == 0o444
    outside_dir.chmod(0o755)
    outside_a.chmod(0o644)
    outside_b.chmod(0o644)


def test_finish_skips_scratch_removal_when_stop_group_unconfirmed(repo, environment, monkeypatch):
    env, brief = environment
    env["FAKE_MODE"] = "sleep"
    env["FAKE_WRITE_TMP"] = "1"
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    orphan_procs = []

    def fail_stop_group(proc, expected, grace_seconds=10):
        orphan_procs.append(proc)
        return False

    monkeypatch.setattr(runner, "stop_group", fail_stop_group)
    rc = runner.main(["sol", "--repo", str(repo), "--brief", str(brief), "--timeout", "0.3"])
    assert rc == 1
    run, meta = last_run(environment)
    assert "unverified" in meta.get("cancel_note", "")
    # Finish cleanup was skipped because child process group was not confirmed stopped.
    assert (run / "child/tmp").is_dir()

    # Stop the synthetic child so gc --scratch-only can take it later.
    for proc in orphan_procs:
        proc.kill()
        proc.wait(timeout=5)
    gc = invoke(environment, "gc", "--scratch-only")
    assert gc.returncode == 0, gc.stdout + gc.stderr
    assert not (run / "child/tmp").exists()


def test_finish_cleans_leftover_candidate_tar_and_isolates_artifact_failures(repo, environment, monkeypatch):
    env, brief = environment
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic\n")
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    # Plant a leftover candidate.tar during remove_audit_tree and fail remove_child_tmp:
    # both tree/ and candidate.tar must still be removed independently on finish.
    orig_remove_audit = runner.remove_audit_tree

    def fail_tmp(_run):
        raise PermissionError("simulated tmp error")

    def plant_tar_and_remove_tree(run):
        runner.atomic_bytes(run / "candidate.tar", b"leftover tar bytes")
        return orig_remove_audit(run)

    monkeypatch.setattr(runner, "remove_child_tmp", fail_tmp)
    monkeypatch.setattr(runner, "remove_audit_tree", plant_tar_and_remove_tree)

    rc = runner.main(["audit", "--packet", str(brief), "--candidate", candidate, "--repo", str(repo)])
    assert rc == 0
    run, _ = last_run(environment)
    assert not (run / "tree").exists()
    assert not (run / "candidate.tar").exists()


def test_gc_scratch_only_lock_order_accept_before_runner(environment, monkeypatch):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    run, _ = _make_synthetic_run(runs_root, "20261101T000000-sol-order", ended_days_ago=5, with_tmp=True)
    (run / "runner.lock").write_text("")

    lock_events = []
    real_open_lock = runner.open_lock
    real_flock = runner.fcntl.flock
    fd_names = {}

    def spy_open_lock(path, *args, **kwargs):
        f = real_open_lock(path, *args, **kwargs)
        fd_names[f.fileno()] = path.name
        return f

    def spy_flock(f, op):
        name = fd_names.get(f.fileno())
        if name:
            lock_events.append((name, bool(op & runner.fcntl.LOCK_NB)))
        return real_flock(f, op)

    monkeypatch.setattr(runner, "open_lock", spy_open_lock)
    monkeypatch.setattr(runner.fcntl, "flock", spy_flock)

    with runner.pin_directory(run) as pinned:
        removed, freed, errors = runner.gc_scratch_run(pinned, raise_on_active=True)
    assert removed == ["child/tmp"] and freed > 0 and not errors
    # After the initial runner.lock probe, canonical non-blocking order is accept.lock then runner.lock.
    assert lock_events[-2:] == [("accept.lock", True), ("runner.lock", True)]


def test_gc_help_documents_scratch_only_and_dry_run(environment):
    root_help = invoke(environment, "--help")
    assert root_help.returncode == 0 and "--scratch-only" in root_help.stdout
    gc_help = invoke(environment, "gc", "--help")
    assert gc_help.returncode == 0
    assert "--scratch-only" in gc_help.stdout
    assert "--dry-run" in gc_help.stdout
    assert "candidate.tar" in gc_help.stdout
    assert "14d" not in gc_help.stdout


def test_gc_scratch_only_skips_settled_unconfirmed_stop_while_child_alive(environment):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)

    # Spawn two live child processes in their own process groups.
    child1 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    child2 = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)
    try:
        r_cancel_note, meta1 = _make_synthetic_run(
            runs_root, "20261101T000000-sol-timeout-unstopped", lane="sol", state="timeout",
            ended_days_ago=5, with_tmp=True,
            pid=child1.pid, child_start=runner.process_start(child1.pid),
        )
        meta1.update(pgid=child1.pid, cancel_note=f"child pid {child1.pid} unverified; stop it by hand")
        (r_cancel_note / "meta.json").write_text(json.dumps(meta1))
        (r_cancel_note / "runner.lock").write_text("")

        r_unstopped_marker, meta2 = _make_synthetic_run(
            runs_root, "20261102T000000-sol-cancelled-unstopped", lane="sol", state="cancelled",
            ended_days_ago=5, with_tmp=True,
            pid=999997, child_start=runner.process_start(child2.pid),
        )
        meta2.update(pgid=child2.pid, child_unstopped=True)
        (r_unstopped_marker / "meta.json").write_text(json.dumps(meta2))
        (r_unstopped_marker / "runner.lock").write_text("")

        # Both dry-run and real sweep skip settled runs whose unconfirmed-stop child/pgid is still alive.
        dry = invoke(environment, "gc", "--scratch-only", "--older-than", "1", "--dry-run")
        assert dry.returncode == 0 and dry.stdout == ""
        sweep = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
        assert sweep.returncode == 0 and sweep.stdout == ""
        assert (r_cancel_note / "child/tmp").is_dir()
        assert (r_unstopped_marker / "child/tmp").is_dir()

        # Single-run --scratch-only refuses while the surviving child is alive.
        single = invoke(environment, "gc", r_cancel_note.name, "--scratch-only")
        assert single.returncode == 1 and "running worker" in single.stderr
        assert (r_cancel_note / "child/tmp").is_dir()
    finally:
        for proc in (child1, child2):
            proc.kill()
            proc.wait(timeout=5)

    # Once the children are dead, gc --scratch-only cleans both runs.
    after = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert after.returncode == 0, after.stdout + after.stderr
    assert not (r_cancel_note / "child/tmp").exists()
    assert not (r_unstopped_marker / "child/tmp").exists()


def test_plain_gc_never_modifies_non_dirs_and_continues_on_unremovable_entry(environment, tmp_path, monkeypatch, capsys):
    from types import SimpleNamespace
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)

    outside = tmp_path / "outside-flagged.txt"
    outside.write_text("precious-external")
    outside.chmod(0o444)

    # Case 1: Hardlink to an external file with UF_NODUMP-style st_flags where unlink succeeds.
    r1, _ = _make_synthetic_run(runs_root, "20261101T000000-sol-plain-hl1", ended_days_ago=5, with_tmp=False)
    (r1 / "child/tmp/sub").mkdir(parents=True)
    os.link(outside, r1 / "child/tmp/sub/hl.txt")

    # Case 2: Hardlink whose unlink fails (e.g. UF_IMMUTABLE); sibling files must still be removed.
    r2, _ = _make_synthetic_run(runs_root, "20261102T000000-sol-plain-hl2", ended_days_ago=5, with_tmp=False)
    (r2 / "child/tmp/sub").mkdir(parents=True)
    os.link(outside, r2 / "child/tmp/sub/stuck.txt")
    (r2 / "child/tmp/sub/removable.txt").write_text("bye1")
    (r2 / "child/tmp/other.txt").write_text("bye2")

    chflags_calls = []
    lchflags_calls = []
    chmod_calls = []
    orig_stat = runner.os.stat
    orig_chmod = runner.os.chmod
    orig_unlink = runner.os.unlink

    def fake_stat(path, *args, **kwargs):
        st = orig_stat(path, *args, **kwargs)
        if str(path) in {"hl.txt", "stuck.txt"} and kwargs.get("dir_fd") is not None:
            fields = {k: getattr(st, k) for k in dir(st) if k.startswith("st_")}
            fields["st_flags"] = 2
            return SimpleNamespace(**fields)
        return st

    def spy_chflags(name, value, **kwargs):
        chflags_calls.append(str(name))
        raise TypeError("simulate Darwin fallback")

    def spy_lchflags(path, value):
        lchflags_calls.append(str(path))

    def spy_chmod(path, mode, *args, **kwargs):
        chmod_calls.append(str(path))
        return orig_chmod(path, mode, *args, **kwargs)

    def fail_stuck_unlink(path, *args, **kwargs):
        if str(path) == "stuck.txt":
            raise PermissionError("immutable file")
        return orig_unlink(path, *args, **kwargs)

    monkeypatch.setattr(runner.os, "stat", fake_stat)
    monkeypatch.setattr(runner.os, "chflags", spy_chflags, raising=False)
    monkeypatch.setattr(runner.os, "lchflags", spy_lchflags, raising=False)
    monkeypatch.setattr(runner.os, "chmod", spy_chmod)
    monkeypatch.setattr(runner.os, "unlink", fail_stuck_unlink)

    with runner.pin_directory(r1) as pinned:
        runner.gc_run(pinned, {"state": "ok", "run": r1.name})
    assert not (r1 / "child/tmp").exists()

    with runner.pin_directory(r2) as pinned:
        with pytest.raises(RuntimeError, match="temporary cleanup"):
            runner.gc_run(pinned, {"state": "ok", "run": r2.name})
    err_text = capsys.readouterr().err
    assert "stuck.txt" in err_text
    assert not (r2 / "child/tmp/sub/removable.txt").exists()
    assert not (r2 / "child/tmp/other.txt").exists()
    assert (r2 / "child/tmp/sub/stuck.txt").exists()
    assert not json.loads((r2 / "meta.json").read_text()).get("gc_at")

    assert not any(name in {"hl.txt", "stuck.txt"} for name in chflags_calls)
    assert not lchflags_calls
    assert not any(Path(p).name in {"hl.txt", "stuck.txt"} for p in chmod_calls)
    assert (outside.stat().st_mode & 0o777) == 0o444 and outside.read_text() == "precious-external"
    outside.chmod(0o644)


def test_finish_removes_scratch_before_publishing_finished_receipt(repo, environment, monkeypatch, capsys):
    import fcntl
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    env["FAKE_WRITE_TMP"] = "1"
    for k, v in env.items():
        monkeypatch.setenv(k, v)

    orig_remove_tmp = runner.remove_child_tmp
    observed_states = []

    def inspect_during_cleanup(run):
        meta_on_disk = json.loads(runner.read_bytes(run / "meta.json"))
        lock_fd = os.open(str(run / "runner.lock"), os.O_RDWR)
        try:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                lock_held = False
            except BlockingIOError:
                lock_held = True
        finally:
            os.close(lock_fd)
        observed_states.append((meta_on_disk["state"], lock_held, (run / "result.json").exists()))
        return orig_remove_tmp(run)

    monkeypatch.setattr(runner, "remove_child_tmp", inspect_during_cleanup)
    rc = runner.main(["sol", "--repo", str(repo), "--brief", str(brief)])
    assert rc == 0
    assert observed_states == [("running", True, True)]
    run, meta = last_run(environment)
    assert meta["state"] == "ok" and not (run / "child/tmp").exists()

    # After finish, accept --no-check succeeds cleanly (runner.lock is already released).
    acc = invoke(environment, "accept", meta["run"], "--no-check")
    assert acc.returncode == 0, acc.stdout + acc.stderr

    # Audit lane: neither finished meta.json nor result.json is published during scratch cleanup,
    # and a cleanup failure is logged without changing the final receipt.
    observed_states.clear()
    monkeypatch.setenv("FAKE_MODE", "ok")
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    brief.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic\n")

    def fail_audit_tmp(run):
        meta_on_disk = json.loads(runner.read_bytes(run / "meta.json"))
        observed_states.append((meta_on_disk["state"], (run / "result.json").exists()))
        raise PermissionError("simulated finish tmp failure")

    monkeypatch.setattr(runner, "remove_child_tmp", fail_audit_tmp)
    rc_audit = runner.main(["audit", "--packet", str(brief), "--candidate", candidate, "--repo", str(repo)])
    assert rc_audit == 0
    assert observed_states == [("running", False)]
    audit_run = next(p.parent for p in Path(env["AGENT_RUN_HOME"]).glob("*-audit-*/meta.json"))
    audit_meta = json.loads((audit_run / "meta.json").read_text())
    assert audit_meta["state"] == "ok"
    assert (audit_run / "result.json").is_file()
    assert not (audit_run / "tree").exists()
    assert "scratch cleanup failed" in capsys.readouterr().err


def test_plain_gc_refuses_and_sweep_skips_unconfirmed_stop_with_live_child(repo, environment):
    import datetime as dt
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    env["FAKE_WRITE_TMP"] = "1"
    # Launch a real worker run so we have a real registered worktree.
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "unstopped-plain-gc")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    assert worktree.is_dir()
    (run_dir / "child/tmp").mkdir(parents=True, exist_ok=True)
    (run_dir / "child/tmp/scratch.bin").write_bytes(b"keep-while-alive" * 64)

    # Also create a second settled run with child_unstopped marker and an old ended_at.
    runs_root = Path(env["AGENT_RUN_HOME"])
    r_marker, m_marker = _make_synthetic_run(
        runs_root, "20261101T000001-sol-unstopped-marker", ended_days_ago=5, with_tmp=True
    )

    # Spawn a real sleeper in its own process group as the surviving child.
    sleeper = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        start_new_session=True,
    )
    try:
        start_token = runner.process_start(sleeper.pid)
        old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)).isoformat()
        meta.update(
            state="timeout",
            ended_at=old_ts,
            decided_at=old_ts,
            pid=sleeper.pid,
            pgid=sleeper.pid,
            child_start=start_token,
            cancel_note=f"child pid {sleeper.pid} unverified; stop it by hand",
        )
        (run_dir / "meta.json").write_text(json.dumps(meta))

        m_marker.update(
            state="timeout",
            pid=sleeper.pid,
            pgid=sleeper.pid,
            child_start=start_token,
            child_unstopped=True,
        )
        (r_marker / "meta.json").write_text(json.dumps(m_marker))

        # Plain `gc ID` must refuse while child pid/pgid is alive, preserving worktree and child/tmp.
        gc_id = invoke(environment, "gc", meta["run"])
        assert gc_id.returncode != 0
        assert "running worker" in gc_id.stderr.lower()
        assert worktree.is_dir()
        assert (run_dir / "child/tmp/scratch.bin").is_file()
        assert not json.loads((run_dir / "meta.json").read_text()).get("gc_at")

        # Plain `gc --older-than 1` sweep must skip both without failing, preserving worktree and scratch.
        gc_sweep = invoke(environment, "gc", "--older-than", "1")
        assert gc_sweep.returncode == 0, gc_sweep.stdout + gc_sweep.stderr
        assert worktree.is_dir()
        assert (run_dir / "child/tmp/scratch.bin").is_file()
        assert (r_marker / "child/tmp").is_dir()
        assert not json.loads((run_dir / "meta.json").read_text()).get("gc_at")
        assert not json.loads((r_marker / "meta.json").read_text()).get("gc_at")
    finally:
        sleeper.terminate()
        sleeper.wait(timeout=10)

    # Once the child pid and process group are gone, plain `gc ID` succeeds and cleans up both.
    gc_after = invoke(environment, "gc", meta["run"])
    assert gc_after.returncode == 0, gc_after.stdout + gc_after.stderr
    assert not worktree.exists()
    assert not (run_dir / "child/tmp").exists()
    assert json.loads((run_dir / "meta.json").read_text()).get("gc_at")

    # Sweep also cleans up the child_unstopped run now that the child is dead.
    gc_sweep_after = invoke(environment, "gc", "--older-than", "1")
    assert gc_sweep_after.returncode == 0, gc_sweep_after.stdout + gc_sweep_after.stderr
    assert not (r_marker / "child/tmp").exists()
    assert json.loads((r_marker / "meta.json").read_text()).get("gc_at")


def test_gc_modes_scan_proc_for_cwd_root_fd_in_run_and_worktree(repo, environment, tmp_path, monkeypatch):
    import datetime as dt
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "proc-ref-guard")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    old_ts = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)).isoformat()
    meta.update(ended_at=old_ts, decided_at=old_ts)
    (run_dir / "meta.json").write_text(json.dumps(meta))
    (run_dir / "child/tmp").mkdir(parents=True, exist_ok=True)
    (run_dir / "child/tmp/data.txt").write_text("inspecting")

    # 1. Real subprocess holding cwd inside child/tmp protects the run across ALL gc modes.
    holder_cwd = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=str(run_dir / "child/tmp"),
    )
    try:
        # gc --scratch-only ID refuses
        r1 = invoke(environment, "gc", "--scratch-only", meta["run"])
        assert r1.returncode != 0 and "live process" in r1.stderr.lower()
        assert (run_dir / "child/tmp/data.txt").is_file()

        # gc --scratch-only --older-than 1 sweep skips cleanly (exit 0)
        r2 = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
        assert r2.returncode == 0, r2.stdout + r2.stderr
        assert (run_dir / "child/tmp/data.txt").is_file()

        # plain gc --dry-run ID refuses
        r3 = invoke(environment, "gc", "--dry-run", meta["run"])
        assert r3.returncode != 0 and "live process" in r3.stderr.lower()

        # plain gc ID refuses and keeps worktree + scratch
        r4 = invoke(environment, "gc", meta["run"])
        assert r4.returncode != 0 and "live process" in r4.stderr.lower()
        assert worktree.is_dir() and (run_dir / "child/tmp/data.txt").is_file()

        # plain gc --older-than 1 sweep skips cleanly
        r5 = invoke(environment, "gc", "--older-than", "1")
        assert r5.returncode == 0, r5.stdout + r5.stderr
        assert worktree.is_dir() and (run_dir / "child/tmp/data.txt").is_file()
    finally:
        holder_cwd.terminate()
        holder_cwd.wait(timeout=10)

    # 2. Real subprocess holding an open fd inside the worktree also blocks gc.
    wt_file = worktree / "inspect.txt"
    wt_file.write_text("open")
    holder_fd = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; f = open(sys.argv[1]); time.sleep(60)", str(wt_file)],
    )
    try:
        # Wait briefly until the child opens the file.
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if runner._run_has_proc_refs(run_dir, meta):
                break
            time.sleep(0.05)
        assert runner._run_has_proc_refs(run_dir, meta)

        r_wt = invoke(environment, "gc", meta["run"])
        assert r_wt.returncode != 0 and "live process" in r_wt.stderr.lower()
        assert worktree.is_dir() and (run_dir / "child/tmp/data.txt").is_file()

        r_wt_scratch = invoke(environment, "gc", "--scratch-only", meta["run"])
        assert r_wt_scratch.returncode != 0 and "live process" in r_wt_scratch.stderr.lower()
        assert (run_dir / "child/tmp/data.txt").is_file()
    finally:
        holder_fd.terminate()
        holder_fd.wait(timeout=10)

    # 3. Synthetic /proc test verifies /proc/<pid>/root reference is also detected.
    fake_proc = tmp_path / "fake-proc"
    (fake_proc / "99999").mkdir(parents=True)
    os.symlink(str(run_dir), fake_proc / "99999/root")
    assert runner._run_has_proc_refs(run_dir, meta, proc_root=fake_proc) is True
    os.unlink(fake_proc / "99999/root")
    assert runner._run_has_proc_refs(run_dir, meta, proc_root=fake_proc) is False

    # 4. Once no process references run_dir or worktree, plain gc succeeds.
    r_ok = invoke(environment, "gc", meta["run"])
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr
    assert not worktree.exists() and not (run_dir / "child/tmp").exists()


def test_accept_refuses_when_runner_lock_held_and_changes_nothing(repo, environment):
    import fcntl
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "accept-finishing")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    assert meta["state"] == "ok"
    assert (run_dir / "runner.lock").exists()
    meta_before = (run_dir / "meta.json").read_text()
    status_before = git(repo, "status", "--porcelain")

    # Hold runner.lock (simulating runner still finishing append_index after publishing state=ok).
    with (run_dir / "runner.lock").open("r+b") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        acc = invoke(environment, "accept", meta["run"], "--no-check")
        assert acc.returncode != 0
        assert "run still finishing; retry" in acc.stderr
        # Target repo index/worktree and run receipt must be completely untouched.
        assert git(repo, "status", "--porcelain") == status_before
        assert (run_dir / "meta.json").read_text() == meta_before
        assert Path(meta["worktree"]).is_dir()

        # Even --keep refuses while runner.lock is held.
        acc_keep = invoke(environment, "accept", meta["run"], "--no-check", "--keep")
        assert acc_keep.returncode != 0
        assert "run still finishing; retry" in acc_keep.stderr
        assert git(repo, "status", "--porcelain") == status_before
        assert (run_dir / "meta.json").read_text() == meta_before

    # Once runner.lock is released, accept succeeds cleanly (including default GC).
    acc_ok = invoke(environment, "accept", meta["run"], "--no-check")
    assert acc_ok.returncode == 0, acc_ok.stdout + acc_ok.stderr
    assert not Path(meta["worktree"]).exists()
    final_meta = json.loads((run_dir / "meta.json").read_text())
    assert final_meta["accept"]["outcome"] == "accepted"
    assert final_meta.get("gc_at")


def test_verify_sets_transcript_verified_only_on_verified_runs(repo, environment):
    env, brief = environment
    runs_root = Path(env["AGENT_RUN_HOME"])

    def meta_by_name(suffix):
        matches = list(runs_root.glob(f"*-{suffix}/meta.json"))
        assert len(matches) == 1
        return json.loads(matches[0].read_text())

    # Verified Codex worker -> transcript_verified is True.
    env["FAKE_MODE"] = "ok"
    p_codex = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "tv-codex-ok")
    assert p_codex.returncode == 0, p_codex.stdout + p_codex.stderr
    m_codex = meta_by_name("tv-codex-ok")
    assert m_codex["state"] == "ok" and m_codex["child"]["transcript_verified"] is True

    # Failed Codex worker (turn-failed) -> transcript_verified is False.
    env["FAKE_MODE"] = "turn-failed"
    p_codex_fail = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "tv-codex-fail")
    assert p_codex_fail.returncode == 1
    m_codex_fail = meta_by_name("tv-codex-fail")
    assert m_codex_fail["child"]["transcript_verified"] is False

    # Unverified Codex worker (wrong-turn) -> transcript_verified is False.
    env["FAKE_MODE"] = "wrong-turn"
    p_codex_unv = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "tv-codex-unv")
    assert p_codex_unv.returncode == 1
    m_codex_unv = meta_by_name("tv-codex-unv")
    assert m_codex_unv["state"] == "unverified" and m_codex_unv["child"]["transcript_verified"] is False

    # Verified Claude consult -> transcript_verified is True.
    env["FAKE_MODE"] = "ok"
    p_claude = invoke(environment, "ask", "--model", "opus", "--brief", brief, "--name", "tv-claude-ok")
    assert p_claude.returncode == 0, p_claude.stdout + p_claude.stderr
    m_claude = meta_by_name("tv-claude-ok")
    assert m_claude["state"] == "ok" and m_claude["child"]["transcript_verified"] is True

    # Verified Antigravity worker -> transcript_verified is True.
    p_agy = invoke(environment, "neon", "--repo", repo, "--brief", brief, "--name", "tv-agy-ok")
    assert p_agy.returncode == 0, p_agy.stdout + p_agy.stderr
    m_agy = meta_by_name("tv-agy-ok")
    assert m_agy["state"] == "ok" and m_agy["child"]["transcript_verified"] is True

    # Failed Antigravity worker (agy-error) -> transcript_verified is False.
    env["FAKE_MODE"] = "agy-error"
    p_agy_fail = invoke(environment, "neon", "--repo", repo, "--brief", brief, "--name", "tv-agy-fail")
    assert p_agy_fail.returncode == 1
    m_agy_fail = meta_by_name("tv-agy-fail")
    assert m_agy_fail["child"]["transcript_verified"] is False

    # Unverified Antigravity worker (agy-wrong-model) -> transcript_verified is False.
    env["FAKE_MODE"] = "agy-wrong-model"
    p_agy_unv = invoke(environment, "neon", "--repo", repo, "--brief", brief, "--name", "tv-agy-unv")
    assert p_agy_unv.returncode == 1
    m_agy_unv = meta_by_name("tv-agy-unv")
    assert m_agy_unv["state"] == "unverified" and m_agy_unv["child"]["transcript_verified"] is False


def test_gc_scratch_only_prunes_verified_run_owned_transcripts_after_7d(environment):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    codex_home = Path(env["CODEX_HOME"])
    claude_home = Path(env["CLAUDE_CONFIG_DIR"])
    agy_dir = Path(env["AGENT_RUN_AGY_HOME"])

    # --- Harness top-level and interactive files that must NEVER be touched ---
    codex_auth = codex_home / "auth.json"
    codex_auth.parent.mkdir(parents=True, exist_ok=True)
    codex_auth.write_text('{"token":"keep"}\n')
    codex_interactive = codex_home / "sessions/2026/11/01/rollout-2026-11-01T00-00-00-99999999-9999-4999-8999-999999999999.jsonl"
    codex_interactive.parent.mkdir(parents=True, exist_ok=True)
    codex_interactive.write_bytes(b"interactive-codex" * 200)

    claude_settings = claude_home / "settings.json"
    claude_settings.parent.mkdir(parents=True, exist_ok=True)
    claude_settings.write_text('{"theme":"keep"}\n')
    claude_proj = claude_home / "projects/-srv-repo"
    claude_proj.mkdir(parents=True, exist_ok=True)
    claude_idx = claude_proj / "sessions-index.json"
    claude_idx.write_text("{}\n")
    claude_int_id = "88888888-8888-4888-8888-888888888888"
    claude_int_jsonl = claude_proj / f"{claude_int_id}.jsonl"
    claude_int_jsonl.write_bytes(b"interactive-claude" * 200)
    claude_int_dir = claude_proj / claude_int_id
    claude_int_dir.mkdir()
    (claude_int_dir / "note.txt").write_text("keep")

    agy_dir.mkdir(parents=True, exist_ok=True)
    agy_token = agy_dir / "antigravity-oauth-token"
    agy_token.write_text("secret-token\n")
    agy_settings = agy_dir / "settings.json"
    agy_settings.write_text("{}\n")
    agy_summaries = agy_dir / "conversation_summaries.db"
    agy_summaries.write_bytes(b"summaries" * 100)
    agy_history = agy_dir / "history.jsonl"
    agy_history.write_text("{}\n")
    agy_int_id = "77777777-7777-4777-8777-777777777777"
    agy_int_db = agy_dir / "conversations" / f"{agy_int_id}.db"
    agy_int_db.parent.mkdir(parents=True, exist_ok=True)
    agy_int_db.write_bytes(b"interactive-db" * 200)
    agy_int_brain = agy_dir / "brain" / agy_int_id
    agy_int_brain.mkdir(parents=True, exist_ok=True)
    (agy_int_brain / "plan.md").write_text("keep")

    # --- 1. Verified >7d Codex run ---
    cid_codex = "11111111-1111-4111-8111-111111111111"
    codex_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T01-00-00-{cid_codex}.jsonl"
    codex_rollout.write_bytes(b"c" * 16384)
    r_codex, m_codex = _make_synthetic_run(runs_root, "20261101T010000-sol-old", lane="sol", state="ok", ended_days_ago=10)
    m_codex["child"] = {"harness": "codex", "session_id": cid_codex,
                        "transcript_path": str(codex_rollout.resolve()), "transcript_verified": True}
    (r_codex / "meta.json").write_text(json.dumps(m_codex))

    # --- 2. Verified >7d Claude run (jsonl + sibling <uuid> dir) ---
    cid_claude = "22222222-2222-4222-8222-222222222222"
    claude_jsonl = claude_proj / f"{cid_claude}.jsonl"
    claude_jsonl.write_bytes(b"l" * 16384)
    claude_sib = claude_proj / cid_claude
    claude_sib.mkdir()
    (claude_sib / "tool-results.txt").write_bytes(b"s" * 8192)
    r_claude, m_claude = _make_synthetic_run(runs_root, "20261101T020000-ask-old", lane="ask", state="blockers", ended_days_ago=10)
    m_claude["child"] = {"harness": "claude", "session_id": cid_claude,
                         "transcript_path": str(claude_jsonl.resolve()), "transcript_verified": True}
    (r_claude / "meta.json").write_text(json.dumps(m_claude))

    # --- 3. Verified >7d Antigravity run (brain/<uuid> + conversations/<uuid>.db + -wal/-shm) ---
    cid_agy = "33333333-3333-4333-8333-333333333333"
    agy_brain = agy_dir / "brain" / cid_agy
    agy_log = agy_brain / ".system_generated/logs/transcript.jsonl"
    agy_log.parent.mkdir(parents=True, exist_ok=True)
    agy_log.write_bytes(b"a" * 16384)
    agy_db = agy_dir / "conversations" / f"{cid_agy}.db"
    agy_wal = agy_dir / "conversations" / f"{cid_agy}.db-wal"
    agy_shm = agy_dir / "conversations" / f"{cid_agy}.db-shm"
    for p in (agy_db, agy_wal, agy_shm):
        p.write_bytes(b"d" * 8192)
    r_agy, m_agy = _make_synthetic_run(runs_root, "20261101T030000-neon-old", lane="neon", state="ok", ended_days_ago=10)
    m_agy["child"] = {"harness": "agy", "session_id": cid_agy,
                      "transcript_path": str(agy_log.resolve()), "transcript_verified": True}
    (r_agy / "meta.json").write_text(json.dumps(m_agy))

    # --- 4. Verified 5d (<7d) run: scratch pruned (>1d), transcript kept (<7d) ---
    cid_young = "44444444-4444-4444-8444-444444444444"
    codex_young = codex_home / "sessions/2026/12/04" / f"rollout-2026-12-04T00-00-00-{cid_young}.jsonl"
    codex_young.parent.mkdir(parents=True, exist_ok=True)
    codex_young.write_bytes(b"y" * 8192)
    r_young, m_young = _make_synthetic_run(
        runs_root, "20261204T000000-sol-young5d", lane="sol", state="ok", ended_days_ago=5, with_tmp=True,
    )
    m_young["child"] = {"harness": "codex", "session_id": cid_young,
                        "transcript_path": str(codex_young.resolve()), "transcript_verified": True}
    (r_young / "meta.json").write_text(json.dumps(m_young))

    # --- 5. Unverified legacy run (>7d, state=ok, lacks transcript_verified and fails verification fields) -> skipped ---
    cid_backlog = "55555555-5555-4555-8555-555555555555"
    codex_backlog = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T05-00-00-{cid_backlog}.jsonl"
    codex_backlog.write_bytes(b"b" * 8192)
    r_backlog, m_backlog = _make_synthetic_run(runs_root, "20261101T050000-sol-backlog", lane="sol", state="ok", ended_days_ago=20)
    m_backlog["child"] = {"harness": "codex", "session_id": cid_backlog,
                          "transcript_path": str(codex_backlog.resolve())}
    (r_backlog / "meta.json").write_text(json.dumps(m_backlog))
    backlog_mtime = (r_backlog / "meta.json").stat().st_mtime_ns

    # --- 6. Failed/unverified run (>7d) -> skipped even if transcript_path recorded ---
    cid_failed = "66666666-6666-4666-8666-666666666666"
    codex_failed = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T06-00-00-{cid_failed}.jsonl"
    codex_failed.write_bytes(b"f" * 8192)
    r_failed, m_failed = _make_synthetic_run(runs_root, "20261101T060000-sol-failed", lane="sol", state="unverified", ended_days_ago=20)
    m_failed["child"] = {"harness": "codex", "session_id": cid_failed,
                         "transcript_path": str(codex_failed.resolve()), "transcript_verified": False}
    (r_failed / "meta.json").write_text(json.dumps(m_failed))

    # Dry-run writes nothing (no deletions, no meta rewrites, no accept.lock) and reports bytes.
    dry_mtimes = {r: (r / "meta.json").stat().st_mtime_ns for r in (r_codex, r_claude, r_agy, r_young, r_backlog, r_failed)}
    dry = invoke(environment, "gc", "--scratch-only", "--older-than", "1", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"codex:{codex_rollout.name}" in dry.stdout
    assert f"claude:{cid_claude}.jsonl" in dry.stdout and f"claude:{cid_claude}" in dry.stdout
    assert f"agy:brain/{cid_agy}" in dry.stdout and f"agy:conversations/{cid_agy}.db" in dry.stdout
    assert "20261101T050000-sol-backlog" not in dry.stdout
    assert "20261101T060000-sol-failed" not in dry.stdout
    assert "would be freed" in dry.stdout
    assert codex_rollout.is_file() and claude_jsonl.is_file() and claude_sib.is_dir()
    assert agy_brain.is_dir() and agy_db.is_file() and agy_wal.is_file() and agy_shm.is_file()
    for r, before in dry_mtimes.items():
        assert (r / "meta.json").stat().st_mtime_ns == before
        assert not (r / "accept.lock").exists()

    # Real sweep deletes ONLY verified >7d run-owned transcripts and >1d scratch.
    real = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert real.returncode == 0, real.stdout + real.stderr
    assert "gc --scratch-only: 4 runs," in real.stdout

    assert not codex_rollout.exists()
    assert not claude_jsonl.exists() and not claude_sib.exists()
    assert not agy_brain.exists() and not agy_db.exists() and not agy_wal.exists() and not agy_shm.exists()
    assert not (r_young / "child/tmp").exists() and codex_young.is_file()

    # Pruned runs record transcripts_pruned_at; unpruned runs do not.
    for r in (r_codex, r_claude, r_agy):
        data = json.loads((r / "meta.json").read_text())
        assert data.get("transcripts_pruned_at")
        assert (r / "events.jsonl").is_file()
    assert not json.loads((r_young / "meta.json").read_text()).get("transcripts_pruned_at")
    assert not json.loads((r_backlog / "meta.json").read_text()).get("transcripts_pruned_at")
    assert (r_backlog / "meta.json").stat().st_mtime_ns == backlog_mtime

    # Interactive sessions, top-level harness files, backlog, and failed transcripts are untouched.
    for kept in (
        codex_auth, codex_interactive, codex_backlog, codex_failed,
        claude_settings, claude_idx, claude_int_jsonl, claude_int_dir / "note.txt",
        agy_token, agy_settings, agy_summaries, agy_history, agy_int_db, agy_int_brain / "plan.md",
    ):
        assert kept.exists(), f"should never be pruned: {kept}"

    # Second sweep is strictly idempotent: zero output, zero meta rewrites.
    after_mtimes = {r: (r / "meta.json").stat().st_mtime_ns for r in (r_codex, r_claude, r_agy, r_young, r_backlog, r_failed)}
    again = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert again.returncode == 0, again.stdout + again.stderr
    assert again.stdout == "" and again.stderr == ""
    for r, before in after_mtimes.items():
        assert (r / "meta.json").stat().st_mtime_ns == before


def test_gc_scratch_only_transcripts_refuses_symlinks_and_skips_proc_refs_and_missing_proc(
    environment, tmp_path, monkeypatch,
):
    env, _ = environment
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    codex_home = Path(env["CODEX_HOME"])
    agy_dir = Path(env["AGENT_RUN_AGY_HOME"])
    outside = tmp_path / "outside"
    outside.mkdir()
    outside_secret = outside / "secret.txt"
    outside_secret.write_text("precious")

    # 1. Symlinked Codex rollout file -> refused, outside target untouched, transcripts_pruned_at NOT set.
    cid_sym = "12121212-1212-4212-8212-121212121212"
    sym_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T00-00-00-{cid_sym}.jsonl"
    sym_rollout.parent.mkdir(parents=True, exist_ok=True)
    sym_rollout.symlink_to(outside_secret)
    r_sym, m_sym = _make_synthetic_run(runs_root, "20261101T000000-sol-sym", state="ok", ended_days_ago=10)
    m_sym["child"] = {"harness": "codex", "session_id": cid_sym,
                      "transcript_path": str(sym_rollout.parent.resolve() / sym_rollout.name),
                      "transcript_verified": True}
    (r_sym / "meta.json").write_text(json.dumps(m_sym))

    # 2. Symlinked Agy brain/<uuid> dir -> refused, outside target untouched.
    cid_asym = "13131313-1313-4313-8313-131313131313"
    (agy_dir / "brain").mkdir(parents=True, exist_ok=True)
    (agy_dir / "brain" / cid_asym).symlink_to(outside, target_is_directory=True)
    r_asym, m_asym = _make_synthetic_run(runs_root, "20261101T000001-neon-asym", lane="neon", state="ok", ended_days_ago=10)
    m_asym["child"] = {
        "harness": "agy", "session_id": cid_asym,
        "transcript_path": str(agy_dir.resolve() / "brain" / cid_asym / ".system_generated/logs/transcript.jsonl"),
        "transcript_verified": True,
    }
    (r_asym / "meta.json").write_text(json.dumps(m_asym))

    # 3. Valid Codex rollout held open by a live process -> skipped, NOT deleted, transcripts_pruned_at NOT set.
    cid_open = "14141414-1414-4414-8414-141414141414"
    open_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T00-00-00-{cid_open}.jsonl"
    open_rollout.write_bytes(b"open-rollout" * 200)
    r_open, m_open = _make_synthetic_run(runs_root, "20261101T000002-sol-open", state="ok", ended_days_ago=10)
    m_open["child"] = {"harness": "codex", "session_id": cid_open,
                       "transcript_path": str(open_rollout.resolve()), "transcript_verified": True}
    (r_open / "meta.json").write_text(json.dumps(m_open))

    holder = subprocess.Popen(
        [sys.executable, "-c", "import sys, time; f = open(sys.argv[1]); time.sleep(60)", str(open_rollout)],
    )
    try:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if runner._proc_references_paths([open_rollout]) is True:
                break
            time.sleep(0.05)
        assert runner._proc_references_paths([open_rollout]) is True

        rc = runner.main(["gc", "--scratch-only", "--older-than", "1"])
        assert rc == 1  # symlink errors reported
        assert outside_secret.is_file() and outside_secret.read_text() == "precious"
        assert sym_rollout.is_symlink()
        assert (agy_dir / "brain" / cid_asym).is_symlink()
        assert open_rollout.is_file()
        for r in (r_sym, r_asym, r_open):
            assert not json.loads((r / "meta.json").read_text()).get("transcripts_pruned_at")
    finally:
        holder.terminate()
        holder.wait(timeout=10)

    # 4. With /proc unavailable, open_rollout is still skipped cleanly and transcripts_pruned_at stays unset.
    monkeypatch.setattr(runner, "PROC_ROOT", str(tmp_path / "missing-proc"))
    with runner.pin_directory(r_open) as pinned:
        removed, freed, errors = runner.gc_scratch_run(pinned, older_than=1, raise_on_active=False)
    assert removed == [] and freed == 0 and errors == []
    assert open_rollout.is_file()
    assert not json.loads((r_open / "meta.json").read_text()).get("transcripts_pruned_at")


def test_gc_unavailable_proc_reports_unknown_and_skips_or_refuses(repo, environment, tmp_path, monkeypatch, capsys):
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "no-proc-guard")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    old_ts = _iso_days_ago(10)
    meta.update(ended_at=old_ts, decided_at=old_ts)
    (run_dir / "meta.json").write_text(json.dumps(meta))
    (run_dir / "child/tmp").mkdir(parents=True, exist_ok=True)
    (run_dir / "child/tmp/blob.bin").write_bytes(b"k" * 4096)
    meta_before = (run_dir / "meta.json").read_text()

    for k, v in env.items():
        monkeypatch.setenv(k, v)

    missing_proc = tmp_path / "nonexistent-proc"
    empty_proc = tmp_path / "empty-proc"
    empty_proc.mkdir()

    for bad_proc in (missing_proc, empty_proc):
        monkeypatch.setattr(runner, "PROC_ROOT", str(bad_proc))
        assert runner._proc_references_paths([run_dir]) == "unknown"
        assert runner._run_has_proc_refs(run_dir, meta) == "unknown"

        # Single-run GC modes refuse when /proc is unavailable.
        for argv in (
            ["gc", meta["run"]],
            ["gc", "--dry-run", meta["run"]],
            ["gc", "--scratch-only", meta["run"]],
        ):
            rc = runner.main(argv)
            err = capsys.readouterr().err.lower()
            assert rc != 0 and "unknown" in err
            assert worktree.is_dir() and (run_dir / "child/tmp/blob.bin").is_file()
            assert (run_dir / "meta.json").read_text() == meta_before

        # Sweep GC modes skip cleanly (exit 0) without changing anything.
        for argv in (
            ["gc", "--older-than", "1"],
            ["gc", "--older-than", "1", "--dry-run"],
            ["gc", "--scratch-only", "--older-than", "1"],
            ["gc", "--scratch-only", "--older-than", "1", "--dry-run"],
        ):
            rc = runner.main(argv)
            out = capsys.readouterr()
            assert rc == 0 and out.out == "" and out.err == ""
            assert worktree.is_dir() and (run_dir / "child/tmp/blob.bin").is_file()
            assert (run_dir / "meta.json").read_text() == meta_before


def test_gc_modes_check_liveness_and_proc_refs_before_settling_running_run(repo, environment):
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "running-ref-settle")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    # Simulate a 2-day-old crashed runner: state=running, unlocked runner.lock, dead pid, edited worktree + child/tmp.
    old_ts = _iso_days_ago(2)
    meta.update(
        state="running", started_at=old_ts, decided_at=None, ended_at=None,
        runner_pid=999999, runner_start="dead:1", pid=999998, pgid=999998, child_start="dead:2",
    )
    (run_dir / "meta.json").write_text(json.dumps(meta))
    (run_dir / "child/tmp").mkdir(parents=True, exist_ok=True)
    (run_dir / "child/tmp/scratch.txt").write_text("busy")
    (worktree / "extra-dirty.txt").write_text("would change result.patch if settled\n")
    sentinel_patch = "sentinel patch before settlement\n"
    (run_dir / "result.patch").write_text(sentinel_patch)
    meta_before = (run_dir / "meta.json").read_text()

    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=str(run_dir / "child/tmp"),
    )
    try:
        # Every GC mode must detect the live ref BEFORE settling meta.json or replacing result.patch.
        r_scratch_sweep = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
        assert r_scratch_sweep.returncode == 0 and r_scratch_sweep.stdout == ""
        assert (run_dir / "meta.json").read_text() == meta_before
        assert (run_dir / "result.patch").read_text() == sentinel_patch

        r_scratch_id = invoke(environment, "gc", "--scratch-only", meta["run"])
        assert r_scratch_id.returncode != 0 and "live process" in r_scratch_id.stderr.lower()
        assert (run_dir / "meta.json").read_text() == meta_before
        assert (run_dir / "result.patch").read_text() == sentinel_patch

        r_plain_sweep = invoke(environment, "gc", "--older-than", "1")
        assert r_plain_sweep.returncode == 0 and r_plain_sweep.stdout == ""
        assert (run_dir / "meta.json").read_text() == meta_before
        assert (run_dir / "result.patch").read_text() == sentinel_patch

        r_plain_id = invoke(environment, "gc", meta["run"])
        assert r_plain_id.returncode != 0 and "live process" in r_plain_id.stderr.lower()
        assert (run_dir / "meta.json").read_text() == meta_before
        assert (run_dir / "result.patch").read_text() == sentinel_patch
        assert worktree.is_dir() and (run_dir / "child/tmp/scratch.txt").is_file()
    finally:
        holder.terminate()
        holder.wait(timeout=10)

    # Once the live reference exits, plain gc settles abandoned and removes worktree + scratch.
    r_after = invoke(environment, "gc", meta["run"])
    assert r_after.returncode == 0, r_after.stdout + r_after.stderr
    assert not worktree.exists() and not (run_dir / "child/tmp").exists()
    settled = json.loads((run_dir / "meta.json").read_text())
    assert settled["state"] == "abandoned" and settled.get("gc_at")


def test_gc_checks_live_child_and_pgid_on_any_run_without_stop_marker(repo, environment, tmp_path):
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "pre-upgrade-pgid")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    (run_dir / "child/tmp").mkdir(parents=True, exist_ok=True)
    (run_dir / "child/tmp/data.bin").write_bytes(b"h" * 4096)

    # Spawn a subreaper wrapper -> session leader -> helper in leader's pgid (cwd=/, no open run paths);
    # leader exits and is reaped while helper stays alive in leader's pgid.
    info_file = tmp_path / "pgid-info.json"
    reaper = subprocess.Popen(
        [
            sys.executable, "-c",
            "import ctypes, json, os, subprocess, sys; "
            "ctypes.CDLL(None).prctl(36, 1, 0, 0, 0); "
            "child_code = ("
            "  'import subprocess, sys; '"
            "  'h = subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(60)\"], '"
            "  'cwd=\"/\", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '"
            "  'print(h.pid, flush=True)'"
            "); "
            "leader = subprocess.Popen([sys.executable, '-c', child_code], cwd='/', "
            "  start_new_session=True, stdout=subprocess.PIPE, text=True); "
            "helper_pid = int(leader.stdout.readline().strip()); "
            "pgid = leader.pid; "
            "leader.wait(); "
            "open(sys.argv[1], 'w').write(json.dumps({'pgid': pgid, 'helper': helper_pid})); "
            "os.waitpid(helper_pid, 0)",
            str(info_file),
        ],
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not info_file.exists():
        time.sleep(0.05)
    info = json.loads(info_file.read_text())
    leader_pgid = info["pgid"]
    helper_pid = info["helper"]
    try:
        # Leader is dead and reaped; helper is alive in leader_pgid with no open run paths.
        # Receipt is a pre-upgrade state=ok with NO cancel_note and NO child_unstopped marker.
        old_ts = _iso_days_ago(5)
        meta.pop("cancel_note", None)
        meta.pop("child_unstopped", None)
        meta.update(
            state="ok", ended_at=old_ts, decided_at=old_ts,
            pid=leader_pgid, pgid=leader_pgid, child_start=None,
        )
        (run_dir / "meta.json").write_text(json.dumps(meta))
        meta_before = (run_dir / "meta.json").read_text()

        # All GC modes must refuse/skip while any process in the recorded pgid is alive.
        assert invoke(environment, "gc", meta["run"]).returncode != 0
        assert invoke(environment, "gc", "--dry-run", meta["run"]).returncode != 0
        assert invoke(environment, "gc", "--scratch-only", meta["run"]).returncode != 0
        assert invoke(environment, "gc", "--older-than", "1").stdout == ""
        assert invoke(environment, "gc", "--scratch-only", "--older-than", "1").stdout == ""
        assert worktree.is_dir() and (run_dir / "child/tmp/data.bin").is_file()
        assert (run_dir / "meta.json").read_text() == meta_before
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(helper_pid, signal.SIGKILL)
        reaper.wait(timeout=10)

    # Once the helper exits, gc succeeds.
    done = invoke(environment, "gc", meta["run"])
    assert done.returncode == 0, done.stdout + done.stderr
    assert not worktree.exists() and not (run_dir / "child/tmp").exists()


def test_accept_checks_gc_preconditions_before_staging(repo, environment, tmp_path, monkeypatch, capsys):
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "accept-precheck")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    meta_before = (run_dir / "meta.json").read_text()
    status_before = git(repo, "status", "--porcelain")

    # 1. Live process holding cwd in the worker worktree: accept refuses up front without staging or writing meta.
    holder = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"],
        cwd=str(worktree),
    )
    try:
        acc_refused = invoke(environment, "accept", meta["run"], "--no-check")
        assert acc_refused.returncode != 0
        assert "live process" in acc_refused.stderr.lower()
        assert git(repo, "status", "--porcelain") == status_before
        assert (run_dir / "meta.json").read_text() == meta_before
        assert worktree.is_dir()

        # 2. Unavailable /proc also refuses accept up front without staging or writing meta.
        for k, v in env.items():
            monkeypatch.setenv(k, v)
        monkeypatch.setattr(runner, "PROC_ROOT", str(tmp_path / "no-proc"))
        rc_noproc = runner.main(["accept", meta["run"], "--no-check"])
        err_noproc = capsys.readouterr().err.lower()
        assert rc_noproc != 0 and "unknown" in err_noproc
        assert git(repo, "status", "--porcelain") == status_before
        assert (run_dir / "meta.json").read_text() == meta_before
        assert worktree.is_dir()

        # 3. With --keep, accept skips GC and succeeds even while worktree has a live reference.
        acc_keep = invoke(environment, "accept", meta["run"], "--no-check", "--keep")
        assert acc_keep.returncode == 0, acc_keep.stdout + acc_keep.stderr
        assert worktree.is_dir()
        assert json.loads((run_dir / "meta.json").read_text())["accept"]["outcome"] == "accepted"
    finally:
        holder.terminate()
        holder.wait(timeout=10)


def test_gc_scratch_only_legacy_verified_receipts_pruned_and_invalid_skipped(environment, tmp_path, monkeypatch):
    env, _ = environment
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    codex_home = Path(env["CODEX_HOME"])
    claude_home = Path(env["CLAUDE_CONFIG_DIR"])
    agy_dir = Path(env["AGENT_RUN_AGY_HOME"])

    def verified_block(*, with_tools=False):
        v = runner.blank_verification()
        v.update(model_ok=True, effort_ok=True, sandbox_ok=True)
        if with_tools:
            v["tools_ok"] = True
        return v

    # --- 1. Legacy verified Codex receipt (>7d, state=ok, no transcript_verified key) -> pruned ---
    cid_codex = "a1111111-1111-4111-8111-111111111111"
    codex_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T01-00-00-{cid_codex}.jsonl"
    codex_rollout.parent.mkdir(parents=True, exist_ok=True)
    codex_rollout.write_bytes(b"c" * 8192)
    r_codex, m_codex = _make_synthetic_run(runs_root, "20261101T010000-sol-leg-ok", lane="sol", state="ok", ended_days_ago=10)
    m_codex["verification"] = verified_block()
    m_codex["child"] = {"harness": "codex", "session_id": cid_codex, "transcript_path": str(codex_rollout.resolve())}
    (r_codex / "meta.json").write_text(json.dumps(m_codex))

    # --- 2. Legacy verified Claude receipt (>7d, state=blockers, no transcript_verified key) -> pruned ---
    cid_claude = "a2222222-2222-4222-8222-222222222222"
    claude_proj = claude_home / "projects/-srv-repo"
    claude_proj.mkdir(parents=True, exist_ok=True)
    claude_jsonl = claude_proj / f"{cid_claude}.jsonl"
    claude_jsonl.write_bytes(b"l" * 8192)
    claude_sib = claude_proj / cid_claude
    claude_sib.mkdir()
    (claude_sib / "tool.txt").write_bytes(b"s" * 4096)
    r_claude, m_claude = _make_synthetic_run(runs_root, "20261101T020000-ask-leg-blk", lane="ask", state="blockers", ended_days_ago=10)
    m_claude["verification"] = verified_block(with_tools=True)
    m_claude["child"] = {"harness": "claude", "session_id": cid_claude, "transcript_path": str(claude_jsonl.resolve())}
    (r_claude / "meta.json").write_text(json.dumps(m_claude))

    # --- 3. Legacy verified Agy receipt (>7d, state=ok, no transcript_verified key) -> pruned ---
    cid_agy = "a3333333-3333-4333-8333-333333333333"
    agy_brain = agy_dir / "brain" / cid_agy
    agy_log = agy_brain / ".system_generated/logs/transcript.jsonl"
    agy_log.parent.mkdir(parents=True, exist_ok=True)
    agy_log.write_bytes(b"a" * 8192)
    agy_db = agy_dir / "conversations" / f"{cid_agy}.db"
    agy_wal = agy_dir / "conversations" / f"{cid_agy}.db-wal"
    agy_db.parent.mkdir(parents=True, exist_ok=True)
    agy_db.write_bytes(b"d" * 4096)
    agy_wal.write_bytes(b"w" * 4096)
    r_agy, m_agy = _make_synthetic_run(runs_root, "20261101T030000-neon-leg-ok", lane="neon", state="ok", ended_days_ago=10)
    m_agy["verification"] = verified_block(with_tools=True)
    m_agy["child"] = {"harness": "agy", "session_id": cid_agy, "transcript_path": str(agy_log.resolve())}
    (r_agy / "meta.json").write_text(json.dumps(m_agy))

    # --- Skipped legacy runs ---
    skipped_runs = []
    kept_files = []

    # 4. Legacy verified <7d old -> skipped
    cid_young = "b1111111-1111-4111-8111-111111111111"
    f_young = codex_home / "sessions/2026/12/05" / f"rollout-2026-12-05T00-00-00-{cid_young}.jsonl"
    f_young.parent.mkdir(parents=True, exist_ok=True)
    f_young.write_bytes(b"y" * 4096)
    r_young, m_young = _make_synthetic_run(runs_root, "20261205T000000-sol-leg-young", lane="sol", state="ok", ended_days_ago=5)
    m_young["verification"] = verified_block()
    m_young["child"] = {"harness": "codex", "session_id": cid_young, "transcript_path": str(f_young.resolve())}
    (r_young / "meta.json").write_text(json.dumps(m_young))
    skipped_runs.append(r_young)
    kept_files.append(f_young)

    # 5. Legacy with non-empty verification.issues -> skipped
    cid_issues = "b2222222-2222-4222-8222-222222222222"
    f_issues = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T02-00-00-{cid_issues}.jsonl"
    f_issues.write_bytes(b"i" * 4096)
    r_issues, m_issues = _make_synthetic_run(runs_root, "20261101T040000-sol-leg-issues", lane="sol", state="ok", ended_days_ago=10)
    m_issues["verification"] = verified_block()
    m_issues["verification"]["issues"] = ["model mismatch"]
    m_issues["child"] = {"harness": "codex", "session_id": cid_issues, "transcript_path": str(f_issues.resolve())}
    (r_issues / "meta.json").write_text(json.dumps(m_issues))
    skipped_runs.append(r_issues)
    kept_files.append(f_issues)

    # 6. Legacy with unverified state -> skipped
    cid_unv = "b3333333-3333-4333-8333-333333333333"
    f_unv = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T03-00-00-{cid_unv}.jsonl"
    f_unv.write_bytes(b"u" * 4096)
    r_unv, m_unv = _make_synthetic_run(runs_root, "20261101T050000-sol-leg-unv", lane="sol", state="unverified", ended_days_ago=10)
    m_unv["verification"] = verified_block()
    m_unv["child"] = {"harness": "codex", "session_id": cid_unv, "transcript_path": str(f_unv.resolve())}
    (r_unv / "meta.json").write_text(json.dumps(m_unv))
    skipped_runs.append(r_unv)
    kept_files.append(f_unv)

    # 7. Legacy with missing session_id -> skipped
    f_nosess = codex_home / "sessions/2026/11/01" / "rollout-2026-11-01T04-00-00-b4444444-4444-4444-8444-444444444444.jsonl"
    f_nosess.write_bytes(b"n" * 4096)
    r_nosess, m_nosess = _make_synthetic_run(runs_root, "20261101T060000-sol-leg-nosess", lane="sol", state="ok", ended_days_ago=10)
    m_nosess["verification"] = verified_block()
    m_nosess["child"] = {"harness": "codex", "session_id": None, "transcript_path": str(f_nosess.resolve())}
    (r_nosess / "meta.json").write_text(json.dumps(m_nosess))
    skipped_runs.append(r_nosess)
    kept_files.append(f_nosess)

    # 8. Legacy with missing/false verification flag (sandbox_ok=False) and Claude missing tools_ok -> skipped
    cid_sbox = "b5555555-5555-4555-8555-555555555555"
    f_sbox = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T05-00-00-{cid_sbox}.jsonl"
    f_sbox.write_bytes(b"x" * 4096)
    r_sbox, m_sbox = _make_synthetic_run(runs_root, "20261101T070000-sol-leg-nosbox", lane="sol", state="ok", ended_days_ago=10)
    m_sbox["verification"] = verified_block()
    m_sbox["verification"]["sandbox_ok"] = False
    m_sbox["child"] = {"harness": "codex", "session_id": cid_sbox, "transcript_path": str(f_sbox.resolve())}
    (r_sbox / "meta.json").write_text(json.dumps(m_sbox))
    skipped_runs.append(r_sbox)
    kept_files.append(f_sbox)

    cid_notools = "b6666666-6666-4666-8666-666666666666"
    f_notools = claude_proj / f"{cid_notools}.jsonl"
    f_notools.write_bytes(b"t" * 4096)
    r_notools, m_notools = _make_synthetic_run(runs_root, "20261101T070001-ask-leg-notools", lane="ask", state="ok", ended_days_ago=10)
    m_notools["verification"] = verified_block(with_tools=False)
    m_notools["child"] = {"harness": "claude", "session_id": cid_notools, "transcript_path": str(f_notools.resolve())}
    (r_notools / "meta.json").write_text(json.dumps(m_notools))
    skipped_runs.append(r_notools)
    kept_files.append(f_notools)

    # 9. Legacy with mismatched path layout (wrong depth under codex sessions + outside harness dir) -> skipped
    cid_badlayout = "b7777777-7777-4777-8777-777777777777"
    f_badlayout = codex_home / "sessions/2026/11" / f"rollout-2026-11-01T07-00-00-{cid_badlayout}.jsonl"
    f_badlayout.parent.mkdir(parents=True, exist_ok=True)
    f_badlayout.write_bytes(b"m" * 4096)
    r_badlayout, m_badlayout = _make_synthetic_run(runs_root, "20261101T080000-sol-leg-layout", lane="sol", state="ok", ended_days_ago=10)
    m_badlayout["verification"] = verified_block()
    m_badlayout["child"] = {"harness": "codex", "session_id": cid_badlayout, "transcript_path": str(f_badlayout.resolve())}
    (r_badlayout / "meta.json").write_text(json.dumps(m_badlayout))
    skipped_runs.append(r_badlayout)
    kept_files.append(f_badlayout)

    cid_outside = "b8888888-8888-4888-8888-888888888888"
    f_outside = tmp_path / "elsewhere" / f"{cid_outside}.jsonl"
    f_outside.parent.mkdir(parents=True, exist_ok=True)
    f_outside.write_bytes(b"o" * 4096)
    r_outside, m_outside = _make_synthetic_run(runs_root, "20261101T080001-ask-leg-outside", lane="ask", state="ok", ended_days_ago=10)
    m_outside["verification"] = verified_block(with_tools=True)
    m_outside["child"] = {"harness": "claude", "session_id": cid_outside, "transcript_path": str(f_outside.resolve())}
    (r_outside / "meta.json").write_text(json.dumps(m_outside))
    skipped_runs.append(r_outside)
    kept_files.append(f_outside)

    # 10. Explicit transcript_verified=False overrides stored fields -> skipped
    cid_expfalse = "b9999999-9999-4999-8999-999999999999"
    f_expfalse = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T09-00-00-{cid_expfalse}.jsonl"
    f_expfalse.write_bytes(b"e" * 4096)
    r_expfalse, m_expfalse = _make_synthetic_run(runs_root, "20261101T090000-sol-exp-false", lane="sol", state="ok", ended_days_ago=10)
    m_expfalse["verification"] = verified_block()
    m_expfalse["child"] = {
        "harness": "codex", "session_id": cid_expfalse,
        "transcript_path": str(f_expfalse.resolve()), "transcript_verified": False,
    }
    (r_expfalse / "meta.json").write_text(json.dumps(m_expfalse))
    skipped_runs.append(r_expfalse)
    kept_files.append(f_expfalse)

    pruned_runs = [r_codex, r_claude, r_agy]
    all_runs = pruned_runs + skipped_runs

    # Dry-run writes nothing (no deletions, no meta rewrites, no accept.lock).
    dry_mtimes = {r: (r / "meta.json").stat().st_mtime_ns for r in all_runs}
    dry = invoke(environment, "gc", "--scratch-only", "--older-than", "1", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"codex:{codex_rollout.name}" in dry.stdout
    assert f"claude:{cid_claude}.jsonl" in dry.stdout and f"claude:{cid_claude}" in dry.stdout
    assert f"agy:brain/{cid_agy}" in dry.stdout and f"agy:conversations/{cid_agy}.db" in dry.stdout
    for r in skipped_runs:
        assert r.name not in dry.stdout
    for r, before in dry_mtimes.items():
        assert (r / "meta.json").stat().st_mtime_ns == before
        assert not (r / "accept.lock").exists()
    assert codex_rollout.is_file() and claude_jsonl.is_file() and claude_sib.is_dir()
    assert agy_brain.is_dir() and agy_db.is_file() and agy_wal.is_file()

    # Real sweep prunes only the 3 verified >7d legacy receipts and leaves all skipped runs untouched.
    real = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert real.returncode == 0, real.stdout + real.stderr
    assert "gc --scratch-only: 3 runs," in real.stdout
    assert not codex_rollout.exists()
    assert not claude_jsonl.exists() and not claude_sib.exists()
    assert not agy_brain.exists() and not agy_db.exists() and not agy_wal.exists()
    for r in pruned_runs:
        data = json.loads((r / "meta.json").read_text())
        assert data.get("transcripts_pruned_at")
        assert "transcript_verified" not in data["child"]
        assert (r / "events.jsonl").is_file()
    for r in skipped_runs:
        assert (r / "meta.json").stat().st_mtime_ns == dry_mtimes[r]
        data = json.loads((r / "meta.json").read_text())
        assert not data.get("transcripts_pruned_at")
        if r is not r_expfalse:
            assert "transcript_verified" not in data["child"]
    for f in kept_files:
        assert f.is_file(), f"should not be pruned: {f}"

    # Second sweep is strictly idempotent: zero output, zero meta rewrites.
    after_mtimes = {r: (r / "meta.json").stat().st_mtime_ns for r in all_runs}
    again = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert again.returncode == 0, again.stdout + again.stderr
    assert again.stdout == "" and again.stderr == ""
    for r, before in after_mtimes.items():
        assert (r / "meta.json").stat().st_mtime_ns == before

    # Legacy verified receipt with unavailable /proc is skipped without touching file or meta.
    cid_noproc = "c1111111-1111-4111-8111-111111111111"
    f_noproc = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T10-00-00-{cid_noproc}.jsonl"
    f_noproc.write_bytes(b"p" * 4096)
    r_noproc, m_noproc = _make_synthetic_run(runs_root, "20261101T100000-sol-leg-noproc", lane="sol", state="ok", ended_days_ago=10)
    m_noproc["verification"] = verified_block()
    m_noproc["child"] = {"harness": "codex", "session_id": cid_noproc, "transcript_path": str(f_noproc.resolve())}
    (r_noproc / "meta.json").write_text(json.dumps(m_noproc))
    noproc_mtime = (r_noproc / "meta.json").stat().st_mtime_ns
    monkeypatch.setattr(runner, "PROC_ROOT", str(tmp_path / "missing-proc"))
    with runner.pin_directory(r_noproc) as pinned:
        removed, freed, errors = runner.gc_scratch_run(pinned, older_than=1, raise_on_active=False)
    assert removed == [] and freed == 0 and errors == []
    assert f_noproc.is_file()
    assert (r_noproc / "meta.json").stat().st_mtime_ns == noproc_mtime
    noproc_meta = json.loads((r_noproc / "meta.json").read_text())
    assert "transcript_verified" not in noproc_meta["child"]
    assert not noproc_meta.get("transcripts_pruned_at")


def test_run_has_live_child_ignores_pre_reboot_pgid_fallback(repo, environment, tmp_path, monkeypatch):
    if not sys.platform.startswith("linux"):
        pytest.skip("Linux boot_id check")
    env, brief = environment
    env["FAKE_MODE"] = "edit"
    res = invoke(environment, "sol", "--repo", repo, "--brief", brief, "--name", "pre-reboot-pgid")
    assert res.returncode == 0, res.stdout + res.stderr
    run_dir, meta = last_run(environment)
    worktree = Path(meta["worktree"])
    (run_dir / "child/tmp").mkdir(parents=True, exist_ok=True)
    (run_dir / "child/tmp/data.bin").write_bytes(b"r" * 4096)

    current_boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    old_boot = "00000000-0000-4000-8000-000000000000"
    assert old_boot != current_boot

    # Spawn a post-reboot process group whose leader exits and is reaped while a helper stays alive in pgid.
    info_file = tmp_path / "reboot-pgid-info.json"
    reaper = subprocess.Popen(
        [
            sys.executable, "-c",
            "import ctypes, json, os, subprocess, sys; "
            "ctypes.CDLL(None).prctl(36, 1, 0, 0, 0); "
            "child_code = ("
            "  'import subprocess, sys; '"
            "  'h = subprocess.Popen([sys.executable, \"-c\", \"import time; time.sleep(60)\"], '"
            "  'cwd=\"/\", stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); '"
            "  'print(h.pid, flush=True)'"
            "); "
            "leader = subprocess.Popen([sys.executable, '-c', child_code], cwd='/', "
            "  start_new_session=True, stdout=subprocess.PIPE, text=True); "
            "helper_pid = int(leader.stdout.readline().strip()); "
            "pgid = leader.pid; "
            "leader.wait(); "
            "open(sys.argv[1], 'w').write(json.dumps({'pgid': pgid, 'helper': helper_pid})); "
            "os.waitpid(helper_pid, 0)",
            str(info_file),
        ],
        cwd="/",
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and not info_file.exists():
        time.sleep(0.05)
    info = json.loads(info_file.read_text())
    leader_pgid = info["pgid"]
    helper_pid = info["helper"]
    try:
        old_ts = _iso_days_ago(5)
        base_meta = dict(meta, state="ok", ended_at=old_ts, decided_at=old_ts, pid=leader_pgid, pgid=leader_pgid)

        # 1. Same-boot child_start: orphaned helper in pgid is still reported live.
        assert runner._run_has_live_child(dict(base_meta, child_start=f"{current_boot}:12345")) is True

        # 2. Non-<boot_id>:<ticks> or absent child_start: still falls back to killpg -> live.
        assert runner._run_has_live_child(dict(base_meta, child_start=None)) is True
        assert runner._run_has_live_child(dict(base_meta, child_start="Mon Dec  9 18:43:59 2026")) is True

        # 3. Pre-reboot child_start (different boot_id): cannot be alive -> False.
        pre_reboot_meta = dict(base_meta, child_start=f"{old_boot}:12345")
        assert runner._run_has_live_child(pre_reboot_meta) is False

        # 4. Unavailable /proc boot_id stays fail-safe -> falls back to killpg -> True.
        monkeypatch.setattr(runner, "PROC_ROOT", str(tmp_path / "missing-proc"))
        assert runner._run_has_live_child(pre_reboot_meta) is True
        monkeypatch.undo()

        # End-to-end: gc --scratch-only, gc --dry-run ID, and accept (which runs gc) all succeed
        # for a pre-reboot run even while an unrelated process group reuses its pgid.
        (run_dir / "meta.json").write_text(json.dumps(pre_reboot_meta))
        sc = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
        assert sc.returncode == 0, sc.stdout + sc.stderr
        assert not (run_dir / "child/tmp").exists()

        dry_id = invoke(environment, "gc", "--dry-run", pre_reboot_meta["run"])
        assert dry_id.returncode == 0, dry_id.stdout + dry_id.stderr

        acc = invoke(environment, "accept", pre_reboot_meta["run"], "--no-check")
        assert acc.returncode == 0, acc.stdout + acc.stderr
        assert not worktree.exists()
        assert json.loads((run_dir / "meta.json").read_text()).get("gc_at")
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(helper_pid, signal.SIGKILL)
        reaper.wait(timeout=10)


def test_gc_scratch_only_recovers_after_mid_sweep_sigterm_and_sigkill(environment, tmp_path):
    env, _ = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    runs_root.mkdir(parents=True)
    codex_home = Path(env["CODEX_HOME"])
    claude_home = Path(env["CLAUDE_CONFIG_DIR"])
    agy_dir = Path(env["AGENT_RUN_AGY_HOME"])

    def verified_block(*, with_tools=False):
        v = runner.blank_verification()
        v.update(model_ok=True, effort_ok=True, sandbox_ok=True)
        if with_tools:
            v["tools_ok"] = True
        return v

    # --- 1. SIGKILL mid-removal of child/tmp (with read-only subdirs) ---
    cid_tmp = "e1111111-1111-4111-8111-111111111111"
    tmp_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T01-00-00-{cid_tmp}.jsonl"
    tmp_rollout.parent.mkdir(parents=True, exist_ok=True)
    tmp_rollout.write_bytes(b"t" * 4096)
    r_tmp, m_tmp = _make_synthetic_run(runs_root, "20261101T010000-sol-kill-tmp", lane="sol", state="ok", ended_days_ago=10)
    m_tmp["child"] = {
        "harness": "codex", "session_id": cid_tmp,
        "transcript_path": str(tmp_rollout.resolve()), "transcript_verified": True,
    }
    (r_tmp / "meta.json").write_text(json.dumps(m_tmp))
    tmp_root = r_tmp / "child/tmp"
    for i in range(6):
        sub = tmp_root / f"dir_{i}"
        sub.mkdir(parents=True, exist_ok=True)
        for j in range(5):
            (sub / f"file_{j}.bin").write_bytes(b"x" * 256)
        if i % 2 == 0:
            os.chmod(sub, 0o500)

    def run_interrupted_gc(hook_code: str) -> subprocess.CompletedProcess:
        script = f"""
import importlib.machinery, importlib.util, os, signal, sys
loader = importlib.machinery.SourceFileLoader("agent_run_under_test", {str(RUN)!r})
spec = importlib.util.spec_from_loader(loader.name, loader)
mod = importlib.util.module_from_spec(spec)
sys.modules[loader.name] = mod
loader.exec_module(mod)
{hook_code}
raise SystemExit(mod.main(["gc", "--scratch-only", "--older-than", "1"]))
"""
        return subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)

    # Kill with SIGKILL after unlinking 5 files inside child/tmp.
    p1 = run_interrupted_gc(
        """
real_unlink = os.unlink
count = 0
def killing_unlink(path, *args, **kwargs):
    global count
    real_unlink(path, *args, **kwargs)
    if str(path).startswith("file_"):
        count += 1
        if count >= 5:
            os.kill(os.getpid(), signal.SIGKILL)
os.unlink = killing_unlink
"""
    )
    assert p1.returncode == -signal.SIGKILL
    remaining_files = [p for p in tmp_root.rglob("file_*.bin")]
    assert tmp_root.is_dir() and 0 < len(remaining_files) < 30
    assert tmp_rollout.is_file()
    assert not json.loads((r_tmp / "meta.json").read_text()).get("transcripts_pruned_at")

    # Next sweep finishes removing the partially deleted child/tmp and prunes the transcript.
    res1 = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert res1.returncode == 0, res1.stdout + res1.stderr
    assert not tmp_root.exists()
    assert not tmp_rollout.exists()
    assert json.loads((r_tmp / "meta.json").read_text()).get("transcripts_pruned_at")

    # --- 2. SIGTERM after transcript deleted, BEFORE transcripts_pruned_at is written (modern + legacy) ---
    cid_mod = "e2222222-2222-4222-8222-222222222222"
    mod_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T02-00-00-{cid_mod}.jsonl"
    mod_rollout.write_bytes(b"m" * 4096)
    r_mod, m_mod = _make_synthetic_run(runs_root, "20261101T020000-sol-term-mod", lane="sol", state="ok", ended_days_ago=10)
    m_mod["child"] = {
        "harness": "codex", "session_id": cid_mod,
        "transcript_path": str(mod_rollout.resolve()), "transcript_verified": True,
    }
    (r_mod / "meta.json").write_text(json.dumps(m_mod))

    cid_leg_codex = "e3333333-3333-4333-8333-333333333333"
    leg_rollout = codex_home / "sessions/2026/11/01" / f"rollout-2026-11-01T03-00-00-{cid_leg_codex}.jsonl"
    leg_rollout.write_bytes(b"l" * 4096)
    r_leg_codex, m_leg_codex = _make_synthetic_run(runs_root, "20261101T030000-sol-term-leg", lane="sol", state="ok", ended_days_ago=10)
    m_leg_codex["verification"] = verified_block()
    m_leg_codex["child"] = {
        "harness": "codex", "session_id": cid_leg_codex,
        "transcript_path": str(leg_rollout.resolve()),
    }
    (r_leg_codex / "meta.json").write_text(json.dumps(m_leg_codex))

    # Interrupt right when atomic_json attempts to record transcripts_pruned_at for r_mod, then again for r_leg_codex.
    for target_rollout, target_run in ((mod_rollout, r_mod), (leg_rollout, r_leg_codex)):
        p_term = run_interrupted_gc(
            f"""
real_atomic_json = mod.atomic_json
def killing_atomic_json(path, value):
    if isinstance(value, dict) and value.get("run") == {target_run.name!r} and value.get("transcripts_pruned_at"):
        os.kill(os.getpid(), signal.SIGTERM)
    return real_atomic_json(path, value)
mod.atomic_json = killing_atomic_json
"""
        )
        assert p_term.returncode == -signal.SIGTERM
        assert not target_rollout.exists()
        assert not json.loads((target_run / "meta.json").read_text()).get("transcripts_pruned_at")

    # --- 3. Mid-transcript SIGKILL/SIGTERM on multi-artifact legacy Claude and Agy runs ---
    # Legacy Claude: <sid>.jsonl already deleted, <sid>/ partially removed before kill.
    cid_claude = "e4444444-4444-4444-8444-444444444444"
    claude_proj = claude_home / "projects/-srv-repo"
    claude_proj.mkdir(parents=True, exist_ok=True)
    claude_jsonl = claude_proj / f"{cid_claude}.jsonl"
    claude_jsonl.write_bytes(b"c" * 4096)
    claude_sib = claude_proj / cid_claude
    claude_sib.mkdir()
    (claude_sib / "a.txt").write_bytes(b"a" * 1024)
    (claude_sib / "b.txt").write_bytes(b"b" * 1024)
    r_claude, m_claude = _make_synthetic_run(runs_root, "20261101T040000-ask-kill-claude", lane="ask", state="ok", ended_days_ago=10)
    m_claude["verification"] = verified_block(with_tools=True)
    m_claude["child"] = {"harness": "claude", "session_id": cid_claude, "transcript_path": str(claude_jsonl.resolve())}
    (r_claude / "meta.json").write_text(json.dumps(m_claude))

    p_claude = run_interrupted_gc(
        """
real_unlink = os.unlink
def killing_unlink(path, *args, **kwargs):
    real_unlink(path, *args, **kwargs)
    if str(path) == "a.txt":
        os.kill(os.getpid(), signal.SIGKILL)
os.unlink = killing_unlink
"""
    )
    assert p_claude.returncode == -signal.SIGKILL
    assert not claude_jsonl.exists()
    assert not (claude_sib / "a.txt").exists()
    assert (claude_sib / "b.txt").is_file()
    assert not json.loads((r_claude / "meta.json").read_text()).get("transcripts_pruned_at")

    # Legacy Agy: brain/<sid>/.system_generated/logs/transcript.jsonl deleted, brain/<sid> & conversations/*.db* remain.
    cid_agy = "e5555555-5555-4555-8555-555555555555"
    agy_brain = agy_dir / "brain" / cid_agy
    agy_log = agy_brain / ".system_generated/logs/transcript.jsonl"
    agy_log.parent.mkdir(parents=True, exist_ok=True)
    agy_log.write_bytes(b"a" * 4096)
    agy_extra = agy_brain / "keep_til_resume.bin"
    agy_extra.write_bytes(b"k" * 2048)
    agy_db = agy_dir / "conversations" / f"{cid_agy}.db"
    agy_wal = agy_dir / "conversations" / f"{cid_agy}.db-wal"
    agy_db.parent.mkdir(parents=True, exist_ok=True)
    agy_db.write_bytes(b"d" * 2048)
    agy_wal.write_bytes(b"w" * 2048)
    r_agy, m_agy = _make_synthetic_run(runs_root, "20261101T050000-neon-term-agy", lane="neon", state="ok", ended_days_ago=10)
    m_agy["verification"] = verified_block(with_tools=True)
    m_agy["child"] = {"harness": "agy", "session_id": cid_agy, "transcript_path": str(agy_log.resolve())}
    (r_agy / "meta.json").write_text(json.dumps(m_agy))

    p_agy = run_interrupted_gc(
        """
real_unlink = os.unlink
def killing_unlink(path, *args, **kwargs):
    real_unlink(path, *args, **kwargs)
    if str(path) == "transcript.jsonl":
        os.kill(os.getpid(), signal.SIGTERM)
os.unlink = killing_unlink
"""
    )
    assert p_agy.returncode == -signal.SIGTERM
    assert not agy_log.exists()
    assert agy_brain.is_dir() and agy_db.is_file() and agy_wal.is_file()
    assert not json.loads((r_agy / "meta.json").read_text()).get("transcripts_pruned_at")

    # Next clean sweep finishes all partially-removed artifacts and marks already-deleted transcripts pruned without errors.
    res_finish = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert res_finish.returncode == 0, res_finish.stdout + res_finish.stderr
    assert res_finish.stderr == ""
    assert not claude_sib.exists()
    assert not agy_brain.exists() and not agy_db.exists() and not agy_wal.exists()
    all_runs = [r_tmp, r_mod, r_leg_codex, r_claude, r_agy]
    for r in all_runs:
        data = json.loads((r / "meta.json").read_text())
        assert data.get("transcripts_pruned_at"), f"missing transcripts_pruned_at for {r.name}"

    # Final sweep is strictly idempotent: nothing retried, zero output, zero meta rewrites.
    mtimes_after = {r: (r / "meta.json").stat().st_mtime_ns for r in all_runs}
    res_again = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert res_again.returncode == 0, res_again.stdout + res_again.stderr
    assert res_again.stdout == "" and res_again.stderr == ""
    for r, before in mtimes_after.items():
        assert (r / "meta.json").stat().st_mtime_ns == before


def test_isolated_claude_ask_private_transcript_verified_and_pruned(repo, environment, tmp_path, monkeypatch):
    env, brief = environment
    runs_root = Path(env["AGENT_RUN_HOME"])
    orig_claude_dir = env["CLAUDE_CONFIG_DIR"]

    # Simulate bwrap's bind mount of <run>/child/claude-projects so this test verifies isolation
    # end-to-end even in environments without unprivileged user namespaces.
    monkeypatch.setattr(runner.os, "environ", env)
    monkeypatch.setattr(runner.sys, "platform", "linux")
    which = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, **kw: "/usr/bin/bwrap" if name == "bwrap" else which(name, **kw))
    monkeypatch.setattr(runner, "_run_setup_probe", lambda *a, **kw: None)

    real_execute = runner.execute

    def fake_execute(command, launch_cwd, run, meta, deadline, interrupted, **kw):
        sep = command.index("--")
        claude_cmd = command[sep + 1:]
        private_projects = run.path / "child" / "claude-projects"
        sim_cfg = run.path / "sim-claude"
        sim_cfg.mkdir(exist_ok=True)
        (sim_cfg / "projects").symlink_to(private_projects)
        old = env["CLAUDE_CONFIG_DIR"]
        env["CLAUDE_CONFIG_DIR"] = str(sim_cfg)
        try:
            return real_execute(claude_cmd, Path(command[sep - 1]), run, meta, deadline, interrupted, **kw)
        finally:
            env["CLAUDE_CONFIG_DIR"] = old

    monkeypatch.setattr(runner, "execute", fake_execute)

    sid = "1a1a1a1a-1a1a-4a1a-8a1a-1a1a1a1a1a1a"
    env["FAKE_CLAUDE_SESSION"] = sid
    assert runner.main(["ask", "--model", "opus", "--repo", str(repo), "--brief", str(brief),
                        "--name", "iso-tv"]) == 0
    assert env["CLAUDE_CONFIG_DIR"] == orig_claude_dir

    run, meta = last_run(environment)
    assert meta["state"] == "ok"
    assert meta["ask_state_isolated"] is True
    assert meta["child"]["transcript_verified"] is True
    transcript = Path(meta["child"]["transcript_path"])
    assert transcript.is_file() and transcript.is_relative_to(run / "child" / "claude-projects")
    assert not (Path(orig_claude_dir) / "projects").exists()

    # Add a sibling <uuid> artifact directory (pruned) and a non-session file (never pruned).
    sib_dir = transcript.parent / sid
    sib_dir.mkdir()
    (sib_dir / "tool-results.txt").write_bytes(b"s" * 4096)
    keep_idx = transcript.parent / "sessions-index.json"
    keep_idx.write_text("{}\n")

    # Under 7 days: gc --scratch-only keeps the run-private transcript and leaves transcripts_pruned_at unset.
    young = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert young.returncode == 0, young.stdout + young.stderr
    assert transcript.is_file() and sib_dir.is_dir()
    assert not json.loads((run / "meta.json").read_text()).get("transcripts_pruned_at")

    # Backdate ended_at > 7d: dry-run reports it without mutating; real sweep prunes it and records transcripts_pruned_at.
    meta["ended_at"] = _iso_days_ago(10)
    (run / "meta.json").write_text(json.dumps(meta))
    mtime_before_dry = (run / "meta.json").stat().st_mtime_ns

    dry = invoke(environment, "gc", "--scratch-only", "--older-than", "1", "--dry-run")
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert f"claude:{sid}.jsonl" in dry.stdout and f"claude:{sid}" in dry.stdout
    assert transcript.is_file() and sib_dir.is_dir()
    assert (run / "meta.json").stat().st_mtime_ns == mtime_before_dry

    real = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert real.returncode == 0, real.stdout + real.stderr
    assert not transcript.exists() and not sib_dir.exists()
    assert keep_idx.is_file() and (run / "events.jsonl").is_file()
    assert json.loads((run / "meta.json").read_text()).get("transcripts_pruned_at")

    # Idempotent on second sweep.
    mtime_after = (run / "meta.json").stat().st_mtime_ns
    again = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert again.returncode == 0 and again.stdout == "" and again.stderr == ""
    assert (run / "meta.json").stat().st_mtime_ns == mtime_after

    # Ownership & shape checks: another run cannot verify or prune a run's private transcript,
    # even if meta["run"] is tampered to claim the victim's run id.
    sid_other = "2b2b2b2b-2b2b-4b2b-8b2b-2b2b2b2b2b2b"
    r_victim, m_victim = _make_synthetic_run(runs_root, "20261205T000000-ask-victim", lane="ask", state="ok", ended_days_ago=2)
    victim_jsonl = r_victim / "child" / "claude-projects" / "-srv-repo" / f"{sid_other}.jsonl"
    victim_jsonl.parent.mkdir(parents=True)
    victim_jsonl.write_bytes(b"v" * 4096)
    m_victim["ask_state_isolated"] = True
    m_victim["child"] = {"harness": "claude", "session_id": sid_other,
                         "transcript_path": str(victim_jsonl.resolve()), "transcript_verified": True}
    (r_victim / "meta.json").write_text(json.dumps(m_victim))

    assert runner._parse_harness_transcript_spec("claude", sid_other, str(victim_jsonl.resolve())) is None
    assert runner._parse_harness_transcript_spec("claude", sid_other, str(victim_jsonl.resolve()), run_id="../evil") is None
    assert runner._parse_harness_transcript_spec("claude", sid_other, str(victim_jsonl.resolve()), run_id="20261101T000000-ask-attacker") is None
    assert runner._parse_harness_transcript_spec("claude", sid_other, str(victim_jsonl.resolve()), run_id=r_victim.name) is not None

    bad_depth = r_victim / "child" / "claude-projects" / "-srv-repo" / "nested" / f"{sid_other}.jsonl"
    assert runner._parse_harness_transcript_spec("claude", sid_other, str(bad_depth), run_id=r_victim.name) is None

    r_att, m_att = _make_synthetic_run(runs_root, "20261101T000000-ask-attacker", lane="ask", state="ok", ended_days_ago=10)
    m_att["child"] = {"harness": "claude", "session_id": sid_other,
                      "transcript_path": str(victim_jsonl.resolve()), "transcript_verified": True}
    (r_att / "meta.json").write_text(json.dumps(m_att))

    r_tamper, m_tamper = _make_synthetic_run(runs_root, "20261101T000001-ask-tamper", lane="ask", state="ok", ended_days_ago=10)
    m_tamper["run"] = r_victim.name
    m_tamper["child"] = {"harness": "claude", "session_id": sid_other,
                         "transcript_path": str(victim_jsonl.resolve()), "transcript_verified": True}
    (r_tamper / "meta.json").write_text(json.dumps(m_tamper))

    # No-symlink checks: symlinked claude-projects dir or symlinked leaf file is refused, leaving outside target intact.
    outside = tmp_path / "outside-iso"
    outside.mkdir()
    outside_slug = outside / "-srv-repo"
    outside_slug.mkdir()
    sid_symdir = "3c3c3c3c-3c3c-4c3c-8c3c-3c3c3c3c3c3c"
    outside_secret = outside_slug / f"{sid_symdir}.jsonl"
    outside_secret.write_text("precious")
    r_symdir, m_symdir = _make_synthetic_run(runs_root, "20261101T000002-ask-symdir", lane="ask", state="ok", ended_days_ago=10)
    (r_symdir / "child").mkdir(exist_ok=True)
    (r_symdir / "child" / "claude-projects").symlink_to(outside, target_is_directory=True)
    m_symdir["child"] = {"harness": "claude", "session_id": sid_symdir,
                         "transcript_path": str(outside_secret.resolve()), "transcript_verified": True}
    (r_symdir / "meta.json").write_text(json.dumps(m_symdir))
    assert not runner._verify_harness_transcript_file(
        "claude", sid_symdir, str(outside_secret.resolve()), run_id=r_symdir.name,
    )

    sid_symfile = "4d4d4d4d-4d4d-4d4d-8d4d-4d4d4d4d4d4d"
    outside_leaf = outside / "leaf.txt"
    outside_leaf.write_text("keep-leaf")
    r_symfile, m_symfile = _make_synthetic_run(runs_root, "20261101T000003-ask-symfile", lane="ask", state="ok", ended_days_ago=10)
    sym_jsonl = r_symfile / "child" / "claude-projects" / "-srv-repo" / f"{sid_symfile}.jsonl"
    sym_jsonl.parent.mkdir(parents=True)
    sym_jsonl.symlink_to(outside_leaf)
    m_symfile["child"] = {"harness": "claude", "session_id": sid_symfile,
                          "transcript_path": str(sym_jsonl.parent.resolve() / sym_jsonl.name),
                          "transcript_verified": True}
    (r_symfile / "meta.json").write_text(json.dumps(m_symfile))
    assert not runner._verify_harness_transcript_file(
        "claude", sid_symfile, str(sym_jsonl.parent.resolve() / sym_jsonl.name), run_id=r_symfile.name,
    )

    # Legacy verified isolated receipt (no transcript_verified key) is also pruned via _transcript_verification_passes.
    sid_leg = "5e5e5e5e-5e5e-4e5e-8e5e-5e5e5e5e5e5e"
    r_leg, m_leg = _make_synthetic_run(runs_root, "20261101T000004-ask-leg-iso", lane="ask", state="ok", ended_days_ago=10)
    leg_jsonl = r_leg / "child" / "claude-projects" / "-srv-repo" / f"{sid_leg}.jsonl"
    leg_jsonl.parent.mkdir(parents=True)
    leg_jsonl.write_bytes(b"l" * 4096)
    v_leg = runner.blank_verification()
    v_leg.update(model_ok=True, effort_ok=True, sandbox_ok=True, tools_ok=True)
    m_leg["ask_state_isolated"] = True
    m_leg["verification"] = v_leg
    m_leg["child"] = {"harness": "claude", "session_id": sid_leg, "transcript_path": str(leg_jsonl.resolve())}
    (r_leg / "meta.json").write_text(json.dumps(m_leg))

    sweep = invoke(environment, "gc", "--scratch-only", "--older-than", "1")
    assert sweep.returncode == 1
    assert "unsafe" in sweep.stderr
    assert not leg_jsonl.exists()
    assert json.loads((r_leg / "meta.json").read_text()).get("transcripts_pruned_at")
    assert victim_jsonl.is_file()
    assert outside_secret.read_text() == "precious"
    assert outside_leaf.read_text() == "keep-leaf"
    for r in (r_att, r_tamper, r_symdir, r_symfile):
        assert not json.loads((r / "meta.json").read_text()).get("transcripts_pruned_at")


def test_role_separated_model_maps_are_independent(repo, environment, monkeypatch, capsys):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AGENT_LOCAL_ONLY", raising=False)
    candidate = git(repo, "rev-parse", "HEAD").decode().strip()
    packet = repo.parent / "role-map-packet.md"
    packet.write_text(f"Audited-Range: {candidate}..{candidate}\nThreat-Model: synthetic audit\n")

    def run_meta(*argv):
        capsys.readouterr()
        assert runner.main([*argv, "--json"]) == 0
        payload = json.loads(capsys.readouterr().out)
        meta = payload["meta"]
        assert meta["state"] == "ok", meta
        return meta["model"], meta["effort"]

    orig_audit_sol = runner.AUDIT_MODELS["sol"]
    orig_worker_sol = runner.WORKER_MODELS["sol"]
    orig_worker_astra = runner.WORKER_MODELS["astra"]
    orig_ask_astra = runner.CODEX_MODELS["astra"]
    orig_audit_astra = runner.AUDIT_MODELS["astra"]
    orig_ask_neon = runner.AGY_MODELS["neon"]

    # Changing only CODEX_MODELS["sol"] changes ask --model sol, leaving audit and sol worker intact.
    monkeypatch.setitem(runner.CODEX_MODELS, "sol", ("gpt-9-ask-sol", "medium"))
    assert run_meta("ask", "--model", "sol", "--repo", str(repo), "--brief", str(brief)) == ("gpt-9-ask-sol", "medium")
    assert run_meta("audit", "--model", "sol", "--packet", str(packet), "--candidate", candidate, "--repo", str(repo)) == orig_audit_sol
    assert run_meta("sol", "--repo", str(repo), "--brief", str(brief)) == orig_worker_sol

    # Changing only AUDIT_MODELS["sol"] changes only audit.
    monkeypatch.setitem(runner.AUDIT_MODELS, "sol", ("gpt-9-audit-sol", "low"))
    assert run_meta("audit", "--model", "sol", "--packet", str(packet), "--candidate", candidate, "--repo", str(repo)) == (
        "gpt-9-audit-sol", "low"
    )
    assert run_meta("ask", "--model", "sol", "--repo", str(repo), "--brief", str(brief)) == ("gpt-9-ask-sol", "medium")
    assert run_meta("sol", "--repo", str(repo), "--brief", str(brief)) == orig_worker_sol

    # Changing only WORKER_MODELS["astra"] changes only the astra worker, leaving ask/audit astra and sol worker intact.
    monkeypatch.setitem(runner.WORKER_MODELS, "astra", ("gpt-9-worker-astra", "medium"))
    assert run_meta("astra", "--repo", str(repo), "--brief", str(brief)) == ("gpt-9-worker-astra", "medium")
    assert run_meta("ask", "--model", "astra", "--repo", str(repo), "--brief", str(brief)) == orig_ask_astra
    assert run_meta("audit", "--model", "astra", "--packet", str(packet), "--candidate", candidate, "--repo", str(repo)) == orig_audit_astra
    assert run_meta("sol", "--repo", str(repo), "--brief", str(brief)) == orig_worker_sol
    assert orig_worker_astra == ("gpt-6.3-astra", "high")

    # Changing only WORKER_MODELS["neon"] changes only the neon worker, not ask --model neon.
    monkeypatch.setitem(runner.WORKER_MODELS, "neon", ("gemini-9-worker-neon-medium", "medium"))
    assert run_meta("neon", "--repo", str(repo), "--brief", str(brief)) == ("gemini-9-worker-neon-medium", "medium")
    assert run_meta("ask", "--model", "neon", "--repo", str(repo), "--brief", str(brief)) == orig_ask_neon


def test_claude_ask_resolves_through_claude_models_and_alias_prefix(repo, environment, monkeypatch, capsys):
    env, brief = environment
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("AGENT_LOCAL_ONLY", raising=False)

    monkeypatch.setitem(runner.CLAUDE_MODELS, "opus", ("claude-opus-9-9", "medium"))
    capsys.readouterr()
    assert runner.main(["ask", "--model", "opus", "--repo", str(repo), "--brief", str(brief), "--json"]) == 0
    meta = json.loads(capsys.readouterr().out)["meta"]
    assert meta["state"] == "ok" and meta["pool"] == "claude"
    assert (meta["model"], meta["effort"]) == ("claude-opus-9-9", "medium")
    args = json.loads(Path(env["FAKE_CALLED"]).read_text())["args"]
    assert args[args.index("--model") + 1] == "claude-opus-9-9"
    assert args[args.index("--effort") + 1] == "medium"

    # An entry in CLAUDE_MODELS without a claude- prefix is treated as an alias resolved by claude-<id>-.
    monkeypatch.setitem(runner.CLAUDE_MODELS, "opus", ("opus", "low"))
    capsys.readouterr()
    assert runner.main(["ask", "--model", "opus", "--repo", str(repo), "--brief", str(brief), "--json"]) == 0
    alias_meta = json.loads(capsys.readouterr().out)["meta"]
    assert alias_meta["state"] == "ok"
    assert (alias_meta["model"], alias_meta["effort"]) == ("claude-opus-5-5", "low")

    # provider_pool reads AUDIT_MODELS and CLAUDE_MODELS directly.
    monkeypatch.setitem(runner.AUDIT_MODELS, "custom-audit", ("gpt-9-audit", "high"))
    monkeypatch.setitem(runner.CLAUDE_MODELS, "custom-claude", ("claude-custom-1", "high"))
    assert runner.provider_pool("audit", "custom-audit") == "codex"
    assert runner.provider_pool("ask", "custom-claude") == "claude"


def test_worker_lane_help_uses_worker_models():
    sol_id, sol_effort = runner.WORKER_MODELS["sol"]
    astra_id, astra_effort = runner.WORKER_MODELS["astra"]
    neon_id, neon_effort = runner.WORKER_MODELS["neon"]
    assert f"{sol_id} ({sol_effort})" in runner.LANE_HELP["sol"]
    assert "implements in its own worktree and returns result.patch" in runner.LANE_HELP["sol"]
    assert f"{astra_id} ({astra_effort})" in runner.LANE_HELP["astra"]
    assert "strongest Codex implementer" in runner.LANE_HELP["astra"]
    assert "substantial or design-heavy work" in runner.LANE_HELP["astra"]
    assert "failed Neon check" in runner.LANE_HELP["astra"] and "Neon" not in runner.LANE_HELP["sol"]
    assert f"{neon_id} ({neon_effort})" in runner.LANE_HELP["neon"]
    assert "the default implementer, works in its own worktree in agy's native harness" in runner.LANE_HELP["neon"]


def test_astra_worker_lane_lifecycle_flags_quota_and_accept(repo, environment):
    env, brief = environment
    # 1. Default astra worker run (no --net): worktree, child/tmp, live web search and network_access, edit + accept.
    env["FAKE_MODE"] = "edit"
    env["FAKE_WRITE_TMP"] = "1"
    base_head = git(repo, "rev-parse", "HEAD").decode().strip()
    (repo / "keep.txt").write_text("second commit\n")
    git(repo, "add", "keep.txt")
    git(repo, "commit", "-qm", "second")
    p = invoke(environment, "astra", "--repo", repo, "--base", base_head, "--brief", brief,
               "--setup", "printf setup-ok > setup.marker")
    assert p.returncode == 0, p.stdout + p.stderr
    run, meta = last_run(environment)
    assert meta["lane"] == "astra"
    assert meta["model"] == "gpt-6.3-astra"
    assert meta["effort"] == "high"
    assert meta["pool"] == "codex"
    assert meta["sandbox"] == "workspace-write"
    assert meta["network"] is True
    assert meta["base"] == base_head
    assert meta["child"]["harness"] == "codex"
    assert meta["child"]["transcript_verified"] is True
    assert meta["verification"]["model_ok"] is True
    assert meta["verification"]["effort_ok"] is True
    assert meta["verification"]["sandbox_ok"] is True
    assert meta["verification"]["issues"] == []
    assert "setup.marker" in meta["setup_changed_paths"]
    assert not (run / "child/tmp").exists()  # created for execution (FAKE_WRITE_TMP wrote there) and cleaned on exit
    assert (run / "result.patch").stat().st_size > 0

    called = json.loads(Path(env["FAKE_CALLED"]).read_text())
    args = called["args"]
    config = tomllib.loads("\n".join(args[i + 1] for i, a in enumerate(args) if a == "-c"))
    assert config["web_search"] == "live"
    assert config["model_reasoning_effort"] == "high"
    assert config["sandbox_workspace_write"] == {
        "exclude_slash_tmp": True, "exclude_tmpdir_env_var": True, "network_access": True}
    assert args[args.index("--add-dir") + 1] == str(run / "child/tmp")
    assert called["tmp"]["TMPDIR"] == str(run / "child/tmp")
    assert "Network: live web search and sandbox network granted." in called["prompt"]

    # accept stages and cleans up the astra worker patch cleanly (reset repo to base_head so patch applies cleanly).
    git(repo, "reset", "--hard", "-q", base_head)
    acc = invoke(environment, "accept", meta["run"], "--no-check")
    assert acc.returncode == 0, acc.stdout + acc.stderr
    assert not Path(meta["worktree"]).exists()
    assert (repo / "keep.txt").read_text() == "worker\n"

    # 2. Quota refusal uses the codex pool before queueing.
    env["FAKE_MODE"] = "ok"
    env["FAKE_QUOTA_JSON"] = json.dumps({"codex": {"seven_day": 95, "seven_day_resets_at": quota.iso(time.time() + 3600)}})
    Path(env["FAKE_CALLED"]).unlink()
    refused = invoke(environment, "astra", "--repo", repo, "--brief", brief)
    assert refused.returncode == 77, refused.stdout + refused.stderr
    assert not Path(env["FAKE_CALLED"]).exists()

    # 3. AGENT_LOCAL_ONLY=1 refuses astra before launch.
    env["FAKE_QUOTA_JSON"] = "{}"
    env["AGENT_LOCAL_ONLY"] = "1"
    local_only = invoke(environment, "astra", "--repo", repo, "--brief", brief)
    assert local_only.returncode == 3, local_only.stdout + local_only.stderr
    assert not Path(env["FAKE_CALLED"]).exists()


def test_verify_agy_requires_effort_suffix_in_slug(tmp_path, monkeypatch):
    monkeypatch.setenv("AGENT_RUN_AGY_HOME", str(tmp_path / "agy"))

    def run_verify(name, slug, effort):
        run = tmp_path / name
        (run / "child").mkdir(parents=True)
        conversation = "5106b5e4-d476-45c4-82fc-4ed1523ba1c8"
        logs = tmp_path / "agy/brain" / conversation / ".system_generated/logs"
        logs.mkdir(parents=True, exist_ok=True)
        records = [{"type": "PLANNER_RESPONSE", "model": slug, "tool_calls": [{"name": "finish", "args": {}}]}]
        (logs / "transcript.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
        (run / "events.jsonl").write_text(json.dumps({
            "conversation_id": conversation, "status": "SUCCESS", "structured_output": {"summary": "ok"},
        }))
        meta = {"lane": "ask", "model": slug, "effort": effort, "child": {},
                "network": False, "sandbox": "agy-sandbox", "web": ["search_web", "read_url(*)"],
                "agy_launch": {"sandbox_flag": True, "settings": runner.agy_settings()}}
        with runner.pin_directory(run) as directory:
            return runner.verify_agy(directory, meta), meta

    # Matching slug lacking the -<effort> suffix fails effort_ok with an issue.
    missing, missing_meta = run_verify("run-no-suffix", "gemini-4-neon", "high")
    assert missing["model_ok"] is True
    assert missing["effort_ok"] is False
    assert missing_meta["child"]["transcript_verified"] is False
    assert any("effort" in issue for issue in missing["issues"])

    # Matching slug carrying a different effort suffix also fails effort_ok.
    wrong, wrong_meta = run_verify("run-wrong-suffix", "gemini-4-neon-low", "high")
    assert wrong["model_ok"] is True
    assert wrong["effort_ok"] is False
    assert wrong_meta["child"]["transcript_verified"] is False
    assert any("effort" in issue for issue in wrong["issues"])

    # The real pinned slug passes.
    real_slug, real_effort = runner.AGY_MODELS["neon"]
    ok, ok_meta = run_verify("run-real-slug", real_slug, real_effort)
    assert ok["model_ok"] is True and ok["effort_ok"] is True
    assert ok["issues"] == []
    assert ok_meta["child"]["transcript_verified"] is True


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
    assert json.loads(capsys.readouterr().out)["agy"] == {"buckets": []}


def test_blocked_audit_surfaces_repair_evidence_before_prose(tmp_path, capsys):
    meta = {"run": "r1", "lane": "audit", "model": "astra", "state": "blockers",
            "verification": {"issues": []}}
    findings = [{"severity": level, "location": f"src/app.py:{num}",
                 "claim": "Incorrect width\n\x1b[2J", "counterexample": "narrow window"}
                for num, level in enumerate(("minor", "major", "blocker", "major", "major"), 1)]
    data = {"verdict": "BLOCK", "accepted": True, "findings": findings, "summary": "prose" * 1000}
    runner.print_result(tmp_path, meta, data)
    text = capsys.readouterr().out
    assert text.startswith("r1 blockers audit/astra\n") and len(text.encode()) <= 4001
    assert "Prior-Audit: r1" in text and "4 blocking findings" in text
    assert text.index("src/app.py:3") < text.index("src/app.py:2") < text.index("summary:")
    assert "src/app.py:1" not in text and "src/app.py:5" not in text
    assert "narrow window" in text and "\x1b" not in text
    runner.print_result(tmp_path, meta, data, as_json=True)
    assert json.loads(capsys.readouterr().out) == {"meta": meta, "result": data}
    for lane, accepted, verdict in [("ask", True, "BLOCK"), ("audit", False, "BLOCK"), ("audit", True, "PASS")]:
        runner.print_result(tmp_path, dict(meta, lane=lane), dict(data, accepted=accepted, verdict=verdict))
        assert "Prior-Audit:" not in capsys.readouterr().out


def test_accept_timeout_retry_hint_and_resumption(repo, environment, accept_worker):
    run, meta = accept_worker
    env, _ = environment
    env.update(FAKE_CHECK_RESULT="TIMEOUT", FAKE_CHECK_EXIT="124")
    command = ["accept", meta["run"], "--into", repo, "--keep"]
    first = invoke(environment, *command)
    assert first.returncode == 1 and "accept-check.log" in first.stderr
    assert f"agent-run accept {meta['run']}" in first.stderr and "--keep" in first.stderr
    assert "same staged patch" in first.stderr and "--no-check" not in first.stderr
    tree = git(repo, "write-tree")
    retry = shlex.split(next(line for line in first.stderr.splitlines() if line.startswith("  agent-run accept ")))
    assert retry[1:] == ["accept", meta["run"], "--into", str(repo), "--keep", "--check-timeout", "1800"]
    env.update(FAKE_CHECK_RESULT="PASS", FAKE_CHECK_EXIT="0", FAKE_CHECK_TIMEOUT="1800.0")
    second = invoke(environment, *retry[1:])
    assert second.returncode == 0 and "check: PASS" in second.stdout
    assert tree == git(repo, "write-tree") and Path(meta["worktree"]).is_dir()
    assert json.loads((run / "meta.json").read_text())["accept"]["outcome"] == "accepted"


@pytest.mark.parametrize("lane", ["ask", "neon"])
def test_neon_read_scope_and_private_preview_location(repo, environment, lane):
    env, brief = environment
    args = ["--model", "neon"] if lane == "ask" else []
    env["FAKE_MODE"] = "agy-read-denied"
    result = invoke(environment, lane, *args, "--repo", repo, "--brief", brief)
    run, meta = last_run(environment)
    assert result.returncode == 1 and meta["state"] == "unverified"
    assert "read_file denied" in result.stdout and "private name" not in result.stdout
    prompt = (run / "prompt.md").read_text()
    assert f"$TMPDIR is {run / 'child/tmp'}" in prompt and "SKILL.md" in prompt
    assert "return a blocker" in prompt and "previews" in prompt
    assert str(meta["worktree"] or repo.resolve()) in prompt
    assert "read_file(*)" not in meta["agy_launch"]["settings"]["permissions"]["allow"]
    assert "read_file(/tmp)" not in meta["agy_launch"]["settings"]["permissions"]["allow"]
    assert not (run / "result.json").exists()
