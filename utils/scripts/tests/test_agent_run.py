"""What agent-run promises its director, checked end to end with fake harness programs.

Each fake takes its orders from a line `FAKE {json}` in the brief and records its session as the real program does.
The sandboxes that agent-run builds itself with bwrap are real."""
import contextlib
import fcntl
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

import pytest


BIN = Path(__file__).resolve().parents[3] / "home/dot_local/bin"
PROGRAM = BIN / "executable_agent-run"
CLOUD = {"astra": ("codex", "gpt-6.3-astra", "high"), "luna": ("codex", "gpt-6-luna", "low"),
         "neon": ("agy", "gemini-4-neon-high", "high"), "opus": ("claude", "claude-opus-5-6", "high"),
         "fable": ("claude", "claude-fable-5-2", "high")}
LOCAL_MODEL = "Qwen-Test"

FAKE = r'''
import json, os, re, subprocess, sys, time, urllib.request, uuid
from pathlib import Path

name, argv, session = Path(sys.argv[0]).name, sys.argv[1:], str(uuid.uuid4())
option = lambda flag: argv[argv.index(flag) + 1]
if name == "agy" and argv[0] == "login":
    print(os.environ.get("FAKE_LOGIN", ""), file=sys.stderr)
    sys.exit(1 if os.environ.get("FAKE_LOGIN") else 0)
prompt = option("-p") if name == "agy" else Path(argv[-1][1:]).read_text() if name == "omp" else sys.stdin.read()
packet = re.search(r"^Packet: (.*)$", prompt, re.M)
orders = re.search(r"^FAKE (.*)$", prompt + ("\n" + Path(packet[1]).read_text() if packet else ""), re.M)
plan = json.loads(orders[1]) if orders else {}
if name == "codex":
    os.chdir(option("-C"))
seen = subprocess.run(plan["sh"], shell=True, capture_output=True, text=True, stdin=subprocess.DEVNULL) if "sh" in plan else None
if "daemon" in plan:  # leaves its session and its parent, and ignores SIGTERM
    code = "import os,signal,sys,time\nos.setsid()\nif os.fork(): os._exit(0)\nsignal.signal(15,signal.SIG_IGN)\ntime.sleep(300)"
    subprocess.Popen([sys.executable, "-c", code, plan["daemon"]], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).wait()
for step in plan.get("steps", []):
    print("[" * 40000 + "]" * 40000 if step == "DEEP" else json.dumps(step), flush=True)
if "started" in plan:
    Path(plan["started"]).write_text("")
time.sleep(plan.get("sleep", 0))
answer = {"paths": [], "checks_run": [], "summary": seen.stdout + seen.stderr if seen else "done", "blockers": []}
if packet:
    answer = {"verdict": "PASS", "candidate": re.search(r"^Candidate: (.*)$", prompt, re.M)[1], "findings": [],
              "missing_evidence": [], "summary": answer["summary"]}
answer = plan["only"] if "only" in plan else answer | plan.get("answer", {})
tool = plan.get("tool")


def save(path, *rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows))


def emit(*rows):
    print(plan["raw"] if "raw" in plan else "\n".join(map(json.dumps, rows)))


if name == "codex":
    config = [argv[i + 1] for i, word in enumerate(argv) if word == "-c"]
    profile = re.search(r'"(.*)"', config[0])[1]
    table = json.loads(re.sub(r'"=', '":', config[1].split("filesystem=", 1)[1]))
    entries = [{"path": {"type": "special", "value": {"kind": path[1:]}} if path[0] == ":" else {"type": "path", "path": path},
                "access": access} for path, access in table.items()]
    entries += [{"path": {"type": "path", "path": path}, "access": "write"} for path in plan.get("also_writes", [])]
    effort = next(item for item in config if item.startswith("model_reasoning_effort")).split('"')[1]
    save(Path(os.environ["CODEX_HOME"], f"sessions/2026/01/02/rollout-2026-01-02T00-00-00-{session}.jsonl"),
         {"type": "turn_context", "payload": {
             "model": plan.get("model", option("-m")), "effort": plan.get("effort", effort),
             "active_permission_profile": {"id": plan.get("profile", profile)},
             "permission_profile": {"type": "managed", "file_system": {"type": "restricted", "entries": entries},
                                    "network": "enabled" if config[2].endswith("true") else "restricted"}}},
         {"type": "response_item", "payload": {"type": "function_call", "name": tool or "exec"}},
         {"type": "event_msg", "payload": {"type": "token_count", "info": {"total_token_usage": {"total_tokens": 7}}}})
    if answer is not None:
        Path(option("-o")).write_text(json.dumps(answer))
    emit({"type": "thread.started", "thread_id": session}, {"type": "error", "message": "Reconnecting... 2/5"},
         *([{"type": "item.completed", "item": {"type": "error", "message": plan["reports"]}}] if "reports" in plan else []),
         {"type": "turn.failed", "error": {"message": plan["fails"]}} if "fails" in plan else {"type": "turn.completed"})
elif name == "claude":
    model = {"fable": "claude-fable-5-2"}.get(option("--model"), option("--model"))
    home = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude")
    save(home / "projects/some-folder" / f"{session}.jsonl",
         {"type": "attachment", "attachment": {"type": "prompt_snapshot",
                                               "tools": [{"name": word} for word in option("--tools").split(",")]}},
         {"type": "api-request", "params": {"model": model, "output_config": {"effort": plan.get("effort", option("--effort"))}}},
         {"type": "assistant", "message": {"model": "<synthetic>", "content": []}},
         {"type": "assistant", "message": {"model": plan.get("model", model),
                                           "content": [{"type": "tool_use", "name": tool or "Read"}]}})
    emit({"type": "system", "subtype": "init"}, {"type": "result", "is_error": "fails" in plan, "result": plan.get("fails"), "session_id": session,
          "structured_output": answer, "usage": {"input_tokens": 1}, "total_cost_usd": 0.5})
elif name == "agy":
    save(Path(os.environ["AGENT_RUN_AGY_HOME"], f"brain/{session}/.system_generated/logs/transcript.jsonl"),
         {"type": "PLANNER_RESPONSE", "model": plan.get("model", option("--model")),
          "tool_calls": [{"name": tool or "run_command", "args": {"BypassSandbox": plan.get("bypass", "false")}}]})
    emit({"event": "init", "conversation_id": session},
         {"event": "result", "result": {
             "status": "ERROR" if "fails" in plan else "SUCCESS", "error": plan.get("fails"), "conversation_id": session,
             "usage": {"total_tokens": 9}, **({} if answer is None else {"structured_output": answer})}})
elif name == "omp":
    models = re.search(r"baseUrl: (\S+)", Path.home().joinpath(".omp/profiles/local/agent/models.yml").read_text())[1]
    served = json.load(urllib.request.urlopen(models + "/models", timeout=5))["data"][0]["id"]
    message = {"role": "assistant", "provider": "vllm", "model": plan.get("model", served), "stopReason": "stop",
               "usage": {"totalTokens": 11}, "content": [{"type": "toolCall", "name": tool or "read"},
                                                         {"type": "text", "text": "Here it is:\n```json\n" + json.dumps(answer) + "\n```"}]}
    save(Path(option("--session-dir"), f"x_{session}.jsonl"),
         {"type": "model_change", "model": option("--model"), "resolvedModelIsFallback": False},
         {"type": "thinking_level_change", "thinkingLevel": plan.get("effort", option("--thinking"))},
         {"type": "message", "message": message})
    emit({"type": "session", "id": session}, {"type": "message_end", "message": message})
if "after" in plan:
    print(plan["after"])
if "stderr" in plan:
    print(plan["stderr"], file=sys.stderr)
sys.exit(plan.get("exit", 0))
'''


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *map(str, args)], check=True, capture_output=True, text=True).stdout.strip()


def commit(repo, message="change"):
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", message)
    return git(repo, "rev-parse", "HEAD")


