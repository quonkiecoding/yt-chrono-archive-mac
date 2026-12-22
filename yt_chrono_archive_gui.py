#!/usr/bin/env python3
"""
YT Chrono Archive
=====================================
A desktop interface for yt_chrono_archive.py.  Double-click this file (or run `python yt_chrono_archive_gui.py`)
instead of typing commands.  It must sit in the same folder as yt_chrono_archive.py.

What it gives you
  * Dashboard   - live stats, a timeline of your videos, today's API-quota ring with a reset countdown
  * Playlist    - every video in its target order; search + filter (to add / to move / in order)
  * Review      - videos without a usable date, with one-click date suggestions saved as overrides
  * Console     - live log of whatever is running, progress bar, counters and a safe Stop button
  * Reports     - the dry-run / final reports rendered in-app, plus quick access to every data file
  * Upload      - upload a chosen number of videos from a folder (up to a daily cap of 100), then move each finished file into an
                  "uploaded" sub-folder. Scan first (nothing is sent), then approve. Needs a channel with full feature access
  * Setup       - health check, Google sign-in, drag-and-drop your client_secret.json onto the window
  * Settings    - playlist name, privacy filter, quota, folders, dark / light theme, live hue sliders for accent + background colour

Safety is unchanged: the GUI runs the engine's own commands, so a sync is always a read-only dry run and
changing your playlist always needs your explicit approval of the plan (code shown in the approval dialog).

Shortcuts:  Ctrl+1..9 pages   Ctrl+R sync   F5 refresh   Ctrl+F search playlist   Ctrl+T toggle theme
"""
from __future__ import annotations

import contextlib
import csv
import datetime as dt
import functools
import importlib
import importlib.util
import io
import json
import math
import os
import queue
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Optional

APP_NAME = "YT Chrono Archive"
GUI_VERSION = "2.5.0"
FROZEN = bool(getattr(sys, "frozen", False))                            # True only inside the packaged .exe
# Normal run: the project folder (unchanged). Packaged .exe: the folder the .exe sits in, so settings, data and
# secrets live next to it exactly as they do next to the .py files.
HERE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent


def _pick_data_home() -> Path:
    """Where settings, data and secrets live. Normally next to the program (the .py files or the .exe). If that folder
    cannot be written (for example the .exe was put in Program Files), a per-user folder is used instead, because
    otherwise the credentials could never be imported."""
    if not FROZEN:
        return HERE
    if sys.platform == "darwin":                                        # inside a .app bundle: never write into the bundle
        try:
            mac_home = Path.home() / "Library" / "Application Support" / "YT Chrono Archive"
            mac_home.mkdir(parents=True, exist_ok=True)
            return mac_home
        except OSError:
            return HERE
    try:
        probe = HERE / ".ytca-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return HERE
    except OSError:
        pass
    try:
        fallback = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "YT Chrono Archive"
        fallback.mkdir(parents=True, exist_ok=True)
        return fallback
    except OSError:
        return HERE


DATA_HOME = _pick_data_home()
SETTINGS_FILE = DATA_HOME / "yt_chrono_gui_settings.json"
ICON_FILES = ("app_icon.ico", "app_icon.png")                           # in assets/ (bundled into the .exe)


def asset_path(name: str) -> Path:
    """assets/<name> from the project folder, or from inside the packaged .exe."""
    base = Path(getattr(sys, "_MEIPASS", HERE))
    for root in (base, HERE):
        p = root / "assets" / name
        if p.exists():
            return p
    return base / "assets" / name

# ------------------------------------------------------------------------------------------------ bootstrap
# Under pythonw / some launchers there is no console: give print() somewhere harmless to go.
if sys.stdout is None:
    sys.stdout = io.StringIO()
if sys.stderr is None:
    sys.stderr = io.StringIO()

_REQUIRED = [("PySide6", "PySide6-Essentials"), ("googleapiclient", "google-api-python-client"),
             ("google_auth_oauthlib", "google-auth-oauthlib"), ("google_auth_httplib2", "google-auth-httplib2")]


def _fatal(title: str, message: str) -> None:
    """Show an error even before Qt exists (tkinter ships with Python), then exit."""
    print(f"{title}\n{message}", file=sys.__stderr__ or sys.stderr)
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        messagebox.showerror(title, message)
        root.destroy()
    except Exception:
        pass
    sys.exit(1)


def _ensure_dependencies() -> None:
    if FROZEN:
        return
    missing = [pip for mod, pip in _REQUIRED if importlib.util.find_spec(mod) is None]
    if not missing:
        return
    cmd = [sys.executable, "-m", "pip", "install", *missing]
    question = ("These Python packages are needed and not installed yet:\n\n    " + "\n    ".join(missing)
                + "\n\nInstall them now? (one-time, a few minutes for the first run)")
    agreed = False
    try:
        import tkinter
        from tkinter import messagebox
        root = tkinter.Tk()
        root.withdraw()
        agreed = messagebox.askyesno(APP_NAME + " - first run", question)
        root.destroy()
    except Exception:
        agreed = input(question + " [y/N] ").strip().lower().startswith("y")
    if not agreed:
        _fatal(APP_NAME, "Cannot start without:\n  " + " ".join(cmd[3:]) + "\n\nInstall them with:\n  " + " ".join(cmd))
    print("Installing:", " ".join(missing))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        _fatal(APP_NAME, "Installing the packages failed:\n\n" + (result.stderr or result.stdout)[-1200:]
               + "\n\nTry manually:\n  " + " ".join(cmd))
    importlib.invalidate_caches()


