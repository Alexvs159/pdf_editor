"""Тесты точки входа: _quiet_gtk_log — no-op без GLib и вне Linux,
успешный branch через mock ctypes.CDLL. Linux GLib не требуется."""
import ctypes
import unittest
from unittest import mock

import main


class QuietGtkLogTest(unittest.TestCase):
    def tearDown(self):
        main._quiet_gtk_log.__dict__.pop("cb", None)

    def test_noop_off_linux(self):
        with mock.patch("sys.platform", "win32"), \
             mock.patch.object(ctypes, "CDLL") as cdll:
            main._quiet_gtk_log()  # вне Linux — не трогает GLib и не роняет старт
        cdll.assert_not_called()
        self.assertNotIn("cb", main._quiet_gtk_log.__dict__)

    def test_noop_without_glib(self):
        with mock.patch("sys.platform", "linux"), \
             mock.patch.object(ctypes, "CDLL",
                               side_effect=OSError("libglib-2.0.so.0: cannot open")):
            main._quiet_gtk_log()  # нет GLib — безопасный no-op
        self.assertNotIn("cb", main._quiet_gtk_log.__dict__)

    def test_success_branch(self):
        glib = mock.MagicMock()
        with mock.patch("sys.platform", "linux"), \
             mock.patch.object(ctypes, "CDLL", return_value=glib) as cdll:
            main._quiet_gtk_log()
        cdll.assert_called_once_with("libglib-2.0.so.0")
        set_handler = glib.g_log_set_handler
        # корректная сигнатура guint g_log_set_handler(domain, flags, func, data)
        self.assertEqual(len(set_handler.argtypes), 4)
        self.assertIs(set_handler.argtypes[0], ctypes.c_char_p)
        self.assertIs(set_handler.argtypes[1], ctypes.c_uint)
        self.assertIs(set_handler.restype, ctypes.c_uint)
        self.assertEqual(set_handler.call_count, 2)
        domains = [call.args[0] for call in set_handler.call_args_list]
        self.assertEqual(domains, [b"Gtk", b"GLib-GObject"])
        levels = {call.args[1] for call in set_handler.call_args_list}
        self.assertEqual(levels, {(1 << 3) | (1 << 4)})  # CRITICAL | WARNING
        for call in set_handler.call_args_list:
            self.assertIsNone(call.args[3])
        self.assertTrue(callable(main._quiet_gtk_log.cb))


if __name__ == "__main__":
    unittest.main()
