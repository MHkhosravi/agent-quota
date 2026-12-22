import calendar
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime
from hashlib import sha256
from math import isfinite
from typing import Any, Literal
from zoneinfo import ZoneInfo

Provider = Literal["claude", "codex", "agy", "kiro", "copilot", "vibe"]
PromotionKind = Literal["boost", "reset", "credit", "offer"]
PROMOTION_KINDS: tuple[PromotionKind, ...] = ("boost", "reset", "credit", "offer")
FIVE_HOURS = 300
WEEK = 10_080
STALE_SECONDS = 600
EXPIRING_FIVE_HOUR_SECONDS = 30 * 60
EXPIRING_DAY_SECONDS = 24 * 60 * 60
EXPIRING_MIN_REMAINING = 15.0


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
class ExpiringQuota:
    label: str
    remaining: float
    seconds_left: int | None = None
    reset_date: str | None = None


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
class Promotion:
    """A temporary extra on an account, such as doubled usage or a gifted reset."""

    kind: PromotionKind
    title: str
    ends_at: int | None = None
    detail: str = ""

    def is_active(self, now: float) -> bool:
        return self.ends_at is None or now < self.ends_at


@dataclass(frozen=True, slots=True)
class Snapshot:
    provider: Provider
    observed_at: float
    windows: tuple[Window, ...]
    reset_count: int | None = None
    credits: tuple[ResetCredit, ...] = ()
    balances: tuple[CreditBalance, ...] = ()
    notices: tuple[str, ...] = ()
    promotions: tuple[Promotion, ...] = ()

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


def iso_epoch(value: Any) -> int | None:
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


_CLAUDE_TEXT_LIMIT = re.compile(
    r"^Current (session|week \(all models\)): (\d+(?:\.\d+)?)% used\b"
    r"(?:[^\n]*?\bresets ([A-Z][a-z]{2} \d{1,2}), (\d{1,2})(?::(\d{2}))?([ap]m)"
    r" \(([\w/+-]+)\))?",
    re.MULTILINE,
)


def _claude_text_reset(match: re.Match[str], now: float) -> int | None:
    day, hour, minute, half, zone = match.groups()[2:]
    if day is None:
        return None
    try:
        today = datetime.fromtimestamp(now, ZoneInfo(zone))
        # The text has no year; around New Year the nearest one is meant.
        dates = [
            datetime.strptime(
                f"{day} {year} {hour}:{minute or '00'}{half}", "%b %d %Y %I:%M%p"
            ).replace(tzinfo=today.tzinfo)
            for year in (today.year, today.year + 1)
        ]
    except (KeyError, ValueError, OSError):  # An unknown zone is a KeyError.
        return None
    return int(min(dates, key=lambda item: abs(item - today)).timestamp())


def _claude_text_windows(text: str, now: float) -> tuple[Window, ...]:
    windows = {}
    for match in _CLAUDE_TEXT_LIMIT.finditer(text):
        used = percentage(float(match[2]))
        minutes = FIVE_HOURS if match[1] == "session" else WEEK
        if used is not None:
            windows[minutes] = Window(
                "", minutes, 100 - used, _claude_text_reset(match, now)
            )
    return tuple(windows[key] for key in sorted(windows))


def parse_claude_usage(report: dict[str, Any], now: float) -> Snapshot:
    minutes_by_kind = {"session": FIVE_HOURS, "weekly_all": WEEK}
    windows = {}
    for row in rows(obj(report.get("rate_limits")).get("limits")):
        kind = row.get("kind")
        used = percentage(row.get("percent"))
        if isinstance(kind, str) and kind in minutes_by_kind and used is not None:
            minutes = minutes_by_kind[kind]
            windows[minutes] = Window(
                "", minutes, 100 - used, iso_epoch(row.get("resets_at"))
            )
    if not windows and isinstance(text := report.get("text"), str):
        return Snapshot("claude", now, _claude_text_windows(text, now))
    return Snapshot("claude", now, tuple(windows[key] for key in sorted(windows)))