def _hide_own_console() -> None:
    """Double-clicked on Windows -> python.exe opens a black console behind the window. Hide it, but only when
    this process owns it (never hide a terminal the user started us from)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        hwnd = k32.GetConsoleWindow()
        if hwnd:
            procs = (ctypes.c_uint * 4)()
            if k32.GetConsoleProcessList(procs, 4) <= 2:
                ctypes.windll.user32.ShowWindow(hwnd, 0)
    except Exception:
        pass


_ensure_dependencies()

try:
    from PySide6.QtCore import (QAbstractTableModel, QByteArray, QEasingCurve, QEvent, QModelIndex, QObject, QPointF,
                                QRectF, QSize, QSortFilterProxyModel, Qt, QThread, QTimer, QUrl, QVariantAnimation,
                                Signal)
    from PySide6.QtGui import (QBrush, QColor, QConicalGradient, QCursor, QDesktopServices, QFont, QFontDatabase, QFontMetrics,
                               QGuiApplication, QIcon, QKeySequence, QLinearGradient, QPainter, QPainterPath, QPen,
                               QPalette, QPixmap, QShortcut, QTextCursor)
    from PySide6.QtWidgets import (QAbstractButton, QAbstractItemView, QApplication, QButtonGroup, QCheckBox, QComboBox,
                                   QDialog, QDoubleSpinBox, QFileDialog, QFrame, QGraphicsOpacityEffect, QGridLayout,
                                   QHBoxLayout, QHeaderView, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
                                   QMainWindow, QMenu, QMessageBox, QProgressBar, QPushButton, QRadioButton,
                                   QScrollArea, QSizePolicy, QSlider, QSpinBox, QStackedWidget, QStyledItemDelegate,
                                   QTableView, QTableWidget, QPlainTextEdit, QTableWidgetItem, QTextBrowser, QTextEdit, QToolTip, QTreeWidget, QTreeWidgetItem, QVBoxLayout,
                                   QWidget)
except ImportError as exc:                                              # pragma: no cover
    _fatal(APP_NAME, f"PySide6 could not be loaded ({exc}).\n\nInstall it with:\n  {sys.executable} -m pip install PySide6")

sys.path.insert(0, str(HERE))
if not FROZEN and not (HERE / "yt_chrono_archive.py").exists():
    _fatal(APP_NAME, "yt_chrono_archive.py was not found next to this file.\n\nPut this GUI file into the same "
                     f"folder as yt_chrono_archive.py:\n  {HERE}")
import yt_chrono_archive as engine                                      # noqa: E402  (the unchanged engine)
import yt_chrono_updater as updater                                    # noqa: E402  (release self-updater)

os.chdir(DATA_HOME)                                                     # relative paths mean the data folder (= project folder normally)


# ----------------------------------------------------------------------------------------- error log + visible errors
# The packaged .exe has no console, so an exception inside a button handler used to vanish without a trace. Now every
# unexpected error goes to data/logs/gui-errors.log and the person sees a message instead of "nothing happens".
_ERROR_BOX_OPEN = False


def error_log_path() -> Path:
    return DATA_HOME / "data" / "logs" / "gui-errors.log"


def log_exception(exc_type, exc, tb) -> Path:
    import traceback
    path = error_log_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + f"  v{engine.__version__}  frozen={FROZEN}\n")
            fh.write("".join(traceback.format_exception(exc_type, exc, tb)) + "\n")
    except OSError:
        pass
    return path


def _excepthook(exc_type, exc, tb) -> None:
    global _ERROR_BOX_OPEN
    if issubclass(exc_type, KeyboardInterrupt):
        return
    path = log_exception(exc_type, exc, tb)
    if QApplication.instance() is None or _ERROR_BOX_OPEN:
        return
    _ERROR_BOX_OPEN = True
    try:
        box = QMessageBox(QMessageBox.Critical, APP_NAME, "Something unexpected went wrong.\n\nNothing on YouTube was changed. "
                          f"The details were saved to:\n{path}", QMessageBox.Ok)
        box.setDetailedText(f"{exc_type.__name__}: {exc}")
        box.exec()
    finally:
        _ERROR_BOX_OPEN = False

# ---------------------------------------------------------------------------------------------------- theme
# Premium monochrome look: near-black surfaces, white buttons, Source Sans type (see FONT_FAMILIES). Every colour is generated from four
# knobs (Settings > Appearance): accent hue / intensity and background hue / tint. At intensity 0 and tint 0 the
# whole UI is pure neutral black + white; the sliders only add colour on top of that.
COLOR_DEFAULTS = dict(accent_hue=215, accent_sat=70, bg_hue=220, bg_tint=16)
# Source Sans 3 (bundled, SIL OFL) is used on every system; the rest are fallbacks if the files are missing.
FONT_FAMILIES = ["Source Sans 3", "Segoe UI", "Helvetica Neue", "Ubuntu", "Cantarell", "Noto Sans", "Arial"]
FONT_FILES = tuple(f"SourceSans3-{w}.ttf" for w in ("Regular", "Medium", "Semibold", "Bold"))
# Source Sans has smaller lowercase letters than most interface fonts, so nominal pixel sizes are scaled up.
FONT_SCALE = 1.08


def _hsl(h: float, s: float, l: float) -> str:
    return QColor.fromHslF((h % 360) / 360.0, max(0.0, min(1.0, s)), max(0.0, min(1.0, l))).name()


def _shift(color: str, dl: float) -> str:
    """The same colour, lighter (dl > 0) or darker (dl < 0)."""
    c = QColor(color).toHsl()
    h = c.hslHueF()
    return QColor.fromHslF(h if h >= 0 else 0.0, c.hslSaturationF(), max(0.0, min(1.0, c.lightnessF() + dl))).name()


def _clamp(v, lo, hi, default):
    try:
        return max(lo, min(hi, int(v)))
    except (TypeError, ValueError):
        return default


def make_palette(mode: str, accent_hue=215, accent_sat=0, bg_hue=230, bg_tint=0) -> dict:
    ah, bh = _clamp(accent_hue, 0, 359, 215), _clamp(bg_hue, 0, 359, 230)
    a, t = _clamp(accent_sat, 0, 100, 0) / 100.0, _clamp(bg_tint, 0, 100, 0) / 100.0
    if mode == "light":
        s = t * 0.60
        accent = _hsl(ah, a * 0.85, 0.08 + 0.34 * a)
        return dict(
            bg=_hsl(bh, s, 0.965), sidebar=_hsl(bh, s, 0.99), surface=_hsl(bh, s, 0.998), surface2=_hsl(bh, s, 0.945),
            surface3=_hsl(bh, s, 0.905), border=_hsl(bh, s, 0.88), text=_hsl(bh, t * 0.2, 0.07),
            muted=_hsl(bh, t * 0.2, 0.30), faint=_hsl(bh, t * 0.15, 0.40), console=_hsl(bh, s, 0.955),
            accent=accent, accent_hover=_shift(accent, 0.10), accent_press=_shift(accent, 0.20), onaccent="#ffffff",
            accent2=accent,
            green="#16a34a", amber="#b45309", red="#dc2626", blue="#2563eb")
    s = t * 0.55
    accent = _hsl(ah, a * 0.9, 1.0 - 0.36 * a)
    return dict(
        bg=_hsl(bh, s, 0.040), sidebar=_hsl(bh, s, 0.030), surface=_hsl(bh, s, 0.085), surface2=_hsl(bh, s, 0.125),
        surface3=_hsl(bh, s, 0.175), border=_hsl(bh, s, 0.170), text=_hsl(bh, t * 0.1, 0.975),
        muted=_hsl(bh, t * 0.15, 0.70), faint=_hsl(bh, t * 0.12, 0.60), console=_hsl(bh, s, 0.028),
        accent=accent, accent_hover=_shift(accent, -0.08), accent_press=_shift(accent, -0.18), onaccent="#0a0a0a",
        accent2=accent,
        green="#4ade80", amber="#fbbf24", red="#f87171", blue="#60a5fa")


class _Theme:
    def __init__(self):
        self.name = "dark"
        self.knobs = dict(COLOR_DEFAULTS)
        self.c = make_palette(self.name, **self.knobs)

    def configure(self, mode: Optional[str] = None, **knobs) -> None:
        if mode is not None:
            self.name = mode if mode in ("dark", "light") else "dark"
        self.knobs.update({k: v for k, v in knobs.items() if k in COLOR_DEFAULTS})
        self.c = make_palette(self.name, **self.knobs)

    def set(self, name: str) -> None:
        self.configure(name)

    def __call__(self, key: str, alpha: Optional[float] = None) -> QColor:
        col = QColor(self.c[key])
        if alpha is not None:
            col.setAlphaF(alpha)
        return col

    def css(self, key: str, alpha: Optional[float] = None) -> str:
        col = QColor(self.c[key])
        return self.c[key] if alpha is None else f"rgba({col.red()},{col.green()},{col.blue()},{alpha})"


T = _Theme()


def load_fonts() -> None:
    """Register the bundled font files so the look is identical on every machine."""
    for name in FONT_FILES:
        p = asset_path(f"fonts/{name}")
        if p.exists():
            QFontDatabase.addApplicationFont(str(p))


def ui_font(px: int, weight: int = 400) -> QFont:
    """Interface text. `px` is the nominal size; FONT_SCALE is applied here."""
    f = QFont()
    f.setFamilies(FONT_FAMILIES)
    f.setPixelSize(round(px * FONT_SCALE))
    f.setWeight(QFont.Weight(min((400, 500, 600, 700), key=lambda w: abs(w - weight))))
    f.setStyleStrategy(QFont.PreferAntialias)
    return f


def mono_font(px: int = 12) -> QFont:
    f = QFont()
    f.setFamilies(["Cascadia Mono", "Cascadia Code", "JetBrains Mono", "SF Mono", "Menlo", "Consolas",
                   "DejaVu Sans Mono", "Liberation Mono", "Courier New"])
    f.setStyleHint(QFont.Monospace)
    f.setPixelSize(px)
    return f


def _assets() -> dict:
    """Checkbox tick / radio dot images for the stylesheet (Qt can't draw these from QSS alone)."""
    import hashlib
    import tempfile
    d = Path(tempfile.gettempdir()) / "ytchrono_assets"
    d.mkdir(exist_ok=True)
    key = hashlib.md5(f"{T.c['accent']}{T.c['onaccent']}{T.c['surface2']}".encode()).hexdigest()[:10]
    out = {}
    for name in ("check", "radio"):
        path = d / f"{name}_{key}.png"
        if not path.exists():
            pm = QPixmap(36, 36)
            pm.fill(Qt.transparent)
            p = QPainter(pm)
            p.setRenderHint(QPainter.Antialiasing)
            if name == "check":
                p.setPen(QPen(QColor(T.c["onaccent"]), 3.4, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.drawPolyline([QPointF(9, 19), QPointF(15, 25), QPointF(27, 11)])
            else:
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(T.c["accent"]))
                p.drawEllipse(QPointF(18, 18), 17, 17)
                p.setBrush(QColor(T.c["surface2"]))
                p.drawEllipse(QPointF(18, 18), 11, 11)
                p.setBrush(QColor(T.c["accent"]))
                p.drawEllipse(QPointF(18, 18), 6.5, 6.5)
            p.end()
            pm.save(str(path))
        out[name] = path.as_posix()
    return out


def _scale_qss(qss: str) -> str:
    """Apply FONT_SCALE to every stylesheet text size, leaving the monospace rules alone."""
    def rule(block: str) -> str:
        if "monospace" in block or 'role="mono"' in block:
            return block
        return re.sub(r"font-size: (\d+)px", lambda m: f"font-size: {round(int(m[1]) * FONT_SCALE)}px", block)
    return "}".join(rule(b) for b in qss.split("}"))


def build_qss() -> str:
    c = T.c
    a = _assets()
    fam = ",".join(f'"{f}"' for f in FONT_FAMILIES)
    rainbow = ",".join(f"stop:{i / 6:.4f} {_hsl(i * 60, 0.85, 0.58)}" for i in range(7))
    return _scale_qss(f"""
* {{ font-family: {fam}; }}
QWidget {{ color: {c['text']}; }}
QMainWindow, QDialog, #root, #page {{ background: {c['bg']}; }}
#sidebar {{ background: {c['sidebar']}; border-right: 1px solid {c['border']}; }}
QLabel {{ background: transparent; }}
QLabel#h1 {{ font-size: 26px; font-weight: 600; }}
QLabel#h2 {{ font-size: 15px; font-weight: 600; }}
QLabel#muted, QLabel[role="muted"] {{ color: {c['muted']}; }}
QLabel[role="faint"] {{ color: {c['faint']}; }}
QLabel[role="mono"] {{ font-family: "Cascadia Mono","Consolas","Menlo","DejaVu Sans Mono",monospace; }}
QLabel[role="section"] {{ color: {c['faint']}; font-size: 12px; font-weight: 600; }}
#card {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 16px; }}
#cardflat {{ background: {c['surface2']}; border: 1px solid {c['border']}; border-radius: 16px; }}
#hero, #strip, #empty {{ border: 1px solid {c['border']}; border-radius: 16px; background: {c['surface']}; }}
#card, #hero, #strip {{ border-top-color: {c['surface3']}; }}
#stat {{ background: transparent; border: 1px solid transparent; border-radius: 16px; }}
#stat[click="true"]:hover {{ background: {c['surface2']}; }}
#stat:focus {{ border-color: {c['accent']}; }}
#divider {{ background: {c['border']}; }}
#emptytitle {{ font-size: 15px; font-weight: 600; }}
#banner {{ border: 1px solid {T.css('amber',0.40)}; border-radius: 16px; background: {T.css('amber',0.08)}; }}
#thumbgrid::item {{ padding: 6px; margin: 0; }}
#navscroll, #navbox {{ background: transparent; }}
#bannerinfo {{ border: 1px solid {c['border']}; border-radius: 16px; background: {c['surface2']}; }}

QPushButton {{ background: {c['surface2']}; border: 1px solid {c['border']}; border-radius: 10px; padding: 8px 16px;
              font-weight: 600; }}
QPushButton:hover {{ background: {c['surface3']}; }}
QPushButton:pressed {{ background: {c['border']}; }}
QPushButton:disabled {{ color: {c['faint']}; background: {c['surface']}; border-color: {c['border']}; }}
QPushButton[variant="primary"] {{ color: {c['onaccent']}; border: none; padding: 10px 24px; border-radius: 10px;
    font-weight: 600; background: {c['accent']}; }}
QPushButton[variant="primary"]:hover {{ background: {c['accent_hover']}; }}
QPushButton[variant="primary"]:pressed {{ background: {c['accent_press']}; }}
QPushButton[variant="primary"]:disabled {{ background: {c['surface3']}; color: {c['faint']}; }}
QPushButton[variant="danger"] {{ color: {c['red']}; background: {T.css('red',0.10)}; border: 1px solid {T.css('red',0.35)}; }}
QPushButton[variant="danger"]:hover {{ background: {T.css('red',0.20)}; }}
QPushButton[variant="ghost"] {{ background: transparent; border: 1px solid transparent; color: {c['muted']}; }}
QPushButton[variant="ghost"]:hover {{ background: {c['surface2']}; color: {c['text']}; }}
QPushButton[variant="chip"] {{ border-radius: 10px; padding: 5px 14px; background: {c['surface2']}; color: {c['muted']}; }}
QPushButton[variant="chip"]:checked {{ background: {c['accent']}; color: {c['onaccent']}; border-color: {c['accent']}; }}
QPushButton[variant="chip"]:disabled {{ background: {c['surface']}; color: {c['faint']}; border-color: {c['border']}; }}
QPushButton:hover {{ border-color: {c['faint']}; }}
QPushButton:focus {{ border: 1px solid {c['accent']}; }}
QPushButton[variant="primary"]:focus {{ border: 2px solid {c['text']}; }}

QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QPlainTextEdit {{ background: {c['surface2']}; border: 1px solid {c['border']};
    border-radius: 10px; padding: 7px 10px; selection-background-color: {c['accent']}; selection-color: {c['onaccent']}; }}
QLineEdit:focus, QSpinBox:focus, QDoubleSpinBox:focus, QComboBox:focus, QPlainTextEdit:focus {{ border: 1px solid {c['muted']}; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox QAbstractItemView {{ background: {c['surface']}; border: 1px solid {c['border']}; selection-background-color: {c['surface3']};
    selection-color: {c['text']}; outline: none; padding: 4px; }}
QCheckBox, QRadioButton {{ spacing: 9px; }}
QCheckBox::indicator {{ width: 18px; height: 18px; border-radius: 6px; border: 1px solid {c['faint']}; background: {c['surface2']}; }}
QCheckBox::indicator:checked {{ background: {c['accent']}; border-color: {c['accent']}; image: url({a['check']}); }}
QRadioButton::indicator {{ width: 18px; height: 18px; border-radius: 10px; border: 1px solid {c['faint']}; background: {c['surface2']}; }}
QRadioButton::indicator:checked {{ border: none; image: url({a['radio']}); }}
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{ width: 0; border: none; }}

QSlider::groove:horizontal {{ height: 6px; border-radius: 3px; background: {c['surface3']}; }}
QSlider::sub-page:horizontal {{ background: {c['accent']}; border-radius: 3px; }}
QSlider::add-page:horizontal {{ background: transparent; }}
QSlider::handle:horizontal {{ background: {c['text']}; border: 3px solid {c['surface']}; width: 14px; height: 14px;
    margin: -8px 0; border-radius: 10px; }}
QSlider#hue::groove:horizontal {{ height: 8px; border-radius: 4px;
    background: qlineargradient(x1:0,y1:0,x2:1,y2:0, {rainbow}); }}
QSlider#hue::sub-page:horizontal {{ background: transparent; }}
QSlider#hue::handle:horizontal {{ margin: -7px 0; }}

QTableView, QTableWidget, QListWidget, QTreeWidget {{ background: {c['surface']}; alternate-background-color: {c['surface']};
    border: 1px solid {c['border']}; border-radius: 16px; gridline-color: transparent; outline: none;
    selection-background-color: {T.css('accent',0.14)}; selection-color: {c['text']}; }}
QTableView::item, QTableWidget::item {{ padding: 4px 8px; border-bottom: 1px solid {T.css('border',0.55)}; }}
QListWidget::item {{ padding: 9px 12px; border-radius: 10px; margin: 2px 6px; }}
QListWidget::item:selected {{ background: {T.css('accent',0.14)}; }}
QListWidget::item:hover {{ background: {c['surface2']}; }}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{ background: {c['surface']}; color: {c['faint']}; border: none; border-bottom: 1px solid {c['border']};
    padding: 9px 8px; font-size: 12px; font-weight: 600; }}
QTableCornerButton::section {{ background: {c['surface']}; border: none; }}
QTextEdit#console, QPlainTextEdit#console {{ background: {c['console']}; border: 1px solid {c['border']}; border-radius: 16px;
    padding: 10px; font-family: "Cascadia Mono","Consolas","Menlo","DejaVu Sans Mono",monospace; font-size: 12px; }}
QTextBrowser {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 16px; padding: 14px; }}

QScrollBar:vertical {{ background: transparent; width: 11px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {c['surface3']}; border-radius: 4px; min-height: 36px; }}
QScrollBar::handle:vertical:hover {{ background: {c['faint']}; }}
QScrollBar:horizontal {{ background: transparent; height: 11px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {c['surface3']}; border-radius: 4px; min-width: 36px; }}
QScrollBar::handle:horizontal:hover {{ background: {c['faint']}; }}
QScrollBar::add-line, QScrollBar::sub-line, QScrollBar::add-page, QScrollBar::sub-page {{ background: none; border: none; width: 0; height: 0; }}
QScrollArea {{ border: none; background: transparent; }}
QProgressBar {{ background: {c['surface3']}; border: none; border-radius: 4px; max-height: 8px; min-height: 8px; text-align: center; color: transparent; }}
QProgressBar::chunk {{ border-radius: 4px; background: {c['accent']}; }}
QToolTip {{ background: {c['surface3']}; color: {c['text']}; border: 1px solid {c['border']}; padding: 6px 8px; border-radius: 10px; }}
QMenu {{ background: {c['surface']}; border: 1px solid {c['border']}; border-radius: 16px; padding: 6px; }}
QMenu::item {{ padding: 8px 22px; border-radius: 10px; }}
QMenu::item:selected {{ background: {c['surface3']}; }}
QMenu::separator {{ height: 1px; background: {c['border']}; margin: 5px 8px; }}
#toast {{ background: {c['surface3']}; border: 1px solid {c['border']}; border-radius: 16px; }}
""")


# ------------------------------------------------------------------------------------------------ vector icons
def draw_icon(p: QPainter, name: str, rect: QRectF, color, width: float = 1.9) -> None:
    """Tiny hand-drawn icon set (24x24 grid) so the app needs no image files."""
    p.save()
    p.setRenderHint(QPainter.Antialiasing)
    p.translate(rect.x(), rect.y())
    s = min(rect.width(), rect.height()) / 24.0
    p.scale(s, s)
    col = QColor(color)
    p.setPen(QPen(col, width, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
    p.setBrush(Qt.NoBrush)
    P = QPointF

    def poly(points, fill=False, close=False):
        path = QPainterPath(P(*points[0]))
        for pt in points[1:]:
            path.lineTo(P(*pt))
        if close or fill:
            path.closeSubpath()
        if fill:
            p.setBrush(col)
        p.drawPath(path)
        p.setBrush(Qt.NoBrush)

    if name == "dashboard":
        for x, y, w, h in [(3, 3, 7.5, 9.5), (13.5, 3, 7.5, 5.5), (13.5, 12, 7.5, 9), (3, 16, 7.5, 5)]:
            p.drawRoundedRect(QRectF(x, y, w, h), 2.2, 2.2)
    elif name == "playlist":
        for y in (6, 12, 18):
            p.drawLine(P(9.5, y), P(21, y))
        p.setBrush(col)
        for y in (6, 12, 18):
            p.drawEllipse(P(4.5, y), 1.2, 1.2)
    elif name == "review":
        p.drawLine(P(5, 21.5), P(5, 3))
        poly([(5, 4), (19, 4), (15, 9), (19, 14), (5, 14)], close=True)
    elif name == "calendar":
        p.drawRoundedRect(QRectF(3.5, 5, 17, 15.5), 2.5, 2.5)
        p.drawLine(P(3.5, 10), P(20.5, 10))
        for x in (8, 16):
            p.drawLine(P(x, 3), P(x, 6.5))
    elif name == "heatmap":
        p.setBrush(col)
        for x, y in ((4, 4), (10, 10), (16, 4), (16, 16)):
            p.drawRoundedRect(QRectF(x, y, 4, 4), 1, 1)
        p.setBrush(Qt.NoBrush)
        for x, y in ((10, 4), (4, 10), (16, 10), (4, 16), (10, 16)):
            p.drawRoundedRect(QRectF(x, y, 4, 4), 1, 1)
    elif name == "console":
        poly([(4, 7), (10, 12), (4, 17)])
        p.drawLine(P(13, 18), P(20, 18))
    elif name == "report":
        p.drawRoundedRect(QRectF(5, 3, 14, 18), 2.5, 2.5)
        for y, x2 in ((9, 15), (13, 15), (17, 12)):
            p.drawLine(P(9, y), P(x2, y))
    elif name == "settings":
        for y in (6.5, 12, 17.5):
            p.drawLine(P(3.5, y), P(20.5, y))
        p.setBrush(QColor(T("surface")))
        for x, y in ((8.5, 6.5), (15.5, 12), (9.5, 17.5)):
            p.drawEllipse(P(x, y), 2.4, 2.4)
    elif name == "setup":
        p.drawEllipse(P(12, 12), 9, 9)
        poly([(8, 12.5), (11, 15.5), (16, 9)])
    elif name == "sync":
        p.drawArc(QRectF(4.5, 4.5, 15, 15), 30 * 16, 250 * 16)
        poly([(14.5, 2.5), (18.8, 6.1), (13.2, 7.9)], fill=True)
        p.drawArc(QRectF(4.5, 4.5, 15, 15), 210 * 16, 70 * 16)
    elif name == "play":
        poly([(7, 4.5), (19, 12), (7, 19.5)], fill=True)
    elif name == "bolt":
        poly([(13.5, 2.5), (5, 13.5), (11, 13.5), (10, 21.5), (19, 10), (13, 10)], fill=True)
    elif name == "check":
        poly([(5, 12.5), (10, 17.5), (19.5, 7)])
    elif name == "stop":
        p.setBrush(col)
        p.drawRoundedRect(QRectF(6, 6, 12, 12), 2.5, 2.5)
    elif name == "folder":
        poly([(3, 7), (3, 19), (21, 19), (21, 9), (11, 9), (9, 6), (4, 6)], close=True)
    elif name == "copy":
        p.drawRoundedRect(QRectF(8.5, 8.5, 12, 12), 2.5, 2.5)
        poly([(15.5, 8.5), (15.5, 5.5), (5.5, 5.5), (5.5, 15.5), (8.5, 15.5)])
    elif name == "external":
        poly([(14, 4), (20, 4), (20, 10)])
        p.drawLine(P(20, 4), P(11, 13))
        poly([(18, 14), (18, 20), (4, 20), (4, 6), (10, 6)])
    elif name == "sun":
        p.drawEllipse(P(12, 12), 4.2, 4.2)
        for k in range(8):
            a = math.radians(k * 45)
            p.drawLine(P(12 + 7.4 * math.cos(a), 12 + 7.4 * math.sin(a)), P(12 + 9.6 * math.cos(a), 12 + 9.6 * math.sin(a)))
    elif name == "moon":
        path = QPainterPath()
        path.addEllipse(P(12, 12), 8.5, 8.5)
        cut = QPainterPath()
        cut.addEllipse(P(17, 8), 7.5, 7.5)
        p.setBrush(col)
        p.drawPath(path.subtracted(cut))
    elif name == "shield":
        poly([(12, 3), (20, 6), (20, 12), (12, 21), (4, 12), (4, 6)], close=True)
        poly([(8.5, 12), (11, 14.5), (15.5, 9.5)])
    elif name == "key":
        p.drawEllipse(P(8, 15), 4.2, 4.2)
        p.drawLine(P(11, 12), P(20, 3.5))
        p.drawLine(P(16.5, 7), P(19, 9.5))
    elif name == "refresh":
        p.drawArc(QRectF(4.5, 4.5, 15, 15), 60 * 16, 270 * 16)
        poly([(17, 2.5), (19.8, 7.5), (14, 7.6)], fill=True)
    elif name == "upload":
        p.drawLine(P(12, 16), P(12, 4.5))
        poly([(7, 9), (12, 4), (17, 9)])
        p.drawLine(P(5, 20), P(19, 20))
    elif name == "download":
        p.drawLine(P(12, 4), P(12, 15))
        poly([(7, 11), (12, 16), (17, 11)])
        p.drawLine(P(5, 20), P(19, 20))
    elif name == "warn":
        poly([(12, 3.5), (21.5, 20), (2.5, 20)], close=True)
        p.drawLine(P(12, 9.5), P(12, 14.5))
        p.setBrush(col)
        p.drawEllipse(P(12, 17.2), 0.5, 0.5)
    elif name == "close":
        p.drawLine(P(6, 6), P(18, 18))
        p.drawLine(P(18, 6), P(6, 18))
    elif name == "dot":
        p.setBrush(col)
        p.drawEllipse(P(12, 12), 5, 5)
    p.restore()


def icon_pixmap(name: str, color, size: int = 20) -> QPixmap:
    dpr = 2.0
    pm = QPixmap(int(size * dpr), int(size * dpr))
    pm.setDevicePixelRatio(dpr)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    draw_icon(p, name, QRectF(0, 0, size, size), color)
    p.end()
    return pm


def make_icon(name: str, color, size: int = 20) -> QIcon:
    return QIcon(icon_pixmap(name, color, size))


@functools.lru_cache(maxsize=1)
def app_icon() -> QIcon:
    """The application icon (window, taskbar, sidebar logo): the Chrono Archive artwork from assets/app_icon.ico."""
    for name in ICON_FILES:
        path = asset_path(name)
        if path.exists():
            icon = QIcon(str(path))
            if not icon.isNull() and icon.availableSizes():
                return icon
    return _drawn_fallback_icon()


def _drawn_fallback_icon() -> QIcon:
    """Previous code-drawn icon. Only used if the icon files are missing, so the app still starts."""
    icon = QIcon()
    for size in (256, 64, 32, 16):
        pm = QPixmap(size, size)
        pm.fill(Qt.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.Antialiasing)
        g = QLinearGradient(0, 0, size, size)
        g.setColorAt(0, QColor("#8b6cff"))
        g.setColorAt(1, QColor("#22d3ee"))
        p.setBrush(g)
        p.setPen(Qt.NoPen)
        p.drawRoundedRect(QRectF(0, 0, size, size), size * 0.24, size * 0.24)
        p.setBrush(QColor(255, 255, 255, 235))
        bw, gap = size * 0.12, size * 0.06
        x0 = size * 0.5 - (4 * bw + 3 * gap) / 2
        for i, hgt in enumerate((0.28, 0.42, 0.58, 0.74)):
            h = size * hgt
            p.drawRoundedRect(QRectF(x0 + i * (bw + gap), size * 0.84 - h, bw, h), bw * 0.35, bw * 0.35)
        p.end()
        icon.addPixmap(pm)
    return icon


# ============================================================================================ small helpers
from PySide6.QtCore import QPropertyAnimation  # noqa: E402
from PySide6.QtWidgets import QLayout  # noqa: E402


def label(text: str = "", role: str = "", obj: str = "", wrap: bool = False) -> QLabel:
    lab = QLabel(text)
    if role:
        lab.setProperty("role", role)
    if obj:
        lab.setObjectName(obj)
    lab.setWordWrap(wrap)
    return lab


def button(text: str, variant: str = "", icon: str = "", tip: str = "", min_w: int = 0) -> QPushButton:
    b = QPushButton(text)
    if variant:
        b.setProperty("variant", variant)
    if icon:
        col = {"primary": T.c["onaccent"], "success": "#06241a"}.get(variant, T.c["muted"] if variant == "ghost" else T.c["text"])
        if variant == "chip":
            col = T.c["muted"]
        b.setIcon(make_icon(icon, col, 18))
        b.setIconSize(QSize(17, 17))
        b.setProperty("iconname", icon)
    if tip:
        b.setToolTip(tip)
    if min_w:
        b.setMinimumWidth(min_w)
    b.setCursor(Qt.PointingHandCursor)
    b.setFocusPolicy(Qt.TabFocus)                        # focus ring for keyboard users, not after a click
    if variant == "chip" and icon:                      # a selected chip is filled, so its icon must flip colour
        b.toggled.connect(lambda _c, b=b: retheme_button(b))
    return b


def retheme_button(b: QPushButton) -> None:
    name, variant = b.property("iconname"), b.property("variant") or ""
    if name:
        col = {"primary": T.c["onaccent"], "success": "#06241a"}.get(variant, T.c["muted"] if variant == "ghost" else (T.c["red"] if variant == "danger" else T.c["text"]))
        if variant == "chip":
            col = T.c["onaccent"] if b.isChecked() else T.c["muted"]
        b.setIcon(make_icon(name, col, 18))


def open_path(path: Path) -> None:
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def open_url(url: str) -> None:
    if not QDesktopServices.openUrl(QUrl(url)):
        webbrowser.open(url)


def hbox(*widgets, spacing: int = 10, margins=(0, 0, 0, 0)) -> QHBoxLayout:
    lay = QHBoxLayout()
    lay.setSpacing(spacing)
    lay.setContentsMargins(*margins)
    for w in widgets:
        if w is None:
            lay.addStretch(1)
        elif isinstance(w, int):
            lay.addSpacing(w)
        elif isinstance(w, QLayout):
            lay.addLayout(w)
        else:
            lay.addWidget(w)
    return lay


def vbox(*widgets, spacing: int = 10, margins=(0, 0, 0, 0)) -> QVBoxLayout:
    lay = QVBoxLayout()
    lay.setSpacing(spacing)
    lay.setContentsMargins(*margins)
    for w in widgets:
        if w is None:
            lay.addStretch(1)
        elif isinstance(w, QLayout):
            lay.addLayout(w)
        else:
            lay.addWidget(w)
    return lay


def card(layout=None, obj: str = "card", margins=(20, 18, 20, 18)) -> QFrame:
    f = QFrame()
    f.setObjectName(obj)
    if layout is not None:
        layout.setContentsMargins(*margins)
        f.setLayout(layout)
    return f


def fmt_ago(when: Optional[dt.datetime]) -> str:
    if not when:
        return "never"
    secs = max(0, (dt.datetime.now(dt.timezone.utc) - when).total_seconds())
    for limit, unit, div in ((90, "just now", 0), (3600, "min", 60), (86400, "h", 3600), (86400 * 60, "d", 86400)):
        if secs < limit:
            return unit if div == 0 else f"{int(secs // div)} {unit} ago"
    return when.astimezone().strftime("%Y-%m-%d")


def parse_iso(text: str) -> Optional[dt.datetime]:
    try:
        d = dt.datetime.fromisoformat((text or "").replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except (ValueError, TypeError):
        return None


def pacific_now() -> dt.datetime:
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Los_Angeles"))
    except Exception:
        return dt.datetime.now(dt.timezone(dt.timedelta(hours=-8)))


def seconds_until_quota_reset() -> int:
    now = pacific_now()
    reset = (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(0, int((reset - now).total_seconds()))


def fmt_hms(secs: int) -> str:
    return f"{secs // 3600:02d}:{secs % 3600 // 60:02d}:{secs % 60:02d}"


# ================================================================================================ widgets
class CountLabel(QLabel):
    """A number that counts up smoothly whenever its value changes."""

    def __init__(self, size: int = 26):
        super().__init__("0")
        self._cur, self._anim, self._fmt = 0.0, None, "{:,}"
        self.setFont(ui_font(size, 700))

    def set_target(self, value: float, fmt: str = "{:,}", animate: bool = True) -> None:
        self._fmt = fmt
        if self._anim:
            self._anim.stop()
        if not animate or abs(value - self._cur) < 1:
            self._cur = value
            self.setText(fmt.format(int(value)))
            return
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(float(self._cur))
        self._anim.setEndValue(float(value))
        self._anim.setDuration(650)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(self._tick)
        self._anim.start()

    def _tick(self, v) -> None:
        self._cur = float(v)
        self.setText(self._fmt.format(int(round(self._cur))))


class Pill(QLabel):
    """Rounded status chip with a coloured dot; repaints itself so it follows the theme."""

    def __init__(self, text: str = "", color: str = "muted", dot: bool = True):
        super().__init__(text)
        self._key, self._dot, self._pulse = color, dot, 0.0
        f = ui_font(12, 650)
        f.setLetterSpacing(QFont.AbsoluteSpacing, 0.4)      # keeps the I of "Idle" clear of the d
        self.setFont(f)
        self.setAlignment(Qt.AlignCenter)
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._beat)

    def set(self, text: str, color: str, pulse: bool = False) -> None:
        self._key = color
        self.setText(text)
        self.updateGeometry()
        if pulse and not self._timer.isActive():
            self._timer.start(40)
        elif not pulse:
            self._timer.stop()
            self._pulse = 0.0
        self.update()

    def _beat(self) -> None:
        self._pulse = (self._pulse + 0.045) % 1.0
        self.update()

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        return QSize(fm.horizontalAdvance(self.text()) + (38 if self._dot else 26), 26)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        col = T(self._key)
        bg = QColor(col)
        bg.setAlphaF(0.15)
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        p.drawRoundedRect(r, r.height() / 2, r.height() / 2)
        x = 13
        if self._dot:
            cy = r.center().y()
            if self._pulse:
                ring = QColor(col)
                ring.setAlphaF(0.55 * (1 - self._pulse))
                p.setBrush(ring)
                p.drawEllipse(QPointF(x, cy), 3.5 + 5 * self._pulse, 3.5 + 5 * self._pulse)
            p.setBrush(col)
            p.drawEllipse(QPointF(x, cy), 3.5, 3.5)
            x = 24
        p.setPen(col)
        p.setFont(self.font())
        p.drawText(QRectF(x, 0, self.width() - x - 10, self.height()), Qt.AlignVCenter | Qt.AlignLeft, self.text())


class Dot(QWidget):
    def __init__(self, key: str):
        super().__init__()
        self._key = key
        self.setFixedSize(12, 12)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(T(self._key))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 3, 3)


class IconBadge(QWidget):
    def __init__(self, icon: str, color: str, size: int = 34):
        super().__init__()
        self._icon, self._key = icon, color
        self.setFixedSize(size, size)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        bg = T(self._key, 0.16)
        p.setPen(Qt.NoPen)
        p.setBrush(bg)
        p.drawRoundedRect(QRectF(self.rect()), 10, 10)
        draw_icon(p, self._icon, QRectF(self.rect()).adjusted(8, 8, -8, -8), T(self._key))


class StatCard(QFrame):
    def __init__(self, caption: str, icon: str, color: str):
        super().__init__()
        self.setObjectName("stat")
        self.caption, self.color = label(caption, "section"), color
        self.value = CountLabel(26)
        mark = QLabel()
        mark.setPixmap(icon_pixmap(icon, T("faint"), 15))
        self.mark, self.icon = mark, icon
        self.sub = label("", "muted")
        self.sub.setFont(ui_font(12))
        top = hbox(mark, self.caption, None, spacing=6)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(2)
        lay.addLayout(top)
        lay.addWidget(self.value)
        lay.addWidget(self.sub)

    def set_value(self, v: int, sub: str = "", animate: bool = True) -> None:
        self.value.set_target(v, animate=animate)
        self.sub.setText(sub)
        alert = v > 0 and self.color in ("amber", "red")
        self.value.setStyleSheet(f"color: {T.css(self.color)};" if alert else "")
        self.mark.setPixmap(icon_pixmap(self.icon, T("faint"), 15))


class QuotaRing(QWidget):
    def __init__(self):
        super().__init__()
        self.setMinimumSize(190, 190)
        self.frac, self.used, self.total, self._shown = 0.0, 0, 10000, 0.0
        self._anim = None

    def set_usage(self, used: int, total: int) -> None:
        self.used, self.total = used, max(1, total)
        target = min(1.0, used / self.total)
        if self._anim:
            self._anim.stop()
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(self._shown)
        self._anim.setEndValue(target)
        self._anim.setDuration(900)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(lambda v: (setattr(self, "_shown", float(v)), self.update()))
        self._anim.start()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        side = min(self.width(), self.height()) - 26
        rect = QRectF((self.width() - side) / 2, (self.height() - side) / 2, side, side)
        thick = 15
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(T("surface3"), thick, Qt.SolidLine, Qt.RoundCap))
        p.drawEllipse(rect)
        if self._shown > 0.002:
            g = QLinearGradient(rect.topLeft(), rect.bottomRight())
            hot = self.used / self.total > 0.9
            g.setColorAt(0, T("amber") if hot else T("accent"))
            g.setColorAt(1, T("red") if hot else T("accent2"))
            p.setPen(QPen(QBrush(g), thick, Qt.SolidLine, Qt.RoundCap))
            p.drawArc(rect, 90 * 16, -int(360 * 16 * self._shown))
        p.setPen(T("text"))
        p.setFont(ui_font(26, 700))
        p.drawText(QRectF(rect.x(), rect.center().y() - 30, rect.width(), 40), Qt.AlignCenter, f"{self.used:,}")
        p.setPen(T("muted"))
        p.setFont(ui_font(12))
        p.drawText(QRectF(rect.x(), rect.center().y() + 8, rect.width(), 20), Qt.AlignCenter, f"of {self.total:,} units today")
        p.setFont(ui_font(12, 650))
        p.setPen(T("faint"))
        p.drawText(QRectF(rect.x(), rect.center().y() + 28, rect.width(), 20), Qt.AlignCenter, f"{self.used / self.total:.0%} used")


class Histogram(QWidget):
    """Videos per month by title date. Amber = still waiting to be added. Hover for details."""
    MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()

    def __init__(self):
        super().__init__()
        self.setMinimumHeight(230)
        self.setMouseTracking(True)
        self.months: list = []                 # (year, month, ok, add)
        self.prog, self.hover, self._anim = 1.0, -1, None

    def set_rows(self, rows: list) -> None:
        """rows: [(YYYY-MM-DD, action)] where action is ok / add / move."""
        counts: dict = {}
        for date_text, action in rows:
            try:
                y, m = int(date_text[:4]), int(date_text[5:7])
            except ValueError:
                continue
            c = counts.setdefault((y, m), [0, 0])
            c[1 if action == "add" else 0] += 1
        self.months = []
        if counts:
            (y, m), (ey, em) = min(counts), max(counts)
            while (y, m) <= (ey, em):
                ok, add = counts.get((y, m), (0, 0))
                self.months.append((y, m, ok, add))
                m += 1
                if m == 13:
                    y, m = y + 1, 1
        if self._anim:
            self._anim.stop()
        self._anim = QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(1100)
        self._anim.setEasingCurve(QEasingCurve.OutCubic)
        self._anim.valueChanged.connect(lambda v: (setattr(self, "prog", float(v)), self.update()))
        self._anim.start()

    def _plot(self) -> QRectF:
        return QRectF(46, 12, self.width() - 56, self.height() - 40)

    @staticmethod
    def _nice(v: int) -> int:
        if v <= 4:
            return 4 if v > 2 else 2
        mag = 10 ** int(math.log10(v))
        for k in (1, 2, 2.5, 5, 10):
            if v <= k * mag:
                return int(math.ceil(k * mag)) + (int(math.ceil(k * mag)) % 2)
        return v

    def mouseMoveEvent(self, e) -> None:
        plot, n = self._plot(), len(self.months)
        idx = -1
        if n and plot.left() <= e.position().x() <= plot.right():
            idx = int((e.position().x() - plot.left()) / (plot.width() / n))
        if idx != self.hover:
            self.hover = idx
            self.update()

    def leaveEvent(self, _e) -> None:
        self.hover = -1
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        plot, n = self._plot(), len(self.months)
        if not n:
            p.setPen(T("muted"))
            p.setFont(ui_font(13))
            p.drawText(QRectF(self.rect()), Qt.AlignCenter, "Run a sync to see your timeline")
            return
        top = self._nice(max(ok + add for _y, _m, ok, add in self.months))
        p.setFont(ui_font(12))
        for k in range(3):
            y = plot.bottom() - plot.height() * k / 2
            p.setPen(QPen(T("border", 0.9 if k == 0 else 0.5), 1))
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            p.setPen(T("faint"))
            p.drawText(QRectF(0, y - 8, plot.left() - 8, 16), Qt.AlignRight | Qt.AlignVCenter, f"{top * k / 2:g}")
        step = plot.width() / n
        bw = max(1.5, min(step * 0.74, 26))
        for i, (y_, m_, ok, add) in enumerate(self.months):
            x = plot.left() + i * step + (step - bw) / 2
            if i == self.hover:
                p.setPen(Qt.NoPen)
                p.setBrush(T("surface2"))
                p.drawRoundedRect(QRectF(plot.left() + i * step, plot.top(), step, plot.height()), 4, 4)
            h_ok = plot.height() * ok / top * self.prog
            h_add = plot.height() * add / top * self.prog
            rad = min(3.0, bw / 2)
            if ok:
                r = QRectF(x, plot.bottom() - h_ok, bw, h_ok)
                g = QLinearGradient(r.topLeft(), r.bottomLeft())
                g.setColorAt(0, T("text" if i == self.hover else "muted"))
                g.setColorAt(1, T("text" if i == self.hover else "muted"))
                p.setBrush(g)
                p.setPen(Qt.NoPen)
                p.drawRoundedRect(r, rad, rad)
            if add:
                r = QRectF(x, plot.bottom() - h_ok - h_add, bw, h_add)
                p.setBrush(T("amber"))
                p.setPen(Qt.NoPen)
                p.drawRoundedRect(r, rad, rad)
        # year ticks
        years = [(i, y_) for i, (y_, m_, _o, _a) in enumerate(self.months) if m_ == 1 or (i == 0 and len(self.months) > 1 and self.months[0][1] <= 8)]
        every = 1 if len(years) <= 9 else 2
        p.setFont(ui_font(12, 600))
        for k, (i, y_) in enumerate(years):
            x = plot.left() + i * step
            p.setPen(QPen(T("border"), 1))
            p.drawLine(QPointF(x, plot.bottom()), QPointF(x, plot.bottom() + 5))
            if k % every == 0:
                p.setPen(T("muted"))
                p.drawText(QRectF(x - 2, plot.bottom() + 7, 50, 16), Qt.AlignLeft | Qt.AlignVCenter, str(y_))
        if 0 <= self.hover < n:
            y_, m_, ok, add = self.months[self.hover]
            lines = [f"{self.MONTHS[m_ - 1]} {y_}", f"{ok + add} video{'s' if ok + add != 1 else ''}"]
            if add:
                lines.append(f"{add} waiting to be added")
            p.setFont(ui_font(12, 600))
            fm = QFontMetrics(p.font())
            w = max(fm.horizontalAdvance(s) for s in lines) + 22
            h = 14 + 19 * len(lines)
            bx = min(max(plot.left() + self.hover * step + step / 2 - w / 2, 4), self.width() - w - 4)
            by = max(2, plot.bottom() - plot.height() * (ok + add) / top - h - 10)
            p.setPen(QPen(T("border"), 1))
            p.setBrush(T("surface3"))
            p.drawRoundedRect(QRectF(bx, by, w, h), 10, 10)
            for k, s in enumerate(lines):
                p.setPen(T("text") if k < 2 else T("amber"))
                p.setFont(ui_font(12, 700 if k == 0 else 500))
                p.drawText(QRectF(bx + 11, by + 8 + 19 * k, w - 14, 19), Qt.AlignVCenter, s)


class NavButton(QAbstractButton):
    HEIGHT = 41                                           # sidebar buttons: bigger target, bigger icon and text

    def __init__(self, icon_name: str, text: str):
        super().__init__()
        self.icon_name, self.badge, self.badge_key = icon_name, 0, "amber"
        self.setText(text)
        self.setCheckable(True)
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(self.HEIGHT)
        self.setAttribute(Qt.WA_Hover, True)

    def sizeHint(self) -> QSize:
        return QSize(236, self.HEIGHT)

    def set_badge(self, n: int, key: str = "amber") -> None:
        self.badge, self.badge_key = n, key
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(12, 2, -12, -2)
        p.setPen(Qt.NoPen)
        if self.isChecked():
            g = QLinearGradient(r.topLeft(), r.topRight())
            g.setColorAt(0, T("accent", 0.13))
            g.setColorAt(1, T("accent", 0.02))
            p.setBrush(g)
            p.drawRoundedRect(r, 10, 10)
            p.setBrush(T("accent"))
            p.drawRoundedRect(QRectF(2, r.top() + 10, 3.5, r.height() - 20), 1.75, 1.75)
        elif self.underMouse():
            p.setBrush(T("surface2"))
            p.drawRoundedRect(r, 10, 10)
        col = T("text") if self.isChecked() else T("muted")
        draw_icon(p, self.icon_name, QRectF(r.x() + 14, r.center().y() - 11, 22, 22), T("accent2") if self.isChecked() else col)
        p.setPen(col)
        p.setFont(ui_font(15, 600 if self.isChecked() else 500))
        p.drawText(QRectF(r.x() + 50, r.y(), r.width() - 80, r.height()), Qt.AlignVCenter | Qt.AlignLeft, self.text())
        if self.badge:
            txt = str(self.badge) if self.badge < 1000 else f"{self.badge / 1000:.1f}k"
            p.setFont(ui_font(12, 700))
            w = QFontMetrics(p.font()).horizontalAdvance(txt) + 14
            br = QRectF(r.right() - w - 10, r.center().y() - 10, w, 20)
            p.setBrush(T(self.badge_key, 0.2))
            p.setPen(Qt.NoPen)
            p.drawRoundedRect(br, 10, 10)
            p.setPen(T(self.badge_key))
            p.drawText(br, Qt.AlignCenter, txt)


class _AvatarLoader(QObject):
    loaded = Signal(bytes)


class CreditsCard(QAbstractButton):
    """"Built by @quonkies" with the profile picture from X. The picture is fetched again at EVERY start (so a new
    profile picture shows up right away) and cached in data/ only as the offline fallback; until it arrives, or if
    the computer is offline, the cached picture (or a monogram) is drawn. Nothing else is sent."""
    HANDLE, URL = "quonkies", "https://x.com/quonkies"
    # unavatar.io mirrors the live X profile picture. `ttl=1h` keeps its own cache short; the changing `t=` makes
    # every launch ask for a fresh copy instead of an old cached one.
    AVATAR_URLS = ("https://unavatar.io/x/quonkies?fallback=false&ttl=1h&t={t}",
                   "https://unavatar.io/twitter/quonkies?fallback=false&ttl=1h&t={t}",
                   "https://unavatar.io/x/quonkies?fallback=false",
                   "https://unavatar.io/twitter/quonkies?fallback=false")
    CACHE = DATA_HOME / "data" / "avatar_quonkies.img"
    ATTEMPTS = 3                                           # a flaky connection at start-up gets a few tries

    def __init__(self):
        super().__init__()
        self.setCursor(Qt.PointingHandCursor)
        self.setFixedHeight(66)
        self.setAttribute(Qt.WA_Hover, True)
        self.setToolTip("Open @quonkies on X")
        self.clicked.connect(lambda: open_url(self.URL))
        self.avatar: Optional[QPixmap] = None
        self._cached: Optional[bytes] = None
        self.loader = _AvatarLoader()
        self.loader.loaded.connect(self._set_avatar)
        try:
            if self.CACHE.exists():
                self._cached = self.CACHE.read_bytes()
                self._set_avatar(self._cached, save=False)        # shown instantly, replaced as soon as the fresh one lands
        except OSError:
            pass
        threading.Thread(target=self._download, daemon=True).start()   # every start, not once a week

    @staticmethod
    def _is_image(data: bytes) -> bool:
        return data[:8].startswith(b"\x89PNG") or data[:3] == b"\xff\xd8\xff" or data[:4] == b"RIFF" or data[:3] == b"GIF"

    def _download(self) -> None:
        import urllib.request
        try:
            ctx = updater._ssl_context()                    # certifi bundle: works in the packaged .exe too
        except Exception:
            ctx = None
        stamp = int(time.time() // 600)
        for attempt in range(self.ATTEMPTS):
            for url in self.AVATAR_URLS:
                try:
                    req = urllib.request.Request(url.format(t=stamp), headers={
                        "User-Agent": f"{APP_NAME.replace(' ', '-')}/{GUI_VERSION}", "Accept": "image/*", "Cache-Control": "no-cache"})
                    with urllib.request.urlopen(req, timeout=10, context=ctx) as resp:
                        data = resp.read(3_000_000)
                    if len(data) > 200 and self._is_image(data):
                        if data != self._cached:            # unchanged picture: nothing to redraw or rewrite
                            self.loader.loaded.emit(data)
                        return
                except Exception:                           # offline, blocked, handle missing: try the next source
                    continue
            time.sleep(2 + attempt * 3)

    def sizeHint(self) -> QSize:
        return QSize(236, 66)

    def _download(self) -> None:
        import urllib.request
        for url in self.AVATAR_URLS:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": f"{APP_NAME}/{GUI_VERSION}"})
                with urllib.request.urlopen(req, timeout=8) as resp:
                    data = resp.read(3_000_000)
                if data:
                    self.loader.loaded.emit(data)
                    return
            except Exception:                              # offline, blocked, handle missing: keep the monogram
                continue

    def _set_avatar(self, data: bytes, save: bool = True) -> None:
        pm = QPixmap()
        if not pm.loadFromData(data) or pm.isNull():
            return
        self.avatar = pm.scaled(96, 96, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
        self._cached = data
        if save:
            try:
                self.CACHE.parent.mkdir(parents=True, exist_ok=True)
                self.CACHE.write_bytes(data)
            except OSError:
                pass
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setRenderHint(QPainter.SmoothPixmapTransform)
        r = QRectF(self.rect()).adjusted(12, 3, -12, -3)
        p.setPen(QPen(T("border"), 1))
        p.setBrush(T("surface2") if self.underMouse() else T("surface"))
        p.drawRoundedRect(r, 10, 10)
        d = 40.0
        av = QRectF(r.x() + 12, r.center().y() - d / 2, d, d)
        path = QPainterPath()
        path.addEllipse(av)
        if self.avatar is not None:
            p.save()
            p.setClipPath(path)
            p.drawPixmap(av.toRect(), self.avatar)
            p.restore()
        else:
            g = QLinearGradient(av.topLeft(), av.bottomRight())
            g.setColorAt(0, T("accent"))
            g.setColorAt(1, T("accent2"))
            p.setPen(Qt.NoPen)
            p.setBrush(g)
            p.drawEllipse(av)
            p.setPen(T("onaccent"))
            p.setFont(ui_font(20, 600))
            p.drawText(av, Qt.AlignCenter, self.HANDLE[0].upper())
        p.setPen(QPen(T("border"), 1))
        p.setBrush(Qt.NoBrush)
        p.drawEllipse(av)
        tx = av.right() + 12
        tw = r.right() - tx - 8
        p.setPen(T("faint"))
        p.setFont(ui_font(12, 500))
        p.drawText(QRectF(tx, r.center().y() - 19, tw, 16), Qt.AlignVCenter | Qt.AlignLeft, "Built by")
        p.setPen(T("text"))
        p.setFont(ui_font(15, 600))
        p.drawText(QRectF(tx, r.center().y() - 3, tw, 20), Qt.AlignVCenter | Qt.AlignLeft, f"@{self.HANDLE}")


class Toast(QFrame):
    """One floating notification, bottom-right, fades in and out."""
    COLORS = {"success": "green", "info": "accent2", "warn": "amber", "error": "red"}

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setObjectName("toast")
        self.setFixedWidth(380)
        self._key, self._action = "info", None
        self.dot = QLabel()
        self.dot.setFixedSize(26, 26)
        self.title = label("", "")
        self.title.setFont(ui_font(13, 700))
        self.msg = label("", "muted", wrap=True)
        self.msg.setFont(ui_font(12))
        self.act = button("", "ghost")
        self.act.clicked.connect(self._run_action)
        self.close_btn = button("", "ghost", "close", "Dismiss")
        self.close_btn.setFixedWidth(30)
        self.close_btn.clicked.connect(self.dismiss)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addWidget(self.title)
        text.addWidget(self.msg)
        row = QHBoxLayout()
        row.addStretch()
        row.addWidget(self.act)
        text.addLayout(row)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 8, 10)
        lay.setSpacing(12)
        lay.addWidget(self.dot, 0, Qt.AlignTop)
        lay.addLayout(text, 1)
        lay.addWidget(self.close_btn, 0, Qt.AlignTop)
        self.fx = QGraphicsOpacityEffect(self)
        self.setGraphicsEffect(self.fx)
        self.fade = QPropertyAnimation(self.fx, b"opacity", self)
        self.fade.setDuration(220)
        self._closing = False
        self.fade.finished.connect(lambda: self.hide() if self._closing else None)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self.dismiss)
        self.hide()

    def paintEvent(self, e) -> None:
        super().paintEvent(e)

    def popup(self, kind: str, title: str, message: str, action_text: str = "", action=None, ms: int = 7000) -> None:
        self._key = self.COLORS.get(kind, "accent2")
        pm = icon_pixmap({"success": "check", "warn": "warn", "error": "warn", "info": "dot"}.get(kind, "dot"), T.c[self._key], 22)
        self.dot.setPixmap(pm)
        self.dot.setAlignment(Qt.AlignCenter)
        self.title.setText(title)
        self.msg.setText(message)
        self.msg.setVisible(bool(message))
        self._action = action
        self.act.setText(action_text)
        self.act.setVisible(bool(action_text))
        self.adjustSize()
        self.place()
        self.show()
        self.raise_()
        self._closing = False
        self.fade.stop()
        self.fade.setStartValue(self.fx.opacity())
        self.fade.setEndValue(1.0)
        self.fade.start()
        self.timer.start(ms)

    def place(self) -> None:
        par = self.parentWidget()
        if par:
            self.move(par.width() - self.width() - 26, par.height() - self.height() - 58)

    def _run_action(self) -> None:
        cb, self._action = self._action, None
        self.dismiss()
        if cb:
            cb()

    def dismiss(self) -> None:
        if not self.isVisible():
            return
        self.timer.stop()
        self.fade.stop()
        self.fade.setStartValue(self.fx.opacity())
        self.fade.setEndValue(0.0)
        self._closing = True
        self.fade.start()


class Confetti(QWidget):
    @staticmethod
    def _colors() -> list:
        return [T.c[k] for k in ("accent", "accent2", "text", "green", "amber", "blue")]

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WA_TransparentForMouseEvents)
        self.parts: list = []
        self.t0 = 0.0
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.hide()

    def burst(self) -> None:
        par = self.parentWidget()
        self.setGeometry(par.rect())
        w, h = self.width(), self.height()
        self.parts = []
        for _ in range(170):
            side = random.choice((-1, 1))
            self.parts.append(dict(x=w * (0.5 + side * 0.5 * random.random() * 0.3) + random.uniform(-40, 40), y=h * 0.95,
                                   vx=random.uniform(-7, 7) + side * random.uniform(0, 4), vy=random.uniform(-26, -12),
                                   rot=random.uniform(0, 360), vr=random.uniform(-14, 14), w=random.uniform(6, 12),
                                   h=random.uniform(4, 9), col=QColor(random.choice(self._colors())),
                                   round=random.random() < 0.3))
        self.t0 = time.monotonic()
        self.show()
        self.raise_()
        self.timer.start(16)

    def _tick(self) -> None:
        for q in self.parts:
            q["vy"] += 0.62
            q["vx"] *= 0.992
            q["x"] += q["vx"]
            q["y"] += q["vy"]
            q["rot"] += q["vr"]
        if time.monotonic() - self.t0 > 4.2 or all(q["y"] > self.height() + 30 for q in self.parts):
            self.timer.stop()
            self.hide()
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        fade = max(0.0, min(1.0, (4.2 - (time.monotonic() - self.t0)) / 1.0))
        p.setPen(Qt.NoPen)
        for q in self.parts:
            col = QColor(q["col"])
            col.setAlphaF(fade)
            p.setBrush(col)
            p.save()
            p.translate(q["x"], q["y"])
            p.rotate(q["rot"])
            if q["round"]:
                p.drawEllipse(QPointF(0, 0), q["w"] / 2, q["w"] / 2)
            else:
                p.drawRect(QRectF(-q["w"] / 2, -q["h"] / 2, q["w"], q["h"]))
            p.restore()


# ===================================================================================== settings & project data
DEFAULTS = dict(theme="dark", data_dir=str(DATA_HOME / "data"), secrets_dir=str(DATA_HOME / "secrets"),
                playlist_title=engine.DEFAULT_TITLE, playlist_privacy="private", use_playlist="", title_sort="natural",
                only_privacy=["private", "unlisted", "public"], remove_duplicates=False, write_delay=0.5,
                daily_quota=engine.DEFAULT_DAILY_QUOTA, open_browser=True, delimiter="comma", verbose=False,
                confetti=True, onboarded=False, setup_skipped=False, thumbnail_notice_closed=False,
                upload_folder="", upload_privacy="private", upload_kids="default", upload_count=engine.UPLOAD_DAILY_LIMIT,
                upload_description="",
                upload_daily=engine.UPLOAD_DAILY_LIMIT, upload_from_modified=False, upload_mbps=0, palette=3,
                **COLOR_DEFAULTS)


class GuiSettings(dict):
    def __init__(self, path: Path = SETTINGS_FILE):
        super().__init__(DEFAULTS)
        self.path = path
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if "palette" not in data and data.get("accent_sat") == 0 and data.get("accent_hue", 215) == 215:
                data.pop("accent_sat")                     # the old gray default, not a choice: take the blue one
            if data.get("palette", 1) < 3 and data.get("bg_tint") == 0 and data.get("bg_hue", 230) == 230:
                data.pop("bg_tint")                        # untouched neutral background: take the cool tint
                data.pop("bg_hue", None)
            data.pop("palette", None)
            self.update({k: v for k, v in data.items() if k in DEFAULTS})
        except (OSError, ValueError):
            pass

    def save(self) -> None:
        try:
            engine.atomic_write(self.path, json.dumps(dict(self), indent=2) + "\n")
        except OSError:
            pass

    def engine_settings(self) -> "engine.Settings":
        return engine.Settings(data_dir=Path(self["data_dir"]), secrets_dir=Path(self["secrets_dir"]),
                               delimiter=engine.DELIMITERS.get(self["delimiter"], ","))


def read_csv_rows(path: Path) -> list:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except OSError:
        return []
    first = text.splitlines()[0] if text.strip() else ""
    delim = max(",;\t", key=first.count)
    return list(csv.DictReader(io.StringIO(text), delimiter=delim))


class Snapshot:
    """Everything the UI shows, read from the engine's own files (they are the source of truth)."""

    def __init__(self, gs: GuiSettings):
        st = self.st = gs.engine_settings()
        self.client_ok, self.client_kind, self.client_project = st.client_secret.exists(), "", ""
        if self.client_ok:
            try:
                data = json.loads(st.client_secret.read_text(encoding="utf-8-sig"))
                self.client_kind = "installed" if "installed" in data else "web" if "web" in data else "unknown"
                section = data.get("installed") or data.get("web") or {}
                self.client_project = str(section.get("project_id", "")) if isinstance(section, dict) else ""
            except (OSError, ValueError, AttributeError):
                self.client_kind = "unreadable"
        self.token_read, self.token_write = st.token_read.exists(), st.token_write.exists()
        self.signin_warn = {w: (engine.signin_age_warning(engine.signin_age_days(st, w == "write"))
                                if (self.token_write if w == "write" else self.token_read) else "")
                            for w in ("read", "write")}              # Google expires Testing-app sign-ins after 7 days
        self.plan = self._json(st.plan)
        self.state = self._json(st.state) or {}
        self.ver = self._json(st.verification)
        self.rows = read_csv_rows(st.proposed)
        self.stored = read_csv_rows(st.stored_dates)
        self.videos = {r.get("video_id", ""): r for r in read_csv_rows(st.all_videos)}      # length and thumbnail
        self.review = read_csv_rows(st.review)
        self.overrides = read_csv_rows(st.overrides)
        plan = self.plan or {}
        self.entries = plan.get("entries", [])
        self.plan_id = plan.get("plan_id", "")
        self.channel = (plan.get("channel") or {}).get("title", "") or ""
        pl = self.state.get("playlist") or {}
        self.playlist_id = pl.get("id") or (plan.get("sync") or {}).get("playlist_id", "")
        if str(self.playlist_id).startswith("("):
            self.playlist_id = pl.get("id", "")
        self.playlist_title = pl.get("title") or (plan.get("playlist") or {}).get("title") or gs["playlist_title"]
        self.playlist_privacy = pl.get("privacy") or (plan.get("playlist") or {}).get("privacy", "private")
        counts, sync = plan.get("counts") or {}, plan.get("sync")
        self.found = counts.get("unique_videos", 0)
        self.classified = counts.get("classified", len(self.entries))
        self.n_review_in_playlist = sum(1 for r in self.review if r.get("in_playlist") == "yes")
        self.n_review = max(0, counts.get("manual_review", len(self.review)) - self.n_review_in_playlist)
        self.remove_dups = bool(plan.get("remove_duplicates"))
        self.duplicates = (sync or {}).get("duplicates", 0)
        self.synced_at = parse_iso(plan.get("created_at", ""))
        runs = self.state.get("runs") or []
        self.runs = runs
        # numbers: start from the dry run, then account for what later runs did, then trust a fresh verification
        if sync:
            in_pl, to_add, to_move = self.classified - sync.get("to_add", 0), sync.get("to_add", 0), sync.get("to_move", 0)
        else:
            in_pl, to_add, to_move = 0, self.classified, 0
        last_end = ""
        if self.synced_at:
            for r in runs:
                started = parse_iso(r.get("started", ""))
                if started and started >= self.synced_at:
                    in_pl += r.get("inserted", 0)
                    to_add = max(0, to_add - r.get("inserted", 0))
                    to_move = max(0, to_move - r.get("moved", 0))
                    last_end = max(last_end, r.get("ended", ""))
        ver, fresh = self.ver, False
        if ver and plan:
            checked = parse_iso(ver.get("checked_at", ""))
            fresh = (ver.get("plan_id") == self.plan_id and checked and self.synced_at and checked >= self.synced_at
                     and (not last_end or ver.get("checked_at", "") >= last_end))
        if fresh:
            in_pl, to_add, to_move = ver.get("actual_count", in_pl), ver.get("pending_count", 0), ver.get("misordered_count", 0)
        processed = self.state.get("processed") or {}
        for r in self.rows:                       # videos added by an apply that ran after the last sync are no longer "to add"
            if r.get("action") == "add":
                at = parse_iso((processed.get(r.get("video_id")) or {}).get("at", ""))
                if at and self.synced_at and at >= self.synced_at:
                    r["action"], r["current_position"] = "ok", r.get("position", "")
        self.fresh_verification = bool(fresh)
        self.in_playlist, self.to_add, self.to_move = in_pl, to_add, to_move
        self.ops = to_add + to_move + (self.duplicates if self.remove_dups else 0)
        self.waiting = self.ops
        q = self.state.get("quota") or {}
        self.quota_used = q.get("units", 0) if q.get("day") == engine.pacific_day() else 0
        self._load_upload(st)
        if not plan:
            self.status = ("Not scanned yet", "muted")
        elif fresh and not ver.get("consistent", True):
            self.status = ("Needs attention", "red")
        elif self.waiting:
            self.status = (f"{self.waiting} waiting to apply", "amber")
        else:
            self.status = ("Playlist in sync", "green")

    def _load_upload(self, st) -> None:
        """What the Upload page shows: the plan from `upload-scan`, merged with what `upload` has done since."""
        self.up_plan = self._json(st.upload_plan) or {}
        state = self._json(st.upload_state) or {}
        self.up_plan_id = self.up_plan.get("plan_id", "")
        count = state.get("count") or {}
        self.up_today = int(count.get("attempts", 0)) if count.get("day") == engine.pacific_day() else 0
        done, bad = state.get("uploaded") or {}, state.get("failed") or {}
        self.up_total, self.up_blocked = len(done), engine.parse_blocked(state.get("blocked_until", ""))
        self.up_runs = state.get("runs") or []
        self.up_rows, folder = [], Path(self.up_plan.get("folder", "") or ".")
        waiting = failed = 0
        for f in self.up_plan.get("files", []):
            sig = engine.file_signature(f["name"], int(f["size"]), int(f["mtime_ns"]))
            path, note = folder / f["name"], f.get("warning", "")
            if sig in done:
                status = "Uploaded"
                note = "https://youtu.be/" + str(done[sig].get("video_id", ""))
            elif sig in bad:
                status, note, failed = "Failed", str(bad[sig]), failed + 1
            elif not path.is_file():
                status = "Missing"
            else:
                try:
                    info = path.stat()
                    changed = info.st_size != int(f["size"]) or info.st_mtime_ns != int(f["mtime_ns"])
                except OSError:
                    changed = True
                status = "Changed" if changed else "Waiting"
                waiting += 0 if changed else 1
            self.up_rows.append(dict(date=f.get("date", ""), title=f["title"], size=int(f["size"]), status=status, note=note))
        self.up_waiting, self.up_failed = waiting, failed

    @staticmethod
    def _json(path: Path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None


def suggest_date(hints: str) -> Optional[str]:
    """One clear YYYYMMDD / YYYY-MM-DD style date in the title text -> 'YYYY-MM-DD'. Anything unclear -> None
    (the GUI only ever *proposes*; you accept or not)."""
    found = set()
    for h in re.split(r";\s*", hints or ""):
        h = h.strip()
        m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})", h) or re.fullmatch(r"(\d{4})[-./_](\d{1,2})[-./_](\d{1,2})", h)
        if not m:
            continue
        try:
            d = dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue
        if engine.override_date_in_range(d):
            found.add(d.isoformat())
    return found.pop() if len(found) == 1 else None


# ===================================================================================================== jobs
class StreamToSignal(io.TextIOBase):
    """File-like object that hands every complete line to a callback (used instead of the terminal)."""

    def __init__(self, emit):
        super().__init__()
        self._emit, self._buf = emit, ""

    def writable(self) -> bool:
        return True

    def write(self, s) -> int:
        self._buf += str(s)
        while "\n" in self._buf:
            line, self._buf = self._buf.split("\n", 1)
            self._emit(line.rstrip("\r"))
        return len(s)

    def flush(self) -> None:
        if self._buf.strip():
            self._emit(self._buf.rstrip("\r\n"))
        self._buf = ""


@contextlib.contextmanager
def keep_awake():
    """Keep the PC from going to sleep while a job runs. Windows: SetThreadExecutionState, which is per thread, so this
    must be entered AND left in the thread that runs the job (Job.run does). macOS: `caffeinate -i -w <our pid>`.
    Elsewhere nothing happens. It is always released when the block ends (finished, error or Stop) and a failure to
    set it up never stops the job."""
    release = None
    try:
        if sys.platform == "win32":
            import ctypes
            fn = ctypes.windll.kernel32.SetThreadExecutionState
            fn.argtypes, fn.restype = [ctypes.c_uint], ctypes.c_uint
            ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
            fn(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            release = lambda: fn(ES_CONTINUOUS)                     # clears the request for this thread
        elif sys.platform == "darwin":
            proc = subprocess.Popen(["caffeinate", "-i", "-w", str(os.getpid())],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

            def release(_p=proc):
                _p.terminate()
                _p.wait(timeout=3)
    except Exception:                                               # no caffeinate, no ctypes...: just carry on
        release = None
    try:
        yield
    finally:
        if release is not None:
            try:
                release()
            except Exception:
                pass


class Job(QThread):
    """Runs one engine command (exactly what `python yt_chrono_archive.py <argv>` would do) in the background."""
    line = Signal(str)
    finished_code = Signal(int)

    def __init__(self, kind: str, label_text: str, argv: list, parent=None):
        super().__init__(parent)
        self.kind, self.label_text, self.argv = kind, label_text, argv
        self.stop_event = threading.Event()
        self.started_at = time.monotonic()

    def request_stop(self) -> None:
        self.stop_event.set()

    # make the engine's gateway stoppable between API calls and during back-off sleeps
    def _guard(self, gw) -> None:
        stop = self.stop_event

        def check():
            if stop.is_set():
                raise KeyboardInterrupt()

        for name in ("get_my_channel", "list_upload_refs", "get_video_details", "list_my_playlists", "list_playlist_items",
                     "list_playlist_items_patient", "create_playlist", "insert_playlist_item", "move_playlist_item",
                     "delete_playlist_item", "upload_video"):
            orig = getattr(gw, name, None)
            if orig is not None:
                def wrapped(*a, _o=orig, **k):
                    check()
                    return _o(*a, **k)
                setattr(gw, name, wrapped)
        real_sleep = gw.sleep

        def interruptible_sleep(seconds):
            end = time.monotonic() + seconds
            while True:
                check()
                left = end - time.monotonic()
                if left <= 0:
                    return
                real_sleep(min(0.2, left))
        gw.sleep = interruptible_sleep

    def run(self) -> None:
        code = engine.EXIT_ERROR
        original_connect = engine.connect

        def guarded_connect(*a, **k):
            gw = original_connect(*a, **k)
            self._guard(gw)
            return gw

        engine.connect = guarded_connect
        stream = StreamToSignal(self.line.emit)
        try:
            with keep_awake(), contextlib.redirect_stdout(stream), contextlib.redirect_stderr(stream):
                try:
                    code = engine.main(self.argv)
                except SystemExit as exc:
                    code = exc.code if isinstance(exc.code, int) else engine.EXIT_SETUP
                except KeyboardInterrupt:
                    code = engine.EXIT_INCOMPLETE
                except BaseException as exc:                              # never let a thread die silently
                    self.line.emit(f"SOMETHING WENT WRONG: {type(exc).__name__}: {exc}")
        finally:
            engine.connect = original_connect
            stream.flush()
            self.finished_code.emit(int(code))


LINE_STYLES = [
    (re.compile(r"FAILED|SETUP NEEDED|SIGN-IN PROBLEM|SOMETHING WENT WRONG|\[MISSING\]|\[missing\]|\[ERROR\]|PROBLEMS|API error"), "red"),
    (re.compile(r"WARNING|\[warn\]|temporary|note:|NOT done|quota is used up|Hit the daily"), "amber"),
    (re.compile(r"^\[\d+\]\s+(added|uploaded)|\[ok\]|Signed in|Nothing to do|Sign-in saved"), "green"),
    (re.compile(r"^\[\d+\]\s+moved|^\[\d+\]\s+removed"), "blue"),
    (re.compile(r"PLAN ID|DRY RUN|STOPPED|^={5,}|^---\s+Batch"), "accent2"),
    (re.compile(r"^\s{2}[0-9 ]+  \d{4}-\d{2}-\d{2}"), "muted"),
]


def colorize(line: str) -> str:
    esc = line.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace(" ", "&nbsp;")
    esc = re.sub(r"(https?://[^\s&<]+)", lambda m: f'<a style="color:{T.c["accent2"]}" href="{m.group(1)}">{m.group(1)}</a>', esc)
    key = next((k for rx, k in LINE_STYLES if rx.search(line)), None)
    weight = "font-weight:700;" if key in ("accent2",) and ("PLAN ID" in line or "STOPPED" in line) else ""
    return f'<span style="color:{T.c[key] if key else T.c["text"]};{weight}">{esc or "&nbsp;"}</span>'


# =============================================================================================== pages (1/2)
from PySide6.QtWidgets import QStyle, QStyleOptionViewItem  # noqa: E402

STOP_TEXT = {"complete": ("Completed", "green"), "limit": ("Reached your limit", "amber"),
             "quota": ("Daily quota reached", "amber"), "max_units": ("Unit cap reached", "amber"),
             "manual_sort": ("Needs Manual sort", "red"), "mismatch": ("Stopped: mismatch", "red"),
             "unexpected_position": ("Stopped: unexpected position", "red"), "api_trouble": ("YouTube trouble", "amber"),
             "daily_limit": ("Daily cap reached", "amber"), "channel_limit": ("Channel limit reached", "amber"),
             "blocked": ("Blocked until tomorrow", "amber"),
             "failures": ("Repeated failures", "red"), "interrupted": ("Stopped by you", "muted")}


class Page(QWidget):
    """Base class: every page can be refreshed from a Snapshot and re-themed."""

    def __init__(self, win: "MainWindow"):
        super().__init__()
        self.win = win
        self.setObjectName("page")

    def refresh(self, snap: Snapshot) -> None:
        pass

    def retheme(self) -> None:
        pass

    @staticmethod
    def header(title: str, subtitle: str = "", *right) -> QVBoxLayout:
        """Title block at a fixed height, then an optional toolbar row: the same on every page."""
        head = QWidget()
        head.setFixedHeight(56)
        col = vbox(label(title, obj="h1"), label(subtitle, "muted"), None, spacing=2)
        head.setLayout(col)
        out = QVBoxLayout()
        out.setSpacing(16)
        out.addWidget(head)
        if right:
            out.addLayout(hbox(*right, None, spacing=8))
        return out

    @staticmethod
    def scrolling(inner: QWidget) -> QScrollArea:
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setWidget(inner)
        inner.setObjectName("page")
        return sa


class ClickCard(StatCard):
    clicked = Signal()

    def __init__(self, *a):
        super().__init__(*a)
        self.setCursor(Qt.PointingHandCursor)
        self.setProperty("click", "true")
        self.setAttribute(Qt.WA_Hover, True)
        self.setFocusPolicy(Qt.TabFocus)

    def keyPressEvent(self, e) -> None:
        if e.key() in (Qt.Key_Return, Qt.Key_Enter, Qt.Key_Space):
            self.clicked.emit()
        else:
            super().keyPressEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()


def stat_strip(*stats) -> QFrame:
    """Several figures in one card, side by side."""
    row = QHBoxLayout()
    row.setSpacing(0)
    for i, stat in enumerate(stats):
        if i:
            line = QFrame()
            line.setObjectName("divider")
            line.setFixedWidth(1)
            row.addWidget(line)
        row.addWidget(stat, 1)
    f = card(row, "strip", (4, 4, 4, 4))
    return f


class EmptyState(QFrame):
    """Icon, heading, one line of help and, optionally, a button."""

    def __init__(self, icon: str, title: str, text: str = "", action: Optional[QPushButton] = None):
        super().__init__()
        self.setObjectName("empty")
        self.icon, self.mark = icon, QLabel()
        self.line = label(text, "muted", wrap=True)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 32, 32, 32)
        lay.setSpacing(8)
        lay.addStretch()
        for w in (self.mark, label(title, obj="emptytitle"), self.line):
            w.setAlignment(Qt.AlignCenter)
            lay.addWidget(w)
        if action:
            lay.addSpacing(8)
            lay.addWidget(action, 0, Qt.AlignHCenter)
        lay.addStretch()
        self.retheme()

    def retheme(self) -> None:
        self.mark.setPixmap(icon_pixmap(self.icon, T("faint"), 40))

    def setText(self, text: str) -> None:
        self.line.setText(text)

    def showEvent(self, e) -> None:
        self.retheme()
        super().showEvent(e)


class RowHover(QStyledItemDelegate):
    """Lights up the whole row under the pointer."""

    def __init__(self, view):
        super().__init__(view)
        self.row, self.view = -1, view
        view.setMouseTracking(True)
        view.entered.connect(lambda i: self._set(i.row()))
        view.viewport().installEventFilter(self)

    def _set(self, row: int) -> None:
        self.row = row
        self.view.viewport().update()

    def eventFilter(self, obj, e) -> bool:
        if e.type() == QEvent.Leave:
            self._set(-1)
        return False

    def paint(self, p, opt, idx) -> None:
        if idx.row() == self.row:
            p.fillRect(opt.rect, T("surface2"))
        super().paint(p, opt, idx)


# ------------------------------------------------------------------------------------------------ dashboard
class DashboardPage(Page):
    def __init__(self, win):
        super().__init__(win)
        # hero
        self.channel = label("Your channel", obj="h2")
        self.status = Pill("Not scanned yet", "muted")
        self.priv = Pill("private", "accent2", dot=False)
        self.meta = label("", "muted")
        self.hint = label("", "muted", wrap=True)
        self.hint.setFont(ui_font(15))
        self.open_pl = button("Open playlist", "ghost", "external", "Open the archive playlist on YouTube")
        self.open_pl.clicked.connect(self._open_playlist)
        self.copy_plan = button("Copy plan ID", "ghost", "copy", "Copy the approval code of the current plan")
        self.copy_plan.clicked.connect(self._copy_plan)
        pills = hbox(self.status, self.priv, self.meta, None, spacing=10)
        hero_l = QVBoxLayout()
        hero_l.setSpacing(8)
        hero_l.addWidget(self.channel)
        hero_l.addLayout(pills)
        self._next = None
        self.next_btn = button("", "primary")
        self.next_btn.clicked.connect(lambda: self._next() if self._next else None)
        hero_l.addLayout(hbox(self.hint, self.next_btn, spacing=14))
        hero_l.itemAt(hero_l.count() - 1).layout().setStretch(0, 1)
        side = QVBoxLayout()
        side.addWidget(self.open_pl)
        side.addWidget(self.copy_plan)
        side.addStretch()
        hero_row = QHBoxLayout()
        hero_row.addLayout(hero_l, 1)
        hero_row.addLayout(side)
        self.hero = card(hero_row, "hero", (26, 22, 22, 22))

        # onboarding banner
        self.banner = QFrame()
        self.banner.setObjectName("banner")
        bl = QHBoxLayout(self.banner)
        bl.setContentsMargins(18, 12, 14, 12)
        bl.addWidget(label("Google credentials are missing. Drop your client_secret.json onto this window, or open Setup for the 2-minute guide.", wrap=True), 1)
        b = button("Open Setup")
        b.clicked.connect(lambda: win.goto("setup"))
        bl.addWidget(b)

        # stats
        self.c_found = ClickCard("Videos found", "dashboard", "accent2")
        self.c_dated = ClickCard("With a title date", "check", "blue")
        self.c_in = ClickCard("In the playlist", "playlist", "green")
        self.c_wait = ClickCard("Waiting to apply", "bolt", "amber")
        self.c_rev = ClickCard("Need review", "review", "red")
        self.c_in.clicked.connect(lambda: win.goto("playlist"))
        self.c_dated.clicked.connect(lambda: win.goto("playlist"))
        self.c_wait.clicked.connect(lambda: win.goto("playlist", "add"))
        self.c_rev.clicked.connect(lambda: win.goto("review"))
        self.c_found.clicked.connect(lambda: win.goto("reports"))
        stats = stat_strip(self.c_found, self.c_dated, self.c_in, self.c_wait, self.c_rev)

        # timeline + quota
        self.hist = Histogram()
        legend = hbox(self._legend("muted", "In playlist"), self._legend("amber", "Waiting to be added"), None, spacing=16)
        tl = QVBoxLayout()
        tl.addLayout(hbox(label("Your timeline", obj="h2"), None, label("videos per month, by title date", "muted")))
        tl.addWidget(self.hist, 1)
        tl.addLayout(legend)
        self.timeline_card = card(tl)
        self.ring = QuotaRing()
        self.reset = label("", "muted")
        self.reset.setAlignment(Qt.AlignCenter)
        self.reset.setFont(ui_font(12, 600))
        ql = QVBoxLayout()
        ql.addWidget(label("API quota", obj="h2"))
        ql.addWidget(self.ring, 1)
        ql.addWidget(self.reset)
        note = label("Counts what this tool used today. YouTube allows 10,000 units a day; each add or move costs 50.", "faint", wrap=True)
        note.setFont(ui_font(12))
        ql.addWidget(note)
        self.quota_card = card(ql)
        self.quota_card.setFixedWidth(290)
        mid = hbox(self.timeline_card, self.quota_card, spacing=14)
        mid.setStretch(0, 1)

        # actions
        self.b_sync = button("Sync  \u00b7  dry run", "", "sync", "Read your channel and the playlist. Changes nothing on YouTube.  (Ctrl+R)")
        self.b_apply = button("Apply plan\u2026", "", "bolt", "Review and approve the plan, then write it to YouTube")
        self.b_verify = button("Verify playlist", "", "shield", "Read-only check of the live playlist against the plan")
        self.b_sync.clicked.connect(win.start_sync)
        self.b_apply.clicked.connect(win.start_apply)
        self.b_verify.clicked.connect(win.start_verify)
        for b_ in (self.b_sync, self.b_apply, self.b_verify):
            b_.setMinimumHeight(40)
        self.actions = QWidget()
        self.actions.setLayout(hbox(self.b_sync, self.b_apply, self.b_verify, None, spacing=8))

        # runs
        self.runs = QTableWidget(0, 6)
        self.runs.setItemDelegate(RowHover(self.runs))
        self.runs.setHorizontalHeaderLabels(["STARTED", "RESULT", "ADDED", "MOVED", "FAILED", "QUOTA UNITS"])
        self.runs.verticalHeader().setVisible(False)
        self.runs.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.runs.setSelectionMode(QAbstractItemView.NoSelection)
        self.runs.setShowGrid(False)
        self.runs.setMinimumHeight(200)
        self.runs.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.runs.verticalHeader().setDefaultSectionSize(34)
        self.runs.setFrameShape(QFrame.NoFrame)
        rl = QVBoxLayout()
        rl.addLayout(hbox(label("Recent runs", obj="h2"), None, label("every apply, newest first", "muted")))
        rl.addWidget(self.runs)
        self.runs_card = card(rl)

        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Dashboard", "Everything about your chronological archive, at a glance"))
        lay.addWidget(self.actions)
        lay.addWidget(self.banner)
        lay.addWidget(self.hero)
        lay.addWidget(stats)
        lay.addLayout(mid)
        lay.addWidget(self.runs_card)
        lay.addStretch()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.scrolling(inner))
        self.snap: Optional[Snapshot] = None
        self.tick = QTimer(self)
        self.tick.timeout.connect(self._countdown)
        self.tick.start(1000)

    @staticmethod
    def _legend(key: str, text: str) -> QWidget:
        w = QWidget()
        w.setLayout(hbox(Dot(key), label(text, "muted"), spacing=8))
        return w

    def _countdown(self) -> None:
        self.reset.setText(f"Resets in {fmt_hms(seconds_until_quota_reset())}  \u00b7  midnight Pacific")

    def _open_playlist(self) -> None:
        if self.snap and self.snap.playlist_id:
            open_url(f"https://www.youtube.com/playlist?list={self.snap.playlist_id}")

    def _copy_plan(self) -> None:
        if self.snap and self.snap.plan_id:
            QGuiApplication.clipboard().setText(self.snap.plan_id)
            self.win.toast("success", "Plan ID copied", self.snap.plan_id, ms=2500)

    def next_step(self, s: Snapshot) -> str:
        if not s.client_ok:
            return "Start by adding your Google credentials (Setup). It takes about two minutes."
        if not s.plan:
            return "Press Sync. It reads your channel and the playlist and changes nothing on YouTube."
        if s.waiting:
            return (f"{s.waiting} step{'s' if s.waiting != 1 else ''} ready: {s.to_add} to add, {s.to_move} to move. "
                    "Look over the Playlist page, then press Apply plan.")
        if s.n_review:
            return f"Every dated video is in place. {s.n_review} video{'s' if s.n_review != 1 else ''} have no usable date \u2014 open Review to fix them."
        return "All caught up. After your next upload, press Sync."

    def next_action(self, s: Snapshot) -> Optional[tuple]:
        """(button text, what it does) for the step next_step() describes."""
        if not s.client_ok:
            return "Open Setup", lambda: self.win.goto("setup")
        if not s.plan:
            return "Sync now", self.win.start_sync
        if s.waiting:
            return "See the plan", lambda: self.win.goto("playlist", "add" if s.to_add else "move" if s.to_move else "")
        if s.n_review:
            return f"Review {s.n_review} video{'s' if s.n_review != 1 else ''}", lambda: self.win.goto("review")
        return None

    def refresh(self, s: Snapshot) -> None:
        self.snap = s
        step = self.next_action(s)
        self._next = step[1] if step else None
        self.next_btn.setVisible(bool(step))
        self.next_btn.setText(step[0] if step else "")
        first = self.c_found.value.text() == "0"
        self.channel.setText(s.channel or "Your channel")
        self.status.set(*s.status)
        self.priv.set(s.playlist_privacy or "private", "accent2")
        self.priv.setVisible(bool(s.plan))
        when = f"synced {fmt_ago(s.synced_at)}" if s.synced_at else "never synced"
        self.meta.setText(f"{s.playlist_title}  \u00b7  {when}" + (f"  \u00b7  plan {s.plan_id}" if s.plan_id else ""))
        self.hint.setText(self.next_step(s))
        self.open_pl.setVisible(bool(s.playlist_id))
        self.copy_plan.setVisible(bool(s.plan_id))
        self.banner.setVisible(not s.client_ok)
        pct = f"{round(100 * s.classified / s.found)}% have a date" if s.found else ""
        self.c_found.set_value(s.found, "uploads on the channel", not first)
        self.c_dated.set_value(s.classified, pct)
        self.c_in.set_value(s.in_playlist, f"of {s.classified} dated" if s.classified else "")
        self.c_wait.set_value(s.waiting, f"{s.to_add} to add \u00b7 {s.to_move} to move")
        self.c_rev.set_value(s.n_review, "no usable date")
        self.hist.set_rows([(r.get("title_date", ""), r.get("action", "ok")) for r in s.rows])
        self.ring.set_usage(s.quota_used, self.win.gs["daily_quota"])
        self._countdown()
        self.b_apply.setEnabled(bool(s.plan) and s.waiting > 0)
        self.b_apply.setToolTip("" if s.waiting else "Nothing to apply right now")
        self.b_verify.setEnabled(bool(s.plan))
        self.b_sync.setEnabled(s.client_ok)
        runs = list(reversed(s.runs))[:8]
        self.runs.setRowCount(len(runs))
        for i, r in enumerate(runs):
            started = parse_iso(r.get("started", ""))
            text, key = STOP_TEXT.get(r.get("stop_reason", ""), (r.get("stop_reason", "?"), "muted"))
            cells = [started.astimezone().strftime("%b %d, %H:%M") if started else "?", text, r.get("inserted", 0), r.get("moved", 0),
                     r.get("failed", 0), f"{r.get('units_used', 0):,}"]
            for j, v in enumerate(cells):
                it = QTableWidgetItem(str(v))
                if j == 1:
                    it.setForeground(T(key))
                if j >= 2:
                    it.setTextAlignment(Qt.AlignRight | Qt.AlignVCenter)
                self.runs.setItem(i, j, it)
        self.runs_card.setVisible(bool(runs))

    def retheme(self) -> None:
        for b_ in self.findChildren(QPushButton):
            retheme_button(b_)
        if self.snap:
            self.refresh(self.snap)


# ------------------------------------------------------------------------------------------------ playlist
class RowsModel(QAbstractTableModel):
    COLS = [("#", "position"), ("DATE", "title_date"), ("TITLE", "title"), ("NOW", "current_position"),
            ("ACTION", "action"), ("VIDEO ID", "video_id")]
    NUMERIC = {"position", "current_position"}

    def __init__(self):
        super().__init__()
        self.rows: list = []

    def set_rows(self, rows: list) -> None:
        self.beginResetModel()
        self.rows = rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()) -> int:
        return len(self.COLS)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.COLS[section][0]
        return None

    def data(self, idx, role=Qt.DisplayRole):
        if not idx.isValid():
            return None
        row, key = self.rows[idx.row()], self.COLS[idx.column()][1]
        val = row.get(key, "")
        if role == Qt.DisplayRole:
            return val
        if role == Qt.UserRole + 1:                                     # sort key
            if key in self.NUMERIC:
                return int(val) if str(val).isdigit() else 10 ** 9
            return str(val).lower()
        if role == Qt.TextAlignmentRole:
            return int(Qt.AlignRight | Qt.AlignVCenter) if key in self.NUMERIC else int(Qt.AlignLeft | Qt.AlignVCenter)
        if role == Qt.ForegroundRole and key in ("position", "current_position", "video_id", "title_date"):
            return QBrush(T("muted"))
        if role == Qt.ToolTipRole and key == "title":
            return (val + ("\nWarning: " + row["warning"] if row.get("warning") else "")) or None
        if role == Qt.FontRole and key in ("video_id", "title_date"):
            return mono_font(12)
        if role == Qt.UserRole:
            return row
        return None


