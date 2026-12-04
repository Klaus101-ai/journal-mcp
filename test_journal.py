"""Автономный тест journal-mcp: без MCP-транспорта, прямые вызовы функций.

Покрытие (паспорт §6): append → id; query after_id (только новые);
валидация (пустое поле / плохой kind / длина / чужой agent);
get_state/set_state; append kind=state → upsert state (дефект 29.10.2026);
конфиг ролей (валидный/невалидный/неизвестный агент, этап 1 раскатки);
триггеры append-only (UPDATE/DELETE отклонены, state upsert работает);
форма ответа query_records — всегда объект {records, has_more,
next_after_id} (with_meta не меняет форму); текст ошибки длины с
фактическим числом символов; две конкурентные вставки из двух процессов;
идемпотентность append_record (ТЗ mode-journal-dedup-20261031): повтор
идентичной записи → тот же id, gate-записи не схлопываются, другой ref —
новая запись, истёкшее окно (DEDUP_WINDOW_SEC=0) — новая запись, ts
исходной записи в будущем — вне окна (новая запись), дедуп kind=state
обновляет updated_ts, два
процесса с идентичной записью → одна запись и один id; kind=decision
(ТЗ mode-journal-decisions-20261108): лид пишет decision, рабочий
получает ошибку agent, query_records(kind=decision) возвращает запись.

Запуск: python test_journal.py  (exit 0 — все проверки прошли).
"""

import json
import multiprocessing as mp
import os
import shutil
import sqlite3
import sys
import tempfile

# БД — во временной папке; env переиспользуется дочерними процессами (spawn),
# чтобы у всех участников была одна и та же база.
TMP = os.environ.get("JOURNAL_TEST_TMP")
if not TMP:
    TMP = tempfile.mkdtemp(prefix="journal-mcp-test-")
    os.environ["JOURNAL_TEST_TMP"] = TMP
    os.environ["JOURNAL_DB"] = os.path.join(TMP, "journal.db")

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

# Консоль Windows (cp1251) не печатает кириллицу/стрелки — вывод в UTF-8.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

import server  # noqa: E402  (env уже задан)

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"[ok]   {name}")
    else:
        FAIL += 1
        print(f"[FAIL] {name} {detail}")


def expect_value_error(name, field, fn):
    try:
        fn()
    except ValueError as exc:
        check(name, field in str(exc), f"нет имени поля в сообщении: {exc!r}")
    except Exception as exc:  # noqa: BLE001
        check(name, False, f"не ValueError: {exc!r}")
    else:
        check(name, False, "ValueError не поднят")


