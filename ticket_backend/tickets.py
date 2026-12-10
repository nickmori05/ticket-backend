"""Tickets, their status history, and comments.

Comments can be edited and deleted. A change made with an author (an API token) is allowed only on that author's own
comments; one made without (the terminal) is allowed on any. Neither keeps the replaced text.
"""

from contextlib import closing
from pathlib import Path

from ticket_backend.database import DEFAULT_DATABASE, connect
from ticket_backend.labels import label_filter
from ticket_backend.notifications import queue_notification
from ticket_backend.submissions import (
    require_key, save_comment, save_status, save_submission, saved_comment, saved_status, saved_submission,
)
from ticket_backend.validation import optional_author, optional_email, require_id, require_page, require_text


STATUSES = ("open", "in_progress", "closed")
_COMMENT_COLUMNS = "id, ticket_id, body, author, created_at, edited_at, edited_by"


class TicketNotFoundError(LookupError):
    pass


class IdempotencyConflictError(ValueError):
    pass


class StaleTicketError(Exception):
    """A status change named a revision that is no longer the ticket's latest history entry."""

    def __init__(self, revision: int):
        self.revision = revision
        super().__init__(f"The ticket has changed since that revision; its current revision is {revision}.")


def _canonical_revisions(revisions: tuple[int, ...] | None) -> tuple[int, ...] | None:
    """Return revisions in a stable order, so an If-Match list matches however the client ordered it."""
    if revisions is None:
        return None
    return tuple(sorted(set(revisions)))


def _same_status_request(saved: dict, status: str, note: str, revisions: tuple[int, ...] | None) -> bool:
    recorded = saved["revisions"]
    recorded_revisions = None if recorded is None else tuple(recorded)
    return saved["status"] == status and saved["note"] == note and recorded_revisions == _canonical_revisions(revisions)


def _require_revisions(revisions: tuple[int, ...] | None) -> tuple[int, ...] | None:
    """Reject anything other than None or one or more revision ids small enough for SQLite."""
    if revisions is None:
        return None
    if type(revisions) is not tuple or not revisions:
        raise ValueError("Revisions must be one or more non-negative integers.")
    for revision in revisions:
        # bool is an int subclass, and a boolean is not a revision a client could have read.
        if type(revision) is not int or not 0 <= revision <= 2**63 - 1:
            raise ValueError("Revision must be a non-negative integer.")
    return revisions


class CommentNotFoundError(LookupError):
    pass


class CommentPermissionError(Exception):
    """Raised when an author tries to change a comment written by someone else."""


def create_ticket(
    title: str,
    message: str,
    database: Path = DEFAULT_DATABASE,
    *,
    idempotency_key: str | None = None,
    author: str | None = None,
    email: str | None = None,
) -> dict:
    """Create a ticket with its initial history entry, or replay the saved response for a reused key.

    Keys belong to the author, so each token, and the terminal (no author), has its own.
    Raises IdempotencyConflictError when this author already used the key for different content.
    """
    title = require_text(title, "Title", 120)
    message = require_text(message, "Message", 10_000)
    author = optional_author(author)
    email = optional_email(email)
    idempotency_key = require_key(idempotency_key)
    with closing(connect(database)) as connection:
        with connection:
            if idempotency_key is not None:
                connection.execute("BEGIN IMMEDIATE")
                ticket = saved_submission(connection, idempotency_key, author)
                if ticket is not None:
                    # Responses saved before tickets had an email have no email key.
                    if ticket["title"] != title or ticket["message"] != message or ticket.get("email") != email:
                        raise IdempotencyConflictError("Idempotency key was already used for different ticket content.")
                    return ticket
            cursor = connection.execute(
                "INSERT INTO tickets (title, message, email) VALUES (?, ?, ?)",
                (title, message, email),
            )
            row = connection.execute(
                "SELECT * FROM tickets WHERE id = ?", (cursor.lastrowid,)
            ).fetchone()
            event = connection.execute(
                "INSERT INTO ticket_events (ticket_id, to_status, author) VALUES (?, 'open', ?)",
                (row["id"], author),
            )
            queue_notification(connection, row, event.lastrowid, "received",
                               f"We received your ticket #{row['id']}. Its status is open.\n\n{message}")
            ticket = dict(row)
            if idempotency_key is not None:
                save_submission(connection, idempotency_key, author, ticket)
        return ticket