class RowsFilter(QSortFilterProxyModel):
    def __init__(self):
        super().__init__()
        self.text, self.action = "", ""
        self.setSortRole(Qt.UserRole + 1)

    def set_filter(self, text: Optional[str] = None, action: Optional[str] = None) -> None:
        if text is not None:
            self.text = text.strip().lower()
        if action is not None:
            self.action = action
        self.invalidateFilter()

    def filterAcceptsRow(self, row: int, parent) -> bool:
        return engine.row_matches(self.sourceModel().rows[row], self.text, self.action)


class ActionDelegate(QStyledItemDelegate):
    NAMES = {"ok": ("in order", "green"), "add": ("to add", "amber"), "move": ("to move", "muted")}

    def __init__(self, hover):
        super().__init__(hover.view)
        self.hover = hover

    def paint(self, p, opt, idx) -> None:
        if idx.row() == self.hover.row:
            p.fillRect(opt.rect, T("surface2"))
        o = QStyleOptionViewItem(opt)
        self.initStyleOption(o, idx)
        value, o.text = idx.data(Qt.DisplayRole), ""
        (opt.widget.style() if opt.widget else QApplication.style()).drawControl(QStyle.CE_ItemViewItem, o, p, opt.widget)
        text, key = self.NAMES.get(value, (value, "muted"))
        p.save()
        p.setRenderHint(QPainter.Antialiasing)
        p.setFont(ui_font(12, 700))
        w = QFontMetrics(p.font()).horizontalAdvance(text) + 18
        r = QRectF(opt.rect.x() + 6, opt.rect.center().y() - 10, w, 20)
        p.setPen(Qt.NoPen)
        p.setBrush(T(key, 0.18))
        p.drawRoundedRect(r, 10, 10)
        p.setPen(T(key))
        p.drawText(r, Qt.AlignCenter, text)
        p.restore()


