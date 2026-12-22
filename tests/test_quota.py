import json
from datetime import UTC, datetime

from agent_quota.quota import (
    FIVE_HOURS,
    WEEK,
    CreditBalance,
    Window,
    balance_pace,
    countdown,
    parse_agy,
    parse_claude,
    parse_claude_usage,
    parse_codex,
    reset_badge,
    window_pace,
)
from agent_quota.state import capture_claude, notify_expiring, read_snapshot, state_dir

NOW = 1_800_000_000


def test_codex_uses_reported_duration_and_keeps_reset_count():
    snapshot = parse_codex(
        {
            "rateLimitsByLimitId": {
                "codex": {
                    "primary": {
                        "windowDurationMins": WEEK,
                        "usedPercent": 100,
                        "resetsAt": NOW + 100,
                    },
                    "secondary": {
                        "windowDurationMins": FIVE_HOURS,
                        "usedPercent": 24.5,
                    },
                }
            },
            "rateLimitResetCredits": {"availableCount": 2, "credits": None},
        },
        NOW,
    )
    assert [(window.minutes, window.remaining) for window in snapshot.windows] == [
        (FIVE_HOURS, 75.5),
        (WEEK, 0),
    ]
    assert snapshot.windows[0].resets_at is None
    assert reset_badge(snapshot, NOW) == "2 resets available"


def test_codex_absent_fields_and_invalid_values_do_not_become_empty_quotas():
    snapshot = parse_codex(
        {
            "rateLimits": {
                "primary": {"windowDurationMins": FIVE_HOURS, "usedPercent": True},
                "secondary": {"windowDurationMins": WEEK, "usedPercent": float("nan")},
            },
            "rateLimitResetCredits": None,
        },
        NOW,
    )
    assert not snapshot.windows
    assert snapshot.reset_count is None
    assert reset_badge(snapshot, NOW) is None


def test_agy_prefers_structured_buckets_and_keeps_model_groups():
    data = {
        "command": {
            "name": "usage",
            "data": {
                "groups": [
                    {
                        "name": "Gemini Models",
                        "buckets": [
                            {
                                "window": "weekly",
                                "remaining_fraction": 0.617,
                                "reset_time": "2027-01-16T08:00:00Z",
                            },
                            {"window": "5h", "remaining_fraction": 0},
                            {"window": "unsupported", "remaining_fraction": 1},
                        ],
                    },
                    {
                        "name": "Claude and GPT models",
                        "buckets": [{"window": "5h", "remaining_fraction": 1}],
                    },
                ],
            },
        },
        "response": "Misleading\tWeekly Limit Remaining\t1%\t2027-01-16T08:00:00Z",
    }
    snapshot = parse_agy(data, NOW)
    assert [
        (item.group, item.minutes, item.remaining) for item in snapshot.windows
    ] == [
        ("Gemini Models", FIVE_HOURS, 0),
        ("Gemini Models", WEEK, 61.7),
        ("Claude and GPT models", FIVE_HOURS, 100),
    ]
    assert snapshot.windows[1].resets_at == int(
        datetime(2027, 1, 16, 8, tzinfo=UTC).timestamp()
    )


def test_agy_skips_a_bucket_the_provider_disabled():
    buckets = [
        {"window": "weekly", "remaining_fraction": 0},
        {"window": "5h", "remaining_fraction": 1, "disabled": True},
    ]
    groups = [{"name": "Claude and GPT models", "buckets": buckets}]
    snapshot = parse_agy({"command": {"data": {"groups": groups}}}, NOW)
    assert [(item.minutes, item.remaining) for item in snapshot.windows] == [(WEEK, 0)]


def test_agy_text_fallback_skips_malformed_rows():
    snapshot = parse_agy(
        {
            "response": "Gemini Models\tWeekly Limit Remaining\tbad%\t-\n"
            "Gemini Models\tFive Hour Limit Remaining\t20%\t2027-01-16T08:00:00Z\n"
            "Unrecognized content",
        },
        NOW,
    )
    (window,) = snapshot.windows
    assert (window.group, window.minutes, window.remaining) == (
        "Gemini Models",
        FIVE_HOURS,
        20,
    )


