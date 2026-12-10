from collections.abc import Callable
from datetime import date, datetime

from PySide6.QtCore import QRect, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QIcon,
    QPainter,
    QPixmap,
    QShortcut,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from .accounts import TITLES, Account, defaults
from .desktop import claude_setup, installed_executable
from .quota import (
    FIVE_HOURS,
    CreditBalance,
    Provider,
    Snapshot,
    Window,
    countdown,
    currency_code,
    reset_badge,
)

STYLESHEET = """
    QWidget#usage { background: #12151e; border: 1px solid #343a4b; border-radius: 13px; }
    QWidget, QLabel { color: #edf0fa; font-size: 13px; }
    QLabel#title { font-size: 19px; font-weight: 700; }
    QLabel#provider { font-size: 14px; font-weight: 700; }
    QLabel#meta { font-size: 11px; color: #adb5c9; }
    QLabel#amount { font-size: 12px; font-weight: 650; }
    QLabel#resetBadge {
        background: #2b243f; color: #e2d4ff; border-radius: 6px; padding: 5px 8px;
        font-size: 11px; font-weight: 650;
    }
    QFrame#providerCard { background: #1b202c; border: 1px solid #2e3444; border-radius: 10px; }
    QScrollArea { border: none; background: transparent; }
    QWidget#quotaCards, QWidget#quotaViewport { background: #12151e; }
    QScrollBar:vertical { background: #12151e; width: 7px; margin: 0; }
    QScrollBar::handle:vertical { background: #535d76; border-radius: 3px; min-height: 24px; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
    QPushButton {
        background: #252b3a; color: #e6e9f5; border: 1px solid #353e53;
        border-radius: 6px; padding: 4px 8px; font-size: 11px; font-weight: 600;
    }
    QPushButton:hover { background: #343b50; }
    QPushButton:focus { border-color: #bcabff; }
    QPushButton:checked { background: #382f53; }
    QProgressBar { background: #303749; border: none; border-radius: 3px; }
"""


QUOTA_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.0, (242, 95, 112)),  # #f25f70 coral red
    (25.0, (245, 146, 76)),  # #f5924c orange
    (50.0, (244, 207, 88)),  # #f4cf58 warm yellow
    (75.0, (134, 226, 102)),  # #86e266 lime green
    (100.0, (74, 222, 128)),  # #4ade80 emerald green
)
CARD_BASE_BG = QColor("#1b202c")
CARD_BASE_BORDER = QColor("#2e3444")


def quota_color(remaining: float) -> QColor:
    clamped = max(0.0, min(100.0, float(remaining)))
    for index in range(len(QUOTA_STOPS) - 1):
        low, start = QUOTA_STOPS[index]
        high, end = QUOTA_STOPS[index + 1]
        if clamped <= high:
            ratio = (clamped - low) / (high - low)
            return QColor(
                round(start[0] + (end[0] - start[0]) * ratio),
                round(start[1] + (end[1] - start[1]) * ratio),
                round(start[2] + (end[2] - start[2]) * ratio),
            )
    return QColor(*QUOTA_STOPS[-1][1])


def _blend(base: QColor, accent: QColor, weight: float) -> QColor:
    clamped = max(0.0, min(1.0, weight))
    return QColor(
        round(base.red() + (accent.red() - base.red()) * clamped),
        round(base.green() + (accent.green() - base.green()) * clamped),
        round(base.blue() + (accent.blue() - base.blue()) * clamped),
    )


def _balance_remaining_percent(balance: CreditBalance) -> float:
    if balance.remaining_percent is not None:
        return balance.remaining_percent
    return 100.0 * (balance.remaining / balance.limit) if balance.limit else 0.0


def _lowest_remaining(snapshot: Snapshot | None) -> float | None:
    if snapshot is None:
        return None
    values = [window.remaining for window in snapshot.windows]
    values.extend(_balance_remaining_percent(balance) for balance in snapshot.balances)
    return min(values) if values else None


