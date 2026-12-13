"""Проверки ролей на временной БД, без вызова нейросети и изменения данных проекта.

Запуск: python -m unittest discover -s tests -v
"""
import re
import tempfile
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import numpy as np
from docx import Document
from fastapi.testclient import TestClient

import auth
import db
import main
import semantic_search as semantic


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        root = Path(self.temp.name)
        self.patches = [patch.object(db, "DB_PATH", root / "test.db"),
                        patch.object(semantic, "DB_PATH", root / "test.db"),
                        patch.object(main, "UPLOAD_DIR", root)]
        for item in self.patches:
            item.start()
        db.init_db()
        auth.init_auth()
        semantic.init_semantic_db()
        self.admin_id = auth.create_user("admin", "admin-password", "admin")
        self.user_id = auth.create_user("reader", "reader-password")
        self.other_id = auth.create_user("another", "another-password")
        self.public = db.add_contract("PUBLIC.pdf", "public.pdf", number="PUBLIC")
        self.private = db.add_contract("SECRET.pdf", "secret.pdf", number="SECRET", access_level="admin", status="Секретный статус")
        (root / "public.pdf").write_bytes(b"public contents")
        (root / "secret.pdf").write_bytes(b"private contents")
        main.LOGIN_ATTEMPTS.clear()
        main.PASSWORD_ATTEMPTS.clear()
        main.BATCH_JOBS.clear()
        self.client = TestClient(main.app)
        self.client.get("/login")

    def tearDown(self):
        self.client.close()
        for item in reversed(self.patches):
            item.stop()
        self.temp.cleanup()

    def post(self, path, data=None, **kwargs):
        form = {"csrf_token": self.client.cookies.get(auth.CSRF_COOKIE), **(data or {})}
        return self.client.post(path, data=form, follow_redirects=False, **kwargs)

    def login(self, username="reader", password="reader-password"):
        response = self.post("/login", {"username": username, "password": password})
        self.assertEqual(response.status_code, 303, response.text)

    def test_anonymous_and_csrf(self):
        self.assertEqual(self.client.get("/documents", follow_redirects=False).status_code, 303)
        self.assertEqual(self.client.post("/upload").status_code, 401)
        self.assertEqual(self.client.post("/login", data={"username": "reader", "password": "reader-password"}).status_code, 403)
        self.assertEqual(self.post("/login", {"username": "reader", "password": "incorrect"}).status_code, 400)
        for _ in range(9):
            self.post("/login", {"username": "reader", "password": "incorrect"})
        self.assertEqual(self.post("/login", {"username": "reader", "password": "incorrect"}).status_code, 429)

    def test_upload_docx_preserves_paragraph_and_table_order(self):
        document = Document()
        document.add_paragraph("Договор № 42")
        row = document.add_table(rows=1, cols=2).rows[0]
        row.cells[0].text = "Заказчик"
        row.cells[1].text = "ООО Маяк"
        document.add_paragraph("Конец договора")
        buffer = BytesIO()
        document.save(buffer)
        data = buffer.getvalue()
        self.login()

        with patch("parser.extract_contract_fields", return_value={"number": "42", "customer": "ООО Маяк"}) as extract, \
             patch.object(main, "_index_contract_safely"):
            response = self.post("/upload", files={"file": ("Договор.DOCX", data)})
        self.assertEqual(response.status_code, 303)
        path = response.headers["location"]
        self.assertTrue(path.startswith("/document/"), path)
        extract.assert_called_once_with("Договор № 42\nЗаказчик | ООО Маяк\nКонец договора")
        self.assertIn("ООО Маяк", self.client.get(path).text)
        self.assertEqual(self.client.get(path + "/file").content, data)

    def test_invalid_docx_reports_format_error_without_saving(self):
        self.login()
        before = set(main.UPLOAD_DIR.glob("*.docx"))
        response = self.post("/upload", files={"file": ("broken.docx", b"not a Word document")})
        self.assertEqual(response.status_code, 303)
        self.assertIn("Не удалось прочитать DOCX", self.client.get(response.headers["location"]).text)
        self.assertEqual(set(main.UPLOAD_DIR.glob("*.docx")), before)

    def test_lists_stats_and_filters_are_scoped(self):
        self.login()
        for url in ["/", "/documents", "/documents?q=SECRET", "/documents?status=Секретный статус"]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("SECRET.pdf", response.text)
        self.assertEqual(db.get_stats(access_level="user")["total"], 1)
        self.assertNotIn("Секретный статус", db.get_filter_options(access_level="user")["statuses"])
        self.assertEqual(db.search_contracts(search="SECRET", access_level="user")[1], 0)

    def test_direct_document_and_download(self):
        self.login()
        for suffix in ["", "/file"]:
            self.assertEqual(self.client.get(f"/document/{self.private}{suffix}").status_code, 404)
            self.assertEqual(self.client.get(f"/document/{self.public}{suffix}").status_code, 200)
        text = self.client.get(f"/document/{self.public}").text
        self.assertIn("fieldset class=\"details-fields\" disabled", text)
        self.assertNotIn("Сохранить изменения", text)
        self.assertNotIn("Удалить документ", text)

    def test_user_cannot_mutate_or_manage_users(self):
        self.login()
        for path in [f"/document/{self.public}/edit", f"/document/{self.public}/delete",
                     f"/document/{self.public}/access", "/semantic/reindex", "/users",
                     f"/users/{self.admin_id}"]:
            response = self.post(path, {"access_level": "admin", "role": "admin", "username": "intruder", "password": "some-password"})
            self.assertEqual(response.status_code, 403, path + response.text)
        self.assertEqual(self.client.get("/users").status_code, 403)
        self.assertEqual(db.get_contract(self.public)["access_level"], "user")

    def test_admin_access_change_immediately_hides_document(self):
        self.login("admin", "admin-password")
        self.assertEqual(self.client.get(f"/document/{self.private}").status_code, 200)
        self.assertEqual(self.client.get("/users").status_code, 200)
        self.assertEqual(self.post(f"/document/{self.public}/access", {"access_level": "admin"}).status_code, 303)
        self.assertEqual(self.post(f"/document/{self.public}/access", {"access_level": "invalid"}).status_code, 400)
        self.post("/logout")
        self.login()
        self.assertEqual(self.client.get(f"/document/{self.public}").status_code, 404)

    def test_upload_default_and_forged_access(self):
        self.login()
        with patch.object(main, "parse_contract", return_value={"number": "NEW", "raw_text": "text"}), patch.object(main, "_index_contract_safely"):
            self.assertEqual(self.post("/upload", {"access_level": "admin"}, files={"file": ("new.pdf", b"pdf")}).status_code, 403)
            response = self.post("/upload", files={"file": ("new.pdf", b"pdf")})
            self.assertEqual(response.status_code, 303, response.text)
            new_id = int(response.headers["location"].split("/")[-1])
            self.assertEqual(db.get_contract(new_id)["access_level"], "user")
        self.login("admin", "admin-password")
        with patch.object(main, "parse_contract", return_value={"number": "ADMIN"}), patch.object(main, "_index_contract_safely"):
            response = self.post("/upload", {"access_level": "admin"}, files={"file": ("admin.pdf", b"pdf")})
            self.assertEqual(response.status_code, 303)
            self.assertEqual(db.get_contract(int(response.headers["location"].split("/")[-1]))["access_level"], "admin")

    def test_batch_owner_and_reclassified_document(self):
        self.login()
        with patch.object(main, "parse_contract", return_value={"number": "BATCH"}), patch.object(main, "_index_contract_safely"):
            self.assertEqual(self.post("/upload/batch", {"access_level": "admin"}, files={"files": ("batch.pdf", b"pdf")}).status_code, 403)
            response = self.post("/upload/batch", files={"files": ("batch.pdf", b"pdf")})
            self.assertEqual(response.status_code, 200, response.text)
        url = "/upload/batch/" + response.json()["job_id"]
        status = self.client.get(url).json()
        self.assertEqual(status["items"][0]["status"], "Готово")
        contract_id = status["items"][0]["contract_id"]
        db.set_contract_access(contract_id, "admin")
        self.assertEqual(self.client.get(url).json()["items"], [])
        self.login("another", "another-password")
        self.assertEqual(self.client.get(url).status_code, 404)
        self.login("admin", "admin-password")
        self.assertEqual(len(self.client.get(url).json()["items"]), 1)

    def test_semantic_search_filters_before_ranking(self):
        vector = np.array([1.0, 0.0], dtype=np.float32)
        with db._connect() as conn:
            for cid, text in [(self.public, "PUBLIC"), (self.private, "SECRET")]:
                conn.execute("INSERT INTO contract_chunks(contract_id, chunk_index, chunk_text, embedding) VALUES (?, 0, ?, ?)", (cid, text, vector.tobytes()))
        with patch.object(semantic, "get_model") as model:
            model.return_value.encode.return_value = vector
            results = semantic.semantic_search("query", limit=1, access_level="user")
            self.assertEqual([r["contract_id"] for r in results], [self.public])
            self.login()
            response = self.client.get("/documents?q=query&mode=semantic")
            self.assertEqual(response.status_code, 200)
            self.assertNotIn("SECRET", response.text)

    def test_registry_sort_matches_in_both_search_modes_before_pagination(self):
        self.login()
        ids = {
            number: db.add_contract("sorting.pdf", f"sorting-{index}.pdf", number=number)
            for index, number in enumerate(["ДГ-10/26", "   ", "дг-2/26", "ДГ-1/26"])
        }
        semantic_results = [{"contract_id": cid} for cid in [self.private, *ids.values()]]
        with patch.object(main, "semantic_search", return_value=semantic_results), patch.object(main, "PAGE_SIZE", 2):
            for mode in ("keyword", "semantic"):
                for order, expected in (
                    ("asc", ["ДГ-1/26", "дг-2/26", "ДГ-10/26", "   "]),
                    ("desc", ["ДГ-10/26", "дг-2/26", "ДГ-1/26", "   "]),
                ):
                    visible_ids = []
                    for page in (1, 2):
                        response = self.client.get("/documents", params={"q": "sorting", "mode": mode,
                            "sort": "number", "order": order, "page": page})
                        self.assertEqual(response.status_code, 200)
                        visible_ids += re.findall(r'data-href="/document/(\d+)"', response.text)
                    self.assertEqual(visible_ids, [str(ids[number]) for number in expected])

    def test_semantic_default_ranks_first_and_keeps_explicit_sort(self):
        older = db.add_contract("older.pdf", "older.pdf", amount="10")
        newer = db.add_contract("newer.pdf", "newer.pdf", amount="20")
        results = [{"contract_id": cid} for cid in (self.private, older, newer)]
        self.login()
        with patch.object(main, "semantic_search", return_value=results):
            for suffix, expected in (("", [older, newer]), ("&order=asc", [newer, older]),
                                     ("&sort=amount", [newer, older]), ("&amount_min=15", [newer])):
                response = self.client.get("/documents?q=services&mode=semantic" + suffix)
                self.assertEqual(response.status_code, 200)
                ids = re.findall(r'data-href="/document/(\d+)"', response.text)
                self.assertEqual(ids, list(map(str, expected)))

    def test_keyword_lookup_matches_cyrillic_parties_and_formatted_values(self):
        cid = db.add_contract("обслуживание.pdf", "company.pdf", number="РТ-42",
            customer="ООО «Маяк»", contractor="АО «Фёдоров и партнёры»",
            contract_date="04.11.2026", amount="1234.56")
        self.login()
        for value in ("рт-42", "МАЯК", "федоров  и  партнеры", "2026-11-04", "1 234,56 руб.",
                      "ОБСЛУЖИВАНИЕ"):
            response = self.client.get("/documents", params={"q": value})
            self.assertIn(f'data-href="/document/{cid}"', response.text, value)

    def test_registry_orders_amounts_dates_and_upload_ties(self):
        first = db.add_contract("sort.pdf", "sort-1.pdf", amount="1 234,56 руб.", contract_date="1.2.2026")
        second = db.add_contract("sort.pdf", "sort-2.pdf", amount="2000", contract_date="31.01.2026")
        blank = db.add_contract("sort.pdf", "sort-3.pdf")
        ids = [first, second, blank]
        with db._connect() as conn:
            conn.executemany("UPDATE contracts SET created_at = '2026-02-01' WHERE id = ?", [(cid,) for cid in ids])
        for field, order, expected in (
            ("amount", "asc", [first, second, blank]), ("amount", "desc", [second, first, blank]),
            ("date", "asc", [second, first, blank]), ("date", "desc", [first, second, blank]),
            ("created_at", "asc", ids), ("created_at", "desc", ids[::-1]),
        ):
            rows, total = db.search_contracts(contract_ids=ids, sort=field, order=order)
            self.assertEqual(total, len(ids))
            self.assertEqual([row["id"] for row in rows], expected, (field, order))

    def test_revocation_logout_role_password_and_disabled(self):
        self.login()
        token = self.client.cookies.get(auth.SESSION_COOKIE)
        self.post("/logout")
        self.assertIsNone(auth.session_user(token))
        self.login()
        token = self.client.cookies.get(auth.SESSION_COOKIE)
        auth.update_user(self.user_id, "admin", True)
        self.assertIsNone(auth.session_user(token))
        self.assertEqual(self.client.get("/users", follow_redirects=False).status_code, 303)
        auth.update_user(self.user_id, "user", True, "changed-password")
        self.assertIsNone(auth.authenticate("reader", "reader-password"))
        self.assertIsNotNone(auth.authenticate("reader", "changed-password"))
        auth.update_user(self.user_id, "user", False)
        self.assertIsNone(auth.authenticate("reader", "changed-password"))

    def test_last_admin_and_setup_protected(self):
        with self.assertRaises(ValueError):
            auth.update_user(self.admin_id, "user", True)
        with self.assertRaises(ValueError):
            auth.update_user(self.admin_id, "admin", False)
        self.assertEqual(self.post("/setup", {"username": "hijacker", "password": "some-password"}).status_code, 400)
        self.assertIsNone(auth.authenticate("hijacker", "some-password"))
        with db._connect() as conn:
            conn.execute("DELETE FROM sessions")
            conn.execute("DELETE FROM users")
        self.assertEqual(self.client.get("/setup").status_code, 200)
        self.assertEqual(self.post("/setup", {"username": "owner", "password": "owner-password"}).status_code, 303)
        self.assertEqual(auth.session_user(self.client.cookies.get(auth.SESSION_COOKIE))["role"], "admin")

    def test_admin_management_and_edit_delete(self):
        self.login("admin", "admin-password")
        self.assertEqual(self.post("/users", {"username": "new-reader", "password": "new-reader-password", "role": "user"}).status_code, 303)
        account = auth.authenticate("new-reader", "new-reader-password")
        self.assertEqual(account["role"], "user")
        token = auth.create_session(account["id"])
        response = self.post(f'/users/{account["id"]}', {"role": "user", "active": "0"})
        self.assertEqual(response.status_code, 303)
        self.assertIsNone(auth.session_user(token))
        self.assertEqual(self.post(f"/document/{self.public}/edit", {"number": "UPDATED"}).status_code, 303)
        self.assertEqual(db.get_contract(self.public)["number"], "UPDATED")
        with patch.object(main, "_index_contract_safely", return_value=True):
            self.assertEqual(self.post("/semantic/reindex").status_code, 200)
        self.assertEqual(self.post(f"/document/{self.private}/delete").status_code, 303)
        self.assertIsNone(db.get_contract(self.private))
        self.assertFalse((Path(self.temp.name) / "secret.pdf").exists())

    def test_legacy_database_migration(self):
        with db._connect() as conn:
            conn.execute("DROP INDEX idx_contract_access")
            conn.execute("ALTER TABLE contracts DROP COLUMN access_level")
        db.init_db()
        self.assertEqual(db.get_contract(self.public)["access_level"], "user")
        self.assertEqual(db.get_contract(self.private)["access_level"], "user")

    def test_profile_password_change_rotates_sessions(self):
        self.login()
        self.assertEqual(self.client.get("/profile").status_code, 200)
        current = self.client.cookies.get(auth.SESSION_COOKIE)
        another_device = auth.create_session(self.user_id)
        unrelated = auth.create_session(self.other_id)
        response = self.post("/profile/password", {"current_password": "reader-password",
            "new_password": "new-reader-password", "confirm_password": "new-reader-password"})
        self.assertEqual(response.status_code, 303, response.text)
        self.assertEqual(response.headers["location"], "/profile?changed=1")
        self.assertIsNone(auth.session_user(current))
        self.assertIsNone(auth.session_user(another_device))
        self.assertIsNotNone(auth.session_user(unrelated))
        self.assertIsNotNone(auth.session_user(self.client.cookies.get(auth.SESSION_COOKIE)))
        self.assertIsNone(auth.authenticate("reader", "reader-password"))
        self.assertIsNotNone(auth.authenticate("reader", "new-reader-password"))
        page = self.client.get(response.headers["location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn("Пароль изменён", page.text)
        self.assertNotIn('value="new-reader-password"', page.text)

    def test_profile_password_errors_leave_account_and_session_unchanged(self):
        self.login()
        token = self.client.cookies.get(auth.SESSION_COOKIE)
        cases = [
            ("incorrect-password", "new-reader-password", "new-reader-password"),
            ("reader-password", "new-reader-password", "different-password"),
            ("reader-password", "short", "short"),
            ("reader-password", "a" * 257, "a" * 257),
            ("reader-password", "reader-password", "reader-password"),
        ]
        for current, new, confirmation in cases:
            response = self.post("/profile/password", {"current_password": current,
                "new_password": new, "confirm_password": confirmation})
            self.assertEqual(response.status_code, 400)
        self.assertIsNotNone(auth.authenticate("reader", "reader-password"))
        self.assertIsNotNone(auth.session_user(token))

    def test_profile_uses_logged_in_user_and_requires_csrf(self):
        self.assertEqual(self.post("/profile/password", {}).status_code, 401)
        self.assertEqual(self.client.get("/profile", follow_redirects=False).status_code, 303)
        self.login()
        data = {"current_password": "reader-password", "new_password": "changed-password",
                "confirm_password": "changed-password", "user_id": self.admin_id}
        self.assertEqual(self.client.post("/profile/password", data=data).status_code, 403)
        self.assertEqual(self.post("/profile/password", data).status_code, 303)
        self.assertIsNotNone(auth.authenticate("reader", "changed-password"))
        self.assertIsNotNone(auth.authenticate("admin", "admin-password"))
        self.assertEqual(self.post(f"/users/{self.admin_id}", {"role": "admin", "active": "1", "password": "forged-password"}).status_code, 403)

    def test_admin_can_change_own_and_user_password(self):
        self.login("admin", "admin-password")
        self.assertEqual(self.post("/profile/password", {"current_password": "admin-password",
            "new_password": "new-admin-password", "confirm_password": "new-admin-password"}).status_code, 303)
        reader_session = auth.create_session(self.user_id)
        self.assertEqual(self.post(f"/users/{self.user_id}", {"role": "user", "active": "1",
            "password": "reset-by-admin"}).status_code, 303)
        self.assertIsNone(auth.session_user(reader_session))
        self.assertIsNone(auth.authenticate("reader", "reader-password"))
        self.assertIsNotNone(auth.authenticate("reader", "reset-by-admin"))
        self.assertIsNotNone(auth.authenticate("admin", "new-admin-password"))
        self.assertIn('name="password"', self.client.get("/users").text)

    def test_profile_password_attempt_limit(self):
        self.login()
        data = {"current_password": "incorrect-password", "new_password": "new-reader-password",
                "confirm_password": "new-reader-password"}
        for _ in range(10):
            self.assertEqual(self.post("/profile/password", data).status_code, 400)
        self.assertEqual(self.post("/profile/password", data).status_code, 429)
        self.assertIsNotNone(auth.authenticate("reader", "reader-password"))


if __name__ == "__main__":
    unittest.main()
