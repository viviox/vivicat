"""
Desktop Pet - Step 3: global input hooks + keystroke overlay (PyQt6 + pynput)

Skins live in a "skins/" folder next to this script:

    skins/
      default/
        idle.png
        left_hand.png
        right_hand.png
        both_hands.png
        config.json        (optional)

Optional config.json keys (all optional):
    {
      "name": "My Skin",          // label shown in the Switch Skin menu
      "author": "Someone",
      "description": "Anything",
      "base_width": 200           // sprite width in px at 100% scale
    }                             // (height follows the image's aspect ratio)

Input handling:
  * pynput runs its keyboard and mouse listeners in background daemon threads.
  * Those threads only emit Qt signals (queued) - all UI work stays on the
    main thread.
  * Key -> hand mapping is defined by the tables below; edit them freely.

Install:  pip install PyQt6 pynput
Run:      python desktop_pet.py
"""

from __future__ import annotations

import json
import shutil
import sys
import traceback
from dataclasses import dataclass, field
from pathlib import Path

from PyQt6.QtCore import (
    QObject,
    QRect,
    QRectF,
    QSize,
    Qt,
    QTimer,
    QVariantAnimation,
    pyqtSignal,
    pyqtSlot,
)
from PyQt6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QFontMetrics,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QWidget

# pynput can fail at import time (e.g. no X display on Linux), so degrade
# gracefully instead of crashing: the pet still runs, just without input.
try:
    from pynput import keyboard, mouse

    PYNPUT_ERROR: Exception | None = None
except Exception as exc:  # noqa: BLE001
    keyboard = mouse = None
    PYNPUT_ERROR = exc

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
APP_DIR = Path(__file__).resolve().parent
SKINS_DIR = APP_DIR / "skins"
DEFAULT_SKIN = "default"

STATES = ("idle", "left_hand", "right_hand", "both_hands")
SCALE_OPTIONS = (0.5, 1.0, 1.5)

PLACEHOLDER_SIZE = 200
PLACEHOLDER_TEXT = {
    "idle": "IDLE",
    "left_hand": "LEFT",
    "right_hand": "RIGHT",
    "both_hands": "BOTH",
}
PLACEHOLDER_COLORS = {  # (fill, border)
    "idle": ("#fb923c", "#c2410c"),
    "left_hand": ("#60a5fa", "#1d4ed8"),
    "right_hand": ("#4ade80", "#15803d"),
    "both_hands": ("#c084fc", "#7e22ce"),
}

# ---- Key -> hand mapping (matched by typed character, US-QWERTY style) ------
LEFT_CHARS = set("12345" "qwert" "asdfg" "zxcvb" "`")
RIGHT_CHARS = set("67890" "yuiop" "hjkl;'" "nm,./" "[]\\-=")
# Unshifted equivalents so Shift+1 ("!") still counts as the "1" key.
SHIFTED_TO_BASE = {
    "!": "1", "@": "2", "#": "3", "$": "4", "%": "5", "^": "6", "&": "7",
    "*": "8", "(": "9", ")": "0", "_": "-", "+": "=", "{": "[", "}": "]",
    "|": "\\", ":": ";", '"': "'", "<": ",", ">": ".", "?": "/", "~": "`",
}
# Special keys on the left hand. Anything not listed here (Enter, Backspace,
# Space, arrows, right-side modifiers, unknown keys, ...) counts as right hand.
LEFT_SPECIAL_KEYS = {
    "shift", "shift_l", "ctrl", "ctrl_l", "alt", "alt_l", "cmd", "cmd_l",
    "tab", "caps_lock", "esc", "f1", "f2", "f3", "f4", "f5", "f6",
}

_META_LABEL = {"win32": "Win", "darwin": "Cmd"}.get(sys.platform, "Super")
SPECIAL_LABELS = {
    "space": "Space", "enter": "Enter", "backspace": "Backspace", "tab": "Tab",
    "caps_lock": "Caps Lock", "esc": "Esc", "delete": "Delete",
    "up": "\u2191", "down": "\u2193", "left": "\u2190", "right": "\u2192",
    "shift": "Shift", "shift_l": "Shift", "shift_r": "Shift",
    "ctrl": "Ctrl", "ctrl_l": "Ctrl", "ctrl_r": "Ctrl",
    "alt": "Alt", "alt_l": "Alt", "alt_r": "Alt", "alt_gr": "Alt Gr",
    "cmd": _META_LABEL, "cmd_l": _META_LABEL, "cmd_r": _META_LABEL,
}