def tray_icon() -> QIcon:
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#221c36"))
        painter.drawRoundedRect(2, 2, 44, 44, 11, 11)
        painter.setBrush(QColor("#655682"))
        painter.drawRoundedRect(10, 13, 28, 8, 4, 4)
        painter.drawRoundedRect(10, 27, 28, 8, 4, 4)
        painter.setBrush(QColor("#c4afff"))
        painter.drawRoundedRect(10, 13, 22, 8, 4, 4)
        painter.drawRoundedRect(10, 27, 15, 8, 4, 4)
    return QIcon(pixmap)


def label(text: str = "", style: str = "") -> QLabel:
    widget = QLabel(text)
    widget.setTextFormat(Qt.TextFormat.PlainText)
    widget.setObjectName(style)
    return widget


def button(text: str, callback: Callable[[], object]) -> QPushButton:
    widget = QPushButton(text)
    widget.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
    widget.clicked.connect(callback)
    return widget


def _set_text(widget: QLabel, text: str) -> None:
    if widget.text() != text:
        widget.setText(text)


class LimitRow(QWidget):
    def __init__(self, window: Window):
        super().__init__()
        self.quota = window
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        caption = "5-hour" if window.minutes == FIVE_HOURS else "Weekly"
        remaining = f"{window.remaining:.1f}".rstrip("0").rstrip(".")
        heading.addWidget(label(caption))
        self.timer = label("", "meta")
        heading.addWidget(self.timer)
        color = quota_color(window.remaining).name()
        heading.addStretch()
        amount = label(f"{remaining}% left", "amount")
        amount.setStyleSheet(f"color: {color};")
        heading.addWidget(amount)
        layout.addLayout(heading)

        bar = QProgressBar()
        bar.setAccessibleName(f"{caption} quota remaining")
        bar.setRange(0, 1000)
        bar.setValue(round(window.remaining * 10))
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setStyleSheet(
            f"QProgressBar::chunk {{ background: {color}; border-radius: 3px; }}"
        )
        layout.addWidget(bar)
        if window.resets_at is not None:
            self.timer.setToolTip(
                datetime.fromtimestamp(window.resets_at)
                .strftime("%a, %b %-d at %-I:%M %p %Z")
                .strip()
            )

    def tick(self, snapshot: Snapshot, now: int, failed: bool) -> None:
        message = countdown(self.quota.resets_at, now)
        if failed or snapshot.is_stale(now, self.quota):
            message += " · Stale"
        _set_text(self.timer, message)


class BalanceRow(QWidget):
    def __init__(self, balance: CreditBalance):
        super().__init__()
        self.quota = balance
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        heading = QHBoxLayout()
        heading.addWidget(label(balance.label))
        heading.addStretch()
        remaining = _balance_remaining_percent(balance)
        color = quota_color(remaining).name()
        amount = (
            f"{balance.remaining_percent:g}% left"
            if balance.remaining_percent is not None
            else f"{balance.remaining:,.2f}".rstrip("0").rstrip(".") + " left"
        )
        amount_label = label(amount, "amount")
        amount_label.setStyleSheet(f"color: {color};")
        heading.addWidget(amount_label)
        layout.addLayout(heading)
        detail = QHBoxLayout()
        self.timer = label("", "meta")
        detail.addWidget(self.timer)
        detail.addStretch()
        used, total = (
            f"{amount:,.2f}"
            if currency_code(balance.unit)  # Money keeps its cents.
            else f"{amount:,.2f}".rstrip("0").rstrip(".")
            for amount in (balance.used, balance.limit)
        )
        detail.addWidget(label(f"{used} / {total} {balance.unit} used", "meta"))
        layout.addLayout(detail)
        bar = QProgressBar()
        bar.setAccessibleName(f"{balance.label} remaining")
        bar.setRange(0, 1000)
        bar.setValue(round(remaining * 10))
        bar.setTextVisible(False)
        bar.setFixedHeight(6)
        bar.setStyleSheet(
            f"QProgressBar::chunk {{ background: {color}; border-radius: 3px; }}"
        )
        layout.addWidget(bar)
        if balance.resets_at is not None:
            self.timer.setToolTip(
                datetime.fromtimestamp(balance.resets_at).strftime("%c")
            )
        elif balance.reset_date is not None:
            self.timer.setToolTip(
                "Reset date reported by the provider; reset time is not reported."
            )

    def tick(self, snapshot: Snapshot, now: int, failed: bool) -> None:
        if self.quota.resets_at is not None:
            message = countdown(self.quota.resets_at, now)
        elif self.quota.reset_date is not None:
            message = "Resets " + date.fromisoformat(self.quota.reset_date).strftime(
                "%b %-d, %Y"
            )
        else:
            message = "Reset time unavailable"
        if (
            failed
            or snapshot.is_stale(now)
            or (self.quota.resets_at is not None and now >= self.quota.resets_at)
        ):
            message += " · Stale"
        _set_text(self.timer, message)


