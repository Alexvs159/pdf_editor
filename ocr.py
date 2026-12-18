"""OCR сканов через vision-LLM: детекция абзацев локально (numpy),
транскрипция кропов через OpenAI-совместимый API.

Геометрия принадлежит локальному анализу растра (vision-LLM ненадёжно
отдаёт координаты); LLM только читает текст кропа. Модуль слоя модели:
без Qt, без обращения к бизнес-логике документа.

Транспорт: HTTPS обязателен для удалённых URL (plain HTTP — только
loopback); Authorization не передаётся при редиректе на другой origin,
HTTPS→HTTP-редиректы запрещены; чтение ответа ограничено (Content-Length
+ потолок размера + wall-clock дедлайн поверх socket timeout); ретраи —
только временные сетевые сбои и статусы 408/429/5xx с ограниченным
backoff и capped Retry-After; отмена кооперативная (cancel_event).
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime
import email.utils
import http.client
import ipaddress
import json
import os
import re
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass

import numpy as np
import pymupdf

from document import OcrBlock

# --- Транспорт: лимиты и ретраи (переменные — для тестов; stdlib-only) ---
_REQUEST_TIMEOUT = 60.0          # socket timeout на одну операцию (connect/read)
_TOTAL_DEADLINE = 120.0          # wall-clock дедлайн на все попытки одного кропа
_MAX_ATTEMPTS = 3                # попыток на кроп (включая первую)
_BACKOFF_BASE = 0.25             # экспоненциальный backoff: base * 2^(n-1)
_BACKOFF_CAP = 2.0
_RETRY_AFTER_CAP = 5.0           # Retry-After сервера уважаем, но не дольше
_MAX_BODY = 8 * 1024 * 1024      # потолок размера успешного ответа
_MAX_ERROR_BODY = 4 * 1024       # потолок чтения тела HTTP-ошибки
_CHUNK = 64 * 1024               # кусок чтения ответа
_POLL = 0.05                     # интервал проверки отмены между future


@dataclass(frozen=True)
class OcrConfig:
    base_url: str
    model: str
    api_key: str
    font_path: str

    def configured(self) -> bool:
        return bool(self.base_url and self.model and self.api_key)


def config_from_env(env=None) -> OcrConfig:
    env = env if env is not None else os.environ
    return OcrConfig(
        base_url=env.get("PDF_OCR_BASE_URL", "").rstrip("/"),
        model=env.get("PDF_OCR_MODEL", ""),
        api_key=env.get("PDF_OCR_API_KEY", ""),
        font_path=env.get("PDF_OCR_FONT", ""),
    )


class OcrError(Exception):
    pass


class OcrCancelled(OcrError):
    """Кооперативная отмена (cancel_event GUI или прерывание после сбоя)."""


# --- URL-политика ------------------------------------------------------------

def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _validate_url(url: str) -> str:
    """Базовый URL API → валидированный URL без завершающего «/».

    Политика: HTTPS обязателен для всех удалённых адресов; plain HTTP —
    только для loopback (localhost, 127.0.0.0/8, ::1), чтобы локальные
    Ollama/LM Studio работали без TLS."""
    if not isinstance(url, str) or not url.strip():
        raise OcrError("не задан base_url OCR")
    u = url.strip()
    try:
        parts = urllib.parse.urlsplit(u)
    except ValueError as e:
        raise OcrError(f"некорректный URL «{u}»: {e}") from None
    if parts.scheme not in ("http", "https"):
        raise OcrError(f"URL должен начинаться с http(s):// — «{u}»")
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        raise OcrError(f"в URL нет имени хоста — «{u}»")
    if parts.username is not None or parts.password is not None:
        raise OcrError("URL не должен содержать логин/пароль")
    if parts.scheme == "http" and not _is_loopback(host):
        raise OcrError(f"plain HTTP разрешён только для loopback — «{u}»")
    return u.rstrip("/")


def _origin(url: str) -> tuple | None:
    """(scheme, host, port) для сравнения origin; None если не разбирается."""
    try:
        p = urllib.parse.urlsplit(url)
        scheme = p.scheme.lower()
        host = (p.hostname or "").lower().rstrip(".")
        port = p.port or (443 if scheme == "https"
                          else 80 if scheme == "http" else None)
    except ValueError:
        return None
    if not host:
        return None
    return scheme, host, port


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect-обработчик, не утекающий Authorization.

    HTTPS→HTTP запрещён целиком; редирект на другой origin разрешён, но
    без Authorization (ключ API не уезжает на чужой хост); на plain HTTP
    редирект только на loopback — та же политика, что и у base_url.
    Нарушение политики → None, urllib поднимет исходный HTTPError."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            parts = urllib.parse.urlsplit(newurl)
        except ValueError:
            return None
        if parts.scheme not in ("http", "https") or not parts.hostname:
            return None
        if parts.scheme == "http" and not _is_loopback(
                parts.hostname.lower().rstrip(".")):
            return None
        if urllib.parse.urlsplit(req.full_url).scheme == "https" \
                and parts.scheme == "http":
            return None  # понижение TLS запрещено
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and _origin(req.full_url) != _origin(newurl):
            for k in list(new.headers) + list(new.unredirected_hdrs):
                if k.lower() == "authorization":
                    new.headers.pop(k, None)
                    new.unredirected_hdrs.pop(k, None)
        return new


_OPENER = urllib.request.build_opener(_SafeRedirectHandler())


def _urlopen(req, timeout):
    return _OPENER.open(req, timeout=timeout)


# --- Детекция ----------------------------------------------------------------

def detect_text_blocks(samples: bytes, width: int, height: int,
                       zoom: float) -> list[OcrBlock]:
    """Строки/абзацы растра страницы по проекционным профилям.

    Возвращает блоки в координатах PDF (rect — объединение строк,
    lines — rect каждой строки, size — медианный размер строк).
    """
    img = np.frombuffer(samples, dtype=np.uint8).reshape(height, width, -1)
    # Целочисленная сумма каналов вместо float64-копии полной страницы:
    # сумма трёх uint8 влезает в uint16, порог 128*3.
    dark = img[..., :3].astype(np.uint16).sum(axis=2) < 384

    rows = dark.sum(axis=1)
    # Почти сплошные тёмные ряды — линейки/разделители таблиц, не текст.
    full = 0.6 * width
    rule_rows = np.flatnonzero(rows >= full)
    # Низкий порог: высокие ascender-ряды тонкой строки дают всего пару
    # тёмных пикселей. От вертикальных линий рамок защищают: обрезка
    # rule-колонок в _line_boxes, cap высоты и сортировка по Y.
    runs = _consecutive_rows(np.flatnonzero((rows >= 2) & (rows < full)))
    runs = _split_at_valleys(runs, rows)
    boxes = _line_boxes(runs, dark)
    if not boxes:
        return []
    med_h = float(np.median([y1 - y0 for _x, y0, _x2, y1 in boxes]))
    # Крапинки/артефакты — ниже медианной строки; крупные сплошные блоки
    # (штрих-код, рисунки, логотипы) — намного выше текстовой строки.
    # shortcut: широкий заголовок > 3.5× медианы отбросится; апгрейд —
    # классификация по плотности/аспекту.
    boxes = [b for b in boxes
             if max(0.35 * med_h, 6) <= b[3] - b[1] <= 3.5 * med_h]
    # Порядок строк — чтения (сверху вниз), НЕ по x: иначе группировка
    # абзацев идёт вперемешку между колонками и склеивает дальние строки.
    return _group_blocks(sorted(boxes, key=lambda b: (b[1], b[0])),
                         zoom, dark, rule_rows)


def _consecutive_rows(idx: np.ndarray) -> list[tuple[int, int]]:
    """Индексы рядов → отрезки [start, end) по НЕПРЕРЫВНЫМ рядам.

    Склеивать через пустые ряды нельзя: зазор между строками текста на
    zoom=2 бывает 1–3 px, и соседние строки сливались в одну «мега-строку»
    (блоки во всю страницу, перекрытия)."""
    idx = [int(i) for i in idx]
    if not idx:
        return []
    out, start, prev = [], idx[0], idx[0]
    for r in idx[1:]:
        if r != prev + 1:
            out.append((start, prev + 1))
            start = r
        prev = r
    out.append((start, prev + 1))
    return out


def _split_at_valleys(runs: list[tuple[int, int]],
                      rows: np.ndarray) -> list[tuple[int, int]]:
    """Резать «слипшиеся» строки в долине профиля.

    Строки соседних ячеек таблицы стоят на разной высоте: полностью пустых
    рядов между ними нет, и две текстовые строки сливались в одну
    (высота ≈ 2× медианной). Режем только такие пробеги — по минимуму
    профиля в средней трети — не трогая аскендеры/десцендеры одной строки."""
    med = float(np.median([b - a for a, b in runs])) if runs else 0.0
    out: list[tuple[int, int]] = []
    stack = list(runs)
    while stack:
        y0, y1 = stack.pop(0)
        h = y1 - y0
        if h <= 1.6 * med:
            out.append((y0, y1))
            continue
        prof = rows[y0:y1]
        lo, hi = int(h * 0.3), max(int(h * 0.3) + 1, int(h * 0.7))
        i = lo + int(np.argmin(prof[lo:hi]))
        if prof[i] >= 0.6 * prof.max():
            out.append((y0, y1))
            continue
        stack[0:0] = [(y0, y0 + i + 1), (y0 + i + 1, y1)]
    return sorted(out)


def _line_boxes(runs: list[tuple[int, int]], dark: np.ndarray
                ) -> list[tuple[int, int, int, int]]:
    """(y0,y1) → (x0,y0,x1,y1): обрезка пустых полей и линий рамок.

    Вертикальная линия рамки — тонкая (≤2 px) колонка, тёмная по всей
    высоте строки и отделённая большим зазором от текста. Глифовый штрих
    ('l', 'i') тоже тонкий и высокий, но стоит вплотную к соседнему глифу,
    поэтому по зазору не режется (иначе bbox съезжал на 3pt)."""
    out = []
    for y0, y1 in runs:
        sub = dark[y0:y1]
        h = y1 - y0
        cols = sub.sum(axis=0)
        groups = _ink_groups(cols >= 1)
        if not groups:
            continue
        while len(groups) > 1 and _is_rule_group(
                groups[0], cols, h) and groups[1][0] - groups[0][1] >= 0.3 * h:
            groups.pop(0)
        while len(groups) > 1 and _is_rule_group(
                groups[-1], cols, h) and groups[-1][0] - groups[-2][1] >= 0.3 * h:
            groups.pop()
        x0, x1 = groups[0][0], groups[-1][1]
        if x1 - x0 < 8:
            continue
        out.append((int(x0), y0, int(x1), y1))
    return out


def _ink_groups(mask: np.ndarray) -> list[tuple[int, int]]:
    """Непрерывные группы колонок с чернилами → [(start, end), ...]."""
    edges = np.diff(np.concatenate(([0], mask.astype(np.int8), [0])))
    starts = np.flatnonzero(edges == 1)
    ends = np.flatnonzero(edges == -1)
    return [(int(a), int(b)) for a, b in zip(starts, ends)]


def _is_rule_group(group: tuple[int, int], cols: np.ndarray,
                   h: int) -> bool:
    a, b = group
    return b - a <= 2 and bool(np.all(cols[a:b] >= 0.9 * h))


def _group_blocks(lines: list[tuple[int, int, int, int]], zoom: float,
                  dark: np.ndarray, rule_rows: np.ndarray) -> list[OcrBlock]:
    """Строки → абзацы: вертикальный зазор < 0.8 высоты строки И
    горизонтальное перекрытие ≥ 50% меньшей ширины (колонки не сцепляются),
    и между строками нет горизонтальной линейки (строки таблицы — отдельные
    блоки, а не гигантский абзац на всю таблицу).
    Координаты переводятся из пикселей зума в пункты PDF."""
    med_h = float(np.median([y1 - y0 for _x, y0, _x2, y1 in lines]))
    groups: list[list[tuple[int, int, int, int]]] = []
    for ln in lines:
        if not groups or not _same_para(groups[-1][-1], ln, med_h,
                                        rule_rows):
            groups.append([ln])
        else:
            groups[-1].append(ln)
    z = 1.0 / zoom
    out = []
    for g in groups:
        rect = pymupdf.Rect(min(l[0] for l in g) * z, min(l[1] for l in g) * z,
                            max(l[2] for l in g) * z, max(l[3] for l in g) * z)
        line_rects = [pymupdf.Rect(l[0] * z, l[1] * z, l[2] * z, l[3] * z)
                      for l in g]
        ink_px = float(np.median([(l[3] - l[1]) / 0.9 for l in g]))
        # Размер по межстрочному шагу (leading ~1.2): по высоте чернил он
        # занижен (x-height), и MuPDF из-за этого дробит абзац на строки.
        pitches = [g[i + 1][1] - g[i][1] for i in range(len(g) - 1)]
        pitch_px = float(np.median(pitches)) if pitches else 0.0
        size = max(pitch_px / 1.2, ink_px) * z
        out.append(OcrBlock(rect=rect, text="", size=size, lines=line_rects,
                            style=_estimate_style(dark, g)))
    return out


def _estimate_style(dark: np.ndarray,
                    lines: list[tuple[int, int, int, int]]) -> dict:
    """Начертание по растру (страховка, когда LLM не отдал теги):
    bold — медианная толщина штриха относительно высоты строки;
    italic — сдвиг центроида чернил от верха к низу строки."""
    bold_votes = italic_votes = 0
    for x0, y0, x1, y1 in lines:
        h = y1 - y0
        if h < 6:
            continue
        seg = dark[y0:y1, x0:x1]
        strokes = []
        for row in seg:
            edges = np.diff(np.concatenate(([0], row.view(np.int8), [0])))
            starts = np.flatnonzero(edges == 1)
            ends = np.flatnonzero(edges == -1)
            strokes.extend((ends - starts).tolist())
        if strokes:
            bold_votes += np.median(strokes) / h > 0.13
        rr, cc = seg.nonzero()
        if len(rr) >= 8:
            top = cc[rr < h * 0.25]
            bottom = cc[rr > h * 0.75]
            if len(top) and len(bottom) and bottom.mean() - top.mean() \
                    > 0.18 * h:
                italic_votes += 1
    half = max(len(lines) / 2, 1)
    style = {}
    if bold_votes >= half:
        style["bold"] = True
    if italic_votes >= half:
        style["italic"] = True
    return style


def _same_para(prev: tuple, ln: tuple, med_h: float,
               rule_rows: np.ndarray) -> bool:
    gap = ln[1] - prev[3]
    overlap = min(prev[2], ln[2]) - max(prev[0], ln[0])
    if np.any((rule_rows >= prev[3]) & (rule_rows < ln[1])):
        return False  # между строками линейка — не абзац
    return (gap < 0.8 * med_h
            and overlap >= 0.5 * min(prev[2] - prev[0], ln[2] - ln[0]))


# --- LLM-клиент ---------------------------------------------------------------

_PROMPT = (
    "Транскрибируй дословно текст с изображения, сохраняя переносы строк. "
    "Верни строго JSON без пояснений и markdown: "
    '{"text": "<текст>", "bold": true|false, "italic": true|false, '
    '"serif": true|false, "mono": true|false} — теги начертания по виду '
    "шрифта на изображении. Если текста нет, text — пустая строка.")


class _CancelFlag:
    """is_set() по любому из событий: внешнее (GUI) или внутреннее (fatal)."""

    def __init__(self, *events):
        self._events = tuple(e for e in events if e is not None)

    def is_set(self) -> bool:
        return any(e.is_set() for e in self._events)


class _Retry(Exception):
    """Временный сбой: очередная попытка (с паузой) имеет смысл."""

    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.message = message
        self.retry_after = retry_after


class OcrClient:
    def __init__(self, cfg: OcrConfig, cancel_event=None):
        self.cfg = cfg
        # threading.Event из GUI или _CancelFlag оркестратора (duck-typing).
        self._cancel = cancel_event

    def transcribe_crop(self, png: bytes) -> tuple[str, dict]:
        """Кроп → (текст, стиль). Стиль — только явные теги из JSON;
        отсутствующие заполняет эвристика детекции.

        Ретраи — только временные сетевые сбои и HTTP 408/429/5xx;
        остальное — OcrError сразу. Все попытки делят общий дедлайн."""
        url = _validate_url(self.cfg.base_url) + "/chat/completions"
        payload = json.dumps({
            "model": self.cfg.model,
            "temperature": 0,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": _PROMPT},
                {"type": "image_url",
                 "image_url": {"url": "data:image/png;base64,"
                                          + base64.b64encode(png).decode()}},
            ]}],
        }).encode("utf-8")
        deadline = time.monotonic() + _TOTAL_DEADLINE
        last = "нет ответа"
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            self._check("запрос")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                body = self._attempt(url, payload, remaining, deadline)
            except _Retry as r:
                last = r.message
                if attempt >= _MAX_ATTEMPTS:
                    break
                self._check("между попытками")
                pause = _retry_pause(attempt, r.retry_after, deadline)
                if time.monotonic() >= deadline:
                    break
                self._sleep_cancellable(pause)
                continue
            return _parse_reply(_extract_content(body))
        raise OcrError(f"OCR не удался после {_MAX_ATTEMPTS} попыток: {last}")

    def _check(self, where: str) -> None:
        if self._cancel is not None and self._cancel.is_set():
            raise OcrCancelled(f"OCR отменено ({where})")

    def _sleep_cancellable(self, seconds: float) -> None:
        """Пауза между попытками: не спим мимо отмены/фатального сбоя."""
        end = time.monotonic() + max(0.0, seconds)
        while True:
            self._check("между попытками")
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 0.1))

    def _attempt(self, url: str, payload: bytes, remaining: float,
                 deadline: float) -> bytes:
        """Один запрос → тело ответа. Временный сбой → _Retry,
        фатальный → OcrError, всё чужое нормализуется в OcrError."""
        req = urllib.request.Request(
            url, data=payload, method="POST",
            headers={"Content-Type": "application/json",
                     "Accept": "application/json",
                     "Authorization": "Bearer " + self.cfg.api_key})
        try:
            resp = _urlopen(
                req, timeout=max(1.0, min(_REQUEST_TIMEOUT, remaining)))
        except urllib.error.HTTPError as e:
            body = _error_body(e)
            try:
                if e.code == 408 or e.code == 429 or 500 <= e.code <= 599:
                    raise _Retry(f"HTTP {e.code}: {body}",
                                 _retry_after(getattr(e, "headers", None))
                                 ) from None
                raise OcrError(f"HTTP {e.code}: {body}") from None
            finally:
                e.close()
        except http.client.HTTPException as e:
            # IncompleteRead и т.п. — нарушение протокола, не «сеть моргнула»:
            # фатально, иначе битый прокси зациклит ретраи.
            raise OcrError(
                f"нарушение HTTP-протокола: {e.__class__.__name__}: {e}"
            ) from None
        except urllib.error.URLError as e:
            reason = getattr(e, "reason", None)
            text = str(reason or e)
            if isinstance(reason, ssl.SSLError) \
                    or "CERTIFICATE" in text.upper():
                raise OcrError(f"ошибка TLS/сертификата: {text}") from None
            raise _Retry(f"нет ответа API: {text}") from None
        except (TimeoutError, ConnectionError, OSError) as e:
            raise _Retry(f"сетевая ошибка: {e.__class__.__name__}: {e}"
                         ) from None
        status = getattr(resp, "status", None)
        if not isinstance(status, int) or not 200 <= status <= 299:
            raise OcrError(f"неожиданный статус ответа: HTTP {status}")
        ctype = ""
        if resp.headers is not None:
            ctype = resp.headers.get("Content-Type") or ""
        if ctype and "json" not in ctype.lower():
            raise OcrError(f"ответ не JSON (Content-Type: {ctype})")
        try:
            body = _read_bounded(resp, _MAX_BODY, deadline)
        except http.client.HTTPException as e:
            raise OcrError(
                f"обрыв ответа: {e.__class__.__name__}: {e}") from None
        except (TimeoutError, ConnectionError, OSError) as e:
            raise _Retry(
                f"сетевая ошибка при чтении ответа: "
                f"{e.__class__.__name__}: {e}") from None
        finally:
            try:
                resp.close()
            except Exception:
                pass
        self._check("после запроса")
        return body


def _retry_pause(attempt: int, retry_after: float | None,
                 deadline: float) -> float:
    """Пауза перед повтором: ограниченный экспоненциальный backoff,
    Retry-After — с потолком; не выходим за общий дедлайн."""
    pause = min(_BACKOFF_BASE * 2 ** (attempt - 1), _BACKOFF_CAP)
    if retry_after is not None:
        pause = min(_RETRY_AFTER_CAP, max(0.05, retry_after))
    remaining = deadline - time.monotonic()
    return max(0.0, min(pause, remaining))


def _retry_after(headers) -> float | None:
    """Retry-After (секунды или HTTP-date) → секунды; иначе None."""
    raw = headers.get("Retry-After") if headers else None
    if not raw:
        return None
    raw = str(raw).strip()
    if raw.isdigit():
        return float(raw)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return max(0.0, (dt - datetime.datetime.now(datetime.timezone.utc))
               .total_seconds())


def _read_bounded(resp, limit: int, deadline: float) -> bytes:
    """Чтение тела ответа с потолком: Content-Length проверяем заранее,
    читаем кусками и следим и за лимитом, и за wall-clock дедлайном."""
    headers = getattr(resp, "headers", None)
    cl = headers.get("Content-Length") if headers else None
    if cl is not None:
        try:
            n = int(cl)
        except (TypeError, ValueError):
            raise OcrError(f"некорректный Content-Length: {cl!r}") from None
        if n < 0:
            raise OcrError(f"некорректный Content-Length: {cl!r}")
        if n > limit:
            raise OcrError(f"ответ слишком большой: {n} байт > {limit}")
    chunks = []
    total = 0
    while True:
        if time.monotonic() > deadline:
            raise OcrError("истёк дедлайн чтения ответа")
        chunk = resp.read(_CHUNK)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise OcrError(f"ответ слишком большой: > {limit} байт")
        chunks.append(chunk)
    return b"".join(chunks)


def _extract_content(body: bytes) -> str:
    """Тело API-ответа → строка content последнего сообщения."""
    try:
        data = json.loads(body.decode("utf-8"))
    except UnicodeDecodeError as e:
        raise OcrError(f"ответ API не UTF-8: {e}") from None
    except json.JSONDecodeError as e:
        raise OcrError(f"ответ не JSON: {e}") from None
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise OcrError(
            "неожиданный ответ API: нет choices/message/content") from None
    if isinstance(content, list):  # некоторые провайдеры отдают части
        if not all(isinstance(p, dict) and isinstance(p.get("text"), str)
                   for p in content):
            raise OcrError("неожиданный ответ API: content не строка")
        content = "".join(p["text"] for p in content)
    if not isinstance(content, str):
        raise OcrError("неожиданный ответ API: content не строка")
    return content


def _error_body(e: urllib.error.HTTPError) -> str:
    """Короткий текст тела HTTP-ошибки; чтение жёстко ограничено."""
    fp = getattr(e, "fp", None)
    if fp is None:
        return ""
    headers = getattr(e, "headers", None)
    cl = headers.get("Content-Length") if headers else None
    if cl and str(cl).strip().isdigit() and int(cl) > _MAX_ERROR_BODY:
        try:
            fp.close()
        except Exception:
            pass
        return "<тело ошибки не прочитано: слишком большое>"
    try:
        raw = fp.read(_MAX_ERROR_BODY + 1)
    except Exception:
        return ""
    finally:
        try:
            fp.close()
        except Exception:
            pass
    return raw.decode("utf-8", "replace").strip()[:300]


_STYLE_KEYS = ("bold", "italic", "serif", "mono")


def _parse_reply(content: str) -> tuple[str, dict]:
    """Ответ модели → (текст, теги стиля).

    Не-JSON ответ — просто текст (модель проигнорировала формат), стиль
    останется на эвристике детекции. Валидный JSON чужой схемы — OcrError:
    вставлять сырой JSON в документ нельзя. Булевы теги — строго
    true/false (строка "false" не bool)."""
    raw = _clean_text(content)
    if not raw:
        return "", {}
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return raw, {}
    if not isinstance(obj, dict):
        raise OcrError("неожиданный ответ модели: JSON не объект с «text»")
    text = obj.get("text")
    if not isinstance(text, str):
        raise OcrError("неожиданный ответ модели: нет строкового «text»")
    style = {}
    for k in _STYLE_KEYS:
        if k in obj:
            v = obj[k]
            if not isinstance(v, bool):
                raise OcrError(f"неожиданный ответ модели: «{k}» не true/false")
            style[k] = v
    return text.strip(), style


def _clean_text(content: str) -> str:
    """Ответ модели → текст: снимаем ```-фенсы и крайние whitespace."""
    text = content.strip()
    m = re.fullmatch(r"```[a-z]*\s*(.*?)\s*```", text, re.S)
    if m:
        text = m.group(1).strip()
    return text


# --- Оркестратор страницы ------------------------------------------------------

def run_page_ocr(cfg: OcrConfig, pixmap: pymupdf.Pixmap, zoom: float,
                 max_workers: int = 4,
                 cancel_event: threading.Event | None = None) -> list[OcrBlock]:
    """Страница → блоки с текстом.

    Политика «прервать всё»: первая ошибка транскрипции — фатальная,
    остальные задачи отменяются (cancel_futures), ошибка поднимается
    наверх; вызывающий ничего не вставляет.

    cancel_event — threading.Event из GUI: кооперативная отмена,
    проверяется до запуска, до/после каждого запроса и между задачами;
    отмена → OcrCancelled. Ограничение urllib: блокирующее чтение уже
    открытого ответа нельзя прервать из другого потока — такое чтение
    завершится на ближайшей границе куска/таймаута сокета, но ретраи и
    новые запросы прекращаются мгновенно. Очередь кропов ограничена,
    PNG кропов создаются внутри задач (не все сразу в памяти)."""
    if cancel_event is not None \
            and not callable(getattr(cancel_event, "is_set", None)):
        raise TypeError("cancel_event должен быть threading.Event или None")
    cancel = threading.Event()
    flag = _CancelFlag(cancel, cancel_event)
    if flag.is_set():
        raise OcrCancelled("OCR отменено до запуска")
    blocks = detect_text_blocks(pixmap.samples, pixmap.width, pixmap.height,
                                zoom)
    if not blocks:
        return []
    max_workers = max(1, int(max_workers))
    window = max(2 * max_workers, max_workers + 2)
    results: dict[int, tuple[str, dict]] = {}
    failure: Exception | None = None
    cancelled = False

    def worker(idx: int, block: OcrBlock) -> tuple[int, str, dict]:
        if flag.is_set():
            raise OcrCancelled("отменено")
        png = _crop_png(pixmap, block, zoom)  # кроп внутри задачи
        if flag.is_set():
            raise OcrCancelled("отменено")
        try:
            client = OcrClient(cfg)
            client._cancel = flag  # кооперативная отмена внутри ретраев
            text, style = client.transcribe_crop(png)
        except OcrError:
            # Политика «прервать всё» — ставим флаг В воркере, не дожидаясь,
            # пока главный цикл увидит failure: соседние задачи и уже
            # запущенные ретраи останавливаются на ближайшей проверке.
            cancel.set()
            raise
        return idx, text, style

    pending: set = set()
    feed = iter(enumerate(blocks))
    with ThreadPoolExecutor(max_workers=max_workers) as ex:
        def fill() -> None:
            # Ограниченное окно постановки: не все future сразу.
            while len(pending) < window:
                nxt = next(feed, None)
                if nxt is None:
                    return
                pending.add(ex.submit(worker, *nxt))

        fill()
        while pending and failure is None and not cancelled:
            try:
                fut = next(concurrent.futures.as_completed(
                    tuple(pending), timeout=_POLL))
            except (concurrent.futures.TimeoutError, TimeoutError):
                if flag.is_set():
                    cancelled = True
                    break
                continue
            pending.discard(fut)
            try:
                idx, text, style = fut.result()
            except OcrCancelled:
                cancelled = True
                break
            except OcrError as e:
                failure = e
                break  # первая fatal-ошибка
            except Exception as e:
                failure = OcrError(
                    f"сбой задачи OCR: {e.__class__.__name__}: {e}")
                break
            results[idx] = (text, style)
            fill()

        # Фатальный сбой/отмена: ставим внутренний флаг, чтобы уже начатые
        # задачи не начинали новые ретраи и завершились на ближайшей проверке
        # (не ждём их остаток дедлайна в shutdown ниже).
        if failure is not None or cancelled:
            cancel.set()
        # Дренаж: не начатые задачи отменяем; начатые видят флаг и завершаются
        # быстро (ретраи не начинаются), дожидаемся их в shutdown ниже.
        for f in pending:
            f.cancel()

    if failure is not None:
        raise failure
    if cancelled or flag.is_set():
        raise OcrCancelled("OCR отменено")
    for idx, (text, style) in results.items():
        b = blocks[idx]
        # Явные теги LLM перекрывают эвристику; недостающие — из неё.
        b.text = text
        b.style = {**b.style, **style}
    return [b for b in blocks if b.text]


def _crop_png(pixmap: pymupdf.Pixmap, block: OcrBlock,
              zoom: float) -> bytes:
    """Кроп блока из растра страницы → PNG."""
    img = np.frombuffer(pixmap.samples, dtype=np.uint8).reshape(
        pixmap.height, pixmap.width, -1)[..., :3]
    x0 = max(int(block.rect.x0 * zoom), 0)
    y0 = max(int(block.rect.y0 * zoom), 0)
    x1 = min(int(np.ceil(block.rect.x1 * zoom)), pixmap.width)
    y1 = min(int(np.ceil(block.rect.y1 * zoom)), pixmap.height)
    sub = np.ascontiguousarray(img[y0:y1, x0:x1])
    pm = pymupdf.Pixmap(pymupdf.csRGB, sub.shape[1], sub.shape[0],
                        sub.tobytes(), 0)
    return pm.tobytes("png")