class PlaylistPage(Page):
    def __init__(self, win):
        super().__init__(win)
        self.model, self.proxy = RowsModel(), RowsFilter()
        self.proxy.setSourceModel(self.model)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search title, date or video ID\u2026   (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(300)
        self.search.textChanged.connect(lambda t: (self.proxy.set_filter(text=t), self._count()))
        self.chips: dict = {}
        grp = QButtonGroup(self)
        chip_row = QHBoxLayout()
        chip_row.setSpacing(8)
        for key, text in (("", "All"), ("add", "To add"), ("move", "To move"), ("ok", "In order"), ("warn", "Warnings")):
            b = button(text, "chip")
            b.setCheckable(True)
            b.setChecked(key == "")
            grp.addButton(b)
            b.clicked.connect(lambda _c=False, k=key: (self.proxy.set_filter(action=k), self._count()))
            self.chips[key] = b
            chip_row.addWidget(b)
        chip_row.addStretch()
        chip_row.addWidget(self.search)
        self.count = label("", "muted")
        to_dash = button("Go to Dashboard", "primary")
        to_dash.clicked.connect(lambda: win.goto("dashboard"))
        self.table = QTableView()
        self.table.setModel(self.proxy)
        hover = RowHover(self.table)
        self.table.setItemDelegate(hover)
        self.table.setItemDelegateForColumn(4, ActionDelegate(hover))
        self.table.setSortingEnabled(True)
        self.table.sortByColumn(0, Qt.AscendingOrder)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(False)
        self.table.setWordWrap(False)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.table.doubleClicked.connect(self._open_row)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(2, QHeaderView.Stretch)
        h.setSectionResizeMode(0, QHeaderView.Fixed)
        h.setSectionResizeMode(1, QHeaderView.Fixed)
        h.setSectionResizeMode(3, QHeaderView.Fixed)
        h.setSectionResizeMode(4, QHeaderView.Fixed)
        h.setSectionResizeMode(5, QHeaderView.Fixed)
        for col, w in enumerate((70, 112, 100, 76, 110, 130)):
            self.table.setColumnWidth(col, w)
        self.empty = EmptyState("playlist", "No playlist yet", "Run a Sync from the Dashboard to see the order here.", to_dash)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Playlist order", "Where every video belongs, oldest title date first.  Double-click a row to open it on YouTube."))
        lay.addLayout(chip_row)
        lay.addWidget(self.table, 1)
        lay.addWidget(self.empty, 1)
        lay.addWidget(self.count)

    def focus_search(self) -> None:
        self.search.setFocus()
        self.search.selectAll()

    def set_action_filter(self, key: str) -> None:
        self.chips[key].setChecked(True)
        self.proxy.set_filter(action=key)
        self._count()

    def refresh(self, s: Snapshot) -> None:
        rows = s.rows
        self.model.set_rows(rows)
        self.chips[""].setText(f"All  {len(rows)}")
        for key, text in (("add", "To add"), ("move", "To move"), ("ok", "In order")):
            self.chips[key].setText(f"{text}  {sum(1 for r in rows if r.get('action') == key)}")
        self.chips["warn"].setText(f"Warnings  {sum(1 for r in rows if (r.get('warning') or '').strip())}")
        self.empty.setVisible(not rows)
        self.table.setVisible(bool(rows))
        self._count()

    def _count(self) -> None:
        self.count.setText(f"Showing {self.proxy.rowCount():,} of {self.model.rowCount():,} videos")

    def _row(self, index) -> dict:
        return self.proxy.mapToSource(index).data(Qt.UserRole) or self.model.rows[self.proxy.mapToSource(index).row()]

    def _open_row(self, index) -> None:
        url = self._row(index).get("url")
        if url:
            open_url(url)

    def _menu(self, pos) -> None:
        index = self.table.indexAt(pos)
        if not index.isValid():
            return
        row = self._row(index)
        m = QMenu(self)
        m.addAction("Open on YouTube", lambda: open_url(row.get("url", "")))
        m.addAction("Copy title", lambda: QGuiApplication.clipboard().setText(row.get("title", "")))
        m.addAction("Copy link", lambda: QGuiApplication.clipboard().setText(row.get("url", "")))
        m.addAction("Copy video ID", lambda: QGuiApplication.clipboard().setText(row.get("video_id", "")))
        m.exec(self.table.viewport().mapToGlobal(pos))


class ThumbnailLoader(QObject):
    """Fetches thumbnails from YouTube's image server in a few background threads and keeps them in data/thumbnails/."""
    loaded = Signal(str, bytes)                             # empty bytes: there is no picture to be had

    def __init__(self):
        super().__init__()
        self.jobs: queue.Queue = queue.Queue()
        self.asked: set = set()
        for _ in range(4):
            threading.Thread(target=self._work, daemon=True).start()

    def get(self, video_id: str, url: str, folder: Path) -> None:
        if video_id not in self.asked and re.fullmatch(r"[A-Za-z0-9_-]+", video_id):
            self.asked.add(video_id)
            self.jobs.put((video_id, url, folder / f"{video_id}.jpg"))

    def _work(self) -> None:
        import urllib.request
        while True:
            video_id, url, path = self.jobs.get()
            try:
                if path.is_file():
                    data = path.read_bytes()
                else:
                    with urllib.request.urlopen(url, timeout=15, context=updater._ssl_context()) as resp:
                        data = resp.read(2_000_000)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(data)
                self.loaded.emit(video_id, data)
            except Exception:                                  # offline or refused: asked again on a later visit
                self.asked.discard(video_id)
                self.loaded.emit(video_id, b"")


class ExplorerItem(QTreeWidgetItem):
    """A year folder or a video. Folders stay newest first; clicking a column header sorts the videos inside them."""

    def __init__(self, texts: list, keys: Optional[tuple] = None, year: str = ""):
        super().__init__(texts)
        self.keys, self.year = keys, year

    def __lt__(self, other) -> bool:
        if self.keys is None:
            descending = self.treeWidget().header().sortIndicatorOrder() == Qt.DescendingOrder
            return self.year < other.year if descending else self.year > other.year
        col = self.treeWidget().sortColumn()
        return (self.keys[col], self.keys[1]) < (other.keys[col], other.keys[1])


def length_text(seconds: int) -> str:
    if not seconds:
        return "\u2013"
    h, rest = divmod(seconds, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02}:{s:02}" if h else f"{m}:{s:02}"


class OnThisDayPage(Page):
    """Today's date in earlier years, the whole archive, or one picked day: as a thumbnail grid or a list."""

    def __init__(self, win):
        super().__init__(win)
        self.rows, self.videos, self.folder = [], {}, DATA_HOME / "data" / "thumbnails"
        self.day: Optional[dt.date] = None                  # a day picked on the Coverage page
        self.items, self.tiles, self.icons = {}, {}, {}
        self.failed: set = set()
        self.found: list = []                               # [(year, rows)] currently shown
        self.loader = ThumbnailLoader()
        self.loader.loaded.connect(self._thumbnail)

        self.day_chip, self.all_chip = button("On this day", "chip"), button("All videos", "chip")
        self.pick_chip = button("", "chip")
        self.date_chip, self.long_chip = button("By date", "chip"), button("Longest first", "chip")
        self.grid_chip, self.list_chip = button("Grid", "chip"), button("List", "chip")
        self.groups = []
        for chips in ((self.day_chip, self.all_chip, self.pick_chip), (self.date_chip, self.long_chip),
                      (self.grid_chip, self.list_chip)):
            grp = QButtonGroup(self)
            self.groups.append(grp)
            for c in chips:
                c.setCheckable(True)
                grp.addButton(c)
        self.day_chip.setChecked(True)
        self.date_chip.setChecked(True)
        self.grid_chip.setChecked(True)
        self.pick_chip.hide()
        self.year = QComboBox()
        self.year.addItem("All years", "")
        self.year.setMinimumWidth(130)
        self.search = QLineEdit()
        self.search.setPlaceholderText("Search title or date\u2026")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(240)
        self.search_wait = QTimer(self)                     # refill after typing pauses, not on every letter
        self.search_wait.setSingleShot(True)
        self.search_wait.setInterval(200)
        self.search_wait.timeout.connect(self._fill)
        self.search.textChanged.connect(lambda _t: self.search_wait.start())

        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(["Name", "Date", "Length"])
        self.tree.setIconSize(QSize(128, 72))
        self.tree.setSortingEnabled(True)
        self.tree.sortByColumn(1, Qt.AscendingOrder)
        self.tree.headerItem().setData(2, Qt.InitialSortOrderRole, Qt.DescendingOrder)     # first click: longest
        h = self.tree.header()
        h.setStretchLastSection(False)
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        for col in (1, 2):
            h.setSectionResizeMode(col, QHeaderView.Fixed)
            self.tree.setColumnWidth(col, 110)
        h.sortIndicatorChanged.connect(self._sorted)
        self.tree.itemDoubleClicked.connect(
            lambda it, _c: open_url(it.data(0, Qt.UserRole)) if it.data(0, Qt.UserRole) else None)

        self.grid = QListWidget()
        self.grid.setObjectName("thumbgrid")
        self.grid.setViewMode(QListWidget.IconMode)
        self.grid.setResizeMode(QListWidget.Adjust)
        self.grid.setMovement(QListWidget.Static)
        self.grid.setIconSize(QSize(224, 126))
        self.grid.setGridSize(QSize(248, 194))
        self.grid.setWordWrap(True)
        self.grid.setVerticalScrollMode(QAbstractItemView.ScrollPerPixel)
        self.grid.itemDoubleClicked.connect(
            lambda it: open_url(it.data(Qt.UserRole)) if it.data(Qt.UserRole) else None)

        for chip in (self.day_chip, self.all_chip, self.pick_chip, self.grid_chip, self.list_chip):
            chip.clicked.connect(lambda _c=False: self._fill())
        self.year.currentIndexChanged.connect(lambda _i: self._fill())
        self.date_chip.clicked.connect(lambda: self.tree.sortByColumn(1, Qt.AscendingOrder))
        self.long_chip.clicked.connect(lambda: self.tree.sortByColumn(2, Qt.DescendingOrder))

        self.empty = EmptyState("calendar", "No videos to show")
        self.count, self.progress = label("", "muted"), label("", "muted")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("On this day", "Double-click a video to open it on YouTube.", self.search, self.year))
        self.notice = QFrame()                              # shown until the person closes it, then never again
        self.notice.setObjectName("bannerinfo")
        self.notice_close = button("", "chip")
        self.notice_close.clicked.connect(self._close_notice)
        notice_row = QHBoxLayout(self.notice)
        notice_row.setContentsMargins(18, 10, 12, 10)
        warn = QLabel()
        warn.setPixmap(icon_pixmap("warn", T("amber"), 18))
        notice_row.addWidget(warn)
        notice_row.addWidget(label("If you have a lot of videos, thumbnails will take some time to load from "
                                   "YouTube.", wrap=True), 1)
        notice_row.addWidget(self.notice_close)
        self.notice.hide()                                  # only in "All videos", see _show_notice
        self.notice_wait = 3                                # seconds on this page before it can be closed
        self.notice_timer = QTimer(self)
        self.notice_timer.setInterval(1000)
        self.notice_timer.timeout.connect(self._tick_notice)
        self._update_notice()
        lay.addWidget(self.notice)
        lay.addLayout(hbox(self.day_chip, self.all_chip, self.pick_chip, None, self.date_chip, self.long_chip,
                           self.grid_chip, self.list_chip, spacing=8))
        lay.addWidget(self.grid, 1)
        lay.addWidget(self.tree, 1)
        lay.addWidget(self.empty, 1)
        lay.addLayout(hbox(self.count, None, self.progress))

    def refresh(self, s: Snapshot) -> None:
        self.rows, self.videos, self.folder = s.rows, s.videos, s.st.data_dir / "thumbnails"
        self._fill()

    def retheme(self) -> None:
        self._fill()                                        # the placeholders use theme colours

    def show_day(self, day: dt.date) -> None:
        """Called from the Coverage page: show just this date."""
        self.day = day
        self.pick_chip.setText(f"{day.day} {day:%b %Y}")
        self.pick_chip.show()
        self.pick_chip.setChecked(True)
        self.search.clear()
        self.search_wait.stop()
        self.year.setCurrentIndex(0)
        self._fill()

    def showEvent(self, e) -> None:
        super().showEvent(e)
        self._fill()                                       # the date may have changed; thumbnails load once visible

    def hideEvent(self, e) -> None:
        super().hideEvent(e)
        self.notice_timer.stop()

    def _show_notice(self) -> None:
        """The thumbnail warning belongs to "All videos"; its 3 s countdown only runs while it is on screen."""
        wanted = self.all_chip.isChecked() and not self.win.gs["thumbnail_notice_closed"]
        self.notice.setVisible(wanted)
        if wanted and self.isVisible() and self.notice_wait:
            if not self.notice_timer.isActive():
                self.notice_timer.start()
        else:
            self.notice_timer.stop()

    def _tick_notice(self) -> None:
        self.notice_wait -= 1
        if not self.notice_wait:
            self.notice_timer.stop()
        self._update_notice()

    def _update_notice(self) -> None:
        self.notice_close.setEnabled(not self.notice_wait)
        self.notice_close.setText(f"Close ({self.notice_wait})" if self.notice_wait else "Close")

    def _close_notice(self) -> None:
        self.notice.hide()
        self.win.gs["thumbnail_notice_closed"] = True
        self.win.gs.save()

    @staticmethod
    def _placeholder(text: str) -> QIcon:
        pm = QPixmap(320, 180)
        pm.fill(T("surface2"))
        p = QPainter(pm)
        p.setPen(T("faint"))
        p.setFont(ui_font(20, 600))
        p.drawText(pm.rect(), Qt.AlignCenter, text)
        p.end()
        return QIcon(pm)

    def _icon(self, video_id: str) -> QIcon:
        if video_id in self.icons:
            return self.icons[video_id]
        return self._no_picture if video_id in self.failed else self._loading

    def _fill(self) -> None:
        today = dt.date.today()
        self.day_chip.setText(f"On this day  ({today.day} {today:%B})")
        self._show_notice()
        self._loading, self._no_picture = self._placeholder("Loading\u2026"), self._placeholder("No picture")
        if self.pick_chip.isChecked() and self.day:
            rows = engine.videos_by_day(self.rows).get(self.day, [])
        elif self.all_chip.isChecked():
            rows = [r for r in self.rows if DATE_OK.match(r.get("title_date", ""))]
        else:
            rows = engine.on_this_day(self.rows, today)
        text = self.search.text().strip().lower()
        if text:
            rows = [r for r in rows if engine.row_matches(r, text)]

        wanted = self.year.currentData()
        years = sorted({r["title_date"][:4] for r in rows}, reverse=True)
        self.year.blockSignals(True)
        self.year.clear()
        self.year.addItem("All years", "")
        for y in years:
            self.year.addItem(y, y)
        self.year.setCurrentIndex(max(0, self.year.findData(wanted)))
        self.year.blockSignals(False)
        wanted = self.year.currentData()
        self.found = [(y, [r for r in rows if r["title_date"][:4] == y]) for y in years if not wanted or y == wanted]
        shown = sum(len(inside) for _y, inside in self.found)

        self.tree.setSortingEnabled(False)
        self.tree.clear()
        self.items = {}
        for y, inside in self.found:
            ago = today.year - int(y)
            note = "this year" if ago == 0 else f"{ago} year{'s' if ago != 1 else ''} ago" if ago > 0 else ""
            head = ExplorerItem([f"{y}   {note}   ({len(inside):,})", "", ""], year=y)
            head.setIcon(0, make_icon("folder", T.c["muted"], 20))
            head.setFont(0, ui_font(15, 700))
            self.tree.addTopLevelItem(head)
            for r in inside:
                vid, title, seconds = self._facts(r)
                it = ExplorerItem([title, r["title_date"], length_text(seconds)],
                                  (engine.natural_key(title), r["title_date"], seconds))
                it.setData(0, Qt.UserRole, r.get("url", ""))
                it.setIcon(0, self._icon(vid))
                head.addChild(it)
                self.items[vid] = it
        self.tree.setSortingEnabled(True)
        self.tree.expandAll()
        self._fill_grid()

        if self.isVisible():                                # pictures are only fetched once the page is looked at
            for _y, inside in self.found:
                for r in inside:
                    vid = r.get("video_id", "")
                    if vid not in self.icons:
                        url = engine.thumbnail_url(vid, self.videos.get(vid, {}).get("thumbnail", ""))
                        self.failed.discard(vid)
                        self.loader.get(vid, url, self.folder)

        if not self.rows:
            nothing = "Nothing to show yet \u2014 run a Sync from the Dashboard."
        elif text:
            nothing = "No video here matches your search."
        elif self.day_chip.isChecked():
            nothing = f"No videos from {today.day} {today:%B} in earlier years.  Try \u201cAll videos\u201d."
        else:
            nothing = "No videos to show."
        self.empty.setText(nothing)
        self.empty.setVisible(not shown)
        self.grid.setVisible(bool(shown) and self.grid_chip.isChecked())
        self.tree.setVisible(bool(shown) and self.list_chip.isChecked())
        self.count.setText(f"{shown:,} video{'s' if shown != 1 else ''}" if shown else "")
        self._count_pictures()

    def _facts(self, r: dict) -> tuple:
        vid = r.get("video_id", "")
        return vid, r.get("title") or vid, engine.duration_seconds(self.videos.get(vid, {}).get("duration", ""))

    def _fill_grid(self) -> None:
        """Newest year first; inside a year, the same order as the list."""
        longest = self.tree.sortColumn() == 2
        column, reverse = self.tree.sortColumn(), self.tree.header().sortIndicatorOrder() == Qt.DescendingOrder
        self.grid.clear()
        self.tiles = {}
        for _y, inside in self.found:
            def key(r):
                _vid, title, seconds = self._facts(r)
                return (engine.natural_key(title), r["title_date"], seconds)[column], r["title_date"]
            for r in sorted(inside, key=key, reverse=reverse):
                vid, title, seconds = self._facts(r)
                short = title if len(title) <= 34 else title[:33] + "\u2026"
                extra = f"  \u00b7  {length_text(seconds)}" if longest or seconds else ""
                it = QListWidgetItem(self._icon(vid), f"{short}\n{r['title_date']}{extra}")
                it.setToolTip(title)
                it.setData(Qt.UserRole, r.get("url", ""))
                self.grid.addItem(it)
                self.tiles[vid] = it

    def _sorted(self, column: int, _order) -> None:
        (self.long_chip if column == 2 else self.date_chip).setChecked(True)
        self._fill_grid()

    def _count_pictures(self) -> None:
        total = len(self.items)
        loaded = sum(1 for v in self.items if v in self.icons)
        missing = sum(1 for v in self.items if v in self.failed)
        if not total or loaded == total:
            self.progress.setText("")
        else:
            self.progress.setText(f"{loaded:,} of {total:,} thumbnails loaded"
                                  + (f"  \u00b7  {missing:,} unavailable" if missing else ""))

    def _thumbnail(self, video_id: str, data: bytes) -> None:
        pm = QPixmap()
        if data and pm.loadFromData(data):
            self.icons[video_id] = QIcon(pm)
            self.failed.discard(video_id)
        else:
            self.failed.add(video_id)
        if video_id in self.items:
            self.items[video_id].setIcon(0, self._icon(video_id))
        if video_id in self.tiles:
            self.tiles[video_id].setIcon(self._icon(video_id))
        self._count_pictures()


class CoverageGrid(QWidget):
    """One block per year, newest first: a column per week, a row per weekday, darker = more videos that day."""
    picked = Signal(object)
    LEFT, TOP, GAP = 40, 30, 16                            # weekday labels, year + month labels, space between years

    def __init__(self):
        super().__init__()
        self.days: dict = {}
        self.years: list = []
        self.selected: Optional[dt.date] = None
        self.cell = 14.0
        self.setMouseTracking(True)

    def set_days(self, days: dict) -> None:
        self.days = days
        last = max([d.year for d in days] + [dt.date.today().year]) if days else 0
        self.years = list(range(last, min(d.year for d in days) - 1, -1)) if days else []
        self._resize()
        self.update()

    def _block(self) -> float:
        return self.TOP + 7 * self.cell + self.GAP

    def _resize(self) -> None:
        self.cell = max(9.0, min(18.0, (self.width() - self.LEFT - 4) / 54))
        self.setMinimumHeight(int(len(self.years) * self._block()))

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self._resize()

    def year_top(self, year: int) -> int:
        return int(self.years.index(year) * self._block()) if year in self.years else 0

    def _rect(self, i: int, day: dt.date) -> QRectF:
        jan1 = dt.date(day.year, 1, 1)
        week, weekday = divmod((day - jan1).days + jan1.weekday(), 7)
        return QRectF(self.LEFT + week * self.cell, i * self._block() + self.TOP + weekday * self.cell,
                      self.cell - 2.5, self.cell - 2.5)

    def paintEvent(self, e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        today, one = dt.date.today(), dt.timedelta(days=1)
        for i, year in enumerate(self.years):
            top = i * self._block()
            if top > e.rect().bottom() or top + self._block() < e.rect().top():
                continue
            p.setPen(T("text"))
            p.setFont(ui_font(13, 700))
            p.drawText(QRectF(0, top, self.LEFT, 14), Qt.AlignLeft | Qt.AlignVCenter, str(year))
            p.setPen(T("faint"))
            p.setFont(ui_font(12))
            for m in range(1, 13):
                x = self._rect(i, dt.date(year, m, 1)).x()
                p.drawText(QRectF(x, top + 14, 40, 13), Qt.AlignLeft | Qt.AlignVCenter, f"{dt.date(year, m, 1):%b}")
            for row, name in ((0, "Mon"), (2, "Wed"), (4, "Fri")):
                p.drawText(QRectF(0, top + self.TOP + row * self.cell - 2, self.LEFT - 6, self.cell + 2),
                           Qt.AlignRight | Qt.AlignVCenter, name)
            day = dt.date(year, 1, 1)
            while day.year == year:
                n = len(self.days.get(day, ()))
                p.setPen(QPen(T("text"), 1.5) if day == self.selected else Qt.NoPen)
                if n:
                    p.setBrush(T("accent", (0.35, 0.55, 0.78, 1.0)[min(n, 4) - 1]))
                else:
                    p.setBrush(T("surface2", 0.35 if day > today else 1.0))
                p.drawRoundedRect(self._rect(i, day), 2.5, 2.5)
                day += one

    def _day_at(self, pos) -> Optional[dt.date]:
        i = int(pos.y() // self._block())
        week = int((pos.x() - self.LEFT) // self.cell)
        weekday = int((pos.y() - i * self._block() - self.TOP) // self.cell)
        if not (0 <= i < len(self.years) and pos.x() >= self.LEFT and 0 <= weekday < 7):
            return None
        jan1 = dt.date(self.years[i], 1, 1)
        day = jan1 + dt.timedelta(days=week * 7 + weekday - jan1.weekday())
        return day if day.year == jan1.year else None

    def mouseMoveEvent(self, e) -> None:
        day = self._day_at(e.position())
        if day is None:
            QToolTip.hideText()
            return
        n = len(self.days.get(day, ()))
        QToolTip.showText(e.globalPosition().toPoint(),
                          f"{day.day} {day:%B %Y}: {n or 'no'} video{'' if n == 1 else 's'}", self)

    def mouseReleaseEvent(self, e) -> None:
        day = self._day_at(e.position())
        if day is not None and e.button() == Qt.LeftButton:
            self.selected = day
            self.update()
            self.picked.emit(day)


class CoveragePage(Page):
    """Day-by-day heatmap by title date, with the longest stretches that have no video."""

    def __init__(self, win):
        super().__init__(win)
        self.days: dict = {}
        self.grid = CoverageGrid()
        self.grid.picked.connect(self._show_day)
        self.grid.picked.connect(self._open_day)
        self.area = self.scrolling(self.grid)
        self.gaps, self.videos = QListWidget(), QListWidget()
        self.gaps.itemClicked.connect(self._jump)
        self.videos.itemDoubleClicked.connect(
            lambda it: open_url(it.data(Qt.UserRole)) if it.data(Qt.UserRole) else None)
        self.day_label = label("Click a day to see its videos", "muted")
        self.summary = label("", "muted")

        lists = QHBoxLayout()
        lists.setSpacing(16)
        for title, widget in ((label("Longest gaps", "muted"), self.gaps), (self.day_label, self.videos)):
            col = QVBoxLayout()
            col.addWidget(title)
            col.addWidget(widget)
            lists.addLayout(col, 1)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Coverage calendar", "Every day by title date.  Darker means more videos.  Click a day to see its thumbnails."))
        lay.addWidget(self.summary)
        lay.addWidget(self.area, 3)
        lay.addLayout(lists, 2)

    def refresh(self, s: Snapshot) -> None:
        self.days = engine.videos_by_day(s.rows)
        self.grid.set_days(self.days)
        total = sum(len(v) for v in self.days.values())
        self.summary.setText(f"{total:,} videos on {len(self.days):,} different days" if total
                             else "Nothing to show yet \u2014 run a Sync from the Dashboard.")
        self.gaps.clear()
        for first, last, length in engine.coverage_gaps(self.days, dt.date.today())[:20]:
            it = QListWidgetItem(f"{length:,} day{'' if length == 1 else 's'}   \u00b7   "
                                 f"{first.day} {first:%b %Y} \u2013 {last.day} {last:%b %Y}")
            it.setData(Qt.UserRole, first.year)
            self.gaps.addItem(it)
        self._show_day(self.grid.selected)

    def _open_day(self, day: dt.date) -> None:
        if self.days.get(day):
            self.win.goto("onthisday")
            self.win.pages["onthisday"].show_day(day)

    def _jump(self, item) -> None:
        self.area.verticalScrollBar().setValue(self.grid.year_top(item.data(Qt.UserRole)))

    def _show_day(self, day: Optional[dt.date]) -> None:
        self.videos.clear()
        if day is None:
            return
        found = self.days.get(day, [])
        self.day_label.setText(f"{day.day} {day:%B %Y}  \u00b7  " + (f"{len(found)} video{'' if len(found) == 1 else 's'}"
                                                                    if found else "no videos"))
        for r in found:
            it = QListWidgetItem(r.get("title") or r.get("video_id", ""))
            it.setData(Qt.UserRole, r.get("url", ""))
            self.videos.addItem(it)


class StoredDatePanel(QWidget):
    """EXPERIMENTAL: dates YouTube has stored for undated videos. Each one is only a suggestion until confirmed."""

    def __init__(self, win):
        super().__init__()
        self.win, self._snap = win, None
        info = QFrame()
        info.setObjectName("bannerinfo")
        il = QHBoxLayout(info)
        il.setContentsMargins(18, 12, 18, 12)
        il.addWidget(label("Experimental. A stored date can be missing or wrong (edited or forwarded clips, a wrong camera "
                           "clock), so check it before you use it. Using a date saves it to overrides.csv; your YouTube "
                           "titles are not changed. The next Sync classifies the video.", wrap=True), 1)
        self.b_read = button("Read stored dates", "primary", "sync", "Read-only. Run a Sync first.")
        self.b_read.clicked.connect(self._read)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["TITLE", "UPLOADED", "FILE CREATED", "RECORDING DATE", "CONFIRM"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.cellDoubleClicked.connect(self._open)
        h = self.table.horizontalHeader()
        h.setSectionResizeMode(0, QHeaderView.Stretch)
        for col, w in ((1, 110), (2, 120), (3, 140), (4, 190)):
            h.setSectionResizeMode(col, QHeaderView.Fixed)
            self.table.setColumnWidth(col, w)
        self.empty = EmptyState("calendar", "No stored dates")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(14)
        lay.addWidget(info)
        lay.addLayout(hbox(label("Double-click a title to open the video.", "muted"), None, self.b_read))
        lay.addWidget(self.table, 1)
        lay.addWidget(self.empty, 1)

    def _read(self) -> None:
        if self._snap and not self._snap.client_ok:
            self.win.goto("setup")
            return
        self.win.start_job("stored-dates", "Read stored dates",
                           ["stored-dates"] + self.win._common() + self.win._browser())

    def refresh(self, s: Snapshot) -> None:
        self._snap = s
        saved = {(r.get("video_id") or "").strip(): (r.get("override_date") or r.get("date") or "").strip()
                 for r in s.overrides}
        # only videos that the last Sync still lists as undated; those already in the playlist come last
        inside = {r.get("video_id"): r.get("in_playlist") == "yes" for r in s.review}
        rows = sorted((r for r in s.stored if r.get("video_id") in inside), key=lambda r: inside[r["video_id"]])
        self.table.setRowCount(len(rows))
        for i, r in enumerate(rows):
            for col, key in enumerate(("title", "upload_date", "file_created", "recording_date")):
                it = QTableWidgetItem(r.get(key) or "\u2013")
                it.setData(Qt.UserRole, r.get("url", ""))
                self.table.setItem(i, col, it)
            vid = r.get("video_id", "")
            date = r.get("recording_date") or r.get("file_created") or ""
            if inside[vid]:
                b = button("Already in playlist", "chip")
                b.setEnabled(False)
            elif saved.get(vid):
                b = button(f"Saved {saved[vid]}", "chip")
                b.setEnabled(False)
            elif date:
                b = button(f"Use {date}", "chip")
                b.clicked.connect(lambda _c=False, v=vid, d=date: self._use(v, d))
            else:
                b = button("No stored date", "chip")
                b.setEnabled(False)
            self.table.setCellWidget(i, 4, b)
        self.empty.setText("Run a Sync, then press \u201cRead stored dates\u201d." if s.review
                           else "The last Sync found no videos without a date.")
        self.table.setVisible(bool(rows))
        self.empty.setVisible(not rows)

    def _use(self, video_id: str, date: str) -> None:
        try:
            engine.update_overrides(self._snap.st.overrides, {video_id: {"override_date": date}})
        except OSError as exc:
            self.win.toast("error", "Could not save overrides", str(exc))
            return
        self.win.toast("success", "Date saved", f"{date} saved to overrides.csv. Run a Sync to apply it.", ms=3500)
        QTimer.singleShot(0, self.win.refresh)             # after this click: the button is rebuilt

    def _open(self, row: int, col: int) -> None:
        it = self.table.item(row, col)
        if col == 0 and it and it.data(Qt.UserRole):
            open_url(it.data(Qt.UserRole))


# =============================================================================================== pages (2/2)
CATEGORY_TEXT = {"NO_DATE": "No date", "INVALID_DATE": "Invalid date", "AMBIGUOUS_DATES": "Several dates",
                 "UNAVAILABLE": "Unavailable", "RETRIEVAL_FAILED": "No details", "EXCLUDED_PRIVACY": "Filtered out"}
DATE_OK = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class ReviewPage(Page):
    def __init__(self, win):
        super().__init__(win)
        info = QFrame()
        info.setObjectName("bannerinfo")
        il = QHBoxLayout(info)
        il.setContentsMargins(18, 12, 18, 12)
        il.addWidget(label("These videos have no date the tool is willing to trust, so it never guesses. Type a date as "
                           "YYYY-MM-DD, accept a suggestion found in the title, or for an old upload with no date at all, "
                           "click \u201cUse <date>\u201d to place it by its YouTube upload date instead. Overrides are saved to "
                           "overrides.csv and used by the next Sync.", wrap=True), 1)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["TITLE", "WHY", "FOUND IN TITLE", "SUGGESTION", "OVERRIDE DATE", "NO DATE? \u2014 USE UPLOAD DATE"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)         # Ctrl/Shift-click several rows
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed | QAbstractItemView.AnyKeyPressed)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.Stretch)
        for c, w in ((1, 120), (2, 170), (3, 120), (4, 140), (5, 210)):
            hh.setSectionResizeMode(c, QHeaderView.Fixed)
            self.table.setColumnWidth(c, w)
        self.table.itemChanged.connect(self._changed)
        self.table.cellDoubleClicked.connect(self._double)
        self.table.setContextMenuPolicy(Qt.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._menu)
        self.b_sugg = button("Use suggestions", "", "check", "Fill every empty override with its suggestion")
        self.b_clear = button("Clear all", "ghost")
        self.b_save = button("Save overrides", "", "download")
        self.b_resync = button("Save && re-sync", "primary", "sync", "Save, then run a Sync so these videos get classified")
        self.b_sugg.clicked.connect(self.use_suggestions)
        self.b_clear.clicked.connect(self.clear_all)
        self.b_save.clicked.connect(lambda: self.save())
        self.b_resync.clicked.connect(self._save_and_sync)
        self.status = label("", "muted")
        self.todo_chip, self.in_chip = button("Needs review", "chip"), button("Already in playlist", "chip")
        self.stored_chip = button("Stored dates (experimental)", "chip")
        self.panel = StoredDatePanel(win)
        self.info = info
        self.chip_group = QButtonGroup(self)
        for chip in (self.todo_chip, self.in_chip, self.stored_chip):
            chip.setCheckable(True)
            self.chip_group.addButton(chip)
            chip.clicked.connect(lambda _c=False: self._filter())
        self.todo_chip.setChecked(True)
        self.b_check = button("Check playlist", "", "sync", "Run a Sync (dry run): reads the playlist, changes nothing")
        self.b_check.clicked.connect(lambda: win.start_sync())
        self.empty = EmptyState("check", "Nothing needs review", "Every video with a title date is classified.")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Needs review", "Videos with a missing or uncertain date"))
        lay.addWidget(info)
        lay.addLayout(hbox(self.todo_chip, self.in_chip, self.stored_chip, None, self.b_check, spacing=8))
        lay.addLayout(hbox(self.b_sugg, self.b_clear, None, self.status, self.b_save, self.b_resync, spacing=10))
        lay.addWidget(self.table, 1)
        lay.addWidget(self.empty, 1)
        lay.addWidget(self.panel, 1)
        self.panel.hide()
        self._loading, self._snap = False, None

    def refresh(self, s: Snapshot) -> None:
        self._snap = s
        self.panel.refresh(s)
        existing = {(r.get("video_id") or "").strip(): (r.get("override_date") or r.get("date") or "").strip() for r in s.overrides}
        self._loading = True
        self.table.setRowCount(len(s.review))
        for i, r in enumerate(s.review):
            title = QTableWidgetItem(r.get("title", ""))
            title.setData(Qt.UserRole, r)
            title.setToolTip(r.get("detail", "") + "\n\nDouble-click to open on YouTube")
            hint = r.get("date_like_text_found", "")
            sugg = suggest_date(hint)
            cells = [title, QTableWidgetItem(CATEGORY_TEXT.get(r.get("category", ""), r.get("category", ""))),
                     QTableWidgetItem(hint), QTableWidgetItem(sugg or ""), QTableWidgetItem(existing.get(r.get("video_id", ""), ""))]
            cells[1].setForeground(T("amber"))
            cells[2].setForeground(T("muted"))
            cells[2].setFont(mono_font(12))
            cells[3].setForeground(T("green"))
            cells[3].setFont(mono_font(12))
            cells[3].setToolTip("Double-click to accept this suggestion" if sugg else "")
            cells[4].setFont(mono_font(12))
            for c, it in enumerate(cells):
                if c != 4 or r.get("in_playlist") == "yes":
                    it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                self.table.setItem(i, c, it)
            fallback = self._upload_fallback_widget(r, i)
            fallback.setEnabled(r.get("in_playlist") != "yes")
            self.table.setCellWidget(i, 5, fallback)
        self._loading = False
        self._filter()

    def _filter(self) -> None:
        """Show one category: videos the live playlist already holds (as of the last Sync) are kept apart."""
        wanted = self.in_chip.isChecked()
        counts = [0, 0]
        for r in range(self.table.rowCount()):
            inside = (self.table.item(r, 0).data(Qt.UserRole) or {}).get("in_playlist") == "yes"
            counts[inside] += 1
            self.table.setRowHidden(r, inside != wanted)
        self.table.clearSelection()
        self.todo_chip.setText(f"Needs review  {counts[0]}")
        self.in_chip.setText(f"Already in playlist  {counts[1]}")
        stored = self.stored_chip.isChecked()
        self.panel.setVisible(stored)
        for w in (self.info, self.status, self.b_sugg, self.b_clear, self.b_save, self.b_resync):
            w.setVisible(not stored)
        if stored:
            self.table.hide()
            self.empty.hide()
            return
        has = counts[wanted] > 0
        self.table.setVisible(has)
        self.empty.setText("No undated videos were found in the playlist at the last check." if wanted
                           else "Nothing needs review.")
        self.empty.setVisible(not has)
        for b in (self.b_sugg, self.b_clear, self.b_save, self.b_resync):
            b.setEnabled(has and not wanted)                   # already in the playlist: nothing to do
        self._recount()

    def _shown(self) -> list:
        return [r for r in range(self.table.rowCount()) if not self.table.isRowHidden(r)]

    # ---- helpers
    def _upload_fallback_widget(self, r: dict, row: int) -> QWidget:
        """For a 'no date in title' row only: a button that fills OVERRIDE DATE with this video's own
        YouTube upload date, so an old upload with no date typed in its title still gets archived --
        just placed by when it was uploaded instead of a title date. One click; takes effect on the
        next Save (or Save && re-sync)."""
        holder = QWidget()
        hl = QHBoxLayout(holder)
        hl.setContentsMargins(4, 2, 4, 2)
        if (r.get("category") or "") != "NO_DATE":
            return holder
        upload_date = (r.get("upload_date") or "")[:10]
        if not self._valid(upload_date):
            lbl = label("upload date unknown", "faint")
            hl.addWidget(lbl)
            return holder
        b = button(f"Use {upload_date}", "chip", "", "Add this video using its upload date instead of a title date")
        b.setCheckable(False)
        b.clicked.connect(lambda _c=False, rr=row, d=upload_date: self._apply_upload_fallback(rr, d))
        hl.addWidget(b)
        return holder

    def _apply_upload_fallback(self, row: int, upload_date: str) -> None:
        self._loading = True
        self.table.item(row, 4).setText(upload_date)
        self._loading = False
        self._changed(self.table.item(row, 4))
        self.win.toast("success", "Will use upload date", f"Row set to {upload_date} (its YouTube upload date). "
                       "Click Save, or Save && re-sync, to apply.", ms=3500)

    def _cell(self, row: int, col: int) -> str:
        it = self.table.item(row, col)
        return it.text().strip() if it else ""

    def _valid(self, text: str) -> bool:
        if not DATE_OK.match(text):
            return False
        try:
            dt.date.fromisoformat(text)
            return True
        except ValueError:
            return False

    def _changed(self, item: QTableWidgetItem) -> None:
        if self._loading or item.column() != 4:
            return
        self._loading = True
        text = item.text().strip()
        item.setForeground(T("text") if not text else T("green") if self._valid(text) else T("red"))
        item.setToolTip("" if not text or self._valid(text) else "Use the format YYYY-MM-DD, e.g. 2024-02-24")
        self._loading = False
        self._recount()

    def _recount(self) -> None:
        n_sugg = sum(1 for r in self._shown() if self._cell(r, 3) and not self._cell(r, 4))
        n_set = sum(1 for r in range(self.table.rowCount()) if self._valid(self._cell(r, 4)))
        self.b_sugg.setText(f"Use {n_sugg} suggestion{'s' if n_sugg != 1 else ''}")
        self.b_sugg.setEnabled(n_sugg > 0 and not self.in_chip.isChecked())
        self.status.setText(f"{n_set} override{'s' if n_set != 1 else ''} ready")

    def use_suggestions(self) -> None:
        for r in self._shown():
            if self._cell(r, 3) and not self._cell(r, 4):
                self.table.item(r, 4).setText(self._cell(r, 3))

    def clear_all(self) -> None:
        for r in self._shown():
            self.table.item(r, 4).setText("")

    def _double(self, row: int, col: int) -> None:
        if col == 3 and self._cell(row, 3) and not self.in_chip.isChecked():
            self.table.item(row, 4).setText(self._cell(row, 3))
        elif col in (0, 1, 2):
            rec = self.table.item(row, 0).data(Qt.UserRole) or {}
            if rec.get("url"):
                open_url(rec["url"])

    def _menu(self, pos) -> None:
        item = self.table.itemAt(pos)
        if item is None:
            return
        rec = self.table.item(item.row(), 0).data(Qt.UserRole) or {}
        m = QMenu(self)
        m.addAction("Open on YouTube", lambda: open_url(rec.get("url", "")))
        m.addAction("Copy title", lambda: QGuiApplication.clipboard().setText(rec.get("title", "")))
        selected = sorted({i.row() for i in self.table.selectionModel().selectedRows()
                           if not self.table.isRowHidden(i.row())})
        if len(selected) >= 2 and not self.in_chip.isChecked():
            m.addAction("Set date for selected\u2026", lambda: self._set_date_for_selected(selected))
        m.addSeparator()
        m.addAction("Ignore this video", lambda: self._ignore(rec))
        m.exec(self.table.viewport().mapToGlobal(pos))

    def _set_date_for_selected(self, rows: list) -> None:
        """Ask for ONE date and put it in the override cell of every selected row. Nothing is written to
        overrides.csv until Save; rows that already have an override are only changed if the person confirms."""
        text, ok = QInputDialog.getText(self, "Set date for selected",
                                        f"One date (YYYY-MM-DD) for the {len(rows)} selected videos:")
        text = text.strip()
        if not ok:
            return
        day = None
        if self._valid(text):
            day = dt.date.fromisoformat(text)
        if day is None or not engine.override_date_in_range(day):
            self.win.toast("error", "That date cannot be used", "Use a real calendar date as YYYY-MM-DD, between "
                           f"{engine.YOUTUBE_FIRST_UPLOAD.isoformat()} and one year from today.")
            return
        has = [r for r in rows if self._cell(r, 4)]
        replace = True
        if has:
            replace = QMessageBox.question(
                self, "Replace existing dates?",
                f"{len(has)} of the {len(rows)} selected videos already have an override date.\n\n"
                "Yes: replace those too.   No: leave them as they are and fill only the empty ones.") == QMessageBox.Yes
        todo = [r for r in rows if replace or not self._cell(r, 4)]
        for r in todo:
            self.table.item(r, 4).setText(text)                # itemChanged -> _changed: colour, status line
        self.win.toast("success", "Date set", f"{text} entered for {len(todo)} video{'s' if len(todo) != 1 else ''}"
                       + (f" ({len(rows) - len(todo)} kept)" if len(todo) != len(rows) else "")
                       + ". Click Save overrides to apply.", ms=4000)

    def _ignore(self, rec: dict) -> None:
        """Mark the video `ignored` in overrides.csv: the next Sync leaves it out of the plan and out of this list.
        A local file edit only; nothing is changed on YouTube."""
        vid = (rec.get("video_id") or "").strip()
        s = self._snap
        if not vid or s is None:
            return
        try:
            engine.set_ignored(s.st.overrides, [vid])
        except OSError as exc:
            self.win.toast("error", "Could not save overrides", str(exc))
            return
        for r in range(self.table.rowCount()):
            if (self.table.item(r, 0).data(Qt.UserRole) or {}).get("video_id") == vid:
                self.table.removeRow(r)
                break
        self._filter()
        self.win.toast("success", "Video ignored", "It is left out of the plan and this list from the next Sync. "
                       "Undo: delete its `ignored` cell in overrides.csv.", ms=4500)

    def save(self) -> bool:
        s = self._snap
        if s is None:
            return False
        bad = [r + 1 for r in range(self.table.rowCount()) if self._cell(r, 4) and not self._valid(self._cell(r, 4))]
        if bad:
            self.win.toast("error", "Some dates are not valid", f"Rows {', '.join(map(str, bad[:8]))}: use YYYY-MM-DD (a real calendar date).")
            return False
        mine = [((self.table.item(r, 0).data(Qt.UserRole) or {}).get("video_id"), self._cell(r, 4)) for r in range(self.table.rowCount())
                if self._cell(r, 4)]
        # Only the rows shown here are touched; every other row and column (force, ignored, notes) stays as it is.
        changes = {(self.table.item(r, 0).data(Qt.UserRole) or {}).get("video_id"): {"override_date": self._cell(r, 4)}
                   for r in range(self.table.rowCount())}
        changes.pop(None, None)
        changes.pop("", None)
        try:
            engine.update_overrides(s.st.overrides, changes)
        except OSError as exc:
            self.win.toast("error", "Could not save overrides", str(exc))
            return False
        self.win.toast("success", "Overrides saved", f"{len(mine)} date{'s' if len(mine) != 1 else ''} written to overrides.csv", ms=3500)
        return True

    def _save_and_sync(self) -> None:
        if self.save():
            self.win.start_sync()


# --------------------------------------------------------------------------------------------------- console
class ConsolePage(Page):
    def __init__(self, win):
        super().__init__(win)
        self.title = label("Console", obj="h1")
        self.sub = label("Nothing is running", "muted")
        self.pill = Pill("Idle", "muted")
        self.elapsed = label("", "muted")
        self.stop_btn = button("Stop safely", "danger", "stop", "Finish the current step, then stop. Nothing is lost; run again to continue.")
        self.stop_btn.clicked.connect(win.stop_job)
        self.stop_btn.hide()
        self.dash_btn = button("Dashboard", "", "dashboard")
        self.dash_btn.clicked.connect(lambda: win.goto("dashboard"))
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.stats: dict = {}
        stat_row = QHBoxLayout()
        stat_row.setSpacing(12)
        self.stat_labels: dict = {}
        for key, text, col in (("added", "ADDED", "green"), ("moved", "MOVED", "muted"), ("failed", "FAILED", "red"), ("units", "QUOTA UNITS", "amber")):
            num = CountLabel(20)
            lab = label(text, "section")
            self.stat_labels[key] = lab
            box = QVBoxLayout()
            box.setSpacing(0)
            box.addWidget(lab)
            box.addWidget(num)
            c = card(box, "cardflat", (16, 10, 16, 10))
            self.stats[key] = (num, col)
            stat_row.addWidget(c)
        self.signin = QFrame()
        self.signin.setObjectName("bannerinfo")
        sl = QHBoxLayout(self.signin)
        sl.setContentsMargins(16, 10, 12, 10)
        self.signin_text = label("Waiting for you to finish signing in, in your browser\u2026", wrap=True)
        self.signin_url = ""
        sl.addWidget(self.signin_text, 1)
        b1, b2 = button("Open sign-in page", "primary"), button("Copy link", "")
        b1.clicked.connect(lambda: open_url(self.signin_url))
        b2.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.signin_url))
        sl.addWidget(b1)
        sl.addWidget(b2)
        self.signin.hide()
        self.view = QTextEdit()
        self.view.setObjectName("console")
        self.view.setReadOnly(True)
        self.view.setLineWrapMode(QTextEdit.NoWrap)
        self.view.document().setMaximumBlockCount(8000)
        self.view.setFont(mono_font(12))
        self.view.setPlaceholderText("Output of the running command appears here, live.")
        self.auto = QCheckBox("Auto-scroll")
        self.auto.setChecked(True)
        copy, clear, logf = button("Copy log", "ghost", "copy"), button("Clear", "ghost"), button("Open log file", "ghost", "folder")
        copy.clicked.connect(lambda: QGuiApplication.clipboard().setText(self.view.toPlainText()))
        clear.clicked.connect(self.view.clear)
        logf.clicked.connect(lambda: open_path(win.snap.st.data_dir / "logs" if win.snap else DATA_HOME / "data" / "logs"))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        head = QVBoxLayout()
        head.setSpacing(2)
        head.addLayout(hbox(self.title, self.pill, None, self.elapsed, self.stop_btn, self.dash_btn, spacing=12))
        head.addWidget(self.sub)
        lay.addLayout(head)
        lay.addWidget(self.progress)
        lay.addLayout(stat_row)
        lay.addWidget(self.signin)
        lay.addWidget(self.view, 1)
        lay.addLayout(hbox(copy, clear, logf, None, self.auto))
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._tick)
        self.t0 = 0.0

    def begin(self, label_text: str, determinate: bool) -> None:
        up = label_text.startswith("Upload")                 # the counters mean something else while uploading
        for key, text in zip(("added", "moved", "failed", "units"),
                             ("UPLOADED", "PLANNED", "FAILED", "TODAY") if up else ("ADDED", "MOVED", "FAILED", "QUOTA UNITS")):
            self.stat_labels[key].setText(text)
        self.title.setText(label_text)
        self.sub.setText("Running \u2014 you can switch pages; this keeps going.")
        self.pill.set("Running", "accent2", pulse=True)
        self.stop_btn.show()
        self.stop_btn.setEnabled(True)
        self.stop_btn.setText("Stop safely")
        self.signin.hide()
        self.progress.setRange(0, 100) if determinate else self.progress.setRange(0, 0)
        self.progress.setValue(0)
        for num, _c in self.stats.values():
            num.set_target(0, animate=False)
        self.view.append(f'<span style="color:{T.c["faint"]}">\u2500\u2500\u2500 {label_text} \u2500\u2500\u2500 {dt.datetime.now():%H:%M:%S}</span>')
        self.t0 = time.monotonic()
        self.timer.start(500)
        self._tick()

    def _tick(self) -> None:
        self.elapsed.setText(f"{int(time.monotonic() - self.t0) // 60:02d}:{int(time.monotonic() - self.t0) % 60:02d}")

    def add_line(self, line: str) -> None:
        sb = self.view.verticalScrollBar()
        stick = self.auto.isChecked() and sb.value() >= sb.maximum() - 4
        self.view.append(colorize(line))
        if stick or self.auto.isChecked():
            sb.setValue(sb.maximum())

    def set_counts(self, **vals) -> None:
        for k, v in vals.items():
            if k in self.stats:
                self.stats[k][0].set_target(v, animate=False)

    def set_progress(self, done: int, total: int) -> None:
        if total > 0:
            self.progress.setRange(0, total)
            self.progress.setValue(min(done, total))

    def show_signin(self, url: str) -> None:
        self.signin_url = url
        self.signin.show()

    def finish(self, text: str, key: str) -> None:
        self.timer.stop()
        self.pill.set(text, key)
        self.stop_btn.hide()
        self.signin.hide()
        self.sub.setText("Finished.")
        if self.progress.maximum() == 0:
            self.progress.setRange(0, 100)
        self.progress.setValue(self.progress.maximum() if key in ("green", "amber", "blue") else self.progress.value())

    def retheme(self) -> None:
        for b_ in self.findChildren(QPushButton):
            retheme_button(b_)


