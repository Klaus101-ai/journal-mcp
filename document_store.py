"""document_store — индекс метаданных документов как модуль journal-mcp.

Документы (spec.md, metrics.md, concept.md и т.д.) живут файлами в папке
задачи; модуль ведёт их метаданные в отдельной SQLite-базе (env
DOCUMENTS_DB или ~/.journal-mcp/documents.db):
путь, задача, вид, владелец, статус, версии с SHA256 и связи с записями
журнала. Паттерны повторяют passport_store.py: WAL, busy_timeout 5000,
BEGIN IMMEDIATE, до 2 повторов на SQLITE_BUSY/UNIQUE-гонку, ошибки
ValueError("<поле>: <причина>").

Подключение (в server.py):
    import document_store
    document_store.register(mcp, journal_db_path=DB_PATH,
                            roles_path=<путь journal_roles.json>)

Соединение ленивое: импорт модуля ничего не пишет на диск, схема
применяется при первом вызове инструмента.

Роли (fail-closed): owner в doc_register, agent в doc_link и agent в
doc_set_status проверяются по переданному roles_path (whitelist
kind→агенты journal-mcp). Файл ролей недоступен или невалиден — любая
ролевая операция отказывает; операции без роли (doc_list, doc_status,
doc_verify) работают. Переход review→approved дополнительно требует
роли из kind=verdict.

Путь документа — точная строка: регистр сохраняется, «Spec.md» и
«spec.md» — две разные записи. Привязки к базе журнала нет: doc_link
проверяет существование journal_id в переданном journal_db_path
(только чтение).

note в doc_set_status валидируется по лимиту и не сохраняется: схема
ревизии 2 хранит историю версий, а не историю статусов.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

DEFAULT_DB = str(Path.home() / ".journal-mcp" / "documents.db")
DEFAULT_JOURNAL_DB = str(Path.home() / ".journal-mcp" / "journal.db")
SCHEMA_VERSION = "1"

KINDS = (
    "spec", "metrics", "concept", "design-plan", "design-brief",
    "build-brief", "texts", "voice-brief", "task-bank", "inventory",
    "content-plan", "product", "site-structure", "oss-modules",
    "solutions-brief", "web-brief", "legal", "licenses",
    "third-party-notices", "readme", "other",
)
STATUSES = ("draft", "review", "approved", "superseded")
RELATIONS = ("produced", "reviewed", "decision", "referenced", "changed")

# Разрешённые переходы статуса (self-пары и остальные запрещены).
TRANSITIONS = frozenset({
    ("draft", "review"),
    ("review", "approved"),
    ("review", "draft"),
    ("draft", "superseded"),
    ("review", "superseded"),
    ("approved", "superseded"),
})

MAX_PATH = 300
MAX_TASK = 120
MAX_OWNER = 80
MAX_NOTE = 200
MAX_RETRIES = 2  # до 2 повторов на SQLITE_BUSY / гонку UNIQUE

SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS documents (
    path TEXT PRIMARY KEY,
    task TEXT NOT NULL,
    kind TEXT NOT NULL,
    owner TEXT NOT NULL,
    status TEXT NOT NULL,
    created_ts TEXT NOT NULL,
    updated_ts TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    version INTEGER NOT NULL,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    lines INTEGER NOT NULL,
    note TEXT,
    UNIQUE (path, version)
);
CREATE TABLE IF NOT EXISTS links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT NOT NULL,
    version INTEGER NOT NULL,
    journal_id INTEGER NOT NULL,
    relation TEXT NOT NULL,
    ts TEXT NOT NULL,
    agent TEXT NOT NULL,
    UNIQUE (path, version, journal_id, relation)
);
CREATE TRIGGER IF NOT EXISTS versions_no_update
BEFORE UPDATE ON versions
BEGIN SELECT RAISE(ABORT, 'documents: append-only'); END;
CREATE TRIGGER IF NOT EXISTS versions_no_delete
BEFORE DELETE ON versions
BEGIN SELECT RAISE(ABORT, 'documents: append-only'); END;
CREATE TRIGGER IF NOT EXISTS links_no_update
BEFORE UPDATE ON links
BEGIN SELECT RAISE(ABORT, 'documents: append-only'); END;
CREATE TRIGGER IF NOT EXISTS links_no_delete
BEFORE DELETE ON links
BEGIN SELECT RAISE(ABORT, 'documents: append-only'); END;
"""

