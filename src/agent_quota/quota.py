import re
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Literal

Provider = Literal["claude", "codex", "agy", "kiro", "copilot", "vibe"]
FIVE_HOURS = 300
WEEK = 10_080
STALE_SECONDS = 600


@dataclass(frozen=True, slots=True)
class Window:
    group: str
    minutes: int
    remaining: float
    resets_at: int | None
    # Set only when a window was merged from a reading newer or older than its snapshot.
    observed_at: float | None = None


@dataclass(frozen=True, slots=True)
class ResetCredit:
    key: str
    expires_at: int | None


@dataclass(frozen=True, slots=True)
class CreditBalance:
    label: str
    used: float
    limit: float
    reset_date: str | None = None
    unit: str = "credits"
    remaining_percent: float | None = None
    resets_at: int | None = None

    @property
    def remaining(self) -> float:
        return max(0.0, self.limit - self.used)


@dataclass(frozen=True, slots=True)
class Snapshot:
    provider: Provider
    observed_at: float
    windows: tuple[Window, ...]
    reset_count: int | None = None
    credits: tuple[ResetCredit, ...] = ()
    balances: tuple[CreditBalance, ...] = ()
    notices: tuple[str, ...] = ()

    def is_stale(self, now: int, window: Window | None = None) -> bool:
        observed = (
            window.observed_at
            if window is not None and window.observed_at is not None
            else self.observed_at
        )
        if now - observed >= STALE_SECONDS or observed > now + 60:
            return True
        return (
            window is not None
            and window.resets_at is not None
            and now >= window.resets_at
        )


