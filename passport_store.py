"""passport_store — сервер паспортов задач как модуль journal-mcp.

Паспорт живёт в отдельной SQLite-базе (env PASSPORT_DB или
~/.journal-mcp/passport.db): 8 фиксированных
разделов, неизменяемые версии с SHA256, гейты 1/2 с дословной цитатой
владельца. Паттерны повторяют server.py: WAL, busy_timeout 5000, до 2
повторов на SQLITE_BUSY, ошибки ValueError("<поле>: <причина>").

Подключение (в server.py):
    import passport_store
    passport_store.register(mcp)

Соединение ленивое: импорт модуля ничего не пишет на диск, схема
применяется при первом вызове инструмента (тесты задают PASSPORT_DB и
PASSPORT_TASKS_ROOT до импорта).

Статус версии (D8, паспорт задачи §5): approved gate 2 на текущей версии
→ gate2; последний гейт текущей версии rejected → rejected («rejected
закрывает версию» — rejected доминирует над approved gate 1 на той же
версии); approved gate 1 на текущей версии → gate1; иначе draft. Любая
правка создаёт новую версию со статусом draft — гейт не переносится.

SHA256 версии: каноническая сериализация каждого раздела
f"{no}\\t{title}\\n{content}" (content нормализован CRLF→LF), разделитель
"\\n\\x1e\\n", UTF-8.

Доверие (D9): agent декларируется вызывающим, сервер проверяет только
членство в роли режима паспорта (карта MODE_ROLES: запись — писатель
режима, гейты — лид режима; паспорт без поля mode ведёт mode-factory);
чтение без параметра agent — локальный stdio-сервер, доступно любому
агенту.
"""

from __future__ import annotations
import difflib
import hashlib
import os
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

DEFAULT_DB = str(Path.home() / ".journal-mcp" / "passport.db")
DB_PATH = Path(os.environ.get("PASSPORT_DB") or DEFAULT_DB)
DEFAULT_TASKS_ROOT = str(Path.home() / ".journal-mcp" / "tasks")
TASKS_ROOT = Path(os.environ.get("PASSPORT_TASKS_ROOT") or DEFAULT_TASKS_ROOT)

# Восемь фиксированных заголовков (R-1250): passport_create заводит все 8,
# set_section заголовок не меняет.
SECTION_TITLES = (
    "Зачем и границы",
    "Агенты и права",
    "Пары делающий → проверяющий",
    "Маршрут и гейты",
    "Артефакты и папка задачи",
    "Проверки и критерии приёмки",
    "Риски, дыры и вопросы владельцу",
    "Решения владельца",
)

MODE_AGENTS = ("modeteamlead", "moderesearcher", "modecritic",
               "modewriter", "modeverifier")
WRITER = "modewriter"
LEAD = "modeteamlead"

# Карта привязки ролей паспортного контура к режимам (паспорт §2).
# Для каждого режима: писатель (passport_create, passport_set_section,
# passport_set_sections) и лид(ы) (passport_gate). Чтение без проверки
# роли доступно любому агенту; снимок-файл паспорта отменён — экспорт
# только в чат.
MODE_ROLES: dict[str, dict[str, tuple]] = {
    "mode-factory": {"writers": ("modewriter",),
                     "leads": ("modeteamlead",)},
    "appteam": {"writers": ("appdesigner",), "leads": ("appteamlead",)},
    "siteteam": {"writers": ("sitedesigner",), "leads": ("siteteamlead",)},
    "tenders": {"writers": ("tenderwriter",),
                "leads": ("tenderlead", "tenderbid")},
    "hunt": {"writers": ("hunter",), "leads": ("huntlead",)},
    "biteam": {"writers": ("bitresearch",), "leads": ("biteamlead",)},
    "free": {"writers": ("freedeveloper",), "leads": ("freeteamlead",)},
    "hy4": {"writers": ("mimodeveloper",), "leads": ("hy4teamlead",)},
    "gitshow": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "appteam2": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "office": {"writers": ("modewriter",), "leads": ("officelead",)},
    "hr": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "dash": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "gameteam": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "documents": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "teamlead": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "legal": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
    "avito": {"writers": ("modewriter",), "leads": ("modeteamlead",)},
}
DEFAULT_MODE = "mode-factory"
# Все роли паспортного контура (писатели и лиды всех режимов) —
# единый якорь для проверки allowed в _check_agent.
PASSPORT_ROLES = tuple(sorted(
    {a for r in MODE_ROLES.values()
     for a in (*r["writers"], *r["leads"])}))

