"""Тесты валидации server.py: агрегация ошибок и строгие перечисления.

Временная база (JOURNAL_DB в temp) задаётся до импорта server —
рабочую базу тест не трогает. Покрытие (16 checks):
- две ошибки длины сразу → одно ValueError с обоими текстами и дельтами;
- kind вне перечня → сообщение перечисляет допустимые;
- gate=3 → отказ;
- set_state тоже собирает все ошибки длины;
- одиночная ошибка — без счётчика;
- гейт сдачи юридического документа (ТЗ среза 3, 01.12.2026): done в зоне
  legal с .docx/.pdf/tasks-legal-out без маркера check_document + «ИТОГО
  провалов: 0» отклоняется, JSON-сдачи и kind=fix/state проходят, гейт
  действует только в зоне legal.

Запуск: python -m unittest -v test_server_validation
"""
import os
import shutil
import sys
import tempfile
import unittest

_TMP = tempfile.mkdtemp(prefix="journal-validation-test-")
os.environ["JOURNAL_DB"] = os.path.join(_TMP, "journal.db")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import server  # noqa: E402  (env уже задан)

A = "modeverifier"  # в whitelist всех ролей mode-factory (конфиг-файл)


class ServerValidationTest(unittest.TestCase):

    def test_01_two_length_errors_one_message(self):
        # summary 372 (лимит 350, дельта 22) и ref 620 (лимит 600, дельта 20)
        # обязаны прийти одним ValueError в порядке проверок.
        with self.assertRaises(ValueError) as ctx:
            server.append_record("t-val", A, "verdict", "ok",
                                 "а" * 372, ref="р" * 620)
        msg = str(ctx.exception)
        self.assertIn("append_record: 2 ошибок", msg)
        self.assertIn("summary: 372 символов (лимит 350), сократи на 22", msg)
        self.assertIn("ref: 620 символов (лимит 600), сократи на 20", msg)
        self.assertLess(msg.index("summary"), msg.index("ref"))

    def test_02_kind_out_of_enum_lists_allowed(self):
        with self.assertRaises(ValueError) as ctx:
            server.append_record("t-val", A, "verdicts", "ok", "x")
        msg = str(ctx.exception)
        self.assertIn("kind", msg)
        for k in ("verdict", "finding", "fix", "state", "done", "decision"):
            self.assertIn(k, msg)

    def test_06_unknown_kind_rejected_after_decision_added(self):
        # Рядом с новым kind=decision «decisions» (мн. число) остаётся
        # неизвестным и отклоняется ошибкой поля kind (ТЗ 20261108).
        with self.assertRaises(ValueError) as ctx:
            server.append_record("t-val", A, "decisions", "ok", "x")
        msg = str(ctx.exception)
        self.assertIn("kind", msg)
        self.assertIn("decision", msg)

    def test_03_gate_3_refused(self):
        with self.assertRaises(ValueError) as ctx:
            server.append_record("t-val", A, "verdict", "ok", "x", gate=3)
        self.assertIn("gate", str(ctx.exception))

    def test_04_set_state_two_length_errors(self):
        with self.assertRaises(ValueError) as ctx:
            server.set_state("t-val", "modeteamlead", "б" * 372,
                             ref="р" * 620)
        msg = str(ctx.exception)
        self.assertIn("set_state: 2 ошибок", msg)
        self.assertIn("summary: 372 символов (лимит 350), сократи на 22", msg)
        self.assertIn("ref: 620 символов (лимит 600), сократи на 20", msg)

    def test_05_single_error_without_counter(self):
        with self.assertRaises(ValueError) as ctx:
            server.append_record("t-val", A, "verdict", "ok", "а" * 351)
        self.assertEqual(str(ctx.exception),
                         "summary: 351 символов (лимит 350), сократи на 1")