class ProviderCard(QFrame):
    layout_changed = Signal()

    def __init__(self, provider: Provider, title: str, account: Account | None = None):
        super().__init__()
        self.setObjectName("providerCard")
        self.provider = provider
        self.snapshot: Snapshot | None = None
        self.problem = ""
        self.now = 0
        self.rows: list[LimitRow | BalanceRow] = []
        panel = QVBoxLayout(self)
        panel.setContentsMargins(12, 8, 12, 8)
        panel.setSpacing(5)

        header = QHBoxLayout()
        header.setSpacing(8)
        header.addWidget(label(title, "provider"))
        if account is not None:
            name = label(account.label, "meta")
            name.setWordWrap(True)
            name.setAlignment(
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
            )
            header.addWidget(name, 1)
            if account.snapshot_file is not None:
                header.addWidget(label("· File", "meta"))
        else:
            header.addStretch()
        panel.addLayout(header)

        self.data = QVBoxLayout()
        self.data.setSpacing(5)
        panel.addLayout(self.data)
        self.badge = label("", "resetBadge")
        self.badge.setWordWrap(True)
        self.badge.hide()
        panel.addWidget(self.badge)
        self.status = label("", "meta")
        self.status.setWordWrap(True)
        panel.addWidget(self.status)

        if provider == "claude":
            actions = QHBoxLayout()
            if account is None or account.id == "claude":
                self.setup_button = button("Copy Claude setup", self._copy_claude_setup)
                self.setup_button.setToolTip(
                    "Copy the status-line settings for ~/.claude/settings.json"
                )
                actions.addWidget(self.setup_button)
            actions.addWidget(
                button(
                    "Open Usage",
                    lambda: QDesktopServices.openUrl(
                        QUrl("https://claude.ai/settings/usage")
                    ),
                )
            )
            actions.addStretch()
            panel.addLayout(actions)
        panel.addStretch()
        self.tick(0)

    def _copy_claude_setup(self) -> None:
        QApplication.clipboard().setText(claude_setup(installed_executable()))
        self.setup_button.setText("Copied")
        QTimer.singleShot(1400, lambda: self.setup_button.setText("Copy Claude setup"))

    def display(self, snapshot: Snapshot | None, problem: str, now: int) -> None:
        self.problem = problem
        self.now = now
        if snapshot != self.snapshot:
            self.snapshot = snapshot
            self._rebuild()
        else:
            self.tick(now)

    def _apply_card_tint(self) -> None:
        lowest = _lowest_remaining(self.snapshot)
        if lowest is None:
            self.setStyleSheet("")
            return
        accent = quota_color(lowest)
        pressure = 1.0 - max(0.0, min(100.0, lowest)) / 100.0
        bg = _blend(CARD_BASE_BG, accent, 0.08 + 0.06 * pressure).name()
        border = _blend(CARD_BASE_BORDER, accent, 0.35 + 0.35 * pressure).name()
        self.setStyleSheet(
            f"QFrame#providerCard {{ background: {bg}; border: 1px solid {border};"
            " border-radius: 10px; }"
        )

    def _rebuild(self) -> None:
        while self.data.count():
            item = self.data.takeAt(0)
            if item is not None and (child := item.widget()) is not None:
                child.hide()
                child.setParent(None)
                child.deleteLater()
        self.rows.clear()
        snapshot = self.snapshot
        windows = snapshot.windows if snapshot else ()
        groups: dict[str, list[Window]] = {}
        for window in windows:
            groups.setdefault(window.group, []).append(window)

        for group, values in groups.items():
            if group:
                caption = label(group, "meta")
                caption.setWordWrap(True)
                self.data.addWidget(caption)
                caption.show()
            for window in values:
                row = LimitRow(window)
                self.rows.append(row)
                self.data.addWidget(row)
                row.show()
        if snapshot:
            for balance in snapshot.balances:
                row = BalanceRow(balance)
                self.rows.append(row)
                self.data.addWidget(row)
                row.show()
            for message in snapshot.notices:
                notice = label(message, "meta")
                notice.setWordWrap(True)
                self.data.addWidget(notice)
                notice.show()
        self._apply_card_tint()
        self.tick(self.now)
        self.layout_changed.emit()

    def tick(self, now: int) -> None:
        self.now = now
        snapshot = self.snapshot
        if snapshot is None:
            waiting = (
                "Waiting for first update"
                if self.provider == "claude"
                else "Checking quota…"
            )
            _set_text(self.status, self.problem or waiting)
            return

        for row in self.rows:
            row.tick(snapshot, now, failed=bool(self.problem))
        stamp = datetime.fromtimestamp(snapshot.observed_at).strftime(
            "%b %-d, %-I:%M %p"
        )
        info = f"Last updated {stamp}"
        if snapshot.notices and (self.problem or snapshot.is_stale(now)):
            info = f"Last reported {stamp} · Stale"
        if not snapshot.windows and not snapshot.balances and not snapshot.notices:
            info = f"Quota unavailable · {info}"
        if self.problem:
            info = f"{self.problem}\n{info}"
        _set_text(self.status, info)

        offer = reset_badge(snapshot, now, failed=bool(self.problem))
        _set_text(self.badge, offer or "")
        if bool(offer) == self.badge.isHidden():
            self.badge.setVisible(bool(offer))
            self.layout_changed.emit()


