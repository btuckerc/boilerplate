"""Exercise the workstation's read-only probes against the two inference health formats."""
import io
import runpy
from pathlib import Path
from urllib.error import HTTPError

import pytest


DOCTOR = Path(__file__).resolve().parents[3] / "home/dot_local/bin/executable_decent-angl-doctor"
BASE = "https://nous.example"
HOST = {"id": "nous", "ssh": "nous", "inference_endpoints": {"llama.service": BASE}}
INVENTORY = b'{"data":[{"id":"test-model"}]}'


@pytest.mark.parametrize("status,body,models,ok", [
    (200, b"", INVENTORY, True),
    (200, b'{"status":"ok"}', INVENTORY, True),
    (200, b'{"status":"failed"}', INVENTORY, False),
    (200, b'garbage', INVENTORY, False),
    (200, b"", b'{"data":[]}', False),
    (200, b"", b'{}', False),
    (204, b"", INVENTORY, False),
    (503, b"", INVENTORY, False),
])
def test_inference_report(monkeypatch, status, body, models, ok):
    check = runpy.run_path(str(DOCTOR))["inference_report"]
    monkeypatch.setitem(check.__globals__, "run", lambda *a, **kw: (0, "Linux\nactive\nGPU vram 42/64 MiB\n"))

    def response(url, timeout):
        if url == BASE + "/health":
            if status >= 400:
                raise HTTPError(url, status, "unavailable", {}, None)
            result = io.BytesIO(body)
            result.status = status
            return result
        assert url == BASE + "/v1/models"
        return io.BytesIO(models)

    monkeypatch.setattr("urllib.request.urlopen", response)
    report = check(HOST)
    assert (not report["issues"]) == ok
    if ok:
        assert report["models"] == [{"id": "test-model", "status": "unknown"}]
