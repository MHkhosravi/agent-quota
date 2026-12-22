import fcntl
import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from .quota import (
    FIVE_HOURS,
    PROMOTION_KINDS,
    WEEK,
    CreditBalance,
    Promotion,
    Provider,
    ResetCredit,
    Snapshot,
    Window,
    credit_amount,
    currency_code,
    epoch,
    iso_date,
    nonnegative_int,
    obj,
    parse_claude,
    percentage,
    rows,
)


def xdg_dir(variable: str, default: str) -> Path:
    candidate = Path(os.environ.get(variable, ""))
    return candidate if candidate.is_absolute() else Path.home() / default


def state_dir() -> Path:
    return xdg_dir("XDG_STATE_HOME", ".local/state") / "agent-quota"


def write_atomic(path: Path, contents: str, mode: int = 0o600) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with NamedTemporaryFile(
        dir=path.parent, mode="w", encoding="utf-8", delete=False
    ) as file:
        pending = Path(file.name)
        try:
            file.write(contents)
            file.flush()
            pending.chmod(mode)
            pending.replace(path)
        finally:
            pending.unlink(missing_ok=True)


def read_object(path: Path) -> dict[str, Any]:
    try:
        # O_NONBLOCK keeps a FIFO from blocking the open; only regular files are read.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
        with open(descriptor, encoding="utf-8") as file:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                return {}
            return obj(json.loads(file.read()))
    except (OSError, ValueError, RecursionError):
        return {}


def account_state_dir(account_id: str | None = None) -> Path:
    if account_id is None:
        return state_dir()
    if re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", account_id) is None:
        raise ValueError("Invalid account ID")
    return state_dir() / "accounts" / account_id


def _snapshot_path(
    provider: Provider, *, polled: bool, account_id: str | None = None
) -> Path:
    name = "claude-usage" if provider == "claude" and polled else provider
    return account_state_dir(account_id) / f"{name}.json"


def store_snapshot(
    snapshot: Snapshot, *, polled: bool = False, account_id: str | None = None
) -> None:
    write_atomic(
        _snapshot_path(snapshot.provider, polled=polled, account_id=account_id),
        json.dumps(asdict(snapshot)),
    )


def read_snapshot(
    provider: Provider, *, polled: bool = False, account_id: str | None = None
) -> Snapshot | None:
    return read_snapshot_file(
        _snapshot_path(provider, polled=polled, account_id=account_id), provider
    )


def read_snapshot_file(path: Path, provider: Provider) -> Snapshot | None:
    data = read_object(path)
    observed = data.get("observed_at")
    if data.get("provider") != provider or observed is None or epoch(observed) is None:
        return None

    windows = []
    for row in rows(data.get("windows")):
        minutes = nonnegative_int(row.get("minutes"))
        remaining = percentage(row.get("remaining"))
        group = row.get("group")
        if (
            minutes in (FIVE_HOURS, WEEK)
            and remaining is not None
            and isinstance(group, str)
        ):
            windows.append(
                Window(group, minutes, remaining, epoch(row.get("resets_at")))
            )

    count = nonnegative_int(data.get("reset_count")) if provider == "codex" else None
    credits = []
    if count:
        for row in rows(data.get("credits")):
            key = row.get("key")
            if isinstance(key, str) and len(key) == 64:
                credits.append(ResetCredit(key, epoch(row.get("expires_at"))))
    balances = []
    for row in rows(data.get("balances")):
        label, unit = row.get("label"), row.get("unit")
        used, limit = credit_amount(row.get("used")), credit_amount(row.get("limit"))
        reset = row.get("reset_date")
        remaining = row.get("remaining_percent")
        if (
            isinstance(label, str)
            and label.strip()
            and isinstance(unit, str)
            and (unit in ("credits", "requests") or currency_code(unit) is not None)
            and used is not None
            and limit is not None
            and (reset is None or iso_date(reset) is not None)
            and (remaining is None or percentage(remaining) is not None)
        ):
            balances.append(
                CreditBalance(
                    label,
                    used,
                    limit,
                    reset,
                    unit,
                    percentage(remaining),
                    epoch(row.get("resets_at")),
                )
            )
    notices = data.get("notices")
    notices = (
        tuple(
            item for item in notices if isinstance(item, str) and 0 < len(item) <= 240
        )
        if isinstance(notices, list)
        else ()
    )
    promotions = tuple(
        Promotion(
            row["kind"], row["title"], epoch(row.get("ends_at")), row["detail"][:240]
        )
        for row in rows(data.get("promotions"))
        if row.get("kind") in PROMOTION_KINDS
        and isinstance(row.get("title"), str)
        and 0 < len(row["title"]) <= 80
        and isinstance(row.get("detail"), str)
    )
    if not windows and count is None and not balances and not notices:
        return None
    return Snapshot(
        provider,
        float(observed),
        tuple(windows),
        count,
        tuple(credits),
        tuple(balances),
        notices,
        promotions,
    )


def capture_claude(payload: bytes, now: float) -> bool:
    try:
        snapshot = parse_claude(obj(json.loads(payload)), now)
        if not snapshot.windows:
            return False
        directory = state_dir()
        directory.mkdir(parents=True, mode=0o700, exist_ok=True)
        with (directory / "claude.lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            previous = read_snapshot("claude")
            if previous is not None and previous.observed_at > snapshot.observed_at:
                return False
            store_snapshot(snapshot)
    except (OSError, ValueError, RecursionError):
        return False
    return True


def notify_expiring(
    snapshot: Snapshot,
    now: int,
    notify: Callable[[ResetCredit], bool],
    *,
    account_id: str | None = None,
) -> int:
    if (
        snapshot.provider != "codex"
        or not snapshot.reset_count
        or snapshot.is_stale(now)
    ):
        return 0
    path = account_state_dir(account_id) / "notified.json"
    seen = {
        key: expiry
        for key, value in read_object(path).items()
        if (expiry := epoch(value)) is not None and expiry > now
    }
    sent = 0
    for credit in snapshot.credits:
        expiry = credit.expires_at
        if expiry is None or not 0 < expiry - now <= 86_400 or credit.key in seen:
            continue
        if notify(credit):
            seen[credit.key] = expiry
            write_atomic(path, json.dumps(seen))
            sent += 1
    return sent
