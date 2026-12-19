"""Модель PDF-редактора: рендер, блоки текста, правка блоков. Без GUI."""
import difflib
import html as _html
import os
import re
import tempfile
from collections import Counter
from dataclasses import dataclass, field

import pymupdf

_BASE14 = pymupdf.Base14_fontdict


@dataclass
class TextBlock:
    rect: pymupdf.Rect
    text: str
    font: str
    size: float
    color: tuple
    # Спаны по строкам: [[{font, size, color, origin, text}, ...], ...] —
    # единственный источник стиля (в том числе смешения внутри строки).
    # None = не извлекалось (TextBlock создан вручную).
    line_runs: list[list[dict]] | None = None
    # Все спаны блока невидимы (render_mode 3): типично текстовый слой OCR
    # поверх растра. Такие блоки при правке дополнительно затирают растр.
    invisible: bool = False

    @property
    def line_styles(self) -> list[dict]:
        """Стиль каждой строки — первый спан (вычисляется, не хранится)."""
        out: list[dict] = []
        for runs in self.line_runs or []:
            if runs:
                out.append({k: runs[0][k] for k in
                            ("font", "size", "color", "origin")})
            else:  # пустая строка наследует стиль предыдущей
                out.append(dict(out[-1]) if out else {})
        return out


def _clean_font_name(name: str) -> str:
    return name.split("+")[-1].strip()


@dataclass
class OcrBlock:
    """Блок, найденный детекцией на растре страницы OCR (ocr.py).
    rect/lines — координаты PDF; lines — rect каждой строки абзаца;
    text заполняется после транскрипции; style — начертание
    ({bold|italic|serif|mono: True}), от LLM и/или эвристики."""
    rect: pymupdf.Rect
    text: str
    size: float
    lines: list[pymupdf.Rect]
    style: dict = field(default_factory=dict)


@dataclass
class ImageBlock:
    """Размещение изображения на странице. rect — бокс размещения в
    координатах PDF; xref — объект изображения (0 у inline-изображений,
    они не поддерживаются); width/height — размер в пикселях; source —
    имя ресурса в /Resources/XObject (именно оно ищется в content-потоке
    при перемещении/удалении)."""

    rect: pymupdf.Rect
    xref: int
    width: int
    height: int
    source: str


# Короткие зарезервированные имена Base-14: MuPDF считает метрики по-разному
# для "helv" и "helvetica", длинное имя даёт ложный дефицит ширины и вечную
# усадку при повторных правках. Вставляем только по коротким именам.
_FULL_TO_SHORT = {
    "helvetica": "helv", "helvetica-oblique": "heit",
    "helvetica-bold": "hebo", "helvetica-boldoblique": "hebi",
    "courier": "cour", "courier-oblique": "coit",
    "courier-bold": "cobo", "courier-boldoblique": "cobi",
    "times-roman": "tiro", "times-italic": "tiit",
    "times-bold": "tibo", "times-bolditalic": "tibi",
    "symbol": "symb", "zapfdingbats": "zadb",
}


def _base14_key(name: str) -> str:
    n = _clean_font_name(name).lower()
    if n in _FULL_TO_SHORT:
        return _FULL_TO_SHORT[n]
    if n in _BASE14:  # уже короткое зарезервированное имя
        return n
    bold = "bold" in n
    italic = "italic" in n or "oblique" in n
    mono = any(w in n for w in ("mono", "courier", "consolas"))
    serif = any(w in n for w in ("times", "georgia", "serif", "roman"))
    fam = "co" if mono else ("ti" if serif else "he")
    if bold and italic:
        return fam + "bi"
    if bold:
        return fam + "bo"
    if italic:
        return fam + "it"
    # без суффикса — регулярное начертание семейства ("he" — не имя)
    return {"co": "cour", "ti": "tiro", "he": "helv"}[fam]


def _cjk_font(text: str) -> str | None:
    for ch in text:
        o = ord(ch)
        if 0x3040 <= o <= 0x30FF:
            return "japan"
        if 0x1100 <= o <= 0x11FF or 0x3130 <= o <= 0x318F or 0xAC00 <= o <= 0xD7AF:
            return "korea"
        if 0x3400 <= o <= 0x9FFF:
            return "china-s"
    return None


def _map_runs(old_runs: list[dict], new_text: str, fallback: dict) -> list[dict]:
    """Прогоны для нового текста строки: посимвольно по difflib, совпавшие
    символы берут стиль исходного символа, вставленные/заменённые — стиль
    ближайшего предыдущего (в начале строки — первого спана). Соседние
    символы одного стиля склеиваются в один run."""
    src = old_runs or [dict(fallback, text=new_text)]
    chars = [r for r in src for _ in r["text"]]
    if not chars:
        one = src[0]
        return [{"text": new_text, "font": one["font"], "size": one["size"],
                 "color": one["color"]}]
    sm = difflib.SequenceMatcher(None, "".join(r["text"] for r in src),
                                 new_text, autojunk=False)
    styles = [None] * len(new_text)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            styles[j1:j2] = chars[i1:i2]
        else:
            prev = chars[i1 - 1] if i1 else chars[0]
            styles[j1:j2] = [prev] * (j2 - j1)
    runs: list[dict] = []
    for ch, s in zip(new_text, styles):
        if runs and (runs[-1]["font"], runs[-1]["size"], runs[-1]["color"]) == (
                s["font"], s["size"], s["color"]):
            runs[-1]["text"] += ch
        else:
            runs.append({"text": ch, "font": s["font"], "size": s["size"],
                         "color": s["color"]})
    return runs


