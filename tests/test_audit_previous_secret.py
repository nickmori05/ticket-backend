from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from fastapi.testclient import TestClient

from ticket_backend import cli
from ticket_backend.api import create_app
from ticket_backend.audit import list_audit, record_request, summarize_audit
from ticket_backend.database import connect
from ticket_backend.tokens import create_token, rotate_token


def ids(rows):
    return [row["id"] for row in rows]


class AuditPreviousSecretTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"
        record_request(self.database, "alice", "GET", "/stats", "/stats", 200)
        record_request(self.database, "alice", "GET", "/tickets", "/tickets", 200, previous_secret=True)
        record_request(self.database, "bob", "GET", "/stats", "/stats", 403, previous_secret=True)
        record_request(self.database, "bob", "POST", "/tickets", "/tickets", 201)

    def cli(self, *arguments):
        output, errors = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(errors):
            code = cli.main(["--database", str(self.database), *arguments])
        return code, output.getvalue(), errors.getvalue()

    def test_listing_records_which_secret_was_used(self):
        rows = list_audit(self.database)
        self.assertEqual([(row["id"], row["previous_secret"]) for row in rows],
                         [(4, False), (3, True), (2, True), (1, False)])

    def test_listing_filters_by_current_or_previous_secret(self):
        self.assertEqual(ids(list_audit(self.database, secret="previous")), [3, 2])
        self.assertEqual(ids(list_audit(self.database, secret="current")), [4, 1])
        self.assertEqual(ids(list_audit(self.database, token="alice", secret="previous")), [2])
        self.assertEqual(ids(list_audit(self.database, token="bob", secret="current", status=201)), [4])

    def test_invalid_secret_filters_are_rejected(self):
        for secret in ("", "old", "Previous", "CURRENT", 1, True):
            with self.subTest(secret=secret), self.assertRaisesRegex(ValueError, "Secret must"):
                list_audit(self.database, secret=secret)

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
        self.assertEqual(list_audit(legacy, secret="previous"), [])
        self.assertEqual(list_audit(legacy, secret="current"), [])
        record_request(legacy, "alice", "GET", "/tickets", "/tickets", 200, previous_secret=True)
        self.assertEqual([(row["id"], row["previous_secret"]) for row in list_audit(legacy)],
                         [(2, True), (1, None)])
        self.assertEqual(ids(list_audit(legacy, secret="previous")), [2])
        with closing(connect(legacy)) as connection:
            columns = {row["name"] for row in connection.execute("PRAGMA table_info(api_audit_log)")}
        self.assertIn("previous_secret", columns)

    def test_summary_counts_requests_that_used_the_previous_secret(self):
        create_token("alice", self.database)
        create_token("bob", self.database)
        create_token("idle", self.database)
        rows = {row["token"]: row["previous_secret"] for row in summarize_audit(self.database)}
        self.assertEqual(rows, {"alice": 1, "bob": 1, "idle": 0})

    def test_cli_lists_and_filters_previous_secret_requests(self):
        code, output, _ = self.cli("audit", "list", "--secret", "previous")
        self.assertEqual(code, 0)
        lines = output.splitlines()
        self.assertEqual(len(lines), 2)
        self.assertRegex(lines[0], r"bob \(previous secret\): GET /stats -> 403$")
        self.assertRegex(lines[1], r"alice \(previous secret\): GET /tickets -> 200$")
        code, output, _ = self.cli("--json", "audit", "list", "--token", "alice", "--secret", "current")
        self.assertEqual((code, [(row["id"], row["previous_secret"]) for row in json.loads(output)]),
                         (0, [(1, False)]))
        self.assertEqual(self.cli("audit", "list", "--secret", "previous", "--token", "nobody")[:2],
                         (0, "No recorded API requests.\n"))
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli.main(["--database", str(self.database), "audit", "list", "--secret", "old"])

    def test_cli_summary_mentions_previous_secret_requests(self):
        create_token("alice", self.database)
        create_token("bob", self.database)
        code, output, _ = self.cli("audit", "summary")
        self.assertEqual(code, 0)
        self.assertIn("alice: 2 requests,", output)
        self.assertIn("1 with previous secret)", output)
        self.assertIn("bob: 2 requests,", output)
        code, output, _ = self.cli("--json", "audit", "summary")
        self.assertEqual((code, {row["token"]: row["previous_secret"] for row in json.loads(output)}),
                         (0, {"alice": 1, "bob": 1}))


class AuditPreviousSecretApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"
        self.client = TestClient(create_app(self.database))
        self.addCleanup(self.client.close)
        created = create_token("admin", self.database)
        self.admin_secret = created["token"]
        self.admin = {"Authorization": f"Bearer {self.admin_secret}"}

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

    def test_audit_route_filters_by_secret_and_records_its_own_reads(self):
        old = create_token("form", self.database, scopes=["tickets:read", "audit:read"])["token"]
        rotated = rotate_token("form", self.database, grace_minutes=15)["token"]
        self.client.get("/stats", headers=self.bearer(old))
        self.client.get("/tickets", headers=self.bearer(rotated))
        previous = self.client.get("/audit?token=form&secret=previous", headers=self.admin)
        self.assertEqual(previous.status_code, 200)
        self.assertEqual([(row["path"], row["previous_secret"]) for row in previous.json()],
                         [("/stats", True)])
        current = self.client.get("/audit?token=form&secret=current", headers=self.admin).json()
        self.assertEqual([(row["path"], row["previous_secret"]) for row in current], [("/tickets", False)])
        listed = self.client.get("/audit?token=admin", headers=self.admin).json()
        self.assertEqual({row["previous_secret"] for row in listed}, {False})

    def test_invalid_secret_queries_return_422(self):
        for query in ("secret=old", "secret=Previous", "secret=", "secret=1"):
            with self.subTest(query=query):
                self.assertEqual(self.client.get(f"/audit?{query}", headers=self.admin).status_code, 422)

    def test_summary_counts_previous_secret_requests(self):
        old = create_token("form", self.database, scopes=["tickets:read"])["token"]
        rotated = rotate_token("form", self.database, grace_minutes=15)["token"]
        self.client.get("/stats", headers=self.bearer(old))
        self.client.get("/stats", headers=self.bearer(old))
        self.client.get("/stats", headers=self.bearer(rotated))
        rows = {row["token"]: row for row in self.client.get("/audit/summary", headers=self.admin).json()}
        self.assertEqual((rows["form"]["requests"], rows["form"]["previous_secret"]), (3, 2))
        self.assertEqual(rows["admin"]["previous_secret"], 0)

    def test_openapi_documents_the_secret_filter(self):
        operation = self.client.get("/openapi.json").json()["paths"]["/audit"]["get"]
        parameters = {parameter["name"]: parameter for parameter in operation["parameters"]}
        self.assertIn("secret", parameters)
        schema = self.client.get("/openapi.json").json()["components"]["schemas"]["AuditOutput"]
        self.assertIn("previous_secret", schema["properties"])
        summary = self.client.get("/openapi.json").json()["components"]["schemas"]["AuditSummaryOutput"]
        self.assertIn("previous_secret", summary["properties"])


if __name__ == "__main__":
    unittest.main()