def run_checks():
    # --------------------------------------------------- 1. append → id
    r1 = server.append_record(
        "task-alpha", "modeverifier", "verdict", "ok",
        "паспорт принят", ref="passport.md:79", gate=1)
    check("append возвращает id и ts",
          isinstance(r1.get("id"), int) and r1["id"] > 0
          and isinstance(r1.get("ts"), str) and bool(r1["ts"]),
          detail=str(r1))

    r2 = server.append_record(
        "task-alpha", "moderesearcher", "finding", "ok", "найден пробел",
        ref="inventory.md:11")
    check("вторая запись получила больший id", r2["id"] > r1["id"],
          detail=f"{r1} {r2}")

    # --------------------------------------------------- 2. query after_id
    # Форма ответа (30.10.2026, фикс бага list→dict): всегда объект
    # {records, has_more, next_after_id}; записи — в ключе records.
    first_run = server.query_records("task-alpha", after_id=0)
    second_run = server.query_records("task-alpha", after_id=0)
    check("query возвращает объект {records, has_more, next_after_id}",
          isinstance(first_run, dict)
          and set(first_run) == {"records", "has_more", "next_after_id"}
          and first_run["has_more"] is False
          and first_run["next_after_id"] is None,
          detail=str(first_run))
    check("query после 0 возвращает обе записи по возрастанию id",
          [row["id"] for row in first_run["records"]] == [r1["id"], r2["id"]]
          and first_run == second_run,
          detail=str(first_run))

    after_r1 = server.query_records("task-alpha", after_id=r1["id"])
    check("query after_id возвращает только новые",
          [row["id"] for row in after_r1["records"]] == [r2["id"]],
          detail=str(after_r1))

    check("повтор без новых записей не меняет выдачу",
          server.query_records("task-alpha", after_id=r1["id"]) == after_r1)

    only_finding = server.query_records("task-alpha", after_id=0,
                                        kind="finding")
    check("фильтр kind работает",
          [row["kind"] for row in only_finding["records"]] == ["finding"],
          detail=str(only_finding))

    check("нет записей чужой задачи",
          server.query_records("task-beta", after_id=0)["records"] == [])

    # --------------------------------------------------- 3. валидация
    expect_value_error("пустой task", "task",
                       lambda: server.append_record(
                           "", "modeverifier", "verdict", "ok", "x"))
    expect_value_error("пустой agent", "agent",
                       lambda: server.append_record(
                           "t", "", "verdict", "ok", "x"))
    expect_value_error("пустой status", "status",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "  ", "x"))
    expect_value_error("пустой summary", "summary",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "ok", ""))
    expect_value_error("плохой kind", "kind",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdicts", "ok", "x"))
    expect_value_error("плохой status", "status",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "done", "x"))
    expect_value_error("summary 351 символ", "summary",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "ok", "а" * 351))

    # Ошибка длины должна показывать фактическую длину и лимит —
    # агент сокращает до сути сразу, без повторов наугад (30.10.2026).
    try:
        server.append_record("t", "modeverifier", "verdict", "ok", "б" * 400)
    except ValueError as exc:
        msg400 = str(exc)
        check("summary 400 символов отклонён",
              "400" in msg400 and "350" in msg400 and "лимит" in msg400,
              detail=f"текст ошибки: {msg400!r}")
    except Exception as exc:  # noqa: BLE001
        check("summary 400 символов отклонён", False, f"не ValueError: {exc!r}")
    else:
        check("summary 400 символов отклонён", False, "ValueError не поднят")

    expect_value_error("next 161 символ", "next",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "ok", "s",
                           next="б" * 161))
    expect_value_error("ref 601 символ", "ref",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "ok", "s",
                           ref="в" * 601))
    expect_value_error("gate=3 вне словаря", "gate",
                       lambda: server.append_record(
                           "t", "modeverifier", "verdict", "ok", "s", gate=3))
    expect_value_error("чужой agent: verdict от modewriter", "agent",
                       lambda: server.append_record(
                           "t", "modewriter", "verdict", "ok", "x"))
    expect_value_error("чужой agent: fix от modeverifier", "agent",
                       lambda: server.append_record(
                           "t", "modeverifier", "fix", "ok", "x"))
    expect_value_error("чужой agent: state от призрака", "agent",
                       lambda: server.set_state("t", "ghost", "x"))

    boundary = server.append_record(
        "task-gamma", "modecritic", "verdict", "fail",
        "а" * 350, ref="р" * 600, next="н" * 160, gate=2)
    check("границы длин проходят (350/600/160)",
          isinstance(boundary["id"], int), detail=str(boundary))

    # --------------------------------------------------- 4. state
    check("get_state по неизвестной задаче → null",
          server.get_state("task-none") is None)

    st1 = server.set_state("task-alpha", "modeteamlead", "сборка идёт",
                           ref="passport.md")
    check("set_state возвращает task и updated_ts",
          st1.get("task") == "task-alpha"
          and bool(st1.get("updated_ts")), detail=str(st1))

    got = server.get_state("task-alpha")
    check("get_state возвращает последнюю строку",
          got is not None and got["agent"] == "modeteamlead"
          and got["summary"] == "сборка идёт"
          and got["ref"] == "passport.md", detail=str(got))

    st2 = server.set_state("task-alpha", "modeverifier", "проверка пройдена")
    got2 = server.get_state("task-alpha")
    check("set_state перезаписывает состояние",
          st2["updated_ts"] >= st1["updated_ts"]
          and got2["agent"] == "modeverifier"
          and got2["summary"] == "проверка пройдена"
          and got2["ref"] is None, detail=str(got2))

    # --------------------------------------- 4a. append kind=state → state
    # Дефект живым тестом 29.10.2026: запись kind=state (id=8) не попадала
    # в таблицу state, get_state возвращал null.
    r_state = server.append_record(
        "task-delta", "modeteamlead", "state", "ok",
        "состояние из append-записи", ref="state.md:1")
    check("append kind=state возвращает id и ts",
          isinstance(r_state.get("id"), int) and r_state["id"] > 0
          and bool(r_state.get("ts")), detail=str(r_state))

    got3 = server.get_state("task-delta")
    check("append kind=state → get_state возвращает её",
          got3 is not None and got3["agent"] == "modeteamlead"
          and got3["summary"] == "состояние из append-записи"
          and got3["ref"] == "state.md:1", detail=str(got3))

    check("append kind=state пишет и строку в records",
          [row["kind"] for row in server.query_records(
              "task-delta", after_id=0)["records"]] == ["state"],
          detail=str(server.query_records("task-delta", after_id=0)))

    st3 = server.set_state("task-delta", "modeverifier", "set_state перезаписал")
    got4 = server.get_state("task-delta")
    check("set_state перезаписывает состояние после append kind=state",
          st3.get("task") == "task-delta" and bool(st3.get("updated_ts"))
          and got4 is not None and got4["agent"] == "modeverifier"
          and got4["summary"] == "set_state перезаписал"
          and got4["ref"] is None, detail=str(got4))

    # ------------------------------------- 5. конфиг ролей (этап раскатки)
    # Сервер поднялся на конфиге-файле (47 агентов), а не на пилотном
    # встроенном словаре (5 агентов mode-factory).
    check("модуль поднялся на конфиге-файле, а не на пилотном fallback",
          "tenderreviewer" in server.KIND_ALLOWED_AGENTS["verdict"]
          and server.KIND_ALLOWED_AGENTS["state"] != server.DEFAULT_ROLES["state"],
          detail=str(server.KIND_ALLOWED_AGENTS["verdict"]))

    valid_cfg = {
        "verdict": ["checker-a", "checker-b"],
        "finding": ["scout-a"],
        "fix": ["worker-a", "worker-a"],   # дубль схлопывается
        "done": ["worker-a"],
        "state": ["lead-a", "checker-a", "scout-a", "worker-a"],
        "decision": ["lead-a"],
    }
    cfg_path = os.path.join(TMP, "roles-valid.json")
    with open(cfg_path, "w", encoding="utf-8") as fh:
        json.dump(valid_cfg, fh, ensure_ascii=False)
    loaded = None
    try:
        loaded = server.load_roles(cfg_path)
    except ValueError as exc:
        check("валидный конфиг с kind=decision грузится", False, str(exc))
    if loaded is not None:
        check("валидный конфиг грузится, дубль агента схлопывается",
              loaded["fix"] == ("worker-a",)
              and loaded["verdict"] == ("checker-a", "checker-b")
              and loaded["state"] == ("lead-a", "checker-a", "scout-a",
                                      "worker-a")
              and loaded["decision"] == ("lead-a",),
              detail=str(loaded))

    # -------------------- 5a. kind=decision (ТЗ mode-journal-decisions-20261108)
    # Красный прогон до правки server.py: decision нет ни в KINDS, ни в
    # whitelist — проверки падают по существу (поля kind/agent), не по импорту.
    orig_roles = server.KIND_ALLOWED_AGENTS
    if loaded is not None:
        server.KIND_ALLOWED_AGENTS = loaded
    try:
        dec_ok = None
        try:
            dec_ok = server.append_record(
                "task-decision", "lead-a", "decision", "ok",
                "решение владельца: ledger в журнале",
                ref="docs/app-decisions.md:1")
        except ValueError as exc:
            check("лид lead-a пишет decision → запись", False, str(exc))
        if dec_ok is not None:
            check("лид lead-a пишет decision → запись {id, ts}",
                  isinstance(dec_ok.get("id"), int) and dec_ok["id"] > 0
                  and bool(dec_ok.get("ts")), detail=str(dec_ok))
        try:
            server.append_record(
                "task-decision", "worker-a", "decision", "ok", "x")
        except ValueError as exc:
            check("decision от рабочего worker-a → ошибка agent",
                  "agent" in str(exc), detail=str(exc))
        else:
            check("decision от рабочего worker-a → ошибка agent",
                  False, "ValueError не поднят")
        try:
            dec_rows = server.query_records(
                "task-decision", after_id=0, kind="decision")
        except ValueError as exc:
            check("query_records(kind=decision) работает", False, str(exc))
            dec_rows = None
        if dec_rows is not None:
            if dec_ok is not None:
                check("query_records(kind=decision) возвращает запись",
                      [row["id"] for row in dec_rows["records"]]
                      == [dec_ok["id"]]
                      and dec_rows["records"][0]["kind"] == "decision",
                      detail=str(dec_rows))
            else:
                check("query_records(kind=decision) возвращает запись",
                      False, "записи decision нет")
    finally:
        server.KIND_ALLOWED_AGENTS = orig_roles

    # Негативный тест ТЗ §3 на реальных ролях journal_roles.json.
    real_ok = None
    try:
        real_ok = server.append_record(
            "task-decision-real", "appteamlead", "decision", "ok",
            "решение владельца зафиксировано", ref="docs/app-decisions.md:1")
    except ValueError as exc:
        check("decision от appteamlead → {id, ts} (реальные роли)",
              False, str(exc))
    if real_ok is not None:
        check("decision от appteamlead → {id, ts} (реальные роли)",
              isinstance(real_ok.get("id"), int) and real_ok["id"] > 0
              and bool(real_ok.get("ts")), detail=str(real_ok))
    expect_value_error(
        "decision от appdeveloper → ошибка agent (реальные роли)", "agent",
        lambda: server.append_record(
            "task-decision-real", "appdeveloper", "decision", "ok", "x"))

    check("встроенный fallback (пилот) проходит валидацию структуры",
          server._validate_roles(server.DEFAULT_ROLES, "builtin")["state"]
          == server.DEFAULT_ROLES["state"])

    def write_cfg(name, payload):
        path = os.path.join(TMP, name)
        with open(path, "w", encoding="utf-8") as fh:
            if isinstance(payload, str):
                fh.write(payload)
            else:
                json.dump(payload, fh, ensure_ascii=False)
        return path

    expect_value_error("конфиг: нет kind=state", "kind",
                       lambda: server.load_roles(write_cfg(
                           "roles-missing.json",
                           {"verdict": ["a"], "finding": ["b"],
                            "fix": ["c"], "done": ["d"]})))
    expect_value_error("конфиг: неизвестный kind", "journal_roles",
                       lambda: server.load_roles(write_cfg(
                           "roles-unknown-kind.json",
                           {"verdict": ["a"], "finding": ["b"], "fix": ["c"],
                            "done": ["d"], "state": ["e"], "verdicts": ["f"]})))
    expect_value_error("конфиг: пустой список агентов", "journal_roles",
                       lambda: server.load_roles(write_cfg(
                           "roles-empty.json",
                           {"verdict": [], "finding": ["b"], "fix": ["c"],
                            "done": ["d"], "state": ["e"]})))
    expect_value_error("конфиг: агент не строка", "journal_roles",
                       lambda: server.load_roles(write_cfg(
                           "roles-bad-agent.json",
                           {"verdict": [42], "finding": ["b"], "fix": ["c"],
                            "done": ["d"], "state": ["e"]})))
    expect_value_error("конфиг: не словарь", "journal_roles",
                       lambda: server.load_roles(write_cfg(
                           "roles-list.json", ["verdict"])))
    expect_value_error("конфиг: невалидный JSON", "journal_roles",
                       lambda: server.load_roles(write_cfg(
                           "roles-broken.json", "{не json")))
    expect_value_error("конфиг: путь не существует", "journal_roles",
                       lambda: server.load_roles(
                           os.path.join(TMP, "roles-nope.json")))

    # Живая проверка whitelist: известный агент своего kind — ок;
    # известный агент чужого kind и полный неизвестный — ошибка поля agent.
    ok_known = server.append_record(
        "task-roles", "appresearcher", "finding", "ok", "донор найден")
    check("известный агент своего kind проходит (finding от appresearcher)",
          isinstance(ok_known.get("id"), int) and ok_known["id"] > 0,
          detail=str(ok_known))
    ok_worker = server.append_record(
        "task-roles", "appdeveloper", "fix", "ok", "сборка зелёная")
    ok_done = server.append_record(
        "task-roles", "modewriter", "done", "ok", "паспорт сдан")
    check("fix от appdeveloper и done от modewriter проходят",
          isinstance(ok_worker.get("id"), int)
          and isinstance(ok_done.get("id"), int),
          detail=f"{ok_worker} {ok_done}")
    expect_value_error("вердикт от разведчика (tenderscout) — ошибка agent",
                       "agent",
                       lambda: server.append_record(
                           "task-roles", "tenderscout", "verdict", "ok", "x"))
    expect_value_error("fix от проверяющего (sitereviewer) — ошибка agent",
                       "agent",
                       lambda: server.append_record(
                           "task-roles", "sitereviewer", "fix", "ok", "x"))
    expect_value_error("finding от проверяющего (appreviewer) — ошибка agent",
                       "agent",
                       lambda: server.append_record(
                           "task-roles", "appreviewer", "finding", "ok", "x"))
    expect_value_error("done от лида (appteamlead) — ошибка agent", "agent",
                       lambda: server.append_record(
                           "task-roles", "appteamlead", "done", "ok", "x"))
    expect_value_error("state от полного неизвестного (ghost) — ошибка agent",
                       "agent",
                       lambda: server.set_state("task-roles", "ghost", "x"))
    ok_state = server.append_record(
        "task-roles", "siteteamlead", "state", "ok",
        "лид любого режима пишет state (все агенты §2)")
    check("append kind=state от лида чужого режима проходит (state — все §2)",
          isinstance(ok_state.get("id"), int) and ok_state["id"] > 0,
          detail=str(ok_state))

    # --------------------------------- 6. триггеры append-only (records)
    raw = sqlite3.connect(str(server.DB_PATH))
    try:
        raw.execute(
            "UPDATE records SET summary = 'подделка' WHERE id = ?",
            (ok_known["id"],))
        raw.commit()
        check("UPDATE по records отклонён триггером", False,
              "UPDATE прошёл без ошибки")
    except sqlite3.IntegrityError as exc:
        check("UPDATE по records отклонён триггером",
              "append-only" in str(exc), detail=str(exc))
    finally:
        raw.rollback()

    try:
        raw.execute("DELETE FROM records WHERE id = ?", (ok_known["id"],))
        raw.commit()
        check("DELETE по records отклонён триггером", False,
              "DELETE прошёл без ошибки")
    except sqlite3.IntegrityError as exc:
        check("DELETE по records отклонён триггером",
              "append-only" in str(exc), detail=str(exc))
    finally:
        raw.rollback()

    kept = server.query_records("task-roles", after_id=0)
    check("записи уцелели после отклонённых UPDATE/DELETE",
          [row["id"] for row in kept["records"]]
          == [ok_known["id"], ok_worker["id"], ok_done["id"], ok_state["id"]],
          detail=str(kept))

    try:
        raw.execute(
            "UPDATE state SET summary = 'подделка' WHERE task = ?",
            ("task-roles",))
        raw.commit()
        check("UPDATE по state разрешён (upsert нужен)", True)
    except sqlite3.IntegrityError as exc:
        check("UPDATE по state разрешён (upsert нужен)", False, str(exc))
    finally:
        raw.rollback()
        raw.close()
    server.set_state("task-roles", "appteamlead", "обновление после raw")
    got5 = server.get_state("task-roles")
    check("set_state работает после триггеров (state не блокирован)",
          got5 is not None and got5["agent"] == "appteamlead"
          and got5["summary"] == "обновление после raw", detail=str(got5))

    # ------------------------------- 7. бюджет страниц и форма ответа
    eps_ids = []
    for i in range(5):
        row = server.append_record(
            "task-eps", "modewriter", "fix", "ok", f"правка этапа {i}")
        eps_ids.append(row["id"])

    page1 = server.query_records("task-eps", after_id=0, limit=2,
                                 with_meta=True)
    check("with_meta: первая страница — 2 записи, has_more, next_after_id",
          isinstance(page1, dict)
          and [row["id"] for row in page1["records"]] == eps_ids[:2]
          and page1["has_more"] is True
          and page1["next_after_id"] == eps_ids[1],
          detail=str(page1))

    page2 = server.query_records("task-eps", after_id=page1["next_after_id"],
                                 limit=2, with_meta=True)
    check("with_meta: продолжение с next_after_id — следующие 2",
          [row["id"] for row in page2["records"]] == eps_ids[2:4]
          and page2["has_more"] is True
          and page2["next_after_id"] == eps_ids[3],
          detail=str(page2))

    page3 = server.query_records("task-eps", after_id=page2["next_after_id"],
                                 limit=2, with_meta=True)
    check("with_meta: хвост — 1 запись, has_more=false, next=null",
          [row["id"] for row in page3["records"]] == [eps_ids[4]]
          and page3["has_more"] is False
          and page3["next_after_id"] is None,
          detail=str(page3))

    full_meta = server.query_records("task-eps", after_id=0, limit=50,
                                     with_meta=True)
    check("with_meta: limit больше остатка — всё и has_more=false",
          [row["id"] for row in full_meta["records"]] == eps_ids
          and full_meta["has_more"] is False
          and full_meta["next_after_id"] is None,
          detail=str(full_meta))

    meta_kind = server.query_records("task-eps", after_id=0, kind="done",
                                     limit=2, with_meta=True)
    check("with_meta уважает фильтр kind",
          meta_kind["records"] == [] and meta_kind["has_more"] is False,
          detail=str(meta_kind))

    plain = server.query_records("task-eps", after_id=0, limit=50)
    check("with_meta=false — тот же объект (форма ответа одна)",
          isinstance(plain, dict)
          and set(plain) == {"records", "has_more", "next_after_id"}
          and [row["id"] for row in plain["records"]] == eps_ids,
          detail=str(plain))

    plain_short = server.query_records("task-eps", after_id=0, limit=2)
    check("with_meta=false уважает limit (has_more/next_after_id)",
          [row["id"] for row in plain_short["records"]] == eps_ids[:2]
          and plain_short["has_more"] is True
          and plain_short["next_after_id"] == eps_ids[1],
          detail=str(plain_short))

    expect_value_error("with_meta: не булево — ошибка", "with_meta",
                       lambda: server.query_records(
                           "task-eps", after_id=0, with_meta="да"))

    # --------------------------------- 8. идемпотентность append_record
    # ТЗ mode-journal-dedup-20261031: повтор пачки записей после отказа
    # валидации у соседней записи не должен дублировать уже записанное.
    d1 = server.append_record(
        "task-dedup", "modewriter", "fix", "ok",
        "идентичная запись пачки", ref="server.py:300")
    d2 = server.append_record(
        "task-dedup", "modewriter", "fix", "ok",
        "идентичная запись пачки", ref="server.py:300")
    check("повтор идентичной записи: тот же id, deduplicated=true",
          d2["id"] == d1["id"]
          and d2.get("deduplicated") is True
          and d1.get("deduplicated") is False,
          detail=f"{d1} {d2}")
    dedup_rows = server.query_records("task-dedup", after_id=0)
    check("после повтора в журнале одна запись",
          [row["id"] for row in dedup_rows["records"]] == [d1["id"]],
          detail=str(dedup_rows))

    g1 = server.append_record(
        "task-dedup-gate", "modeverifier", "verdict", "ok",
        "гейт не схлопывается", gate=1)
    g2 = server.append_record(
        "task-dedup-gate", "modeverifier", "verdict", "ok",
        "гейт не схлопывается", gate=1)
    check("две одинаковые gate=1 записи — два разных id",
          g1["id"] != g2["id"] and g2.get("deduplicated") is False,
          detail=f"{g1} {g2}")
    gate_rows = server.query_records("task-dedup-gate", after_id=0)
    check("обе gate-записи в базе",
          len(gate_rows["records"]) == 2, detail=str(gate_rows))

    rf1 = server.append_record(
        "task-dedup-ref", "modewriter", "fix", "ok",
        "одинаковый summary", ref="a.md:1")
    rf2 = server.append_record(
        "task-dedup-ref", "modewriter", "fix", "ok",
        "одинаковый summary", ref="b.md:1")
    check("одинаковый summary, другой ref — два разных id",
          rf1["id"] != rf2["id"] and rf2.get("deduplicated") is False,
          detail=f"{rf1} {rf2}")

    w1 = server.append_record(
        "task-dedup-window", "modewriter", "fix", "ok", "окно истекло")
    saved_window = server.DEDUP_WINDOW_SEC
    server.DEDUP_WINDOW_SEC = 0  # подмена окна: запись сразу «старше» окна
    try:
        w2 = server.append_record(
            "task-dedup-window", "modewriter", "fix", "ok", "окно истекло")
    finally:
        server.DEDUP_WINDOW_SEC = saved_window
    check("после истечения окна (DEDUP_WINDOW_SEC=0) — новый id",
          w2["id"] > w1["id"] and w2.get("deduplicated") is False,
          detail=f"{w1} {w2}")

    # Находка 2389: дедуп state-записи обновляет updated_ts в state.
    s1 = server.append_record(
        "task-dedup-state", "modewriter", "state", "ok",
        "подтверждение состояния при дедупе", ref="server.py:370")
    check("первая state-запись — не дубль",
          s1.get("deduplicated") is False, detail=str(s1))
    # Отматываем updated_ts в прошлое: вторая точность _now() не дала бы
    # строгого неравенства в пределах одной секунды.
    old_ts = "2000-01-01T00:00:00+00:00"
    raw_state = sqlite3.connect(str(server.DB_PATH))
    try:
        raw_state.execute(
            "UPDATE state SET updated_ts = ? WHERE task = ?",
            (old_ts, "task-dedup-state"))
        raw_state.commit()
    finally:
        raw_state.close()
    s2 = server.append_record(
        "task-dedup-state", "modewriter", "state", "ok",
        "подтверждение состояния при дедупе", ref="server.py:370")
    got_state = server.get_state("task-dedup-state")
    check("повтор идентичной kind=state: тот же id, deduplicated=true",
          s2["id"] == s1["id"] and s2.get("deduplicated") is True,
          detail=f"{s1} {s2}")
    check("при дедупе kind=state updated_ts строго больше прежнего",
          isinstance(got_state, dict)
          and got_state.get("updated_ts", "") > old_ts,
          detail=str(got_state))
    state_rows = server.query_records("task-dedup-state", after_id=0)
    check("после повтора state в журнале одна запись",
          [row["id"] for row in state_rows["records"]] == [s1["id"]],
          detail=str(state_rows))

    # Находка 2390: ts исходной записи в будущем (сдвиг часов) — вне окна,
    # повтор не дедуплицируется. Вставляем запись с будущим ts напрямую:
    # триггер records_no_update запрещает UPDATE существующей строки.
    future_ts = "2099-01-01T00:00:00+00:00"
    raw_conn = sqlite3.connect(str(server.DB_PATH))
    try:
        cur = raw_conn.execute(
            "INSERT INTO records (ts, task, agent, kind, status, summary,"
            " ref, next, gate) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (future_ts, "task-dedup-future", "modewriter", "fix", "ok",
             "запись с ts в будущем", "server.py:194", None, None))
        future_id = cur.lastrowid
        raw_conn.commit()
    finally:
        raw_conn.close()
    f2 = server.append_record(
        "task-dedup-future", "modewriter", "fix", "ok",
        "запись с ts в будущем", ref="server.py:194")
    check("ts в будущем — вне окна дедупа: повтор даёт новый id",
          f2["id"] != future_id and f2.get("deduplicated") is False,
          detail=f"future_id={future_id} {f2}")


