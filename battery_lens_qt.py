#!/usr/bin/env python3
"""
BatteryLens 2 (PySide6 port, in-progress)

Theme (QSS) and layout structure validated against the approved mockup
(mockup_theme_v1.py). Wired to real data from battery_data.py, real charts
via charts.py + QPixmap, live D-Bus power signals + auto-refresh + resize/
DPI handling, hide/restore sessions, and per-session chart style/
granularity/show-points controls -- functionally on par with the GTK app's
core viewing experience.
"""

import hashlib
import json
import os
import subprocess
import sys
import threading
import urllib.error
import urllib.request

from PySide6.QtCore import Qt, QEvent, QTimer, QObject, Signal, Slot, SLOT
from PySide6.QtGui import QPainter, QPainterPath, QColor, QPixmap, QIcon, QImage, QFontMetrics
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QFrame, QPushButton,
    QVBoxLayout, QHBoxLayout, QScrollArea, QSizePolicy, QStackedWidget,
    QCheckBox, QDialog, QDialogButtonBox, QGraphicsOpacityEffect,
)
from PySide6.QtDBus import QDBusConnection, QDBusInterface, QDBusMessage

import battery_data as data
import charts
from charts import BG, BG2, BG3, TEXT, SUBTEXT, GREAT, GOOD, FAIR, POOR, ACTIVE, RATING_COLORS

GRANULARITY_CHOICES_H = (1, 2, 4)

FULL_EQUIV_TOOLTIP = (
    "Projected 100% → 0% battery life, based on the drain rate actually "
    "observed during active/screen-on time — scaled up if the session "
    "didn't run the full range."
)

VERSION = '0.1.2'
REPO = 'Filoviridae/batterylens2'

ICON_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'batterylens2-icon.png')
# BatteryLens 2's own app id -- distinct from the GTK app's
# io.github.filoviridae.batterylens, so the two are separate entities to
# GNOME/Wayland (taskbar, Alt-tab, app search) even though they currently
# share the same icon artwork. Matching a real installed .desktop file is
# what makes Wayland's app-id-based icon lookup work at all (see
# set_prgname's comment in battery_lens_gtk.py for the GTK equivalent) --
# setup_desktop_integration() below installs that .desktop file + icon
# locally the first time this runs.
DESKTOP_FILE_ID = 'io.github.filoviridae.batterylens2'


class _PowerSignalReceiver(QObject):
    """A plain Python callable can't be a QDBusConnection.connect() slot --
    it needs a real QObject with a @Slot-decorated method matching the
    signal's D-Bus types. This just forwards to a normal callback."""

    def __init__(self, callback):
        super().__init__()
        self._callback = callback

    @Slot(str, 'QVariantMap', 'QStringList')
    def onPropertiesChanged(self, interface, changed, invalidated):
        self._callback()


class _UpdateCheckWorker(QObject):
    """Runs the GitHub releases lookup on a background thread; .emit() on a
    Signal is safe to call cross-thread and queues the connected slot back
    onto this object's (the main GUI thread's) event loop automatically."""

    result = Signal(object, object, object, object)  # latest, notes, installer_url, error

    def check(self):
        try:
            url = f'https://api.github.com/repos/{REPO}/releases/latest'
            req = urllib.request.Request(url, headers={'User-Agent': 'BatteryLens2'})
            with urllib.request.urlopen(req, timeout=8) as resp:
                payload = json.loads(resp.read())
            latest = payload.get('tag_name', '').lstrip('v')
            notes = payload.get('body', '')
            assets = payload.get('assets', [])
            installer_url = next(
                (a['browser_download_url'] for a in assets if a['name'].endswith('.sh')), None)
            self.result.emit(latest, notes, installer_url, None)
        except Exception as e:
            self.result.emit(None, None, None, str(e))


class _ProcessSamplerWorker(QObject):
    """Runs data.get_process_power() (which blocks for ~0.8s while it diffs
    two CPU snapshots) on a background thread, same cross-thread pattern as
    _UpdateCheckWorker."""

    result = Signal(object)

    def sample(self):
        try:
            data_dict = data.get_process_power()
        except Exception as e:
            data_dict = {'error': str(e), 'drain_w': 0, 'total_cpu': 0,
                          'groups': [], 'sampled_at': ''}
        self.result.emit(data_dict)


QSS = """
QMainWindow, MainPanel { background-color: #1C1C1E; color: #FFFFFF; }
QLabel { color: #FFFFFF; background: transparent; }

Sidebar { background-color: #141416; border-right: 1px solid #3A3A3C; }
AppHeader { border-bottom: 1px solid #3A3A3C; background-color: #141416; }
AppName { font-size: 20px; font-weight: 800; color: #FFFFFF; }
HeaderSub { font-size: 12px; color: #8E8E93; }

StatBox { background-color: #2C2C2E; border-radius: 10px; }
StatVal { font-size: 15px; font-weight: 700; color: #FFFFFF; }
StatLbl { font-size: 9px; color: #8E8E93; }

SectionHeader { font-size: 10px; font-weight: 700; color: #8E8E93; background-color: #141416; }

SessionRow { background-color: #2C2C2E; border-radius: 12px; }
SessionRow:hover { background-color: #3A3A3C; }
SessionDate { font-size: 13px; font-weight: 600; color: #FFFFFF; }
SessionTime { font-size: 11px; color: #8E8E93; }
SessionDuration { font-size: 15px; font-weight: 700; }
SessionRange { font-size: 10px; color: #8E8E93; }
ActiveBadge {
    background-color: rgba(0,122,255,0.15);
    border-radius: 6px;
    font-size: 10px;
    color: #007AFF;
    font-weight: 600;
    padding: 2px 8px;
}
ColorDot { border-radius: 4px; }

TabBar { background-color: #1C1C1E; border-bottom: 1px solid #3A3A3C; }
TabBtn {
    background: none;
    border: none;
    border-bottom: 2px solid transparent;
    color: #8E8E93;
    font-size: 13px;
    font-weight: 600;
    padding: 12px 16px;
}
TabBtn:hover { color: #FFFFFF; }
TabBtn[active="true"] { color: #FFFFFF; border-bottom: 2px solid #007AFF; }

DetailTitle { font-size: 26px; font-weight: 800; }
DetailSubtitle { font-size: 13px; color: #8E8E93; }
DetailHeader { border-bottom: 1px solid #3A3A3C; background-color: #1C1C1E; }

StatCard { background-color: #2C2C2E; border-radius: 14px; }
StatCardVal { font-size: 22px; font-weight: 700; }
StatCardLbl { font-size: 10px; color: #8E8E93; }

ChartCard { background-color: #2C2C2E; border-radius: 14px; }
ChartLabel { font-size: 11px; font-weight: 600; color: #8E8E93; }
ChartPlaceholder { background-color: #232326; border-radius: 8px; color: #6E6E7A; font-size: 12px; }

BatStrip { background-color: #2C2C2E; border-radius: 14px; }
BatModel { font-size: 13px; font-weight: 600; color: #FFFFFF; }
BatDetail { font-size: 11px; color: #8E8E93; }
BatPct { font-size: 22px; font-weight: 800; color: #FFFFFF; }

StyleToggleBtn {
    background: none;
    border: none;
    border-radius: 6px;
    color: #8E8E93;
    font-size: 11px;
    font-weight: 600;
    padding: 3px 10px;
}
StyleToggleBtn:hover { color: #FFFFFF; }
StyleToggleBtn[active="true"] {
    background-color: rgba(0,122,255,0.15);
    color: #007AFF;
}

HideBtn {
    background: none;
    border: none;
    color: #8E8E93;
    font-size: 12px;
    padding: 0px 4px;
}
HideBtn:hover { color: #FFFFFF; }

RestoreFooter { background-color: #141416; border-top: 1px solid #3A3A3C; }
RestoreBtn {
    background-color: #2C2C2E;
    border: none;
    border-radius: 8px;
    color: #8E8E93;
    font-size: 11px;
    font-weight: 600;
    padding: 6px 12px;
}
RestoreBtn:hover { background-color: #3A3A3C; color: #FFFFFF; }

UpdateBtn {
    background: none;
    border: none;
    border-radius: 8px;
    color: #8E8E93;
    font-size: 11px;
    padding: 4px 10px;
}
UpdateBtn:hover { background-color: #2C2C2E; color: #FFFFFF; }

/* ── Power Usage tab ── */
ProcDrainBadge { font-size: 15px; font-weight: 700; }
ProcNotice { font-size: 11px; color: #8E8E93; }
ProcGroupCard { background-color: #2C2C2E; border-radius: 14px; }
ProcGroupHeaderBtn {
    background: none;
    border: none;
    border-radius: 14px;
    text-align: left;
    padding: 10px 14px;
}
ProcGroupHeaderBtn:hover { background-color: #3A3A3C; }
ProcLabel { font-size: 13px; font-weight: 600; color: #FFFFFF; }
ProcCpuPct { font-size: 12px; color: #8E8E93; }
ProcWatts { font-size: 12px; font-weight: 700; }
ProcDetail { background: none; }
ProcPidRow { font-size: 11px; color: #8E8E93; }
ProcTabsCaption { font-size: 10px; font-weight: 700; color: #8E8E93; }
ProcTabChip {
    background-color: #3A3A3C;
    border-radius: 6px;
}
ProcTabChipLabel { font-size: 11px; color: #C7C7CC; background: none; }
ProcTabChipClose {
    background: none;
    border: none;
    color: #8E8E93;
    font-size: 11px;
    font-weight: 700;
    padding: 0px 4px;
}
ProcTabChipClose:hover { color: #FF3B30; }
ProcRefreshBtn {
    background: none;
    border: none;
    color: #8E8E93;
    font-size: 12px;
    font-weight: 600;
    padding: 4px 10px;
    border-radius: 8px;
}
ProcRefreshBtn:hover { background-color: #2C2C2E; color: #FFFFFF; }

QCheckBox { color: #8E8E93; font-size: 11px; }

QScrollBar:vertical {
    background: #1C1C1E;
    width: 10px;
    margin: 0;
}
QScrollBar::handle:vertical {
    background: #3A3A3C;
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::handle:vertical:hover { background: #4A4A4E; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
    background: none;
    border: none;
}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical { background: none; }
"""


