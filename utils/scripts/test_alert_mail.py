#!/usr/bin/env python3
from __future__ import annotations

import ast
from importlib.machinery import SourceFileLoader
import importlib.util
import io
import os
from pathlib import Path
import smtplib
import ssl
import subprocess
import sys
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "home/dot_local/bin/executable_alert-mail"

spec = importlib.util.spec_from_loader(
    "alert_mail", SourceFileLoader("alert_mail", str(SCRIPT))
)
assert spec and spec.loader
am = importlib.util.module_from_spec(spec)
sys.modules["alert_mail"] = am
spec.loader.exec_module(am)


class _TtyStream(io.StringIO):
    def isatty(self) -> bool:
        return True

    def read(self, size: int = -1) -> str:
        raise AssertionError("stdin.read() should not be called when stdin is a TTY")


class FakeSMTP:
    instances: List["FakeSMTP"] = []
    fail_on: Optional[str] = None
    fail_exc: Optional[Exception] = None

    def __init__(self, host: str, port: int = 0, timeout: Optional[float] = None) -> None:
        self.host = host
        self.port = port
        self.timeout = timeout
        self.events: List[Tuple[str, Any]] = []
        self.messages: List[Any] = []
        self.closed = False
        FakeSMTP.instances.append(self)
        if FakeSMTP.fail_on == "connect" and FakeSMTP.fail_exc is not None:
            raise FakeSMTP.fail_exc

    def __enter__(self) -> "FakeSMTP":
        return self

    def __exit__(self, *args: object) -> bool:
        self.closed = True
        return False

    def ehlo(self) -> Tuple[int, bytes]:
        self.events.append(("ehlo", None))
        return (250, b"ok")

    def starttls(self, context: Optional[ssl.SSLContext] = None) -> Tuple[int, bytes]:
        self.events.append(("starttls", context))
        if FakeSMTP.fail_on == "starttls" and FakeSMTP.fail_exc is not None:
            raise FakeSMTP.fail_exc
        return (220, b"ready")

    def login(self, user: str, password: str) -> Tuple[int, bytes]:
        self.events.append(("login", (user, password)))
        if FakeSMTP.fail_on == "login" and FakeSMTP.fail_exc is not None:
            raise FakeSMTP.fail_exc
        return (235, b"ok")

    def send_message(self, msg: Any) -> Dict[str, Any]:
        self.events.append(("send_message", msg))
        self.messages.append(msg)
        if FakeSMTP.fail_on == "send_message" and FakeSMTP.fail_exc is not None:
            raise FakeSMTP.fail_exc
        return {}


def reset_fake_smtp(
    *, fail_on: Optional[str] = None, fail_exc: Optional[Exception] = None
) -> None:
    FakeSMTP.instances = []
    FakeSMTP.fail_on = fail_on
    FakeSMTP.fail_exc = fail_exc


def unexpected_smtp(*args: Any, **kwargs: Any) -> Any:
    raise AssertionError(f"unexpected SMTP call: {args!r} {kwargs!r}")


def isolated_env(tmp_path: Path, extra: Optional[Mapping[str, str]] = None) -> Dict[str, str]:
    env: Dict[str, str] = {
        "HOME": str(tmp_path / "home"),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": "",
    }
    if extra:
        env.update(extra)
    return env


def run_cli(
    argv: Sequence[str],
    *,
    tmp_path: Path,
    env: Optional[Mapping[str, str]] = None,
    stdin_text: str = "",
    stdin_tty: bool = False,
    hostname: str = "mybox",
    smtp_cls: Any = unexpected_smtp,
    run_cmd: Callable[..., Any] = subprocess.run,
    now_fn: Optional[Callable[[], float]] = None,
) -> Tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    stdin_stream: io.StringIO = _TtyStream() if stdin_tty else io.StringIO(stdin_text)
    full_env = isolated_env(tmp_path, env)
    code = am.main(
        list(argv),
        env=full_env,
        stdin=stdin_stream,
        stdout=stdout,
        stderr=stderr,
        hostname=hostname,
        smtp_cls=smtp_cls,
        run_cmd=run_cmd,
        now_fn=now_fn,
    )
    return code, stdout.getvalue(), stderr.getvalue()


