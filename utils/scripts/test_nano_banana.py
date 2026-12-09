#!/usr/bin/env python3
from __future__ import annotations

import base64
from datetime import datetime
import http.client
from importlib.machinery import SourceFileLoader
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import urllib.error

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "home/dot_local/bin/executable_nano-banana"
SKILL = ROOT / "home/dot_local/share/decent-angl/skills/nano-banana/SKILL.md"

spec = importlib.util.spec_from_loader(
    "nano_banana", SourceFileLoader("nano_banana", str(SCRIPT))
)
assert spec and spec.loader
nb = importlib.util.module_from_spec(spec)
sys.modules["nano_banana"] = nb
spec.loader.exec_module(nb)


class FakeResponse:
    def __init__(self, body: bytes | str) -> None:
        self._body = body.encode("utf-8") if isinstance(body, str) else body

    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._body


def make_image_payload(
    images: list[tuple[str, bytes]],
    *,
    texts: list[str] | None = None,
    model_version: str | None = "gemini-nano-banana-3-001",
    usage: dict[str, int] | None = None,
    finish_reason: str = "STOP",
) -> dict[str, object]:
    parts: list[dict[str, object]] = []
    for text in texts or []:
        parts.append({"text": text})
    for mime, raw in images:
        parts.append(
            {
                "inlineData": {
                    "mimeType": mime,
                    "data": base64.b64encode(raw).decode("ascii"),
                }
            }
        )
    payload: dict[str, object] = {
        "candidates": [
            {
                "finishReason": finish_reason,
                "content": {"role": "model", "parts": parts},
            }
        ]
    }
    if model_version is not None:
        payload["modelVersion"] = model_version
    if usage is not None:
        payload["usageMetadata"] = usage
    return payload


