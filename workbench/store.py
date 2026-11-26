from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import PurePosixPath
import json
import secrets
import shutil
import sqlite3
import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    subject TEXT NOT NULL,
    name TEXT NOT NULL,
    password_hash TEXT,
    UNIQUE (provider, subject)
);
CREATE TABLE IF NOT EXISTS threads (
    id TEXT PRIMARY KEY,
    owner TEXT NOT NULL REFERENCES accounts(id),
    title TEXT NOT NULL,
    updated INTEGER NOT NULL,
    codex_thread TEXT
);
CREATE INDEX IF NOT EXISTS threads_owner ON threads(owner, updated DESC);
CREATE TABLE IF NOT EXISTS turns (
    id TEXT PRIMARY KEY,
    thread TEXT NOT NULL REFERENCES threads(id),
    owner TEXT NOT NULL REFERENCES accounts(id),
    created INTEGER NOT NULL,
    prompt TEXT NOT NULL,
    answer TEXT,
    model TEXT NOT NULL,
    effort TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    started INTEGER,
    progress TEXT,
    error TEXT,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS turns_thread ON turns(thread, created);
CREATE INDEX IF NOT EXISTS turns_owner ON turns(owner, created);
CREATE INDEX IF NOT EXISTS turns_queue ON turns(status, created);
CREATE UNIQUE INDEX IF NOT EXISTS turns_owner_in_flight
ON turns(owner) WHERE status IN ('queued', 'running');
CREATE TABLE IF NOT EXISTS files (
    id TEXT PRIMARY KEY,
    thread TEXT NOT NULL REFERENCES threads(id),
    owner TEXT NOT NULL REFERENCES accounts(id),
    kind TEXT NOT NULL CHECK (kind IN ('input', 'output')),
    name TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    created INTEGER NOT NULL,
    data BLOB NOT NULL,
    UNIQUE (thread, kind, name)
);
CREATE INDEX IF NOT EXISTS files_owner ON files(owner);
CREATE TABLE IF NOT EXISTS model_catalog (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    updated INTEGER NOT NULL,
    models TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS login_attempts (
    source TEXT PRIMARY KEY,
    start INTEGER NOT NULL,
    attempts INTEGER NOT NULL
);
"""


class Rejected(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class Store:
    def __init__(self, settings):
        self.settings = settings
        self.path = settings.data_dir / "workbench.sqlite3"
        with self.open() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA + USAGE_SCHEMA)

    @contextmanager
    def open(self, *, write=False):
        db = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    def ensure_space(self):
        free = shutil.disk_usage(self.settings.data_dir).free
        if free < self.settings.min_free_bytes:
            raise Rejected("Workspace storage is temporarily full.", 503)

    def models(self):
        with self.open() as db:
            row = db.execute("SELECT models FROM model_catalog WHERE updated > ?", (now() - 900,)).fetchone()
        return json.loads(row["models"]) if row else []

    def publish_models(self, models):
        with self.open(write=True) as db:
            db.execute(
                """INSERT INTO model_catalog (id, updated, models) VALUES (1, ?, ?)
                   ON CONFLICT(id) DO UPDATE SET updated = excluded.updated, models = excluded.models""",
                (now(), json.dumps(models)),
            )

    def permit_login(self, source):
        timestamp = now()
        with self.open(write=True) as db:
            db.execute("DELETE FROM login_attempts WHERE start <= ?", (timestamp - 600,))
            return db.execute(
                """INSERT INTO login_attempts (source, start, attempts) VALUES (?, ?, 1)
                   ON CONFLICT(source) DO UPDATE SET attempts = attempts + 1
                   RETURNING attempts""",
                (source, timestamp),
            ).fetchone()["attempts"] <= 12

    def account(self, account_id):
        with self.open() as db:
            return db.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()

    def local_account(self, username):
        with self.open() as db:
            return db.execute(
                "SELECT * FROM accounts WHERE provider = 'local' AND subject = ?", (username,)
            ).fetchone()

    def upsert_account(self, provider, subject, name, password_hash=None):
        with self.open(write=True) as db:
            return db.execute(
                """INSERT INTO accounts (id, provider, subject, name, password_hash)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(provider, subject) DO UPDATE SET
                       name = excluded.name, password_hash = excluded.password_hash
                   RETURNING id""",
                (identifier(), provider, subject, name, password_hash),
            ).fetchone()["id"]

    def threads(self, owner):
        with self.open() as db:
            return rows(db.execute(
                "SELECT id, title, updated FROM threads WHERE owner = ? ORDER BY updated DESC LIMIT 100",
                (owner,),
            ))

    def new_thread(self, owner):
        self.ensure_space()
        thread = identifier()
        with self.open(write=True) as db:
            count = db.execute("SELECT COUNT(*) FROM threads WHERE owner = ?", (owner,)).fetchone()[0]
            if count >= 100:
                raise Rejected("Delete an unused conversation to create another.", 409)
            db.execute(
                "INSERT INTO threads (id, owner, title, updated) VALUES (?, ?, ?, ?)",
                (thread, owner, "New conversation", now()),
            )
        return thread

    @staticmethod
    def own_thread(db, owner, thread):
        result = db.execute("SELECT * FROM threads WHERE owner = ? AND id = ?", (owner, thread)).fetchone()
        if result is None:
            raise Rejected("Conversation not found.", 404)
        return result

    def thread(self, owner, thread):
        with self.open() as db:
            info = self.own_thread(db, owner, thread)
            turns = rows(db.execute(
                """SELECT id, created, prompt, answer, model, effort, status, progress, error
                   FROM turns WHERE thread = ? ORDER BY rowid""",
                (thread,),
            ))
            files = rows(db.execute(
                "SELECT id, kind, name, bytes FROM files WHERE thread = ? ORDER BY kind, name",
                (thread,),
            ))
            return {"id": info["id"], "title": info["title"], "turns": turns, "files": files}

    def delete_thread(self, owner, thread):
        with self.open(write=True) as db:
            self.own_thread(db, owner, thread)
            self.reject_busy(db, owner)
            # Keep aggregate usage when a conversation is deleted.
            totals = db.execute(
                """SELECT created, input_tokens, output_tokens, cached_input_tokens, status
                   FROM turns WHERE thread = ?""", (thread,)
            )
            db.executemany(
                """INSERT INTO archived_usage (owner, created, input_tokens, output_tokens,
                                               cached_input_tokens, status) VALUES (?, ?, ?, ?, ?, ?)""",
                [(owner, *row) for row in totals],
            )
            db.execute("DELETE FROM files WHERE thread = ?", (thread,))
            db.execute("DELETE FROM turns WHERE thread = ?", (thread,))
            db.execute("DELETE FROM threads WHERE id = ?", (thread,))

    @staticmethod
    def reject_busy(db, owner):
        exists = db.execute(
            "SELECT 1 FROM turns WHERE owner = ? AND status IN ('queued', 'running')", (owner,)
        ).fetchone()
        if exists:
            raise Rejected("Wait for your current task to finish.", 409)

    def enqueue(self, owner, thread, prompt, model, effort):
        self.ensure_space()
        created = now()
        with self.open(write=True) as db:
            info = self.own_thread(db, owner, thread)
            self.reject_busy(db, owner)
            usage = self.usage_in(db, owner, created)
            if usage["hourly_jobs"] >= self.settings.max_jobs_per_hour:
                raise Rejected("Hourly task limit reached. Try again later.", 429)
            if usage["today_tokens"] >= self.settings.daily_tokens:
                raise Rejected("Daily token limit reached. Try again after midnight UTC.", 429)
            count = db.execute("SELECT COUNT(*) FROM turns WHERE status = 'queued'").fetchone()[0]
            if count >= self.settings.max_queue_depth:
                raise Rejected("The task queue is full. Try again shortly.", 503)
            if db.execute("SELECT COUNT(*) FROM turns WHERE thread = ?", (thread,)).fetchone()[0] >= 100:
                raise Rejected("This conversation reached its limit. Start a new conversation.", 409)
            job = identifier()
            db.execute(
                """INSERT INTO turns (id, thread, owner, created, prompt, model, effort)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (job, thread, owner, created, prompt, model, effort),
            )
            title = info["title"]
            if title == "New conversation":
                title = " ".join(prompt.split())[:76]
            db.execute("UPDATE threads SET updated = ?, title = ? WHERE id = ?", (created, title, thread))
            return job

    def claim(self):
        with self.open(write=True) as db:
            db.execute(
                """UPDATE turns SET status = 'failed', error = 'The worker was interrupted.', progress = NULL
                   WHERE status = 'running' AND started < ?""",
                (now() - self.settings.task_timeout_seconds - 90,),
            )
            row = db.execute(
                """UPDATE turns SET status = 'running', started = ?
                   WHERE id = (SELECT id FROM turns WHERE status = 'queued' ORDER BY rowid LIMIT 1)
                   RETURNING *""", (now(),)
            ).fetchone()
            if row is None:
                return None
            data = dict(row)
            data["codex_thread"] = db.execute(
                "SELECT codex_thread FROM threads WHERE id = ?", (row["thread"],)
            ).fetchone()[0]
            return data

    def progress(self, job, message):
        with self.open(write=True) as db:
            db.execute("UPDATE turns SET progress = ? WHERE id = ? AND status = 'running'", (message, job))

    def finish(self, job, *, answer=None, error=None, codex_thread=None, usage=(None, None, None), files=()):
        with self.open(write=True) as db:
            row = db.execute("SELECT * FROM turns WHERE id = ? AND status = 'running'", (job,)).fetchone()
            if row is None:
                return
            skipped = 0
            for name, body in files:
                try:
                    self.store_file(db, row["owner"], row["thread"], "output", name, body)
                except Rejected:
                    skipped += 1
            if skipped and answer is not None:
                answer += "\n\nSome generated files exceeded the workspace storage limits."
            db.execute(
                """UPDATE turns SET status = ?, answer = ?, error = ?, progress = NULL, input_tokens = ?,
                                    output_tokens = ?, cached_input_tokens = ? WHERE id = ?""",
                ("failed" if error else "done", answer, error, *usage, job),
            )
            if codex_thread:
                db.execute("UPDATE threads SET codex_thread = ? WHERE id = ?", (codex_thread, row["thread"]))

    def upload(self, owner, thread, name, data):
        self.ensure_space()
        with self.open(write=True) as db:
            self.own_thread(db, owner, thread)
            self.reject_busy(db, owner)
            return self.store_file(db, owner, thread, "input", name, data)

    def store_file(self, db, owner, thread, kind, name, data):
        check_name(name)
        size = len(data)
        if size > self.settings.max_file_bytes:
            raise Rejected("File exceeds the per-file limit.", 413)
        existing = db.execute(
            "SELECT id, bytes FROM files WHERE thread = ? AND kind = ? AND name = ?", (thread, kind, name)
        ).fetchone()
        delta = size - (existing["bytes"] if existing else 0)
        count_delta = 0 if existing else 1
        used, count = db.execute(
            "SELECT COALESCE(SUM(bytes), 0), COUNT(*) FROM files WHERE owner = ?", (owner,)
        ).fetchone()
        total = db.execute("SELECT COALESCE(SUM(bytes), 0) FROM files").fetchone()[0]
        if count + count_delta > 128 or used + delta > self.settings.max_owner_bytes:
            raise Rejected("Your file storage limit has been reached.", 413)
        if total + delta > self.settings.max_total_bytes:
            raise Rejected("Workspace file storage is full.", 503)
        file_id = existing["id"] if existing else identifier()
        db.execute(
            """INSERT INTO files (id, owner, thread, kind, name, bytes, created, data)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)
               ON CONFLICT(thread, kind, name) DO UPDATE SET
                   bytes = excluded.bytes, created = excluded.created, data = excluded.data""",
            (file_id, owner, thread, kind, name, size, now(), data),
        )
        return file_id

    def job_files(self, owner, thread):
        with self.open() as db:
            return db.execute(
                "SELECT name, kind, data FROM files WHERE owner = ? AND thread = ?",
                (owner, thread),
            ).fetchall()

    def file(self, owner, file_id):
        with self.open() as db:
            row = db.execute("SELECT name, data FROM files WHERE owner = ? AND id = ?", (owner, file_id)).fetchone()
            if row is None:
                raise Rejected("File not found.", 404)
            return row

    def delete_file(self, owner, file_id):
        with self.open(write=True) as db:
            self.reject_busy(db, owner)
            if not db.execute("DELETE FROM files WHERE owner = ? AND id = ?", (owner, file_id)).rowcount:
                raise Rejected("File not found.", 404)

    def usage(self, owner):
        with self.open() as db:
            return self.usage_in(db, owner, now())

    def usage_in(self, db, owner, timestamp):
        start_day = timestamp - timestamp % 86400
        usage = db.execute(
            """WITH usage AS (
                   SELECT created, input_tokens, output_tokens, cached_input_tokens, status
                   FROM turns WHERE owner = ?
                   UNION ALL
                   SELECT created, input_tokens, output_tokens, cached_input_tokens, status
                   FROM archived_usage WHERE owner = ?
               )
               SELECT SUM(input_tokens) AS input_tokens, SUM(output_tokens) AS output_tokens,
                      SUM(cached_input_tokens) AS cached_input_tokens,
                      COALESCE(SUM(CASE WHEN created >= ? THEN
                          COALESCE(input_tokens, 0) + COALESCE(output_tokens, 0) END), 0) AS today_tokens,
                      COUNT(CASE WHEN created >= ? THEN 1 END) AS hourly_jobs,
                      COUNT(CASE WHEN status IN ('done', 'failed')
                          AND (input_tokens IS NULL OR output_tokens IS NULL) THEN 1 END) AS unreported_turns
               FROM usage""",
            (owner, owner, start_day, timestamp - 3600),
        ).fetchone()
        storage = db.execute("SELECT COALESCE(SUM(bytes), 0) FROM files WHERE owner = ?", (owner,)).fetchone()[0]
        return {
            **dict(usage), "storage_bytes": storage, "storage_limit_bytes": self.settings.max_owner_bytes,
            "daily_token_limit": self.settings.daily_tokens,
            "day": datetime.fromtimestamp(start_day, timezone.utc).date().isoformat(),
        }


USAGE_SCHEMA = """
CREATE TABLE IF NOT EXISTS archived_usage (
    owner TEXT NOT NULL REFERENCES accounts(id),
    created INTEGER NOT NULL,
    input_tokens INTEGER,
    output_tokens INTEGER,
    cached_input_tokens INTEGER,
    status TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS archived_usage_owner ON archived_usage(owner, created);
"""


def identifier():
    return secrets.token_hex(16)


def now():
    return int(time.time())


def rows(cursor):
    return [dict(row) for row in cursor]


def check_name(name):
    path = PurePosixPath(name)
    if (not name or len(name.encode("utf-8")) > 220 or path.is_absolute()
            or not path.parts or path.as_posix() != name or "\\" in name
            or any(part.startswith(".") for part in path.parts)
            or any(ord(char) < 32 or char == "\x7f" for char in name)):
        raise Rejected("Use a valid filename without hidden folders or control characters.")
