CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    email TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ticket_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    from_status TEXT,
    to_status TEXT NOT NULL CHECK(to_status IN ('open', 'in_progress', 'closed')),
    note TEXT NOT NULL DEFAULT '',
    author TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ticket_events_ticket_id ON ticket_events(ticket_id, id);
CREATE INDEX IF NOT EXISTS tickets_status_id ON tickets(status, id);

-- Keys saved before keys were scoped to a caller. Read only; see submissions.py for who may replay each one.
CREATE TABLE IF NOT EXISTS ticket_submissions (
    idempotency_key TEXT PRIMARY KEY NOT NULL,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    response_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ticket_submission_keys (
    -- The token name, or '' for submissions without an author, such as those from the terminal.
    owner TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    response_json TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner, idempotency_key)
);

CREATE INDEX IF NOT EXISTS ticket_submission_keys_created_at ON ticket_submission_keys(created_at);

CREATE TABLE IF NOT EXISTS ticket_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    body TEXT NOT NULL,
    author TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    -- Set by the last edit. edited_by and deleted_by are token names, or NULL for changes from the terminal.
    edited_at TIMESTAMP,
    edited_by TEXT,
    -- A deleted comment keeps its row with an empty body, so its ID is never reused, and is left out of listings.
    deleted_at TIMESTAMP,
    deleted_by TEXT
);

CREATE INDEX IF NOT EXISTS ticket_comments_ticket_id ON ticket_comments(ticket_id, id);

-- One saved comment response per caller, ticket, and key. A retry returns it instead of inserting again.
CREATE TABLE IF NOT EXISTS ticket_comment_keys (
    -- The token name, or '' for comments without an author, such as those from the terminal.
    owner TEXT NOT NULL,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    idempotency_key TEXT NOT NULL,
    comment_id INTEGER NOT NULL REFERENCES ticket_comments(id),
    response_json TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner, ticket_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS ticket_comment_keys_created_at ON ticket_comment_keys(created_at);

-- One saved status response per caller, ticket, and key. A retry returns it instead of applying the change again.
CREATE TABLE IF NOT EXISTS ticket_status_keys (
    -- The token name, or '' for changes without an author, such as those from the terminal.
    owner TEXT NOT NULL,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    idempotency_key TEXT NOT NULL,
    response_json TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (owner, ticket_id, idempotency_key)
);

CREATE INDEX IF NOT EXISTS ticket_status_keys_created_at ON ticket_status_keys(created_at);

-- Labels are lowercase; see labels.py. Tickets are never deleted, so labels are only removed one at a time.
CREATE TABLE IF NOT EXISTS ticket_labels (
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    label TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (ticket_id, label)
);

CREATE INDEX IF NOT EXISTS ticket_labels_label ON ticket_labels(label, ticket_id);

CREATE TABLE IF NOT EXISTS api_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL UNIQUE,
    token_hash TEXT NOT NULL UNIQUE,
    -- Space-separated scope names; NULL for tokens created before scopes existed, which keep full access.
    scopes TEXT,
    -- Requests per minute; NULL uses the server's TICKETS_RATE_LIMIT, and 0 means no limit.
    rate_limit INTEGER,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    expires_at TIMESTAMP,
    revoked_at TIMESTAMP,
    -- When the secret was last replaced by `token rotate`; NULL if it never was.
    rotated_at TIMESTAMP,
    -- The secret replaced by the last rotation, accepted until previous_expires_at. NULL without a grace period.
    previous_token_hash TEXT,
    previous_expires_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS ticket_notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL REFERENCES tickets(id),
    event_id INTEGER NOT NULL UNIQUE REFERENCES ticket_events(id),
    recipient TEXT NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending', 'sent', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    next_attempt_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    sent_at TIMESTAMP,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS ticket_notifications_due ON ticket_notifications(status, next_attempt_at, id);
CREATE INDEX IF NOT EXISTS ticket_notifications_ticket_id ON ticket_notifications(ticket_id, id);

-- One row per API request made with a valid token. Token names are unique and never reused, so they identify
-- the caller for good. ticket_id has no foreign key because requests for missing tickets are recorded too.
CREATE TABLE IF NOT EXISTS api_audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    route TEXT,
    ticket_id INTEGER,
    status INTEGER NOT NULL,
    client TEXT,
    -- 1 when the request used the token's previous secret during a rotation grace period, 0 for the current secret.
    -- NULL for rows recorded before this was stored.
    previous_secret INTEGER,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS api_audit_log_created_at ON api_audit_log(created_at);
CREATE INDEX IF NOT EXISTS api_audit_log_token ON api_audit_log(token, id);
CREATE INDEX IF NOT EXISTS api_audit_log_ticket_id ON api_audit_log(ticket_id, id);

-- Addresses no notification is sent to. reason is 'refused' after a permanent SMTP refusal, whose reply is kept in
-- detail, 'unsubscribed' from a link in a notification, or 'manual'. notification_id has no foreign key because
-- notifications can be pruned.
CREATE TABLE IF NOT EXISTS notification_suppressions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    address TEXT NOT NULL UNIQUE COLLATE NOCASE,
    reason TEXT NOT NULL,
    detail TEXT,
    notification_id INTEGER,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