def ticket_state(ticket_id: int, database: Path = DEFAULT_DATABASE) -> tuple[dict, int]:
    """Return a ticket and its revision, read in one transaction.

    The revision is the id of the latest history entry, or 0 when a ticket has none. Comments do not move it,
    and a status change does, because that change inserts a history entry.
    """
    ticket_id = require_id(ticket_id)
    with closing(connect(database)) as connection:
        with connection:
            row = connection.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise TicketNotFoundError(f"Ticket #{ticket_id} was not found.")
            ticket = dict(row)
            revision = connection.execute(
                "SELECT MAX(id) AS revision FROM ticket_events WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()["revision"]
    return ticket, int(revision or 0)


def get_ticket(ticket_id: int, database: Path = DEFAULT_DATABASE) -> dict:
    """Return one ticket, raising TicketNotFoundError when it does not exist."""
    ticket, _revision = ticket_state(ticket_id, database)
    return ticket


def ticket_revision(ticket_id: int, database: Path = DEFAULT_DATABASE) -> int:
    """Return the id of a ticket's latest history entry, or 0 when it has none."""
    _ticket, revision = ticket_state(ticket_id, database)
    return revision


def list_tickets(
    database: Path = DEFAULT_DATABASE,
    limit: int = 20,
    *,
    offset: int = 0,
    status: str | None = None,
    search: str | None = None,
    labels: list[str] | None = None,
) -> list[dict]:
    """Return tickets newest first, optionally filtered by status, literal text in the title or message, and labels.

    A ticket matches labels only when it has every one of them.
    """
    require_page(limit, offset)
    if status is not None and status not in STATUSES:
        raise ValueError(f"Status must be one of: {', '.join(STATUSES)}.")
    clauses = []
    parameters = []
    if status is not None:
        clauses.append("status = ?")
        parameters.append(status)
    if search is not None:
        search = require_text(search, "Search", 200)
        clauses.append("(instr(lower(title), lower(?)) > 0 OR instr(lower(message), lower(?)) > 0)")
        parameters.extend((search, search))
    labelled = label_filter(labels)
    if labelled is not None:
        clauses.append(labelled[0])
        parameters.extend(labelled[1])
    where = " WHERE " + " AND ".join(clauses) if clauses else ""
    with closing(connect(database)) as connection:
        return [
            dict(row) for row in connection.execute(
                "SELECT * FROM tickets" + where + " ORDER BY id DESC LIMIT ? OFFSET ?",
                (*parameters, limit, offset),
            )
        ]


def set_status(
    ticket_id: int,
    status: str,
    database: Path = DEFAULT_DATABASE,
    *,
    note: str = "",
    author: str | None = None,
    revisions: tuple[int, ...] | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Change a ticket's status, recording a history entry and queuing a notification in one transaction.

    Setting the current status again returns the ticket unchanged and records nothing. When revisions is given,
    the change applies only if the ticket's latest history entry is one of them; otherwise StaleTicketError
    is raised and nothing is written. None keeps the previous behavior and overwrites unconditionally.

    A key belongs to the author and to one ticket. Reusing it for the same status, note, and revisions returns
    the ticket from that change and writes nothing else, even if the ticket has since moved on. Different
    content raises IdempotencyConflictError. A missing ticket, a stale revision, or invalid input does not
    reserve the key.
    """
    ticket_id = require_id(ticket_id)
    if status not in STATUSES:
        raise ValueError(f"Status must be one of: {', '.join(STATUSES)}.")
    if not isinstance(note, str) or len(note.strip()) > 500:
        raise ValueError("Note must be text of at most 500 characters.")
    note = note.strip()
    author = optional_author(author)
    revisions = _require_revisions(revisions)
    idempotency_key = require_key(idempotency_key)
    with closing(connect(database)) as connection:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
            ).fetchone()
            if row is None:
                raise TicketNotFoundError(f"Ticket #{ticket_id} was not found.")
            if idempotency_key is not None:
                # A retry is answered before the revision check. The revision it named may no longer be current,
                # and applying the change again would record a second history entry and queue another notification.
                saved = saved_status(connection, idempotency_key, author, ticket_id)
                if saved is not None:
                    if not _same_status_request(saved, status, note, revisions):
                        raise IdempotencyConflictError(
                            "Idempotency key was already used for a different status change.")
                    return saved["ticket"]
            current = connection.execute(
                "SELECT MAX(id) AS revision FROM ticket_events WHERE ticket_id = ?", (ticket_id,)
            ).fetchone()["revision"]
            # Check before the unchanged-status shortcut, so a client that read an older entry is rejected
            # even when the status now happens to be the one it asked for.
            if revisions is not None and int(current or 0) not in revisions:
                raise StaleTicketError(int(current or 0))
            if row["status"] == status:
                ticket = dict(row)
                revision = int(current or 0)
            else:
                connection.execute("UPDATE tickets SET status = ? WHERE id = ?", (status, ticket_id))
                event = connection.execute(
                    """INSERT INTO ticket_events (ticket_id, from_status, to_status, note, author)
                       VALUES (?, ?, ?, ?, ?)""",
                    (ticket_id, row["status"], status, note, author),
                )
                body = f"Ticket #{ticket_id} changed from {row['status']} to {status}."
                queue_notification(connection, row, event.lastrowid, f"is now {status}",
                                   body + (f"\n\n{note}" if note else ""))
                ticket = dict(connection.execute(
                    "SELECT * FROM tickets WHERE id = ?", (ticket_id,)
                ).fetchone())
                revision = int(event.lastrowid)
            if idempotency_key is not None:
                recorded = _canonical_revisions(revisions)
                save_status(connection, idempotency_key, author, ticket_id, {
                    "status": status,
                    "note": note,
                    "revisions": None if recorded is None else list(recorded),
                    "revision": revision,
                    "ticket": ticket,
                })
            return ticket


def ticket_history(ticket_id: int, database: Path = DEFAULT_DATABASE) -> list[dict]:
    """Return a ticket's status changes, oldest first."""
    ticket_id = require_id(ticket_id)
    with closing(connect(database)) as connection:
        if connection.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,)).fetchone() is None:
            raise TicketNotFoundError(f"Ticket #{ticket_id} was not found.")
        return [
            dict(row) for row in connection.execute(
                "SELECT * FROM ticket_events WHERE ticket_id = ? ORDER BY id", (ticket_id,)
            )
        ]


