"""Temporary offers: detection from cached notices, expiry, storage and display."""

import json
import os
import subprocess
import sys
import textwrap
from dataclasses import asdict
from datetime import UTC, datetime

import pytest

from agent_quota.promotions import parse_claude_promotions, read_claude_promotions
from agent_quota.quota import (
    FIVE_HOURS,
    Promotion,
    ResetCredit,
    Snapshot,
    Window,
    parse_kiro_usage,
    perks,
)
from agent_quota.state import read_snapshot_file


def utc(*parts):
    return int(datetime(*parts, tzinfo=UTC).timestamp())


NOW = utc(2026, 12, 22, 14)
BOOST_END = utc(2027, 1, 4)
RESET_END = utc(2026, 12, 25, 7, 59)  # End of Dec 24 in Pacific time.
OFFER = {
    "from": "2026-12-21T19:00:00Z",
    "to": "2027-01-04T00:00:00Z",
    "label": "2x",
    "partialLabel": "Up to 2x",
    "notice": "**2x usage and a free reset**\nYou get up to 2x usage until Jan 3 at 4 pm PT, "
    "plus a limit reset to use by Dec 24 at `example.test/reset`.",
}
BAR_NOTICE = {"bar": "seven_day", "text": "Up to 2x usage until Jan 3, 4pm PT · Terms"}


def settings(*, now=NOW, **features):
    return {"cachedFeatureFlags": features, "cachedFeatureFlagsAt": now * 1000}


def summary(promotions):
    return [(item.kind, item.title, item.ends_at) for item in promotions]


def test_dated_offer_yields_the_boost_and_the_reset_under_any_feature_name():
    expected = [
        ("boost", "Up to 2x usage", BOOST_END),
        ("reset", "Free limit reset", RESET_END),
    ]
    for name in ("some_codename", "next_campaign"):
        data = settings(**{name: OFFER, "bars": [BAR_NOTICE]})
        assert summary(parse_claude_promotions(data, NOW)) == expected
    # The reset lapses first, then the whole offer.
    late = settings(now=RESET_END, a=OFFER)
    assert summary(parse_claude_promotions(late, RESET_END)) == expected[:1]
    over = settings(now=BOOST_END, a=OFFER, b=[BAR_NOTICE])
    assert parse_claude_promotions(over, BOOST_END) == ()


def test_a_usual_limit_reset_is_not_a_gift():
    notice = "2x usage until Jan 3. Limits reset on their normal schedule."
    data = settings(a={**OFFER, "notice": notice}, bars=[{"bar": "x", "text": notice}])
    assert [item.kind for item in parse_claude_promotions(data, NOW)] == ["boost"]


def test_notice_text_with_a_deadline_is_enough():
    data = settings(bars=[BAR_NOTICE])
    assert summary(parse_claude_promotions(data, NOW)) == [
        ("boost", "Up to 2x usage", BOOST_END)
    ]


@pytest.mark.parametrize(
    "feature",
    [
        {"discountPercent": 0, "endDate": "Feb 16"},
        {"hint": "Buy credits and get {pct}% extra", "from": "2026-12-01T00:00:00Z"},
        {"enabled": True, "disableAt": "2027-01-05T18:00:00Z"},
        [{"id": "launch", "text": "Try the new model until Jan 3"}],
        [{"bar": "seven_day", "text": "2x usage, no date given"}],
        [{"bar": "seven_day", "text": "2x usage until Feb 31"}],
        {**OFFER, "from": "2026-12-30T00:00:00Z"},
        {**OFFER, "to": "not a date"},
        {**OFFER, "notice": "A letter from the team"},
        "2x usage until Jan 3",
        None,
    ],
)
def test_unrelated_upcoming_and_undated_entries_are_ignored(feature):
    assert parse_claude_promotions(settings(entry=feature), NOW) == ()


def test_an_old_cache_is_not_trusted():
    old = settings(now=NOW - 4 * 86_400, a=OFFER)
    assert parse_claude_promotions(old, NOW) == ()
    assert parse_claude_promotions({"cachedFeatureFlags": {"a": OFFER}}, NOW) == ()


def test_each_account_reads_its_own_file_and_a_bad_file_is_harmless(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "default"))
    second = tmp_path / "second"
    second.mkdir()
    (second / ".claude.json").write_text(json.dumps(settings(a=OFFER)))
    assert read_claude_promotions(NOW) == ()
    assert len(read_claude_promotions(NOW, config_dir=second)) == 2
    (second / ".claude.json").write_text("{broken")
    assert read_claude_promotions(NOW, config_dir=second) == ()


