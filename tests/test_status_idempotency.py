from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import threading
import unittest

from ticket_backend.database import connect, initialize
from ticket_backend.notifications import list_notifications
from ticket_backend.submissions import status_key_revision
from ticket_backend.tickets import (
    IdempotencyConflictError, StaleTicketError, TicketNotFoundError, create_ticket, get_ticket, set_status,
    ticket_history, ticket_revision,
)


class StatusIdempotencyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.database = Path(directory.name) / "tickets.db"
        self.ticket = create_ticket("Login", "Cannot sign in", self.database, email="pat@example.com")

    def change(self, key="status-1", status="in_progress", note="Investigating", ticket_id=None, author=None,
               revisions=None):
        return set_status(self.ticket["id"] if ticket_id is None else ticket_id, status, self.database, note=note,
                          author=author, revisions=revisions, idempotency_key=key)

    def counts(self):
        with closing(connect(self.database)) as connection:
            return tuple(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                         for table in ("ticket_events", "ticket_notifications", "ticket_status_keys"))

    def test_retry_returns_the_original_ticket_and_writes_nothing_else(self):
        first = self.change(note=" Investigating ")
        self.assertEqual(self.change(), first)
        self.assertEqual(self.counts(), (2, 2, 1))
        self.assertEqual([event["note"] for event in ticket_history(self.ticket["id"], self.database)],
                         ["", "Investigating"])
        self.assertEqual(status_key_revision("status-1", None, self.ticket["id"], self.database),
                         ticket_revision(self.ticket["id"], self.database))

    def test_replay_ignores_a_later_change_and_does_not_queue_again(self):
        first = self.change()
        revision = status_key_revision("status-1", None, self.ticket["id"], self.database)
        set_status(self.ticket["id"], "closed", self.database, note="Fixed")
        self.assertEqual(self.change(), first)
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "closed")
        self.assertEqual([event["to_status"] for event in ticket_history(self.ticket["id"], self.database)],
                         ["open", "in_progress", "closed"])
        self.assertEqual(self.counts(), (3, 3, 1))
        self.assertEqual(status_key_revision("status-1", None, self.ticket["id"], self.database), revision)
        self.assertNotEqual(revision, ticket_revision(self.ticket["id"], self.database))

    def test_different_status_note_or_revisions_conflict_without_writing(self):
        revision = ticket_revision(self.ticket["id"], self.database)
        first = self.change(revisions=(revision,))
        for arguments in (
            {"status": "closed"},
            {"note": "Different note"},
            {"revisions": None},
            {"revisions": (revision, revision + 1)},
        ):
            with self.subTest(arguments=arguments), self.assertRaises(IdempotencyConflictError):
                self.change(**arguments)
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "in_progress")
        self.assertEqual([event["note"] for event in ticket_history(self.ticket["id"], self.database)],
                         ["", "Investigating"])
        self.assertEqual(len(list_notifications(self.database)), 2)
        self.assertEqual(self.change(revisions=(revision,)), first)
        # The same revisions match in either order, and surrounding whitespace is the same note.
        self.assertEqual(self.change(note="  Investigating", revisions=(revision, revision)), first)

    def test_an_unchanged_status_reserves_the_key(self):
        self.change(status="open", note="Already open")
        set_status(self.ticket["id"], "closed", self.database, note="Fixed")
        self.assertEqual(self.change(status="open", note="Already open")["status"], "open")
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "closed")
        self.assertEqual(self.counts(), (2, 2, 1))
        with self.assertRaises(IdempotencyConflictError):
            self.change(status="open", note="Other")

    def test_a_stale_revision_does_not_reserve_the_key(self):
        revision = ticket_revision(self.ticket["id"], self.database)
        set_status(self.ticket["id"], "closed", self.database)
        with self.assertRaises(StaleTicketError):
            self.change(revisions=(revision,))
        self.assertEqual(self.counts(), (2, 2, 0))
        current = ticket_revision(self.ticket["id"], self.database)
        first = self.change(status="open", note="Reopened", revisions=(current,))
        self.assertEqual(self.change(status="open", note="Reopened", revisions=(current,)), first)
        self.assertEqual(self.counts(), (3, 3, 1))

    def test_the_same_key_on_another_ticket_or_from_another_author_is_a_new_change(self):
        other = create_ticket("Billing", "Wrong invoice", self.database, email="pat@example.com")
        first = self.change()
        second = self.change(ticket_id=other["id"], note="Billing")
        self.assertEqual(second["status"], "in_progress")
        self.assertNotEqual(second["id"], first["id"])
        alice = self.change(author="alice", status="closed", note="From alice")
        self.assertEqual(alice["status"], "closed")
        self.assertEqual(self.change(), first)
        self.assertEqual(self.change(author="alice", status="closed", note="From alice"), alice)
        with self.assertRaises(IdempotencyConflictError):
            self.change(author="alice", note="Other")
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "closed")

    def test_unkeyed_changes_are_applied_again_and_invalid_keys_write_nothing(self):
        self.change(key=None)
        set_status(self.ticket["id"], "closed", self.database, note="Fixed")
        set_status(self.ticket["id"], "in_progress", self.database, note="Again")
        self.assertEqual([event["to_status"] for event in ticket_history(self.ticket["id"], self.database)],
                         ["open", "in_progress", "closed", "in_progress"])
        self.assertEqual(self.counts()[2], 0)
        for key in ("", " ", "has space", "x" * 129, "café", 1, True):
            with self.subTest(key=key), self.assertRaises(ValueError):
                self.change(key)
        self.assertEqual(self.counts()[2], 0)

    def test_a_missing_ticket_does_not_reserve_the_key(self):
        with self.assertRaises(TicketNotFoundError):
            self.change(ticket_id=99)
        self.assertEqual(self.counts(), (1, 1, 0))
        first = self.change()
        self.assertEqual(self.change(), first)

    def test_concurrent_retries_record_one_change(self):
        initialize(self.database)
        barrier = threading.Barrier(6)

        def submit(_):
            barrier.wait(timeout=5)
            return self.change()

        with ThreadPoolExecutor(max_workers=6) as pool:
            rows = list(pool.map(submit, range(6)))
        self.assertTrue(all(row == rows[0] for row in rows))
        self.assertEqual(self.counts(), (2, 2, 1))

    def test_concurrent_conflicting_requests_have_one_winner(self):
        initialize(self.database)
        barrier = threading.Barrier(2)

        def submit(status):
            barrier.wait(timeout=5)
            try:
                return self.change(status=status)
            except IdempotencyConflictError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            rows = list(pool.map(submit, ("in_progress", "closed")))
        winners = [row for row in rows if row is not None]
        self.assertEqual(len(winners), 1)
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], winners[0]["status"])
        self.assertEqual(self.counts(), (2, 2, 1))

    def test_failed_key_record_rolls_back_the_change_and_its_notification(self):
        with closing(connect(self.database)) as connection:
            connection.executescript("""
                CREATE TRIGGER reject_status_key BEFORE INSERT ON ticket_status_keys
                BEGIN SELECT RAISE(ABORT, 'Simulated status key failure'); END;
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.change()
        self.assertEqual(get_ticket(self.ticket["id"], self.database)["status"], "open")
        self.assertEqual(self.counts(), (1, 1, 0))
        with closing(connect(self.database)) as connection:
            connection.execute("DROP TRIGGER reject_status_key")
        first = self.change()
        self.assertEqual(self.change(), first)
        self.assertEqual(self.counts(), (2, 2, 1))

    def test_existing_database_gains_status_keys_without_rewriting_history(self):
        kept = set_status(self.ticket["id"], "closed", self.database, note="Keep")
        with closing(connect(self.database)) as connection:
            connection.execute("DROP TABLE ticket_status_keys")
        first = self.change(status="open", note="Reopened")
        self.assertEqual(self.change(status="open", note="Reopened"), first)
        self.assertEqual([event["note"] for event in ticket_history(self.ticket["id"], self.database)],
                         ["", "Keep", "Reopened"])
        self.assertEqual(kept["status"], "closed")
        self.assertEqual(self.counts(), (3, 3, 1))


if __name__ == "__main__":
    unittest.main()
