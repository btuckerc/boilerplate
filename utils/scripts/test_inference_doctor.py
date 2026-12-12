#!/usr/bin/env python3
"""Check appliance monitoring without deploying software or loading models."""
import io
import json
from pathlib import Path
import runpy
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

SCRIPT = Path(__file__).resolve().parents[2] / "home/dot_local/bin/executable_decent-angl-doctor"
report = runpy.run_path(str(SCRIPT))["inference_report"]
HOST = {"id": "nous", "ssh": "tux@nous", "inference_endpoints": {
    "llama.service": "http://nous:8080", "bonsai.service": "http://nous:8081"}}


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