def test_claude_helper_persists_only_quota_and_keeps_last_good_data(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    payload = {
        "rate_limits": {
            "five_hour": {"used_percentage": 17.25, "resets_at": NOW + 100},
            "seven_day": {"used_percentage": 60, "resets_at": NOW + 800},
            "extra_usage": {"sensitive": "drop me"},
        },
        "cwd": "private-workspace",
    }
    assert capture_claude(json.dumps(payload).encode(), NOW)
    assert not capture_claude(b'{"rate_limits":{}}', NOW + 10)
    assert not capture_claude(b"invalid", NOW + 20)
    assert read_snapshot("claude") == parse_claude(payload, NOW)
    cache = state_dir() / "claude.json"
    assert b"private-workspace" not in cache.read_bytes()
    assert b"drop me" not in cache.read_bytes()
    assert cache.stat().st_mode & 0o777 == 0o600


def test_window_is_stale_after_ten_minutes_or_at_refill():
    snapshot = parse_claude(
        {
            "rate_limits": {
                "five_hour": {"used_percentage": 77, "resets_at": NOW + 1200}
            }
        },
        NOW,
    )
    (window,) = snapshot.windows
    assert not snapshot.is_stale(NOW + 599, window)
    assert snapshot.is_stale(NOW + 600, window)
    assert snapshot.is_stale(NOW + 1200, window)
    assert countdown(NOW + 1200, NOW + 1199) == "Refills in <1m"
    assert countdown(NOW + 1200, NOW + 5) == "Refills in 19m 55s"
    assert countdown(NOW + 1200, NOW + 1200) == "Refill due"
    assert countdown(None, NOW) == "Refill time unavailable"


def codex_credit(expires_at, *, status="available"):
    fields = {
        "availableCount": 1,
        "credits": [{"id": "raw-credit-id", "status": status, "expiresAt": expires_at}],
    }
    return parse_codex({"rateLimitResetCredits": fields}, NOW)


def test_expiry_alert_threshold_and_restart_deduplication(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    sent = []

    def notify(credit):
        sent.append(credit)
        return True

    assert notify_expiring(codex_credit(NOW + 86_401), NOW, notify) == 0
    assert notify_expiring(codex_credit(NOW + 86_400), NOW, notify) == 1
    assert notify_expiring(codex_credit(NOW + 86_400), NOW + 1, notify) == 0
    assert len(sent) == 1
    assert b"raw-credit-id" not in (state_dir() / "notified.json").read_bytes()


def test_expired_unknown_and_unavailable_resets_do_not_send_alerts(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    for snapshot in (
        codex_credit(NOW),
        codex_credit(None),
        codex_credit(NOW + 2, status="used"),
    ):
        assert notify_expiring(snapshot, NOW, lambda _: True) == 0
    assert (
        reset_badge(codex_credit(NOW), NOW)
        == "Reset expiry reached · refresh to confirm"
    )


def test_failed_notification_can_retry(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    snapshot = codex_credit(NOW + 50)
    assert notify_expiring(snapshot, NOW, lambda _: False) == 0
    assert notify_expiring(snapshot, NOW + 1, lambda _: True) == 1


def test_older_claude_capture_cannot_replace_newer_session(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    first = b'{"rate_limits":{"five_hour":{"used_percentage":10}}}'
    second = b'{"rate_limits":{"five_hour":{"used_percentage":35}}}'
    assert capture_claude(second, NOW + 0.5)
    assert not capture_claude(first, NOW + 0.1)
    snapshot = read_snapshot("claude")
    assert snapshot is not None
    assert snapshot.windows[0].remaining == 65
    assert snapshot.observed_at == NOW + 0.5


def test_expiring_quotas_detect_five_hour_weekly_and_monthly_unused_allowances():
    from datetime import date, timedelta

    from agent_quota.quota import (
        CreditBalance,
        Snapshot,
        Window,
        expiring_badge,
        expiring_quotas,
    )

    # 5-hour window: <30m left and >=15% remaining triggers; boundary checks
    active_5h = Snapshot("claude", NOW, (Window("", FIVE_HOURS, 62, NOW + 18 * 60),))
    assert len(expiring_quotas(active_5h, NOW)) == 1
    assert expiring_badge(active_5h, NOW) == (
        "Use before reset · 5-hour (62% left, resets in 18m)"
    )
    assert expiring_quotas(active_5h, NOW, failed=True) == ()
    assert expiring_quotas(active_5h, NOW + 601) == ()  # stale

    low_5h = Snapshot("claude", NOW, (Window("", FIVE_HOURS, 14.9, NOW + 10 * 60),))
    far_5h = Snapshot("claude", NOW, (Window("", FIVE_HOURS, 80, NOW + 31 * 60),))
    assert expiring_quotas(low_5h, NOW) == ()
    assert expiring_quotas(far_5h, NOW) == ()

    # Weekly + grouped windows sort by urgency and collapse count cleanly
    agy = Snapshot(
        "agy",
        NOW,
        (
            Window("Gemini Models", WEEK, 40, NOW + 14 * 3600),
            Window("Claude Models", FIVE_HOURS, 55, NOW + 12 * 60),
            Window("Gemini Models", FIVE_HOURS, 80, NOW + 45 * 60),
        ),
    )
    items = expiring_quotas(agy, NOW)
    assert [item.label for item in items] == [
        "Claude Models 5-hour",
        "Gemini Models weekly",
    ]
    assert expiring_badge(agy, NOW) == (
        "Use before reset · Claude Models 5-hour (55% left, resets in 12m) (+1 more)"
    )

    # Monthly credit/budget balances with epoch resets_at (Copilot/Vibe)
    vibe = Snapshot(
        "vibe",
        NOW,
        (),
        balances=(
            CreditBalance(
                "Monthly allowance",
                1.0,
                10.0,
                unit="USD",
                remaining_percent=90.0,
                resets_at=NOW + 19 * 3600,
            ),
        ),
    )
    assert expiring_badge(vibe, NOW) == (
        "Use before reset · Monthly allowance (90% left, resets in 19h)"
    )
    vibe_far = Snapshot(
        "vibe",
        NOW,
        (),
        balances=(
            CreditBalance(
                "Monthly allowance",
                1.0,
                10.0,
                unit="USD",
                remaining_percent=90.0,
                resets_at=NOW + 25 * 3600,
            ),
        ),
    )
    assert expiring_quotas(vibe_far, NOW) == ()

    # Date-only balance (Kiro): resets tomorrow with >=15% remaining
    today = date.fromtimestamp(NOW)
    tomorrow = (today + timedelta(days=1)).isoformat()
    later = (today + timedelta(days=2)).isoformat()
    kiro_soon = Snapshot(
        "kiro",
        NOW,
        (),
        balances=(CreditBalance("Plan credits", 200, 1000, reset_date=tomorrow),),
    )
    kiro_later = Snapshot(
        "kiro",
        NOW,
        (),
        balances=(CreditBalance("Plan credits", 200, 1000, reset_date=later),),
    )
    assert expiring_badge(kiro_soon, NOW) == (
        "Use before reset · Plan credits (80% left, resets tomorrow)"
    )
    assert expiring_quotas(kiro_later, NOW) == ()


def _pace_label(window, now):
    pace = window_pace(window, now)
    assert pace is not None
    return pace.label


def test_window_pace_places_now_inside_the_rolling_window():
    session = Window("", FIVE_HOURS, 35, NOW + 6_840)
    pace = window_pace(session, NOW)
    assert pace is not None
    assert pace.label == "Now: 3h 6m of 5h"
    assert abs(pace.elapsed - 11_160 / 18_000) < 1e-9
    assert _pace_label(session, NOW + 6_839 - 18_000 + 30) == "Now: <1m of 5h"

    week = Window("", WEEK, 66, NOW + 4 * 86_400 + 3_600)
    assert _pace_label(week, NOW) == "Now: day 3 of 7"
    assert _pace_label(week, NOW + 4 * 86_400 + 3_599) == "Now: day 7 of 7"

    assert window_pace(Window("", FIVE_HOURS, 50, None), NOW) is None
    assert window_pace(session, NOW + 6_840) is None  # Reset reached.
    assert window_pace(Window("", FIVE_HOURS, 50, NOW + 18_001), NOW) is None


def test_balance_pace_places_now_inside_monthly_period():
    def utc(year, month, day, hour=0, minute=0, second=0):
        return int(
            datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp()
        )

    def local_noon(year, month, day):
        return int(datetime(year, month, day, 12, 0).timestamp())

    # Epoch resets_at (Copilot / Vibe): 31-day December cycle ending Jan 1 UTC.
    jan_reset = CreditBalance(
        "Monthly allowance", 10, 40, unit="USD", resets_at=utc(2027, 1, 1)
    )
    mid = balance_pace(jan_reset, utc(2026, 12, 15, 21))
    assert mid is not None
    assert mid.label == "Now: day 15 of 31"
    assert abs(mid.elapsed - (14 * 86_400 + 21 * 3600) / (31 * 86_400)) < 1e-9

    start = balance_pace(jan_reset, utc(2026, 12, 1))
    assert (
        start is not None and start.label == "Now: day 1 of 31" and start.elapsed == 0.0
    )
    end = balance_pace(jan_reset, utc(2026, 12, 31, 23, 59, 59))
    assert end is not None and end.label == "Now: day 31 of 31"
    assert balance_pace(jan_reset, utc(2027, 1, 1)) is None  # Reset reached.
    assert (
        balance_pace(jan_reset, utc(2026, 11, 30, 23, 59, 59)) is None
    )  # >1 month out.

    # Calendar month lengths: 28-day Feb, 29-day leap Feb, 30-day Apr, clamped end.
    feb = CreditBalance("Plan AI credits", 10, 200, resets_at=utc(2027, 3, 1))
    feb_pace = balance_pace(feb, utc(2027, 2, 14, 12))
    assert feb_pace is not None and feb_pace.label == "Now: day 14 of 28"
    assert abs(feb_pace.elapsed - 13.5 / 28) < 1e-9

    leap = CreditBalance("Plan AI credits", 10, 200, resets_at=utc(2028, 3, 1))
    leap_pace = balance_pace(leap, utc(2028, 2, 29, 12))
    assert leap_pace is not None and leap_pace.label == "Now: day 29 of 29"

    apr = CreditBalance("Plan AI credits", 10, 200, resets_at=utc(2027, 5, 1))
    apr_pace = balance_pace(apr, utc(2027, 4, 10))
    assert apr_pace is not None and apr_pace.label == "Now: day 10 of 30"

    clamped = CreditBalance("Plan AI credits", 10, 200, resets_at=utc(2027, 3, 31))
    clamped_pace = balance_pace(clamped, utc(2027, 3, 1))
    assert clamped_pace is not None and clamped_pace.label == "Now: day 2 of 31"

    # Date-only reset_date (Kiro / legacy Copilot): uses whole calendar days.
    kiro = CreditBalance("Plan credits", 10, 1000, reset_date="2027-01-01")
    kiro_day1 = balance_pace(kiro, local_noon(2026, 12, 1))
    assert kiro_day1 is not None and kiro_day1.label == "Now: day 1 of 31"
    assert abs(kiro_day1.elapsed - 0.5 / 31) < 1e-9

    kiro_mid = balance_pace(kiro, local_noon(2026, 12, 15))
    assert kiro_mid is not None and kiro_mid.label == "Now: day 15 of 31"
    assert abs(kiro_mid.elapsed - 14.5 / 31) < 1e-9

    kiro_last = balance_pace(kiro, local_noon(2026, 12, 31))
    assert kiro_last is not None and kiro_last.label == "Now: day 31 of 31"
    assert balance_pace(kiro, local_noon(2027, 1, 1)) is None
    assert balance_pace(kiro, local_noon(2026, 11, 30)) is None

    kiro_feb = CreditBalance("Plan credits", 10, 1000, reset_date="2027-03-01")
    kiro_feb_pace = balance_pace(kiro_feb, local_noon(2027, 2, 14))
    assert kiro_feb_pace is not None and kiro_feb_pace.label == "Now: day 14 of 28"

    assert balance_pace(CreditBalance("Plan credits", 10, 1000), NOW) is None
    assert (
        balance_pace(CreditBalance("Plan credits", 10, 1000, "not-a-date"), NOW) is None
    )


def test_claude_limits_fall_back_to_the_printed_text():
    text = (
        "Current session: 5% used · 10m of 5h · resets Jan 1, 2:30pm (America/Toronto)\n"
        "Current week (all models): 47% used · day 4 of 7 · resets Dec 31, 5pm (UTC)\n"
        "Current week (one model): 90% used · resets Dec 31, 5pm (UTC)\n"
    )
    now = datetime(2026, 12, 31, 12, tzinfo=UTC).timestamp()
    report = {"rate_limits": {"limits": None}, "text": text}
    assert parse_claude_usage(report, now).windows == (
        Window(
            "",
            FIVE_HOURS,
            95,
            int(datetime(2027, 1, 1, 19, 30, tzinfo=UTC).timestamp()),
        ),
        Window("", WEEK, 53, int(datetime(2026, 12, 31, 17, tzinfo=UTC).timestamp())),
    )
    # An unreadable reset keeps the percentage; structured limits win over the text.
    odd = {"text": "Current session: 5% used · resets Feb 31, 5pm (Nowhere/None)"}
    assert parse_claude_usage(odd, now).windows == (Window("", FIVE_HOURS, 95, None),)
    limits = [{"kind": "session", "percent": 40}]
    both = {"rate_limits": {"limits": limits}, "text": text}
    assert [item.remaining for item in parse_claude_usage(both, now).windows] == [60]
    assert parse_claude_usage({"text": "Nothing to report"}, now).windows == ()
