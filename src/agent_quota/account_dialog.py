import os
import signal
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QProcess, QProcessEnvironment, QTimer, Signal
from PySide6.QtGui import QCloseEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
)

from .accounts import (
    TITLES,
    Account,
    defaults,
    new_claude_account,
    new_codex_account,
    new_file_account,
    save_accounts,
)
from .desktop import claude_setup, installed_executable
from .providers import ProviderError, claude_command, codex_command
from .window import STYLESHEET, button, label


class AccountsDialog(QDialog):
    accounts_changed = Signal(object)
    login_succeeded = Signal(str)

    def __init__(self, accounts: tuple[Account, ...]):
        super().__init__()
        self.accounts = accounts
        self.setObjectName("accountManager")
        self.setWindowTitle("Agent Quota accounts")
        self.setMinimumSize(480, 350)
        self.resize(540, 500)
        self.setStyleSheet(
            STYLESHEET
            + "QDialog#accountManager { background: #12151e; }"
            + "QListWidget, QPlainTextEdit { background: #1b202c; border: 1px solid #343a4b; }"
            + "QListWidget::item:selected { background: #403458; }"
        )
        panel = QVBoxLayout(self)
        self.intro = label(
            "Add a separate Codex or Claude Code sign-in, or connect a quota file "
            "collected under another account. Current sign-ins follow the active "
            "account in each CLI."
        )
        self.intro.setWordWrap(True)
        panel.addWidget(self.intro)
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._selection_changed)
        panel.addWidget(self.list)
        actions = QHBoxLayout()
        self.edit_buttons: list[QPushButton] = []
        for text, callback in (
            ("Add Codex", self._add_codex),
            ("Add Claude", self._add_claude),
            ("Add quota file", self._add_file),
            ("Rename", self._rename),
            ("Remove", self.remove_selected),
        ):
            action = button(text, callback)
            self.edit_buttons.append(action)
            actions.addWidget(action)
        panel.addLayout(actions)
        restore = QHBoxLayout()
        self.restore_button = button("Restore current sign-ins", self.restore_defaults)
        restore.addWidget(self.restore_button)
        self.setup_button = button("Copy Claude setup", self._copy_claude_setup)
        self.setup_button.setToolTip(
            "Copy the optional status-line settings for ~/.claude/settings.json"
        )
        restore.addWidget(self.setup_button)
        restore.addStretch()
        panel.addLayout(restore)
        self.details = label("", "meta")
        self.details.setWordWrap(True)
        panel.addWidget(self.details)
        self.status = label("", "meta")
        self.status.setWordWrap(True)
        panel.addWidget(self.status)
        self.output = QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(60)
        self.output.setMaximumHeight(130)
        self.output.hide()
        panel.addWidget(self.output)
        bottom = QHBoxLayout()
        self.login_button = button("Sign in to selected account", self.sign_in)
        bottom.addWidget(self.login_button)
        bottom.addStretch()
        bottom.addWidget(button("Close", self.close))
        panel.addLayout(bottom)
        self.process = QProcess(self)
        self.login_account_id: str | None = None
        self.login_provider_title = "account"
        self.process.setUnixProcessParameters(QProcess.UnixProcessFlag.CreateNewSession)
        self.process.setProcessChannelMode(QProcess.ProcessChannelMode.MergedChannels)
        self.process.readyReadStandardOutput.connect(self._login_output)
        self.process.finished.connect(self._login_finished)
        self.process.errorOccurred.connect(self._login_error)
        self.rejected.connect(self.cancel_login)
        self._populate()

    def _copy_claude_setup(self) -> None:
        QApplication.clipboard().setText(claude_setup(installed_executable()))
        self.setup_button.setText("Copied")
        QTimer.singleShot(1400, lambda: self.setup_button.setText("Copy Claude setup"))

    def _selected(self) -> Account | None:
        index = self.list.currentRow()
        return self.accounts[index] if 0 <= index < len(self.accounts) else None

    def _populate(self, selected: str | None = None) -> None:
        self.list.clear()
        for account in self.accounts:
            self.list.addItem(f"{account.title} · {account.label}")
        row = next(
            (i for i, account in enumerate(self.accounts) if account.id == selected), 0
        )
        self.list.setCurrentRow(row if self.accounts else -1)
        self._selection_changed()

    def _selection_changed(self, *_: object) -> None:
        account = self._selected()
        busy = self.process.state() != QProcess.ProcessState.NotRunning
        self.login_button.setEnabled(bool(account and account.config_dir) and not busy)
        if account is not None and account.config_dir is not None:
            self.login_button.setText(f"Sign in to selected {account.title} account")
        else:
            self.login_button.setText("Sign in to selected account")
        for action in self.edit_buttons:
            action.setEnabled(not busy)
        self.restore_button.setEnabled(
            not busy
            and any(
                account.id not in {item.id for item in self.accounts}
                for account in defaults()
            )
        )
        if account is None:
            self.details.setText("No accounts are being monitored.")
        elif account.snapshot_file is not None:
            self.details.setText(
                f"Quota file: {account.snapshot_file}\n"
                "The collector must run under this account's own CLI sign-in. "
                "File readings retain their original update time."
            )
        elif account.config_dir is not None:
            if account.provider == "claude":
                self.details.setText(
                    "Separate Claude Code sign-in. Choose the intended Claude account "
                    "in your browser."
                )
            else:
                self.details.setText(
                    "Separate Codex sign-in. Choose the intended ChatGPT account "
                    "in your browser."
                )
        else:
            self.details.setText(
                "Uses this CLI's current sign-in. Switching that CLI's account changes this card."
            )

    def _save(self, accounts: tuple[Account, ...], selected: str | None = None) -> bool:
        try:
            save_accounts(accounts)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "Could not update accounts", str(exc))
            return False
        self.accounts = accounts
        self._populate(selected)
        self.accounts_changed.emit(accounts)
        return True

    def add_account(self, account: Account) -> None:
        self._save((*self.accounts, account), account.id)

    def _add_codex(self) -> None:
        name, accepted = QInputDialog.getText(
            self, "Add Codex account", "Account name:"
        )
        if accepted and name.strip():
            try:
                self.add_account(new_codex_account(name))
            except ValueError as exc:
                QMessageBox.warning(self, "Could not add account", str(exc))

    def _add_claude(self) -> None:
        name, accepted = QInputDialog.getText(
            self, "Add Claude Code account", "Account name:"
        )
        if accepted and name.strip():
            try:
                self.add_account(new_claude_account(name))
            except ValueError as exc:
                QMessageBox.warning(self, "Could not add account", str(exc))

    def _add_file(self) -> None:
        titles = list(TITLES.values())
        title, accepted = QInputDialog.getItem(
            self, "Connect quota file", "Coding agent:", titles, 2, False
        )
        if not accepted:
            return
        provider = next(key for key, value in TITLES.items() if value == title)
        if provider == "agy":
            QMessageBox.information(
                self,
                "Antigravity account connection",
                "Antigravity shares its active sign-in across this Ubuntu user's app and CLI. "
                "For an independent live account, run the quota collector under a separate "
                "Linux user or computer, then select its exported JSON file here.",
            )
        path, _ = QFileDialog.getOpenFileName(
            self, "Select exported quota", "", "Quota files (*.json)"
        )
        if not path:
            return
        name, accepted = QInputDialog.getText(self, "Account name", "Account name:")
        if accepted and name.strip():
            try:
                self.add_account(new_file_account(provider, name, Path(path)))
            except ValueError as exc:
                QMessageBox.warning(self, "Could not add account", str(exc))

    def _rename(self) -> None:
        if (account := self._selected()) is None:
            return
        name, accepted = QInputDialog.getText(
            self, "Rename account", "Account name:", text=account.label
        )
        if accepted and name.strip():
            try:
                changed = replace(account, label=name.strip())
            except ValueError as exc:
                QMessageBox.warning(self, "Could not rename account", str(exc))
                return
            self._save(
                tuple(
                    changed if item.id == account.id else item for item in self.accounts
                ),
                account.id,
            )

    def remove_selected(self) -> None:
        if (account := self._selected()) is not None:
            self._save(tuple(item for item in self.accounts if item.id != account.id))

    def restore_defaults(self) -> None:
        present = {account.id for account in self.accounts}
        missing = tuple(account for account in defaults() if account.id not in present)
        if missing:
            self._save((*self.accounts, *missing))

    def sign_in(self) -> None:
        account = self._selected()
        if (
            account is None
            or account.config_dir is None
            or self.process.state() != QProcess.ProcessState.NotRunning
        ):
            return
        try:
            account.config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            if account.provider == "claude":
                argv, environment = claude_command(
                    "auth", "login", "--claudeai", config_dir=account.config_dir
                )
            else:
                argv, environment = codex_command(
                    "login", config_dir=account.config_dir
                )
        except (OSError, ValueError, ProviderError) as exc:
            self.status.setText(str(exc))
            return
        process_environment = QProcessEnvironment.systemEnvironment()
        if environment is not None:
            process_environment = QProcessEnvironment()
            for key, value in environment.items():
                process_environment.insert(key, value)
        self.process.setProcessEnvironment(process_environment)
        self.process.setWorkingDirectory(str(account.config_dir))
        self.login_account_id = account.id
        self.login_provider_title = account.title
        self.output.clear()
        self.output.show()
        self.status.setText(
            f"Signing in to {account.label}. Complete sign-in in your browser."
        )
        self.process.start(argv[0], argv[1:])
        self._selection_changed()

    def _login_output(self) -> None:
        output = bytes(self.process.readAllStandardOutput().data()).decode(
            errors="replace"
        )
        self.output.appendPlainText(output[-8192:])

    def _login_finished(self, code: int, status: QProcess.ExitStatus) -> None:
        self._selection_changed()
        if code == 0 and status == QProcess.ExitStatus.NormalExit:
            self.status.setText("Signed in. Refreshing this account's quota.")
            if self.login_account_id is not None:
                self.login_succeeded.emit(self.login_account_id)
        else:
            self.status.setText("Sign-in did not finish. You can try again.")

    def _login_error(self, _: QProcess.ProcessError) -> None:
        self.status.setText(
            f"Could not complete the {self.login_provider_title} sign-in process."
        )
        self._selection_changed()

    def cancel_login(self) -> None:
        if self.process.state() != QProcess.ProcessState.NotRunning:
            pid = int(self.process.processId())
            if pid > 0:
                with suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
            self.process.kill()

    def closeEvent(self, event: QCloseEvent) -> None:
        self.cancel_login()
        super().closeEvent(event)
