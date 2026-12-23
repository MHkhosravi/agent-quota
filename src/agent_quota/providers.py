import asyncio
import json
import os
import re
import shutil
import signal
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from threading import Event
from typing import Any

from .quota import obj

AUTH_HINTS = (
    "authentication required",
    "unauthenticated",
    "unauthorized",
    "not authenticated",
    "not logged in",
    "sign in",
    "login required",
    "expired credentials",
    "missing credentials",
)


class ProviderError(Exception):
    """An error suitable for the popup, without raw CLI output."""


def _is_auth_error(value: Any) -> bool:
    message = str(value).casefold()
    return any(hint in message for hint in AUTH_HINTS)


def _resolve_binary(binary: str | None, name: str, label: str) -> str:
    if binary is not None:
        resolved = shutil.which(os.path.expanduser(binary))
    else:
        resolved = shutil.which(name) or shutil.which(
            name, path=str(Path.home() / ".local/bin")
        )
    if not resolved:
        raise ProviderError(f"{label} CLI was not found")
    return str(Path(resolved).absolute())


async def _drain(stream: asyncio.StreamReader | None) -> None:
    if stream is not None:
        while await stream.read(65_536):
            pass


async def _stop(process: asyncio.subprocess.Process, grace: float = 0.4) -> None:
    if process.stdin is not None:
        process.stdin.close()
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGTERM)
    # A paused pipe can prevent asyncio's wait() from completing after exit.
    drained = asyncio.gather(
        _drain(process.stdout), _drain(process.stderr), process.wait()
    )
    try:
        await asyncio.wait_for(asyncio.shield(drained), timeout=grace)
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await asyncio.wait_for(drained, timeout=1)
    finally:
        # A descendant can ignore TERM while keeping no relation to our pipes.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)


async def _request[T](
    argv: list[str],
    label: str,
    exchange: Callable[[asyncio.subprocess.Process], Awaitable[T]],
    timeout: float,
    cancel: Event | None,
    *,
    rpc: bool = False,
    environment: dict[str, str] | None = None,
    grace: float = 0.4,
) -> T:
    process: asyncio.subprocess.Process | None = None
    work: asyncio.Future[T] | None = None
    try:
        if cancel is not None and cancel.is_set():
            raise ProviderError(f"{label} check cancelled")
        async with asyncio.timeout(timeout):
            process = await asyncio.create_subprocess_exec(
                *argv,
                cwd=Path.home(),
                stdin=asyncio.subprocess.PIPE if rpc else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL if rpc else asyncio.subprocess.PIPE,
                start_new_session=True,
                limit=1024 * 1024,
                env=environment,
            )
            work = asyncio.ensure_future(exchange(process))
            if cancel is not None:
                while not work.done():
                    if cancel.is_set():
                        raise ProviderError(f"{label} check cancelled")
                    await asyncio.wait({work}, timeout=0.1)
            return await work
    except TimeoutError:
        raise ProviderError(f"{label} quota check timed out") from None
    except (OSError, ValueError, RecursionError):
        raise ProviderError(f"{label} quota check failed") from None
    finally:
        if work is not None and not work.done():
            work.cancel()
            await asyncio.gather(work, return_exceptions=True)
        if process is not None:
            with suppress(TimeoutError, OSError):
                await _stop(process, grace)


async def _send(stdin: asyncio.StreamWriter, message: dict[str, Any]) -> None:
    stdin.write((json.dumps(message) + "\n").encode())
    await stdin.drain()


async def _read_rpc_result(
    stdout: asyncio.StreamReader, expected_id: int
) -> dict[str, Any]:
    while line := await stdout.readline():
        if not line.strip():
            continue
        try:
            event = obj(json.loads(line))
        except (UnicodeError, ValueError):
            raise ProviderError("Codex returned malformed quota data") from None
        if type(event.get("id")) is not int or event["id"] != expected_id:
            continue
        if (error := event.get("error")) is not None:
            if obj(error).get("code") in (401, 403, -32001) or _is_auth_error(error):
                raise ProviderError("Codex authentication is required")
            raise ProviderError("Codex rejected the quota request")
        if isinstance(result := event.get("result"), dict):
            return result
        raise ProviderError("Codex returned an invalid quota response")
    raise ProviderError("Codex closed the connection before sending quota")