def test_promotions_survive_the_cache_and_bad_rows_are_dropped(tmp_path):
    promotions = parse_claude_promotions(settings(a=OFFER), NOW)
    snapshot = Snapshot(
        "claude", NOW, (Window("", FIVE_HOURS, 50, None),), promotions=promotions
    )
    path = tmp_path / "usage.json"
    data = asdict(snapshot)
    path.write_text(json.dumps(data))
    assert read_snapshot_file(path, "claude") == snapshot
    data["promotions"] = [
        {"kind": "unknown", "title": "x", "detail": ""},
        {"kind": [], "title": "x", "detail": ""},
        {"kind": "boost", "title": "", "detail": ""},
        {"kind": "boost", "title": "x"},
        3,
    ]
    path.write_text(json.dumps(data))
    loaded = read_snapshot_file(path, "claude")
    assert loaded is not None and loaded.promotions == ()


def test_perks_list_offers_and_codex_resets_until_they_end():
    snapshot = Snapshot(
        "codex",
        NOW,
        (),
        1,
        (ResetCredit("a" * 64, NOW + 9_000),),
        promotions=(Promotion("boost", "2x usage", NOW + 60),),
    )
    shown = perks(snapshot, NOW)
    assert [(kind, title) for kind, title, _, _ in shown] == [
        ("boost", "2x usage"),
        ("reset", "1 reset available"),
    ]
    assert shown[0][2].startswith("until ") and shown[1][2].startswith("expires ")
    assert [row[0] for row in perks(snapshot, NOW + 60)] == ["reset"]


def test_undated_extras_need_a_current_report():
    snapshot = Snapshot(
        "kiro", NOW, (), promotions=(Promotion("credit", "Bonus credits"),)
    )
    assert len(perks(snapshot, NOW)) == 1
    assert perks(snapshot, NOW, failed=True) == ()
    assert perks(snapshot, NOW + 601) == ()


def test_kiro_bonus_credits_are_an_extra_not_a_second_balance():
    text = "Credits (1 of 10 covered in plan)\nBonus credits: 3 of 9 expire in 5 days\n"
    snapshot = parse_kiro_usage(text, NOW)
    assert len(snapshot.balances) == 1
    assert [item.title for item in snapshot.promotions] == [
        "Bonus credits: 3 of 9 expire in 5 days"
    ]


def test_card_shows_offers_and_removes_them_when_they_end(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from PySide6.QtWidgets import QApplication, QLabel
        from agent_quota.quota import FIVE_HOURS, Promotion, Snapshot, Window
        from agent_quota.accounts import TITLES
        from agent_quota.window import UsageWindow, provider_mark
        app = QApplication([])
        window = UsageWindow()
        card = window.cards["claude"]
        now = int(time.time())
        card.display(Snapshot("claude", now, (Window("", FIVE_HOURS, 50, None),), promotions=(
            Promotion("boost", "Up to 2x usage", now + 100, "Holiday"),
            Promotion("reset", "Free limit reset", now + 50, "Holiday"),
        )), "", now)
        def texts():
            return [w.text() for w in card.perks.findChildren(QLabel) if not w.isHidden()]
        assert any("Up to 2x usage" in text for text in texts()), texts()
        assert any(text.startswith("use by ") for text in texts()), texts()
        card.tick(now + 50)
        assert len(card.perks.shown) == 1 and not card.perks.isHidden()
        card.tick(now + 100)
        assert card.perks.isHidden()
        # Every provider has a logo that really draws, and no two look the same.
        logos = [provider_mark(item).toImage() for item in TITLES]
        for logo in logos:
            assert any(
                logo.pixelColor(x, y).alpha() > 200
                for x in range(logo.width()) for y in range(logo.height())
            )
        assert all(a != b for i, a in enumerate(logos) for b in logos[:i])

        # The popup paints its own background and leaves only the corners clear.
        for popup in (True, False):
            shell = UsageWindow(popup=popup)
            shell.show()
            app.processEvents()
            image = shell.grab().toImage()
            assert image.pixelColor(image.width() // 2, 5).name() == "#0f121a"
            assert (image.pixelColor(0, 0).alpha() == 0) is popup
            shell.hide()
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
