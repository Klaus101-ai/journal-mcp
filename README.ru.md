[English](README.md) · **Русский**

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/gitshow/banner-dark.svg">
  <img src="assets/gitshow/banner-light.svg" alt="Баннер journal-mcp: журнал только на добавление, паспорта задач с гейтами и индекс документов в одном блокноте SQLite" width="800">
</picture>

# journal-mcp

**Ваши агенты забывают. Блокнот помнит.**

Один блокнот на SQLite: каждый шаг записан, ничего не переписано.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](requirements.txt)
[![Tools: 20](https://img.shields.io/badge/tools-20-blue.svg)](#журнал)

![Реальный вывод test_mcp_transport.py: пять проверок проходят на живом круге stdio против сервера](assets/gitshow/demo.png)

## Зачем блокнот

Агент открывает сессию с пустым контекстом. Ему нужно знать, что сделал прошлый агент, какое решение принял владелец и совпадает ли спека на диске с той, что утвердили. Сейчас он заново читает отчёты и спеки или начинает угадывать.

Журнал отвечает на эти три вопроса строками в SQLite. Строка на каждое действие, паспорт на каждую задачу, строка индекса на каждый документ. Следующая сессия читает строку вместо отчёта, и восстанавливать, почему работа пошла именно так, не приходится.

Запись заодно разводит авторство. Решение лежит в журнале цитатой владельца, находка агента — отдельной строкой со своим видом. Одно в другое больше не сливается.

## Что вы получаете

- **Каждый шаг переживает сессию.** Триггеры SQLite отклоняют `UPDATE` и `DELETE` по таблице `records`, поэтому единственная запись — новая строка (`server.py:174-179`).
- **Повтор не пишет дважды.** Тот же `append_record` внутри 900 секунд возвращает первый id с `deduplicated: true`; записи гейтов не схлопываются никогда (`server.py:151`, `server.py:405-415`).
- **Продолжаете с последней строки, а не со всей истории.** `get_state` отдаёт текущее состояние задачи, а `query_records(after_id=…)` — только то, что записали после прошлого визита (`server.py:624-641`).
- **Решение остаётся словами владельца.** Версии паспорта неизменяемы и несут SHA256; гейт 1 и гейт 2 не закрываются без непустой цитаты (`passport_store.py:5`, `passport_store.py:785-796`).
- **Видно, что документ изменился, без его открытия.** `doc_verify` считает хеш файла на диске, сравнивает с зарегистрированным SHA256 и отвечает `ok`, `drift`, `missing` или `unknown` (`document_store.py:664-712`).

## Быстрый старт

```bash
git clone https://github.com/Klaus101-ai/journal-mcp ~/journal-mcp && cd ~/journal-mcp
pip install -r requirements.txt && python server.py
```

Сервер говорит по MCP через stdio и завершается вместе с клиентом. Единственная зависимость — `mcp<2` (`requirements.txt:1`).

## Подключение MCP-клиента

```json
{
  "mcpServers": {
    "journal": {
      "command": "python",
      "args": ["C:\\Users\\you\\journal-mcp\\server.py"],
      "env": {
        "JOURNAL_DB": "C:\\Users\\you\\journal-mcp\\journal.db",
        "PASSPORT_DB": "C:\\Users\\you\\journal-mcp\\passport.db",
        "DOCUMENTS_DB": "C:\\Users\\you\\journal-mcp\\documents.db",
        "JOURNAL_ROLES": "C:\\Users\\you\\journal-mcp\\journal_roles.json"
      }
    }
  }
}
```

Пути выписаны целиком, потому что `~` не разворачивает никто: `server.py:47` читает `JOURNAL_DB` буквально, а `expanduser` в `*.py` папки не вызывается. Для POSIX пишите `/home/you/journal-mcp/server.py`, для Windows — `C:\\Users\\you\\journal-mcp\\server.py`.

`JOURNAL_DB` указывает на файл журнала, `PASSPORT_DB` и `DOCUMENTS_DB` — на две соседние базы. По умолчанию все три лежат в папке `.journal-mcp` в домашнем каталоге на машине, где запущен сервер (`server.py:46`, `passport_store.py:45`, `document_store.py:46`); задайте переменные, если данные нужны в другом месте. `JOURNAL_ROLES` задаёт список «вид записи → агент»; без переменной сервер ищет `journal_roles.json` рядом с `server.py`, а потом берёт встроенный список (`server.py:56-136`). Соединения работают с `journal_mode=WAL` и `busy_timeout=5000` (`server.py:215-221`); на ошибку `SQLITE_BUSY` или `locked` даётся не больше двух повторов (`server.py:145`, `server.py:240-246`).

## Журнал

Пять инструментов ведут журнал и отвечают на вопросы о задаче (`server.py:597-667`):

| инструмент | принимает | возвращает |
|---|---|---|
| `append_record` | `task, agent, kind, status, summary`, необязательные `ref, next, gate` | `{id, ts, deduplicated}` |
| `query_records` | `task`, необязательные `after_id, kind, limit` | `{records, has_more, next_after_id}` |
| `get_state` | `task` | последнюю строку состояния или `null` |
| `set_state` | `task, agent, summary`, необязательный `ref` | `{task, updated_ts}` |
| `tz_check` | текст пакета врат ТЗ | `{ok, missing, counter}` или отказ с `reason` |

Шесть видов: `verdict`, `finding`, `fix`, `done`, `state`, `decision`. Три статуса: `ok`, `fail`, `not_checked`. Лимиты полей: `summary` 350 символов, `next` 160, `ref` 600; ошибка называет поле, фактическую длину и лимит (`server.py:142-144`).

Сервер проверяет таблицу «вид записи → агент»: вердикты пишут проверяющие, `fix` и `done` — тот, кто делал работу, `decision` — лид режима. Матрица лежит в [docs/roles.md](docs/roles.md).

Гейт — событие, а не обновление поля. Две записи `gate=1` дают две строки. Проверка дубля и вставка идут одной транзакцией `BEGIN IMMEDIATE`, поэтому два процесса с одинаковой записью оставляют одну строку (`server.py:227-236`).

`tz_check` прогоняет пакет врат до того, как его увидит проверяющий, и возвращает `{ok, missing, counter}`; работает только на чтение и ничего не пишет (`server.py:655-667`). Ему нужны Node.js и скрипт проверки врат на той же машине: Node берётся из `PATH` или `NODE_BIN`, скрипт — из `TZ_CORE` или `.config/opencode/scripts/tz-pregate-core.mjs` в домашнем каталоге (`server.py:51-52`). Нет Node.js — возвращает `{ok: false, reason: "node_not_found"}`. Node.js есть, скрипта нет — проверка завершается без JSON, и инструмент возвращает `{ok: false, reason: "core_output_invalid", code: 1}` (`server.py:563-580`).

## Паспорта

Паспорт — договор по задаче: восемь фиксированных разделов, неизменяемые версии, два гейта владельца (`passport_store.py:50-61`).

- Пишут `passport_create`, `passport_set_section` и `passport_set_sections`. Читают `passport_get`, `passport_status`, `passport_diff`, `passport_list` и `passport_export`. Гейт фиксирует `passport_gate` (`passport_store.py:974-984`).
- Версия застывает при записи. Любая правка создаёт новую версию с новым SHA256, статус гейта не переносится.
- Статус: `draft`, `gate1`, `gate2` или `rejected`. Отклонённая версия закрыта: следующий гейт по ней отказывает (`passport_store.py:17-20`).
- Гейт 1 требует восемь непустых разделов и тело не длиннее 120 строк. Гейт 2 требует одобренный гейт 1 на той же версии. Цитата обязательна и ограничена 2000 символами, источник — 300 (`passport_store.py:119-121`, `passport_store.py:785-796`).
- Паспорт принадлежит режиму: пишет писатель этого режима, гейтит его лид. В таблице режимов 18 записей (`passport_store.py:73-94`).

`passport_export` собирает markdown-снимок только в чат. Аргумент с путём отклоняется; поля `path` и `agent` остались в схеме ради совместимости.

## Индекс документов

Шесть инструментов ведут документы, тела остаются на диске (`document_store.py:735-742`): `doc_register`, `doc_list`, `doc_status`, `doc_link`, `doc_set_status`, `doc_verify`.

- `doc_register` хранит путь, задачу, вид, владельца, статус и SHA256 сырых байтов. Повторная регистрация того же содержимого ничего не меняет и отвечает `deduplicated: true`.
- Статус: `draft`, `review`, `approved` или `superseded`, переходы фиксированы (`document_store.py:57-68`); шаг `review→approved` отказывает, если агент не входит в список `verdict` (`document_store.py:374-379`, вызов — `document_store.py:645-646`).
- Новая версия утверждённого документа возвращает его в `draft`: утверждённая редакция устарела.
- `versions` и `links` только на добавление: триггеры отклоняют `UPDATE` и `DELETE` (`document_store.py:112-121`).
- `doc_link` сверяет id записи с базой журнала и отказывает, если та недоступна (`document_store.py:715-732`).

`doc_verify` с путём возвращает `{path, status, expected_sha8, actual_sha8}`. Без пути — сводку по всем документам вне `superseded`: `{checked, count, ok, drift, missing, unknown}` (`document_store.py:664-691`).

Роли берутся из того же списка. `owner` и `agent` заявляет вызывающий, сервер проверяет членство в роли, а не личность. Если файл ролей недоступен, операции с ролью отказывают, а `doc_list`, `doc_status` и `doc_verify` продолжают работать.

## Границы

Сервер работает локально через stdio, на одной машине, поверх одной папки SQLite. Отсюда и пределы:

- Один писатель за раз. SQLite выстраивает записи в очередь, с двумя повторами и таймаутом пять секунд; это потолок.
- Доверенные вызывающие. Роли — заявление, а не аутентификация. Ставьте сервер за свой контроль доступа.
- Поиск по задаче, виду и `after_id`. Поиска внутри текста записей пока нет; `query_records` фильтрует задачу и вид (`server.py:624-635`).
- Точного учёта токенов нет. Любая цифра, посчитанная по индексу, — оценка.

## Тесты

```bash
python -m py_compile server.py passport_store.py document_store.py
python -X utf8 test_passport_store.py
python -X utf8 test_document_store.py
python -X utf8 test_journal.py
python -X utf8 test_mcp_transport.py
python -m unittest -v test_server_validation
```

`test_mcp_transport.py` открывает настоящее stdio-соединение с сервером и проверяет форму ответа от начала до конца. Каждый тест собирает временную базу и живой журнал не трогает. Набор идёт на Python 3.12.

## Лицензия

MIT, см. [LICENSE](LICENSE). Copyright (c) 2026 Klaus101-ai.

---

[English version](README.md)
