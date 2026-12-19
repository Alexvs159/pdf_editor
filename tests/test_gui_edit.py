"""GUI-смоки правки на канве. Запуск: QT_QPA_PLATFORM=offscreen .venv/bin/python tests/test_gui_edit.py"""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication, QFileDialog, QMessageBox

import pymupdf

app = QApplication(sys.argv)

import ocr
import theme
import window as _window
from window import BlockItem, MainWindow, parse_page_ranges

def _system_font(filename: str) -> str | None:
    for root in ("/usr/share/fonts/TTF", "/usr/share/fonts/truetype/dejavu",
                 "C:\\Windows\\Fonts", "/System/Library/Fonts/Supplemental"):
        path = os.path.join(root, filename)
        if os.path.isfile(path):
            return path
    return None

# Пример PDF создаём сами: в репозитории нет тестовых файлов (*.pdf в gitignore).
TMP = tempfile.mkdtemp()
SAMPLE = os.path.join(TMP, "sample.pdf")
_doc = pymupdf.open()
_page = _doc.new_page()
_page.insert_textbox(pymupdf.Rect(72, 72, 400, 120), "Hello world test",
                     fontname="helv", fontsize=12)
_page.insert_htmlbox(
    pymupdf.Rect(72, 200, 400, 260),
    '<span style="font-size:12pt"><b>Bold start</b> regular tail here</span>')
_page.insert_textbox(pymupdf.Rect(72, 320, 400, 380), "Second block for move",
                     fontname="helv", fontsize=12)
_doc.save(SAMPLE)
_doc.close()

# Двухстраничный пример (печать двух разных страниц) и пустой (0 страниц).
TWO = os.path.join(TMP, "two.pdf")
_d2 = pymupdf.open()
_p1 = _d2.new_page()
_p1.insert_text((72, 100), "PAGE ONE MARK", fontname="helv", fontsize=24)
_p2 = _d2.new_page()
_p2.insert_text((72, 100), "PAGE TWO MARK", fontname="helv", fontsize=24)
_d2.save(TWO)
_d2.close()

EMPTY = os.path.join(TMP, "empty.pdf")


def _write_empty_pdf(path: str) -> None:
    """Минимальный корректный PDF без страниц (pymupdf не сохраняет 0 стр.)."""
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [] /Count 0 >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objs, start=1):
        offsets.append(len(out))
        out += f"{n} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(objs) + 1}\n".encode()
    out += b"0000000000 65535 f \n"
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += (f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_at}\n%%EOF\n").encode()
    with open(path, "wb") as f:
        f.write(bytes(out))


_write_empty_pdf(EMPTY)

# --- глушим модальные диалоги: ответы задаёт ANSWERS -----------------------
ANSWERS = {"overlay": "default", "dirty": "discard", "generic": "yes"}
ERRORS = []


def _fake_question(*a, **k):
    text = str(a[2] if len(a) > 2 else "")
    if "не применённый текст" in text:  # _overlay_prompt
        return {"apply": QMessageBox.StandardButton.Yes,
                "discard": QMessageBox.StandardButton.No,
                "cancel": QMessageBox.StandardButton.Cancel,
                "default": QMessageBox.StandardButton.Yes}[ANSWERS["overlay"]]
    if "несохранённые правки" in text:  # _dirty_prompt
        return {"save": QMessageBox.StandardButton.Save,
                "discard": QMessageBox.StandardButton.Discard,
                "cancel": QMessageBox.StandardButton.Cancel}[ANSWERS["dirty"]]
    return QMessageBox.StandardButton.Yes  # OCR поверх текста и пр.


QMessageBox.question = _fake_question
QMessageBox.information = lambda *a, **k: QMessageBox.StandardButton.Ok
QMessageBox.critical = lambda *a, **k: (
    ERRORS.append(str(a[2] if len(a) > 2 else "")),
    QMessageBox.StandardButton.Ok)[1]
QFileDialog.getSaveFileName = staticmethod(
    lambda *a, **k: (os.path.join(TMP, "unused.pdf"), ""))
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: ("", ""))

def is_bold(name: str) -> bool:
    return "bold" in name.lower()


WIN = MainWindow(pdf_path=SAMPLE)
WIN.resize(1280, 860)
WIN.show()

failures = []


def check(name, cond):
    print(("OK " if cond else "FAIL ") + name)
    if not cond:
        failures.append(name)


def find_block(substr):
    for it in WIN.scene.items():
        if isinstance(it, BlockItem) and substr in WIN.blocks[it.data(0)].text:
            return it
    return None


def item_text(item: BlockItem) -> str:
    return WIN.blocks[item.data(0)].text


# --- 1. открытие файла, выбор страницы
WIN.thumbs.setCurrentRow(0)
check("1. страница открыта", WIN.page_idx == 0 and WIN.blocks and WIN.top.isVisible())
check("1. без выбора блока параметры недоступны",
      not WIN.font_combo.isEnabled() and not WIN.size_spin.isEnabled()
      and not WIN.apply_btn.isEnabled())
geo_before = WIN.view.geometry()

# --- 2. двойной клик -> оверлей
item = find_block("")
check("2. есть блоки на странице", item is not None)
orig_idx = item.data(0)
orig = WIN.blocks[orig_idx]
t0 = orig.text
WIN.start_edit(item)
ov = WIN.overlay
check("2. оверлей создан", ov is not None and WIN.overlay_bg is not None)
check("2. текст оверлея = block.text",
      ov is not None and ov.toPlainText().replace("\u2029", "\n") == t0)
pos_ok = abs(ov.pos().x() - orig.rect.x0 * 2.0) < 1 and abs(ov.pos().y() - orig.rect.y0 * 2.0) < 1
check("2. оверлей на месте блока", pos_ok)
check("2. фокус в оверлее", WIN.scene.focusItem() is ov)
# Кегль оверлея = кегль блока в px сцены (сцена × VIEW_ZOOM): иначе
# редактор рисует текст мельче/крупнее страницы.
fpx = ov.font().pixelSize()
check("2. кегль оверлея = кеглю блока",
      fpx == max(1, round(orig.size * 2.0)))

# --- 2b. одиночный клик — панель появляется при выделении
sel_item = find_block(t0.split("\n")[0][:10])
sprinkled = sel_item.data(0)
sel_item.setSelected(True)
check("2b. одиночный клик выбирает блок",
      WIN.selected == sprinkled and WIN.top.isVisible())
