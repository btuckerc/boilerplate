import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

GUARD = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_agent-settle-guard"


def run(message, raw=None, child=False, **event):
    env = {k: v for k, v in os.environ.items() if k != "AGENT_RUN_CHILD"} | ({"AGENT_RUN_CHILD": "1"} if child else {})
    text = json.dumps({"last_assistant_message": message, **event}) if raw is None else raw
    p = subprocess.run([sys.executable, str(GUARD)], input=text, env=env, capture_output=True, text=True)
    assert (p.returncode, p.stderr) == (0, "")
    return json.loads(p.stdout)["decision"] if p.stdout else None


@pytest.mark.parametrize("message", [
    "The branch is ready.\n\nShould I commit it?",
    "Two ways to do it.\n\n**Which do you want?**",
    "> Stop the loop. Is it done?\n\nWant me to send the steer? It takes a minute.",
    "I haven't started it; that's your call.",
    "Nothing moves until you approve that plan.",
    "Let me know if you want the rest removed.\n\nSources:\n- [Docs](https://example.com/a)",
    "Shall I keep `tools/clip`?",
])
def test_a_turn_ending_on_an_ask_is_sent_back_once(message):
    assert run(message) == "block"
    assert run(message, stop_hook_active=True) is None


@pytest.mark.parametrize("message", [
    "Done. All 40 tests pass and it is live on both machines.",
    "Should I split it? I did, because each half ships alone.\n\nBoth are live.\n\nThe old branch is gone.",
    "The page is at https://example.com/a?b=1",
    "Every \"?\" the app shows is now counted.",
    "Added the prompt.\n\n```\nContinue?\n```",
    "",
    None,
])
def test_a_finished_turn_ends(message):
    assert run(message) is None


def test_workers_and_unreadable_events_are_left_alone():
    assert run("Should I commit?", child=True) is None
    for raw in ("", "[]", "{", '{"last_assistant_message": 5}'):
        assert run("", raw=raw) is None
