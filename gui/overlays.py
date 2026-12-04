"""gui/overlays.py — Panels that open over the HUD: setup, customise, plugins, confirm, audio, memory, remote.

Black Cyber AI (BCAI) HUD overlays."""
from __future__ import annotations

import json
import math
import os
import platform
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import psutil

from PyQt6.QtCore import (
    QEasingCurve, QLineF, QMimeData, QObject, QParallelAnimationGroup, QPointF,
    QPoint, QPropertyAnimation, QRect, QRectF, QSize, QSizeF, Qt, QTimer,
    QUrl, pyqtSignal,
)
from PyQt6.QtGui import (
    QBrush, QColor, QConicalGradient, QDragEnterEvent, QDropEvent, QFont,
    QFontDatabase, QKeySequence, QLinearGradient, QPainter, QPainterPath,
    QPen, QPixmap, QRadialGradient, QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel, QLineEdit,
    QMainWindow, QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QGraphicsScene, QGraphicsView, QGraphicsPixmapItem,
    QStackedWidget, QTextEdit, QVBoxLayout, QWidget, QProgressBar, QSlider,
)

from gui.theme import (
    C,
    DEFAULT_UI_COLOR,
    _OS,
    qcol,
)

from gui.style import hud_font


class SetupOverlay(QWidget):
    done = pyqtSignal(str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            SetupOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)

        detected = {"darwin": "mac", "windows": "windows"}.get(
            _OS.lower(), "linux"
        )
        self._sel_os = detected

        layout = QVBoxLayout(self)
        layout.setContentsMargins(30, 22, 30, 22)
        layout.setSpacing(8)

        def _lbl(txt, font_size=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(hud_font(font_size,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        layout.addWidget(_lbl("◈  INITIALISATION REQUIRED", 13, True))
        layout.addWidget(_lbl("Configure Black Cyber AI (BCAI) before first boot.", 9, color=C.PRI_DIM))
        layout.addSpacing(6)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER};"); layout.addWidget(sep)
        layout.addSpacing(4)

        layout.addWidget(_lbl("GEMINI API KEY", 8, color=C.TEXT_DIM,
                               align=Qt.AlignmentFlag.AlignLeft))
        self._key_input = QLineEdit()
        self._key_input.setEchoMode(QLineEdit.EchoMode.Password)
        self._key_input.setPlaceholderText("AIza…")
        self._key_input.setFont(hud_font(10))
        self._key_input.setFixedHeight(32)
        self._key_input.setStyleSheet(f"""
            QLineEdit {{
                background: #000d12; color: {C.TEXT};
                border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px;
            }}
            QLineEdit:focus {{ border: 1px solid {C.PRI}; }}
        """)
        layout.addWidget(self._key_input)
        layout.addSpacing(12)

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER};"); layout.addWidget(sep2)
        layout.addSpacing(4)

        layout.addWidget(_lbl("OPERATING SYSTEM", 8, color=C.TEXT_DIM,
                               align=Qt.AlignmentFlag.AlignLeft))
        det_name = {"windows": "Windows", "mac": "macOS", "linux": "Linux"}[detected]
        layout.addWidget(_lbl(f"Auto-detected: {det_name}", 8, color=C.ACC2,
                               align=Qt.AlignmentFlag.AlignLeft))

        os_row = QHBoxLayout(); os_row.setSpacing(6)
        self._os_btns: dict[str, QPushButton] = {}
        for key, label in [("windows","⊞  Windows"),("mac","  macOS"),("linux","🐧  Linux")]:
            btn = QPushButton(label)
            btn.setFont(hud_font(9, QFont.Weight.Bold))
            btn.setFixedHeight(32)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.clicked.connect(lambda _, k=key: self._sel(k))
            os_row.addWidget(btn)
            self._os_btns[key] = btn
        layout.addLayout(os_row)
        self._sel(detected)
        layout.addSpacing(12)

        init_btn = QPushButton("▸  INITIALISE SYSTEMS")
        init_btn.setFont(hud_font(10, QFont.Weight.Bold))
        init_btn.setFixedHeight(36)
        init_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        init_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
            }}
            QPushButton:hover {{
                background: {C.PRI_GHO}; border: 1px solid {C.PRI};
            }}
        """)
        init_btn.clicked.connect(self._submit)
        layout.addWidget(init_btn)

        # Gemini is not required. Somebody running a model on their own machine,
        # or out of free quota, has to be able to start without a key.
        local_btn = QPushButton("NO KEY — USE A LOCAL MODEL")
        local_btn.setFont(hud_font(9, QFont.Weight.Bold))
        local_btn.setFixedHeight(30)
        local_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        local_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_DIM};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
        """)
        local_btn.clicked.connect(lambda: self.done.emit("", self._sel_os))
        layout.addWidget(local_btn)

    def _sel(self, key: str):
        self._sel_os = key
        pal = {"windows":(C.PRI,"#001a22"),"mac":(C.ACC2,"#1a1400"),"linux":(C.GREEN,"#001a0d")}
        for k, btn in self._os_btns.items():
            if k == key:
                fg, bg = pal[k]
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background: {fg}; color: {bg};
                        border: none; border-radius: 3px; font-weight: bold;
                    }}
                """)
            else:
                btn.setStyleSheet(f"""
                    QPushButton {{
                        background: #000d12; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px;
                    }}
                    QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
                """)

    def _submit(self):
        key = self._key_input.text().strip()
        if not key:
            self._key_input.setStyleSheet(
                self._key_input.styleSheet() +
                f" QLineEdit {{ border: 1px solid {C.RED}; }}"
            )
            return
        self.done.emit(key, self._sel_os)


class HueWheel(QWidget):
    """
    Circular colour picker. The user drags the handle (small white circle)
    around the wheel to choose from ALL hues. The filled circle in the centre
    is a live preview of the selected colour.
    """

    hue_picked    = pyqtSignal(str)   # while dragging (live)
    hue_committed = pyqtSignal(str)   # when the handle is released

    _RING = 16   # ring thickness (px)

    def __init__(self, initial_hex: str = DEFAULT_UI_COLOR, parent=None):
        super().__init__(parent)
        self.setFixedSize(148, 148)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hue  = 0.53
        self._drag = False
        self.set_color(initial_hex)

    # ── API ──────────────────────────────────────────────────────────────────
    def color(self) -> str:
        return QColor.fromHsvF(self._hue, 1.0, 1.0).name()

    def set_color(self, hex_str: str):
        c = QColor((hex_str or "").strip())
        if c.isValid() and c.hsvHueF() >= 0:
            self._hue = c.hsvHueF()
            self.update()

    # ── geometry helpers ─────────────────────────────────────────────────────
    def _ring_rect(self) -> QRectF:
        m = self._RING / 2 + 3
        return QRectF(self.rect()).adjusted(m, m, -m, -m)

    def _hue_from_pos(self, pos: QPointF) -> float:
        c  = QRectF(self.rect()).center()
        dx = pos.x() - c.x()
        dy = c.y() - pos.y()          # screen y goes down — flip to math axis
        ang = math.atan2(dy, dx)      # [-π, π], counter-clockwise
        return (ang / (2 * math.pi)) % 1.0

    # ── drawing ──────────────────────────────────────────────────────────────
    def paintEvent(self, _):
        p = QPainter(self)
        if not p.isActive():
            return
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect   = self._ring_rect()
        center = rect.center()

        grad = QConicalGradient(center, 0)
        for i in range(0, 361, 20):
            grad.setColorAt(i / 360.0, QColor.fromHsvF((i % 360) / 360.0, 1.0, 1.0))
        p.setPen(QPen(QBrush(grad), self._RING))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(rect)

        # centre preview circle
        preview = QColor.fromHsvF(self._hue, 1.0, 1.0)
        inner   = rect.adjusted(30, 30, -30, -30)
        p.setPen(QPen(qcol(C.BORDER_B), 1))
        p.setBrush(QBrush(preview))
        p.drawEllipse(inner)

        # draggable handle
        r   = rect.width() / 2
        ang = self._hue * 2 * math.pi
        hx  = center.x() + r * math.cos(ang)
        hy  = center.y() - r * math.sin(ang)
        p.setPen(QPen(QColor("#00060a"), 2))
        p.setBrush(QBrush(QColor("#ffffff")))
        p.drawEllipse(QPointF(hx, hy), 7.5, 7.5)
        p.end()

    # ── fare ─────────────────────────────────────────────────────────────────
    def mousePressEvent(self, e):
        self._drag = True
        self._hue  = self._hue_from_pos(e.position())
        self.update()
        self.hue_picked.emit(self.color())

    def mouseMoveEvent(self, e):
        if self._drag:
            self._hue = self._hue_from_pos(e.position())
            self.update()
            self.hue_picked.emit(self.color())

    def mouseReleaseEvent(self, e):
        if self._drag:
            self._drag = False
            self.hue_committed.emit(self.color())


class CustomizeOverlay(QWidget):
    """Floating overlay — change assistant name, user name, UI colour and voice."""

    saved = pyqtSignal(str, str, str, str)   # assistant_name, user_name, ui_color, voice
    _OW, _OH = 400, 588

    def __init__(self, assistant_name="Black Cyber AI", user_name="",
                 ui_color=DEFAULT_UI_COLOR, voice="", parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            CustomizeOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 18, 24, 18)
        lay.setSpacing(8)

        def _lbl(txt, fs=9, bold=False, color=C.PRI, align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt); w.setAlignment(align)
            w.setFont(hud_font(fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            return w

        _fs = (f"QLineEdit {{ background: #000d12; color: {C.TEXT}; "
               f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
               f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        lay.addWidget(_lbl("⚙  CUSTOMISE ASSISTANT", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        lay.addWidget(_lbl("ASSISTANT NAME", 8, color=C.TEXT_DIM,
                            align=Qt.AlignmentFlag.AlignLeft))
        self._name_input = QLineEdit(assistant_name)
        self._name_input.setFont(hud_font(10))
        self._name_input.setFixedHeight(32)
        self._name_input.setStyleSheet(_fs)
        lay.addWidget(self._name_input)

        lay.addSpacing(4)
        lay.addWidget(_lbl("YOUR NAME  (leave blank for default sir / efendim)", 8,
                            color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        self._user_input = QLineEdit(user_name)
        self._user_input.setPlaceholderText("e.g.  Alex   (leave blank for auto)")
        self._user_input.setFont(hud_font(10))
        self._user_input.setFixedHeight(32)
        self._user_input.setStyleSheet(_fs)
        lay.addWidget(self._user_input)

        # ── Assistant voice — Gemini prebuilt voices ─────────────────────────
        # Names are language-neutral proper nouns, so the row reads the same in
        # every locale. Selecting one and applying rebuilds the Live session.
        from memory.config_manager import AVAILABLE_VOICES, DEFAULT_VOICE
        lay.addSpacing(4)
        lay.addWidget(_lbl("ASSISTANT VOICE", 8, color=C.TEXT_DIM,
                            align=Qt.AlignmentFlag.AlignLeft))
        self._sel_voice   = (voice or DEFAULT_VOICE)
        if self._sel_voice not in AVAILABLE_VOICES:
            self._sel_voice = DEFAULT_VOICE
        self._voice_btns: dict[str, QPushButton] = {}
        voice_row = QHBoxLayout(); voice_row.setSpacing(4)
        for _v in AVAILABLE_VOICES:
            b = QPushButton(_v)
            b.setCheckable(True)
            b.setFixedHeight(28)
            b.setFont(hud_font(8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.clicked.connect(lambda _=False, name=_v: self._on_voice_pick(name))
            self._voice_btns[_v] = b
            voice_row.addWidget(b)
        lay.addLayout(voice_row)
        self._refresh_voice_btns()

        # ── UI colour — colour wheel ─────────────────────────────────────────
        lay.addSpacing(4)
        clr_hdr = QHBoxLayout()
        clr_hdr.addWidget(_lbl("UI COLOUR  —  drag the handle", 8,
                               color=C.TEXT_DIM, align=Qt.AlignmentFlag.AlignLeft))
        clr_hdr.addStretch()
        df_btn = QPushButton("DEFAULT")
        df_btn.setFixedSize(64, 20)
        df_btn.setFont(hud_font(7, QFont.Weight.Bold))
        df_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        df_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        df_btn.clicked.connect(lambda: self._set_color(DEFAULT_UI_COLOR))
        clr_hdr.addWidget(df_btn)
        lay.addLayout(clr_hdr)

        self._initial_color = (ui_color or DEFAULT_UI_COLOR).strip().lower()
        self._sel_color     = self._initial_color
        self.on_preview     = None   # callable(hex) — live preview; MainWindow wires it

        self._wheel = HueWheel(self._sel_color)
        wheel_row = QHBoxLayout()
        wheel_row.addStretch(); wheel_row.addWidget(self._wheel); wheel_row.addStretch()
        lay.addLayout(wheel_row)
        self._wheel.hue_picked.connect(self._on_wheel_pick)
        self._wheel.hue_committed.connect(self._on_wheel_commit)

        self._hex_input = QLineEdit(self._sel_color)
        self._hex_input.setPlaceholderText("#00d4ff   (custom hex colour)")
        self._hex_input.setFont(hud_font(10))
        self._hex_input.setFixedHeight(28)
        self._hex_input.setStyleSheet(_fs)
        self._hex_input.textEdited.connect(self._on_hex_edited)
        lay.addWidget(self._hex_input)

        lay.addSpacing(6)
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)

        save_btn = QPushButton("▸  APPLY CHANGES")
        save_btn.setFixedHeight(34)
        save_btn.setFont(hud_font(9, QFont.Weight.Bold))
        save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        save_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        save_btn.clicked.connect(self._save)
        btn_row.addWidget(save_btn)

        cancel_btn = QPushButton("CANCEL")
        cancel_btn.setFixedHeight(34)
        cancel_btn.setFont(hud_font(9))
        cancel_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel_btn.clicked.connect(self._cancel)
        btn_row.addWidget(cancel_btn)
        lay.addLayout(btn_row)

    # ── voice selection ──────────────────────────────────────────────────────
    def _on_voice_pick(self, name: str):
        self._sel_voice = name
        self._refresh_voice_btns()

    def _refresh_voice_btns(self):
        """Highlight the selected voice pill; dim the rest."""
        for name, b in self._voice_btns.items():
            on = (name == self._sel_voice)
            b.setChecked(on)
            if on:
                b.setStyleSheet(f"""
                    QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI};
                        border: 1px solid {C.PRI}; border-radius: 3px; }}
                """)
            else:
                b.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_MED};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
                """)

    # ── colour flow ──────────────────────────────────────────────────────────
    def _set_color(self, hx: str, update_wheel: bool = True, preview: bool = True):
        """Updates the selected colour; hex box + wheel stay in sync, theme is live-previewed."""
        self._sel_color = hx.strip().lower()
        self._hex_input.blockSignals(True)
        self._hex_input.setText(self._sel_color)
        self._hex_input.blockSignals(False)
        if update_wheel:
            self._wheel.set_color(self._sel_color)
        if preview and self.on_preview:
            self.on_preview(self._sel_color)

    def _on_wheel_pick(self, hx: str):
        # While dragging: update the hex box, don't apply the theme yet
        self._sel_color = hx
        self._hex_input.blockSignals(True)
        self._hex_input.setText(hx)
        self._hex_input.blockSignals(False)

    def _on_wheel_commit(self, hx: str):
        # Handle released → live-preview the whole interface
        self._set_color(hx, update_wheel=False)

    def _on_hex_edited(self, text: str):
        t = text.strip().lower()
        if t.startswith("#") and len(t) == 7:
            try:
                int(t[1:], 16)
            except ValueError:
                return
            self._set_color(t, update_wheel=True, preview=True)

    def _cancel(self):
        # If a preview was applied, revert to the colour from launch
        if self.on_preview and self._sel_color != self._initial_color:
            self.on_preview(self._initial_color)
        self.hide()

    def _save(self):
        name = self._name_input.text().strip() or "Black Cyber AI"
        user = self._user_input.text().strip()
        self.saved.emit(name, user, self._sel_color or DEFAULT_UI_COLOR, self._sel_voice)
        self.hide()


