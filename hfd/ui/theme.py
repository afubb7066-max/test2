# -*- coding: utf-8 -*-
"""
Dark theme (fix #19): one QSS for every widget — combo popup, scrollbars,
spinbox arrows, buttons, headers, tooltips — no leftover Windows defaults.
Font: bundled Vazirmatn when present, graceful fallback otherwise.
"""

from __future__ import annotations

import os

from .. import config

QSS = """
* { font-family: 'Vazirmatn', 'Segoe UI', 'Tahoma'; font-size: 10pt; color: #e8eaed; }
QMainWindow, QDialog, QWidget { background: #16181d; }
QWidget:disabled { color: #6b7078; }

QLabel { background: transparent; }
QLabel#muted { color: #9aa0a8; }
QLabel#accent { color: #5a9bff; }

QLineEdit, QPlainTextEdit, QTextEdit, QSpinBox, QDoubleSpinBox {
  background: #1f2228; border: 1px solid #343943; border-radius: 6px;
  padding: 5px 8px; selection-background-color: #2d5aa8; }
QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus { border-color: #5a9bff; }
QSpinBox::up-button, QSpinBox::down-button, QDoubleSpinBox::up-button,
QDoubleSpinBox::down-button {
  background: #262a31; border: 1px solid #343943; width: 16px; }
QSpinBox::up-arrow { image: none; border-left: 4px solid transparent;
  border-right: 4px solid transparent; border-bottom: 5px solid #9aa0a8; width: 0; height: 0; }
QSpinBox::down-arrow { image: none; border-left: 4px solid transparent;
  border-right: 4px solid transparent; border-top: 5px solid #9aa0a8; width: 0; height: 0; }

QComboBox {
  background: #1f2228; border: 1px solid #343943; border-radius: 6px;
  padding: 5px 10px; }
QComboBox:hover { border-color: #5a9bff; }
QComboBox::drop-down { border: none; width: 22px; }
QComboBox::down-arrow { image: none; border-left: 5px solid transparent;
  border-right: 5px solid transparent; border-top: 6px solid #9aa0a8; width: 0; height: 0; }
QComboBox QAbstractItemView {
  background: #1f2228; border: 1px solid #343943; color: #e8eaed;
  selection-background-color: #2d5aa8; selection-color: #ffffff;
  outline: none; }

QPushButton {
  background: #262a31; border: 1px solid #3a3f49; border-radius: 6px;
  padding: 6px 14px; }
QPushButton:hover { background: #2e333b; border-color: #5a9bff; }
QPushButton:pressed { background: #23272e; }
QPushButton:disabled { color: #6b7078; border-color: #2c3037; }
QPushButton#primary { background: #2d5aa8; border-color: #2d5aa8; color: #fff; }
QPushButton#primary:hover { background: #3567bd; }
QPushButton#danger { background: #5c2426; border-color: #7a3033; }
QPushButton#danger:hover { background: #6d2b2e; }

QCheckBox { spacing: 8px; background: transparent; }
QCheckBox::indicator {
  width: 16px; height: 16px; border: 1px solid #3a3f49; border-radius: 4px;
  background: #1f2228; }
QCheckBox::indicator:checked { background: #2d5aa8; border-color: #5a9bff; }
QCheckBox::indicator:indeterminate { background: #4a5568; border-color: #5a9bff; }

QTreeWidget, QTreeView, QListWidget {
  background: #1a1d23; border: 1px solid #2c3037; border-radius: 6px;
  alternate-background-color: #1e2127; outline: none; }
QTreeWidget::item, QTreeView::item { min-height: 26px; padding: 1px; }
QTreeWidget::item:hover, QTreeView::item:hover { background: #23272e; }
QTreeWidget::item:selected, QTreeView::item:selected {
  background: #2d5aa8; color: #ffffff; }
QHeaderView::section {
  background: #20242b; color: #9aa0a8; border: none;
  border-bottom: 1px solid #2c3037; padding: 6px 8px; }
QTreeView::indicator {
  width: 16px; height: 16px; border: 1px solid #3a3f49; border-radius: 4px;
  background: #1f2228; }
QTreeView::indicator:checked { background: #2d5aa8; border-color: #5a9bff; }
QTreeView::indicator:indeterminate { background: #4a5568; border-color: #5a9bff; }

QScrollBar:vertical { background: #16181d; width: 11px; margin: 2px; }
QScrollBar::handle:vertical { background: #343943; border-radius: 5px; min-height: 30px; }
QScrollBar::handle:vertical:hover { background: #454b57; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
QScrollBar:horizontal { background: #16181d; height: 11px; margin: 2px; }
QScrollBar::handle:horizontal { background: #343943; border-radius: 5px; min-width: 30px; }
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal { width: 0; }

QTabWidget::pane { border: 1px solid #2c3037; border-radius: 6px; top: -1px; }
QTabBar::tab {
  background: transparent; color: #9aa0a8; padding: 8px 18px;
  border: none; border-bottom: 2px solid transparent; }
QTabBar::tab:selected { color: #e8eaed; border-bottom: 2px solid #5a9bff; }
QTabBar::tab:hover { color: #c3c8cf; }

QMenu { background: #20242b; border: 1px solid #343943; padding: 4px; }
QMenu::item { padding: 6px 24px 6px 24px; border-radius: 4px; }
QMenu::item:selected { background: #2d5aa8; color: #fff; }
QMenu::separator { height: 1px; background: #2c3037; margin: 4px 8px; }

QToolTip { background: #20242b; color: #e8eaed; border: 1px solid #343943;
  padding: 4px; }

QProgressBar { background: #1f2228; border: 1px solid #2c3037;
  border-radius: 5px; text-align: center; height: 14px; }
QProgressBar::chunk { background: #2d5aa8; border-radius: 4px; }

QGroupBox { border: 1px solid #2c3037; border-radius: 6px;
  margin-top: 10px; padding-top: 4px; }
QGroupBox::title { subcontrol-origin: margin; padding: 0 6px; color: #9aa0a8; }

QSplitter::handle { background: #2c3037; }
QStatusBar { background: #1a1d23; color: #9aa0a8; }
QSystemTrayIcon { width: 22px; height: 22px; }
"""