SINGLE_COLUMN_WIDTH = 398
TWO_COLUMN_WIDTH = 756


class UsageWindow(QWidget):
    refresh_requested = Signal()
    manage_accounts_requested = Signal()

    def __init__(
        self, *, popup: bool = False, accounts: tuple[Account, ...] | None = None
    ):
        flags = (
            Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint
            if popup
            else Qt.WindowType.Window
        )
        super().__init__(None, flags)
        self.setObjectName("usage")
        self.setWindowTitle("Agent Quota")
        self.setFixedWidth(SINGLE_COLUMN_WIDTH)
        self.setStyleSheet(STYLESHEET)
        self._area: QRect | None = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(13, 12, 13, 13)
        outer.setSpacing(10)

        header = QHBoxLayout()
        glyph = label()
        glyph.setPixmap(tray_icon().pixmap(24, 24))
        header.addWidget(glyph)
        header.addWidget(label("Agent Quota", "title"))
        header.addStretch()
        header.addWidget(button("Refresh", self.refresh_requested.emit))
        if popup:
            close = button("×", self.hide)
            close.setAccessibleName("Close popup")
            header.addWidget(close)
        outer.addLayout(header)

        self.scroller = QScrollArea()
        self.scroller.setWidgetResizable(True)
        self.scroller.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.scroller.setFrameShape(QFrame.Shape.NoFrame)
        self.scroller.viewport().setObjectName("quotaViewport")
        self.contents = QWidget()
        self.contents.setObjectName("quotaCards")
        self.scroller.setWidget(self.contents)
        self.cards_layout = QGridLayout(self.contents)
        self.cards_layout.setContentsMargins(0, 0, 0, 0)
        self.cards_layout.setHorizontalSpacing(8)
        self.cards_layout.setVerticalSpacing(8)
        self.fit_timer = QTimer(self)
        self.fit_timer.setSingleShot(True)
        self.fit_timer.timeout.connect(self.refit)
        self.cards: dict[str, ProviderCard] = {}
        self.accounts: dict[str, Account] = {}
        self.columns = 1
        self.set_accounts(defaults() if accounts is None else accounts)
        outer.addWidget(self.scroller)
        outer.addWidget(button("Manage accounts", self.manage_accounts_requested.emit))
        self.escape = QShortcut("Escape", self)
        self.escape.activated.connect(self.close if not popup else self.hide)
        self.refit()

    def set_accounts(self, accounts: tuple[Account, ...]) -> None:
        while self.cards_layout.count():
            item = self.cards_layout.takeAt(0)
            if item is not None and (child := item.widget()) is not None:
                child.hide()
                child.setParent(None)
                child.deleteLater()
        self.accounts = {account.id: account for account in accounts}
        self.cards = {}
        # Group cards by provider in the app's provider order, with the current
        # sign-in first. Saved account order is otherwise kept.
        order = {provider: index for index, provider in enumerate(TITLES)}
        ordered = sorted(
            accounts,
            key=lambda item: (order[item.provider], item.id != item.provider),
        )
        self.columns = 2 if len(ordered) > 1 else 1
        self.cards_layout.setColumnStretch(0, 1)
        self.cards_layout.setColumnStretch(1, 1 if self.columns == 2 else 0)
        for index, account in enumerate(ordered):
            card = ProviderCard(account.provider, account.title, account)
            self.cards[account.id] = card
            self.cards_layout.addWidget(
                card, index // self.columns, index % self.columns
            )
            card.layout_changed.connect(self.fit_timer.start)
        self.fit_timer.start()

    def refit(self) -> None:
        area = (
            self._area if self._area is not None else self.screen().availableGeometry()
        )
        width = TWO_COLUMN_WIDTH if self.columns == 2 else SINGLE_COLUMN_WIDTH
        if self.width() != width:
            self.setFixedWidth(width)
        ordered = [
            widget
            for index in range(self.cards_layout.count())
            if (item := self.cards_layout.itemAt(index)) is not None
            and isinstance(widget := item.widget(), ProviderCard)
        ]
        # Card hints are available even before the scroll area is shown.
        rows = [
            ordered[index : index + self.columns]
            for index in range(0, len(ordered), self.columns)
        ]
        gaps = max(0, len(rows) - 1) * self.cards_layout.verticalSpacing()
        row_heights = sum(max(card.sizeHint().height() for card in row) for row in rows)
        height = max(self.contents.sizeHint().height(), row_heights + gaps)
        self.contents.setMinimumHeight(height)
        self.scroller.setFixedHeight(min(height, max(100, area.height() - 116)))
        self.adjustSize()
        if self.isVisible():
            self._move_inside(area, self.x(), self.y())

    def _move_inside(self, area: QRect, x: int, y: int) -> None:
        self.move(
            max(area.left(), min(x, area.right() - self.width() + 1)),
            max(area.top(), min(y, area.bottom() - self.height() + 1)),
        )

    def reveal(self, anchor: QRect) -> None:
        point = anchor.center() if anchor.isValid() else QCursor.pos()
        screen = QApplication.screenAt(point) or self.screen()
        area = screen.availableGeometry()
        self._area = area
        if handle := self.windowHandle():
            handle.setScreen(screen)
        self.refit()
        x = point.x() - self.width() // 2
        y = anchor.bottom() + 8 if anchor.isValid() else area.top() + 12
        self._move_inside(area, x, y)
        self.show()
        self.fit_timer.start()
        self.raise_()
        self.activateWindow()