def statistics(database: Path = DEFAULT_DATABASE) -> dict:
    """Count tickets by status, including statuses with no tickets."""
    with closing(connect(database)) as connection:
        counts = dict.fromkeys(STATUSES, 0)
        for row in connection.execute("SELECT status, COUNT(*) AS count FROM tickets GROUP BY status"):
            counts[row["status"]] = row["count"]
    return {"total": sum(counts.values()), "by_status": counts}


def add_comment(
    ticket_id: int,
    body: str,
    database: Path = DEFAULT_DATABASE,
    *,
    author: str | None = None,
    idempotency_key: str | None = None,
) -> dict:
    """Add a comment to a ticket in any status, or replay the saved comment for a reused key.

    Keys belong to the author and to one ticket, so each token, and the terminal (no author), has its own on each
    ticket. The same key on another ticket is a new comment. Raises IdempotencyConflictError when this author
    already used the key on this ticket for a different body. A comment does not change the ticket's status or
    history.
    """
    ticket_id = require_id(ticket_id)
    body = require_text(body, "Comment", 5_000)
    author = optional_author(author)
    idempotency_key = require_key(idempotency_key)
    with closing(connect(database)) as connection:
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,)).fetchone() is None:
                raise TicketNotFoundError(f"Ticket #{ticket_id} was not found.")
            if idempotency_key is not None:
                comment = saved_comment(connection, idempotency_key, author, ticket_id)
                if comment is not None:
                    if comment["body"] != body:
                        raise IdempotencyConflictError("Idempotency key was already used for a different comment.")
                    return comment
            cursor = connection.execute(
                "INSERT INTO ticket_comments (ticket_id, body, author) VALUES (?, ?, ?)",
                (ticket_id, body, author),
            )
            comment = dict(connection.execute(
                f"SELECT {_COMMENT_COLUMNS} FROM ticket_comments WHERE id = ?", (cursor.lastrowid,)
            ).fetchone())
            if idempotency_key is not None:
                save_comment(connection, idempotency_key, author, comment)
            return comment


