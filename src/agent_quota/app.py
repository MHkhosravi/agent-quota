import fcntl
import os
import shutil
import subprocess
import time
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress
from dataclasses import replace
from functools import partial
from hashlib import sha256
from threading import Event

from PySide6.QtCore import QObject, QRect, QTimer
from PySide6.QtNetwork import QLocalServer, QLocalSocket
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox, QSystemTrayIcon

from .account_dialog import AccountsDialog
from .accounts import Account, load_accounts
from .desktop import autostart_enabled, installed_executable, set_autostart
from .providers import (
    ProviderError,
    fetch_agy,
    fetch_claude,
    fetch_codex,
    fetch_copilot,
    fetch_kiro,
    fetch_vibe,
)
from .quota import (
    ResetCredit,
    Snapshot,
    local_expiry,
    parse_agy,
    parse_claude_usage,
    parse_codex,
    parse_copilot,
    parse_kiro_usage,
    parse_vibe,
)
from .state import (
    notify_expiring,
    read_snapshot,
    read_snapshot_file,
    state_dir,
    store_snapshot,
)
from .window import UsageWindow, tray_icon

REFRESH_MILLISECONDS = 300_000
POPUP_REFRESH_SECONDS = 60


def _claude_snapshot(*, cancel: Event, account: Account | None = None) -> Snapshot:
    report = fetch_claude(
        cancel=cancel, config_dir=account.config_dir if account else None
    )
    snapshot = parse_claude_usage(report, time.time())
    if not snapshot.windows:
        raise ProviderError("Claude Code returned no plan quota")
    return snapshot


def _codex_snapshot(*, cancel: Event, account: Account | None = None) -> Snapshot:
    result = fetch_codex(
        cancel=cancel, config_dir=account.config_dir if account else None
    )
    now = int(time.time())
    snapshot = parse_codex(result, now)
    _notify_snapshot(snapshot, cancel=cancel, account=account)
    return snapshot


def _notify_snapshot(
    snapshot: Snapshot, *, cancel: Event, account: Account | None = None
) -> None:
    if not cancel.is_set():
        with suppress(OSError):
            notify_expiring(
                snapshot,
                int(time.time()),
                lambda credit: (
                    not cancel.is_set()
                    and _send_expiry_alert(credit, account.label if account else "")
                ),
                account_id=account.cache_id if account else None,
            )


def _agy_snapshot(*, cancel: Event) -> Snapshot:
    payload = fetch_agy(cancel=cancel)
    return parse_agy(payload, int(time.time()))


def _account_snapshot(account: Account, *, cancel: Event) -> Snapshot:
    if account.snapshot_file is not None:
        snapshot = read_snapshot_file(account.snapshot_file, account.provider)
        if snapshot is None:
            raise ProviderError("Waiting for a valid quota file")
        _notify_snapshot(snapshot, cancel=cancel, account=account)
        return snapshot
    if account.provider == "codex":
        return _codex_snapshot(cancel=cancel, account=account)
    if account.provider == "claude":
        return _claude_snapshot(cancel=cancel, account=account)
    if account.provider == "kiro":
        return parse_kiro_usage(fetch_kiro(cancel=cancel), time.time())
    if account.provider == "copilot":
        return parse_copilot(fetch_copilot(cancel=cancel), time.time())
    if account.provider == "vibe":
        return parse_vibe(fetch_vibe(cancel=cancel), time.time())
    if account.provider != "agy":
        raise ProviderError("Unknown provider")
    return _agy_snapshot(cancel=cancel)