# Миграция существующих паспортов: mode по карте (только mode IS NULL).
_MODE_MIGRATION = {
    "appteam-design-libraries": "appteam",
    "mode-biteam-20261026": "biteam",
    "mode-tender-history-20261031": "tenders",
}
SCHEMA_VERSION = "2"

STATUSES = ("draft", "gate1", "gate2", "rejected")
DECISIONS = ("approved", "rejected")
SHA_DELIM = "\n\x1e\n"
TASK_RE = re.compile(r"^[A-Za-z0-9._-]+$")

MAX_TASK = 120
MAX_TITLE = 200
MAX_CONTENT = 6000
MAX_NOTE = 200
MAX_QUOTE = 2000
MAX_SOURCE = 300
MAX_GATE1_BODY_LINES = 120  # база подсчёта — только тело 8 разделов (R-1249)
MAX_RETRIES = 2  # до 2 повторов на SQLITE_BUSY

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS passports (
    task TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_ts TEXT NOT NULL,
    updated_ts TEXT NOT NULL,
    mode TEXT
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    version INTEGER NOT NULL,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    note TEXT,
    UNIQUE (task, version)
);
CREATE TABLE IF NOT EXISTS sections (
    version_id INTEGER NOT NULL,
    no INTEGER NOT NULL,
    title TEXT NOT NULL,
    content TEXT NOT NULL,
    PRIMARY KEY (version_id, no)
);
CREATE TABLE IF NOT EXISTS gates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    version INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    gate INTEGER NOT NULL,
    decision TEXT NOT NULL,
    quote TEXT NOT NULL,
    source TEXT,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL
);
"""

_initialized = False


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _run_sql(fn):
    """Выполнить fn(conn) внутри транзакции; до MAX_RETRIES повторов на SQLITE_BUSY."""
    attempt = 0
    while True:
        _ensure_db()
        conn = _connect()
        try:
            with conn:
                result = fn(conn)
            return result
        except sqlite3.OperationalError as exc:
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < MAX_RETRIES:
                attempt += 1
                time.sleep(0.05 * attempt)
                continue
            raise
        finally:
            conn.close()


def _ensure_db() -> None:
    """Ленивая инициализация схемы при первом обращении.

    Миграция 1→2 (schema_version 1, 31.10.2026): колонка passports.mode
    (ADD COLUMN, если её нет) + заполнение mode по _MODE_MIGRATION
    для строк с mode IS NULL (идемпотентно — повтор не находит строк).
    """
    global _initialized
    if _initialized:
        return
    conn = _connect()
    try:
        conn.executescript(SCHEMA)
        cols = {row["name"] for row in
                conn.execute("PRAGMA table_info(passports)")}
        if "mode" not in cols:
            conn.execute("ALTER TABLE passports ADD COLUMN mode TEXT")
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO meta (key, value)"
                f" VALUES ('schema_version', '{SCHEMA_VERSION}')")
        elif row["value"] != SCHEMA_VERSION:
            if row["value"] != "1":
                raise ValueError(
                    f"schema_version: ожидается {SCHEMA_VERSION},"
                    f" в базе {row['value']}")
            conn.execute(
                "UPDATE meta SET value = ? WHERE key = 'schema_version'",
                (SCHEMA_VERSION,))
        for prow in conn.execute(
                "SELECT task FROM passports WHERE mode IS NULL").fetchall():
            mode = _MODE_MIGRATION.get(prow["task"], DEFAULT_MODE)
            conn.execute(
                "UPDATE passports SET mode = ? WHERE task = ? AND mode IS NULL",
                (mode, prow["task"]))
        conn.commit()
        _initialized = True
    finally:
        conn.close()


# ---------------------------------------------------------------- validation

def _require(name: str, value) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}: обязательное непустое поле")


def _len(name: str, value, max_len: int) -> None:
    if value is not None and len(value) > max_len:
        raise ValueError(
            f"{name}: {len(value)} символов (лимит {max_len}),"
            f" сократи на {len(value) - max_len}")


def _collect(errors: list, fn, *args) -> None:
    """Ловит ValueError от fn(*args) и кладёт текст ошибки в errors."""
    try:
        fn(*args)
    except ValueError as exc:
        errors.append(str(exc))


def _raise_collected(tool: str, errors: list) -> None:
    """Поднять одну ошибку со всеми текстами.

    Одна ошибка — просто её текст (без счётчика); несколько —
    "<tool>: N ошибок — <err1>; <err2>" в порядке проверок.
    """
    if not errors:
        return
    if len(errors) == 1:
        raise ValueError(errors[0])
    raise ValueError(f"{tool}: {len(errors)} ошибок — " + "; ".join(errors))


def _check_task(task) -> None:
    _require("task", task)
    _len("task", task, MAX_TASK)
    if not TASK_RE.match(task):
        raise ValueError(
            "task: допустимы латиница, цифры, точка, дефис, подчёркивание")


def _check_agent(agent: str, allowed, what: str) -> None:
    """allowed — подмножество PASSPORT_ROLES (все роли паспортного контура).

    what — фраза-объяснение: «режим <X> пишет» / «режим <X> гейтит»;
    отказ — "agent: <what> только <роли>". Режим-зависимые вызовы
    передают writer/lead-список своего режима из MODE_ROLES.
    """
    if not set(allowed) <= set(PASSPORT_ROLES):
        raise ValueError(
            f"agent: роль вне PASSPORT_ROLES в allowed: {', '.join(allowed)}")
    if not isinstance(agent, str) or agent not in allowed:
        raise ValueError(f"agent: {what} только {', '.join(allowed)}")


def _check_section_no(section) -> int:
    if isinstance(section, str) and section in ("1", "2", "3", "4",
                                                "5", "6", "7", "8"):
        return int(section)
    if isinstance(section, int) and not isinstance(section, bool) \
            and 1 <= section <= 8:
        return section
    raise ValueError("section: допустимы номера 1..8")


def _check_version_arg(name: str, value) -> int:
    if isinstance(value, str) and value.isdigit():
        value = int(value)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise ValueError(f"{name}: целое от 1")
    return value


_SECTIONS_ERR = ("sections: передай массив номеров 1..8,"
                 " например [5] или [2,5]")

_SECTION_PAIRS_ERR = ("sections: ожидается массив 2..8 объектов"
                      " {no: 1..8, content: строка}")


def _parse_sections_arg(sections) -> list[int]:
    """Терпимый разбор sections: массив номеров 1..8, int, строка.

    Принимает list/tuple номеров, одиночный int и строку вида "5",
    "2,5", "2 5"; каждый номер проверяется через _check_section_no.
    Пустой или неверный ввод — ValueError с примером формата.
    """
    if isinstance(sections, str):
        candidates = [p for p in re.split(r"[,\s]+", sections.strip()) if p]
    elif isinstance(sections, (list, tuple)):
        candidates = list(sections)
    elif isinstance(sections, int) and not isinstance(sections, bool):
        candidates = [sections]
    else:
        raise ValueError(_SECTIONS_ERR)
    if not candidates:
        raise ValueError(_SECTIONS_ERR)
    try:
        return sorted({_check_section_no(s) for s in candidates})
    except ValueError as exc:
        raise ValueError(_SECTIONS_ERR) from exc


def _parse_section_pairs(sections) -> list:
    """Разбор sections для passport_set_sections: [(no, content), …].

    Ожидается массив 2..8 объектов {no: 1..8, content: строка}; номера
    уникальны, контент непустой и ≤6000 по исходной строке (до
    нормализации CRLF→LF). Ошибки собираются и поднимаются одной.
    """
    if not isinstance(sections, (list, tuple)):
        raise ValueError(_SECTION_PAIRS_ERR)
    if not 2 <= len(sections) <= 8:
        raise ValueError(
            f"sections: {len(sections)} элементов (нужно 2..8)")
    errors: list = []
    pairs: dict = {}
    for i, item in enumerate(sections, start=1):
        if not isinstance(item, dict):
            errors.append(f"sections[{i}]: ожидается объект {{no, content}}")
            continue
        try:
            no = _check_section_no(item.get("no"))
        except ValueError:
            errors.append(f"sections[{i}].no: допустимы номера 1..8")
            continue
        if no in pairs:
            errors.append(f"sections[{i}].no: номер {no} повторяется")
            continue
        content = item.get("content")
        try:
            _require(f"sections[{i}].content", content)
            _len(f"sections[{i}].content", content, MAX_CONTENT)
        except ValueError as exc:
            errors.append(str(exc))
            continue
        pairs[no] = content
    _raise_collected("passport_set_sections", errors)
    return sorted(pairs.items())


# ------------------------------------------------------------------- хэш/дифф

def _sha_from_pairs(pairs) -> str:
    """SHA256 канонической сериализации разделов (R-1262).

    content нормализуется CRLF→LF в момент хэша — источник истины
    канона, а не только нормализация при записи.
    """
    body = SHA_DELIM.join(
        f"{no}\t{title}\n{content.replace(chr(13) + chr(10), chr(10))}"
        for no, title, content in pairs)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _diff_lines(old: str, new: str) -> tuple[list, list]:
    """add — строки, появившиеся в new; del — строки, исчезнувшие из old."""
    old_lines = old.splitlines()
    new_lines = new.splitlines()
    add: list = []
    rem: list = []
    sm = difflib.SequenceMatcher(None, old_lines, new_lines)
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag in ("replace", "delete"):
            rem.extend(old_lines[i1:i2])
        if tag in ("replace", "insert"):
            add.extend(new_lines[j1:j2])
    return add, rem


# ------------------------------------------------------------------ загрузка

def _latest_version_row(conn, task):
    return conn.execute(
        "SELECT id, version, sha256 FROM versions WHERE task = ?"
        " ORDER BY version DESC LIMIT 1", (task,)).fetchone()


def _version_row(conn, task, version):
    return conn.execute(
        "SELECT id, version, sha256 FROM versions WHERE task = ?"
        " AND version = ?", (task, version)).fetchone()


def _load_sections(conn, version_id) -> list:
    rows = conn.execute(
        "SELECT no, title, content FROM sections WHERE version_id = ?"
        " ORDER BY no", (version_id,)).fetchall()
    return [dict(row) for row in rows]


def _status(conn, task, cur_version: int) -> str:
    """gate2 → rejected → gate1 → draft (см. докстринг модуля)."""
    rows = conn.execute(
        "SELECT gate, decision FROM gates WHERE task = ? AND version = ?"
        " ORDER BY id", (task, cur_version)).fetchall()
    decisions = [(row["gate"], row["decision"]) for row in rows]
    if any(g == 2 and d == "approved" for g, d in decisions):
        return "gate2"
    if decisions and decisions[-1][1] == "rejected":
        return "rejected"
    if any(g == 1 and d == "approved" for g, d in decisions):
        return "gate1"
    return "draft"


def _body_lines(sections: list) -> int:
    body = "\n\n".join(f"## {s['no']}. {s['title']}\n{s['content']}"
                       for s in sections)
    return len(body.splitlines())


def _require_passport(conn, task):
    row = conn.execute(
        "SELECT task, title, mode FROM passports WHERE task = ?",
        (task,)).fetchone()
    if row is None:
        raise ValueError("task: паспорт не найден")
    return row


def _passport_mode(row) -> str:
    """Режим паспорта; NULL (до миграции) — mode-factory."""
    return row["mode"] or DEFAULT_MODE


def _check_writer(agent: str, mode: str) -> None:
    """agent — писатель режима mode, иначе 'agent: режим X пишет только …'."""
    _check_agent(agent, MODE_ROLES[mode]["writers"], f"режим {mode} пишет")


def _check_lead(agent: str, mode: str) -> None:
    """agent — лид режима mode, иначе 'agent: режим X гейтит только …'."""
    _check_agent(agent, MODE_ROLES[mode]["leads"], f"режим {mode} гейтит")


# ------------------------------------------------------------- инструменты

def passport_create(task: str, agent: str, title: str,
                    mode: str | None = None,
                    sections: list[str] | None = None) -> dict:
    """Создать паспорт: версия 1; sections — 8 строк контента или пустые.

    mode ∈ MODE_ROLES (нет mode → "mode-factory"); записывает только
    писатель режима. sections (нет.) — массив ровно из 8 строк: контент
    разделов 1..8 по порядку; каждая непустая, длина ≤6000 по исходной
    строке до нормализации CRLF→LF, нормализация — перед записью и SHA
    (как в passport_set_section). Без sections — прежнее поведение:
    версия 1 с 8 пустыми разделами. Повторное создание — ошибка task.
    title <=200. Возвращает {task, title, mode, version, created_ts}.
    """
    errors: list = []
    _collect(errors, _len, "task", task, MAX_TASK)
    _collect(errors, _len, "title", title, MAX_TITLE)
    _raise_collected("passport_create", errors)
    _check_task(task)
    _require("title", title)
    _len("title", title, MAX_TITLE)
    if mode is None:
        mode = DEFAULT_MODE
    if mode not in MODE_ROLES:
        raise ValueError(
            f"mode: допустимы {', '.join(MODE_ROLES)}")
    _check_writer(agent, mode)
    if sections is not None:
        if not isinstance(sections, list) or len(sections) != 8:
            raise ValueError("sections: ожидается массив из 8 строк")
        for i, sec in enumerate(sections, start=1):
            if not isinstance(sec, str):
                raise ValueError("sections: ожидается массив из 8 строк")
            _require(f"sections[{i}]", sec)
            _len(f"sections[{i}]", sec, MAX_CONTENT)
    ts = _now()
    contents = ([""] * 8 if sections is None
                else [s.replace("\r\n", "\n") for s in sections])
    sha = _sha_from_pairs(
        (no, sec_title, contents[no - 1])
        for no, sec_title in enumerate(SECTION_TITLES, start=1))

    def op(conn):
        if conn.execute("SELECT 1 FROM passports WHERE task = ?",
                        (task,)).fetchone():
            raise ValueError("task: паспорт уже существует")
        conn.execute(
            "INSERT INTO passports (task, title, mode, created_ts,"
            " updated_ts) VALUES (?, ?, ?, ?, ?)",
            (task, title, mode, ts, ts))
        cur = conn.execute(
            "INSERT INTO versions (task, version, ts, agent, sha256, note)"
            " VALUES (?, ?, ?, ?, ?, NULL)", (task, 1, ts, agent, sha))
        version_id = cur.lastrowid
        for no, sec_title in enumerate(SECTION_TITLES, start=1):
            conn.execute(
                "INSERT INTO sections (version_id, no, title, content)"
                " VALUES (?, ?, ?, ?)",
                (version_id, no, sec_title, contents[no - 1]))
        return None

    try:
        _run_sql(op)
    except sqlite3.IntegrityError as exc:
        raise ValueError("task: паспорт уже существует") from exc
    return {"task": task, "title": title, "mode": mode, "version": 1,
            "created_ts": ts}


def passport_set_section(task: str, agent: str, section: int, content: str,
                         note: str | None = None) -> dict:
    """Правка секции: copy-on-write новую версию max+1 (D4).

    Пишет только писатель режима паспорта (mode-factory, если mode NULL);
    section 1..8; content непустой ≤6000, CRLF→LF; заголовок не меняется.
    Неизменный контент — changed=false без новой версии.
    Возвращает {version, changed, sha256, body_lines}.
    """
    _check_task(task)
    no = _check_section_no(section)
    _require("content", content)
    errors: list = []
    _collect(errors, _len, "content", content, MAX_CONTENT)
    _collect(errors, _len, "note", note, MAX_NOTE)
    _raise_collected("passport_set_section", errors)
    norm = content.replace("\r\n", "\n")
    ts = _now()

    def op(conn):
        prow = _require_passport(conn, task)
        _check_writer(agent, _passport_mode(prow))
        row = _latest_version_row(conn, task)
        cur_ver = row["version"]
        secs = _load_sections(conn, row["id"])
        if not secs:
            raise ValueError("task: у паспорта нет секций")
        contents = {s["no"]: s["content"] for s in secs}
        titles = {s["no"]: s["title"] for s in secs}
        if contents.get(no) == norm:
            return {"version": cur_ver, "changed": False,
                    "sha256": row["sha256"], "body_lines": _body_lines(secs)}
        contents[no] = norm
        new_ver = cur_ver + 1
        sha = _sha_from_pairs((n, titles[n], contents[n])
                              for n in range(1, 9))
        cur = conn.execute(
            "INSERT INTO versions (task, version, ts, agent, sha256, note)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (task, new_ver, ts, agent, sha, note))
        version_id = cur.lastrowid
        for n in range(1, 9):
            conn.execute(
                "INSERT INTO sections (version_id, no, title, content)"
                " VALUES (?, ?, ?, ?)",
                (version_id, n, titles[n], contents[n]))
        conn.execute("UPDATE passports SET updated_ts = ? WHERE task = ?",
                     (ts, task))
        new_secs = [{"no": n, "title": titles[n], "content": contents[n]}
                    for n in range(1, 9)]
        return {"version": new_ver, "changed": True, "sha256": sha,
                "body_lines": _body_lines(new_secs)}

    try:
        return _run_sql(op)
    except sqlite3.IntegrityError as exc:
        raise ValueError(
            "version: конфликт версий при одновременной правке —"
            " повторите вызов") from exc


def passport_set_sections(task: str, agent: str, sections: list,
                          note: str | None = None) -> dict:
    """Правка нескольких секций одной новой версией (copy-on-write, D4).

    sections — массив 2..8 объектов {no: 1..8, content: строка}; номера
    уникальны, content непустой ≤6000 по исходной строке, нормализация
    CRLF→LF — перед записью и SHA. Пишет только писатель режима паспорта
    (mode-factory, если mode NULL). Все изменения идут одной версией
    cur+1; при любой ошибке версия не создаётся (транзакция откатывается).
    Если ни один раздел не изменился — новая версия не создаётся.
    Возвращает {task, version, sha256, body_lines, changed: [no…]}.
    """
    _check_task(task)
    pairs = _parse_section_pairs(sections)
    errors: list = []
    _collect(errors, _len, "note", note, MAX_NOTE)
    _raise_collected("passport_set_sections", errors)
    new_contents = {no: norm.replace("\r\n", "\n")
                    for no, norm in pairs}
    ts = _now()

    def op(conn):
        prow = _require_passport(conn, task)
        _check_writer(agent, _passport_mode(prow))
        row = _latest_version_row(conn, task)
        cur_ver = row["version"]
        secs = _load_sections(conn, row["id"])
        if not secs:
            raise ValueError("task: у паспорта нет секций")
        contents = {s["no"]: s["content"] for s in secs}
        titles = {s["no"]: s["title"] for s in secs}
        changed = sorted(no for no, text in new_contents.items()
                         if contents.get(no) != text)
        if not changed:
            return {"task": task, "version": cur_ver,
                    "sha256": row["sha256"],
                    "body_lines": _body_lines(secs), "changed": []}
        for no in changed:
            contents[no] = new_contents[no]
        new_ver = cur_ver + 1
        sha = _sha_from_pairs((n, titles[n], contents[n])
                              for n in range(1, 9))
        cur = conn.execute(
            "INSERT INTO versions (task, version, ts, agent, sha256, note)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (task, new_ver, ts, agent, sha, note))
        version_id = cur.lastrowid
        for n in range(1, 9):
            conn.execute(
                "INSERT INTO sections (version_id, no, title, content)"
                " VALUES (?, ?, ?, ?)",
                (version_id, n, titles[n], contents[n]))
        conn.execute("UPDATE passports SET updated_ts = ? WHERE task = ?",
                     (ts, task))
        new_secs = [{"no": n, "title": titles[n], "content": contents[n]}
                    for n in range(1, 9)]
        return {"task": task, "version": new_ver, "sha256": sha,
                "body_lines": _body_lines(new_secs), "changed": changed}

    try:
        return _run_sql(op)
    except sqlite3.IntegrityError as exc:
        raise ValueError(
            "version: конфликт версий при одновременной правке —"
            " повторите вызов") from exc


def passport_get(task: str, sections: list[int] | None = None,
                 version: int | None = None) -> dict:
    """Чтение паспорта: {task, title, version, sha256, status, sections}.

    sections — массив номеров разделов 1..8, например [2,5]; нет — все 8.
    version нет = текущая.
    """
    _check_task(task)
    if sections is not None:
        wanted = _parse_sections_arg(sections)
    else:
        wanted = None
    ver = None if version is None else _check_version_arg("version", version)

    def op(conn):
        prow = _require_passport(conn, task)
        if ver is None:
            vrow = _latest_version_row(conn, task)
        else:
            vrow = _version_row(conn, task, ver)
            if vrow is None:
                raise ValueError("version: версия не найдена")
        secs = _load_sections(conn, vrow["id"])
        if wanted is not None:
            by_no = {s["no"]: s for s in secs}
            secs = [by_no[n] for n in wanted]
        return {"task": task, "title": prow["title"],
                "version": vrow["version"], "sha256": vrow["sha256"],
                "status": _status(conn, task, vrow["version"]),
                "sections": secs}

    return _run_sql(op)


def passport_status(task: str) -> dict:
    """Статус текущей версии и записи гейтов.

    Возвращает {status, version, sha256, body_lines, body_limit,
    gates: [{gate, decision, version, sha256, quote, source, ts, agent}]}.
    body_lines — строк тела текущей версии по тому же счёту, что у gate 1
    (база лимита — только тело 8 разделов), body_limit — этот лимит.
    """
    _check_task(task)

    def op(conn):
        _require_passport(conn, task)
        vrow = _latest_version_row(conn, task)
        secs = _load_sections(conn, vrow["id"])
        gates = [dict(row) for row in conn.execute(
            "SELECT gate, decision, version, sha256, quote, source, ts, agent"
            " FROM gates WHERE task = ? ORDER BY id", (task,)).fetchall()]
        return {"status": _status(conn, task, vrow["version"]),
                "version": vrow["version"], "sha256": vrow["sha256"],
                "body_lines": _body_lines(secs),
                "body_limit": MAX_GATE1_BODY_LINES,
                "gates": gates}

    return _run_sql(op)


def passport_diff(task: str, from_version: int,
                  to_version: int | None = None) -> dict:
    """Дифф двух версий: {from, to, from_sha, to_sha, changed, unchanged}.

    changed — [{no, title, add, del}]: add/del — списки строк, появившихся
    и исчезнувших; unchanged — [no] нетронутых секций.
    """
    _check_task(task)
    from_v = _check_version_arg("from_version", from_version)
    to_v = None if to_version is None else _check_version_arg(
        "to_version", to_version)

    def op(conn):
        _require_passport(conn, task)
        v1 = _version_row(conn, task, from_v)
        if v1 is None:
            raise ValueError("from_version: версия не найдена")
        v2 = _latest_version_row(conn, task) if to_v is None \
            else _version_row(conn, task, to_v)
        if v2 is None:
            raise ValueError("to_version: версия не найдена")
        s1 = {s["no"]: s for s in _load_sections(conn, v1["id"])}
        s2 = {s["no"]: s for s in _load_sections(conn, v2["id"])}
        changed = []
        unchanged = []
        for n in range(1, 9):
            old = s1.get(n, {"content": ""})["content"]
            new = s2.get(n, {"content": ""})["content"]
            if old == new:
                unchanged.append(n)
                continue
            add, rem = _diff_lines(old, new)
            changed.append({"no": n,
                            "title": SECTION_TITLES[n - 1],
                            "add": add, "del": rem})
        return {"from": v1["version"], "to": v2["version"],
                "from_sha": v1["sha256"], "to_sha": v2["sha256"],
                "changed": changed, "unchanged": unchanged}

    return _run_sql(op)


def passport_gate(task: str, gate: int, decision: Literal["approved",
                                                          "rejected"],
                  quote: str, agent: str,
                  source: str | None = None) -> dict:
    """Гейт владельца на текущей версии: только лид режима паспорта
    (mode-factory, если mode NULL).

    gate 1|2; decision approved|rejected; quote непустой <=2000 (дословная
    цитата владельца), source <=300. Gate 1 — все 8 секций непусты и тело
    <=120 строк; gate 2 — approved gate 1 на текущей версии; rejected
    закрывает версию — повторный гейт по ней отказывает.
    Возвращает {gate, decision, version, sha256, ts}.
    """
    _check_task(task)
    if isinstance(gate, str) and gate in ("1", "2"):
        gate_n = int(gate)
    elif isinstance(gate, int) and not isinstance(gate, bool) and gate in (1, 2):
        gate_n = gate
    else:
        raise ValueError("gate: допустимы 1, 2")
    if decision not in DECISIONS:
        raise ValueError("decision: допустимы approved, rejected")
    _require("quote", quote)
    errors: list = []
    _collect(errors, _len, "quote", quote, MAX_QUOTE)
    _collect(errors, _len, "source", source, MAX_SOURCE)
    _raise_collected("passport_gate", errors)
    ts = _now()

    def op(conn):
        prow = _require_passport(conn, task)
        _check_lead(agent, _passport_mode(prow))
        vrow = _latest_version_row(conn, task)
        prior = [row["decision"] for row in conn.execute(
            "SELECT decision FROM gates WHERE task = ? AND version = ?"
            " ORDER BY id", (task, vrow["version"])).fetchall()]
        if prior and prior[-1] == "rejected":
            raise ValueError(
                "gate: версия закрыта решением rejected —"
                " требуется новая версия")
        if gate_n == 1:
            secs = _load_sections(conn, vrow["id"])
            empty = [str(s["no"]) for s in secs if not s["content"].strip()]
            if empty:
                raise ValueError(
                    "gate: gate 1 требует непустых секций; пустые:"
                    f" {', '.join(empty)}")
            lines = _body_lines(secs)
            if lines > MAX_GATE1_BODY_LINES:
                raise ValueError(
                    f"gate: тело паспорта {lines} строк"
                    f" (лимит {MAX_GATE1_BODY_LINES})")
        if gate_n == 2:
            ok = conn.execute(
                "SELECT 1 FROM gates WHERE task = ? AND version = ?"
                " AND gate = 1 AND decision = 'approved'",
                (task, vrow["version"])).fetchone()
            if ok is None:
                raise ValueError(
                    "gate: gate 2 требует approved gate 1 на текущей версии")
        conn.execute(
            "INSERT INTO gates (task, version, sha256, gate, decision,"
            " quote, source, ts, agent) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (task, vrow["version"], vrow["sha256"], gate_n, decision,
             quote, source, ts, agent))
        return {"gate": gate_n, "decision": decision,
                "version": vrow["version"], "sha256": vrow["sha256"],
                "ts": ts}

    return _run_sql(op)


def passport_list(status: str | None = None) -> dict:
    """Обёртка списка: {passports: [{task, title, mode, status, version,
    sha256, updated_ts}], count}.

    mode — режим паспорта из MODE_ROLES (без режима — mode-factory).
    status — фильтр draft|gate1|gate2|rejected (нет = все).
    Обёртка обязательна: FastMCP разворачивает голый список в content-блоки,
    и клиент через MCP отдаёт один объект вместо массива (или null вместо []).
    """
    if status is not None and status not in STATUSES:
        raise ValueError(f"status: допустимы {', '.join(STATUSES)}")

    def op(conn):
        rows = conn.execute(
            "SELECT task, title, mode, updated_ts FROM passports"
            " ORDER BY task").fetchall()
        out = []
        for row in rows:
            vrow = _latest_version_row(conn, row["task"])
            st = _status(conn, row["task"], vrow["version"])
            if status is not None and st != status:
                continue
            out.append({"task": row["task"], "title": row["title"],
                        "mode": row["mode"] or DEFAULT_MODE,
                        "status": st, "version": vrow["version"],
                        "sha256": vrow["sha256"],
                        "updated_ts": row["updated_ts"]})
        return {"passports": out, "count": len(out)}

    return _run_sql(op)


_HEADING_RE = re.compile(r"^#{1,6}\s+(.*)$")


def _strip_leading_heading(content: str, no: int, title: str) -> str:
    """Срезать ведущий заголовок, дублирующий шапку раздела в экспорте.

    Если первая непустая строка контента — markdown-заголовок (#{1,6}),
    начинающийся с номера этого раздела (N или N.) либо точно повторяющий
    Title, — он удаляется вместе со следующей пустой строкой. Правка
    только в экспорте: хранимый контент и sha256 версии не меняются.
    """
    lines = content.split("\n")
    idx = 0
    while idx < len(lines) and not lines[idx].strip():
        idx += 1
    if idx >= len(lines):
        return content
    m = _HEADING_RE.match(lines[idx].strip())
    if m is None:
        return content
    text = m.group(1).strip()
    starts_with_no = text == str(no) or text.startswith(f"{no}.")
    if not (starts_with_no or text == title):
        return content
    end = idx + 1
    if end < len(lines) and not lines[end].strip():
        end += 1
    return "\n".join(lines[end:])


def _build_markdown(prow, vrow, status: str, gates: list,
                    sections: list) -> str:
    lines = [f"# Паспорт: {prow['title']} ({prow['task']})", ""]
    lines.append(f"> версия {vrow['version']}, sha256 {vrow['sha256']},"
                 f" статус {status}")
    for g in gates:
        lines.append(f"> гейт {g['gate']}: {g['decision']},"
                     f" версия {g['version']}, {g['ts']}, «{g['quote']}»")
    lines.append("")
    lines.append("> сгенерировано сервером, не редактировать")
    body = "\n\n".join(
        f"## {s['no']}. {s['title']}\n"
        + _strip_leading_heading(s["content"], s["no"], s["title"])
        for s in sections)
    return "\n".join(lines) + "\n\n" + body + "\n"


def passport_export(task: str, version: int | None = None,
                    path: str | None = None,
                    agent: str | None = None) -> dict:
    """Markdown-экспорт версии: {markdown, body_lines, body_limit}.

    Снимок-файл отменён (решение владельца 14.11.2026, ТЗ ред.8): экспорт
    только в чат, переданный path получает отказ. Параметры path/agent
    сохранены ради совместимости схемы инструмента. body_lines — строк
    тела этой версии по счёту gate 1, body_limit — его лимит.
    """
    _check_task(task)
    ver = None if version is None else _check_version_arg("version", version)
    if path is not None:
        raise ValueError("path: снимок отменён; экспорт только в чат")

    def op(conn):
        prow = _require_passport(conn, task)
        if ver is None:
            vrow = _latest_version_row(conn, task)
        else:
            vrow = _version_row(conn, task, ver)
            if vrow is None:
                raise ValueError("version: версия не найдена")
        secs = _load_sections(conn, vrow["id"])
        gates = [dict(row) for row in conn.execute(
            "SELECT gate, decision, version, ts, quote FROM gates"
            " WHERE task = ? AND version = ? ORDER BY id",
            (task, vrow["version"])).fetchall()]
        status = _status(conn, task, vrow["version"])
        return {"markdown": _build_markdown(prow, vrow, status, gates, secs),
                "body_lines": _body_lines(secs)}

    built = _run_sql(op)
    return {"markdown": built["markdown"],
            "body_lines": built["body_lines"],
            "body_limit": MAX_GATE1_BODY_LINES}


TOOLS = (
    passport_create,
    passport_set_section,
    passport_set_sections,
    passport_get,
    passport_status,
    passport_diff,
    passport_gate,
    passport_list,
    passport_export,
)


def register(mcp) -> None:
    """Подключить 9 инструментов паспортов к FastMCP journal-mcp."""
    for fn in TOOLS:
        mcp.tool()(fn)