# ── tiny widget subclasses so QSS type-selectors can target them
# (mirrors GTK's named CSS nodes / style classes) ────────────────────────────
class Sidebar(QWidget): pass
class AppHeader(QWidget): pass
class AppName(QLabel): pass
class HeaderSub(QLabel): pass
class StatBox(QFrame): pass
class StatVal(QLabel): pass
class StatLbl(QLabel): pass
class SectionHeader(QLabel): pass
class SessionRow(QFrame): pass
class SessionDate(QLabel): pass
class SessionTime(QLabel): pass
class SessionDuration(QLabel): pass
class SessionRange(QLabel): pass
class ActiveBadge(QLabel): pass
class ColorDot(QFrame): pass
class MainPanel(QWidget): pass
class TabBar(QWidget): pass
class TabBtn(QPushButton): pass
class DetailHeader(QWidget): pass
class DetailTitle(QLabel): pass
class DetailSubtitle(QLabel): pass
class StatCard(QFrame): pass
class StatCardVal(QLabel): pass
class StatCardLbl(QLabel): pass
class ChartCard(QFrame): pass
class ChartLabel(QLabel): pass
class ChartPlaceholder(QLabel): pass
class ChartImage(QLabel): pass
class StyleToggleBtn(QPushButton): pass
class HideBtn(QPushButton): pass
class RestoreFooter(QWidget): pass
class RestoreBtn(QPushButton): pass
class UpdateBtn(QPushButton): pass
class ProcDrainBadge(QLabel): pass
class ProcNotice(QLabel): pass
class ProcGroupCard(QFrame): pass
class ProcGroupHeaderBtn(QPushButton): pass
class ProcLabel(QLabel): pass
class ProcCpuPct(QLabel): pass
class ProcWatts(QLabel): pass
class ProcDetail(QWidget): pass
class ProcPidRow(QLabel): pass
class ProcTabsCaption(QLabel): pass
class ProcTabChip(QFrame): pass
class ProcTabChipLabel(QLabel): pass
class ProcTabChipClose(QPushButton): pass
class ProcRefreshBtn(QPushButton): pass


def _repolish(widget):
    """Qt doesn't re-evaluate a QSS property selector (e.g. [active="true"])
    just because setProperty() changed the value -- the style sheet cache
    needs an explicit unpolish/polish to notice."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class ScrollContent(QWidget):
    """A QScrollArea's content widget, painted with an explicit opaque dark
    background via a direct paintEvent override -- neither setStyleSheet
    (breaks type-selector QSS resolution, e.g. StatCard/ChartCard, for
    descendants once any ancestor inside a QScrollArea has one) nor
    setAutoFillBackground+QPalette (empirically still let the viewport's
    light default show through/over children in this app) held up here.
    Needed because the viewport otherwise paints through with the
    palette's light default, visible as a stray white background once
    content is scrollable."""

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(BG))


def _pixmap_from_png_bytes(png_bytes):
    """Qt-side equivalent of the GTK port's _pixbuf_from_png_bytes -- charts.py
    hands back toolkit-agnostic PNG bytes, this wraps them as a QPixmap."""
    pixmap = QPixmap()
    pixmap.loadFromData(png_bytes)
    return pixmap
class BatStrip(QFrame): pass
class BatModel(QLabel): pass
class BatDetail(QLabel): pass
class BatPct(QLabel): pass


class BattBar(QWidget):
    """Pill-shaped bar showing a session's start % (translucent) and end %
    (solid) fill, ported from the GTK version's cairo-drawn _draw_batt_bar.
    Clipping to a rounded-rect path does the same job as that function's
    manual arc math, since any rect drawn inside the clip is automatically
    capped by the pill's rounded ends."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(24)
        self._start_pct = 100
        self._end_pct = 80
        self._color = ACTIVE

    def set_levels(self, start_pct, end_pct, color):
        self._start_pct = start_pct
        self._end_pct = end_pct
        self._color = color
        self.update()

    def paintEvent(self, event):
        w, h = self.width(), self.height()
        r = h / 2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        pill = QPainterPath()
        pill.addRoundedRect(0, 0, w, h, r, r)
        painter.setClipPath(pill)

        painter.fillRect(0, 0, w, h, QColor(BG3))

        color = QColor(self._color)
        start_w = w * self._start_pct / 100
        translucent = QColor(color)
        translucent.setAlphaF(0.35)
        painter.fillRect(0, 0, start_w, h, translucent)

        end_w = w * self._end_pct / 100
        painter.fillRect(0, 0, end_w, h, color)


class ProcUsageBar(QWidget):
    """Small pill-shaped bar for a single process group's CPU share, same
    rounded-rect-clip technique as BattBar but a single fraction fill
    instead of start/end levels."""

    def __init__(self):
        super().__init__()
        self.setFixedSize(90, 6)
        self._frac = 0.0
        self._color = GOOD

    def set_value(self, frac, color):
        self._frac = max(0.0, min(1.0, frac))
        self._color = color
        self.update()

    def paintEvent(self, event):
        w, h = self.width(), self.height()
        r = h / 2
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)

        pill = QPainterPath()
        pill.addRoundedRect(0, 0, w, h, r, r)
        painter.setClipPath(pill)

        painter.fillRect(0, 0, w, h, QColor(BG3))
        fill_w = w * self._frac
        if fill_w > 0:
            painter.fillRect(0, 0, fill_w, h, QColor(self._color))


def _rating_color(s):
    return RATING_COLORS.get('active' if s.get('active') else s['usage_rating'], GOOD)


def stat_card(val, lbl, color=None):
    card = StatCard()
    lay = QVBoxLayout(card)
    lay.setContentsMargins(16, 14, 16, 14)
    v = StatCardVal(val)
    if color:
        v.setStyleSheet(f'color: {color};')
    lay.addWidget(v)
    lay.addWidget(StatCardLbl(lbl))
    return card


class BatteryLensWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle('BatteryLens 2')
        self.resize(1180, 720)
        # Kept low enough that GNOME's edge-tiling (snapping to half the
        # screen) isn't refused for exceeding the window's minimum size --
        # mirrors the same fix in battery_lens_gtk.py's set_size_request.
        self.setMinimumSize(640, 480)

        self._sessions, self._charging = data._read_upower_history()
        self._bat_info = data.get_battery_info()
        self._chart_prefs = data.load_chart_prefs()
        self._hidden_ts = data.load_hidden_ts()
        self._hidden_idxs = data.resolve_hidden_idxs(self._sessions, self._hidden_ts)
        self._selected_idx = None
        self._had_active = any(s.get('active') for s in self._sessions)
        self._show_data_points = False
        self._detail_chart_meta = None
        self._dpi = 150
        self._power_signal_receiver = None

        self._proc_expanded = set()
        self._proc_sampling_inflight = False
        self._proc_have_data = False
        self._proc_worker = None
        # label -> {'group': last-known group dict, 'misses': consecutive
        # samples it's been absent}. Lets a group that drops out for one
        # refresh stay on screen (dimmed) instead of vanishing outright --
        # see _render_processes.
        self._proc_stale = {}
        # (browser_label, title, url) keys the user has dismissed from a
        # browser's tab list in the UI -- doesn't close the real tab, just
        # stops us from re-showing that entry (see _tab_key / _build_proc_row).
        # Persisted to disk so a dismissal survives an app restart.
        self._proc_dismissed_tabs = data.load_dismissed_proc_tabs()
        self._proc_refresh_timer = QTimer(self)
        self._proc_refresh_timer.timeout.connect(self._refresh_processes)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._build_sidebar())
        root.addWidget(self._build_main_panel(), stretch=1)
        self.setCentralWidget(central)

        if self._sessions:
            active_s = next((i for i, s in enumerate(self._sessions) if s.get('active')), None)
            self._show_session_detail(active_s if active_s is not None else len(self._sessions) - 1)
        else:
            self._switch_tab('overview')

        # ── Live updates: D-Bus signal (instant) + poll timer (fallback) ──
        self._live_refresh_timer = QTimer(self)
        self._live_refresh_timer.setSingleShot(True)
        self._live_refresh_timer.timeout.connect(self._live_refresh_now)
        self._setup_live_power_signals()

        self._auto_refresh_timer = QTimer(self)
        self._auto_refresh_timer.timeout.connect(self._auto_refresh)
        self._auto_refresh_timer.start(300_000)  # 5 min fallback, mirrors the GTK version

        # ── Resize -> debounced chart re-render (matches GTK's configure-event) ──
        self._resize_debounce_timer = QTimer(self)
        self._resize_debounce_timer.setSingleShot(True)
        self._resize_debounce_timer.timeout.connect(self._rerender_visible_charts)

    # ── Sidebar ──────────────────────────────────────────────────────────
    def _build_sidebar(self):
        sb = Sidebar()
        sb.setFixedWidth(300)
        lay = QVBoxLayout(sb)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        header = AppHeader()
        hlay = QVBoxLayout(header)
        hlay.setContentsMargins(20, 20, 20, 12)

        name_row = QHBoxLayout()
        name_row.setSpacing(8)
        icon_lbl = QLabel()
        if os.path.exists(ICON_PATH):
            icon_pixmap = QPixmap(ICON_PATH).scaled(
                28, 28, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            icon_lbl.setPixmap(icon_pixmap)
        name_row.addWidget(icon_lbl)
        name_row.addWidget(AppName('BatteryLens 2'))
        name_row.addStretch()
        hlay.addLayout(name_row)

        sub_row = QHBoxLayout()
        self._header_sub = HeaderSub('Loading…')
        sub_row.addWidget(self._header_sub)
        sub_row.addStretch()
        self._update_btn = UpdateBtn('⟳ Check for updates')
        self._update_btn.setCursor(Qt.PointingHandCursor)
        self._update_btn.clicked.connect(self._on_check_update)
        sub_row.addWidget(self._update_btn)
        hlay.addLayout(sub_row)
        lay.addWidget(header)

        stats = QWidget()
        slay = QHBoxLayout(stats)
        slay.setContentsMargins(10, 10, 10, 10)
        slay.setSpacing(4)
        self._stat_avg_box, self._stat_avg_val = self._stat_box_with_ref('', 'Avg Life')
        self._stat_avg_box.setToolTip(FULL_EQUIV_TOOLTIP)
        self._stat_best_box, self._stat_best_val = self._stat_box_with_ref('', 'Best')
        self._stat_sessions_box, self._stat_sessions_val = self._stat_box_with_ref('', 'Sessions')
        slay.addWidget(self._stat_avg_box)
        slay.addWidget(self._stat_best_box)
        slay.addWidget(self._stat_sessions_box)
        lay.addWidget(stats)

        lay.addWidget(SectionHeader('Charge Sessions'))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setStyleSheet('background-color: #141416; border: none;')
        inner = QWidget()
        inner.setStyleSheet('background-color: #141416;')
        self._session_list_layout = QVBoxLayout(inner)
        self._session_list_layout.setContentsMargins(10, 4, 10, 10)
        self._session_list_layout.setSpacing(6)
        scroll.setWidget(inner)
        lay.addWidget(scroll, stretch=1)

        footer = RestoreFooter()
        flay = QVBoxLayout(footer)
        flay.setContentsMargins(6, 6, 6, 6)
        self._restore_btn = RestoreBtn('')
        self._restore_btn.setCursor(Qt.PointingHandCursor)
        self._restore_btn.clicked.connect(self._show_restore_dialog)
        self._restore_btn.hide()
        flay.addWidget(self._restore_btn)
        lay.addWidget(footer)

        self._populate_session_rows()
        self._update_sidebar_stats()
        self._update_restore_button()

        return sb

    def _stat_box_with_ref(self, val, lbl):
        box = StatBox()
        box.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        blay = QVBoxLayout(box)
        blay.setContentsMargins(10, 8, 10, 8)
        blay.setSpacing(2)
        val_lbl = StatVal(val)
        blay.addWidget(val_lbl)
        blay.addWidget(StatLbl(lbl))
        return box, val_lbl

    def _visible_indices(self):
        return [i for i in range(len(self._sessions)) if i not in self._hidden_idxs]

    def _update_sidebar_stats(self):
        visible = [self._sessions[i] for i in self._visible_indices()]
        completed = [s for s in visible if not s.get('active')]

        avg_h = (sum(s['full_equiv_h'] for s in completed) / len(completed)
                 if completed else 0)
        best = max((s['full_equiv_h'] for s in completed), default=0)

        self._stat_avg_val.setText(data.fmt_duration(avg_h) if avg_h else '—')
        self._stat_best_val.setText(data.fmt_duration(best) if best else '—')
        self._stat_sessions_val.setText(str(len(completed)))

        self._header_sub.setText(
            f'{len(completed)} sessions tracked' if completed else 'No history yet')

    def _populate_session_rows(self):
        layout = self._session_list_layout
        while layout.count():
            item = layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        visible_indices = self._visible_indices()
        # Newest first, matching the GTK sidebar's ordering
        for idx in reversed(visible_indices):
            layout.addWidget(self._session_row(self._sessions[idx], idx))
        if not visible_indices:
            msg = 'No sessions visible' if self._sessions else 'No history yet'
            no_data = QLabel(msg)
            no_data.setStyleSheet(f'color: {SUBTEXT}; font-size: 12px;')
            layout.addWidget(no_data)
        layout.addStretch()

    def _session_row(self, s, idx):
        row = SessionRow()
        row.setCursor(Qt.PointingHandCursor)
        color = _rating_color(s)
        outer = QVBoxLayout(row)
        outer.setContentsMargins(12, 10, 12, 10)
        outer.setSpacing(4)

        if s.get('active'):
            outer.addWidget(ActiveBadge('● Currently discharging'))

        inner = QHBoxLayout()
        inner.setSpacing(8)

        dot = ColorDot()
        dot.setFixedSize(8, 8)
        dot.setStyleSheet(f'background-color: {color}; border-radius: 4px;')
        inner.addWidget(dot)

        left = QVBoxLayout()
        left.setSpacing(1)
        date_lbl = 'Now' if s.get('active') else s['start'].strftime('%-I:%M %p')
        left.addWidget(SessionDate(date_lbl))
        time_lbl = SessionTime('')
        # The sidebar is narrow and this row also has to fit a sparkline and
        # a duration/range column -- elide rather than let the full range
        # text force the row to squeeze everything else (matches the GTK
        # version's own aggressive ellipsize+width_chars(8) truncation here).
        full_time_str = data.fmt_time_range(s['start'], s['end'])
        elided = QFontMetrics(time_lbl.font()).elidedText(full_time_str, Qt.ElideRight, 88)
        time_lbl.setText(elided)
        time_lbl.setToolTip(full_time_str)
        left.addWidget(time_lbl)
        inner.addLayout(left)

        png_bytes = charts.make_sparkline_png(s)
        if png_bytes:
            spark_pixmap = _pixmap_from_png_bytes(png_bytes)
            spark_lbl = QLabel()
            spark_lbl.setPixmap(spark_pixmap.scaled(
                44, 18, Qt.KeepAspectRatio, Qt.SmoothTransformation))
            inner.addWidget(spark_lbl)

        inner.addStretch()

        right = QVBoxLayout()
        right.setSpacing(1)
        dur = SessionDuration(data.fmt_duration(s.get('active_h', s['duration_h'])))
        dur.setStyleSheet(f'color: {color};')
        dur.setAlignment(Qt.AlignRight)
        rng = SessionRange(f"{s['start_pct']}% → {s['end_pct']}%")
        rng.setAlignment(Qt.AlignRight)
        right.addWidget(dur)
        right.addWidget(rng)
        inner.addLayout(right)

        hide_btn = HideBtn('✕')
        hide_btn.setCursor(Qt.PointingHandCursor)
        hide_btn.setFixedSize(18, 18)
        hide_btn.clicked.connect(lambda _=False, i=idx: self._on_hide_session(i))
        inner.addWidget(hide_btn)

        outer.addLayout(inner)

        row.mousePressEvent = lambda ev, i=idx: self._on_session_activated(i)
        return row

    def _on_hide_session(self, idx):
        s = self._sessions[idx]
        self._hidden_ts.add(int(s['start_ts']))
        data.save_hidden_ts(self._hidden_ts)
        self._hidden_idxs = data.resolve_hidden_idxs(self._sessions, self._hidden_ts)
        if self._selected_idx == idx:
            self._selected_idx = None
            self._switch_tab('overview')
        self._populate_session_rows()
        self._update_sidebar_stats()
        self._update_restore_button()
        self._refresh_overview_chart()

    def _update_restore_button(self):
        n = len(self._hidden_idxs)
        if n:
            self._restore_btn.setText(f'↩ Restore hidden session{"s" if n > 1 else ""} ({n})')
            self._restore_btn.show()
        else:
            self._restore_btn.hide()

    def _show_restore_dialog(self):
        hidden = [(i, self._sessions[i]) for i in sorted(self._hidden_idxs)]
        if not hidden:
            return

        dialog = QDialog(self)
        dialog.setWindowTitle('Restore Hidden Sessions')
        dialog.resize(420, 320)
        dialog.setStyleSheet(f'background-color: {BG2}; color: {TEXT};')
        vlay = QVBoxLayout(dialog)
        vlay.addWidget(QLabel('Click Restore on a session to bring it back:'))

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        inner = QWidget()
        ilay = QVBoxLayout(inner)
        ilay.setSpacing(6)
        for i, s in hidden:
            row = QWidget()
            rlay = QHBoxLayout(row)
            rlay.setContentsMargins(4, 4, 4, 4)
            date_lbl = QLabel(s['start'].strftime('%b %-d, %Y  %-I:%M %p'))
            dur_lbl = QLabel(data.fmt_duration(s.get('active_h', s['duration_h'])))
            color = RATING_COLORS.get(s['usage_rating'], GOOD)
            dur_lbl.setStyleSheet(f'color: {color};')
            restore_btn = QPushButton('Restore')
            restore_btn.setCursor(Qt.PointingHandCursor)
            restore_btn.clicked.connect(lambda _=False, idx=i, d=dialog: self._do_restore(idx, d))
            rlay.addWidget(date_lbl, stretch=1)
            rlay.addWidget(dur_lbl)
            rlay.addWidget(restore_btn)
            ilay.addWidget(row)
        ilay.addStretch()
        scroll.setWidget(inner)
        vlay.addWidget(scroll, stretch=1)

        btns = QDialogButtonBox(QDialogButtonBox.Close)
        btns.rejected.connect(dialog.close)
        vlay.addWidget(btns)

        dialog.exec()

    def _do_restore(self, idx, dialog):
        s = self._sessions[idx]
        self._hidden_ts.discard(int(s['start_ts']))
        data.save_hidden_ts(self._hidden_ts)
        self._hidden_idxs = data.resolve_hidden_idxs(self._sessions, self._hidden_ts)
        self._populate_session_rows()
        self._update_sidebar_stats()
        self._update_restore_button()
        self._refresh_overview_chart()
        # Simpler to close + let the user reopen than live-update this list
        dialog.close()

    # ── Check for updates ───────────────────────────────────────────────
    def _on_check_update(self):
        self._update_btn.setEnabled(False)
        self._update_btn.setText('Checking…')
        worker = _UpdateCheckWorker()
        worker.result.connect(self._show_update_result)
        self._update_worker = worker  # keep a reference so it isn't GC'd mid-check
        threading.Thread(target=worker.check, daemon=True).start()

    def _show_update_result(self, latest, notes, installer_url, error):
        self._update_btn.setEnabled(True)
        self._update_btn.setText('⟳ Check for updates')

        if error:
            self._show_message_dialog('Update check failed', f'Could not reach GitHub: {error}')
            return

        def ver_tuple(v):
            try:
                return tuple(int(x) for x in v.split('.'))
            except Exception:
                return (0,)

        if ver_tuple(latest) <= ver_tuple(VERSION):
            self._show_message_dialog(
                'BatteryLens 2 is up to date', f'You are running v{VERSION} (latest).')
            return

        dialog = QDialog(self)
        dialog.setWindowTitle('Update Available')
        dialog.resize(460, 320)
        dialog.setStyleSheet(f'background-color: {BG2}; color: {TEXT};')
        vlay = QVBoxLayout(dialog)
        vlay.addWidget(QLabel(f'BatteryLens v{latest} is available'))
        vlay.addWidget(QLabel(f'You have BatteryLens 2 v{VERSION} (PySide6 build)'))

        if notes:
            notes_lbl = QLabel(notes[:500])
            notes_lbl.setWordWrap(True)
            notes_lbl.setStyleSheet(f'color: {SUBTEXT};')
            vlay.addWidget(notes_lbl)

        stub_lbl = QLabel(
            "BatteryLens 2 doesn't have an automatic installer yet -- pull "
            "the latest source or grab the release from GitHub manually.")
        stub_lbl.setWordWrap(True)
        stub_lbl.setStyleSheet(f'color: {SUBTEXT}; font-style: italic;')
        vlay.addWidget(stub_lbl)

        btns = QDialogButtonBox(QDialogButtonBox.Close)
        btns.rejected.connect(dialog.close)
        vlay.addWidget(btns)
        dialog.exec()

    def _show_message_dialog(self, title, message):
        dialog = QDialog(self)
        dialog.setWindowTitle(title)
        # A word-wrapped QLabel has no width to wrap against until the
        # dialog itself has one, so without this the sizeHint collapses to
        # a near-zero-width dialog -- same fix as the Update Available
        # dialog's explicit resize(), just narrower since this one's
        # message is always short.
        dialog.setMinimumWidth(360)
        dialog.setStyleSheet(f'background-color: {BG2}; color: {TEXT};')
        vlay = QVBoxLayout(dialog)
        lbl = QLabel(message)
        lbl.setWordWrap(True)
        vlay.addWidget(lbl)
        btns = QDialogButtonBox(QDialogButtonBox.Ok)
        btns.accepted.connect(dialog.accept)
        vlay.addWidget(btns)
        dialog.exec()

    # ── Main panel ───────────────────────────────────────────────────────
    def _build_main_panel(self):
        mp = MainPanel()
        lay = QVBoxLayout(mp)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        tabbar = TabBar()
        tlay = QHBoxLayout(tabbar)
        tlay.setContentsMargins(12, 0, 12, 0)
        tlay.setSpacing(4)
        self._tab_overview = TabBtn('Overview')
        self._tab_overview.setProperty('active', 'true')
        self._tab_overview.clicked.connect(lambda: self._switch_tab('overview'))
        self._tab_processes = TabBtn('Power Usage')
        self._tab_processes.clicked.connect(lambda: self._switch_tab('processes'))
        tlay.addWidget(self._tab_overview)
        tlay.addWidget(self._tab_processes)
        tlay.addStretch()
        lay.addWidget(tabbar)

        self._stack = QStackedWidget()
        self._overview_page = self._build_overview_page()
        self._detail_page, self._detail_widgets = self._build_detail_page()
        self._processes_page = self._build_processes_page()
        self._stack.addWidget(self._overview_page)
        self._stack.addWidget(self._detail_page)
        self._stack.addWidget(self._processes_page)
        # Central place to keep the tab bar's active state in sync and to
        # start/stop the process sampler -- fires no matter which code path
        # changed pages (tab click, session-row click, restore, etc.), so
        # none of those call sites need to know about the sampler.
        self._stack.currentChanged.connect(self._on_stack_page_changed)
        lay.addWidget(self._stack, stretch=1)

        return mp

    def _build_overview_page(self):
        content = ScrollContent()
        lay = QVBoxLayout(content)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(12)

        strip = BatStrip()
        stlay = QHBoxLayout(strip)
        stlay.setContentsMargins(16, 12, 16, 12)
        left = QVBoxLayout()
        self._bat_model_lbl = BatModel('')
        self._bat_detail_lbl = BatDetail('')
        left.addWidget(self._bat_model_lbl)
        left.addWidget(self._bat_detail_lbl)
        stlay.addLayout(left)
        stlay.addStretch()
        self._bat_pct_lbl = BatPct('')
        stlay.addWidget(self._bat_pct_lbl)
        self._bat_strip = strip
        lay.addWidget(strip)

        chart = ChartCard()
        chlay = QVBoxLayout(chart)
        chlay.setContentsMargins(16, 16, 16, 16)
        self._overview_img = ChartImage()
        self._overview_img.setAlignment(Qt.AlignCenter)
        # A QLabel's pixmap otherwise becomes its minimumSizeHint, which
        # propagates straight up and pins the whole window's minimum width
        # to whatever the chart was last rendered at -- exactly the bug
        # battery_lens_gtk.py's _capped_image_wrapper fixed for GTK, just
        # via Qt's equivalent knob (setMinimumWidth) instead of a
        # ScrolledWindow trick.
        self._overview_img.setMinimumWidth(1)
        chlay.addWidget(self._overview_img)
        lay.addWidget(chart)

        lay.addStretch()
        self._update_overview_bat_strip()
        self._refresh_overview_chart()

        # See the matching comment in _build_detail_page -- without this, a
        # shorter (non-fullscreen) window silently clips this content
        # instead of scrolling it.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(content)
        return scroll

    def _update_overview_bat_strip(self):
        if not self._bat_info:
            self._bat_strip.hide()
            return
        self._bat_strip.show()
        self._bat_model_lbl.setText(self._bat_info['model'])
        self._bat_detail_lbl.setText(f"{self._bat_info['technology']} · {self._bat_info['status']}")
        self._bat_pct_lbl.setText(f"{self._bat_info['capacity']}%")

    def _refresh_overview_chart(self):
        visible = [self._sessions[i] for i in self._visible_indices()]
        png_bytes = charts.make_overview_png(visible, dpi=self._dpi)
        if png_bytes:
            self._overview_img.setText('')
            scaled = _pixmap_from_png_bytes(png_bytes).scaledToWidth(
                self._chart_display_width(), Qt.SmoothTransformation)
            # A plain minimumHeight floor doesn't stop sibling widgets from
            # squeezing this label a few px shorter than its own pixmap,
            # silently clipping the top/bottom of the chart (the y-axis
            # 100% label, date text, etc.) -- fixing the height to exactly
            # match the pixmap removes the ambiguity. Safe now that the
            # page scrolls if there isn't room, instead of squeezing.
            self._overview_img.setFixedHeight(scaled.height())
            self._overview_img.setPixmap(scaled)
        else:
            self._overview_img.setMaximumHeight(16777215)  # undo any earlier setFixedHeight
            self._overview_img.setPixmap(QPixmap())
            self._overview_img.setText('No completed sessions yet')
            self._overview_img.setStyleSheet(f'color: {SUBTEXT}; font-size: 12px;')
            self._overview_img.setMinimumHeight(220)

    def _build_detail_page(self):
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        header = DetailHeader()
        hlay = QHBoxLayout(header)
        hlay.setContentsMargins(28, 24, 28, 16)
        hlay.setSpacing(16)

        icon_lbl = QLabel('⚡')
        icon_lbl.setStyleSheet('font-size: 22px;')
        hlay.addWidget(icon_lbl)

        text_box = QVBoxLayout()
        text_box.setSpacing(2)
        title = DetailTitle('')
        subtitle = DetailSubtitle('')
        title.setWordWrap(True)
        subtitle.setWordWrap(True)
        text_box.addWidget(title)
        text_box.addWidget(subtitle)
        hlay.addLayout(text_box, 1)

        lag_note = QLabel('Data may lag several minutes')
        lag_note.setWordWrap(True)
        lag_note.setMaximumWidth(120)
        lag_note.setStyleSheet(f'color: {SUBTEXT}; font-size: 11px;')
        lag_note.hide()
        hlay.addWidget(lag_note)

        lay.addWidget(header)

        body = ScrollContent()
        blay = QVBoxLayout(body)
        blay.setContentsMargins(24, 16, 24, 24)
        blay.setSpacing(12)

        cards_row = QHBoxLayout()
        equiv_card, equiv_val = self._labeled_stat_card(
            'Full-charge equiv. (active)', tooltip=FULL_EQUIV_TOOLTIP)
        drain_card, drain_val = self._labeled_stat_card('Battery drained')
        rating_card, rating_val = self._labeled_stat_card('Rating')
        cards_row.addWidget(equiv_card)
        cards_row.addWidget(drain_card)
        cards_row.addWidget(rating_card)
        blay.addLayout(cards_row)

        batt_card = ChartCard()
        batt_lay = QVBoxLayout(batt_card)
        batt_lay.setContentsMargins(16, 12, 16, 12)
        batt_lay.setSpacing(6)
        batt_lay.addWidget(ChartLabel('Battery used this session'))
        batt_bar = BattBar()
        batt_lay.addWidget(batt_bar)
        batt_labels_row = QHBoxLayout()
        batt_start_lbl = QLabel('')
        batt_start_lbl.setStyleSheet(f'color: {SUBTEXT}; font-size: 11px;')
        batt_end_lbl = QLabel('')
        batt_end_lbl.setStyleSheet(f'color: {SUBTEXT}; font-size: 11px;')
        batt_labels_row.addWidget(batt_start_lbl)
        batt_labels_row.addStretch()
        batt_labels_row.addWidget(batt_end_lbl)
        batt_lay.addLayout(batt_labels_row)
        blay.addWidget(batt_card)

        chart = ChartCard()
        chlay = QVBoxLayout(chart)
        chlay.setContentsMargins(16, 16, 16, 16)
        chart_hdr_row = QHBoxLayout()
        chart_lbl = ChartLabel('Battery level over time')
        chart_hdr_row.addWidget(chart_lbl, 1)
        chart_hover_lbl = ChartLabel('')
        chart_hover_lbl.setAlignment(Qt.AlignRight)
        chart_hdr_row.addWidget(chart_hover_lbl)
        chlay.addLayout(chart_hdr_row)

        # Chart style toggle -- per-session (persisted in chart_prefs.json,
        # keyed by session start_ts), not an app-wide setting: each session
        # can use whichever of line/bar (and, for bar, bucket size) suits it.
        style_row = QHBoxLayout()
        style_row.setSpacing(6)
        style_line_btn = StyleToggleBtn('Line')
        style_bar_btn = StyleToggleBtn('Bar')
        style_line_btn.setCursor(Qt.PointingHandCursor)
        style_bar_btn.setCursor(Qt.PointingHandCursor)
        style_line_btn.clicked.connect(lambda: self._set_chart_style('line'))
        style_bar_btn.clicked.connect(lambda: self._set_chart_style('bar'))
        style_row.addWidget(style_line_btn)
        style_row.addWidget(style_bar_btn)

        gran_box = QWidget()
        gran_lay = QHBoxLayout(gran_box)
        gran_lay.setContentsMargins(0, 0, 0, 0)
        gran_lay.setSpacing(4)
        gran_btns = {}
        for gh in GRANULARITY_CHOICES_H:
            gbtn = StyleToggleBtn(f'{gh}h')
            gbtn.setCursor(Qt.PointingHandCursor)
            gbtn.clicked.connect(lambda _=False, gh=gh: self._set_chart_granularity(gh))
            gran_btns[gh] = gbtn
            gran_lay.addWidget(gbtn)
        style_row.addSpacing(10)
        style_row.addWidget(gran_box)
        style_row.addStretch()
        chlay.addLayout(style_row)

        chart_img = ChartImage()
        chart_img.setAlignment(Qt.AlignCenter)
        chart_img.setMinimumHeight(220)
        # See the matching comment in _build_overview_page -- without this,
        # the pixmap's width becomes the window's hard minimum width and
        # GNOME's edge-tiling refuses to snap the window.
        chart_img.setMinimumWidth(1)
        chart_img.setMouseTracking(True)
        chart_img.installEventFilter(self)
        chlay.addWidget(chart_img)
        blay.addWidget(chart)

        points_row = QHBoxLayout()
        points_card, points_val = self._labeled_stat_card('Data points recorded')
        points_row.addWidget(points_card, 1)
        show_points_check = QCheckBox('Show points')
        show_points_check.toggled.connect(self._on_toggle_show_points)
        points_row.addWidget(show_points_check)
        blay.addLayout(points_row)

        blay.addStretch()

        # Wrapped in a scroll area so a shorter (non-fullscreen) window
        # scrolls the body instead of silently clipping it at the window
        # edge -- matches GTK's _build_detail_page, which wraps this same
        # content in a Gtk.ScrolledWindow while keeping the header fixed.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(body)
        lay.addWidget(scroll, stretch=1)

        widgets = dict(
            title=title, subtitle=subtitle, lag_note=lag_note,
            equiv_val=equiv_val, drain_val=drain_val, rating_val=rating_val,
            chart_lbl=chart_lbl, chart_img=chart_img, chart_hover_lbl=chart_hover_lbl,
            batt_bar=batt_bar, batt_start_lbl=batt_start_lbl, batt_end_lbl=batt_end_lbl,
            style_line_btn=style_line_btn, style_bar_btn=style_bar_btn,
            gran_box=gran_box, gran_btns=gran_btns, show_points_check=show_points_check,
            points_val=points_val,
        )
        return page, widgets

    def _labeled_stat_card(self, lbl_text, tooltip=None):
        card = StatCard()
        lay = QVBoxLayout(card)
        lay.setContentsMargins(16, 14, 16, 14)
        val = StatCardVal('–')
        lay.addWidget(val)
        lay.addWidget(StatCardLbl(lbl_text))
        if tooltip:
            card.setToolTip(tooltip)
        return card, val

    def _switch_tab(self, name):
        if name == 'overview':
            self._selected_idx = None
            self._stack.setCurrentWidget(self._overview_page)
            self._refresh_overview_chart()
        elif name == 'processes':
            self._stack.setCurrentWidget(self._processes_page)
        else:
            self._stack.setCurrentWidget(self._detail_page)

    def _on_stack_page_changed(self, index):
        is_proc = self._stack.widget(index) is self._processes_page
        self._tab_overview.setProperty('active', 'false' if is_proc else 'true')
        self._tab_processes.setProperty('active', 'true' if is_proc else 'false')
        _repolish(self._tab_overview)
        _repolish(self._tab_processes)
        if is_proc:
            self._start_process_sampling()
        else:
            self._stop_process_sampling()

    # ── Power Usage tab ─────────────────────────────────────────────────
    def _build_processes_page(self):
        content = ScrollContent()
        lay = QVBoxLayout(content)
        lay.setContentsMargins(28, 24, 28, 24)
        lay.setSpacing(12)

        hdr = QHBoxLayout()
        title = DetailTitle('Power Usage')
        hdr.addWidget(title)
        hdr.addStretch()
        refresh_btn = ProcRefreshBtn('⟳ Refresh')
        refresh_btn.setToolTip('Resample now instead of waiting for the next tick')
        refresh_btn.setCursor(Qt.PointingHandCursor)
        refresh_btn.clicked.connect(self._on_manual_proc_refresh)
        hdr.addWidget(refresh_btn)
        self._proc_drain_badge = ProcDrainBadge('')
        hdr.addWidget(self._proc_drain_badge)
        lay.addLayout(hdr)

        self._proc_subtitle_lbl = DetailSubtitle('—')
        lay.addWidget(self._proc_subtitle_lbl)

        notice = ProcNotice(
            "Estimated from current battery draw × each process's share of "
            "CPU time. Sampling only runs while this tab is open.")
        notice.setWordWrap(True)
        lay.addWidget(notice)

        self._proc_list_layout = QVBoxLayout()
        self._proc_list_layout.setSpacing(8)
        lay.addLayout(self._proc_list_layout)
        lay.addStretch()

        # Same fix as _build_overview_page -- lets this scroll instead of
        # silently clipping on a shorter (non-fullscreen) window.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(content)
        return scroll

    def _build_proc_row(self, g, max_cpu, drain_w, stale=False):
        card = ProcGroupCard()
        if stale:
            effect = QGraphicsOpacityEffect(card)
            effect.setOpacity(0.4)
            card.setGraphicsEffect(effect)
        card_lay = QVBoxLayout(card)
        card_lay.setContentsMargins(0, 0, 0, 0)
        card_lay.setSpacing(0)

        header_btn = ProcGroupHeaderBtn()
        header_btn.setCheckable(True)
        hlay = QHBoxLayout(header_btn)
        hlay.setContentsMargins(14, 10, 14, 10)
        hlay.setSpacing(8)

        hlay.addWidget(QLabel(g['icon']))

        label_lbl = ProcLabel(g['label'])
        fm = QFontMetrics(label_lbl.font())
        label_lbl.setText(fm.elidedText(g['label'], Qt.ElideRight, 220))
        label_lbl.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Preferred)
        hlay.addWidget(label_lbl, stretch=1)

        bar = ProcUsageBar()
        frac = (g['cpu'] / max_cpu) if max_cpu > 0 else 0
        bar.set_value(frac, g['color'])
        hlay.addWidget(bar)

        hlay.addWidget(ProcCpuPct(f"{g['cpu']:.1f}%"))

        watt_lbl = ProcWatts(f"{g['est_w']:.2f}W" if drain_w > 0 else '—')
        watt_lbl.setStyleSheet(f"color: {g['color']};")
        hlay.addWidget(watt_lbl)

        arrow_lbl = QLabel('▸')
        hlay.addWidget(arrow_lbl)

        card_lay.addWidget(header_btn)

        detail = ProcDetail()
        dlay = QVBoxLayout(detail)
        dlay.setContentsMargins(40, 2, 14, 12)
        dlay.setSpacing(2)
        for p in g['procs']:
            dlay.addWidget(ProcPidRow(f"{p['name']} · pid {p['pid']} · {p['cpu']:.1f}%"))

        tabs = g.get('tabs', [])
        visible_tabs = [t for t in tabs if self._tab_key(g['label'], t) not in self._proc_dismissed_tabs]
        if visible_tabs:
            if g['procs']:
                dlay.addSpacing(6)
            saved_at = g.get('tabs_saved_at')
            suffix = f" · as of {saved_at}" if saved_at else ''
            caption_lbl = ProcTabsCaption(f"TABS ({len(visible_tabs)}){suffix}")
            dlay.addWidget(caption_lbl)
            tabs_lay = QVBoxLayout()
            tabs_lay.setContentsMargins(0, 4, 0, 0)
            tabs_lay.setSpacing(4)
            remaining = [len(visible_tabs)]
            for t in visible_tabs:
                title = t['title'] if isinstance(t, dict) else str(t)
                url = t.get('url', '') if isinstance(t, dict) else ''
                key = self._tab_key(g['label'], t)

                chip = ProcTabChip()
                chip_lay = QHBoxLayout(chip)
                chip_lay.setContentsMargins(8, 4, 4, 4)
                chip_lay.setSpacing(6)

                chip_lbl = ProcTabChipLabel()
                fm = QFontMetrics(chip_lbl.font())
                chip_lbl.setText(fm.elidedText(title, Qt.ElideRight, 400))
                if url:
                    chip_lbl.setToolTip(url)
                chip_lay.addWidget(chip_lbl, stretch=1)

                close_btn = ProcTabChipClose('✕')
                close_btn.setToolTip("Hide from this list -- doesn't close the real tab")
                close_btn.setCursor(Qt.PointingHandCursor)
                close_btn.clicked.connect(
                    lambda _checked=False, k=key, chip=chip, cap=caption_lbl, suf=suffix, rem=remaining:
                        self._on_dismiss_tab(k, chip, cap, suf, rem))
                chip_lay.addWidget(close_btn)

                tabs_lay.addWidget(chip)
            dlay.addLayout(tabs_lay)
        card_lay.addWidget(detail)

        expanded = g['label'] in self._proc_expanded
        detail.setVisible(expanded)
        header_btn.setChecked(expanded)
        arrow_lbl.setText('▾' if expanded else '▸')

        def toggle(checked, label=g['label'], detail=detail, arrow=arrow_lbl):
            detail.setVisible(checked)
            arrow.setText('▾' if checked else '▸')
            if checked:
                self._proc_expanded.add(label)
            else:
                self._proc_expanded.discard(label)
        header_btn.toggled.connect(toggle)

        return card

    def _tab_key(self, label, t):
        """Stable-ish key for a browser tab entry, used to remember which
        ones the user has dismissed from this list. There's no persistent
        tab ID available from the session-file reader, so (browser, title,
        url) is the best we've got -- good enough for a "stop showing me
        this stale one" dismiss, not meant to survive the tab's title/URL
        changing."""
        if isinstance(t, dict):
            return (label, t.get('title', ''), t.get('url', ''))
        return (label, str(t), '')

    def _on_dismiss_tab(self, key, chip, caption_lbl, suffix, remaining):
        """Hides one tab entry from our UI only -- doesn't touch the real
        browser tab. Purely a client-side declutter for entries that are
        likely stale (closed tabs can linger until the browser's next
        session-file autosave)."""
        self._proc_dismissed_tabs.add(key)
        data.save_dismissed_proc_tabs(self._proc_dismissed_tabs)
        chip.setParent(None)
        chip.deleteLater()
        remaining[0] -= 1
        if remaining[0] <= 0:
            caption_lbl.hide()
        else:
            caption_lbl.setText(f"TABS ({remaining[0]}){suffix}")

    def _render_processes(self, data_dict):
        drain_w = data_dict.get('drain_w') or 0
        total_cpu = data_dict.get('total_cpu') or 0
        groups = data_dict.get('groups', [])

        if drain_w > 0:
            self._proc_drain_badge.setText(f'{drain_w:.1f} W')
            color = POOR if drain_w > 20 else FAIR if drain_w > 10 else GREAT
            self._proc_drain_badge.setStyleSheet(f'color: {color};')
        else:
            self._proc_drain_badge.setText('')

        sampled_at = data_dict.get('sampled_at', '')
        if sampled_at:
            self._proc_subtitle_lbl.setText(f'{total_cpu:.1f}% total CPU · updated {sampled_at}')
        else:
            self._proc_subtitle_lbl.setText('—')

        while self._proc_list_layout.count():
            item = self._proc_list_layout.takeAt(0)
            w = item.widget()
            if w:
                w.deleteLater()

        if data_dict.get('error') and not groups:
            self._proc_list_layout.addWidget(ProcNotice(f"⚠ {data_dict['error']}"))
            return

        if not groups and not self._proc_stale:
            empty_lbl = QLabel('No significant CPU usage detected.')
            empty_lbl.setStyleSheet(f'color: {SUBTEXT};')
            empty_lbl.setAlignment(Qt.AlignCenter)
            self._proc_list_layout.addWidget(empty_lbl)
            return

        # A group missing from this sample gets one grace refresh (shown
        # dimmed) instead of vanishing outright -- CPU sampling is a noisy
        # 0.8s snapshot, so a bursty process (e.g. an agent idling between
        # tool calls) can easily read as ~0% CPU for a single round even
        # though it's still open.
        current_labels = {g['label'] for g in groups}
        display = list(groups)
        new_stale = {g['label']: {'group': g, 'misses': 0} for g in groups}
        for label, info in self._proc_stale.items():
            if label in current_labels:
                continue
            if info['misses'] < 1:
                display.append(info['group'])
                new_stale[label] = {'group': info['group'], 'misses': info['misses'] + 1}
        self._proc_stale = new_stale

        display.sort(key=lambda g: -g['cpu'])

        max_cpu = max(1.0, min(100.0, total_cpu))
        for g in display:
            is_stale = g['label'] not in current_labels
            self._proc_list_layout.addWidget(
                self._build_proc_row(g, max_cpu, drain_w, stale=is_stale))

    def _refresh_processes(self):
        if self._proc_sampling_inflight:
            return
        self._proc_sampling_inflight = True
        if not self._proc_have_data:
            self._proc_subtitle_lbl.setText('Sampling… (takes ~1s)')
        worker = _ProcessSamplerWorker()
        worker.result.connect(self._on_process_sample)
        self._proc_worker = worker  # keep a reference so it isn't GC'd mid-sample
        threading.Thread(target=worker.sample, daemon=True).start()

    def _on_process_sample(self, data_dict):
        self._proc_sampling_inflight = False
        self._proc_have_data = True
        self._render_processes(data_dict)

    def _start_process_sampling(self):
        if self._proc_refresh_timer.isActive():
            return
        self._refresh_processes()
        self._proc_refresh_timer.start(20_000)

    def _stop_process_sampling(self):
        self._proc_refresh_timer.stop()
        data._sampler_active.clear()
        self._proc_stale = {}

    def _on_manual_proc_refresh(self):
        self._refresh_processes()
        self._proc_refresh_timer.start(20_000)  # restart the 20s cadence from now

    def _on_session_activated(self, idx):
        if idx == self._selected_idx:
            # Clicking the already-selected session deselects it, matching
            # GTK's _on_session_activated toggle behavior.
            self._switch_tab('overview')
        else:
            self._show_session_detail(idx)

    def _show_session_detail(self, idx):
        if idx is None or idx < 0 or idx >= len(self._sessions):
            return
        self._selected_idx = idx
        s = self._sessions[idx]
        w = self._detail_widgets
        color = _rating_color(s)

        active_h = s.get('active_h', s['duration_h'])
        idle_h = max(0, s['duration_h'] - active_h)
        # Screen-on duration takes the session's rating color (green for a
        # great completed session, blue for the active one); idle always
        # stays muted -- matches the GTK version's Pango-markup title.
        w['title'].setText(
            f'<span style="color:{color};">{data.fmt_duration(active_h)}</span>'
            f'<span style="color:{SUBTEXT}; font-size:13px;"> screen on</span>'
            f'&nbsp;&nbsp;&nbsp;'
            f'<span style="color:{SUBTEXT};">{data.fmt_duration(idle_h)}</span>'
            f'<span style="color:{SUBTEXT}; font-size:13px;"> idle</span>')

        if s['start'].date() != s['end'].date():
            date_str = s['start'].strftime('%b %-d') + ' – ' + s['end'].strftime('%b %-d, %Y')
        else:
            date_str = s['start'].strftime('%A, %B %-d, %Y')
        time_str = f"{s['start'].strftime('%-I:%M %p')} – {s['end'].strftime('%-I:%M %p')}"
        w['subtitle'].setText(f'{date_str} · {time_str}')
        w['lag_note'].setVisible(bool(s.get('active')))

        w['equiv_val'].setText(data.fmt_duration(s['full_equiv_h']))
        w['equiv_val'].setStyleSheet(f'color: {GREAT};')
        w['drain_val'].setText(f"{s['drain_pct']}%")
        w['drain_val'].setStyleSheet('')
        rating_text = 'Active' if s.get('active') else s['usage_rating'].title()
        w['rating_val'].setText(rating_text)
        w['rating_val'].setStyleSheet(f'color: {color};')

        pref = data.get_chart_pref(self._chart_prefs, s)
        self._refresh_chart_style_controls(pref)
        sleep_gaps = s.get('sleep_gaps', [])
        chart_lbl = 'Battery level over time'
        if pref['style'] == 'line' and len(sleep_gaps) > 0:
            chart_lbl += '  ·  - - - = sleeping'
        w['chart_lbl'].setText(chart_lbl)

        if pref['style'] == 'bar':
            png_bytes, meta = charts.make_detail_bar_png(
                s, granularity_h=pref.get('granularity_h', 1), dpi=self._dpi)
        else:
            png_bytes, meta = charts.make_detail_png(
                s, dpi=self._dpi, show_points=self._show_data_points)
        self._detail_chart_meta = meta
        w['chart_hover_lbl'].setText('')
        scaled = _pixmap_from_png_bytes(png_bytes).scaledToWidth(
            self._chart_display_width(), Qt.SmoothTransformation)
        # Fixing the height to exactly match the pixmap stops sibling
        # widgets from squeezing this label a few px shorter than its own
        # content, which silently clipped the chart's top/bottom (y-axis
        # 100% label, date text). Safe now that the page scrolls instead
        # of squeezing when things don't fit.
        w['chart_img'].setFixedHeight(scaled.height())
        w['chart_img'].setPixmap(scaled)

        w['batt_bar'].set_levels(s['start_pct'], s['end_pct'], color)
        w['batt_start_lbl'].setText(f"Started at {s['start_pct']}%")
        w['batt_end_lbl'].setText(f"Ended at {s['end_pct']}%")

        w['points_val'].setText(str(len(s['points'])))

        self._switch_tab('detail')

    def _set_chart_style(self, style):
        if self._selected_idx is None:
            return
        s = self._sessions[self._selected_idx]
        key = str(int(s['start_ts']))
        pref = dict(data.get_chart_pref(self._chart_prefs, s))
        pref['style'] = style
        self._chart_prefs[key] = pref
        data.save_chart_prefs(self._chart_prefs)
        self._show_session_detail(self._selected_idx)

    def _set_chart_granularity(self, granularity_h):
        if self._selected_idx is None:
            return
        s = self._sessions[self._selected_idx]
        key = str(int(s['start_ts']))
        pref = dict(data.get_chart_pref(self._chart_prefs, s))
        pref['granularity_h'] = granularity_h
        self._chart_prefs[key] = pref
        data.save_chart_prefs(self._chart_prefs)
        self._show_session_detail(self._selected_idx)

    def _on_toggle_show_points(self, checked):
        self._show_data_points = checked
        if self._selected_idx is not None:
            self._show_session_detail(self._selected_idx)

    def _refresh_chart_style_controls(self, pref):
        w = self._detail_widgets
        is_bar = pref['style'] == 'bar'
        for btn, active in ((w['style_line_btn'], not is_bar), (w['style_bar_btn'], is_bar)):
            btn.setProperty('active', 'true' if active else 'false')
            _repolish(btn)
        w['gran_box'].setVisible(is_bar)
        for gh, gbtn in w['gran_btns'].items():
            active = is_bar and gh == pref.get('granularity_h', 1)
            gbtn.setProperty('active', 'true' if active else 'false')
            _repolish(gbtn)
        # "Show points" only means anything for the line chart's markers
        w['show_points_check'].setVisible(not is_bar)

    # ── Live data reload ─────────────────────────────────────────────────
    def _load_data(self):
        """Re-read sessions/battery info from disk and refresh whatever's
        currently on screen. Mirrors the GTK version's _load_data."""
        self._sessions, self._charging = data._read_upower_history()
        self._bat_info = data.get_battery_info()
        self._hidden_idxs = data.resolve_hidden_idxs(self._sessions, self._hidden_ts)
        self._populate_session_rows()
        self._update_sidebar_stats()
        self._update_restore_button()
        self._update_overview_bat_strip()

        active_idx = next((i for i, s in enumerate(self._sessions) if s.get('active')), None)
        had_active_before = self._had_active
        self._had_active = active_idx is not None

        if self._stack.currentWidget() is self._processes_page:
            # A background reload (D-Bus power signal, 5-min fallback poll)
            # shouldn't yank the user off the Power Usage tab to a session
            # detail view they didn't ask for -- if they leave it on this
            # tab, that's their call. Sidebar/session data above is still
            # kept current; only navigation is skipped.
            return

        if self._selected_idx is not None and self._selected_idx < len(self._sessions):
            # Keep showing whatever was selected -- if it's the active
            # session, this picks up its latest reading.
            self._show_session_detail(self._selected_idx)
        elif active_idx is not None and not had_active_before:
            # A session just became active -- jump to it, matching the
            # GTK version's behavior when upowerd catches up after a
            # charge cycle.
            self._show_session_detail(active_idx)
        elif self._stack.currentWidget() is self._overview_page:
            self._refresh_overview_chart()

    # ── LIVE POWER SIGNALS (event-driven, instant plug/unplug detection) ───
    def _setup_live_power_signals(self):
        """Subscribe to UPower's D-Bus PropertiesChanged signal on the
        battery and AC/line-power devices, so the app reacts the instant
        the OS notices a plug/unplug or charge-state change instead of
        waiting for the next poll. Silently does nothing if D-Bus/upowerd
        isn't reachable -- the _auto_refresh poll timer still covers that
        case, just with more latency."""
        try:
            bus = QDBusConnection.systemBus()
            if not bus.isConnected():
                return
            iface = QDBusInterface('org.freedesktop.UPower', '/org/freedesktop/UPower',
                                    'org.freedesktop.UPower', bus)
            reply = iface.call('EnumerateDevices')
            if reply.type() != QDBusMessage.MessageType.ReplyMessage:
                return
            arg = reply.arguments()[0]
            paths = []
            arg.beginArray()
            while not arg.atEnd():
                v = arg.asVariant()
                paths.append(str(v.path()) if hasattr(v, 'path') else str(v))
            arg.endArray()
            watched = [p for p in paths if '/battery_' in p or '/line_power_' in p]

            self._power_signal_receiver = _PowerSignalReceiver(self._on_power_signal)
            for path in watched:
                bus.connect(
                    'org.freedesktop.UPower', path,
                    'org.freedesktop.DBus.Properties', 'PropertiesChanged',
                    self._power_signal_receiver,
                    SLOT('onPropertiesChanged(QString,QVariantMap,QStringList)'))
        except Exception:
            pass

    def _on_power_signal(self):
        # QTimer.start() on an already-running single-shot timer restarts
        # it, which is exactly the debounce a plug/unplug event needs (one
        # state change can fire PropertiesChanged on several properties
        # and/or both devices in quick succession).
        self._live_refresh_timer.start(400)

    def _live_refresh_now(self):
        self._load_data()

    def _auto_refresh(self):
        """Called every 5 min as a fallback safety net (the D-Bus signal
        subscription above is the primary trigger) -- reloads while
        there's an active session or while the OS reports a live
        charging/discharging state, mirroring the GTK version's
        _auto_refresh."""
        has_active = any(s.get('active') for s in self._sessions)
        live_status = (data.get_battery_info() or {}).get('status', '').lower()
        if has_active or live_status in ('charging', 'discharging', 'not charging'):
            self._load_data()

    # ── Resize / DPI -> debounced chart re-render ───────────────────────
    def _chart_display_width(self):
        available = self.width() - 300 - 48 - 32  # sidebar, page margins, card margins
        return max(320, min(available, 900))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._resize_debounce_timer.start(200)

    def _rerender_visible_charts(self):
        if self._stack.currentWidget() is self._detail_page and self._selected_idx is not None:
            self._show_session_detail(self._selected_idx)
        else:
            self._refresh_overview_chart()

    def showEvent(self, event):
        super().showEvent(event)
        screen = self.windowHandle().screen() if self.windowHandle() else None
        if screen is not None:
            self._on_scale_factor_changed()
            screen.physicalDotsPerInchChanged.connect(self._on_scale_factor_changed)

    def _on_scale_factor_changed(self, *_args):
        """Display moved to a different-DPI monitor -- recompute chart
        resolution and re-render, mirroring the GTK version's
        notify::scale-factor handler."""
        dpr = self.devicePixelRatioF() or 1
        self._dpi = int(min(2.2, dpr) * 120)
        self._resize_debounce_timer.start(200)

    # ── Chart hover readout ──────────────────────────────────────────────
    def eventFilter(self, obj, event):
        chart_img = getattr(self, '_detail_widgets', None)
        if chart_img and obj is chart_img.get('chart_img'):
            if event.type() == QEvent.MouseMove:
                pos = event.position()
                self._on_chart_motion(pos.x(), pos.y())
            elif event.type() == QEvent.Leave:
                self._on_chart_leave()
        return super().eventFilter(obj, event)

    def _chart_point_at(self, x, y):
        """Map a cursor position (relative to the chart_img label) to the
        nearest data point. Returns (nearest_point, point_px, point_py) or
        None if the cursor is outside the plotted axes area. Ported from
        the GTK version's _chart_point_at -- same bbox-fraction math,
        just against a QPixmap instead of a GdkPixbuf."""
        meta = self._detail_chart_meta
        chart_img = self._detail_widgets['chart_img']
        pixmap = chart_img.pixmap()
        if not meta or pixmap is None or pixmap.isNull():
            return None
        pb_w, pb_h = pixmap.width(), pixmap.height()
        off_x = (chart_img.width() - pb_w) / 2
        off_y = (chart_img.height() - pb_h) / 2
        px, py = x - off_x, y - off_y

        bx0, by0, bx1, by1 = meta['bbox']
        ax0, ax1 = bx0 * pb_w, bx1 * pb_w
        ay0, ay1 = (1 - by1) * pb_h, (1 - by0) * pb_h
        if not (ax0 <= px <= ax1 and ay0 <= py <= ay1):
            return None

        xlo, xhi = meta['xlim']
        ylo, yhi = meta['ylim']

        def to_px(pt):
            t, pct, _ = pt
            pt_x = off_x + ax0 + (t - xlo) / (xhi - xlo) * (ax1 - ax0)
            pt_y = off_y + ay0 + (yhi - pct) / (yhi - ylo) * (ay1 - ay0)
            return pt_x, pt_y

        # Nearest by actual on-screen distance, not just time (x) distance --
        # sessions with sleep gaps have long stretches of chart width with
        # only two real points bracketing many hours.
        best_pt, best_px, best_dist = None, None, None
        for pt in meta['points']:
            cand_px = to_px(pt)
            d = (cand_px[0] - x) ** 2 + (cand_px[1] - y) ** 2
            if best_dist is None or d < best_dist:
                best_pt, best_px, best_dist = pt, cand_px, d
        return best_pt, best_px[0], best_px[1]

    def _on_chart_motion(self, x, y):
        hover_lbl = self._detail_widgets['chart_hover_lbl']
        hit = self._chart_point_at(x, y)
        if not hit:
            hover_lbl.setText('')
            return
        nearest, point_px, point_py = hit
        # Only show it when actually close to the point itself, not just
        # anywhere in line with it on the x-axis.
        dist = ((x - point_px) ** 2 + (y - point_py) ** 2) ** 0.5
        if dist > 14:
            hover_lbl.setText('')
            return
        hover_lbl.setText(f'{nearest[2]} — {nearest[1]:.0f}%')

    def _on_chart_leave(self):
        self._detail_widgets['chart_hover_lbl'].setText('')


