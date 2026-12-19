import json
import os
from pathlib import Path
import subprocess
import sys
import uuid
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen


ROOT = Path(__file__).resolve().parents[1]
SEND_THROUGH_STUB = """
import contextlib, io, json, os
from ticket_backend import cli
with SmtpStub() as stub:
    os.environ.update(TICKETS_SMTP_HOST="127.0.0.1", TICKETS_SMTP_PORT=str(stub.port))
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        code = cli.main(["--database", "/data/tickets.db", "--json", "send-notifications"])
print(json.dumps({"code": code, "counts": json.loads(output.getvalue()),
                  "recipients": [recipients for _sender, recipients, _data in stub.messages],
                  "unsubscribe": [message["List-Unsubscribe"] for _recipients, message in stub.parsed()]}))
"""
# Make the smoke token's saved keys two days old, as if they had been kept that long.
AGE_TOKEN_KEYS = """
import sqlite3
with sqlite3.connect("/data/tickets.db") as connection:
    connection.execute("UPDATE ticket_submission_keys SET created_at = datetime('now', '-2 days') "
                       "WHERE owner = 'smoke'")
    connection.execute("UPDATE ticket_comment_keys SET created_at = datetime('now', '-2 days') "
                       "WHERE owner = 'smoke'")
    connection.execute("UPDATE ticket_status_keys SET created_at = datetime('now', '-2 days') "
                       "WHERE owner = 'smoke'")
"""