def _concurrent_worker(idx, start_event, out_queue):
    import server as srv  # модуль дочернего процесса уже инициализирован
    start_event.wait(15)
    try:
        res = srv.append_record(
            "task-conc", "modewriter", "fix", "ok",
            f"конкурентная запись {idx}")
        out_queue.put(("ok", res["id"]))
    except Exception as exc:  # noqa: BLE001
        out_queue.put(("err", repr(exc)))


def run_concurrency():
    ctx = mp.get_context("spawn")
    start_event = ctx.Event()
    out_queue = ctx.Queue()
    procs = [ctx.Process(target=_concurrent_worker,
                         args=(i, start_event, out_queue))
             for i in (1, 2)]
    for p in procs:
        p.start()
    start_event.set()
    results = []
    try:
        for _ in procs:
            results.append(out_queue.get(timeout=60))
    except Exception as exc:  # noqa: BLE001
        check("конкурентные вставки: ответы процессов", False, repr(exc))
    for p in procs:
        p.join(timeout=60)
    check("конкурентные процессы завершились",
          all(not p.is_alive() and p.exitcode == 0 for p in procs),
          detail=str([p.exitcode for p in procs]))

    ok_ids = [payload for kind, payload in results if kind == "ok"]
    check("две конкурентные вставки из двух процессов → обе записи",
          len(ok_ids) == 2 and len(set(ok_ids)) == 2,
          detail=f"results={results}")

    conc_rows = server.query_records("task-conc", after_id=0)
    check("обе конкурентные записи в базе",
          len(conc_rows["records"]) == 2
          and sorted(row["id"] for row in conc_rows["records"]) == sorted(ok_ids),
          detail=str([(row["id"], row["summary"])
                      for row in conc_rows["records"]]))