# Standard hicolor sizes app grids/docks/taskbars actually request. Copying
# the single high-res source straight into one folder (what this used to
# do) left every renderer that asks for a smaller size doing its own
# on-the-fly downscale -- often with lower-quality interpolation than a
# proper pre-sized icon gets, which is why the app-grid icon looked soft.
ICON_SIZES = (16, 24, 32, 48, 64, 96, 128, 192, 256, 512)


def _install_icon_sizes():
    """Render ICON_PATH down to every standard hicolor size with high-quality
    scaling, so each consumer (app grid, dock, taskbar, Alt-tab) gets a
    properly-sized image instead of scaling a mismatched one itself. Skips
    the work entirely if the source icon hasn't changed since last time."""
    if not os.path.exists(ICON_PATH):
        return False

    marker_path = os.path.expanduser('~/.local/share/batterylens2/.icon_source_hash')
    with open(ICON_PATH, 'rb') as f:
        source_hash = hashlib.sha256(f.read()).hexdigest()
    if os.path.exists(marker_path):
        with open(marker_path) as f:
            if f.read().strip() == source_hash:
                return False  # already installed, source unchanged

    src = QImage(ICON_PATH)
    if src.isNull():
        return False
    for size in ICON_SIZES:
        icon_dir = os.path.expanduser(f'~/.local/share/icons/hicolor/{size}x{size}/apps')
        os.makedirs(icon_dir, exist_ok=True)
        scaled = src.scaled(size, size, Qt.KeepAspectRatio, Qt.SmoothTransformation)
        scaled.save(os.path.join(icon_dir, 'batterylens2.png'), 'PNG')

    os.makedirs(os.path.dirname(marker_path), exist_ok=True)
    with open(marker_path, 'w') as f:
        f.write(source_hash)
    return True


