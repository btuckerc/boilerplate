#!/usr/bin/env python3
"""Check appliance monitoring without deploying software or loading models."""
import io
import json
from pathlib import Path
import runpy
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

SCRIPT = Path(__file__).resolve().parents[2] / "home/dot_local/bin/executable_decent-angl-doctor"
report = runpy.run_path(str(SCRIPT))["inference_report"]
HOST = {"id": "nous", "ssh": "tux@nous", "inference_endpoints": {
    "llama.service": "http://nous:8080", "bonsai.service": "http://nous:8081"}}


class FleetDoctorTest(unittest.TestCase):
    def test_probes_overlap_and_keep_inventory_order(self):
        barrier = threading.Barrier(3, timeout=5)

        def local():
            barrier.wait()
            return {"machine": "nous", "issues": []}

        def remote(command, timeout):
            self.assertEqual(command[0], "ssh")
            self.assertIn("ForwardAgent=no", command)
            barrier.wait()
            if command[-2] == "t14":
                return 124, ""
            self.assertEqual(command[-2], "mac")
            return 0, json.dumps({"machine": "mac", "issues": [], "pins": {"a": {"binary": "1.0.0"}}})

        hosts = [{"id": "mac", "ssh": "mac"}, HOST, {"id": "omarchy", "ssh": "t14"}]
        with patch.dict(report.__globals__, machine_id=lambda: "nous", local_report=local, run=remote):
            items = report.__globals__["fleet_reports"](hosts)
        self.assertEqual([i["machine"] for i in items], ["mac", "nous", "omarchy"])
        self.assertEqual([bool(i["issues"]) for i in items], [False, False, True])
        self.assertTrue(items[-1]["unavailable"])

    def test_invalid_reply_cannot_pass_or_abort_other_probes(self):
        host = {"id": "mac", "ssh": "mac"}
        probe = report.__globals__["fleet_reports"]
        for reply in ["", "null", '["ok"]', '{"machine":"mac","issues":[]}',
                      '{"machine":"mac","issues":[],"pins":{"a":null}}',
                      '{"machine":"wrong","issues":[],"pins":{"a":{"binary":"1.0.0"}}}']:
            with patch.dict(report.__globals__, machine_id=lambda: "nous", run=lambda *a, **k: (0, reply)):
                item, = probe([host])
                self.assertEqual(item["machine"], "mac")
                self.assertTrue(item["issues"] and item["unavailable"])
        for bad in [[], [host, host], [dict(host, ssh="-V")]]:
            with self.assertRaises(ValueError):
                probe(bad)

    def test_tool_versions_overlap_and_missing_version_fails(self):
        barrier = threading.Barrier(3, timeout=5)
        def run(command):
            if command[-2] in ("codex", "claude", "antigravity"):
                barrier.wait()
            return 0, "1.2.3" if command[-2] != "omp" else ""
        with patch.dict(report.__globals__, run=run, read_toml=lambda path: {"tools": {"codex": "1.2.3"}}):
            with patch("shutil.which", return_value="/bin/mise"):
                pins = report.__globals__["tool_pins"](Path("."), Path("."), True)
        self.assertEqual(list(pins), ["codex", "claude", "antigravity", "omp", "chezmoi"])
        self.assertTrue(pins["codex"]["ok"])
        self.assertFalse(pins["omp"]["ok"])


class InferenceDoctorTest(unittest.TestCase):
    def probe(self, states, responses, health_status=200):
        calls = []
        def fetch(url, timeout):
            calls.append(url)
            status = health_status if len(calls) == 1 else 200
            if status >= 400:
                raise HTTPError(url, status, "unavailable", {}, None)
            body = responses[len(calls)-1]
            response = io.BytesIO(body if isinstance(body, bytes) else json.dumps(body).encode())
            response.status = status
            return response
        with patch.dict(report.__globals__, run=lambda *a, **kw: (0, "Linux\n" + states + "\nGPU\n")):
            with patch("urllib.request.urlopen", side_effect=fetch):
                result = report(HOST)
        return result, calls

    def test_both_backend_selections(self):
        for states, port in (("active\ninactive", 8080), ("inactive\nactive", 8081)):
            result, calls = self.probe(states, [{"status": "ok"}, {"data": [{"id": "model"}]}])
            self.assertEqual(result["issues"], [])
            self.assertEqual(calls, [f"http://nous:{port}/health", f"http://nous:{port}/v1/models"])

    def test_vllm_health_and_inventory(self):
        models = {"data": [{"id": "test-model"}]}
        for status, body, inventory, ok in [
            (200, b"", models, True),
            (200, {"status": "failed"}, models, False),
            (200, b"garbage", models, False),
            (200, b"", {"data": []}, False),
            (200, b"", {}, False),
            (204, b"", models, False),
            (503, b"", models, False),
        ]:
            with self.subTest(status=status, body=body, inventory=inventory):
                result, _ = self.probe("active\ninactive", [body, inventory], health_status=status)
                self.assertEqual(not result["issues"], ok)
                if ok:
                    self.assertEqual(result["models"], [{"id": "test-model", "status": "unknown"}])

    def test_no_backend_does_not_call_api(self):
        result, calls = self.probe("inactive\ninactive", [])
        self.assertTrue(result["issues"])
        self.assertEqual(calls, [])

    def test_bad_inventory_is_reported(self):
        result, _ = self.probe("active\ninactive", [{"status": "ok"}, {"wrong": []}])
        self.assertTrue(result["issues"])

    def test_ssh_failure(self):
        with patch.dict(report.__globals__, run=lambda *a, **kw: (255, "")):
            with patch("urllib.request.urlopen") as fetch:
                result = report(HOST)
        self.assertFalse(result["ssh_ok"])
        self.assertTrue(result["issues"])
        fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()

def test_retired_global_rules_flag_only_managed_templates(tmp_path):
    check = report.__globals__["retired_instructions"]
    for rel in (".codex", ".omp/agent"):
        (tmp_path / rel).mkdir(parents=True)
        (tmp_path / rel / "AGENTS.md").write_text("# Personal notes\n")
    (tmp_path / "AGENTS.md").write_text("# Global Agent Instructions\n\nShared agent state is managed with chezmoi.\n")
    assert not check(tmp_path)
    for rel in (".codex", ".omp/agent"):
        (tmp_path / rel / "AGENTS.md").write_text((tmp_path / "AGENTS.md").read_text() + "private text\n")
    issues = check(tmp_path)
    assert len(issues) == 2 and all("private text" not in message for message in issues)
    assert all(any(rel in message for message in issues) for rel in (".codex", ".omp/agent"))
