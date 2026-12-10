import os
import signal
import sys
import textwrap
import time
from contextlib import suppress
from pathlib import Path
from threading import Event, Timer

import pytest

from agent_quota.providers import ProviderError, fetch_agy, fetch_claude, fetch_codex


def _cli(tmp_path, name, source):
    path = tmp_path / name
    path.write_text(f"#!{sys.executable}\n" + textwrap.dedent(source))
    path.chmod(0o700)
    return str(path)


def test_codex_handshake_uses_only_read_requests(tmp_path):
    codex = _cli(
        tmp_path,
        "codex",
        """
        import json
        import sys

        assert sys.argv[1:] == ["app-server", "--listen", "stdio://"]
        initialize = json.loads(input())
        assert initialize["method"] == "initialize"
        print(json.dumps({"method": "account/updated"}), flush=True)
        print(json.dumps({"id": initialize["id"], "result": {}}), flush=True)
        assert json.loads(input()) == {"method": "initialized"}
        read = json.loads(input())
        assert read["method"] == "account/rateLimits/read"
        print(json.dumps({"id": read["id"], "result": {"rateLimitResetCredits": None}}), flush=True)
        """,
    )
    assert fetch_codex(binary=codex) == {"rateLimitResetCredits": None}


def test_codex_timeout_reaps_the_child(tmp_path, monkeypatch):
    pid_file = tmp_path / "pid"
    monkeypatch.setenv("QUOTA_TEST_PID", str(pid_file))
    codex = _cli(
        tmp_path,
        "codex",
        """
        import os, signal, time
        from pathlib import Path

        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        Path(os.environ["QUOTA_TEST_PID"]).write_text(str(os.getpid()))
        input()
        time.sleep(30)
        """,
    )
    started = time.monotonic()
    with pytest.raises(ProviderError, match="timed out"):
        fetch_codex(binary=codex, timeout=0.3)
    assert time.monotonic() - started < 3
    pid = int(pid_file.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


def test_antigravity_builtin_does_not_request_a_model_turn(tmp_path):
    agy = _cli(
        tmp_path,
        "agy",
        """
        import sys
        assert sys.argv[1:] == ["-p", "/usage", "--output-format", "json"]
        print('{"status":"SUCCESS","num_turns":0,"response":"test usage"}')
        """,
    )
    assert fetch_agy(binary=agy)["response"] == "test usage"


def test_claude_skips_usage_command_on_older_versions(tmp_path):
    claude = _cli(
        tmp_path,
        "claude",
        """
        import sys

        assert sys.argv[1:] == ["--version"]
        print("2.1.272 (Claude Code)")
        """,
    )
    with pytest.raises(ProviderError, match="2.1.273 or later"):
        fetch_claude(binary=claude)


def test_claude_rejects_a_report_from_a_model_turn(tmp_path):
    claude = _cli(
        tmp_path,
        "claude",
        """
        import json
        import sys

        if sys.argv[1:] == ["--version"]:
            print("2.1.300 (Claude Code)")
            sys.exit(0)
        print(json.dumps({"type": "assistant", "usage_report": {
            "rate_limits": {"limits": [{"kind": "session", "percent": 20}]},
        }}))
        print(json.dumps({"type": "result", "subtype": "success",
                          "is_error": False, "num_turns": 1, "local_command": "usage"}))
        """,
    )
    with pytest.raises(ProviderError, match="unexpected usage response"):
        fetch_claude(binary=claude)


def test_provider_auth_errors_are_sanitized(tmp_path):
    agy = _cli(
        tmp_path,
        "agy",
        """
        import sys
        print("Authentication required: private account details", file=sys.stderr)
        raise SystemExit(1)
        """,
    )
    with pytest.raises(ProviderError, match="authentication|Sign in") as exc:
        fetch_agy(binary=agy)
    assert "private account details" not in str(exc.value)


def test_antigravity_cancellation_finishes_before_the_timeout(tmp_path):
    agy = _cli(tmp_path, "agy", "import time\nwhile True: time.sleep(1)\n")
    cancel = Event()
    timer = Timer(0.2, cancel.set)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(ProviderError):
            fetch_agy(binary=agy, timeout=5, cancel=cancel)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 2


def test_timed_out_provider_does_not_leave_subprocess_running(tmp_path, monkeypatch):
    pid_file = tmp_path / "descendant-pid"
    monkeypatch.setenv("QUOTA_TEST_PID", str(pid_file))
    agy = _cli(
        tmp_path,
        "agy",
        """
        import os, subprocess, time
        from pathlib import Path

        child = subprocess.Popen(["sleep", "30"], stdin=subprocess.DEVNULL,
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        Path(os.environ["QUOTA_TEST_PID"]).write_text(str(child.pid))
        time.sleep(30)
        """,
    )
    with pytest.raises(ProviderError, match="timed out"):
        fetch_agy(binary=agy, timeout=0.3)
    pid = int(pid_file.read_text())
    proc = Path(f"/proc/{pid}/stat")
    try:
        for _ in range(20):
            with suppress(FileNotFoundError):
                if not proc.read_text().split(") ", 1)[1].startswith("Z "):
                    time.sleep(0.02)
                    continue
            return
        pytest.fail("The timed-out provider left a live subprocess")
    finally:
        with suppress(ProcessLookupError):
            os.kill(pid, signal.SIGKILL)


def test_codex_account_homes_are_scoped_to_each_subprocess(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "original"))
    monkeypatch.setenv("SYNTHETIC_CODEX_ROOT", str(tmp_path))
    codex = _cli(
        tmp_path,
        "codex",
        """
        import json, os, sys
        from pathlib import Path

        assert sys.argv[1:] == [
            "-c", 'cli_auth_credentials_store="file"',
            "app-server", "--listen", "stdio://",
        ]
        initialize = json.loads(input())
        print(json.dumps({"id": initialize["id"], "result": {}}), flush=True)
        assert json.loads(input())["method"] == "initialized"
        request = json.loads(input())
        assert request["method"] == "account/rateLimits/read"
        root = Path(os.environ["SYNTHETIC_CODEX_ROOT"])
        used = {str(root / "first"): 10, str(root / "second"): 80}.get(
            os.environ["CODEX_HOME"]
        )
        if used is None:
            print(json.dumps({"id": request["id"], "error": {
                "code": -32000, "message": "unexpected CODEX_HOME"}}), flush=True)
            sys.exit(1)
        print(json.dumps({"id": request["id"], "result": {"used": used}}), flush=True)
        """,
    )
    assert fetch_codex(binary=codex, config_dir=tmp_path / "first") == {"used": 10}
    assert fetch_codex(binary=codex, config_dir=tmp_path / "second") == {"used": 80}
    assert os.environ["CODEX_HOME"] == str(tmp_path / "original")


