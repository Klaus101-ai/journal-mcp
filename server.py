"""journal-mcp — журнал режима mode-factory: FastMCP (stdio) + SQLite.

База данных: env JOURNAL_DB или
~/.journal-mcp/journal.db (папка создаётся).

Инструменты: append_record, query_records, get_state, set_state, tz_check.
append_record с kind=state дополнительно upsert-ит таблицу state в той же
транзакции — get_state возвращает и эту запись (set_state тоже работает).
tz_check прогоняет текст пакета врат через scripts/tz-pregate-core.mjs
(--check-json) и возвращает {ok, missing, counter} либо отказ с reason.
Валидация поднимает ValueError с именем поля; whitelist kind→agent
проверяется на сервере (атрибуция записей, паспорт §3).

Whitelist мультирежимный (решение лида 29.10.2026, вариант A): словарь
kind→agents грузится из env JOURNAL_ROLES (путь к JSON) или journal_roles.json
рядом с server.py; если файла нет — встроенный словарь mode-factory (пилот).
Таблица records append-only: SQLite-триггеры BEFORE UPDATE/DELETE
с RAISE(ABORT); таблица state не блокируется (нужен upsert).
append_record идемпотентен в окне DEDUP_WINDOW_SEC (900 с): повтор
идентичной записи возвращает id исходной с deduplicated=true, записи
с gate=1|2 не схлопываются никогда; проверка и INSERT — в одной
транзакции BEGIN IMMEDIATE (пачка ретраев не плодит дубли).
query_records ВСЕГДА возвращает объект
{records, has_more, next_after_id} (dict, не список): FastMCP при
аннотации list раскладывал список на отдельные ContentBlock, клиент
склеивал их в одну строку и JSON.parse падал. Параметр with_meta
оставлен в сигнатуре для обратной совместимости вызовов, но форму
ответа больше не меняет (игнорируется). next_after_id — id последней
выданной записи при has_more=true, иначе null.
"""

from __future__ import annotations
import json
import os
import re
import sqlite3
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from mcp.server.fastmcp import FastMCP

DEFAULT_DB = str(Path.home() / ".journal-mcp" / "journal.db")
DB_PATH = Path(os.environ.get("JOURNAL_DB") or DEFAULT_DB)

# tz_check tool: node with the spec-checker core. Node comes from PATH
# or NODE_BIN; the core from TZ_CORE or ~/.config.
NODE = os.environ.get("NODE_BIN") or "node"
TZ_CORE = os.environ.get("TZ_CORE") or str(Path.home() / ".config" / "opencode" / "scripts" / "tz-pregate-core.mjs")
TZ_CHECK_MAX_BYTES = 200_000
TZ_CHECK_TIMEOUT_SEC = 20

# Единая резолюция файла ролей: env JOURNAL_ROLES → journal_roles.json
# рядом с server.py. Один источник для load_roles и document_store.register.
_ROLES_ENV = os.environ.get("JOURNAL_ROLES")
ROLES_PATH = Path(_ROLES_ENV) if _ROLES_ENV else Path(__file__).with_name(
    "journal_roles.json")

KINDS = ("verdict", "finding", "fix", "state", "done", "decision")
STATUSES = ("ok", "fail", "not_checked")
GATES = (1, 2)

# Встроенный fallback — whitelist пилота mode-factory, если конфиг-файл нет.
DEFAULT_ROLES = {
    "verdict": ("modeverifier", "modecritic"),
    "finding": ("moderesearcher", "modecritic"),
    "fix": ("modewriter",),
    "done": ("modewriter",),
    "state": ("modeteamlead", "moderesearcher", "modewriter",
              "modeverifier", "modecritic"),
    "decision": ("modeteamlead",),
}


def _validate_roles(raw, source: str) -> dict:
    """Структурная проверка конфига: все kind, списки непустых строк."""
    if not isinstance(raw, dict):
        raise ValueError(f"journal_roles: конфиг {source} — ожидается словарь")
    clean = {k: v for k, v in raw.items() if not str(k).startswith("_")}
    missing = [k for k in KINDS if k not in clean]
    if missing:
        raise ValueError(
            f"journal_roles: в конфиге {source} нет kind: {', '.join(missing)}")
    unknown = [k for k in clean if k not in KINDS]
    if unknown:
        raise ValueError(
            f"journal_roles: в конфиге {source} неизвестные kind:"
            f" {', '.join(unknown)}")
    out = {}
    for kind in KINDS:
        agents = clean[kind]
        if not isinstance(agents, (list, tuple)) or not agents:
            raise ValueError(
                f"journal_roles: kind={kind} в конфиге {source} —"
                " ожидается непустой список агентов")
        for agent in agents:
            if not isinstance(agent, str) or not agent.strip():
                raise ValueError(
                    f"journal_roles: kind={kind} в конфиге {source} —"
                    " агент должен быть непустой строкой")
        out[kind] = tuple(dict.fromkeys(agents))
    return out