def _dedup_concurrent_worker(idx, start_event, out_queue):
    import server as srv  # модуль дочернего процесса уже инициализирован
    start_event.wait(15)
    try:
        # Индекс НЕ попадает в запись: оба процесса пишут ОДИНАКОВУЮ запись.
        res = srv.append_record(
            "task-conc-dedup", "modewriter", "fix", "ok",
            "идентичная конкурентная запись", ref="server.py:322")
        out_queue.put(("ok", res["id"], res.get("deduplicated")))
    except Exception as exc:  # noqa: BLE001
        out_queue.put(("err", repr(exc), None))


def run_dedup_concurrency():
    ctx = mp.get_context("spawn")
    start_event = ctx.Event()
    out_queue = ctx.Queue()
    procs = [ctx.Process(target=_dedup_concurrent_worker,
                         args=(i, start_event, out_queue))
             for i in (1, 2)]
    for p in procs:
        p.start()
    start_event.set()
    results = []
    try:
        for _ in procs:
            results.append(out_queue.get(timeout=60))
    except Exception as exc:  # noqa: BLE001
        check("конкурентные идентичные: ответы процессов", False, repr(exc))
    for p in procs:
        p.join(timeout=60)
    check("конкурентные идентичные: процессы завершились",
          all(not p.is_alive() and p.exitcode == 0 for p in procs),
          detail=str([p.exitcode for p in procs]))

    ok_ids = [payload for kind, payload, _flag in results if kind == "ok"]
    check("два процесса пишут идентичную запись → оба получают один id",
          len(ok_ids) == 2 and len(set(ok_ids)) == 1,
          detail=f"results={results}")

    dedup_rows = server.query_records("task-conc-dedup", after_id=0)
    check("в базе одна идентичная конкурентная запись",
          len(dedup_rows["records"]) == 1
          and dedup_rows["records"][0]["id"] == ok_ids[0],
          detail=str([(row["id"], row["summary"])
                      for row in dedup_rows["records"]]))