# Caps Lock is a toggle (some platforms only report one event per press),
# so treat it as a quick tap instead of a held key to avoid a stuck state.
TAP_ONLY_IDS = {"key:caps_lock"}
TAP_RELEASE_MS = 150


# --------------------------------------------------------------------------- #
# Placeholder generation
# --------------------------------------------------------------------------- #
def make_placeholder(state: str, size: int = PLACEHOLDER_SIZE) -> QImage:
    """Draw a simple labelled circle for the given state."""
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)

    fill, border = PLACEHOLDER_COLORS[state]
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(border), 6))
    painter.setBrush(QColor(fill))
    painter.drawEllipse(8, 8, size - 16, size - 16)

    font = QFont()
    font.setBold(True)
    font.setPixelSize(size // 5)
    painter.setFont(font)
    painter.setPen(QColor("#1f2937"))
    painter.drawText(QRect(0, 0, size, size), Qt.AlignmentFlag.AlignCenter,
                     PLACEHOLDER_TEXT[state])
    painter.end()
    return image


def ensure_default_skin() -> None:
    """Create skins/default and any missing placeholder PNGs / config.json.

    Existing files are never overwritten. Failures (e.g. read-only folder)
    are swallowed: load_skin() falls back to in-memory placeholders.
    """
    folder = SKINS_DIR / DEFAULT_SKIN
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        print(f"[skins] Could not create {folder}: {exc}", file=sys.stderr)
        return

    for state in STATES:
        path = folder / f"{state}.png"
        if not path.exists():
            if not make_placeholder(state).save(str(path), "PNG"):
                print(f"[skins] Could not write {path}", file=sys.stderr)

    config_path = folder / "config.json"
    if not config_path.exists():
        default_config = {
            "name": "Default",
            "author": "Built-in",
            "description": "Auto-generated placeholder skin.",
            "base_width": PLACEHOLDER_SIZE,
        }
        try:
            config_path.write_text(json.dumps(default_config, indent=2), encoding="utf-8")
        except OSError as exc:
            print(f"[skins] Could not write {config_path}: {exc}", file=sys.stderr)


# --------------------------------------------------------------------------- #
# Skin loading
# --------------------------------------------------------------------------- #
def read_config(folder: Path) -> dict:
    """Read config.json; return {} if missing, unreadable or not an object."""
    path = folder / "config.json"
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def skin_display_name(folder: Path) -> str:
    name = read_config(folder).get("name")
    return name.strip() if isinstance(name, str) and name.strip() else folder.name


def list_skins() -> list[Path]:
    """All skin subfolders in skins/, sorted by name."""
    try:
        folders = [
            p for p in SKINS_DIR.iterdir()
            if p.is_dir() and not p.name.startswith((".", "_"))
        ]
    except OSError:
        return []
    return sorted(folders, key=lambda p: p.name.lower())


def _load_pixmap(path: Path) -> QPixmap | None:
    if not path.is_file():
        return None
    pixmap = QPixmap(str(path))
    return None if pixmap.isNull() else pixmap


@dataclass
class Skin:
    folder: str                      # folder name (used as the skin's identity)
    name: str                        # display name
    pixmaps: dict[str, QPixmap]
    base_size: QSize                 # logical sprite size at 100% scale
    config: dict = field(default_factory=dict)

    def pixmap(self, state: str) -> QPixmap:
        return self.pixmaps.get(state) or self.pixmaps["idle"]


def load_skin(folder: Path) -> Skin:
    """Load a skin folder. Never raises; falls back to placeholders."""
    config = read_config(folder)

    idle = _load_pixmap(folder / "idle.png")
    if idle is None:
        idle = QPixmap.fromImage(make_placeholder("idle"))

    pixmaps = {"idle": idle}
    for state in STATES[1:]:
        pixmaps[state] = _load_pixmap(folder / f"{state}.png") or idle

    native = idle.size()
    width = config.get("base_width")
    if (
        isinstance(width, (int, float))
        and not isinstance(width, bool)
        and 16 <= width <= 4000
    ):
        base_w = round(width)
    else:
        base_w = native.width()
    base_h = max(1, round(base_w * native.height() / native.width()))

    return Skin(
        folder=folder.name,
        name=skin_display_name(folder),
        pixmaps=pixmaps,
        base_size=QSize(base_w, base_h),
        config=config,
    )


def unique_path(path: Path) -> Path:
    """skins/foo -> skins/foo 2 -> skins/foo 3 ... (first that doesn't exist)."""
    i = 2
    while True:
        candidate = path.with_name(f"{path.name} {i}")
        if not candidate.exists():
            return candidate
        i += 1


# --------------------------------------------------------------------------- #
# Global input monitoring (pynput -> Qt signals)
# --------------------------------------------------------------------------- #
def classify_key(key) -> tuple[str, str, str] | None:
    """Return (input_id, label, hand) for a pynput key, or None to ignore it.

    The id is normalised (e.g. Shift+1 and 1 are the same id) so that the
    press and release of one physical key always match.
    """
    if keyboard is not None and isinstance(key, keyboard.Key):
        name = key.name
        if name.endswith("_r") or name == "alt_gr":
            hand = "right"
        elif name in LEFT_SPECIAL_KEYS:
            hand = "left"
        else:
            hand = "right"
        label = SPECIAL_LABELS.get(name) or name.replace("_", " ").title()
        return f"key:{name}", label, hand

    char = getattr(key, "char", None)
    if char:
        # Ctrl+<letter> arrives as a control character (\x01 .. \x1a).
        if len(char) == 1 and 1 <= ord(char) <= 26:
            char = chr(ord(char) + 96)
        base = SHIFTED_TO_BASE.get(char, char).lower()
        if base.strip():
            hand = "left" if base in LEFT_CHARS else "right"
            label = base.upper() if base.isalpha() else char
            return f"char:{base}", label, hand

    vk = getattr(key, "vk", None)
    if vk is not None:
        return f"vk:{vk}", "Key", "right"
    return None


def classify_button(button) -> tuple[str, str, str]:
    """Every mouse button counts as a right-hand input."""
    name = getattr(button, "name", None) or str(button)
    return f"mouse:{name}", f"{name.replace('_', ' ').title()} Click", "right"


class InputMonitor(QObject):
    """Runs pynput listeners in daemon threads and forwards events as signals.

    pynput's Listener classes are threading.Thread subclasses, so each one
    already runs in its own background thread. The callbacks below execute on
    those threads and do nothing but emit signals; Qt delivers them to the
    main thread via queued connections.
    """

    input_pressed = pyqtSignal(str, str, str)   # id, label, hand
    input_released = pyqtSignal(str)            # id

    def __init__(self, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self._listeners: list = []

    def start(self) -> bool:
        if keyboard is None or mouse is None:
            return False
        try:
            self._listeners = [
                keyboard.Listener(on_press=self._on_key_press,
                                  on_release=self._on_key_release),
                mouse.Listener(on_click=self._on_click),
            ]
            for listener in self._listeners:
                listener.daemon = True
                listener.start()
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            self.stop()
            return False
        return True

    def stop(self) -> None:
        for listener in self._listeners:
            try:
                listener.stop()
            except Exception:  # noqa: BLE001
                pass
        self._listeners = []

    # -- callbacks (run on pynput threads; must never raise) ------------------
    def _on_key_press(self, key) -> None:
        try:
            info = classify_key(key)
            if info:
                self.input_pressed.emit(*info)
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    def _on_key_release(self, key) -> None:
        try:
            info = classify_key(key)
            if info:
                self.input_released.emit(info[0])
        except Exception:  # noqa: BLE001
            traceback.print_exc()

    def _on_click(self, x, y, button, pressed) -> None:
        try:
            info = classify_button(button)
            if pressed:
                self.input_pressed.emit(*info)
            else:
                self.input_released.emit(info[0])
        except Exception:  # noqa: BLE001
            traceback.print_exc()


# --------------------------------------------------------------------------- #
# Keystroke overlay badge
# --------------------------------------------------------------------------- #
class KeystrokeBadge(QWidget):
    """Semi-transparent pill showing the latest input. Click-through window."""

    HOLD_AFTER_RELEASE_MS = 300
    FADE_MS = 200
    GAP = 6
    PAD_X = 18
    PAD_Y = 8

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)

        self._text = ""
        self._opacity = 1.0
        self._anchor = QRect()  # the pet's geometry

        self._font = QFont()
        self._font.setPointSize(13)
        self._font.setWeight(QFont.Weight.DemiBold)

        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.timeout.connect(self._start_fade)

        self._fade = QVariantAnimation(self)
        self._fade.setDuration(self.FADE_MS)
        self._fade.setEndValue(0.0)
        self._fade.valueChanged.connect(self._on_fade_value)
        self._fade.finished.connect(self._on_fade_finished)

    # -- public API ----------------------------------------------------------
    def show_text(self, text: str) -> None:
        self._hide_timer.stop()
        self._fade.stop()
        self._opacity = 1.0
        if text != self._text:
            self._text = text
            metrics = QFontMetrics(self._font)
            height = metrics.height() + 2 * self.PAD_Y
            width = max(height, metrics.horizontalAdvance(text) + 2 * self.PAD_X)
            self.setFixedSize(width, height)
        self._reposition()
        if not self.isVisible():
            self.show()
        self.update()

    def schedule_hide(self) -> None:
        if self.isVisible():
            self._hide_timer.start(self.HOLD_AFTER_RELEASE_MS)

    def hide_now(self) -> None:
        self._hide_timer.stop()
        self._fade.stop()
        self.hide()

    def follow(self, anchor: QRect) -> None:
        """Keep the badge above (or, near the screen top, below) the pet."""
        self._anchor = QRect(anchor)
        if self.isVisible():
            self._reposition()

    # -- internals -----------------------------------------------------------
    def _reposition(self) -> None:
        if self._anchor.isNull():
            return
        screen = QApplication.screenAt(self._anchor.center()) or QApplication.primaryScreen()
        area = screen.availableGeometry()
        x = self._anchor.center().x() - self.width() // 2
        y = self._anchor.top() - self.height() - self.GAP
        if y < area.top():  # no room above -> put it below
            y = self._anchor.bottom() + self.GAP
        x = max(area.left(), min(x, area.right() - self.width() + 1))
        self.move(x, y)

    def _start_fade(self) -> None:
        self._fade.setStartValue(self._opacity)
        self._fade.start()

    def _on_fade_value(self, value) -> None:
        self._opacity = float(value)
        self.update()

    def _on_fade_finished(self) -> None:
        if self._opacity <= 0.01:
            self.hide()

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setOpacity(self._opacity)

        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        radius = rect.height() / 2
        painter.setPen(QPen(QColor(255, 255, 255, 50), 1))
        painter.setBrush(QColor(24, 24, 28, 200))
        painter.drawRoundedRect(rect, radius, radius)

        painter.setFont(self._font)
        painter.setPen(QColor(255, 255, 255, 240))
        painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, self._text)
        painter.end()