def _read_roles_file(cand: Path) -> dict:
    try:
        raw = json.loads(cand.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"journal_roles: невалидный JSON {cand}: {exc}") from exc
    return _validate_roles(raw, str(cand))


def load_roles(path: str | None = None) -> dict:
    """Whitelist kind→agents: явный путь → ROLES_PATH → встроенный словарь.

    ROLES_PATH резолвится один раз на импорте (env JOURNAL_ROLES или
    journal_roles.json рядом с server.py). Явный путь или env, указывающий
    на несуществующий файл, — ошибка: молчаливый fallback спрятал бы
    неверный whitelist.
    """
    if path is not None:
        cand = Path(path)
        if not cand.is_file():
            raise ValueError(f"journal_roles: конфиг не найден: {cand}")
        return _read_roles_file(cand)
    if ROLES_PATH.is_file():
        return _read_roles_file(ROLES_PATH)
    if _ROLES_ENV:
        raise ValueError(
            "journal_roles: JOURNAL_ROLES указывает на несуществующий"
            f" файл: {ROLES_PATH}")
    return {kind: tuple(agents) for kind, agents in DEFAULT_ROLES.items()}


KIND_ALLOWED_AGENTS = load_roles()
STATE_AGENTS = KIND_ALLOWED_AGENTS["state"]

MAX_SUMMARY = 350
MAX_NEXT = 160
MAX_REF = 600
MAX_RETRIES = 2  # до 2 повторов на SQLITE_BUSY
# Идемпотентность append_record (ТЗ mode-journal-dedup-20261031): повтор
# пачки записей не должен дублировать уже записанное. Запись считается
# дублем последней идентичной записи, если с её ts прошло менее
# DEDUP_WINDOW_SEC секунд (15 минут). Записи с gate=1|2 не схлопываются
# никогда — гейт фиксируется каждым событием отдельно.
DEDUP_WINDOW_SEC = 900

SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts TEXT NOT NULL,
    task TEXT NOT NULL,
    agent TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    summary TEXT NOT NULL,
    ref TEXT,
    next TEXT,
    gate TEXT
);
CREATE INDEX IF NOT EXISTS idx_records_task_id ON records (task, id);
CREATE TABLE IF NOT EXISTS state (
    task TEXT PRIMARY KEY,
    agent TEXT,
    summary TEXT,
    ref TEXT,
    updated_ts TEXT
);
CREATE TRIGGER IF NOT EXISTS records_no_update
BEFORE UPDATE ON records
BEGIN SELECT RAISE(ABORT, 'journal: append-only'); END;
CREATE TRIGGER IF NOT EXISTS records_no_delete
BEFORE DELETE ON records
BEGIN SELECT RAISE(ABORT, 'journal: append-only'); END;
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _parse_ts(value) -> float | None:
    """ISO-ts в epoch-секунды; None, если строка не разбирается."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value).timestamp()
    except ValueError:
        return None


def _within_dedup_window(prev_ts, now_ts) -> bool:
    """Идентичная запись моложе DEDUP_WINDOW_SEC — это дубль, не новая запись.

    Окно учитывает только возраст от 0 до DEDUP_WINDOW_SEC невключительно:
    запись с ts в будущем (сдвиг часов, рассинхрон узлов) считается
    вышедшей из окна — иначе ретраи поглощались бы на весь сдвиг
    (находка 2390). Сравнение по моменту UTC (epoch-секунды);
    неразбираемый ts старой записи считается вышедшим из окна — лучше
    новая запись, чем потерянная. Окно читается в момент вызова (не в
    дефолте аргумента), чтобы тест мог подменить server.DEDUP_WINDOW_SEC.
    """
    a = _parse_ts(prev_ts)
    b = _parse_ts(now_ts)
    if a is None or b is None:
        return False
    return 0 <= (b - a) < DEDUP_WINDOW_SEC


def _connect() -> sqlite3.Connection:
    """Соединение с PRAGMA journal_mode=WAL и busy_timeout=5000."""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _run_sql(fn, immediate=False):
    """Выполнить fn(conn) внутри транзакции; до MAX_RETRIES повторов на SQLITE_BUSY.

    immediate=True — явный BEGIN IMMEDIATE перед fn: write-блок берётся
    сразу, проверка и вставка идут в одной транзакции, два процесса не
    вставят один и тот же дубль одновременно (ТЗ mode-journal-dedup-20261031).
    """
    attempt = 0
    while True:
        conn = _connect()
        try:
            if immediate:
                conn.execute("BEGIN IMMEDIATE")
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


def _init_db() -> None:
    conn = _connect()
    try:
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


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


def _check_kind(kind) -> None:
    if kind not in KINDS:
        raise ValueError(f"kind: допустимы {', '.join(KINDS)}")


def _check_status(status) -> None:
    if status not in STATUSES:
        raise ValueError(f"status: допустимы {', '.join(STATUSES)}")


def _check_gate(gate):
    if gate is None:
        return None
    if isinstance(gate, str) and gate in ("1", "2"):
        return int(gate)
    if isinstance(gate, int) and not isinstance(gate, bool) and gate in GATES:
        return gate
    raise ValueError("gate: допустимы 1, 2 или null")


def _check_agent(agent: str, kind: str) -> None:
    allowed = KIND_ALLOWED_AGENTS[kind]
    if agent not in allowed:
        raise ValueError(
            f"agent: для kind={kind} допустимы {', '.join(allowed)}")


# ---------------------------------------------------------------- done gate
# Срез 3 legal (ТЗ legal-doc-gate-20261201): сдача юридического документа —
# только запись kind=done зоны legal, в summary/ref которой есть вывод
# check_document.py. Признак документа обязателен: JSON-сдачи и прочие
# записи задачи legal гейт не трогает (иначе отклонялись бы законные done).
LEGAL_TASK_PREFIX = "legal"
DOC_HINTS = (".docx", ".pdf", "tasks/legal/out")
_DOC_FAILS = re.compile(r"итого\s+провалов:\s*([1-9][0-9]*)")
_DOC_ZERO = re.compile(r"итого\s+провалов:\s*0(?!\d)")
_DOC_BAD_EXIT = re.compile(r"exit\s*=?\s*[12](?!\d)")
_DOC_ZERO_EXIT = re.compile(r"(?:exit\s*=\s*0|exit\s+0|код\s*=?\s*0)(?!\d)")


def _check_done_evidence(task, kind, summary, ref) -> None:
    """Гейт сдачи legal-документа: done без вывода check_document — отказ.

    Проверка срабатывает только в зоне task=legal* и только для kind=done;
    fix/state и прочие задачи пропускаются. Текст summary+ref приводится к
    нижнему регистру, `\\` нормализуется в `/`. Маркер успеха —
    `check_document` плюс `ИТОГО провалов: 0` (или exit 0 / код 0);
    ненулевой итог провалов и exit 1/exit 2 запрещают сдачу.
    """
    if not isinstance(task, str) or not task.strip().lower().startswith(
            LEGAL_TASK_PREFIX):
        return
    if kind != "done":
        return
    text = " ".join(part for part in (summary, ref)
                    if isinstance(part, str)).lower().replace("\\", "/")
    if not any(hint in text for hint in DOC_HINTS):
        return  # не документ (JSON-сдача, правка) — гейт не применяется
    marked = ("check_document" in text
              and (_DOC_ZERO.search(text) or _DOC_ZERO_EXIT.search(text)))
    if marked and not _DOC_FAILS.search(text) and not _DOC_BAD_EXIT.search(text):
        return
    raise ValueError(
        "done: сдача юридического документа без вывода check_document.py"
        " (check_document + «ИТОГО провалов: 0») запрещена; приложи команду,"
        " exit-код и итог в summary или ref")


# ---------------------------------------------------------------- validation

def _validate_record(task, agent, kind, status, summary, ref, nxt, gate) -> None:
    errors: list = []
    _collect(errors, _require, "task", task)
    _collect(errors, _require, "agent", agent)
    _collect(errors, _require, "kind", kind)
    _collect(errors, _require, "status", status)
    _collect(errors, _require, "summary", summary)
    _collect(errors, _check_kind, kind)
    _collect(errors, _check_status, status)
    _collect(errors, _len, "summary", summary, MAX_SUMMARY)
    _collect(errors, _len, "next", nxt, MAX_NEXT)
    _collect(errors, _len, "ref", ref, MAX_REF)
    _collect(errors, _check_gate, gate)
    _collect(errors, _check_done_evidence, task, kind, summary, ref)
    if kind in KINDS:  # whitelist только при допустимом kind (нет KeyError)
        _collect(errors, _check_agent, agent, kind)
    _raise_collected("append_record", errors)


def _check_state_agent(agent) -> None:
    if agent not in STATE_AGENTS:
        raise ValueError(
            f"agent: для state допустимы {', '.join(STATE_AGENTS)}")


def _validate_state(task, agent, summary, ref) -> None:
    errors: list = []
    _collect(errors, _require, "task", task)
    _collect(errors, _require, "agent", agent)
    _collect(errors, _require, "summary", summary)
    _collect(errors, _len, "summary", summary, MAX_SUMMARY)
    _collect(errors, _len, "ref", ref, MAX_REF)
    _collect(errors, _check_state_agent, agent)
    _raise_collected("set_state", errors)


# ---------------------------------------------------------------- tools core

def _append_record(task, agent, kind, status, summary,
                   ref=None, nxt=None, gate=None) -> dict:
    """Добавить запись; идемпотентно в окне DEDUP_WINDOW_SEC.

    Проверка дубля и INSERT — в одной транзакции BEGIN IMMEDIATE: повтор
    пачки записей (отказ валидации у соседней записи → ретрай всей пачки)
    не дублирует уже записанное. Дубль — последняя запись с тем же
    task, agent, kind, status, summary и теми же COALESCE(ref/next/gate,''),
    если её ts моложе DEDUP_WINDOW_SEC; возвращается её id с
    deduplicated=true без INSERT. Для kind=state в той же транзакции
    обновляется таблица state (содержимое то же, updated_ts = ts вызова —
    находка 2389), возвращается прежний id и ts исходной записи.
    Записи с gate=1|2 никогда не схлопываются
    (каждый гейт — отдельное событие): при gate-значении всегда INSERT.
    Обычная вставка — deduplicated=false.
    """
    _validate_record(task, agent, kind, status, summary, ref, nxt, gate)
    ts = _now()
    gate_val = None if gate is None else str(_check_gate(gate))

    def op(conn):
        if gate_val is None:  # gate-записи не дедуплицируются (п.3 ТЗ)
            dup = conn.execute(
                "SELECT id, ts FROM records"
                " WHERE task = ? AND agent = ? AND kind = ? AND status = ?"
                " AND summary = ? AND COALESCE(ref, '') = COALESCE(?, '')"
                " AND COALESCE(next, '') = COALESCE(?, '')"
                " AND COALESCE(gate, '') = COALESCE(?, '')"
                " ORDER BY id DESC LIMIT 1",
                (task, agent, kind, status, summary, ref, nxt, gate_val)
            ).fetchone()
            if dup is not None and _within_dedup_window(dup[1], ts):
                if kind == "state":
                    # Находка 2389: дедуп state-записи не должен «замораживать»
                    # get_state.updated_ts на всё окно дедупа. Содержимое
                    # не меняется (те же agent, summary, ref), но отметка
                    # «агент подтвердил сейчас» обновляется в той же
                    # транзакции; возвращается прежний id и исходной ts.
                    conn.execute(
                        "INSERT INTO state (task, agent, summary, ref,"
                        " updated_ts) VALUES (?, ?, ?, ?, ?)"
                        " ON CONFLICT(task) DO UPDATE SET"
                        " agent = excluded.agent, summary = excluded.summary,"
                        " ref = excluded.ref, updated_ts = excluded.updated_ts",
                        (task, agent, summary, ref, ts))
                return {"id": int(dup[0]), "ts": dup[1],
                        "deduplicated": True}
        cur = conn.execute(
            "INSERT INTO records (ts, task, agent, kind, status, summary,"
            " ref, next, gate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (ts, task, agent, kind, status, summary, ref, nxt, gate_val))
        record_id = cur.lastrowid
        if kind == "state":
            # та же транзакция: get_state обязан вернуть эту state-запись
            conn.execute(
                "INSERT INTO state (task, agent, summary, ref, updated_ts)"
                " VALUES (?, ?, ?, ?, ?)"
                " ON CONFLICT(task) DO UPDATE SET agent = excluded.agent,"
                " summary = excluded.summary, ref = excluded.ref,"
                " updated_ts = excluded.updated_ts",
                (task, agent, summary, ref, ts))
        return {"id": int(record_id), "ts": ts, "deduplicated": False}

    return _run_sql(op, immediate=True)


def _query_records(task, after_id=0, kind=None, limit=50,
                   with_meta=False) -> dict[str, Any]:
    """Всегда возвращает {records, has_more, next_after_id}.

    with_meta принимается и проверяется на bool (обратная совместимость
    вызовов), но форму ответа не меняет — ответ одинаков при любом
    значении параметра.
    """
    _require("task", task)
    if not isinstance(after_id, int) or isinstance(after_id, bool) or after_id < 0:
        raise ValueError("after_id: целое неотрицательное число")
    if kind is not None:
        _check_kind(kind)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        raise ValueError("limit: целое число от 1")
    if not isinstance(with_meta, bool):
        raise ValueError("with_meta: булево значение")

    sql = ("SELECT id, ts, task, agent, kind, status, summary, ref, next, gate"
           " FROM records WHERE task = ? AND id > ?")
    args = [task, after_id]
    if kind is not None:
        sql += " AND kind = ?"
        args.append(kind)
    sql += " ORDER BY id ASC"

    def op(conn):
        conn.row_factory = sqlite3.Row
        # limit+1 строка — проба остатка без второго запроса COUNT
        rows = conn.execute(
            sql + " LIMIT ?", args + [limit + 1]).fetchall()
        has_more = len(rows) > limit
        records = [dict(row) for row in rows[:limit]]
        next_id = records[-1]["id"] if has_more else None
        return {"records": records, "has_more": has_more,
                "next_after_id": next_id}

    return _run_sql(op)


def _get_state(task):
    _require("task", task)

    def op(conn):
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT task, agent, summary, ref, updated_ts FROM state"
            " WHERE task = ?", (task,)).fetchone()
        return dict(row) if row is not None else None

    return _run_sql(op)


def _set_state(task, agent, summary, ref=None) -> dict:
    _validate_state(task, agent, summary, ref)
    ts = _now()

    def op(conn):
        conn.execute(
            "INSERT INTO state (task, agent, summary, ref, updated_ts)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(task) DO UPDATE SET agent = excluded.agent,"
            " summary = excluded.summary, ref = excluded.ref,"
            " updated_ts = excluded.updated_ts",
            (task, agent, summary, ref, ts))
        return None

    _run_sql(op)
    return {"task": task, "updated_ts": ts}


# ---------------------------------------------------------------- tz_check


def _tz_check_workdir() -> Path:
    """Каталог для временного пакета: %LOCALAPPDATA%\\Temp\\opencode."""
    base = os.environ.get("LOCALAPPDATA") or str(
        Path.home() / "AppData" / "Local")
    workdir = Path(base) / "Temp" / "opencode"
    workdir.mkdir(parents=True, exist_ok=True)
    return workdir


def _tz_check(text: str) -> dict:
    """Прогон текста пакета врат через ядро tz-pregate-core (--check-json)."""
    if not isinstance(text, str):
        raise ValueError("text: строка")
    if len(text.encode("utf-8")) > TZ_CHECK_MAX_BYTES:
        return {"ok": False, "reason": "too_large"}

    fd, tmp_name = tempfile.mkstemp(prefix="tz-check-", suffix=".md",
                                    dir=str(_tz_check_workdir()))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
        try:
            proc = subprocess.run(
                [NODE, TZ_CORE, "--check-json", tmp_name],
                shell=False, timeout=TZ_CHECK_TIMEOUT_SEC,
                capture_output=True)
        except FileNotFoundError:
            return {"ok": False, "reason": "node_not_found"}
        except subprocess.TimeoutExpired:
            return {"ok": False, "reason": "timeout"}
        stdout = proc.stdout.decode("utf-8", errors="replace")
        try:
            report = json.loads(stdout)
        except json.JSONDecodeError:
            return {
                "ok": False,
                "reason": "core_output_invalid",
                "code": proc.returncode,
                "stderr": proc.stderr.decode("utf-8", errors="replace")[-500:],
            }
        if not isinstance(report, dict):
            return {"ok": False, "reason": "core_output_invalid",
                    "code": proc.returncode, "stdout": stdout[:500]}
        return report
    finally:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass


# ---------------------------------------------------------------- fastmcp

mcp = FastMCP("journal-mcp")


@mcp.tool()
def append_record(task: str, agent: str,
                  kind: Literal["verdict", "finding", "fix", "state", "done",
                                "decision"],
                  status: Literal["ok", "fail", "not_checked"],
                  summary: str, ref: str | None = None,
                  next: str | None = None,
                  gate: Literal[1, 2] | None = None) -> dict:
    """Добавить запись журнала; возвращает {id, ts, deduplicated}.

    kind: verdict|finding|fix|state|done|decision; status: ok|fail|not_checked;
    summary <=350, next <=160, ref <=600; gate: 1|2|нет.
    Пример: append_record("task-x", "modewriter", "fix", "ok",
    "правка server.py: дельта в тексте ошибки", ref="server.py:205",
    next="прогон unittest").
    agent сверяется с whitelist kind→agent (ошибка поля agent).
    kind=state дополнительно upsert-ит состояние задачи в той же
    транзакции — get_state вернёт эту запись.
    Идемпотентность: повтор идентичной записи (те же task, agent, kind,
    status, summary, ref, next, gate) в пределах 15 минут возвращает id
    исходной записи с deduplicated=true без INSERT. Записи с gate=1|2
    никогда не схлопываются — всегда INSERT.
    """
    return _append_record(task, agent, kind, status, summary,
                          ref=ref, nxt=next, gate=gate)


@mcp.tool()
def query_records(task: str, after_id: int = 0, kind: str | None = None,
                  limit: int = 50, with_meta: bool = False) -> dict[str, Any]:
    """Записи задачи с id > after_id в возрастании id; фильтр по kind.

    Возвращает объект {records, has_more, next_after_id}; with_meta
    оставлен для совместимости и игнорируется (форма ответа не меняется).
    next_after_id — id последней выданной записи при has_more=true,
    иначе null; продолжение — query_records(after_id=next_after_id).
    """
    return _query_records(task, after_id=after_id, kind=kind, limit=limit,
                          with_meta=with_meta)


@mcp.tool()
def get_state(task: str) -> dict:
    """Последняя state-строка задачи или null, если её нет."""
    return _get_state(task)


@mcp.tool()
def set_state(task: str, agent: str, summary: str,
              ref: str | None = None) -> dict:
    """Upsert состояния задачи; возвращает {task, updated_ts}.

    summary <=350, ref <=600; agent — из ролей state
    (modeteamlead|moderesearcher|modewriter|modeverifier|modecritic).
    """
    return _set_state(task, agent, summary, ref=ref)


@mcp.tool()
def tz_check(text: str) -> dict:
    """Проверка пакета врат ТЗ ядром tz-pregate-core; read-only, без записи.

    Текст пишется во временный UTF-8 файл в %LOCALAPPDATA%\\Temp\\opencode,
    запускается `node tz-pregate-core.mjs --check-json <файл>` (timeout 20 с)
    и возвращается распарсенный JSON {ok, missing, counter}: counter считает
    ключ «Journal task: …; after_id: …» — только в ядре, в Python не
    дублируется. Отказы: {ok:false, reason} — too_large (текст >200000
    байт), node_not_found, timeout, core_output_invalid.
    Инструмент вердикта не даёт: вердикт выносит specreviewer.
    """
    return _tz_check(text)


# Паспорта задач (паспорт §5): 9 инструментов passport_store. Модуль
# ленивый — схема БД паспортов применяется при первом вызове инструмента,
# импорт ничего не пишет на диск. Поведение инструментов журнала не меняется.
import passport_store  # noqa: E402

passport_store.register(mcp)

# Индекс метаданных документов (mode-doc-index-20261110): 6 инструментов
# document_store. Модуль ленивый: схема documents.db применяется при первом
# вызове инструмента. База журнала и путь ролей передаются явно.
import document_store  # noqa: E402

document_store.register(
    mcp,
    journal_db_path=DB_PATH,
    roles_path=str(ROLES_PATH))


_init_db()

if __name__ == "__main__":
    mcp.run(transport="stdio")
