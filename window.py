"""Главное окно: миниатюры слева, страница с блоками в центре.

Правка текста — прямо на странице: двойной клик по рамке блока создаёт
in-place редактор (QGraphicsTextItem). Панель шрифта/размера/Применить
видна всегда; без выбранного блока её поля отключены.

Надёжность:
- открытие файла транзакционно: смена документа только после успешного
  PdfDocument(path); сбой не трогает текущий документ, undo и dirty;
- OCR-воркер получает путь + индексы страниц, сам открывает независимый
  pymupdf-документ и рендерит страницы по одной; результат привязан к
  поколению документа и отклоняется, если документ менялся;
- закрытие окна при работающем OCR: кооперативная отмена (threading.Event,
  cancel()) и отложенное закрытие; terminate не используется;
- миниатюры ленивые: список создаётся сразу, растры — по одному за тик;
  после правки обновляется точечно.
"""
import functools
import os
import threading

from PyQt6.QtCore import (
    QRectF, QSettings, QSize, Qt, QThread, QTimer, pyqtSignal,
)
from PyQt6.QtGui import (
    QAction, QColor, QFont, QFontDatabase, QIcon, QImage, QKeySequence, QPainter,
    QPen, QPixmap, QShortcut,
)
from PyQt6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog,
    QHBoxLayout, QInputDialog, QLabel, QLineEdit, QListWidget, QListWidgetItem,
    QMainWindow, QMenu, QMessageBox, QPushButton, QGraphicsRectItem,
    QGraphicsScene, QGraphicsTextItem, QGraphicsView, QSplitter, QStyle,
    QVBoxLayout, QWidget,
)
from PyQt6.QtPrintSupport import (
    QAbstractPrintDialog, QPrintDialog, QPrinter,
)

import pymupdf

import ocr
import theme
from document import (
    ImageBlock, PdfDocument, _base14_key, _clean_font_name,
)

THUMB_W = 120
VIEW_ZOOM = 2.0


