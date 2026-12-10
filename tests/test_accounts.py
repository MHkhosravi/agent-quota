import pytest

from agent_quota.quota import FIVE_HOURS, ResetCredit, Snapshot, Window
from agent_quota.state import notify_expiring, read_snapshot, store_snapshot

NOW = 1_800_000_000


def test_two_accounts_keep_independent_snapshots_and_default_cache(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    first = Snapshot("codex", NOW, (Window("", FIVE_HOURS, 80, None),))
    second = Snapshot("codex", NOW, (Window("", FIVE_HOURS, 15, None),))
    store_snapshot(first, polled=True)
    store_snapshot(second, polled=True, account_id="codex-second")
    assert read_snapshot("codex", polled=True) == first
    assert read_snapshot("codex", polled=True, account_id="codex-second") == second
    assert read_snapshot("agy", polled=True, account_id="codex-second") is None


def test_reset_alert_history_is_scoped_to_account(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    snapshot = Snapshot("codex", NOW, (), 1, (ResetCredit("a" * 64, NOW + 100),))
    sent = []

    def notify(credit):
        sent.append(credit)
        return True

    assert notify_expiring(snapshot, NOW, notify) == 1
    assert notify_expiring(snapshot, NOW, notify, account_id="codex-second") == 1
    assert notify_expiring(snapshot, NOW, notify, account_id="codex-second") == 0
    assert len(sent) == 2


@pytest.mark.parametrize("account_id", ["../outside", "/tmp/other", "", "a/b"])
def test_account_cache_rejects_paths(tmp_path, monkeypatch, account_id):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    snapshot = Snapshot("agy", NOW, (Window("Gemini", FIVE_HOURS, 30, None),))
    with pytest.raises(ValueError):
        store_snapshot(snapshot, account_id=account_id)


def test_missing_account_settings_preserve_current_provider_connections(
    tmp_path, monkeypatch
):
    from agent_quota.accounts import load_accounts

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    accounts = load_accounts()
    assert [
        (account.id, account.provider, account.cache_id) for account in accounts
    ] == [
        ("claude", "claude", None),
        ("codex", "codex", None),
        ("agy", "agy", None),
        ("kiro", "kiro", None),
        ("copilot", "copilot", None),
        ("vibe", "vibe", None),
    ]
    assert not (tmp_path / "agent-quota/accounts.json").exists()


def test_account_settings_roundtrip_multiple_connections_without_credentials(
    tmp_path, monkeypatch
):
    from agent_quota.accounts import Account, defaults, load_accounts, save_accounts

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    accounts = [
        *defaults(),
        Account(
            "codex-second", "codex", "Second Codex", config_dir=tmp_path / "codex-two"
        ),
        Account(
            "claude-second",
            "claude",
            "Second Claude",
            config_dir=tmp_path / "claude-two",
        ),
        Account(
            "agy-second", "agy", "Second Google", snapshot_file=tmp_path / "quota.json"
        ),
    ]
    save_accounts(accounts)
    assert load_accounts() == tuple(accounts)
    path = tmp_path / "agent-quota/accounts.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert "token" not in path.read_text()


def test_cannot_add_a_second_card_for_the_same_default_login():
    from agent_quota.accounts import Account

    with pytest.raises(ValueError, match="connection"):
        Account("agy-second", "agy", "Second Google")


def test_invalid_settings_are_reported_without_overwriting_them(tmp_path, monkeypatch):
    from agent_quota.accounts import load_accounts

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "agent-quota/accounts.json"
    config.parent.mkdir()
    config.write_text("{broken")
    with pytest.raises(ValueError, match="account settings"):
        load_accounts()
    assert config.read_text() == "{broken"


def test_duplicate_account_connections_are_rejected(tmp_path, monkeypatch):
    from agent_quota.accounts import Account, save_accounts

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    directory = tmp_path / "codex"
    accounts = [
        Account("codex-one", "codex", "One", config_dir=directory),
        Account("codex-two", "codex", "Two", config_dir=directory),
    ]
    with pytest.raises(ValueError, match="already"):
        save_accounts(accounts)


def test_duplicate_claude_connections_are_rejected(tmp_path, monkeypatch):
    from agent_quota.accounts import Account, defaults, save_accounts

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    default_claude = tmp_path / "claude-default"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(default_claude))
    with pytest.raises(ValueError, match="already"):
        save_accounts(
            [
                *defaults(),
                Account("claude-dup", "claude", "Duplicate", config_dir=default_claude),
            ]
        )
    other = tmp_path / "claude-other"
    with pytest.raises(ValueError, match="already"):
        save_accounts(
            [
                Account("claude-one", "claude", "One", config_dir=other),
                Account("claude-two", "claude", "Two", config_dir=other),
            ]
        )


def test_legacy_settings_add_new_providers_without_restoring_removed_ones(
    tmp_path, monkeypatch
):
    import json

    from agent_quota.accounts import config_path, load_accounts, save_accounts

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    path = config_path()
    path.parent.mkdir()
    path.write_text(json.dumps({"version": 1, "accounts": []}))
    accounts = load_accounts()
    assert [account.id for account in accounts] == ["kiro", "copilot", "vibe"]
    save_accounts([account for account in accounts if account.id != "copilot"])
    assert [account.id for account in load_accounts()] == ["kiro", "vibe"]


def test_default_ids_are_reserved_for_their_own_provider(tmp_path):
    from agent_quota.accounts import Account

    with pytest.raises(ValueError, match="reserved"):
        Account("claude", "agy", "Second", snapshot_file=tmp_path / "usage.json")
    Account("agy-0123456789abcdef", "agy", "Second", snapshot_file=tmp_path / "u.json")


def test_unresolvable_connection_paths_use_the_validation_error(tmp_path):
    from agent_quota.accounts import Account, validate_accounts

    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    account = Account("agy-0123456789abcdef", "agy", "Second", snapshot_file=loop)
    with pytest.raises(ValueError, match="cannot be resolved"):
        validate_accounts([account])
    missing = tmp_path / "not-yet.json"
    validate_accounts(
        [Account("agy-0123456789abcdee", "agy", "B", snapshot_file=missing)]
    )


def test_quota_file_that_is_a_fifo_is_not_read(tmp_path):
    import os

    from agent_quota.state import read_snapshot_file

    fifo = tmp_path / "usage.json"
    os.mkfifo(fifo)
    assert read_snapshot_file(fifo, "agy") is None