def _load_font(app) -> None:
    try:
        from PySide6.QtGui import QFontDatabase
        fonts_dir = os.path.join(config.resource_dir(), "fonts")
        loaded = False
        if os.path.isdir(fonts_dir):
            for name in ("Vazirmatn-Regular.ttf", "Vazirmatn-Bold.ttf"):
                p = os.path.join(fonts_dir, name)
                if os.path.exists(p):
                    QFontDatabase.addApplicationFont(p)
                    loaded = True
        from PySide6.QtGui import QFont
        if loaded:
            app.setFont(QFont("Vazirmatn", 10))
        else:
            fams = QFontDatabase.families()
            for cand in ("Vazirmatn", "IRANSans", "Segoe UI", "Tahoma"):
                if cand in fams:
                    app.setFont(QFont(cand, 10))
                    break
    except Exception:
        pass


def apply_theme(app, language: str = "fa") -> None:
    from PySide6.QtCore import Qt
    app.setStyleSheet(QSS)
    _load_font(app)
    if language == "fa":
        app.setLayoutDirection(Qt.RightToLeft)
    else:
        app.setLayoutDirection(Qt.LeftToRight)


# fit colours
COLOR_GREEN = "#4cc272"
COLOR_YELLOW = "#e6b93c"
COLOR_RED = "#e5544f"
COLOR_ACCENT = "#5a9bff"
COLOR_MUTED = "#9aa0a8"


def make_tray_icon():
    """Simple generated icon (no external asset needed)."""
    from PySide6.QtCore import QRectF
    from PySide6.QtGui import QColor, QIcon, QPainter, QPixmap, QPen
    pm = QPixmap(64, 64)
    pm.fill(QColor(0, 0, 0, 0))
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing)
    p.setBrush(QColor("#2d5aa8"))
    p.setPen(QPen(QColor("#5a9bff"), 2))
    p.drawRoundedRect(QRectF(3, 3, 58, 58), 14, 14)
    p.setPen(QPen(QColor("white"), 6))
    p.drawLine(18, 40, 18, 22)
    p.drawLine(32, 40, 32, 14)
    p.drawLine(46, 40, 46, 28)
    p.end()
    return QIcon(pm)