# --------------------------------------------------------------------------------------------------- reports
class ReportsPage(Page):
    def __init__(self, win):
        super().__init__(win)
        self.files = QListWidget()
        self.files.setFixedWidth(270)
        self.files.itemClicked.connect(self._pick)
        self.viewer = QTextBrowser()
        self.viewer.setOpenExternalLinks(True)
        self.viewer.setFont(ui_font(13))
        self.hint = label("", "faint", wrap=True)
        folder = button("Open data folder", "", "folder")
        folder.clicked.connect(lambda: open_path(win.snap.st.data_dir if win.snap else DATA_HOME / "data"))
        left = QVBoxLayout()
        left.addWidget(self.files, 1)
        left.addWidget(self.hint)
        body = QHBoxLayout()
        body.setSpacing(16)
        body.addLayout(left)
        body.addWidget(self.viewer, 1)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Reports & files", "The dry-run and final reports, plus every file the tool writes", folder))
        lay.addLayout(body, 1)
        self.entries: list = []

    def refresh(self, s: Snapshot) -> None:
        st = s.st
        spec = [("Dry-run report", st.sync_report, "md"), ("Final report", st.report, "md"),
                ("Videos to add", st.to_add_csv, "ext"), ("Wrong position", st.wrong_position_csv, "ext"),
                ("Operations, in order", st.operations_csv, "ext"), ("Proposed order", st.proposed, "ext"),
                ("Manual review", st.review, "ext"), ("All videos", st.all_videos, "ext"),
                ("Playlist issues", st.issues_csv, "ext"), ("Overrides", st.overrides, "ext"),
                ("Backups folder", st.backups_dir, "ext"), ("Snapshots folder", st.snapshots_dir, "ext"), ("Archive index", st.archive_index, "ext"),
                ("Log folder", st.data_dir / "logs", "ext")]
        current = self.files.currentRow()
        self.files.clear()
        self.entries = [(n, p, k) for n, p, k in spec if p.exists()]
        for n, p, k in self.entries:
            it = QListWidgetItem(n)
            it.setIcon(make_icon("report" if k == "md" else "external", T.c["muted"], 18))
            it.setToolTip(str(p))
            self.files.addItem(it)
        self.hint.setText("Page icon: opens here. Arrow icon: opens in your default app.")
        if self.entries:
            self.files.setCurrentRow(current if 0 <= current < len(self.entries) and self.entries[current][2] == "md" else 0)
            if self.entries[self.files.currentRow()][2] == "md":
                self._show(self.entries[self.files.currentRow()][1])
        else:
            self.viewer.setHtml(f'<p style="color:{T.c["muted"]}">No reports yet. Run a Sync from the Dashboard.</p>')

    def _pick(self, item) -> None:
        name, path, kind = self.entries[self.files.row(item)]
        if kind == "md":
            self._show(path)
        else:
            open_path(path)

    def _show(self, path: Path) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            self.viewer.setPlainText(str(exc))
            return
        cut = text.find("## Complete proposed order")
        if cut > 0:
            text = text[:cut] + "\n\n*The complete order is on the Playlist page.*\n"
        c = T.c
        self.viewer.document().setDefaultStyleSheet(
            f"body{{color:{c['text']};}} h1{{font-size:24px;}} h2{{font-size:18px;color:{c['accent2']};}} a{{color:{c['accent2']};}}"
            f" code,pre{{font-family:Consolas,Menlo,monospace;background:{c['surface2']};}} th{{color:{c['muted']};}}")
        pal = self.viewer.palette()
        pal.setColor(QPalette.Link, T("accent2"))
        pal.setColor(QPalette.LinkVisited, T("accent"))
        self.viewer.setPalette(pal)
        self.viewer.setMarkdown(text)

    def retheme(self) -> None:
        if self.entries and self.files.currentRow() >= 0 and self.entries[self.files.currentRow()][2] == "md":
            self._show(self.entries[self.files.currentRow()][1])


# --------------------------------------------------------------------------------------------------- settings
class ColorPreview(QWidget):
    """A tiny mock of the app painted straight from the slider values. Repainting it is nearly free, so it follows
    the slider with zero lag while the (much heavier) app-wide restyle waits for the drag to settle."""

    def __init__(self, win):
        super().__init__()
        self.win = win
        self.setFixedHeight(108)

    def paintEvent(self, _e) -> None:
        gs = self.win.gs
        c = make_palette(T.name, *(gs[k] for k in COLOR_DEFAULTS))
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        r = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        clip = QPainterPath()
        clip.addRoundedRect(r, 10, 10)
        p.setClipPath(clip)
        p.fillRect(r, QColor(c["bg"]))
        side = QRectF(r.x(), r.y(), r.width() * 0.2, r.height())
        p.fillRect(side, QColor(c["sidebar"]))
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(c["accent"]))
        p.setOpacity(0.25)
        p.drawRoundedRect(QRectF(side.x() + 10, side.y() + 14, side.width() - 20, 14), 6, 6)
        p.setOpacity(1.0)
        for i in range(2):
            p.setBrush(QColor(c["faint"]))
            p.drawRoundedRect(QRectF(side.x() + 14, side.y() + 40 + i * 16, side.width() - 28, 6), 3, 3)
        card = QRectF(side.right() + 14, r.y() + 12, r.width() - side.width() - 28, r.height() - 24)
        p.setBrush(QColor(c["surface"]))
        p.setPen(QPen(QColor(c["border"]), 1))
        p.drawRoundedRect(card, 10, 10)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(c["text"]))
        p.drawRoundedRect(QRectF(card.x() + 14, card.y() + 14, 90, 8), 4, 4)
        p.setBrush(QColor(c["muted"]))
        p.drawRoundedRect(QRectF(card.x() + 14, card.y() + 30, 150, 6), 3, 3)
        btn = QRectF(card.x() + 14, card.bottom() - 30, 84, 20)
        p.setBrush(QColor(c["accent"]))
        p.drawRoundedRect(btn, 10, 10)
        p.setPen(QColor(c["onaccent"]))
        p.setFont(ui_font(12, 700))
        p.drawText(btn, Qt.AlignCenter, "Button")
        p.setPen(QPen(QColor(c["border"]), 1))
        p.setBrush(QColor(c["surface2"]))
        p.drawRoundedRect(QRectF(btn.right() + 8, btn.y(), 64, 20), 10, 10)
        p.setPen(Qt.NoPen)
        p.setBrush(QColor(c["accent2"]))
        p.drawEllipse(QPointF(card.right() - 22, card.y() + 20), 5, 5)
        p.setClipping(False)
        p.setPen(QPen(QColor(c["border"]), 1))
        p.setBrush(Qt.NoBrush)
        p.drawRoundedRect(r, 10, 10)


class SettingsPage(Page):
    def __init__(self, win):
        super().__init__(win)
        gs = win.gs
        self._building = True
        inner = QWidget()
        col = QVBoxLayout(inner)
        col.setContentsMargins(32, 24, 32, 24)
        col.setSpacing(16)
        col.addLayout(self.header("Settings", "Saved automatically"))

        def group(title: str, sub: str = ""):
            g = QGridLayout()
            g.setHorizontalSpacing(16)
            g.setVerticalSpacing(12)
            g.setColumnStretch(1, 1)
            outer = QVBoxLayout()
            outer.setSpacing(12)
            outer.addWidget(label(title, obj="h2"))
            if sub:
                outer.addWidget(label(sub, "muted", wrap=True))
            outer.addLayout(g)
            col.addWidget(card(outer))
            return g

        def row(g, r, text, widget, note=""):
            lab = label(text)
            lab.setMinimumWidth(190)
            g.addWidget(lab, r, 0, Qt.AlignTop)
            if isinstance(widget, QLayout_):
                g.addLayout(widget, r, 1)
            else:
                g.addWidget(widget, r, 1)
            if note:
                n = label(note, "faint", wrap=True)
                n.setFont(ui_font(12))
                g.addWidget(n, r + 1, 1)

        # appearance
        g = group("Appearance")
        self.theme_dark, self.theme_light = button("Dark", "chip", "moon"), button("Light", "chip", "sun")
        grp = QButtonGroup(self)
        for b_ in (self.theme_dark, self.theme_light):
            b_.setCheckable(True)
            grp.addButton(b_)
        self.theme_dark.setChecked(gs["theme"] == "dark")
        self.theme_light.setChecked(gs["theme"] == "light")
        self.theme_dark.clicked.connect(lambda: win.set_theme("dark"))
        self.theme_light.clicked.connect(lambda: win.set_theme("light"))
        row(g, 0, "Theme", hbox(self.theme_dark, self.theme_light, None, spacing=8))
        self.confetti = QCheckBox("Celebrate a finished playlist with confetti")
        row(g, 1, "Effects", self.confetti)

        # colours: four sliders, applied live
        g = group("Colors", "Drag to recolor the whole app. At 0 the interface stays pure black and white.")
        self._paint_timer = QTimer(self)
        self._paint_timer.setSingleShot(True)
        self._paint_timer.setInterval(140)                       # debounce: restyle only once the drag settles
        self._paint_timer.timeout.connect(self._apply_colors)
        self.preview = ColorPreview(self.win)
        row(g, 0, "Preview", self.preview)
        self.sliders = {}
        specs = (("accent_hue", "Accent hue", 359, "hue", "\u00b0"), ("accent_sat", "Accent intensity", 100, "", "%"),
                 ("bg_hue", "Background hue", 359, "hue", "\u00b0"), ("bg_tint", "Background tint", 100, "", "%"))
        for r, (key, text, top, obj, unit) in enumerate(specs):
            sl = QSlider(Qt.Horizontal)
            sl.setRange(0, top)
            sl.setCursor(Qt.PointingHandCursor)
            sl.setFixedHeight(22)
            if obj:
                sl.setObjectName(obj)
            val = label("", "muted")
            val.setMinimumWidth(44)
            val.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
            sl.valueChanged.connect(lambda v, k=key, u=unit, vl=val: self._color_moved(k, v, u, vl))
            sl.sliderReleased.connect(self._apply_colors)
            self.sliders[key] = (sl, val, unit)
            row(g, r + 1, text, hbox(sl, val, spacing=12))
        swatches = button("Reset colors", "ghost", "", "Back to pure black and white")
        swatches.clicked.connect(self._reset_colors)
        row(g, 5, "", hbox(swatches, None))

        # folders
        g = group("Folders", "Where reports and credentials live. Keep the credentials folder private.")
        self.data_dir, self.secrets_dir = QLineEdit(), QLineEdit()
        for r, (le, text, getter) in enumerate(((self.data_dir, "Data folder", lambda: win.snap.st.data_dir),
                                                (self.secrets_dir, "Credentials folder", lambda: win.snap.st.secrets_dir))):
            br, op = button("Browse\u2026", ""), button("Open", "ghost", "folder")
            br.clicked.connect(lambda _c=False, le=le: self._browse(le))
            op.clicked.connect(lambda _c=False, le=le: open_path(Path(le.text() or ".")))
            row(g, r, text, hbox(le, br, op, spacing=8))

        # playlist
        g = group("Playlist", "Applied the next time you Sync. The playlist is found by its name, or by an ID you give.")
        self.title = QLineEdit()
        self.privacy = QComboBox()
        self.privacy.addItems(["private", "unlisted"])
        self.use_playlist = QLineEdit()
        self.use_playlist.setPlaceholderText("Optional \u2014 leave empty to find it by name")
        self.sort = QComboBox()
        for text, value in (("natural", "natural"), ("lexicographic", "lexicographic"), ("By upload time", "upload")):
            self.sort.addItem(text, value)
        row(g, 0, "Playlist name", self.title)
        row(g, 1, "Privacy of a NEW playlist", self.privacy, "Only used if the playlist has to be created. An existing playlist is never edited.")
        row(g, 3, "Use this playlist ID", self.use_playlist, "For when you own several playlists with the same name.")
        row(g, 5, "Same-date order", self.sort, "natural: \u201cpart 2\u201d comes before \u201cpart 10\u201d.   lexicographic: plain alphabetical.   By upload time: the one uploaded first comes first.")
        self.only = {k: QCheckBox(k) for k in ("private", "unlisted", "public")}
        row(g, 7, "Include videos that are", hbox(*self.only.values(), None, spacing=18))
        self.remove_dups = QCheckBox("Also remove extra copies of a video that is in the playlist twice")
        row(g, 8, "Duplicates", self.remove_dups, "The only delete this tool can do. Off by default: duplicates are just reported.")

        # apply & quota
        g = group("Apply & quota")
        self.delay = QDoubleSpinBox()
        self.delay.setRange(0.0, 10.0)
        self.delay.setSingleStep(0.1)
        self.delay.setSuffix(" s")
        self.quota = QSpinBox()
        self.quota.setRange(100, 1_000_000)
        self.quota.setSingleStep(1000)
        self.quota.setSuffix(" units")
        row(g, 0, "Pause between writes", self.delay)
        row(g, 1, "Daily quota allowance", self.quota, "10,000 is YouTube's default. Only affects the ring and the time estimates.")

        # sign-in & misc
        g = group("Sign-in & logging")
        self.browser = QCheckBox("Open the browser automatically for Google sign-in")
        self.delim = QComboBox()
        self.delim.addItems(["comma", "semicolon", "tab"])
        self.verbose = QCheckBox("Verbose logging (shows technical details in the console)")
        row(g, 0, "Sign-in", self.browser)
        row(g, 1, "CSV delimiter", self.delim, "Semicolon is handy if your Excel is set to a European locale.")
        row(g, 3, "Logging", self.verbose)
        reset = button("Reset to defaults", "danger")
        reset.clicked.connect(self._reset)
        replay = button("Replay welcome tour", "", "play")
        replay.clicked.connect(lambda: win.open_tour(0))
        col.addLayout(hbox(replay, reset, None))
        col.addStretch()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.scrolling(inner))
        self.load_from(gs)
        for le in (self.data_dir, self.secrets_dir, self.title, self.use_playlist):
            le.editingFinished.connect(self._store)
        for cb in (self.privacy, self.sort, self.delim):
            cb.currentIndexChanged.connect(self._store)
        for ck in (self.confetti, self.remove_dups, self.browser, self.verbose, *self.only.values()):
            ck.toggled.connect(self._store)
        for sp in (self.delay, self.quota):
            sp.valueChanged.connect(self._store)
        self._building = False

    def load_from(self, gs: GuiSettings) -> None:
        was, self._building = getattr(self, "_building", False), True
        self.data_dir.setText(gs["data_dir"])
        self.secrets_dir.setText(gs["secrets_dir"])
        self.title.setText(gs["playlist_title"])
        self.privacy.setCurrentText(gs["playlist_privacy"])
        self.use_playlist.setText(gs["use_playlist"])
        self.sort.setCurrentIndex(max(0, self.sort.findData(gs["title_sort"])))
        for k, ck in self.only.items():
            ck.setChecked(k in gs["only_privacy"])
        self.remove_dups.setChecked(gs["remove_duplicates"])
        self.delay.setValue(float(gs["write_delay"]))
        self.quota.setValue(int(gs["daily_quota"]))
        self.browser.setChecked(gs["open_browser"])
        self.delim.setCurrentText(gs["delimiter"])
        self.verbose.setChecked(gs["verbose"])
        self.confetti.setChecked(gs["confetti"])
        self.theme_dark.setChecked(gs["theme"] == "dark")
        self.theme_light.setChecked(gs["theme"] == "light")
        for key, (sl, val, unit) in self.sliders.items():
            sl.blockSignals(True)
            sl.setValue(int(gs[key]))
            sl.blockSignals(False)
            val.setText(f"{sl.value()}{unit}")
        self.preview.update()
        self._building = was

    def _color_moved(self, key: str, v: int, unit: str, val: QLabel) -> None:
        val.setText(f"{v}{unit}")
        if self._building:
            return
        gs = self.win.gs
        gs[key] = v
        # Moving a hue while its colour is switched off would show nothing, so switch it on.
        partner = {"accent_hue": ("accent_sat", 75), "bg_hue": ("bg_tint", 40)}.get(key)
        if partner and int(gs[partner[0]]) == 0:
            gs[partner[0]] = partner[1]
            sl, pval, punit = self.sliders[partner[0]]
            sl.blockSignals(True)
            sl.setValue(partner[1])
            sl.blockSignals(False)
            pval.setText(f"{partner[1]}{punit}")
        self.preview.update()                                       # instant
        self._paint_timer.start()                                   # restarts: the heavy restyle waits for a pause

    def _apply_colors(self) -> None:
        self._paint_timer.stop()
        self.win.set_colors()

    def _reset_colors(self) -> None:
        self.win.gs.update(COLOR_DEFAULTS)
        self.load_from(self.win.gs)
        self._apply_colors()

    def _browse(self, le: QLineEdit) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose a folder", le.text() or str(HERE))
        if d:
            le.setText(d)
            self._store()

    def _store(self, *_a) -> None:
        if self._building:
            return
        gs = self.win.gs
        picked = [k for k, ck in self.only.items() if ck.isChecked()] or ["private", "unlisted", "public"]
        gs.update(data_dir=self.data_dir.text().strip() or DEFAULTS["data_dir"],
                  secrets_dir=self.secrets_dir.text().strip() or DEFAULTS["secrets_dir"],
                  playlist_title=self.title.text().strip() or engine.DEFAULT_TITLE, playlist_privacy=self.privacy.currentText(),
                  use_playlist=self.use_playlist.text().strip(), title_sort=self.sort.currentData() or "natural", only_privacy=picked,
                  remove_duplicates=self.remove_dups.isChecked(), write_delay=round(self.delay.value(), 2),
                  daily_quota=self.quota.value(), open_browser=self.browser.isChecked(), delimiter=self.delim.currentText(),
                  verbose=self.verbose.isChecked(), confetti=self.confetti.isChecked())
        if self.remove_dups.isChecked() and self.sender() is self.remove_dups:
            self.win.toast("warn", "Duplicate removal is on", "The next Sync will plan deleting extra copies. You still approve it before anything happens.")
        gs.save()
        self.win.settings_changed()

    def _reset(self) -> None:
        if QMessageBox.question(self, "Reset settings", "Reset every setting to its default?") == QMessageBox.Yes:
            keep = {k: self.win.gs[k] for k in ("theme", "onboarded", "setup_skipped", *COLOR_DEFAULTS)}
            self.win.gs.clear()
            self.win.gs.update(DEFAULTS, **keep)
            self.load_from(self.win.gs)
            self.win.gs.save()
            self.win.settings_changed()

    def retheme(self) -> None:
        for b_ in self.findChildren(QPushButton):
            retheme_button(b_)


from PySide6.QtWidgets import QLayout as QLayout_  # noqa: E402


