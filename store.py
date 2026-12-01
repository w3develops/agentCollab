"""Repository-scoped persistence for local agent collaboration."""
import os
import sqlite3
import time
import uuid
from contextlib import closing
from pathlib import Path

AGENTS = ("claude", "codex", "antigravity")
PEERS = ("user", *AGENTS)
KINDS = ("task", "review")
LIMIT = 25
BODY_LIMIT = 16_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY, repo TEXT NOT NULL, sender TEXT NOT NULL,
    recipient TEXT NOT NULL, body TEXT NOT NULL, task_id TEXT, created REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS inbox ON messages(repo, recipient, created DESC);
CREATE TABLE IF NOT EXISTS memory (
    repo TEXT NOT NULL, key TEXT NOT NULL, body TEXT NOT NULL,
    author TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY(repo, key)
);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, repo TEXT NOT NULL, sender TEXT NOT NULL, target TEXT NOT NULL,
    kind TEXT NOT NULL, prompt TEXT NOT NULL, parent TEXT, created REAL NOT NULL,
    state TEXT NOT NULL DEFAULT 'queued', result TEXT, claimed_by TEXT,
    deadline REAL, workspace TEXT
);
CREATE INDEX IF NOT EXISTS task_queue ON tasks(repo, state, target, created);
"""


def validate_text(value, label, limit=BODY_LIMIT):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f"{label} must have 1–{limit} characters")
    return value


class Store:
    def __init__(self, repo, actor, location, active_task=None):
        self.repo = str(repo)
        self.actor = actor
        self.location = Path(location).expanduser().resolve()
        self.active_task = active_task
        self.initialized = False

    def connect(self):
        if not self.initialized:
            self.location.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(self.location, os.O_CREAT | os.O_RDWR, 0o600)
            os.close(fd)
            with closing(sqlite3.connect(self.location, timeout=10)) as db:
                db.execute("PRAGMA journal_mode=WAL")
                db.executescript(SCHEMA)
            self.initialized = True
        db = sqlite3.connect(self.location, timeout=10)
        db.row_factory = sqlite3.Row
        return closing(db)

    def add_message(self, db, sender, recipient, body, task_id=None):
        identifier = uuid.uuid4().hex
        db.execute("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)",
                   (identifier, self.repo, sender, recipient, body, task_id, time.time()))
        return identifier

    def send(self, to, body):
        if to not in PEERS or to == self.actor:
            raise ValueError("Choose a different recipient from " + ", ".join(PEERS))
        body = validate_text(body, "Message")
        with self.connect() as db, db:
            return {"id": self.add_message(db, self.actor, to, body, self.active_task)}

    def inbox(self):
        with self.connect() as db:
            rows = db.execute(
                "SELECT id, sender, body, task_id, created FROM messages "
                "WHERE repo=? AND recipient=? ORDER BY created DESC LIMIT ?",
                (self.repo, self.actor, LIMIT),
            )
            return [dict(row) for row in rows]

    def remember(self, key, body):
        key = validate_text(key, "Memory key", 120)
        body = validate_text(body, "Memory")
        with self.connect() as db, db:
            db.execute(
                "INSERT INTO memory VALUES (?, ?, ?, ?, ?) ON CONFLICT(repo, key) DO UPDATE "
                "SET body=excluded.body, author=excluded.author, updated=excluded.updated",
                (self.repo, key, body, self.actor, time.time()),
            )
        return {"key": key, "author": self.actor}

    def recall(self, key=None):
        with self.connect() as db:
            if key is not None:
                row = db.execute("SELECT key, body, author, updated FROM memory WHERE repo=? AND key=?",
                                 (self.repo, validate_text(key, "Memory key", 120))).fetchone()
                return dict(row) if row else None
            return [dict(row) for row in db.execute(
                "SELECT key, author, updated FROM memory WHERE repo=? ORDER BY updated DESC LIMIT ?",
                (self.repo, LIMIT),
            )]

    def delegate(self, to, prompt, kind="task"):
        if to not in AGENTS or to == self.actor:
            raise ValueError("Choose a different agent from " + ", ".join(AGENTS))
        if kind not in KINDS:
            raise ValueError("Task kind must be task or review")
        prompt = validate_text(prompt, "Task prompt")
        identifier = uuid.uuid4().hex
        with self.connect() as db, db:
            db.execute(
                "INSERT INTO tasks(id, repo, sender, target, kind, prompt, parent, created) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (identifier, self.repo, self.actor, to, kind, prompt, self.active_task, time.time()),
            )
        return {"id": identifier, "target": to, "state": "queued"}

    def tasks(self):
        with self.connect() as db:
            return [dict(row) for row in db.execute(
                "SELECT id, sender, target, kind, parent, state, workspace, created FROM tasks "
                "WHERE repo=? AND ('user'=? OR sender=? OR target=?) "
                "ORDER BY created DESC LIMIT ?", (self.repo, self.actor, self.actor, self.actor, LIMIT),
            )]

    def task(self, identifier):
        with self.connect() as db:
            row = db.execute(
                "SELECT id, sender, target, kind, prompt, parent, state, result, workspace "
                "FROM tasks WHERE repo=? AND id=? AND ('user'=? OR sender=? OR target=?)",
                (self.repo, identifier, self.actor, self.actor, self.actor),
            ).fetchone()
            if row is None:
                raise ValueError("Task was not found for this repository and identity")
            return dict(row)

    def claim(self, identifier, writable, workspace, timeout):
        token = uuid.uuid4().hex
        with self.connect() as db, db:
            row = db.execute(
                "UPDATE tasks SET state='running', claimed_by=?, deadline=?, workspace=? "
                "WHERE repo=? AND state='queued' AND id=? AND (? OR kind='task') RETURNING *",
                (token, time.time() + timeout + 30, str(workspace), self.repo, identifier, not writable),
            ).fetchone()
            if row is None:
                raise ValueError("Task must be queued in this repository. Reviews require read-only mode.")
        return dict(row), token

    def finish(self, task, token, state, result):
        result = result[:BODY_LIMIT]
        with self.connect() as db, db:
            updated = db.execute(
                "UPDATE tasks SET state=?, result=?, deadline=NULL, claimed_by=NULL "
                "WHERE repo=? AND id=? AND state='running' AND claimed_by=?",
                (state, result, self.repo, task["id"], token),
            )
            if updated.rowcount != 1:
                raise ValueError("Task claim is no longer current")
            self.add_message(db, task["target"], task["sender"], f"{state}: {result}", task["id"])

    def retry(self, identifier):
        with self.connect() as db, db:
            updated = db.execute(
                "UPDATE tasks SET state='queued', result=NULL, claimed_by=NULL, deadline=NULL "
                "WHERE repo=? AND id=? AND (state='failed' OR (state='running' AND deadline < ?))",
                (self.repo, identifier, time.time()),
            )
            if updated.rowcount != 1:
                raise ValueError("Retry requires a failed task or an expired claim")
        return {"id": identifier, "state": "queued"}