_initialized: set[str] = set()
_init_lock = threading.Lock()
_configured_db: Path | None = None
_configured_journal_db: Path | None = None
_configured_roles: Path | None = None


def configure(journal_db_path=None, roles_path=None,
              documents_db_path=None) -> None:
    """Явные пути контура; None — вернуться к env/умолчаниям.

    register() вызывает configure с путями из server.py; тесты задают
    свои временные базы. Смена базы документов сбрасывает кэш схемы.
    """
    global _configured_db, _configured_journal_db, _configured_roles
    _configured_db = (Path(documents_db_path)
                      if documents_db_path is not None else None)
    _configured_journal_db = (Path(journal_db_path)
                              if journal_db_path is not None else None)
    _configured_roles = (Path(roles_path)
                         if roles_path is not None else None)
    with _init_lock:
        _initialized.clear()


def _db_path() -> Path:
    if _configured_db is not None:
        return _configured_db
    return Path(os.environ.get("DOCUMENTS_DB") or DEFAULT_DB)


def _journal_db_path() -> Path:
    if _configured_journal_db is not None:
        return _configured_journal_db
    return Path(os.environ.get("JOURNAL_DB") or DEFAULT_JOURNAL_DB)


def _roles_path() -> Path:
    if _configured_roles is not None:
        return _configured_roles
    env_path = os.environ.get("JOURNAL_ROLES")
    if env_path:
        return Path(env_path)
    return Path(__file__).with_name("journal_roles.json")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _connect(db: Path) -> sqlite3.Connection:
    db.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db), timeout=5.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _ensure_db() -> None:
    """Ленивая инициализация схемы при первом обращении к базе."""
    db = _db_path()
    key = str(db)
    if key in _initialized:
        return
    with _init_lock:
        if key in _initialized:
            return
        attempt = 0
        while True:
            conn = _connect(db)
            try:
                conn.executescript(SCHEMA)
                row = conn.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                if row is None:
                    conn.execute(
                        "INSERT INTO meta (key, value) VALUES"
                        " ('schema_version', ?)", (SCHEMA_VERSION,))
                elif row["value"] != SCHEMA_VERSION:
                    raise ValueError(
                        f"schema_version: ожидается {SCHEMA_VERSION},"
                        f" в базе {row['value']}")
                _initialized.add(key)
                return
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                if ("locked" in msg or "busy" in msg) and attempt < MAX_RETRIES:
                    attempt += 1
                    time.sleep(0.05 * attempt)
                    continue
                raise
            finally:
                conn.close()


def _run_sql(fn):
    """Выполнить fn(conn) в BEGIN IMMEDIATE; повторы на BUSY/UNIQUE-гонку."""
    attempt = 0
    while True:
        _ensure_db()
        conn = _connect(_db_path())
        try:
            conn.execute("BEGIN IMMEDIATE")
            result = fn(conn)
            conn.execute("COMMIT")
            return result
        except sqlite3.OperationalError as exc:
            _safe_rollback(conn)
            msg = str(exc).lower()
            if ("locked" in msg or "busy" in msg) and attempt < MAX_RETRIES:
                attempt += 1
                time.sleep(0.05 * attempt)
                continue
            raise
        except sqlite3.IntegrityError as exc:
            # Гонка двух регистраций: второй поток повторит чтение max(version).
            _safe_rollback(conn)
            if "unique" in str(exc).lower() and attempt < MAX_RETRIES:
                attempt += 1
                time.sleep(0.05 * attempt)
                continue
            raise
        except BaseException:
            _safe_rollback(conn)
            raise
        finally:
            conn.close()


def _safe_rollback(conn: sqlite3.Connection) -> None:
    try:
        conn.execute("ROLLBACK")
    except sqlite3.Error:
        pass  # транзакция уже закрыта самим SQLite (ошибка до BEGIN)