def run_cli(
    argv: list[str],
    *,
    opener=None,
    env: dict[str, str] | None = None,
    key_file: Path | None = None,
    stdin_text: str = "",
    now: datetime | None = None,
    cwd: Path | None = None,
) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = nb.main(
        argv,
        opener=opener if opener is not None else (lambda req, timeout: (_ for _ in ()).throw(AssertionError("unexpected HTTP call"))),
        env={} if env is None else env,
        key_file=key_file,
        stdin=io.StringIO(stdin_text),
        stdout=stdout,
        stderr=stderr,
        now=now,
        cwd=cwd,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def test_request_contract_defaults_and_options(tmp_path: Path) -> None:
    seen: list[tuple[object, int, dict[str, object]]] = []
    png_bytes = b"\x89PNG\r\n\x1a\nfake-png"
    payload = make_image_payload(
        [("image/png", png_bytes)],
        texts=["Generated your mug."],
        usage={"promptTokenCount": 10, "candidatesTokenCount": 250, "totalTokenCount": 260},
    )

    def opener(req, timeout):
        seen.append((req, timeout, json.loads(req.data.decode("utf-8"))))
        return FakeResponse(json.dumps(payload))

    out_file = tmp_path / "mug.png"
    code, out, err = run_cli(
        ["-o", str(out_file), "ceramic mug"],
        opener=opener,
        env={"GEMINI_API_KEY": "secret-test-key"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    assert out.strip() == os.path.abspath(str(out_file))
    assert out_file.read_bytes() == png_bytes
    assert "Generated your mug." in err
    assert "gemini-nano-banana-3-001" in err
    assert "prompt=10" in err and "candidates=250" in err and "total=260" in err

    req, timeout, body = seen[0]
    assert timeout == 300
    assert req.get_method() == "POST"
    assert (
        req.full_url
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-nano-banana-3:generateContent"
    )
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["x-goog-api-key"] == "secret-test-key"
    assert headers["content-type"] == "application/json"
    assert body == {
        "contents": [{"role": "user", "parts": [{"text": "ceramic mug"}]}],
        "generationConfig": {
            "responseModalities": ["TEXT", "IMAGE"],
            "imageConfig": {"imageSize": "1K"},
        },
    }
    assert "aspectRatio" not in body["generationConfig"]["imageConfig"]

    # Explicit aspect, size, and model
    seen.clear()
    out_file2 = tmp_path / "hero.png"
    code, out, err = run_cli(
        [
            "-o",
            str(out_file2),
            "--aspect",
            "16:9",
            "--size",
            "4K",
            "--model",
            "gemini-nano-banana-3-custom",
            "wide landscape",
        ],
        opener=opener,
        env={"GEMINI_API_KEY": "secret-test-key"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    req2, _, body2 = seen[0]
    assert (
        req2.full_url
        == "https://generativelanguage.googleapis.com/v1beta/models/gemini-nano-banana-3-custom:generateContent"
    )
    assert body2["generationConfig"]["imageConfig"] == {
        "imageSize": "4K",
        "aspectRatio": "16:9",
    }


def test_input_images_mime_and_validation(tmp_path: Path) -> None:
    files = [
        ("a.png", b"png-data", "image/png"),
        ("b.JPG", b"jpg-data", "image/jpeg"),
        ("c.jpeg", b"jpeg-data", "image/jpeg"),
        ("d.webp", b"webp-data", "image/webp"),
        ("e.gif", b"gif-data", "image/gif"),
    ]
    args: list[str] = []
    for name, raw, _ in files:
        p = tmp_path / name
        p.write_bytes(raw)
        args.extend(["-i", str(p)])

    seen_bodies: list[dict[str, object]] = []

    def opener(req, timeout):
        seen_bodies.append(json.loads(req.data.decode("utf-8")))
        return FakeResponse(json.dumps(make_image_payload([("image/png", b"out")])))

    out_path = tmp_path / "edited.png"
    code, _, err = run_cli(
        [*args, "-o", str(out_path), "combine them"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    parts = seen_bodies[0]["contents"][0]["parts"]
    assert parts[0] == {"text": "combine them"}
    assert len(parts) == 1 + len(files)
    for part, (_, raw, mime) in zip(parts[1:], files):
        assert part == {
            "inlineData": {
                "mimeType": mime,
                "data": base64.b64encode(raw).decode("ascii"),
            }
        }

    # Missing file fails before request
    called = False

    def fail_opener(req, timeout):
        nonlocal called
        called = True
        raise AssertionError("request should not happen")

    code, out, err = run_cli(
        ["-i", str(tmp_path / "does-not-exist.png"), "-o", str(tmp_path / "x.png"), "edit"],
        opener=fail_opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert not called
    assert out == ""
    assert "not found" in err

    # Unknown extension fails before request
    bad_ext = tmp_path / "photo.bmp"
    bad_ext.write_bytes(b"BM")
    code, out, err = run_cli(
        ["-i", str(bad_ext), "-o", str(tmp_path / "x.png"), "edit"],
        opener=fail_opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert not called
    assert "unsupported image extension" in err

    # 14 images allowed, 15 rejected before request
    img = tmp_path / "one.png"
    img.write_bytes(b"1")
    fourteen = []
    for _ in range(14):
        fourteen.extend(["-i", str(img)])
    code, _, err = run_cli(
        [*fourteen, "-o", str(tmp_path / "ok14.png"), "14 refs"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err

    fifteen = [*fourteen, "-i", str(img)]
    code, _, err = run_cli(
        [*fifteen, "-o", str(tmp_path / "bad15.png"), "15 refs"],
        opener=fail_opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert not called
    assert "14" in err


def test_stdin_prompt(tmp_path: Path) -> None:
    seen_bodies: list[dict[str, object]] = []

    def opener(req, timeout):
        seen_bodies.append(json.loads(req.data.decode("utf-8")))
        return FakeResponse(json.dumps(make_image_payload([("image/png", b"img")])))

    code, _, err = run_cli(
        ["-o", str(tmp_path / "from-stdin.png"), "-"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
        stdin_text="a glowing neon banana\n",
    )
    assert code == 0, err
    assert seen_bodies[0]["contents"][0]["parts"] == [{"text": "a glowing neon banana"}]

    # Empty stdin rejected before request
    code, _, err = run_cli(
        ["-o", str(tmp_path / "empty.png"), "-"],
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
        stdin_text="   \n",
    )
    assert code == 2
    assert "empty" in err


def test_output_naming_single_multi_and_default(tmp_path: Path) -> None:
    # Single image without extension uses returned mime
    def opener_webp(req, timeout):
        return FakeResponse(json.dumps(make_image_payload([("image/webp", b"WEBP")])))

    code, out, err = run_cli(
        ["-o", str(tmp_path / "poster"), "poster"],
        opener=opener_webp,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    expected = tmp_path / "poster.webp"
    assert out.strip() == os.path.abspath(str(expected))
    assert expected.read_bytes() == b"WEBP"

    # Multiple images with extension -> out-1.png, out-2.png
    def opener_two(req, timeout):
        return FakeResponse(
            json.dumps(make_image_payload([("image/png", b"ONE"), ("image/png", b"TWO")]))
        )

    code, out, err = run_cli(
        ["-o", str(tmp_path / "batch.png"), "two"],
        opener=opener_two,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    p1 = tmp_path / "batch-1.png"
    p2 = tmp_path / "batch-2.png"
    assert out.splitlines() == [os.path.abspath(str(p1)), os.path.abspath(str(p2))]
    assert p1.read_bytes() == b"ONE"
    assert p2.read_bytes() == b"TWO"

    # Multiple images without extension -> each gets its mime extension
    def opener_mixed(req, timeout):
        return FakeResponse(
            json.dumps(make_image_payload([("image/png", b"P"), ("image/jpeg", b"J")]))
        )

    code, out, err = run_cli(
        ["-o", str(tmp_path / "mix"), "mixed"],
        opener=opener_mixed,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    assert out.splitlines() == [
        os.path.abspath(str(tmp_path / "mix-1.png")),
        os.path.abspath(str(tmp_path / "mix-2.jpg")),
    ]

    # Default -o uses nano-banana-YYYYmmdd-HHMMSS in cwd
    fixed_now = datetime(2026, 12, 9, 17, 5, 30)
    code, out, err = run_cli(
        ["default name"],
        opener=opener_webp,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
        now=fixed_now,
        cwd=tmp_path,
    )
    assert code == 0, err
    default_target = tmp_path / "nano-banana-20261209-170530.webp"
    assert out.strip() == os.path.abspath(str(default_target))
    assert default_target.read_bytes() == b"WEBP"


def test_no_image_returned_exits_1(tmp_path: Path) -> None:
    def opener(req, timeout):
        payload = make_image_payload(
            [],
            texts=["I cannot generate that image."],
            finish_reason="SAFETY",
        )
        return FakeResponse(json.dumps(payload))

    code, out, err = run_cli(
        ["-o", str(tmp_path / "none.png"), "blocked"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert out == ""
    assert "I cannot generate that image." in err
    assert "SAFETY" in err
    assert not (tmp_path / "none.png").exists()


def test_overwrite_protection_and_force(tmp_path: Path) -> None:
    existing = tmp_path / "exists.png"
    existing.write_bytes(b"original")
    called = False

    def opener(req, timeout):
        nonlocal called
        called = True
        return FakeResponse(json.dumps(make_image_payload([("image/png", b"replaced")])))

    # Without --force: fail before request, keep original bytes
    code, out, err = run_cli(
        ["-o", str(existing), "prompt"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert not called
    assert out == ""
    assert "already exists" in err
    assert existing.read_bytes() == b"original"

    # With --force: overwrites
    code, out, err = run_cli(
        ["--force", "-o", str(existing), "prompt"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 0, err
    assert called
    assert out.strip() == os.path.abspath(str(existing))
    assert existing.read_bytes() == b"replaced"

    # Extensionless -o resolving to an existing file never overwrites either
    stem_target = tmp_path / "stem.png"
    stem_target.write_bytes(b"keep-me")
    code, out, err = run_cli(
        ["-o", str(tmp_path / "stem"), "prompt"],
        opener=opener,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert out == ""
    assert "already exists" in err
    assert stem_target.read_bytes() == b"keep-me"


def test_key_resolution_env_file_and_missing(tmp_path: Path) -> None:
    env_file = tmp_path / "imagegen.env"
    env_file.write_text(
        "# comment line\n\nOTHER_KEY=ignored\nGEMINI_API_KEY='file-secret-key'\n",
        encoding="utf-8",
    )
    assert nb.resolve_api_key(env={}, key_file=env_file) == "file-secret-key"
    assert (
        nb.resolve_api_key(env={"GEMINI_API_KEY": "env-secret-key"}, key_file=env_file)
        == "env-secret-key"
    )

    # Only GEMINI_API_KEY is read; other keys ignored
    other_only = tmp_path / "other.env"
    other_only.write_text("OTHER_KEY='nope'\n", encoding="utf-8")
    assert nb.resolve_api_key(env={}, key_file=other_only) is None

    # Missing key exits 2 with file path and op-secret command, no HTTP request
    missing_file = tmp_path / "secrets" / "imagegen.env"
    code, out, err = run_cli(
        ["-o", str(tmp_path / "out.png"), "prompt"],
        env={},
        key_file=missing_file,
    )
    assert code == 2
    assert out == ""
    assert str(missing_file) in err
    assert (
        f"op-secret write-env gemini-imagegen password GEMINI_API_KEY {missing_file}"
        in err
    )


def test_secret_never_leaks_anywhere(tmp_path: Path) -> None:
    secret = "AIzaSuperSecretKey987654321"
    seen_reqs: list[object] = []

    def echoing_http_error(req, timeout):
        seen_reqs.append(req)
        err_body = json.dumps(
            {
                "error": {
                    "code": 403,
                    "status": "PERMISSION_DENIED",
                    "message": f"Key {secret} rejected",
                }
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 403, "Forbidden", {}, io.BytesIO(err_body)
        )

    code, out, err = run_cli(
        ["-o", str(tmp_path / "x.png"), "prompt"],
        opener=echoing_http_error,
        env={"GEMINI_API_KEY": secret},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert secret not in seen_reqs[0].full_url
    assert secret not in seen_reqs[0].data.decode("utf-8")
    assert secret not in out
    assert secret not in err
    headers = {k.lower(): v for k, v in seen_reqs[0].header_items()}
    assert headers == {
        "x-goog-api-key": secret,
        "content-type": "application/json",
    }

    # Also verify URLError echoing secret does not leak
    def echoing_url_error(req, timeout):
        raise urllib.error.URLError(f"proxy failed with {secret}")

    code, out, err = run_cli(
        ["-o", str(tmp_path / "x.png"), "prompt"],
        opener=echoing_url_error,
        env={"GEMINI_API_KEY": secret},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert secret not in out
    assert secret not in err

    # Verify CLI never imports subprocess
    source = SCRIPT.read_text(encoding="utf-8")
    assert "subprocess" not in source


def test_http_errors_402_hint_non_json_parse_and_connection(tmp_path: Path) -> None:
    # 402 with JSON error body -> exact format + 402 hint
    def opener_402(req, timeout):
        body = json.dumps(
            {
                "error": {
                    "code": 402,
                    "status": "PAYMENT_REQUIRED",
                    "message": "Prepaid credits exhausted",
                }
            }
        ).encode("utf-8")
        raise urllib.error.HTTPError(
            req.full_url, 402, "Payment Required", {}, io.BytesIO(body)
        )

    code, out, err = run_cli(
        ["-o", str(tmp_path / "x.png"), "prompt"],
        opener=opener_402,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert out == ""
    lines = err.strip().splitlines()
    assert len(lines) == 2
    assert lines[0] == "nano-banana: HTTP 402 PAYMENT_REQUIRED: Prepaid credits exhausted"
    assert (
        "claim the Google AI Ultra monthly API credits in AI Studio (https://aistudio.google.com) for the key's project"
        in lines[1]
    )

    # Non-JSON multiline HTML error -> single line, no traceback
    def opener_html(req, timeout):
        body = b"<html>\n<body>\n<h1>502 Bad Gateway</h1>\n</body>\n</html>"
        raise urllib.error.HTTPError(
            req.full_url, 502, "Bad Gateway", {}, io.BytesIO(body)
        )

    code, out, err = run_cli(
        ["-o", str(tmp_path / "x.png"), "prompt"],
        opener=opener_html,
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1
    assert err.startswith("nano-banana: HTTP 502 Bad Gateway:")

    # Invalid JSON 200 response -> single line, no traceback
    code, _, err = run_cli(
        ["-o", str(tmp_path / "x.png"), "prompt"],
        opener=lambda req, timeout: FakeResponse("not-json{"),
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1
    assert "invalid JSON" in err

    # Corrupt base64 in image part -> single line, no traceback
    bad_b64 = {
        "candidates": [
            {
                "content": {
                    "parts": [{"inlineData": {"mimeType": "image/png", "data": "%%%not-base64%%%"}}]
                }
            }
        ]
    }
    code, _, err = run_cli(
        ["-o", str(tmp_path / "x.png"), "prompt"],
        opener=lambda req, timeout: FakeResponse(json.dumps(bad_b64)),
        env={"GEMINI_API_KEY": "k"},
        key_file=tmp_path / "missing.env",
    )
    assert code == 1
    assert "Traceback" not in err
    assert len(err.strip().splitlines()) == 1
    assert "base64" in err

    # Connection errors (URLError, TimeoutError, HTTPException) -> single line, no traceback
    for exc in (
        urllib.error.URLError("Name or service not known\nextra line"),
        TimeoutError("timed out"),
        http.client.RemoteDisconnected("Remote end closed connection"),
    ):
        def opener_err(req, timeout, _exc=exc):
            raise _exc

        code, _, err = run_cli(
            ["-o", str(tmp_path / "x.png"), "prompt"],
            opener=opener_err,
            env={"GEMINI_API_KEY": "k"},
            key_file=tmp_path / "missing.env",
        )
        assert code == 1
        assert "Traceback" not in err
        assert len(err.strip().splitlines()) == 1


def test_subprocess_help_and_missing_key(tmp_path: Path) -> None:
    help_res = subprocess.run(
        [sys.executable, str(SCRIPT), "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert help_res.returncode == 0
    assert "nano-banana" in help_res.stdout
    assert "--aspect" in help_res.stdout
    assert "--size" in help_res.stdout
    assert "--force" in help_res.stdout

    env = {"HOME": str(tmp_path), "PATH": os.environ.get("PATH", "")}
    missing_res = subprocess.run(
        [sys.executable, str(SCRIPT), "-o", str(tmp_path / "out.png"), "a banana"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing_res.returncode == 2
    assert "Traceback" not in missing_res.stderr
    assert "op-secret write-env gemini-imagegen password GEMINI_API_KEY" in missing_res.stderr


def test_skill_frontmatter_present() -> None:
    text = SKILL.read_text(encoding="utf-8")
    lines = text.splitlines()
    assert lines[0] == "---"
    assert "name: nano-banana" in lines[:5]
    desc_lines = [line for line in lines[:5] if line.startswith("description: ")]
    assert len(desc_lines) == 1
    assert 15 <= len(lines) <= 25


def test_output_suffix_follows_returned_format() -> None:
    base = Path("/out/hero.png")
    assert nb.plan_output_paths(base, ["image/jpeg"]) == [Path("/out/hero.jpg")]
    assert nb.plan_output_paths(base, ["image/png"]) == [Path("/out/hero.png")]
    assert nb.plan_output_paths(Path("/out/a.jpeg"), ["image/jpeg"]) == [Path("/out/a.jpeg")]
    assert nb.plan_output_paths(base, ["image/jpeg", "image/png"]) == [
        Path("/out/hero-1.jpg"),
        Path("/out/hero-2.png"),
    ]