def _ensure_desktop_integration():
    """Install a local .desktop entry + hicolor icons under BatteryLens 2's
    own app id, so Wayland/GNOME resolves its taskbar icon independently of
    the GTK app rather than borrowing that app's identity. Idempotent --
    only (re)writes files when missing or out of date."""
    desktop_dir = os.path.expanduser('~/.local/share/applications')
    desktop_path = os.path.join(desktop_dir, f'{DESKTOP_FILE_ID}.desktop')
    os.makedirs(desktop_dir, exist_ok=True)

    icons_changed = _install_icon_sizes()

    desktop_contents = (
        '[Desktop Entry]\n'
        'Version=1.0\n'
        'Type=Application\n'
        'Name=BatteryLens 2\n'
        'GenericName=Battery History Viewer\n'
        'Comment=Phone-style battery charge session history (PySide6 build)\n'
        f'Exec={sys.executable} {os.path.abspath(__file__)}\n'
        'Icon=batterylens2\n'
        'Terminal=false\n'
        'Categories=Utility;System;\n'
        'Keywords=battery;power;charge;laptop;energy;\n'
        'StartupNotify=true\n'
        'StartupWMClass=BatteryLens2\n'
    )
    existing = None
    if os.path.exists(desktop_path):
        with open(desktop_path) as f:
            existing = f.read()
    changed = existing != desktop_contents
    if changed:
        with open(desktop_path, 'w') as f:
            f.write(desktop_contents)

    if changed or icons_changed:
        # Best-effort -- desktop environments usually pick up new/changed
        # .desktop files and icons via file monitoring anyway, but nudging
        # these caches directly avoids relying on that timing.
        hicolor_dir = os.path.expanduser('~/.local/share/icons/hicolor')
        for cmd in (['update-desktop-database', desktop_dir],
                    ['gtk-update-icon-cache', '-f', '-t', hicolor_dir]):
            try:
                subprocess.run(cmd, capture_output=True, timeout=10)
            except (FileNotFoundError, subprocess.SubprocessError):
                pass


def main():
    _ensure_desktop_integration()
    app = QApplication(sys.argv)
    app.setDesktopFileName(DESKTOP_FILE_ID)
    if os.path.exists(ICON_PATH):
        app.setWindowIcon(QIcon(ICON_PATH))
    app.setStyleSheet(QSS)
    win = BatteryLensWindow()
    if os.path.exists(ICON_PATH):
        win.setWindowIcon(QIcon(ICON_PATH))
    win.show()
    sys.exit(app.exec())


if __name__ == '__main__':
    main()
