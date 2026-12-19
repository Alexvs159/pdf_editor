"""Быстрые unittest для OCR-транспорта ocr.py — БЕЗ сети.

urlopen и redirect-политика подменяются; сеть не трогается никогда.
Покрытие: схема ответа модели, матрица retry-статусов, кооперативная
отмена, потолки чтения (ответ/ошибка/дедлайн), URL-политика,
Authorization при редиректах, планирование кропов в run_page_ocr.
Запуск: .venv/bin/python -m unittest -v tests.test_ocr
"""

import io
import json
import ssl
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

import pymupdf

import ocr

CFG = ocr.OcrConfig("https://api.example.com/v1", "test-model", "secret-key",
                    "")
_URL = CFG.base_url + "/chat/completions"


# --- Подделки -----------------------------------------------------------------

class _Resp:
    """Подмена http.client.HTTPResponse: ограниченное чтение кусками."""

    def __init__(self, body=b"", status=200, headers=None,
                 read_error=None, fail_after=0):
        self.status = status
        self.headers = headers or {}
        self._body = body
        self._pos = 0
        self._read_error = read_error
        self._fail_after = fail_after
        self._reads = 0
        self.closed = False

    def read(self, n=-1):
        self._reads += 1
        if self._read_error is not None and self._reads > self._fail_after:
            raise self._read_error
        if self._pos >= len(self._body):
            return b""
        if n is None or n < 0:
            n = len(self._body) - self._pos
        chunk = self._body[self._pos:self._pos + n]
        self._pos += len(chunk)
        return chunk

    def close(self):
        self.closed = True


def _api_body(content_obj, status=200):
    """Тело OpenAI-совместимого ответа с content = JSON модели."""
    return _Resp(
        body=json.dumps(
            {"choices": [{"message": {"content": json.dumps(content_obj)}}]}
        ).encode("utf-8"),
        status=status,
        headers={"Content-Type": "application/json"})


def _raw_body(body, status=200, headers=None):
    headers = dict(headers or {})
    headers.setdefault("Content-Type", "application/json")
    return _Resp(body=body, status=status, headers=headers)


def _http_error(code, body=b"err", headers=None):
    return urllib.error.HTTPError(
        _URL, code, "Error", dict(headers or {}), io.BytesIO(body))


def _client(cancel=None):
    return ocr.OcrClient(CFG, cancel)


class _SmallTimings:
    """Ускоренные паузы ретраев (mock.patch_object как контекст-менеджер)."""

    def __enter__(self):
        self.cms = [mock.patch.object(ocr, k, v) for k, v in (
            ("_BACKOFF_BASE", 0.001), ("_BACKOFF_CAP", 0.002),
            ("_RETRY_AFTER_CAP", 0.002))]
        for cm in self.cms:
            cm.start()
        return self

    def __exit__(self, *exc):
        for cm in reversed(self.cms):
            cm.stop()
        return False


# --- Схема ответа модели --------------------------------------------------------

