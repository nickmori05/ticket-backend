from contextlib import closing, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest

from fastapi.testclient import TestClient

from ticket_backend import cli
from ticket_backend.api import create_app
from ticket_backend.database import connect
from ticket_backend.tickets import create_ticket, get_ticket, set_status, ticket_history, ticket_revision
from ticket_backend.tokens import create_token


class StatusIdempotencyApiTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"
        self.authorization = {"Authorization": f"Bearer {create_token('tests', self.database)['token']}"}
        self.client = TestClient(create_app(self.database), headers=self.authorization)
        self.addCleanup(self.client.close)
        self.ticket = create_ticket("Login", "Cannot sign in", self.database, email="pat@example.com")
        self.url = f"/tickets/{self.ticket['id']}/status"
        self.payload = {"status": "in_progress", "note": "Investigating"}
        self.headers = {"Idempotency-Key": "status-1"}

    def test_retry_repeats_the_body_and_etag_after_the_ticket_changes(self):
        first = self.client.patch(self.url, json={"status": "in_progress", "note": " Investigating "},
                                  headers=self.headers)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(first.headers["ETag"], f'"{ticket_revision(self.ticket["id"], self.database)}"')
        set_status(self.ticket["id"], "closed", self.database, note="Fixed")
        with TestClient(create_app(self.database), headers=self.authorization) as reopened:
            retry = reopened.patch(self.url, json=self.payload, headers=self.headers)
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.json(), first.json())
        self.assertEqual(retry.headers["ETag"], first.headers["ETag"])
        self.assertNotEqual(retry.headers["ETag"],
                            f'"{ticket_revision(self.ticket["id"], self.database)}"')
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "closed")
        self.assertEqual([event["to_status"] for event in ticket_history(self.ticket["id"], self.database)],
                         ["open", "in_progress", "closed"])

    def test_a_different_request_returns_409_without_exposing_the_original_note(self):
        etag = self.client.get(f"/tickets/{self.ticket['id']}").headers["ETag"]
        first = self.client.patch(self.url, json=self.payload, headers={**self.headers, "If-Match": etag})
        self.assertEqual(first.status_code, 200)
        for headers, payload in (
            (self.headers, {"status": "closed", "note": "Investigating"}),
            (self.headers, {"status": "in_progress", "note": "A different private note"}),
            ({**self.headers, "If-Match": "*"}, self.payload),
        ):
            with self.subTest(payload=payload, if_match=headers.get("If-Match")):
                response = self.client.patch(self.url, json=payload, headers=headers)
                self.assertEqual(response.status_code, 409)
                self.assertIn("different status change", response.json()["detail"])
                self.assertNotIn("A different private note", response.text)
                self.assertNotIn(self.payload["note"], response.json()["detail"])
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "in_progress")
        self.assertEqual(len(ticket_history(self.ticket["id"], self.database)), 2)
        listed = self.client.patch(self.url, json=self.payload, headers={**self.headers, "If-Match": f"{etag}, {etag}"})
        self.assertEqual((listed.status_code, listed.json(), listed.headers["ETag"]),
                         (200, first.json(), first.headers["ETag"]))

    def test_a_stale_if_match_does_not_reserve_the_key(self):
        etag = self.client.get(f"/tickets/{self.ticket['id']}").headers["ETag"]
        self.client.patch(self.url, json={"status": "closed", "note": "Fixed"})
        stale = self.client.patch(self.url, json={"status": "open", "note": "Too late"},
                                  headers={**self.headers, "If-Match": etag})
        self.assertEqual(stale.status_code, 412)
        with closing(connect(self.database)) as connection:
            saved = connection.execute("SELECT COUNT(*) FROM ticket_status_keys").fetchone()[0]
        self.assertEqual(saved, 0)
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "closed")
        current = self.client.get(f"/tickets/{self.ticket['id']}").headers["ETag"]
        opened = self.client.patch(self.url, json={"status": "open", "note": "Reopened"},
                                   headers={**self.headers, "If-Match": current})
        self.assertEqual(opened.status_code, 200)
        self.assertEqual(self.client.patch(self.url, json={"status": "open", "note": "Reopened"},
                                           headers={**self.headers, "If-Match": current}).json(), opened.json())

    def test_invalid_key_or_body_returns_422_without_reserving_the_key(self):
        for key in ("", "has space", "x" * 129, "a,b"):
            with self.subTest(key=key):
                response = self.client.patch(self.url, json=self.payload, headers={"Idempotency-Key": key})
                self.assertEqual(response.status_code, 422)
        malformed = self.client.patch(self.url, json=self.payload,
                                      headers={**self.headers, "If-Match": "3"})
        self.assertEqual(malformed.status_code, 422)
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "open")
        with closing(connect(self.database)) as connection:
            saved = connection.execute("SELECT COUNT(*) FROM ticket_status_keys").fetchone()[0]
        self.assertEqual(saved, 0)
        self.assertEqual(self.client.patch(self.url, json=self.payload, headers=self.headers).status_code, 200)

    def test_another_token_does_not_replay_this_tokens_change(self):
        first = self.client.patch(self.url, json=self.payload, headers=self.headers)
        other = {"Authorization": f"Bearer {create_token('other', self.database)['token']}"}
        with TestClient(create_app(self.database), headers=other) as client:
            response = client.patch(self.url, json={"status": "closed", "note": "Other"}, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "closed")
        self.assertNotEqual(response.headers["ETag"], first.headers["ETag"])
        self.assertEqual(len(ticket_history(self.ticket["id"], self.database)), 3)

    def test_a_token_without_emails_read_is_shown_the_same_hidden_address_on_retry(self):
        hidden = {"Authorization": f"Bearer {create_token('hidden', self.database, scopes=['tickets:write'])['token']}"}
        with TestClient(create_app(self.database), headers=hidden) as client:
            first = client.patch(self.url, json=self.payload, headers=self.headers)
            retry = client.patch(self.url, json=self.payload, headers=self.headers)
        self.assertEqual(first.status_code, 200)
        self.assertIsNone(first.json()["email"])
        self.assertEqual(retry.json(), first.json())
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["email"], "pat@example.com")

    def test_openapi_exposes_optional_header_and_conflict_response(self):
        operation = self.client.get("/openapi.json").json()["paths"]["/tickets/{ticket_id}/status"]["patch"]
        parameter = next(item for item in operation["parameters"] if item["name"] == "idempotency-key")
        self.assertEqual(parameter["in"], "header")
        self.assertFalse(parameter["required"])
        self.assertIn("409", operation["responses"])


class StatusIdempotencyCliTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"
        self.identifier = str(create_ticket("Login", "Cannot sign in", self.database)["id"])

    def run_command(self, *arguments, json_mode=True):
        output, errors = io.StringIO(), io.StringIO()
        prefix = ["--database", str(self.database)]
        if json_mode:
            prefix.append("--json")
        with redirect_stdout(output), redirect_stderr(errors):
            code = cli.main([*prefix, *arguments])
        return code, output.getvalue(), errors.getvalue()

    def test_json_retry_returns_the_original_ticket_without_a_revision_field(self):
        arguments = ("status", self.identifier, "in_progress", "--note", "Investigating",
                     "--idempotency-key", "cli-status-1")
        code, output, errors = self.run_command(*arguments)
        self.assertEqual((code, errors), (0, ""))
        first = json.loads(output)
        self.assertNotIn("revision", first)
        code, output, errors = self.run_command(*arguments)
        self.assertEqual((code, errors, json.loads(output)), (0, "", first))
        self.assertEqual(len(json.loads(self.run_command("history", self.identifier)[1])), 2)

    def test_text_retry_prints_the_saved_revision_after_a_later_change(self):
        arguments = ["status", self.identifier, "in_progress", "--note", "Investigating",
                     "--idempotency-key", "cli-status-1"]
        code, output, errors = self.run_command(*arguments, json_mode=False)
        self.assertEqual((code, errors), (0, ""))
        revision = ticket_revision(int(self.identifier), self.database)
        self.assertIn("[in_progress]", output)
        self.assertIn(f"Revision: {revision}", output)
        set_status(int(self.identifier), "closed", self.database, note="Fixed")
        code, output, errors = self.run_command(*arguments, json_mode=False)
        self.assertEqual((code, errors), (0, ""))
        self.assertIn("[in_progress]", output)
        self.assertIn(f"Revision: {revision}", output)
        self.assertNotIn(f"Revision: {ticket_revision(int(self.identifier), self.database)}", output)
        self.assertEqual(json.loads(self.run_command("show", self.identifier)[1])["status"], "closed")

    def test_a_different_note_exits_3_and_an_invalid_key_exits_2(self):
        arguments = ("status", self.identifier, "closed", "--idempotency-key", "cli-status-1")
        code, output, errors = self.run_command(*arguments, "--note", "Fixed")
        self.assertEqual((code, errors), (0, ""))
        code, output, errors = self.run_command(*arguments, "--note", "Different")
        self.assertEqual((code, output), (3, ""))
        self.assertIn("different status change", errors)
        self.assertNotIn("Fixed", errors)
        code, output, errors = self.run_command("status", self.identifier, "open", "--idempotency-key", " ")
        self.assertEqual((code, output), (2, ""))
        self.assertIn("Idempotency key", errors)
        self.assertEqual(json.loads(self.run_command("show", self.identifier)[1])["status"], "closed")
        self.assertEqual(len(json.loads(self.run_command("history", self.identifier)[1])), 2)


if __name__ == "__main__":
    unittest.main()
