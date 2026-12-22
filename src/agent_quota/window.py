import time
from collections.abc import Callable, Iterable
from datetime import date, datetime
from pathlib import Path
from typing import ClassVar

from PySide6.QtCore import (
    QEasingCurve,
    QRect,
    QRectF,
    Qt,
    QTimer,
    QUrl,
    QVariantAnimation,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QCursor,
    QDesktopServices,
    QIcon,
    QLinearGradient,
    QPainter,
    QPen,
    QPixmap,
    QRadialGradient,
    QShortcut,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from .accounts import TITLES, Account, defaults
from .quota import (
    FIVE_HOURS,
    CreditBalance,
    Pace,
    Provider,
    Snapshot,
    Window,
    balance_pace,
    countdown,
    currency_code,
    expiring_badge,
    perks,
    window_pace,
)

STYLESHEET = """
    QWidget, QLabel {
        color: #eef1f8; font-size: 13px;
        font-family: "Inter", "Ubuntu", "Cantarell", "Noto Sans", sans-serif;
    }
    QLabel { background: transparent; }
    QLabel#title { font-size: 16px; font-weight: 700; }
    QLabel#provider { font-size: 13px; font-weight: 700; }
    QLabel#limit { font-size: 12px; font-weight: 500; color: #d5dae7; }
    QLabel#meta { font-size: 11px; color: #929bb0; }
    QLabel#amount { font-size: 12px; font-weight: 700; }
    QFrame#perks { background: #211d36; border: 1px solid #3a3260; border-radius: 7px; }
    QLabel#perkTitle { font-size: 11px; font-weight: 600; color: #dccfff; }
    QLabel#perkWhen { font-size: 11px; color: #b0a3d6; }
    QLabel#expiringBadge {
        background: #10293a; color: #8ee8ff; border: 1px solid #1f5876;
        border-radius: 7px; padding: 3px 8px; font-size: 11px; font-weight: 600;
    }
    QFrame#providerCard { background: #181c27; border: 1px solid #272d3c; border-radius: 11px; }
    QFrame#providerCard:hover { background: #1c212e; }
    QScrollArea { border: none; background: transparent; }
    QWidget#quotaCards, QWidget#quotaViewport { background: #0f121a; }
    QScrollBar:vertical { background: transparent; width: 7px; margin: 0; }
    QScrollBar::handle:vertical { background: #434c62; border-radius: 3px; min-height: 24px; }
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
    QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: transparent; }
    QPushButton {
        background: #1f2432; color: #e2e6f2; border: 1px solid #30374a;
        border-radius: 7px; padding: 4px 10px; font-size: 11px; font-weight: 600;
    }
    QPushButton:hover { background: #2b3245; }
    QPushButton:focus { border-color: #a998f0; }
    QPushButton:disabled { color: #6b7386; }
    QPushButton#link {
        background: transparent; border: 1px solid transparent; color: #a99bea; padding: 0 3px;
    }
    QPushButton#link:hover { color: #d3c8ff; }
    QPushButton#link:focus { border-color: #a998f0; }
"""

ICONS = Path(__file__).with_name("icons")


QUOTA_STOPS: tuple[tuple[float, tuple[int, int, int]], ...] = (
    (0.0, (242, 95, 112)),  # #f25f70 coral red
    (25.0, (245, 146, 76)),  # #f5924c orange
    (50.0, (244, 207, 88)),  # #f4cf58 warm yellow
    (75.0, (134, 226, 102)),  # #86e266 lime green
    (100.0, (74, 222, 128)),  # #4ade80 emerald green
)
CARD_BASE_BORDER = (39, 45, 60)  # #272d3c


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


def _blend(base: tuple[int, int, int], accent: QColor, weight: float) -> QColor:
    clamped = max(0.0, min(1.0, weight))
    return QColor(
        round(base[0] + (accent.red() - base[0]) * clamped),
        round(base[1] + (accent.green() - base[1]) * clamped),
        round(base[2] + (accent.blue() - base[2]) * clamped),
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


def tray_icon(glow: float = 0.0) -> QIcon:
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    level = max(0.0, min(1.0, float(glow)))
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if level > 0.0:
            halo = QRadialGradient(24, 24, 24)
            halo.setColorAt(0.0, QColor(56, 215, 255, round(150 + 105 * level)))
            halo.setColorAt(0.62, QColor(34, 211, 238, round(105 + 115 * level)))
            halo.setColorAt(1.0, QColor(34, 211, 238, 0))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(halo)
            painter.drawEllipse(0, 0, 48, 48)

            painter.setBrush(QColor("#142333"))
            painter.setPen(QPen(QColor(115, 235, 255, round(145 + 110 * level)), 2.6))
            painter.drawRoundedRect(6, 6, 36, 36, 9, 9)

            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor("#2c4c63"))
            painter.drawRoundedRect(12, 15, 24, 7, 3.5, 3.5)
            painter.drawRoundedRect(12, 26, 24, 7, 3.5, 3.5)
            bar_color = QColor(
                round(74 + 70 * level),
                round(222 + 28 * level),
                round(240 + 15 * level),
            )
            painter.setBrush(bar_color)
            painter.drawRoundedRect(12, 15, 19, 7, 3.5, 3.5)
            painter.drawRoundedRect(12, 26, 13, 7, 3.5, 3.5)

            dot_radius = 4.6 + 1.2 * level
            painter.setBrush(QColor(135, 244, 255, round(180 + 75 * level)))
            painter.drawEllipse(
                round(38 - dot_radius),
                round(10 - dot_radius),
                round(dot_radius * 2),
                round(dot_radius * 2),
            )
        else:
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


def provider_mark(provider: Provider, size: int = 22) -> QPixmap:
    """The provider's logo, drawn sharply for the screen's scale."""
    ratio = QApplication.primaryScreen().devicePixelRatio()
    pixmap = QPixmap(round(size * ratio), round(size * ratio))
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)
    with QPainter(pixmap) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(str(ICONS / f"{provider}.svg")).render(
            painter, QRectF(0, 0, size, size)
        )
    return pixmap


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


