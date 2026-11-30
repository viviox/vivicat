"""
Desktop Pet - Step 2: custom skin system (PyQt6)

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

Missing or unreadable state images never crash the app:
  * idle.png missing      -> a labelled placeholder is generated in memory
  * other state missing   -> falls back to the skin's idle image

Install:  pip install PyQt6
Run:      python desktop_pet.py
"""

from __future__ import annotations

import json
import shutil
import sys
from dataclasses import dataclass, field
from pathlib import Path

from PyQt6.QtCore import QRect, QSize, Qt
from PyQt6.QtGui import (
    QAction,
    QActionGroup,
    QColor,
    QFont,
    QImage,
    QPainter,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QApplication, QFileDialog, QMenu, QMessageBox, QWidget

# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #
APP_DIR = Path(__file__).resolve().parent
SKINS_DIR = APP_DIR / "skins"
DEFAULT_SKIN = "default"

STATES = ("idle", "left_hand", "right_hand", "both_hands")
STATE_LABELS = {
    "idle": "Idle",
    "left_hand": "Left hand",
    "right_hand": "Right hand",
    "both_hands": "Both hands",
}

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
# Pet window
# --------------------------------------------------------------------------- #
class PetWindow(QWidget):
    def __init__(self, skin: Skin) -> None:
        super().__init__()
        self._skin = skin
        self._state = "idle"
        self._scale = 1.0
        self._drag_offset = None  # QPoint while dragging, else None

        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_MacAlwaysShowToolWindow)

        self._apply_size()
        self._move_to_default_position()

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

        # --- Preview State (temporary testing aid until input hooks exist) -------
        state_menu = menu.addMenu("Preview State")
        state_group = QActionGroup(state_menu)
        state_group.setExclusive(True)
        for state in STATES:
            action = QAction(STATE_LABELS[state], state_menu)
            action.setCheckable(True)
            action.setChecked(state == self._state)
            action.triggered.connect(lambda _checked, s=state: self.set_state(s))
            state_group.addAction(action)
            state_menu.addAction(action)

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
    pet.show()

    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