def _changeable_comment(connection, ticket_id: int, comment_id: int, author: str | None):
    if connection.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,)).fetchone() is None:
        raise TicketNotFoundError(f"Ticket #{ticket_id} was not found.")
    row = connection.execute(
        f"SELECT {_COMMENT_COLUMNS} FROM ticket_comments WHERE id = ? AND ticket_id = ? AND deleted_at IS NULL",
        (comment_id, ticket_id),
    ).fetchone()
    if row is None:
        raise CommentNotFoundError(f"Comment #{comment_id} was not found on ticket #{ticket_id}.")
    if author is not None and row["author"] != author:
        raise CommentPermissionError(f"Comment #{comment_id} was written by someone else; {author} can only change "
                                     "its own comments.")
    return row


def edit_comment(
    ticket_id: int,
    comment_id: int,
    body: str,
    database: Path = DEFAULT_DATABASE,
    *,
    author: str | None = None,
) -> dict:
    """Replace a comment's text, recording when and by whom. The previous text is not kept, including in the
    response saved for the comment's idempotency key, so retrying the original body with that key is a conflict.

    With an author, only that author's comments can be edited; raises CommentPermissionError otherwise. Raises
    CommentNotFoundError for a comment that is missing, deleted, or on another ticket. Saving the same text again
    returns the comment unchanged.
    """
    ticket_id = require_id(ticket_id)
    comment_id = require_id(comment_id, "Comment ID")
    body = require_text(body, "Comment", 5_000)
    author = optional_author(author)
    with closing(connect(database)) as connection:
        # Overwrite the replaced text in the file instead of leaving it in free pages.
        connection.execute("PRAGMA secure_delete = ON")
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            row = _changeable_comment(connection, ticket_id, comment_id, author)
            if row["body"] == body:
                return dict(row)
            connection.execute(
                "UPDATE ticket_comments SET body = ?, edited_at = CURRENT_TIMESTAMP, edited_by = ? WHERE id = ?",
                (body, author, comment_id),
            )
            # A saved retry response would otherwise keep the replaced text.
            connection.execute(
                "UPDATE ticket_comment_keys SET response_json = json_set(response_json, '$.body', ?) "
                "WHERE comment_id = ?",
                (body, comment_id),
            )
            return dict(connection.execute(
                f"SELECT {_COMMENT_COLUMNS} FROM ticket_comments WHERE id = ?", (comment_id,)
            ).fetchone())


def delete_comment(
    ticket_id: int,
    comment_id: int,
    database: Path = DEFAULT_DATABASE,
    *,
    author: str | None = None,
) -> dict:
    """Delete a comment's text and hide it from listings, recording when and by whom.

    The row stays, emptied, so comment IDs are never reused and the deletion can be accounted for. Permissions and
    errors are as for edit_comment; deleting a comment again raises CommentNotFoundError.
    """
    ticket_id = require_id(ticket_id)
    comment_id = require_id(comment_id, "Comment ID")
    author = optional_author(author)
    with closing(connect(database)) as connection:
        connection.execute("PRAGMA secure_delete = ON")
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            _changeable_comment(connection, ticket_id, comment_id, author)
            connection.execute(
                """UPDATE ticket_comments SET body = '', deleted_at = CURRENT_TIMESTAMP, deleted_by = ?
                   WHERE id = ?""",
                (author, comment_id),
            )
            connection.execute(
                "UPDATE ticket_comment_keys SET response_json = json_set(response_json, '$.body', '') "
                "WHERE comment_id = ?",
                (comment_id,),
            )
            return dict(connection.execute(
                "SELECT id, ticket_id, deleted_at, deleted_by FROM ticket_comments WHERE id = ?", (comment_id,)
            ).fetchone())


def list_comments(ticket_id: int, database: Path = DEFAULT_DATABASE) -> list[dict]:
    """Return a ticket's comments that have not been deleted, oldest first."""
    ticket_id = require_id(ticket_id)
    with closing(connect(database)) as connection:
        if connection.execute("SELECT id FROM tickets WHERE id = ?", (ticket_id,)).fetchone() is None:
            raise TicketNotFoundError(f"Ticket #{ticket_id} was not found.")
        return [
            dict(row) for row in connection.execute(
                f"SELECT {_COMMENT_COLUMNS} FROM ticket_comments WHERE ticket_id = ? AND deleted_at IS NULL "
                "ORDER BY id",
                (ticket_id,),
            )
        ]
