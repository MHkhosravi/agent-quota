"""Speed and movement: early Antigravity results, animated bars, live checking."""

import os
import stat
import subprocess
import sys
import textwrap
import time

from agent_quota.providers import fetch_agy


def test_agy_result_is_used_before_the_program_exits(tmp_path):
    agy = tmp_path / "agy"
    agy.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        'sys.stdout.write(\'{"status": "SUCCESS", \'); sys.stdout.flush()\n'
        "time.sleep(0.2)\n"
        'print(\'"response": "usage", "num_turns": 0}\', flush=True)\n'
        "time.sleep(30)\n"
    )
    agy.chmod(agy.stat().st_mode | stat.S_IXUSR)
    started = time.monotonic()
    assert fetch_agy(binary=str(agy))["response"] == "usage"
    assert time.monotonic() - started < 5


def test_popup_moves_and_shows_each_result_as_it_arrives(tmp_path):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(QT_QPA_PLATFORM="offscreen", XDG_STATE_HOME=str(tmp_path))
    script = textwrap.dedent("""
        import time
        from threading import Event
        from PySide6.QtCore import QRect
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor
        from agent_quota.quota import FIVE_HOURS, Snapshot, Window
        from agent_quota.window import UsageWindow

        app = QApplication([])
        window = UsageWindow(popup=True)
        release = Event()
        left = {"codex": 80}

        def quota(provider):
            value = left.get(provider, 50)
            return Snapshot(
                provider, int(time.time()), (Window("", FIVE_HOURS, value, None),)
            )

        def slow(*, cancel):
            release.wait(5)
            return quota("claude")

        monitor = Monitor(window, fetchers={
            "claude": slow, "codex": lambda *, cancel: quota("codex")
        })
        monitor.live_timer.stop()  # Results must not depend on the periodic tick.

        def until(done, seconds=3):
            end = time.monotonic() + seconds
            while not done() and time.monotonic() < end:
                app.processEvents()
                time.sleep(0.005)
            assert done()

        window.reveal(QRect())
        monitor.refresh()
        until(lambda: monitor.snapshots["codex"] is not None)
        assert window.checking == {"claude"}, window.checking
        assert window.updated.text().startswith("Checking"), window.updated.text()
        assert window.sweep_timer.isActive()

        # A changed value slides from the old one; the real value is set at once.
        left["codex"] = 20
        monitor.refresh()
        until(lambda: monitor.snapshots["codex"].windows[0].remaining == 20)
        bar = window.cards["codex"].rows[0].bar
        assert bar.value() == 200 and bar.shown > 200, bar.shown
        until(lambda: bar.shown == 200)

        # Nothing keeps moving once every account has answered.
        release.set()
        until(lambda: not monitor.pending and not window.checking)
        assert not window.sweep_timer.isActive()
        assert all(r.bar.sweep is None for c in window.cards.values() for r in c.rows)
        assert window.updated.text().startswith("Updated"), window.updated.text()

        # Reopening fills the bars again, and a hidden popup stays idle.
        window.hide()
        window.reveal(QRect())
        assert window.cards["codex"].rows[0].bar.shown < 200
        window.hide()
        monitor.refresh()
        assert not window.sweep_timer.isActive()
        monitor.shutdown()
    """)
    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        text=True,
        capture_output=True,
        timeout=20,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