async def _codex_exchange(process: asyncio.subprocess.Process) -> dict[str, Any]:
    if process.stdin is None or process.stdout is None:
        raise ProviderError("Could not open the Codex connection")
    init = {
        "id": 1,
        "method": "initialize",
        "params": {
            "clientInfo": {
                "name": "agent_quota",
                "title": "Agent Quota",
                "version": "0.1.0",
            }
        },
    }
    await _send(process.stdin, init)
    await _read_rpc_result(process.stdout, 1)
    await _send(process.stdin, {"method": "initialized"})
    await _send(process.stdin, {"id": 2, "method": "account/rateLimits/read"})
    return await _read_rpc_result(process.stdout, 2)


async def _agy_exchange(process: asyncio.subprocess.Process) -> dict[str, Any]:
    if process.stdout is None or process.stderr is None:
        raise ProviderError("Could not open the Antigravity connection")
    errors = asyncio.ensure_future(process.stderr.read())
    output = b""
    payload: dict[str, Any] = {}
    try:
        # agy stays open for seconds after its report, so stop at the complete JSON.
        while chunk := await process.stdout.read(65_536):
            output += chunk
            if len(output) > 1_048_576:
                raise ProviderError("Antigravity could not report quota")
            with suppress(UnicodeError, ValueError):
                payload = obj(json.loads(output))
                break
        finished = payload.get("status") == "SUCCESS"
        if not finished:
            await process.wait()
        stderr = b"" if finished else await errors
    finally:
        errors.cancel()
    if (
        (not finished and process.returncode)
        or not payload
        or payload.get("status") not in ("SUCCESS", None)
    ):
        diagnostics = stderr.decode(errors="replace")
        if _is_auth_error(diagnostics) or _is_auth_error(payload.get("error")):
            raise ProviderError("Antigravity authentication is required")
        raise ProviderError("Antigravity could not report quota")
    if "num_turns" in payload and (
        type(payload["num_turns"]) is not int or payload["num_turns"] != 0
    ):
        raise ProviderError("Antigravity returned an unexpected usage response")
    return payload


async def _claude_version(
    process: asyncio.subprocess.Process,
) -> tuple[int, int, int]:
    output, _ = await process.communicate()
    version = re.match(rb"(\d+)\.(\d+)\.(\d+)(?:\s|$)", output)
    if process.returncode or version is None:
        raise ProviderError("Could not determine the Claude Code version")
    return (int(version[1]), int(version[2]), int(version[3]))


async def _claude_exchange(process: asyncio.subprocess.Process) -> dict[str, Any]:
    output, stderr = await process.communicate()
    events = [obj(json.loads(line)) for line in output.splitlines() if line.strip()]
    result = next((event for event in events if event.get("type") == "result"), {})
    if process.returncode or result.get("is_error"):
        diagnostics = stderr.decode(errors="replace") + str(result.get("result", ""))
        if _is_auth_error(diagnostics) or "please run /login" in diagnostics.casefold():
            raise ProviderError("Claude Code authentication is required")
        raise ProviderError("Claude Code could not report quota")
    if (
        result.get("subtype") != "success"
        or result.get("local_command") != "usage"
        or type(result.get("num_turns")) is not int
        or result["num_turns"] != 0
    ):
        raise ProviderError("Claude Code returned an unexpected usage response")
    for event in events:
        if event.get("type") == "assistant" and (
            report := obj(event.get("usage_report"))
        ):
            if not obj(report.get("rate_limits")).get("limits"):
                # Claude Code sometimes gives its limits only in the printed text.
                return {**report, "text": str(result.get("result", ""))}
            return report
    raise ProviderError("Claude Code returned no structured usage report")