# --------------------------------------------------------------------------- #
# Pet window
# --------------------------------------------------------------------------- #
class PetWindow(QWidget):
    def __init__(self, skin: Skin) -> None:
        super().__init__()
        self._skin = skin
        self._state = "idle"
        self._scale = 1.0
        self._drag_offset = None  # QPoint while dragging, else None

        self._left_held: set[str] = set()
        self._right_held: set[str] = set()
        self._overlay_enabled = True
        self._badge_id: str | None = None  # input currently shown on the badge

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)

        self._badge = KeystrokeBadge()  # created before any move/resize events

        self._apply_size()
        self._move_to_default_position()
        self._badge.follow(self.geometry())

    # ------------------------------------------------------------------ layout
    def _scaled_size(self) -> QSize:
        base = self._skin.base_size
        return QSize(
            max(1, round(base.width() * self._scale)),
            max(1, round(base.height() * self._scale)),
        )

    def _apply_size(self) -> None:
        self.setFixedSize(self._scaled_size())

    def _resize_keep_center(self) -> None:
        center = self.geometry().center()
        self._apply_size()
        rect = self.geometry()
        rect.moveCenter(center)
        self.move(rect.topLeft())
        self.update()

    def _move_to_default_position(self) -> None:
        screen = QApplication.primaryScreen().availableGeometry()
        self.move(
            screen.right() - self.width() - 40,
            screen.bottom() - self.height() - 40,
        )

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._badge.follow(self.geometry())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._badge.follow(self.geometry())

    def closeEvent(self, event) -> None:
        self._badge.close()
        super().closeEvent(event)

    # ------------------------------------------------------------- public API
    def set_scale(self, scale: float) -> None:
        self._scale = scale
        self._resize_keep_center()

    def set_state(self, state: str) -> None:
        if state in STATES and state != self._state:
            self._state = state
            self.update()

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self._resize_keep_center()

    def apply_skin_folder(self, folder: Path) -> None:
        if not folder.is_dir():
            QMessageBox.warning(self, "Skin not found", f"Folder no longer exists:\n{folder}")
            return
        self.set_skin(load_skin(folder))

    def set_overlay_enabled(self, enabled: bool) -> None:
        self._overlay_enabled = bool(enabled)
        if not self._overlay_enabled:
            self._badge.hide_now()

    # ------------------------------------------------------------ input events
    @pyqtSlot(str, str, str)
    def on_input_pressed(self, input_id: str, label: str, hand: str) -> None:
        held = self._left_held if hand == "left" else self._right_held
        held.add(input_id)
        self._refresh_state()

        self._badge_id = input_id
        if self._overlay_enabled:
            self._badge.show_text(label)

        if input_id in TAP_ONLY_IDS:
            QTimer.singleShot(TAP_RELEASE_MS, lambda i=input_id: self._release(i))

    @pyqtSlot(str)
    def on_input_released(self, input_id: str) -> None:
        if input_id in TAP_ONLY_IDS:
            return  # released by its own timer instead
        self._release(input_id)

    def _release(self, input_id: str) -> None:
        self._left_held.discard(input_id)
        self._right_held.discard(input_id)
        self._refresh_state()
        if input_id == self._badge_id and self._overlay_enabled:
            self._badge.schedule_hide()

    def _refresh_state(self) -> None:
        left, right = bool(self._left_held), bool(self._right_held)
        if left and right:
            self.set_state("both_hands")
        elif left:
            self.set_state("left_hand")
        elif right:
            self.set_state("right_hand")
        else:
            self.set_state("idle")

    # ---------------------------------------------------------------- painting
    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.drawPixmap(self.rect(), self._skin.pixmap(self._state))
        painter.end()

    # -------------------------------------------------------------- skin import
    def import_skin(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "Select Skin Folder", str(Path.home())
        )
        if not selected:
            return

        src = Path(selected).resolve()

        # Guard against copying the skins folder into itself (or a parent of it).
        if src == SKINS_DIR or src in SKINS_DIR.parents:
            QMessageBox.warning(
                self, "Import Skin",
                "Please choose a single skin folder, not the skins folder "
                "or one of its parents.",
            )
            return

        # Sanity check so a random folder (e.g. Documents) isn't copied wholesale.
        if not any((src / f"{state}.png").is_file() for state in STATES):
            QMessageBox.warning(
                self, "Import Skin",
                "That folder doesn't look like a skin: none of idle.png, "
                "left_hand.png, right_hand.png or both_hands.png were found.",
            )
            return

        # Already inside skins/ -> just apply it.
        if src.parent == SKINS_DIR:
            self.apply_skin_folder(src)
            return

        try:
            SKINS_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, "Import Skin", f"Could not create skins folder:\n{exc}")
            return

        dest = SKINS_DIR / src.name
        if dest.exists():
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Skin already exists")
            box.setText(f'A skin named "{dest.name}" already exists.')
            replace_btn = box.addButton("Replace", QMessageBox.ButtonRole.DestructiveRole)
            keep_btn = box.addButton("Keep Both", QMessageBox.ButtonRole.AcceptRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            clicked = box.clickedButton()

            if clicked is replace_btn:
                try:
                    if dest.is_dir():
                        shutil.rmtree(dest)
                    else:
                        dest.unlink()
                except OSError as exc:
                    QMessageBox.warning(self, "Import Skin", f"Could not replace skin:\n{exc}")
                    return
            elif clicked is keep_btn:
                dest = unique_path(dest)
            else:
                return

        try:
            shutil.copytree(src, dest)
        except (OSError, shutil.Error) as exc:
            QMessageBox.warning(self, "Import Skin", f"Could not copy skin:\n{exc}")
            return

        self.apply_skin_folder(dest)

    # ------------------------------------------------------------ interaction
    def mousePressEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = (
                event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            )
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_offset is not None and (
            event.buttons() & Qt.MouseButton.LeftButton
        ):
            self.move(event.globalPosition().toPoint() - self._drag_offset)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_offset = None
            self.unsetCursor()
            event.accept()

    def contextMenuEvent(self, event) -> None:
        menu = QMenu(self)

        # --- Switch Skin (rescanned every time the menu opens) -----------------
        skin_menu = menu.addMenu("Switch Skin")
        skin_group = QActionGroup(skin_menu)
        skin_group.setExclusive(True)
        folders = list_skins()
        if not folders:
            empty = skin_menu.addAction("(no skins found)")
            empty.setEnabled(False)
        for folder in folders:
            label = skin_display_name(folder).replace("&", "&&")  # avoid mnemonics
            action = QAction(label, skin_menu)
            action.setCheckable(True)
            action.setChecked(folder.name == self._skin.folder)
            action.triggered.connect(
                lambda _checked, f=folder: self.apply_skin_folder(f)
            )
            skin_group.addAction(action)
            skin_menu.addAction(action)

        menu.addAction("Import Skin Folder...", self.import_skin)

        # --- Scale ---------------------------------------------------------------
        scale_menu = menu.addMenu("Scale")
        scale_group = QActionGroup(scale_menu)
        scale_group.setExclusive(True)
        for option in SCALE_OPTIONS:
            action = QAction(f"{int(option * 100)}%", scale_menu)
            action.setCheckable(True)
            action.setChecked(abs(option - self._scale) < 1e-9)
            action.triggered.connect(lambda _checked, s=option: self.set_scale(s))
            scale_group.addAction(action)
            scale_menu.addAction(action)

        # --- Keystroke overlay toggle ------------------------------------------
        overlay_action = QAction("Show Keystroke Overlay", menu)
        overlay_action.setCheckable(True)
        overlay_action.setChecked(self._overlay_enabled)
        overlay_action.triggered.connect(self.set_overlay_enabled)
        menu.addAction(overlay_action)

        menu.addSeparator()
        menu.addAction("Quit", QApplication.instance().quit)

        menu.exec(event.globalPos())
        menu.deleteLater()


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def main() -> int:
    # Optional: hide the Dock icon on macOS (pip install pyobjc-framework-Cocoa)
    if sys.platform == "darwin":
        try:
            from AppKit import NSApplication, NSApplicationActivationPolicyAccessory

            NSApplication.sharedApplication().setActivationPolicy_(
                NSApplicationActivationPolicyAccessory
            )
        except ImportError:
            pass

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)

    # QApplication must exist before drawing placeholder text/fonts.
    ensure_default_skin()
    skin = load_skin(SKINS_DIR / DEFAULT_SKIN)

    pet = PetWindow(skin)

    monitor = InputMonitor()
    monitor.input_pressed.connect(pet.on_input_pressed, Qt.ConnectionType.QueuedConnection)
    monitor.input_released.connect(pet.on_input_released, Qt.ConnectionType.QueuedConnection)
    app.aboutToQuit.connect(monitor.stop)

    pet.show()

    if not monitor.start():
        detail = f"\n\nDetails: {PYNPUT_ERROR}" if PYNPUT_ERROR else ""
        QMessageBox.warning(
            None,
            "Global input unavailable",
            "Could not start the global keyboard/mouse listeners, so the pet "
            "won't react to input.\n\nInstall pynput with:  pip install pynput"
            "\nOn macOS, also grant Accessibility / Input Monitoring permission "
            "to your terminal or Python." + detail,
        )

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