check("2b. параметры стали доступны",
      WIN.font_combo.isEnabled() and WIN.size_spin.isEnabled()
      and WIN.apply_btn.isEnabled())
check("2b. выбор блока не сдвигает страницу", WIN.view.geometry() == geo_before)

# --- 3. правка с явным "\n" + Применить
ov.setPlainText(t0 + "\nНовая строка проверки")
raw = ov.toPlainText()
print(f"(эмпирика) raw toPlainText после '\\n': {raw[-10:]!r}")
check("3. явный '\\n' дошёл до модели текстом '\\n'",
      WIN._overlay_text() == t0 + "\nНовая строка проверки")
WIN.font_combo.setCurrentIndex(0)  # Авто
WIN.size_auto.setChecked(True)
WIN.apply_edit()
got = {i: b for i, b in enumerate(WIN.blocks) if "Новая строка проверки" in b.text}
check("3. новая строка применена и есть на странице", bool(got))
check("3. оверлей закрыт", WIN.overlay is None)
new_idx = next(iter(got))
check("3. переносы '\\n' сохранились", len(got[new_idx].text.split("\n")) == len(t0.split("\n")) + 1)
new_sizes = [ls["size"] for ls in got[new_idx].line_styles]
orig_sizes = [ls["size"] for ls in orig.line_styles]
check("3. Авто: построчные размеры исходных строк сохранены",
      all(abs(s - o) < 0.3 for s, o in zip(new_sizes, orig_sizes)))
applied = got[new_idx]

# --- 5. undo возвращает старый текст
check("5. undo-снимок есть", bool(WIN._undo_stack))
WIN.undo()
check("5. старый текст вернулся", "Новая строка проверки" not in WIN.doc.blocks(0) and
      not any("Новая строка проверки" in b.text for b in WIN.blocks))

# --- 4. Esc/Отмена не применяет правки
item = find_block(t0[:15])
WIN.start_edit(item)
lv = WIN.overlay
check("4. панель шрифта видима при правке", WIN.top.isVisible())
lv.setPlainText("ZZZ ESC TEST")
WIN.cancel_edit()
WIN.undo()  # убрать возможный висящий снимок 5-го пункта не нужен: правки не было
check("4. после Отмена/Esc текст не изменился",
      not any("ZZZ ESC TEST" in b.text for b in WIN.blocks))

# --- 6. перетаскивание рамки + Применить -> текст в новом месте
item = find_block(t0[:15])
idx = item.data(0)
b0 = WIN.blocks[idx]
item.setSelected(True)
dx, dy = 30, 20  # в сценных координатах (= 15,10 pt)
item.moveBy(dx, dy)
WIN.start_edit(item)  # start_edit не сбрасывает геометрию
check("6. правка после перемещения по-прежнему работает", WIN.overlay is not None)
WIN.apply_edit()
moved = [b for b in WIN.blocks if b.text == b0.text]
check("6. блок найден на новом месте",
      bool(moved) and abs(moved[0].rect.x0 - (b0.rect.x0 + dx / 2.0)) < 2.0
      and abs(moved[0].rect.y0 - (b0.rect.y0 + dy / 2.0)) < 8.0)

# --- 7a. размер override: size_spin работает (блок с шага 6, текст t0)
item = find_block(t0[:15])
t_7a = item_text(item)
check("7a. единственный блок с текстом t0",
      sum(1 for b in WIN.blocks if b.text == t_7a) == 1)
WIN.start_edit(item)
WIN.size_auto.setChecked(False)
WIN.size_spin.setValue(8.0)
WIN.apply_edit()
i2 = next(i for i, b in enumerate(WIN.blocks) if b.text == t_7a)
sizes = [ls["size"] for ls in WIN.blocks[i2].line_styles]
check("7a. размер override 8pt применился ко всем строкам",
      sizes and all(abs(s - 8.0) < 0.6 for s in sizes))

# --- 7b. Авто: правка тем же текстом сохраняет текст/размеры
item = find_block(t0[:15])
idx = item.data(0)
before_t = WIN.blocks[idx].text
before_sizes = [ls["size"] for ls in WIN.blocks[idx].line_styles]
WIN.start_edit(item)
WIN.size_auto.setChecked(True)
WIN.font_combo.setCurrentIndex(0)
WIN.apply_edit()
i3 = next(i for i, b in enumerate(WIN.blocks) if b.text == before_t)
after_sizes = [ls["size"] for ls in WIN.blocks[i3].line_styles]
check("7b. Авто roundtrip: текст не изменился", WIN.blocks[i3].text == before_t)
check("7b. Авто roundtrip: размеры стабильны",
      len(before_sizes) == len(after_sizes)
      and all(abs(a - b) < 0.3 for a, b in zip(before_sizes, after_sizes)))

# --- 4b. клик мимо блоков закрывает редактор без изменений
item = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(item)
WIN.overlay.setPlainText("QQQ MISS")
item.setSelected(False)
check("4b. клик мимо блоков закрывает редактор", WIN.overlay is None)
check("4b. текст не изменился", not any("QQQ MISS" in b.text for b in WIN.blocks))

# --- 8. оверлей растёт по ширине и не переносит строку сам
item = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(item)
ov = WIN.overlay
w1, h1 = ov.boundingRect().width(), ov.boundingRect().height()
ov.setPlainText(ov.toPlainText().split("\n")[0] + " " + "LONGER TEXT " * 6)
w2, h2 = ov.boundingRect().width(), ov.boundingRect().height()
check("8. оверлей вырос по ширине", w2 > w1 * 1.4)
check("8. переноса нет (высота не выросла)", h2 <= h1 + 0.5)
check("8. подложка закрывает текст", WIN.overlay_bg.rect().width() >= w2 - 1)
WIN.cancel_edit()
check("8. отмена убирает оверлей", WIN.overlay is None)

# --- 9. блок со смешанными начертаниями не становится целиком жирным
mixed = next(i for i, b in enumerate(WIN.blocks) if b.text.startswith("Bold start"))
item = next(it for it in WIN.scene.items() if isinstance(it, BlockItem) and it.data(0) == mixed)
item.setSelected(True)
WIN.on_block_selected()
check("9. шрифт = Авто (нет override на весь блок)",
      WIN.font_combo.currentData() == "auto")
