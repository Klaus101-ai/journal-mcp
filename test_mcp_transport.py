"""Регресс-тест транспорта journal-mcp: stdio, один content-элемент.

Дефект 30.10.2026: MCP-инструмент query_records был аннотирован `-> list`;
FastMCP раскладывал список на отдельный ContentBlock на элемент, клиент
склеивал их в одну строку — JSON.parse падал. Фикс: ответ всегда объект
{records, has_more, next_after_id} (dict → structuredContent).

Тест поднимает сервер по stdio в отдельном процессе (env JOURNAL_DB —
временная папка), пишет 3 записи и вызывает query_records БЕЗ with_meta;
проверяет: (а) один content-элемент (не 3), (б) json.loads(content[0].text)
— dict с ключами records/has_more/next_after_id и 3 записями,
(в) structuredContent — обязателен (dict с теми же ключами и 3 записями,
идентичен content[0].text): аннотация `-> dict[str, Any]` даёт outputSchema,
условных «если не null» веток в тесте нет.
Без сети и без живого opencode. Завершается сам; exit 0 — всё зелёное.
"""

import asyncio
import json
import os
import shutil
import sys
import tempfile

# Консоль Windows (cp1251) не печатает кириллицу — вывод в UTF-8.
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

SERVER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "server.py")


async def main() -> int:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    tmp = tempfile.mkdtemp(prefix="journal-mcp-transport-")
    env = dict(os.environ, JOURNAL_DB=os.path.join(tmp, "journal.db"))
    params = StdioServerParameters(
        command=sys.executable, args=["-X", "utf8", SERVER], env=env)
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()

                for i in range(3):
                    res = await session.call_tool(
                        "append_record",
                        {"task": "task-transport", "agent": "modewriter",
                         "kind": "fix", "status": "ok",
                         "summary": f"запись транспорта {i}"})
                    assert not res.isError, f"append_record {i} упал: {res}"

                # Вызов БЕЗ with_meta — тот, что раньше ломал клиента.
                res = await session.call_tool(
                    "query_records", {"task": "task-transport", "after_id": 0})
                assert not res.isError, f"query_records упал: {res}"

                print(f"[info] content-элементов: {len(res.content)}")
                if len(res.content) != 1:
                    print(f"[FAIL] ожидался ОДИН content-элемент,"
                          f" получено {len(res.content)}")
                    return 1

                payload = json.loads(res.content[0].text)
                if not isinstance(payload, dict):
                    print(f"[FAIL] json.loads дал {type(payload)},"
                          f" ожидался dict")
                    return 1

                keys_ok = set(payload) == {"records", "has_more",
                                           "next_after_id"}
                if not keys_ok:
                    print(f"[FAIL] ключи {sorted(payload)};"
                          f" ожидались records/has_more/next_after_id")
                    return 1

                recs = payload["records"]
                if not (isinstance(recs, list) and len(recs) == 3):
                    print(f"[FAIL] records: ожидался список из 3,"
                          f" получено {recs!r}")
                    return 1

                if payload["has_more"] is not False:
                    print(f"[FAIL] has_more: {payload['has_more']!r},"
                          f" ожидался False")
                    return 1

                # structuredContent обязателен: аннотация dict[str, Any]
                # даёт outputSchema (builtin dict — model=None, всегда null).
                sc = getattr(res, "structuredContent", None)
                if not isinstance(sc, dict):
                    print(f"[FAIL] structuredContent отсутствует или не dict:"
                          f" {sc!r} — ожидался объект ответа")
                    return 1
                if set(sc) != {"records", "has_more", "next_after_id"}:
                    print(f"[FAIL] structuredContent ключи {sorted(sc)};"
                          f" ожидались records/has_more/next_after_id")
                    return 1
                if not (isinstance(sc.get("records"), list)
                        and len(sc["records"]) == 3):
                    print(f"[FAIL] structuredContent.records: ожидался список"
                          f" из 3, получено {sc.get('records')!r}")
                    return 1
                if sc != payload:
                    print(f"[FAIL] structuredContent != JSON из"
                          f" content[0].text: {sc!r} != {payload!r}")
                    return 1

                print("[ok]   один content-элемент")
                print("[ok]   json.loads → dict с records/has_more/"
                      "next_after_id, 3 записи")
                print("[ok]   structuredContent — dict (НЕ null): ключи"
                      " records/has_more/next_after_id, 3 записи, =="
                      " content[0].text")
                print("ИТОГ: pass=5 fail=0 (транспорт stdio)")
                return 0
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