def test_claude_account_config_dirs_are_scoped_to_each_subprocess(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "original"))
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-synthetic-parent")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "tok-synthetic-parent")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-synthetic-parent")
    monkeypatch.setenv("SYNTHETIC_CLAUDE_ROOT", str(tmp_path))
    claude = _cli(
        tmp_path,
        "claude",
        """
        import json, os, sys
        from pathlib import Path

        for forbidden in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_AUTH_TOKEN",
            "CLAUDE_CODE_OAUTH_TOKEN",
        ):
            assert forbidden not in os.environ, f"{forbidden} leaked"
        if sys.argv[1:] == ["--version"]:
            print("2.1.341 (Claude Code)")
            sys.exit(0)
        assert sys.argv[-1] == "/usage"
        root = Path(os.environ["SYNTHETIC_CLAUDE_ROOT"])
        used = {str(root / "first"): 15, str(root / "second"): 72}.get(
            os.environ["CLAUDE_CONFIG_DIR"]
        )
        assert used is not None, os.environ.get("CLAUDE_CONFIG_DIR")
        print(json.dumps({"type": "assistant", "usage_report": {
            "rate_limits": {"limits": [{"kind": "session", "percent": used}]},
        }}))
        print(json.dumps({"type": "result", "subtype": "success",
                          "is_error": False, "num_turns": 0, "local_command": "usage"}))
        """,
    )
    assert fetch_claude(binary=claude, config_dir=tmp_path / "first") == {
        "rate_limits": {"limits": [{"kind": "session", "percent": 15}]}
    }
    assert fetch_claude(binary=claude, config_dir=tmp_path / "second") == {
        "rate_limits": {"limits": [{"kind": "session", "percent": 72}]}
    }
    assert os.environ["CLAUDE_CONFIG_DIR"] == str(tmp_path / "original")
    assert os.environ["ANTHROPIC_API_KEY"] == "sk-synthetic-parent"


def test_kiro_uses_the_native_usage_command_with_no_trusted_tools(tmp_path):
    from agent_quota.providers import fetch_kiro

    kiro = _cli(
        tmp_path,
        "kiro-cli",
        """
        import sys
        assert sys.argv[1:] == ["--v2", "chat", "--no-interactive", "--trust-tools=", "/usage"]
        print("Credits (12.5 of 1000 covered in plan), 1.25%")
    """,
    )
    assert "12.5 of 1000" in fetch_kiro(binary=kiro)


def test_copilot_reads_account_quota_without_creating_a_model_session(tmp_path):
    from agent_quota.providers import fetch_copilot

    copilot = _cli(
        tmp_path,
        "copilot",
        """
        import json,sys
        assert sys.argv[1:] == ["--headless", "--stdio", "--no-auto-update", "--log-level", "none"]
        for method,result in (("connect",{"ok":True}), ("account.getQuota",{"quotaSnapshots":{}})):
            header=sys.stdin.buffer.readline()
            assert header.startswith(b"Content-Length:")
            length=int(header.split(b":")[1])
            assert sys.stdin.buffer.readline() == b"\\r\\n"
            request=json.loads(sys.stdin.buffer.read(length))
            assert request["method"] == method
            assert request["params"] == {}
            message=json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}).encode()
            sys.stdout.buffer.write(f"Content-Length: {len(message)}\\r\\n\\r\\n".encode()+message)
            sys.stdout.buffer.flush()
    """,
    )
    assert fetch_copilot(binary=copilot) == {"quotaSnapshots": {}}


def test_copilot_rejects_invalid_frame_sizes(tmp_path):
    from agent_quota.providers import fetch_copilot

    copilot = _cli(
        tmp_path,
        "copilot",
        """
        import sys,time
        sys.stdout.buffer.write(b"Content-Length: -1\\r\\n\\r\\n")
        sys.stdout.buffer.flush()
        time.sleep(5)
    """,
    )
    with pytest.raises(ProviderError, match="malformed"):
        fetch_copilot(binary=copilot, timeout=1)