WIN.start_edit(item)
WIN.overlay.setPlainText(
    WIN.overlay.toPlainText().replace("regular", "regular (kept)"))
WIN.apply_edit()
b9 = next(x for x in WIN.blocks if x.text.startswith("Bold start"))
runs9 = [r for line in b9.line_runs for r in line]
check("9. начертания сохранены",
      len(runs9) >= 2 and is_bold(runs9[0]["font"])
      and not is_bold(runs9[1]["font"]))
check("9. размеры сохранены",
      all(abs(r["size"] - 12.0) < 0.6 for r in runs9))

# --- 10. перемещение мышью фиксируется сразу, текст едет вместе с рамкой
WIN.open_pdf(SAMPLE)  # чистый документ: порядок блоков стабилен
WIN.thumbs.setCurrentRow(0)
marker = "Second block for move"
idx = next(i for i, b in enumerate(WIN.blocks) if b.text.startswith(marker))
old = WIN.blocks[idx].rect
item = next(it for it in WIN.scene.items()
            if isinstance(it, BlockItem) and it.data(0) == idx)
item.moveBy(60, 40)  # перетаскивание рамки
WIN.commit_move(idx, WIN.scene_rect(item))  # то же, что делает mouseReleaseEvent
moved = [b for b in WIN.blocks if b.text.startswith(marker)]
check("10. перемещение применено без кнопки",
      len(moved) == 1 and abs(moved[0].rect.x0 - old.x0) > 3
      and abs(moved[0].rect.y0 - old.y0) > 3)
check("10. текст на новом месте",
      any(abs(wd[0] - moved[0].rect.x0) < 3
          for wd in WIN.doc.doc[0].get_text("words") if wd[4] == "Second"))
check("10. шрифт сохранён",
      not is_bold([r["font"] for runs in moved[0].line_runs for r in runs][0]))
WIN.undo()
WIN.select_page(0)
back = [b for b in WIN.blocks if b.text.startswith(marker)][0]
check("10. undo возвращает позицию", abs(back.rect.x0 - old.x0) < 1)

# --- 11. сбой сохранения перехвачен; успешное снимает флаг «грязный»
err_before = len(ERRORS)
saved = os.path.join(TMP, "saved.pdf")
QFileDialog.getSaveFileName = staticmethod(
    lambda *a, **k: ("/nonexistent-xyz/x.pdf", ""))
WIN.prompt_save()
check("11. сбой сохранения перехвачен (приложение живо)", len(ERRORS) > err_before)
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (saved, ""))
WIN.prompt_save()
check("11. файл сохранён", os.path.exists(saved))
check("11. флаг «грязный» снят", WIN._dirty is False)

# --- 12. «Применить» без редактора меняет параметры выбранного блока
idx = next(i for i, b in enumerate(WIN.blocks) if b.text.startswith("Second block"))
item = next(it for it in WIN.scene.items()
            if isinstance(it, BlockItem) and it.data(0) == idx)
item.setSelected(True)
WIN.on_block_selected()
WIN.size_auto.setChecked(False)
WIN.size_spin.setValue(20.0)
WIN.apply_edit()
b12 = next(x for x in WIN.blocks if x.text.startswith("Second block"))
sizes12 = [round(r["size"], 1) for line in b12.line_runs for r in line]
check("12. размер применён без редактора", sizes12 and all(s == 20.0 for s in sizes12))
check("12. правка помечена как несохранённая", WIN._dirty is True)

# --- 13. печать: парсер диапазонов и постраничная печать в PDF-принтер
from PyQt6.QtPrintSupport import QPrinter

check("13. парсер 1,3,5-7", parse_page_ranges("1,3,5-7", 10) == [0, 2, 4, 5, 6])
check("13. парсер пусто = весь документ", parse_page_ranges("", 3) == [0, 1, 2])
check("13. парсер перевёрнутый диапазон (возрастание)", parse_page_ranges("5-3", 10) == [2, 3, 4])
check("13. парсер пробелы", parse_page_ranges(" 2 , 4-5 ", 10) == [1, 3, 4])
try:
    parse_page_ranges("0", 10); check("13. парсер 0 = ошибка", False)
except ValueError:
    check("13. парсер 0 = ошибка", True)
try:
    parse_page_ranges("11", 10); check("13. парсер за пределом = ошибка", False)
except ValueError:
    check("13. парсер за пределом = ошибка", True)
try:
    parse_page_ranges("abc", 10); check("13. парсер мусор = ошибка", False)
except ValueError:
    check("13. парсер мусор = ошибка", True)

out_pdf = os.path.join(TMP, "printed.pdf")
printer = QPrinter(QPrinter.PrinterMode.HighResolution)
printer.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
printer.setOutputFileName(out_pdf)
WIN.print_pages_to(printer, [0, 0])  # две страницы — одна исходная дважды
printed = pymupdf.open(out_pdf)
check("13. напечатано 2 страницы", len(printed) == 2)
check("13. страница — отрисованный растр",
      all(len(printed[i].get_images()) == 1
          and any(px < 200 for px in printed[i].get_pixmap().samples)
          for i in (0, 1)))
printed.close()

# --- 15. OCR: диалог настроек и запуск с fake-провайдером
from window import OcrSettingsDialog

cfg15 = ocr.OcrConfig("http://fake", "fake-model", "fake-key", "")
dlg15 = OcrSettingsDialog(cfg15)
check("15. диалог настроек заполнен из конфига", dlg15.config() == cfg15)


class _FakeOcr:
    """Fake-клиент: run_page_ocr передаёт (cfg, cancel-flag) — контракт."""
    def __init__(self, cfg, flag=None):
        self.cfg = cfg
        self.flag = flag

    def transcribe_crop(self, png: bytes) -> tuple[str, dict]:
        return "OCR fake text", {}


ocr.OcrClient = _FakeOcr
_orig_load = _window.load_ocr_config
_window.load_ocr_config = lambda: cfg15

WIN.thumbs.setCurrentRow(0)
WIN.run_ocr([0])
w15 = WIN.ocr_worker
check("15. OCR-воркер запущен, действия disabled",
      w15 is not None and not WIN.act_ocr_page.isEnabled())
w15.wait()
QApplication.processEvents()
check("15. OCR завершён, воркер освобождён", WIN.ocr_worker is None)
check("15. блоки OCR вставлены",
      any("OCR fake text" in b.text for b in WIN.blocks))
