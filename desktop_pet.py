"""
Desktop Pet - Step 4: stuck-input fix, persistence, system tray, click-through
(PyQt6 + pynput; Windows 10/11 first, macOS supported)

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
      "base_width": 200           // sprite width in logical px at 100% scale
    }                             // (height follows the image's aspect ratio;
                                  //  supply 2x-sized art for crisp HiDPI)

Settings are stored in "settings.json" next to this script:
    skin, x, y, scale, overlay   (click-through lock is deliberately NOT saved)

Platform policy: everything OS-specific lives in the "Platform helpers"
section and is guarded by sys.platform checks. Core logic is portable.

Install:  pip install PyQt6 pynput
Run:      python desktop_pet.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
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
    QColor,
    QFont,
    QFontMetrics,
    QIcon,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import (
    QApplication,
    QFileDialog,
    QMenu,
    QMessageBox,
    QSystemTrayIcon,
    QWidget,
)

# pynput is imported lazily by load_pynput() AFTER QApplication exists, so Qt
# configures process DPI awareness first and nothing else can pre-empt it.
keyboard = None
mouse = None

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
APP_DIR = Path(__file__).resolve().parent
SKINS_DIR = APP_DIR / "skins"
SETTINGS_PATH = APP_DIR / "settings.json"
DEFAULT_SKIN = "default"

STATES = ("idle", "left_hand", "right_hand", "both_hands")
SCALE_OPTIONS = (0.5, 1.0, 1.5)
MIN_SCALE, MAX_SCALE = 0.1, 5.0

PLACEHOLDER_PX = 400          # generated at 2x so it stays crisp on HiDPI
PLACEHOLDER_BASE_WIDTH = 200  # logical width at 100% scale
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
MODIFIER_KEYS = {
    "shift", "shift_l", "shift_r", "ctrl", "ctrl_l", "ctrl_r",
    "alt", "alt_l", "alt_r", "alt_gr", "cmd", "cmd_l", "cmd_r",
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

# ---- Stuck-input failsafes ---------------------------------------------------
WATCHDOG_INTERVAL_MS = 100
MOUSE_VERIFY_GRACE_S = 0.15       # don't second-guess a press this fresh
MOUSE_FALLBACK_TIMEOUT_S = 15.0   # max hold when the OS can't be queried
KEY_STALE_S = 5.0                 # non-modifier key with no auto-repeat for this long
NATIVE_VERIFIABLE_BUTTONS = {"left", "right", "middle"}


# --------------------------------------------------------------------------- #
# Platform helpers (all OS-specific code is isolated here)
# --------------------------------------------------------------------------- #
def hide_dock_icon_on_macos() -> None:
    """macOS only: run as an accessory app (no Dock icon). Optional pyobjc."""
    if sys.platform != "darwin":
        return
    try:
        from AppKit import NSApplication, NSApplicationActivationPolicyAccessory

        NSApplication.sharedApplication().setActivationPolicy_(
            NSApplicationActivationPolicyAccessory
        )
    except ImportError:
        pass


def macos_accessibility_trusted() -> bool:
    """macOS only: has this process been granted Accessibility access?

    Always True elsewhere. If the check itself is unavailable, assume True.
    """
    if sys.platform != "darwin":
        return True
    try:
        from ApplicationServices import AXIsProcessTrusted

        return bool(AXIsProcessTrusted())
    except Exception:  # noqa: BLE001
        return True


def _win32_mouse_buttons_down() -> set[str]:
    import ctypes

    user32 = ctypes.windll.user32  # type: ignore[attr-defined]

    def is_down(vk: int) -> bool:
        return bool(user32.GetAsyncKeyState(vk) & 0x8000)

    left, right = is_down(0x01), is_down(0x02)      # VK_LBUTTON / VK_RBUTTON
    if user32.GetSystemMetrics(23):                  # SM_SWAPBUTTON: physical != logical
        left, right = right, left
    down: set[str] = set()
    if left:
        down.add("left")
    if right:
        down.add("right")
    if is_down(0x04):                                # VK_MBUTTON
        down.add("middle")
    return down


def _darwin_mouse_buttons_down() -> set[str]:
    import Quartz  # installed alongside pynput on macOS

    state = Quartz.kCGEventSourceStateCombinedSessionState
    buttons = {
        Quartz.kCGMouseButtonLeft: "left",
        Quartz.kCGMouseButtonRight: "right",
        Quartz.kCGMouseButtonCenter: "middle",
    }
    return {
        name for code, name in buttons.items()
        if Quartz.CGEventSourceButtonState(state, code)
    }


def native_mouse_buttons_down() -> set[str] | None:
    """Ask the OS which mouse buttons are physically down right now.

    Returns None where no native query exists (e.g. Linux) or it fails; the
    caller then falls back to a timeout instead.
    """
    try:
        if sys.platform == "win32":
            return _win32_mouse_buttons_down()
        if sys.platform == "darwin":
            return _darwin_mouse_buttons_down()
    except Exception:  # noqa: BLE001
        return None
    return None


# --------------------------------------------------------------------------- #
# Settings persistence
# --------------------------------------------------------------------------- #
def load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_settings(data: dict) -> None:
    """Atomic write so a crash mid-save can't corrupt settings.json."""
    tmp = SETTINGS_PATH.with_name(SETTINGS_PATH.name + ".tmp")
    try:
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS_PATH)
    except OSError as exc:
        print(f"[settings] Could not save {SETTINGS_PATH}: {exc}", file=sys.stderr)