class TestParseReply(unittest.TestCase):
    def test_plain_text_passthrough(self):
        self.assertEqual(ocr._parse_reply("Просто текст без JSON"),
                         ("Просто текст без JSON", {}))

    def test_empty_content(self):
        self.assertEqual(ocr._parse_reply(""), ("", {}))

    def test_fenced_json_with_style(self):
        out = ocr._parse_reply('```json\n{"text": "A", "bold": true}\n```')
        self.assertEqual(out, ("A", {"bold": True}))

    def test_json_wrong_schema_is_error_not_text(self):
        for bad in ('{"foo": 1}', '["a", "b"]', '"строка"', "123",
                    '{"bold": true}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ocr.OcrError) as cm:
                    ocr._parse_reply(bad)
                self.assertNotIn(bad, str(cm.exception))

    def test_text_not_string(self):
        with self.assertRaises(ocr.OcrError):
            ocr._parse_reply('{"text": 42}')

    def test_strict_bools(self):
        for bad in ('{"text": "a", "bold": "false"}',
                    '{"text": "a", "italic": 1}',
                    '{"text": "a", "mono": null}'):
            with self.subTest(bad=bad):
                with self.assertRaises(ocr.OcrError):
                    ocr._parse_reply(bad)

    def test_extra_keys_ignored(self):
        out = ocr._parse_reply('{"text": "X", "serif": false, "junk": [1]}')
        self.assertEqual(out, ("X", {"serif": False}))


class TestExtractContent(unittest.TestCase):
    def test_choices_content(self):
        body = json.dumps({"choices": [{"message": {"content": "привет"}}]})
        self.assertEqual(ocr._extract_content(body.encode()), "привет")

    def test_content_parts_joined(self):
        body = json.dumps({"choices": [{"message": {"content": [
            {"text": "часть1"}, {"text": "часть2"}]}}]})
        self.assertEqual(ocr._extract_content(body.encode()),
                         "часть1часть2")

    def test_missing_choices_is_error(self):
        with self.assertRaises(ocr.OcrError):
            ocr._extract_content(b'{"ok": true}')

    def test_content_not_string(self):
        body = json.dumps({"choices": [{"message": {"content": 5}}]})
        with self.assertRaises(ocr.OcrError):
            ocr._extract_content(body.encode())

    def test_non_json_body(self):
        with self.assertRaises(ocr.OcrError):
            ocr._extract_content(b"<html>oops</html>")

    def test_bad_utf8(self):
        with self.assertRaises(ocr.OcrError):
            ocr._extract_content(b"\xff\xfe\xff")


# --- URL-политика ----------------------------------------------------------------

class TestUrlPolicy(unittest.TestCase):
    def test_https_ok(self):
        self.assertEqual(ocr._validate_url("https://api.example.com/v1/"),
                         "https://api.example.com/v1")

    def test_http_loopback_ok(self):
        for u in ("http://localhost:11434", "http://127.0.0.1:8080/x",
                  "http://[::1]:8000"):
            self.assertEqual(ocr._validate_url(u), u.rstrip("/"))

    def test_http_remote_rejected(self):
        with self.assertRaises(ocr.OcrError):
            ocr._validate_url("http://api.example.com/v1")

    def test_wrong_scheme_rejected(self):
        for u in ("ftp://x.com", "api.example.com", ""):
            with self.subTest(u=u):
                with self.assertRaises(ocr.OcrError):
                    ocr._validate_url(u)

    def test_userinfo_rejected(self):
        with self.assertRaises(ocr.OcrError):
            ocr._validate_url("https://user:pass@api.example.com")

    def test_no_host_rejected(self):
        with self.assertRaises(ocr.OcrError):
            ocr._validate_url("https:///path")


class TestRedirectPolicy(unittest.TestCase):
    def _req(self, url, auth="Bearer k"):
        return urllib.request.Request(
            url, headers={"Authorization": auth} if auth else {})

    def _redirect(self, src, dst, code=302, auth="Bearer k"):
        return ocr._SafeRedirectHandler().redirect_request(
            self._req(src, auth), None, code, "Found", {}, dst)

    def test_cross_origin_auth_stripped(self):
        new = self._redirect("https://a.example.com/v1",
                             "https://b.example.com/v1")
        self.assertIsNotNone(new)
        self.assertIsNone(new.get_header("Authorization"))

    def test_same_origin_auth_kept(self):
        new = self._redirect("https://a.example.com/v1",
                             "https://a.example.com/v1/x")
        self.assertIsNotNone(new)
        self.assertEqual(new.get_header("Authorization"), "Bearer k")

    def test_https_to_http_forbidden(self):
        self.assertIsNone(
            self._redirect("https://a.example.com/v1", "http://a.example.com"))

    def test_http_to_remote_http_forbidden(self):
        self.assertIsNone(
            self._redirect("http://127.0.0.1:11434", "http://evil.example.com"))

    def test_loopback_cross_origin_auth_stripped(self):
        new = self._redirect("http://127.0.0.1:11434", "http://localhost:9999")
        self.assertIsNotNone(new)
        self.assertIsNone(new.get_header("Authorization"))

    def test_no_auth_nothing_to_strip(self):
        new = self._redirect("https://a.example.com/v1",
                             "https://b.example.com/v1", auth="")
        self.assertIsNotNone(new)


# --- Матрица ретраев и статусов ---------------------------------------------------

class TestRetryMatrix(unittest.TestCase):
    def _run(self, side_effect, cancel=None):
        with _SmallTimings(), mock.patch.object(
                ocr, "_urlopen", side_effect=side_effect) as m:
            return m, _client(cancel).transcribe_crop(b"png")

    def test_5xx_retries_then_success(self):
        m, _ = self._run([_http_error(503), _api_body({"text": "ок"})])
        self.assertEqual(m.call_count, 2)

    def test_408_and_429_retry(self):
        for code in (408, 429):
            with self.subTest(code=code), _SmallTimings():
                with mock.patch.object(
                        ocr, "_urlopen",
                        side_effect=[_http_error(code),
                                     _api_body({"text": "ок"})]) as m:
                    _client().transcribe_crop(b"png")
                self.assertEqual(m.call_count, 2)

    def test_4xx_not_retried(self):
        for code in (400, 401, 403, 404):
            with self.subTest(code=code):
                with mock.patch.object(
                        ocr, "_urlopen",
                        side_effect=[_http_error(code)] * 5) as m:
                    with self.assertRaises(ocr.OcrError):
                        _client().transcribe_crop(b"png")
                self.assertEqual(m.call_count, 1)

    def test_exhausted_attempts(self):
        with mock.patch.object(ocr, "_MAX_ATTEMPTS", 2):
            with self.assertRaises(ocr.OcrError) as cm:
                self._run([_http_error(500)] * 5)
        self.assertIn("после 2 попыток", str(cm.exception))

    def test_network_error_retried(self):
        m, _ = self._run([
            urllib.error.URLError(ConnectionRefusedError()),
            _api_body({"text": "ок"})])
        self.assertEqual(m.call_count, 2)

    def test_timeout_retried(self):
        m, _ = self._run([TimeoutError("read timed out"),
                          _api_body({"text": "ок"})])
        self.assertEqual(m.call_count, 2)

    def test_tls_error_fatal(self):
        with self.assertRaises(ocr.OcrError):
            self._run([urllib.error.URLError(ssl.SSLError("CERTIFICATE x"))])

    def test_http_exception_fatal(self):
        # IncompleteRead — нарушение протокола, НЕ ретрай.
        with mock.patch.object(
                ocr, "_urlopen", side_effect=[_incomplete_read()]) as m:
            with self.assertRaises(ocr.OcrError):
                _client().transcribe_crop(b"png")
        self.assertEqual(m.call_count, 1)

    def test_wall_clock_deadline_gates(self):
        # Дедлайн исчерпан до старта — ни одного запроса.
        with mock.patch.object(ocr, "_TOTAL_DEADLINE", 0.0):
            with mock.patch.object(ocr, "_urlopen") as m:
                with self.assertRaises(ocr.OcrError):
                    _client().transcribe_crop(b"png")
        m.assert_not_called()

    def test_retry_pause_caps(self):
        far = time.monotonic() + 60
        self.assertEqual(ocr._retry_pause(10, None, far), ocr._BACKOFF_CAP)
        self.assertEqual(ocr._retry_pause(1, 3600.0, far),
                         ocr._RETRY_AFTER_CAP)
        soon = time.monotonic() + 0.01
        self.assertLessEqual(ocr._retry_pause(1, None, soon), 0.02)
        e1 = _http_error(429, headers={"Retry-After": "3"})
        e2 = _http_error(429, headers={"Retry-After": "мусор"})
        self.assertEqual(ocr._retry_after(e1.headers), 3.0)
        self.assertIsNone(ocr._retry_after(e2.headers))
        e1.close()
        e2.close()

    def test_retry_after_http_date(self):
        import datetime
        dt = datetime.datetime.now(
            datetime.timezone.utc) + datetime.timedelta(seconds=7)
        raw = dt.strftime("%a, %d %b %Y %H:%M:%S GMT")
        e = _http_error(429, headers={"Retry-After": raw})
        val = ocr._retry_after(e.headers)
        e.close()
        self.assertIsNotNone(val)
        self.assertGreaterEqual(val, 5.0)
        self.assertLessEqual(val, 7.0)

    def test_success_parses(self):
        _, (text, style) = self._run(
            [_api_body({"text": "X", "bold": True})])
        self.assertEqual((text, style), ("X", {"bold": True}))

    def test_non_json_content_type_fatal(self):
        with self.assertRaises(ocr.OcrError):
            self._run([_raw_body(b"{}", headers={"Content-Type": "text/html"})])

    def test_bad_utf8_response_fatal(self):
        with self.assertRaises(ocr.OcrError):
            self._run([_raw_body(b"\xff\xfe\xff")])


def _incomplete_read():
    import http.client
    return http.client.IncompleteRead(b"partial", 10)


# --- Потолки чтения ----------------------------------------------------------------

class TestBoundedReads(unittest.TestCase):
    def test_content_length_over_limit_fatal(self):
        with mock.patch.object(ocr, "_MAX_BODY", 100):
            with mock.patch.object(ocr, "_urlopen", return_value=_raw_body(
                    b"x" * 150,
                    headers={"Content-Type": "application/json",
                             "Content-Length": "150"})) as m:
                with self.assertRaises(ocr.OcrError):
                    _client().transcribe_crop(b"png")
        self.assertEqual(m.call_count, 1)

    def test_streamed_over_limit_fatal(self):
        with mock.patch.object(ocr, "_MAX_BODY", 100):
            with mock.patch.object(
                    ocr, "_urlopen",
                    return_value=_raw_body(b"x" * 150)) as m:
                with self.assertRaises(ocr.OcrError):
                    _client().transcribe_crop(b"png")
        self.assertEqual(m.call_count, 1)

    def test_exact_limit_ok(self):
        body = json.dumps(
            {"choices": [{"message": {"content": "x" * 50}}]}).encode()
        with mock.patch.object(ocr, "_MAX_BODY", len(body)):
            with mock.patch.object(ocr, "_urlopen",
                                   return_value=_raw_body(body)):
                text, _ = _client().transcribe_crop(b"png")
        self.assertEqual(text, "x" * 50)

    def test_read_deadline_fatal(self):
        with self.assertRaises(ocr.OcrError):
            ocr._read_bounded(_Resp(b"x"), 100, time.monotonic() - 1)

    def test_incomplete_read_mid_body_fatal(self):
        resp = _Resp(b"abc", read_error=_incomplete_read())
        with mock.patch.object(ocr, "_urlopen", return_value=resp) as m:
            with self.assertRaises(ocr.OcrError):
                _client().transcribe_crop(b"png")
        self.assertEqual(m.call_count, 1)

    def test_error_body_capped(self):
        e = _http_error(500, body=b"e" * 10000)
        out = ocr._error_body(e)
        self.assertLessEqual(len(out), 300)
        e2 = _http_error(500, body=b"e" * 10000,
                         headers={"Content-Length": "10000"})
        self.assertIn("слишком большое", ocr._error_body(e2))
        e3 = _http_error(500, body="нет ключа".encode())
        self.assertEqual(ocr._error_body(e3), "нет ключа")
        self.assertTrue(e.fp.closed and e2.fp.closed and e3.fp.closed)
        e.close()
        e2.close()
        e3.close()


# --- Кооперативная отмена -----------------------------------------------------------

class TestCancellation(unittest.TestCase):
    def test_cancel_before_request(self):
        evt = threading.Event()
        evt.set()
        with mock.patch.object(ocr, "_urlopen") as m:
            with self.assertRaises(ocr.OcrCancelled):
                _client(evt).transcribe_crop(b"png")
        m.assert_not_called()

    def test_cancel_during_retry(self):
        evt = threading.Event()

        def fake(req, timeout=None):
            evt.set()
            raise _http_error(429)

        with mock.patch.object(ocr, "_urlopen", side_effect=fake) as m:
            with self.assertRaises(ocr.OcrCancelled):
                _client(evt).transcribe_crop(b"png")
        self.assertEqual(m.call_count, 1)

    def test_sleep_interrupted_by_cancel(self):
        evt = threading.Event()
        evt.set()
        start = time.monotonic()
        with self.assertRaises(ocr.OcrCancelled):
            _client(evt)._sleep_cancellable(30.0)
        self.assertLess(time.monotonic() - start, 1.0)

    def test_run_page_ocr_cancel_event_type(self):
        with self.assertRaises(TypeError):
            ocr.run_page_ocr(CFG, None, 2.0, cancel_event=123)

    def test_run_page_ocr_cancel_before_start(self):
        evt = threading.Event()
        evt.set()
        with mock.patch.object(ocr, "_urlopen") as m:
            with self.assertRaises(ocr.OcrCancelled):
                ocr.run_page_ocr(CFG, _raster(2), 2.0, cancel_event=evt)
        m.assert_not_called()


# --- Растр и оркестратор ------------------------------------------------------------

def _raster(n_paras=3):
    """Синтетическая страница: n_paras абзацев по две строки."""
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=420)
    y = 40
    for i in range(n_paras):
        page.insert_text((40, y), f"para {i} line one",
                         fontname="helv", fontsize=10)
        page.insert_text((40, y + 13), f"para {i} line two",
                         fontname="helv", fontsize=10)
        y += 60
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
    doc.close()
    return pix