def _agy_structured(data: dict[str, Any]) -> list[Window]:
    windows = []
    for group in rows(data.get("groups")):
        name = group.get("name")
        if not isinstance(name, str) or not name.strip():
            continue
        for bucket in rows(group.get("buckets")):
            window_name = bucket.get("window")
            if bucket.get("disabled") is True:
                continue  # Reported as 100% although the group cannot use it.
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
                    iso_epoch(bucket.get("reset_time")),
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
            windows.append(Window(group, minutes, remaining, iso_epoch(reset)))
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
    return f"Refills in {minutes}m {seconds % 60:02d}s"


@dataclass(frozen=True, slots=True)
class Pace:
    elapsed: float  # Fraction of the window's time that has passed, 0 to 1.
    label: str


def window_pace(window: Window, now: int) -> Pace | None:
    """Where now falls in a rolling window, from its length and reported reset."""
    length = window.minutes * 60
    if window.resets_at is None or length <= 0:
        return None
    left = window.resets_at - now
    # Hide the marker after the reset or when the reset lies beyond one window.
    if left <= 0 or left > length:
        return None
    elapsed = length - left
    if window.minutes % 1440 == 0:
        days = window.minutes // 1440
        label = f"Now: day {min(days, elapsed // 86_400 + 1)} of {days}"
    else:
        label = f"Now: {_short_duration(elapsed)} of {_short_duration(length)}"
    return Pace(elapsed / length, label)


def _previous_month(day: date) -> date:
    year, month = (day.year - 1, 12) if day.month == 1 else (day.year, day.month - 1)
    return date(year, month, min(day.day, calendar.monthrange(year, month)[1]))