# ------------------------------------------------------------------------------------------------------ setup
class HealthRow(QFrame):
    STATES = {"ok": ("check", "green"), "warn": ("warn", "amber"), "bad": ("warn", "red"), "idle": ("dot", "faint")}

    def __init__(self, title: str, num: int = 0):
        super().__init__()
        self.setObjectName("cardflat")
        self.badge = IconBadge("dot", "faint", 34)
        self.title = label(f"{num}.  {title}" if num else title)
        self.title.setFont(ui_font(15, 650))
        self.detail = label("", "muted", wrap=True)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(8)
        text = QVBoxLayout()
        text.setSpacing(1)
        text.addWidget(self.title)
        text.addWidget(self.detail)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(14)
        lay.addWidget(self.badge, 0, Qt.AlignTop)
        lay.addLayout(text, 1)
        lay.addLayout(self.actions)

    def set(self, state: str, detail: str) -> None:
        icon, key = self.STATES[state]
        self.badge._icon, self.badge._key = icon, key
        self.badge.update()
        self.detail.setText(detail)

    def add_button(self, b: QPushButton) -> None:
        self.actions.addWidget(b)


class _NetProbe(QObject):
    result = Signal(bool, str)


class StepNumber(QWidget):
    """Small numbered circle for the how-to list."""

    def __init__(self, n: int):
        super().__init__()
        self.n = n
        self.setFixedSize(26, 26)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        p.setBrush(T("accent", 0.18))
        p.drawEllipse(QRectF(self.rect()))
        p.setPen(T("accent"))
        p.setFont(ui_font(12, 650))
        p.drawText(QRectF(self.rect()), Qt.AlignCenter, str(self.n))


class SetupHero(QFrame):
    """Top of the Setup page: where you are, how far to go, and ONE button for the next thing to do."""

    def __init__(self):
        super().__init__()
        self.setObjectName("card")
        self.badge = IconBadge("shield", "accent", 46)
        self.title = label("", obj="h2")
        self.sub = label("", "muted", wrap=True)
        self.count = label("", "muted")
        self.bar = SmoothProgress()
        self.action = button("", "primary")
        self._cb = None
        self.action.clicked.connect(lambda: self._cb() if self._cb else None)
        text = QVBoxLayout()
        text.setSpacing(3)
        text.addWidget(self.title)
        text.addWidget(self.sub)
        top = QHBoxLayout()
        top.setSpacing(16)
        top.addWidget(self.badge, 0, Qt.AlignTop)
        top.addLayout(text, 1)
        top.addWidget(self.action, 0, Qt.AlignVCenter)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(22, 20, 22, 18)
        lay.setSpacing(12)
        lay.addLayout(top)
        lay.addWidget(self.bar)
        lay.addWidget(self.count)

    def show_state(self, key: str, icon: str, title: str, sub: str, frac: float, count: str, action: str = "", cb=None) -> None:
        self.badge._icon, self.badge._key = icon, key
        self.badge.update()
        self.title.setText(title)
        self.sub.setText(sub)
        self.count.setText(count)
        self.bar.set_value(frac)
        self._cb = cb
        self.action.setVisible(bool(action))
        self.action.setText(action)


class SetupPage(Page):
    def __init__(self, win):
        super().__init__(win)
        self._probed = False
        self.hero = SetupHero()
        self.r_prog = HealthRow("This program")
        self.r_client, self.r_read = HealthRow("Google credentials", 1), HealthRow("Sign in with Google", 2)
        self.r_write, self.r_net = HealthRow("Write access  (optional, later)", 3), HealthRow("Connection to Google")
        imp = button("Import client_secret.json\u2026", "", "download")
        imp.clicked.connect(self._import)
        self.r_client.add_button(imp)
        paste = button("Paste", "", "copy", "Paste the text of the client_secret file from the clipboard")
        paste.clicked.connect(win.paste_client_secret)
        self.r_client.add_button(paste)
        folder = button("", "ghost", "folder", "Open the credentials folder")
        folder.clicked.connect(lambda: open_path(win.snap.st.secrets_dir) if win.snap else None)
        self.r_client.add_button(folder)
        b = button("Sign in", "", "key")
        b.clicked.connect(lambda: win.start_auth(False))
        self.r_read.add_button(b)
        b = button("Grant write access", "", "key")
        b.clicked.connect(lambda: win.start_auth(True))
        self.r_write.add_button(b)
        b = button("Test", "", "refresh")
        b.clicked.connect(self.probe)
        self.r_net.add_button(b)
        doctor = button("Run full check", "", "shield", "Runs the engine's own `doctor` command and shows it in the Console")
        doctor.clicked.connect(win.start_doctor)
        guided = button("Guided setup", "", "play", "Step-by-step help with the Google credentials")
        guided.clicked.connect(lambda: win.open_tour(0))

        steps = QVBoxLayout()
        steps.setSpacing(10)
        steps.addLayout(hbox(label("How to get your free Google credentials", obj="h2"), None,
                             label("about 2 minutes, once", "muted")))
        for n, (head, text) in enumerate((
                ("Create a Google Cloud project", "Free. Any name works."),
                ("Enable the YouTube Data API v3", "Search for it in the API library and press Enable."),
                ("Set up the consent screen", "Choose External, then add your own Google account under Test users."),
                ("Create an OAuth client ID", "Credentials \u2192 Create credentials \u2192 OAuth client ID \u2192 Desktop app."),
                ("Download the JSON file", "Drop it on this window, or press Import above."),
                ("Sign in", "Google warns that the app is unverified: Advanced \u2192 Go to your app. That is expected."),
        ), 1):
            col = QVBoxLayout()
            col.setSpacing(0)
            t = label(head)
            t.setFont(ui_font(13, 650))
            col.addWidget(t)
            col.addWidget(label(text, "muted", wrap=True))
            row = QHBoxLayout()
            row.setSpacing(12)
            row.addWidget(StepNumber(n), 0, Qt.AlignTop)
            row.addLayout(col, 1)
            steps.addLayout(row)
        links = hbox(button("Open Google Cloud Console", "", "external"), button("Open the YouTube API page", "", "external"), None, spacing=8)
        links.itemAt(0).widget().clicked.connect(lambda: open_url("https://console.cloud.google.com/"))
        links.itemAt(1).widget().clicked.connect(lambda: open_url("https://console.cloud.google.com/apis/library/youtube.googleapis.com"))
        steps.addSpacing(4)
        steps.addLayout(links)

        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Setup", "Get ready in a couple of minutes, checked live", guided, doctor))
        lay.addWidget(self.hero)
        lay.addSpacing(6)
        lay.addWidget(label("YOUR GOOGLE ACCOUNT", "section"))
        for r in (self.r_client, self.r_read, self.r_write):
            lay.addWidget(r)
        lay.addSpacing(6)
        lay.addWidget(label("CHECKS", "section"))
        for r in (self.r_prog, self.r_net):
            lay.addWidget(r)
        lay.addSpacing(8)
        lay.addWidget(card(steps))
        lay.addStretch()
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.scrolling(inner))
        self.net = _NetProbe()
        self.net.result.connect(lambda ok, msg: self.r_net.set("ok" if ok else "warn", msg))
        self.r_net.set("idle", "Checking\u2026")

    def probe(self) -> None:
        self.r_net.set("idle", "Testing\u2026")

        def work():
            import socket
            try:
                socket.create_connection(("oauth2.googleapis.com", 443), timeout=5).close()
                self.net.result.emit(True, "oauth2.googleapis.com is reachable")
            except OSError as exc:
                self.net.result.emit(False, f"Could not reach Google ({exc}). Check your connection or firewall.")
        threading.Thread(target=work, daemon=True).start()

    def _import(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "Choose your client_secret.json", str(Path.home() / "Downloads"), "JSON (*.json)")
        if path:
            self.win.import_client_secret(Path(path))

    def refresh(self, s: Snapshot) -> None:
        py_ok = FROZEN or sys.version_info >= (3, 9)
        missing = []
        for pkg in ("google-api-python-client", "google-auth", "google-auth-oauthlib", "google-auth-httplib2"):
            try:
                importlib.metadata.version(pkg)
            except importlib.metadata.PackageNotFoundError:
                missing.append(pkg)
        prog_ok = py_ok and not missing
        if prog_ok:
            self.r_prog.set("ok", "Everything it needs is built in. Nothing to install." if FROZEN else
                            f"Python {sys.version.split()[0]} and the Google libraries are installed")
        elif not py_ok:
            self.r_prog.set("bad", f"Python {sys.version.split()[0]} is too old (3.9 or newer is required)")
        else:
            self.r_prog.set("bad", "Missing: " + ", ".join(missing) + ("   \u2192   this build is incomplete; rebuild it with build\\build_exe.bat"
                                                                      if FROZEN else "   \u2192   pip install -r requirements.txt"))
        if not s.client_ok:
            self.r_client.set("bad", f"Not added yet. Expected at {s.st.client_secret}")
        elif s.client_kind != "installed":
            self.r_client.set("warn", f"Found, but its type is '{s.client_kind}'. Expected a Desktop app client; re-download if sign-in fails.")
        else:
            self.r_client.set("ok", "Desktop app client found" + (f"  \u00b7  project {s.client_project}" if s.client_project else ""))
        rw, ww = s.signin_warn.get("read", ""), s.signin_warn.get("write", "")
        self.r_read.set("warn" if rw else "ok" if s.token_read else "idle",
                        rw.capitalize() if rw else "Signed in. Used for every dry run; it cannot change anything." if s.token_read
                        else "Needs the credentials file first." if not s.client_ok else "Not signed in yet. Press Sign in.")
        self.r_write.set("warn" if ww else "ok" if s.token_write else "idle",
                         ww.capitalize() if ww else "Granted. Used only when you apply a plan." if s.token_write
                         else "Not needed until you apply a plan; Apply asks for it automatically.")
        done = int(bool(s.client_ok)) + int(bool(s.token_read))
        if not prog_ok:
            self.hero.show_state("red", "warn", "This program is incomplete", "A required part is missing. Run the full check for details.",
                                 0.0, "Fix this first", "Run full check", self.win.start_doctor)
        elif not s.client_ok:
            self.hero.show_state("accent", "download", "Step 1 of 2: add your Google credentials",
                                 "Download the OAuth client file from Google Cloud (guide below), then drop it on this window or import it here.",
                                 done / 2, "0 of 2 steps done", "Import client_secret.json\u2026", self._import)
        elif not s.token_read:
            self.hero.show_state("accent", "key", "Step 2 of 2: sign in with Google",
                                 "A browser window opens. If Google warns the app is unverified, choose Advanced \u2192 Go to your app. This sign-in is read-only.",
                                 done / 2, "1 of 2 steps done", "Sign in", lambda: self.win.start_auth(False))
        else:
            self.hero.show_state("green", "check", "You're all set",
                                 "Dry runs work now." + (" Write access is granted too." if s.token_write
                                                         else " Write access is only requested later, when you apply a plan."),
                                 1.0, "2 of 2 steps done", "Open dashboard", lambda: self.win.goto("dashboard"))
        if not self._probed:                                # test the connection once, automatically
            self._probed = True
            self.probe()

    def retheme(self) -> None:
        for b_ in self.findChildren(QPushButton):
            retheme_button(b_)
        for r in self.findChildren(IconBadge):
            r.update()


# ================================================================================================ first-run tour
class StepDots(QWidget):
    """Tiny progress indicator: the current step is a longer pill."""

    def __init__(self, n: int):
        super().__init__()
        self.n, self.i = n, 0
        self.setFixedSize(n * 14 + 14, 8)

    def set(self, i: int) -> None:
        self.i = i
        self.update()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        x = 0.0
        for k in range(self.n):
            w = 22.0 if k == self.i else 8.0
            p.setBrush(T("accent") if k == self.i else T("surface3") if k > self.i else T("muted"))
            p.drawRoundedRect(QRectF(x, 0, w, 8), 4, 4)
            x += w + 6


class SmoothProgress(QWidget):
    """Slim progress bar that glides to its new value instead of jumping."""

    def __init__(self):
        super().__init__()
        self.setFixedHeight(6)
        self._v = 0.0
        self.anim = QVariantAnimation(self)
        self.anim.setDuration(420)
        self.anim.setEasingCurve(QEasingCurve.OutCubic)
        self.anim.valueChanged.connect(self._tick)

    def _tick(self, v) -> None:
        self._v = float(v)
        self.update()

    def set_value(self, frac: float, animate: bool = True) -> None:
        frac = max(0.0, min(1.0, frac))
        self.anim.stop()
        if not animate:
            self._tick(frac)
            return
        self.anim.setStartValue(self._v)
        self.anim.setEndValue(frac)
        self.anim.start()

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        p.setPen(Qt.NoPen)
        r = QRectF(self.rect())
        p.setBrush(T("surface3"))
        p.drawRoundedRect(r, 3, 3)
        w = r.width() * self._v
        if w > 0:
            g = QLinearGradient(r.topLeft(), r.topRight())
            g.setColorAt(0, T("accent"))
            g.setColorAt(1, T("accent2"))
            p.setBrush(g)
            p.drawRoundedRect(QRectF(0, 0, max(w, 6.0), r.height()), 3, 3)


class DropZone(QFrame):
    """A big, obvious target for the credentials file: click to browse, or drop the file anywhere on the window."""
    clicked = Signal()

    def __init__(self, title: str, sub: str):
        super().__init__()
        self.setCursor(Qt.PointingHandCursor)
        self.setAttribute(Qt.WA_Hover, True)
        self.setFixedHeight(92)
        self._hover, self._ok = False, False
        self.badge = IconBadge("download", "accent", 42)
        self.title = label(title)
        self.title.setFont(ui_font(15, 650))
        self.sub = label(sub, "muted", wrap=True)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.addStretch(1)
        text.addWidget(self.title)
        text.addWidget(self.sub)
        text.addStretch(1)
        lay = QHBoxLayout(self)
        lay.setContentsMargins(20, 12, 20, 12)
        lay.setSpacing(16)
        lay.addWidget(self.badge)
        lay.addLayout(text, 1)

    def set_state(self, ok: bool, title: str, sub: str) -> None:
        self._ok = ok
        self.badge._icon, self.badge._key = ("check", "green") if ok else ("download", "accent")
        self.badge.update()
        self.title.setText(title)
        self.sub.setText(sub)
        self.update()

    def enterEvent(self, e) -> None:
        self._hover = True
        self.update()
        super().enterEvent(e)

    def leaveEvent(self, e) -> None:
        self._hover = False
        self.update()
        super().leaveEvent(e)

    def mouseReleaseEvent(self, e) -> None:
        if e.button() == Qt.LeftButton and self.rect().contains(e.position().toPoint()):
            self.clicked.emit()
        super().mouseReleaseEvent(e)

    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        key = "green" if self._ok else "accent"
        p.setBrush(T(key, 0.14 if self._hover else 0.07))
        p.setPen(QPen(T(key, 0.9 if self._hover else 0.55), 1.5, Qt.SolidLine if self._ok else Qt.DashLine))
        p.drawRoundedRect(QRectF(self.rect()).adjusted(1, 1, -1, -1), 16, 16)


class Tour(QWidget):
    """Welcome tour shown on first launch (and from Setup > Guided setup). It sits on top of the window, walks the
    user through the Google credentials with a button for every browser step, finds the downloaded client file by
    itself, and moves on as soon as each step is really done."""
    TITLES = ("Welcome", "Create a project", "Consent screen", "Credentials file", "Sign in", "All set")
    LINK_PROJECT = "https://console.cloud.google.com/projectcreate"
    LINK_API = "https://console.cloud.google.com/apis/library/youtube.googleapis.com"
    LINK_CONSENT = "https://console.cloud.google.com/apis/credentials/consent"
    LINK_CREDS = "https://console.cloud.google.com/apis/credentials"

    def __init__(self, win, start: int = 0):
        super().__init__(win)
        self.win, self.i, self._found, self._signin_started = win, 0, None, False
        self._t0 = time.time() - 600                          # a file downloaded in the last 10 minutes still counts
        self.setFocusPolicy(Qt.StrongFocus)
        self.n = len(self.TITLES)

        self.card = QFrame()
        self.card.setObjectName("card")
        self.card.setFixedWidth(640)
        self.kicker = label("", "section")
        self.skip = button("Skip setup", "ghost", "", "You can reopen this any time from Setup")
        self.skip.clicked.connect(lambda: self.finish(False))
        self.stack = QStackedWidget()
        for build in (self._p_welcome, self._p_project, self._p_consent, self._p_creds, self._p_signin, self._p_done):
            self.stack.addWidget(build())
        self.back = button("Back", "ghost")
        self.back.clicked.connect(lambda: self.go(self.i - 1))
        self.next = button("Next", "primary", "", min_w=130)
        self.next.clicked.connect(self._next)
        self.bar = SmoothProgress()
        self.pct = label("", "faint")
        self.pct.setFont(ui_font(12, 600))
        lay = QVBoxLayout(self.card)
        lay.setContentsMargins(34, 26, 34, 26)
        lay.setSpacing(16)
        self.dots = StepDots(self.n)
        lay.addLayout(hbox(self.kicker, None, self.dots, self.skip, spacing=14))
        lay.addLayout(hbox(self.bar, self.pct, spacing=12))
        lay.addWidget(self.stack)
        lay.addSpacing(4)
        lay.addLayout(hbox(self.back, None, self.next))
        self.fx = QGraphicsOpacityEffect(self.stack)             # each step fades in instead of snapping
        self.fx.setOpacity(1.0)
        self.stack.setGraphicsEffect(self.fx)
        self.fade = QPropertyAnimation(self.fx, b"opacity", self)
        self.fade.setDuration(260)
        self.fade.setStartValue(0.0)
        self.fade.setEndValue(1.0)
        self.fade.setEasingCurve(QEasingCurve.OutCubic)
        self._first = True

        outer = QVBoxLayout(self)
        outer.addStretch(1)
        outer.addLayout(hbox(None, self.card, None))
        outer.addStretch(1)

        self.poll = QTimer(self)                              # watches Downloads for the client file
        self.poll.setInterval(1500)
        self.poll.timeout.connect(self._scan_downloads)
        for b in (self.back, self.skip):                      # keep their space so nothing shifts between steps
            pol = b.sizePolicy()
            pol.setRetainSizeWhenHidden(True)
            b.setSizePolicy(pol)
        self.stack.setFixedHeight(max(self.stack.widget(k).sizeHint().height() for k in range(self.n)))
        self.setGeometry(win.rect())
        self.show()
        self.raise_()
        self.setFocus()
        self.go(start)

    # ---- pages
    @staticmethod
    def _title(text: str) -> QLabel:
        lab = label(text)
        lab.setFont(ui_font(20, 700))
        return lab

    def _page(self, title: str, intro: str, *rest) -> QWidget:
        w = QWidget()
        col = QVBoxLayout(w)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(12)
        col.addWidget(self._title(title))
        col.addWidget(label(intro, "muted", wrap=True))
        for r in rest:
            col.addLayout(r) if isinstance(r, QLayout) else col.addWidget(r)
        col.addStretch(1)
        return w

    @staticmethod
    def _list(*items) -> QWidget:
        box = QFrame()
        box.setObjectName("cardflat")
        lay = QVBoxLayout(box)
        lay.setContentsMargins(16, 14, 16, 14)
        lay.setSpacing(9)
        for n, text in enumerate(items, 1):
            row = QHBoxLayout()
            row.setSpacing(12)
            num = label(str(n), "faint")
            num.setFont(ui_font(13, 700))
            num.setFixedWidth(14)
            row.addWidget(num, 0, Qt.AlignTop)
            row.addWidget(label(text, wrap=True), 1)
            lay.addLayout(row)
        return box

    @staticmethod
    def _link(text: str, url: str, primary: bool = False) -> QPushButton:
        b = button(text, "primary" if primary else "", "external")
        b.clicked.connect(lambda: open_url(url))
        return b

    def _p_welcome(self) -> QWidget:
        pts = self._list("Every scan is a dry run. It only reads your channel and never changes anything.",
                         "Nothing is written to YouTube until you review the plan and approve it.",
                         "Your Google login stays on this computer, in the credentials folder.")
        have = button("I already have my client_secret.json", "ghost", "download", "Skip ahead to the credentials step")
        have.clicked.connect(lambda: self.go(3))
        need = label("You need: a Google account that owns the channel, and about five minutes.", "faint", wrap=True)
        return self._page("Welcome to Chrono Archive",
                          "This app puts your YouTube uploads into one playlist, oldest to newest. "
                          "Setup happens once, and this guide opens every page you need and checks each step for you.", pts, need,
                          hbox(have, None))

    def _p_project(self) -> QWidget:
        return self._page("Create a free Google project",
                          "Google needs to know the app is yours. It costs nothing.",
                          self._list("Press Create project, give it any name, then Create.",
                                     "Press Enable YouTube API, then press Enable."),
                          hbox(self._link("Create project", self.LINK_PROJECT, True), self._link("Enable YouTube API", self.LINK_API), None, spacing=8))

    def _p_consent(self) -> QWidget:
        return self._page("Set up the consent screen",
                          "This is the screen Google shows when you sign in. It only ever shows to you.",
                          self._list("Open the consent screen and choose External.",
                                     "Fill in an app name and your email, then keep pressing Save and continue.",
                                     "Under Test users, add the Google account that owns your channel."),
                          label("Google may call this page \u201cGoogle Auth Platform\u201d. The steps are the same.", "faint", wrap=True),
                          hbox(self._link("Open consent screen", self.LINK_CONSENT, True), None))

    def _p_creds(self) -> QWidget:
        self.cred_row = HealthRow("Credentials file")
        self.cred_row.set("idle", "Waiting for your download\u2026")
        self.found_box = QFrame()
        self.found_box.setObjectName("bannerinfo")
        self.found_lbl = label("", wrap=True)
        self.found_btn = button("Use this file", "primary", "download")
        self.found_btn.clicked.connect(self._use_found)
        fl = QHBoxLayout(self.found_box)
        fl.setContentsMargins(14, 10, 14, 10)
        fl.addWidget(self.found_lbl, 1)
        fl.addWidget(self.found_btn)
        self.found_box.hide()
        self.drop = DropZone("Drop client_secret.json here", "or click to choose it. It is also picked up automatically from Downloads.")
        self.drop.clicked.connect(lambda: self.win.pages["setup"]._import())
        paste = button("Paste from clipboard", "", "copy", "If you opened the file, copy its text and paste it here")
        paste.clicked.connect(self.win.paste_client_secret)
        return self._page("Get your credentials file",
                          "The last Google step. Download the file and we take it from there.",
                          self._list("Open Credentials, then Create credentials \u2192 OAuth client ID.",
                                     "Choose Desktop app as the type, press Create, then Download JSON."),
                          hbox(self._link("Open Credentials", self.LINK_CREDS, True), paste, None, spacing=8),
                          self.drop, self.found_box, self.cred_row)

    def _p_signin(self) -> QWidget:
        self.sign_row = HealthRow("Google sign-in")
        self.sign_row.set("idle", "Not signed in yet.")
        self.sign_btn = button("Sign in with Google", "primary", "key")
        self.sign_btn.clicked.connect(self._sign_in)
        warn = QFrame()
        warn.setObjectName("banner")
        wl = QVBoxLayout(warn)
        wl.setContentsMargins(14, 10, 14, 10)
        wl.addWidget(label("Google will say \u201cthis app isn\u2019t verified\u201d. That is normal for your own app. "
                           "Press Advanced, then Go to the app, then Allow.", wrap=True))
        return self._page("Sign in",
                          "Your browser opens so you can approve read-only access. Come back here when it says you are done.",
                          warn, hbox(self.sign_btn, None), self.sign_row)

    def _p_done(self) -> QWidget:
        self.scan_btn = button("Run my first scan", "primary", "sync")
        self.scan_btn.clicked.connect(self._scan)
        later = button("Look around first", "ghost")
        later.clicked.connect(lambda: self.finish(True))
        ready = HealthRow("Everything is connected")
        ready.set("ok", "Credentials added and signed in with read-only access.")
        return self._page("You are ready",
                          "Run a scan to see your whole channel sorted by date. It is read-only: nothing on YouTube changes.",
                          ready,
                          self._list("Dashboard shows your progress and the daily quota.",
                                     "Review lets you fix videos that have no usable date.",
                                     "When the plan looks right, press Apply and approve it."),
                          hbox(self.scan_btn, later, None, spacing=8))

    # ---- navigation
    def go(self, i: int) -> None:
        self.i = max(0, min(self.n - 1, i))
        self.stack.setCurrentIndex(self.i)
        frac = (self.i + 1) / self.n
        self.bar.set_value(frac, animate=not self._first)
        self.pct.setText(f"{round(frac * 100)}%")
        self.fade.stop()
        self.fade.start()
        self._first = False
        self.dots.set(self.i)
        self.kicker.setText(f"STEP {self.i + 1} OF {self.n}  \u00b7  {self.TITLES[self.i].upper()}")
        self.back.setVisible(self.i > 0)
        self.skip.setVisible(self.i < self.n - 1)
        last = self.i == self.n - 1
        self.next.setText("Finish" if last else "I have done this" if self.i in (1, 2) else "Get started" if self.i == 0 else "Next")
        if self.poll.isActive() != (self.i == 3):
            self.poll.start() if self.i == 3 else self.poll.stop()
        if self.i == 3:
            self._scan_downloads()
        self.sync(self.win.snap)

    def _next(self) -> None:
        self.finish(True) if self.i == self.n - 1 else self.go(self.i + 1)

    def sync(self, s) -> None:
        """Called after every refresh: reflect reality and move on when a step is genuinely finished."""
        if s is None:
            return
        if self.i == 3:
            ok = s.client_ok
            proj = f" for project {s.client_project}" if getattr(s, "client_project", "") else ""
            self.cred_row.set("ok" if ok else "idle", f"Credentials found{proj}. Next: sign in." if ok else "Waiting for your download\u2026")
            if ok:
                self.drop.set_state(True, "Credentials added", f"Desktop app client{proj}. You can drop a different file to replace it.")
            else:
                self.drop.set_state(False, "Drop client_secret.json here", "or click to choose it. It is also picked up automatically from Downloads.")
            show_found = bool(self._found) and not ok
            self.found_box.setVisible(show_found)
            self.drop.setVisible(not show_found)                # the found-file banner takes the drop zone's place
            self.next.setEnabled(ok)
            if ok:
                QTimer.singleShot(800, lambda: self.i == 3 and self.go(4))
        elif self.i == 4:
            running = bool(self.win.job and self.win.job.isRunning())
            if running:
                self._signin_started = True
            self.sign_btn.setEnabled(s.client_ok and not running)
            self.sign_btn.setText("Waiting for Google\u2026" if running else "Sign in with Google")
            if s.token_read:
                self.sign_row.set("ok", "Signed in. Read-only; it can never change anything.")
            elif running:
                self.sign_row.set("idle", "Finish approving in your browser, then return here.")
            elif not s.client_ok:
                self.sign_row.set("idle", "Go back and add your credentials file first.")
            elif self._signin_started:
                self.sign_row.set("warn", "Sign-in did not finish. " + self._last_problem() + " Press the button to try again.")
            else:
                self.sign_row.set("idle", "Not signed in yet.")
            self.next.setEnabled(s.token_read)
            if s.token_read:
                QTimer.singleShot(800, lambda: self.i == 4 and self.go(5))
            elif running:
                QTimer.singleShot(1500, lambda: self.i == 4 and self.sync(self.win.snap))
        else:
            self.next.setEnabled(True)

    # ---- actions
    def _scan_downloads(self) -> None:
        """Newest client_secret*.json in Downloads, if it appeared recently."""
        best = None
        try:
            for p in (Path.home() / "Downloads").glob("client_secret*.json"):
                if p.stat().st_mtime >= self._t0 and (best is None or p.stat().st_mtime > best.stat().st_mtime):
                    best = p
        except OSError:
            return
        self._found = best
        if best:
            self.found_lbl.setText(f"Found {best.name} in your Downloads folder.")
        self.sync(self.win.snap)

    def _use_found(self) -> None:
        if self._found:
            self.win.import_client_secret(self._found)

    def _sign_in(self) -> None:
        self._signin_started = True
        self.win.start_auth(False, show_console=False)        # stay in the guide instead of jumping to the Console
        self.sync(self.win.snap)

    def _last_problem(self) -> str:
        """The most telling line the sign-in printed, so a failure is explained here and not only in the Console."""
        try:
            lines = [ln.strip() for ln in self.win.pages["console"].view.toPlainText().splitlines() if ln.strip()]
        except Exception:
            return ""
        for ln in reversed(lines[-12:]):
            if re.search(r"SETUP NEEDED|SIGN-IN PROBLEM|SOMETHING WENT WRONG|not a valid|FAILED|Error", ln):
                return ln[:200]
        return ""

    def _scan(self) -> None:
        self.finish(True)
        self.win.start_sync()

    def finish(self, done: bool) -> None:
        self.poll.stop()
        self.win.gs["onboarded"] = True
        self.win.gs["setup_skipped"] = not done
        self.win.gs.save()
        self.win.tour = None
        self.hide()
        self.deleteLater()
        if not done:
            self.win.goto("setup")
            self.win.toast("info", "Setup skipped", "Press Guided setup on this page whenever you want help.")

    # ---- look & input
    def paintEvent(self, _e) -> None:
        p = QPainter(self)
        p.fillRect(self.rect(), T("bg", 0.90))

    def mousePressEvent(self, e) -> None:
        e.accept()

    def keyPressEvent(self, e) -> None:
        k = e.key()
        if k == Qt.Key_Escape:
            self.finish(False)
        elif k in (Qt.Key_Right, Qt.Key_Return, Qt.Key_Enter) and self.next.isEnabled():
            self._next()
        elif k == Qt.Key_Left:
            self.go(self.i - 1)
        else:
            super().keyPressEvent(e)


