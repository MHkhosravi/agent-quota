"""Account connections. Credentials stay with the provider CLIs."""

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import cast
from uuid import uuid4

from .quota import Provider
from .state import account_state_dir, write_atomic, xdg_dir

TITLES: dict[Provider, str] = {
    "claude": "Claude Code",
    "codex": "Codex",
    "agy": "Antigravity",
    "kiro": "Kiro CLI",
    "copilot": "GitHub Copilot",
    "vibe": "Mistral Vibe",
}


@dataclass(frozen=True, slots=True)
class Account:
    id: str
    provider: Provider
    label: str
    config_dir: Path | None = None
    snapshot_file: Path | None = None

    def __post_init__(self) -> None:
        account_state_dir(self.id)  # Validate IDs before they enter filesystem paths.
        if self.provider not in TITLES:
            raise ValueError("Unknown provider")
        if (
            not isinstance(self.label, str)
            or not self.label.strip()
            or len(self.label) > 80
        ):
            raise ValueError("Use an account name between 1 and 80 characters")
        if self.id in TITLES and self.id != self.provider:
            raise ValueError("That account ID is reserved for another provider")
        if self.id == self.provider:
            if self.config_dir is not None or self.snapshot_file is not None:
                raise ValueError(
                    "The current sign-in must keep its original connection"
                )
        elif self.config_dir is None and self.snapshot_file is None:
            raise ValueError("An additional account needs its own connection")
        if self.config_dir is not None:
            if (
                self.provider not in ("codex", "claude")
                or self.snapshot_file is not None
            ):
                raise ValueError(
                    "Separate CLI profiles are currently supported for Codex and Claude Code"
                )
            if not self.config_dir.is_absolute():
                raise ValueError("Account configuration directory must be absolute")
        if self.snapshot_file is not None and not self.snapshot_file.is_absolute():
            raise ValueError("Quota file path must be absolute")

    @property
    def cache_id(self) -> str | None:
        return None if self.id == self.provider else self.id

    @property
    def title(self) -> str:
        return TITLES[self.provider]


def defaults() -> tuple[Account, ...]:
    return tuple(Account(provider, provider, "Current sign-in") for provider in TITLES)


def config_path() -> Path:
    return xdg_dir("XDG_CONFIG_HOME", ".config") / "agent-quota" / "accounts.json"


def new_codex_account(label: str) -> Account:
    key = f"codex-{uuid4().hex[:16]}"
    directory = (
        xdg_dir("XDG_DATA_HOME", ".local/share")
        / "agent-quota"
        / "accounts"
        / key
        / "codex"
    )
    return Account(key, "codex", label.strip(), config_dir=directory)


def new_claude_account(label: str) -> Account:
    key = f"claude-{uuid4().hex[:16]}"
    directory = (
        xdg_dir("XDG_DATA_HOME", ".local/share")
        / "agent-quota"
        / "accounts"
        / key
        / "claude"
    )
    return Account(key, "claude", label.strip(), config_dir=directory)


def new_file_account(provider: Provider, label: str, path: Path) -> Account:
    return Account(
        f"{provider}-{uuid4().hex[:16]}",
        provider,
        label.strip(),
        snapshot_file=path.expanduser().absolute(),
    )


def _resolved(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError) as exc:  # RuntimeError: symlink loop on 3.12
        raise ValueError("Account connection path cannot be resolved") from exc


def validate_accounts(accounts: tuple[Account, ...] | list[Account]) -> None:
    ids: set[str] = set()
    connections: set[tuple[str, str]] = set()
    for account in accounts:
        if account.id in ids:
            raise ValueError("An account ID is already in use")
        ids.add(account.id)
        if account.snapshot_file is not None:
            connection = (account.provider, f"file:{_resolved(account.snapshot_file)}")
        elif account.provider == "codex":
            directory = account.config_dir or Path(
                os.environ.get("CODEX_HOME") or Path.home() / ".codex"
            )
            connection = (account.provider, f"codex:{_resolved(directory)}")
        elif account.provider == "claude":
            directory = account.config_dir or Path(
                os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude"
            )
            connection = (account.provider, f"claude:{_resolved(directory)}")
        else:
            connection = (account.provider, "current-sign-in")
        if connection in connections:
            raise ValueError("That account connection is already being monitored")
        connections.add(connection)


def load_accounts() -> tuple[Account, ...]:
    path = config_path()
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return defaults()
    try:
        data = json.loads(text)
        if (
            not isinstance(data, dict)
            or type(data.get("version")) is not int
            or data["version"] not in (1, 2)
        ):
            raise ValueError("Unsupported account settings version")
        known = (
            data.get("known_providers")
            if data["version"] == 2
            else ["claude", "codex", "agy"]
        )
        if not isinstance(known, list) or not all(
            isinstance(item, str) for item in known
        ):
            raise ValueError("Invalid known providers")
        entries = data.get("accounts")
        if not isinstance(entries, list):
            raise TypeError("Accounts must be a list")
        accounts = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise TypeError("Invalid account entry")
            key, provider, name = (
                entry.get(field) for field in ("id", "provider", "label")
            )
            if (
                not isinstance(key, str)
                or provider not in TITLES
                or not isinstance(name, str)
            ):
                raise ValueError("Invalid account entry")
            paths = []
            for field in ("config_dir", "snapshot_file"):
                value = entry.get(field)
                if value is not None and not isinstance(value, str):
                    raise ValueError("Invalid account connection path")
                paths.append(Path(value) if value is not None else None)
            accounts.append(Account(key, cast(Provider, provider), name, *paths))
        present = {account.id for account in accounts}
        accounts.extend(
            account
            for account in defaults()
            if account.provider not in known and account.id not in present
        )
        validate_accounts(accounts)
        return tuple(accounts)
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("Could not read account settings") from exc


def save_accounts(accounts: tuple[Account, ...] | list[Account]) -> None:
    validate_accounts(accounts)
    entries = [
        {
            "id": account.id,
            "provider": account.provider,
            "label": account.label,
            "config_dir": str(account.config_dir)
            if account.config_dir is not None
            else None,
            "snapshot_file": str(account.snapshot_file)
            if account.snapshot_file is not None
            else None,
        }
        for account in accounts
    ]
    write_atomic(
        config_path(),
        json.dumps(
            {"version": 2, "known_providers": list(TITLES), "accounts": entries},
            indent=2,
        ),
    )
