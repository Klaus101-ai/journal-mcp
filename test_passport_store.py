"""Тесты passport_store — без транспорта, временная БД и папка задач.

PASSPORT_DB и PASSPORT_TASKS_ROOT задаются до импорта модуля: соединение
ленивое, схема применяется при первом вызове инструмента.
Запуск: python test_passport_store.py
"""
import itertools
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

_TMP = tempfile.mkdtemp(prefix="passport-store-test-")
os.environ["PASSPORT_DB"] = str(Path(_TMP) / "passport.db")
_TASKS_ROOT = Path(_TMP) / "tasks"
os.environ["PASSPORT_TASKS_ROOT"] = str(_TASKS_ROOT)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import passport_store as ps  # noqa: E402

W = ps.WRITER
L = ps.LEAD
V = "modeverifier"
_seq = itertools.count(1)

SHORT = "Одна строка текста"
LONG20 = "\n".join(f"строка {i}" for i in range(1, 21))  # 20 строк


class _LockedConn:
    """Подменное соединение для F6: вход в транзакцию — SQLITE_BUSY.

    Позволяет внедрить «database is locked» без реальной гонки: __enter__
    бросает sqlite3.OperationalError, close() — no-op (finally в _run_sql).
    """

    def __enter__(self):
        raise sqlite3.OperationalError("database is locked")

    def __exit__(self, *exc):
        return False

    def close(self):
        pass


def new_task() -> str:
    return f"t-{next(_seq):02d}-{os.getpid()}"


def fill(task: str, text: str = SHORT) -> dict:
    """Заполнить все 8 секций коротким текстом; возвращает последний результат."""
    res = {}
    for n in range(1, 9):
        res = ps.passport_set_section(task, W, n, f"{text} — секция {n}")
    return res


def fill_as(task: str, agent: str, text: str = SHORT) -> dict:
    """Заполнить все 8 секций от имени писателя режима этого паспорта."""
    res = {}
    for n in range(1, 9):
        res = ps.passport_set_section(task, agent, n, f"{text} — секция {n}")
    return res


def null_mode(task: str) -> None:
    """Обнулить mode у паспорта — имитация паспорта до миграции."""
    conn = sqlite3.connect(str(ps.DB_PATH), timeout=5.0)
    try:
        conn.execute("UPDATE passports SET mode = NULL WHERE task = ?",
                     (task,))
        conn.commit()
    finally:
        conn.close()


def db_counts(task: str) -> tuple[int, int]:
    """Счётчики БД напрямую (sqlite3, мимо модуля): версии и разделы."""
    conn = sqlite3.connect(str(ps.DB_PATH), timeout=5.0)
    try:
        versions = conn.execute(
            "SELECT COUNT(*) FROM versions WHERE task = ?",
            (task,)).fetchone()[0]
        sections = conn.execute(
            "SELECT COUNT(*) FROM sections WHERE version_id IN"
            " (SELECT id FROM versions WHERE task = ?)",
            (task,)).fetchone()[0]
    finally:
        conn.close()
    return versions, sections


def body_from_sections(sections: list) -> int:
    """Независимый счёт строк тела по канону gate 1 (формула из ТЗ)."""
    body = "\n\n".join(f"## {s['no']}. {s['title']}\n{s['content']}"
                       for s in sections)
    return len(body.splitlines())