check("15. страница помечена как изменённая", WIN._dirty is True)
check("15. действия OCR включены снова", WIN.act_ocr_page.isEnabled())
WIN.undo()
check("15. undo убирает OCR-слой",
      not any("OCR fake text" in b.text for b in WIN.blocks))
_window.load_ocr_config = _orig_load

# --- 14. GTK-шум платформенной темы Qt подавлен (_quiet_gtk_log)
import ctypes
import main as _main
_glib = ctypes.CDLL("libglib-2.0.so.0")
_gobj = ctypes.CDLL("libgobject-2.0.so.0")
_glib.g_log.argtypes = [ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p]
_glib.g_log.restype = None


def _gtk_noise():
    _gobj.g_object_unref(None)  # GLib-GObject-CRITICAL
    _glib.g_log(b"Gtk", 1 << 4, b"Could not load a pixbuf from icon theme.")


def _capture2(fn):
    import tempfile
    f = tempfile.TemporaryFile(); saved = os.dup(2); os.dup2(f.fileno(), 2)
    try:
        fn()
    finally:
        os.dup2(saved, 2); os.close(saved)
        f.seek(0); out = f.read().decode(errors="replace"); f.close()
    return out


noise_before = _capture2(_gtk_noise)
_main._quiet_gtk_log()
noise_after = _capture2(_gtk_noise)
check("14. шум GTK до глушителя виден", "GLib-GObject" in noise_before)
check("14. шум GTK после глушителя нет", noise_after == "")

# --- 16. таблица: блоки по ячейкам + «Копировать текст» правым кликом
_tbl = pymupdf.open()
_p = _tbl.new_page(width=300, height=140)
for _y in (30, 60, 90):
    _p.draw_line((30, _y), (270, _y), color=(0, 0, 0), width=1)
for _x in (30, 150, 270):
    _p.draw_line((_x, 30), (_x, 90), color=(0, 0, 0), width=1)
for _cx, _cy, _t in [(55, 50, "Cell A1"), (175, 50, "Cell A2"),
                     (55, 80, "Cell B1"), (175, 80, "Cell B2")]:
    _p.insert_text((_cx, _cy), _t, fontname="helv", fontsize=10)
_tpath = os.path.join(TMP, "table.pdf")
_tbl.save(_tpath); _tbl.close()
WT = _window.MainWindow(pdf_path=_tpath)
WT.resize(1280, 860)
texts16 = {b.text for b in WT.blocks}
check("16. блоки таблицы разбиты по ячейкам", all(
    c in texts16 for c in ("Cell A1", "Cell A2", "Cell B1", "Cell B2")))
idx16 = next(i for i, b in enumerate(WT.blocks) if b.text == "Cell B2")
WT.copy_block_text(idx16)
check("16. «Копировать текст» кладёт текст ячейки в буфер",
      QApplication.clipboard().text() == "Cell B2")
WT.close()

# --- 18. дабл клик: оверлей реальной гарнитурой и кеглем 1:1
_f_file = _system_font("DejaVuSans.ttf")
if _f_file is None:
    print("18. встроенный TTF: системный DejaVuSans.ttf не найден — смок пропущен")
else:
    from PyQt6.QtGui import QFontDatabase
    _fid = QFontDatabase.addApplicationFontFromData(open(_f_file, "rb").read())
    _fam = QFontDatabase.applicationFontFamilies(_fid)[0]
    _ef = pymupdf.open()
    _ep = _ef.new_page()
    _ep.insert_font(fontname="dj", fontfile=_f_file)
    _ep.insert_text((72, 100), "Exact face preview", fontname="dj", fontsize=12)
    _ef.save(FONTPDF := os.path.join(TMP, "font.pdf"))
    _ef.close()
    WF = _window.MainWindow(pdf_path=FONTPDF)
    WF.resize(1280, 860)
    _fitem = next(it for it in WF.scene.items()
                  if isinstance(it, BlockItem) and it.data(0) == 0)
    WF.start_edit(_fitem)
    check("18. оверлей встроенным TTF (точная гарнитура)",
          WF.overlay is not None and WF.overlay.font().family() == _fam)
    check("18. кегль точно как в блоке (px сцены × VIEW_ZOOM)",
          WF.overlay.font().pixelSize() == round(WF.blocks[0].size * 2.0))
    WF.cancel_edit()
# Base-14: буфера нет — остаётся подмена по имени, кегль всё равно точен
_hitem = next(it for it in WIN.scene.items() if isinstance(it, BlockItem)
              and it.data(0) == 0)
WIN.start_edit(_hitem)
check("18. кегль оверлея Base-14 тоже 1:1 со страницей",
      WIN.overlay is not None
      and WIN.overlay.font().pixelSize() == round(WIN.blocks[0].size * 2.0))
WIN.cancel_edit()

# --- 17. Ctrl+C на выделенном блоке; Копировать/Вырезать/Удалить
item17 = next(it for it in WIN.scene.items()
              if isinstance(it, BlockItem) and it.data(0) < len(WIN.blocks))
WIN.scene.clearSelection()  # после 18 остаётся выделение; selectedItems()[0]
item17.setSelected(True)    # недетерминирован при двух выбранных блоках
WIN.on_block_selected()
QApplication.clipboard().setText("")
WIN._copy_selected()
check("17. Ctrl+C копирует текст выделенного блока",
      QApplication.clipboard().text() == WIN.blocks[item17.data(0)].text)
check("17. Ctrl+C доступен без открытия редактора", WIN.copy_sc.isEnabled())

# Контекстное меню: exec подменяем (модален), вызываем само событие с
# заглушкой позиции — проверяем и состав пунктов, и корректный screenPos
# (сломанный globalPos в PyQt6 ронял программу SIGABRT).
from types import SimpleNamespace
from PyQt6.QtCore import QPoint
from PyQt6.QtWidgets import QMenu
_qmenu_exec, texts17 = QMenu.exec, []
QMenu.exec = lambda self, *a, **k: (
    texts17.extend(a.text() for a in self.actions()), None)[1]
item17.contextMenuEvent(SimpleNamespace(screenPos=lambda: QPoint(1, 1)))
QMenu.exec = _qmenu_exec
check("17. меню: Копировать/Вырезать/Удалить",
      texts17 == ["Копировать", "Вырезать", "Удалить"])