def _number(value, lo: float, hi: float) -> float | None:
    """Return value as float if it's a real number within [lo, hi], else None."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and lo <= value <= hi:
        return float(value)
    return None


def is_on_screen(rect: QRect, min_fraction: float = 0.5) -> bool:
    """True if at least min_fraction of rect is visible on any connected screen."""
    area = rect.width() * rect.height()
    if area <= 0:
        return False
    visible = 0
    for screen in QApplication.screens():
        inter = rect.intersected(screen.geometry())
        if not inter.isEmpty():
            visible += inter.width() * inter.height()
    return visible >= area * min_fraction


# --------------------------------------------------------------------------- #
# Placeholder generation
# --------------------------------------------------------------------------- #
def make_placeholder(state: str, size: int = PLACEHOLDER_PX) -> QImage:
    """Draw a simple labelled circle for the given state."""
    image = QImage(size, size, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.transparent)

    fill, border = PLACEHOLDER_COLORS[state]
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(size / 200, size / 200)  # draw in a 200x200 design space

    painter.setPen(QPen(QColor(border), 6))
    painter.setBrush(QColor(fill))
    painter.drawEllipse(8, 8, 184, 184)

    font = QFont()
    font.setBold(True)
    font.setPixelSize(40)
    painter.setFont(font)
    painter.setPen(QColor("#1f2937"))
    painter.drawText(QRect(0, 0, 200, 200), Qt.AlignmentFlag.AlignCenter,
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
            "base_width": PLACEHOLDER_BASE_WIDTH,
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
    idle_is_placeholder = idle is None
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
    elif idle_is_placeholder:
        base_w = PLACEHOLDER_BASE_WIDTH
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
# Held-input tracking (pure logic, no Qt)
# --------------------------------------------------------------------------- #
def input_kind(input_id: str) -> str:
    """'mouse', 'modifier' (Shift/Ctrl/Alt/Cmd) or 'key'."""
    if input_id.startswith("mouse:"):
        return "mouse"
    if input_id.startswith("key:") and input_id[4:] in MODIFIER_KEYS:
        return "modifier"
    return "key"


@dataclass
class _Held:
    hand: str
    kind: str
    pressed_at: float
    last_seen: float   # refreshed by auto-repeat presses


class HeldInputs:
    """Which inputs are currently down. Press adds, release removes. Strictly."""

    def __init__(self) -> None:
        self._held: dict[str, _Held] = {}

    def __bool__(self) -> bool:
        return bool(self._held)

    def press(self, input_id: str, hand: str, now: float) -> None:
        entry = self._held.get(input_id)
        if entry is not None:
            entry.last_seen = now  # auto-repeat
        else:
            self._held[input_id] = _Held(hand, input_kind(input_id), now, now)

    def release(self, input_id: str) -> bool:
        return self._held.pop(input_id, None) is not None

    def get(self, input_id: str) -> _Held | None:
        return self._held.get(input_id)

    def ids(self, kind: str) -> list[str]:
        return [i for i, e in self._held.items() if e.kind == kind]

    def hands(self) -> tuple[bool, bool]:
        left = any(e.hand == "left" for e in self._held.values())
        right = any(e.hand == "right" for e in self._held.values())
        return left, right


# --------------------------------------------------------------------------- #
# Global input monitoring (pynput -> Qt signals)
# --------------------------------------------------------------------------- #
def load_pynput() -> Exception | None:
    """Import pynput (after QApplication exists). Returns the error, if any.

    pynput can fail at import time (e.g. no X display on Linux), so we degrade
    gracefully: the pet still runs, just without input.
    """
    global keyboard, mouse
    try:
        from pynput import keyboard as _keyboard
        from pynput import mouse as _mouse
    except Exception as exc:  # noqa: BLE001
        return exc
    keyboard, mouse = _keyboard, _mouse
    return None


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
        if sys.platform == "darwin":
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
# Shared context menu (right-click on the pet AND the system tray)
# --------------------------------------------------------------------------- #
class PetMenu(QMenu):
    """One menu instance used by both the pet's context menu and the tray icon.

    Static items are built once; dynamic parts (skin list, check marks) are
    refreshed every time the menu is about to show.
    """

    def __init__(self, pet: "PetWindow") -> None:
        super().__init__(pet)
        self._pet = pet

        self._skin_menu = self.addMenu("Switch Skin")
        self.addAction("Import Skin Folder...", pet.import_skin)

        self._scale_menu = self.addMenu("Scale")
        self._scale_actions = {}
        for option in SCALE_OPTIONS:
            action = self._scale_menu.addAction(f"{int(option * 100)}%")
            action.setCheckable(True)
            action.triggered.connect(lambda _checked, s=option: pet.set_scale(s))
            self._scale_actions[option] = action

        self._overlay_action = self.addAction("Show Keystroke Overlay")
        self._overlay_action.setCheckable(True)
        self._overlay_action.triggered.connect(pet.set_overlay_enabled)

        self._lock_action = self.addAction("Lock Position (Click-Through)")
        self._lock_action.setCheckable(True)
        self._lock_action.triggered.connect(pet.set_click_through)

        self.addSeparator()
        self.addAction("Quit", QApplication.instance().quit)

        self.aboutToShow.connect(self.refresh)
        # Our own popups can swallow mouse-release events, so re-sync afterwards.
        self.aboutToHide.connect(pet.reset_mouse_state)
        self.refresh()

    def refresh(self) -> None:
        pet = self._pet

        self._skin_menu.clear()
        folders = list_skins()
        if not folders:
            self._skin_menu.addAction("(no skins found)").setEnabled(False)
        for folder in folders:
            label = skin_display_name(folder).replace("&", "&&")  # avoid mnemonics
            action = self._skin_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(folder.name == pet.skin_folder)
            action.triggered.connect(
                lambda _checked, f=folder: pet.apply_skin_folder(f)
            )

        for option, action in self._scale_actions.items():
            action.setChecked(abs(option - pet.current_scale) < 1e-9)
        self._overlay_action.setChecked(pet.overlay_enabled)
        self._lock_action.setChecked(pet.click_through)


# --------------------------------------------------------------------------- #
# Pet window
# --------------------------------------------------------------------------- #
class PetWindow(QWidget):
    def __init__(self, skin: Skin, settings: dict | None = None) -> None:
        super().__init__()
        settings = settings or {}
        self._extra_settings = dict(settings)  # keep unknown keys when saving

        self._skin = skin
        self._state = "idle"
        self._scale = 1.0
        self._drag_offset = None  # QPoint while dragging, else None
        self._click_through = False
        self._overlay_enabled = True
        self._badge_id: str | None = None  # input currently shown on the badge
        self._held = HeldInputs()
        self._tray: QSystemTrayIcon | None = None

        scale = _number(settings.get("scale"), MIN_SCALE, MAX_SCALE)
        if scale is not None:
            self._scale = scale
        if isinstance(settings.get("overlay"), bool):
            self._overlay_enabled = settings["overlay"]

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        # Re-showing (e.g. after toggling click-through) must not steal focus.
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        if sys.platform == "darwin":
            self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)

        self._badge = KeystrokeBadge()  # created before any move/resize events

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(400)
        self._save_timer.timeout.connect(self.save_settings)

        self._watchdog = QTimer(self)
        self._watchdog.setInterval(WATCHDOG_INTERVAL_MS)
        self._watchdog.timeout.connect(self._watchdog_tick)

        self._apply_size()
        self._restore_position(settings)
        self._badge.follow(self.geometry())

        self._menu = PetMenu(self)
        self._setup_tray()

        QApplication.instance().applicationStateChanged.connect(
            lambda _state: self.reset_mouse_state()
        )

    # -------------------------------------------------------------- properties
    @property
    def skin_folder(self) -> str:
        return self._skin.folder

    @property
    def current_scale(self) -> float:
        return self._scale

    @property
    def overlay_enabled(self) -> bool:
        return self._overlay_enabled

    @property
    def click_through(self) -> bool:
        return self._click_through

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

    def _restore_position(self, settings: dict) -> None:
        """Use the saved position only if it is still on a connected screen."""
        x = _number(settings.get("x"), -100_000, 100_000)
        y = _number(settings.get("y"), -100_000, 100_000)
        if x is not None and y is not None:
            rect = QRect(round(x), round(y), self.width(), self.height())
            if is_on_screen(rect):
                self.move(rect.topLeft())
                return
        self._move_to_default_position()

    def moveEvent(self, event) -> None:
        super().moveEvent(event)
        self._badge.follow(self.geometry())

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._badge.follow(self.geometry())

    def closeEvent(self, event) -> None:
        self._badge.close()
        super().closeEvent(event)

    # ----------------------------------------------------------------- tray
    def _tray_icon(self) -> QIcon:
        pixmap = self._skin.pixmap("idle").scaled(
            64, 64,
            Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        )
        return QIcon(pixmap)

    def _setup_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self._tray = QSystemTrayIcon(self._tray_icon(), self)
        self._tray.setToolTip("Desktop Pet")
        self._tray.setContextMenu(self._menu)
        self._tray.show()

    # ------------------------------------------------------------- persistence
    def schedule_save(self) -> None:
        self._save_timer.start()

    def save_settings(self) -> None:
        pos = self.geometry().topLeft()
        data = dict(self._extra_settings)
        data.update(
            skin=self._skin.folder,
            x=pos.x(),
            y=pos.y(),
            scale=self._scale,
            overlay=self._overlay_enabled,
        )
        save_settings(data)

    def shutdown(self) -> None:
        """Called once from QApplication.aboutToQuit."""
        self._save_timer.stop()
        self._watchdog.stop()
        self.save_settings()
        if self._tray is not None:
            self._tray.hide()  # avoids a ghost icon lingering on Windows
        self._badge.close()

    # ------------------------------------------------------------- public API
    def set_scale(self, scale: float) -> None:
        self._scale = scale
        self._resize_keep_center()
        self.schedule_save()

    def set_state(self, state: str) -> None:
        if state in STATES and state != self._state:
            self._state = state
            self.update()

    def set_skin(self, skin: Skin) -> None:
        self._skin = skin
        self._resize_keep_center()
        if self._tray is not None:
            self._tray.setIcon(self._tray_icon())
        self.schedule_save()

    def apply_skin_folder(self, folder: Path) -> None:
        if not folder.is_dir():
            QMessageBox.warning(self, "Skin not found", f"Folder no longer exists:\n{folder}")
            return
        self.set_skin(load_skin(folder))

    def set_overlay_enabled(self, enabled: bool) -> None:
        self._overlay_enabled = bool(enabled)
        if not self._overlay_enabled:
            self._badge.hide_now()
        self.schedule_save()

    def set_click_through(self, enabled: bool) -> None:
        """Lock the pet so mouse clicks pass straight through to windows below.

        Uses Qt's WindowTransparentForInput (WS_EX_TRANSPARENT on Windows, the
        native equivalent elsewhere) plus WA_TransparentForMouseEvents. Unlock
        via the tray menu.
        """
        enabled = bool(enabled)
        if enabled == self._click_through:
            return
        if enabled and self._tray is None:
            QMessageBox.information(
                self, "Lock Position",
                "No system tray is available on this system, so there would be "
                "no way to unlock the pet again. Locking has been disabled.",
            )
            return

        self._click_through = enabled
        self._drag_offset = None
        self.unsetCursor()

        pos = self.pos()
        # Changing window flags recreates the native window and hides it.
        self.setWindowFlag(Qt.WindowType.WindowTransparentForInput, enabled)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, enabled)
        self.move(pos)
        self.show()

    # ------------------------------------------------------------ input events
    @pyqtSlot(str, str, str)
    def on_input_pressed(self, input_id: str, label: str, hand: str) -> None:
        self._held.press(input_id, hand, time.monotonic())
        self._refresh_state()
        if not self._watchdog.isActive():
            self._watchdog.start()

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
        self._held.release(input_id)
        self._refresh_state()
        if input_id == self._badge_id and self._overlay_enabled:
            self._badge.schedule_hide()

    def reset_mouse_state(self) -> None:
        """Drop every held mouse button (used when a release may have been lost)."""
        for input_id in self._held.ids("mouse"):
            self._release(input_id)

    def _watchdog_tick(self) -> None:
        """Failsafe for lost release events; runs only while something is held."""
        now = time.monotonic()

        mouse_ids = self._held.ids("mouse")
        if mouse_ids:
            down = native_mouse_buttons_down()  # None where the OS can't tell us
            for input_id in mouse_ids:
                entry = self._held.get(input_id)
                if entry is None:
                    continue
                button = input_id.split(":", 1)[1]
                age = now - entry.pressed_at
                if down is not None and button in NATIVE_VERIFIABLE_BUTTONS:
                    lost = age > MOUSE_VERIFY_GRACE_S and button not in down
                else:
                    lost = age > MOUSE_FALLBACK_TIMEOUT_S
                if lost:
                    self._release(input_id)

        # Non-modifier keys auto-repeat while held; silence means they're up.
        # Modifiers never repeat, so they are exempt.
        for input_id in self._held.ids("key"):
            entry = self._held.get(input_id)
            if entry is not None and now - entry.last_seen > KEY_STALE_S:
                self._release(input_id)

        if not self._held:
            self._watchdog.stop()

    def _refresh_state(self) -> None:
        left, right = self._held.hands()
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
        try:
            self._import_skin()
        finally:
            self.reset_mouse_state()  # a modal dialog can swallow releases

    def _import_skin(self) -> None:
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
            was_dragging = self._drag_offset is not None
            self._drag_offset = None
            self.unsetCursor()
            if was_dragging:
                self.schedule_save()
            event.accept()

    def contextMenuEvent(self, event) -> None:
        if not self._click_through:
            self._menu.exec(event.globalPos())


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
def input_unavailable_message(error: Exception | None) -> str:
    text = (
        "Could not start the global keyboard/mouse listeners, so the pet "
        "won't react to input.\n\nInstall pynput with:  pip install pynput"
    )
    if sys.platform == "darwin":
        text += (
            "\n\nOn macOS, grant Accessibility / Input Monitoring permission to "
            "your terminal or Python in System Settings > Privacy & Security."
        )
    if error is not None:
        text += f"\n\nDetails: {error}"
    return text


def main() -> int:
    hide_dock_icon_on_macos()

    # Windows/Linux HiDPI: honour fractional scale factors (125%, 150%, ...)
    # exactly instead of rounding. Must be set before QApplication exists.
    QApplication.setHighDpiScaleFactorRoundingPolicy(
        Qt.HighDpiScaleFactorRoundingPolicy.PassThrough
    )

    app = QApplication(sys.argv)
    app.setApplicationName("Desktop Pet")
    app.setQuitOnLastWindowClosed(True)

    # QApplication must exist before drawing placeholder text/fonts.
    ensure_default_skin()
    settings = load_settings()

    skin_name = settings.get("skin")
    if not isinstance(skin_name, str) or Path(skin_name).name != skin_name:
        skin_name = DEFAULT_SKIN
    skin_dir = SKINS_DIR / skin_name
    if not skin_dir.is_dir():  # saved skin was deleted/renamed
        skin_dir = SKINS_DIR / DEFAULT_SKIN
    skin = load_skin(skin_dir)

    pet = PetWindow(skin, settings)

    monitor = InputMonitor()
    monitor.input_pressed.connect(pet.on_input_pressed, Qt.ConnectionType.QueuedConnection)
    monitor.input_released.connect(pet.on_input_released, Qt.ConnectionType.QueuedConnection)
    app.aboutToQuit.connect(monitor.stop)
    app.aboutToQuit.connect(pet.shutdown)

    pet.show()

    error = load_pynput()
    if error is not None or not monitor.start():
        QMessageBox.warning(None, "Global input unavailable",
                            input_unavailable_message(error))
    elif not macos_accessibility_trusted():
        QMessageBox.warning(None, "Accessibility permission needed",
                            input_unavailable_message(None))

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