BAR_MOTION_MS = 550
SWEEP_WIDTH = 60
SWEEP_SECONDS = 1.3
FRAME_MS = 33


class QuotaBar(QProgressBar):
    """A remaining-quota bar with an optional marker for now in the window.

    The bar drains from right to left, so the marker sits at the share of the
    window's time that is left: quota past the marker is ahead of an even pace.
    """

    GROOVE = 6
    OVERHANG = 3  # Marker height above and below the groove.

    def __init__(
        self, name: str, remaining: float, color: QColor, *, paced: bool = False
    ):
        super().__init__()
        self.color = color
        self.pace: Pace | None = None
        self._drawn: int | None = None
        self.sweep: float | None = None  # Position of the refresh highlight, 0 to 1.
        self.motion = QVariantAnimation(self)
        self.motion.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.motion.valueChanged.connect(lambda _: self.update())
        self.setAccessibleName(name)
        self.setRange(0, 1000)
        self.setValue(round(max(0.0, min(100.0, remaining)) * 10))
        self.setTextVisible(False)
        # Reserve marker space up front so ticks never resize cards.
        height = self.GROOVE + (2 * self.OVERHANG if paced else 0)
        self.paced = paced
        self.setFixedHeight(height)

    @property
    def shown(self) -> float:
        """The bar's drawn value, which trails the real one while it moves."""
        if self.motion.state() == QVariantAnimation.State.Running:
            return float(self.motion.currentValue())
        return float(self.value())

    def animate_from(self, start: float) -> None:
        # Desktops with animations turned off report no animation time.
        duration = self.style().styleHint(
            QStyle.StyleHint.SH_Widget_Animation_Duration, None, self
        )
        self.motion.stop()
        if duration <= 0 or start == self.value():
            return
        self.motion.setDuration(BAR_MOTION_MS)
        self.motion.setStartValue(float(start))
        self.motion.setEndValue(float(self.value()))
        self.motion.start()

    def set_sweep(self, position: float | None) -> None:
        if position != self.sweep:
            self.sweep = position
            self.update()

    def _marker_x(self, pace: Pace) -> int:
        return round((1.0 - pace.elapsed) * self.width())

    def set_pace(self, pace: Pace | None) -> None:
        pace = pace if self.paced else None
        self.pace = pace
        drawn = None if pace is None else self._marker_x(pace)
        if drawn != self._drawn:
            self._drawn = drawn
            self.update()

    def paintEvent(self, event) -> None:
        width = self.width()
        top = self.OVERHANG if self.paced else 0
        span = self.maximum() - self.minimum()
        share = (self.shown - self.minimum()) / span if span else 0.0
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(Qt.PenStyle.NoPen)
            radius = self.GROOVE / 2
            painter.setBrush(QColor("#2a3040"))
            painter.drawRoundedRect(QRectF(0, top, width, self.GROOVE), radius, radius)
            filled = width * share
            if filled > 0:
                painter.setBrush(self.color)
                painter.drawRoundedRect(
                    QRectF(0, top, filled, self.GROOVE),
                    min(radius, filled / 2),
                    radius,
                )
            if self.sweep is not None:
                # A soft light crosses the bar while its quota is being checked.
                center = -SWEEP_WIDTH + self.sweep * (width + 2 * SWEEP_WIDTH)
                light = QLinearGradient(
                    center - SWEEP_WIDTH, 0, center + SWEEP_WIDTH, 0
                )
                light.setColorAt(0, QColor(255, 255, 255, 0))
                light.setColorAt(0.5, QColor(255, 255, 255, 120))
                light.setColorAt(1, QColor(255, 255, 255, 0))
                painter.setBrush(light)
                painter.drawRoundedRect(
                    QRectF(0, top, width, self.GROOVE), radius, radius
                )
            if self.pace is None:
                return
            x = max(1, min(width - 1, self._marker_x(self.pace)))
            marker = QRectF(x - 1, 0, 2, self.GROOVE + 2 * self.OVERHANG)
            painter.setBrush(QColor("#181c27"))
            painter.drawRoundedRect(marker.adjusted(-1, 0, 1, 0), 1.5, 1.5)
            painter.setBrush(QColor("#edf0fa"))
            painter.drawRoundedRect(marker, 1, 1)