WIN.start_edit(item17)
check("17. при открытом редакторе Ctrl+C выключен", not WIN.copy_sc.isEnabled())
WIN.cancel_edit()
check("17. после отмены Ctrl+C включён", WIN.copy_sc.isEnabled())

t17 = WIN.blocks[item17.data(0)].text
idx17 = item17.data(0)
WIN.cut_block_text(idx17)
check("17. вырезать: текст в буфере", QApplication.clipboard().text() == t17)
check("17. вырезать: текст блока удалён",
      not any(b.text == t17 for b in WIN.blocks))
WIN.undo()
check("17. undo восстановил после вырезания",
      any(b.text == t17 for b in WIN.blocks))

WIN.delete_block_text(idx17)
check("17. удалить: текст блока исчез",
      not any(b.text == t17 for b in WIN.blocks))
WIN.undo()
check("17. undo восстановил после удаления",
      any(b.text == t17 for b in WIN.blocks))

# ===========================================================================
# Регрессии аудита GUI
# ===========================================================================
from document import OcrBlock

# --- R1. cancel_edit сбрасывает overlay_idx/edit_rect; deselect — selected
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
check("R1. start_edit привязывает оверлей к блоку",
      WIN.overlay_idx is not None and WIN.edit_rect is not None)
WIN.cancel_edit()
check("R1. cancel_edit сбрасывает overlay_idx/edit_rect",
      WIN.overlay_idx is None and WIN.edit_rect is None and WIN.overlay is None)
WIN.start_edit(itemR)
WIN.overlay.setPlainText("R1 SELECT TEST")
WIN.scene.clearSelection()
check("R1. deselect закрывает редактор и сбрасывает selected",
      WIN.overlay is None and WIN.selected == -1)
check("R1. deselect не применяет текст",
      not any("R1 SELECT TEST" in b.text for b in WIN.blocks))

# --- R2. сбой set_text: снимок/dirty/поколение откатываются, ввод жив
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
WIN.overlay.setPlainText("ROLLBACK TEST")
stack_before = len(WIN._undo_stack)
dirty_before = WIN._dirty
gen_before = WIN._generation
doc_obj = WIN.doc.doc


def _boom(*a, **k):
    raise RuntimeError("сбой модели")


WIN.doc.set_text = _boom
applied = WIN.apply_edit()
del WIN.doc.set_text
check("R2. сбой правки не применён (apply_edit False)", applied is False)
check("R2. GUI-снимок откатился", len(WIN._undo_stack) == stack_before)
check("R2. dirty не изменился", WIN._dirty == dirty_before)
check("R2. поколение не изменилось", WIN._generation == gen_before)
check("R2. ввод не потерян (оверлей с набранным текстом)",
      WIN.overlay is not None and "ROLLBACK TEST" in WIN._overlay_text())
check("R2. текст не попал в документ",
      not any("ROLLBACK TEST" in b.text for b in WIN.blocks))
check("R2. ошибка правки показана", any("сбой модели" in e for e in ERRORS))
WIN.cancel_edit()

# --- R3. сбой undo: документ и снимок сохранены, dirty корректен
WIN._undo_stack.append(b"corrupt-not-a-pdf")
stack_before = len(WIN._undo_stack)
doc_obj = WIN.doc.doc
dirty_before = WIN._dirty
WIN.undo()
check("R3. сбой undo сохраняет документ", WIN.doc.doc is doc_obj)
check("R3. снимок остался в стеке", len(WIN._undo_stack) == stack_before)
check("R3. dirty не искажён при сбое undo", WIN._dirty == dirty_before)
WIN._undo_stack.pop()  # убрать мусорный снимок

# --- R4. Ctrl+Z при активном оверлее — локальный undo текста
# (набор как при печати: вставка через курсор создаёт undo-шаги,
# в отличие от setPlainText, который сбрасывает стек документа)
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
orig_text = WIN.blocks[WIN.overlay_idx].text
from PyQt6.QtGui import QTextCursor
_cur = WIN.overlay.textCursor()
_cur.movePosition(QTextCursor.MoveOperation.End)
_cur.insertText("\nLOCAL UNDO MARK")
check("R4. набор дошёл до оверлея", "LOCAL UNDO MARK" in WIN._overlay_text())
stack_before = len(WIN._undo_stack)
doc_obj = WIN.doc.doc
for _ in range(12):
    if WIN._overlay_text() == orig_text:
        break
    WIN.undo()
check("R4. Ctrl+Z в оверлее вернул исходный текст локально",
      WIN.overlay is not None and WIN._overlay_text() == orig_text)
check("R4. документальный undo не тронут",
      WIN.doc.doc is doc_obj and len(WIN._undo_stack) == stack_before)
check("R4. документ не изменился",
      not any("LOCAL UNDO MARK" in b.text for b in WIN.blocks))
WIN.cancel_edit()

# --- R5. OCR-результат устаревшего поколения отклоняется
class _StubWorker:
    def __init__(self, gen):
        self.generation = gen

    def cancel(self):
        pass

    def wait(self, *a, **k):
        return True


stale_block = OcrBlock(rect=pymupdf.Rect(0, 0, 100, 20),
                       text="STALE OCR MARK", size=10.0,
                       lines=[pymupdf.Rect(0, 0, 100, 20)])
WIN.ocr_worker = _StubWorker(WIN._generation + 1000)
stack_before = len(WIN._undo_stack)
dirty_before = WIN._dirty
WIN._ocr_done([(0, [stale_block])])
WIN.ocr_worker = None
check("R5. устаревший OCR не вставлен",
      not any("STALE OCR MARK" in b.text for b in WIN.blocks))
check("R5. состояние при отклонённом OCR не изменилось",
      len(WIN._undo_stack) == stack_before and WIN._dirty == dirty_before)

# --- R6. правка во время реального OCR → результат отклонён
cfgO = ocr.OcrConfig("http://fake", "fake-model", "fake-key", "")
_window.load_ocr_config = lambda: cfgO
WIN.run_ocr([0])
wO = WIN.ocr_worker
WIN._bump()  # «правка» во время OCR: поколение изменилось
wO.wait()
QApplication.processEvents()
check("R6. OCR-результат после правки отклонён",
      not any("OCR fake text" in b.text for b in WIN.blocks))
check("R6. воркер освобождён", WIN.ocr_worker is None)
_window.load_ocr_config = _orig_load

