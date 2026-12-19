"""Тема оформления: токены, QSS и применение Fusion+палитры.

Только словари цветов и строки QSS; построение UI остаётся в window.py.
Цвета для сцены (рамки блоков, канва, оверлей) выдаёт color().

Страница в обеих темах рендерится белой, поэтому overlay_* и block_* НЕ
темнеют: оверлей обязан совпадать с рендером страницы, а рамки лежат на ней.
"""
from PyQt6.QtCore import QSettings
from PyQt6.QtGui import QColor, QGuiApplication, QPalette
from PyQt6.QtWidgets import QStyleFactory

# Организация/приложение QSettings для темы (ключ "dark": bool).
THEME_SETTINGS = ("pdf_editor", "pdf_editor-theme")

_TOKENS: dict[str, dict[str, str]] = {
    "light": {
        "bg": "#eff1f4",           # фон окна
        "surface": "#f8fafc",      # панели, поля ввода
        "canvas": "#ccd3da",       # сцена вокруг страницы
        "text": "#1e242c",
        "muted": "#64707d",
        "border": "#d6dbe1",
        "accent": "#1f6f8b",
        "accent_hover": "#26809f",
        "accent_text": "#ffffff",
        "block_text": "#1e5adc",   # рамка текстового блока (как раньше)
        "block_image": "#1e963c",  # рамка изображения (как раньше)
        "overlay_bg": "#ffffff",
        "overlay_text": "#000000",
    },
    "dark": {
        "bg": "#22262b",
        "surface": "#2b3036",
        "canvas": "#141719",
        "text": "#e4e8ec",
        "muted": "#98a2ad",
        "border": "#3a4149",
        "accent": "#4fa3bd",
        "accent_hover": "#61b4cc",
        "accent_text": "#0d1317",
        "block_text": "#1e5adc",
        "block_image": "#1e963c",
        "overlay_bg": "#ffffff",
        "overlay_text": "#000000",
    },
}

_current = "light"


def tokens() -> dict[str, str]:
    """Токены применённой темы (для QSS-соседей и тестов)."""
    return _TOKENS[_current]


def is_dark() -> bool:
    return _current == "dark"


def color(name: str) -> QColor:
    """Цвет токена применённой темы (для сцены: рамки, канва, оверлей)."""
    return QColor(tokens()[name])


def _rgba(hex_color: str, alpha: float) -> str:
    c = QColor(hex_color)
    return f"rgba({c.red()},{c.green()},{c.blue()},{alpha})"


def stylesheet(dark: bool) -> str:
    t = _TOKENS["dark" if dark else "light"]
    hov = _rgba(t["accent"], 0.12)
    sel = _rgba(t["accent"], 0.22)
    grip = _rgba(t["text"], 0.28)
    grip_hov = _rgba(t["text"], 0.45)
    return f"""
* {{ font-size: 14px; }}

QWidget {{ background: {t['bg']}; color: {t['text']}; }}
QLabel, QCheckBox {{ background: transparent; }}

QMenuBar {{ background: {t['bg']}; border-bottom: 1px solid {t['border']}; }}
QMenuBar::item {{ padding: 4px 10px; border-radius: 4px; background: transparent; }}
QMenuBar::item:selected {{ background: {sel}; }}
QMenu {{ background: {t['surface']}; border: 1px solid {t['border']};
         border-radius: 6px; padding: 4px; }}
QMenu::item {{ padding: 5px 24px 5px 12px; border-radius: 4px; background: transparent; }}
QMenu::item:selected {{ background: {sel}; color: {t['text']}; }}
QMenu::item:disabled {{ color: {t['muted']}; }}
QMenu::separator {{ height: 1px; background: {t['border']}; margin: 4px 8px; }}

#topPanel {{ background: {t['surface']}; border-bottom: 1px solid {t['border']}; }}
#topPanel QLabel#info {{ color: {t['muted']}; }}

QPushButton {{ background: {t['surface']}; color: {t['text']};
               border: 1px solid {t['border']}; border-radius: 6px;
               padding: 4px 12px; min-height: 22px; }}
QPushButton:hover {{ background: {hov}; border-color: {t['accent']}; }}
QPushButton:pressed {{ background: {sel}; }}
QPushButton:disabled {{ color: {t['muted']}; border-color: {t['border']}; }}
QPushButton[class="primary"] {{ background: {t['accent']};
                                color: {t['accent_text']};
                                border-color: {t['accent']}; }}
QPushButton[class="primary"]:hover {{ background: {t['accent_hover']}; }}
QPushButton[class="primary"]:disabled {{ background: {sel};
                                         color: {t['muted']}; }}

QComboBox, QDoubleSpinBox, QLineEdit {{ background: {t['surface']};
    color: {t['text']}; border: 1px solid {t['border']}; border-radius: 6px;
    padding: 3px 8px; min-height: 22px; }}
QComboBox:hover, QDoubleSpinBox:hover, QLineEdit:hover {{ border-color: {t['accent']}; }}
QComboBox:disabled, QDoubleSpinBox:disabled {{ color: {t['muted']}; }}
QComboBox::drop-down {{ border: none; width: 18px; }}
QComboBox QAbstractItemView {{ background: {t['surface']};
    border: 1px solid {t['border']}; border-radius: 6px;
    selection-background-color: {sel}; selection-color: {t['text']}; }}
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{ border: none;
    background: transparent; width: 16px; }}

QCheckBox {{ background: transparent; spacing: 6px; }}

QListWidget {{ background: transparent; border: none; outline: none; }}
QListWidget::item {{ padding: 2px; border-radius: 6px; color: {t['text']}; }}
QListWidget::item:hover {{ background: {hov}; }}
QListWidget::item:selected {{ background: {sel}; color: {t['text']}; }}

QScrollBar:vertical {{ background: transparent; width: 9px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: {grip}; border-radius: 4px;
                               min-height: 24px; }}
QScrollBar::handle:vertical:hover {{ background: {grip_hov}; }}
QScrollBar:horizontal {{ background: transparent; height: 9px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: {grip}; border-radius: 4px;
                                 min-width: 24px; }}
QScrollBar::handle:horizontal:hover {{ background: {grip_hov}; }}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

QSplitter::handle {{ background: transparent; }}

QGraphicsView {{ background: {t['canvas']}; border: 1px solid {t['border']};
                 border-radius: 6px; }}

QToolTip {{ background: {t['surface']}; color: {t['text']};
            border: 1px solid {t['border']}; padding: 4px; border-radius: 4px; }}

QStatusBar {{ background: {t['surface']}; border-top: 1px solid {t['border']};
              color: {t['muted']}; }}

QDialog {{ background: {t['bg']}; }}
"""