def _with_pace(message: str, pace: Pace | None) -> str:
    return (
        message if pace is None else f"{message} · {pace.label.removeprefix('Now: ')}"
    )


class LimitRow(QWidget):
    def __init__(self, window: Window):
        super().__init__()
        self.quota = window
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        heading = QHBoxLayout()
        heading.setSpacing(8)
        caption = "5-hour" if window.minutes == FIVE_HOURS else "Weekly"
        remaining = f"{window.remaining:.1f}".rstrip("0").rstrip(".")
        heading.addWidget(label(caption, "limit"))
        self.timer = label("", "meta")
        heading.addWidget(self.timer)
        color = quota_color(window.remaining).name()
        heading.addStretch()
        amount = label(f"{remaining}% left", "amount")
        amount.setStyleSheet(f"color: {color};")
        heading.addWidget(amount)
        layout.addLayout(heading)

        self.bar = QuotaBar(
            f"{caption} quota remaining",
            window.remaining,
            quota_color(window.remaining),
            paced=window.resets_at is not None,
        )
        self.bar.setToolTip(
            "The marker shows the time left in this window. Quota past the "
            "marker is lasting longer than the window."
        )
        layout.addWidget(self.bar)
        if window.resets_at is not None:
            self.timer.setToolTip(
                datetime.fromtimestamp(window.resets_at)
                .strftime("%a, %b %-d at %-I:%M %p %Z")
                .strip()
            )

    def tick(self, snapshot: Snapshot, now: int, failed: bool) -> None:
        message = countdown(self.quota.resets_at, now)
        pace = window_pace(self.quota, now)
        if failed or snapshot.is_stale(now, self.quota):
            message += " · Stale"
        else:
            message = _with_pace(message, pace)
        _set_text(self.timer, message)
        self.bar.set_pace(pace)


class BalanceRow(QWidget):
    def __init__(self, balance: CreditBalance):
        super().__init__()
        self.quota = balance
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        heading = QHBoxLayout()
        heading.addWidget(label(balance.label, "limit"))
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
        # The row's title already names credits or requests.
        unit = f" {balance.unit}" if currency_code(balance.unit) else ""
        detail.addWidget(label(f"{used} / {total}{unit} used", "meta"))
        layout.addLayout(detail)
        paced = balance.resets_at is not None or balance.reset_date is not None
        self.bar = QuotaBar(
            f"{balance.label} remaining",
            remaining,
            quota_color(remaining),
            paced=paced,
        )
        if paced:
            self.bar.setToolTip(
                "The marker shows the time left in this month. Quota past the "
                "marker is lasting longer than the month."
            )
        layout.addWidget(self.bar)
        if balance.resets_at is not None:
            self.timer.setToolTip(
                datetime.fromtimestamp(balance.resets_at).strftime("%c")
            )
        elif balance.reset_date is not None:
            self.timer.setToolTip(
                "Reset date reported by the provider; reset time is not reported."
            )

    def tick(self, snapshot: Snapshot, now: int, failed: bool) -> None:
        pace = balance_pace(self.quota, now)
        if self.quota.resets_at is not None:
            message = countdown(self.quota.resets_at, now)
        elif self.quota.reset_date is not None:
            message = "Resets " + date.fromisoformat(self.quota.reset_date).strftime(
                "%b %-d"
            )
        else:
            message = "Reset time unavailable"
        if (
            failed
            or snapshot.is_stale(now)
            or (self.quota.resets_at is not None and now >= self.quota.resets_at)
        ):
            message += " · Stale"
        else:
            message = _with_pace(message, pace)
        _set_text(self.timer, message)
        self.bar.set_pace(pace)