def _safe_slot(fn):
    """Обёртка слота: исключение в слоте Qt по умолчанию роняет процесс
    (с несохранёнными правками). Критические слоты не должны уметь это."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except Exception as e:  # noqa: BLE001 — граница Qt/Python
            try:
                QMessageBox.critical(self, "PDF Editor",
                                     f"Внутренняя ошибка:\n{e}")
            except Exception:
                pass
            return None
    return wrapper


def parse_page_ranges(spec: str, total: int) -> list[int]:
    """'1,3,5-7' → [0,2,4,5,6]; пусто → все страницы. ValueError при выходе
    за пределы или нечисловом вводе."""
    spec = spec.strip()
    if not spec:
        return list(range(total))
    pages: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if "-" in part:
            lo, _, hi = part.partition("-")
            first, last = int(lo), int(hi)
            if first > last:
                first, last = last, first
            pages.extend(range(first - 1, last))
        else:
            pages.append(int(part) - 1)
    bad = next((p for p in pages if not 0 <= p < total), None)
    if bad is not None:
        raise ValueError(f"Нет страницы {bad + 1} (всего страниц: {total})")
    return pages


def pixmap_to_qimage(pix: pymupdf.Pixmap) -> QImage:
    return QImage(pix.samples, pix.width, pix.height, pix.stride,
                  QImage.Format.Format_RGB888)


_OCR_SETTINGS = ("pdf_editor", "pdf_editor-ocr")


def load_ocr_config() -> ocr.OcrConfig:
    """Настройки OCR: env-дефолты, перекрытые сохранёнными в QSettings."""
    env = ocr.config_from_env()
    s = QSettings(*_OCR_SETTINGS)

    def pick(key: str, default: str) -> str:
        val = s.value(key, "")
        return str(val) if val else default

    return ocr.OcrConfig(pick("base_url", env.base_url),
                         pick("model", env.model),
                         pick("api_key", env.api_key),
                         pick("font_path", env.font_path))


class BlockItem(QGraphicsRectItem):
    """Рамка блока: выделение/перетаскивание, двойной клик — правка in-place.
    Для ImageBlock: перетаскивание и «Удалить» из контекстного меню."""

    def __init__(self, rect: QRectF, win: "MainWindow"):
        super().__init__(rect)
        self.win = win
        self._press = None

    def _is_image(self) -> bool:
        idx = self.data(0)
        return (isinstance(idx, int) and 0 <= idx < len(self.win.blocks)
                and isinstance(self.win.blocks[idx], ImageBlock))

    def mouseDoubleClickEvent(self, event) -> None:
        if self._is_image():
            return  # у изображения нет текстового редактора
        self.win.start_edit(self)

    def contextMenuEvent(self, event) -> None:
        menu = QMenu()
        idx = self.data(0)
        if self._is_image():
            menu.addAction("Удалить", lambda: self.win.delete_image_block(idx))
        else:
            menu.addAction("Копировать", lambda: self.win.copy_block_text(idx))
            menu.addAction("Вырезать", lambda: self.win.cut_block_text(idx))
            menu.addAction("Удалить", lambda: self.win.delete_block_text(idx))
        menu.exec(event.screenPos())

    def mousePressEvent(self, event) -> None:
        self._press = self.pos()
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event) -> None:
        super().mouseReleaseEvent(event)
        p, self._press = self._press, None
        if p is None:
            return
        if abs(self.pos().x() - p.x()) + abs(self.pos().y() - p.y()) < 1:
            return  # клик, а не перемещение
        # Перемещение фиксируется сразу, без кнопки «Применить». Позицию
        # считаем сейчас: отложенный вызов пересоздаст сцену и этот item.
        idx = self.data(0)
        rect = self.win.scene_rect(self)
        QTimer.singleShot(0, lambda: self.win.commit_move(idx, rect))


class OcrSettingsDialog(QDialog):
    """base_url/модель/ключ/шрифт. Дефолты — env, хранение — QSettings."""

    def __init__(self, cfg: ocr.OcrConfig, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Настройки OCR")
        lay = QVBoxLayout(self)
        self.base_url = QLineEdit(cfg.base_url)
        self.base_url.setPlaceholderText("https://api.openai.com/v1")
        self.model = QLineEdit(cfg.model)
        self.model.setPlaceholderText("vision-модель, например gpt-4o-mini")
        self.key = QLineEdit(cfg.api_key)
        self.key.setEchoMode(QLineEdit.EchoMode.Password)
        self.key.setToolTip(
            "Ключ хранится в QSettings в открытом виде (локальный инструмент).")
        self.font_path = QLineEdit(cfg.font_path)
        self.font_path.setPlaceholderText(
            "TTF с кириллицей для текстового слоя (пусто — системный поиск)")
        for label, w in (("Base URL", self.base_url), ("Модель", self.model),
                         ("Ключ API", self.key),
                         ("TTF для кириллицы", self.font_path)):
            row = QHBoxLayout()
            row.addWidget(QLabel(label))
            row.addWidget(w, 1)
            lay.addLayout(row)
        btns = QHBoxLayout()
        ok = QPushButton("Сохранить")
        ok.clicked.connect(self.accept)
        cancel = QPushButton("Отмена")
        cancel.clicked.connect(self.reject)
        btns.addStretch(1)
        btns.addWidget(ok)
        btns.addWidget(cancel)
        lay.addLayout(btns)

    def config(self) -> ocr.OcrConfig:
        return ocr.OcrConfig(self.base_url.text().strip().rstrip("/"),
                             self.model.text().strip(),
                             self.key.text().strip(),
                             self.font_path.text().strip())


class OcrWorker(QThread):
    """OCR вне GUI-потока: воркер получает снимок текущего документа
    (bytes) + индексы страниц, открывает независимый pymupdf-документ и
    рендерит страницы по одной (растр не копится в памяти). Снимок
    включает несохранённые правки. Результат привязан к поколению
    документа; отмена кооперативная — threading.Event + cancel(),
    без terminate."""

    progress = pyqtSignal(int, int)  # готово страниц, всего
    ok = pyqtSignal(list)            # [(индекс страницы, [OcrBlock])]
    failed = pyqtSignal(str)

    def __init__(self, cfg: ocr.OcrConfig, data: bytes, pages: list[int],
                 zoom: float, generation: int):
        super().__init__()
        self.cfg = cfg
        self.data = data
        self.pages = list(pages)
        self.zoom = zoom
        self.generation = generation   # поколение документа на момент запуска
        self._cancel = threading.Event()

    def cancel(self) -> None:
        """Кооперативная отмена: воркер прекращает новые запросы и задачи
        на ближайшей границе (до/после запроса, между кропами)."""
        self._cancel.set()

    def run(self) -> None:
        d = None
        try:
            d = pymupdf.open(stream=self.data, filetype="pdf")
            out: list[tuple[int, list]] = []
            for n, idx in enumerate(self.pages):
                if self._cancel.is_set():
                    raise ocr.OcrCancelled("OCR отменено")
                pix = d[idx].get_pixmap(
                    matrix=pymupdf.Matrix(self.zoom, self.zoom), alpha=False)
                blocks = ocr.run_page_ocr(self.cfg, pix, self.zoom,
                                          cancel_event=self._cancel)
                pix = None  # растр страницы больше не нужен
                if blocks:
                    out.append((idx, blocks))
                self.progress.emit(n + 1, len(self.pages))
            self.ok.emit(out)
        except ocr.OcrCancelled as e:
            self.failed.emit(str(e))
        except Exception as e:
            self.failed.emit(str(e))
        finally:
            if d is not None:
                d.close()


class MainWindow(QMainWindow):
    def __init__(self, pdf_path: str | None = None):
        super().__init__()
        self.doc: PdfDocument | None = None
        self.page_idx = -1
        self.blocks = []
        self.selected = -1
        self._undo_stack = []
        self._dirty = False                            # есть несохранённые правки
        self._generation = 0                           # версия содержимого документа
        self._edited_pages: set[int] = set()           # страницы с правками с последнего undo
        self._thumb_stale: set[int] = set()            # миниатюры, требующие отрисовки
        self.ocr_worker: OcrWorker | None = None       # OCR в фоне
        self._ocr_cfg: ocr.OcrConfig | None = None     # настройки запуска
        self.overlay: QGraphicsTextItem | None = None  # in-place редактор
        self._fam_cache: dict[str, str] | None = None  # имя шрифта → семья Qt
        self.overlay_bg = None                         # белая подложка под ним
        self.overlay_idx = None                        # блок, который правим
        self.edit_rect = None                          # исходный rect блока
        self._overlay_touched = False                  # в оверлее есть набранный текст
        self._close_after_ocr = False                  # отложенное закрытие окна
        self._thumbs_sizes: list[int] = []             # ширины сплиттера до сворачивания

        self.setWindowTitle("PDF Editor")
        self.resize(1280, 860)

        # Левая панель: миниатюры страниц + полоска сворачивания влево.
        self.thumbs = QListWidget()
        self.thumbs.setMinimumWidth(THUMB_W + 30)
        self.thumbs.setIconSize(QSize(THUMB_W, THUMB_W))
        self.thumbs.setSpacing(8)
        self.thumbs.currentRowChanged.connect(self.select_page)
        self.thumbs_bar = QPushButton("«")
        self.thumbs_bar.setFixedWidth(16)
        self.thumbs_bar.setToolTip("Свернуть панель миниатюр")
        self.thumbs_bar.clicked.connect(self.toggle_thumbs)
        self.thumbs_wrap = QWidget()
        thumbs_lay = QHBoxLayout(self.thumbs_wrap)
        thumbs_lay.setContentsMargins(0, 0, 0, 0)
        thumbs_lay.setSpacing(0)
        thumbs_lay.addWidget(self.thumbs, 1)
        thumbs_lay.addWidget(self.thumbs_bar)

        # Центр: страница с рамками блоков.
        self.scene = QGraphicsScene(self)
        self.view = QGraphicsView(self.scene)
        self.scene.selectionChanged.connect(self.on_block_selected)
        self.scene.setBackgroundBrush(theme.color("canvas"))

        # Верхняя панель: параметры шрифта + Применить/Отмена.
        self.top = QWidget()
        self.top.setObjectName("topPanel")
        top_row = QHBoxLayout(self.top)
        top_row.setContentsMargins(12, 6, 12, 6)
        top_row.setSpacing(8)
        self.info = QLabel("Блок не выбран")
        self.info.setObjectName("info")
        self.info.setWordWrap(True)
        self.font_combo = QComboBox()
        self.size_spin = QDoubleSpinBox()
        self.size_spin.setRange(4.0, 72.0)
        self.size_spin.setSingleStep(0.5)
        self.size_spin.setDecimals(1)
        self.size_spin.setSuffix(" pt")
        self.size_spin.setValue(12.0)
        self.size_auto = QCheckBox("Авто")
        self.size_auto.setChecked(True)
        self.size_auto.setToolTip("Размер по строкам исходного блока")
        style = self.style()
        self.apply_btn = QPushButton("Применить (Ctrl+Enter)")
        self.apply_btn.setProperty("class", "primary")
        self.apply_btn.setIcon(style.standardIcon(
            QStyle.StandardPixmap.SP_DialogApplyButton))
        self.apply_btn.clicked.connect(self.apply_edit)
        self.cancel_btn = QPushButton("Отмена (Esc)")
        self.cancel_btn.setIcon(style.standardIcon(
            QStyle.StandardPixmap.SP_DialogCancelButton))
        self.cancel_btn.clicked.connect(self.cancel_edit)
        undo_btn = QPushButton("Отменить (Ctrl+Z)")
        undo_btn.setIcon(style.standardIcon(
            QStyle.StandardPixmap.SP_DialogResetButton))
        undo_btn.clicked.connect(self.undo)
        top_row.addWidget(self.info, 1)
        top_row.addWidget(self.font_combo)
        top_row.addWidget(self.size_auto)
        top_row.addWidget(self.size_spin)
        top_row.addWidget(self.apply_btn)
        top_row.addWidget(self.cancel_btn)
        top_row.addWidget(undo_btn)
        # Панель видна всегда: иначе при выборе блока страница прыгает вниз
        # на её высоту. Без выбора блока параметры недоступны.
        self.set_block_controls_enabled(False)

        central = QWidget()
        lay = QVBoxLayout(central)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)
        lay.addWidget(self.top)
        self.split = QSplitter(Qt.Orientation.Horizontal)
        self.split.addWidget(self.thumbs_wrap)
        self.split.addWidget(self.view)
        self.split.setStretchFactor(1, 1)
        lay.addWidget(self.split, 1)
        self.setCentralWidget(central)

        QShortcut(QKeySequence("Ctrl+Return"), self, self.apply_edit)
        QShortcut(QKeySequence("Ctrl+Z"), self, self.undo)
        QShortcut(QKeySequence("Escape"), self, self.cancel_edit)
        # Ctrl+S — тихое сохранение в текущий файл (без диалога). Хоткея
        # «Сохранить как» нет, иначе — Ambiguous shortcut overload.
        self.save_sc = QShortcut(QKeySequence("Ctrl+S"), self, self.save_quick)
        # Ctrl+C копирует текст выделенного блока; на время работы in-place
        # редактора выключается — иначе «съедает» копирование выделения
        # внутри оверлея.
        self.copy_sc = QShortcut(QKeySequence("Ctrl+C"), self, self._copy_selected)
        # Del удаляет выделенное изображение; на время работы in-place
        # редактора выключается — иначе «съедает» удаление текста в оверлее.
        self.del_sc = QShortcut(QKeySequence("Del"), self, self._delete_selected_image)

        menu = self.menuBar().addMenu("&Файл")
        act_open = QAction("&Открыть…", self)
        act_open.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_DirOpenIcon))
        act_open.setShortcut(QKeySequence.StandardKey.Open)
        act_open.triggered.connect(self.open_file_dialog)
        act_save = QAction("Сохранить &как…", self)
        act_save.setIcon(self.style().standardIcon(
            QStyle.StandardPixmap.SP_DialogSaveButton))
        # Хоткея нет: Ctrl+S занят тихим сохранением (save_quick).
        act_save.triggered.connect(self.prompt_save)
        act_print = QAction("&Печать…", self)
        act_print.setShortcut(QKeySequence("Ctrl+P"))
        act_print.triggered.connect(self.print_pages)
        menu.addAction(act_open)
        menu.addAction(act_save)
        menu.addAction(act_print)

        menu_view = self.menuBar().addMenu("&Вид")
        self.act_dark = QAction("&Тёмная тема", self, checkable=True)
        self.act_dark.setChecked(theme.is_dark())
        self.act_dark.toggled.connect(self.set_dark_theme)
        menu_view.addAction(self.act_dark)

        menu_ocr = self.menuBar().addMenu("&OCR")
        self.act_ocr_page = QAction("OCR &страницы…", self)
        self.act_ocr_page.triggered.connect(self.ocr_page)
        self.act_ocr_doc = QAction("OCR весь &документ…", self)
        self.act_ocr_doc.triggered.connect(self.ocr_document)
        self.act_ocr_settings = QAction("&Настройки OCR…", self)
        self.act_ocr_settings.triggered.connect(self.edit_ocr_settings)
        self._ocr_actions = [self.act_ocr_page, self.act_ocr_doc,
                             self.act_ocr_settings]
        menu_ocr.addAction(self.act_ocr_page)
        menu_ocr.addAction(self.act_ocr_doc)
        menu_ocr.addSeparator()
        menu_ocr.addAction(self.act_ocr_settings)

        if pdf_path:
            self.open_pdf(pdf_path)

    # -- вид и панель миниатюр --------------------------------------------
    @_safe_slot
    def toggle_thumbs(self, checked: bool = False) -> None:
        """Сворачивание панели миниатюр влево: список прячется, остаётся
        полоска с шевроном; развернуть — прежняя ширина сплиттера."""
        if self.thumbs.isHidden():
            self.thumbs.show()
            self.thumbs_bar.setText("«")
            self.thumbs_bar.setToolTip("Свернуть панель миниатюр")
            # Снимаем фиксацию ширины обёртки: сплиттер снова ресайзит её.
            self.thumbs_wrap.setMinimumWidth(0)
            self.thumbs_wrap.setMaximumWidth(16777215)
            self.split.handle(1).setVisible(True)
            if self._thumbs_sizes:
                self.split.setSizes(self._thumbs_sizes)
        else:
            self._thumbs_sizes = self.split.sizes()
            self.thumbs.hide()
            self.thumbs_bar.setText("»")
            self.thumbs_bar.setToolTip("Развернуть панель миниатюр")
            # Фиксируем обёртку по ширине полоски: ни сплиттер, ни ручка
            # не могут её ресайзить (ручку дополнительно прячем).
            self.thumbs_wrap.setFixedWidth(self.thumbs_bar.width())
            self.split.setSizes([self.thumbs_bar.width(), 16777215])
            self.split.handle(1).setVisible(False)

    @_safe_slot
    def set_dark_theme(self, dark: bool) -> None:
        theme.apply_theme(QApplication.instance(), dark)
        theme.save_dark(dark)
        self.scene.setBackgroundBrush(theme.color("canvas"))

    # -- файлы ------------------------------------------------------------
    def open_pdf(self, path: str) -> bool:
        """Открыть PDF. Транзакционно: документ меняется только после
        успешного создания PdfDocument с ненулевым числом страниц; сбой
        не трогает ни текущий документ, ни undo, ни dirty. Перед сменой —
        гварды оверлея и несохранённых правок."""
        if not self._prepare_document_change("открытием"):
            return False
        try:
            new_doc = PdfDocument(path)
        except Exception as e:
            QMessageBox.critical(self, "PDF Editor",
                                 f"Не удалось открыть файл:\n{e}")
            return False  # старый документ и его состояние не тронуты
        if new_doc.page_count == 0:
            new_doc.doc.close()
            QMessageBox.critical(self, "PDF Editor",
                                 f"В файле нет страниц:\n{path}")
            return False
        old = self.doc
        self._swap_document(new_doc, os.path.basename(path))
        if old is not None:
            old.doc.close()
        return True

    def _swap_document(self, new_doc: PdfDocument, title: str) -> None:
        """Атомарная смена документа + полный сброс GUI-состояния."""
        self.doc = new_doc
        self.selected = -1
        self._generation += 1      # прежние результаты OCR устарели
        self._undo_stack.clear()
        self._edited_pages.clear()
        self._fam_cache = None     # кэш шрифтов — по документу
        self.setWindowTitle(f"PDF Editor — {title}")
        self.info.setText("Блок не выбран")
        self.set_block_controls_enabled(False)
        self._populate_thumbs()
        self._fill_font_combo()
        self.thumbs.blockSignals(True)
        self.thumbs.setCurrentRow(0)
        self.thumbs.blockSignals(False)
        self.select_page(0)

    def _fill_font_combo(self) -> None:
        self.font_combo.blockSignals(True)
        self.font_combo.clear()
        self.font_combo.addItem("Авто (сохранить исходный)", "auto")
        for name in self.doc.embedded_font_names():
            self.font_combo.addItem(f"Встроенный: {name}", f"emb:{name}")
        seen = set()
        for _key, val in pymupdf.Base14_fontdict.items():
            if val in seen:
                continue
            seen.add(val)
            # данные — короткое зарезервированное имя (метрики корректны)
            self.font_combo.addItem(val, _base14_key(val))
        for cjk in ("china-s", "china-ss", "japan", "korea"):
            self.font_combo.addItem(f"CJK: {cjk}", cjk)
        self.font_combo.blockSignals(False)

    def _populate_thumbs(self) -> None:
        """Миниатюры лениво: список создаётся сразу, растры рендерятся по
        одному за тик цикла событий — интерфейс не блокируется."""
        self.thumbs.blockSignals(True)
        self.thumbs.clear()
        for i in range(self.doc.page_count):
            item = QListWidgetItem(f"Стр. {i + 1}")
            item.setData(Qt.ItemDataRole.UserRole, i)
            self.thumbs.addItem(item)
        self.thumbs.blockSignals(False)
        self._thumb_stale = set(range(self.doc.page_count))
        self._schedule_thumbs()

    def _schedule_thumbs(self, i: int = 0) -> None:
        if self.doc is None or i >= self.doc.page_count:
            return
        QTimer.singleShot(0, lambda i=i: self._render_thumb_step(i))

    def _render_thumb_step(self, i: int) -> None:
        if self.doc is None or i >= self.doc.page_count:
            return
        if i in self._thumb_stale:
            self._render_thumb(i)
        self._schedule_thumbs(i + 1)

    def _render_thumb(self, i: int) -> None:
        if self.doc is None or not 0 <= i < self.doc.page_count:
            return
        item = self.thumbs.item(i)
        if item is None:
            return
        item.setIcon(QIcon(QPixmap.fromImage(
            pixmap_to_qimage(self.doc.thumbnail_pixmap(i)))))
        self._thumb_stale.discard(i)

    def _refresh_thumb(self, i: int) -> None:
        """Точечное обновление одной миниатюры после правки страницы."""
        self._render_thumb(i)

    @_safe_slot
    def open_file_dialog(self, checked: bool = False) -> None:
        # checked: QAction.triggered передаёт bool, а обёртка @_safe_slot
        # (*args) не даёт PyQt усечь лишний аргумент.
        path, _ = QFileDialog.getOpenFileName(self, "Открыть PDF", "", "PDF (*.pdf)")
        if path:
            self.open_pdf(path)

    def _overlay_prompt(self, action: str) -> bool | None:
        """Активный in-place редактор: True — применить, False — отбросить,
        None — отменить действие. Без набранного текста — тихо отбросить."""
        if self.overlay is None or not self._overlay_touched:
            return False
        r = QMessageBox.question(
            self, "PDF Editor",
            f"В редакторе есть набранный, но не применённый текст.\n"
            f"Применить его перед {action}?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Yes)
        if r == QMessageBox.StandardButton.Yes:
            return True
        if r == QMessageBox.StandardButton.No:
            return False
        return None

    def _dirty_prompt(self, action: str) -> str:
        """'save' — сохранить перед действием, 'discard' — продолжить без
        сохранения, 'cancel' — отменить действие."""
        if not self._dirty:
            return "discard"
        r = QMessageBox.question(
            self, "PDF Editor",
            f"Есть несохранённые правки. Сохранить их перед {action}?",
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save)
        if r == QMessageBox.StandardButton.Save:
            return "save"
        if r == QMessageBox.StandardButton.Discard:
            return "discard"
        return "cancel"

    def _prepare_document_change(self, action: str) -> bool:
        """Гвард перед сменой/закрытием документа: набранный в оверлее
        текст не теряем (применяем или спрашиваем), несохранённые правки —
        сохраняем/отбрасываем по выбору. False — действие отменено."""
        ans = self._overlay_prompt(action)
        if ans is None:
            return False
        if ans:
            if not self.apply_edit():
                # Правка не прошла: ввод остался в оверлее, документ не менялся
                return False
        else:
            self.cancel_edit()
        what = self._dirty_prompt(action)
        if what == "save":
            if not self.prompt_save():
                return False  # сохранение не удалось — документ не меняем
        elif what != "discard":
            return False
        return True

    def save_quick(self) -> bool:
        """Ctrl+S: сохранить в текущий файл без подтверждения. Активный
        оверлей применяем явно, чтобы набранный текст попал в файл."""
        if not self.doc:
            return False
        ans = self._overlay_prompt("сохранением")
        if ans is None:
            return False
        if ans and not self.apply_edit():
            return False
        try:
            self.doc.save_as(self.doc.path)
        except Exception as e:
            QMessageBox.critical(self, "PDF Editor",
                                 f"Не удалось сохранить:\n{e}")
            return False
        self._dirty = False
        return True

    def prompt_save(self) -> bool:
        """Сохранить как. Возвращает успех. Активный оверлей применяем
        явно, чтобы набранный текст попал в файл."""
        if not self.doc:
            return False
        ans = self._overlay_prompt("сохранением")
        if ans is None:
            return False
        if ans and not self.apply_edit():
            return False
        path, _ = QFileDialog.getSaveFileName(
            self, "Сохранить как", self.doc.path, "PDF (*.pdf)")
        if not path:
            return False
        try:
            self.doc.save_as(path)
        except Exception as e:
            # Без catch исключение в слоте Qt роняет приложение вместе
            # с несохранёнными правками.
            QMessageBox.critical(self, "PDF Editor", f"Не удалось сохранить:\n{e}")
            return False
        self._dirty = False
        QMessageBox.information(self, "PDF Editor", f"Сохранено: {path}")
        return True

    def print_pages(self) -> None:
        """Печать через системный диалог: выбор страниц — номера/диапазоны
        только в нашем вводе; диапазон в диалоге Qt отключён."""
        if not self.doc:
            return
        ans = self._overlay_prompt("печатью")
        if ans is None:
            return
        if ans:
            if not self.apply_edit():
                return
        else:
            self.cancel_edit()
        spec, ok = QInputDialog.getText(
            self, "Печать",
            f"Страницы: номера через запятую или диапазоны (например 1,3,5-7).\n"
            f"Пусто — весь документ. Всего страниц: {self.doc.page_count}.")
        if not ok:
            return
        try:
            pages = parse_page_ranges(spec, self.doc.page_count)
        except ValueError as e:
            QMessageBox.warning(self, "PDF Editor", str(e))
            return
        printer = QPrinter(QPrinter.PrinterMode.HighResolution)
        printer.setDocName(os.path.basename(self.doc.path))
        dlg = QPrintDialog(printer, self)
        # Единый источник диапазона — наш ввод выше; окно Qt диапазон
        # страниц не предлагает, чтобы не было двух несогласованных фильтров.
        dlg.setOption(QAbstractPrintDialog.PrintDialogOption.PrintPageRange,
                      False)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        try:
            self.print_pages_to(printer, pages)
        except Exception as e:
            # Исключение в слоте Qt роняет приложение — как при сохранении.
            QMessageBox.critical(self, "PDF Editor", f"Не удалось напечатать:\n{e}")

    def print_pages_to(self, printer: QPrinter, pages: list[int]) -> None:
        """Печать выбранных страниц: рендер модели постранично как изображение."""
        painter = QPainter()
        if not painter.begin(printer):
            raise RuntimeError("Принтер недоступен")
        try:
            for pos, i in enumerate(pages):
                if pos:
                    if not printer.newPage():
                        raise RuntimeError(
                            "Не удалось перейти на новую страницу принтера")
                img = pixmap_to_qimage(self.doc.page_pixmap(i, zoom=2.5))
                # Логическая система координат — страница принтера в пунктах.
                page = printer.pageRect(QPrinter.Unit.Point)
                if not page.isValid():
                    page = printer.paperRect(QPrinter.Unit.Point)
                painter.setWindow(page.toRect())
                size = img.size().scaled(page.size().toSize(),
                                         Qt.AspectRatioMode.KeepAspectRatio)
                target = QRectF(
                    page.x() + (page.width() - size.width()) / 2,
                    page.y() + (page.height() - size.height()) / 2,
                    size.width(), size.height())
                painter.drawImage(target, img)
        finally:
            painter.end()

    def set_block_controls_enabled(self, on: bool) -> None:
        """Параметры шрифта и Применить/Отмена — только при выбранном блоке."""
        for w in (self.font_combo, self.size_auto, self.size_spin,
                  self.apply_btn, self.cancel_btn):
            w.setEnabled(on)

    # -- OCR --------------------------------------------------------------
    def edit_ocr_settings(self) -> None:
        dlg = OcrSettingsDialog(load_ocr_config(), self)
        if dlg.exec() != QDialog.DialogCode.Accepted:
            return
        cfg = dlg.config()
        s = QSettings(*_OCR_SETTINGS)
        for key, val in (("base_url", cfg.base_url), ("model", cfg.model),
                         ("api_key", cfg.api_key),
                         ("font_path", cfg.font_path)):
            s.setValue(key, val)
        s.sync()

    def ocr_page(self) -> None:
        if self.doc and self.page_idx >= 0:
            self.run_ocr([self.page_idx])

    def ocr_document(self) -> None:
        if self.doc:
            self.run_ocr(list(range(self.doc.page_count)))

    def run_ocr(self, pages: list[int]) -> bool:
        """OCR выбранных страниц в фоне. Воркер получает снимок текущего
        документа + индексы и сам рендерит страницы по одной (растры не
        держатся в GUI). Результат привязан к поколению документа: если до
        завершения документ изменят — применение отменяется."""
        if not self.doc or self.ocr_worker is not None or not pages:
            return False
        cfg = load_ocr_config()
        if not cfg.configured():
            QMessageBox.warning(self, "OCR",
                                "Не заданы base_url, модель или ключ API.\n"
                                "Открою настройки OCR.")
            self.edit_ocr_settings()
            return False
        # shortcut: повёрнутые страницы пропускаем — текст вставился бы
        # вместе с поворотом страницы; апгрейд — пересчёт через матрицу.
        rotated = [i for i in pages if self.doc.doc[i].rotation % 360]
        pages = [i for i in pages if i not in rotated]
        if rotated:
            QMessageBox.warning(self, "OCR",
                                "Пропущены повёрнутые страницы: "
                                + ", ".join(str(i + 1) for i in rotated))
        if not pages:
            return False
        with_text = [i for i in pages
                     if self.doc.doc[i].get_text().strip()]
        if with_text:
            reply = QMessageBox.question(
                self, "OCR",
                "На страницах уже есть текстовый слой: "
                + ", ".join(str(i + 1) for i in with_text)
                + ". Добавить ещё один?")
            if reply != QMessageBox.StandardButton.Yes:
                return False
        self._ocr_cfg = cfg
        self.ocr_worker = OcrWorker(cfg, self.doc.doc.tobytes(), pages,
                                    VIEW_ZOOM, self._generation)
        self.ocr_worker.progress.connect(self._ocr_progress)
        self.ocr_worker.ok.connect(self._ocr_done)
        self.ocr_worker.failed.connect(self._ocr_failed)
        for a in self._ocr_actions:
            a.setEnabled(False)
        QApplication.setOverrideCursor(Qt.CursorShape.BusyCursor)
        self.statusBar().showMessage(f"OCR: 0/{len(pages)}")
        self.ocr_worker.start()
        return True

    @_safe_slot
    def _ocr_progress(self, done: int, total: int) -> None:
        self.statusBar().showMessage(f"OCR: {done}/{total}")

    @_safe_slot
    def _ocr_done(self, results: list) -> None:
        w = self._ocr_finish()
        if w is None or w.generation != self._generation:
            # Документ менялся с запуска OCR (правка, undo, новый файл):
            # результаты старого поколения применять нельзя.
            QMessageBox.information(
                self, "OCR",
                "Результат OCR устарел: документ изменился. Ничего не вставлено.")
            return
        if not results:
            QMessageBox.information(self, "OCR",
                                    "Текст на страницах не найден.")
            return
        was_dirty = self._dirty
        self._snapshot()
        try:
            for idx, blocks in results:
                self.doc.apply_ocr(idx, blocks,
                                   font_path=self._ocr_cfg.font_path)
        except Exception as e:
            # apply_ocr exception-safe: документ у модели уже восстановлен,
            # снимок возвращаем откатом, dirty возвращаем как было.
            self.undo()
            self._dirty = was_dirty
            QMessageBox.critical(self, "OCR",
                                 f"Не удалось вставить текст:\n{e}")
            return
        self._dirty = True
        self._bump()
        self.select_page(self.page_idx)
        for idx, _blocks in results:
            self._edited_pages.add(idx)
            self._refresh_thumb(idx)
        total = sum(len(b) for _i, b in results)
        self.info.setText(f"OCR: добавлено блоков {total} (Ctrl+Z — отменить)")

    @_safe_slot
    def _ocr_failed(self, msg: str) -> None:
        self._ocr_finish()
        QMessageBox.critical(self, "OCR",
                             f"OCR прерван, изменений нет:\n{msg}")

    def _ocr_finish(self) -> OcrWorker | None:
        """Завершение OCR-фазы: воркер отпускаем (кооперативная отмена как
        страховка + ограниченное ожидание, terminate не используется)."""
        w, self.ocr_worker = self.ocr_worker, None
        if w is not None:
            w.cancel()
            w.wait(5000)
        for a in self._ocr_actions:
            a.setEnabled(True)
        QApplication.restoreOverrideCursor()
        self.statusBar().clearMessage()
        return w

    def _bump(self) -> None:
        """Содержимое документа изменилось: результаты OCR старого
        поколения отклоняются."""
        self._generation += 1

    # -- страницы и блоки -------------------------------------------------
    @_safe_slot
    def select_page(self, row: int) -> None:
        if not self.doc or row < 0 or row >= self.doc.page_count:
            return
        self.cancel_edit()  # сброс оверлея и его привязки к блоку
        self.page_idx = row
        self.selected = -1
        self.scene.clear()
        self.info.setText("Блок не выбран")
        self.set_block_controls_enabled(False)
        pix = self.doc.page_pixmap(self.page_idx, zoom=VIEW_ZOOM)
        self.scene.addPixmap(QPixmap.fromImage(pixmap_to_qimage(pix)))
        self.blocks = (self.doc.blocks(self.page_idx)
                       + self.doc.image_blocks(self.page_idx))
        for n, b in enumerate(self.blocks):
            r = BlockItem(QRectF(b.rect.x0 * VIEW_ZOOM, b.rect.y0 * VIEW_ZOOM,
                                 b.rect.width * VIEW_ZOOM, b.rect.height * VIEW_ZOOM), self)
            if isinstance(b, ImageBlock):
                c = theme.color("block_image")
            else:
                c = theme.color("block_text")
            pen_c = QColor(c)
            pen_c.setAlpha(160)
            brush_c = QColor(c)
            brush_c.setAlpha(30)
            r.setPen(QPen(pen_c, 1))
            r.setBrush(brush_c)
            r.setFlag(QGraphicsRectItem.GraphicsItemFlag.ItemIsSelectable)
            r.setFlag(QGraphicsRectItem.GraphicsItemFlag.ItemIsMovable)
            r.setFlag(QGraphicsRectItem.GraphicsItemFlag.ItemSendsGeometryChanges)
            r.setData(0, n)
            self.scene.addItem(r)

    @_safe_slot
    def on_block_selected(self) -> None:
        items = [it for it in self.scene.selectedItems() if isinstance(it, BlockItem)]
        if not items:
            if self.overlay is not None:
                # Клик мимо блоков при открытом редакторе — выход без правки.
                self.cancel_edit()
            self.selected = -1  # снятие выделения сбрасывает выбор блока
            self.info.setText("Блок не выбран")
            self.set_block_controls_enabled(False)
            return
        b = self.blocks[items[0].data(0)]
        if isinstance(b, ImageBlock):
            self.selected = items[0].data(0)
            self.info.setText(
                f"Изображение {b.width}×{b.height} px "
                f"(перетащить мышью, правая кнопка — удалить)")
            self.set_block_controls_enabled(False)
            return
        self.selected = items[0].data(0)
        self.info.setText(f"Шрифт: {b.font} · {b.size:g} pt (двойной клик — правка)")
        self.size_spin.setValue(b.size)
        self.size_auto.setChecked(True)
        # «Авто»: шрифт каждого прогона берётся из модели. Выставлять здесь
        # шрифт первого спана нельзя — это override на весь блок, и блок со
        # смешанными начертаниями становился целиком жирным.
        self.font_combo.setCurrentIndex(0)
        self.set_block_controls_enabled(True)

    # -- правка in-place --------------------------------------------------
    def copy_block_text(self, idx: int) -> None:
        """Текст блока (в т.ч. ячейки таблицы) в буфер обмена.
        ImageBlock текста не имеет — пропускается."""
        if isinstance(idx, int) and 0 <= idx < len(self.blocks) \
                and not isinstance(self.blocks[idx], ImageBlock):
            QApplication.clipboard().setText(self.blocks[idx].text)

    def _copy_selected(self) -> None:
        items = [it for it in self.scene.selectedItems() if isinstance(it, BlockItem)]
        if items:
            self.copy_block_text(items[0].data(0))

    @_safe_slot
    def _delete_selected_image(self) -> None:
        """Del на выделенном изображении — то же, что «Удалить» из меню ПКМ.
        Текстовые блоки Del не трогает (их удаление — намеренная правка из
        контекстного меню), при открытом оверлее хоткей выключен."""
        items = [it for it in self.scene.selectedItems() if isinstance(it, BlockItem)]
        if not items:
            return
        idx = items[0].data(0)
        if isinstance(idx, int) and 0 <= idx < len(self.blocks) \
                and isinstance(self.blocks[idx], ImageBlock):
            self.delete_image_block(idx)

    def cut_block_text(self, idx: int) -> None:
        """Копировать текст блока и удалить его (undo — Ctrl+Z)."""
        self.copy_block_text(idx)
        self.delete_block_text(idx)

    def delete_block_text(self, idx: int) -> None:
        """Удалить текст блока — та же правка через модель (undo — Ctrl+Z).
        Для изображения — удаление самого размещения (delete_image)."""
        if isinstance(idx, int) and 0 <= idx < len(self.blocks):
            if isinstance(self.blocks[idx], ImageBlock):
                self.delete_image_block(idx)
                return
            self._submit(self.blocks[idx], "", None)
            self.selected = -1

    def _qt_family(self, font_name: str) -> str:
        """Семейство Qt для шрифта блока: буфер встроенного TTF/OTF
        загружается через QFontDatabase (кэш — одна загрузка на шрифт).
        Пустая строка — подмена по имени (Base-14 или сбой загрузки).
        Кэш принадлежит документу и сбрасывается при смене документа."""
        if self._fam_cache is None:
            self._fam_cache = {}
        key = _clean_font_name(font_name).lower()
        if key in self._fam_cache:
            return self._fam_cache[key]
        fam = ""
        buf = (self.doc.embedded_font_buffer(self.page_idx, font_name)
               if self.doc else None)
        if buf:
            fid = QFontDatabase.addApplicationFontFromData(buf)
            fams = QFontDatabase.applicationFontFamilies(fid)
            if fams:
                fam = fams[0]
        self._fam_cache[key] = fam
        return fam

    def start_edit(self, item: BlockItem) -> None:
        if not self.doc or not self.blocks:
            return
        idx = item.data(0)
        if not isinstance(idx, int) or not 0 <= idx < len(self.blocks):
            return
        if isinstance(self.blocks[idx], ImageBlock):
            return  # у изображения нет in-place правки
        self.cancel_edit()
        item.setSelected(True)
        self.overlay_idx = idx
        b = self.blocks[idx]
        rect = item.sceneBoundingRect()
        self.edit_rect = rect
        self.overlay_bg = self.scene.addRect(
            rect, pen=QPen(Qt.PenStyle.NoPen), brush=theme.color("overlay_bg"))
        t = QGraphicsTextItem()
        # Гарнитура оверлея: встроенный TTF/OTF шрифта блока грузится через
        # QFontDatabase — точная гарнитура и пропорции. Кегль в px сцены:
        # сцена масштабирована VIEW_ZOOM (1 пункт страницы = VIEW_ZOOM px),
        # поэтому text = size * VIEW_ZOOM — визуально 1:1 с блоком при
        # любом DPI (QFont.pixelSize не зависит от DPI).
        fam = self._qt_family(b.font)
        f = QFont(fam) if fam else QFont(_clean_font_name(b.font))
        f.setPixelSize(max(1, round(b.size * VIEW_ZOOM)))
        t.setFont(f)
        t.setDefaultTextColor(theme.color("overlay_text"))
        t.setPlainText(b.text)
        # Без ограничения ширины: текст не переносится сам, только по Enter.
        t.setTextWidth(-1)
        t.setPos(rect.topLeft())
        t.setTextInteractionFlags(Qt.TextInteractionFlag.TextEditorInteraction)
        t.setFlag(QGraphicsRectItem.GraphicsItemFlag.ItemIsFocusable, True)
        t.setZValue(1)
        self.overlay = t
        self.scene.addItem(t)
        self._overlay_touched = False
        t.document().contentsChanged.connect(self._on_overlay_changed)
        self._fit_overlay_bg()
        t.setFocus()
        self.copy_sc.setEnabled(False)  # оверлей открыт — Ctrl+C работает в нём
        self.del_sc.setEnabled(False)   # и Del — удаляет текст в оверлее

    def _on_overlay_changed(self) -> None:
        """Набор текста в оверлее: маркер «есть неприменённый ввод»."""
        self._overlay_touched = True
        self._fit_overlay_bg()

    def _fit_overlay_bg(self) -> None:
        """Подложка растёт вместе с текстом по горизонтали и вертикали."""
        if self.overlay is None or self.overlay_bg is None:
            return
        r = self.overlay.mapRectToScene(self.overlay.boundingRect())
        self.overlay_bg.setRect(r.united(self.edit_rect))

    def _overlay_text(self) -> str:
        # toPlainText() может дать U+2029 как разделитель абзацев —
        # приводим к "\n" (модель делит текст по "\n").
        if self.overlay is None:
            return ""
        return self.overlay.toPlainText().replace("\u2029", "\n")

    def cancel_edit(self) -> None:
        """Закрыть in-place редактор без применения: сбрасываем не только
        сам оверлей, но и его привязку к блоку (overlay_idx/edit_rect)."""
        t, self.overlay = self.overlay, None
        bg, self.overlay_bg = self.overlay_bg, None
        self.overlay_idx = None
        self.edit_rect = None
        self._overlay_touched = False
        if bg is not None:
            self.scene.removeItem(bg)
        if t is not None:
            self.scene.removeItem(t)
        self.copy_sc.setEnabled(True)  # Ctrl+C снова копирует блок
        self.del_sc.setEnabled(True)

    def scene_rect(self, item: BlockItem) -> pymupdf.Rect:
        """Rect рамки в координатах PDF (сцена масштабирована VIEW_ZOOM)."""
        sr = item.sceneBoundingRect()
        return pymupdf.Rect(sr.x() / VIEW_ZOOM, sr.y() / VIEW_ZOOM,
                            (sr.x() + sr.width()) / VIEW_ZOOM,
                            (sr.y() + sr.height()) / VIEW_ZOOM)

    def _snapshot(self) -> None:
        """Снимок документа для undo: не больше 20 шагов и 64 МБ."""
        self._undo_stack.append(self.doc.doc.tobytes())
        total = sum(len(d) for d in self._undo_stack)

        while len(self._undo_stack) > 1 and (
                len(self._undo_stack) > 20 or total > 64 * 1024 * 1024):
            total -= len(self._undo_stack.pop(0))

    def _redraw_keep_overlay(self, idx, text: str | None) -> None:
        """Перерисовка страницы по фактическому состоянию документа с
        восстановлением оверлея и набранного текста (ввод не теряем)."""
        self.select_page(self.page_idx)
        if text is None or idx is None or not 0 <= idx < len(self.blocks):
            return
        item = next((it for it in self.scene.items()
                     if isinstance(it, BlockItem) and it.data(0) == idx), None)
        if item is None:
            return
        self.start_edit(item)
        if self.overlay is not None:
            self.overlay.setPlainText(text)
            self._overlay_touched = True

    def _submit(self, b, text: str, target: pymupdf.Rect | None,
                choice: str | None = None, font_size: float | None = None) -> bool:
        """Общая точка применения: undo-снимок, правка модели, перерисовка.
        Возвращает успех. При ошибке модели: снимок откатывается, dirty и
        поколение не меняются, страница перерисовывается по фактическому
        состоянию документа, набранный текст сохраняется в оверлее."""
        keep_text = self._overlay_text() if self.overlay is not None else None
        keep_idx = self.overlay_idx
        self._snapshot()
        try:
            self.doc.set_text(self.page_idx, b, text, font_choice=choice,
                              font_size=font_size, insert_rect=target)
        except Exception as e:
            self._undo_stack.pop()  # документ не изменился — снимок не нужен
            self._redraw_keep_overlay(keep_idx, keep_text)
            QMessageBox.critical(self, "PDF Editor", f"Ошибка редактирования:\n{e}")
            return False
        self._dirty = True
        self._bump()
        # Оверлей больше не нужен: снимок уже в undo, страницу перерисуем.
        self.overlay = None
        self.overlay_bg = None
        self.overlay_idx = None
        self.edit_rect = None
        self._overlay_touched = False
        self.copy_sc.setEnabled(True)  # оверлей закрыт — Ctrl+C снова у блока
        self.del_sc.setEnabled(True)
        self.select_page(self.page_idx)
        self._edited_pages.add(self.page_idx)
        self._refresh_thumb(self.page_idx)
        self.info.setText("Изменено (Ctrl+Z — отменить)")
        return True

    def apply_edit(self) -> bool:
        """Применить текст из редактора и/или шрифт с размером к блоку.
        Применяется только актуальный блок; возвращает успех."""
        try:
            return self._apply_edit_impl()
        except Exception as e:
            QMessageBox.critical(self, "PDF Editor", f"Внутренняя ошибка:\n{e}")
            return False

    def _apply_edit_impl(self) -> bool:
        if not self.doc:
            return False
        idx = self.overlay_idx if self.overlay is not None else self.selected
        if not isinstance(idx, int) or not 0 <= idx < len(self.blocks):
            return False
        b = self.blocks[idx]
        target = None
        for it in self.scene.items():
            if isinstance(it, BlockItem) and it.data(0) == idx:
                target = self.scene_rect(it)
                break
        text = self._overlay_text() if self.overlay is not None else b.text
        return self._submit(b, text, target, self.font_combo.currentData(),
                            None if self.size_auto.isChecked()
                            else self.size_spin.value())

    def _image_action(self, op) -> bool:
        """Общая точка операций с изображением (перемещение/удаление):
        undo-снимок, правка модели, перерисовка. При ошибке модели снимок
        откатывается, dirty и поколение не меняются."""
        self._snapshot()
        try:
            op()
        except Exception as e:
            self._undo_stack.pop()  # документ не изменился — снимок не нужен
            self.select_page(self.page_idx)
            QMessageBox.critical(self, "PDF Editor",
                                 f"Ошибка операции с изображением:\n{e}")
            return False
        self._dirty = True
        self._bump()
        self.select_page(self.page_idx)
        self._edited_pages.add(self.page_idx)
        self._refresh_thumb(self.page_idx)
        self.info.setText("Изменено (Ctrl+Z — отменить)")
        return True

    def delete_image_block(self, idx) -> None:
        """Удалить изображение из контекстного меню (undo — Ctrl+Z)."""
        if isinstance(idx, int) and 0 <= idx < len(self.blocks) \
                and isinstance(self.blocks[idx], ImageBlock):
            self._image_action(
                lambda: self.doc.delete_image(self.page_idx, self.blocks[idx]))
            self.selected = -1

    @_safe_slot
    def commit_move(self, idx, target: pymupdf.Rect) -> None:
        """Перемещение мышью: фиксируется сразу, текст встаёт на новое место.
        ImageBlock перемещается через модель (move_image)."""
        if not self.doc or not isinstance(idx, int) or not 0 <= idx < len(self.blocks):
            return
        old = self.blocks[idx]
        if isinstance(old, ImageBlock):
            self._image_action(
                lambda: self.doc.move_image(self.page_idx, old, target))
            return
        if self.overlay is not None:
            # Набранный текст не выбрасываем: применяем его до перемещения,
            # затем ищем сдвинутый блок заново (страница перерисована).
            if not self.apply_edit():
                return
            idx = next((i for i, b in enumerate(self.blocks)
                        if abs(b.rect.x0 - old.rect.x0) < 1
                        and abs(b.rect.y0 - old.rect.y0) < 1), None)
            if idx is None:
                return
        self._submit(self.blocks[idx], self.blocks[idx].text, target)

    def undo(self) -> None:
        """Ctrl+Z: при активном in-place редакторе — локальный undo текста
        оверлея (QShortcut перехватывает клавишу); вне оверлея — undo
        документа. Новый документ открывается ДО закрытия старого: сбой
        сохраняет и текущий документ, и снимок, dirty не искажается."""
        if self.overlay is not None:
            self.overlay.document().undo()
            return
        if not self.doc or not self._undo_stack:
            return
        data = self._undo_stack[-1]
        try:
            nd = pymupdf.open(stream=data, filetype="pdf")
        except Exception as e:
            QMessageBox.critical(self, "PDF Editor", f"Не удалось отменить:\n{e}")
            return  # снимок остаётся в стеке, документ не тронут
        old = self.doc.doc
        self.doc.doc = nd
        old.close()
        self._undo_stack.pop()
        self._bump()
        self._fam_cache = {}  # буферы шрифтов могли измениться
        self._dirty = True    # состояние после undo — не сохранённый файл
        self.cancel_edit()
        self.page_idx = min(self.page_idx, self.doc.page_count - 1)
        self.select_page(self.page_idx)
        # Точечные обновления миниатюр: текущая страница сразу, страницы
        # прошлых правок — лениво, по одному растру за тик.
        self._refresh_thumb(self.page_idx)
        self._thumb_stale |= {p for p in self._edited_pages
                              if p != self.page_idx}
        self._edited_pages.clear()
        self._schedule_thumbs()
        self.info.setText("Отменено (Ctrl+Z)")

    def closeEvent(self, event) -> None:
        if self.ocr_worker is not None:
            # QThread.terminate() запрещён: кооперативная отмена и
            # отложенное закрытие после завершения воркера.
            self.ocr_worker.cancel()
            if not self._close_after_ocr:
                self._close_after_ocr = True
                self.statusBar().showMessage(
                    "OCR отменяется — окно закроется автоматически…")
                self._poll_close()
            event.ignore()
            return
        self._close_after_ocr = False
        if not self._prepare_document_change("закрытием"):
            event.ignore()
            return
        event.accept()

    def _poll_close(self) -> None:
        """Отложенное закрытие: ждём кооперативного завершения воркера."""
        if self.ocr_worker is None:
            self.statusBar().clearMessage()
            self.close()
            return
        QTimer.singleShot(100, self._poll_close)
