"""Mistral Vibe budget: parsing, error mapping and wiring, with synthetic payloads."""

import asyncio
import json
import os
import subprocess
import sys
import textwrap
from dataclasses import asdict

import pytest

from agent_quota.providers import ProviderError, _vibe_exchange, _vibe_python
from agent_quota.quota import parse_vibe

NOW = 1_800_000_000
RESET = "2030-02-01T00:00:00Z"  # 1896134400


def budget(**fields):
    detail = {
        "usage_percentage": 37.5,
        "initial_budget": 40.0,
        "currency": "EUR",
        "reset_at": RESET,
        "payg_enabled": False,
        "windows": [
            {
                "name": "month",
                "counts_for": "customer",
                "amount": 40.0,
                "used": 15.0,
                "usage_percentage": 37.5,
                "resets_at": RESET,
            }
        ],
    }
    detail.update(fields)
    return {
        "subscription": {"plan_name": "PRO", "vibe_payg_enabled": False},
        "budget": {
            "vibe_budget": detail,
            # The API key budget is separate from Vibe's and must be ignored.
            "api_budget": {"usage_percentage": 90.0, "initial_budget": 5.0},
        },
        "budget_forbidden": False,
    }


def test_monthly_window_is_read_in_the_reported_currency():
    snapshot = parse_vibe(budget(), NOW)
    assert snapshot.provider == "vibe" and not snapshot.windows
    (balance,) = snapshot.balances
    assert (balance.label, balance.used, balance.limit, balance.unit) == (
        "Monthly allowance",
        15.0,
        40.0,
        "EUR",
    )
    # usage_percentage is already a percentage, not a fraction.
    assert balance.remaining_percent == 62.5
    assert balance.resets_at == 1896134400
    assert snapshot.notices == ("Plan: Pro",)


def test_top_level_budget_is_the_fallback_without_windows():
    (balance,) = parse_vibe(budget(windows=[]), NOW).balances
    assert (balance.used, balance.limit, balance.remaining_percent) == (15, 40, 62.5)
    assert balance.resets_at == 1896134400


def test_pay_as_you_go_past_the_allowance_is_not_shown_as_negative():
    data = budget(usage_percentage=130.0, windows=[], payg_enabled=None)
    data["subscription"]["vibe_payg_enabled"] = True
    snapshot = parse_vibe(data, NOW)
    (balance,) = snapshot.balances
    assert balance.remaining_percent == 0 and balance.remaining == 0
    assert any("Pay-as-you-go is on" in notice for notice in snapshot.notices)


@pytest.mark.parametrize(
    "detail",
    [
        {"initial_budget": 0.0, "windows": []},
        {"currency": None},
        {"currency": "dollars"},
        {"usage_percentage": "lots", "windows": []},
    ],
)
def test_missing_or_unusable_allowance_is_reported_not_invented(detail):
    snapshot = parse_vibe(budget(**detail), NOW)
    assert not snapshot.balances
    assert "Mistral reported no monthly Vibe allowance" in snapshot.notices


def test_key_without_usage_permission_is_a_notice():
    snapshot = parse_vibe(
        {"subscription": {"plan_name": "FREE"}, "budget": {}, "budget_forbidden": True},
        NOW,
    )
    assert not snapshot.balances
    assert snapshot.notices == ("Plan: Free", "This API key cannot see Vibe usage")


def test_currency_balance_survives_the_snapshot_cache(tmp_path):
    from agent_quota.state import read_snapshot_file

    snapshot = parse_vibe(budget(), NOW)
    path = tmp_path / "vibe.json"
    path.write_text(json.dumps(asdict(snapshot)))
    assert read_snapshot_file(path, "vibe") == snapshot


class FakeProcess:
    def __init__(self, payload, returncode=0):
        self.output = payload if isinstance(payload, bytes) else json.dumps(payload)
        self.returncode = returncode

    async def communicate(self):
        output = self.output
        return (output if isinstance(output, bytes) else output.encode()), b""


def exchange(payload, returncode=0):
    return asyncio.run(_vibe_exchange(FakeProcess(payload, returncode)))  # ty: ignore[invalid-argument-type]


def test_exchange_returns_bodies_and_flags_forbidden_budget():
    ok = exchange({"bodies": {"subscription": {"plan_name": "FREE"}, "budget": {}}})
    assert ok == {
        "subscription": {"plan_name": "FREE"},
        "budget": {},
        "budget_forbidden": False,
    }
    forbidden = exchange(
        {"bodies": {"subscription": {"plan_name": "FREE"}}, "statuses": {"budget": 403}}
    )
    assert forbidden["budget_forbidden"] is True