# --- ТЗ mode-tz-readable: тул tz_check ------------------------------------
# Pytest-кейсы (pytest test_journal.py -q): прямые вызовы server.tz_check.
# В __main__ они не входят — standalone-прогон их не запускает.

FIXTURES_DIR = os.environ.get("JOURNAL_FIXTURES") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")


def _read_fixture(name):
    with open(os.path.join(FIXTURES_DIR, name), encoding="utf-8") as fh:
        return fh.read()


def test_tz_check_pass_fixture_ok_true():
    result = server.tz_check(_read_fixture("tz-pass.md"))
    assert result["ok"] is True, result
    assert result["missing"] == [], result
    assert result["counter"] is True, result


def test_tz_check_bad_trace_numbers_ok_false_with_code():
    result = server.tz_check(_read_fixture("tz-bad-trace-numbers.md"))
    assert result["ok"] is False, result
    assert any("трассировка-номер" in code for code in result["missing"]), result


def test_tz_check_counter_false_without_journal_task():
    # Фикстура tz-pass несёт Journal task (решение лида 41506), поэтому
    # негативный случай — текст без ключа.
    result = server.tz_check("Текст без ключа журнала и без блоков ТЗ.")
    assert result["counter"] is False, result


def test_tz_check_counter_true_with_journal_task():
    text = _read_fixture("tz-pass.md") + "\nJournal task: mode-x; after_id: 42\n"
    result = server.tz_check(text)
    assert result["counter"] is True, result


def test_tz_check_too_large():
    result = server.tz_check("a" * (server.TZ_CHECK_MAX_BYTES + 1))
    assert result == {"ok": False, "reason": "too_large"}, result


def test_tz_check_node_not_found(monkeypatch):
    monkeypatch.setattr(server, "NODE", r"C:\no-such-dir\node-not-found.exe")
    result = server.tz_check("text")
    assert result == {"ok": False, "reason": "node_not_found"}, result


if __name__ == "__main__":
    run_checks()
    run_concurrency()
    run_dedup_concurrency()
    print(f"ИТОГ: pass={PASS} fail={FAIL} db={os.environ['JOURNAL_DB']}")
    shutil.rmtree(TMP, ignore_errors=True)
    sys.exit(1 if FAIL else 0)
