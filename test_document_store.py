"""Тесты document_store — индекса метаданных документов (ТЗ ревизия 2).

Запуск: python -X utf8 test_document_store.py
Кейсы T1..T40. Каждая база (documents.db, journal.db, roles) — во временной
папке теста: модуль настраивается через configure() и env DOCUMENTS_DB.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import document_store


ROLES_BODY = {
    "verdict": ["modeverifier", "dokverifier"],
    "fix": ["mimodeveloper", "modewriter"],
    "state": ["modeteamlead"],
}
APPROVER = "modeverifier"
PLAIN_AGENT = "mimodeveloper"


def _write_journal_db(path: Path, ids=(1, 2, 3)) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.executescript(
            "CREATE TABLE records (id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " ts TEXT NOT NULL, task TEXT NOT NULL, agent TEXT NOT NULL,"
            " kind TEXT NOT NULL, status TEXT NOT NULL,"
            " summary TEXT NOT NULL);")
        for rid in ids:
            conn.execute(
                "INSERT INTO records (id, ts, task, agent, kind, status,"
                " summary) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (rid, "2026-11-10T00:00:00+00:00", "t", "mimodeveloper",
                 "fix", "ok", "s"))
        conn.commit()
    finally:
        conn.close()


class DocumentStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="docstore-")
        self.tmp = Path(self._tmp.name)
        self.docs_db = self.tmp / "documents.db"
        os.environ["DOCUMENTS_DB"] = str(self.docs_db)
        self.journal_db = self.tmp / "journal.db"
        _write_journal_db(self.journal_db)
        self.roles = self.tmp / "journal_roles.json"
        self.roles.write_text(json.dumps(ROLES_BODY), encoding="utf-8")
        document_store.configure(
            journal_db_path=self.journal_db, roles_path=self.roles)
        self.file = self.tmp / "spec.md"
        self.file.write_text("# spec\nстрока два\n", encoding="utf-8")

    def tearDown(self) -> None:
        os.environ.pop("DOCUMENTS_DB", None)
        document_store.configure(journal_db_path=None, roles_path=None)
        self._tmp.cleanup()

    # ------------------------------------------------------------ helpers
    def _register(self, path=None, task="task-a", kind="spec",
                  owner=PLAIN_AGENT, note=""):
        return document_store.doc_register(
            task=task, path=str(path or self.file), kind=kind,
            owner=owner, note=note)

    def _set(self, status, agent=PLAIN_AGENT, path=None):
        return document_store.doc_set_status(
            path=str(path or self.file), status=status, agent=agent)

    def _status_now(self, path=None) -> str:
        return document_store.doc_status(str(path or self.file))["status"]

    # ---------------------------------------------------- T1..T4 register
    def test_t01_register_creates_document(self):
        res = self._register()
        self.assertEqual(res["path"], str(self.file))
        self.assertEqual(res["version"], 1)
        self.assertEqual(res["status"], "draft")
        self.assertFalse(res["deduplicated"])
        self.assertEqual(len(res["sha8"]), 8)
        doc = document_store.doc_status(str(self.file))
        self.assertEqual(doc["task"], "task-a")
        self.assertEqual(doc["kind"], "spec")
        self.assertEqual(doc["owner"], PLAIN_AGENT)

    def test_t02_register_dedup_same_sha(self):
        first = self._register()
        second = self._register()
        self.assertEqual(second["version"], first["version"])
        self.assertTrue(second["deduplicated"])
        self.assertEqual(len(document_store.doc_status(
            str(self.file))["versions"]), 1)

    def test_t03_register_increments_version(self):
        self._register()
        self.file.write_text("# spec\nправка\n", encoding="utf-8")
        res = self._register()
        self.assertEqual(res["version"], 2)
        self.assertFalse(res["deduplicated"])
        versions = document_store.doc_status(str(self.file))["versions"]
        self.assertEqual([v["version"] for v in versions], [1, 2])

    def test_t04_register_hash_bytes_lines(self):
        raw = self.file.read_bytes()
        res = self._register()
        expected = hashlib.sha256(raw).hexdigest()
        doc = document_store.doc_status(str(self.file))
        self.assertEqual(doc["versions"][0]["sha256"], expected)
        self.assertEqual(res["sha8"], expected[:8])
        self.assertEqual(res["bytes"], len(raw))
        self.assertEqual(res["lines"], len(raw.decode("utf-8").splitlines()))

    # -------------------------------------------------------- T5..T8 list
    def test_t05_list_without_filters(self):
        self._register()
        other = self.tmp / "metrics.md"
        other.write_text("m\n", encoding="utf-8")
        self._register(path=other, task="task-b", kind="metrics")
        res = document_store.doc_list()
        self.assertEqual(res["count"], 2)
        self.assertEqual(len(res["documents"]), 2)

    def test_t06_list_filter_task(self):
        self._register()
        other = self.tmp / "metrics.md"
        other.write_text("m\n", encoding="utf-8")
        self._register(path=other, task="task-b", kind="metrics")
        res = document_store.doc_list(task="task-b")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["documents"][0]["task"], "task-b")

    def test_t07_list_filter_kind(self):
        self._register()
        other = self.tmp / "metrics.md"
        other.write_text("m\n", encoding="utf-8")
        self._register(path=other, kind="metrics")
        res = document_store.doc_list(kind="metrics")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["documents"][0]["kind"], "metrics")

    def test_t08_list_filter_status(self):
        self._register()
        other = self.tmp / "metrics.md"
        other.write_text("m\n", encoding="utf-8")
        self._register(path=other, kind="metrics")
        self._set("review")
        res = document_store.doc_list(status="review")
        self.assertEqual(res["count"], 1)
        self.assertEqual(res["documents"][0]["path"], str(self.file))
        self.assertEqual(document_store.doc_list(status="draft")["count"], 1)

    # -------------------------------------------- T9..T17 status and links
    def test_t09_status_returns_versions_and_links(self):
        self._register()
        self.file.write_text("# spec\nv2\n", encoding="utf-8")
        self._register()
        document_store.doc_link(str(self.file), 1, "produced")
        doc = document_store.doc_status(str(self.file))
        self.assertEqual(len(doc["versions"]), 2)
        self.assertEqual(len(doc["links"]), 1)
        self.assertEqual(doc["links"][0]["journal_id"], 1)

    def test_t10_link_produced(self):
        self._register()
        res = document_store.doc_link(str(self.file), 1, "produced")
        self.assertEqual(res["relation"], "produced")
        self.assertFalse(res["deduplicated"])

    def test_t11_link_reviewed(self):
        self._register()
        document_store.doc_link(str(self.file), 2, "reviewed",
                                agent=APPROVER)
        links = document_store.doc_status(str(self.file))["links"]
        self.assertEqual(links[0]["relation"], "reviewed")
        self.assertEqual(links[0]["agent"], APPROVER)

    def test_t12_link_decision(self):
        self._register()
        document_store.doc_link(str(self.file), 3, "decision")
        links = document_store.doc_status(str(self.file))["links"]
        self.assertEqual(links[0]["relation"], "decision")

    def test_t13_link_referenced(self):
        self._register()
        document_store.doc_link(str(self.file), 2, "referenced")
        links = document_store.doc_status(str(self.file))["links"]
        self.assertEqual(links[0]["relation"], "referenced")

    def test_t14_link_changed(self):
        self._register()
        document_store.doc_link(str(self.file), 1, "changed")
        links = document_store.doc_status(str(self.file))["links"]
        self.assertEqual(links[0]["relation"], "changed")

    def test_t15_link_unknown_journal_id(self):
        self._register()
        with self.assertRaises(ValueError) as ctx:
            document_store.doc_link(str(self.file), 999, "produced")
        self.assertIn("journal_id", str(ctx.exception))

    def test_t16_link_duplicate_is_deduplicated(self):
        self._register()
        document_store.doc_link(str(self.file), 1, "produced")
        res = document_store.doc_link(str(self.file), 1, "produced")
        self.assertTrue(res["deduplicated"])
        self.assertEqual(len(document_store.doc_status(
            str(self.file))["links"]), 1)

    def test_t17_link_version_zero_means_current(self):
        self._register()
        self.file.write_text("# spec\nv2\n", encoding="utf-8")
        self._register()
        res = document_store.doc_link(str(self.file), 1, "produced", version=0)
        self.assertEqual(res["version"], 2)

    # ------------------------------------------------ T18..T27 transitions
    def test_t18_status_draft_to_review(self):
        self._register()
        res = self._set("review")
        self.assertEqual(res["status"], "review")

    def test_t19_status_review_to_approved_by_approver(self):
        self._register()
        self._set("review")
        res = self._set("approved", agent=APPROVER)
        self.assertEqual(res["status"], "approved")

    def test_t20_status_review_to_approved_non_approver(self):
        self._register()
        self._set("review")
        with self.assertRaises(ValueError):
            self._set("approved", agent=PLAIN_AGENT)
        self.assertEqual(self._status_now(), "review")

    def test_t21_status_review_to_draft(self):
        self._register()
        self._set("review")
        self.assertEqual(self._set("draft")["status"], "draft")

    def test_t22_status_draft_to_superseded(self):
        self._register()
        self.assertEqual(self._set("superseded")["status"], "superseded")

    def test_t23_status_review_to_superseded(self):
        self._register()
        self._set("review")
        self.assertEqual(self._set("superseded")["status"], "superseded")

    def test_t24_status_approved_to_superseded(self):
        self._register()
        self._set("review")
        self._set("approved", agent=APPROVER)
        self.assertEqual(self._set("superseded")["status"], "superseded")

    def test_t25_status_forbidden_pairs(self):
        cases = (
            ("draft", "approved", PLAIN_AGENT),
            ("review", "review", PLAIN_AGENT),
            ("approved", "review", APPROVER),
            ("approved", "draft", APPROVER),
        )
        for start, target, agent in cases:
            with self.subTest(start=start, target=target):
                for suffix in ("a", "b", "c", "d"):
                    f = self.tmp / f"{start}-{target}-{suffix}.md"
                    f.write_text("x\n", encoding="utf-8")
                    self._register(path=f)
                    if start != "draft":
                        self._set("review", path=f)
                    if start == "approved":
                        self._set("approved", agent=APPROVER, path=f)
                    self.assertEqual(self._status_now(path=f),
                                     "draft" if start == "draft"
                                     else ("approved" if start == "approved"
                                           else "review"))
                    with self.assertRaises(ValueError):
                        self._set(target, agent=agent, path=f)

    def test_t25b_status_superseded_is_terminal(self):
        for target in ("draft", "review", "approved"):
            with self.subTest(target=target):
                f = self.tmp / f"term-{target}.md"
                f.write_text("x\n", encoding="utf-8")
                self._register(path=f)
                self._set("superseded", path=f)
                with self.assertRaises(ValueError):
                    self._set(target, agent=APPROVER, path=f)
                self.assertEqual(self._status_now(path=f), "superseded")

    def test_t26_status_self_pairs(self):
        for state_name in ("draft", "review", "approved", "superseded"):
            with self.subTest(state=state_name):
                f = self.tmp / f"self-{state_name}.md"
                f.write_text("x\n", encoding="utf-8")
                self._register(path=f)
                if state_name in ("review", "approved", "superseded"):
                    self._set("review", path=f)
                if state_name in ("approved", "superseded"):
                    self._set("approved", agent=APPROVER, path=f)
                if state_name == "superseded":
                    self._set("superseded", path=f)
                self.assertEqual(self._status_now(path=f), state_name)
                with self.assertRaises(ValueError):
                    self._set(state_name, agent=APPROVER, path=f)

    def test_t27_register_after_superseded_returns_draft(self):
        self._register()
        self._set("superseded")
        self.file.write_text("# spec\nновая редакция\n", encoding="utf-8")
        res = self._register()
        self.assertEqual(res["status"], "draft")
        self.assertEqual(res["version"], 2)

    # ----------------------------------------------- T28..T32 validation
    def test_t28_owner_outside_roles_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            self._register(owner="unknown-agent")
        self.assertIn("owner", str(ctx.exception))

    def test_t29_roles_unavailable_fail_closed(self):
        document_store.configure(
            journal_db_path=self.journal_db,
            roles_path=self.tmp / "no-such-roles.json")
        with self.assertRaises(ValueError):
            self._register()
        with self.assertRaises(ValueError):
            document_store.doc_link(str(self.file), 1, "produced",
                                    agent=PLAIN_AGENT)
        self.assertEqual(document_store.doc_list()["count"], 0)
        self.assertEqual(document_store.doc_verify(str(self.file))["status"],
                         "missing")

    def test_t30_limits(self):
        with self.subTest(field="path"):
            long_path = "C:\\" + "a" * 310 + ".md"
            with self.assertRaises(ValueError) as ctx:
                document_store.doc_register(
                    task="t", path=long_path, kind="spec", owner=PLAIN_AGENT)
            self.assertIn("path", str(ctx.exception))
        with self.subTest(field="task"):
            with self.assertRaises(ValueError) as ctx:
                self._register(task="t" * 121)
            self.assertIn("task", str(ctx.exception))
        with self.subTest(field="owner"):
            with self.assertRaises(ValueError) as ctx:
                self._register(owner="o" * 81)
            self.assertIn("owner", str(ctx.exception))
        with self.subTest(field="note"):
            with self.assertRaises(ValueError) as ctx:
                self._register(note="n" * 201)
            self.assertIn("note", str(ctx.exception))

    def test_t31_enum_validation(self):
        with self.subTest(field="kind"):
            with self.assertRaises(ValueError) as ctx:
                self._register(kind="unknown-kind")
            self.assertIn("kind", str(ctx.exception))
        with self.subTest(field="status"):
            self._register()
            with self.assertRaises(ValueError) as ctx:
                self._set("archived")
            self.assertIn("status", str(ctx.exception))
        with self.subTest(field="relation"):
            with self.assertRaises(ValueError) as ctx:
                document_store.doc_link(str(self.file), 1, "linked")
            self.assertIn("relation", str(ctx.exception))

    def test_t32_missing_file(self):
        with self.assertRaises(ValueError) as ctx:
            self._register(path=self.tmp / "absent.md")
        self.assertIn("path", str(ctx.exception))

    # ------------------------------------------------ T33..T35 verify
    def test_t33_verify_ok(self):
        self._register()
        res = document_store.doc_verify(str(self.file))
        self.assertEqual(res["status"], "ok")
        self.assertEqual(res["expected_sha8"], res["actual_sha8"])

    def test_t34_verify_drift(self):
        self._register()
        self.file.write_text("# spec\nизменено\n", encoding="utf-8")
        res = document_store.doc_verify(str(self.file))
        self.assertEqual(res["status"], "drift")
        self.assertNotEqual(res["expected_sha8"], res["actual_sha8"])

    def test_t35_verify_missing(self):
        self._register()
        self.file.unlink()
        res = document_store.doc_verify(str(self.file))
        self.assertEqual(res["status"], "missing")
        self.assertIsNone(res["actual_sha8"])

    # ------------------------------------------------------ T36..T40 misc
    def test_t36_concurrent_registration(self):
        results: list = []
        errors: list = []

        def worker() -> None:
            try:
                results.append(self._register())
            except Exception as exc:  # noqa: BLE001 - тест фиксирует любую ошибку
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual({r["version"] for r in results}, {1})
        self.assertEqual(len(document_store.doc_status(
            str(self.file))["versions"]), 1)

    def test_t37_versions_and_links_append_only(self):
        self._register()
        document_store.doc_link(str(self.file), 1, "produced")
        conn = sqlite3.connect(str(self.docs_db))
        try:
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE versions SET note = 'x'")
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM versions")
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("UPDATE links SET relation = 'changed'")
            conn.rollback()
            with self.assertRaises(sqlite3.DatabaseError):
                conn.execute("DELETE FROM links")
        finally:
            conn.close()

    def test_t38_documents_db_override(self):
        alt = self.tmp / "alt" / "documents-alt.db"
        os.environ["DOCUMENTS_DB"] = str(alt)
        document_store.configure(
            journal_db_path=self.journal_db, roles_path=self.roles)
        self._register()
        self.assertTrue(alt.is_file())
        self.assertFalse(self.docs_db.exists())

    def test_t39_path_case_sensitive(self):
        upper = self.tmp / "Spec.md"
        upper.write_text("# spec\n", encoding="utf-8")
        self._register(path=upper)
        self._register(path=self.file)
        self.assertEqual(document_store.doc_list()["count"], 2)

    def test_t40_link_against_temp_journal_db(self):
        self._register()
        res = document_store.doc_link(str(self.file), 2, "referenced")
        self.assertEqual(res["journal_id"], 2)
        with self.assertRaises(ValueError):
            document_store.doc_link(str(self.file), 77, "referenced")
        other = self.tmp / "other-journal.db"
        _write_journal_db(other, ids=(500,))
        document_store.configure(
            journal_db_path=other, roles_path=self.roles)
        res = document_store.doc_link(str(self.file), 500, "reviewed",
                                      agent=APPROVER)
        self.assertEqual(res["journal_id"], 500)
    # ------------------------------------------- T41..T49 ревизия 2 fixset
    def _path_of_length(self, total: int) -> Path:
        """Путь ровно total символов: вложенные каталоги + leaf.md (файл создан)."""
        leaf = "leaf.md"
        parts: list[str] = []
        length = len(str(self.tmp)) + 1 + len(leaf)
        while length < total:
            room = total - length - 1
            if room <= 0:
                break
            size = min(120, room)
            parts.append("d" * size)
            length += size + 1
        path = self.tmp
        for part in parts:
            path = path / part
        path = path / leaf
        self.assertEqual(len(str(path)), total)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x\n", encoding="utf-8")
        return path

    def test_t41_register_new_version_after_approved_returns_draft(self):
        self._register()
        self._set("review")
        self._set("approved", agent=APPROVER)
        self.file.write_text("# spec\nправка после approve\n", encoding="utf-8")
        res = self._register()
        self.assertFalse(res["deduplicated"])
        self.assertEqual(res["version"], 2)
        self.assertEqual(res["status"], "draft")
        self.assertEqual(self._status_now(), "draft")

    def test_t42_register_dedup_keeps_approved(self):
        self._register()
        self._set("review")
        self._set("approved", agent=APPROVER)
        res = self._register()
        self.assertTrue(res["deduplicated"])
        self.assertEqual(res["version"], 1)
        self.assertEqual(res["status"], "approved")
        self.assertEqual(self._status_now(), "approved")

    def test_t43_verify_unreadable_file_is_unknown(self):
        self._register()
        with mock.patch.object(Path, "read_bytes",
                               side_effect=OSError("нет доступа")):
            single = document_store.doc_verify(str(self.file))
        self.assertEqual(single["status"], "unknown")
        self.assertIsNone(single["actual_sha8"])
        self.assertEqual(len(single["expected_sha8"]), 8)

        other = self.tmp / "metrics.md"
        other.write_text("m\n", encoding="utf-8")
        self._register(path=other, kind="metrics")
        with mock.patch.object(Path, "read_bytes",
                               side_effect=OSError("нет доступа")):
            summary = document_store.doc_verify()
        self.assertEqual(set(summary),
                         {"checked", "count", "ok", "drift", "missing",
                          "unknown"})
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["unknown"], 2)
        self.assertEqual(summary["ok"], 0)

    def test_t44_verify_summary_skips_superseded_but_path_checks_it(self):
        self._register()
        archive = self.tmp / "old.md"
        archive.write_text("old\n", encoding="utf-8")
        self._register(path=archive, kind="other")
        self._set("superseded", path=archive)
        summary = document_store.doc_verify()
        self.assertEqual(summary["count"], 1)
        self.assertEqual([item["path"] for item in summary["checked"]],
                         [str(self.file)])
        self.assertEqual(set(summary),
                         {"checked", "count", "ok", "drift", "missing",
                          "unknown"})
        explicit = document_store.doc_verify(str(archive))
        self.assertEqual(explicit["status"], "ok")

    def test_t45_link_without_journal_db_fails_closed(self):
        self._register()
        document_store.configure(
            journal_db_path=self.tmp / "absent-journal.db",
            roles_path=self.roles)
        with self.assertRaises(ValueError) as ctx:
            document_store.doc_link(str(self.file), 1, "produced")
        self.assertIn("журнал", str(ctx.exception))

    def test_t46_empty_file_stats(self):
        empty = self.tmp / "empty.md"
        empty.write_bytes(b"")
        res = self._register(path=empty, kind="other")
        self.assertEqual(res["bytes"], 0)
        self.assertEqual(res["lines"], 0)
        self.assertEqual(res["sha8"], "e3b0c442")

    def test_t47_path_length_boundary(self):
        exact = self._path_of_length(300)
        res = self._register(path=exact, kind="other")
        self.assertEqual(res["path"], str(exact))
        too_long = str(exact) + "x"
        self.assertEqual(len(too_long), 301)
        with self.assertRaises(ValueError) as ctx:
            self._register(path=too_long, kind="other")
        self.assertIn("path", str(ctx.exception))

    def test_t48_status_unknown_path_raises(self):
        with self.assertRaises(ValueError) as ctx:
            document_store.doc_status(str(self.file))
        self.assertIn("не зарегистрирован", str(ctx.exception))

    def test_t49_link_explicit_version_one_when_two_exists(self):
        self._register()
        self.file.write_text("# spec\nv2\n", encoding="utf-8")
        self._register()
        res = document_store.doc_link(str(self.file), 1, "produced", version=1)
        self.assertEqual(res["version"], 1)
        links = document_store.doc_status(str(self.file))["links"]
        self.assertEqual([link["version"] for link in links], [1])


if __name__ == "__main__":
    unittest.main(verbosity=2)