# --- R7. кэш шрифтов сбрасывается при смене документа
WIN._fam_cache = {"probe": "fam"}
WIN.open_pdf(SAMPLE)
check("R7. кэш шрифтов сброшен при открытии документа", WIN._fam_cache is None)

# --- R8. миниатюры ленивые: растр — по тикам, не всё сразу
check("R8. миниатюра не отрисована до тика событий",
      WIN.thumbs.item(0).icon().isNull())
for _ in range(6):
    app.processEvents()
check("R8. миниатюра отрисована лениво по тикам",
      not WIN.thumbs.item(0).icon().isNull())

# --- R9. точечные обновления миниатюр после правки и undo
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
WIN.overlay.setPlainText("THUMB MARK A")
WIN.apply_edit()
check("R9. правка обновила миниатюру точечно",
      WIN.page_idx not in WIN._thumb_stale and WIN.page_idx in WIN._edited_pages)
WIN.undo()
check("R9. после undo _edited_pages очищен, миниатюра обновлена",
      WIN._edited_pages == set() and WIN.page_idx not in WIN._thumb_stale)
check("R9. undo вернул документ", not any("THUMB MARK A" in b.text for b in WIN.blocks))

# --- R10. dirty-гвард открытия: сбой не трогает документ, успех — с сохранением
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
WIN.overlay.setPlainText("DIRTY OPEN MARK")
ANSWERS["overlay"] = "apply"
WIN.apply_edit()
ANSWERS["overlay"] = "default"
check("R10. правка сделала документ dirty", WIN._dirty is True)
doc_before = WIN.doc
err_before = len(ERRORS)
WIN.open_pdf("/nonexistent-xyz/no.pdf")
check("R10. сбой открытия показан", len(ERRORS) > err_before)
check("R10. сбой открытия не обнуляет документ/состояние",
      WIN.doc is doc_before and WIN._dirty is True and bool(WIN._undo_stack))
check("R10. миниатюры/шрифты не пересозданы", WIN.thumbs.count() == 1)
err_before = len(ERRORS)
WIN.open_pdf(EMPTY)
check("R10. файл без страниц отклонён",
      len(ERRORS) > err_before and WIN.doc is doc_before)
dirty_saved = os.path.join(TMP, "dirty_saved.pdf")
QFileDialog.getSaveFileName = staticmethod(
    lambda *a, **k: (dirty_saved, ""))
ANSWERS["dirty"] = "save"
WIN.open_pdf(SAMPLE)
ANSWERS["dirty"] = "discard"
check("R10. открытие с сохранением прошло: новый документ, чистое состояние",
      WIN.doc is not doc_before and WIN._dirty is False and WIN._undo_stack == []
      and WIN.page_idx == 0 and bool(WIN.blocks))
_dchk = pymupdf.open(dirty_saved)
check("R10. правки сохранены в файл перед открытием",
      "DIRTY OPEN MARK" in _dchk[0].get_text())
_dchk.close()

# --- R11. активный оверлей: сохранение применяет набранный текст
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
WIN.overlay.setPlainText(WIN.blocks[WIN.overlay_idx].text + "\nOVERLAY SAVE MARK")
ANSWERS["overlay"] = "apply"
osave = os.path.join(TMP, "overlay_saved.pdf")
QFileDialog.getSaveFileName = staticmethod(lambda *a, **k: (osave, ""))
saved_ok = WIN.prompt_save()
ANSWERS["overlay"] = "default"
check("R11. сохранение с активным оверлеем прошло", saved_ok is True)
check("R11. набранный текст применён и попал в файл",
      WIN.overlay is None and "OVERLAY SAVE MARK" in pymupdf.open(osave)[0].get_text())
check("R11. dirty снят после сохранения", WIN._dirty is False)

# --- R12. активный оверлей: закрытие спрашивает и применяет
itemR = find_block(WIN.blocks[0].text[:10])
WIN.start_edit(itemR)
WIN.overlay.setPlainText("OVERLAY CLOSE MARK")
ANSWERS["overlay"] = "apply"
ANSWERS["dirty"] = "discard"
WIN.close()
ANSWERS["overlay"] = "default"
check("R12. close применил оверлей и закрыл окно",
      WIN.overlay is None and not WIN.isVisible())
check("R12. набранный текст в документе",
      any("OVERLAY CLOSE MARK" in b.text for b in WIN.blocks))
WIN.show()
WIN.undo()
check("R12. undo после повторного открытия окна работает",
      not any("OVERLAY CLOSE MARK" in b.text for b in WIN.blocks))

# --- R13. печать двух разных страниц (newPage + нет потерь контента)
W2 = _window.MainWindow(pdf_path=TWO)
W2.resize(1280, 860)
out2 = os.path.join(TMP, "printed_two.pdf")
printer2 = QPrinter(QPrinter.PrinterMode.HighResolution)
printer2.setOutputFormat(QPrinter.OutputFormat.PdfFormat)
printer2.setOutputFileName(out2)
W2.print_pages_to(printer2, [0, 1])
pd2 = pymupdf.open(out2)
check("R13. напечатаны обе страницы", len(pd2) == 2)
check("R13. страницы различаются (newPage работает)",
      pd2[0].get_pixmap().samples != pd2[1].get_pixmap().samples)
check("R13. обе страницы — растровые", all(len(pd2[i].get_images()) == 1
                                           for i in (0, 1)))
check("R13. обе страницы содержат тёмный растр (текст отрисован)",
      all(any(px < 100 for px in pd2[i].get_pixmap().samples) for i in (0, 1)))
pd2.close()

# --- R14. закрытие окна при работающем OCR: кооперативная отмена +
#          отложенное закрытие, без terminate
class _BlockingOcr:
    def __init__(self, cfg, flag=None):
        self.cfg = cfg
        self.flag = flag

    def transcribe_crop(self, png: bytes) -> tuple[str, dict]:
        # ждём отмены, но не вечно (страховка теста)
        for _ in range(4000):
            if self.flag is not None and self.flag.is_set():
                time.sleep(0.5)  # после отмены живём ещё немного — иначе
                return "CANCELLED OCR MARK", {}  # воркер успеет умереть до check
            time.sleep(0.005)
        return "CANCELLED OCR MARK", {}


_window.load_ocr_config = lambda: cfgO
ocr.OcrClient = _BlockingOcr
WIN.thumbs.setCurrentRow(0)
WIN.run_ocr([0])
wk = WIN.ocr_worker
check("R14. OCR-воркер запущен для теста закрытия", wk is not None)
WIN.close()
check("R14. кооперативная отмена выставлена (cancel_event)",
      wk._cancel.is_set())