class PassportStoreTest(unittest.TestCase):

    # ------------------------------------------------------------ create

    def test_01_create(self):
        task = new_task()
        res = ps.passport_create(task, W, "Паспорт теста 1")
        self.assertEqual(res["version"], 1)
        got = ps.passport_get(task)
        self.assertEqual(got["status"], "draft")
        self.assertEqual(len(got["sections"]), 8)
        self.assertEqual([s["title"] for s in got["sections"]],
                         list(ps.SECTION_TITLES))
        self.assertTrue(all(s["content"] == "" for s in got["sections"]))
        empty_sha = ps._sha_from_pairs(
            (n, t, "") for n, t in enumerate(ps.SECTION_TITLES, start=1))
        self.assertEqual(got["sha256"], empty_sha)

    def test_02_create_duplicate(self):
        task = new_task()
        ps.passport_create(task, W, "Дубликат")
        with self.assertRaisesRegex(ValueError, "уже существует"):
            ps.passport_create(task, W, "Дубликат 2")

    def test_03_unknown_task(self):
        with self.assertRaisesRegex(ValueError, "паспорт не найден"):
            ps.passport_get("no-such-task")

    # --------------------------------------------------------- версии

    def test_04_set_section_new_version(self):
        task = new_task()
        ps.passport_create(task, W, "Правка")
        v1 = ps.passport_get(task)["sha256"]
        res = ps.passport_set_section(task, W, 1, "Новый текст раздела 1")
        self.assertEqual(res["version"], 2)
        self.assertTrue(res["changed"])
        self.assertNotEqual(res["sha256"], v1)
        got = ps.passport_get(task)
        self.assertEqual(got["sections"][0]["content"],
                         "Новый текст раздела 1")

    def test_05_same_content_no_new_version(self):
        task = new_task()
        ps.passport_create(task, W, "Идемпотентность")
        ps.passport_set_section(task, W, 3, "Устойчивый текст")
        res = ps.passport_set_section(task, W, 3, "Устойчивый текст")
        self.assertFalse(res["changed"])
        self.assertEqual(res["version"], 2)
        self.assertEqual(ps.passport_get(task)["version"], 2)

    def test_06_old_version_immutable(self):
        task = new_task()
        ps.passport_create(task, W, "Неизменность")
        ps.passport_set_section(task, W, 1, "Только в версии 2")
        old = ps.passport_get(task, version=1)
        self.assertEqual(old["sections"][0]["content"], "")
        new = ps.passport_get(task)
        self.assertEqual(new["sections"][0]["content"], "Только в версии 2")

    def test_07_get_with_filter(self):
        task = new_task()
        ps.passport_create(task, W, "Фильтр")
        got = ps.passport_get(task, sections=[5, 2])
        self.assertEqual([s["no"] for s in got["sections"]], [2, 5])

    def test_08_get_version_as_string(self):
        task = new_task()
        ps.passport_create(task, W, "Строковая версия")
        ps.passport_set_section(task, W, 1, "Текст")
        got = ps.passport_get(task, version="1")
        self.assertEqual(got["version"], 1)
        with self.assertRaisesRegex(ValueError, "целое от 1"):
            ps.passport_get(task, version=0)

    # ------------------------------------------------------------ diff

    def test_09_diff(self):
        task = new_task()
        ps.passport_create(task, W, "Дифф")
        ps.passport_set_section(task, W, 2, "Строка А\nСтрока Б")
        d = ps.passport_diff(task, 1, 2)
        self.assertEqual((d["from"], d["to"]), (1, 2))
        self.assertNotEqual(d["from_sha"], d["to_sha"])
        self.assertEqual(len(d["changed"]), 1)
        ch = d["changed"][0]
        self.assertEqual(ch["no"], 2)
        self.assertEqual(ch["add"], ["Строка А", "Строка Б"])
        self.assertEqual(ch["del"], [])
        self.assertEqual(d["unchanged"], [1, 3, 4, 5, 6, 7, 8])

    def test_10_diff_deleted_lines(self):
        task = new_task()
        ps.passport_create(task, W, "Дифф удалений")
        ps.passport_set_section(task, W, 1, "Было 1\nБыло 2")
        ps.passport_set_section(task, W, 1, "Стало")
        d = ps.passport_diff(task, 2, 3)
        self.assertEqual(d["changed"][0]["del"], ["Было 1", "Было 2"])
        self.assertEqual(d["changed"][0]["add"], ["Стало"])

    # ------------------------------------------------------------ гейты

    def test_11_gate1_empty_sections_refused(self):
        task = new_task()
        ps.passport_create(task, W, "Пустой гейт")
        with self.assertRaisesRegex(ValueError, "непустых секций"):
            ps.passport_gate(task, 1, "approved", "Ок", L)

    def test_12_gate1_body_too_long_refused(self):
        task = new_task()
        ps.passport_create(task, W, "Длинное тело")
        fill(task, LONG20)
        with self.assertRaisesRegex(ValueError, "лимит 120"):
            ps.passport_gate(task, "1", "approved", "Ок", L)

    def test_13_gate2_without_gate1_refused(self):
        task = new_task()
        ps.passport_create(task, W, "Гейт 2 без 1")
        fill(task)
        with self.assertRaisesRegex(ValueError, "approved gate 1"):
            ps.passport_gate(task, 2, "approved", "Ок", L)

    def test_14_gate_without_quote_refused(self):
        task = new_task()
        ps.passport_create(task, W, "Без цитаты")
        fill(task)
        with self.assertRaisesRegex(ValueError, "quote"):
            ps.passport_gate(task, 1, "approved", "  ", L)
        with self.assertRaisesRegex(ValueError, "gate:"):
            ps.passport_gate(task, 3, "approved", "Ок", L)

    def test_15_gate_wrong_agent_refused(self):
        task = new_task()
        ps.passport_create(task, W, "Не лид")
        fill(task)
        with self.assertRaisesRegex(ValueError, "agent"):
            ps.passport_gate(task, 1, "approved", "Ок", W)
        with self.assertRaisesRegex(ValueError, "agent"):
            ps.passport_gate(task, 1, "approved", "Ок", V)

    def test_16_set_section_wrong_agent_refused(self):
        task = new_task()
        ps.passport_create(task, W, "Не писатель")
        with self.assertRaisesRegex(ValueError, "agent"):
            ps.passport_set_section(task, V, 1, "Чужая правка")
        with self.assertRaisesRegex(ValueError, "agent"):
            ps.passport_create(task, L, "Чужое создание")

    def test_17_gate1_approved_status(self):
        task = new_task()
        ps.passport_create(task, W, "Гейт 1")
        fill(task)
        res = ps.passport_gate(task, 1, "approved", "Паспорт принят", L,
                               source="разговор 31.10")
        self.assertEqual(res["gate"], 1)
        self.assertEqual(res["decision"], "approved")
        self.assertEqual(ps.passport_get(task)["status"], "gate1")
        st = ps.passport_status(task)
        self.assertEqual(st["status"], "gate1")
        self.assertEqual(st["gates"][0]["quote"], "Паспорт принят")
        self.assertEqual(st["gates"][0]["agent"], L)
        # F2 «цитата и версия совпадают»: версия гейта = записанной
        self.assertEqual(st["gates"][0]["version"], res["version"])

    def test_18_edit_after_gate_is_draft(self):
        task = new_task()
        ps.passport_create(task, W, "После гейта")
        fill(task)
        ps.passport_gate(task, 1, "approved", "Ок", L)
        res = ps.passport_set_section(task, W, 1, "Правка после гейта")
        self.assertEqual(res["version"], 10)
        self.assertEqual(ps.passport_get(task)["status"], "draft")

    def test_19_rejected_closes_version(self):
        task = new_task()
        ps.passport_create(task, W, "Отклонение")
        fill(task)
        ps.passport_gate(task, 1, "approved", "Первый проход", L)
        ps.passport_gate(task, 2, "rejected", "Нужны правки", L)
        self.assertEqual(ps.passport_get(task)["status"], "rejected")
        with self.assertRaisesRegex(ValueError, "закрыта"):
            ps.passport_gate(task, 1, "approved", "Ещё раз", L)
        ps.passport_set_section(task, W, 1, "Исправление")
        self.assertEqual(ps.passport_get(task)["status"], "draft")

    def test_20_gate2_approved(self):
        task = new_task()
        ps.passport_create(task, W, "Двойной гейт")
        fill(task)
        ps.passport_gate(task, 1, "approved", "Гейт 1 пройден", L)
        res = ps.passport_gate(task, 2, "approved", "Гейт 2 пройден", L)
        self.assertEqual(res["gate"], 2)
        self.assertEqual(ps.passport_get(task)["status"], "gate2")

    # ------------------------------------------------- канон, заголовки

    def test_21_titles_never_change(self):
        task = new_task()
        ps.passport_create(task, W, "Заголовки")
        ps.passport_set_section(task, W, 8, "Содержимое Решения владельца")
        got = ps.passport_get(task)
        self.assertEqual([s["title"] for s in got["sections"]],
                         list(ps.SECTION_TITLES))

    def test_22_crlf_same_sha(self):
        task = new_task()
        ps.passport_create(task, W, "CRLF")
        res_crlf = ps.passport_set_section(task, W, 4, "А\r\nБ\r\nВ")
        res_lf = ps.passport_set_section(task, W, 4, "А\nБ\nВ")
        self.assertTrue(res_crlf["changed"])
        self.assertFalse(res_lf["changed"])
        self.assertEqual(res_lf["sha256"], res_crlf["sha256"])

    # ------------------------------------------------------------ лимиты

    def test_23_limits(self):
        task = new_task()
        ps.passport_create(task, W, "Лимиты")
        with self.assertRaisesRegex(ValueError, "task"):
            ps.passport_create("x" * 121, W, "Длинный id")
        with self.assertRaisesRegex(ValueError, "task"):
            ps.passport_create("плохой/id", W, "Кириллица в id")
        with self.assertRaisesRegex(ValueError, "content"):
            ps.passport_set_section(task, W, 1, "х" * 6001)
        with self.assertRaisesRegex(ValueError, "section"):
            ps.passport_set_section(task, W, 9, "Девятый раздел")
        with self.assertRaisesRegex(ValueError, "title"):
            ps.passport_create(new_task(), W, "т" * 201)

    # ------------------------------------------------------------ list

    def test_24_list(self):
        task = new_task()
        ps.passport_create(task, W, "Список")
        got = ps.passport_list()
        self.assertIsInstance(got, dict)
        self.assertIsInstance(got["passports"], list)
        self.assertEqual(got["count"], len(got["passports"]))
        mine = [i for i in got["passports"] if i["task"] == task]
        self.assertEqual(len(mine), 1)
        self.assertEqual(mine[0]["status"], "draft")
        self.assertEqual(mine[0]["title"], "Список")
        fill(task)
        ps.passport_gate(task, 1, "approved", "Ок", L)
        g1r = ps.passport_list(status="gate1")
        self.assertEqual(g1r["count"], len(g1r["passports"]))
        g1 = [i for i in g1r["passports"] if i["task"] == task]
        self.assertEqual(len(g1), 1)
        self.assertEqual(g1[0]["status"], "gate1")
        self.assertEqual(
            [i for i in ps.passport_list(status="draft")["passports"]
             if i["task"] == task],
            [])

    def test_24b_list_empty_returns_wrapper(self):
        fresh = Path(_TMP) / "empty-list.db"
        with mock.patch.object(ps, "DB_PATH", fresh), \
                mock.patch.object(ps, "_initialized", False):
            got = ps.passport_list()
            self.assertEqual(got, {"passports": [], "count": 0})
            ps.passport_create("t-single", W, "Один")
            got2 = ps.passport_list()
        self.assertEqual(got2["count"], 1)
        self.assertIsInstance(got2["passports"], list)
        self.assertEqual(got2["passports"][0]["task"], "t-single")

    def test_24c_list_status_error(self):
        with self.assertRaisesRegex(ValueError, "status: допустимы"):
            ps.passport_list(status="gate3")

    # ------------------------------------------------------------ export

    def test_25_export_markdown(self):
        task = new_task()
        ps.passport_create(task, W, "Экспорт")
        fill(task)
        ps.passport_gate(task, 1, "approved", "Цитата владельца", L)
        res = ps.passport_export(task)
        md = res["markdown"]
        self.assertIn(f"# Паспорт: Экспорт ({task})", md)
        got = ps.passport_get(task)
        self.assertIn(
            f"> версия {got['version']}, sha256 {got['sha256']},"
            " статус gate1", md)
        self.assertIn("> гейт 1: approved", md)
        self.assertIn("«Цитата владельца»", md)
        self.assertIn("сгенерировано сервером, не редактировать", md)
        for n, title in enumerate(ps.SECTION_TITLES, start=1):
            self.assertIn(f"## {n}. {title}", md)
        self.assertNotIn("written_path", res)

    def test_26_export_any_path_refused(self):
        # Снимок отменён: любой path — отказ, экспорт только в чат
        # (решение владельца 14.11.2026, ТЗ ред.8).
        task = new_task()
        ps.passport_create(task, W, "Снимок отменён")
        for path in (str(_TASKS_ROOT / task / "passport.md"),
                     str(Path(_TMP) / "other.md"),
                     str(_TASKS_ROOT / task / ".." / "passport.md")):
            with self.assertRaisesRegex(ValueError, "снимок отменён"):
                ps.passport_export(task, path=path, agent=W)
        res = ps.passport_export(task)
        self.assertNotIn("written_path", res)

    def test_27_export_never_writes_file(self):
        task = new_task()
        ps.passport_create(task, W, "Файл не пишется")
        fill(task)
        target = Path(_TASKS_ROOT / task / "passport.md")
        with self.assertRaisesRegex(ValueError, "снимок отменён"):
            ps.passport_export(task, path=str(target), agent=W)
        self.assertFalse(target.exists())
        self.assertIn("# Паспорт", ps.passport_export(task)["markdown"])

    def test_28_export_read_by_any_agent(self):
        task = new_task()
        ps.passport_create(task, W, "Чтение без роли")
        res = ps.passport_export(task)  # без agent — markdown всем агентам
        self.assertIn("# Паспорт", res["markdown"])

    # ------------------------------------------------- ретрай SQLITE_BUSY

    def test_29_retry_on_locked_succeeds(self):
        # F6 (R-1248): внедрённый BUSY — подмена соединения, без гонки.
        # Две первые попытки — подменное «locked»-соединение, третья —
        # настоящее: ретрай MAX_RETRIES срабатывает, правка пишется.
        task = new_task()
        ps.passport_create(task, W, "Ретрай")
        orig = ps._connect
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            return _LockedConn() if calls["n"] <= 2 else orig()

        with mock.patch.object(ps, "_connect", side_effect=flaky):
            res = ps.passport_set_section(task, W, 1, "После ретраев")
        self.assertEqual(calls["n"], 3)  # 2 отказа BUSY + успешная попытка
        self.assertTrue(res["changed"])
        self.assertEqual(
            ps.passport_get(task)["sections"][0]["content"],
            "После ретраев")

    def test_30_locked_propagates_after_retries(self):
        # Все попытки заняты — ошибка пробрасывается после MAX_RETRIES.
        task = new_task()
        ps.passport_create(task, W, "Ретрай исчерпан")
        calls = {"n": 0}

        def always_locked():
            calls["n"] += 1
            return _LockedConn()

        with mock.patch.object(ps, "_connect", side_effect=always_locked):
            with self.assertRaisesRegex(sqlite3.OperationalError,
                                        "database is locked"):
                ps.passport_set_section(task, W, 1, "Не запишется")
        self.assertEqual(calls["n"], 3)  # 1 попытка + MAX_RETRIES
        self.assertEqual(ps.passport_get(task)["sections"][0]["content"], "")

    # ------------------------------------------- passport_get: sections

    def test_31_get_sections_forms(self):
        task = new_task()
        ps.passport_create(task, W, "Формы sections")
        got_int = ps.passport_get(task, sections=5)
        self.assertEqual([s["no"] for s in got_int["sections"]], [5])
        got_str = ps.passport_get(task, sections="5")
        self.assertEqual([s["no"] for s in got_str["sections"]], [5])
        got_csv = ps.passport_get(task, sections="2,5")
        self.assertEqual([s["no"] for s in got_csv["sections"]], [2, 5])
        got_list = ps.passport_get(task, sections=[5, 2])
        self.assertEqual([s["no"] for s in got_list["sections"]], [2, 5])
        got_none = ps.passport_get(task, sections=None)
        self.assertEqual(len(got_none["sections"]), 8)

    def test_32_get_sections_bad_values(self):
        task = new_task()
        ps.passport_create(task, W, "Плохие sections")
        for bad in (0, 9, "abc", [], " "):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(
                        ValueError,
                        "sections: передай массив номеров 1\\.\\.8"):
                    ps.passport_get(task, sections=bad)

    # ------------------------------------------- экспорт: дубль заголовка

    def test_33_export_strips_duplicate_leading_heading(self):
        task = new_task()
        ps.passport_create(task, W, "Дубль заголовка")
        stored = "## 1. Зачем и границы\n\nТело раздела 1"
        ps.passport_set_section(task, W, 1, stored)
        got = ps.passport_get(task)
        self.assertEqual(got["sections"][0]["content"], stored)
        sha_before = got["sha256"]
        res = ps.passport_export(task)
        md = res["markdown"]
        self.assertEqual(md.count("## 1. Зачем и границы"), 1)
        self.assertIn("Тело раздела 1", md)
        after = ps.passport_get(task)
        self.assertEqual(after["sections"][0]["content"], stored)
        self.assertEqual(after["sha256"], sha_before)

    def test_34_export_keeps_non_duplicate_content(self):
        task = new_task()
        ps.passport_create(task, W, "Чужой заголовок")
        ps.passport_set_section(task, W, 2, "Просто текст без заголовка")
        ps.passport_set_section(task, W, 3, "## Не номер раздела\nтекст")
        md = ps.passport_export(task)["markdown"]
        self.assertIn("## 2. Агенты и права\nПросто текст", md)
        self.assertIn("## 3. Пары делающий → проверяющий\n"
                      "## Не номер раздела", md)
        self.assertEqual(md.count("## Не номер раздела"), 1)


    def test_35_combined_length_errors(self):
        # ТЗ 31.10.2026: все ошибки длины одним ValueError с дельтами.
        task = new_task()
        with self.assertRaises(ValueError) as ctx:
            ps.passport_create(task, W, "т" * 201)
        # одиночная ошибка — без счётчика, с дельтой
        self.assertEqual(
            str(ctx.exception),
            "title: 201 символов (лимит 200), сократи на 1")

        long_task = "x" * 121
        with self.assertRaises(ValueError) as ctx2:
            ps.passport_create(long_task, W, "т" * 201)
        msg = str(ctx2.exception)
        self.assertIn("passport_create: 2 ошибок", msg)
        self.assertIn("task: 121 символов (лимит 120), сократи на 1", msg)
        self.assertIn("title: 201 символов (лимит 200), сократи на 1", msg)

        ps.passport_create(task, W, "Агрегация длины")
        with self.assertRaises(ValueError) as ctx3:
            ps.passport_set_section(task, W, 1, "х" * 6001,
                                    note="н" * 201)
        msg3 = str(ctx3.exception)
        self.assertIn("passport_set_section: 2 ошибок", msg3)
        self.assertIn("content: 6001 символов (лимит 6000), сократи на 1",
                      msg3)
        self.assertIn("note: 201 символов (лимит 200), сократи на 1", msg3)
        # порядок ошибок — порядок проверок: content раньше note
        self.assertLess(msg3.index("content"), msg3.index("note"))
        # запись не создана: версия не выросла, секция пуста
        got = ps.passport_get(task)
        self.assertEqual(got["version"], 1)
        self.assertEqual(got["sections"][0]["content"], "")

        with self.assertRaises(ValueError) as ctx4:
            ps.passport_gate(task, 1, "approved", "ц" * 2001, L,
                             source="и" * 301)
        msg4 = str(ctx4.exception)
        self.assertIn("passport_gate: 2 ошибок", msg4)
        self.assertIn("quote: 2001 символов (лимит 2000), сократи на 1", msg4)
        self.assertIn("source: 301 символов (лимит 300), сократи на 1", msg4)

    # ------------------------------------ привязка ролей к режиму (MODE_ROLES)

    def test_36_foreign_writer_refused_own_writer_ok(self):
        # Чужой писатель пишет — отказ; свой писатель — успех.
        task = new_task()
        res = ps.passport_create(task, "appdesigner", "Паспорт appteam",
                                 mode="appteam")
        self.assertEqual(res["mode"], "appteam")
        with self.assertRaisesRegex(
                ValueError, "режим appteam пишет только appdesigner"):
            ps.passport_set_section(task, W, 1, "Чужая правка")
        with self.assertRaisesRegex(ValueError, "режим appteam пишет"):
            ps.passport_create("t-foreign-writer", W, "Чужое создание",
                               mode="appteam")
        own = ps.passport_set_section(task, "appdesigner", 1, "Своя правка")
        self.assertTrue(own["changed"])
        self.assertEqual(ps.passport_get(task)["sections"][0]["content"],
                         "Своя правка")

    def test_37_foreign_lead_refused_own_lead_ok(self):
        # Чужой лид гейтит — отказ; свой лид — успех.
        task = new_task()
        ps.passport_create(task, "appdesigner", "Гейты appteam",
                           mode="appteam")
        fill_as(task, "appdesigner")
        with self.assertRaisesRegex(
                ValueError, "режим appteam гейтит только appteamlead"):
            ps.passport_gate(task, 1, "approved", "Ок", L)
        res = ps.passport_gate(task, 1, "approved", "Принято", "appteamlead")
        self.assertEqual(res["gate"], 1)
        self.assertEqual(ps.passport_get(task)["status"], "gate1")

    def test_38_passport_without_mode_runs_mode_factory(self):
        # Паспорт без поля mode ведут modewriter и modeteamlead.
        task = new_task()
        res = ps.passport_create(task, W, "До миграции")
        self.assertEqual(res["mode"], "mode-factory")
        null_mode(task)  # имитация строки без mode
        own = ps.passport_set_section(task, W, 1, "Ведёт modewriter")
        self.assertTrue(own["changed"])
        with self.assertRaisesRegex(
                ValueError, "режим mode-factory пишет только modewriter"):
            ps.passport_set_section(task, "hunter", 1, "Чужая правка")
        fill_as(task, W)
        gated = ps.passport_gate(task, 1, "approved", "Ок", L)
        self.assertEqual(gated["gate"], 1)
        with self.assertRaisesRegex(
                ValueError, "режим mode-factory гейтит только modeteamlead"):
            ps.passport_gate(task, 2, "approved", "Ок", "huntlead")
        # список показывает режим по умолчанию
        mine = [i for i in ps.passport_list()["passports"]
                if i["task"] == task]
        self.assertEqual(mine[0]["mode"], "mode-factory")

    def test_39_tenders_second_lead_tenderbid_ok(self):
        # Тендеры: tenderbid — второй лид режима, его гейт проходит.
        task = new_task()
        ps.passport_create(task, "tenderwriter", "Паспорт тендеров",
                           mode="tenders")
        fill_as(task, "tenderwriter")
        res = ps.passport_gate(task, 1, "approved", "Гейт от тендера", "tenderbid")
        self.assertEqual(res["gate"], 1)
        self.assertEqual(ps.passport_status(task)["gates"][0]["agent"],
                         "tenderbid")
        # первый лид тоже проходит на gate 2
        res2 = ps.passport_gate(task, 2, "approved", "Второй гейт",
                                "tenderlead")
        self.assertEqual(res2["gate"], 2)
        self.assertEqual(ps.passport_get(task)["status"], "gate2")
        # чужой лид режима — отказ
        with self.assertRaisesRegex(
                ValueError,
                "режим tenders гейтит только tenderlead, tenderbid"):
            ps.passport_gate(task, 1, "approved", "Ок", L)

    def test_40_parallel_set_section_isolation(self):
        # Два set_section в разных паспортах параллельно: обе записи
        # успешны, версии и контент независимы.
        t1, t2 = new_task(), new_task()
        ps.passport_create(t1, W, "Паспорт А")
        ps.passport_create(t2, W, "Паспорт Б")
        out: dict = {}
        errs: list = []

        def write(task, key, text):
            try:
                out[key] = ps.passport_set_section(task, W, 1, text)
            except Exception as exc:  # noqa: BLE001 — фиксируем в тесте
                errs.append(exc)

        th1 = threading.Thread(target=write, args=(t1, "a", "Только в А"))
        th2 = threading.Thread(target=write, args=(t2, "b", "Только в Б"))
        th1.start()
        th2.start()
        th1.join()
        th2.join()
        self.assertEqual(errs, [])
        self.assertTrue(out["a"]["changed"])
        self.assertTrue(out["b"]["changed"])
        self.assertEqual(out["a"]["version"], 2)
        self.assertEqual(out["b"]["version"], 2)
        self.assertNotEqual(out["a"]["sha256"], out["b"]["sha256"])
        g1, g2 = ps.passport_get(t1), ps.passport_get(t2)
        self.assertEqual(g1["sections"][0]["content"], "Только в А")
        self.assertEqual(g2["sections"][0]["content"], "Только в Б")
        self.assertNotEqual(g1["sha256"], g2["sha256"])

    def test_41_export_markdown_lf_only(self):
        # Снимок-файл отменён: markdown отдаётся только в чат, перевод
        # строк — LF; любой path (в том числе чужого режима) — отказ.
        task = new_task()
        ps.passport_create(task, W, "Экспорт LF")
        fill(task)
        md = ps.passport_export(task)["markdown"]
        self.assertNotIn("\r\n", md)
        t2 = new_task()
        ps.passport_create(t2, "hunter", "Паспорт охоты", mode="hunt")
        with self.assertRaisesRegex(ValueError, "снимок отменён"):
            ps.passport_export(t2, path=str(_TASKS_ROOT / t2 / "passport.md"),
                               agent=W)
        self.assertIn("# Паспорт", ps.passport_export(t2)["markdown"])

    def test_42_create_mode_validation(self):
        # mode вне MODE_ROLES — отказ; по умолчанию — mode-factory.
        with self.assertRaisesRegex(ValueError, "mode: допустимы"):
            ps.passport_create(new_task(), W, "Плохой режим", mode="nosuch")
        res = ps.passport_create(new_task(), W, "Без режима")
        self.assertEqual(res["mode"], ps.DEFAULT_MODE)
        self.assertEqual(ps.MODE_ROLES[ps.DEFAULT_MODE]["writers"],
                         (ps.WRITER,))

    def test_43_create_with_sections_fills_version1(self):
        # bulk-create: sections — ровно 8 строк контента по порядку;
        # версия 1 создаётся сразу с содержимым, SHA — по канону README:189.
        task = new_task()
        contents = [f"Раздел {n} из bulk" for n in range(1, 9)]
        res = ps.passport_create(task, W, "Паспорт bulk",
                                 sections=contents)
        self.assertEqual(res["version"], 1)
        got = ps.passport_get(task)
        self.assertEqual(got["version"], 1)
        self.assertEqual(got["status"], "draft")
        self.assertEqual(len(got["sections"]), 8)
        self.assertEqual([s["content"] for s in got["sections"]], contents)
        expect_sha = ps._sha_from_pairs(
            (n, ps.SECTION_TITLES[n - 1], contents[n - 1])
            for n in range(1, 9))
        self.assertEqual(got["sha256"], expect_sha)

    def test_44_create_without_sections_empty8(self):
        # без sections — прежнее поведение: версия 1, 8 пустых разделов.
        task = new_task()
        res = ps.passport_create(task, W, "Паспорт без sections")
        self.assertEqual(res["version"], 1)
        got = ps.passport_get(task)
        self.assertEqual(got["version"], 1)
        self.assertEqual(got["status"], "draft")
        self.assertEqual(len(got["sections"]), 8)
        self.assertTrue(all(s["content"] == "" for s in got["sections"]))
        self.assertEqual(got["sha256"], ps._sha_from_pairs(
            (n, t, "") for n, t in enumerate(ps.SECTION_TITLES, start=1)))

    def test_45_create_sections_wrong_count_refused(self):
        # 7 и 9 строк — отказ, паспорт НЕ создаётся (list/get).
        for bad in ([f"Секция {i}" for i in range(1, 8)],
                    [f"Секция {i}" for i in range(1, 10)]):
            task = new_task()
            with self.assertRaisesRegex(
                    ValueError, r"sections: ожидается массив из 8 строк"):
                ps.passport_create(task, W, "Плохой bulk", sections=bad)
            self.assertNotIn(
                task, [p["task"] for p in ps.passport_list()["passports"]])
            with self.assertRaisesRegex(
                    ValueError, "task: паспорт не найден"):
                ps.passport_get(task)

    def test_46_create_sections_empty_string_refused(self):
        # пустая и whitespace-only строка — отказ по индексу (1..8).
        for idx, empty in ((3, ""), (6, "   \t  ")):
            contents = [f"Секция {i}" for i in range(1, 9)]
            contents[idx - 1] = empty
            task = new_task()
            with self.assertRaisesRegex(
                    ValueError,
                    rf"sections\[{idx}\]: обязательное непустое поле"):
                ps.passport_create(task, W, "Пустая секция",
                                   sections=contents)
            self.assertNotIn(
                task, [p["task"] for p in ps.passport_list()["passports"]])

    def test_47_create_sections_length_limit(self):
        # лимит 6000 — по исходной строке ДО нормализации CRLF→LF.
        task = new_task()
        ok = ["x" * 6000] + [f"Секция {i}" for i in range(2, 9)]
        res = ps.passport_create(task, W, "Ровно 6000", sections=ok)
        self.assertEqual(res["version"], 1)
        got = ps.passport_get(task)
        self.assertEqual(got["sections"][0]["content"], "x" * 6000)

        over = ["y" * 6001] + [f"Секция {i}" for i in range(2, 9)]
        with self.assertRaisesRegex(
                ValueError, r"sections\[1\]: 6001 символов \(лимит 6000\)"):
            ps.passport_create(new_task(), W, "6001 символ", sections=over)

        # сырая длина 6001 (3000 пар CRLF), нормализованная 3001 —
        # лимит считается до нормализации.
        crlf = ["z" + "\r\n" * 3000] + [f"Секция {i}" for i in range(2, 9)]
        with self.assertRaisesRegex(
                ValueError, r"sections\[1\]: 6001 символов \(лимит 6000\)"):
            ps.passport_create(new_task(), W, "CRLF сверх лимита",
                               sections=crlf)

        # нормализация при записи: CRLF→LF и SHA по канону.
        t2 = new_task()
        crlf_ok = ["до\r\nпосле"] + [f"Секция {i}" for i in range(2, 9)]
        ps.passport_create(t2, W, "CRLF норм", sections=crlf_ok)
        got2 = ps.passport_get(t2)
        self.assertEqual(got2["sections"][0]["content"], "до\nпосле")
        self.assertEqual(got2["sha256"], ps._sha_from_pairs(
            (n, ps.SECTION_TITLES[n - 1],
             crlf_ok[n - 1].replace("\r\n", "\n")) for n in range(1, 9)))

    def test_48_create_sections_type_errors(self):
        # не массив и не-строки — одна ошибка формата, паспорт не создан.
        for bad in ("текст", [None] * 8):
            task = new_task()
            with self.assertRaisesRegex(
                    ValueError, r"sections: ожидается массив из 8 строк"):
                ps.passport_create(task, W, "Плохой тип", sections=bad)
            self.assertNotIn(
                task, [p["task"] for p in ps.passport_list()["passports"]])

    def test_49_create_sections_then_set_and_gate1(self):
        # после bulk-create set_section → version 2;
        # гейт 1 на версии 1 с заполненными разделами проходит.
        contents = [f"Раздел {n}" for n in range(1, 9)]
        task = new_task()
        ps.passport_create(task, W, "Bulk и правка", sections=contents)
        r = ps.passport_set_section(task, W, 2, "Правка после bulk")
        self.assertEqual(r["version"], 2)
        self.assertTrue(r["changed"])
        self.assertEqual(ps.passport_get(task)["version"], 2)

        t2 = new_task()
        ps.passport_create(t2, W, "Bulk и гейт", sections=contents)
        g = ps.passport_gate(t2, 1, "approved", "Цитата владельца", L)
        self.assertEqual(g["version"], 1)
        st = ps.passport_status(t2)
        self.assertEqual(st["status"], "gate1")
        self.assertEqual(st["version"], 1)

    def test_50_biteam_roles_stable(self):
        # Постоянные роли biteam: писатель — bitresearch, лид — biteamlead.
        # modeteamlead отклоняется и как писатель, и как лид (ValueError);
        # чужой агент (modecritic) — тоже отклоняется.
        t = new_task()
        with self.assertRaisesRegex(
                ValueError, r"режим biteam пишет только bitresearch$"):
            ps.passport_create(t, "modeteamlead", "Лид не писатель",
                               mode="biteam")

        ps.passport_create(t, "bitresearch", "Писатель biteam",
                           mode="biteam")
        w = ps.passport_set_section(t, "bitresearch", 1,
                                    "Правка bitresearch")
        self.assertTrue(w["changed"])
        fill_as(t, "bitresearch")
        with self.assertRaisesRegex(
                ValueError, r"режим biteam гейтит только biteamlead$"):
            ps.passport_gate(t, 1, "approved", "Г1", "modeteamlead")
        g = ps.passport_gate(t, 1, "approved", "Г1", "biteamlead")
        self.assertEqual(g["gate"], 1)

        t2 = new_task()
        with self.assertRaisesRegex(
                ValueError, r"режим biteam пишет только bitresearch$"):
            ps.passport_create(t2, "modecritic", "Чужое создание",
                               mode="biteam")
        ps.passport_create(t2, "bitresearch", "Свой писатель",
                           mode="biteam")
        fill_as(t2, "bitresearch")
        with self.assertRaisesRegex(
                ValueError, r"режим biteam гейтит только biteamlead$"):
            ps.passport_gate(t2, 1, "approved", "Ок", "modecritic")

    # ------------------------------------- passport_set_sections (bulk update)

    def test_51_set_sections_single_new_version(self):
        # 3 раздела одной версией: версия ровно +1, changed — их номера,
        # body_lines в ответе равен телу новой версии.
        task = new_task()
        ps.passport_create(task, W, "Пакетная правка")
        v1 = ps.passport_get(task)["sha256"]
        res = ps.passport_set_sections(task, W, [
            {"no": 2, "content": "Раздел 2 обновлён"},
            {"no": 4, "content": "Раздел 4 строка 1\nстрока 2"},
            {"no": 7, "content": "Раздел 7 обновлён"}])
        self.assertEqual(res["task"], task)
        self.assertEqual(res["version"], 2)
        self.assertEqual(res["changed"], [2, 4, 7])
        self.assertNotEqual(res["sha256"], v1)
        self.assertEqual(db_counts(task), (2, 16))
        got = ps.passport_get(task)
        self.assertEqual(got["version"], 2)
        self.assertEqual(got["sha256"], res["sha256"])
        self.assertEqual(
            [s["content"] for s in got["sections"]],
            ["", "Раздел 2 обновлён", "", "Раздел 4 строка 1\nстрока 2",
             "", "", "Раздел 7 обновлён", ""])
        self.assertEqual(res["body_lines"], body_from_sections(got["sections"]))
        self.assertEqual(res["body_lines"],
                         ps.passport_status(task)["body_lines"])

    def test_52_set_sections_lists_only_changed(self):
        # Переданы 3 раздела, из них 2 не меняются — changed только реально
        # изменённые, версия одна.
        task = new_task()
        ps.passport_create(task, W, "Частичная правка")
        ps.passport_set_sections(task, W, [
            {"no": 1, "content": "Текст 1"},
            {"no": 2, "content": "Текст 2"}])
        res = ps.passport_set_sections(task, W, [
            {"no": 1, "content": "Текст 1"},
            {"no": 2, "content": "Текст 2"},
            {"no": 5, "content": "Текст 5"}])
        self.assertEqual(res["version"], 3)
        self.assertEqual(res["changed"], [5])
        self.assertEqual(db_counts(task), (3, 24))
        self.assertEqual(
            ps.passport_get(task, sections=[5])["sections"][0]["content"],
            "Текст 5")

    def test_53_set_sections_normalizes_crlf(self):
        # CRLF→LF перед записью; повтор с LF — не изменение (changed=[]).
        task = new_task()
        ps.passport_create(task, W, "CRLF пакет")
        res = ps.passport_set_sections(task, W, [
            {"no": 3, "content": "А\r\nБ"},
            {"no": 6, "content": "В"}])
        self.assertEqual(res["changed"], [3, 6])
        got = ps.passport_get(task)
        self.assertEqual(got["sections"][2]["content"], "А\nБ")
        same = ps.passport_set_sections(task, W, [
            {"no": 3, "content": "А\nБ"},
            {"no": 6, "content": "В"}])
        self.assertEqual(same["version"], 2)
        self.assertEqual(same["changed"], [])
        self.assertEqual(db_counts(task), (2, 16))

    def test_54_set_sections_count_bounds_refused(self):
        # 1 и 9 объектов — отказ, версии и разделы не меняются.
        task = new_task()
        ps.passport_create(task, W, "Границы 2..8")
        before = db_counts(task)
        for bad in ([{"no": 1, "content": "Один"}],
                    [{"no": n, "content": f"Раздел {n}"}
                     for n in range(1, 10)]):
            with self.subTest(items=len(bad)):
                with self.assertRaisesRegex(
                        ValueError,
                        rf"sections: {len(bad)} элементов \(нужно 2\.\.8\)"):
                    ps.passport_set_sections(task, W, bad)
                self.assertEqual(db_counts(task), before)

    def test_55_set_sections_duplicate_no_refused(self):
        # Один номер дважды — отказ с указанием индекса элемента.
        task = new_task()
        ps.passport_create(task, W, "Дубль номера")
        before = db_counts(task)
        with self.assertRaisesRegex(
                ValueError, r"sections\[2\]\.no: номер 3 повторяется"):
            ps.passport_set_sections(task, W, [
                {"no": 3, "content": "Первый"},
                {"no": 3, "content": "Второй"}])
        self.assertEqual(db_counts(task), before)

    def test_56_set_sections_no_out_of_range_refused(self):
        # no = 0, 9, нечисло, None — отказ по каждому, БД не меняется.
        task = new_task()
        ps.passport_create(task, W, "Номера 1..8")
        before = db_counts(task)
        for bad_no in (0, 9, "abc", None):
            with self.subTest(no=bad_no):
                with self.assertRaisesRegex(
                        ValueError,
                        r"sections\[1\]\.no: допустимы номера 1\.\.8"):
                    ps.passport_set_sections(task, W, [
                        {"no": bad_no, "content": "Текст"},
                        {"no": 2, "content": "Текст 2"}])
                self.assertEqual(db_counts(task), before)

    def test_57_set_sections_content_errors(self):
        # пустой, пробельный, не строка, 6001 символ — отказ, версий нет.
        task = new_task()
        ps.passport_create(task, W, "Плохой content")
        before = db_counts(task)
        cases = ((("",), r"sections\[1\]\.content: обязательное непустое"),
                 (("   \t ",), r"обязательное непустое поле"),
                 ((None,), r"обязательное непустое поле"),
                 ((123,), r"обязательное непустое поле"),
                 (("х" * 6001,),
                  r"sections\[1\]\.content: 6001 символов \(лимит 6000\),"
                  r" сократи на 1"))
        for (content,), expected in cases:
            with self.subTest(content=repr(content)[:16]):
                with self.assertRaisesRegex(ValueError, expected):
                    ps.passport_set_sections(task, W, [
                        {"no": 1, "content": content},
                        {"no": 2, "content": "Нормальный"}])
                self.assertEqual(db_counts(task), before)

    def test_58_set_sections_note_limit_refused(self):
        # note >200 — отказ, версия не создаётся.
        task = new_task()
        ps.passport_create(task, W, "Лимит note")
        before = db_counts(task)
        with self.assertRaisesRegex(
                ValueError,
                r"note: 201 символов \(лимит 200\), сократи на 1"):
            ps.passport_set_sections(
                task, W, [{"no": 1, "content": "Текст"},
                          {"no": 2, "content": "Текст 2"}], note="н" * 201)
        self.assertEqual(db_counts(task), before)

    def test_59_set_sections_wrong_agent_refused(self):
        # Роль вне writers режима — отказ и для mode-factory, и для appteam.
        task = new_task()
        ps.passport_create(task, W, "Чужой писатель пакета")
        before = db_counts(task)
        sections = [{"no": 1, "content": "Текст"},
                    {"no": 2, "content": "Текст 2"}]
        for foreign in (V, L):
            with self.subTest(agent=foreign):
                with self.assertRaisesRegex(
                        ValueError,
                        r"режим mode-factory пишет только modewriter"):
                    ps.passport_set_sections(task, foreign, sections)
                self.assertEqual(db_counts(task), before)
        t2 = new_task()
        ps.passport_create(t2, "appdesigner", "Паспорт appteam",
                           mode="appteam")
        with self.assertRaisesRegex(
                ValueError, r"режим appteam пишет только appdesigner"):
            ps.passport_set_sections(t2, W, sections)
        own = ps.passport_set_sections(t2, "appdesigner", sections)
        self.assertEqual(own["version"], 2)
        self.assertEqual(own["changed"], [1, 2])

    def test_60_set_sections_unknown_task_refused(self):
        with self.assertRaisesRegex(ValueError, "task: паспорт не найден"):
            ps.passport_set_sections(
                "no-such-task", W, [{"no": 1, "content": "Текст"},
                                    {"no": 2, "content": "Текст 2"}])

    def test_61_set_sections_refusals_keep_db_unchanged(self):
        # Каждый вид отказа: версии и разделы в БД считаются напрямую.
        task = new_task()
        ps.passport_create(task, W, "Отказы без следов")
        before = db_counts(task)
        good = [{"no": 1, "content": "Текст"},
                {"no": 2, "content": "Текст 2"}]
        bad_calls = (
            [{"no": 1, "content": "Один"}],
            [{"no": n, "content": "х"} for n in range(1, 10)],
            [{"no": 2, "content": "а"}, {"no": 2, "content": "б"}],
            [{"no": 0, "content": "а"}, {"no": 2, "content": "б"}],
            [{"no": 1, "content": ""}, {"no": 2, "content": "б"}],
            [{"no": 1, "content": "х" * 6001}, {"no": 2, "content": "б"}],
            "не массив",
        )
        for idx, bad in enumerate(bad_calls):
            with self.subTest(case=idx):
                with self.assertRaises(ValueError):
                    ps.passport_set_sections(task, W, bad)
                self.assertEqual(db_counts(task), before)
        with self.assertRaises(ValueError):
            ps.passport_set_sections(task, W, good, note="н" * 201)
        self.assertEqual(db_counts(task), before)
        with self.assertRaises(ValueError):
            ps.passport_set_sections(task, V, good)
        self.assertEqual(db_counts(task), before)
        with self.assertRaises(ValueError):
            ps.passport_set_sections("no-such-task", W, good)
        self.assertEqual(db_counts(task), before)
        # контроль: корректный вызов после отказов пишет ровно одну версию
        ok = ps.passport_set_sections(task, W, good)
        self.assertEqual(ok["version"], 2)
        self.assertEqual(db_counts(task), (2, 16))

    def test_62_status_and_export_body_lines(self):
        # кейс 13994: body_lines/body_limit в status, body_lines в export.
        task = new_task()
        ps.passport_create(task, W, "Тело и лимит")
        ps.passport_set_sections(task, W, [
            {"no": 1, "content": "Строка 1\nСтрока 2"},
            {"no": 2, "content": "Строка 3"}])
        st = ps.passport_status(task)
        self.assertIsInstance(st["body_lines"], int)
        self.assertEqual(st["body_limit"], ps.MAX_GATE1_BODY_LINES)
        self.assertEqual(st["body_limit"], 120)
        got = ps.passport_get(task)
        self.assertEqual(st["body_lines"], body_from_sections(got["sections"]))
        exp = ps.passport_export(task)
        self.assertEqual(exp["body_lines"], st["body_lines"])
        self.assertEqual(exp["body_limit"], ps.MAX_GATE1_BODY_LINES)
        empty = new_task()
        ps.passport_create(empty, W, "Пустое тело")
        empty_status = ps.passport_status(empty)
        self.assertEqual(
            empty_status["body_lines"],
            body_from_sections(ps.passport_get(empty)["sections"]))

    # ---------------------------------- режим dash (mode-dashboards-20261115)

    def test_63_dash_created_by_modewriter(self):
        # dash: писатель modewriter, лид modeteamlead (паспорт задачи
        # mode-dashboards-20261115, §2). mode виден в create и в list.
        self.assertIn("dash", ps.MODE_ROLES)
        self.assertEqual(ps.MODE_ROLES["dash"]["writers"], ("modewriter",))
        self.assertEqual(ps.MODE_ROLES["dash"]["leads"], ("modeteamlead",))
        # PASSPORT_ROLES собирается из MODE_ROLES автоматически
        self.assertIn("modewriter", ps.PASSPORT_ROLES)
        self.assertEqual(ps.DEFAULT_MODE, "mode-factory")
        task = new_task()
        res = ps.passport_create(task, W, "Паспорт дашбордов", mode="dash")
        self.assertEqual(res["mode"], "dash")
        mine = [i for i in ps.passport_list()["passports"]
                if i["task"] == task]
        self.assertEqual(mine[0]["mode"], "dash")
        self.assertEqual(ps.passport_status(task)["status"], "draft")

    def test_64_dash_gate1_by_modeteamlead_only(self):
        # Гейт 1 паспорта dash проходит modeteamlead, modewriter — отказ.
        task = new_task()
        ps.passport_create(task, W, "Гейт dash", mode="dash")
        fill_as(task, W)
        with self.assertRaisesRegex(
                ValueError, r"режим dash гейтит только modeteamlead$"):
            ps.passport_gate(task, 1, "approved", "Ок", W)
        res = ps.passport_gate(task, 1, "approved", "Принято", L)
        self.assertEqual(res["gate"], 1)
        self.assertEqual(ps.passport_status(task)["status"], "gate1")
        self.assertEqual(ps.passport_status(task)["gates"][0]["agent"], L)

    def test_65_dash_foreign_writer_refused(self):
        # dashrecon — агент режима dash, но не писатель паспорта.
        task = new_task()
        with self.assertRaisesRegex(
                ValueError, r"режим dash пишет только modewriter$"):
            ps.passport_create(task, "dashrecon", "Чужое создание",
                               mode="dash")
        ps.passport_create(task, W, "Свой писатель", mode="dash")
        with self.assertRaisesRegex(
                ValueError, r"режим dash пишет только modewriter$"):
            ps.passport_set_section(task, "dashrecon", 1, "Чужая правка")

    def test_66_unknown_mode_lists_dash(self):
        # Неизвестный режим — отказ со списком допустимых, dash в нём.
        with self.assertRaises(ValueError) as ctx:
            ps.passport_create(new_task(), W, "Плохой режим", mode="nosuch")
        msg = str(ctx.exception)
        self.assertIn("mode: допустимы", msg)
        self.assertIn("dash", msg)
        self.assertNotIn("nosuch", msg)

    def test_67_gameteam_mode_roles(self):
        # gameteam («Игры на Android», паспорт mode-gameteam): писатель
        # modewriter, лид modeteamlead — по образцу dash и teamlead.
        self.assertIn("gameteam", ps.MODE_ROLES)
        self.assertEqual(ps.MODE_ROLES["gameteam"]["writers"], ("modewriter",))
        self.assertEqual(ps.MODE_ROLES["gameteam"]["leads"], ("modeteamlead",))
        self.assertIn("modewriter", ps.PASSPORT_ROLES)

    # ------------------------------------------- режим hr (hr-mode-20261204)

    def test_68_hr_mode_roles(self):
        # hr: ровно одна запись MODE_ROLES по образцу строки office.
        self.assertIn("hr", ps.MODE_ROLES)
        self.assertEqual(ps.MODE_ROLES["hr"]["writers"], ("modewriter",))
        self.assertEqual(ps.MODE_ROLES["hr"]["leads"], ("modeteamlead",))
        self.assertIn("modewriter", ps.PASSPORT_ROLES)
        self.assertIn("modeteamlead", ps.PASSPORT_ROLES)

    def test_69_hr_create_and_mode_read(self):
        # Новый паспорт mode="hr" создаётся, mode читается в get и list.
        task = new_task()
        res = ps.passport_create(task, W, "Паспорт HR", mode="hr")
        self.assertEqual(res["mode"], "hr")
        mine = [i for i in ps.passport_list()["passports"]
                if i["task"] == task]
        self.assertEqual(mine[0]["mode"], "hr")
        self.assertEqual(ps.passport_status(task)["status"], "draft")

    def test_70_hr_writer_roles(self):
        # modewriter пишет раздел hr-паспорта; modeteamlead — отказ.
        task = new_task()
        ps.passport_create(task, W, "Правки HR", mode="hr")
        own = ps.passport_set_section(task, W, 1, "Своя правка HR")
        self.assertTrue(own["changed"])
        with self.assertRaisesRegex(
                ValueError, r"режим hr пишет только modewriter$"):
            ps.passport_set_section(task, L, 1, "Чужая правка")
        with self.assertRaisesRegex(
                ValueError, r"режим hr пишет только modewriter$"):
            ps.passport_create(new_task(), L, "Чужое создание", mode="hr")

    def test_71_hr_unknown_mode_refused(self):
        # mode="zzz" отклоняется со списком допустимых, hr в нём.
        with self.assertRaises(ValueError) as ctx:
            ps.passport_create(new_task(), W, "Плохой режим", mode="zzz")
        msg = str(ctx.exception)
        self.assertIn("mode: допустимы", msg)
        self.assertIn("hr", msg)
        self.assertNotIn("zzz", msg)

    def test_72_hr_gate1_by_modeteamlead_only(self):
        # Гейт hr-паспорта проходит modeteamlead; чужой лид — отказ.
        task = new_task()
        ps.passport_create(task, W, "Гейт HR", mode="hr")
        fill_as(task, W)
        with self.assertRaisesRegex(
                ValueError, r"режим hr гейтит только modeteamlead$"):
            ps.passport_gate(task, 1, "approved", "Ок", "officelead")
        res = ps.passport_gate(task, 1, "approved", "Принято", L)
        self.assertEqual(res["gate"], 1)
        self.assertEqual(ps.passport_status(task)["status"], "gate1")
        self.assertEqual(ps.passport_status(task)["gates"][0]["agent"], L)


    # --------------------------------------- режим avito (avito-mode-20261204)

    def test_73_avito_mode_roles(self):
        # avito: ровно одна запись MODE_ROLES по образцу строки teamlead.
        self.assertIn("avito", ps.MODE_ROLES)
        self.assertEqual(ps.MODE_ROLES["avito"]["writers"], ("modewriter",))
        self.assertEqual(ps.MODE_ROLES["avito"]["leads"], ("modeteamlead",))
        self.assertIn("modewriter", ps.PASSPORT_ROLES)
        self.assertIn("modeteamlead", ps.PASSPORT_ROLES)

    def test_74_avito_mode_accepted(self):
        # Проверка mode принимает «avito»: create, чтение в list, статус.
        task = new_task()
        res = ps.passport_create(task, W, "Паспорт Avito", mode="avito")
        self.assertEqual(res["mode"], "avito")
        mine = [i for i in ps.passport_list()["passports"]
                if i["task"] == task]
        self.assertEqual(mine[0]["mode"], "avito")
        self.assertEqual(ps.passport_status(task)["status"], "draft")

    def test_75_avito_unknown_mode_refused(self):
        # Неизвестный режим отклоняется со списком допустимых, avito в нём.
        with self.assertRaises(ValueError) as ctx:
            ps.passport_create(new_task(), W, "Плохой режим", mode="zzz")
        msg = str(ctx.exception)
        self.assertIn("mode: допустимы", msg)
        self.assertIn("avito", msg)
        self.assertNotIn("zzz", msg)

    def test_76_prior_17_modes_intact(self):
        # Прежние 17 режимов на месте, включая dash, gameteam, hr.
        prior = ("mode-factory", "appteam", "siteteam", "tenders", "hunt",
                 "biteam", "free", "hy4", "gitshow", "appteam2", "office",
                 "hr", "dash", "gameteam", "documents", "teamlead", "legal")
        for mode in prior:
            self.assertIn(mode, ps.MODE_ROLES)
        self.assertEqual(len(ps.MODE_ROLES), len(prior) + 1)
        self.assertEqual(ps.DEFAULT_MODE, "mode-factory")

    def test_77_avito_journal_roles(self):
        # journal_roles.json: 8 avito-ролей в своих массивах.
        roles = json.loads(
            (Path(__file__).parent / "journal_roles.json")
            .read_text(encoding="utf-8"))
        self.assertIn("avitoverifier", roles["verdict"])
        self.assertIn("avitoresearch", roles["finding"])
        self.assertIn("avitolead", roles["decision"])
        workers = ("avitocopy", "avitoprice", "avitostats",
                   "avitocompliance", "avitopublisher")
        for agent in workers:
            self.assertIn(agent, roles["fix"])
            self.assertIn(agent, roles["done"])
            self.assertIn(agent, roles["state"])
        for agent in ("avitolead", "avitoresearch", "avitoverifier", *workers):
            self.assertIn(agent, roles["state"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