# ============================================================================================= approval dialog
class ApplyDialog(QDialog):
    """The one place where writing to YouTube is approved. Mirrors the CLI's `apply --approve <PLAN ID>`."""

    def __init__(self, s: Snapshot, parent, first_time: bool):
        super().__init__(parent)
        self.setWindowTitle("Approve this plan")
        self.setMinimumWidth(600)
        self.s = s
        units = s.ops * engine.QUOTA_COST["playlistItems.insert"] + 30
        left = max(0, parent.gs["daily_quota"] - s.quota_used)
        days = max(1, -(-units // max(1, parent.gs["daily_quota"] - 30)))
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 22)
        lay.setSpacing(14)
        head = hbox(IconBadge("shield", "green", 42), vbox(label("Approve this plan?", obj="h2"),
                    label("Nothing is written until you press Approve.", "muted"), spacing=0), None, spacing=14)
        lay.addLayout(head)
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(10)
        facts = [("Plan ID", s.plan_id), ("Playlist", f"{s.playlist_title}  ({s.playlist_privacy})"),
                 ("Videos to add", str(s.to_add)), ("Videos to move", str(s.to_move)),
                 ("Estimated quota", f"\u2248 {units:,} units \u00b7 {left:,} left today \u00b7 about {days} day{'s' if days != 1 else ''}")]
        if s.remove_dups:
            facts.insert(4, ("Duplicates to remove", f"{s.duplicates}  (extra copies only)"))
        for i, (k, v) in enumerate(facts):
            kl = label(k, "muted")
            kl.setMinimumHeight(22)
            grid.addWidget(kl, i, 0)
            lv = label(v)
            lv.setMinimumHeight(22)
            lv.setFont(mono_font(13) if k == "Plan ID" else ui_font(13, 600))
            grid.addWidget(lv, i, 1)
        lay.addWidget(card(grid, "cardflat", (16, 12, 16, 12)))
        lay.addWidget(label("HOW MUCH THIS RUN", "section"))
        self.r_test = QRadioButton("Test run \u2014 5 operations, then check the playlist on YouTube")
        self.r_custom = QRadioButton("A set number of operations:")
        self.r_all = QRadioButton("Everything in the plan (stops at the daily quota; run again to resume)")
        self.n = QSpinBox()
        self.n.setRange(1, 100000)
        self.n.setValue(25)
        self.n.setFixedWidth(100)
        (self.r_test if first_time else self.r_all).setChecked(True)
        lay.addWidget(self.r_test)
        lay.addLayout(hbox(self.r_custom, self.n, None))
        lay.addWidget(self.r_all)
        self.retry = QCheckBox("Retry videos that failed in an earlier run")
        self.cap = QCheckBox("Stop before this run uses more than")
        self.cap_n = QSpinBox()
        self.cap_n.setRange(100, 1_000_000)
        self.cap_n.setSingleStep(500)
        self.cap_n.setValue(max(100, min(left, 9000)))
        self.cap_n.setSuffix(" units")
        lay.addWidget(self.retry)
        lay.addLayout(hbox(self.cap, self.cap_n, None))
        self.keep_going = QCheckBox("Keep going after the daily reset (keep this window open)")
        self.keep_going.setToolTip("If the daily quota runs out, wait for the reset and run this same approved plan again. "
                                   "Stop, closing the app or a changed plan cancels it.")
        lay.addWidget(self.keep_going)
        note = label("Moves need the playlist\u2019s sorting set to Manual on youtube.com (playlist \u2192 sort \u2192 Manual). "
                     "If it isn\u2019t, the run stops at once and changes nothing. Your current order is backed up first; "
                     "videos are never removed to reorder.", "faint", wrap=True)
        note.setFont(ui_font(12))
        lay.addWidget(note)
        self.ok = QCheckBox("I have looked over the plan (Reports \u2192 Dry-run report) and approve it")
        lay.addWidget(self.ok)
        self.go = button("Approve && run", "primary", "bolt")
        self.go.setEnabled(False)
        cancel = button("Cancel", "ghost")
        self.ok.toggled.connect(self.go.setEnabled)
        self.go.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        lay.addLayout(hbox(None, cancel, self.go, spacing=10))

    def options(self) -> dict:
        limit = 5 if self.r_test.isChecked() else self.n.value() if self.r_custom.isChecked() else 0
        return dict(limit=limit, max_units=self.cap_n.value() if self.cap.isChecked() else 0, retry=self.retry.isChecked(),
                    resume=self.keep_going.isChecked())


# --------------------------------------------------------------------------------------------------- upload
class FolderEdit(QLineEdit):
    """A path field that also accepts a folder dragged in from the file manager."""
    dropped = Signal()

    @staticmethod
    def _folder(e) -> str:
        paths = [u.toLocalFile() for u in e.mimeData().urls()]
        return paths[0] if len(paths) == 1 and paths[0] and Path(paths[0]).is_dir() else ""

    def dragEnterEvent(self, e) -> None:
        if self._folder(e):
            e.acceptProposedAction()
        elif e.mimeData().hasUrls():
            e.ignore()                      # a file, or several items: not a path to type into the field
        else:
            super().dragEnterEvent(e)

    def dragMoveEvent(self, e) -> None:
        if self._folder(e):
            e.acceptProposedAction()
        else:
            super().dragMoveEvent(e)

    def dropEvent(self, e) -> None:
        folder = self._folder(e)
        if not folder:
            super().dropEvent(e)
            return
        self.setText(str(Path(folder)))
        e.acceptProposedAction()
        self.dropped.emit()


class UploadDialog(QDialog):
    """The one place where uploading is approved. Mirrors the CLI's `upload --approve <PLAN ID>`."""

    def __init__(self, s: Snapshot, parent, first_time: bool):
        super().__init__(parent)
        self.setWindowTitle("Approve this upload")
        self.setMinimumWidth(620)
        g, plan = parent.gs, s.up_plan
        n, cap, count = s.up_waiting, int(g["upload_daily"]), int(g["upload_count"])
        left = max(0, cap - s.up_today)
        today = min(n, left, count)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(26, 24, 26, 22)
        lay.setSpacing(14)
        lay.addLayout(hbox(IconBadge("upload", "green", 42), vbox(label("Upload these videos?", obj="h2"),
                      label("Nothing is sent until you press Approve.", "muted"), spacing=0), None, spacing=14))
        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(10)
        facts = [("Plan ID", s.up_plan_id), ("Folder", str(plan.get("folder", ""))),
                 ("Privacy", str(plan.get("privacy", "private"))), ("Videos to upload", str(n)),
                 ("Today", f"{s.up_today} of {cap} used" + (f" \u00b7 sends up to {today}" if n else ""))]
        for i, (k, v) in enumerate(facts):
            kl = label(k, "muted")
            kl.setMinimumHeight(22)
            grid.addWidget(kl, i, 0)
            lv = label(v, wrap=True)
            lv.setFont(mono_font(13) if k == "Plan ID" else ui_font(13, 600))
            grid.addWidget(lv, i, 1)
        grid.setColumnStretch(1, 1)
        lay.addWidget(card(grid, "cardflat", (16, 12, 16, 12)))
        lay.addWidget(label("HOW MUCH THIS RUN", "section"))
        self.r_test = QRadioButton("Test run \u2014 upload 1 video, then check it in YouTube Studio")
        self.count = count
        self.r_all = QRadioButton(f"Upload up to {count} video{'s' if count != 1 else ''} (never more than the daily cap)")
        (self.r_test if first_time else self.r_all).setChecked(True)
        lay.addWidget(self.r_test)
        lay.addWidget(self.r_all)
        self.retry = QCheckBox(f"Also retry the {s.up_failed} video(s) that failed earlier")
        self.retry.setVisible(bool(s.up_failed))
        lay.addWidget(self.retry)
        self.same_titles = QCheckBox("Also send files whose title already exists on my channel (normally held back so nothing is uploaded twice)")
        lay.addWidget(self.same_titles)
        self.keep_going = QCheckBox("Keep going after the daily reset (keep this window open)")
        self.keep_going.setToolTip("If the daily cap, the channel limit or the quota stops the upload, wait and run this "
                                   "same approved plan again. Stop, closing the app or a changed plan cancels it.")
        lay.addWidget(self.keep_going)
        note = label("Each file is moved into an \u201cuploaded\u201d folder inside your video folder as soon as YouTube has "
                     "accepted it, so you can keep it or delete it. Your channel needs full feature access (verified phone "
                     "number): without it YouTube\u2019s own daily upload limit is far lower than your cap and the run "
                     "stops early.", "faint", wrap=True)
        note.setFont(ui_font(12))
        lay.addWidget(note)
        self.access = QCheckBox("My channel has full feature access (phone number verified)")
        verify = button("Verify now", "ghost", "external", "Opens youtube.com/verify")
        verify.clicked.connect(lambda: open_url("https://www.youtube.com/verify"))
        lay.addLayout(hbox(self.access, verify, None))
        self.ok = QCheckBox("I have looked over the list on the Upload page and approve it")
        lay.addWidget(self.ok)
        self.go = button("Approve && upload", "primary", "upload")
        self.go.setEnabled(False)
        cancel = button("Cancel", "ghost")
        for box in (self.access, self.ok):
            box.toggled.connect(lambda _c: self.go.setEnabled(self.access.isChecked() and self.ok.isChecked()))
        self.go.clicked.connect(self.accept)
        cancel.clicked.connect(self.reject)
        lay.addLayout(hbox(None, cancel, self.go, spacing=10))

    def options(self) -> dict:
        return dict(limit=1 if self.r_test.isChecked() else self.count, retry=self.retry.isChecked(),
                    same_titles=self.same_titles.isChecked(), resume=self.keep_going.isChecked())


class UploadPage(Page):
    """Upload a chosen number of videos from a folder (up to the daily cap), then file them into 'uploaded'."""

    def __init__(self, win):
        super().__init__(win)
        gs = win.gs
        self._building = True
        warn = QFrame()
        warn.setObjectName("banner")
        wl = QHBoxLayout(warn)
        wl.setContentsMargins(18, 12, 12, 12)
        wl.addWidget(label("Your channel needs full feature access for this to work. Verify the phone number at "
                           "youtube.com/verify (Studio \u2192 Settings \u2192 Channel \u2192 Feature eligibility). Without it YouTube\u2019s "
                           "daily upload limit is far lower than 100 and you will hit it fast. YouTube does not publish the exact "
                           "limit of a channel; the run stops cleanly when YouTube says it is reached.", wrap=True), 1)
        vb = button("Verify phone", "", "external", "Opens youtube.com/verify")
        vb.clicked.connect(lambda: open_url("https://www.youtube.com/verify"))
        wl.addWidget(vb)

        self.c_wait = StatCard("Waiting", "upload", "amber")
        self.c_today = StatCard("Uploaded today", "check", "green")
        self.c_total = StatCard("Uploaded in total", "folder", "blue")
        self.c_fail = StatCard("Failed", "warn", "red")
        cards = stat_strip(self.c_wait, self.c_today, self.c_total, self.c_fail)

        self.folder = FolderEdit(str(gs["upload_folder"]))
        self.folder.setPlaceholderText("Drag a folder here, or press Browse")
        browse, opener = button("Browse", "", "folder"), button("Open", "ghost", "external", "Open the folder")
        browse.clicked.connect(self._browse)
        opener.clicked.connect(lambda: self.folder.text().strip() and open_path(Path(self.folder.text().strip())))
        self.privacy = QComboBox()
        for key, text in (("private", "Private"), ("unlisted", "Unlisted"), ("public", "Public")):
            self.privacy.addItem(text, key)
        self.kids = QComboBox()
        for key, text in (("default", "Use my channel\u2019s default"), ("no", "No, not made for kids"), ("yes", "Yes, made for kids")):
            self.kids.addItem(text, key)
        self.count = QSpinBox()
        self.count.setRange(1, engine.UPLOAD_DAILY_LIMIT)
        self.count.setSuffix(" videos")
        self.daily = QSpinBox()
        self.daily.setRange(1, 1000)
        self.daily.setSuffix(" per day")
        self.mbps = QSpinBox()
        self.mbps.setRange(0, 10000)
        self.mbps.setSuffix(" Mbit/s")
        self.mbps.setSpecialValueText("unlimited")
        self.mbps.setToolTip("Slows the upload down so it does not use your whole connection. 0 = unlimited.")
        self.from_modified = QCheckBox("Use each file\u2019s modified date as its title (files are not renamed)")
        for w in (self.privacy, self.kids):
            w.currentIndexChanged.connect(self._store)
        for w in (self.count, self.daily, self.mbps):
            w.valueChanged.connect(self._store)
        self.folder.editingFinished.connect(self._store)
        self.folder.dropped.connect(self._store)
        self.from_modified.toggled.connect(self._store)
        g = QGridLayout()
        g.setHorizontalSpacing(16)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)
        g.setColumnStretch(3, 1)
        g.addWidget(label("Folder"), 0, 0)
        g.addLayout(hbox(self.folder, browse, opener, spacing=8), 0, 1, 1, 3)
        for r, (left, right) in enumerate((((" Privacy", self.privacy), ("Made for kids", self.kids)),
                                           (("Videos per run", self.count), ("Daily cap", self.daily))), 1):
            g.addWidget(label(left[0].strip()), r, 0)
            g.addWidget(left[1], r, 1)
            if right:
                g.addWidget(label(right[0]), r, 2)
                g.addWidget(right[1], r, 3)
        g.addWidget(self.from_modified, 3, 0, 1, 4)
        g.addWidget(label("Max upload speed"), 4, 0)
        g.addWidget(self.mbps, 4, 1)
        self.description = QPlainTextEdit()
        self.description.setPlaceholderText("Description for every video (optional). A video\u2019s own .txt file replaces it.")
        self.description.setTabChangesFocus(True)
        self.description.setFixedHeight(96)
        self.description.textChanged.connect(self._store)
        g.addWidget(label("Description"), 5, 0, Qt.AlignTop)
        g.addWidget(self.description, 5, 1, 1, 3)
        note = label("Unless the box above is ticked, titles come from the file names, and this tool sorts by the YYYY MM DD date in the title, so name files "
                     "like \u201c2026 12 13 Family trip.mp4\u201d. Only files directly in the folder are uploaded, never sub-folders.",
                     "faint", wrap=True)
        note.setFont(ui_font(12))
        box = QVBoxLayout()
        box.setSpacing(12)
        box.addLayout(g)
        box.addWidget(note)

        self.scan_btn = button("Scan folder", "", "refresh", "Lists what would be uploaded. Nothing is sent.")
        self.go_btn = button("Approve && upload\u2026", "primary", "upload")
        self.scan_btn.clicked.connect(win.start_upload_scan)
        self.go_btn.clicked.connect(win.start_upload)
        self.go_btn.setEnabled(False)
        self.status = label("", "muted")
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels(["#", "DATE", "TITLE", "SIZE", "STATUS", "NOTE"])
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(34)
        self.table.setShowGrid(False)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        hh.setSectionResizeMode(5, QHeaderView.Stretch)
        for c, w in ((0, 50), (1, 100), (3, 90), (4, 110)):
            hh.setSectionResizeMode(c, QHeaderView.Fixed)
            self.table.setColumnWidth(c, w)
        self.empty = EmptyState("upload", "Nothing scanned yet", "Choose a folder and press \u201cScan folder\u201d to see what would be uploaded.")

        inner = QWidget()
        lay = QVBoxLayout(inner)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Upload", "Upload videos from a folder, up to the daily cap"))
        lay.addWidget(warn)
        lay.addWidget(cards)
        lay.addWidget(card(box))
        lay.addLayout(hbox(self.scan_btn, self.go_btn, self.status, None, spacing=10))
        lay.addWidget(self.table)
        lay.addWidget(self.empty, 1)
        self.table.setMinimumHeight(260)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(self.scrolling(inner))
        self.load_from(gs)

    def load_from(self, gs) -> None:
        self._building = True
        self.folder.setText(str(gs["upload_folder"]))
        self.privacy.setCurrentIndex(max(0, self.privacy.findData(gs["upload_privacy"])))
        self.kids.setCurrentIndex(max(0, self.kids.findData(gs["upload_kids"])))
        self.count.setValue(int(gs["upload_count"]))
        self.description.setPlainText(str(gs["upload_description"]))
        self.daily.setValue(int(gs["upload_daily"]))
        self.mbps.setValue(int(gs["upload_mbps"]))
        self.from_modified.setChecked(bool(gs["upload_from_modified"]))
        self._building = False

    def _browse(self) -> None:
        start = self.folder.text().strip() or str(Path.home())
        picked = QFileDialog.getExistingDirectory(self, "Folder with the videos to upload", start)
        if picked:
            self.folder.setText(picked)
            self._store()

    def _store(self, *_a) -> None:
        if self._building:
            return
        gs = self.win.gs
        gs.update(upload_folder=self.folder.text().strip(), upload_privacy=self.privacy.currentData(),
                  upload_kids=self.kids.currentData(), upload_count=self.count.value(),
                  upload_description=self.description.toPlainText(), upload_daily=self.daily.value(),
                  upload_mbps=self.mbps.value(), upload_from_modified=self.from_modified.isChecked())
        gs.save()
        if self.win.snap:
            self.refresh(self.win.snap)

    def refresh(self, s: Snapshot) -> None:
        gs = self.win.gs
        cap = int(gs["upload_daily"])
        self.c_wait.set_value(s.up_waiting, "ready to upload")
        self.c_today.set_value(s.up_today, f"of {cap} today")
        self.c_total.set_value(s.up_total, "moved to 'uploaded'")
        self.c_fail.set_value(s.up_failed, "retry from the dialog")
        plan = s.up_plan
        stale = bool(plan) and (str(plan.get("folder", "")) != str(Path(self.folder.text().strip() or ".").expanduser().resolve())
                                or plan.get("privacy") != gs["upload_privacy"] or plan.get("made_for_kids") != gs["upload_kids"]
                                or plan.get("title_from_modified", False) != gs["upload_from_modified"]
                                or plan.get("description", "") != engine.clean_description(gs["upload_description"]))
        self.go_btn.setEnabled(bool(plan) and not stale and (s.up_waiting + s.up_failed) > 0 and s.client_ok)
        if not plan:
            self.status.setText("")
        elif stale:
            self.status.setText("The folder or settings changed since the last scan \u2014 scan again.")
        elif s.up_blocked:
            self.status.setText("YouTube said the channel reached its daily limit. Try again after "
                                + s.up_blocked.astimezone().strftime("%H:%M on %Y-%m-%d") + ".")
        elif not s.client_ok:
            self.status.setText("Add your Google credentials on the Setup page first.")
        else:
            self.status.setText(f"Plan {s.up_plan_id} \u00b7 scanned {fmt_ago(parse_iso(plan.get('created_at', '')))}")
        rows = s.up_rows
        self.table.setVisible(bool(rows))
        self.empty.setVisible(not rows)
        self.table.setRowCount(len(rows))
        colors = {"Waiting": "text", "Uploaded": "green", "Failed": "red", "Changed": "amber", "Missing": "faint"}
        for r, row in enumerate(rows):
            vals = [str(r + 1), row["date"] or "\u2014", row["title"], f"{row['size'] / 1e6:,.0f} MB", row["status"], row["note"]]
            for c, v in enumerate(vals):
                it = QTableWidgetItem(v)
                if c == 4:
                    it.setForeground(QBrush(T(colors.get(row["status"], "text"))))
                elif row["status"] in ("Uploaded", "Missing"):
                    it.setForeground(QBrush(T("faint")))
                self.table.setItem(r, c, it)

    def retheme(self) -> None:
        for b_ in self.findChildren(QPushButton):
            retheme_button(b_)


# =================================================================================================== main window
# --------------------------------------------------------------------------------------------------- toolkit
import photo_toolkit as tk                                              # noqa: E402  (remove_duplicates10.py)