def _insert_text_fit(page, refname, text, x, y, size, color) -> bool:
    """Одна строка от базовой линии (x, y) БЕЗ переноса по ширине
    (insert_text позиционирует глифы по точке и ширину строки не
    ограничивает; "\n" в тексте недопустим — вызывающий разбил по строкам).
    Шрифт уменьшаем только когда baseline целиком уходит за низ страницы:
    позицию (x, y) не двигаем — иначе блок дрейфует при повторных правках.
    rc<0 у insert_text = сбой шрифта; возвращает True, если влезло."""
    s = size
    while s >= 4 and y > page.rect.y1 - s * 0.3:
        s -= 0.5
    if s < 4:
        return False
    return page.insert_text((x, y), text, fontname=refname, fontsize=s,
                            color=color,
                            encoding=pymupdf.TEXT_ENCODING_LATIN) >= 0


_story_inset_cache: dict[float, tuple] = {}


def _story_inset(size: float) -> tuple:
    """Внутренний отступ Story-спана от бокса вставки (x, y), зависит
    только от size. Измеряется один раз на отдельном документе."""
    if size not in _story_inset_cache:
        with pymupdf.open() as tmp:
            page = tmp.new_page()
            box = pymupdf.Rect(0, 0, 200, size * 2)
            html = (f'<span style="font-size:{size:.1f}pt;'
                    f'color:rgb(0,0,0);">Ij</span>')
            page.insert_htmlbox(box, html, scale_low=0.0)
            found = [s for b in page.get_text("dict")["blocks"] if b["type"] == 0
                     for l in b["lines"] for s in l["spans"]]
            if found:
                _story_inset_cache[size] = (found[0]["origin"][0] - box.x0,
                                            found[0]["origin"][1] - box.y0)
            else:
                _story_inset_cache[size] = (0.0, 0.0)
    return _story_inset_cache[size]