def main() -> int:
    project = f"ticket-smoke-{uuid.uuid4().hex[:12]}"
    compose = ["docker", "compose", "--project-name", project]
    unsubscribe_secret = uuid.uuid4().hex * 2
    environment = {**os.environ, "TICKETS_PORT": "0", "TICKETS_UNSUBSCRIBE_SECRET": unsubscribe_secret}

    def run(*arguments, input=None, check=True):
        result = subprocess.run(
            [*compose, *arguments], cwd=ROOT, check=check, input=input,
            text=True, capture_output=True, env=environment, timeout=180,
        )
        return result.stdout if check else result

    def command(*arguments):
        return json.loads(run("run", "--rm", "-T", "tickets", "--json", *arguments))

    token = None

    def request(base, path, method="GET", payload=None, idempotency_key=None, authorized=True, bearer=None,
                if_match=None, captured=None):
        body = json.dumps(payload).encode() if payload is not None else None
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        if authorized:
            headers["Authorization"] = f"Bearer {bearer or token}"
        if idempotency_key is not None:
            headers["Idempotency-Key"] = idempotency_key
        if if_match is not None:
            headers["If-Match"] = if_match
        with urlopen(Request(base + path, data=body, headers=headers, method=method), timeout=5) as response:
            if captured is not None:
                captured["ETag"] = response.headers["ETag"]
            content = response.read()
            return response.status, json.loads(content) if content else None

    def api_address():
        address = run("port", "api", "8000").strip()
        assert address.startswith("127.0.0.1:"), "API port must be published on loopback"
        return "http://" + address

    try:
        run("build", "--quiet", "tickets")
        uid = int(run("run", "--rm", "-T", "--entrypoint", "python", "tickets",
                      "-c", "import os; print(os.getuid())"))
        assert uid != 0, "Container must run as a non-root user"
        created = command("create", "--title", "Container persistence", "--message", "Keep this ticket")
        identifier = str(created["id"])
        loaded = command("show", identifier)
        assert loaded == created, "Ticket did not survive the first container exiting"
        command("status", identifier, "closed", "--note", "Verified across containers")
        assert command("show", identifier)["status"] == "closed"
        assert len(command("history", identifier)) == 2
        assert command("stats")["total"] == 1
        token = command("token", "create", "smoke")["token"]
        run("up", "-d", "--no-build", "--wait", "--wait-timeout", "30", "api")
        address = api_address()
        try:
            request(address, f"/tickets/{identifier}", authorized=False)
            raise AssertionError("API accepted a request without a token")
        except HTTPError as error:
            assert error.code == 401, f"Expected 401 without a token, got {error.code}"
        status, response = request(address, f"/tickets/{identifier}")
        assert status == 200 and response["status"] == "closed"
        payload = {"title": "HTTP ticket", "message": "Shared with CLI", "email": "requester@example.com"}
        key = uuid.uuid4().hex
        status, submitted = request(address, "/tickets", "POST", payload, key)
        assert status == 201
        status, replayed = request(address, "/tickets", "POST", payload, key)
        assert status == 201 and replayed == submitted
        http_id = str(submitted["id"])
        assert command("show", http_id) == submitted
        reader = command("token", "create", "smoke-reader", "--scope", "tickets:read", "--expires-in", "1")
        assert reader["scopes"] == ["tickets:read"] and reader["expires_at"], "CLI did not create a scoped token"
        status, hidden = request(address, f"/tickets/{http_id}", bearer=reader["token"])
        assert status == 200 and hidden == {**submitted, "email": None}, "Email shown without the emails:read scope"
        try:
            request(address, "/tickets", "POST", payload, bearer=reader["token"])
            raise AssertionError("API accepted a write from a read-only token")
        except HTTPError as error:
            assert error.code == 403, f"Expected 403 for a read-only token, got {error.code}"
        request(address, f"/tickets/{http_id}/status", "PATCH", {"status": "closed", "note": "Done"})
        audited = [(row["method"], row["route"], row["ticket_id"], row["status"])
                   for row in command("audit", "list", "--token", "smoke-reader")]
        assert audited == [("POST", "/tickets", None, 403), ("GET", "/tickets/{ticket_id}", int(http_id), 200)], \
            f"CLI did not see the reader's requests in the audit log: {audited}"
        status, audit_log = request(address, f"/audit?token=smoke&ticket_id={http_id}")
        assert status == 200 and [(row["method"], row["status"]) for row in audit_log] == \
            [("PATCH", 200), ("POST", 201), ("POST", 201)], "API did not show the token's audited requests"
        seen = {}
        status, current = request(address, f"/tickets/{http_id}", captured=seen)
        assert status == 200 and current["status"] == "closed" and seen.get("ETag", "").startswith('"'), \
            f"Ticket response did not include an ETag: {seen}"
        status, repeated = request(address, f"/tickets/{http_id}/status", "PATCH",
                                   {"status": "closed", "note": "Again"}, if_match=seen["ETag"])
        assert status == 200 and repeated["status"] == "closed", "Matching If-Match rejected a current revision"
        try:
            request(address, f"/tickets/{http_id}/status", "PATCH", {"status": "open", "note": "stale"},
                    if_match='"0"')
            raise AssertionError("API applied a status change with a stale If-Match")
        except HTTPError as error:
            assert error.code == 412 and error.headers["ETag"] == seen["ETag"], \
                f"Expected 412 with the current ETag, got {error.code} {error.headers.get('ETag')}"
        assert command("show", http_id)["status"] == "closed", "Stale If-Match changed the ticket"
        limited = command("token", "create", "smoke-limited", "--scope", "tickets:read", "--rate-limit", "2")["token"]
        for _ in range(2):
            assert request(address, "/stats", bearer=limited)[0] == 200, "Token was refused within its rate limit"
        try:
            request(address, "/stats", bearer=limited)
            raise AssertionError("API accepted a request over the token's rate limit")
        except HTTPError as error:
            assert error.code == 429 and error.headers["Retry-After"] == "30", \
                f"Expected 429 with Retry-After: 30, got {error.code} {error.headers.get('Retry-After')}"
        assert [row["status"] for row in command("audit", "list", "--token", "smoke-limited")] == [200, 200], \
            "Rate-limited requests were written to the audit log"
        try:
            request(address, "/audit", bearer=reader["token"])
            raise AssertionError("API showed the audit log to a token without audit:read")
        except HTTPError as error:
            assert error.code == 403, f"Expected 403 for the audit log without its scope, got {error.code}"
        status, refused = request(address, "/audit?token=smoke-reader&status=4xx&since=2000-01-01T00:00:00Z")
        assert status == 200 and [(row["route"], row["status"]) for row in refused] == \
            [("/audit", 403), ("/tickets", 403)], f"API did not filter the audit log by status and time: {refused}"
        assert command("audit", "list", "--token", "smoke-reader", "--since", "2999-01-01") == [], \
            "CLI listed audited requests from before --since"
        status, summary = request(address, "/audit/summary")
        reader_counts = {row["token"]: (row["requests"], row["succeeded"], row["forbidden"]) for row in summary}
        assert status == 200 and reader_counts["smoke-reader"] == (3, 1, 2) and \
            reader_counts["smoke-limited"] == (2, 2, 0), f"API summarized the audit log wrongly: {reader_counts}"
        idle = {row["token"]: row["requests"] for row in command("audit", "summary", "--since", "2999-01-01")}
        assert idle == {"smoke": 0, "smoke-reader": 0, "smoke-limited": 0}, \
            f"CLI summary did not list every active token for an empty window: {idle}"
        events = command("history", http_id)
        assert [event["author"] for event in events] == ["smoke", "smoke"], "CLI did not see status authors"
        assert command("history", identifier)[-1]["author"] is None, "CLI status change gained an author"
        queued = command("outbox", "--status", "pending")
        assert [(row["ticket_id"], row["recipient"]) for row in queued] == [(int(http_id), payload["email"])] * 2, \
            "CLI did not see notifications queued over HTTP"
        run("up", "-d", "--no-build", "--force-recreate", "--wait", "--wait-timeout", "30", "api")
        status, comment = request(api_address(), f"/tickets/{http_id}/comments", "POST", {"body": "From HTTP"})
        assert status == 201 and comment["author"] == "smoke"
        assert command("comments", http_id)[0]["author"] == "smoke", "CLI did not see the comment author"
        comment_url = f"/tickets/{http_id}/comments/{comment['id']}"
        status, edited = request(api_address(), comment_url, "PATCH", {"body": "From HTTP, edited"})
        assert status == 200 and edited["edited_by"] == "smoke" and edited["edited_at"], "API did not edit a comment"
        assert command("comments", http_id) == [edited], "CLI did not see the comment edit"
        local_comment = command("comment", http_id, "From the terminal")
        # The reader lacks tickets:write, and the API's token did not write the terminal's comment.
        for method, url, body in (("PATCH", comment_url, {"body": "Not mine"}),
                                  ("DELETE", f"/tickets/{http_id}/comments/{local_comment['id']}", None)):
            try:
                request(api_address(), url, method, body, bearer=reader["token"] if method == "PATCH" else None)
                raise AssertionError(f"API allowed {method} on a comment the token may not change")
            except HTTPError as error:
                assert error.code == 403, f"Expected 403 changing another author's comment, got {error.code}"
        assert request(api_address(), comment_url, "DELETE") == (204, None), "API did not delete its own comment"
        assert command("comments", http_id) == [local_comment], "CLI still listed a deleted comment"
        command("delete-comment", http_id, str(local_comment["id"]))
        assert command("comments", http_id) == [], "CLI did not delete a comment"
        comment_key = "comment-" + key
        status, noted = request(api_address(), f"/tickets/{http_id}/comments", "POST", {"body": "Keyed note"},
                                comment_key)
        assert status == 201 and noted["author"] == "smoke"
        status, repeated_note = request(api_address(), f"/tickets/{http_id}/comments", "POST", {"body": "Keyed note"},
                                        comment_key)
        assert status == 201 and repeated_note == noted, "Comment retry did not return the original"
        try:
            request(api_address(), f"/tickets/{http_id}/comments", "POST", {"body": "Different note"}, comment_key)
            raise AssertionError("API added a comment when its idempotency key was reused for a different body")
        except HTTPError as error:
            assert error.code == 409, f"Expected 409 for a conflicting comment key, got {error.code}"
        bodies = [row["body"] for row in command("comments", http_id)]
        assert bodies == ["Keyed note"], f"Conflicting comment key wrote a comment: {bodies}"
        status, restored = request(api_address(), f"/tickets/{http_id}")
        assert status == 200 and restored["status"] == "closed"
        status, replayed = request(api_address(), "/tickets", "POST", payload, key)
        assert status == 201 and replayed == submitted, "Retry did not survive container recreation"
        assert command("show", http_id)["status"] == "closed", "Retry changed the current ticket"
        assert command("stats")["total"] == 2, "Retry created a duplicate ticket"
        assert len(command("history", http_id)) == 2, "Retry added duplicate history"
        assert len(command("outbox")) == 2, "Retry queued a duplicate notification"
        status, labelled = request(api_address(), f"/tickets/{http_id}/labels/Billing", "PUT")
        assert status == 200 and labelled == {"ticket_id": int(http_id), "labels": ["billing"]}
        assert command("labels", http_id)["labels"] == ["billing"], "CLI did not see a label added over HTTP"
        assert command("label", identifier, "billing", "urgent")["labels"] == ["billing", "urgent"]
        status, found = request(api_address(), "/tickets?label=billing")
        assert status == 200 and [row["id"] for row in found] == [int(http_id), int(identifier)], \
            "API did not filter by a label added from the CLI"
        assert request(api_address(), "/labels")[1] == [{"label": "billing", "tickets": 2, "unresolved": 0},
                                                        {"label": "urgent", "tickets": 1, "unresolved": 0}]
        assert request(api_address(), f"/tickets/{identifier}/labels/urgent", "DELETE")[1]["labels"] == ["billing"]
        assert [row["id"] for row in command("list", "--label", "billing", "--label", "urgent")] == [], \
            "CLI still saw a label removed over HTTP"
        smtp = ["-e", "TICKETS_SMTP_FROM=support@example.com", "-e", "TICKETS_SMTP_SECURITY=none"]
        refused = run("run", "--rm", "-T", "-e", "TICKETS_SMTP_HOST=127.0.0.1", "-e", "TICKETS_SMTP_PORT=1", *smtp,
                      "tickets", "send-notifications", check=False)
        assert refused.returncode == 4 and "Could not connect" in refused.stderr, "Unreachable SMTP was not reported"
        assert [row["attempts"] for row in command("outbox")] == [0, 0], "Unreachable SMTP claimed notifications"
        # Run the image's sender against the test SMTP stub inside the same container, so no mail leaves it.
        driver = (ROOT / "tests" / "smtp_stub.py").read_text() + SEND_THROUGH_STUB
        delivered = json.loads(run("run", "--rm", "-T", *smtp, "--entrypoint", "python", "tickets", "-",
                                   input=driver).strip().splitlines()[-1])
        assert delivered == {"code": 0, "counts": {"sent": 2, "retrying": 0, "failed": 0},
                             "recipients": [[payload["email"]]] * 2, "unsubscribe": [None] * 2}, \
            f"SMTP delivery failed: {delivered}"
        assert {row["status"] for row in command("outbox")} == {"sent"}, "CLI did not see sent notifications"
        assert command("retry-notifications") == [], "Nothing should need retrying"
        status, outbox = request(api_address(), f"/notifications?ticket_id={http_id}")
        assert status == 200 and [(row["status"], row["recipient"]) for row in outbox] == \
            [("sent", payload["email"])] * 2, "API did not see notifications sent by the CLI"
        assert request(api_address(), "/notifications/retry", "POST", {}) == (200, []), "API retried a sent message"
        try:
            request(api_address(), "/notifications", bearer=reader["token"])
            raise AssertionError("API showed the outbox to a token without notifications:read")
        except HTTPError as error:
            assert error.code == 403, f"Expected 403 for the outbox without its scope, got {error.code}"
        # A suppression added over HTTP stops the image's sender, and the CLI lifts it so a retry is delivered.
        status, suppressed = request(api_address(), "/suppressions", "POST", {"address": payload["email"]})
        assert status == 201 and suppressed["reason"] == "manual", "API did not suppress the address"
        assert [row["address"] for row in command("suppressions", "list")] == [payload["email"]], \
            "CLI did not see the API's suppression"
        try:
            request(api_address(), "/suppressions", bearer=reader["token"])
            raise AssertionError("API showed suppressions to a token without notifications:read")
        except HTTPError as error:
            assert error.code == 403, f"Expected 403 for suppressions without their scope, got {error.code}"
        request(api_address(), f"/tickets/{http_id}/status", "PATCH", {"status": "in_progress"})
        skipped = json.loads(run("run", "--rm", "-T", *smtp, "--entrypoint", "python", "tickets", "-",
                                 input=driver).strip().splitlines()[-1])
        assert skipped == {"code": 0, "counts": {"sent": 0, "retrying": 0, "failed": 1}, "recipients": [],
                           "unsubscribe": []}, \
            f"Sender did not skip the suppressed address: {skipped}"
        assert command("suppressions", "remove", payload["email"])["id"] == suppressed["id"]
        assert request(api_address(), "/suppressions") == (200, []), "API still listed the removed suppression"
        status, requeued = request(api_address(), "/notifications/retry", "POST", {})
        assert status == 200 and [row["status"] for row in requeued] == ["pending"], "Retry skipped the address"
        resent = json.loads(run("run", "--rm", "-T", *smtp, "--entrypoint", "python", "tickets", "-",
                                input=driver).strip().splitlines()[-1])
        assert resent["counts"]["sent"] == 1, f"Notification was not sent after the suppression was removed: {resent}"
        # With the API's secret, the image's sender links each message to an unsubscribe page that needs no token.
        request(api_address(), f"/tickets/{http_id}/status", "PATCH", {"status": "closed"})
        linked = json.loads(run("run", "--rm", "-T", *smtp, "-e", "TICKETS_UNSUBSCRIBE_URL=http://localhost:8000",
                                "-e", f"TICKETS_UNSUBSCRIBE_SECRET={unsubscribe_secret}", "--entrypoint", "python",
                                "tickets", "-", input=driver).strip().splitlines()[-1])
        [link] = linked["unsubscribe"]
        assert linked["counts"]["sent"] == 1 and link.startswith("<http://localhost:8000/unsubscribe/"), \
            f"Sender did not add an unsubscribe link: {linked}"
        page = api_address() + urlsplit(link.strip("<>")).path
        with urlopen(page, timeout=5) as response:
            assert response.status == 200 and b'method="post"' in response.read(), "Unsubscribe page did not load"
        assert command("suppressions", "list") == [], "Opening the unsubscribe page unsubscribed the requester"
        with urlopen(Request(page, data=b"List-Unsubscribe=One-Click", method="POST"), timeout=5) as response:
            assert response.status == 200, "One-click unsubscribe failed"
        assert [(row["address"], row["reason"]) for row in command("suppressions", "list")] == \
            [(payload["email"], "unsubscribed")], "CLI did not see the requester's unsubscribe"
        try:
            urlopen(Request(page[:-1] + ("A" if page[-1] != "A" else "B"), data=b"", method="POST"), timeout=5)
            raise AssertionError("API accepted a forged unsubscribe link")
        except HTTPError as error:
            assert error.code == 404, f"Expected 404 for a forged unsubscribe link, got {error.code}"
        # The terminal has its own keys, so the token's key with other content is a new ticket, not a conflict.
        local = command("create", "--title", "CLI ticket", "--message", "Same key as the token",
                        "--idempotency-key", key)
        assert local["id"] not in (created["id"], submitted["id"]), "CLI shared an API token's idempotency key"
        status, replayed = request(api_address(), "/tickets", "POST", payload, key)
        assert status == 201 and replayed == submitted, "CLI key changed the token's replay"
        local_comment = command("comment", http_id, "Same key as the token", "--idempotency-key", comment_key)
        assert local_comment["id"] != noted["id"], "CLI shared an API token's comment key"
        status, replayed_note = request(api_address(), f"/tickets/{http_id}/comments", "POST", {"body": "Keyed note"},
                                        comment_key)
        assert status == 201 and replayed_note == noted, "CLI comment key changed the token's replay"
        status_key = "status-" + key
        seen = {}
        status, before_move = request(api_address(), f"/tickets/{http_id}", captured=seen)
        assert status == 200 and before_move["status"] == "closed"
        move = {"status": "in_progress", "note": "Working"}
        history_at_move = len(command("history", http_id))
        moved_tag = {}
        status, moved = request(api_address(), f"/tickets/{http_id}/status", "PATCH", move, status_key,
                                if_match=seen["ETag"], captured=moved_tag)
        assert status == 200 and moved["status"] == "in_progress" and moved_tag.get("ETag", "").startswith('"')
        repeated_tag = {}
        status, repeated_move = request(api_address(), f"/tickets/{http_id}/status", "PATCH", move, status_key,
                                        if_match=seen["ETag"], captured=repeated_tag)
        assert status == 200 and repeated_move == moved and repeated_tag["ETag"] == moved_tag["ETag"], \
            "Status retry did not return the original response"
        try:
            request(api_address(), f"/tickets/{http_id}/status", "PATCH",
                    {"status": "in_progress", "note": "Different"}, status_key, if_match=seen["ETag"])
            raise AssertionError("API applied a status change when its idempotency key was reused")
        except HTTPError as error:
            assert error.code == 409, f"Expected 409 for a conflicting status key, got {error.code}"
        assert len(command("history", http_id)) == history_at_move + 1, "Conflicting status key wrote history"
        local_status = command("status", http_id, "closed", "--note", "From the CLI", "--idempotency-key", status_key)
        assert local_status["status"] == "closed", "CLI did not apply its own status key"
        replay_tag = {}
        status, replayed_move = request(api_address(), f"/tickets/{http_id}/status", "PATCH", move, status_key,
                                        if_match=seen["ETag"], captured=replay_tag)
        assert status == 200 and replayed_move == moved and replay_tag["ETag"] == moved_tag["ETag"], \
            "Status retry followed a later change"
        assert command("show", http_id)["status"] == "closed", "Status retry changed the current ticket"
        # Rotation keeps the token's name, so its keys still replay; the grace period keeps the old secret working.
        rotated = command("token", "rotate", "smoke", "--grace-period", "5")
        assert rotated["name"] == "smoke" and rotated["previous_valid_until"], "CLI did not rotate with a grace period"
        for secret in (token, rotated["token"]):
            assert request(api_address(), "/stats", bearer=secret)[0] == 200, "A secret was refused during the grace"
        previous_used = command("audit", "list", "--token", "smoke", "--secret", "previous")
        assert previous_used and all(row["previous_secret"] for row in previous_used), \
            "CLI did not list requests made with the previous secret"
        status, replayed = request(api_address(), "/tickets", "POST", payload, key, bearer=rotated["token"])
        assert status == 201 and replayed == submitted, "Rotated token lost its idempotency keys"
        previous, token = token, command("token", "rotate", "smoke")["token"]
        for secret in (previous, rotated["token"]):
            try:
                request(api_address(), "/stats", bearer=secret)
                raise AssertionError("API accepted a secret retired by rotation")
            except HTTPError as error:
                assert error.code == 401, f"Expected 401 for a retired secret, got {error.code}"
        assert request(api_address(), "/stats")[0] == 200, "API refused the rotated token"
        assert command("keys", "prune", "--older-than", "1") == {"deleted": 0}, "Pruning deleted fresh keys"
        run("run", "--rm", "-T", "--entrypoint", "python", "tickets", "-c", AGE_TOKEN_KEYS)
        assert command("keys", "prune", "--older-than", "1") == {"deleted": 3}, "CLI did not prune the old keys"
        status, renewed = request(api_address(), "/tickets", "POST", payload, key)
        assert status == 201 and renewed["id"] != submitted["id"], "API replayed a pruned idempotency key"
        status, renewed_note = request(api_address(), f"/tickets/{http_id}/comments", "POST", {"body": "Keyed note"},
                                       comment_key)
        assert status == 201 and renewed_note["id"] != noted["id"], "API replayed a pruned comment key"
        history_before = len(command("history", http_id))
        current = {}
        status, _closed = request(api_address(), f"/tickets/{http_id}", captured=current)
        assert status == 200 and _closed["status"] == "closed"
        # The saved key required the older ETag. Reusing the key with the current one applies only after pruning;
        # otherwise it conflicts and leaves the ticket closed.
        status, renewed_move = request(api_address(), f"/tickets/{http_id}/status", "PATCH", move, status_key,
                                       if_match=current["ETag"])
        assert status == 200 and renewed_move["status"] == "in_progress", "Pruned status key was not applied"
        assert len(command("history", http_id)) == history_before + 1, "API replayed a pruned status key"
        command("token", "revoke", "smoke")
        try:
            request(api_address(), "/stats")
            raise AssertionError("API accepted a revoked token")
        except HTTPError as error:
            assert error.code == 401, f"Expected 401 for a revoked token, got {error.code}"
        print("Docker CLI/API sharing, API tokens with scopes and rotation, status attribution, conditional status "
              "updates, comment edits, the audit log, rate limits, "
              "notification outbox, its API, and SMTP delivery, persistent per-token retries, comment retries, "
              "status retries, and key pruning, container recreation, and non-root execution passed.")
        return 0
    except subprocess.CalledProcessError as error:
        print(error.stderr, file=sys.stderr)
        return 1
    finally:
        subprocess.run([*compose, "down", "--volumes"], cwd=ROOT, check=True,
                       stdout=subprocess.DEVNULL, env=environment, timeout=60)


if __name__ == "__main__":
    raise SystemExit(main())