class ToolkitJob(QThread):
    """Runs a scan or an apply step off the UI thread. fn(progress_callback) -> result."""
    progress = Signal(int, int, str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self.fn = fn

    def run(self) -> None:
        try:
            self.done.emit(self.fn(lambda d, t, n: self.progress.emit(d, t, n)))
        except Exception as exc:                                         # keep the app alive
            self.failed.emit(str(exc))


class ToolkitPage(Page):
    """Photo & video toolkit (remove_duplicates10.py): duplicates, "(2)" names, date renaming."""
    TASKS = [("dedupe", "Remove duplicate photos/videos"), ("rename", 'Fix "(2)" file names'),
             ("date", "Rename files by date"), ("adddate", "Add date to file names")]
    TYPES = [("images", "Images"), ("videos", "Videos"), ("both", "Images + videos"),
             ("png-jpg-krita", "PNG + JPG + Krita (.kra)"), ("krita", "Krita only (.kra)")]

    def __init__(self, win):
        super().__init__(win)
        self.job, self.result = None, None

        self.folder = QLineEdit()
        self.folder.setPlaceholderText("Choose a folder to scan ...")
        self.folder.textChanged.connect(self._invalidate)
        browse = button("Browse", "", "folder")
        browse.clicked.connect(self._browse)
        self.task = QComboBox()
        for key, text in self.TASKS:
            self.task.addItem(text, key)
        self.task.currentIndexChanged.connect(self._task_changed)
        self.recursive = QCheckBox("Include subfolders")
        self.recursive.stateChanged.connect(self._invalidate)
        self.action = QComboBox()
        self.action.addItem("Move to a 'duplicates' folder (safe)", "move")
        self.action.addItem("Delete permanently", "delete")
        self.dkind = QComboBox()                         # what the duplicate scan looks at
        for key, text in (("images", "Photos"), ("videos", "Videos"), ("both", "Photos + videos")):
            self.dkind.addItem(text, key)
        self.dkind.currentIndexChanged.connect(self._invalidate)
        self.ftype = QComboBox()
        for key, text in self.TYPES:
            self.ftype.addItem(text, key)
        self.ftype.currentIndexChanged.connect(self._invalidate)
        self.source = QComboBox()
        self.source.addItem("Date modified", "modified")
        self.source.addItem("Date created", "created")
        self.source.currentIndexChanged.connect(self._invalidate)
        self.desc = label("", "muted", wrap=True)

        g = QGridLayout()
        g.setHorizontalSpacing(16)
        g.setVerticalSpacing(10)
        g.setColumnStretch(1, 1)
        self._rows: dict = {}

        def add(r, key, text, widget):
            lab = label(text)
            lab.setMinimumWidth(110)
            g.addWidget(lab, r, 0)
            g.addWidget(widget, r, 1)
            self._rows[key] = (lab, widget)

        add(0, "folder", "Folder", self._wrap(self.folder, browse))
        add(1, "task", "Task", self.task)
        add(2, "dkind", "Scan for", self.dkind)
        add(3, "action", "Duplicates", self.action)
        add(4, "type", "Which files", self.ftype)
        add(5, "source", "Date to use", self.source)
        add(6, "rec", "", self.recursive)
        box = QVBoxLayout()
        box.setSpacing(12)
        box.addWidget(label("Photo & video toolkit", obj="h2"))
        box.addWidget(self.desc)
        box.addLayout(g)

        self.preview_btn = button("Preview", "", "refresh", "Scan and show what would change (nothing is changed)")
        self.preview_btn.clicked.connect(self.preview)
        self.apply_btn = button("Apply changes", "primary", "check")
        self.apply_btn.setEnabled(False)
        self.apply_btn.clicked.connect(self.apply)
        self.status = label("", "faint")
        self.bar = QProgressBar()
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(6)
        self.bar.hide()
        box.addLayout(hbox(self.preview_btn, self.apply_btn, self.status, None, spacing=10))
        box.addWidget(self.bar)

        self.out = QTextEdit()
        self.out.setObjectName("console")
        self.out.setReadOnly(True)
        self.out.setLineWrapMode(QTextEdit.NoWrap)
        self.out.setFont(mono_font(12))
        self.out.setPlaceholderText("Pick a folder and press Preview. Nothing changes until you press Apply.")

        lay = QVBoxLayout(self)
        lay.setContentsMargins(32, 24, 32, 24)
        lay.setSpacing(16)
        lay.addLayout(self.header("Toolkit", "Clean up photo and video folders: duplicates, names and dates"))
        lay.addWidget(card(box))
        lay.addWidget(self.out, 1)
        self._task_changed()

    @staticmethod
    def _wrap(*widgets) -> QWidget:
        w = QWidget()
        lay = hbox(*widgets, spacing=8)
        lay.setContentsMargins(0, 0, 0, 0)
        w.setLayout(lay)
        return w

    # ---- options
    def _key(self) -> str:
        return self.task.currentData()

    def _task_changed(self, *_a) -> None:
        k = self._key()
        text = {"dedupe": "Finds identical photos or videos by their content, whatever they are named. The oldest copy is kept.",
                "rename": 'Renames "0001 (2)" to "0001"; uses the next free number if that name is taken.',
                "date": 'Renames files to their date, e.g. "2026-12-10 18-37-09".',
                "adddate": 'Keeps the name and adds the date, e.g. "holiday (2025-01-24)".'}[k]
        self.desc.setText(text)
        show = {"dkind": k == "dedupe", "action": k == "dedupe", "type": k in ("date", "adddate"), "source": k in ("date", "adddate")}
        for key, vis in show.items():
            for w in self._rows[key]:
                w.setVisible(vis)
        self._invalidate()

    def _browse(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "Choose a folder", self.folder.text() or str(Path.home()))
        if d:
            self.folder.setText(d)

    def _invalidate(self, *_a) -> None:
        self.result = None
        self.apply_btn.setEnabled(False)

    def _busy(self, on: bool, text: str = "") -> None:
        for w in (self.preview_btn, self.task, self.folder, self.dkind):
            w.setEnabled(not on)
        self.apply_btn.setEnabled(not on and self.result is not None and self._count() > 0)
        self.bar.setVisible(on)
        if on:
            self.bar.setRange(0, 0)
        self.status.setText(text)

    def _progress(self, done: int, total: int, name: str) -> None:
        self.bar.setRange(0, max(total, 1))
        self.bar.setValue(done)
        self.status.setText(f"{done}/{total}  {tk.shorten(name, 40)}")

    def _folder(self) -> Optional[Path]:
        p = Path(self.folder.text().strip()).expanduser()
        if not p.is_dir():
            self.win.toast("warn", "Choose a folder first", "The folder does not exist.")
            return None
        return p

    def _count(self) -> int:
        r = self.result or {}
        if r.get("task") == "dedupe":
            return sum(len(d) for _o, d in r["groups"])
        return len(r.get("plan", []))

    def _start(self, fn, on_done, text: str) -> None:
        self._busy(True, text)
        self.job = ToolkitJob(fn, self)
        self.job.progress.connect(self._progress)
        self.job.done.connect(on_done)
        self.job.failed.connect(self._failed)
        self.job.start()

    def _failed(self, msg: str) -> None:
        self._busy(False)
        self.out.append(f"\nSomething went wrong: {msg}")
        self.win.toast("error", "Toolkit error", msg)

    # ---- preview (scan only)
    def preview(self) -> None:
        folder = self._folder()
        if not folder:
            return
        task, rec = self._key(), self.recursive.isChecked()
        kind, src, dkind = self.ftype.currentData(), self.source.currentData(), self.dkind.currentData()

        def scan(progress):
            if task == "dedupe":
                groups, scanned = tk.find_duplicates(folder, rec, progress, tk.EXTENSION_SETS[dkind])
                return {"task": task, "folder": folder, "groups": groups, "scanned": scanned, "notes": []}
            if task == "rename":
                plan, scanned = tk.plan_renames(folder, rec)
                return {"task": task, "folder": folder, "plan": plan, "scanned": scanned, "notes": []}
            if task == "date":
                plan, fallbacks, scanned = tk.plan_date_renames(folder, rec, kind, src)
                notes = [f"No creation date available for {fallbacks} file(s): modified date used for those."] if fallbacks else []
                return {"task": task, "folder": folder, "plan": plan, "scanned": scanned, "notes": notes}
            plan, scanned = tk.plan_add_date(folder, rec, kind, src)
            return {"task": task, "folder": folder, "plan": plan, "scanned": scanned, "notes": []}

        self.out.clear()
        self._start(scan, self._previewed, "Scanning ...")

    def _previewed(self, res: dict) -> None:
        self.result = res
        folder, n = res["folder"], self._count()
        lines = []
        if res["task"] == "dedupe":
            saved = sum(d.stat().st_size for _o, dupes in res["groups"] for d in dupes if d.exists())
            for orig, dupes in res["groups"]:
                lines.append(f"KEEP  {orig.relative_to(folder)}")
                lines += [f"  DUP {d.relative_to(folder)}" for d in dupes]
            summary = (f"Scanned {res['scanned']} file(s): {len(res['groups'])} duplicate group(s), "
                       f"{n} extra cop{'y' if n == 1 else 'ies'}, {tk.human_size(saved)} to free.")
        else:
            lines = [f"{o.relative_to(folder)}   ->   {nw.name}" for o, nw in res["plan"]]
            summary = f"Scanned {res['scanned']} file(s): {n} to rename."
        self.out.setPlainText("\n".join(res["notes"] + ([""] if res["notes"] else []) + lines + ["", summary]) if n
                              else summary + "\nNothing to do.")
        self._busy(False, summary)
        self.apply_btn.setEnabled(n > 0)

    # ---- apply
    def apply(self) -> None:
        res = self.result
        if not res or self._count() == 0:
            return
        n, task = self._count(), res["task"]
        delete = task == "dedupe" and self.action.currentData() == "delete"
        msg = (f"Permanently delete {n} duplicate file(s)? This cannot be undone." if delete else
               f"Move {n} duplicate file(s) to the 'duplicates' folder?" if task == "dedupe" else
               f"Rename {n} file(s)?")
        if QMessageBox.question(self, "Please confirm", msg) != QMessageBox.Yes:
            return
        folder, move = res["folder"], not delete

        def run(progress):
            done = failed = 0
            if task == "dedupe":
                items = [d for _o, dupes in res["groups"] for d in dupes]
                dest = folder / tk.DUPLICATES_DIR_NAME
                if move:
                    dest.mkdir(exist_ok=True)
                for i, d in enumerate(items, 1):
                    progress(i, len(items), d.name)
                    try:
                        if move:
                            tk.shutil.move(str(d), str(tk.unique_destination(dest, d.name)))
                        else:
                            d.unlink()
                        done += 1
                    except OSError:
                        failed += 1
            else:
                for i, (old, new) in enumerate(res["plan"], 1):
                    progress(i, len(res["plan"]), old.name)
                    try:
                        if new.exists():                                 # never overwrite
                            failed += 1
                            continue
                        old.rename(new)
                        done += 1
                    except OSError:
                        failed += 1
            return {"done": done, "failed": failed, "verb": ("Moved" if move else "Deleted") if task == "dedupe" else "Renamed"}

        self._start(run, self._applied, "Working ...")

    def _applied(self, r: dict) -> None:
        text = f"{r['verb']} {r['done']} file(s)" + (f", {r['failed']} skipped/failed" if r["failed"] else "") + "."
        self.result = None
        self._busy(False, text)
        self.out.append("\n" + text)
        self.win.toast("success" if not r["failed"] else "warn", "Toolkit finished", text)



class UpdateWidget(QFrame):
    """Sidebar updater: checks the latest GitHub release at start and on click. 'Up to date' when there is nothing
    new, otherwise a visible Update button. All logic lives in yt_chrono_updater.py; nothing here touches the engine."""
    checked = Signal(object, str)                       # (CheckResult | None, error message)
    installed = Signal(object, str)                     # (summary dict | None, error message)
    progressed = Signal(float)

    def __init__(self, window: "MainWindow"):
        super().__init__()
        self.win, self.result, self.busy = window, None, False
        self.ua = f"{APP_NAME.replace(' ', '-')}/{GUI_VERSION}"
        self.status = Pill("", "faint")
        self.status.hide()
        self.update_btn = button("", "primary", "download")
        self.update_btn.clicked.connect(self.install)
        self.update_btn.hide()
        self.check_btn = button("Check for updates", "ghost", "refresh", "Look for a newer release on GitHub")
        self.check_btn.clicked.connect(lambda: self.check(manual=True))
        self.bar = QProgressBar()
        self.bar.setRange(0, 1000)
        self.bar.setTextVisible(False)
        self.bar.setFixedHeight(5)
        self.bar.hide()
        lay = QVBoxLayout(self)
        lay.setContentsMargins(10, 0, 10, 0)
        lay.setSpacing(6)
        for w in (self.status, self.update_btn, self.bar, self.check_btn):
            lay.addWidget(w)
        self.checked.connect(self._on_checked)
        self.installed.connect(self._on_installed)
        self.progressed.connect(lambda v: self.bar.setValue(int(v * 1000)))

    def current(self) -> str:
        # Releases are tagged with the engine version (v1.4), so that is what gets compared. (It used to compare the
        # GUI version, 2.0.0, against v1.x tags, which made every release look older than the installed program.)
        return updater.installed_version(HERE, str(engine.__version__))

    # ---- check
    def check(self, manual: bool = False) -> None:
        if self.busy:
            return
        self.busy, self._manual = True, manual
        self.check_btn.setEnabled(False)
        self.check_btn.setText("Checking\u2026")
        cur = self.current()

        def work() -> None:
            try:
                self.checked.emit(updater.check_for_update(cur, self.ua), "")
            except Exception as e:                                    # offline etc.: never crash the app
                self.checked.emit(None, str(e) if isinstance(e, updater.UpdateError) else "Update check failed.")
        threading.Thread(target=work, daemon=True).start()

    def _on_checked(self, res, err: str) -> None:
        self.busy = False
        self.check_btn.setEnabled(True)
        self.check_btn.setText("Check for updates")
        self.update_btn.hide()
        if res is None:
            if self._manual:                                           # a silent start-up check stays silent
                self.status.set("Couldn't check", "amber")
                self.status.show()
                self.win.toast("warn", "Update check failed", err)
            else:
                self.status.hide()
            return
        self.result = res
        if res.state == "available":
            self.status.set(f"Update available \u00b7 v{res.latest.version}", "accent2")
            self.status.show()
            self.update_btn.setText(f"Update to v{res.latest.version}")
            self.update_btn.show()
        else:
            self.status.set("Up to date" if res.state == "up_to_date" else "No release published yet", "green")
            self.status.show()

    # ---- install
    def install(self) -> None:
        res = self.result
        if self.busy or not res or res.state != "available":
            return
        if self.win.job and self.win.job.isRunning():
            self.win.toast("warn", "A command is running", "Wait for it to finish, then update.")
            return
        if FROZEN and sys.platform == "darwin":             # the Mac app is not swapped in place: open the release page
            open_url(res.latest.page)
            return
        notes = (res.latest.notes or "").strip()
        msg = (f"Update from v{res.current} to v{res.latest.version}?\n\nYour settings, data and sign-in files are kept. "
               + ("The program is replaced by the new version and restarts." if FROZEN else "Replaced files are backed up first."))
        if notes:
            msg += "\n\nWhat's new:\n" + notes[:700] + ("\u2026" if len(notes) > 700 else "")
        if QMessageBox.question(self.win, "Update", msg) != QMessageBox.Yes:
            return
        self.busy = True
        self.update_btn.setEnabled(False)
        self.check_btn.setEnabled(False)
        self.update_btn.setText("Updating\u2026")
        self.bar.setValue(0)
        self.bar.show()
        rel = res.latest

        def work() -> None:
            try:
                out = updater.apply_update(HERE, rel, self.ua, progress=self.progressed.emit, frozen=FROZEN,
                                           exe_path=Path(sys.executable) if FROZEN else None)
                self.installed.emit(out, "")
            except Exception as e:
                self.installed.emit(None, str(e) if isinstance(e, updater.UpdateError) else "Update failed. Nothing was changed.")
        threading.Thread(target=work, daemon=True).start()

    def _on_installed(self, out, err: str) -> None:
        self.busy = False
        self.bar.hide()
        self.check_btn.setEnabled(True)
        if out is None:
            self.update_btn.setEnabled(True)
            self.update_btn.setText(f"Update to v{self.result.latest.version}")
            self.win.toast("error", "Update failed", err, "Open release page", lambda: open_url(self.result.latest.page))
            return
        self.status.set(f"Updated to v{out['version']}", "green")
        self.update_btn.setEnabled(True)
        self.update_btn.setText("Restart now")
        self.update_btn.clicked.disconnect()
        self.update_btn.clicked.connect(self.restart)
        self.win.toast("success", "Update installed", "Restart to start using the new version.")

    def restart(self) -> None:
        updater.restart_app()
        QApplication.instance().quit()


class MainWindow(QMainWindow):
    PAGES = [("dashboard", "Dashboard", "dashboard"), ("playlist", "Playlist", "playlist"), ("upload", "Upload", "upload"),
             ("review", "Review", "review"),
             ("coverage", "Coverage", "heatmap"), ("onthisday", "On this day", "calendar"),
             ("reports", "Reports", "report"), ("console", "Console", "console"),
             ("toolkit", "Toolkit", "folder"), ("setup", "Setup", "setup"), ("settings", "Settings", "settings")]
    GROUPS = {"dashboard": "ARCHIVE", "coverage": "EXPLORE", "reports": "ACTIVITY", "toolkit": "SYSTEM"}

    def __init__(self, gs: GuiSettings):
        super().__init__()
        self.gs, self.job, self.snap = gs, None, None
        self.tour = None
        self.run_ctx: dict = {}
        T.configure(gs["theme"], **{k: gs[k] for k in COLOR_DEFAULTS})
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1320, 860)
        self.setMinimumSize(1100, 740)
        self.setAcceptDrops(True)
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        self.pages: dict = {}
        self.nav: dict = {}
        self.stack = QStackedWidget()

        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(260)
        sl = QVBoxLayout(side)
        sl.setContentsMargins(6, 18, 6, 12)
        sl.setSpacing(2)
        logo = QLabel()
        logo.setPixmap(app_icon().pixmap(40, 40))
        title = label("Chrono Archive", obj="h2")
        sl.addLayout(hbox(10, logo, title, None, spacing=10, margins=(10, 0, 0, 0)))
        sl.addSpacing(16)
        self.grp = QButtonGroup(self)
        nav_box = QWidget()
        nav_box.setObjectName("navbox")
        nl = QVBoxLayout(nav_box)
        nl.setContentsMargins(0, 0, 0, 0)
        nl.setSpacing(3)
        for key, text, icon in self.PAGES:
            b = NavButton(icon, text)
            b.clicked.connect(lambda _c=False, k=key: self.goto(k))
            self.grp.addButton(b)
            self.nav[key] = b
            if key in self.GROUPS:
                heading = label(self.GROUPS[key], "section")
                heading.setContentsMargins(26, 10, 0, 2)
                nl.addWidget(heading)
            nl.addWidget(b)
        nl.addSpacing(10)
        nl.addWidget(CreditsCard())                        # "Built by @quonkies", right under the buttons
        nl.addStretch()
        nav_area = QScrollArea()
        nav_area.setObjectName("navscroll")
        nav_area.setWidgetResizable(True)
        nav_area.setFrameShape(QFrame.NoFrame)
        nav_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        nav_area.setWidget(nav_box)
        sl.addWidget(nav_area, 1)
        self.job_pill = Pill("Idle", "faint")
        self.theme_btn = button("", "ghost", "sun", "Toggle dark / light  (Ctrl+T)")
        self.theme_btn.clicked.connect(lambda: self.set_theme("light" if T.name == "dark" else "dark"))
        sl.addLayout(hbox(10, self.job_pill, None, self.theme_btn, spacing=6))
        eng_v = ".".join(str(engine.__version__).split(".")[:2])          # 1.1.0 -> 1.1
        gui_v = ".".join(str(GUI_VERSION).split(".")[:2])          # 2.5.0 -> 2.5
        ver = label(f"GUI v{gui_v}  \u00b7  engine v{eng_v}", "faint")
        ver.setFont(ui_font(12))
        sl.addWidget(ver, 0, Qt.AlignHCenter)
        self.updater = UpdateWidget(self)
        sl.addWidget(self.updater)

        for cls, key in ((DashboardPage, "dashboard"), (PlaylistPage, "playlist"), (ReviewPage, "review"),
                         (ConsolePage, "console"), (ReportsPage, "reports"), (UploadPage, "upload"), (ToolkitPage, "toolkit"), (OnThisDayPage, "onthisday"), (CoveragePage, "coverage"), (SetupPage, "setup"), (SettingsPage, "settings")):
            pg = cls(self)
            self.pages[key] = pg
            self.stack.addWidget(pg)
        lay = QHBoxLayout(root)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(side)
        lay.addWidget(self.stack, 1)

        self.toast_w = Toast(root)
        self.confetti = Confetti(root)
        for i, (key, _t, _i) in enumerate(self.PAGES[:9], 1):            # Ctrl+1..9 follow the sidebar order
            QShortcut(QKeySequence(f"Ctrl+{i}"), self, activated=lambda k=key: self.goto(k))
        QShortcut(QKeySequence("F5"), self, activated=self.refresh)
        QShortcut(QKeySequence("Ctrl+R"), self, activated=self.start_sync)
        QShortcut(QKeySequence("Ctrl+T"), self, activated=lambda: self.set_theme("light" if T.name == "dark" else "dark"))
        QShortcut(QKeySequence("Ctrl+F"), self, activated=lambda: (self.goto("playlist"), self.pages["playlist"].focus_search()))
        self.apply_theme()
        self.refresh()
        self.goto("dashboard", animate=False)
        QTimer.singleShot(300, self._first_run)
        QTimer.singleShot(1500, self.updater.check)              # look for a new release at every start (silent)

    # ---- first-run tour
    def _first_run(self) -> None:
        """Opens the guided setup by itself whenever the program is not set up yet (fresh install, or credentials
        missing). Only someone who pressed Skip is left alone, and the Dashboard still points at Setup."""
        try:
            s = self.snap
            if s is None:
                return
            if s.client_ok and s.token_read:                   # already set up (e.g. copied settings): no tour
                if not self.gs["onboarded"]:
                    self.gs["onboarded"] = True
                    self.gs.save()
                return
            if self.gs["onboarded"] and self.gs["setup_skipped"]:
                return
            self.open_tour(4 if s.client_ok else 0)
        except Exception:                                       # never leave the person with a blank "nothing happens"
            log_exception(*sys.exc_info())
            self.goto("setup")

    def open_tour(self, start: int = 0) -> None:
        if self.tour is not None:
            return
        try:
            self.tour = Tour(self, start)
        except Exception:
            log_exception(*sys.exc_info())
            for w in self.findChildren(Tour):
                w.hide()
                w.deleteLater()
            self.tour = None
            self.goto("setup")
            self.toast("error", "The guided setup could not open", "Use the Setup page instead. Details: " + str(error_log_path()), ms=12000)

    # ---- theming / navigation / notifications
    def apply_theme(self) -> None:
        QApplication.instance().setStyleSheet(build_qss())
        self.theme_btn.setIcon(make_icon("sun" if T.name == "dark" else "moon", T.c["muted"], 18))
        for b in self.findChildren(QPushButton):
            retheme_button(b)
        for pg in self.pages.values():
            pg.retheme()
        for w in self.findChildren(QWidget):
            w.update()

    def set_theme(self, name: str) -> None:
        T.configure(name, **{k: self.gs[k] for k in COLOR_DEFAULTS})
        self.gs["theme"] = name
        self.gs.save()
        self.pages["settings"].load_from(self.gs)
        self.apply_theme()

    def set_colors(self) -> None:
        """Live-apply the hue / intensity sliders from Settings."""
        T.configure(**{k: self.gs[k] for k in COLOR_DEFAULTS})
        self.gs.save()
        self.apply_theme()

    def goto(self, key: str, arg: str = "", animate: bool = True) -> None:
        page = self.pages[key]
        if key == "playlist" and arg:
            page.set_action_filter(arg)
        self.nav[key].setChecked(True)
        if self.stack.currentWidget() is page:
            return
        self.stack.setCurrentWidget(page)
        if animate:
            fx = QGraphicsOpacityEffect(page)
            page.setGraphicsEffect(fx)
            anim = QPropertyAnimation(fx, b"opacity", page)
            anim.setDuration(220)
            anim.setStartValue(0.0)
            anim.setEndValue(1.0)
            anim.finished.connect(lambda: page.setGraphicsEffect(None))
            anim.start(QPropertyAnimation.DeleteWhenStopped)

    def toast(self, kind: str, title: str, message: str = "", action_text: str = "", action=None, ms: int = 7000) -> None:
        self.toast_w.popup(kind, title, message, action_text, action, ms)

    def resizeEvent(self, e) -> None:
        super().resizeEvent(e)
        self.toast_w.place()
        if self.tour is not None:
            self.tour.setGeometry(self.rect())

    def refresh(self) -> None:
        self.snap = Snapshot(self.gs)
        for pg in self.pages.values():
            pg.refresh(self.snap)
        s = self.snap
        self.nav["review"].set_badge(s.n_review, "red")
        self.nav["playlist"].set_badge(s.waiting, "amber")
        self.nav["setup"].set_badge(0 if s.client_ok else 1, "red")
        self.nav["upload"].set_badge(s.up_waiting, "amber")
        if self.tour is not None:
            self.tour.sync(s)

    def settings_changed(self) -> None:
        self.refresh()

    # ---- file import / drag & drop
    def import_client_secret(self, src: Path) -> bool:
        try:
            text = src.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            QMessageBox.warning(self, "Could not read that file", f"{src.name}\n\n{exc}")
            return False
        return self.import_client_secret_text(text, src.name)

    def import_client_secret_text(self, text: str, origin: str = "clipboard") -> bool:
        """Checks the downloaded credentials, stores them in the credentials folder and tells the person what happened.
        Every failure is shown; nothing here can fail silently any more."""
        info = engine.inspect_client_secret(text)
        if not info.ok:
            QMessageBox.warning(self, "That is not the right file", f"{origin}\n\n{info.problem}")
            return False
        dest = self.snap.st.client_secret if self.snap else self.gs.engine_settings().client_secret
        if dest.exists():
            try:
                same = dest.read_text(encoding="utf-8-sig").strip() == text.strip()
            except OSError:
                same = False
            if not same and QMessageBox.question(self, "Replace credentials", "Credentials are already installed. Replace them with "
                                                 "this file?\n(You will have to sign in again.)") != QMessageBox.Yes:
                return False
        try:
            engine.install_client_secret(text, dest)
        except (OSError, engine.SetupError) as exc:
            QMessageBox.critical(self, "Could not save the credentials",
                                 f"The file is fine, but it could not be saved to:\n{dest.parent}\n\n{exc}\n\n"
                                 "Pick another credentials folder in Settings, or copy the file there yourself.")
            return False
        self.refresh()
        where = f"Project {info.project}. " if info.project else ""
        self.toast("success", "Credentials imported", where + "Next: sign in with Google.", "Go to Setup", lambda: self.goto("setup"))
        return True

    def paste_client_secret(self) -> None:
        text = QGuiApplication.clipboard().text()
        if not text.strip():
            self.toast("info", "The clipboard is empty", "Open the downloaded client_secret file, copy all of its text, then try again.")
            return
        self.import_client_secret_text(text, "text from the clipboard")

    def dragEnterEvent(self, e) -> None:
        if e.mimeData().hasUrls() and any(u.toLocalFile().lower().endswith(".json") for u in e.mimeData().urls()):
            e.acceptProposedAction()

    def dropEvent(self, e) -> None:
        for u in e.mimeData().urls():
            if u.toLocalFile().lower().endswith(".json"):
                self.import_client_secret(Path(u.toLocalFile()))
                break

    # ---- running engine commands
    def _common(self) -> list:
        a = ["--data-dir", str(self.gs["data_dir"]), "--secrets-dir", str(self.gs["secrets_dir"]), "--delimiter", self.gs["delimiter"]]
        return a + (["--verbose"] if self.gs["verbose"] else [])

    def _scan_args(self) -> list:
        g = self.gs
        a = ["--playlist-title", g["playlist_title"], "--playlist-privacy", g["playlist_privacy"], "--title-sort", g["title_sort"],
             "--daily-quota", str(g["daily_quota"])]
        if set(g["only_privacy"]) != {"private", "unlisted", "public"}:
            a += ["--only-privacy", ",".join(g["only_privacy"])]
        if g["remove_duplicates"]:
            a.append("--remove-duplicates")
        if g["use_playlist"]:
            a += ["--use-playlist", g["use_playlist"]]
        return a

    def _browser(self) -> list:
        return [] if self.gs["open_browser"] else ["--no-browser"]

    # ---- opt-in auto-resume: wait for the daily reset, then run the SAME approved command again --------------------
    resume_ctx = None                  # what was approved (only set when the person ticked "Keep going ...")
    _resume_timer = None
    _resume_deadline = 0.0
    _resume_reason = ""
    _resume_ticks = 0

    def resume_waiting(self) -> bool:
        return self.resume_ctx is not None and self._resume_timer is not None and self._resume_timer.isActive()

    def _plan_id_on_disk(self, kind: str) -> str:
        """The plan ID in the plan file right now ('' if unreadable, which counts as 'changed')."""
        try:
            st = self.snap.st
            return (engine.read_json(st.plan if kind == "apply" else st.upload_plan) or {}).get("plan_id", "")
        except Exception:
            return ""

    def _consider_resume(self, kind: str) -> None:
        """Called when a job has finished: decide (engine.resume_decision) whether to wait and carry on."""
        ctx, s = self.resume_ctx, self.snap
        if not ctx or ctx["kind"] != kind or not s:
            return
        runs = s.runs if kind == "apply" else s.up_runs
        t0 = self.run_ctx["t0"]
        run = next((r for r in reversed(runs) if (parse_iso(r.get("started", "")) or t0) >= t0 - dt.timedelta(seconds=3)), None)
        try:
            state = engine.load_upload_state(s.st.upload_state) if kind == "upload" else None
            ok, wait, why = engine.resume_decision(kind, (run or {}).get("stop_reason", ""), ctx["approve"],
                                                   self._plan_id_on_disk(kind), dt.datetime.now(dt.timezone.utc), state)
        except Exception:
            ok, wait, why = False, 0, ""
        if not ok:
            self.resume_ctx = None
            return
        if kind == "upload" and "--limit" in ctx["argv"]:     # "videos per run" covers the resumed part too
            i = ctx["argv"].index("--limit") + 1
            left = int(ctx["argv"][i]) - (run or {}).get("uploaded", 0) - (run or {}).get("failed", 0)
            if left <= 0:
                self.resume_ctx = None
                return
            ctx["argv"][i], ctx["limit"] = str(left), left
        self._resume_reason, self._resume_deadline, self._resume_ticks = (run or {}).get("stop_reason", ""), time.monotonic() + wait, 0
        if self._resume_timer is None:
            self._resume_timer = QTimer(self)
            self._resume_timer.timeout.connect(self._resume_tick)
        con = self.pages["console"]
        con.stop_btn.show()
        con.stop_btn.setEnabled(True)
        con.stop_btn.setText("Cancel waiting")
        con.sub.setText(f"Waiting for {why}. Keep this window open: it continues by itself with the same approved plan. "
                        "Stop cancels.")
        self._resume_timer.start(1000)
        self._resume_tick()

    def _resume_tick(self) -> None:
        ctx, con = self.resume_ctx, self.pages["console"]
        if ctx is None:                                     # another job was started meanwhile: the opt-in is gone
            self._resume_timer.stop()
            return
        self._resume_ticks += 1
        if self._resume_ticks % 15 == 0 and self._plan_id_on_disk(ctx["kind"]).lower() != ctx["approve"].lower():
            self._cancel_resume("The plan changed since you approved it.")
            return
        left = int(self._resume_deadline - time.monotonic())
        if left > 0:
            con.pill.set(f"Resuming in {left // 3600}:{left % 3600 // 60:02d}:{left % 60:02d}", "amber")
            self.job_pill.set("Waiting", "amber")
            return
        self._resume_timer.stop()
        if self.job and self.job.isRunning():
            self._cancel_resume("Another job is running.")
            return
        try:                                                 # the decision is taken again: still the same plan?
            state = engine.load_upload_state(self.snap.st.upload_state) if ctx["kind"] == "upload" else None
            ok = engine.resume_decision(ctx["kind"], self._resume_reason, ctx["approve"], self._plan_id_on_disk(ctx["kind"]),
                                        dt.datetime.now(dt.timezone.utc), state)[0]
        except Exception:
            ok = False
        if not ok:
            self._cancel_resume("The plan changed since you approved it.")
            return
        self.start_job(ctx["kind"], ctx["text"].replace(" (resumed)", "") + " (resumed)", ctx["argv"], ctx["determinate"],
                       ctx["limit"], show_console=False, resume=True)

    def _cancel_resume(self, why: str = "") -> None:
        was = self.resume_ctx is not None
        self.resume_ctx = None
        if self._resume_timer is not None:
            self._resume_timer.stop()
        if was and why:
            self.pages["console"].finish("Stopped", "muted")
            self.job_pill.set("Idle", "faint")
            self.toast("info", "Auto-resume cancelled", why + " Nothing more will run by itself.")

    def busy(self) -> bool:
        if self.job and self.job.isRunning():
            self.toast("warn", "Something is already running", self.job.label_text, "Show", lambda: self.goto("console"), ms=4000)
            return True
        return False

    def start_job(self, kind: str, text: str, argv: list, determinate: bool = False, limit: int = 0,
                  show_console: bool = True, resume: bool = False) -> None:
        if self.busy():
            return
        # Opt-in auto-resume: remember exactly what was approved (the same command, the same --approve ID). Any job
        # started without the opt-in clears it.
        self.resume_ctx = (dict(kind=kind, text=text, argv=list(argv), determinate=determinate, limit=limit,
                                approve=argv[argv.index("--approve") + 1])
                           if resume and "--approve" in argv else None)
        self.run_ctx = dict(kind=kind, total=0, done=0, limit=limit, failed=0, added=0, moved=0, t0=dt.datetime.now(dt.timezone.utc),
                            stopping=False, units0=self.snap.quota_used if self.snap else 0)
        con = self.pages["console"]
        con.begin(text, determinate)
        self.job_pill.set(text.split(" \u00b7 ")[0], "accent2", pulse=True)
        self.job = Job(kind, text, argv, self)
        self.job.line.connect(self.on_line)
        self.job.finished_code.connect(self.on_done)
        self.job.start()
        if show_console:
            self.goto("console")

    def start_doctor(self) -> None:
        self.start_job("doctor", "Health check", ["doctor"] + self._common())

    def start_auth(self, write: bool, show_console: bool = True) -> None:
        self.start_job("auth", "Sign in \u00b7 " + ("write access" if write else "read-only"),
                       ["auth"] + (["--write"] if write else []) + self._common() + self._browser(), show_console=show_console)

    def start_sync(self) -> None:
        if self.snap and not self.snap.client_ok:
            self.toast("warn", "Add your Google credentials first", "Drop client_secret.json on this window.", "Open Setup", lambda: self.goto("setup"))
            self.goto("setup")
            return
        self.start_job("sync", "Sync \u00b7 dry run", ["sync"] + self._common() + self._scan_args() + self._browser())

    def start_verify(self) -> None:
        self.start_job("verify", "Verify playlist", ["verify"] + self._common() + self._browser())

    def start_apply(self, prefer_test: Optional[bool] = None) -> None:
        s = self.snap
        if self.busy():
            return
        if not s or not s.plan:
            self.toast("warn", "Run a Sync first", "The plan comes from a dry run.")
            return
        if not s.waiting:
            self.toast("info", "Nothing to apply", "The playlist already matches the plan.")
            return
        first = not any(r.get("inserted", 0) + r.get("moved", 0) for r in s.runs)
        dlg = ApplyDialog(s, self, first if prefer_test is None else prefer_test)
        if dlg.exec() != QDialog.Accepted:
            return
        o = dlg.options()
        argv = ["apply", "--approve", s.plan_id, "--write-delay", str(self.gs["write_delay"])] + self._common() + self._browser()
        if o["limit"]:
            argv += ["--limit", str(o["limit"])]
        if o["max_units"]:
            argv += ["--max-units", str(o["max_units"])]
        if o["retry"]:
            argv.append("--retry-failed")
        if self.gs["use_playlist"]:
            argv += ["--use-playlist", self.gs["use_playlist"]]
        self.start_job("apply", "Apply \u00b7 " + (f"{o['limit']} operations" if o["limit"] else "full plan"), argv, True, o["limit"],
                       resume=o["resume"])

    def start_upload_scan(self) -> None:
        g = self.gs
        folder = str(g["upload_folder"]).strip()
        if not folder or not Path(folder).expanduser().is_dir():
            self.toast("warn", "Choose the folder with your videos", "Use Browse on the Upload page.")
            return
        argv = ["upload-scan", "--folder", folder, "--privacy", g["upload_privacy"], "--made-for-kids", g["upload_kids"],
                f"--description={g['upload_description']}", "--daily-limit", str(g["upload_daily"])] + self._common()
        if g["upload_from_modified"]:
            argv.append("--title-from-modified")
        self.start_job("upload-scan", "Upload \u00b7 scan folder", argv, show_console=False)

    def start_upload(self) -> None:
        s = self.snap
        if self.busy():
            return
        if not s.client_ok:
            self.toast("warn", "Add your Google credentials first", "Drop client_secret.json on this window.", "Open Setup", lambda: self.goto("setup"))
            return
        if not s.up_plan_id or (s.up_waiting + s.up_failed) == 0:
            self.toast("info", "Nothing to upload", "Scan a folder first; the list comes from that dry run.")
            return
        first = not any(r.get("uploaded", 0) for r in s.up_runs)
        dlg = UploadDialog(s, self, first)
        if dlg.exec() != QDialog.Accepted:
            return
        o, g = dlg.options(), self.gs
        argv = ["upload", "--approve", s.up_plan_id, "--daily-limit", str(g["upload_daily"]),
                "--max-mbps", str(g["upload_mbps"])] + self._common() + self._browser()
        if o["limit"]:
            argv += ["--limit", str(o["limit"])]
        if o["retry"]:
            argv.append("--retry-failed")
        if o["same_titles"]:
            argv.append("--allow-existing-titles")
        self.start_job("upload", "Upload \u00b7 " + ("1 test video" if o["limit"] == 1 else f"up to {o['limit']} videos"), argv, True, o["limit"],
                       resume=o["resume"])

    def stop_job(self) -> None:
        if self.resume_waiting():
            self._cancel_resume("You pressed Stop.")
            return
        if self.job and self.job.isRunning():
            self.run_ctx["stopping"] = True
            self.job.request_stop()
            con = self.pages["console"]
            con.stop_btn.setEnabled(False)
            con.stop_btn.setText("Stopping\u2026")
            con.sub.setText("Finishing the current step, then stopping safely. Progress is saved.")

    _RE_STEP = re.compile(r"^\[(\d+)\]\s+(added|moved|removed)")
    _RE_PLAN = re.compile(r"to add:\s*(\d+)\s+to move:\s*(\d+)(?:\s+duplicates to remove:\s*(\d+))?")
    _RE_URL = re.compile(r"(https://accounts\.google\.com/\S+)")
    _RE_UPLOADED = re.compile(r"^\[(\d+)\]\s+uploaded\s")
    _RE_UP_PLAN = re.compile(r"to upload:\s*(\d+)\s+daily cap:\s*(\d+)\s+already used today:\s*(\d+)")

    def on_line(self, line: str) -> None:
        con, ctx = self.pages["console"], self.run_ctx
        con.add_line(line)
        m = self._RE_STEP.match(line)
        if m:
            ctx["done"] = int(m.group(1))
            ctx["added" if m.group(2) == "added" else "moved"] += 1 if m.group(2) != "removed" else 0
            con.set_counts(added=ctx["added"], moved=ctx["moved"], units=engine.QUOTA_COST["playlistItems.insert"] * ctx["done"])
            con.set_progress(ctx["done"], ctx["total"])
        m = self._RE_PLAN.search(line)
        if m:
            total = sum(int(x or 0) for x in m.groups())
            ctx["total"] = min(total, ctx["limit"]) if ctx["limit"] else total
            con.set_progress(0, ctx["total"])
        m = self._RE_UP_PLAN.search(line)
        if m:
            n, cap, used = (int(x) for x in m.groups())
            ctx["used0"] = used
            ctx["total"] = min(n, max(0, cap - used), ctx["limit"] or n)
            con.set_progress(0, ctx["total"])
            con.set_counts(moved=ctx["total"], units=used)
        if self._RE_UPLOADED.match(line):
            ctx["done"] += 1
            ctx["added"] += 1
            con.set_counts(added=ctx["added"], units=ctx.get("used0", 0) + ctx["done"] + ctx["failed"])
            con.set_progress(ctx["done"], ctx["total"])
        if "FAILED " in line and line.lstrip().startswith("FAILED"):
            ctx["failed"] += 1
            con.set_counts(failed=ctx["failed"])
        m = self._RE_URL.search(line)
        if m:
            con.show_signin(m.group(1))
        self.statusTip = line

    def on_done(self, code: int) -> None:
        job, ctx, con = self.job, self.run_ctx, self.pages["console"]
        self.refresh()
        s, kind = self.snap, ctx.get("kind")
        self.job_pill.set("Idle", "faint")
        stopped = ctx.get("stopping")
        if kind in ("apply", "upload", "sync") and not self.isActiveWindow():
            QApplication.alert(self, 0)                         # taskbar button flashes until the person comes back
        if stopped:
            self.resume_ctx = None                              # Stop always cancels the auto-resume
            con.finish("Stopped", "muted")
            self.toast("info", "Stopped safely", "Progress is saved. Run it again to continue where it stopped.")
            return
        ok_codes = {engine.EXIT_OK}
        if kind == "sync":
            if code == engine.EXIT_OK:
                con.finish("Done", "green")
                self.toast("success", "Dry run complete", f"{s.to_add} to add \u00b7 {s.to_move} to move \u00b7 {s.n_review} need review. Nothing was changed on YouTube.",
                           "Review plan", lambda: self.goto("playlist", "add" if s.to_add else ""))
            else:
                self._failed(code, con)
        elif kind == "apply":
            run = next((r for r in reversed(s.runs) if (parse_iso(r.get("started", "")) or ctx["t0"]) >= ctx["t0"] - dt.timedelta(seconds=3)), None)
            if run:
                text, key = STOP_TEXT.get(run.get("stop_reason", ""), ("Finished", "muted"))
                con.finish(text, key)
                con.set_counts(added=run.get("inserted", 0), moved=run.get("moved", 0), failed=run.get("failed", 0), units=run.get("units_used", 0))
                done = run.get("inserted", 0) + run.get("moved", 0)
                if run.get("stop_reason") == "complete" and s.fresh_verification and not s.waiting:
                    self.toast("success", "Playlist is up to date", f"{done} change{'s' if done != 1 else ''} applied and verified.", "Open playlist",
                               lambda: open_url(f"https://www.youtube.com/playlist?list={s.playlist_id}"), ms=9000)
                    if self.gs["confetti"] and done:
                        self.confetti.burst()
                elif run.get("stop_reason") in ("quota", "limit", "max_units"):
                    self.toast("warn" if run["stop_reason"] == "quota" else "info", text,
                               f"{done} done, {s.waiting} still waiting. " + ("Resume after the quota reset." if run["stop_reason"] == "quota" else "Apply again to continue."))
                else:
                    self.toast("error", text, run.get("stop_reason", ""), "See console", lambda: self.goto("console"))
            else:
                self._failed(code, con)
        elif kind == "upload-scan":
            if code == engine.EXIT_OK:
                con.finish("Done", "green")
                self.toast("success", "Folder scanned", f"{s.up_waiting} video(s) ready to upload. Nothing was sent to YouTube.",
                           "Review", lambda: self.goto("upload"))
            else:
                self._failed(code, con)
        elif kind == "upload":
            run = next((r for r in reversed(s.up_runs) if (parse_iso(r.get("started", "")) or ctx["t0"]) >= ctx["t0"] - dt.timedelta(seconds=3)), None)
            if run:
                text, key = STOP_TEXT.get(run.get("stop_reason", ""), ("Finished", "muted"))
                con.finish(text, key)
                con.set_counts(added=run.get("uploaded", 0), failed=run.get("failed", 0), moved=ctx["total"], units=s.up_today)
                n, why = run.get("uploaded", 0), run.get("stop_reason", "")
                if why == "complete" and not s.up_failed:
                    self.toast("success", "All videos uploaded", f"{n} uploaded. Originals are in the 'uploaded' folder. "
                               "Run a Sync to place them in the archive playlist.", "Sync", self.start_sync, ms=12000)
                    if self.gs["confetti"] and n:
                        self.confetti.burst()
                elif why in ("daily_limit", "channel_limit", "quota", "limit"):
                    self.toast("info" if why == "limit" else "warn", text, f"{n} uploaded, {s.up_waiting} still waiting. "
                               + ("Run it again to continue." if why == "limit" else "Resume after the daily reset (the same Approve button)."))
                else:
                    self.toast("error" if why == "failures" else "warn", text, f"{n} uploaded, {run.get('failed', 0)} failed.", "See console", lambda: self.goto("console"))
            elif s.up_blocked:
                con.finish("Blocked until tomorrow", "amber")
                self.toast("warn", "YouTube's channel limit is still active", "Try again after " + s.up_blocked.astimezone().strftime("%H:%M on %Y-%m-%d") + ".")
            else:
                self._failed(code, con)
        elif kind == "verify":
            v = s.ver or {}
            if code == engine.EXIT_OK:
                con.finish("Verified", "green")
                self.toast("success", "Playlist matches the plan", f"{v.get('actual_count', 0)} of {v.get('expected_count', 0)} videos, in order.")
            else:
                con.finish("Differences", "amber")
                self.toast("warn", "Playlist differs from the plan", "Run a Sync to see exactly what is out of place.", "Sync", self.start_sync)
        else:
            if code in ok_codes:
                con.finish("Done", "green")
                if kind == "auth":
                    self.toast("success", "Signed in", "Credentials saved in the secrets folder.")
            else:
                self._failed(code, con)
        self.pages["setup"].refresh(s)
        if kind in ("apply", "upload"):
            self._consider_resume(kind)

    def _failed(self, code: int, con) -> None:
        if code == engine.EXIT_INCOMPLETE:
            con.finish("Incomplete", "amber")
            self.toast("warn", "Stopped before finishing", "Quota or a limit was reached. Progress is saved.", "See console", lambda: self.goto("console"))
        else:
            con.finish("Needs attention" if code == engine.EXIT_SETUP else "Failed", "red")
            self.toast("error", "Setup needed" if code == engine.EXIT_SETUP else "Something went wrong",
                       "Read the message in the console; nothing further was changed.", "See console", lambda: self.goto("console"))

    def closeEvent(self, e) -> None:
        self._cancel_resume()                                   # closing the app cancels a pending auto-resume
        if self.job and self.job.isRunning():
            if QMessageBox.question(self, "Quit while running?", "A command is still running. Stop it safely and quit?") != QMessageBox.Yes:
                e.ignore()
                return
            self.job.request_stop()
            self.job.wait(15000)
        e.accept()


def _selftest_first_run() -> str:
    """Builds the real main window on an empty temporary folder, checks that the guided setup opens by itself, imports a
    sample client_secret.json the way a person would, and checks that the program then sees it. Nothing touches the
    network or the real settings."""
    import tempfile
    sample = json.dumps({"installed": {"client_id": "x.apps.googleusercontent.com", "project_id": "selftest",
                                       "client_secret": "x", "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                                       "token_uri": "https://oauth2.googleapis.com/token", "redirect_uris": ["http://localhost"]}})
    CreditsCard._download = lambda self: None               # no avatar download
    UpdateWidget.check = lambda self, *a, **k: None         # no update check
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        gs = GuiSettings(tmp / "settings.json")
        gs.update(data_dir=str(tmp / "data"), secrets_dir=str(tmp / "secrets"), onboarded=False, setup_skipped=False)
        win = MainWindow(gs)
        win.show()
        QApplication.processEvents()
        win._first_run()                                    # what the program does 0.3 s after it starts
        if win.tour is None:
            raise RuntimeError("the guided setup did not open on a fresh install")
        if not win.import_client_secret_text(sample, "self-test"):
            raise RuntimeError("client_secret import was refused")
        if not (tmp / "secrets" / "client_secret.json").is_file() or not win.snap.client_ok:
            raise RuntimeError("client_secret was imported but not found afterwards")
        win.tour.finish(True)
        win.job = None
        win.hide()
        win.deleteLater()
        QApplication.processEvents()
    return "main window, guided setup and client_secret import"


def run_selftest(report_path: str) -> int:
    """`YT Chrono Archive.exe --selftest <report.txt>`: offline proof that the packaged build is complete (all libraries,
    API description files, certificates, Qt plugins). The windowed .exe has no console, so the result goes to a file."""
    lines = [f"{APP_NAME} self-test  (frozen={FROZEN}, python {sys.version.split()[0]})"]
    failed = 0
    for name, ok, detail in engine.self_check():
        failed += 0 if ok else 1
        lines.append(f"[{'ok' if ok else 'FAIL'}] {name}: {detail}")
    try:                                                    # Qt itself: create the app offscreen, load fonts and icon
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication(sys.argv[:1])
        load_fonts()
        if app_icon().isNull():
            raise RuntimeError("application icon not found in assets")
        lines.append("[ok] Qt, fonts and icon")
    except BaseException as exc:
        failed += 1
        lines.append(f"[FAIL] Qt, fonts and icon: {type(exc).__name__}: {exc}")
    try:                                                    # the window, the first-run guide and the credentials import
        lines.append("[ok] " + _selftest_first_run())
    except BaseException as exc:
        failed += 1
        import traceback
        lines.append(f"[FAIL] first-run guide and client_secret import: {type(exc).__name__}: {exc}")
        lines.append(traceback.format_exc(limit=4).strip())
    lines.append("RESULT: " + ("ALL OK" if not failed else f"{failed} CHECK(S) FAILED"))
    Path(report_path).write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines))
    return 1 if failed else 0


def main() -> int:
    if len(sys.argv) >= 2 and sys.argv[1] == "--selftest":
        return run_selftest(sys.argv[2] if len(sys.argv) > 2 else str(HERE / "selftest-report.txt"))
    _hide_own_console()
    if os.name == "nt":
        try:
            import ctypes
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("yt-chrono-archive.gui")
        except Exception:
            pass
    if FROZEN:
        updater.cleanup_old_exe()                           # the previous .exe, renamed during the last self-update
    app = QApplication(sys.argv)
    sys.excepthook = _excepthook                            # a failure in a button handler is logged and shown, never silent
    app.setApplicationName(APP_NAME)
    app.setStyle("Fusion")
    load_fonts()
    app.setFont(ui_font(13))
    app.setWindowIcon(app_icon())
    win = MainWindow(GuiSettings())
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
