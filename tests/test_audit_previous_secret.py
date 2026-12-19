from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from ticket_backend.api import create_app
from ticket_backend.audit import list_audit, record_request
from ticket_backend.database import connect
from ticket_backend.tokens import create_token, rotate_token


class AuditPreviousSecretTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"

    def test_recorded_requests_store_which_secret_was_used(self):
        record_request(self.database, "alice", "GET", "/stats", "/stats", 200)
        record_request(self.database, "alice", "GET", "/tickets", "/tickets", 200, previous_secret=True)
        self.assertEqual([(row["id"], row["previous_secret"]) for row in list_audit(self.database)],
                         [(2, True), (1, False)])

    def test_existing_rows_keep_an_unknown_secret(self):
        legacy = self.database.with_name("legacy.db")
        with closing(sqlite3.connect(legacy)) as connection:
            connection.executescript("""
                CREATE TABLE api_audit_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    token TEXT NOT NULL,
                    method TEXT NOT NULL,
                    path TEXT NOT NULL,
                    route TEXT,
                    ticket_id INTEGER,
                    status INTEGER NOT NULL,
                    client TEXT,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                INSERT INTO api_audit_log (token, method, path, route, status)
                VALUES ('alice', 'GET', '/stats', '/stats', 200);
            """)
        rows = list_audit(legacy)
        self.assertEqual((rows[0]["id"], rows[0]["previous_secret"]), (1, None))
        record_request(legacy, "alice", "GET", "/tickets", "/tickets", 200, previous_secret=True)
        self.assertEqual([(row["id"], row["previous_secret"]) for row in list_audit(legacy)],
                         [(2, True), (1, None)])
        with closing(connect(legacy)) as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(api_audit_log)")}
        self.assertIn("previous_secret", columns)


class AuditPreviousSecretApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"
        self.client = TestClient(create_app(self.database))
        self.addCleanup(self.client.close)

    def bearer(self, token):
        return {"Authorization": f"Bearer {token}"}

    def test_grace_period_requests_record_which_secret_authenticated(self):
        old = create_token("form", self.database)["token"]
        self.client.get("/stats", headers=self.bearer(old))
        rotated = rotate_token("form", self.database, grace_minutes=30)["token"]
        self.client.get("/tickets", headers=self.bearer(old))
        self.client.get("/stats", headers=self.bearer(rotated))
        self.client.post("/tickets", json={"title": "x", "message": "y"}, headers=self.bearer(old))
        rows = list_audit(self.database, token="form")
        self.assertEqual([(row["path"], row["status"], row["previous_secret"]) for row in rows],
                         [("/tickets", 201, True), ("/stats", 200, False), ("/tickets", 200, True),
                          ("/stats", 200, False)])

    def test_refused_previous_secret_requests_are_not_recorded(self):
        old = create_token("form", self.database)["token"]
        rotate_token("form", self.database)
        self.assertEqual(self.client.get("/stats", headers=self.bearer(old)).status_code, 401)
        self.assertEqual(list_audit(self.database, token="form"), [])

    def test_audit_reads_use_the_current_secret(self):
        admin = create_token("admin", self.database)["token"]
        self.client.get("/audit", headers=self.bearer(admin))
        row = list_audit(self.database, 1)[0]
        self.assertEqual((row["path"], row["previous_secret"]), ("/audit", False))
        schema = self.client.get("/openapi.json").json()["components"]["schemas"]["AuditOutput"]
        self.assertIn("previous_secret", schema["properties"])


if __name__ == "__main__":
    unittest.main()