class Perks(QFrame):
    """Active promotions and redeemable resets, one line each."""

    SYMBOLS: ClassVar[dict[str, str]] = {
        "boost": "⚡",
        "reset": "↻",
        "credit": "+",
        "offer": "★",
    }

    def __init__(self):
        super().__init__()
        self.setObjectName("perks")
        self.shown: tuple[tuple[str, str, str, str], ...] = ()
        self.lines = QVBoxLayout(self)
        self.lines.setContentsMargins(8, 4, 8, 4)
        self.lines.setSpacing(2)
        self.hide()

    def display(self, items: tuple[tuple[str, str, str, str], ...]) -> bool:
        """Show these lines; True when the card needs a new layout."""
        if items == self.shown:
            return False
        self.shown = items
        while (item := self.lines.takeAt(0)) is not None:
            if (child := item.widget()) is not None:
                child.hide()
                child.setParent(None)
                child.deleteLater()
        for kind, title, when, detail in items:
            line = QWidget()
            row = QHBoxLayout(line)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(8)
            row.addWidget(label(f"{self.SYMBOLS[kind]}  {title}", "perkTitle"))
            row.addStretch()
            row.addWidget(label(when, "perkWhen"))
            if kind == "reset" and detail:
                detail += "\n\nClaude does not report whether this reset was used."
            line.setToolTip(detail)
            self.lines.addWidget(line)
        self.setVisible(bool(items))
        return True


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
        panel.setContentsMargins(12, 9, 12, 10)
        panel.setSpacing(7)

        header = QHBoxLayout()
        header.setSpacing(8)
        mark = label()
        mark.setPixmap(provider_mark(provider))
        header.addWidget(mark)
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
        if provider == "claude":
            usage = button(
                "Usage ↗",
                lambda: QDesktopServices.openUrl(
                    QUrl("https://claude.ai/settings/usage")
                ),
            )
            usage.setObjectName("link")
            usage.setToolTip("Open this account's Usage page, where resets are used")
            header.addWidget(usage)
        panel.addLayout(header)

        self.data = QVBoxLayout()
        self.data.setSpacing(6)
        panel.addLayout(self.data)
        self.perks = Perks()
        panel.addWidget(self.perks)
        self.expiring_badge = label("", "expiringBadge")
        self.expiring_badge.setWordWrap(True)
        self.expiring_badge.hide()
        panel.addWidget(self.expiring_badge)
        self.status = label("", "meta")
        self.status.setWordWrap(True)
        panel.addWidget(self.status)

        panel.addStretch()
        self.tick(0)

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
        # Only a nearly empty quota should stand out from the neutral cards.
        pressure = 1.0 - max(0.0, min(100.0, lowest)) / 100.0
        border = _blend(CARD_BASE_BORDER, quota_color(lowest), 0.6 * pressure**3)
        self.setStyleSheet(f"QFrame#providerCard {{ border-color: {border.name()}; }}")

    def _bars(self) -> dict[tuple[str, int | str], QuotaBar]:
        return {
            (row.quota.group, row.quota.minutes)
            if isinstance(row, LimitRow)
            else ("", row.quota.label): row.bar
            for row in self.rows
        }

    def set_sweep(self, position: float | None) -> None:
        for row in self.rows:
            row.bar.set_sweep(position)

    def _rebuild(self) -> None:
        before = {key: (bar.shown, bar.sweep) for key, bar in self._bars().items()}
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
        if self.isVisible():  # Slide to a changed value instead of jumping.
            for key, bar in self._bars().items():
                if key in before:
                    start, sweep = before[key]
                    bar.set_sweep(sweep)
                    bar.animate_from(start)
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
            self.status.show()
            if self.perks.display(()) or not self.expiring_badge.isHidden():
                self.expiring_badge.hide()
                self.layout_changed.emit()
            return

        for row in self.rows:
            row.tick(snapshot, now, failed=bool(self.problem))
        # Fresh cards stay quiet; the window header shows the shared update time.
        stamp = datetime.fromtimestamp(snapshot.observed_at).strftime(
            "%b %-d, %-I:%M %p"
        )
        lines = [self.problem] if self.problem else []
        if not snapshot.windows and not snapshot.balances and not snapshot.notices:
            lines.append("Quota unavailable")
        if self.problem or snapshot.is_stale(now):
            lines.append(f"Last reported {stamp} · Stale")
        _set_text(self.status, "\n".join(lines))
        layout_dirty = bool(lines) == self.status.isHidden()
        self.status.setVisible(bool(lines))

        if self.perks.display(perks(snapshot, now, failed=bool(self.problem))):
            layout_dirty = True

        expiring = expiring_badge(snapshot, now, failed=bool(self.problem))
        _set_text(self.expiring_badge, expiring or "")
        if bool(expiring) == self.expiring_badge.isHidden():
            self.expiring_badge.setVisible(bool(expiring))
            layout_dirty = True

        if layout_dirty:
            self.layout_changed.emit()


