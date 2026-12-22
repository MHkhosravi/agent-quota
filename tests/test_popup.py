import os
import subprocess
import sys
import textwrap


def test_popup_keeps_working_while_another_provider_is_blocked(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from threading import Event
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication, QLabel
        from agent_quota.app import Monitor
        from agent_quota.providers import ProviderError
        from agent_quota.quota import FIVE_HOURS, WEEK, Snapshot, Window
        from agent_quota.window import UsageWindow

        stopped = Event()

        def slow(*, cancel):
            cancel.wait(10)
            time.sleep(0.05)
            stopped.set()
            raise ProviderError("Synthetic network timeout")

        def fast(*, cancel):
            now = int(time.time())
            return Snapshot("agy", now, (
                Window("Gemini Models", FIVE_HOURS, 38.5, now + 600),
                Window("Gemini Models", WEEK, 90, now + 5_400),
                Window("Claude and GPT models", FIVE_HOURS, 10, now + 900),
            ))

        app = QApplication([])
        window = UsageWindow()
        monitor = Monitor(window, fetchers={"codex": slow, "agy": fast})
        window.show()
        monitor.refresh()
        monitor.refresh()  # Skip requests already in flight.
        labels = []

        def check():
            monitor.tick()
            labels[:] = [label.text() for label in window.findChildren(QLabel)]
            if "10% left" in labels:
                app.quit()

        timer = QTimer()
        timer.timeout.connect(check)
        timer.start(20)
        QTimer.singleShot(2200, app.quit)
        app.exec()
        monitor.shutdown()
        assert stopped.is_set(), "The cancelled worker must exit before releasing the instance"
        assert "Gemini Models" in labels, labels
        assert "38.5% left" in labels, labels
        assert "Claude and GPT models" in labels, labels
        assert "10% left" in labels, labels
        assert "Waiting for first update" in labels, labels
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


def test_open_refreshes_after_refill_and_failed_notifications_can_retry(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    notify = tmp_path / "notify-send"
    notify.write_text("#!/bin/sh\nexit 1\n")
    notify.chmod(0o700)
    env["PATH"] = os.pathsep.join((str(tmp_path), env["PATH"]))
    script = textwrap.dedent("""
        import time
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor, _send_expiry_alert
        from agent_quota.quota import FIVE_HOURS, ResetCredit, Snapshot, Window
        from agent_quota.window import UsageWindow

        def wait_for_shutdown(*, cancel):
            cancel.wait(5)
            return Snapshot("agy", int(time.time()), ())

        app = QApplication([])
        window = UsageWindow()
        monitor = Monitor(window, fetchers={"agy": wait_for_shutdown})
        now = int(time.time())
        monitor.snapshots["agy"] = Snapshot("agy", now - 10, (
            Window("Gemini Models", FIVE_HOURS, 1, now - 2),
        ))
        monitor.attempted["agy"] = time.time() - 10
        try:
            monitor.refresh(only_old=True)
            assert "agy" in monitor.pending, "A refill since the last poll should refresh"
            assert not _send_expiry_alert(ResetCredit("a" * 64, now + 800))
        finally:
            monitor.shutdown()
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


def test_claude_refresh_updates_account_quota_without_a_status_line(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    env["PATH"] = os.pathsep.join((str(tmp_path), env["PATH"]))
    claude = tmp_path / "claude"
    claude.write_text(
        f"#!{sys.executable}\n"
        + textwrap.dedent("""\
            import json
            import os
            import sys

            if sys.argv[1:] == ["--version"]:
                print("2.1.300 (Claude Code)")
                sys.exit(0)
            assert sys.argv[-1] == "/usage"
            if os.getenv("SYNTHETIC_CLAUDE_FAILURE"):
                raise SystemExit(1)
            print(json.dumps({"type": "assistant", "usage_report": {
                "rate_limits": {"limits": [
                    {"kind": "session", "percent": 40, "resets_at": None},
                    {"kind": "weekly_all", "percent": 25,
                     "resets_at": "2030-01-01T15:00:00+00:00"},
                    {"kind": "weekly_scoped", "percent": 80, "resets_at": None},
                ]},
            }}))
            print(json.dumps({"type": "result", "subtype": "success",
                              "is_error": False, "num_turns": 0, "local_command": "usage"}))
        """)
    )
    claude.chmod(0o700)
    script = textwrap.dedent("""
        import os
        import time
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor
        from agent_quota.state import capture_claude
        from agent_quota.window import UsageWindow

        app = QApplication([])
        window = UsageWindow()
        monitor = Monitor(window)
        for provider in ("codex", "agy", "kiro", "copilot", "vibe"):
            monitor.fetchers.pop(provider)
        window.show()

        def refresh():
            window.refresh_requested.emit()
            deadline = time.monotonic() + 3
            while monitor.pending and time.monotonic() < deadline:
                app.processEvents()
                monitor.tick()
                time.sleep(0.01)
            assert not monitor.pending

        try:
            refresh()
            capture_claude(b'{"rate_limits":{"seven_day":{"used_percentage":3}}}', time.time())
            monitor.tick()
            windows = [row.quota for row in window.cards["claude"].rows]
            assert [(row.minutes, row.remaining, row.resets_at) for row in windows] == [
                (300, 60, None), (10080, 75, 1893510000),
            ]
            os.environ["SYNTHETIC_CLAUDE_FAILURE"] = "1"
            refresh()
            # The capture replaces only the weekly window; the five-hour reading stays.
            windows = [row.quota for row in window.cards["claude"].rows]
            assert [(row.minutes, row.remaining) for row in windows] == [
                (300, 60), (10080, 97),
            ]
        finally:
            monitor.shutdown()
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


def test_multiple_accounts_have_independent_cards_refresh_errors_and_caches(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from pathlib import Path
        from PySide6.QtWidgets import QApplication, QLabel
        from agent_quota.accounts import Account, defaults
        from agent_quota.app import Monitor
        from agent_quota.providers import ProviderError
        from agent_quota.quota import FIVE_HOURS, Snapshot, Window
        from agent_quota.state import read_snapshot
        from agent_quota.window import UsageWindow

        app = QApplication([])
        accounts = (*defaults(), Account("codex-two", "codex", "Work",
                                        config_dir=Path("/synthetic/codex-two")))
        window = UsageWindow(accounts=defaults())
        now = int(time.time())
        fail_second = False
        def first(*, cancel):
            return Snapshot("codex", now, (Window("", FIVE_HOURS, 80, now+1200),))
        def second(*, cancel):
            if fail_second:
                raise ProviderError("Synthetic second-account failure")
            return Snapshot("codex", now, (Window("", FIVE_HOURS, 12, now+1200),))
        monitor = Monitor(window, fetchers={"codex":first, "codex-two":second})
        window.show()
        def refresh():
            monitor.refresh()
            deadline = time.monotonic()+2
            while monitor.pending and time.monotonic()<deadline:
                app.processEvents()
                monitor.tick()
                time.sleep(.01)
            assert not monitor.pending
        try:
            assert "codex-two" not in monitor.fetchers
            monitor.set_accounts(accounts)
            assert "codex-two" in monitor.attempted, "New accounts should refresh immediately"
            deadline = time.monotonic()+2
            while "codex-two" in monitor.pending and time.monotonic()<deadline:
                app.processEvents()
                monitor.tick()
                time.sleep(.01)
            assert window.cards["codex-two"].rows[0].quota.remaining == 12
            refresh()
            assert window.cards["codex"].rows[0].quota.remaining == 80
            assert window.cards["codex-two"].rows[0].quota.remaining == 12
            assert "Work" in [label.text() for label in window.cards["codex-two"].findChildren(QLabel)]
            assert read_snapshot("codex", polled=True).windows[0].remaining == 80
            assert read_snapshot("codex", polled=True, account_id="codex-two").windows[0].remaining == 12
            fail_second = True
            refresh()
            assert window.cards["codex-two"].rows[0].quota.remaining == 12
            assert "codex-two" in monitor.errors and "codex" not in monitor.errors
            monitor.set_accounts(tuple(a for a in accounts if a.id != "codex-two"))
            assert "codex-two" not in window.cards
            assert read_snapshot("codex", polled=True, account_id="codex-two") is not None
        finally:
            monitor.shutdown()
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


def test_credit_based_providers_show_native_units_and_remaining_percentage(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from PySide6.QtWidgets import QApplication,QLabel
        from agent_quota.window import UsageWindow
        from agent_quota.quota import parse_kiro_usage,parse_copilot
        app=QApplication([])
        window=UsageWindow()
        now=int(time.time())
        kiro=parse_kiro_usage("Estimated Usage | resets on 2027-01-01\\nCredits (12.5 of 1000 covered in plan), 1.25%",now)
        window.cards["kiro"].display(kiro,"",now)
        texts=[w.text() for w in window.cards["kiro"].findChildren(QLabel)]
        assert "987.5 left" in texts,texts
        assert "5-hour" not in texts,texts
        copilot=parse_copilot({"quotaSnapshots":{"premium_interactions":{
            "entitlementRequests":200,"usedRequests":30,"remainingPercentage":84.9,
            "tokenBasedBilling":True,"resetDate":"2027-01-01T00:00:00Z"}}},now)
        window.cards["copilot"].display(copilot,"",now)
        texts=[w.text() for w in window.cards["copilot"].findChildren(QLabel)]
        assert "84.9% left" in texts,texts
        assert "Plan AI credits" in texts,texts
        assert not any("Quota unavailable" in text for text in texts),texts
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


def test_cards_are_grouped_by_provider_with_current_sign_in_first(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        from pathlib import Path
        from PySide6.QtWidgets import QApplication
        from agent_quota.accounts import Account, defaults
        from agent_quota.window import UsageWindow
        app = QApplication([])
        extra_agy = Account("agy-two", "agy", "Second", snapshot_file=Path("/q/agy.json"))
        extra_claude = Account("claude-two", "claude", "Second Claude", config_dir=Path("/q/claude"))
        extra_codex = Account("codex-two", "codex", "Work", config_dir=Path("/q/codex"))
        saved = (extra_agy, *defaults(), extra_codex, extra_claude)
        window = UsageWindow(accounts=saved)
        layout = window.cards_layout
        shown = [layout.itemAt(i).widget() for i in range(layout.count())]
        ids = {id(card): key for key, card in window.cards.items()}
        assert [ids[id(card)] for card in shown] == [
            "claude", "claude-two", "codex", "codex-two", "agy", "agy-two", "kiro",
            "copilot", "vibe",
        ], [ids[id(card)] for card in shown]
        from PySide6.QtWidgets import QPushButton
        for key in ("claude", "claude-two"):
            buttons = [b.text() for b in window.cards[key].findChildren(QPushButton)]
            assert buttons == ["Usage ↗"], buttons
        assert not window.cards["codex"].findChildren(QPushButton)
        assert window.columns == 2
        assert window.width() == 756
        positions = [layout.getItemPosition(i)[:2] for i in range(layout.count())]
        assert positions == [(0, 0), (0, 1), (1, 0), (1, 1), (2, 0), (2, 1), (3, 0), (3, 1), (4, 0)]
        window.set_accounts((defaults()[0],))
        window.refit()
        assert window.columns == 1
        assert window.width() == 398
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


def test_dynamic_quota_colors_transition_from_green_to_red_and_tint_cards(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from PySide6.QtWidgets import QApplication, QLabel, QProgressBar
        from agent_quota.quota import FIVE_HOURS, WEEK, Snapshot, Window
        from agent_quota.window import UsageWindow, quota_color

        app = QApplication([])
        full = quota_color(100)
        mid = quota_color(50)
        empty = quota_color(0)
        assert full.green() > full.red()
        assert mid.red() > 200 and mid.green() > 180
        assert empty.red() > empty.green()
        assert quota_color(150) == full
        assert quota_color(-10) == empty
        assert quota_color(75) != full and quota_color(75) != mid

        window = UsageWindow()
        now = int(time.time())
        fresh_card = window.cards["claude"]
        fresh_card.display(Snapshot("claude", now, (Window("", FIVE_HOURS, 95, now + 3600),)), "", now)
        urgent_card = window.cards["codex"]
        urgent_card.display(
            Snapshot(
                "codex",
                now,
                (Window("", FIVE_HOURS, 90, now + 3600), Window("", WEEK, 8, now + 86400)),
            ),
            "",
            now,
        )
        neutral_card = window.cards["copilot"]
        neutral_card.display(
            Snapshot("copilot", now, (), notices=("Premium requests: Unlimited",)),
            "",
            now,
        )

        assert fresh_card.styleSheet()
        assert urgent_card.styleSheet()
        assert fresh_card.styleSheet() != urgent_card.styleSheet()
        assert neutral_card.styleSheet() == ""

        bars = urgent_card.findChildren(QProgressBar)
        assert bars[0].color == quota_color(90)
        assert bars[1].color == quota_color(8)
        amounts = [w for w in urgent_card.findChildren(QLabel) if w.objectName() == "amount"]
        assert quota_color(90).name() in amounts[0].styleSheet()
        assert quota_color(8).name() in amounts[1].styleSheet()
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


def test_expiring_unused_quota_shows_card_badge_and_animates_tray_glow(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor, TrayGlow
        from agent_quota.quota import FIVE_HOURS, Snapshot, Window
        from agent_quota.window import UsageWindow, tray_icon

        class FakeTray:
            def __init__(self, icon):
                self.icons = [icon]
                self.tooltip = "Agent Quota"
            def setIcon(self, icon):
                self.icons.append(icon)
            def setToolTip(self, text):
                self.tooltip = text
            def toolTip(self):
                return self.tooltip

        app = QApplication([])
        calm = tray_icon()
        glowing = tray_icon(glow=1.0)
        assert calm.pixmap(48, 48).toImage() != glowing.pixmap(48, 48).toImage()

        window = UsageWindow()
        monitor = Monitor(window, fetchers={})
        tray = FakeTray(calm)
        glow = TrayGlow(tray, calm)
        monitor.expiring_changed.connect(glow.update)
        now = int(time.time())
        try:
            # Popup stays hidden; tray glow still activates on tick.
            monitor.snapshots["claude"] = Snapshot(
                "claude", now, (Window("", FIVE_HOURS, 65, now + 15 * 60),)
            )
            monitor.tick()
            assert glow.active is True
            assert glow.timer.isActive()
            assert "Use before reset" in tray.tooltip
            assert "Claude Code" in tray.tooltip
            before = len(tray.icons)
            glow._step()
            assert len(tray.icons) == before + 1

            # Card shows the expiring badge when rendered.
            monitor.render()
            badge = window.cards["claude"].expiring_badge
            assert not badge.isHidden()
            assert "Use before reset" in badge.text()

            # Clearing the expiring window stops the glow and restores base icon.
            monitor.snapshots["claude"] = Snapshot(
                "claude", now, (Window("", FIVE_HOURS, 65, now + 3 * 3600),)
            )
            monitor.tick()
            monitor.render()
            assert glow.active is False
            assert not glow.timer.isActive()
            assert tray.tooltip == "Agent Quota"
            assert badge.isHidden()
        finally:
            glow.stop()
            monitor.shutdown()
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


def test_quota_bars_mark_now_in_the_window(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from datetime import UTC, datetime
        from PySide6.QtGui import QColor
        from agent_quota.quota import FIVE_HOURS, WEEK, CreditBalance, Snapshot, Window
        from PySide6.QtWidgets import QApplication
        from agent_quota.window import QuotaBar, UsageWindow

        app = QApplication([])
        window = UsageWindow()
        now = int(datetime(2026, 12, 15, 21, 0, tzinfo=UTC).timestamp())
        card = window.cards["claude"]
        card.display(Snapshot("claude", now, (
            Window("", FIVE_HOURS, 35, now + 6_840),  # 3h 6m elapsed.
            Window("", WEEK, 66, now + 4 * 86_400 + 3_600),  # Day 3 of 7.
            Window("", FIVE_HOURS, 50, None),
        )), "", now)

        jan_utc = int(datetime(2027, 1, 1, 0, 0, tzinfo=UTC).timestamp())
        kiro = window.cards["kiro"]
        kiro.display(Snapshot("kiro", now, (), balances=(
            CreditBalance("Plan credits", 100, 1000, reset_date="2027-01-01"),
            CreditBalance("No reset", 10, 100),
        )), "", now)
        copilot = window.cards["copilot"]
        copilot.display(Snapshot("copilot", now, (), balances=(
            CreditBalance("Plan AI credits", 30, 200, remaining_percent=85.0, resets_at=jan_utc),
        )), "", now)
        vibe = window.cards["vibe"]
        vibe.display(Snapshot("vibe", now, (), balances=(
            CreditBalance("Monthly allowance", 10, 40, unit="USD", remaining_percent=75.0, resets_at=jan_utc),
        )), "", now)

        window.show()
        app.processEvents()
        session, week, unknown = (row.bar for row in card.rows)
        assert session.pace.label == "Now: 3h 6m of 5h", session.pace
        assert week.pace.label == "Now: day 3 of 7", week.pace
        assert unknown.pace is None and unknown.height() == QuotaBar.GROOVE
        assert session.height() > QuotaBar.GROOVE

        image = session.grab().toImage()
        marker = round(6_840 / 18_000 * session.width())
        assert image.pixelColor(marker, 6) == QColor("#edf0fa")
        assert image.pixelColor(marker + 8, 6) != QColor("#edf0fa")

        # Monthly balance providers (Kiro, Copilot, Vibe) also draw a Now marker.
        kiro_bar, kiro_unpaced = (row.bar for row in kiro.rows)
        copilot_bar = copilot.rows[0].bar
        vibe_bar = vibe.rows[0].bar
        assert kiro_bar.pace is not None and kiro_bar.pace.label.startswith("Now: day ")
        assert kiro_bar.pace.label.endswith(" of 31"), kiro_bar.pace
        assert kiro_bar.height() > QuotaBar.GROOVE
        assert kiro_unpaced.pace is None and kiro_unpaced.height() == QuotaBar.GROOVE
        assert copilot_bar.pace.label == "Now: day 15 of 31", copilot_bar.pace
        assert vibe_bar.pace.label == "Now: day 15 of 31", vibe_bar.pace
        for bar in (kiro_bar, copilot_bar, vibe_bar):
            bar_image = bar.grab().toImage()
            x = round((1.0 - bar.pace.elapsed) * bar.width())
            assert bar_image.pixelColor(x, 6) == QColor("#edf0fa")

        # The elapsed time sits on the existing text line, not under the bar.
        assert "day 15 of 31" in vibe.rows[0].timer.text(), vibe.rows[0].timer.text()
        assert "3h 6m of 5h" in card.rows[0].timer.text(), card.rows[0].timer.text()
        assert session.height() == QuotaBar.GROOVE + 2 * QuotaBar.OVERHANG

        # The marker disappears once the window or monthly period has reset.
        card.tick(now + 7_000)
        assert session.pace is None and week.pace is not None
        copilot.tick(jan_utc)
        vibe.tick(jan_utc)
        kiro.tick(int(datetime(2027, 1, 2, 12, 0, tzinfo=UTC).timestamp()))
        assert copilot_bar.pace is None
        assert vibe_bar.pace is None
        assert kiro_bar.pace is None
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