class PluginManagerOverlay(QWidget):
    """Floating overlay — lists discovered plugins with per-plugin ON/OFF toggles."""

    _OW = 420

    def __init__(self, plugins: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginManagerOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🧩  PLUGIN MANAGER")
        hdr.setFont(hud_font(12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        if not plugins:
            empty = QLabel("No plugins found in /plugins.")
            empty.setFont(hud_font(8))
            empty.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(empty)

        for p in plugins:
            lay.addLayout(self._build_row(p))

        lay.addSpacing(4)
        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(30)
        close_btn.setFont(hud_font(9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        lay.addWidget(close_btn)
        self.adjustSize()

    def _build_row(self, p: dict) -> QHBoxLayout:
        row = QHBoxLayout(); row.setSpacing(6)

        label_text = p["name"] if p["valid"] else f"{p['name']}  (⚠ {p['file']})"
        lbl = QLabel(label_text)
        lbl.setFont(hud_font(8))
        lbl.setStyleSheet(f"color: {C.TEXT if p['valid'] else C.TEXT_DIM}; background: transparent;")
        lbl.setToolTip(p["description"] if p["valid"] else p["error"])
        lbl.setWordWrap(False)
        row.addWidget(lbl, stretch=1)

        btn = QPushButton()
        btn.setFixedSize(72, 24)
        btn.setFont(hud_font(7, QFont.Weight.Bold))
        if not p["valid"]:
            btn.setText("BROKEN")
            btn.setEnabled(False)
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
            """)
        else:
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            self._style_toggle(btn, p["enabled"])
            btn.clicked.connect(lambda _, name=p["name"], b=btn: self._toggle(name, b))
        row.addWidget(btn)
        return row

    def _style_toggle(self, btn: QPushButton, enabled: bool):
        if enabled:
            btn.setText("ON")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: #001a08; color: {C.GREEN};
                    border: 1px solid {C.GREEN_D}; border-radius: 3px;
                }}
                QPushButton:hover {{ background: #002010; }}
            """)
        else:
            btn.setText("OFF")
            btn.setStyleSheet(f"""
                QPushButton {{
                    background: transparent; color: {C.TEXT_DIM};
                    border: 1px solid {C.BORDER}; border-radius: 3px;
                }}
                QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
            """)

    def _toggle(self, name: str, btn: QPushButton):
        from memory.config_manager import get_plugin_enabled, save_plugin_enabled
        new_val = not get_plugin_enabled(name)
        save_plugin_enabled(name, new_val)
        self._style_toggle(btn, new_val)


class _HudOverlay(QWidget):
    """Base for the floating panels placed by hand over the HUD.

    They are children of the central widget but sit in no layout, so Qt never
    invalidates the region they occupy when they hide or shrink: the HUD keeps
    painting around them and their last frame stays on screen as a ghost. Any
    overlay positioned with _centre_overlay needs this."""

    def hideEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            # Repaint exactly what we were covering, before we stop covering it.
            p.update(self.geometry())
        super().hideEvent(e)

    def closeEvent(self, e):
        p = self.parentWidget()
        if p is not None:
            p.update(self.geometry())
        super().closeEvent(e)


class ConfirmBanner(_HudOverlay):
    """The gate in front of an action that cannot be taken back.

    The old confirmation was a tool parameter the model filled in itself, which
    means it confirmed its own shutdown requests. This is the interface asking,
    and the answer travels from a human finger to core/confirm.py without the
    model in the loop. Nothing blocks while it is up: the assistant keeps
    talking, so this costs no latency — unlike the old gate, which spent two
    tool round trips on every power command."""

    answered = pyqtSignal(bool)
    _OW = 430

    def __init__(self, title: str, detail: str, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ConfirmBanner {{
                background: rgba(14, 3, 0, 250);
                border: 1px solid {C.ACC};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(8)

        hdr = QLabel("⚠  CONFIRM")
        hdr.setFont(hud_font(11, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        lay.addWidget(hdr)

        ttl = QLabel(title)
        ttl.setWordWrap(True)
        ttl.setFont(hud_font(10, QFont.Weight.Bold))
        ttl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
        lay.addWidget(ttl)

        if detail:
            dtl = QLabel(detail)
            dtl.setWordWrap(True)
            dtl.setFont(hud_font(8))
            dtl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            lay.addWidget(dtl)

        row = QHBoxLayout(); row.setSpacing(8)

        yes = QPushButton("▸  CONFIRM")
        yes.setFixedHeight(32)
        yes.setFont(hud_font(9, QFont.Weight.Bold))
        yes.setCursor(Qt.CursorShape.PointingHandCursor)
        yes.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.ACC};
                border: 1px solid {C.ACC}; border-radius: 3px; }}
            QPushButton:hover {{ background: rgba(255,107,0,40); }}
        """)
        yes.clicked.connect(lambda: self.answered.emit(True))
        row.addWidget(yes)

        no = QPushButton("CANCEL")
        no.setFixedHeight(32)
        no.setFont(hud_font(9))
        no.setCursor(Qt.CursorShape.PointingHandCursor)
        no.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        no.clicked.connect(lambda: self.answered.emit(False))
        row.addWidget(no)
        lay.addLayout(row)

        # Default focus on CANCEL: if someone hits Enter without reading, the
        # safe answer wins.
        no.setDefault(True)
        no.setFocus()


class AudioDeviceOverlay(_HudOverlay):
    """Choose which microphone Black Cyber AI listens to and which speakers it uses.

    Both audio streams used to open with no `device=` at all, so they always
    took the OS default — which on Windows moves by itself the moment a headset
    is plugged in. 'BCAI can't hear me' is usually 'BCAI is listening to the
    webcam'."""

    picked = pyqtSignal()      # emitted after Apply, when something changed

    # THESE EXIST BECAUSE QTimer.singleShot FROM A WORKER THREAD NEVER FIRES.
    #
    # The first version posted results back with `QTimer.singleShot(0, fn)` from
    # inside the audio thread. A QTimer belongs to the thread that creates it,
    # and that thread has no event loop — so the timer was created, never ran,
    # and the panel sat on "Speak now…" for ever while the recording finished
    # silently behind it. Reported as "I saw no sign of anything at all", which
    # is precisely what it looked like.
    #
    # A signal is the thread-safe way across: Qt queues it onto the receiving
    # object's thread, which for a widget is the GUI thread. Both carry only
    # plain values — never a widget — because the widgets belong to the GUI
    # thread and the worker must not touch them even to pass them along.
    _level_seen = pyqtSignal(int)          # 0-100, while recording
    _test_result = pyqtSignal(str, bool)   # sentence, was it good

    _OW = 460

    def __init__(self, parent=None):
        super().__init__(parent)
        from core.audio_devices import list_devices, DEFAULT_LABEL
        from memory.config_manager import get_input_device, get_output_device

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            AudioDeviceOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(20, 16, 20, 16)
        lay.setSpacing(6)

        hdr = QLabel("🎧  AUDIO DEVICES")
        hdr.setFont(hud_font(12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        lay.addWidget(sep)

        _combo_css = (
            f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
            f"QComboBox:hover {{ border-color: {C.BORDER_B}; }}"
            f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER}; }}"
        )

        _test_css = (
            f"QPushButton {{ background: transparent; color: {C.TEXT_DIM}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; }}"
            f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI_DIM}; }}"
            f"QPushButton:disabled {{ color: {C.BORDER}; }}"
        )

        def _row(label: str, kind: str, current: str) -> QComboBox:
            cap = QLabel(label)
            cap.setFont(hud_font(8))
            cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(cap)

            box = QComboBox()
            box.setFont(hud_font(9))
            box.setFixedHeight(30)
            box.setStyleSheet(_combo_css)
            # The list is served from a cache warmed on a background thread at
            # startup, so opening this panel never blocks the Qt thread on the
            # host audio API.
            box.addItem(DEFAULT_LABEL, "")
            for name in list_devices(kind):
                box.addItem(name, name)
            idx = box.findData(current) if current else 0
            box.setCurrentIndex(idx if idx >= 0 else 0)
            if current and idx < 0:
                # Saved device is not plugged in right now. Show it rather than
                # silently resetting the user's choice to default.
                box.addItem(f"{current}  (not connected)", current)
                box.setCurrentIndex(box.count() - 1)

            # THE ONE CHECK THE STARTUP PROBE CANNOT MAKE.
            #
            # core/audio_devices decides at launch whether a device opens and
            # whether it moves audio, and it does that with silence. A muted
            # microphone, a level slider at zero and a privacy shutter all pass
            # every one of those tests and still deliver a flat line — the only
            # thing that separates them from a working microphone is a person
            # speaking into it.
            #
            # So the button is here, beside the dropdown, in the panel somebody
            # opens when Black Cyber AI cannot hear them. It replaces a loose
            # `ses_testi.py` in the project root that nobody would ever find.
            btn_row = QHBoxLayout(); btn_row.setSpacing(6)
            btn_row.addWidget(box, 1)
            test = QPushButton("TEST")
            test.setFixedSize(64, 30)
            test.setFont(hud_font(8, QFont.Weight.Bold))
            test.setCursor(Qt.CursorShape.PointingHandCursor)
            test.setStyleSheet(_test_css)
            btn_row.addWidget(test)
            lay.addLayout(btn_row)

            # A meter, because a static label is indistinguishable from a hang.
            # Three seconds of "Speak now" with nothing moving was reported as
            # "I saw no sign of anything" — correctly, since nothing on screen
            # responded to the user's voice.
            meter = QProgressBar()
            meter.setRange(0, 100)
            meter.setValue(0)
            meter.setTextVisible(False)
            meter.setFixedHeight(6)
            meter.setStyleSheet(
                f"QProgressBar {{ background: #000d12; border: 1px solid {C.BORDER}; "
                f"border-radius: 3px; }}"
                f"QProgressBar::chunk {{ background: {C.PRI}; border-radius: 2px; }}")
            meter.hide()
            lay.addWidget(meter)

            result = QLabel("")
            result.setWordWrap(True)
            result.setFont(hud_font(7))
            result.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addWidget(result)

            test.clicked.connect(
                lambda _=False, k=kind, b=box, t=test, r=result, m=meter:
                    self._run_test(k, b, t, r, m))
            return box

        # Which row is being tested right now. One at a time — the button is
        # disabled for the duration — so a single slot is enough, and it keeps
        # widgets off the signal payload.
        self._active = None                # (button, label, meter)
        self._level_seen.connect(self._on_level)
        self._test_result.connect(self._on_result)

        self._in_box  = _row("MICROPHONE — what Black Cyber AI hears you with",
                             "input", get_input_device())
        lay.addSpacing(4)
        self._out_box = _row("SPEAKERS — what Black Cyber AI talks through",
                             "output", get_output_device())

        # ── Output volume, beside the output device ──────────────────────────
        #
        # Choosing "Realtek(R) Audio" here and finding it far too quiet used to
        # mean leaving this panel, opening the system sound settings, finding
        # the same endpoint again and moving a slider there. The volume belongs
        # next to the device it applies to.
        _vol_now = None
        try:
            from core.audio_devices import get_output_volume
            # The SELECTED output, not the system default. Somebody puts the
            # assistant on their speakers and keeps everything else in their
            # headphones; a slider labelled with one device that moves the
            # other is worse than no slider at all.
            _vol_now = get_output_volume(self._out_box.currentData() or "")
        except Exception:
            pass

        if _vol_now is not None:
            vcap = QLabel("OUTPUT VOLUME")
            vcap.setFont(hud_font(8))
            vcap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            lay.addSpacing(4)
            lay.addWidget(vcap)

            vrow = QHBoxLayout(); vrow.setSpacing(8)
            self._vol = QSlider(Qt.Orientation.Horizontal)
            self._vol.setRange(0, 100)
            self._vol.setValue(int(_vol_now))
            self._vol.setFixedHeight(22)
            self._vol.setStyleSheet(
                f"QSlider::groove:horizontal {{ background: #000d12; height: 4px; "
                f"border: 1px solid {C.BORDER}; border-radius: 2px; }}"
                f"QSlider::sub-page:horizontal {{ background: {C.PRI_DIM}; "
                f"border-radius: 2px; }}"
                f"QSlider::handle:horizontal {{ background: {C.PRI}; width: 10px; "
                f"margin: -5px 0; border-radius: 5px; }}")
            self._vol_lbl = QLabel(f"{int(_vol_now)}%")
            self._vol_lbl.setFont(hud_font(8))
            self._vol_lbl.setFixedWidth(40)
            self._vol_lbl.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
            vrow.addWidget(self._vol, 1)
            vrow.addWidget(self._vol_lbl)
            lay.addLayout(vrow)

            # valueChanged fires for every pixel of a drag, and each one is a
            # COM call into the audio endpoint. sliderReleased fires once, when
            # the user has decided — the label still follows the handle so the
            # number moves while they drag.
            self._vol.valueChanged.connect(
                lambda v: self._vol_lbl.setText(f"{v}%"))
            self._vol.sliderReleased.connect(self._apply_volume)
            self._out_box.currentIndexChanged.connect(
                lambda _i: self._volume_follows_device())

        note = QLabel("Applying reconnects the session. Your conversation is kept.")
        note.setWordWrap(True)
        note.setFont(hud_font(7))
        note.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addSpacing(6)
        lay.addWidget(note)

        row = QHBoxLayout(); row.setSpacing(8)
        ok = QPushButton("▸  APPLY")
        ok.setFixedHeight(32)
        ok.setFont(hud_font(9, QFont.Weight.Bold))
        ok.setCursor(Qt.CursorShape.PointingHandCursor)
        ok.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
        """)
        ok.clicked.connect(self._apply)
        row.addWidget(ok)

        cancel = QPushButton("CLOSE")
        cancel.setFixedHeight(32)
        cancel.setFont(hud_font(9))
        cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        cancel.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        cancel.clicked.connect(self.hide)
        row.addWidget(cancel)
        lay.addLayout(row)

    def _apply_volume(self):
        """Set the system output volume from the slider, off the Qt thread.

        The Windows path goes through COM, which can block for tens of
        milliseconds; that is not long enough to see but is long enough to
        stutter a drag, and there is no reason to make the interface wait for
        it.
        """
        import threading
        value = self._vol.value()
        device = self._out_box.currentData() or ""

        def _work():
            from core import audio_devices
            if not audio_devices.set_output_volume(value, device):
                print(f"[Audio] the volume of '{device}' could not be set "
                      f"to {value}%")

        threading.Thread(target=_work, daemon=True, name="audio-volume").start()

    def _volume_follows_device(self):
        """Re-read the slider when the chosen output changes.

        Each device keeps its own level, so leaving the handle where it was
        would show the previous device's volume against the new device's name —
        and the next drag would then jump it there.
        """
        if not hasattr(self, "_vol"):
            return
        try:
            from core.audio_devices import get_output_volume
            now = get_output_volume(self._out_box.currentData() or "")
        except Exception:
            now = None
        if now is None:
            return
        self._vol.blockSignals(True)
        self._vol.setValue(int(now))
        self._vol.blockSignals(False)
        self._vol_lbl.setText(f"{int(now)}%")

    def _run_test(self, kind, box, button, label, meter=None):
        """Record or play for real, off the Qt thread.

        Both calls block for seconds — recording waits for the user to speak,
        the tone waits for itself — and doing that on the Qt thread freezes the
        HUD, which is the mistake earlier versions already paid for once with a 2.1
        second wake-word import in the settings drawer.

        Results come back by signal, not by timer. See the note on
        `_level_seen` above for why that distinction is the whole feature.
        """
        import threading

        name = box.currentData() or ""
        self._active = (button, label, meter)
        button.setEnabled(False)
        label.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        label.setText("Speak now…" if kind == "input" else "Playing a tone…")
        if meter is not None and kind == "input":
            meter.setValue(0)
            meter.show()

        def _work():
            from core import audio_devices
            try:
                if kind == "input":
                    res = audio_devices.measure_input(
                        name,
                        on_level=lambda f: self._level_seen.emit(int(f * 100)))
                    text = f"peak {res['peak']}  —  {res['verdict']}"
                else:
                    res = audio_devices.play_tone(name)
                    text = res["verdict"]
                good = bool(res.get("ok", False))
            except Exception as e:
                text, good = f"The test itself failed: {e}", False
            self._test_result.emit(text, good)

        threading.Thread(target=_work, daemon=True, name=f"audio-test-{kind}").start()

    def _on_level(self, value: int):
        """A live level, already on the GUI thread thanks to the signal."""
        if self._active and self._active[2] is not None:
            self._active[2].setValue(max(0, min(100, value)))

    def _on_result(self, text: str, good: bool):
        if not self._active:
            return
        button, label, meter = self._active
        self._active = None
        button.setEnabled(True)
        if meter is not None:
            meter.setValue(0)
            meter.hide()
        label.setStyleSheet(
            f"color: {C.PRI if good else C.TEXT_DIM}; background: transparent;")
        label.setText(text)

    def _apply(self):
        from memory.config_manager import (
            get_input_device, get_output_device,
            save_input_device, save_output_device,
        )
        new_in  = self._in_box.currentData()  or ""
        new_out = self._out_box.currentData() or ""
        changed = (new_in != get_input_device()) or (new_out != get_output_device())
        save_input_device(new_in)
        save_output_device(new_out)
        self.hide()
        # Only rebuild the session if something actually moved — a no-op Apply
        # should not cost a reconnect.
        if changed:
            self.picked.emit()


class MemoryOverlay(_HudOverlay):
    """Everything Black Cyber AI has stored about you, and when it learned it.

    Memory used to be a 2200-character store that deleted its oldest entries
    when full and mentioned it only on stdout. The cap is gone; this panel is
    the other half of that change — a memory you cannot inspect is a memory you
    cannot trust, and 'delete' has to be something the person can do."""

    _OW = 520

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            MemoryOverlay {{
                background: rgba(0, 6, 10, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)

        self._lay = QVBoxLayout(self)
        self._lay.setContentsMargins(20, 16, 20, 16)
        self._lay.setSpacing(5)
        self._rebuild()

    def _clear_layout(self):
        """Take every item out of the layout and detach it from the widget tree
        in this call.

        deleteLater() on its own is not enough: it queues destruction for the
        next event-loop pass, and until then the old rows are still children of
        this widget and still paint — which is what drew half of the previous
        panel over the new one. setParent(None) removes them from the tree now;
        deleteLater() then frees them safely."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            w = item.widget()
            if w is not None:
                # hide() stops it painting in this frame; deleteLater() frees it
                # safely afterwards. setParent(None) would also stop the paint,
                # but it turns the widget into a top-level window for the moment
                # between the two calls, which is not something to leave lying
                # around inside a click handler.
                w.hide()
                w.deleteLater()
                continue
            sub = item.layout()
            if sub is not None:
                while sub.count():
                    si = sub.takeAt(0)
                    sw = si.widget()
                    if sw is not None:
                        sw.hide()
                        sw.deleteLater()
                sub.deleteLater()

    def _settle(self, before):
        """Size the panel to its content, re-centre it, and repaint what the old
        size covered.

        The re-size has to happen here rather than at the end of _rebuild
        because Qt has not polished the freshly-created children at that point,
        so the size hint it would read is the empty-layout one. Measured: a
        first adjustSize() returned 32 px for a panel whose content needed 155,
        and a second call — after the same widgets had been through the event
        loop — returned 155. So this runs twice: once now, once on the next
        turn, from _rebuild.

        The re-centre and the repaint are needed because the overlay is placed
        by hand and is in no layout: shrinking it leaves it off-centre and
        leaves its former pixels on screen, since nothing tells the parent that
        region changed. The repaint has to cover the union of the old and new
        rectangles."""
        self._lay.invalidate()
        self._lay.activate()
        self.updateGeometry()
        self.adjustSize()

        p = self.parentWidget()
        if p is None:
            self.update()
            return
        self.move(max(0, (p.width()  - self.width())  // 2),
                  max(0, (p.height() - self.height()) // 2))
        p.update(before.united(self.geometry()))
        self.update()

    def _rebuild(self):
        before = self.geometry()
        self._clear_layout()

        from memory.memory_manager import all_entries_for_ui

        hdr = QLabel("🧠  WHAT BLACK CYBER AI REMEMBERS")
        hdr.setFont(hud_font(12, QFont.Weight.Bold))
        hdr.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._lay.addWidget(hdr)

        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        self._lay.addWidget(sep)

        rows = all_entries_for_ui()

        cap = QLabel(f"{len(rows)} stored facts — newest first. "
                     f"Nothing here is sent anywhere; it lives in "
                     f"memory/long_term.json on this machine.")
        cap.setWordWrap(True)
        cap.setFont(hud_font(7))
        cap.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        self._lay.addWidget(cap)

        if not rows:
            empty = QLabel("Nothing stored yet.")
            empty.setFont(hud_font(9))
            empty.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
            self._lay.addWidget(empty)
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFixedHeight(min(420, 34 * len(rows) + 10))
            scroll.setStyleSheet(
                f"QScrollArea {{ border: 1px solid {C.BORDER}; border-radius: 3px; "
                f"background: transparent; }}"
            )
            inner = QWidget()
            ilay  = QVBoxLayout(inner)
            ilay.setContentsMargins(6, 6, 6, 6)
            ilay.setSpacing(3)

            for r in rows:
                line = QHBoxLayout(); line.setSpacing(6)
                txt = QLabel(f"<b>{r['key'].replace('_', ' ')}</b> "
                             f"<span style='color:{C.TEXT_MED}'>— {r['value']}</span>")
                txt.setWordWrap(True)
                txt.setFont(hud_font(8))
                txt.setStyleSheet(f"color: {C.TEXT}; background: transparent;")
                line.addWidget(txt, 1)

                meta = QLabel(f"{r['category'][:4]} · {r['updated'] or '—'}")
                meta.setFont(hud_font(7))
                meta.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
                line.addWidget(meta)

                rm = QPushButton("✕")
                rm.setFixedSize(20, 20)
                rm.setFont(hud_font(8, QFont.Weight.Bold))
                rm.setCursor(Qt.CursorShape.PointingHandCursor)
                rm.setToolTip("Forget this")
                rm.setStyleSheet(f"""
                    QPushButton {{ background: transparent; color: {C.TEXT_DIM};
                        border: 1px solid {C.BORDER}; border-radius: 3px; }}
                    QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}
                """)
                rm.clicked.connect(
                    lambda _=False, c=r["category"], k=r["key"]: self._forget(c, k))
                line.addWidget(rm)

                holder = QWidget()
                holder.setLayout(line)
                ilay.addWidget(holder)

            ilay.addStretch()
            scroll.setWidget(inner)
            self._lay.addWidget(scroll)

        close = QPushButton("CLOSE")
        close.setFixedHeight(30)
        close.setFont(hud_font(9))
        close.setCursor(Qt.CursorShape.PointingHandCursor)
        close.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close.clicked.connect(self.hide)
        self._lay.addWidget(close)

        self._settle(before)
        # …and again once Qt has polished the new children, because the size
        # hint is not final until then. Harmless when the first pass already
        # got it right: _settle is idempotent.
        QTimer.singleShot(0, lambda g=before: self._settle(g))

    def _forget(self, category: str, key: str):
        from memory.memory_manager import forget
        forget(key, category)
        # Rebuild on the NEXT event-loop turn, not inside this click handler.
        # The rebuild destroys the very ✕ button that emitted this signal, and
        # Qt is entitled to touch the sender after a slot returns; tearing it
        # down mid-emission is how a widget ends up half-alive on screen.
        QTimer.singleShot(0, self._rebuild)


class _ScrollSafeCombo(QComboBox):
    """A dropdown that does not change when you scroll past it.

    Qt's default is that a combo box under the pointer swallows the wheel and
    steps its own value with it. Inside a scrolling panel that is not a
    convenience, it is a trap: scrolling down the list of settings silently
    changes whichever ones the pointer crossed on the way, and nothing on screen
    says so. It was reported as "selections move around when I scroll", and it
    is the same bug every Qt settings panel has until somebody fixes it.

    The wheel is only accepted when the box has been clicked into. Otherwise the
    event is passed up, which is what makes the panel scroll instead.
    """

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        # StrongFocus so it can still be tabbed to and used from the keyboard;
        # the wheel is gated on having focus, not on being focusable.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, e):
        if self.hasFocus():
            super().wheelEvent(e)
        else:
            e.ignore()




class ClipboardPanel(QWidget):
    """Floating panel shown when text is copied — offers quick Black Cyber AI actions."""

    action_requested = pyqtSignal(str)
    _W, _H = 326, 112

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            ClipboardPanel {{
                background: rgba(0, 8, 14, 248);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._W)
        self._clip_text = ""

        lay = QVBoxLayout(self)
        lay.setContentsMargins(8, 6, 8, 7)
        lay.setSpacing(4)

        hdr = QHBoxLayout(); hdr.setSpacing(4)
        icon_lbl = QLabel("◈  CLIPBOARD DETECTED")
        icon_lbl.setFont(hud_font(7, QFont.Weight.Bold))
        icon_lbl.setStyleSheet(f"color: {C.ACC2}; background: transparent;")
        hdr.addWidget(icon_lbl); hdr.addStretch()
        x_btn = QPushButton("✕")
        x_btn.setFixedSize(16, 16)
        x_btn.setFont(hud_font(8))
        x_btn.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent; border: none;")
        x_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        x_btn.clicked.connect(self.hide)
        hdr.addWidget(x_btn)
        lay.addLayout(hdr)

        self._preview = QLabel()
        self._preview.setFont(hud_font(8))
        self._preview.setStyleSheet(f"""
            color: {C.TEXT}; background: {C.PANEL2};
            border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 6px;
        """)
        self._preview.setWordWrap(False)
        self._preview.setFixedHeight(28)
        lay.addWidget(self._preview)

        btn_row = QHBoxLayout(); btn_row.setSpacing(4)
        _bs = (f"QPushButton {{ background: {C.PANEL2}; color: {C.TEXT_MED}; "
               f"border: 1px solid {C.BORDER}; border-radius: 2px; }}"
               f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.BORDER_B}; }}")
        for label, cmd_fmt in [
            ("TRANSLATE", "Translate this text to English: {text}"),
            ("SUMMARISE", "Summarise this: {text}"),
            ("EXPLAIN",   "Explain this: {text}"),
            ("FIX",       "Fix grammar and spelling: {text}"),
        ]:
            b = QPushButton(label)
            b.setFixedHeight(22)
            b.setFont(hud_font(7, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            b.setStyleSheet(_bs)
            b.clicked.connect(lambda _, c=cmd_fmt: self._trigger(c))
            btn_row.addWidget(b)
        lay.addLayout(btn_row)

        self._dismiss_timer = QTimer(self)
        self._dismiss_timer.setSingleShot(True)
        self._dismiss_timer.timeout.connect(self.hide)
        self.hide()

    def _trigger(self, cmd_fmt: str):
        if self._clip_text:
            self.action_requested.emit(cmd_fmt.format(text=self._clip_text[:800]))
        self.hide()

    def show_clipboard(self, text: str):
        self._clip_text = text
        preview = text[:58].replace('\n', ' ')
        if len(text) > 58:
            preview += "…"
        self._preview.setText(f'"{preview}"')
        self.show(); self.raise_()
        self._dismiss_timer.start(8000)


class PluginSettingsOverlay(QWidget):
    """Floating overlay — renders per-plugin settings forms.

    Fully generic: it iterates the settings schemas a plugin declared via its
    PLUGIN_SETTINGS constant (delivered by PluginRegistry.settings_schemas) and
    builds a form for each. It knows NOTHING about any specific plugin, so the
    core stays clean and plugins remain pure drop-in — install a plugin that
    declares fields (e.g. the 3D-printer suite) and its section appears here;
    install none and this panel simply says there's nothing to configure.
    """

    _test_done = pyqtSignal(str, bool, str)   # namespace, ok, message
    _OW = 460

    def __init__(self, sections: list[dict], parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            PluginSettingsOverlay {{
                background: rgba(0, 6, 10, 245);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self._sections = sections or []
        self._widgets: dict[tuple, object] = {}    # (namespace, key) -> input widget
        self._types:   dict[tuple, str]    = {}     # (namespace, key) -> field type
        self._status_labels: dict[str, QLabel] = {} # namespace -> status QLabel
        self._test_done.connect(self._on_test_done)

        self._fs = (f"QLineEdit {{ background: #000d12; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 4px 8px; }}"
                    f"QLineEdit:focus {{ border: 1px solid {C.PRI}; }}")

        root = QVBoxLayout(self)
        root.setContentsMargins(22, 16, 22, 16)
        root.setSpacing(8)

        root.addWidget(self._lbl("⚙  PLUGIN SETTINGS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 2px 0;")
        root.addWidget(sep)

        if not self._sections:
            root.addWidget(self._lbl(
                "No configurable plugins are installed.\nDrop a plugin that needs "
                "settings (like the 3D-printer suite) into the plugins folder and "
                "it will show up here.", 9, color=C.TEXT_DIM))
        else:
            scroll = QScrollArea()
            scroll.setWidgetResizable(True)
            scroll.setFrameShape(QFrame.Shape.NoFrame)
            scroll.setStyleSheet("QScrollArea { background: transparent; }")
            inner = QWidget()
            inner.setStyleSheet("background: transparent;")
            form = QVBoxLayout(inner)
            form.setContentsMargins(0, 0, 6, 0)
            form.setSpacing(6)
            for sec in self._sections:
                self._build_section(form, sec)
            form.addStretch(1)
            scroll.setWidget(inner)
            root.addWidget(scroll, 1)

        # ── bottom buttons ───────────────────────────────────────────────────
        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        if self._sections:
            save_btn = QPushButton("▸  SAVE")
            save_btn.setFixedHeight(34)
            save_btn.setFont(hud_font(9, QFont.Weight.Bold))
            save_btn.setCursor(Qt.CursorShape.PointingHandCursor)
            save_btn.setStyleSheet(f"""
                QPushButton {{ background: transparent; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
            """)
            save_btn.clicked.connect(self._save_all)
            btn_row.addWidget(save_btn)

        close_btn = QPushButton("CLOSE")
        close_btn.setFixedHeight(34)
        close_btn.setFont(hud_font(9))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{ background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 3px; }}
            QPushButton:hover {{ color: {C.TEXT}; border-color: {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self.hide)
        btn_row.addWidget(close_btn)
        root.addLayout(btn_row)

    # ── helpers ───────────────────────────────────────────────────────────────
    def _lbl(self, txt, fs=9, bold=False, color=C.PRI,
             align=Qt.AlignmentFlag.AlignLeft):
        w = QLabel(txt); w.setAlignment(align); w.setWordWrap(True)
        w.setFont(hud_font(fs,
                        QFont.Weight.Bold if bold else QFont.Weight.Normal))
        w.setStyleSheet(f"color: {color}; background: transparent;")
        return w

    def _build_section(self, form: QVBoxLayout, sec: dict):
        ns     = sec.get("namespace") or sec.get("plugin") or "plugin"
        title  = sec.get("title") or ns
        fields = sec.get("fields") or []
        values = sec.get("values") or {}

        form.addSpacing(4)
        form.addWidget(self._lbl(title, 10, True, C.PRI))

        for field in fields:
            if not isinstance(field, dict) or not field.get("key"):
                continue
            key   = field["key"]
            ftype = (field.get("type") or "text").lower()
            label = field.get("label") or key
            default = field.get("default")
            stored  = values.get(key, default)

            form.addWidget(self._lbl(label.upper(), 8, color=C.TEXT_DIM))

            if ftype == "choice":
                w = QComboBox()
                w.addItems([str(o) for o in field.get("options", [])])
                w.setFont(hud_font(9))
                w.setFixedHeight(30)
                w.setStyleSheet(
                    f"QComboBox {{ background: #000d12; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 8px; }}"
                    f"QComboBox QAbstractItemView {{ background: #000d12; color: {C.TEXT}; "
                    f"selection-background-color: {C.PRI_GHO}; }}")
                if stored is not None:
                    w.setCurrentText(str(stored))
            elif ftype == "toggle":
                w = QPushButton()
                w.setCheckable(True)
                w.setChecked(bool(stored))
                w.setFixedHeight(28)
                w.setFont(hud_font(8, QFont.Weight.Bold))
                w.setCursor(Qt.CursorShape.PointingHandCursor)
                self._style_toggle(w)
                w.toggled.connect(lambda _=False, b=w: self._style_toggle(b))
            else:  # text / password
                w = QLineEdit("" if stored is None else str(stored))
                w.setFont(hud_font(10))
                w.setFixedHeight(30)
                w.setStyleSheet(self._fs)
                if field.get("placeholder"):
                    w.setPlaceholderText(str(field["placeholder"]))
                if ftype == "password":
                    w.setEchoMode(QLineEdit.EchoMode.Password)

            self._widgets[(ns, key)] = w
            self._types[(ns, key)]   = ftype
            form.addWidget(w)

        # optional test/connect action button + status line
        action = sec.get("action")
        if isinstance(action, dict) and callable(action.get("run")):
            form.addSpacing(2)
            ab = QPushButton(str(action.get("label") or "TEST"))
            ab.setFixedHeight(30)
            ab.setFont(hud_font(8, QFont.Weight.Bold))
            ab.setCursor(Qt.CursorShape.PointingHandCursor)
            ab.setStyleSheet(f"""
                QPushButton {{ background: #00091a; color: {C.PRI};
                    border: 1px solid {C.PRI_DIM}; border-radius: 3px; }}
                QPushButton:hover {{ background: {C.PRI_GHO}; border-color: {C.PRI}; }}
            """)
            ab.clicked.connect(lambda _=False, n=ns: self._run_action(n))
            form.addWidget(ab)

        status = self._lbl("", 8, color=C.TEXT_DIM)
        self._status_labels[ns] = status
        form.addWidget(status)

        line = QFrame(); line.setFrameShape(QFrame.Shape.HLine)
        line.setStyleSheet(f"color: {C.BORDER}; margin: 4px 0;")
        form.addWidget(line)

    def _style_toggle(self, btn: QPushButton):
        on = btn.isChecked()
        btn.setText("ON" if on else "OFF")
        if on:
            btn.setStyleSheet(f"QPushButton {{ background: {C.PRI_GHO}; color: {C.PRI}; "
                              f"border: 1px solid {C.PRI}; border-radius: 3px; }}")
        else:
            btn.setStyleSheet(f"QPushButton {{ background: transparent; color: {C.TEXT_MED}; "
                              f"border: 1px solid {C.BORDER}; border-radius: 3px; }}")

    # ── data ──────────────────────────────────────────────────────────────────
    def _gather(self, ns: str) -> dict:
        out = {}
        for (n, key), w in self._widgets.items():
            if n != ns:
                continue
            t = self._types.get((n, key), "text")
            if t == "choice":
                out[key] = w.currentText()
            elif t == "toggle":
                out[key] = w.isChecked()
            else:
                out[key] = w.text().strip()
        return out

    def _save_ns(self, ns: str):
        from memory.config_manager import save_plugin_config
        save_plugin_config(ns, self._gather(ns))

    def _save_all(self):
        for sec in self._sections:
            ns = sec.get("namespace") or sec.get("plugin")
            if ns:
                self._save_ns(ns)
                lbl = self._status_labels.get(ns)
                if lbl:
                    lbl.setText("Saved ✓")
                    lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")

    def _run_action(self, ns: str):
        sec = next((s for s in self._sections
                    if (s.get("namespace") or s.get("plugin")) == ns), None)
        if not sec:
            return
        run_fn = (sec.get("action") or {}).get("run")
        if not callable(run_fn):
            return
        self._save_ns(ns)                 # persist what the user typed before testing
        values = self._gather(ns)
        lbl = self._status_labels.get(ns)
        if lbl:
            lbl.setText("Testing…")
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")

        def worker():
            try:
                res = run_fn(values)
                if isinstance(res, tuple) and len(res) == 2:
                    ok, msg = bool(res[0]), str(res[1])
                else:
                    ok, msg = bool(res), str(res)
            except Exception as e:
                ok, msg = False, str(e)
            self._test_done.emit(ns, ok, msg)

        threading.Thread(target=worker, daemon=True).start()

    def _on_test_done(self, ns: str, ok: bool, msg: str):
        lbl = self._status_labels.get(ns)
        if not lbl:
            return
        lbl.setText(msg)
        color = C.PRI if ok else "#ff6b6b"
        lbl.setStyleSheet(f"color: {color}; background: transparent;")


class RemoteKeyOverlay(QWidget):
    """Floating overlay — QR code for instant phone pairing + manual key fallback."""

    closed = pyqtSignal()

    _OW, _OH = 400, 465

    def __init__(self, url: str, key: str, auto_login_url: str = "",
                 manual_url: str = "", expiry_secs: int = 600, parent=None,
                 bind_error: str = ""):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            RemoteKeyOverlay {{
                background: rgba(0, 4, 12, 0.95);
                border: 1px solid {C.BORDER_B};
                border-radius: 14px;
            }}
        """)
        self._expiry          = time.time() + expiry_secs
        self._on_new_key      = None
        self._auto_login_url  = auto_login_url
        self._manual_url      = manual_url or url

        lay = QVBoxLayout(self)
        lay.setContentsMargins(24, 16, 24, 16)
        lay.setSpacing(5)

        def _lbl(txt, fs=9, bold=False, color=C.PRI,
                 align=Qt.AlignmentFlag.AlignCenter):
            w = QLabel(txt)
            w.setAlignment(align)
            w.setFont(hud_font(fs,
                            QFont.Weight.Bold if bold else QFont.Weight.Normal))
            w.setStyleSheet(f"color: {color}; background: transparent;")
            w.setWordWrap(True)
            return w

        lay.addWidget(_lbl("◈  REMOTE ACCESS", 12, True))
        sep = QFrame(); sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep)

        # ── QR code ───────────────────────────────────────────────────────────
        self._qr_label = QLabel()
        self._qr_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._qr_label.setFixedSize(176, 176)
        self._qr_label.setStyleSheet(
            "background: white; border-radius: 10px; padding: 4px;"
        )
        qr_row = QHBoxLayout()
        qr_row.addStretch()
        qr_row.addWidget(self._qr_label)
        qr_row.addStretch()
        lay.addLayout(qr_row)

        self._update_qr(auto_login_url)

        lay.addWidget(_lbl("Scan with phone camera to connect instantly", 8, color=C.TEXT_DIM))

        # THE ONE FAILURE THAT LOOKS LIKE THE SERVER BEING OFF.
        #
        # Windows writes a BLOCK rule for an executable when its "Allow access?"
        # prompt is dismissed, and a block overrides every allow rule there is —
        # including the port rule this app carefully creates. The phone then
        # reports "refused to connect" while the server is running perfectly.
        #
        # It is invisible from the HUD, which is where the person scanning the
        # QR code is looking, and it is per-EXECUTABLE: the shortcut runs
        # pythonw.exe while an editor runs python.exe, so it can block one launch
        # method and not the other on the same machine. That difference is
        # unguessable without being told, so it is said here.
        # Whatever is stopping this from working, say it HERE — beside the QR
        # code, where the person about to scan it is looking. A dashboard that
        # cannot be reached and does not explain why is the single most
        # frustrating failure this app has.
        if bind_error:
            lay.addWidget(_lbl("⚠  " + bind_error, 8, color="#f4b942"))

        try:
            from dashboard.server import blocking_firewall_rules
            _blocked = blocking_firewall_rules()
        except Exception:
            _blocked = []
        if _blocked:
            warn = _lbl(
                "⚠  Windows is blocking incoming connections to this copy of "
                "Python, so your phone cannot reach this page. Restart Black Cyber AI "
                "and accept the Windows prompt, or remove the rules named "
                + ", ".join(sorted({n for n, _ in _blocked}))
                + " under Windows Defender Firewall → Inbound Rules.",
                8, color="#f4b942")
            lay.addWidget(warn)

        sep2 = QFrame(); sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setStyleSheet(f"color: {C.BORDER}; margin: 1px 0;")
        lay.addWidget(sep2)

        lay.addWidget(_lbl("Or enter manually:", 7, color=C.TEXT_DIM,
                           align=Qt.AlignmentFlag.AlignLeft))

        self._url_lbl = QLabel(self._manual_url)
        self._url_lbl.setFont(hud_font(8))
        self._url_lbl.setStyleSheet(f"color: {C.PRI_DIM}; background: transparent;")
        self._url_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._url_lbl.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        lay.addWidget(self._url_lbl)

        self._key_lbl = QLabel(key)
        self._key_lbl.setFont(hud_font(28, QFont.Weight.Bold))
        self._key_lbl.setStyleSheet(f"""
            color: {C.ACC};
            background: {C.PANEL2};
            border: 1px solid {C.BORDER_B};
            border-radius: 8px;
            padding: 6px 4px;
            letter-spacing: 10px;
        """)
        self._key_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._key_lbl)

        self._timer_lbl = QLabel()
        self._timer_lbl.setFont(hud_font(8))
        self._timer_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._timer_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self._timer_lbl)

        btn_row = QHBoxLayout(); btn_row.setSpacing(8)
        new_btn = QPushButton("NEW KEY")
        new_btn.setFixedHeight(32)
        new_btn.setFont(hud_font(8, QFont.Weight.Bold))
        new_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        new_btn.setStyleSheet(f"""
            QPushButton {{
                background: {C.PANEL}; color: {C.PRI};
                border: 1px solid {C.PRI_DIM}; border-radius: 5px;
            }}
            QPushButton:hover {{ background: {C.PRI_GHO}; border: 1px solid {C.PRI}; }}
        """)
        new_btn.clicked.connect(self._refresh_key)
        btn_row.addWidget(new_btn)

        close_btn = QPushButton("DISMISS")
        close_btn.setFixedHeight(32)
        close_btn.setFont(hud_font(8, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(f"""
            QPushButton {{
                background: transparent; color: {C.TEXT_MED};
                border: 1px solid {C.BORDER}; border-radius: 5px;
            }}
            QPushButton:hover {{ color: {C.TEXT}; border: 1px solid {C.BORDER_B}; }}
        """)
        close_btn.clicked.connect(self._do_close)
        btn_row.addWidget(close_btn)
        lay.addLayout(btn_row)

        self._ctimer = QTimer(self)
        self._ctimer.timeout.connect(self._tick)
        self._ctimer.start(1000)
        self._tick()

    def set_new_key_callback(self, fn) -> None:
        self._on_new_key = fn

    def _update_qr(self, url: str) -> None:
        if not url:
            self._qr_label.setText("—")
            return
        try:
            import qrcode as _qrmod
            from io import BytesIO
            qr = _qrmod.QRCode(
                box_size=5, border=2,
                error_correction=_qrmod.constants.ERROR_CORRECT_M,
            )
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white")
            buf = BytesIO()
            img.save(buf, format="PNG")
            px = QPixmap()
            px.loadFromData(buf.getvalue())
            self._qr_label.setPixmap(
                px.scaled(170, 170,
                          Qt.AspectRatioMode.KeepAspectRatio,
                          Qt.TransformationMode.SmoothTransformation)
            )
        except ImportError:
            self._qr_label.setText("pip install\nqrcode[pil]")
            self._qr_label.setFont(hud_font(8))
            self._qr_label.setStyleSheet(
                "color: #888; background: white; border-radius: 10px; padding: 4px;"
            )
        except Exception:
            self._qr_label.setText(url[:28])
            self._qr_label.setFont(hud_font(7))
            self._qr_label.setStyleSheet(
                f"color: {C.PRI}; background: white; border-radius: 10px; padding: 4px;"
            )

    def _tick(self):
        remaining = max(0, int(self._expiry - time.time()))
        m, s = divmod(remaining, 60)
        self._timer_lbl.setText(f"Key expires in  {m:02d}:{s:02d}")
        if remaining == 0:
            self._do_close()

    def mark_connected(self) -> None:
        """Call from any thread when a phone successfully connects."""
        self._ctimer.stop()
        self._key_lbl.setText("CONNECTED")
        self._key_lbl.setStyleSheet(f"""
            color: {C.GREEN};
            background: rgba(34,197,94,0.08);
            border: 2px solid rgba(34,197,94,0.4);
            border-radius: 8px;
            padding: 6px 4px;
            letter-spacing: 4px;
        """)
        self._qr_label.setText("✓")
        self._qr_label.setFont(hud_font(54, QFont.Weight.Bold))
        self._qr_label.setStyleSheet(
            "color: #00ff88; background: #001a0d; border-radius: 10px;"
        )
        self._timer_lbl.setText("Phone connected — Black Cyber AI ready")
        self._timer_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")

    def _refresh_key(self):
        if self._on_new_key:
            result = self._on_new_key()
            if result:
                url    = result[0]
                key    = result[1]
                auto   = result[2] if len(result) >= 3 else ""
                manual = result[3] if len(result) >= 4 else url
                self._manual_url     = manual or url
                self._url_lbl.setText(self._manual_url)
                self._key_lbl.setText(key)
                self._auto_login_url = auto
                self._update_qr(auto or url)
                self._expiry = time.time() + 600
                self._key_lbl.setStyleSheet(f"""
                    color: {C.ACC};
                    background: {C.PANEL2};
                    border: 1px solid {C.BORDER_B};
                    border-radius: 8px;
                    padding: 6px 4px;
                    letter-spacing: 10px;
                """)
                self._timer_lbl.setStyleSheet(
                    f"color: {C.TEXT_MED}; background: transparent;"
                )
                self._ctimer.start(1000)
                self._tick()

    def _do_close(self):
        self._ctimer.stop()
        self.hide()
        self.closed.emit()


class TelegramMonitorOverlay(_HudOverlay):
    """Configuration & control panel for Black Cyber AI's independent 24/7
    Telegram intelligence monitor (service lifecycle, Windows startup, user
    session authentication, separate GitHub & Google Drive TXT destinations,
    and full historical backfill scan dashboard).
    """

    closed = pyqtSignal()
    _state_loaded = pyqtSignal(dict)
    _op_finished = pyqtSignal(dict)
    _OW = 590

    def __init__(self, parent=None):
        super().__init__(parent)
        import threading
        from PyQt6.QtCore import QTimer
        from PyQt6.QtWidgets import QFileDialog, QFrame, QLineEdit, QProgressBar, QScrollArea

        self._threading = threading
        self._QFileDialog = QFileDialog
        self._busy = False

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setStyleSheet(f"""
            TelegramMonitorOverlay {{
                background: rgba(10, 4, 0, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)
        self.setFixedWidth(self._OW)
        self.setMaximumHeight(680)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        title = QLabel("📡  TELEGRAM 24/7 MONITOR")
        title.setFont(hud_font(11, QFont.Weight.Bold))
        title.setStyleSheet(f"color: {C.ACC}; background: transparent;")
        hdr.addWidget(title)
        hdr.addStretch()

        btn_close = QPushButton("✕")
        btn_close.setFixedSize(26, 26)
        btn_close.setFont(hud_font(10, QFont.Weight.Bold))
        btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        btn_close.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {C.TEXT_DIM}; border: 1px solid {C.BORDER}; border-radius: 3px; }}"
            f"QPushButton:hover {{ color: {C.TEXT}; border-color: {C.ACC}; }}"
        )
        btn_close.clicked.connect(self._do_close)
        hdr.addWidget(btn_close)
        root.addLayout(hdr)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; }")
        body_w = QWidget()
        body_w.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body_w)
        lay.setContentsMargins(2, 2, 6, 2)
        lay.setSpacing(10)

        def _sec_hdr(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setFont(hud_font(9, QFont.Weight.Bold))
            lbl.setStyleSheet(f"color: {C.ACC}; background: transparent;")
            return lbl

        def _hint(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setWordWrap(True)
            lbl.setFont(hud_font(8))
            lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
            return lbl

        def _input(placeholder: str = "", password: bool = False) -> QLineEdit:
            ed = QLineEdit()
            ed.setPlaceholderText(placeholder)
            if password:
                ed.setEchoMode(QLineEdit.EchoMode.Password)
            ed.setFixedHeight(28)
            ed.setFont(hud_font(9))
            ed.setStyleSheet(
                f"QLineEdit {{ background: rgba(25, 10, 0, 210); color: {C.TEXT}; "
                f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 2px 6px; }}"
                f"QLineEdit:focus {{ border-color: {C.ACC}; }}"
            )
            return ed

        def _btn(label: str, accent: bool = False) -> QPushButton:
            b = QPushButton(label)
            b.setFixedHeight(28)
            b.setFont(hud_font(8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            col = C.ACC if accent else C.TEXT
            brd = C.ACC if accent else C.BORDER
            b.setStyleSheet(
                f"QPushButton {{ background: transparent; color: {col}; border: 1px solid {brd}; border-radius: 3px; padding: 0 8px; }}"
                f"QPushButton:hover {{ background: rgba(255, 107, 0, 35); border-color: {C.ACC}; }}"
                f"QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}"
            )
            return b

        def _card_label(initial: str) -> QLabel:
            lbl = QLabel(initial)
            lbl.setWordWrap(True)
            lbl.setFont(hud_font(8))
            lbl.setStyleSheet(
                f"color: {C.TEXT_MED}; background: rgba(255, 107, 0, 12); "
                f"border: 1px solid {C.BORDER}; border-radius: 4px; padding: 8px;"
            )
            return lbl

        # 1. Service & Startup Status
        lay.addWidget(_sec_hdr("BACKGROUND SERVICE & WINDOWS STARTUP"))
        self._status_lbl = _card_label("Loading independent service status...")
        lay.addWidget(self._status_lbl)

        svc_row = QHBoxLayout(); svc_row.setSpacing(6)
        self._btn_start = _btn("START SERVICE", accent=True)
        self._btn_stop = _btn("STOP SERVICE")
        self._btn_startup = _btn("ENABLE STARTUP")
        self._btn_refresh = _btn("REFRESH")
        self._btn_start.clicked.connect(lambda: self._run_op("start"))
        self._btn_stop.clicked.connect(lambda: self._run_op("stop"))
        self._btn_startup.clicked.connect(self._toggle_startup)
        self._btn_refresh.clicked.connect(self._refresh)
        svc_row.addWidget(self._btn_start)
        svc_row.addWidget(self._btn_stop)
        svc_row.addWidget(self._btn_startup)
        svc_row.addWidget(self._btn_refresh)
        lay.addLayout(svc_row)

        # 2A. GitHub Links TXT Destination
        lay.addWidget(_sec_hdr("GITHUB LINKS TXT DESTINATION"))
        lay.addWidget(_hint(
            "Saves only GitHub repository, Gist, and legitimate GitHub subdomain URLs. "
            "Preserves pre-existing file contents; zero sender info."
        ))

        gh_folder_row = QHBoxLayout(); gh_folder_row.setSpacing(6)
        self._github_folder = _input("Select GitHub links folder...")
        self._btn_browse_github = _btn("BROWSE FOLDER")
        self._btn_browse_github.clicked.connect(lambda: self._browse_folder(self._github_folder, "Select Folder for GitHub Links TXT"))
        gh_folder_row.addWidget(self._github_folder, 1)
        gh_folder_row.addWidget(self._btn_browse_github)
        lay.addLayout(gh_folder_row)

        gh_file_row = QHBoxLayout(); gh_file_row.setSpacing(6)
        self._github_filename = _input("GitHub .txt filename (user-defined)")
        self._btn_save_github = _btn("SAVE DESTINATION", accent=True)
        self._btn_save_github.clicked.connect(lambda: self._save_category_destination("github", self._github_folder, self._github_filename))
        gh_file_row.addWidget(self._github_filename, 1)
        gh_file_row.addWidget(self._btn_save_github)
        lay.addLayout(gh_file_row)

        self._github_info_lbl = _hint("GitHub TXT: (not configured)   |   Saved Links: 0")
        lay.addWidget(self._github_info_lbl)

        # 2B. Google Drive Links TXT Destination
        lay.addWidget(_sec_hdr("GOOGLE DRIVE LINKS TXT DESTINATION"))
        lay.addWidget(_hint(
            "Saves only Google Drive files, folders, Docs, Sheets, and Slides URLs. "
            "Never mixes with GitHub or unrelated links."
        ))

        gd_folder_row = QHBoxLayout(); gd_folder_row.setSpacing(6)
        self._gdrive_folder = _input("Select Google Drive links folder...")
        self._btn_browse_gdrive = _btn("BROWSE FOLDER")
        self._btn_browse_gdrive.clicked.connect(lambda: self._browse_folder(self._gdrive_folder, "Select Folder for Google Drive Links TXT"))
        gd_folder_row.addWidget(self._gdrive_folder, 1)
        gd_folder_row.addWidget(self._btn_browse_gdrive)
        lay.addLayout(gd_folder_row)

        gd_file_row = QHBoxLayout(); gd_file_row.setSpacing(6)
        self._gdrive_filename = _input("Google Drive .txt filename (user-defined)")
        self._btn_save_gdrive = _btn("SAVE DESTINATION", accent=True)
        self._btn_save_gdrive.clicked.connect(lambda: self._save_category_destination("google_drive", self._gdrive_folder, self._gdrive_filename))
        gd_file_row.addWidget(self._gdrive_filename, 1)
        gd_file_row.addWidget(self._btn_save_gdrive)
        lay.addLayout(gd_file_row)

        self._gdrive_info_lbl = _hint("Google Drive TXT: (not configured)   |   Saved Links: 0")
        lay.addWidget(self._gdrive_info_lbl)

        # Backwards-compatible attribute aliases for general inspection
        self._txt_folder = self._github_folder
        self._txt_filename = self._github_filename

        # 3. Full Historical Telegram Link Scanner & Dashboard
        lay.addWidget(_sec_hdr("FULL HISTORICAL TELEGRAM SCAN"))
        lay.addWidget(_hint(
            "Backfills older messages across every accessible chat, group, and channel without "
            "stopping live monitoring or duplicating existing links."
        ))

        self._scan_bar = QProgressBar()
        self._scan_bar.setRange(0, 100)
        self._scan_bar.setValue(0)
        self._scan_bar.setTextVisible(True)
        self._scan_bar.setFixedHeight(16)
        self._scan_bar.setFont(hud_font(8, QFont.Weight.Bold))
        self._scan_bar.setStyleSheet(
            f"QProgressBar {{ background: rgba(25, 10, 0, 210); color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; text-align: center; }}"
            f"QProgressBar::chunk {{ background: {C.ACC}; }}"
        )
        lay.addWidget(self._scan_bar)

        self._scan_stats_lbl = _card_label(
            "Scan Status: idle   |   Chats: 0 / 0\n"
            "Messages Scanned: 0   |   Duplicates Skipped: 0\n"
            "GitHub Found: 0   |   Google Drive Found: 0\n"
            "Current Chat: -"
        )
        lay.addWidget(self._scan_stats_lbl)

        scan_row = QHBoxLayout(); scan_row.setSpacing(6)
        self._btn_scan_all = _btn("SCAN ALL HISTORICAL LINKS", accent=True)
        self._btn_scan_pause = _btn("PAUSE")
        self._btn_scan_resume = _btn("RESUME")
        self._btn_scan_all.clicked.connect(lambda: self._run_op("scan_start"))
        self._btn_scan_pause.clicked.connect(lambda: self._run_op("scan_pause"))
        self._btn_scan_resume.clicked.connect(lambda: self._run_op("scan_resume"))
        scan_row.addWidget(self._btn_scan_all, 2)
        scan_row.addWidget(self._btn_scan_pause, 1)
        scan_row.addWidget(self._btn_scan_resume, 1)
        lay.addLayout(scan_row)

        # 4. Official Telegram Session Auth (DPAPI encrypted)
        lay.addWidget(_sec_hdr("TELEGRAM ACCOUNT SESSION (DPAPI ENCRYPTED)"))
        lay.addWidget(_hint(
            "Sign in with your own my.telegram.org API ID, API Hash, and phone number. "
            "Credentials stay encrypted on this device; only accessible chats are monitored."
        ))

        cred_row = QHBoxLayout(); cred_row.setSpacing(6)
        self._api_id = _input("API ID")
        self._api_hash = _input("API Hash", password=True)
        cred_row.addWidget(self._api_id, 1)
        cred_row.addWidget(self._api_hash, 2)
        lay.addLayout(cred_row)

        phone_row = QHBoxLayout(); phone_row.setSpacing(6)
        self._phone = _input("Phone (+countrycode...)")
        self._btn_send_code = _btn("SEND CODE", accent=True)
        self._btn_send_code.clicked.connect(self._send_code)
        phone_row.addWidget(self._phone, 1)
        phone_row.addWidget(self._btn_send_code)
        lay.addLayout(phone_row)

        code_row = QHBoxLayout(); code_row.setSpacing(6)
        self._otp = _input("Verification code")
        self._btn_verify_code = _btn("VERIFY CODE")
        self._btn_verify_code.clicked.connect(self._verify_code)
        self._tfa = _input("2FA password (if set)", password=True)
        self._btn_verify_2fa = _btn("VERIFY 2FA")
        self._btn_verify_2fa.clicked.connect(self._verify_2fa)
        code_row.addWidget(self._otp, 1)
        code_row.addWidget(self._btn_verify_code)
        code_row.addWidget(self._tfa, 1)
        code_row.addWidget(self._btn_verify_2fa)
        lay.addLayout(code_row)

        logout_row = QHBoxLayout(); logout_row.setSpacing(6)
        logout_row.addStretch()
        self._btn_logout = _btn("LOGOUT SESSION")
        self._btn_logout.clicked.connect(lambda: self._run_op("logout"))
        logout_row.addWidget(self._btn_logout)
        lay.addLayout(logout_row)

        scroll.setWidget(body_w)
        root.addWidget(scroll, 1)

        self._msg_lbl = QLabel("")
        self._msg_lbl.setWordWrap(True)
        self._msg_lbl.setFont(hud_font(8))
        self._msg_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        root.addWidget(self._msg_lbl)

        self._startup_installed = False
        self._poll_timer = QTimer(self)
        self._poll_timer.setInterval(2000)
        self._poll_timer.timeout.connect(self._refresh)

        self._state_loaded.connect(self._apply_state)
        self._op_finished.connect(self._on_op_done)
        self._refresh()

    def _do_close(self):
        self._poll_timer.stop()
        self.hide()
        self.closed.emit()

    def hideEvent(self, e):
        self._poll_timer.stop()
        super().hideEvent(e)

    def _browse_folder(self, target_edit, caption: str):
        start_dir = target_edit.text().strip() or ""
        picked = self._QFileDialog.getExistingDirectory(self, caption, start_dir)
        if picked:
            target_edit.setText(picked)

    def _set_busy(self, busy: bool, msg: str = "") -> None:
        self._busy = busy
        for b in (
            self._btn_start, self._btn_stop, self._btn_startup, self._btn_refresh,
            self._btn_save_github, self._btn_save_gdrive,
            self._btn_scan_all, self._btn_scan_pause, self._btn_scan_resume,
            self._btn_send_code, self._btn_verify_code,
            self._btn_verify_2fa, self._btn_logout,
        ):
            b.setEnabled(not busy)
        if msg:
            self._msg_lbl.setText(msg)

    def _refresh(self):
        def _job():
            from core.telegram.ipc import TelegramIPCClient
            from core.telegram.security import SecretStore, get_data_dir
            from core.telegram.startup import get_startup_status
            from core.telegram.storage import TelegramIntelStore
            from memory.config_manager import get_telegram_monitor_config

            d = get_data_dir()
            ipc = TelegramIPCClient(d)
            startup = get_startup_status()
            cfg = get_telegram_monitor_config()
            creds = SecretStore(d).get_credentials()
            running = False
            health: dict = {}
            alerts: list = []
            hist_scan: dict = {}
            try:
                if ipc.is_running():
                    running = True
                    health = ipc.health()
                    alerts = ipc.get_alerts(ack=False, limit=3)
                    hist_scan = (health.get("status") or {}).get("historical_scan") or {}
                else:
                    hist_scan = TelegramIntelStore(d / "telegram_intel.db").get_historical_scan_state()
            except Exception:
                pass
            self._state_loaded.emit({
                "running": running,
                "health": health,
                "alerts": alerts,
                "historical_scan": hist_scan,
                "startup": startup,
                "config": cfg,
                "has_creds": bool(creds.get("api_id") and creds.get("api_hash")),
                "has_session": bool(creds.get("session_string")),
                "phone": creds.get("phone") or "",
                "api_id": str(creds.get("api_id") or "") if creds.get("api_id") else "",
            })

        self._threading.Thread(target=_job, daemon=True).start()

    def _apply_state(self, data: dict) -> None:
        running = bool(data.get("running"))
        health = data.get("health") or {}
        st = health.get("status") or {}
        startup = data.get("startup") or {}
        cfg = data.get("config") or {}
        alerts = data.get("alerts") or []
        scan = st.get("historical_scan") or data.get("historical_scan") or {}

        self._startup_installed = bool(startup.get("installed"))
        self._btn_startup.setText(
            "DISABLE STARTUP" if self._startup_installed else "ENABLE STARTUP"
        )
        self._btn_start.setEnabled((not self._busy) and (not running))
        self._btn_stop.setEnabled((not self._busy) and running)

        if not self._github_folder.hasFocus() and not self._github_folder.text().strip():
            if cfg.get("github_txt_folder"):
                self._github_folder.setText(str(cfg["github_txt_folder"]))
        if not self._github_filename.hasFocus() and not self._github_filename.text().strip():
            if cfg.get("github_txt_filename"):
                self._github_filename.setText(str(cfg["github_txt_filename"]))
        if not self._gdrive_folder.hasFocus() and not self._gdrive_folder.text().strip():
            if cfg.get("gdrive_txt_folder"):
                self._gdrive_folder.setText(str(cfg["gdrive_txt_folder"]))
        if not self._gdrive_filename.hasFocus() and not self._gdrive_filename.text().strip():
            if cfg.get("gdrive_txt_filename"):
                self._gdrive_filename.setText(str(cfg["gdrive_txt_filename"]))
        if not self._api_id.hasFocus() and not self._api_id.text().strip() and data.get("api_id"):
            self._api_id.setText(str(data["api_id"]))
        if not self._phone.hasFocus() and not self._phone.text().strip() and data.get("phone"):
            self._phone.setText(str(data["phone"]))

        auth_state = st.get("auth_state") or ("authorized (cached)" if data.get("has_session") else "unconfigured")
        conn_state = st.get("connection_state") or ("running" if running else "stopped")
        stats = st.get("stats") or {}
        user = st.get("user") or {}
        uname = user.get("username") or user.get("first_name") or user.get("phone") or ""
        from pathlib import Path

        gh_path = st.get("github_txt_path") or (
            str(Path(cfg["github_txt_folder"]) / cfg["github_txt_filename"])
            if cfg.get("github_txt_folder") and cfg.get("github_txt_filename")
            else "(not configured)"
        )
        gd_path = st.get("gdrive_txt_path") or (
            str(Path(cfg["gdrive_txt_folder"]) / cfg["gdrive_txt_filename"])
            if cfg.get("gdrive_txt_folder") and cfg.get("gdrive_txt_filename")
            else "(not configured)"
        )
        gh_saved = int(st.get("github_saved_links", stats.get("github_exported_links", 0)) or 0)
        gd_saved = int(st.get("gdrive_saved_links", stats.get("gdrive_exported_links", 0)) or 0)

        self._github_info_lbl.setText(f"GitHub TXT: {gh_path}   |   Saved Links: {gh_saved}")
        self._gdrive_info_lbl.setText(f"Google Drive TXT: {gd_path}   |   Saved Links: {gd_saved}")

        lines = [
            f"Service: {'RUNNING (PID ' + str(health.get('pid')) + ')' if running else 'STOPPED'}   |   Windows Startup: {'ENABLED' if self._startup_installed else 'DISABLED'}",
            f"Auth: {auth_state}" + (f" (@{uname})" if uname else "") + f"   |   Connection: {conn_state}",
            f"Indexed: {stats.get('indexed_messages', 0)} msgs   |   GitHub Saved: {gh_saved}   |   Google Drive Saved: {gd_saved}   |   Downloads: {stats.get('verified_downloads', 0)}",
        ]
        if st.get("last_error"):
            lines.append(f"Last Error: {st['last_error']}")
        elif alerts:
            lines.append(f"Alert [{alerts[0].get('code')}]: {alerts[0].get('message')}")
        self._status_lbl.setText("\n".join(lines))

        # Historical scan dashboard update
        s_status = str(scan.get("status") or "idle")
        total_chats = int(scan.get("total_chats") or 0)
        chats_scanned = int(scan.get("chats_scanned") or 0)
        msgs_scanned = int(scan.get("messages_scanned") or 0)
        gh_found = int(scan.get("github_links_found") or 0)
        gd_found = int(scan.get("gdrive_links_found") or 0)
        dups = int(scan.get("duplicate_links_skipped") or 0)
        cur_chat = str(scan.get("current_chat_title") or "-")
        pct = float(scan.get("progress_pct") or 0.0)

        if s_status == "running" and total_chats == 0:
            self._scan_bar.setRange(0, 0)
        else:
            self._scan_bar.setRange(0, 100)
            self._scan_bar.setValue(int(round(pct)))

        self._scan_stats_lbl.setText(
            f"Scan Status: {s_status.upper()}   |   Chats: {chats_scanned} / {total_chats} ({pct}%)\n"
            f"Messages Scanned: {msgs_scanned}   |   Duplicates Skipped: {dups}\n"
            f"GitHub Found: {gh_found} (Saved: {gh_saved})   |   Google Drive Found: {gd_found} (Saved: {gd_saved})\n"
            f"Current Chat: {cur_chat}"
        )

        self._btn_scan_all.setEnabled((not self._busy) and s_status != "running")
        self._btn_scan_pause.setEnabled((not self._busy) and s_status == "running")
        self._btn_scan_resume.setEnabled((not self._busy) and s_status == "paused")

        if s_status == "running" and self.isVisible():
            if not self._poll_timer.isActive():
                self._poll_timer.start()
        elif self._poll_timer.isActive():
            self._poll_timer.stop()

    def _on_op_done(self, res: dict) -> None:
        self._set_busy(False)
        msg = str(res.get("message") or res.get("error") or ("Done." if res.get("ok") else "Operation failed."))
        self._msg_lbl.setStyleSheet(
            f"color: {C.ACC if res.get('ok') else '#ff5555'}; background: transparent;"
        )
        self._msg_lbl.setText(msg)
        self._refresh()

    def _toggle_startup(self):
        self._run_op("uninstall_startup" if self._startup_installed else "install_startup")

    def _save_category_destination(self, category: str, folder_edit, file_edit):
        folder = folder_edit.text().strip()
        filename = file_edit.text().strip()
        if not folder or not filename:
            self._msg_lbl.setText(f"Enter both destination folder and .txt filename for {category} links.")
            return
        self._run_op("save_txt", {"category": category, "folder": folder, "filename": filename})

    def _send_code(self):
        api_id = self._api_id.text().strip()
        api_hash = self._api_hash.text().strip()
        phone = self._phone.text().strip()
        if not api_id or not api_hash or not phone:
            self._msg_lbl.setText("Enter API ID, API Hash, and Phone number first.")
            return
        self._run_op("auth_start", {"api_id": api_id, "api_hash": api_hash, "phone": phone})

    def _verify_code(self):
        code = self._otp.text().strip()
        if not code:
            self._msg_lbl.setText("Enter the verification code sent to your Telegram account.")
            return
        self._run_op("auth_code", {"code": code})

    def _verify_2fa(self):
        pwd = self._tfa.text()
        if not pwd:
            self._msg_lbl.setText("Enter your Telegram 2FA password.")
            return
        self._run_op("auth_2fa", {"password": pwd})

    def _run_op(self, op: str, payload: dict | None = None):
        self._set_busy(True, "Working...")
        args = dict(payload or {})

        def _job():
            try:
                from core.telegram.ipc import TelegramIPCClient
                from core.telegram.security import SecretStore, get_data_dir
                from core.telegram.service import configure_destination_persistent
                from core.telegram.startup import (
                    install_windows_startup,
                    start_service_process,
                    stop_service_process,
                    uninstall_windows_startup,
                )

                d = get_data_dir()
                ipc = TelegramIPCClient(d)

                if op == "start":
                    r = start_service_process(d)
                    msg = f"Service running (PID {r.get('pid')})." if r.get("ok") else r.get("error")
                    self._op_finished.emit({"ok": bool(r.get("ok")), "message": msg})
                elif op == "stop":
                    r = stop_service_process(d)
                    msg = "Background service stopped." if r.get("ok") else r.get("error")
                    self._op_finished.emit({"ok": bool(r.get("ok")), "message": msg})
                elif op == "install_startup":
                    r = install_windows_startup(d)
                    msg = "Windows auto-start enabled for Telegram monitor." if r.get("ok") else (r.get("error") or "Failed enabling startup.")
                    self._op_finished.emit({"ok": bool(r.get("ok")), "message": msg})
                elif op == "uninstall_startup":
                    r = uninstall_windows_startup()
                    self._op_finished.emit({"ok": bool(r.get("ok")), "message": "Windows auto-start disabled."})
                elif op == "save_txt":
                    res = configure_destination_persistent(
                        d,
                        folder=args["folder"],
                        filename=args["filename"],
                        category=args.get("category", "general"),
                    )
                    self._op_finished.emit({
                        "ok": bool(res.get("ok", True)),
                        "message": f"{res.get('category', 'TXT')} destination saved: {res.get('txt_path')}",
                    })
                elif op == "scan_start":
                    if not ipc.is_running():
                        sr = start_service_process(d)
                        if not sr.get("ok"):
                            self._op_finished.emit({"ok": False, "error": sr.get("error")})
                            return
                    res = ipc.scan_start(force=bool(args.get("force", False)))
                    msg = (
                        res.get("message")
                        or ("Historical scan started across accessible chats." if res.get("ok") else res.get("error"))
                    )
                    self._op_finished.emit({"ok": bool(res.get("ok")), "message": msg})
                elif op == "scan_pause":
                    res = ipc.scan_pause()
                    self._op_finished.emit({
                        "ok": bool(res.get("ok")),
                        "message": "Historical scan paused cleanly." if res.get("ok") else res.get("error"),
                    })
                elif op == "scan_resume":
                    if not ipc.is_running():
                        sr = start_service_process(d)
                        if not sr.get("ok"):
                            self._op_finished.emit({"ok": False, "error": sr.get("error")})
                            return
                    res = ipc.scan_resume()
                    self._op_finished.emit({
                        "ok": bool(res.get("ok")),
                        "message": res.get("message") or ("Historical scan resumed." if res.get("ok") else res.get("error")),
                    })
                elif op == "auth_start":
                    if not ipc.is_running():
                        sr = start_service_process(d)
                        if not sr.get("ok"):
                            self._op_finished.emit({"ok": False, "error": sr.get("error")})
                            return
                    res = ipc.auth_start(args["api_id"], args["api_hash"], args["phone"])
                    self._op_finished.emit({
                        "ok": bool(res.get("ok")),
                        "message": f"Auth state: {res.get('auth_state')}" if res.get("ok") else res.get("error"),
                    })
                elif op == "auth_code":
                    res = ipc.auth_verify_code(args["code"])
                    self._op_finished.emit({
                        "ok": bool(res.get("ok")),
                        "message": f"Auth state: {res.get('auth_state')}" if res.get("ok") else res.get("error"),
                    })
                elif op == "auth_2fa":
                    res = ipc.auth_verify_2fa(args["password"])
                    self._op_finished.emit({
                        "ok": bool(res.get("ok")),
                        "message": f"Auth state: {res.get('auth_state')}" if res.get("ok") else res.get("error"),
                    })
                elif op == "logout":
                    if ipc.is_running():
                        res = ipc.auth_logout(clear_api_creds=False)
                        self._op_finished.emit({"ok": bool(res.get("ok")), "message": "Telegram session logged out."})
                    else:
                        SecretStore(d).clear_session(clear_api_creds=False)
                        self._op_finished.emit({"ok": True, "message": "Cached Telegram session cleared."})
            except Exception as exc:
                self._op_finished.emit({"ok": False, "error": str(exc)})

        self._threading.Thread(target=_job, daemon=True).start()


# =============================================================================
#  Live Screen Sharing & AI Computer Control Panel
# =============================================================================

class LiveScreenOverlay(QWidget):
    """Futuristic cyan/blue HUD control panel for Live Screen Sharing & AI Control."""

    closed = pyqtSignal()
    _state_sig = pyqtSignal(object)
    _sources_sig = pyqtSignal(object)
    _preview_sig = pyqtSignal(bytes)
    _task_msg_sig = pyqtSignal(object)

    def __init__(self, parent=None, *, player=None, ui_owner=None):
        super().__init__(parent)
        self._player = player or ui_owner
        self._source_mode = "screen"
        self._catalog: dict = {"screens": [], "windows": [], "tabs": []}
        self._unsub_state = None
        self._unsub_preview = None

        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedSize(780, 620)
        self.setStyleSheet(f"""
            LiveScreenOverlay {{
                background: rgba(0, 6, 10, 246);
                border: 1px solid {C.BORDER_B};
                border-radius: 6px;
            }}
        """)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(8)

        # Header
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title_lbl = QLabel("◈  LIVE SCREEN SHARING & AI COMPUTER CONTROL")
        title_lbl.setFont(hud_font(11, QFont.Weight.Bold))
        title_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(title_lbl)

        self._hdr_badge = QLabel("OFF · PRIVACY SAFE")
        self._hdr_badge.setFont(hud_font(8, QFont.Weight.Bold))
        self._hdr_badge.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: rgba(0, 212, 255, 14); "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 3px 8px;"
        )
        hdr.addWidget(self._hdr_badge)
        hdr.addStretch()

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(26, 26)
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {C.TEXT_DIM}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; }}"
            f"QPushButton:hover {{ color: {C.PRI}; border-color: {C.PRI}; }}"
        )
        close_btn.clicked.connect(self._do_close)
        hdr.addWidget(close_btn)
        root.addLayout(hdr)

        def _sec(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setFont(hud_font(8, QFont.Weight.Bold))
            lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; letter-spacing: 1.5px;")
            return lbl

        def _btn(label: str, accent: str = "dim") -> QPushButton:
            b = QPushButton(label)
            b.setFixedHeight(30)
            b.setFont(hud_font(8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            if accent == "pri":
                b.setStyleSheet(
                    f"QPushButton {{ background: rgba(0, 212, 255, 28); color: {C.PRI}; "
                    f"border: 1px solid {C.PRI}; border-radius: 4px; padding: 0 12px; }}"
                    f"QPushButton:hover {{ background: rgba(0, 212, 255, 55); }}"
                    f"QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}"
                )
            elif accent == "danger":
                b.setStyleSheet(
                    f"QPushButton {{ background: rgba(255, 51, 85, 34); color: {C.RED}; "
                    f"border: 1px solid {C.RED}; border-radius: 4px; padding: 0 12px; }}"
                    f"QPushButton:hover {{ background: rgba(255, 51, 85, 70); }}"
                    f"QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; }}"
                )
            else:
                b.setStyleSheet(
                    f"QPushButton {{ background: transparent; color: {C.TEXT}; "
                    f"border: 1px solid {C.BORDER}; border-radius: 4px; padding: 0 10px; }}"
                    f"QPushButton:hover {{ border-color: {C.PRI}; color: {C.PRI}; }}"
                    f"QPushButton:checked {{ background: rgba(0, 212, 255, 30); border-color: {C.PRI}; color: {C.PRI}; }}"
                )
            return b

        # Main scroll body
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")
        body_w = QWidget()
        body_w.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body_w)
        lay.setContentsMargins(0, 2, 4, 2)
        lay.setSpacing(8)

        # 1. Share Source Picker
        lay.addWidget(_sec("SHARE SOURCE SELECTION"))
        mode_row = QHBoxLayout()
        mode_row.setSpacing(6)
        self._btn_mode_screen = _btn("ENTIRE SCREEN")
        self._btn_mode_window = _btn("APPLICATION WINDOW")
        self._btn_mode_tab = _btn("BROWSER TAB")
        for b, mode_key in (
            (self._btn_mode_screen, "screen"),
            (self._btn_mode_window, "window"),
            (self._btn_mode_tab, "tab"),
        ):
            b.setCheckable(True)
            b.clicked.connect(lambda _=False, mk=mode_key: self._set_mode(mk))
            mode_row.addWidget(b, 1)
        self._btn_refresh_sources = _btn("↻ REFRESH")
        self._btn_refresh_sources.clicked.connect(self._reload_sources)
        mode_row.addWidget(self._btn_refresh_sources)
        lay.addLayout(mode_row)

        src_row = QHBoxLayout()
        src_row.setSpacing(8)
        self._source_combo = QComboBox()
        self._source_combo.setFixedHeight(30)
        self._source_combo.setFont(hud_font(9))
        self._source_combo.setStyleSheet(
            f"QComboBox {{ background: #000d14; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 4px; padding: 2px 8px; }}"
            f"QComboBox:focus {{ border-color: {C.PRI}; }}"
            f"QComboBox QAbstractItemView {{ background: #011019; color: {C.TEXT}; selection-background-color: rgba(0, 212, 255, 45); }}"
        )
        src_row.addWidget(self._source_combo, 1)

        self._btn_share_start = _btn("▶  SHARE SCREEN", "pri")
        self._btn_share_stop = _btn("■  STOP SHARING", "danger")
        self._btn_share_start.clicked.connect(self._start_sharing_clicked)
        self._btn_share_stop.clicked.connect(self._stop_sharing_clicked)
        src_row.addWidget(self._btn_share_start)
        src_row.addWidget(self._btn_share_stop)
        lay.addLayout(src_row)

        self._tab_note_lbl = QLabel("")
        self._tab_note_lbl.setWordWrap(True)
        self._tab_note_lbl.setFont(hud_font(8))
        self._tab_note_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addWidget(self._tab_note_lbl)

        # 2. Split Preview + Live Telemetry
        mid_row = QHBoxLayout()
        mid_row.setSpacing(10)

        self._preview_lbl = QLabel("NO SIGNAL\nSCREEN SHARING OFF\n(Zero Idle Capture)")
        self._preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_lbl.setFixedSize(310, 185)
        self._preview_lbl.setFont(hud_font(8, QFont.Weight.Bold))
        self._preview_lbl.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: #00080d; "
            f"border: 1px solid {C.BORDER}; border-radius: 4px;"
        )
        mid_row.addWidget(self._preview_lbl)

        info_box = QFrame()
        info_box.setStyleSheet(
            f"QFrame {{ background: rgba(0, 212, 255, 8); border: 1px solid {C.BORDER}; border-radius: 4px; }}"
        )
        info_lay = QVBoxLayout(info_box)
        info_lay.setContentsMargins(10, 8, 10, 8)
        info_lay.setSpacing(4)

        def _kv(title: str) -> QLabel:
            w = QLabel(f"{title}: --")
            w.setWordWrap(True)
            w.setFont(hud_font(8))
            w.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent; border: none;")
            info_lay.addWidget(w)
            return w

        self._lbl_perm = _kv("Permission")
        self._lbl_vision = _kv("Live Vision")
        self._lbl_control = _kv("Computer Control")
        self._lbl_app = _kv("Current App")
        self._lbl_stream_stats = _kv("Event Stream")
        info_lay.addStretch()
        mid_row.addWidget(info_box, 1)
        lay.addLayout(mid_row)

        # 3. Direct AI Computer Control Task Box
        lay.addWidget(_sec("AI COMPUTER CONTROL & TASK RUNNER"))
        task_row = QHBoxLayout()
        task_row.setSpacing(6)
        self._task_input = QLineEdit()
        self._task_input.setFixedHeight(30)
        self._task_input.setFont(hud_font(9))
        self._task_input.setPlaceholderText("Command on live screen (e.g. Click Save, Fill this form, Fix visible error...)")
        self._task_input.setStyleSheet(
            f"QLineEdit {{ background: #000d14; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 4px; padding: 2px 8px; }}"
            f"QLineEdit:focus {{ border-color: {C.PRI}; }}"
        )
        self._task_input.returnPressed.connect(self._run_task_clicked)
        task_row.addWidget(self._task_input, 1)

        self._btn_observe = _btn("OBSERVE SCREEN")
        self._btn_observe.clicked.connect(self._observe_clicked)
        self._btn_run_task = _btn("RUN TASK", "pri")
        self._btn_run_task.clicked.connect(self._run_task_clicked)
        task_row.addWidget(self._btn_observe)
        task_row.addWidget(self._btn_run_task)
        lay.addLayout(task_row)

        self._task_status_lbl = QLabel("Current Task: Idle")
        self._task_status_lbl.setFont(hud_font(8))
        self._task_status_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        lay.addWidget(self._task_status_lbl)

        self._task_progress = QProgressBar()
        self._task_progress.setRange(0, 100)
        self._task_progress.setValue(0)
        self._task_progress.setFixedHeight(10)
        self._task_progress.setTextVisible(False)
        self._task_progress.setStyleSheet(
            f"QProgressBar {{ background: #001018; border: 1px solid {C.BORDER}; border-radius: 3px; }}"
            f"QProgressBar::chunk {{ background: {C.PRI}; border-radius: 2px; }}"
        )
        lay.addWidget(self._task_progress)

        lay.addWidget(_sec("ACTION HISTORY & VERIFICATION LOG"))
        self._history_box = QTextEdit()
        self._history_box.setReadOnly(True)
        self._history_box.setMinimumHeight(110)
        self._history_box.setFont(hud_font(8))
        self._history_box.setStyleSheet(
            f"QTextEdit {{ background: #000910; color: {C.TEXT}; "
            f"border: 1px solid {C.BORDER}; border-radius: 4px; padding: 6px; }}"
        )
        lay.addWidget(self._history_box)

        scroll.setWidget(body_w)
        root.addWidget(scroll, 1)

        # Signal wiring
        self._state_sig.connect(self._apply_state)
        self._sources_sig.connect(self._apply_sources)
        self._preview_sig.connect(self._apply_preview)
        self._task_msg_sig.connect(self._on_task_msg)

        self._subscribe_live()
        self._set_mode("screen")
        self._reload_sources()

    def _subscribe_live(self) -> None:
        from core import live_screen
        mgr = live_screen.get_manager()
        if self._unsub_state is None:
            self._unsub_state = mgr.subscribe_state(lambda s: self._state_sig.emit(s))
        if self._unsub_preview is None:
            self._unsub_preview = mgr.subscribe_preview(lambda b: self._preview_sig.emit(b))

    def _unsubscribe_live(self) -> None:
        for attr in ("_unsub_state", "_unsub_preview"):
            unsub = getattr(self, attr, None)
            if unsub is not None:
                try:
                    unsub()
                except Exception:
                    pass
                setattr(self, attr, None)

    def _do_close(self) -> None:
        self._unsubscribe_live()
        self.hide()
        self.closed.emit()

    def hideEvent(self, event) -> None:
        self._unsubscribe_live()
        super().hideEvent(event)

    def _set_mode(self, mode: str) -> None:
        self._source_mode = mode
        self._btn_mode_screen.setChecked(mode == "screen")
        self._btn_mode_window.setChecked(mode == "window")
        self._btn_mode_tab.setChecked(mode == "tab")
        self._populate_combo()

    def _reload_sources(self) -> None:
        from core import live_screen
        threading.Thread(
            target=lambda: self._sources_sig.emit(live_screen.list_share_sources()),
            daemon=True,
            name="bcai-ls-sources",
        ).start()

    def _apply_sources(self, catalog: dict) -> None:
        if isinstance(catalog, dict):
            self._catalog = catalog
            note = str(catalog.get("tab_capability_note") or "")
            self._tab_note_lbl.setText(note if self._source_mode == "tab" else "")
        self._populate_combo()

    def _populate_combo(self) -> None:
        self._source_combo.clear()
        bucket_key = {"screen": "screens", "window": "windows", "tab": "tabs"}.get(self._source_mode, "screens")
        items = self._catalog.get(bucket_key, []) if isinstance(self._catalog, dict) else []
        self._tab_note_lbl.setText(
            str(self._catalog.get("tab_capability_note") or "") if self._source_mode == "tab" else ""
        )
        if not items:
            self._source_combo.addItem(f"(No active {self._source_mode} targets found)", None)
            return
        for item in items:
            label = f"{item.get('title') or item.get('source_id')}"
            app = item.get("app_name") or ""
            if app and app.lower() not in label.lower():
                label = f"[{app}] {label}"
            self._source_combo.addItem(label[:90], item)

    def _start_sharing_clicked(self) -> None:
        from core import live_screen
        data = self._source_combo.currentData()
        src = data if isinstance(data, dict) else {}
        mgr = live_screen.get_manager()
        threading.Thread(
            target=lambda: mgr.start_sharing(
                source_type=src.get("source_type") or self._source_mode,
                source_id=src.get("source_id") or "",
                title=src.get("title") or "",
                hwnd=int(src.get("hwnd") or 0),
                monitor_index=int(src.get("monitor_index") or 1),
                consent=True,
            ),
            daemon=True,
            name="bcai-ls-start",
        ).start()

    def _stop_sharing_clicked(self) -> None:
        from core import live_screen
        live_screen.get_manager().stop_sharing(reason="ui_stop_button")
        self._preview_lbl.setPixmap(QPixmap())
        self._preview_lbl.setText("NO SIGNAL\nSCREEN SHARING OFF\n(Zero Idle Capture)")

    def _observe_clicked(self) -> None:
        q = self._task_input.text().strip()
        from core import live_automation
        def _job():
            res = live_automation.observe_screen(question=q, use_vision=True)
            self._task_msg_sig.emit(res)
        threading.Thread(target=_job, daemon=True, name="bcai-ls-observe").start()

    def _run_task_clicked(self) -> None:
        goal = self._task_input.text().strip()
        if not goal:
            return
        from core import live_automation
        def _job():
            runner = live_automation.SmartTaskRunner(player=self._player)
            res = runner.execute_task(goal=goal)
            self._task_msg_sig.emit(res)
        threading.Thread(target=_job, daemon=True, name="bcai-ls-task").start()

    def _on_task_msg(self, payload: object) -> None:
        if not isinstance(payload, dict):
            return
        status = str(payload.get("status") or "")
        msg = (
            payload.get("reason")
            or payload.get("error")
            or payload.get("message")
            or ""
        )
        if status == "done" and payload.get("action") == "live_screen_observe":
            va = payload.get("vision_analysis") or {}
            ans = va.get("answer") or va.get("state_summary") or f"Observed {payload.get('active_window') or 'screen'}"
            self._task_status_lbl.setText(f"Observed: {str(ans)[:120]}")
        elif msg:
            self._task_status_lbl.setText(f"Task Status ({status}): {str(msg)[:120]}")

    def _apply_preview(self, jpeg_bytes: bytes) -> None:
        if not jpeg_bytes:
            return
        pix = QPixmap()
        if pix.loadFromData(jpeg_bytes):
            scaled = pix.scaled(
                self._preview_lbl.size(),
                Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
            self._preview_lbl.setPixmap(scaled)

    def _apply_state(self, snap: object) -> None:
        if not isinstance(snap, dict):
            return
        active = bool(snap.get("sharing_active"))
        if active:
            self._hdr_badge.setText("●  SCREEN SHARING ACTIVE")
            self._hdr_badge.setStyleSheet(
                f"color: {C.GREEN}; background: rgba(0, 255, 136, 20); "
                f"border: 1px solid {C.GREEN}; border-radius: 3px; padding: 3px 8px;"
            )
        else:
            self._hdr_badge.setText("OFF · PRIVACY SAFE")
            self._hdr_badge.setStyleSheet(
                f"color: {C.TEXT_DIM}; background: rgba(0, 212, 255, 14); "
                f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 3px 8px;"
            )
            self._preview_lbl.setPixmap(QPixmap())
            self._preview_lbl.setText("NO SIGNAL\nSCREEN SHARING OFF\n(Zero Idle Capture)")

        self._btn_share_stop.setEnabled(active)
        self._lbl_perm.setText(f"Permission: {snap.get('permission_status', 'OFF')}")
        self._lbl_vision.setText(f"Live Vision: {snap.get('vision_status', 'OFF')}")
        self._lbl_control.setText(f"Computer Control: {snap.get('control_status', 'IDLE')}")
        app_txt = snap.get("active_app") or "--"
        win_txt = snap.get("active_window_title") or ""
        self._lbl_app.setText(f"Current App: {app_txt}" + (f" ({win_txt[:36]})" if win_txt else ""))

        m = snap.get("metrics") or {}
        self._lbl_stream_stats.setText(
            f"Stream: tx {m.get('frames_transmitted', 0)} / skipped {m.get('frames_skipped_static', 0)}"
            + (f" · {m.get('resolution')}" if m.get("resolution") else "")
        )

        task = snap.get("current_task") or {}
        if task.get("goal"):
            self._task_status_lbl.setText(
                f"Task [{str(task.get('status', '')).upper()}]: {task.get('goal')} — {task.get('current_step') or ''}"[:120]
            )
            self._task_progress.setValue(int(task.get("progress_pct") or 0))
        else:
            self._task_progress.setValue(0)

        hist = snap.get("action_history") or []
        lines = []
        for item in hist[:20]:
            v_tag = " [VERIFIED]" if item.get("verified") else ""
            lines.append(
                f"[{item.get('timestamp', '--:--:--')}] {item.get('action', '')}({item.get('target', '')}) "
                f"-> {item.get('status', '')}{v_tag}: {item.get('detail', '')}"
            )
        self._history_box.setPlainText("\n".join(lines) if lines else "No computer control actions executed yet.")



# ── Live Screen Sharing & AI Computer Control Overlay ───────────────────────

class LiveScreenOverlay(QWidget):
    """Futuristic cyan/electric-blue Live Screen Sharing & AI Control HUD panel."""

    closed = pyqtSignal()
    _state_sig = pyqtSignal(object)
    _sources_sig = pyqtSignal(object)
    _task_result_sig = pyqtSignal(object)

    def __init__(self, parent=None, ui_owner=None):
        super().__init__(parent)
        self._ui_owner = ui_owner
        self._sources_catalog: dict[str, list[dict]] = {"screens": [], "windows": [], "tabs": []}
        self._selected_type = "screen"
        self._unsub_state = None
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedSize(760, 620)
        self.setStyleSheet(
            f"LiveScreenOverlay {{ background: rgba(0, 6, 10, 246); "
            f"border: 1px solid {C.BORDER_B}; border-radius: 6px; }}"
        )

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 14, 18, 14)
        root.setSpacing(10)

        # Header + Close
        hdr = QHBoxLayout()
        hdr.setSpacing(8)
        title_lbl = QLabel("◈  LIVE SCREEN SHARING  ·  AI COMPUTER CONTROL")
        title_lbl.setFont(hud_font(11, QFont.Weight.Bold))
        title_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        hdr.addWidget(title_lbl, 1)

        self._active_pill = QLabel("○ SHARE OFF · ZERO CAPTURE")
        self._active_pill.setFont(hud_font(8, QFont.Weight.Bold))
        self._active_pill.setStyleSheet(
            f"color: {C.TEXT_DIM}; background: rgba(0, 212, 255, 10); "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 3px 8px;"
        )
        hdr.addWidget(self._active_pill)

        close_btn = QPushButton("✕")
        close_btn.setFixedSize(26, 26)
        close_btn.setFont(hud_font(9, QFont.Weight.Bold))
        close_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        close_btn.setStyleSheet(
            f"QPushButton {{ background: transparent; color: {C.TEXT_DIM}; "
            f"border: 1px solid {C.BORDER}; border-radius: 3px; }}"
            f"QPushButton:hover {{ color: {C.RED}; border-color: {C.RED}; }}"
        )
        close_btn.clicked.connect(self._do_close)
        hdr.addWidget(close_btn)
        root.addLayout(hdr)

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setStyleSheet(f"color: {C.BORDER};")
        root.addWidget(sep)

        def _cyber_btn(text: str, accent: str = "PRI") -> QPushButton:
            b = QPushButton(text)
            b.setFixedHeight(30)
            b.setFont(hud_font(8, QFont.Weight.Bold))
            b.setCursor(Qt.CursorShape.PointingHandCursor)
            col = getattr(C, accent, C.PRI)
            b.setStyleSheet(
                f"QPushButton {{ background: rgba(0, 212, 255, 16); color: {col}; "
                f"border: 1px solid {col}; border-radius: 3px; padding: 0 10px; }}"
                f"QPushButton:hover {{ background: rgba(0, 212, 255, 36); color: {C.WHITE}; }}"
                f"QPushButton:disabled {{ color: {C.TEXT_DIM}; border-color: {C.BORDER}; background: transparent; }}"
            )
            return b

        def _sec_lbl(text: str) -> QLabel:
            lbl = QLabel(text)
            lbl.setFont(hud_font(8, QFont.Weight.Bold))
            lbl.setStyleSheet(f"color: {C.PRI}; background: transparent; padding-top: 2px;")
            return lbl

        # Scrollable content body
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setStyleSheet("background: transparent;")
        body = QWidget()
        body.setStyleSheet("background: transparent;")
        lay = QVBoxLayout(body)
        lay.setContentsMargins(2, 2, 6, 4)
        lay.setSpacing(8)

        # 1. Share Source Picker + Instant Start / Stop
        lay.addWidget(_sec_lbl("SHARE SOURCE SELECTION (EXPLICIT CONSENT REQUIRED)"))
        src_mode_row = QHBoxLayout()
        src_mode_row.setSpacing(6)
        self._tab_screen = _cyber_btn("ENTIRE SCREEN", "PRI")
        self._tab_window = _cyber_btn("APPLICATION WINDOW", "PRI")
        self._tab_browser = _cyber_btn("BROWSER TAB", "PRI")
        self._btn_refresh_sources = _cyber_btn("↻ REFRESH SOURCES", "TEXT")
        self._tab_screen.clicked.connect(lambda: self._switch_source_type("screen"))
        self._tab_window.clicked.connect(lambda: self._switch_source_type("window"))
        self._tab_browser.clicked.connect(lambda: self._switch_source_type("tab"))
        self._btn_refresh_sources.clicked.connect(self._load_sources_async)
        src_mode_row.addWidget(self._tab_screen)
        src_mode_row.addWidget(self._tab_window)
        src_mode_row.addWidget(self._tab_browser)
        src_mode_row.addStretch()
        src_mode_row.addWidget(self._btn_refresh_sources)
        lay.addLayout(src_mode_row)

        combo_row = QHBoxLayout()
        combo_row.setSpacing(8)
        self._source_combo = QComboBox()
        self._source_combo.setFixedHeight(30)
        self._source_combo.setFont(hud_font(9))
        self._source_combo.setStyleSheet(
            f"QComboBox {{ background: #010e15; color: {C.TEXT}; border: 1px solid {C.BORDER_B}; "
            f"border-radius: 3px; padding: 2px 8px; }}"
            f"QComboBox QAbstractItemView {{ background: #010d14; color: {C.TEXT}; "
            f"selection-background-color: {C.PRI_GHO}; border: 1px solid {C.BORDER_B}; }}"
        )
        self._btn_share_start = _cyber_btn("▶  SHARE SCREEN", "GREEN")
        self._btn_share_stop = _cyber_btn("■  STOP SHARING", "RED")
        self._btn_share_start.clicked.connect(self._on_start_sharing)
        self._btn_share_stop.clicked.connect(self._on_stop_sharing)
        combo_row.addWidget(self._source_combo, 1)
        combo_row.addWidget(self._btn_share_start)
        combo_row.addWidget(self._btn_share_stop)
        lay.addLayout(combo_row)

        self._source_note_lbl = QLabel(
            "Privacy Lock: Zero capture occurs while sharing is OFF. Select a source and click SHARE SCREEN."
        )
        self._source_note_lbl.setWordWrap(True)
        self._source_note_lbl.setFont(hud_font(8))
        self._source_note_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; background: transparent;")
        lay.addWidget(self._source_note_lbl)

        # 2. Split Preview + Live Status Telemetry
        mid_row = QHBoxLayout()
        mid_row.setSpacing(10)

        # Preview frame
        prev_card = QFrame()
        prev_card.setStyleSheet(
            f"QFrame {{ background: #00090f; border: 1px solid {C.BORDER}; border-radius: 4px; }}"
        )
        prev_card.setFixedSize(290, 174)
        prev_lay = QVBoxLayout(prev_card)
        prev_lay.setContentsMargins(4, 4, 4, 4)
        self._preview_lbl = QLabel("SCREEN SHARE INACTIVE\nFrame Buffer Empty")
        self._preview_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._preview_lbl.setWordWrap(True)
        self._preview_lbl.setFont(hud_font(8))
        self._preview_lbl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
        prev_lay.addWidget(self._preview_lbl, 1)
        mid_row.addWidget(prev_card)

        # Telemetry grid
        tel_card = QFrame()
        tel_card.setStyleSheet(
            f"QFrame {{ background: rgba(0, 212, 255, 8); border: 1px solid {C.BORDER}; border-radius: 4px; }}"
        )
        tel_lay = QVBoxLayout(tel_card)
        tel_lay.setContentsMargins(10, 8, 10, 8)
        tel_lay.setSpacing(5)

        def _stat_row(k: str) -> QLabel:
            row = QHBoxLayout()
            row.setSpacing(6)
            kl = QLabel(k)
            kl.setFont(hud_font(8, QFont.Weight.Bold))
            kl.setStyleSheet(f"color: {C.TEXT_DIM}; border: none; background: transparent;")
            kl.setFixedWidth(122)
            vl = QLabel("--")
            vl.setFont(hud_font(8, QFont.Weight.Bold))
            vl.setStyleSheet(f"color: {C.TEXT}; border: none; background: transparent;")
            vl.setWordWrap(True)
            row.addWidget(kl)
            row.addWidget(vl, 1)
            tel_lay.addLayout(row)
            return vl

        self._val_permission = _stat_row("PERMISSION")
        self._val_vision = _stat_row("LIVE VISION")
        self._val_control = _stat_row("AI CONTROL")
        self._val_app = _stat_row("ACTIVE APP")
        self._val_window = _stat_row("WINDOW / TAB")
        self._val_metrics = _stat_row("EVENT STREAM")
        mid_row.addWidget(tel_card, 1)
        lay.addLayout(mid_row)

        # 3. AI Computer Control Task Execution + Progress
        lay.addWidget(_sec_lbl("SMART TASK EXECUTION & VERIFICATION"))
        task_cmd_row = QHBoxLayout()
        task_cmd_row.setSpacing(6)
        self._task_input = QLineEdit()
        self._task_input.setFixedHeight(30)
        self._task_input.setFont(hud_font(9))
        self._task_input.setPlaceholderText("Command on shared screen (e.g. 'Observe visible errors' or 'Open Settings')...")
        self._task_input.setStyleSheet(
            f"QLineEdit {{ background: #010e15; color: {C.TEXT}; border: 1px solid {C.BORDER}; "
            f"border-radius: 3px; padding: 2px 8px; }}"
            f"QLineEdit:focus {{ border-color: {C.PRI}; }}"
        )
        self._task_input.returnPressed.connect(self._on_run_task)
        self._btn_run_task = _cyber_btn("⚡ RUN TASK", "PRI")
        self._btn_observe = _cyber_btn("👁 OBSERVE", "PRI")
        self._btn_run_task.clicked.connect(self._on_run_task)
        self._btn_observe.clicked.connect(self._on_observe)
        task_cmd_row.addWidget(self._task_input, 1)
        task_cmd_row.addWidget(self._btn_observe)
        task_cmd_row.addWidget(self._btn_run_task)
        lay.addLayout(task_cmd_row)

        prog_row = QHBoxLayout()
        prog_row.setSpacing(8)
        self._task_status_lbl = QLabel("Current Task: IDLE")
        self._task_status_lbl.setFont(hud_font(8, QFont.Weight.Bold))
        self._task_status_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._task_progress = QProgressBar()
        self._task_progress.setRange(0, 100)
        self._task_progress.setValue(0)
        self._task_progress.setFixedHeight(14)
        self._task_progress.setTextVisible(True)
        self._task_progress.setStyleSheet(
            f"QProgressBar {{ background: #010c12; border: 1px solid {C.BORDER}; "
            f"border-radius: 3px; color: {C.WHITE}; font-size: 8px; text-align: center; }}"
            f"QProgressBar::chunk {{ background: {C.PRI}; border-radius: 2px; }}"
        )
        prog_row.addWidget(self._task_status_lbl, 2)
        prog_row.addWidget(self._task_progress, 1)
        lay.addLayout(prog_row)

        # 4. Action History
        lay.addWidget(_sec_lbl("VERIFIED ACTION HISTORY"))
        self._history_box = QTextEdit()
        self._history_box.setReadOnly(True)
        self._history_box.setFixedHeight(112)
        self._history_box.setFont(hud_font(8))
        self._history_box.setStyleSheet(
            f"QTextEdit {{ background: #000a10; color: {C.TEXT}; border: 1px solid {C.BORDER}; "
            f"border-radius: 4px; padding: 6px; }}"
        )
        lay.addWidget(self._history_box)

        scroll.setWidget(body)
        root.addWidget(scroll, 1)

        self._msg_lbl = QLabel("")
        self._msg_lbl.setWordWrap(True)
        self._msg_lbl.setFont(hud_font(8))
        self._msg_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        root.addWidget(self._msg_lbl)

        self._state_sig.connect(self._apply_state)
        self._sources_sig.connect(self._apply_sources)
        self._task_result_sig.connect(self._on_task_result)

        self._poll_tmr = QTimer(self)
        self._poll_tmr.setInterval(450)
        self._poll_tmr.timeout.connect(self._poll_snapshot)

        self._load_sources_async()
        self._subscribe_manager()
        self._poll_tmr.start()

    def _subscribe_manager(self) -> None:
        try:
            from core import live_screen
            mgr = live_screen.get_manager()
            self._unsub_state = mgr.subscribe_state(
                lambda s: self._state_sig.emit(s) if not self.isHidden() else None
            )
            self._apply_state(mgr.snapshot(include_preview=True))
        except Exception as exc:
            self._msg_lbl.setText(f"Live screen manager unavailable: {exc}")

    def _poll_snapshot(self) -> None:
        if not self.isVisible():
            return
        try:
            from core import live_screen
            mgr = live_screen.get_manager()
            self._apply_state(mgr.snapshot(include_preview=mgr.is_sharing))
        except Exception:
            pass

    def _switch_source_type(self, stype: str) -> None:
        self._selected_type = stype
        for key, btn in (
            ("screen", self._tab_screen),
            ("window", self._tab_window),
            ("tab", self._tab_browser),
        ):
            active = (key == stype)
            bg = "rgba(0, 212, 255, 42)" if active else "rgba(0, 212, 255, 10)"
            brd = C.PRI if active else C.BORDER
            col = C.WHITE if active else C.TEXT_DIM
            btn.setStyleSheet(
                f"QPushButton {{ background: {bg}; color: {col}; border: 1px solid {brd}; "
                f"border-radius: 3px; padding: 0 10px; }}"
            )
        self._populate_combo()

    def _load_sources_async(self) -> None:
        def _worker():
            try:
                from core import live_screen
                self._sources_sig.emit(live_screen.list_share_sources())
            except Exception as exc:
                self._sources_sig.emit({"screens": [], "windows": [], "tabs": [], "error": str(exc)})

        threading.Thread(target=_worker, daemon=True, name="bcai-ls-sources").start()

    def _apply_sources(self, catalog: dict) -> None:
        self._sources_catalog = catalog or {"screens": [], "windows": [], "tabs": []}
        self._switch_source_type(self._selected_type)

    def _populate_combo(self) -> None:
        self._source_combo.clear()
        bucket_key = {"screen": "screens", "window": "windows", "tab": "tabs"}.get(self._selected_type, "screens")
        items = self._sources_catalog.get(bucket_key, [])
        if not items:
            self._source_combo.addItem(f"(No {self._selected_type} detected — click Refresh Sources)", None)
            self._source_note_lbl.setText(f"No {self._selected_type} target currently open.")
            return
        for it in items:
            label = f"{it.get('title', 'Unknown')} [{it.get('app_name', '')}]"
            self._source_combo.addItem(label, it)
        if self._selected_type == "tab":
            note = items[0].get("fallback_note") or (
                "Browser Tab mode attaches to live Managed Browser tabs or active open browser windows."
            )
            self._source_note_lbl.setText(note)
        elif self._selected_type == "window":
            self._source_note_lbl.setText("Captures the chosen application window directly via native Win32 surface.")
        else:
            self._source_note_lbl.setText("Captures the selected display monitor continuously via event-driven delta streaming.")

    def _on_start_sharing(self) -> None:
        src = self._source_combo.currentData()
        from core import live_screen
        mgr = live_screen.get_manager()
        res = mgr.start_sharing(
            source=src,
            source_type=self._selected_type,
            consent_granted=True,
            actor="user",
        )
        if res.get("ok"):
            self._msg_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
            self._msg_lbl.setText(f"Live Screen Sharing ACTIVE: {(res.get('source') or {}).get('title', '')}")
        else:
            self._msg_lbl.setStyleSheet(f"color: {C.RED}; background: transparent;")
            self._msg_lbl.setText(str(res.get("error") or "Failed starting live share."))
        self._apply_state(mgr.snapshot(include_preview=True))

    def _on_stop_sharing(self) -> None:
        from core import live_screen
        mgr = live_screen.get_manager()
        mgr.stop_sharing(reason="ui_stop_button")
        self._preview_lbl.setPixmap(QPixmap())
        self._preview_lbl.setText("SCREEN SHARE STOPPED\nFrame Buffers Cleared Immediately")
        self._msg_lbl.setStyleSheet(f"color: {C.TEXT_MED}; background: transparent;")
        self._msg_lbl.setText("Live screen capture terminated immediately.")
        self._apply_state(mgr.snapshot(include_preview=False))

    def _on_observe(self) -> None:
        self._btn_observe.setEnabled(False)
        self._msg_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._msg_lbl.setText("Observing live screen context...")

        def _worker():
            try:
                from core import live_automation
                res = live_automation.observe_screen(
                    question=self._task_input.text().strip(),
                    use_vision=True,
                )
            except Exception as exc:
                res = {"status": "failed", "reason": str(exc)}
            self._task_result_sig.emit({"kind": "observe", "result": res})

        threading.Thread(target=_worker, daemon=True, name="bcai-ls-observe").start()

    def _on_run_task(self) -> None:
        goal = self._task_input.text().strip()
        if not goal:
            self._msg_lbl.setText("Enter a task command or send via voice/chat.")
            return
        self._btn_run_task.setEnabled(False)
        self._msg_lbl.setStyleSheet(f"color: {C.PRI}; background: transparent;")
        self._msg_lbl.setText(f"Executing task: {goal}")

        def _worker():
            try:
                if self._ui_owner and callable(getattr(self._ui_owner, "on_text_command", None)):
                    # Also let SmartTaskRunner run directly if user requested computer control from panel
                    from core import live_automation
                    runner = live_automation.SmartTaskRunner(player=self._ui_owner)
                    res = runner.execute_task(goal=goal)
                else:
                    from core import live_automation
                    res = live_automation.SmartTaskRunner().execute_task(goal=goal)
            except Exception as exc:
                res = {"status": "failed", "reason": str(exc)}
            self._task_result_sig.emit({"kind": "task", "result": res})

        threading.Thread(target=_worker, daemon=True, name="bcai-ls-task").start()

    def _on_task_result(self, payload: dict) -> None:
        self._btn_observe.setEnabled(True)
        self._btn_run_task.setEnabled(True)
        res = (payload or {}).get("result") or {}
        st = res.get("status", "")
        if st == "done":
            self._msg_lbl.setStyleSheet(f"color: {C.GREEN}; background: transparent;")
            if (payload or {}).get("kind") == "observe":
                va = res.get("vision_analysis") or {}
                summary = va.get("state_summary") or va.get("answer") or f"Observed {res.get('active_window') or 'screen'}."
                self._msg_lbl.setText(summary[:220])
            else:
                self._msg_lbl.setText(f"Verified task complete ({res.get('steps_completed', 0)} step(s)).")
        else:
            self._msg_lbl.setStyleSheet(f"color: {C.RED if st == 'failed' else C.ACC}; background: transparent;")
            self._msg_lbl.setText(str(res.get("reason") or res.get("error") or res.get("message") or st)[:220])
        self._poll_snapshot()

    def _apply_state(self, snap: dict) -> None:
        if not isinstance(snap, dict):
            return
        active = bool(snap.get("sharing_active"))
        self._btn_share_stop.setEnabled(active)
        if active:
            self._active_pill.setText("● SCREEN SHARING ACTIVE")
            self._active_pill.setStyleSheet(
                f"color: {C.GREEN}; background: rgba(0, 255, 136, 22); "
                f"border: 1px solid {C.GREEN}; border-radius: 3px; padding: 3px 8px;"
            )
        else:
            self._active_pill.setText("○ SHARE OFF · ZERO CAPTURE")
            self._active_pill.setStyleSheet(
                f"color: {C.TEXT_DIM}; background: rgba(0, 212, 255, 8); "
                f"border: 1px solid {C.BORDER}; border-radius: 3px; padding: 3px 8px;"
            )

        self._val_permission.setText(str(snap.get("permission_status") or "OFF"))
        self._val_permission.setStyleSheet(
            f"color: {C.GREEN if active else C.TEXT_DIM}; border: none; background: transparent;"
        )
        self._val_vision.setText(str(snap.get("vision_status") or "IDLE (OFF)"))
        self._val_vision.setStyleSheet(
            f"color: {C.PRI if active else C.TEXT_DIM}; border: none; background: transparent;"
        )
        ctrl = str(snap.get("control_status") or "STANDBY")
        self._val_control.setText(ctrl)
        self._val_control.setStyleSheet(
            f"color: {C.GREEN if 'EXECUT' in ctrl or 'READY' in ctrl else C.TEXT_MED}; "
            f"border: none; background: transparent;"
        )
        self._val_app.setText(str(snap.get("active_app") or "--"))
        src = snap.get("source") or {}
        win_txt = snap.get("active_window_title") or src.get("title") or "--"
        self._val_window.setText(str(win_txt)[:65])

        cap_cnt = snap.get("frames_captured", 0)
        tx_cnt = snap.get("frames_streamed", 0)
        skip_cnt = snap.get("events_skipped_unchanged", 0)
        res_sz = snap.get("resolution")
        res_str = f"{res_sz[0]}x{res_sz[1]}" if isinstance(res_sz, (list, tuple)) and len(res_sz) == 2 and res_sz[0] else "--"
        self._val_metrics.setText(
            f"{res_str} · delta-tx={tx_cnt}/{cap_cnt} (skipped static={skip_cnt})"
        )

        # Preview frame update (never cached after stop)
        if active and snap.get("preview_jpeg_b64"):
            try:
                import base64 as _b64
                raw = _b64.b64decode(snap["preview_jpeg_b64"])
                pix = QPixmap()
                if pix.loadFromData(raw):
                    scaled = pix.scaled(
                        self._preview_lbl.size(),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                    self._preview_lbl.setPixmap(scaled)
            except Exception:
                pass
        elif not active:
            self._preview_lbl.setPixmap(QPixmap())
            self._preview_lbl.setText("SCREEN SHARE INACTIVE\nFrame Buffer Empty")

        # Task Progress
        task_name = str(snap.get("current_task") or "")
        t_stat = str(snap.get("task_status") or "IDLE")
        t_prog = int(snap.get("task_progress") or 0)
        self._task_status_lbl.setText(
            f"Task ({t_stat}): {task_name[:52]}" if task_name else f"Current Task: {t_stat}"
        )
        self._task_progress.setValue(max(0, min(100, t_prog)))

        # Action History
        hist = snap.get("action_history") or []
        lines = []
        for item in list(reversed(hist))[:20]:
            ts = item.get("ts") or item.get("timestamp") or ""
            act = item.get("action") or ""
            st = item.get("status") or ""
            v_mark = "✓" if item.get("verified") else "·"
            det = item.get("detail") or item.get("target") or ""
            lines.append(f"[{ts}] {v_mark} {act} ({st}) — {det}")
        self._history_box.setPlainText("\n".join(lines) if lines else "No computer control actions recorded yet.")

    def _do_close(self):
        self._poll_tmr.stop()
        if self._unsub_state:
            try:
                self._unsub_state()
            except Exception:
                pass
            self._unsub_state = None
        self.hide()
        self.closed.emit()

    def closeEvent(self, e):
        self._poll_tmr.stop()
        if self._unsub_state:
            try:
                self._unsub_state()
            except Exception:
                pass
            self._unsub_state = None
        super().closeEvent(e)