# ------------------------------------------------------------------ роли

def _load_roles() -> dict:
    """kind→кортеж агентов; недоступный/битый файл — ValueError (fail-closed)."""
    path = _roles_path()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ValueError(
            f"roles: файл ролей недоступен: {path} ({exc})") from exc
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"roles: файл ролей невалиден: {path} ({exc})") from exc
    if not isinstance(raw, dict):
        raise ValueError(f"roles: ожидается словарь kind→агенты: {path}")
    clean = {}
    for kind, agents in raw.items():
        if str(kind).startswith("_"):
            continue
        if not isinstance(agents, (list, tuple)):
            raise ValueError(f"roles: kind={kind} — ожидается список агентов")
        clean[str(kind)] = tuple(a for a in agents if isinstance(a, str))
    return clean


def _known_agents() -> set[str]:
    return {agent for agents in _load_roles().values() for agent in agents}


def _approvers() -> tuple:
    return _load_roles().get("verdict", ())


# ------------------------------------------------------------- validation

def _require(name: str, value) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name}: обязательное непустое поле")


def _len(name: str, value, max_len: int) -> None:
    if value is not None and len(value) > max_len:
        raise ValueError(
            f"{name}: {len(value)} символов (лимит {max_len}),"
            f" сократи на {len(value) - max_len}")


def _collect(errors: list, fn, *args) -> None:
    try:
        fn(*args)
    except ValueError as exc:
        errors.append(str(exc))


def _raise_collected(tool: str, errors: list) -> None:
    if not errors:
        return
    if len(errors) == 1:
        raise ValueError(errors[0])
    raise ValueError(f"{tool}: {len(errors)} ошибок — " + "; ".join(errors))


def _check_task(task) -> None:
    _require("task", task)
    _len("task", task, MAX_TASK)


def _check_path(path) -> None:
    """Абсолютный существующий файл; лимит проверяется до обращения к диску."""
    _require("path", path)
    _len("path", path, MAX_PATH)
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError("path: нужен абсолютный путь")
    if not candidate.is_file():
        raise ValueError(f"path: файл не найден: {path}")


def _check_kind(kind) -> None:
    if kind not in KINDS:
        raise ValueError(f"kind: допустимы {', '.join(KINDS)}")


def _check_status(status) -> None:
    if status not in STATUSES:
        raise ValueError(f"status: допустимы {', '.join(STATUSES)}")


def _check_relation(relation) -> None:
    if relation not in RELATIONS:
        raise ValueError(f"relation: допустимы {', '.join(RELATIONS)}")


def _check_owner(owner) -> None:
    """owner — известный агент из ролей; файл ролей недоступен → отказ."""
    known = _known_agents()
    if owner not in known:
        raise ValueError(
            f"owner: агент {owner} отсутствует в ролях {_roles_path()}")


def _check_agent(agent) -> None:
    _require("agent", agent)
    _len("agent", agent, MAX_OWNER)
    known = _known_agents()
    if agent not in known:
        raise ValueError(
            f"agent: агент {agent} отсутствует в ролях {_roles_path()}")


def _check_approver(agent) -> None:
    approvers = _approvers()
    if not approvers:
        raise ValueError("agent: в ролях нет проверяющих (kind=verdict)")
    if agent not in approvers:
        raise ValueError(
            "agent: переход review→approved только"
            f" {', '.join(approvers)}")


def _check_version_arg(version) -> int:
    if isinstance(version, str) and version.isdigit():
        version = int(version)
    if not isinstance(version, int) or isinstance(version, bool) or version < 0:
        raise ValueError("version: целое от 0")
    return version


def _check_journal_id(journal_id) -> int:
    if isinstance(journal_id, str) and journal_id.isdigit():
        journal_id = int(journal_id)
    if not isinstance(journal_id, int) or isinstance(journal_id, bool) \
            or journal_id < 1:
        raise ValueError("journal_id: целое от 1")
    return journal_id


# ---------------------------------------------------------------- чтение

