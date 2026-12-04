**English** · [Русский](README.ru.md)

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/gitshow/banner-dark.svg">
  <img src="assets/gitshow/banner-light.svg" alt="journal-mcp banner: an append-only journal, gated task passports and a document index in one SQLite notebook" width="800">
</picture>

# journal-mcp

**Your agents forget. The notebook remembers.**

One SQLite notebook: every step written down, nothing rewritten.

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/python-3.12-blue.svg)](requirements.txt)
[![Tools: 20](https://img.shields.io/badge/tools-20-blue.svg)](#the-journal)

![Real output of test_mcp_transport.py: five checks pass over a live stdio round trip against the server](assets/gitshow/demo.png)

## Why a notebook

An agent opens a session with an empty context. It needs to know what the last agent did, which decision the owner made, and whether the spec on disk still matches the one that was approved. Today it reads reports and specs again, or starts guessing.

The journal answers those three questions with rows in SQLite. One row per action, one passport per task, one index row per document. The next session reads the row instead of the report, and nobody has to reconstruct why the work went one way.

That record also settles attribution. A decision in the journal carries the owner's words as a quote; an agent's finding sits in a separate row with its own kind. The two no longer blur into the same prose.

## What you get

- **Every step survives the session.** SQLite triggers refuse `UPDATE` and `DELETE` on `records`, so the only write is a new row (`server.py:174-179`).
- **A retry does not write twice.** An identical `append_record` inside 900 seconds returns the first id with `deduplicated: true`; gate records are never collapsed (`server.py:151`, `server.py:405-415`).
- **You resume from the last row, not the whole history.** `get_state` returns the task's current state, and `query_records` with `after_id` returns only what was written since the last visit (`server.py:624-641`).
- **A decision stays in the owner's words.** Passport versions are immutable and carry a SHA256; gate 1 and gate 2 refuse to close without a non-empty quote (`passport_store.py:5`, `passport_store.py:785-796`).
- **You learn that a document changed without opening it.** `doc_verify` hashes the file on disk, compares it with the registered SHA256 and answers `ok`, `drift`, `missing` or `unknown` (`document_store.py:664-712`).

## Quick start

```bash
git clone https://github.com/Klaus101-ai/journal-mcp ~/journal-mcp && cd ~/journal-mcp
pip install -r requirements.txt && python server.py
```

The server speaks MCP over stdio and exits when the client disconnects. `mcp<2` is the only dependency (`requirements.txt:1`).

## Connect an MCP client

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

The paths are spelled out in full because nothing expands `~`: `server.py:47` reads `JOURNAL_DB` exactly as written, and no `*.py` in the folder calls `expanduser`. On POSIX use `/home/you/journal-mcp/server.py`; on Windows, `C:\\Users\\you\\journal-mcp\\server.py`.

`JOURNAL_DB` points at the journal file, `PASSPORT_DB` and `DOCUMENTS_DB` at the two companion databases. All three default to files in the `.journal-mcp` folder of the home directory on the machine running the server (`server.py:46`, `passport_store.py:45`, `document_store.py:46`); set the variables when the data belongs elsewhere. `JOURNAL_ROLES` names the kind-to-agent whitelist; without it the server looks for `journal_roles.json` next to `server.py` and falls back to a built-in list (`server.py:56-136`). Connections run with `journal_mode=WAL` and `busy_timeout=5000` (`server.py:215-221`); a `SQLITE_BUSY` or `locked` error is retried, two attempts at most (`server.py:145`, `server.py:240-246`).

## The journal

Five tools keep the journal and answer questions about a task (`server.py:597-667`):

| tool | takes | returns |
|---|---|---|
| `append_record` | `task, agent, kind, status, summary`, optional `ref, next, gate` | `{id, ts, deduplicated}` |
| `query_records` | `task`, optional `after_id, kind, limit` | `{records, has_more, next_after_id}` |
| `get_state` | `task` | the last state row or `null` |
| `set_state` | `task, agent, summary`, optional `ref` | `{task, updated_ts}` |
| `tz_check` | a spec gate package as text | `{ok, missing, counter}` or a refusal with `reason` |

Six kinds: `verdict`, `finding`, `fix`, `done`, `state`, `decision`. Three statuses: `ok`, `fail`, `not_checked`. Field limits are `summary` 350 characters, `next` 160 and `ref` 600; an error names the field, the actual length and the limit (`server.py:142-144`).

The server checks the kind-to-agent whitelist: verdicts come from reviewers, `fix` and `done` from the agent that did the work, `decision` from a mode lead. The matrix lives in [docs/roles.md](docs/roles.md).

A gate is an event, not a field update. Two `gate=1` writes produce two rows. Duplicate detection and the insert share one `BEGIN IMMEDIATE` transaction, so two processes writing the same record still leave one row (`server.py:227-236`).

`tz_check` runs the gate-package checker before a reviewer sees the spec and returns `{ok, missing, counter}`; it is read-only and writes nothing (`server.py:655-667`). It needs Node.js and the gate-check script on the same machine: Node comes from `PATH` or `NODE_BIN`, the script from `TZ_CORE` or `.config/opencode/scripts/tz-pregate-core.mjs` in the home directory (`server.py:51-52`). With no Node.js it returns `{ok: false, reason: "node_not_found"}`. With Node.js but no script, the checker exits without JSON and the tool returns `{ok: false, reason: "core_output_invalid", code: 1}` (`server.py:563-580`).

## Passports

A passport is the task contract: eight fixed sections, immutable versions, two owner gates (`passport_store.py:50-61`).

- `passport_create`, `passport_set_section` and `passport_set_sections` write. `passport_get`, `passport_status`, `passport_diff`, `passport_list` and `passport_export` read. `passport_gate` records a gate (`passport_store.py:974-984`).
- A version freezes when written. Any edit creates a new version with a new SHA256, and the gate status does not carry over.
- Status is `draft`, `gate1`, `gate2` or `rejected`. A rejected version is closed: the next gate on it is refused (`passport_store.py:17-20`).
- Gate 1 needs all eight sections non-empty and a body of at most 120 lines. Gate 2 needs an approved gate 1 on the same version. The quote is required and capped at 2000 characters, the source at 300 (`passport_store.py:119-121`, `passport_store.py:785-796`).
- A passport belongs to a mode: that mode's writer writes, that mode's lead gates. The mode table has 18 entries (`passport_store.py:73-94`).

`passport_export` builds a markdown snapshot for the chat only. A file argument is refused; the `path` and `agent` fields remain in the schema for compatibility.

## The document index

Six tools track documents while the bodies stay on disk (`document_store.py:735-742`): `doc_register`, `doc_list`, `doc_status`, `doc_link`, `doc_set_status`, `doc_verify`.

- `doc_register` stores path, task, kind, owner, status and the SHA256 of the raw bytes. Registering unchanged content is a no-op with `deduplicated: true`.
- Status is `draft`, `review`, `approved` or `superseded`, with fixed transitions (`document_store.py:57-68`); the `review→approved` step is refused unless the agent sits in the `verdict` list (`document_store.py:374-379`, called at `document_store.py:645-646`).
- A new version of an `approved` document returns it to `draft`, because the approved revision is now stale.
- `versions` and `links` are append-only: triggers refuse `UPDATE` and `DELETE` (`document_store.py:112-121`).
- `doc_link` checks the journal id against the journal database and fails closed when that database is unreachable (`document_store.py:715-732`).

`doc_verify` with a path returns `{path, status, expected_sha8, actual_sha8}`. Without a path it summarises every document outside `superseded`: `{checked, count, ok, drift, missing, unknown}` (`document_store.py:664-691`).

Roles come from the same whitelist. `owner` and `agent` are declared by the caller, and the server checks membership, not identity. A missing roles file blocks role-bound calls; `doc_list`, `doc_status` and `doc_verify` keep working.

## Scope

The server runs locally over stdio, on one machine, over one SQLite folder. That boundary decides what it fits:

- One writer at a time. SQLite serialises writes, with two retries and a five second busy timeout; that is the ceiling.
- Trusted callers. Roles are declarations, not authentication. Put the server behind your own access control.
- Lookup by task, kind and `after_id`. Searching inside record text is not implemented yet; `query_records` filters on the task and the kind (`server.py:624-635`).
- No exact token accounting. Any token figure you compute from the index is an estimate.

## Tests

```bash
python -m py_compile server.py passport_store.py document_store.py
python -X utf8 test_passport_store.py
python -X utf8 test_document_store.py
python -X utf8 test_journal.py
python -X utf8 test_mcp_transport.py
python -m unittest -v test_server_validation
```

`test_mcp_transport.py` opens a real stdio connection to the server and checks the response shape end to end. Every test file builds a temporary database and leaves the live journal untouched. Python 3.12 runs the suite.

## License

MIT, see [LICENSE](LICENSE). Copyright (c) 2026 Klaus101-ai.

---

[Russian version](README.ru.md)