def apply_theme(app, dark: bool) -> None:
    """Fusion-стиль + палитра + QSS на всё приложение. Палитра нужна, т.к.
    QSS не красит всё (нативные диалоги, QPrintDialog)."""
    global _current
    app.setStyle(QStyleFactory.create("Fusion"))
    t = _TOKENS["dark" if dark else "light"]

    def c(k: str) -> QColor:
        return QColor(t[k])

    pal = QPalette()
    pal.setColor(QPalette.ColorRole.Window, c("bg"))
    pal.setColor(QPalette.ColorRole.WindowText, c("text"))
    pal.setColor(QPalette.ColorRole.Base, c("surface"))
    pal.setColor(QPalette.ColorRole.AlternateBase, c("border"))
    pal.setColor(QPalette.ColorRole.Text, c("text"))
    pal.setColor(QPalette.ColorRole.Button, c("surface"))
    pal.setColor(QPalette.ColorRole.ButtonText, c("text"))
    pal.setColor(QPalette.ColorRole.ToolTipBase, c("surface"))
    pal.setColor(QPalette.ColorRole.ToolTipText, c("text"))
    pal.setColor(QPalette.ColorRole.Highlight, c("accent"))
    pal.setColor(QPalette.ColorRole.HighlightedText, c("accent_text"))
    pal.setColor(QPalette.ColorRole.PlaceholderText, c("muted"))
    for role in (QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText,
                 QPalette.ColorRole.WindowText):
        pal.setColor(QPalette.ColorGroup.Disabled, role, c("muted"))
    app.setPalette(pal)
    app.setStyleSheet(stylesheet(dark))
    _current = "dark" if dark else "light"


def saved_dark() -> bool:
    return bool(QSettings(*THEME_SETTINGS).value("dark", False, type=bool))


def system_dark() -> bool:
    """Тёмная ли тема у системы (Qt 6.5+ colorScheme). На платформах без
    поддержки (offscreen) — Unknown → светлая."""
    from PyQt6.QtCore import Qt
    scheme = QGuiApplication.styleHints().colorScheme()
    return scheme == Qt.ColorScheme.Dark


def startup_dark() -> bool:
    """Тема на старте: явный выбор пользователя из QSettings перекрывает
    систему; без выбора — подхватываем тему системы."""
    s = QSettings(*THEME_SETTINGS)
    if s.contains("dark"):
        return bool(s.value("dark", False, type=bool))
    return system_dark()


def save_dark(dark: bool) -> None:
    QSettings(*THEME_SETTINGS).setValue("dark", dark)
