"""Проверки ролей на временной БД, без вызова нейросети и изменения данных проекта.

Запуск: python -m unittest discover -s tests -v
"""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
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


if __name__ == "__main__":
    unittest.main()