def _blank_raster():
    doc = pymupdf.open()
    page = doc.new_page(width=300, height=420)
    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), alpha=False)
    doc.close()
    return pix


class TestRunPageOcr(unittest.TestCase):
    def test_no_blocks_no_requests(self):
        with mock.patch.object(ocr, "_urlopen") as m:
            self.assertEqual(ocr.run_page_ocr(CFG, _blank_raster(), 2.0), [])
        m.assert_not_called()

    def test_success_and_payload_shape(self):
        n = 3
        with mock.patch.object(ocr, "_urlopen", side_effect=[
                _api_body({"text": f"текст {i}", "bold": i == 1})
                for i in range(n)]) as m:
            blocks = ocr.run_page_ocr(CFG, _raster(n), 2.0, max_workers=2)
        self.assertEqual(m.call_count, n)
        # Кроп внутри задачи: каждый запрос несёт ровно один PNG.
        for call in m.call_args_list:
            payload = json.loads(call.args[0].data.decode("utf-8"))
            url = payload["messages"][0]["content"][1]["image_url"]["url"]
            self.assertTrue(url.startswith("data:image/png;base64,"))
        self.assertEqual(len(blocks), n)
        self.assertTrue(all(b.text.startswith("текст ") for b in blocks))

    def test_fatal_stops_scheduling(self):
        # max_workers=1, 4 блока: первая fatal-ошибка (400) роняет страницу,
        # очередь не запускается — вызов urlopen ровно один.
        with mock.patch.object(ocr, "_urlopen",
                               side_effect=[_http_error(400)] * 9) as m:
            with self.assertRaises(ocr.OcrError):
                ocr.run_page_ocr(CFG, _raster(4), 2.0, max_workers=1)
        self.assertEqual(m.call_count, 1)

    def test_retrying_worker_stops_after_fatal(self):
        # Второй воркер в цикле ретраев (500) не продолжает после фатального
        # сбоя соседа: запросов меньше, чем полный цикл ретраев всех задач.
        calls = []

        def fake(req, timeout=None):
            calls.append(1)
            if len(calls) > 1:
                raise _http_error(400)
            raise _http_error(500)

        with _SmallTimings(), mock.patch.object(
                ocr, "_urlopen", side_effect=fake):
            with self.assertRaises(ocr.OcrError):
                ocr.run_page_ocr(CFG, _raster(3), 2.0, max_workers=2)
        self.assertLessEqual(len(calls), 2 * ocr._MAX_ATTEMPTS)

    def test_cancel_mid_flight(self):
        evt = threading.Event()

        def fake(req, timeout=None):
            evt.set()
            raise _http_error(429)

        with mock.patch.object(ocr, "_urlopen", side_effect=fake) as m:
            with self.assertRaises(ocr.OcrCancelled):
                ocr.run_page_ocr(CFG, _raster(3), 2.0, max_workers=2,
                                 cancel_event=evt)
        self.assertLessEqual(m.call_count, 2)

    def test_crop_scheduling_lazy_and_capped(self):
        # max_workers=1, 5 блоков: пока первый запрос не завершился, кропов
        # больше одного не создано (очередь ограничена, не всё в памяти).
        n = 5
        release = threading.Event()
        crop_calls = []
        urlopen_calls = []
        real_crop = ocr._crop_png

        def counting_crop(pixmap, block, zoom):
            png = real_crop(pixmap, block, zoom)
            crop_calls.append(1)
            return png

        def fake(req, timeout=None):
            urlopen_calls.append(1)
            if len(urlopen_calls) == 1:
                release.wait(5.0)
            return _api_body({"text": "т"})

        with mock.patch.object(ocr, "_crop_png", counting_crop), \
                mock.patch.object(ocr, "_urlopen", side_effect=fake):
            result = {}

            def run():
                result["blocks"] = ocr.run_page_ocr(
                    CFG, _raster(n), 2.0, max_workers=1)

            t = threading.Thread(target=run)
            t.start()
            deadline = time.monotonic() + 5
            while (len(crop_calls) < 1 or len(urlopen_calls) < 1) \
                    and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(urlopen_calls), 1)
            self.assertEqual(len(crop_calls), 1)  # лениво: не все 5 сразу
            release.set()
            t.join(10)
        self.assertFalse(t.is_alive())
        self.assertEqual(len(urlopen_calls), n)
        self.assertEqual(len(crop_calls), n)
        self.assertEqual(len(result["blocks"]), n)

    def test_concurrency_capped(self):
        n = 5
        lock = threading.Lock()
        state = {"active": 0, "max": 0, "done": 0}

        def fake(req, timeout=None):
            with lock:
                state["active"] += 1
                state["max"] = max(state["max"], state["active"])
            time.sleep(0.02)
            with lock:
                state["active"] -= 1
                state["done"] += 1
            return _api_body({"text": f"т{state['done']}"})

        with mock.patch.object(ocr, "_urlopen", side_effect=fake):
            blocks = ocr.run_page_ocr(CFG, _raster(n), 2.0, max_workers=2)
        self.assertEqual(len(blocks), n)
        self.assertLessEqual(state["max"], 2)


if __name__ == "__main__":
    unittest.main()