class PdfDocument:
    def __init__(self, path: str):
        self.path = path
        self.doc = pymupdf.open(path)
        self._table_cache_doc = self.doc
        self._table_cache: dict[int, list[pymupdf.Rect]] = {}

    def _sync_table_cache(self) -> None:
        if self.doc is not self._table_cache_doc:
            self._table_cache_doc = self.doc
            self._table_cache.clear()

    def _atomic(self, operation) -> None:
        snapshot = self.doc.tobytes()
        try:
            operation()
        except Exception as edit_error:
            try:
                restored = pymupdf.open(stream=snapshot, filetype="pdf")
            except Exception as restore_error:
                raise RuntimeError(
                    f"Ошибка правки ({edit_error}); не удалось восстановить "
                    f"документ ({restore_error})") from edit_error
            old = self.doc
            self.doc = restored
            old.close()
            self._sync_table_cache()
            raise

    @property
    def page_count(self) -> int:
        return len(self.doc)

    def page_pixmap(self, idx: int, zoom: float = 2.0) -> pymupdf.Pixmap:
        return self.doc[idx].get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)

    def thumbnail_pixmap(self, idx: int) -> pymupdf.Pixmap:
        return self.page_pixmap(idx, zoom=0.2)

    def _table_cells(self, page) -> list[pymupdf.Rect]:
        """Ячейки всех таблиц страницы (find_tables по линиям сетки).
        use_layout=False: детектор линий без гейта layout-анализа — тот
        пропускает реальные таблицы (ломающее изменение pymupdf 1.28)."""
        self._sync_table_cache()
        if page.number not in self._table_cache:
            try:
                tables = page.find_tables(use_layout=False).tables
            except Exception:  # find_tables может упасть на повреждённой странице
                tables = []
            self._table_cache[page.number] = [
                pymupdf.Rect(c) for t in tables for c in t.cells if c]
        return self._table_cache[page.number]

    def blocks(self, idx: int) -> list[TextBlock]:
        page = self.doc[idx]
        cells = self._table_cells(page)
        out: list[TextBlock] = []

        def make(lines: list) -> TextBlock:
            """TextBlock из линий [(bbox, runs, invisible)]."""
            first = next((r for _b, runs, _i in lines for r in runs), None)
            if first is None:
                return None
            rect = pymupdf.Rect(lines[0][0])
            for bbox, _runs, _inv in lines[1:]:
                rect |= pymupdf.Rect(bbox)
            return TextBlock(
                rect=rect,
                text="\n".join("".join(r["text"] for r in runs)
                               for _b, runs, _i in lines),
                font=first["font"],
                size=first["size"],
                color=first["color"],
                line_runs=[runs for _b, runs, _i in lines],
                invisible=all(inv for _b, _runs, inv in lines),
            )

        for b in page.get_text("dict")["blocks"]:
            if b["type"] != 0:
                continue
            lines = []
            for line in b["lines"]:
                runs = []
                spans = line["spans"]
                inv = not any(s["char_flags"] & 0b11000 for s in spans)
                for j, s in enumerate(spans):
                    c = s["color"]
                    t = s["text"]
                    if inv or s["font"].startswith(("EdF", "OcrF", "FrF")):
                        t = t.replace("\xa0", " ")
                    if inv and j == len(spans) - 1:
                        # Хвостовые пробелы последнего спана — добивка
                        # ширины OCR-строки до растра (apply_ocr).
                        t = t.rstrip()
                    runs.append({
                        "font": s["font"],
                        "size": s["size"],
                        "color": ((c >> 16 & 255) / 255, (c >> 8 & 255) / 255,
                                  (c & 255) / 255),
                        "origin": tuple(s["origin"]),
                        # shortcut: TTF-буферы с LATIN-кодировкой извлекают
                        # пробел как \xa0 (артефакт MuPDF); нормализуем, иначе
                        # \xa0 попадает в редактор и в следующие вставки.
                        "text": t,
                    })
                lines.append((line["bbox"], runs, inv))
            block = make(lines)
            if block is None:
                continue
            # Блок, чьи строки попадают в ячейки таблицы, разбивается по
            # ячейкам (отдельный блок = копируемая ячейка). Разбиваем только
            # если ВСЕ строки попали в ячейки и их больше одной ячейки —
            # обычный текст на ячейку не похож и не теряется.
            if cells:
                by_cell: dict[pymupdf.Rect, list] = {}
                ok = True
                for bbox, runs, inv in lines:
                    mid = pymupdf.Point((bbox[0] + bbox[2]) / 2,
                                        (bbox[1] + bbox[3]) / 2)
                    key = next((c for c in cells if c.contains(mid)), None)
                    if key is None:
                        ok = False
                        break
                    by_cell.setdefault(key, []).append((bbox, runs, inv))
                if ok and len(by_cell) > 1:
                    out.extend(make(g) for g in by_cell.values())
                    continue
            out.append(block)
        return out

    # -- изображения ------------------------------------------------------
    def image_blocks(self, idx: int) -> list[ImageBlock]:
        """Изображения страницы: размещения по get_image_info(xrefs=True),
        размер в пикселях и имя ресурса — по get_images(full=True).
        Inline-изображения (xref == 0) пропускаются."""
        page = self.doc[idx]
        names: dict[int, str] = {}
        for row in page.get_images(full=True):
            names.setdefault(row[0], row[7])
        out: list[ImageBlock] = []
        for info in page.get_image_info(xrefs=True):
            xref = info.get("xref", 0)
            if not xref:
                continue
            out.append(ImageBlock(
                rect=pymupdf.Rect(info["bbox"]),
                xref=xref,
                width=info["width"],
                height=info["height"],
                source=names.get(xref, ""),
            ))
        return out

    def move_image(self, idx: int, block: ImageBlock,
                   target_rect: pymupdf.Rect) -> None:
        """Переместить размещение изображения в target_rect: исходные
        байты изображения, удаление текущего размещения, вставка на
        новое место. Соседние изображения и текст не затрагиваются."""
        self._atomic(lambda: self._move_image(idx, block, target_rect))

    def _move_image(self, idx: int, block: ImageBlock,
                    target_rect: pymupdf.Rect) -> None:
        page = self.doc[idx]
        info = self.doc.extract_image(block.xref)
        self._remove_image_placements(page, block.xref)
        target = pymupdf.Rect(target_rect)
        if info["smask"]:
            # Прозрачность: маска не входит в байты extract_image —
            # вставляем через RGBA-Pixmap (image + SMask).
            pix = pymupdf.Pixmap(self.doc, block.xref)
            try:
                mask = pymupdf.Pixmap(self.doc, info["smask"])
                pix = pymupdf.Pixmap(pix, mask)
            except Exception:
                pass  # shortcut: нестандартная маска — вставим без альфы
            page.insert_image(target, pixmap=pix, keep_proportion=False)
        else:
            page.insert_image(target, stream=info["image"],
                              keep_proportion=False)

    def delete_image(self, idx: int, block: ImageBlock) -> None:
        """Удалить размещение изображения (сам объект остаётся в файле,
        если на него нет других ссылок — безвредно)."""
        self._atomic(
            lambda: self._remove_image_placements(self.doc[idx], block.xref))

    def _remove_image_placements(self, page, xref: int) -> None:
        """Убрать все размещения изображения xref на странице: прямая
        правка content-потоков страницы и Form XObject (не redaction) —
        оператор `/Имя Do` вырезается, текст и другие изображения не
        трогаются. Рекурсивно обходим вложенные Form XObject."""
        names = [row[7] for row in page.get_images(full=True) if row[0] == xref]
        if not names:
            raise ValueError("Изображение отсутствует в ресурсах страницы")
        page.clean_contents()  # консолидация в один поток — predictable
        alt = b"|".join(re.escape(n.encode()) for n in names)
        pat = re.compile(rb"/(?:%s)\s+Do" % alt)
        forms = {row[1]: row[0] for row in page.get_xobjects()}
        queue = list(page.get_contents()) + list(forms.values())
        seen: set[int] = set()
        while queue:
            cx = queue.pop()
            if cx in seen:
                continue
            seen.add(cx)
            data = self.doc.xref_stream(cx)
            if pat.search(data):
                self.doc.update_stream(cx, pat.sub(b"", data))
            for name, form_xref in forms.items():
                if form_xref not in seen and re.search(
                        rb"/" + re.escape(name.encode()) + rb"\s+Do", data):
                    queue.append(form_xref)

    def embedded_font_names(self) -> list[str]:
        """Уникальные имена встроенных шрифтов документа (очищенные)."""
        out = []
        seen = set()
        for page in self.doc:
            for row in page.get_fonts(full=True):
                _xref, ext, _ftype, basefont, _ref, _enc = row[:6]
                if ext == "n/a":
                    continue
                name = _clean_font_name(basefont)
                if name and name not in seen:
                    seen.add(name)
                    out.append(name)
        return out

    def embedded_font_buffer(self, page: int, font_name: str) -> bytes | None:
        """Буфер встроенного шрифта по имени спана (для предпросмотра
        in-place оверлея GUI: точная гарнитура через QFontDatabase).
        Base-14 (ext == n/a) буфера не имеют — None, Qt подменит по имени."""
        if not font_name:
            return None
        want = _clean_font_name(font_name).lower().replace(" ", "")
        if not want:
            return None
        for row in self.doc[page].get_fonts(full=True):
            base = _clean_font_name(row[3]).lower().replace(" ", "")
            # имя спана и BaseFont совпадают без пробелов
            # (alias "CharisSIL" — префикс "Charis SIL Bold")
            if want in base or base in want:
                if row[1] == "n/a":
                    break  # Base-14: буфера нет
                try:
                    _n, _e, _t, buf = self.doc.extract_font(row[0])
                except Exception:
                    return None
                if buf:
                    return buf
        return None

    def _page_font_buffers(self, page, font_names=None) -> dict[str, bytes]:
        """Буферы встроенных шрифтов страницы. Снимок ДО redaction:
        MuPDF может удалить ресурс шрифта, если красактом вырезан весь
        его текст — тогда буфер уже не получить. Ключи — очищенное имя
        и нормализованное (без пробелов/дефисов): внутреннее имя спана
        может отличаться от /BaseFont ('DejaVuSans' vs 'DejaVu Sans Book')."""
        wanted = None
        if font_names is not None:
            wanted = {_clean_font_name(n).lower().replace(" ", "").replace("-", "")
                      for n in font_names if n}
        out: dict[str, bytes] = {}
        for row in page.get_fonts(full=True):
            xref, ext, _ftype, basefont, _ref, _enc = row[:6]
            if ext == "n/a":
                continue
            normalized = _clean_font_name(basefont).lower().replace(" ", "").replace("-", "")
            if wanted is not None and not any(
                    normalized.startswith(n) or n.startswith(normalized)
                    for n in wanted):
                continue
            _n, _e, _t, buf = self.doc.extract_font(xref)
            if not buf:
                continue
            key = _clean_font_name(basefont).lower()
            for k in (key, key.replace(" ", "").replace("-", "")):
                out.setdefault(k, buf)
        return out

    @staticmethod
    def _collect_foreign_spans(page, block: TextBlock) -> list[dict]:
        """Спаны ЧУЖОГО текста (не принадлежащие правленому блоку),
        пересекающие rect блока: redaction по block.rect вырезает любой
        текст, чей bbox пересекает прямоугольник, поэтому чужие спаны
        сохраняются здесь и восстанавливаются после вставки нового текста
        (_restore_foreign_spans). Собственные спаны блока не дублируются —
        они исключаются счётчиком по (origin, шрифт, текст)."""
        own = Counter()
        for runs in block.line_runs or []:
            for run in runs:
                origin = run.get("origin", ())
                if len(origin) == 2:
                    own[(round(origin[0], 2), round(origin[1], 2),
                         run["font"], run["text"])] += 1
        foreign: list[dict] = []
        for other in page.get_text("dict")["blocks"]:
            if other["type"] != 0:
                continue
            for line in other["lines"]:
                for span in line["spans"]:
                    overlap = block.rect & pymupdf.Rect(span["bbox"])
                    if overlap.is_empty or overlap.width <= 0 or overlap.height <= 0:
                        continue
                    text = span["text"]
                    invisible = not span["char_flags"] & 0b11000
                    if invisible or span["font"].startswith(("EdF", "OcrF", "FrF")):
                        text = text.replace("\xa0", " ")
                    if invisible:
                        text = text.rstrip()
                    origin = span["origin"]
                    key = (round(origin[0], 2), round(origin[1], 2),
                           span["font"], text)
                    if own[key]:
                        own[key] -= 1
                        continue
                    c = span["color"]
                    foreign.append({
                        "font": span["font"],
                        "size": span["size"],
                        "color": ((c >> 16 & 255) / 255, (c >> 8 & 255) / 255,
                                  (c & 255) / 255),
                        "origin": tuple(origin),
                        "text": text,
                        "invisible": invisible,
                    })
        return foreign

    def _restore_foreign_spans(self, page, foreign: list[dict],
                               font_buffers: dict[str, bytes]) -> None:
        """Вставить чужие спаны, вырезанные redaction'ом области блока,
        на их исходные baseline-позиции с исходным шрифтом, размером и
        цветом. Встроенные шрифты — из буферов, снятых ДО redaction;
        невидимые спаны (OCR-слой) возвращаются render_mode=3."""
        if not foreign:
            return
        refs: dict[str, str | None] = {}
        bufs: dict[str, bytes] = {}
        fonts: dict[str, pymupdf.Font | None] = {}

        def embedded_ref(name: str) -> str | None:
            """refname восстановленного встроенного шрифта (вставляется
            один раз) или None, если буфера нет / вставить не удалось."""
            clean = _clean_font_name(name)
            key = clean.lower()
            if key in _BASE14:
                return None
            if key not in refs:
                norm = key.replace(" ", "").replace("-", "")
                buf = font_buffers.get(key) or font_buffers.get(norm)
                if not buf:
                    # Префиксный матч, начертание должно совпадать
                    # (как в _set_text.emb_ref).
                    def face(s: str) -> tuple:
                        return ("bold" in s, "italic" in s or "oblique" in s)
                    for k, b in font_buffers.items():
                        if (k.startswith(norm) or norm.startswith(k)) \
                                and face(k) == face(norm):
                            buf = b
                            break
                ref = None
                if buf:
                    ref = "FrF" + "".join(ch for ch in clean if ch.isalnum())[:32]
                    try:
                        page.insert_font(fontname=ref, fontbuffer=buf)
                    except Exception:
                        ref = None
                    if ref:
                        bufs[ref] = buf
                refs[key] = ref
            return refs[key]

        for sp in foreign:
            text = sp["text"]
            if not text:
                continue
            name = sp["font"]
            ref = embedded_ref(name)
            mode = 3 if sp["invisible"] else 0
            ok = False
            if ref is not None:
                font = fonts.get(ref)
                if font is None:
                    try:
                        font = pymupdf.Font(fontbuffer=bufs[ref])
                    except Exception:
                        font = None
                    fonts[ref] = font
                if font is not None and all(font.has_glyph(ord(c)) for c in text):
                    ok = page.insert_text(
                        sp["origin"], text, fontname=ref, fontsize=sp["size"],
                        color=sp["color"], render_mode=mode,
                        encoding=pymupdf.TEXT_ENCODING_LATIN) >= 0
            if not ok and text.isascii():
                # Base-14 (или запасной вариант для встроенного без буфера)
                ok = page.insert_text(
                    sp["origin"], text, fontname=_base14_key(name),
                    fontsize=sp["size"], color=sp["color"], render_mode=mode,
                    encoding=pymupdf.TEXT_ENCODING_LATIN) >= 0
            if not ok:
                if sp["invisible"]:
                    # Невидимый слой: htmlbox вставляется видимым — только
                    # шрифт с поддержкой скрипта (как в _apply_ocr).
                    font_name, buf = self._ocr_font(page, text, {})
                    if buf:
                        page.insert_font(fontname="OcrFRest", fontbuffer=buf)
                        font_name = "OcrFRest"
                    ok = page.insert_text(
                        sp["origin"], text, fontname=font_name,
                        fontsize=sp["size"], color=sp["color"],
                        render_mode=3) >= 0
                else:
                    # Не-ASCII без встроенного шрифта: htmlbox в baseline
                    # (тот же внутренний отступ Story, что в _set_text).
                    size = sp["size"]
                    ix, iy = _story_inset(size)
                    x, y = sp["origin"]
                    r_, g_, b_ = sp["color"]
                    html = (f'<span style="white-space:pre;'
                            f'font-size:{size:.1f}pt;'
                            f'color:rgb({r_ * 255:.0f},{g_ * 255:.0f},'
                            f'{b_ * 255:.0f});">'
                            f'{_html.escape(text, quote=False)}</span>')
                    box = pymupdf.Rect(x - ix, y - iy, page.rect.x1,
                                       y - iy + size * 2)
                    for _ in range(4):
                        rc = page.insert_htmlbox(box, html, scale_low=1.0)
                        if not (isinstance(rc, tuple) and rc and rc[0] < 0):
                            ok = True
                            break
                        box.x1 += 200
                        box.y1 = min(box.y1 + 20, page.rect.y1)
                    else:
                        rc = page.insert_htmlbox(box, html, scale_low=0.0)
                        ok = not (isinstance(rc, tuple) and rc and rc[0] < 0)
            if not ok:
                raise RuntimeError(
                    "Не удалось восстановить перекрывающийся текст блока")

    def set_text(self, idx: int, block: TextBlock, new_text: str,
                 font_choice: str | None = None,
                 font_size: float | None = None,
                 insert_rect: pymupdf.Rect | None = None) -> None:
        self._atomic(lambda: self._set_text(
            idx, block, new_text, font_choice, font_size, insert_rect))

    def _set_text(self, idx: int, block: TextBlock, new_text: str,
                  font_choice: str | None = None,
                  font_size: float | None = None,
                  insert_rect: pymupdf.Rect | None = None) -> None:
        page = self.doc[idx]
        # Чужие спаны в области блока — до redaction: они будут вырезаны
        # и восстанавливаются после вставки нового текста.
        foreign = self._collect_foreign_spans(page, block)
        font_names = {block.font}
        font_names.update(r["font"] for runs in block.line_runs or [] for r in runs)
        font_names.update(sp["font"] for sp in foreign)
        if font_choice and font_choice.startswith("emb:"):
            font_names.add(font_choice[4:])
        # Буферы шрифтов — до красакта (см. _page_font_buffers); сюда
        # входят и шрифты чужих спанов: redaction может удалить ресурс
        # шрифта вместе со всем его текстом.
        font_buffers = self._page_font_buffers(page, font_names)
        self._table_cache.pop(idx, None)
        # Redaction всегда по исходному прямоугольнику блока. Для блоков
        # невидимого слоя (текстовый слой OCR поверх растра) дополнительно
        # затираем пиксели изображений под блоком — иначе растровый текст
        # остаётся позади и новый текст задваивается. Растр очищается только
        # в области блока, соседние изображения не трогаются.
        raster = block.invisible
        page.add_redact_annot(block.rect, fill=(1, 1, 1) if raster else False)
        page.apply_redactions(
            images=(pymupdf.PDF_REDACT_IMAGE_PIXELS if raster
                    else pymupdf.PDF_REDACT_IMAGE_NONE),
            graphics=pymupdf.PDF_REDACT_LINE_ART_NONE,
        )
        if not new_text:
            self._restore_foreign_spans(page, foreign, font_buffers)
            return

        target = pymupdf.Rect(insert_rect) if insert_rect is not None else pymupdf.Rect(block.rect)
        dx, dy = target.x0 - block.rect.x0, target.y0 - block.rect.y0
        styles = block.line_styles or [
            {"font": block.font, "size": block.size, "color": block.color,
             "origin": ()}]

        def src_style(i: int) -> dict:
            """Стиль строки i: строка i наследует исходную строку i; новых
            строк больше — стиль последней исходной строки."""
            if i < len(styles):
                s = styles[i]
            else:
                s = styles[-1]
            if not s:
                s = {"font": block.font, "size": block.size, "color": block.color,
                     "origin": ()}
            return s

        lines = new_text.split("\n")  # "\n" пользователя = явный перенос

        # Базовые линии: то же число строк — исходные baseline каждой строки
        # (x и y строки сохраняются при повторных правках); иначе
        # последовательная укладка от первой baseline шагом fontsize*1.2.
        have_orig = (len(lines) == len(styles)
                     and all(len(s.get("origin", ())) == 2 for s in styles))
        o0 = styles[0].get("origin", ())
        if len(o0) == 2:
            pts = [(o0[0] + dx, o0[1] + dy)]
        else:
            # TextBlock без извлечённых origin (создан вручную)
            pts = [(target.x0, target.y0 + (font_size or block.size))]
        if not have_orig:
            for i in range(1, len(lines)):
                step_size = font_size or src_style(i - 1)["size"]
                pts.append((pts[0][0], pts[-1][1] + step_size * 1.2))
        else:
            pts = [(s["origin"][0] + dx, s["origin"][1] + dy) for s in styles]

        # Явно выбранный пользователем шрифт/размер — override на весь блок.
        override_font = None
        if font_choice and font_choice not in ("auto",):
            override_font = (font_choice[4:] if font_choice.startswith("emb:")
                             else font_choice)
        old_runs = block.line_runs or []

        font_memo: dict[str, str | None] = {}
        emb_bufs: dict[str, bytes] = {}
        font_objs: dict[str, pymupdf.Font] = {}

        def emb_ref(font_name: str) -> str | None:
            """refname встроенного шрифта страницы (вставляется один раз)."""
            clean = _clean_font_name(font_name)
            key = clean.lower()
            if key in _BASE14:
                return None
            if key not in font_memo:
                norm = key.replace(" ", "").replace("-", "")
                buf = (font_buffers.get(key) or font_buffers.get(norm))
                if not buf:
                    # Префиксный матч: имя спана короче /BaseFont ("CharisSIL"
                    # vs "Charis SIL Regular"), но начертание должно совпадать
                    # — иначе "CharisSIL" берёт буфер "Charis SIL Bold".
                    def face(s: str) -> tuple:
                        return ("bold" in s,
                                "italic" in s or "oblique" in s)
                    for k, b in font_buffers.items():
                        if (k.startswith(norm) or norm.startswith(k)) \
                                and face(k) == face(norm):
                            buf = b
                            break
                ref = None
                if buf:
                    ref = "EdF" + "".join(ch for ch in clean if ch.isalnum())[:32]
                    page.insert_font(fontname=ref, fontbuffer=buf)
                    emb_bufs[ref] = buf
                font_memo[key] = ref
            return font_memo[key]

        def plan_run(font_name: str, text: str) -> tuple[str, str | None]:
            """Как вставлять прогон: emb/cjk/base — insert_text, html —
            htmlbox (unicode без встроенного шрифта)."""
            name = override_font or font_name
            if name in ("china-s", "china-ss", "japan", "korea"):
                return "cjk", name  # явный CJK-выбор пользователя
            ref = emb_ref(name)
            if ref is not None:
                try:
                    font = font_objs.get(ref)
                    if font is None:
                        font = pymupdf.Font(fontbuffer=emb_bufs[ref])
                        font_objs[ref] = font
                    if all(font.has_glyph(ord(ch)) for ch in text):
                        return "emb", ref
                except Exception:
                    pass  # неполный/повреждённый embedded — общий fallback
            if not text.isascii():
                cjk = _cjk_font(text)
                return ("cjk", cjk) if cjk else ("html", None)
            return "base", _base14_key(name)

        def run_width(kind: str, refname: str, text: str, size: float) -> float:
            """Ширина прогона тем же шрифтом, которым он вставлен."""
            if kind == "base":
                return pymupdf.get_text_length(text, fontname=refname,
                                               fontsize=size)
            if refname not in font_objs:
                buf = emb_bufs.get(refname)
                font_objs[refname] = (pymupdf.Font(fontbuffer=buf) if buf
                                      else pymupdf.Font(refname))
            return font_objs[refname].text_length(text, fontsize=size)

        def html_line(runs: list[dict], y: float) -> None:
            """Строка одним htmlbox: спаны с size/color/bold/italic — Story
            раскладывает их по x сам (смешение начертаний внутри строки)."""
            parts = []
            for r in runs:
                r_, g, b = r["color"]
                font_name = override_font or r["font"]
                key = _clean_font_name(font_name).lower()
                family = pymupdf.Base14_fontdict.get(key, font_name)
                face = _clean_font_name(family).lower()
                extra = ""
                if "bold" in face:
                    extra += "font-weight:bold;"
                if "italic" in face or "oblique" in face:
                    extra += "font-style:italic;"
                size = font_size or r["size"]
                body = _html.escape(r["text"], quote=False)
                parts.append(
                    f'<span style="font-size:{size:.1f}pt;'
                    f'font-family:{_html.escape(family, quote=True)};'
                    f'color:rgb({r_*255:.0f},{g*255:.0f},{b*255:.0f});{extra}">'
                    f'{body}</span>')
            # white-space:pre — иначе Story схлопывает/съедает пробелы и
            # переносит строку по ширине бокса.
            html = '<span style="white-space:pre">' + "".join(parts) + "</span>"
            # Story кладёт глифы со своим внутренним отступом от бокса,
            # зависящим только от size: измеряем его на отдельном документе
            # (с кэшем) и входим в baseline (x, y) с первого раза. Отступ
            # задаёт САМЫЙ крупный span строки (проверено: baseline смешанной
            # строки = _story_inset(max size)). Redact-перестановка (как
            # раньше) удаляла соседние строки: MuPDF убирает любой текст, чей
            # bbox пересекает красакт-прямоугольник.
            size = font_size or max(r["size"] for r in runs)
            ix, iy = _story_inset(size)
            x = runs[0]["x"]
            # Бокс не обрезаем по краю страницы: иначе Story усаживает
            # строку (scale_low) вместо роста вправо. Точную ширину строки
            # заранее не знаем (метрики Story-гарнитуры), поэтому при
            # неудаче расширяем бокс и пробуем снова. scale_low=0
            # (беззвучная усадка) — только последний рубеж.
            box = pymupdf.Rect(x - ix, y - iy, page.rect.x1, y - iy + size * 2)
            for _ in range(4):
                rc = page.insert_htmlbox(box, html, scale_low=1.0)
                if not (isinstance(rc, tuple) and rc and rc[0] < 0):
                    break
                box.x1 += 200  # вправо за край страницы — не перенос, а рост
                box.y1 = min(box.y1 + 20, page.rect.y1)
            else:
                rc = page.insert_htmlbox(box, html, scale_low=0.0)
                if isinstance(rc, tuple) and rc and rc[0] < 0:
                    raise RuntimeError("Не удалось вставить строку: недостаточно места")

        # Redaction идёт до вставки; обёртка set_text восстанавливает снимок
        # документа при любой ошибке.
        # shortcut: переноса по ширине нет ни на одном пути (только "\\n").
        # htmlbox-строку шире страницы Story не переносит, а усаживает
        # (scale_low); на insert_text-пути строка уходит за правый край.
        # Апгрейд: пост-проверка ширины строки.
        for i, ln in enumerate(lines):
            if not ln:
                continue
            s = src_style(i)
            x, y = pts[i]
            orig = old_runs[i] if i < len(old_runs) else []
            if (orig and not override_font and not font_size
                    and ln == "".join(r["text"] for r in orig)):
                # Текст строки не изменился: спаны на своих исходных x —
                # правка идемпотентна бит-в-бит (метрики не участвуют).
                runs = [dict(r, x=r["origin"][0] + dx) for r in orig]
            else:
                runs = _map_runs(orig, ln, s)

            plans = [(r, plan_run(r["font"], r["text"])) for r in runs]
            explicit = "x" in runs[0]
            if not explicit:
                runs[0]["x"] = x
            if any(kind == "html" for _r, (kind, _n) in plans):
                html_line(runs, y)
                continue
            for r, (kind, refname) in plans:
                size = font_size or r["size"]
                if not explicit:
                    r["x"] = x
                # insert_text не смог (низ страницы) — строка целиком через
                # htmlbox, без потери текста.
                if not _insert_text_fit(page, refname, r["text"], r["x"], y,
                                        size, r["color"]):
                    html_line([r], y)
                elif not explicit:
                    x = r["x"] + run_width(kind, refname, r["text"], size)

        # Чужой текст восстанавливается после вставки нового — поверх.
        self._restore_foreign_spans(page, foreign, font_buffers)

    def save_as(self, path: str) -> None:
        try:
            incremental = bool(self.doc.name) and os.path.samefile(path, self.doc.name)
        except OSError:
            incremental = False
        if incremental:
            self.doc.save(path, incremental=True,
                          encryption=pymupdf.PDF_ENCRYPT_KEEP)
        else:
            directory = os.path.dirname(os.path.abspath(path))
            fd, tmp = tempfile.mkstemp(prefix=".pdf-editor-", suffix=".pdf",
                                       dir=directory)
            os.close(fd)
            try:
                self.doc.save(tmp)
                if os.path.exists(path):
                    os.chmod(tmp, os.stat(path).st_mode)
                os.replace(tmp, path)
            finally:
                try:
                    os.unlink(tmp)
                except FileNotFoundError:
                    pass
        self.path = path

    def apply_ocr(self, idx: int, blocks: list[OcrBlock],
                  font_path: str | None = None) -> None:
        if blocks:
            self._atomic(lambda: self._apply_ocr(idx, blocks, font_path))

    def _apply_ocr(self, idx: int, blocks: list[OcrBlock],
                   font_path: str | None = None) -> None:
        """Невидимый текстовый слой по блокам OCR.

        Блоки вставляются через render_mode=3 (текст есть для поиска/копи
        -рования, не виден поверх растра). Baseline: если строк LLM
        столько же, сколько строк детекции — по rect'ам строк; иначе
        равномерно внутри bbox абзаца.
        """
        page = self.doc[idx]
        self._table_cache.pop(idx, None)
        for b in blocks:
            ln_texts = [ln for ln in b.text.split("\n") if ln]
            if not ln_texts:
                continue
            font_name, font_buf = self._ocr_font(
                page, "".join(b.text), b.style, font_path=font_path)
            # Ширина bbox блока в PDF считается по метрикам ВСТАВЛЕННОГО
            # текста, а не по расту. Добиваем строку пробелами до ширины
            # детекции — иначе рамка/подложка редактора уже растра и старый
            # текст остаётся виден вокруг правки.
            font_obj = pymupdf.Font(fontbuffer=font_buf) if font_buf else None

            def pad(text: str, width: float) -> str:
                if width <= 0:
                    return text
                try:
                    w = (font_obj.text_length(text, fontsize=b.size)
                         if font_obj is not None else
                         pymupdf.get_text_length(text, fontname=font_name,
                                                 fontsize=b.size))
                    sw = (font_obj.text_length(" ", fontsize=b.size)
                          if font_obj is not None else
                          pymupdf.get_text_length(" ", fontname=font_name,
                                                  fontsize=b.size))
                except Exception:
                    return text  # метрики неизвестны (reserved CJK) — без pad
                if width <= w or sw <= 0:
                    return text
                return text + " " * int((width - w) / sw)

            if len(ln_texts) == len(b.lines):
                baselines = [r.y1 - 0.2 * b.size for r in b.lines]
                widths = [r.width for r in b.lines]
                origins = [r.x0 for r in b.lines]
            elif len(ln_texts) == 1:
                baselines = [b.rect.y1 - 0.2 * b.size]
                widths = [b.rect.width]
                origins = [b.rect.x0]
            else:
                y_first = b.rect.y0 + 0.75 * b.size
                y_last = b.rect.y1 - 0.2 * b.size
                step = (y_last - y_first) / (len(ln_texts) - 1)
                baselines = [y_first + i * step
                             for i in range(len(ln_texts))]
                widths = [b.rect.width] * len(ln_texts)
                origins = [b.rect.x0] * len(ln_texts)
            for x, y, w, ln in zip(origins, baselines, widths, ln_texts):
                rc = page.insert_text((x, y), pad(ln, w),
                                      fontname=font_name, fontsize=b.size,
                                      render_mode=3)
                if rc < 0:
                    raise RuntimeError("Не удалось вставить строку OCR")

    def _ocr_font(self, page, text: str, style: dict,
                  font_path: str | None = None) -> tuple[str, bytes | None]:
        """refname и буфер шрифта невидимого слоя по скрипту и начертанию.

        htmlbox (кириллица не влезает в Base-14) здесь не вариант: он
        вставляется видимым. Не-ASCII скрипты — системный TTF с шрифтовой
        поддержкой (буфер), CJK — reserved имена, ASCII — Base-14 по
        начертанию (bold/italic/serif/mono из OCR)."""
        cjk = _cjk_font(text)
        if cjk:
            return cjk, None
        if not text.isascii():
            buf = _cyr_font_buffer(font_path)
            font = pymupdf.Font(fontbuffer=buf)
            missing = sorted({c for c in text if c not in "\r\n\t"
                              and not font.has_glyph(ord(c))})
            if missing:
                raise ValueError(
                    "TTF для OCR не содержит символы: " + "".join(missing))
            page.insert_font(fontname="OcrFSil", fontbuffer=buf)
            return "OcrFSil", buf
        name = " ".join(k for k in ("serif", "mono", "bold", "italic")
                        if style.get(k))
        return _base14_key(name), None