check("R14. окно отложило закрытие, воркер жив", WIN.isVisible() and wk.isRunning())
deadline = time.time() + 20
while WIN.ocr_worker is not None and time.time() < deadline:
    app.processEvents()
    time.sleep(0.02)
check("R14. воркер завершился кооперативно (не terminate)",
      WIN.ocr_worker is None and wk.isFinished() and not wk.isRunning())
while WIN.isVisible() and time.time() < deadline:
    app.processEvents()
    time.sleep(0.02)
check("R14. отложенное закрытие выполнилось", not WIN.isVisible())
check("R14. отменённый OCR ничего не вставил",
      not any("CANCELLED OCR MARK" in b.text for b in WIN.blocks))
check("R14. отмена показана как прерывание OCR",
      any("OCR прерван" in e for e in ERRORS))
_window.load_ocr_config = _orig_load

# --- IMG. изображения: выбор, перемещение мышью, удаление из меню, undo
from document import ImageBlock

_imgd = pymupdf.open()
_ip = _imgd.new_page(width=300, height=200)
_ip.insert_text((20, 40), "Text near image", fontname="helv", fontsize=12)
_gray = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 30, 20))
_gray.clear_with(90)
_ip.insert_image(pymupdf.Rect(40, 60, 100, 100), pixmap=_gray)
_imgpath = os.path.join(TMP, "img.pdf")
_imgd.save(_imgpath)
_imgd.close()

WI = _window.MainWindow(pdf_path=_imgpath)
WI.resize(1280, 860)
img_b0 = WI.doc.image_blocks(0)
check("IMG. модель видит изображение",
      len(img_b0) == 1 and abs(img_b0[0].rect.x0 - 40) < 0.5
      and abs(img_b0[0].rect.y0 - 60) < 0.5
      and img_b0[0].width == 30 and img_b0[0].height == 20)
check("IMG. изображение видно как блок на странице",
      any(isinstance(WI.blocks[i.data(0)], ImageBlock)
          for i in WI.scene.items() if isinstance(i, BlockItem)))
iimg = next(i for i, b in enumerate(WI.blocks) if isinstance(b, ImageBlock))
itemI = next(it for it in WI.scene.items()
             if isinstance(it, BlockItem) and it.data(0) == iimg)
itemI.setSelected(True)
WI.on_block_selected()
check("IMG. выбор изображения: параметры шрифта отключены",
      not WI.font_combo.isEnabled() and not WI.apply_btn.isEnabled())
WI.start_edit(itemI)
check("IMG. двойной клик по изображению не открывает оверлей",
      WI.overlay is None)

# Контекстное меню изображения: только «Удалить»
_qmenu_exec2, texts_img = QMenu.exec, []
QMenu.exec = lambda self, *a, **k: (
    texts_img.extend(a.text() for a in self.actions()), None)[1]
itemI.contextMenuEvent(SimpleNamespace(screenPos=lambda: QPoint(1, 1)))
QMenu.exec = _qmenu_exec2
check("IMG. меню изображения: Удалить", texts_img == ["Удалить"])

old_rect = WI.blocks[iimg].rect
new_rect = pymupdf.Rect(200, 140, 260, 180)  # PDF-координаты
itemI.moveBy(round((new_rect.x0 - old_rect.x0) * 2.0),
             round((new_rect.y0 - old_rect.y0) * 2.0))
WI.commit_move(iimg, new_rect)  # то же, что делает mouseReleaseEvent
moved_img = [b for b in WI.blocks if isinstance(b, ImageBlock)]
check("IMG. перемещено: блок на новом месте",
      len(moved_img) == 1 and abs(moved_img[0].rect.x0 - new_rect.x0) < 1
      and abs(moved_img[0].rect.y0 - new_rect.y0) < 1)
infos = WI.doc.doc[0].get_image_info(xrefs=True)
check("IMG. старое место больше не содержит изображение",
      len(infos) == 1 and abs(infos[0]["bbox"][0] - new_rect.x0) < 1
      and abs(infos[0]["bbox"][1] - new_rect.y0) < 1)
check("IMG. текст не пострадал при перемещении",
      "Text near image" in WI.doc.doc[0].get_text())
check("IMG. перемещение сделало документ dirty", WI._dirty is True)

WI.delete_image_block(
    next(i for i, b in enumerate(WI.blocks) if isinstance(b, ImageBlock)))
check("IMG. удалено",
      not any(isinstance(b, ImageBlock) for b in WI.blocks)
      and WI.doc.doc[0].get_image_info() == [])
check("IMG. текст жив после удаления",
      "Text near image" in WI.doc.doc[0].get_text())
WI.undo()
check("IMG. undo восстановило изображение после удаления",
      any(isinstance(b, ImageBlock) for b in WI.blocks))

# Повторные перемещение и удаление (стабильность)
iimg2 = next(i for i, b in enumerate(WI.blocks) if isinstance(b, ImageBlock))
WI.commit_move(iimg2, pymupdf.Rect(120, 150, 180, 190))
check("IMG. повторное перемещение",
      any(isinstance(b, ImageBlock) and abs(b.rect.x0 - 120) < 1
          and abs(b.rect.y0 - 150) < 1 for b in WI.blocks))
WI.delete_image_block(
    next(i for i, b in enumerate(WI.blocks) if isinstance(b, ImageBlock)))
WI.delete_image_block(0)  # на текстовый блок не действует
check("IMG. повторное удаление стабильно",
      not any(isinstance(b, ImageBlock) for b in WI.blocks)
      and "Text near image" in WI.doc.doc[0].get_text())
WI.undo()
WI.undo()
check("IMG. undo после повторов вернуло изображение",
      any(isinstance(b, ImageBlock) for b in WI.blocks))
# --- IMG. Del-хоткей: удаление выделенного изображения клавишей ------------
_img_sel = next(it for it in WI.scene.items() if isinstance(it, BlockItem)
                and isinstance(WI.blocks[it.data(0)], ImageBlock))
_img_sel.setSelected(True)
WI.on_block_selected()
WI._delete_selected_image()  # то же, что по нажатию Del
check("IMG. Del удаляет выделенное изображение",
      not any(isinstance(b, ImageBlock) for b in WI.blocks))