@pytest.mark.parametrize(
    ("payload", "returncode", "message"),
    [
        ({"error": "auth"}, 0, "authentication is required"),
        ({"error": "keyring"}, 0, "Unlock the system keyring"),
        ({"error": "browser-sign-in"}, 0, "Update Mistral Vibe"),
        ({"error": "unsupported"}, 0, "version cannot report"),
        ({"error": "network"}, 0, "Could not reach Mistral"),
        ({"error": "something new"}, 0, "could not report its budget"),
        ({"bodies": {}, "statuses": {"subscription": 401}}, 0, "authentication"),
        ({"bodies": {}, "statuses": {"budget": 500}}, 0, "could not report the"),
        ({"bodies": {"subscription": {}}}, 0, "could not report the Vibe budget"),
        (b"Traceback: secret-looking output", 1, "could not report its budget"),
        (b"", 0, "could not report its budget"),
    ],
)
def test_exchange_failures_use_fixed_messages(payload, returncode, message):
    with pytest.raises(ProviderError, match=message) as caught:
        exchange(payload, returncode)
    assert "secret" not in str(caught.value)


def launcher(tmp_path, first_line):
    folder = tmp_path / "venv" / "bin"
    folder.mkdir(parents=True, exist_ok=True)
    script = folder / "vibe"
    script.write_text(first_line + "\nimport sys\n")
    script.chmod(0o755)
    return folder, script


def test_vibe_python_follows_the_launcher_shebang(tmp_path):
    _, script = launcher(tmp_path, f"#!{sys.executable}")
    assert _vibe_python(str(script)) == sys.executable


def test_vibe_python_resolves_env_shebangs_and_falls_back_to_sibling(
    tmp_path, monkeypatch
):
    _, script = launcher(tmp_path, "#!/usr/bin/env some-python-that-is-missing")
    with pytest.raises(ProviderError, match="Could not find the Python"):
        _vibe_python(str(script))
    folder, script = launcher(tmp_path, "#!/nonexistent/python")
    sibling = folder / "python"
    sibling.symlink_to(sys.executable)
    assert _vibe_python(str(script)) == str(sibling)
    monkeypatch.setenv("PATH", str(folder))
    _, script = launcher(tmp_path, "#!/usr/bin/env python")
    assert _vibe_python(str(script)) == str(sibling)


def test_missing_vibe_cli_is_reported(tmp_path):
    with pytest.raises(ProviderError, match="Mistral Vibe CLI was not found"):
        _vibe_python(str(tmp_path / "no-vibe-here"))


def run_qt(tmp_path, body):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(body)],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_collector_routes_vibe_to_its_own_fetcher(tmp_path, monkeypatch):
    from agent_quota import collector
    from agent_quota.state import read_snapshot_file

    monkeypatch.setattr(collector, "fetch_vibe", budget)
    for other in ("fetch_agy", "fetch_claude"):
        monkeypatch.setattr(collector, other, lambda: pytest.fail("wrong provider"))
    output = tmp_path / "vibe.json"
    collector.collect_once("vibe", output)
    snapshot = read_snapshot_file(output, "vibe")
    assert snapshot is not None and snapshot.balances[0].unit == "EUR"


def test_app_routes_vibe_to_its_own_fetcher(tmp_path):
    run_qt(
        tmp_path,
        f"""
        from threading import Event
        from agent_quota import app
        from agent_quota.accounts import Account
        def wrong(**_):
            raise AssertionError("wrong provider")
        app.fetch_agy = app.fetch_claude = wrong
        app.fetch_vibe = lambda **_: {budget()!r}
        snapshot = app._account_snapshot(Account("vibe", "vibe", "Current sign-in"), cancel=Event())
        assert snapshot.provider == "vibe" and snapshot.balances, snapshot
        """,
    )


def test_card_shows_money_with_cents_and_the_plan(tmp_path):
    run_qt(
        tmp_path,
        f"""
        import time
        from PySide6.QtWidgets import QApplication, QLabel
        from agent_quota.quota import parse_vibe
        from agent_quota.window import UsageWindow
        app = QApplication([])
        window = UsageWindow()
        now = int(time.time())
        window.cards["vibe"].display(parse_vibe({budget()!r}, now), "", now)
        texts = [w.text() for w in window.cards["vibe"].findChildren(QLabel)]
        assert "Mistral Vibe" in texts, texts
        assert "62.5% left" in texts, texts
        assert "15.00 / 40.00 EUR used" in texts, texts
        assert "Plan: Pro" in texts, texts
        assert not any("Quota unavailable" in text for text in texts), texts
        """,
    )