def _send_expiry_alert(credit: ResetCredit, account_label: str = "") -> bool:
    executable = shutil.which("notify-send")
    if credit.expires_at is None or not executable:
        return False
    when = local_expiry(credit.expires_at, int(time.time()))
    try:
        result = subprocess.run(
            [
                executable,
                "--app-name=Agent Quota",
                "--icon=utilities-system-monitor",
                "Codex reset expires soon",
                (
                    f"{account_label + ': ' if account_label else ''}"
                    f"One of your available resets expires {when}."
                ),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def _crossed_refill(snapshot: Snapshot | None, previous: float, now: float) -> bool:
    if snapshot is None:
        return False
    timestamps = [window.resets_at for window in snapshot.windows]
    timestamps.extend(balance.resets_at for balance in snapshot.balances)
    timestamps.extend(credit.expires_at for credit in snapshot.credits)
    return any(stamp is not None and previous < stamp <= now for stamp in timestamps)


def _with_claude_capture(
    snapshot: Snapshot | None, capture: Snapshot, problem: str, now: int
) -> Snapshot | None:
    """Fill missing, stale or failed Claude windows from a newer status-line capture.

    Each window keeps its own observation time, so a retained polled reading does not
    look as fresh as the capture.
    """
    if snapshot is None:
        return capture
    if capture.observed_at <= snapshot.observed_at:
        return None
    captured = {window.minutes: window for window in capture.windows}
    windows: list = []
    used = False
    for window in snapshot.windows:
        newer = captured.pop(window.minutes, None)
        if newer is not None and (
            problem or snapshot.is_stale(now) or snapshot.is_stale(now, window)
        ):
            windows.append(replace(newer, observed_at=capture.observed_at))
            used = True
        else:
            windows.append(replace(window, observed_at=snapshot.observed_at))
    if captured and (problem or snapshot.is_stale(now)):
        windows.extend(
            replace(window, observed_at=capture.observed_at)
            for window in captured.values()
        )
        used = True
    if not used:
        return None
    return replace(
        snapshot,
        observed_at=capture.observed_at,
        windows=tuple(windows),
        notices=(),
    )


class Monitor(QObject):
    def __init__(
        self,
        window: UsageWindow,
        *,
        fetchers: dict[str, Callable[..., Snapshot]] | None = None,
    ):
        super().__init__()
        self.window = window
        self.accounts = window.accounts.copy()
        # Injected fetchers (tests) are kept so a removed account can be added back.
        self.custom_fetchers = dict(fetchers) if fetchers is not None else None
        self.fetchers = (
            {key: fetch for key, fetch in fetchers.items() if key in self.accounts}
            if fetchers is not None
            else {
                key: partial(_account_snapshot, account)
                for key, account in self.accounts.items()
            }
        )
        self.snapshots = {
            key: read_snapshot(
                account.provider, polled=True, account_id=account.cache_id
            )
            for key, account in self.accounts.items()
        }
        self.errors: dict[str, str] = {}
        self.attempted: dict[str, float] = {}
        self.pending: dict[str, Future[Snapshot]] = {}
        self.recheck: set[str] = set()
        # Results from an operation started before a newer sign-in are discarded.
        self.superseded: set[str] = set()
        # One event per in-flight operation, so removing an account or finishing a
        # sign-in stops that operation's notifications without affecting the others.
        self.operations: dict[str, Event] = {}
        self.cancel = Event()
        self.pool = ThreadPoolExecutor(max_workers=3, thread_name_prefix="agent-quota")
        self.claude_file = state_dir() / "claude.json"
        self.claude_mtime: int | None = None
        self.claude_capture: Snapshot | None = None
        window.refresh_requested.connect(self.refresh)

        self.live_timer = QTimer(self)
        self.live_timer.timeout.connect(self.tick)
        self.live_timer.start(500)
        self.poll_timer = QTimer(self)
        self.poll_timer.timeout.connect(self.refresh)
        self.poll_timer.start(REFRESH_MILLISECONDS)

    def set_accounts(self, accounts: tuple[Account, ...]) -> None:
        current = {account.id: account for account in accounts}
        for key in tuple(self.pending):
            if key not in current:
                self.pending.pop(key).cancel()
                if (operation := self.operations.pop(key, None)) is not None:
                    operation.set()
        self.accounts = current
        self.recheck.intersection_update(current)
        self.superseded.intersection_update(current)
        if self.custom_fetchers is None:
            self.fetchers = {
                key: partial(_account_snapshot, account)
                for key, account in current.items()
            }
        else:
            self.fetchers = {
                key: fetch
                for key, fetch in self.custom_fetchers.items()
                if key in current
            }
        self.snapshots = {
            key: self.snapshots.get(key)
            or read_snapshot(account.provider, polled=True, account_id=account.cache_id)
            for key, account in current.items()
        }
        self.errors = {
            key: error for key, error in self.errors.items() if key in current
        }
        self.attempted = {
            key: stamp for key, stamp in self.attempted.items() if key in current
        }
        self.window.set_accounts(accounts)
        self.render()
        self.refresh(only_old=True)

    def refresh(self, *, only_old: bool = False) -> None:
        scheduled = time.time()
        for provider in self.fetchers:
            previous = self.attempted.get(provider)
            if provider in self.pending or (
                only_old
                and previous is not None
                and 0 <= scheduled - previous < POPUP_REFRESH_SECONDS
                and not _crossed_refill(self.snapshots[provider], previous, scheduled)
            ):
                continue
            self.attempted[provider] = scheduled
            self._submit(provider)
        self.tick()

    def _submit(self, account_id: str) -> None:
        operation = Event()
        if self.cancel.is_set():
            operation.set()
        self.operations[account_id] = operation
        self.pending[account_id] = self.pool.submit(
            self.fetchers[account_id], cancel=operation
        )

    def after_login(self, account_id: str) -> None:
        if account_id not in self.fetchers:
            return
        if account_id in self.pending:
            # The running read may belong to the previous sign-in.
            if (operation := self.operations.get(account_id)) is not None:
                operation.set()
            self.superseded.add(account_id)
            self.recheck.add(account_id)
        else:
            self.attempted[account_id] = time.time()
            self._submit(account_id)
        self.tick()

    def _read_claude(self) -> None:
        try:
            mtime = self.claude_file.stat().st_mtime_ns
        except OSError:
            return
        if mtime != self.claude_mtime:
            self.claude_mtime = mtime
            if snapshot := read_snapshot("claude"):
                self.claude_capture = snapshot

    def _collect(self) -> None:
        for provider, future in tuple(self.pending.items()):
            if not future.done():
                continue
            del self.pending[provider]
            self.operations.pop(provider, None)
            if provider in self.superseded:
                self.superseded.discard(provider)
            else:
                self._publish(provider, future)
            if provider in self.recheck and not self.cancel.is_set():
                self.recheck.discard(provider)
                self.attempted[provider] = time.time()
                self._submit(provider)

    def _publish(self, provider: str, future: Future[Snapshot]) -> None:
        try:
            snapshot = future.result()
            if snapshot.provider != self.accounts[provider].provider:
                raise ProviderError("Quota response belongs to a different provider")
            if (
                not snapshot.windows
                and not snapshot.balances
                and not snapshot.notices
                and snapshot.reset_count is None
            ):
                raise ProviderError("Quota unavailable")
            self.snapshots[provider] = snapshot
            self.errors.pop(provider, None)
            try:
                store_snapshot(
                    snapshot,
                    polled=True,
                    account_id=self.accounts[provider].cache_id,
                )
            except OSError:
                self.errors[provider] = "Could not save quota locally"
        except ProviderError as exc:
            self.errors[provider] = str(exc)
        except (OSError, ValueError, RecursionError):
            self.errors[provider] = "Quota refresh failed"

    def render(self) -> None:
        now = int(time.time())
        for provider, card in self.window.cards.items():
            snapshot = self.snapshots[provider]
            problem = self.errors.get(provider, "")
            if (
                provider == "claude"
                and (capture := self.claude_capture) is not None
                and (merged := _with_claude_capture(snapshot, capture, problem, now))
                is not None
            ):
                snapshot = merged
                if not capture.is_stale(now):
                    problem = ""
            card.display(snapshot, problem, now)

    def tick(self) -> None:
        self._read_claude()
        self._collect()
        if self.window.isVisible():
            self.render()

    def shutdown(self) -> None:
        self.live_timer.stop()
        self.poll_timer.stop()
        self.cancel.set()
        for operation in self.operations.values():
            operation.set()
        self.pool.shutdown(wait=True, cancel_futures=True)


def _activate_existing(name: str) -> int:
    for _ in range(10):
        socket = QLocalSocket()
        socket.connectToServer(name)
        if socket.waitForConnected(100):
            socket.disconnectFromServer()
            return 0
        time.sleep(0.06)
    return 1


def _run_instance(app: QApplication, name: str, *, background: bool) -> int:
    server = QLocalServer()
    server.setSocketOptions(QLocalServer.SocketOption.UserAccessOption)
    QLocalServer.removeServer(name)
    if not server.listen(name):
        return 1

    has_tray = QSystemTrayIcon.isSystemTrayAvailable()
    app.setQuitOnLastWindowClosed(not has_tray)
    try:
        accounts = load_accounts()
    except (OSError, ValueError):
        QMessageBox.warning(
            None,
            "Agent Quota",
            "Could not read account settings. The settings file was left unchanged.",
        )
        return 1
    window = UsageWindow(popup=has_tray, accounts=accounts)
    monitor = Monitor(window)
    account_dialog = AccountsDialog(accounts)
    account_dialog.accounts_changed.connect(monitor.set_accounts)
    account_dialog.login_succeeded.connect(monitor.after_login)
    app.aboutToQuit.connect(account_dialog.cancel_login)
    icon = tray_icon()
    window.setWindowIcon(icon)
    tray = QSystemTrayIcon(icon)
    tray.setToolTip("Agent Quota")

    def reveal() -> None:
        monitor.refresh(only_old=True)
        monitor.render()
        window.reveal(tray.geometry() if has_tray else QRect())

    def new_connections() -> None:
        while server.hasPendingConnections():
            if socket := server.nextPendingConnection():
                socket.disconnectFromServer()
                socket.deleteLater()
        reveal()

    server.newConnection.connect(new_connections)
    menu = QMenu()
    menu.addAction("Open Agent Quota", reveal)
    menu.addAction("Refresh", monitor.refresh)

    def manage_accounts() -> None:
        if has_tray:
            window.hide()
        account_dialog.show()
        account_dialog.raise_()
        account_dialog.activateWindow()

    window.manage_accounts_requested.connect(manage_accounts)
    menu.addAction("Manage accounts", manage_accounts)
    startup = menu.addAction("Start at login")
    startup.setCheckable(True)
    startup.setChecked(autostart_enabled())

    def toggle_startup(enabled: bool) -> None:
        try:
            set_autostart(enabled, installed_executable())
        except OSError:
            startup.setChecked(autostart_enabled())
            QMessageBox.warning(
                window, "Agent Quota", "Could not update the login setting."
            )

    startup.triggered.connect(toggle_startup)
    menu.addSeparator()
    menu.addAction("Quit", app.quit)
    tray.setContextMenu(menu)

    def tray_activated(reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (
            QSystemTrayIcon.ActivationReason.Trigger,
            QSystemTrayIcon.ActivationReason.DoubleClick,
        ):
            reveal()

    tray.activated.connect(tray_activated)
    tray.show()
    QTimer.singleShot(0, monitor.refresh if background and has_tray else reveal)
    try:
        return app.exec()
    finally:
        tray.hide()
        server.close()
        monitor.shutdown()


def run(*, background: bool = False) -> int:
    app = QApplication([])
    app.setApplicationName("Agent Quota")
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = sha256(os.fsencode(directory.resolve())).hexdigest()[:16]
    name = f"agent-quota-{os.getuid()}-{digest}"
    with (directory / "instance.lock").open("a") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return 0 if background else _activate_existing(name)
        return _run_instance(app, name, background=background)