def make_fake_op_secret(bin_dir: Path, script_body: str) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    path = bin_dir / "op-secret"
    path.write_text(f"#!{sys.executable}\n{script_body}\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def test_help_documents_usage_credentials_and_exit_codes(tmp_path: Path) -> None:
    code, out, err = run_cli(["--help"], tmp_path=tmp_path)
    assert code == 0
    assert err == ""
    for expected in (
        "alert-mail",
        "--test",
        "--to",
        "--from-name",
        "--once-per",
        "--dry-run",
        "SMTP_USER",
        "SMTP_PASS",
        "op-secret field gmail-bot-smtp",
        "smtp.env",
        "0  sent or suppressed",
        "1  send failed",
        "2  usage error",
        "3  no credentials found",
    ):
        assert expected in out, f"missing {expected!r} in --help"

    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "-h"],
        env=isolated_env(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0
    assert proc.stdout == out


def test_arg_parsing_and_usage_errors_exit_2(tmp_path: Path) -> None:
    bad_invocations: List[Tuple[List[str], Dict[str, str]]] = [
        ([], {}),
        (["--test", "extra subject"], {}),
        ([""], {}),
        (["   "], {}),
        (["--unknown-flag", "hi"], {}),
        (["--to", "", "hi"], {}),
        (["--from-name", "   ", "hi"], {}),
        (["line1\nline2"], {}),
        (["--to", "a@b.com\r\nBcc: evil@b.com", "hi"], {}),
        (["--from-name", "bad\nname", "hi"], {}),
        (["--once-per", "no-colon", "hi"], {}),
        (["--once-per", ":10m", "hi"], {}),
        (["--once-per", "   :10m", "hi"], {}),
        (["--once-per", "key:", "hi"], {}),
        (["--once-per", "key:0", "hi"], {}),
        (["--once-per", "key:0s", "hi"], {}),
        (["--once-per", "key:-5m", "hi"], {}),
        (["--once-per", "key:1x", "hi"], {}),
        (["--once-per", "key:1.5h", "hi"], {}),
        (["hi"], {"SMTP_PORT": "not-a-port", "SMTP_USER": "u@x.com", "SMTP_PASS": "secret"}),
        (["hi"], {"SMTP_PORT": "0", "SMTP_USER": "u@x.com", "SMTP_PASS": "secret"}),
        (["hi"], {"SMTP_PORT": "70000", "SMTP_USER": "u@x.com", "SMTP_PASS": "secret"}),
    ]
    for argv, extra_env in bad_invocations:
        code, out, err = run_cli(argv, tmp_path=tmp_path, env=extra_env)
        assert code == 2, f"expected exit 2 for {argv!r} {extra_env!r}, got {code} (err={err!r})"
        assert out == ""
        assert err.strip() != ""
        assert "Traceback" not in err


def test_duration_and_once_per_parsing() -> None:
    assert am.parse_duration("45") == 45
    assert am.parse_duration("45s") == 45
    assert am.parse_duration("5m") == 300
    assert am.parse_duration("2h") == 7200
    assert am.parse_duration("3d") == 259200
    assert am.parse_once_per("disk-full:15m") == ("disk-full", 900)
    assert am.parse_once_per("backup:nous:6h") == ("backup:nous", 21600)

    for bad in ("", "0", "0s", "-10", "10w", "1.5h", "abc"):
        raised = False
        try:
            am.parse_duration(bad)
        except am.CliError as exc:
            raised = True
            assert exc.exit_code == 2
        assert raised, f"expected CliError(2) for {bad!r}"


def test_dry_run_headers_footer_and_body_sources(tmp_path: Path) -> None:
    # Empty stdin -> body falls back to subject; unknown sender when no SMTP_USER in env
    code, out, err = run_cli(
        ["--dry-run", "disk warning"],
        tmp_path=tmp_path,
        stdin_text="",
        hostname="macmini.local",
    )
    assert code == 0, err
    assert err == ""
    assert out == (
        "From: macmini alert <unknown sender>\n"
        "To: btuckercraig@gmail.com\n"
        "Subject: disk warning\n"
        "\n"
        "disk warning\n"
        "\n"
        "-- sent by alert-mail on macmini\n"
    )

    # TTY stdin -> does not read stdin, uses subject as body
    code, out, err = run_cli(
        ["--dry-run", "tty subject"],
        tmp_path=tmp_path,
        stdin_tty=True,
        hostname="nous",
    )
    assert code == 0, err
    assert "Subject: tty subject\n\ntty subject\n\n-- sent by alert-mail on nous\n" in out

    # Piped stdin -> body from stdin + footer
    code, out, err = run_cli(
        ["--dry-run", "backup alert"],
        tmp_path=tmp_path,
        stdin_text="line one\nline two\n\n",
        hostname="nous",
    )
    assert code == 0, err
    assert out.endswith("\n\nline one\nline two\n\n-- sent by alert-mail on nous\n")

    # --test with --dry-run
    code, out, err = run_cli(
        ["--dry-run", "--test"],
        tmp_path=tmp_path,
        stdin_text="",
        hostname="nous",
    )
    assert code == 0, err
    assert "Subject: alert-mail test from nous\n" in out
    assert "\nalert-mail test from nous\n\n-- sent by alert-mail on nous\n" in out

    # $ALERT_TO default, overridden by --to; custom --from-name; SMTP_USER in env
    code, out, err = run_cli(
        ["--dry-run", "--from-name", "Backup Bot", "ok"],
        tmp_path=tmp_path,
        env={"ALERT_TO": "ops@example.com", "SMTP_USER": "bot@gmail.com"},
        hostname="nous",
    )
    assert code == 0, err
    assert "From: Backup Bot <bot@gmail.com>\n" in out
    assert "To: ops@example.com\n" in out

    code, out, err = run_cli(
        ["--dry-run", "--to", "override@example.com", "ok"],
        tmp_path=tmp_path,
        env={"ALERT_TO": "ops@example.com"},
        hostname="nous",
    )
    assert code == 0, err
    assert "To: override@example.com\n" in out

    # --dry-run does not consult or write --once-per stamps, and never runs op-secret or reads smtp.env
    bin_dir = tmp_path / "bin"
    make_fake_op_secret(bin_dir, "import sys; sys.exit(99)")
    secret_file = tmp_path / "smtp.env"
    secret_file.write_text("SMTP_USER=file@gmail.com\nSMTP_PASS=secret\n", encoding="utf-8")
    stamp = tmp_path / "state" / "alert-mail" / "mykey.stamp"
    stamp.parent.mkdir(parents=True, exist_ok=True)
    stamp.touch()
    code, out, err = run_cli(
        ["--dry-run", "--once-per", "mykey:1h", "still shown"],
        tmp_path=tmp_path,
        env={"PATH": str(bin_dir), "SMTP_ENV": str(secret_file)},
        hostname="nous",
    )
    assert code == 0, err
    assert "From: nous alert <unknown sender>\n" in out
    assert "suppressed:" not in out

    # Subprocess acceptance smoke test
    proc = subprocess.run(
        [sys.executable, str(SCRIPT), "--dry-run", "x"],
        env=isolated_env(tmp_path),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "To: btuckercraig@gmail.com\n" in proc.stdout
    assert "Subject: x\n" in proc.stdout
    assert "-- sent by alert-mail on " in proc.stdout


def test_credential_precedence_and_partial_pairs(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    calls_log = tmp_path / "op_calls.log"
    make_fake_op_secret(
        bin_dir,
        f"""
import sys
with open({str(calls_log)!r}, "a", encoding="utf-8") as fh:
    fh.write(" ".join(sys.argv[1:]) + "\\n")
if sys.argv[1:] == ["field", "gmail-bot-smtp", "username"]:
    print("op-user@gmail.com")
elif sys.argv[1:] == ["field", "gmail-bot-smtp", "password"]:
    print("op-secret-pass")
else:
    sys.exit(1)
""",
    )
    smtp_env = tmp_path / "smtp.env"
    smtp_env.write_text(
        "# comment line\n"
        "\n"
        "OTHER=ignored\n"
        "export SMTP_USER='file-user@gmail.com'\n"
        'SMTP_PASS="file pass #with-hash"\n',
        encoding="utf-8",
    )

    # 1. Env complete pair wins without calling op-secret or reading file
    creds = am.resolve_credentials(
        isolated_env(
            tmp_path,
            {
                "SMTP_USER": "env-user@gmail.com",
                "SMTP_PASS": "env-pass-1234",
                "PATH": str(bin_dir),
                "SMTP_ENV": str(smtp_env),
            },
        )
    )
    assert creds == ("env-user@gmail.com", "env-pass-1234")
    assert not calls_log.exists()

    # 2. op-secret wins over file when env is absent
    creds = am.resolve_credentials(
        isolated_env(tmp_path, {"PATH": str(bin_dir), "SMTP_ENV": str(smtp_env)})
    )
    assert creds == ("op-user@gmail.com", "op-secret-pass")
    assert calls_log.read_text(encoding="utf-8").splitlines() == [
        "field gmail-bot-smtp username",
        "field gmail-bot-smtp password",
    ]

    # 3. op-secret absent -> falls through to $SMTP_ENV (with quoted values and #)
    creds = am.resolve_credentials(
        isolated_env(tmp_path, {"SMTP_ENV": str(smtp_env)})
    )
    assert creds == ("file-user@gmail.com", "file pass #with-hash")

    # 4. Default ~/homelab/media-users/secrets/smtp.env (under isolated HOME)
    default_file = tmp_path / "home" / "homelab" / "media-users" / "secrets" / "smtp.env"
    default_file.parent.mkdir(parents=True, exist_ok=True)
    default_file.write_text(
        "SMTP_USER=default-user@gmail.com\nSMTP_PASS='default-pass'\n",
        encoding="utf-8",
    )
    creds = am.resolve_credentials(isolated_env(tmp_path))
    assert creds == ("default-user@gmail.com", "default-pass")

    # 5. Failing op-secret falls through silently to file
    fail_bin = tmp_path / "fail_bin"
    make_fake_op_secret(
        fail_bin,
        'import sys; sys.stderr.write("vault locked\\n"); sys.exit(1)',
    )
    creds = am.resolve_credentials(
        isolated_env(tmp_path, {"PATH": str(fail_bin), "SMTP_ENV": str(smtp_env)})
    )
    assert creds == ("file-user@gmail.com", "file pass #with-hash")

    # 6. Timeout in op-secret falls through silently to file
    def timeout_runner(*args: Any, **kwargs: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=args[0], timeout=kwargs.get("timeout", 15))

    creds = am.resolve_credentials(
        isolated_env(tmp_path, {"PATH": str(bin_dir), "SMTP_ENV": str(smtp_env)}),
        run_cmd=timeout_runner,
    )
    assert creds == ("file-user@gmail.com", "file pass #with-hash")

    # 7. Partial pair: user from env + pass from op-secret (only password queried)
    calls_log.unlink()
    creds = am.resolve_credentials(
        isolated_env(
            tmp_path,
            {
                "SMTP_USER": "env-only@gmail.com",
                "PATH": str(bin_dir),
                "SMTP_ENV": str(smtp_env),
            },
        )
    )
    assert creds == ("env-only@gmail.com", "op-secret-pass")
    assert calls_log.read_text(encoding="utf-8").splitlines() == [
        "field gmail-bot-smtp password",
    ]

    # 8. Partial pair: user from env + pass from file (op-secret absent)
    creds = am.resolve_credentials(
        isolated_env(
            tmp_path,
            {"SMTP_USER": "env-only@gmail.com", "SMTP_ENV": str(smtp_env)},
        )
    )
    assert creds == ("env-only@gmail.com", "file pass #with-hash")

    # 9. Partial pair: user from op-secret + pass from file (op-secret fails on password)
    partial_bin = tmp_path / "partial_bin"
    make_fake_op_secret(
        partial_bin,
        """
import sys
if sys.argv[-1] == "username":
    print("op-only-user@gmail.com")
else:
    sys.exit(1)
""",
    )
    creds = am.resolve_credentials(
        isolated_env(tmp_path, {"PATH": str(partial_bin), "SMTP_ENV": str(smtp_env)})
    )
    assert creds == ("op-only-user@gmail.com", "file pass #with-hash")


def test_missing_or_incomplete_credentials_exit_3(tmp_path: Path) -> None:
    # No credentials anywhere
    code, out, err = run_cli(["hello"], tmp_path=tmp_path)
    assert code == 3
    assert out == ""
    assert "no credentials found" in err
    assert "Traceback" not in err

    # Partial credentials only (password set, user missing) -> exit 3, secret not leaked
    secret = "NeverLeakThisPass9876"
    code, out, err = run_cli(
        ["hello"],
        tmp_path=tmp_path,
        env={"SMTP_PASS": secret},
    )
    assert code == 3
    assert out == ""
    assert secret not in err
    assert secret not in out


def test_successful_send_via_fake_smtp(tmp_path: Path) -> None:
    reset_fake_smtp()
    secret = "SuperSecretAppPass1234"
    code, out, err = run_cli(
        ["disk 95%"],
        tmp_path=tmp_path,
        env={"SMTP_USER": "bot@gmail.com", "SMTP_PASS": secret},
        stdin_text="/dev/nvme0n1 is 95% full\n",
        hostname="nous.tailnet",
        smtp_cls=FakeSMTP,
    )
    assert code == 0, err
    assert out == "sent: disk 95%\n"
    assert err == ""
    assert secret not in out
    assert secret not in err

    assert len(FakeSMTP.instances) == 1
    client = FakeSMTP.instances[0]
    assert client.host == "smtp.gmail.com"
    assert client.port == 587
    assert client.timeout == 30
    assert client.closed is True

    event_names = [name for name, _ in client.events]
    assert "starttls" in event_names
    assert "login" in event_names
    assert "send_message" in event_names
    assert event_names.index("starttls") < event_names.index("login") < event_names.index("send_message")

    tls_ctx = dict(client.events)["starttls"]
    assert isinstance(tls_ctx, ssl.SSLContext)
    assert dict(client.events)["login"] == ("bot@gmail.com", secret)

    assert len(client.messages) == 1
    msg = client.messages[0]
    assert msg["From"] == "nous alert <bot@gmail.com>"
    assert msg["To"] == "btuckercraig@gmail.com"
    assert msg["Subject"] == "disk 95%"
    body = msg.get_content()
    assert "/dev/nvme0n1 is 95% full" in body
    assert body.rstrip("\n").endswith("-- sent by alert-mail on nous")
    assert secret not in msg.as_string()

    # Custom SMTP_HOST, SMTP_PORT, --to, --from-name, and monkeypatched smtplib.SMTP
    reset_fake_smtp()
    orig_smtp = smtplib.SMTP
    smtplib.SMTP = FakeSMTP  # type: ignore[misc]
    try:
        code, out, err = run_cli(
            ["--test", "--to", "alerts@example.com", "--from-name", "Fleet Monitor"],
            tmp_path=tmp_path,
            env={
                "SMTP_USER": "bot@gmail.com",
                "SMTP_PASS": secret,
                "SMTP_HOST": "mail.example.com",
                "SMTP_PORT": "2525",
            },
            hostname="macmini",
            smtp_cls=None,
        )
    finally:
        smtplib.SMTP = orig_smtp  # type: ignore[misc]

    assert code == 0, err
    assert out == "sent: alert-mail test from macmini\n"
    client2 = FakeSMTP.instances[0]
    assert client2.host == "mail.example.com"
    assert client2.port == 2525
    assert client2.messages[0]["From"] == "Fleet Monitor <bot@gmail.com>"
    assert client2.messages[0]["To"] == "alerts@example.com"
    assert client2.messages[0]["Subject"] == "alert-mail test from macmini"


def test_send_failure_exits_1_no_traceback_and_redacts_secret(tmp_path: Path) -> None:
    secret = "TopSecretPassword42"
    failures = [
        (
            "login",
            smtplib.SMTPAuthenticationError(
                535, f"5.7.8 Invalid password {secret}\nMore details".encode("utf-8")
            ),
        ),
        ("connect", OSError("Connection refused\nextra line")),
        ("starttls", TimeoutError("handshake timed out")),
        ("send_message", smtplib.SMTPDataError(550, b"Rejected")),
    ]
    for fail_on, exc in failures:
        reset_fake_smtp(fail_on=fail_on, fail_exc=exc)
        code, out, err = run_cli(
            ["alert"],
            tmp_path=tmp_path,
            env={"SMTP_USER": "bot@gmail.com", "SMTP_PASS": secret},
            smtp_cls=FakeSMTP,
        )
        assert code == 1
        assert out == ""
        assert "Traceback" not in err
        assert secret not in err
        assert secret not in out
        assert len(err.strip().splitlines()) == 1
        assert err.startswith("alert-mail: send failed: ")


def test_once_per_suppress_window_stamp_and_sanitization(tmp_path: Path) -> None:
    creds = {"SMTP_USER": "bot@gmail.com", "SMTP_PASS": "secret-pass"}
    now_box = [1000.0]
    clock = lambda: now_box[0]

    # 1. Failed send does NOT write a stamp
    reset_fake_smtp(fail_on="send_message", fail_exc=OSError("network down"))
    code, out, err = run_cli(
        ["--once-per", "disk-full:1h", "disk full"],
        tmp_path=tmp_path,
        env=creds,
        smtp_cls=FakeSMTP,
        now_fn=clock,
    )
    assert code == 1
    stamp_dir = tmp_path / "state" / "alert-mail"
    assert not (stamp_dir / "disk-full.stamp").exists()

    # 2. Missing credentials (exit 3) does NOT write a stamp
    code, out, err = run_cli(
        ["--once-per", "disk-full:1h", "disk full"],
        tmp_path=tmp_path,
        env={},
        smtp_cls=FakeSMTP,
        now_fn=clock,
    )
    assert code == 3
    assert not (stamp_dir / "disk-full.stamp").exists()

    # 3. Successful send writes the stamp
    reset_fake_smtp()
    code, out, err = run_cli(
        ["--once-per", "disk-full:1h", "disk full"],
        tmp_path=tmp_path,
        env=creds,
        smtp_cls=FakeSMTP,
        now_fn=clock,
    )
    assert code == 0, err
    assert out == "sent: disk full\n"
    assert len(FakeSMTP.instances) == 1
    stamp = stamp_dir / "disk-full.stamp"
    assert stamp.is_file()

    # 4. Within window -> suppressed without sending (or needing credentials)
    now_box[0] = 1000.0 + 1800.0
    code, out, err = run_cli(
        ["--once-per", "disk-full:1h", "disk full"],
        tmp_path=tmp_path,
        env={},
        smtp_cls=unexpected_smtp,
        now_fn=clock,
    )
    assert code == 0, err
    assert out == "suppressed: disk-full\n"
    assert err == ""

    # 5. After window expires -> sends again and updates stamp
    now_box[0] = 1000.0 + 3600.0
    reset_fake_smtp()
    code, out, err = run_cli(
        ["--once-per", "disk-full:1h", "disk full"],
        tmp_path=tmp_path,
        env=creds,
        smtp_cls=FakeSMTP,
        now_fn=clock,
    )
    assert code == 0, err
    assert out == "sent: disk full\n"
    assert len(FakeSMTP.instances) == 1
    assert stamp.stat().st_mtime == 4600.0

    # 6. Sanitized key prevents path traversal and avoids collisions
    reset_fake_smtp()
    unsafe_key = "../../etc/passwd"
    code, out, err = run_cli(
        ["--once-per", f"{unsafe_key}:30m", "weird key"],
        tmp_path=tmp_path,
        env=creds,
        smtp_cls=FakeSMTP,
        now_fn=clock,
    )
    assert code == 0, err
    sanitized_name = am.sanitize_key(unsafe_key)
    assert "/" not in sanitized_name
    assert ".." not in sanitized_name
    unsafe_stamp = stamp_dir / sanitized_name
    assert unsafe_stamp.parent == stamp_dir
    assert unsafe_stamp.is_file()
    assert am.sanitize_key("a/b") != am.sanitize_key("a:b")
    assert am.sanitize_key("...") != ""

    # 7. Default state dir falls back to $HOME/.local/state/alert-mail when XDG_STATE_HOME unset
    reset_fake_smtp()
    stdout = io.StringIO()
    stderr = io.StringIO()
    code = am.main(
        ["--once-per", "home-fallback:10m", "hi"],
        env={"HOME": str(tmp_path / "alt_home"), "PATH": "", **creds},
        stdin=io.StringIO(""),
        stdout=stdout,
        stderr=stderr,
        hostname="nous",
        smtp_cls=FakeSMTP,
        now_fn=clock,
    )
    assert code == 0, stderr.getvalue()
    assert (
        tmp_path / "alt_home" / ".local" / "state" / "alert-mail" / "home-fallback.stamp"
    ).is_file()


def test_python39_syntax_compatibility() -> None:
    source = SCRIPT.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(SCRIPT), feature_version=(3, 9))
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            raise AssertionError(
                f"unexpected '|' operator at line {node.lineno}; avoid 3.10+ union syntax"
            )