def running(marker):
    """Processes with marker in their command line."""
    table = subprocess.run(["ps", "-axww", "-o", "pid=,command="], capture_output=True, text=True, check=True).stdout
    return [int(line.split()[0]) for line in table.splitlines() if marker in line]


def children(pid):
    return [int(child) for child in subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()]


def wait_for(condition, seconds=10):
    end = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < end, "timed out"
        time.sleep(0.02)


class World:
    def __init__(self, tmp):
        self.tmp, self.home, self.runs, self.trees = tmp, tmp / "home", tmp / "runs", tmp / "trees"
        self.repo, self.bin = tmp / "repo", tmp / "bin"
        for folder in (self.home / ".ssh", self.repo, self.bin):
            folder.mkdir(parents=True)
        (self.home / ".ssh/id_test").write_text("PRIVATE KEY\n")
        for name in ("codex", "claude", "agy", "omp"):
            self.program(name, f"#!{sys.executable}\n{FAKE}")
        self.program("agent-quota", '#!/bin/sh\necho "$3" >> "$HOME/quota-calls"\necho "$FAKE_QUOTA"\n')
        self.program("systemd-run", '#!/bin/sh\nwhile [ "$1" != -p ]; do shift; done\n'
                                    'while [ "$1" = -p ]; do shift 2; done\nexec "$@"\n')
        shutil.copy(BIN / "executable_omp-local", self.bin / "omp-local")
        shutil.copy(BIN / "executable_repo-check", self.bin / "repo-check")
        self.program("mise", "#!/bin/sh\necho '[]'\n")  # repo-check finds no check here
        self.env = {
            "HOME": str(self.home), "PATH": f"{self.bin}:/usr/bin:/bin", "LANG": "C.UTF-8", "AGENT_RUN_HOME": str(self.runs),
            "AGENT_RUN_WORKTREE_ROOT": str(self.trees), "CODEX_HOME": str(self.home / ".codex"),
            "AGENT_RUN_AGY_HOME": str(self.home / ".gemini/antigravity-cli"),
            "FAKE_QUOTA": json.dumps({"codex": {"seven_day": 1}, "claude": {"seven_day": 1},
                                      "agy": {"gemini": {"seven_day": 1, "five_hour": 1}}})}
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "config", "user.name", "Test")
        git(self.repo, "config", "user.email", "test@example.invalid")
        (self.repo / "app.txt").write_text("".join(f"line {number}\n" for number in range(1, 21)))
        (self.repo / ".gitignore").write_text("*.ignored\n")
        self.base = commit(self.repo, "base")

    def program(self, name, text):
        (self.bin / name).write_text(text)
        (self.bin / name).chmod(0o755)

    def run(self, *args, **env):
        return subprocess.run([sys.executable, str(PROGRAM), *map(str, args)], env=self.env | env, cwd=self.repo,
                              capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

    def brief(self, plan=None, text="Do the thing."):
        path = self.tmp / f"brief-{uuid.uuid4().hex[:8]}.md"
        path.write_text(f"{text}\nFAKE {json.dumps(plan or {})}\n")
        return path

    def arguments(self, lane, plan, *args):
        head = ["ask", "--model", lane[4:]] if lane.startswith("ask ") else [lane]
        return [*head, "--repo", self.repo, "--brief", self.brief(plan), *args]

    def launch(self, lane, plan=None, *args, **env):
        done = self.run(*self.arguments(lane, plan, *args), **env)
        done.run, done.meta = self.last()
        return done

    def start(self, lane, plan, *args):
        """A launch in the background, once its harness is running."""
        started = self.tmp / f"started-{uuid.uuid4().hex}"
        plan = {"sh": "echo partial > partial.txt", "sleep": 60, "started": str(started)} | plan
        process = subprocess.Popen([sys.executable, str(PROGRAM), *map(str, self.arguments(lane, plan, *args))],
                                   env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        wait_for(started.exists)
        return process

    def last(self):
        runs = [path for path in self.runs.glob("*/meta.json")] if self.runs.is_dir() else []
        if not runs:
            return None, None
        run = max(runs, key=lambda path: path.parent.stat().st_ctime_ns).parent
        return run, json.loads((run / "meta.json").read_text())

    def answer(self, run=None):
        return json.loads(((run or self.last()[0]) / "result.json").read_text())

    def status(self):
        return git(self.repo, "status", "--porcelain")

    def edit(self, name, **changes):
        run = self.runs / name
        meta = json.loads((run / "meta.json").read_text()) | changes
        (run / "meta.json").write_text(json.dumps(meta))
        return meta


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path)


def sandbox_works():
    return bool(shutil.which("bwrap")) and subprocess.run(
        ["bwrap", "--dev-bind", "/", "/", "--unshare-all", "true"], capture_output=True).returncode == 0


needs_bwrap = pytest.mark.skipif(not sandbox_works(), reason="needs bwrap and user namespaces")
CONSULTS = [pytest.param("ask astra"), pytest.param("ask luna"), pytest.param("ask neon"),
            pytest.param("ask opus", marks=needs_bwrap), pytest.param("ask fable", marks=needs_bwrap)]


@pytest.fixture
def local(world):
    """A vLLM-like server that the local OMP profile names."""
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = json.dumps({"data": [{"id": LOCAL_MODEL}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_):
            pass
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    profile = world.home / ".omp/profiles/local/agent"
    profile.mkdir(parents=True)
    (profile / "models.yml").write_text(f"providers:\n  vllm:\n    baseUrl: http://127.0.0.1:{server.server_port}/v1\n"
                                        f"    models:\n      - id: {LOCAL_MODEL}\n")
    (profile / "config.yml").write_text(f"modelRoles:\n  default: vllm/{LOCAL_MODEL}:medium\n")
    yield world
    server.shutdown()
    server.server_close()


# Consults and their receipts

@pytest.mark.parametrize("lane", CONSULTS)
def test_consult_returns_its_answer_and_an_attested_receipt(world, lane):
    done = world.launch(lane, {"answer": {"summary": "looks right"}}, "--name", "first-look")
    harness, model, effort = CLOUD[lane[4:]]
    assert done.returncode == 0, done.stdout + done.stderr
    meta = done.meta
    assert re.fullmatch(r"\d{8}T\d{6}-ask-first-look", meta["run"]) and done.run.name == meta["run"]
    assert (meta["state"], meta["lane"], meta["model"], meta["effort"]) == ("ok", "ask", model, effort)
    assert meta["child"]["harness"] == meta["pool"] == harness and meta["child"]["transcript_verified"] is True
    assert Path(meta["child"]["transcript_path"]).is_file() and meta["tokens"]
    assert all(meta["verification"][key] is True for key in ("model_ok", "effort_ok", "sandbox_ok"))
    assert meta["verification"]["issues"] == [] and meta["ended_at"] > meta["started_at"]
    assert meta["repo"] == str(world.repo) and meta["worktree"] is None
    assert meta["network"] is (harness == "codex")
    assert world.answer()["summary"] == "looks right"
    assert done.stdout.splitlines() == [f"{meta['run']} ok ask/{model}", f"result: {done.run}/result.json",
                                        "summary: looks right"]
    assert world.status() == "" and not (done.run / "child/tmp").exists()


@pytest.mark.parametrize("lane", CONSULTS)
@pytest.mark.parametrize("plan, field", [({"model": "gpt-other"}, "model_ok"), ({"effort": "minimal"}, "effort_ok"),
                                         ({"tool": "spawn_agent"}, "")])
def test_a_wrong_model_effort_or_tool_fails_the_run(world, lane, plan, field):
    if lane == "ask neon" and "effort" in plan:  # agy's model name carries its effort
        plan = {"model": "gemini-4-neon-low"}
    done = world.launch(lane, plan)
    assert done.returncode == 1 and done.meta["state"] == "unverified"
    assert any((field or "spawn_agent") in issue or "spawned" in issue for issue in done.meta["verification"]["issues"])
    assert "result:" not in done.stdout and "verification: " in done.stdout


@pytest.mark.parametrize("plan", [{"profile": "someone-elses"}, {"also_writes": ["/home"]}])
def test_codex_must_have_run_under_the_requested_sandbox(world, plan):
    done = world.launch("ask astra", plan)
    assert done.meta["state"] == "unverified" and done.meta["verification"]["sandbox_ok"] is False


@pytest.mark.parametrize("lane, plan, error", [
    ("ask astra", {"fails": "usage limit reached", "exit": 1, "only": None}, "usage limit reached"),
    ("ask opus", {"fails": "usage limit reached", "exit": 1}, "usage limit reached"),
    ("ask neon", {"fails": "interrupted", "exit": 1}, "interrupted"),
    ("ask astra", {"raw": "", "stderr": "boom: no such profile", "exit": 2}, "boom: no such profile"),
    ("ask neon", {"raw": "", "exit": 3}, "the harness exited 3")])
def test_a_failed_harness_says_why(world, lane, plan, error):
    done = world.launch(lane, plan)
    assert done.returncode == 1 and done.meta["state"] == "failed" and error in done.meta["error"]
    assert f"error: {done.meta['error']}" in done.stdout


def test_a_job_the_plan_cut_short_is_never_clean(world):
    done = world.launch("ask opus", {"fails": "usage limit reached"})  # with an answer and a clean exit
    assert done.returncode == 1 and done.meta["state"] == "unverified" and "result:" not in done.stdout


def test_blockers_are_reported_and_are_not_success(world):
    done = world.launch("ask luna", {"answer": {"blockers": ["no \x1b[2Jaccess"]}})
    assert done.returncode == 1 and done.meta["state"] == "blockers"
    assert "blocker: no  [2Jaccess" in done.stdout


STARTS = {"ask astra": lambda name: {"type": "item.started", "item": {"type": name, "command": "SECRET"}},
          "ask neon": lambda name: {"event": "step_update", "step_update": {
              "step_type": "tool", "state": "ACTIVE", "tool_name": name, "tool_info": {"parameters": {"q": "SECRET"}}}},
          "ask opus": lambda name: {"type": "assistant", "message": {"content": [
              {"type": "tool_use", "name": name, "input": {"q": "SECRET"}}]}}}


@pytest.fixture
def fast(monkeypatch, tmp_path):
    """agent-run with a line every half second instead of every minute."""
    path = tmp_path / "agent-run"
    path.write_text(PROGRAM.read_text().replace("PROGRESS_EVERY = 60 ", "PROGRESS_EVERY = 0.5 "))
    monkeypatch.setitem(globals(), "PROGRAM", path)


@pytest.mark.parametrize("lane, search", [("ask astra", "web_search"), ("ask neon", "search_web"),
                                          pytest.param("ask opus", "WebSearch", marks=needs_bwrap)])
def test_progress_counts_steps_on_stderr_without_worker_text(world, fast, lane, search):
    events = [STARTS[lane](search), STARTS[lane]("evil\x1b[2J\nforged"), {"type": "item.started"},
              {"type": "item.started", "item": {"type": "tool_call", "tool": "exec"}}]
    done = world.run("--json", *world.arguments(lane, {"steps": events, "sleep": 1.4}))
    assert done.returncode == 0 and json.loads(done.stdout)["meta"]["state"] == "ok"
    assert "1 searches, 1 other steps\n" in done.stderr and "no new step for" in done.stderr
    assert not re.search("SECRET|evil|forged|\x1b", done.stderr)


@pytest.mark.parametrize("closed", [True, False])
def test_an_unread_stderr_cannot_hold_up_or_fail_a_run(world, fast, closed):
    reader, writer = os.pipe()
    os.set_blocking(writer, False)
    with contextlib.suppress(BlockingIOError):
        while True:
            os.write(writer, b"x" * 4096)
    os.set_blocking(writer, True)
    if closed:
        os.close(reader)
    done = subprocess.run([sys.executable, str(PROGRAM), *map(str, world.arguments("ask astra", {"sleep": 1.2}))],
                          env=world.env, cwd=world.repo, stdout=subprocess.PIPE, stderr=writer, timeout=30)
    assert done.returncode == 0 and world.last()[1]["state"] == "ok"


def test_repeated_agy_updates_count_once_and_only_a_last_result_counts(world, fast):
    step = STARTS["ask neon"]("search_web")
    step["step_update"]["step_index"] = 4
    done = world.launch("ask neon", {"steps": [step, step], "sleep": 0.8, "after": '{"event": "x", "result": {"status": "SUCCESS"}}'})
    assert "] 1 searches\n" in done.stderr and done.meta["state"] == "unverified" and "agy printed no result" in done.stdout


def test_a_line_no_parser_can_read_does_not_stop_the_harness(world, fast):
    done = world.launch("ask astra", {"steps": ["DEEP", STARTS["ask astra"]("web_search")], "sleep": 1.4})
    assert "] 1 searches; no new step for" in done.stderr and done.meta["exit_code"] == 0


@pytest.mark.parametrize("lane", [pytest.param("ask opus", marks=needs_bwrap), "ask neon"])
def test_a_torn_event_after_success_is_not_verified(world, lane):
    done = world.launch(lane, {"after": '{"type": "result", "is_err'})
    assert done.returncode == 1 and done.meta["state"] == "unverified" and "unreadable" in done.stdout


def test_custom_schema_is_sent_and_enforced(world):
    schema = world.tmp / "schema.json"
    schema.write_text(json.dumps({"type": "object", "properties": {"n": {"type": "integer", "minimum": 1}}, "required": ["n"],
                                  "additionalProperties": False}))
    done = world.launch("ask astra", {"only": {"n": 3}}, "--schema", schema, "--json")
    assert json.loads(done.stdout)["result"] == {"n": 3} and json.loads(done.stdout)["meta"]["state"] == "ok"
    for wrong in ({"n": 0}, {"n": "3"}, {"n": True}, {}, {"n": 3, "extra": 1}, [], None):
        assert world.launch("ask astra", {"only": wrong}, "--schema", schema).meta["state"] == "unverified", wrong


def test_a_missing_agy_answer_is_not_success(world):
    done = world.launch("ask neon", {"only": None})
    assert done.returncode == 1 and done.meta["state"] == "unverified"


def test_a_brief_too_long_for_an_argument_reaches_agy_as_a_file(world):
    brief = world.brief({}, "x" * 130_000)
    assert world.run("ask", "--model", "neon", "--brief", brief).returncode == 0
    run, _ = world.last()
    assert str(run / "brief.md") in (run / "prompt.md").read_text()
    assert (run / "brief.md").read_bytes() == brief.read_bytes()


# Workers

def test_a_worker_returns_a_complete_patch_from_its_own_worktree(world):
    (world.repo / "old.bin").write_bytes(bytes(range(256)))
    (world.repo / "gone.txt").write_text("gone\n")
    commit(world.repo)
    work = ("echo changed >> app.txt; rm gone.txt; mv old.bin new.bin; mkdir d; printf '#!/bin/sh\\n' > d/run; chmod +x d/run; "
            "ln -s d link; echo x > junk.ignored; echo tmp > $TMPDIR/scratch")
    for lane in ("astra", "neon"):
        done = world.launch(lane, {"sh": work}, "--name", lane)
        meta = done.meta
        assert done.returncode == 0, done.stdout + done.stderr
        assert meta["worktree"] == str(world.trees / f"repo-{meta['run']}") and meta["base"] == git(world.repo, "rev-parse", "HEAD")
        assert set(meta["changed_paths"]) == {"app.txt", "gone.txt", "old.bin", "new.bin", "d/run", "link"}
        assert meta["ignored_new_files"] == ["junk.ignored"] and "app.txt" in meta["diffstat"]
        assert f"patch: {done.run}/result.patch" in done.stdout
        assert world.status() == ""
        clone = world.tmp / f"clone-{lane}"
        git(world.tmp, "clone", "-q", world.repo, clone)
        git(clone, "apply", "--index", done.run / "result.patch")
        assert (clone / "new.bin").read_bytes() == bytes(range(256)) and os.access(clone / "d/run", os.X_OK)
        assert (clone / "link").is_symlink() and not (clone / "gone.txt").exists()


def test_a_worker_starts_from_the_given_base(world):
    (world.repo / "app.txt").write_text("newer\n")
    commit(world.repo)
    done = world.launch("astra", {"sh": "cat app.txt"}, "--base", world.base[:10])
    assert done.meta["base"] == world.base and world.answer()["summary"].startswith("line 1\n")
    assert world.launch("astra", {}, "--base", "no-such-branch").meta["state"] == "failed"


def test_setup_runs_first_with_the_directors_ssh_agent(world):
    done = world.launch("astra", {"sh": "cat made.txt; echo ${SSH_AUTH_SOCK:-none}"}, "--setup",
                        "echo $SSH_AUTH_SOCK ${OPENAI_API_KEY:-nokey} > made.txt; touch deps.ignored",
                        SSH_AUTH_SOCK="/agent.sock", OPENAI_API_KEY="k")
    assert world.answer()["summary"] == "/agent.sock nokey\nnone\n" and done.meta["ignored_new_files"] == []
    failed = world.launch("astra", {}, "--setup", "echo broken; exit 4")
    assert failed.meta["state"] == "failed" and "exit 4" in failed.meta["error"]
    assert (failed.run / "setup.log").read_text() == "broken\n"


def test_nested_repository_is_reported_instead_of_silently_lost(world):
    done = world.launch("astra", {"sh": "git init -q sub && cd sub && echo a > a && git add a && "
                                        "git -c user.name=a -c user.email=a@b commit -qm a"})
    assert done.returncode == 1 and "nested Git repository" in done.meta["error"] + str(done.meta["verification"])
    assert world.run("gc", done.meta["run"]).returncode == 1 and Path(done.meta["worktree"], "sub/a").exists()


# Stopping: time limits, cancel, and a runner or guard that dies

STOPPABLE = ["astra", pytest.param("ask opus", marks=needs_bwrap)]


@pytest.mark.parametrize("lane", ["astra", "neon"])
def test_time_limit_stops_everything_and_keeps_the_patch(world, lane):
    marker = f"daemon-{uuid.uuid4()}"
    done = world.launch(lane, {"sh": "echo partial > partial.txt", "daemon": marker, "sleep": 60}, "--timeout", "1")
    assert done.returncode == 1 and done.meta["state"] == "timeout" and "time limit" in done.meta["error"]
    assert not running(marker) and not (done.run / "result.json").exists()
    assert "partial.txt" in (done.run / "result.patch").read_text()


def test_nothing_survives_a_normal_exit(world):
    marker = f"daemon-{uuid.uuid4()}"
    done = world.launch("ask astra", {"daemon": marker})
    assert done.returncode == 0 and not running(marker)


@pytest.mark.parametrize("lane", STOPPABLE)
def test_cancel_stops_a_run(world, lane):
    marker = f"daemon-{uuid.uuid4()}"
    plan = {"daemon": marker} | ({"sh": "true", "started": str(world.repo / "started")} if lane == "ask opus" else {})
    if lane == "ask opus":  # its inputs are read-only, so it cannot say that it started
        process = subprocess.Popen([sys.executable, str(PROGRAM), *map(str, world.arguments(
            lane, {"daemon": marker, "sleep": 60}))], env=world.env, stdout=subprocess.PIPE, text=True)
        wait_for(lambda: running(marker))
    else:
        process = world.start(lane, plan)
    run, meta = world.last()
    assert meta["state"] == "running" and f"{run.name} running" in world.run("list").stdout
    assert world.run("gc", run.name).returncode == 1  # still active
    done = world.run("cancel", run.name)
    assert done.returncode == 0 and done.stdout.strip() == f"{run.name} cancelled"
    assert process.wait(10) == 1 and not running(marker)
    assert world.run("cancel", run.name).returncode == 1


def test_a_signal_to_the_runner_cancels_and_keeps_the_patch(world):
    process = world.start("astra", {})
    process.send_signal(signal.SIGTERM)
    process.wait(15)
    run, meta = world.last()
    assert meta["state"] == "cancelled" and "partial.txt" in (run / "result.patch").read_text()


def test_a_killed_runner_leaves_no_process_and_its_patch_is_recovered(world):
    marker = f"daemon-{uuid.uuid4()}"
    process = world.start("neon", {"daemon": marker})
    process.kill()
    process.wait()
    wait_for(lambda: not running(marker), 20)
    run, _ = world.last()
    wait_for(lambda: "abandoned" in world.run("list").stdout)
    done = world.run("show", run.name)
    assert done.stdout.startswith(f"{run.name} abandoned neon/")
    assert "partial.txt" in (run / "result.patch").read_text()
    assert json.loads((run / "meta.json").read_text())["state"] == "abandoned"


def test_a_killed_guard_leaves_no_process(world):
    marker = f"daemon-{uuid.uuid4()}"
    process = world.start("astra", {"daemon": marker})
    os.kill(children(process.pid)[0], signal.SIGKILL)
    process.wait(20)
    assert world.last()[1]["state"] == "failed" and not running(marker)


# Admission

CLOUD_SLOTS = max(10, os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (6 << 30))


def hold(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    file = open(path, "w")
    fcntl.flock(file, fcntl.LOCK_EX)
    return file


@pytest.mark.parametrize("lane, names", [("ask luna", [f"cloud-{i}" for i in range(CLOUD_SLOTS)]),
                                         ("ask opus", [f"claude-{i}" for i in range(CLOUD_SLOTS)]), ("neon", [f"agy-{i}" for i in range(CLOUD_SLOTS)])])
def test_each_provider_has_its_slots(world, lane, names):
    held = [hold(world.runs / ".slots" / f"{name}.lock") for name in names]
    done = world.launch(lane, {}, "--wait", "0")
    assert done.returncode == 75 and done.meta is None and "slots busy" in done.stderr
    held.pop().close()
    if lane != "ask opus":
        assert world.launch(lane, {}, "--wait", "0").returncode == 0


def test_a_launch_waits_for_a_slot(world):
    held = [hold(world.runs / f".slots/cloud-{index}.lock") for index in range(CLOUD_SLOTS)]
    threading.Timer(0.7, held[1].close).start()
    done = world.launch("ask luna", {}, "--wait", "30")
    assert done.returncode == 0 and "queued for a codex slot" in done.stderr


def test_a_release_review_goes_ahead_of_the_queue(world):
    slots = world.runs / ".slots"
    waiting = hold(slots / "codex-first-1.lock")  # a live --first launch in the queue
    assert world.launch("ask luna", {}, "--wait", "0").returncode == 75
    assert world.launch("ask luna", {}, "--wait", "0", "--first").returncode == 0
    waiting.close()  # that launch ended without tidying up
    assert world.launch("ask luna", {}, "--wait", "0").returncode == 0
    assert not list(slots.glob("*-first-*"))


def test_quota(world):
    later = time.time() + 3600
    spent = {"FAKE_QUOTA": json.dumps({"codex": {"seven_day": 95.1, "seven_day_resets_at": later}, "agy": {
        "gemini": {"seven_day": 5, "five_hour": 96, "five_hour_resets_at": later}}})}
    for lane in ("ask luna", "neon"):
        done = world.launch(lane, {}, **spent)
        assert done.returncode == 77 and done.meta is None and "--ignore-quota" in done.stderr
    assert (world.home / "quota-calls").read_text() == "codex\nagy\n"
    assert world.launch("ask luna", {}, "--ignore-quota", **spent).returncode == 0
    for unknown in ("", "[]", '{"codex": {"seven_day": 99, "stale": true}}', '{"codex": {"seven_day": 99, "seven_day_resets_at": 5}}'):
        done = world.launch("ask luna", {}, FAKE_QUOTA=unknown)
        assert done.returncode == 0 and "quota is unknown for codex" in done.stderr
    assert world.launch("ask luna", {}, FAKE_QUOTA='{"codex": {"seven_day": 95}}').returncode == 0


def test_agy_without_a_sign_in_fails_before_quota(world):
    done = world.launch("ask neon", {}, FAKE_LOGIN="Not signed in; run agy login")
    assert done.returncode == 1 and "agy login" in done.stderr and not (world.home / "quota-calls").exists()
    assert world.launch("ask neon", {}, FAKE_LOGIN="could not verify saved credentials").returncode == 0


@pytest.mark.parametrize("args, env, code, said", [
    (["astra", "--repo", ".", "--brief", "b"], {"AGENT_RUN_CHILD": "1"}, 3, "cannot launch"),
    (["list"], {"CODEX_SANDBOX": "seatbelt"}, 3, "cannot launch"),
    (["ask", "--model", "opus", "--brief", "b"], {"AGENT_LOCAL_ONLY": "1"}, 3, "refuses cloud"),
    (["ask", "--model", "astra", "--net", "--brief", "b"], {}, 2, "requires --model neon"),
    (["ask", "--model", "sol", "--brief", "b"], {}, 2, "invalid choice"),
    (["ask", "--model", "luna", "--brief", "b", "--timeout", "6000", "--wait", "1200"], {"CLAUDE_CODE_SESSION_ID": "s"}, 2, "exceeds 7000"),
    (["ask", "--model", "luna", "--brief", "missing"], {}, 1, "missing"),
    (["ask", "--model", "luna", "--brief", "b", "--name", "a/b"], {}, 1, "name must be"),
    (["neon", "--repo", ".", "--brief", "b", "--timeout", "0"], {}, 2, "more than zero"),
    (["show", "../x"], {}, 1, "invalid run id")])
def test_refusals_happen_before_anything_starts(world, args, env, code, said):
    (world.repo / "b").write_text("brief\n")
    done = world.run(*args, **env)
    assert done.returncode == code and said in done.stderr and world.last()[0] is None


def test_help_works_in_a_worker(world):
    for args in (["--help"], *([lane, "--help"] for lane in "ask audit astra neon local list show cancel gc accept".split())):
        assert world.run(*args, AGENT_RUN_CHILD="1").returncode == 0


def test_receipt_names_the_directing_session(world):
    assert world.launch("ask luna", {}, CLAUDE_CODE_SESSION_ID="abc").meta["parent"] == {"harness": "claude", "session_id": "abc"}
    assert world.launch("ask luna", {}, AGENT_RUN_PARENT="agy").meta["parent"]["harness"] == "agy"
    assert world.launch("ask luna", {}).meta["parent"] == {"harness": "none", "session_id": None}


# What workers can reach

@pytest.mark.parametrize("lane", CONSULTS)
def test_no_worker_inherits_credentials_or_sockets(world, lane):
    secret = {"OPENAI_API_KEY": "s", "GH_TOKEN": "s", "SSH_AUTH_SOCK": "s", "DBUS_SESSION_BUS_ADDRESS": "s", "HERDR_ENV": "s",
              "XDG_RUNTIME_DIR": "s", "CLAUDE_CODE_SESSION_ID": "s", "GIT_DIR": "s"}
    world.launch(lane, {"sh": "env"}, **secret)
    seen = dict(line.split("=", 1) for line in world.answer()["summary"].splitlines() if "=" in line)
    assert not secret.keys() & seen.keys() and seen["AGENT_RUN_CHILD"] == "1"


def command_of(world, name):
    """Replace a harness with one that records its arguments."""
    log = world.tmp / f"{name}-argv.json"
    real = (world.bin / name).read_text()
    world.program(name, real.replace("import json,", f"import json, sys; 'login' in sys.argv or open({str(log)!r}, 'w')"
                                                     ".write(json.dumps(sys.argv))\nimport", 1))
    return lambda: json.loads(log.read_text())


def codex_grants(argv):
    return json.loads(next(word for word in argv if ".filesystem=" in word).split("filesystem=")[1].replace('"="', '":"'))


def test_codex_sandbox_grants(world):
    for store in (".claude", ".gemini", ".config/gh"):
        (world.home / store).mkdir(parents=True)
    argv = command_of(world, "codex")
    other = world.tmp / "other"
    other.mkdir()
    world.launch("ask astra", {}, "--add-dir", other)
    grants = codex_grants(argv())
    assert {":minimal", str(world.repo), str(other)} <= grants.keys() and set(grants.values()) == {"read"}
    assert ":root" not in grants and str(world.home) not in grants
    meta = world.launch("astra", {}).meta
    grants = codex_grants(argv())
    assert {path for path, access in grants.items() if access == "write"} == {
        meta["worktree"], str(world.last()[0] / "child/tmp")}
    assert grants[meta["worktree"] + "/.git"] == "read"
    denied = {path for path, access in grants.items() if access == "deny"}
    assert {str(world.home / name) for name in (".claude", ".gemini", ".config/gh", ".ssh")} <= denied
    assert any(word.endswith("network.enabled=true") for word in argv())
    world.launch("astra", {}, "--net")  # the documented grant of fleet access
    denied = {path for path, access in codex_grants(argv()).items() if access == "deny"}
    assert str(world.home / ".claude") in denied and str(world.home / ".ssh") not in denied
    assert world.launch("astra", {}, "--no-net").meta["network"] is False
    assert any(word.endswith("network.enabled=false") for word in argv())


def test_agy_settings(world):
    argv = command_of(world, "agy")
    world.launch("ask neon", {})
    settings = json.loads(argv()[argv().index("--settings") + 1])
    assert "--sandbox" in argv() and settings["enableTerminalSandbox"] is True
    assert "write_file(*)" in settings["permissions"]["deny"] and "mcp(*)" in settings["permissions"]["deny"]
    assert f"read_file({world.repo})" in settings["permissions"]["allow"]
    assert "command(*)" not in settings["permissions"]["allow"] and settings["permissions"]["ask"] == []
    meta = world.launch("neon", {}).meta
    settings = json.loads(argv()[argv().index("--settings") + 1])
    assert f"write_file({meta['worktree']})" in settings["permissions"]["allow"]
    assert world.launch("neon", {"bypass": "true"}).meta["state"] == "unverified"


@needs_bwrap
@pytest.mark.parametrize("lane", ["ask neon", "neon"])
def test_neon_with_net_has_the_host_but_not_the_checkout(world, lane):
    (world.home / ".claude").mkdir()
    (world.home / ".claude/.credentials.json").write_text("other provider")
    (world.home / ".ssh/config").write_text("Host x\n")
    done = world.launch(lane, {"sh": f"cat ~/.ssh/id_test; ls -A ~/.claude; command -v ssh; echo mine > new.txt; "
                                     f"touch {world.repo}/stray {world.repo}/.git/stray"}, "--net")
    assert done.returncode == 0, done.stdout + done.stderr
    said = world.answer()["summary"]
    assert "PRIVATE KEY" in said and "credentials" not in said and f"{done.run}/ssh-bin/ssh" in said
    assert said.count("Read-only file system") == 2 and world.status() == ""
    assert lane != "neon" or done.meta["changed_paths"] == ["new.txt"]
    assert done.meta["sandbox"] == "agy-host"


@needs_bwrap
def test_claude_consult_sees_its_inputs_and_not_the_home(world):
    claude = world.home / ".claude"
    (claude / "projects/other").mkdir(parents=True)
    (claude / "projects/other/old.jsonl").write_text("private session")
    (claude / ".credentials.json").write_text("claude sign-in")
    (claude / "history.jsonl").write_text("private history")
    (world.home / ".config/gh").mkdir(parents=True)
    (world.home / ".config/gh/hosts.yml").write_text("token")
    notes = world.home / "notes"
    notes.mkdir()
    (notes / "a.txt").write_text("an input")
    (world.runs / "20260101T000000-ask-other").mkdir(parents=True)
    done = world.launch("ask opus", {"sh": f"cat app.txt | head -1; cat ~/notes/a.txt ~/.claude/.credentials.json; echo; "
                                           f"cat ~/.claude/history.jsonl; find ~/.ssh ~/.config ~/.claude/projects {world.runs} "
                                           "-type f; touch app.txt"}, "--add-dir", notes)
    assert done.returncode == 0, done.stdout + done.stderr
    lines = world.answer()["summary"].splitlines()
    assert lines[:2] == ["line 1", "an inputclaude sign-in"] and len(lines) == 3 and "Read-only" in lines[2]
    assert done.meta["ask_state_isolated"] is True
    assert (claude / "projects/other/old.jsonl").read_text() == "private session"
    refused = world.launch("ask opus", {}, "--add-dir", world.home)
    assert refused.meta["state"] == "failed" and "contains HOME" in refused.meta["error"]


def test_claude_gets_only_reading_tools(world):
    argv = command_of(world, "claude")
    world.launch("ask opus", {})
    if not world.last()[1].get("ask_state_isolated") or sandbox_works():
        words = argv()
        assert words[words.index("--tools") + 1] == words[words.index("--allowedTools") + 1] == "Read,Grep,Glob,WebSearch,WebFetch"
        denied = words[words.index("--disallowedTools") + 1].split(",")
        assert {"mcp__*", "Bash", "Edit", "Write", f"Read(/{world.home}/.ssh/**)"} <= set(denied)
        assert words[words.index("--permission-mode") + 1] == "dontAsk" and "--safe-mode" in words


# The local model

@needs_bwrap
def test_local_worker_edits_its_worktree_through_the_relay(local):
    done = local.launch("local", {"sh": "echo local >> app.txt; cat .git 2>/dev/null"})
    assert done.returncode == 0, done.stdout + done.stderr + (done.run / "stderr.log").read_text()
    assert (done.meta["model"], done.meta["effort"], done.meta["tokens"]) == (LOCAL_MODEL, "medium", 11)
    assert done.meta["changed_paths"] == ["app.txt"] and local.answer()["summary"] == ""
    assert local.status() == "" and not (local.home / "quota-calls").exists()


@needs_bwrap
def test_local_consult_has_no_network_and_its_changes_vanish(local, tmp_path):
    linked = local.home / "src"
    linked.symlink_to(local.repo.parent)
    probe = "import socket; socket.create_connection(('1.1.1.1', 53), 3)"
    done = local.run("ask", "--model", "local", "--repo", linked / "repo", "--brief", local.brief({
        "sh": f"echo changed > app.txt; cat app.txt {linked}/repo/app.txt; git log --oneline | wc -l; ls -A ~/.ssh; "
              f"{sys.executable} -c \"{probe}\" 2>&1 | tail -1; env | grep -c SECRET; echo x > ~/.omp/profiles/local/new"}),
        MY_SECRET="s")
    run, meta = local.last()
    assert done.returncode == 0, done.stdout + done.stderr + (run / "stderr.log").read_text()
    said = local.answer()["summary"].splitlines()
    assert said[:3] == ["changed", "changed", "1"] and "No such file" in local.answer()["summary"]
    assert any("unreachable" in line for line in said) and "0" in said
    assert local.status() == "" and not (local.home / ".omp/profiles/local/new").exists()


@needs_bwrap
@pytest.mark.parametrize("plan", [{"model": "Other"}, {"effort": "low"}, {"tool": "write"}])
def test_local_mismatch_fails_the_run(local, plan):
    assert local.launch("ask local", plan).meta["state"] == "unverified"


@needs_bwrap
def test_local_run_stops_at_its_time_limit(local):
    marker = f"daemon-{uuid.uuid4()}"
    done = local.launch("local", {"daemon": marker, "sleep": 60}, "--timeout", "2")
    assert done.meta["state"] == "timeout" and not running(marker)


@needs_bwrap
@pytest.mark.parametrize("endpoint, said", [("http://8.8.8.8/v1", "private IP"), ("https://10.0.0.1/v1", "private IP"),
                                            ("http://example.com/v1", "private IP"), ("http://127.0.0.1:9/v1", "not answering")])
def test_local_refuses_any_endpoint_that_is_not_the_local_model(local, endpoint, said):
    path = local.home / ".omp/profiles/local/agent/models.yml"
    path.write_text(re.sub(r"baseUrl: \S+", f"baseUrl: {endpoint}", path.read_text()))
    done = local.launch("ask local", {}, AGENT_LOCAL_ONLY="1")
    assert done.meta["state"] == "failed" and said in done.meta["error"]


# Audits

FINDING = {"severity": "major", "location": "app.txt:1", "claim": "It breaks.", "counterexample": "An empty file."}


def audit(world, plan=None, *, base=None, candidate=None, lines=(), extra=()):
    candidate = candidate or git(world.repo, "rev-parse", "HEAD")
    packet = world.tmp / "packet.md"
    packet.write_text("\n".join([f"Audited-Range: {base or world.base}..{candidate}", "Threat-Model: web pages", *lines,
                                 f"FAKE {json.dumps(plan or {})}", ""]))
    done = world.run("audit", "--repo", world.repo, "--packet", packet, "--candidate", candidate[:12], *extra)
    done.run, done.meta = world.last()
    return done


@pytest.fixture
def candidate(world):
    (world.repo / "app.txt").write_text("candidate\n")
    return commit(world.repo, "candidate")


def test_audit_pass_binds_the_exact_commit(world, candidate):
    (world.repo / "app.txt").write_text("uncommitted\n")
    done = audit(world, {"sh": "cat app.txt; ls -A"})
    assert done.returncode == 0, done.stdout + done.stderr
    meta, result = done.meta, world.answer()
    assert (meta["state"], meta["lane"], meta["model"], meta["base"], meta["audit_base"]) == (
        "ok", "audit", "gpt-6.3-astra", candidate, world.base)
    assert result["accepted"] is True and result["verdict"] == "PASS" and result["candidate"] == candidate
    assert result["summary"] == "candidate\n.gitignore\napp.txt\n" and result["packet_sha256"] == meta["packet_sha256"]
    assert not (done.run / "tree").exists() and (done.run / "packet.md").exists()


@pytest.mark.parametrize("plan", [
    {"answer": {"findings": [FINDING]}}, {"answer": {"missing_evidence": ["tests"]}}, {"answer": {"candidate": "0" * 40}},
    {"answer": {"verdict": "UNVERIFIED"}}, {"answer": {"verdict": "BLOCK"}}, {"model": "gpt-6-luna"}, {"exit": 1},
    {"reports": "This turn was served by gpt-6-luna"},
    {"answer": {"verdict": "MAYBE"}}, {"only": None}, {"profile": "other"}])
def test_anything_short_of_a_consistent_pass_is_not_accepted(world, candidate, plan):
    done = audit(world, plan)
    assert done.returncode == 1 and done.meta["state"] in ("unverified", "failed")
    result = world.answer()
    assert result["accepted"] is False and result["verdict"] == "UNVERIFIED" and result["candidate"] == candidate


def test_a_block_can_be_repaired_and_re_audited(world, candidate):
    blocked = audit(world, {"answer": {"verdict": "BLOCK", "findings": [FINDING, FINDING | {"severity": "blocker"}]}})
    assert blocked.returncode == 1 and blocked.meta["state"] == "blockers" and world.answer()["accepted"] is True
    line = f"Prior-Audit: {blocked.meta['run']}"
    assert "2 blocking findings" in blocked.stdout and line in blocked.stdout.splitlines()
    assert "  blocker app.txt:1: It breaks." in blocked.stdout
    same = audit(world, {"answer": {"verdict": "BLOCK", "findings": [FINDING, FINDING | {"severity": "blocker"}]}}, lines=[line])
    assert same.returncode == 2 and "add the new evidence" in same.stderr
    (world.repo / "app.txt").write_text("repaired\n")
    repaired = commit(world.repo, "repair")
    time.sleep(1.1)  # run ids carry seconds
    done = audit(world, lines=[line])
    assert done.returncode == 0 and done.meta["prior_candidate"] == candidate and done.meta["base"] == repaired
    prompt = (done.run / "prompt.md").read_text()
    assert "+repaired" in (done.run / "repair.diff").read_text() and "An empty file." in prompt and candidate in prompt
    assert audit(world, lines=[f"Prior-Audit: {done.meta['run']}"]).returncode == 2  # a PASS is no prior block
    assert audit(world, lines=["Prior-Audit: none-such"]).returncode == 2
    assert audit(world, lines=[line], base=candidate).returncode == 2  # another range


def test_audit_packet_must_name_the_range_and_threat_model(world, candidate):
    packet = world.tmp / "p.md"
    good = [f"Audited-Range: {world.base}..{candidate}", "Threat-Model: x"]
    for lines, given in (([good[0]], candidate), ([good[1]], candidate), (good + good[:1], candidate), (good, "main"),
                         (good, world.base), ([f"Audited-Range: {candidate}..{candidate[::-1]}", good[1]], candidate),
                         ([f"Audited-Range: {'1' * 40}..{candidate}", good[1]], candidate), ([good[0], "Threat-Model:"], candidate)):
        packet.write_text("\n".join(lines))
        done = world.run("audit", "--repo", world.repo, "--packet", packet, "--candidate", given)
        assert done.returncode == 1 and world.last()[0] is None, (lines, given)


# Accept

def worker(world, sh="sed 's/^line 2$/line two/' app.txt > new.txt; cat new.txt > app.txt; echo new > new.txt", **plan):
    done = world.launch("astra", {"sh": sh} | plan)
    assert done.returncode == 0, done.stdout + done.stderr
    return done.run.name


def with_check(world, script):
    """Give the repository a check, through a mise that knows only this task."""
    world.program("mise", '#!/bin/sh\nwhile [ $# -gt 0 ]; do case "$1" in tasks) mode=tasks;; run) mode=run;; -C|--cd) cd "$2"; '
                          'shift;; esac; shift; done\n[ -f check.sh ] || { echo "[]"; exit 0; }\n'
                          '[ "$mode" = tasks ] && { echo \'[{"name": "check"}]\'; exit 0; }\nexec sh ./check.sh\n')
    (world.repo / "check.sh").write_text(script)
    (world.repo / "mise.toml").write_text('[tasks.check]\nrun = "sh ./check.sh"\n')
    return commit(world.repo, "check")


def test_accept_stages_the_patch_checks_it_and_cleans_up(world):
    with_check(world, "grep -q 'line two' app.txt && echo checked\n")
    head, name = git(world.repo, "rev-parse", "HEAD"), worker(world)
    (world.repo / "unrelated.txt").write_text("mine\n")
    done = world.run("accept", name)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "check pass; staged, not committed" in done.stdout and "checked" in done.stdout
    assert world.status() == "M  app.txt\nA  new.txt\n?? unrelated.txt" and git(world.repo, "rev-parse", "HEAD") == head
    meta = world.edit(name)
    assert meta["accept"].items() >= {"applied": True, "outcome": "accepted", "check": "pass", "base_matched": True}.items()
    assert not Path(meta["worktree"]).exists() and meta["gc_at"] and "worktrees" not in git(world.repo, "worktree", "list")


def test_accept_merges_with_a_moved_head(world):
    name = worker(world)
    text = (world.repo / "app.txt").read_text()
    (world.repo / "app.txt").write_text(text.replace("line 19", "line nineteen"))
    commit(world.repo)
    done = world.run("accept", name)
    assert done.returncode == 0 and "check none" in done.stdout, done.stderr
    assert {"line two", "line nineteen"} <= set((world.repo / "app.txt").read_text().splitlines())
    assert world.edit(name)["accept"]["base_matched"] is False


@pytest.mark.parametrize("change", ["conflict", "dirty", "staged", "untracked"])
def test_accept_that_cannot_apply_changes_nothing(world, change):
    name = worker(world)
    path = world.repo / ("new.txt" if change == "untracked" else "app.txt")
    path.write_text("mine\n")
    if change == "conflict":
        commit(world.repo)
    if change == "staged":
        git(world.repo, "add", "-A")
    before = world.status()
    done = world.run("accept", name)
    assert done.returncode == 1 and "unchanged" in done.stderr
    assert world.status() == before and path.read_text() == "mine\n"
    meta = world.edit(name)
    assert meta["accept"]["applied"] is False and meta["accept"]["outcome"] == "rejected" and Path(meta["worktree"]).exists()


def test_accept_refuses_untracked_files_in_the_way(world):
    name = worker(world, "echo x > config; echo z > app.txt")
    (world.repo / "config").mkdir()
    (world.repo / "config/local.json").write_text("mine")
    done = world.run("accept", name)
    assert done.returncode == 1 and "in the way" in done.stderr and world.status() == "?? config/"
    git(world.repo, "add", "config")
    done = world.run("accept", name)
    assert done.returncode == 1 and "in the way" in done.stderr and world.status() == "A  config/local.json"
    git(world.repo, "reset", "-q")
    (world.repo / "config/local.json").unlink()
    (world.repo / "config").rmdir()
    (world.repo / "config").write_text("mine")
    done = world.run("accept", worker(world, "mkdir config; echo x > config/new; echo z > app.txt"))
    assert done.returncode == 1 and "in the way" in done.stderr and world.status() == "?? config"


def test_accept_works_in_a_terminal(world):
    with_check(world, "echo fine\n")
    name = worker(world)
    master, slave = os.openpty()
    done = subprocess.run([sys.executable, str(PROGRAM), "accept", name], env=world.env, stdin=slave, stdout=slave,
                          stderr=subprocess.PIPE, timeout=60)
    shown = os.read(master, 65536)  # before the last close, when macOS drops unread output
    os.close(slave)
    os.close(master)
    assert done.returncode == 0 and b"fine" in shown and b"accepted" in shown, done.stderr


def test_a_failed_check_keeps_the_patch_staged_and_says_how_to_undo_it(world):
    with_check(world, "echo broken; exit 1\n")
    name = worker(world)
    done = world.run("accept", name)
    assert done.returncode == 1 and "broken" in done.stdout and "repo-check failed" in done.stderr
    meta = world.edit(name)
    assert meta["accept"].items() >= {"applied": True, "outcome": "rejected", "check": "fail"}.items()
    assert world.status() == "M  app.txt\nA  new.txt" and Path(meta["worktree"]).exists()
    undo = next(line for line in done.stderr.splitlines() if "To undo it" in line).split(": ", 1)[1]
    subprocess.run(undo, shell=True, check=True)
    assert world.status() == ""


def test_a_timed_out_check_can_be_repeated_on_the_staged_patch(world):
    with_check(world, "sleep 2\n")
    name = worker(world)
    done = world.run("accept", name, "--check-timeout", "0.5")
    assert done.returncode == 1 and world.edit(name)["accept"]["check"] == "timeout"
    assert f"agent-run accept {name} --into {world.repo} --check-timeout 1" in done.stderr
    done = world.run("accept", name, "--check-timeout", "20")
    assert done.returncode == 0 and world.status() == "M  app.txt\nA  new.txt", done.stderr


def test_a_patch_may_not_remove_the_check(world):
    with_check(world, "true\n")
    done = world.run("accept", worker(world, "git rm -q mise.toml check.sh 2>/dev/null || rm mise.toml check.sh"))
    assert done.returncode == 1 and "removed the repository's check" in done.stderr


def test_an_unknown_earlier_check_does_not_count_as_none(world):
    name = worker(world)
    world.program("repo-check", '#!/bin/sh\n[ "$1" = has-check ] && exit 2\necho "check: NONE"\n')
    done = world.run("accept", name)
    assert done.returncode == 1 and "cannot tell" in done.stderr


def test_accept_options_and_refusals(world):
    other = world.tmp / "other"
    git(world.repo, "worktree", "add", "-q", other, "-b", "side")
    name = worker(world)
    done = world.run("accept", name, "--into", other, "--no-check", "--keep")
    assert done.returncode == 0 and "check skipped" in done.stdout and world.status() == ""
    assert git(other, "status", "--porcelain") == "M  app.txt\nA  new.txt" and Path(world.edit(name)["worktree"]).exists()
    assert "own worktree" in world.run("accept", name, "--into", world.edit(name)["worktree"]).stderr
    assert "no changes" in world.run("accept", worker(world, "true")).stderr
    assert "accept needs" in world.run("accept", world.launch("ask luna").meta["run"]).stderr
    failed = world.launch("astra", {"sh": "echo x > x", "exit": 1})
    assert failed.meta["state"] == "failed" and world.run("accept", failed.meta["run"]).returncode == 1


# Cleanup

def test_gc_removes_the_worktree_and_keeps_the_record(world):
    done = world.launch("neon", {"sh": "echo x > new.txt; mkdir ro; touch ro/f; chmod 555 ro"})
    name, tree = done.meta["run"], Path(done.meta["worktree"])
    assert "would remove worktree" in world.run("gc", name, "--dry-run").stdout and tree.exists()
    assert world.run("gc", name).returncode == 0 and not tree.exists()
    assert str(tree) not in git(world.repo, "worktree", "list")
    assert {"meta.json", "result.patch", "result.json", "brief.md", "events.jsonl"} <= set(os.listdir(done.run))
    assert world.run("gc", name).returncode == 0  # repeating it is harmless


def test_gc_keeps_work_the_patch_does_not_hold(world):
    name = worker(world)
    meta = world.edit(name)
    Path(meta["worktree"], "late.txt").write_text("written after the run\n")
    done = world.run("gc", name)
    assert done.returncode == 0 and "written after the run" in (world.runs / name / "late.patch").read_text()


def test_gc_leaves_a_locked_worktree(world):
    name = worker(world)
    tree = world.trees / f"repo-{name}"
    git(world.repo, "worktree", "lock", tree)
    done = world.run("gc", name)
    assert done.returncode == 1 and "locked" in done.stderr and (tree / "new.txt").exists()


def test_gc_refuses_what_is_not_its_own(world):
    name = worker(world)
    tree = Path(world.edit(name)["worktree"])
    for changes in ({"worktree": str(world.repo)}, {"worktree": str(tree), "repo": str(world.tmp / "elsewhere/repo")}):
        world.edit(name, **changes)
        assert world.run("gc", name).returncode == 1 and world.repo.exists() and tree.exists()


def test_gc_sweeps_finished_runs_by_age(world):
    old, young = worker(world), world.launch("neon", {"sh": "echo y > y"}).meta["run"]
    world.edit(old, ended_at="2026-01-01T00:00:00+00:00")
    broken = world.runs / "20250101T000000-astra-broken"
    broken.mkdir()
    (broken / "meta.json").write_text("{")
    assert world.run("gc").returncode == 1 and world.run("gc", old, "--older-than", "1").returncode == 1
    done = world.run("gc", "--older-than", "2")
    assert done.returncode == 1 and "20250101T000000-astra-broken failed" in done.stderr  # reported, and the rest still swept
    assert not Path(world.edit(old)["worktree"]).exists() and Path(world.edit(young)["worktree"]).exists()


def test_scratch_sweep_prunes_old_transcripts_and_reports_a_total(world):
    codex, old = worker(world), world.launch("ask opus", {}).meta["run"]
    fresh = world.launch("ask opus", {}).meta["run"]
    failed = world.launch("ask neon", {"model": "other"}).meta["run"]
    for name in (codex, old, failed):
        world.edit(name, ended_at="2026-01-01T00:00:00+00:00")
    (world.runs / old / "child/tmp").mkdir(exist_ok=True)
    (world.runs / old / "child/tmp/f").write_bytes(b"x" * 100)
    transcript = {name: Path(world.edit(name)["child"]["transcript_path"]) for name in (codex, old, fresh, failed)}
    size = transcript[old].stat().st_size + 100
    dry = world.run("gc", "--scratch-only", "--older-than", "1", "--dry-run")
    assert dry.stdout.splitlines()[-1].startswith("gc --scratch-only (dry-run): 1 run, ") and transcript[old].exists()
    done = world.run("gc", "--scratch-only", "--older-than", "1")
    assert done.returncode == 0
    assert re.fullmatch(rf"gc --scratch-only: 1 run, (.* \()?{size} B\)? freed", done.stdout.splitlines()[-1])
    # Codex records are left to nous-codex-history, which checks Vision's copy first.
    assert [transcript[name].exists() for name in (codex, old, fresh, failed)] == [True, False, True, True]
    assert world.edit(old)["transcripts_pruned_at"] and not world.edit(old).get("gc_at")
    assert Path(world.edit(codex)["worktree"]).exists() and not world.edit(codex).get("transcripts_pruned_at")
    assert world.run("gc", "--scratch-only", "--older-than", "1").stdout == "gc --scratch-only: 0 runs, 0 B freed\n"


def test_gc_of_one_run_keeps_its_transcript(world):
    name = worker(world)
    meta = world.edit(name, ended_at="2026-01-01T00:00:00+00:00")
    assert world.run("gc", name).returncode == 0
    assert Path(meta["child"]["transcript_path"]).exists() and not Path(meta["worktree"]).exists()


# Reading runs, old ones included

def test_list_and_show_read_receipts_of_earlier_versions(world):
    assert world.run("list").stdout == "" and world.run("list", "--json").stdout == "[]\n"
    for index, (state, extra) in enumerate([("ok", {}), ("running", {"lane": "sol", "pid": 1, "runner_start": 5})]):
        run = world.runs / f"2026010{index + 1}T000000-ask-old"
        run.mkdir(parents=True)
        (run / "meta.json").write_text(json.dumps({"run": run.name, "lane": "ask", "state": state, "model": "gpt-5"} | extra))
        (run / "result.json").write_text('{"summary": "kept"}')
    (world.runs / "index.jsonl").write_text("{}\n")
    (world.runs / "empty").mkdir()
    assert world.run("list").stdout == "20260102T000000-ask-old abandoned sol/gpt-5\n20260101T000000-ask-old ok ask/gpt-5\n"
    assert world.run("list", "--n", "1").stdout.count("\n") == 1
    assert "summary: kept" in world.run("show", "20260101T000000-ask-old").stdout
    shown = json.loads(world.run("show", "--json", "20260101T000000-ask-old").stdout)
    assert shown["meta"]["state"] == "ok" and shown["result"] == {"summary": "kept"}
    assert world.run("show", "none-such").returncode == 1


def test_a_brief_may_be_a_pipe_but_not_a_credential(world):
    done = subprocess.run(["bash", "-c", '"$0" "$1" ask --model luna --brief <(echo "Piped question")',
                           sys.executable, str(PROGRAM)], env=world.env, cwd=world.repo, capture_output=True, text=True)
    run, meta = world.last()
    assert done.returncode == 0, done.stderr
    assert "Piped question" in (run / "brief.md").read_text() and meta["state"] == "ok"
    (world.home / ".ssh").mkdir(exist_ok=True)
    (world.home / ".ssh/id").write_text("KEY")
    (world.repo / "brief.md").symlink_to(world.home / ".ssh/id")
    refused = world.run("ask", "--model", "luna", "--brief", world.repo / "brief.md")
    assert refused.returncode == 1 and "credential store" in refused.stderr and world.last()[0] == run


def test_same_second_same_name_is_refused_not_mixed(world):
    first = world.launch("ask luna", {}, "--name", "twin")
    clash = [world.run(*world.arguments("ask luna", {}, "--name", "twin")) for _ in range(3)]
    assert first.returncode == 0 and all(done.returncode == 0 or "File exists" in done.stderr for done in clash)
