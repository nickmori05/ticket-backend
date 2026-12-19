"""The HTTP API. Run it with `uvicorn ticket_backend.api:app`; routes other than /health and /unsubscribe need a token.

Each route also needs one scope on that token, and requester emails, including notification recipients, are shown
only to tokens with emails:read. A token can edit or delete only the comments it wrote. Each token is limited to a
number of requests per minute, and every request made with a valid token within that limit is recorded in the audit
log.
"""

import logging
import os
from pathlib import Path
import re
import sqlite3
from typing import Annotated, Literal

from fastapi import (
    APIRouter, Depends, FastAPI, Header, HTTPException, Path as PathParameter, Query, Request, Response,
)
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field

from ticket_backend import __version__
from ticket_backend.api_audit import record_requests
from ticket_backend.api_unsubscribe import unsubscribe_routes
from ticket_backend.audit import list_audit, summarize_audit
from ticket_backend.database import DEFAULT_DATABASE
from ticket_backend.labels import add_labels, label_counts, remove_labels, ticket_labels
from ticket_backend.notifications import (
    NotificationNotFoundError, NotificationStateError, get_notification, list_notifications, retry_notifications,
)
from ticket_backend.ratelimit import RateLimiter, rate_limit_from_environment, require_rate_limit
from ticket_backend.submissions import status_key_revision
from ticket_backend.suppressions import (
    SuppressionNotFoundError, list_suppressions, remove_suppression, suppress_address,
)
from ticket_backend.tickets import (
    CommentNotFoundError, CommentPermissionError, IdempotencyConflictError, StaleTicketError, TicketNotFoundError,
    add_comment, create_ticket, delete_comment, edit_comment, list_comments, list_tickets, set_status,
    statistics, ticket_history, ticket_state,
)
from ticket_backend.tokens import token_access
from ticket_backend.unsubscribe import require_secret, secret_from_environment


Status = Literal["open", "in_progress", "closed"]
NotificationStatus = Literal["pending", "sent", "failed"]
TicketId = Annotated[int, PathParameter(gt=0)]
NotificationId = Annotated[int, PathParameter(gt=0)]
CommentId = Annotated[int, PathParameter(gt=0)]
bearer = HTTPBearer(auto_error=False, description="A token from `tickets.py token create NAME`.")
logger = logging.getLogger(__name__)
# A strong entity tag, optionally weakened, whose opaque value is the ticket revision.
_ENTITY_TAG = re.compile(r'^(?:W/)?"(0|[1-9][0-9]{0,18})"$')


def entity_tag(revision: int) -> str:
    """Return the ETag for a ticket revision, such as `"3"`."""
    return f'"{revision}"'


def revisions_from_if_match(header: str) -> tuple[int, ...] | None:
    """Parse an If-Match header into revisions, or None when it is * so any current revision matches."""
    value = header.strip()
    if value == "*":
        return None
    revisions = []
    for part in value.split(","):
        match = _ENTITY_TAG.fullmatch(part.strip())
        if match is None:
            raise ValueError('If-Match must be *, or one or more quoted revisions such as "3".')
        revision = int(match.group(1))
        if revision > 2**63 - 1:
            raise ValueError('If-Match must be *, or one or more quoted revisions such as "3".')
        revisions.append(revision)
    return tuple(revisions)


class TicketInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=120, strict=True)
    message: str = Field(min_length=1, max_length=10_000, strict=True)
    email: str | None = Field(default=None, max_length=254, strict=True,
                              description="Optional requester address; queues status notifications.")


class StatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: Status
    note: str = Field(default="", max_length=500, strict=True)


class TicketOutput(BaseModel):
    id: int
    title: str
    message: str
    status: Status
    email: Annotated[str | None, Field(description="The requester address, or null when there is none or the "
                                                   "token does not have the emails:read scope.")]
    created_at: str


class EventOutput(BaseModel):
    id: int
    ticket_id: int
    from_status: Status | None
    to_status: Status
    note: str
    author: str | None
    created_at: str


class CommentInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    body: str = Field(min_length=1, max_length=5_000, strict=True)


class CommentOutput(BaseModel):
    id: int
    ticket_id: int
    body: str
    author: str | None
    created_at: str
    edited_at: Annotated[str | None, Field(description="When the text was last changed, or null if it never was.")]
    edited_by: Annotated[str | None, Field(description="The token that last changed the text, or null for the "
                                                       "terminal.")]


class StatsOutput(BaseModel):
    total: int
    by_status: dict[str, int]


Label = Annotated[str, PathParameter(min_length=1, max_length=32,
                                     description="Such as billing or priority:high; stored in lowercase")]


class TicketLabelsOutput(BaseModel):
    ticket_id: int
    labels: Annotated[list[str], Field(description="Every label the ticket has, alphabetically.")]


class LabelCountOutput(BaseModel):
    label: str
    tickets: Annotated[int, Field(description="Tickets with this label.")]
    unresolved: Annotated[int, Field(description="Tickets with this label that are not closed.")]


class NotificationOutput(BaseModel):
    id: int
    ticket_id: int
    event_id: int
    recipient: Annotated[str | None, Field(description="The address, or null when the token does not have the "
                                                       "emails:read scope.")]
    subject: str
    body: str
    status: NotificationStatus
    attempts: int
    last_error: str | None
    next_attempt_at: str
    sent_at: str | None
    created_at: str


SuppressionId = Annotated[int, PathParameter(gt=0)]


class SuppressionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    address: str = Field(min_length=1, max_length=254, strict=True)


class SuppressionOutput(BaseModel):
    id: int
    address: Annotated[str | None, Field(description="The suppressed address, or null when the token does not have "
                                                     "the emails:read scope.")]
    reason: Annotated[str, Field(description="refused after a permanent SMTP refusal, or manual.")]
    detail: Annotated[str | None, Field(description="The server's reply for a refusal.")]
    notification_id: Annotated[int | None, Field(description="The notification that was refused.")]
    created_at: str


class AuditOutput(BaseModel):
    id: int
    token: Annotated[str, Field(description="Name of the token that made the request.")]
    method: str
    path: Annotated[str, Field(description="Requested path, without the query string.")]
    route: Annotated[str | None, Field(description="The matched route, such as /tickets/{ticket_id}.")]
    ticket_id: Annotated[int | None, Field(description="The ticket named in the path, or created by the request.")]
    status: Annotated[int, Field(description="HTTP status code of the response.")]
    client: Annotated[str | None, Field(description="Address of the client, or of the proxy in front of it.")]
    previous_secret: Annotated[bool | None, Field(
        description="True when the request used the token's previous secret during a rotation grace period, false "
                    "for the current secret, or null for rows recorded before this was stored.")]
    created_at: str


class AuditSummaryOutput(BaseModel):
    token: Annotated[str, Field(description="Token name.")]
    requests: Annotated[int, Field(description="Recorded requests in the window.")]
    succeeded: Annotated[int, Field(description="Requests answered with a status below 400.")]
    client_errors: Annotated[int, Field(description="Requests answered with a 4xx status, including 403s.")]
    forbidden: Annotated[int, Field(description="Requests refused because the token lacked the route's scope.")]
    server_errors: Annotated[int, Field(description="Requests answered with a 5xx status.")]
    previous_secret: Annotated[int, Field(
        description="Requests that used the token's previous secret during a rotation grace period.")]
    first_request_at: str | None
    last_request_at: Annotated[str | None, Field(description="Null when the token made no requests in the window.")]


AUDIT_STATUS = "Only responses with this status code, such as 403, or in this class, such as 4xx"
AUDIT_SINCE = "Only requests made at or after this date or time, such as 2026-10-31 or 2026-10-31T14:00:00Z (UTC)"
AUDIT_UNTIL = "Only requests made before this date or time (UTC when no offset is given)"


class RetryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ids: list[Annotated[int, Field(gt=0, strict=True)]] | None = Field(
        default=None, min_length=1, max_length=100,
        description="Failed notifications to requeue; omit to requeue every failed notification.",
    )


def create_app(
    database: Path | None = None, *, rate_limit: int | None = None, unsubscribe_secret: str | None = None,
) -> FastAPI:
    """Build the API for one database, defaulting to TICKETS_DATABASE or the project's tickets.db.

    rate_limit is the requests per minute allowed to a token without its own limit, defaulting to TICKETS_RATE_LIMIT
    or 120; 0 turns that default off. unsubscribe_secret verifies unsubscribe links, defaulting to
    TICKETS_UNSUBSCRIBE_SECRET; without one, every unsubscribe link is refused.
    """
    database = Path(database if database is not None else os.environ.get("TICKETS_DATABASE", DEFAULT_DATABASE))
    default_limit = rate_limit_from_environment() if rate_limit is None else require_rate_limit(rate_limit)
    limiter = RateLimiter()
    if unsubscribe_secret is None:
        unsubscribe_secret = secret_from_environment()
    else:
        unsubscribe_secret = require_secret(unsubscribe_secret)
    app = FastAPI(title="Ticket Backend", version=__version__)

    @app.exception_handler(TicketNotFoundError)
    async def missing_ticket(_request: Request, error: TicketNotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.exception_handler(CommentNotFoundError)
    async def missing_comment(_request: Request, error: CommentNotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.exception_handler(CommentPermissionError)
    async def someone_elses_comment(_request: Request, error: CommentPermissionError):
        return JSONResponse(status_code=403, content={"detail": str(error)})

    @app.exception_handler(NotificationNotFoundError)
    async def missing_notification(_request: Request, error: NotificationNotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.exception_handler(SuppressionNotFoundError)
    async def missing_suppression(_request: Request, error: SuppressionNotFoundError):
        return JSONResponse(status_code=404, content={"detail": str(error)})

    @app.exception_handler(NotificationStateError)
    async def unretryable_notification(_request: Request, error: NotificationStateError):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @app.exception_handler(IdempotencyConflictError)
    async def conflicting_submission(_request: Request, error: IdempotencyConflictError):
        return JSONResponse(status_code=409, content={"detail": str(error)})

    @app.exception_handler(StaleTicketError)
    async def stale_ticket(_request: Request, error: StaleTicketError):
        return JSONResponse(status_code=412, content={"detail": str(error)},
                            headers={"ETag": entity_tag(error.revision)})

    @app.exception_handler(ValueError)
    async def invalid_value(_request: Request, error: ValueError):
        return JSONResponse(status_code=422, content={"detail": str(error)})

    async def unavailable_storage(_request: Request, error: Exception):
        logger.error("Ticket storage failed: %s", error)
        return JSONResponse(status_code=503, content={"detail": "Ticket storage is unavailable."})

    app.add_exception_handler(sqlite3.Error, unavailable_storage)
    app.add_exception_handler(OSError, unavailable_storage)

    record_requests(app, database)
    unsubscribe_routes(app, database, unsubscribe_secret)

    def caller(
        request: Request, credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)],
    ) -> dict:
        access = token_access(credentials.credentials if credentials else None, database)
        if access is None:
            raise HTTPException(status_code=401, detail="A valid API token is required.",
                                headers={"WWW-Authenticate": "Bearer"})
        limit = access["rate_limit"] if access["rate_limit"] is not None else default_limit
        decision = limiter.check(access["name"], limit)
        if not decision.allowed:
            # Refusals are not audited, so a client over its limit cannot grow the database; warn once instead.
            if decision.newly_limited:
                logger.warning("Token %s exceeded its rate limit (%d per minute).", access["name"], limit)
            raise HTTPException(status_code=429, headers={"Retry-After": str(decision.retry_after)},
                                detail=f"This token is limited to {limit} requests per minute; "
                                       f"retry in {decision.retry_after} seconds.")
        request.state.audit_token = access["name"]
        request.state.audit_previous_secret = access["previous_secret"]
        return access

    def requires(scope: str):
        def check(access: Annotated[dict, Depends(caller)]) -> dict:
            if scope not in access["scopes"]:
                # RFC 6750 names the missing scope so a client can tell this apart from a bad token.
                raise HTTPException(status_code=403, detail=f"This token does not have the {scope} scope.",
                                    headers={"WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{scope}"'})
            return access
        return check

    reader, writer = requires("tickets:read"), requires("tickets:write")
    outbox_reader, outbox_writer = requires("notifications:read"), requires("notifications:write")
    auditor = requires("audit:read")

    def shown(ticket: dict, access: dict) -> dict:
        return ticket if "emails:read" in access["scopes"] else {**ticket, "email": None}

    def shown_notification(notification: dict, access: dict) -> dict:
        if "emails:read" in access["scopes"]:
            return notification
        # SMTP errors usually quote the refused address, so remove it from the error as well.
        error = notification["last_error"]
        if error is not None:
            error = re.sub(re.escape(notification["recipient"]), "[hidden]", error, flags=re.IGNORECASE)
        return {**notification, "recipient": None, "last_error": error}

    def shown_suppression(suppression: dict, access: dict) -> dict:
        if "emails:read" in access["scopes"]:
            return suppression
        detail = suppression["detail"]
        if detail is not None:
            detail = re.sub(re.escape(suppression["address"]), "[hidden]", detail, flags=re.IGNORECASE)
        return {**suppression, "address": None, "detail": detail}

    # Every route except /health requires a token; FastAPI reuses the result within a request.
    protected = APIRouter(dependencies=[Depends(caller)],
                          responses={401: {"description": "Missing, unknown, revoked, or expired API token"},
                                     403: {"description": "The token does not have the scope this route needs"},
                                     429: {"description": "The token has used up its requests for now; see "
                                                          "Retry-After"}})

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @protected.post("/tickets", status_code=201, response_model=TicketOutput,
                    responses={409: {"description": "This token already used the key for different ticket content"}})
    def submit(
        payload: TicketInput,
        request: Request,
        response: Response,
        access: Annotated[dict, Depends(writer)],
        idempotency_key: Annotated[str | None, Header(
            description="Reuse for retries of one submission; each token has its own keys. "
                        "1-128 ASCII letters, digits, dots, underscores, or hyphens."
        )] = None,
    ):
        ticket = create_ticket(payload.title, payload.message, database,
                               idempotency_key=idempotency_key, author=access["name"], email=payload.email)
        response.headers["Location"] = f"/tickets/{ticket['id']}"
        request.state.audit_ticket_id = ticket["id"]
        return shown(ticket, access)

    @protected.get("/tickets", response_model=list[TicketOutput])
    def listing(
        access: Annotated[dict, Depends(reader)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
        status: Status | None = None,
        search: Annotated[str | None, Query(min_length=1, max_length=200)] = None,
        label: Annotated[list[str] | None, Query(max_length=5, description="Only tickets with this label; "
                                                                           "repeat to require several")] = None,
    ):
        tickets = list_tickets(database, limit, offset=offset, status=status, search=search, labels=label)
        return [shown(ticket, access) for ticket in tickets]

    @protected.get("/tickets/{ticket_id}", response_model=TicketOutput)
    def show(ticket_id: TicketId, response: Response, access: Annotated[dict, Depends(reader)]):
        """The ETag is the ticket's revision, the quoted id of its latest history entry."""
        ticket, revision = ticket_state(ticket_id, database)
        response.headers["ETag"] = entity_tag(revision)
        return shown(ticket, access)

    @protected.patch("/tickets/{ticket_id}/status", response_model=TicketOutput,
                     responses={409: {"description": "This token already used the key for a different status change "
                                                    "on this ticket"},
                                412: {"description": "If-Match does not name the ticket's current revision"}})
    def change_status(
        ticket_id: TicketId, payload: StatusInput, response: Response, access: Annotated[dict, Depends(writer)],
        if_match: Annotated[str | None, Header(
            description='The ticket\'s current ETag, a comma-separated list of them, or *. '
                        'Omit to overwrite the status unconditionally. Example: "3".'
        )] = None,
        idempotency_key: Annotated[str | None, Header(
            description="Reuse for retries of one status change on this ticket; each token has its own keys. "
                        "1-128 ASCII letters, digits, dots, underscores, or hyphens."
        )] = None,
    ):
        revisions = None if if_match is None else revisions_from_if_match(if_match)
        ticket = set_status(ticket_id, payload.status, database, note=payload.note, author=access["name"],
                            revisions=revisions, idempotency_key=idempotency_key)
        # A keyed retry repeats the revision from that change. Reading it again would name whatever is current.
        if idempotency_key is None:
            _current, revision = ticket_state(ticket_id, database)
        else:
            revision = status_key_revision(idempotency_key, access["name"], ticket_id, database)
        response.headers["ETag"] = entity_tag(revision)
        return shown(ticket, access)

    @protected.get("/tickets/{ticket_id}/history", response_model=list[EventOutput], dependencies=[Depends(reader)])
    def history(ticket_id: TicketId):
        return ticket_history(ticket_id, database)

    @protected.get("/tickets/{ticket_id}/labels", response_model=TicketLabelsOutput, dependencies=[Depends(reader)])
    def labels(ticket_id: TicketId):
        return ticket_labels(ticket_id, database)

    # Adding and removing are idempotent, so both use the label as the resource and return every label the ticket has.
    @protected.put("/tickets/{ticket_id}/labels/{label}", response_model=TicketLabelsOutput,
                   dependencies=[Depends(writer)])
    def label(ticket_id: TicketId, label: Label):
        return add_labels(ticket_id, [label], database)

    @protected.delete("/tickets/{ticket_id}/labels/{label}", response_model=TicketLabelsOutput,
                      dependencies=[Depends(writer)])
    def unlabel(ticket_id: TicketId, label: Label):
        return remove_labels(ticket_id, [label], database)

    @protected.get("/labels", response_model=list[LabelCountOutput], dependencies=[Depends(reader)])
    def labels_in_use():
        """Every label in use, alphabetically, with how many tickets have it and how many of those are not closed."""
        return label_counts(database)

    @protected.post("/tickets/{ticket_id}/comments", status_code=201, response_model=CommentOutput,
                    responses={409: {"description": "This token already used the key for a different comment "
                                                    "on this ticket"}})
    def comment(
        ticket_id: TicketId,
        payload: CommentInput,
        access: Annotated[dict, Depends(writer)],
        idempotency_key: Annotated[str | None, Header(
            description="Reuse for retries of one comment on this ticket; each token has its own keys. "
                        "1-128 ASCII letters, digits, dots, underscores, or hyphens."
        )] = None,
    ):
        return add_comment(ticket_id, payload.body, database, author=access["name"], idempotency_key=idempotency_key)

    @protected.get("/tickets/{ticket_id}/comments", response_model=list[CommentOutput], dependencies=[Depends(reader)])
    def comments(ticket_id: TicketId):
        return list_comments(ticket_id, database)

    changeable = {403: {"description": "The token lacks the scope, or the comment was written by someone else"},
                  404: {"description": "No such ticket, or no comment with this ID on it"}}

    @protected.patch("/tickets/{ticket_id}/comments/{comment_id}", response_model=CommentOutput, responses=changeable)
    def change_comment(ticket_id: TicketId, comment_id: CommentId, payload: CommentInput,
                       access: Annotated[dict, Depends(writer)]):
        return edit_comment(ticket_id, comment_id, payload.body, database, author=access["name"])

    @protected.delete("/tickets/{ticket_id}/comments/{comment_id}", status_code=204, responses=changeable)
    def remove_comment(ticket_id: TicketId, comment_id: CommentId, access: Annotated[dict, Depends(writer)]):
        delete_comment(ticket_id, comment_id, database, author=access["name"])
        return Response(status_code=204)

    @protected.get("/stats", response_model=StatsOutput, dependencies=[Depends(reader)])
    def stats():
        return statistics(database)

    @protected.get("/notifications", response_model=list[NotificationOutput])
    def notifications(
        access: Annotated[dict, Depends(outbox_reader)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
        status: NotificationStatus | None = None,
        ticket_id: Annotated[int | None, Query(gt=0)] = None,
    ):
        rows = list_notifications(database, limit, offset=offset, status=status, ticket_id=ticket_id)
        return [shown_notification(row, access) for row in rows]

    @protected.get("/notifications/{notification_id}", response_model=NotificationOutput,
                   responses={404: {"description": "No notification has this ID"}})
    def notification(notification_id: NotificationId, access: Annotated[dict, Depends(outbox_reader)]):
        return shown_notification(get_notification(notification_id, database), access)

    @protected.post("/notifications/retry", response_model=list[NotificationOutput],
                    responses={404: {"description": "A named notification does not exist"},
                               409: {"description": "A named notification is not failed"}})
    def retry(access: Annotated[dict, Depends(outbox_writer)], payload: RetryInput | None = None):
        ids = payload.ids if payload is not None else None
        return [shown_notification(row, access) for row in retry_notifications(database, ids)]

    @protected.get("/suppressions", response_model=list[SuppressionOutput])
    def suppressions(
        access: Annotated[dict, Depends(outbox_reader)],
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
    ):
        return [shown_suppression(row, access) for row in list_suppressions(database, limit, offset=offset)]

    @protected.post("/suppressions", status_code=201, response_model=SuppressionOutput)
    def suppress(payload: SuppressionInput, access: Annotated[dict, Depends(outbox_writer)]):
        return shown_suppression(suppress_address(payload.address, database), access)

    # Suppressions are removed by ID, so no address appears in a path or in the audit log.
    @protected.delete("/suppressions/{suppression_id}", response_model=SuppressionOutput,
                      responses={404: {"description": "No suppression has this ID"}})
    def unsuppress(suppression_id: SuppressionId, access: Annotated[dict, Depends(outbox_writer)]):
        return shown_suppression(remove_suppression(database, suppression_id=suppression_id), access)

    @protected.get("/audit", response_model=list[AuditOutput], dependencies=[Depends(auditor)])
    def audit_log(
        limit: Annotated[int, Query(ge=1, le=100)] = 20,
        offset: Annotated[int, Query(ge=0)] = 0,
        token: Annotated[str | None, Query(max_length=64, description="Only requests made by this token")] = None,
        ticket_id: Annotated[int | None, Query(gt=0, description="Only requests about this ticket")] = None,
        status: Annotated[str | None, Query(pattern=r"^[1-5](\d\d|xx)$", description=AUDIT_STATUS)] = None,
        since: Annotated[str | None, Query(max_length=32, description=AUDIT_SINCE)] = None,
        until: Annotated[str | None, Query(max_length=32, description=AUDIT_UNTIL)] = None,
        secret: Annotated[Literal["current", "previous"] | None, Query(
            description="Only requests made with the current secret, or with the previous secret during a "
                        "rotation grace period")] = None,
    ):
        return list_audit(database, limit, offset=offset, token=token, ticket_id=ticket_id, status=status,
                          since=since, until=until, secret=secret)

    @protected.get("/audit/summary", response_model=list[AuditSummaryOutput], dependencies=[Depends(auditor)])
    def audit_summary(
        since: Annotated[str | None, Query(max_length=32, description=AUDIT_SINCE)] = None,
        until: Annotated[str | None, Query(max_length=32, description=AUDIT_UNTIL)] = None,
    ):
        """Each token's requests by outcome, least recently used first, including active tokens that made none."""
        return summarize_audit(database, since=since, until=until)

    app.include_router(protected)
    return app


app = create_app()