def _latest_version(conn, path: str):
    return conn.execute(
        "SELECT version, sha256, ts, lines, bytes, note, agent FROM versions"
        " WHERE path = ? ORDER BY version DESC LIMIT 1", (path,)).fetchone()


def _require_document(conn, path: str):
    row = conn.execute(
        "SELECT path, task, kind, owner, status, created_ts, updated_ts"
        " FROM documents WHERE path = ?", (path,)).fetchone()
    if row is None:
        raise ValueError(f"path: документ не зарегистрирован: {path}")
    return row


def _sha_file(path: str) -> str:
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError as exc:
        raise ValueError(f"path: файл не читается: {path} ({exc})") from exc


def _read_text_stats(path: str) -> tuple[bytes, int, str]:
    """(сырые байты, число строк, sha256 по сырым байтам)."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValueError(f"path: файл не читается: {path} ({exc})") from exc
    text = raw.decode("utf-8", errors="replace")
    return raw, len(text.splitlines()), hashlib.sha256(raw).hexdigest()


# ------------------------------------------------------------ инструменты

def _status_after_new_version(current: str, deduplicated: bool) -> str:
    """Статус документа после doc_register.

    Повтор того же содержимого статус не трогает; новая версия approved
    и superseded возвращает в draft (утверждённая редакция устарела),
    draft и review остаются как есть.
    """
    if deduplicated:
        return current
    return "draft" if current in ("approved", "superseded") else current


def doc_register(task: str, path: str, kind: str, owner: str,
                 note: str = "") -> dict:
    """Зарегистрировать документ и его текущую версию.

    Путь абсолютный и существующий; SHA256 по сырым байтам, bytes и lines
    (splitlines). Совпадение SHA с последней версией — deduplicated=true
    без новой версии и без смены статуса. Новая версия возвращает
    документ из approved и superseded в draft (нужен новый review),
    draft и review сохраняются. Новый документ получает draft.
    owner проверяется по ролям (fail-closed).

    Возвращает {path, version, sha8, lines, bytes, status, deduplicated}.
    """
    errors: list = []
    _collect(errors, _check_task, task)
    _collect(errors, _check_path, path)
    _collect(errors, _check_kind, kind)
    _collect(errors, _require, "owner", owner)
    _collect(errors, _len, "owner", owner, MAX_OWNER)
    _collect(errors, _len, "note", note, MAX_NOTE)
    _raise_collected("doc_register", errors)
    _check_owner(owner)

    raw, lines, sha256 = _read_text_stats(path)
    nbytes = len(raw)
    ts = _now()

    def op(conn):
        last = _latest_version(conn, path)
        deduplicated = bool(last is not None and last["sha256"] == sha256)
        if deduplicated:
            version = last["version"]
        else:
            version = (last["version"] + 1) if last is not None else 1
            conn.execute(
                "INSERT INTO versions (path, version, ts, agent, sha256,"
                " bytes, lines, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (path, version, ts, owner, sha256, nbytes, lines,
                 note or None))
        row = conn.execute(
            "SELECT status, created_ts FROM documents WHERE path = ?",
            (path,)).fetchone()
        if row is None:
            status = "draft"
            conn.execute(
                "INSERT INTO documents (path, task, kind, owner, status,"
                " created_ts, updated_ts) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (path, task, kind, owner, status, ts, ts))
        else:
            status = _status_after_new_version(row["status"], deduplicated)
            conn.execute(
                "UPDATE documents SET task = ?, kind = ?, owner = ?,"
                " status = ?, updated_ts = ? WHERE path = ?",
                (task, kind, owner, status, ts, path))
        return {"path": path, "version": version, "sha8": sha256[:8],
                "lines": lines, "bytes": nbytes, "status": status,
                "deduplicated": deduplicated}

    return _run_sql(op)


def doc_list(task: str = "", kind: str = "", status: str = "") -> dict:
    """Документы с текущей версией: {documents: [...], count}.

    Фильтры необязательные: task — точное совпадение, kind и status — из
    перечней модуля.
    """
    errors: list = []
    _collect(errors, _len, "task", task, MAX_TASK)
    if kind and kind not in KINDS:
        errors.append(f"kind: допустимы {', '.join(KINDS)}")
    if status and status not in STATUSES:
        errors.append(f"status: допустимы {', '.join(STATUSES)}")
    _raise_collected("doc_list", errors)

    def op(conn):
        rows = conn.execute(
            "SELECT path, task, kind, owner, status, created_ts, updated_ts"
            " FROM documents ORDER BY path").fetchall()
        out = []
        for row in rows:
            if task and row["task"] != task:
                continue
            if kind and row["kind"] != kind:
                continue
            if status and row["status"] != status:
                continue
            last = _latest_version(conn, row["path"])
            out.append({
                "path": row["path"], "task": row["task"],
                "kind": row["kind"], "owner": row["owner"],
                "status": row["status"],
                "version": last["version"] if last else 0,
                "sha256": last["sha256"] if last else None,
                "lines": last["lines"] if last else 0,
                "bytes": last["bytes"] if last else 0,
                "created_ts": row["created_ts"],
                "updated_ts": row["updated_ts"],
            })
        return {"documents": out, "count": len(out)}

    return _run_sql(op)


def doc_status(path: str) -> dict:
    """Документ, все версии (по возрастанию) и все связи."""
    _require("path", path)
    _len("path", path, MAX_PATH)

    def op(conn):
        row = _require_document(conn, path)
        versions = [dict(v) for v in conn.execute(
            "SELECT version, ts, agent, sha256, bytes, lines, note"
            " FROM versions WHERE path = ? ORDER BY version", (path,))]
        links = [dict(link) for link in conn.execute(
            "SELECT id, version, journal_id, relation, ts, agent"
            " FROM links WHERE path = ? ORDER BY id", (path,))]
        return {"path": row["path"], "task": row["task"],
                "kind": row["kind"], "owner": row["owner"],
                "status": row["status"],
                "created_ts": row["created_ts"],
                "updated_ts": row["updated_ts"],
                "versions": versions, "links": links}

    return _run_sql(op)


def doc_link(path: str, journal_id: int, relation: str, version: int = 0,
             agent: str = "") -> dict:
    """Связать версию документа с записью журнала.

    version=0 — текущая версия. relation из RELATIONS; journal_id обязан
    существовать в переданной базе журнала (проверка только на чтение).
    Повтор той же связи — deduplicated=true. agent, если задан, проверяется
    по ролям (fail-closed).
    """
    _require("path", path)
    errors: list = []
    _collect(errors, _len, "path", path, MAX_PATH)
    _collect(errors, _check_relation, relation)
    _collect(errors, _len, "agent", agent, MAX_OWNER)
    _raise_collected("doc_link", errors)
    jid = _check_journal_id(journal_id)
    ver = _check_version_arg(version)
    if agent:
        _check_agent(agent)
    if not _journal_has_record(jid):
        raise ValueError(f"journal_id: запись {jid} не найдена в журнале")
    ts = _now()

    def op(conn):
        _require_document(conn, path)
        last = _latest_version(conn, path)
        if last is None:
            raise ValueError(f"path: у документа нет версий: {path}")
        target = last["version"] if ver == 0 else ver
        exists = conn.execute(
            "SELECT 1 FROM versions WHERE path = ? AND version = ?",
            (path, target)).fetchone()
        if exists is None:
            raise ValueError(f"version: у документа нет версии {target}")
        dup = conn.execute(
            "SELECT id FROM links WHERE path = ? AND version = ?"
            " AND journal_id = ? AND relation = ?",
            (path, target, jid, relation)).fetchone()
        if dup is not None:
            return {"id": dup["id"], "path": path, "version": target,
                    "journal_id": jid, "relation": relation,
                    "deduplicated": True}
        cur = conn.execute(
            "INSERT INTO links (path, version, journal_id, relation, ts,"
            " agent) VALUES (?, ?, ?, ?, ?, ?)",
            (path, target, jid, relation, ts, agent or ""))
        return {"id": cur.lastrowid, "path": path, "version": target,
                "journal_id": jid, "relation": relation,
                "deduplicated": False}

    return _run_sql(op)


def doc_set_status(path: str, status: str, agent: str, note: str = "") -> dict:
    """Сменить статус по матрице переходов; agent обязателен.

    Разрешены draft→review, review→approved (только kind=verdict),
    review→draft, draft|review|approved→superseded. Self-пары и прочие
    пары — ошибка.
    """
    _require("path", path)
    errors: list = []
    _collect(errors, _len, "path", path, MAX_PATH)
    _collect(errors, _check_status, status)
    _collect(errors, _require, "agent", agent)
    _collect(errors, _len, "agent", agent, MAX_OWNER)
    _collect(errors, _len, "note", note, MAX_NOTE)
    _raise_collected("doc_set_status", errors)
    _check_agent(agent)
    if status == "approved":
        _check_approver(agent)
    ts = _now()

    def op(conn):
        row = _require_document(conn, path)
        current = row["status"]
        if (current, status) not in TRANSITIONS:
            raise ValueError(
                f"status: переход {current}→{status} запрещён")
        conn.execute(
            "UPDATE documents SET status = ?, updated_ts = ? WHERE path = ?",
            (status, ts, path))
        return {"path": path, "from": current, "status": status,
                "updated_ts": ts}

    return _run_sql(op)


def doc_verify(path: str = "") -> dict:
    """Пересчитать SHA документа и сравнить с последней версией.

    Один путь — {path, status: ok|drift|missing|unknown, expected_sha8,
    actual_sha8}: unknown — файл существует, но не читается (actual_sha8
    null). Явный путь проверяет документ любого статуса.

    Без пути — сводка по документам вне архива (status=superseded
    исключён): {checked: [...], count, ok, drift, missing, unknown}.
    """
    if path:
        _require("path", path)
        _len("path", path, MAX_PATH)

    def op(conn):
        if path:
            out = _verify_one(conn, path)
            return out
        rows = conn.execute(
            "SELECT path FROM documents WHERE status != 'superseded'"
            " ORDER BY path").fetchall()
        checked = [_verify_one(conn, row["path"]) for row in rows]
        counts = {"ok": 0, "drift": 0, "missing": 0, "unknown": 0}
        for item in checked:
            counts[item["status"]] += 1
        return {"checked": checked, "count": len(checked), **counts}

    return _run_sql(op)


def _verify_one(conn, path: str) -> dict:
    last = _latest_version(conn, path)
    expected = last["sha256"] if last is not None else None
    actual = None
    unreadable = False
    if Path(path).is_file():
        try:
            actual = hashlib.sha256(Path(path).read_bytes()).hexdigest()
        except OSError:
            unreadable = True
    if unreadable:
        state = "unknown"
    elif expected is None or actual is None:
        state = "missing"
    else:
        state = "ok" if expected == actual else "drift"
    return {"path": path, "status": state,
            "expected_sha8": expected[:8] if expected else None,
            "actual_sha8": actual[:8] if actual else None}


def _journal_has_record(journal_id: int) -> bool:
    """Проверить journal_id в базе журнала (только чтение, без создания)."""
    db = _journal_db_path()
    if not db.is_file():
        raise ValueError(f"journal_id: база журнала недоступна: {db}")
    uri = f"file:{db.as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise ValueError(f"journal_id: журнал недоступен: {exc}") from exc
    try:
        row = conn.execute(
            "SELECT 1 FROM records WHERE id = ?", (journal_id,)).fetchone()
        return row is not None
    except sqlite3.Error as exc:
        raise ValueError(f"journal_id: журнал недоступен: {exc}") from exc
    finally:
        conn.close()


TOOLS = (
    doc_register,
    doc_list,
    doc_status,
    doc_link,
    doc_set_status,
    doc_verify,
)


def register(mcp, journal_db_path=None, roles_path=None,
             documents_db_path=None) -> None:
    """Подключить 6 инструментов индекса документов к FastMCP journal-mcp."""
    configure(journal_db_path=journal_db_path, roles_path=roles_path,
              documents_db_path=documents_db_path)
    for fn in TOOLS:
        mcp.tool()(fn)