def obj(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def rows(value: Any) -> list[dict[str, Any]]:
    return (
        [row for row in value if isinstance(row, dict)]
        if isinstance(value, list)
        else []
    )


def percentage(value: Any) -> float | None:
    if type(value) in (float, int) and 0 <= value <= 100 and isfinite(value):
        return float(value)
    return None


def epoch(value: Any) -> int | None:
    # Keep values representable in a local-time datetime and reject booleans.
    if type(value) in (int, float) and 0 < value < 253_402_214_400:
        return int(value)
    return None


def _iso_epoch(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        date = datetime.fromisoformat(value)
        return epoch(date.timestamp()) if date.tzinfo is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def nonnegative_int(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _codex_windows(bucket: dict[str, Any]) -> tuple[Window, ...]:
    windows = {}
    for key in ("primary", "secondary"):
        data = obj(bucket.get(key))
        minutes = nonnegative_int(data.get("windowDurationMins"))
        used = percentage(data.get("usedPercent"))
        if minutes in (FIVE_HOURS, WEEK) and used is not None:
            windows[minutes] = Window(
                "", minutes, 100 - used, epoch(data.get("resetsAt"))
            )
    return tuple(windows[minutes] for minutes in sorted(windows))


def parse_codex(result: dict[str, Any], now: int) -> Snapshot:
    limits = obj(result.get("rateLimitsByLimitId"))
    windows = _codex_windows(obj(limits.get("codex"))) or _codex_windows(
        obj(result.get("rateLimits"))
    )
    offer = obj(result.get("rateLimitResetCredits"))
    count = nonnegative_int(offer.get("availableCount"))
    credits = {}
    if count:
        for detail in rows(offer.get("credits")):
            credit_id = detail.get("id")
            if (
                detail.get("status") != "available"
                or not isinstance(credit_id, str)
                or not credit_id
            ):
                continue
            key = sha256(credit_id.encode()).hexdigest()
            credits[key] = ResetCredit(key, epoch(detail.get("expiresAt")))
    return Snapshot("codex", now, windows, count, tuple(credits.values()))


def parse_claude(payload: dict[str, Any], now: float) -> Snapshot:
    rates = obj(payload.get("rate_limits"))
    windows = []
    for key, minutes in (("five_hour", FIVE_HOURS), ("seven_day", WEEK)):
        data = obj(rates.get(key))
        used = percentage(data.get("used_percentage"))
        if used is not None:
            windows.append(
                Window("", minutes, 100 - used, epoch(data.get("resets_at")))
            )
    return Snapshot("claude", now, tuple(windows))


def parse_claude_usage(report: dict[str, Any], now: float) -> Snapshot:
    minutes_by_kind = {"session": FIVE_HOURS, "weekly_all": WEEK}
    windows = {}
    for row in rows(obj(report.get("rate_limits")).get("limits")):
        kind = row.get("kind")
        used = percentage(row.get("percent"))
        if isinstance(kind, str) and kind in minutes_by_kind and used is not None:
            minutes = minutes_by_kind[kind]
            windows[minutes] = Window(
                "", minutes, 100 - used, _iso_epoch(row.get("resets_at"))
            )
    return Snapshot("claude", now, tuple(windows[key] for key in sorted(windows)))


def _agy_structured(data: dict[str, Any]) -> list[Window]:
    windows = []
    for group in rows(data.get("groups")):
        name = group.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        for bucket in rows(group.get("buckets")):
            window_name = bucket.get("window")
            minutes = {"5h": FIVE_HOURS, "weekly": WEEK}.get(
                window_name if isinstance(window_name, str) else ""
            )
            ratio = bucket.get("remaining_fraction")
            if (
                minutes is None
                or not isinstance(ratio, (float, int))
                or isinstance(ratio, bool)
                or not 0 <= ratio <= 1
            ):
                continue
            windows.append(
                Window(
                    name.strip(),
                    minutes,
                    round(ratio * 100, 6),
                    _iso_epoch(bucket.get("reset_time")),
                )
            )
    return windows


def _agy_text(report: Any) -> list[Window]:
    windows = []
    if not isinstance(report, str):
        return windows
    for line in report.splitlines():
        fields = line.split("\t")
        if len(fields) != 4:
            continue
        group, label, amount, reset = (field.strip() for field in fields)
        minutes = {
            "five hour limit remaining": FIVE_HOURS,
            "weekly limit remaining": WEEK,
        }.get(label.casefold())
        if not group or minutes is None or not amount.endswith("%"):
            continue
        try:
            remaining = percentage(float(amount[:-1]))
        except ValueError:
            continue
        if remaining is not None:
            windows.append(Window(group, minutes, remaining, _iso_epoch(reset)))
    return windows


def parse_agy(payload: dict[str, Any], now: int) -> Snapshot:
    command = obj(payload.get("command"))
    windows = _agy_structured(obj(command.get("data"))) or _agy_text(
        payload.get("response")
    )
    groups: dict[str, dict[int, Window]] = {}
    for window in windows:
        groups.setdefault(window.group, {})[window.minutes] = window
    ordered = tuple(
        group[minutes] for group in groups.values() for minutes in sorted(group)
    )
    return Snapshot("agy", now, ordered)


def countdown(resets_at: int | None, now: int) -> str:
    if resets_at is None:
        return "Refill time unavailable"
    seconds = resets_at - now
    if seconds <= 0:
        return "Refill due"
    if seconds < 60:
        return "Refills in <1m"
    hours, minutes = divmod(seconds // 60, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"Refills in {days}d {hours}h"
    if hours:
        return f"Refills in {hours}h {minutes}m"
    return f"Refills in {minutes}m"


def local_expiry(expires_at: int, now: int) -> str:
    date = datetime.fromtimestamp(expires_at)
    if date.year == datetime.fromtimestamp(now).year:
        return date.strftime("%b %-d at %-I:%M %p")
    return date.strftime("%b %-d, %Y at %-I:%M %p")


def reset_badge(snapshot: Snapshot, now: int, failed: bool = False) -> str | None:
    count = snapshot.reset_count
    if not count:
        return None
    noun = "reset" if count == 1 else "resets"
    expiries = [
        credit.expires_at
        for credit in snapshot.credits
        if credit.expires_at is not None
    ]
    if expiries and min(expiries) <= now:
        return "Reset expiry reached · refresh to confirm"
    if failed or snapshot.is_stale(now):
        return f"Last reported · {count} {noun}"
    label = f"{count} {noun} available"
    if expiries:
        return f"{label} · expires {local_expiry(min(expiries), now)}"
    return label


_ANSI = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_NUMBER = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_KIRO_CREDITS = re.compile(rf"Credits \({_NUMBER} of {_NUMBER} covered in plan\)")
_KIRO_RESET = re.compile(r"resets on (\d{4}-\d{2}-\d{2})(?![\d-])")


def iso_date(value: Any) -> str | None:
    """Return value only if it is a strict YYYY-MM-DD calendar date."""
    if not isinstance(value, str) or re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is None:
        return None
    try:
        date.fromisoformat(value)
    except ValueError:
        return None
    return value


def credit_amount(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if isfinite(number) and number >= 0 else None


def parse_kiro_usage(report: str, now: float) -> Snapshot:
    text = _ANSI.sub("", report)
    matches = _KIRO_CREDITS.findall(text)
    balances: tuple[CreditBalance, ...] = ()
    if len(matches) == 1:
        used = credit_amount(float(matches[0][0].replace(",", "")))
        limit = credit_amount(float(matches[0][1].replace(",", "")))
        if used is not None and limit is not None:
            reset = _KIRO_RESET.search(text)
            balances = (
                CreditBalance(
                    "Plan credits", used, limit, iso_date(reset[1]) if reset else None
                ),
            )
    return Snapshot("kiro", now, (), balances=balances)


def parse_copilot(result: dict[str, Any], now: float) -> Snapshot:
    data = obj(obj(result.get("quotaSnapshots")).get("premium_interactions"))
    if data.get("hasQuota") is False:
        return Snapshot("copilot", now, ())
    credit_billing = data.get("tokenBasedBilling") is True
    title = "Plan AI credits" if credit_billing else "Premium requests"
    if (
        data.get("isUnlimitedEntitlement") is True
        or data.get("entitlementRequests") == -1
    ):
        return Snapshot("copilot", now, (), notices=(f"{title}: Unlimited",))
    used = credit_amount(data.get("usedRequests"))
    limit = credit_amount(data.get("entitlementRequests"))
    balances = ()
    if used is not None and limit is not None:
        reset = data.get("resetDate")
        balances = (
            CreditBalance(
                title,
                used,
                limit,
                iso_date(reset),
                "credits" if credit_billing else "requests",
                percentage(data.get("remainingPercentage")),
                _iso_epoch(reset),
            ),
        )
    return Snapshot("copilot", now, (), balances=balances)


def currency_code(value: Any) -> str | None:
    return (
        value if isinstance(value, str) and re.fullmatch(r"[A-Z]{3}", value) else None
    )


def parse_vibe(result: dict[str, Any], now: float) -> Snapshot:
    """The monthly Vibe allowance from Mistral's billing budget, as Vibe reads it."""
    notices = []
    plan = obj(result.get("subscription")).get("plan_name")
    if isinstance(plan, str) and plan.strip() and len(plan) <= 40:
        notices.append(f"Plan: {plan.strip().title()}")
    if result.get("budget_forbidden") is True:
        notices.append("This API key cannot see Vibe usage")
        return Snapshot("vibe", now, (), notices=tuple(notices))
    budget = obj(obj(result.get("budget")).get("vibe_budget"))
    month = next(
        (row for row in rows(budget.get("windows")) if row.get("name") == "month"), {}
    )
    limit = credit_amount(month.get("amount", budget.get("initial_budget")))
    used_percent = credit_amount(
        month.get("usage_percentage", budget.get("usage_percentage"))
    )
    currency = currency_code(budget.get("currency"))
    if not limit or used_percent is None or currency is None:
        # Vibe shows no budget either when none is reported.
        notices.append("Mistral reported no monthly Vibe allowance")
        return Snapshot("vibe", now, (), notices=tuple(notices))
    used = credit_amount(month.get("used"))
    if used is None:
        used = limit * used_percent / 100
    reset = month.get("resets_at", budget.get("reset_at"))
    balance = CreditBalance(
        "Monthly allowance",
        used,
        limit,
        unit=currency,
        remaining_percent=round(max(0.0, min(100.0, 100 - used_percent)), 1),
        resets_at=_iso_epoch(reset),
    )
    payg = budget.get("payg_enabled")
    if payg is None:
        payg = obj(result.get("subscription")).get("vibe_payg_enabled")
    if payg is True:
        notices.append("Pay-as-you-go is on: use past the allowance is billed")
    return Snapshot("vibe", now, (), balances=(balance,), notices=tuple(notices))