def balance_pace(balance: CreditBalance, now: int) -> Pace | None:
    """Where now falls in a monthly billing period, from its reported reset."""
    if balance.resets_at is not None:
        try:
            end = datetime.fromtimestamp(balance.resets_at, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
        start_date = _previous_month(end.date())
        start = end.replace(
            year=start_date.year, month=start_date.month, day=start_date.day
        )
        length = int((end - start).total_seconds())
        left = balance.resets_at - now
        if length <= 0 or left <= 0 or left > length:
            return None
        elapsed = length - left
        days = length // 86_400
        label = f"Now: day {min(days, elapsed // 86_400 + 1)} of {days}"
        return Pace(elapsed / length, label)
    if balance.reset_date is not None:
        try:
            end_date = date.fromisoformat(balance.reset_date)
            today = date.fromtimestamp(now)
        except (OverflowError, OSError, ValueError):
            return None
        start_date = _previous_month(end_date)
        days = (end_date - start_date).days
        days_left = (end_date - today).days
        if days <= 0 or days_left <= 0 or days_left > days:
            return None
        elapsed_days = days - days_left
        return Pace(
            (elapsed_days + 0.5) / days,
            f"Now: day {elapsed_days + 1} of {days}",
        )
    return None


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


def perks(
    snapshot: Snapshot, now: int, failed: bool = False
) -> tuple[tuple[PromotionKind, str, str, str], ...]:
    """Active extras for a card, as (kind, title, deadline, detail)."""
    found: list[tuple[PromotionKind, str, str, str]] = []
    for item in snapshot.promotions:
        if not item.is_active(now):
            continue
        # Without an end date, only a current report shows that it still applies.
        if item.ends_at is None and (failed or snapshot.is_stale(now)):
            continue
        when = ""
        if item.ends_at is not None:
            verb = "use by" if item.kind == "reset" else "until"
            when = f"{verb} {local_expiry(item.ends_at, now)}"
        found.append((item.kind, item.title, when, item.detail))
    if offer := reset_badge(snapshot, now, failed):
        title, _, when = offer.partition(" · ")
        found.append(("reset", title, when, ""))
    return tuple(found)


def _short_duration(seconds: int) -> str:
    if seconds < 60:
        return "<1m"
    hours, minutes = divmod(seconds // 60, 60)
    if hours and minutes:
        return f"{hours}h {minutes}m"
    if hours:
        return f"{hours}h"
    return f"{minutes}m"


def _balance_percent(balance: CreditBalance) -> float:
    if balance.remaining_percent is not None:
        return balance.remaining_percent
    return 100.0 * (balance.remaining / balance.limit) if balance.limit else 0.0


def expiring_quotas(
    snapshot: Snapshot | None, now: int, *, failed: bool = False
) -> tuple[ExpiringQuota, ...]:
    """Return fresh quotas that are near reset with >=15% still unused."""
    if snapshot is None or failed:
        return ()
    found: list[ExpiringQuota] = []
    for window in snapshot.windows:
        if window.resets_at is None or snapshot.is_stale(now, window):
            continue
        seconds = window.resets_at - now
        threshold = (
            EXPIRING_FIVE_HOUR_SECONDS
            if window.minutes == FIVE_HOURS
            else EXPIRING_DAY_SECONDS
        )
        if 0 < seconds <= threshold and window.remaining >= EXPIRING_MIN_REMAINING:
            caption = "5-hour" if window.minutes == FIVE_HOURS else "Weekly"
            label = f"{window.group} {caption.lower()}" if window.group else caption
            found.append(ExpiringQuota(label, window.remaining, seconds))

    if not snapshot.is_stale(now):
        today = date.fromtimestamp(now)
        for balance in snapshot.balances:
            remaining = _balance_percent(balance)
            if remaining < EXPIRING_MIN_REMAINING:
                continue
            if balance.resets_at is not None:
                seconds = balance.resets_at - now
                if 0 < seconds <= EXPIRING_DAY_SECONDS:
                    found.append(ExpiringQuota(balance.label, remaining, seconds))
            elif balance.reset_date is not None:
                try:
                    days_left = (date.fromisoformat(balance.reset_date) - today).days
                except ValueError:
                    continue
                if days_left == 1:
                    found.append(
                        ExpiringQuota(
                            balance.label, remaining, reset_date=balance.reset_date
                        )
                    )

    found.sort(
        key=lambda item: (
            item.seconds_left is None,
            item.seconds_left if item.seconds_left is not None else 0,
            -item.remaining,
        )
    )
    return tuple(found)


def format_expiring_quota(item: ExpiringQuota) -> str:
    remaining = f"{item.remaining:.1f}".rstrip("0").rstrip(".")
    when = (
        f"in {_short_duration(item.seconds_left)}"
        if item.seconds_left is not None
        else "tomorrow"
    )
    return f"{item.label} ({remaining}% left, resets {when})"


def expiring_badge(
    snapshot: Snapshot | None, now: int, *, failed: bool = False
) -> str | None:
    items = expiring_quotas(snapshot, now, failed=failed)
    if not items:
        return None
    primary = format_expiring_quota(items[0])
    if len(items) == 1:
        return f"Use before reset · {primary}"
    return f"Use before reset · {primary} (+{len(items) - 1} more)"


_ANSI = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])"
)
_NUMBER = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_KIRO_CREDITS = re.compile(rf"Credits \({_NUMBER} of {_NUMBER} covered in plan\)")
_KIRO_BONUS = re.compile(
    rf"\bBonus credits: {_NUMBER} of {_NUMBER} expires? in \d+ days?\b"
)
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
    promotions = tuple(
        Promotion("credit", match[0]) for match in _KIRO_BONUS.finditer(text)
    )
    return Snapshot("kiro", now, (), balances=balances, promotions=promotions)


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
                iso_epoch(reset),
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
        resets_at=iso_epoch(reset),
    )
    payg = budget.get("payg_enabled")
    if payg is None:
        payg = obj(result.get("subscription")).get("vibe_payg_enabled")
    if payg is True:
        notices.append("Pay-as-you-go is on: use past the allowance is billed")
    return Snapshot("vibe", now, (), balances=(balance,), notices=tuple(notices))