def claude_command(
    *arguments: str,
    binary: str | None = None,
    config_dir: Path | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    executable = _resolve_binary(binary, "claude", "Claude Code")
    environment = None
    if config_dir is not None:
        if not config_dir.is_absolute():
            raise ValueError("Account configuration directory must be absolute")
        environment = os.environ.copy()
        environment["CLAUDE_CONFIG_DIR"] = str(config_dir)
        environment.pop("ANTHROPIC_API_KEY", None)
        environment.pop("ANTHROPIC_AUTH_TOKEN", None)
        environment.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    return [executable, *arguments], environment


def fetch_claude(
    *,
    binary: str | None = None,
    timeout: float = 45.0,  # Claude Code can take 15 s or more on a busy computer.
    cancel: Event | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    version_argv, environment = claude_command(
        "--version", binary=binary, config_dir=config_dir
    )
    usage_argv = [
        version_argv[0],
        "--print",
        "--safe-mode",
        "--output-format",
        "stream-json",
        "--verbose",
        "--no-session-persistence",
        "/usage",
    ]

    async def read_usage() -> dict[str, Any]:
        version = await _request(
            version_argv,
            "Claude Code",
            _claude_version,
            timeout,
            cancel,
            environment=environment,
        )
        # Older CLIs may treat /usage as a prompt in print mode.
        if version < (2, 1, 273):
            raise ProviderError("Live refresh requires Claude Code 2.1.273 or later")
        return await _request(
            usage_argv,
            "Claude Code",
            _claude_exchange,
            timeout,
            cancel,
            environment=environment,
        )

    return asyncio.run(read_usage())


def codex_command(
    *arguments: str,
    binary: str | None = None,
    config_dir: Path | None = None,
) -> tuple[list[str], dict[str, str] | None]:
    executable = _resolve_binary(binary, "codex", "Codex")
    environment = None
    argv = [executable]
    if config_dir is not None:
        if not config_dir.is_absolute():
            raise ValueError("Account configuration directory must be absolute")
        environment = os.environ.copy()
        environment["CODEX_HOME"] = str(config_dir)
        environment.pop("OPENAI_API_KEY", None)
        environment.pop("CODEX_API_KEY", None)
        argv.extend(["-c", 'cli_auth_credentials_store="file"'])
    argv.extend(arguments)
    return argv, environment


def fetch_codex(
    *,
    binary: str | None = None,
    timeout: float = 10.0,
    cancel: Event | None = None,
    config_dir: Path | None = None,
) -> dict[str, Any]:
    argv, environment = codex_command(
        "app-server", "--listen", "stdio://", binary=binary, config_dir=config_dir
    )
    return asyncio.run(
        _request(
            argv,
            "Codex",
            _codex_exchange,
            timeout,
            cancel,
            rpc=True,
            environment=environment,
        )
    )


def fetch_agy(
    *, binary: str | None = None, timeout: float = 12.0, cancel: Event | None = None
) -> dict[str, Any]:
    executable = _resolve_binary(binary, "agy", "Antigravity")
    return asyncio.run(
        _request(
            [executable, "-p", "/usage", "--output-format", "json"],
            "Antigravity",
            _agy_exchange,
            timeout,
            cancel,
            environment=_no_browser_environment(),
        )
    )


_BROWSER_LAUNCHERS = ("xdg-open", "x-www-browser", "www-browser", "sensible-browser")


def _no_browser_environment() -> dict[str, str]:
    """Background quota checks must never open an interactive sign-in page."""
    shim = Path.home() / ".cache" / "agent-quota" / "no-browser"
    shim.mkdir(parents=True, exist_ok=True)
    for name in _BROWSER_LAUNCHERS:
        launcher = shim / name
        if not launcher.exists():
            launcher.write_text("#!/bin/sh\nexit 1\n")
            launcher.chmod(0o755)
    environment = os.environ.copy()
    environment["BROWSER"] = "false"
    environment["PATH"] = f"{shim}{os.pathsep}{environment.get('PATH', '')}"
    return environment


async def _kiro_exchange(process: asyncio.subprocess.Process) -> str:
    output, stderr = await process.communicate()
    text = output.decode(errors="replace")
    if process.returncode or not text.strip():
        if _is_auth_error(stderr.decode(errors="replace")) or _is_auth_error(text):
            raise ProviderError("Kiro CLI authentication is required")
        raise ProviderError("Kiro CLI could not report quota")
    return text


def fetch_kiro(
    *, binary: str | None = None, timeout: float = 15.0, cancel: Event | None = None
) -> str:
    executable = _resolve_binary(binary, "kiro-cli", "Kiro")
    return asyncio.run(
        _request(
            # kiro-cli 3.9 sends /usage to the model on its default v3 engine; V2
            # still runs it as the client-side usage command.
            [
                executable,
                "--v2",
                "chat",
                "--no-interactive",
                "--trust-tools=",
                "/usage",
            ],
            "Kiro CLI",
            _kiro_exchange,
            timeout,
            cancel,
        )
    )


# Runs under Vibe's own Python, so the sign-in is found the way Vibe finds it (a
# browser sign-in, or an API key from the environment, Vibe's .env file or the system
# keyring) and never reaches Agent Quota. It reads the same billing endpoints as Vibe's own plan and budget
# display and prints one JSON object: the response bodies, or an error code.
_VIBE_BILLING = r"""
import asyncio, json, os, signal, sys, urllib.error, urllib.request
from contextlib import closing

BILLING = "https://api.mistral.ai/v1/billing/"

def finish(**result):
    sys.stdout.write(json.dumps(result))
    raise SystemExit(0)

def keyring_locked():
    # Reading a key from a locked keyring asks to unlock it, on every refresh.
    try:
        import secretstorage
        with closing(secretstorage.dbus_init()) as connection:
            return secretstorage.Collection(connection).is_locked()
    except Exception:
        return False

try:
    from vibe.core.config import load_dotenv_values
    from vibe.utils.api_keys import resolve_api_key, uses_cli_oidc_credential
except Exception:
    finish(error="unsupported")

def browser_headers():
    # Vibe renews its own sign-in here, under the lock its other processes use.
    # Stopping between renewal and saving could sign the user out, so wait for it.
    try:
        from vibe.setup.auth._oidc_runtime import oidc_headers
    except Exception:
        finish(error="browser-sign-in")
    previous = signal.signal(signal.SIGTERM, signal.SIG_IGN)
    try:
        return asyncio.run(oidc_headers(BILLING))
    except Exception as error:
        offline = getattr(error, "reason", None) == "network_error"
        finish(error="network" if offline else "auth")
    finally:
        signal.signal(signal.SIGTERM, previous)

try:
    load_dotenv_values()
    browser = uses_cli_oidc_credential("MISTRAL_API_KEY")
    if (browser or not os.environ.get("MISTRAL_API_KEY")) and keyring_locked():
        finish(error="keyring")
    key = None if browser else resolve_api_key("MISTRAL_API_KEY")
except Exception:
    finish(error="keyring")
if browser:
    credentials = browser_headers()
elif key:
    credentials = {"Authorization": "Bearer " + key}
else:
    finish(error="auth")
bodies, statuses = {}, {}
for name in ("subscription", "budget"):
    request = urllib.request.Request(
        BILLING + name,
        headers={
            **credentials,
            "Accept": "application/json",
            "User-Agent": "agent-quota",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=8) as response:
            bodies[name] = json.loads(response.read(1_048_576))
    except urllib.error.HTTPError as error:
        statuses[name] = error.code
    except Exception:
        finish(error="network")
finish(bodies=bodies, statuses=statuses)
"""

_VIBE_ERRORS = {
    "unsupported": "This Mistral Vibe version cannot report its budget",
    "browser-sign-in": "Update Mistral Vibe to read its budget with a browser sign-in",
    "keyring": "Unlock the system keyring so Vibe's API key can be read",
    "auth": "Mistral Vibe authentication is required",
    "network": "Could not reach Mistral to read the Vibe budget",
}


def _vibe_python(binary: str | None) -> str:
    """The Python interpreter that runs the vibe launcher script."""
    launcher = Path(_resolve_binary(binary, "vibe", "Mistral Vibe")).resolve()
    try:
        with launcher.open("rb") as handle:
            first = handle.readline(512)
    except OSError:
        first = b""
    words = first[2:].decode(errors="replace").split() if first[:2] == b"#!" else []
    if len(words) > 1 and Path(words[0]).name == "env":
        words = [shutil.which(words[-1]) or ""]
    for candidate in (*words[:1], str(launcher.parent / "python")):
        if (
            candidate
            and Path(candidate).is_absolute()
            and os.access(candidate, os.X_OK)
        ):
            return candidate
    raise ProviderError("Could not find the Python that runs Mistral Vibe")


async def _vibe_exchange(process: asyncio.subprocess.Process) -> dict[str, Any]:
    output, _ = await process.communicate()
    try:
        payload = obj(json.loads(output))
    except (UnicodeError, ValueError):
        payload = {}
    if process.returncode or not payload:
        raise ProviderError("Mistral Vibe could not report its budget")
    if (code := payload.get("error")) is not None:
        raise ProviderError(
            _VIBE_ERRORS.get(code, "Mistral Vibe could not report its budget")
        )
    bodies, statuses = obj(payload.get("bodies")), obj(payload.get("statuses"))
    if 401 in statuses.values():
        raise ProviderError("Mistral Vibe authentication is required")
    budget_status = statuses.get("budget")
    # 403 is a key without permission to see usage; Vibe then shows no budget.
    if budget_status not in (None, 403) or (
        budget_status is None and not isinstance(bodies.get("budget"), dict)
    ):
        raise ProviderError("Mistral could not report the Vibe budget")
    return {
        "subscription": obj(bodies.get("subscription")),
        "budget": obj(bodies.get("budget")),
        "budget_forbidden": budget_status == 403,
    }


def fetch_vibe(
    *, binary: str | None = None, timeout: float = 20.0, cancel: Event | None = None
) -> dict[str, Any]:
    python = _vibe_python(binary)
    return asyncio.run(
        _request(
            [python, "-I", "-c", _VIBE_BILLING],
            "Mistral Vibe",
            _vibe_exchange,
            timeout,
            cancel,
            grace=3.0,
        )
    )


async def _copilot_result(
    stdout: asyncio.StreamReader, expected_id: int
) -> dict[str, Any]:
    while True:
        try:
            header = await stdout.readuntil(b"\r\n\r\n")
            lengths = [
                int(line.split(b":", 1)[1])
                for line in header.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            ]
            if len(lengths) != 1 or not 0 < lengths[0] <= 1_048_576:
                raise ValueError("Invalid frame size")
            event = obj(json.loads(await stdout.readexactly(lengths[0])))
        except (
            asyncio.IncompleteReadError,
            asyncio.LimitOverrunError,
            ValueError,
            UnicodeError,
        ):
            raise ProviderError(
                "GitHub Copilot returned malformed quota data"
            ) from None
        if type(event.get("id")) is not int or event["id"] != expected_id:
            continue
        if (error := event.get("error")) is not None:
            if obj(error).get("code") in (401, 403) or _is_auth_error(error):
                raise ProviderError("GitHub Copilot authentication is required")
            raise ProviderError("GitHub Copilot rejected the quota request")
        if isinstance(result := event.get("result"), dict):
            return result
        raise ProviderError("GitHub Copilot returned an invalid quota response")


async def _copilot_exchange(process: asyncio.subprocess.Process) -> dict[str, Any]:
    if process.stdin is None or process.stdout is None:
        raise ProviderError("Could not open the GitHub Copilot connection")
    for request_id, method in ((1, "connect"), (2, "account.getQuota")):
        message = json.dumps(
            {"jsonrpc": "2.0", "id": request_id, "method": method, "params": {}}
        ).encode()
        process.stdin.write(
            f"Content-Length: {len(message)}\r\n\r\n".encode() + message
        )
        await process.stdin.drain()
        result = await _copilot_result(process.stdout, request_id)
        if request_id == 1 and result.get("ok") is not True:
            raise ProviderError("GitHub Copilot could not open the quota connection")
    return result


def fetch_copilot(
    *, binary: str | None = None, timeout: float = 15.0, cancel: Event | None = None
) -> dict[str, Any]:
    executable = _resolve_binary(binary, "copilot", "GitHub Copilot")
    return asyncio.run(
        _request(
            [
                executable,
                "--headless",
                "--stdio",
                "--no-auto-update",
                "--log-level",
                "none",
            ],
            "GitHub Copilot",
            _copilot_exchange,
            timeout,
            cancel,
            rpc=True,
        )
    )