class DoneEvidenceGateTest(unittest.TestCase):
    """Гейт сдачи юридического документа (ТЗ среза 3, 01.12.2026).

    Зона — task начинается с «legal»; вид — только kind=done; документ —
    .docx/.pdf/tasks-legal-out в summary+ref. Без признака документа
    запись проходит (44 JSON-сдачи задачи legal не ломаются).
    """

    MARK = "check_document.py --type dogovor; ИТОГО провалов: 0, exit 0"

    def test_done_json_ok(self):
        # JSON-сдача в legal без признака документа — не документ, гейт молчит.
        rec = server.append_record(
            "legal-json", "legalcontractor", "done", "ok",
            "JSON-сдача: 44 done задачи legal без маркера чекера",
            ref="tasks/legal/packet/result.json")
        self.assertIn("id", rec)

    def test_done_docx_blocked(self):
        with self.assertRaises(ValueError) as ctx:
            server.append_record(
                "legal-doc", "legalcontractor", "done", "ok",
                "собрал договор поставки", ref="tasks\\legal\\out\\dogovor.docx")
        msg = str(ctx.exception)
        self.assertIn("done: сдача юридического документа без вывода", msg)
        self.assertIn("check_document", msg)
        self.assertIn("ИТОГО провалов: 0", msg)

    def test_done_marker_ok(self):
        rec = server.append_record(
            "legal-doc", "legalcontractor", "done", "ok",
            self.MARK, ref="tasks\\legal\\out\\dogovor.docx")
        self.assertIn("id", rec)

    def test_done_fail_marker_blocked(self):
        with self.assertRaises(ValueError) as ctx:
            server.append_record(
                "legal-doc", "legalcontractor", "done", "ok",
                "сдача: check_document.py --type dogovor; ИТОГО провалов: 6;"
                " exit 1", ref="tasks\\legal\\out\\dogovor.docx")
        self.assertIn("ИТОГО провалов: 0", str(ctx.exception))

    def test_fix_state_pass(self):
        # Правка и состояние не сдача — маркер не требуется в той же зоне.
        fix = server.append_record(
            "legal-doc", "legalcontractor", "fix", "ok",
            "правка .docx: заменён пункт 4.2")
        state = server.append_record(
            "legal-doc", "legalcontractor", "state", "ok",
            "сборка .docx идёт, чекер не запускался")
        self.assertIn("id", fix)
        self.assertIn("id", state)

    def test_other_task_pass(self):
        # Вне зоны legal гейт документа не действует (другой режим).
        rec = server.append_record(
            "dok-delivery", "dokwriter", "done", "ok",
            "сдал .docx без вывода чекера")
        self.assertIn("id", rec)

    def test_exit1_blocked(self):
        # Маркер есть, но прогон чекера завершился отказом — сдача запрещена.
        with self.assertRaises(ValueError) as ctx:
            server.append_record(
                "legal-doc", "legalcontractor", "done", "ok",
                "check_document.py --type dogovor; ИТОГО провалов: 0; exit 1",
                ref="tasks\\legal\\out\\dogovor.docx")
        self.assertIn("ИТОГО провалов: 0", str(ctx.exception))

    def test_paths_backslash(self):
        # Windows-путь с \ в ref распознаётся как документ, маркер в summary
        # с \ тоже читается (нормализация путей).
        ok = server.append_record(
            "legal-doc", "legalcontractor", "done", "ok",
            "check_document.py --content tasks\\legal\\out\\spec.json;"
            " ИТОГО провалов: 0",
            ref="tasks\\legal\\out\\dogovor.docx")
        self.assertIn("id", ok)
        with self.assertRaises(ValueError):
            server.append_record(
                "legal-doc", "legalcontractor", "done", "ok",
                "сдача", ref="tasks\\legal\\out\\dogovor.docx")

    def test_missing_fields_fail_closed(self):
        # Нет summary/ref — отказ полей, а не падение гейта исключением.
        with self.assertRaises(ValueError) as ctx:
            server.append_record("legal-doc", "legalcontractor", "done", "ok",
                                 None, ref=None)
        self.assertIn("summary", str(ctx.exception))

    def test_long_ref_guard(self):
        # Лимит ref проверяется раньше/вместе с гейтом, без TypeError.
        with self.assertRaises(ValueError) as ctx:
            server.append_record(
                "legal-x", "legalcontractor", "done", "ok",
                "check_document.py; ИТОГО провалов: 0", ref="р" * 620)
        self.assertIn("ref: 620 символов (лимит 600)", str(ctx.exception))


def tearDownModule():
    shutil.rmtree(_TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