WI.undo()
check("IMG. undo вернул изображение после Del",
      any(isinstance(b, ImageBlock) for b in WI.blocks))
_txt_it = next(it for it in WI.scene.items() if isinstance(it, BlockItem)
               and not isinstance(WI.blocks[it.data(0)], ImageBlock))
_txt_it.setSelected(True)
WI.on_block_selected()
_nblocks = len(WI.blocks)
WI._delete_selected_image()
check("IMG. Del не трогает текстовый блок", len(WI.blocks) == _nblocks)
WI.start_edit(_txt_it)
check("IMG. Del выключен при открытом оверлее", not WI.del_sc.isEnabled())
WI.cancel_edit()
check("IMG. Del снова включён после закрытия оверлея", WI.del_sc.isEnabled())

WI.close()

# --- SAVE. Ctrl+S: тихое сохранение в текущий файл, «Сохранить как» без хоткея
from PyQt6.QtGui import QKeySequence
from PyQt6.QtTest import QTest

_gsf = QFileDialog.getSaveFileName
_gsf_calls: list = []
QFileDialog.getSaveFileName = staticmethod(
    lambda *a, **k: ((_gsf_calls.append(1)), ("", ""))[1])
WIN._submit(WIN.blocks[0], "Save quick mark", None)
check("SAVE. правка сделала документ dirty", WIN._dirty is True)
_sc_fired: list = []
WIN.save_sc.activated.connect(lambda: _sc_fired.append(1))
WIN.show()  # R14 закрыл окно: без показа хоткеи не доставляются
app.setActiveWindow(WIN)
QTest.keySequence(WIN, QKeySequence("Ctrl+S"))
app.processEvents()  # активация QShortcut обрабатывается циклом событий
check("SAVE. Ctrl+S дошёл до хоткея", bool(_sc_fired))
check("SAVE. Ctrl+S не открывает диалог", not _gsf_calls)
check("SAVE. после Ctrl+S не dirty", WIN._dirty is False)
check("SAVE. правка записана в тот же файл",
      "Save quick mark" in WIN.doc.doc[0].get_text())
check("SAVE. файл на диске обновлён",
      "Save quick mark" in pymupdf.open(WIN.doc.path)[0].get_text())
_err_save_before = len(ERRORS)
QTest.keySequence(WIN, QKeySequence("Ctrl+S"))
app.processEvents()
check("SAVE. повторный Ctrl+S без ошибок", len(ERRORS) == _err_save_before)
QFileDialog.getSaveFileName = _gsf
_act_save = next(a for m in WIN.menuBar().actions() if (menu := m.menu())
                 for a in menu.actions() if a.text() == "Сохранить &как…")
check("SAVE. «Сохранить как» без хоткея", _act_save.shortcut().isEmpty())

# --- SLOT. слоты под @_safe_slot не падают от bool сигнала -----------------
_getopen = QFileDialog.getOpenFileName
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (SAMPLE, ""))
_errors_before = len(ERRORS)
WIN.open_file_dialog(True)  # QAction.triggered(bool) передаёт bool в слот
check("SLOT. open_file_dialog(True) не падает", len(ERRORS) == _errors_before)
check("SLOT. документ открыт", WIN.doc is not None and WIN.doc.path == SAMPLE)
_act_open = next(a for m in WIN.menuBar().actions() if (menu := m.menu())
                 for a in menu.actions() if a.text() == "&Открыть…")
_act_open.trigger()
check("SLOT. triggered из меню не падает", len(ERRORS) == _errors_before)
QFileDialog.getOpenFileName = _getopen

# --- THEME. тёмная тема: экшен, переключение, QSettings --------------------
_dark = next(a for m in WIN.menuBar().actions() if (menu := m.menu())
             for a in menu.actions() if a.text() == "&Тёмная тема")
check("THEME. экшен тёмной темы существует", _dark is not None)
_dark.setChecked(True)
check("THEME. тёмная тема применена", theme.is_dark() and bool(app.styleSheet()))
check("THEME. канва перекрашена",
      WIN.scene.backgroundBrush().color().name()
      == theme.color("canvas").name())
_dark.setChecked(False)
check("THEME. светлая тема вернулась", not theme.is_dark())
check("THEME. настройка сохранена как False", theme.saved_dark() is False)
_dark.setChecked(True)
_dark.setChecked(False)
check("THEME. повторный toggle не падает и завершается светлой",
      not theme.is_dark())
check("THEME. шрифт интерфейса 14px", "font-size: 14px" in theme.stylesheet(False))
# Тест не должен оставлять явный выбор: иначе системный автоподхват темы
# перекрыт значением, записанным из смока.
from PyQt6.QtCore import QSettings
QSettings(*theme.THEME_SETTINGS).remove("dark")
check("THEME. startup_dark без ключа = системная тема",
      theme.startup_dark() == theme.system_dark())

# --- PANEL. сворачивание панели миниатюр влево -----------------------------
_sizes_before = WIN.split.sizes()
WIN.thumbs_bar.click()
check("PANEL. панель свернулась", WIN.thumbs.isHidden()
      and WIN.thumbs_bar.text() == "»")
check("PANEL. ручка сплиттера спрятана", not WIN.split.handle(1).isVisibleTo(WIN.split))
check("PANEL. обёртка зафиксирована по ширине",
      WIN.thumbs_wrap.minimumWidth() == WIN.thumbs_wrap.maximumWidth())
WIN.thumbs_bar.click()
check("PANEL. панель развернулась", not WIN.thumbs.isHidden()
      and WIN.thumbs_bar.text() == "«")
check("PANEL. ручка сплиттера вернулась", WIN.split.handle(1).isVisibleTo(WIN.split))
check("PANEL. ширина сплиттера восстановлена",
      abs(WIN.split.sizes()[0] - _sizes_before[0]) < 3)
check("PANEL. список жив: текущая страница на месте",
      WIN.thumbs.currentRow() == WIN.page_idx)
check("PANEL. скроллбар AsNeeded",
      WIN.thumbs.verticalScrollBarPolicy()
      == WIN.thumbs.verticalScrollBarPolicy().ScrollBarAsNeeded)

# финальное закрытие: ответы уже заглушки (сброс правок без сохранения)
WIN.close()

print()
print("Ошибка" if failures else "Все смоки пройдены", failures or "")
sys.exit(1 if failures else 0)
