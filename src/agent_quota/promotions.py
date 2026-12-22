"""Temporary offers (extra usage, free resets) that Claude Code caches for an account.

Claude Code keeps the notices it shows in its own settings file, under feature names
that change with every campaign. Offers are therefore recognised by their shape: an
active date range with a usage notice, or a usage notice that states a deadline.
"""

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .quota import Promotion, PromotionKind, credit_amount, iso_epoch, obj, rows
from .state import read_object

CACHE_MAX_AGE_SECONDS = 3 * 86_400
_ZONES = {"PT": "America/Los_Angeles", "ET": "America/New_York", "UTC": "UTC"}
_MONTHS: list[str] = list(
    ("jan", "feb", "mar", "apr", "may", "jun")
    + ("jul", "aug", "sep", "oct", "nov", "dec")
)
_DEADLINE = (
    r"\b(?:by|until|through)\s+"
    rf"(?P<month>{'|'.join(_MONTHS)})[a-z]*\.?\s+(?P<day>\d{{1,2}})\b"
    r"(?:(?:,|\s+at)?\s*(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<half>am|pm)\b)?"
    r"(?:\s*(?P<zone>PT|ET|UTC)\b)?"
)
_ANY_DEADLINE = re.compile(_DEADLINE, re.IGNORECASE)
# A gifted reset, not the verb in "limits reset on their usual schedule".
_GIFT = (
    r"\b(?:an?|one|free|bonus|banked|limit)\s+(?:(?:free|usage|limit|rate)\s+)*reset\b"
)
_RESET = re.compile(_GIFT, re.IGNORECASE)
_RESET_DEADLINE = re.compile(rf"{_GIFT}[^.\n]*?{_DEADLINE}", re.IGNORECASE)
_BOOST = re.compile(r"\b(?:up to )?\d+(?:\.\d+)?x\b", re.IGNORECASE)
_SUBJECT = re.compile(r"\b(?:usage|limits?|resets?|credits?|quota)\b", re.IGNORECASE)


def _deadline(match: re.Match[str] | None, now: float) -> int | None:
    """The stated deadline nearest to now; a date alone lasts to the end of that day."""
    if match is None:
        return None
    zone = ZoneInfo(_ZONES[(match["zone"] or "PT").upper()])
    month = _MONTHS.index(match["month"].lower()) + 1
    hour, minute = 23, 59
    if match["hour"] is not None:
        hour = int(match["hour"]) % 12 + (12 if match["half"].lower() == "pm" else 0)
        minute = int(match["minute"] or 0)
    today = datetime.fromtimestamp(now, zone)
    found = []
    for year in (today.year - 1, today.year, today.year + 1):
        try:
            found.append(
                datetime(year, month, int(match["day"]), hour, minute, tzinfo=zone)
            )
        except ValueError:  # Not a real date in that year.
            continue
    if not found:
        return None
    return int(min(found, key=lambda day: abs(day - today)).timestamp())


def _plain(text: str) -> str:
    """Notice text without Markdown marks, on one line, short enough for a tooltip."""
    return " ".join(re.sub(r"[*`]", "", text).split())[:240]


def _boost_title(*candidates: Any) -> str | None:
    for text in candidates:
        if isinstance(text, str) and (match := _BOOST.search(text)):
            words = match[0].lower()
            return f"{words[0].upper()}{words[1:]} usage"
    return None


def _dated_offer(entry: dict[str, Any], now: float) -> list[Promotion]:
    notice = entry.get("notice")
    start = iso_epoch(entry.get("from"))
    end = iso_epoch(entry.get("to")) or iso_epoch(entry.get("until"))
    if (
        not isinstance(notice, str)
        or not _SUBJECT.search(notice)
        or start is None
        or end is None
        or not start <= now < end
    ):
        return []
    detail = _plain(notice)
    found = []
    boost = _boost_title(entry.get("partialLabel"), entry.get("label"), notice)
    if boost is not None:
        found.append(Promotion("boost", boost, end, detail))
    if _RESET.search(notice):
        deadline = _deadline(_RESET_DEADLINE.search(notice), now)
        found.append(Promotion("reset", "Free limit reset", deadline, detail))
    if not found:
        heading = _plain(notice.strip().splitlines()[0])[:60]
        found.append(Promotion("offer", heading, end, detail))
    return found


def _notice_offer(entry: dict[str, Any], now: float) -> list[Promotion]:
    text = entry.get("text")
    if not isinstance(text, str) or "bar" not in entry or not _SUBJECT.search(text):
        return []
    deadline = _deadline(_ANY_DEADLINE.search(text), now)
    if deadline is None:
        return []
    kind: PromotionKind = "offer"
    title = _plain(text.split(" · ")[0])[:60]
    if boost := _boost_title(text):
        kind, title = "boost", boost
    elif _RESET.search(text):
        kind, title = "reset", "Free limit reset"
    return [Promotion(kind, title, deadline, _plain(text))]


def parse_claude_promotions(
    settings: dict[str, Any], now: float
) -> tuple[Promotion, ...]:
    features: dict[str, Any] = {}
    for store in ("cachedGrowthBookFeatures", "cachedFeatureFlags"):
        cached_at = credit_amount(settings.get(f"{store}At"))  # Milliseconds.
        # An old cache may describe an offer that has since been withdrawn.
        if cached_at and now - cached_at / 1000 <= CACHE_MAX_AGE_SECONDS:
            features.update(obj(settings.get(store)))
    entries = []
    for value in features.values():
        entries.extend([value] if isinstance(value, dict) else rows(value))
    found: dict[str, Promotion] = {}
    # Dated entries are exact, so they win over deadlines read from notice text.
    for read in (_dated_offer, _notice_offer):
        for entry in entries:
            for promotion in read(entry, now):
                if promotion.is_active(now):
                    found.setdefault(promotion.kind, promotion)
    return tuple(found.values())


def read_claude_promotions(
    now: float, *, config_dir: Path | None = None
) -> tuple[Promotion, ...]:
    """Only the offer text and dates leave this file; it also holds account details."""
    directory = config_dir or os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()
    return parse_claude_promotions(read_object(Path(directory) / ".claude.json"), now)