# Порядок кандидатов: Linux → Windows → macOS. Все — регулярные начертания
# со встроенной кириллицей.
_CYR_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
    "/usr/share/fonts/Adwaita/AdwaitaSans-Regular.ttf",
    "/usr/share/fonts/carlito/Carlito-Regular.ttf",
    "C:\\Windows\\Fonts\\arial.ttf",
    "C:\\Windows\\Fonts\\segoeui.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
)

_cyr_buf_cache: dict[str, bytes | None] = {}


def _cyr_font_buffer(font_path: str | None) -> bytes:
    """Буфер TTF с кириллицей: PDF_OCR_FONT/font_path → известные пути.
    Кэшируется: буфер читается один раз."""
    key = font_path or ""
    if key in _cyr_buf_cache:
        buf = _cyr_buf_cache[key]
    else:
        buf = None
        for cand in ([font_path] if font_path else
                     list(_CYR_FONT_CANDIDATES)):
            try:
                buf = open(cand, "rb").read()
                break
            except OSError:
                continue
        _cyr_buf_cache[key] = buf
    if not buf:
        raise ValueError(
            "Не найден системный TTF с кириллицей для невидимого "
            "текстового слоя. Укажите шрифт через PDF_OCR_FONT "
            "или меню OCR → Настройки.")
    return buf