SINGLE_COLUMN_WIDTH = 398
TWO_COLUMN_WIDTH = 756
CHROME_HEIGHT = 84  # Header, margins and a gap to the screen edge.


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
        self.corner = 14 if popup else 0
        if popup:  # Let the rounded corners show what is behind them.
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self._area: QRect | None = None
        outer = QVBoxLayout(self)
        outer.setContentsMargins(12, 10, 12, 12)
        outer.setSpacing(9)

        header = QHBoxLayout()
        glyph = label()
        glyph.setPixmap(tray_icon().pixmap(28, 28))
        header.setSpacing(8)
        header.addWidget(glyph)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(label("Agent Quota", "title"))
        self.updated = label("Checking quota…", "meta")
        names.addWidget(self.updated)
        header.addLayout(names)
        header.addStretch()
        header.addWidget(button("Accounts", self.manage_accounts_requested.emit))
        self.refresh_button = button("Refresh", self.refresh_requested.emit)
        header.addWidget(self.refresh_button)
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
        self.checking: frozenset[str] = frozenset()
        self.sweep_timer = QTimer(self)
        self.sweep_timer.setInterval(FRAME_MS)
        self.sweep_timer.timeout.connect(self._sweep)
        self.cards: dict[str, ProviderCard] = {}
        self.accounts: dict[str, Account] = {}
        self.columns = 1
        self.set_accounts(defaults() if accounts is None else accounts)
        outer.addWidget(self.scroller)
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

    def paintEvent(self, event) -> None:
        # Style sheets do not paint a translucent top-level window's background.
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setBrush(QColor("#0f121a"))
            painter.setPen(QPen(QColor("#2a3040"), 1))
            frame = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
            painter.drawRoundedRect(frame, self.corner, self.corner)

    def show_checking(self, checking: Iterable[str]) -> None:
        """Mark the accounts being read, until each one's result arrives."""
        checking = frozenset(checking) & self.cards.keys()
        for key in self.checking - checking:
            if key in self.cards:
                self.cards[key].set_sweep(None)
        self.checking = checking
        moving = bool(checking) and self.isVisible()
        if moving != self.sweep_timer.isActive():
            if moving:
                self.sweep_timer.start()
            else:
                self.sweep_timer.stop()

    def _sweep(self) -> None:
        if not self.isVisible():
            self.sweep_timer.stop()
            return
        duration = self.style().styleHint(
            QStyle.StyleHint.SH_Widget_Animation_Duration, None, self
        )
        position = time.monotonic() % SWEEP_SECONDS / SWEEP_SECONDS
        for key in self.checking:
            self.cards[key].set_sweep(position if duration > 0 else None)

    def show_updated(self, now: int) -> None:
        if self.checking:
            total = len(self.cards)
            done = total - len(self.checking)
            _set_text(self.updated, f"Checking… {done} of {total} done")
            return
        cards = self.cards.values()
        observed = [card.snapshot.observed_at for card in cards if card.snapshot]
        if not observed:
            _set_text(self.updated, "Checking quota…")
            return
        text = datetime.fromtimestamp(max(observed)).strftime("Updated %-I:%M %p")
        waiting = sum(
            bool(card.problem)
            or (card.snapshot is not None and card.snapshot.is_stale(now))
            for card in cards
        )
        if waiting:
            text += f" · {waiting} out of date"
        _set_text(self.updated, text)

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
        self.scroller.setFixedHeight(
            min(height, max(100, area.height() - CHROME_HEIGHT))
        )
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
        opening = not self.isVisible()
        self.show()
        if opening:
            for card in self.cards.values():
                for row in card.rows:
                    row.bar.animate_from(0)
        self.show_checking(self.checking)
        self.fit_timer.start()
        self.raise_()
        self.activateWindow()
