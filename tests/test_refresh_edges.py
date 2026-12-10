import os
import subprocess
import sys
import textwrap


def run_qt_check(tmp_path, script):
    env = os.environ.copy()
    env.pop("LD_LIBRARY_PATH", None)
    env.update(
        QT_QPA_PLATFORM="offscreen",
        XDG_STATE_HOME=str(tmp_path / "state"),
        XDG_CONFIG_HOME=str(tmp_path / "config"),
    )
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_post_login_refresh_waits_for_inflight_failure_then_reads_again(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import time
        from concurrent.futures import Future
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor
        from agent_quota.window import UsageWindow
        from agent_quota.providers import ProviderError
        from agent_quota.quota import FIVE_HOURS,Snapshot,Window
        app=QApplication([])
        def authenticated(*,cancel):
            return Snapshot("codex",time.time(),(Window("",FIVE_HOURS,70,None),))
        window=UsageWindow()
        monitor=Monitor(window,fetchers={"codex":authenticated})
        earlier=Future()
        monitor.pending["codex"]=earlier
        try:
            monitor.after_login("codex")
            assert monitor.pending["codex"] is earlier
            earlier.set_exception(ProviderError("Synthetic sign-in required"))
            deadline=time.monotonic()+2
            while time.monotonic()<deadline:
                monitor.tick()
                app.processEvents()
                if monitor.snapshots["codex"] is not None:break
                time.sleep(.01)
            assert monitor.snapshots["codex"].windows[0].remaining == 70
            assert "codex" not in monitor.errors
        finally:monitor.shutdown()
    """,
    )


def test_file_codex_accounts_get_fresh_account_scoped_expiry_alerts(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import json,time
        from dataclasses import asdict
        from pathlib import Path
        from threading import Event
        import agent_quota.app as module
        from agent_quota.accounts import Account
        from agent_quota.quota import Snapshot,ResetCredit
        from agent_quota.state import state_dir
        now=int(time.time())
        source=state_dir().parent
        source.mkdir(parents=True,exist_ok=True)
        snapshot=Snapshot("codex",now,(),1,(ResetCredit("a"*64,now+100),))
        events=[]
        module._send_expiry_alert=lambda credit,label: events.append(label) or True
        for key,label in (("one","One"),("two","Two")):
            path=source/(key+".json")
            path.write_text(json.dumps(asdict(snapshot)))
            account=Account("codex-"+key,"codex",label,snapshot_file=path)
            module._account_snapshot(account,cancel=Event())
            module._account_snapshot(account,cancel=Event())
        assert events == ["One","Two"]
        stale=Snapshot("codex",now-1000,(),1,(ResetCredit("b"*64,now+100),))
        path.write_text(json.dumps(asdict(stale)))
        module._account_snapshot(account,cancel=Event())
        assert events == ["One","Two"]
    """,
    )


def test_newer_claude_capture_replaces_a_polled_window_after_its_refill(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import time
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor
        from agent_quota.window import UsageWindow
        from agent_quota.quota import FIVE_HOURS,WEEK,Snapshot,Window
        app=QApplication([])
        window=UsageWindow()
        monitor=Monitor(window,fetchers={})
        now=int(time.time())
        monitor.snapshots["claude"]=Snapshot("claude",now-10,(
            Window("",FIVE_HOURS,30,now-1),Window("",WEEK,75,now+3600)))
        try:
            monitor.claude_capture=Snapshot("claude",now-5,(Window("",WEEK,95,now+3600),))
            monitor.render()
            assert window.cards["claude"].rows[0].quota.remaining == 30
            monitor.claude_capture=Snapshot("claude",now-5,(Window("",FIVE_HOURS,90,now+18000),))
            monitor.render()
            assert window.cards["claude"].rows[0].quota.remaining == 90
        finally:monitor.shutdown()
    """,
    )


def test_account_dialog_keeps_main_window_when_tray_is_unavailable(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import os,traceback
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QApplication
        import agent_quota.app as module
        from agent_quota.window import UsageWindow
        from agent_quota.account_dialog import AccountsDialog
        app=QApplication([])
        real_monitor=module.Monitor
        module.Monitor=lambda window:real_monitor(window,fetchers={})
        module.QSystemTrayIcon.isSystemTrayAvailable=staticmethod(lambda:False)
        failures=[]
        def check():
            try:
                window=next(w for w in app.topLevelWidgets() if isinstance(w,UsageWindow))
                window.manage_accounts_requested.emit()
                assert window.isVisible(), "Account manager hid the only main window"
                dialog=next(w for w in app.topLevelWidgets() if isinstance(w,AccountsDialog))
                dialog.close()
                assert window.isVisible()
            except Exception:failures.append(traceback.format_exc())
            finally:app.quit()
        QTimer.singleShot(100,check)
        assert module._run_instance(app,"quota-no-tray-test-"+str(os.getpid()),background=False)==0
        assert not failures, failures
    """,
    )


def test_credit_resets_and_stale_unlimited_reports_remain_visible(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import time
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import _crossed_refill
        from agent_quota.window import UsageWindow
        from agent_quota.quota import CreditBalance,Snapshot
        now=int(time.time())
        balance=CreditBalance("Plan",1,100,resets_at=now-1)
        snapshot=Snapshot("copilot",now-10,(),balances=(balance,))
        assert _crossed_refill(snapshot,now-30,now)
        app=QApplication([])
        window=UsageWindow()
        card=window.cards["copilot"]
        card.display(Snapshot("copilot",now-1000,(),notices=("Premium requests: Unlimited",)),"",now)
        assert "Stale" in card.status.text(),card.status.text()
        card.display(Snapshot("copilot",now,(),balances=(CreditBalance("Plan",0,1e308),)),"",now)
        assert card.rows
    """,
    )


def test_removed_account_stops_its_running_operation(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import time
        from threading import Event
        from pathlib import Path
        from PySide6.QtWidgets import QApplication
        from agent_quota.accounts import Account, defaults
        from agent_quota.app import Monitor
        from agent_quota.quota import FIVE_HOURS, Snapshot, Window
        from agent_quota.window import UsageWindow
        app = QApplication([])
        extra = Account("codex-two", "codex", "Work", config_dir=Path("/synthetic/two"))
        accounts = (*defaults(), extra)
        started, seen = Event(), {}
        def second(*, cancel):
            started.set()
            seen["second"] = cancel
            cancel.wait(5)
            return Snapshot("codex", time.time(), (Window("", FIVE_HOURS, 9, None),))
        def first(*, cancel):
            seen["first"] = cancel
            return Snapshot("codex", time.time(), (Window("", FIVE_HOURS, 70, None),))
        window = UsageWindow(accounts=accounts)
        monitor = Monitor(window, fetchers={"codex": first, "codex-two": second})
        try:
            monitor.refresh()
            assert started.wait(2)
            monitor.set_accounts(defaults())
            assert seen["second"].is_set(), "removed account's operation must stop"
            assert not seen["first"].is_set()
            assert not monitor.cancel.is_set()
        finally:
            monitor.shutdown()
    """,
    )


def test_result_superseded_by_a_sign_in_is_not_published(tmp_path):
    run_qt_check(
        tmp_path,
        """
        import time
        from threading import Event
        from PySide6.QtWidgets import QApplication
        from agent_quota.app import Monitor
        from agent_quota.quota import FIVE_HOURS, Snapshot, Window
        from agent_quota.providers import ProviderError
        from agent_quota.state import read_snapshot
        from agent_quota.window import UsageWindow
        app = QApplication([])
        release, calls = Event(), []
        def fetch(*, cancel):
            calls.append(cancel)
            if len(calls) == 1:  # reads the previous sign-in
                release.wait(5)
                return Snapshot("codex", time.time(), (Window("", FIVE_HOURS, 11, None),))
            raise ProviderError("Synthetic first refresh failure")
        window = UsageWindow()
        monitor = Monitor(window, fetchers={"codex": fetch})
        try:
            monitor.refresh()
            deadline = time.monotonic() + 2
            while not calls and time.monotonic() < deadline:
                time.sleep(.01)
            monitor.after_login("codex")
            assert calls[0].is_set(), "the earlier read loses its notifications"
            release.set()
            deadline = time.monotonic() + 2
            while (len(calls) < 2 or monitor.pending) and time.monotonic() < deadline:
                monitor.tick()
                app.processEvents()
                time.sleep(.01)
            assert len(calls) == 2, "the queued recheck still runs"
            assert monitor.snapshots["codex"] is None
            assert read_snapshot("codex", polled=True) is None
            assert monitor.errors["codex"] == "Synthetic first refresh failure"
        finally:
            monitor.shutdown()
    """,
    )
