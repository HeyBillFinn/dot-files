"""Private inbox index and atomic context files."""
import contextlib
import fcntl
import json
import os
import re
import sqlite3
import tempfile
import time
from pathlib import Path

from .providers import Error, fingerprint, split

ROOT = Path("~/Library/Application Support/agent-manager").expanduser()
SESSION_ID = re.compile(r"session-[0-9a-f]{32}\Z")
DEFAULT_REVIEWER = "auto_review"
REVIEWER_LABELS = {DEFAULT_REVIEWER: "Auto-review", "user": "Ask me"}
CLOSE_GRACE = 24 * 60 * 60
REVIEW_ARCHIVE = "review-archive:"
SESSION_TITLE = "session-title:"
SESSION_PIN = "session-pin:"
SESSION_LINKS = "session-links:"


def slug(key):
    if SESSION_ID.fullmatch(key):
        return key
    repo, number = split(key)
    return f"{repo.split('/')[1].replace('.', '-')[:27]}-{number}-{fingerprint(key)[:12]}"


def context_dir(home, key):
    return home / "context" / slug(key)


class Busy(Error):
    pass


class Store:
    def __init__(self, home=ROOT):
        self.home = Path(home).expanduser().absolute()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.home.is_symlink() or self.home.stat().st_mode & 0o077:
            raise Error(f"State must be a private directory: {self.home}")
        self.path = self.home / "agent-manager.sqlite3"
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS prs (
                    key TEXT PRIMARY KEY, title TEXT NOT NULL, mine INTEGER NOT NULL DEFAULT 0,
                    assigned TEXT, pr TEXT, scan_error TEXT, chat_error TEXT, source_error TEXT, source_head TEXT,
                    thread TEXT, seeded INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL NOT NULL DEFAULT 0, inactive_at REAL, edit INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    key TEXT PRIMARY KEY, title TEXT NOT NULL, cwd TEXT NOT NULL,
                    repo TEXT, thread TEXT, created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS closed_sessions (
                    key TEXT PRIMARY KEY, closed_at REAL, cleanup_error TEXT,
                    legacy INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS worktree_removals (
                    path TEXT PRIMARY KEY, checkout TEXT NOT NULL, identity TEXT NOT NULL,
                    state TEXT NOT NULL CHECK (state IN ('queued', 'removing', 'blocked')), queued_at REAL NOT NULL,
                    retry_at REAL NOT NULL DEFAULT 0, error TEXT
                );
            """)
            # Older closes promised to keep the workspace. Only a new close schedules deletion.
            db.execute("""INSERT OR IGNORE INTO closed_sessions (key, closed_at, legacy)
                SELECT substr(key, 8), ?, 1 FROM settings WHERE key LIKE 'closed:%' AND value='true'""",
                       (time.time(),))
            db.execute("DELETE FROM settings WHERE key LIKE 'closed:%' AND value='true'")

    @contextlib.contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextlib.contextmanager
    def lock(self, name, *, wait=False):
        with (self.home / (name + ".lock")).open("a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise Busy(f"{name} is already running") from exc
            yield f.fileno()

    @staticmethod
    def decode(row):
        if row is None:
            return None
        row = dict(row)
        for key in ("pr", "assigned"):
            if row[key] is not None:
                row[key] = json.loads(row[key])
        return row

    def one(self, key):
        with self.connect() as db:
            return self.decode(db.execute("SELECT * FROM prs WHERE key=?", (key,)).fetchone())

    def rows(self, queue=None, *, include_inactive=False):
        where = {"mine": "mine=1", "assigned": "assigned IS NOT NULL"}.get(queue)
        if where is None and not include_inactive:
            where = "mine=1 OR assigned IS NOT NULL"
        with self.connect() as db:
            q = "SELECT * FROM prs" + (" WHERE " + where if where else "") + " ORDER BY key"
            return [self.decode(row) for row in db.execute(q)]

    def discover(self, queue, rows, *, now=None):
        if queue not in ("mine", "assigned"):
            raise ValueError(queue)
        now = time.time() if now is None else now
        with self.connect() as db:
            db.execute("UPDATE prs SET " + ("mine=0" if queue == "mine" else "assigned=NULL"))
            for key, value in rows.items():
                title = value if queue == "mine" else value.get("title") or key
                flag = 1 if queue == "mine" else json.dumps(value)
                db.execute(f"""INSERT INTO prs(key,title,{queue}) SELECT ?,?,?
                    WHERE ? OR NOT EXISTS (SELECT 1 FROM closed_sessions WHERE key=? AND closed_at IS NULL)
                    ON CONFLICT(key) DO UPDATE SET {queue}=excluded.{queue}""", (key, title, flag, queue == "mine", key))
            db.execute("""UPDATE prs SET inactive_at=CASE
                WHEN mine=0 AND assigned IS NULL THEN COALESCE(inactive_at, ?)
                ELSE NULL END""", (now,))

    def update(self, key, **fields):
        values = [json.dumps(v) if k in ("pr", "assigned") and v is not None else v
                  for k, v in fields.items()]
        cols = ", ".join(f"{name}=?" for name in fields)
        with self.connect() as db:
            db.execute(f"UPDATE prs SET {cols} WHERE key=?", (*values, key))

    def setting(self, key, default=None):
        with self.connect() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def approvals_reviewer(self, key):
        reviewer = self.setting("reviewer:" + key)
        return reviewer if reviewer in REVIEWER_LABELS else DEFAULT_REVIEWER

    def toggle_approvals_reviewer(self, key):
        reviewer = "user" if self.approvals_reviewer(key) == DEFAULT_REVIEWER else DEFAULT_REVIEWER
        self.set("reviewer:" + key, reviewer)
        return reviewer

    def closed_sessions(self):
        with self.connect() as db:
            return {row["key"]: dict(row) for row in db.execute("SELECT * FROM closed_sessions")}

    def closure(self, key):
        with self.connect() as db:
            row = db.execute("SELECT * FROM closed_sessions WHERE key=?", (key,)).fetchone()
            return dict(row) if row else None

    def close_session(self, key, *, now=None):
        with self.lock("pane-" + slug(key)), self.connect() as db:
            table = "sessions" if SESSION_ID.fullmatch(key) else "prs"
            saved = db.execute(f"""INSERT INTO closed_sessions(key, closed_at)
                SELECT key, ? FROM {table} WHERE key=? ON CONFLICT(key) DO NOTHING""",
                               (time.time() if now is None else now, key))
            if not saved.rowcount:
                raise Error("This session is already closed or no longer exists")

    def reconcile_review_archive(self, key, assigned):
        marker = REVIEW_ARCHIVE + key
        with self.lock("pane-" + slug(key), wait=True), self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            state = db.execute("SELECT value FROM settings WHERE key=?", (marker,)).fetchone()
            if assigned and state:
                if json.loads(state[0]) == "archived":
                    db.execute("DELETE FROM closed_sessions WHERE key=?", (key,))
                db.execute("DELETE FROM settings WHERE key=?", (marker,))
            elif not assigned and not state:
                closed = db.execute("""INSERT INTO closed_sessions(key, closed_at)
                    SELECT key, ? FROM prs WHERE key=? AND mine=0 AND edit=0 AND thread IS NOT NULL
                    ON CONFLICT(key) DO NOTHING""",
                                    (time.time(), key))
                if closed.rowcount:
                    db.execute("INSERT INTO settings VALUES (?,?)", (marker, json.dumps("archived")))

    def unclose_session(self, key, *, now=None):
        with self.lock("pane-" + slug(key)), self.connect() as db:
            cutoff = (time.time() if now is None else now) - CLOSE_GRACE
            restored = db.execute("DELETE FROM closed_sessions WHERE key=? AND (legacy=1 OR closed_at>?)",
                                  (key, cutoff))
            if not restored.rowcount:
                raise Error("The 24-hour restore window has ended")
            if not SESSION_ID.fullmatch(key):
                db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)",
                           (REVIEW_ARCHIVE + key, json.dumps("restored")))

    def require_open(self, key):
        if closure := self.closure(key):
            if closure["closed_at"] is None:
                raise Error("This PR session has been collected")
            raise Error("This session is closed; press u in Closed Sessions to restore it")

    def cleanup_error(self, key, error):
        with self.connect() as db:
            db.execute("UPDATE closed_sessions SET cleanup_error=? WHERE key=?", (error, key))

    def forget_session(self, key):
        with self.connect() as db:
            if SESSION_ID.fullmatch(key):
                db.execute("DELETE FROM sessions WHERE key=?", (key,))
                db.execute("DELETE FROM closed_sessions WHERE key=?", (key,))
            else:
                db.execute("DELETE FROM prs WHERE key=?", (key,))
                was_auto_archived = db.execute("DELETE FROM settings WHERE key=? AND value=?",
                                               (REVIEW_ARCHIVE + key, json.dumps("archived"))).rowcount
                if was_auto_archived:
                    db.execute("DELETE FROM closed_sessions WHERE key=?", (key,))
                else:
                    # The next PR scan must not recreate a session the user closed.
                    db.execute("UPDATE closed_sessions SET closed_at=NULL, cleanup_error=NULL WHERE key=?", (key,))
            prefixes = ("prompt:", "start:", "reviewer:", REVIEW_ARCHIVE, SESSION_TITLE, SESSION_PIN, SESSION_LINKS)
            db.executemany("DELETE FROM settings WHERE key=?", [(prefix + key,) for prefix in prefixes])

    def add_session(self, key, title, cwd, repo, *, prompt=None, pending=False):
        with self.connect() as db:
            db.execute("INSERT INTO sessions (key,title,cwd,repo,created_at) VALUES (?,?,?,?,?)",
                       (key, title, str(cwd), str(repo) if repo else None, time.time()))
            if prompt:
                db.execute("INSERT INTO settings VALUES (?,?)", ("prompt:" + key, json.dumps(prompt)))
            if pending:
                db.execute("INSERT INTO settings VALUES (?,?)", ("start:" + key, "{}"))

    def sessions(self):
        with self.connect() as db:
            rows = db.execute("""SELECT sessions.*, settings.value AS startup
                FROM sessions LEFT JOIN settings ON settings.key = 'start:' || sessions.key
                ORDER BY created_at DESC""")
            return [{**row, "startup": json.loads(row["startup"]) if row["startup"] else None} for row in rows]

    def session(self, key):
        with self.connect() as db:
            row = db.execute("SELECT * FROM sessions WHERE key=?", (key,)).fetchone()
            if row is None:
                raise Error(f"Unknown session: {key}")
            return dict(row)

    def save_session_thread(self, key, thread):
        with self.connect() as db:
            db.execute("UPDATE sessions SET thread=? WHERE key=?", (thread, key))

    def configure_session(self, key, title, repo):
        with self.connect() as db:
            db.execute("UPDATE sessions SET title=?, repo=? WHERE key=?",
                       (title, str(repo) if repo else None, key))

    def finish_session_start(self, key):
        with self.connect() as db:
            db.execute("DELETE FROM settings WHERE key IN (?, ?)", ("prompt:" + key, "start:" + key))

    def set_session_title(self, key, title):
        self.set(SESSION_TITLE + key, title)

    def session_title(self, key):
        return self.setting(SESSION_TITLE + key)

    def session_titles(self):
        return self._session_settings(SESSION_TITLE)

    def set_session_pinned(self, key, pinned):
        if pinned:
            self.set(SESSION_PIN + key, time.time())
        else:
            self.take(SESSION_PIN + key)

    def legacy_links(self):
        return self._session_settings(SESSION_LINKS)

    def legacy_primary(self, key):
        links = self.setting(SESSION_LINKS + key, [key] if "#" in key else [])
        return links[0] if links else None

    def session_pins(self):
        return self._session_settings(SESSION_PIN)

    def _session_settings(self, prefix):
        with self.connect() as db:
            return {row["key"].removeprefix(prefix): json.loads(row["value"])
                    for row in db.execute("SELECT key, value FROM settings WHERE key GLOB ?", (prefix + "*",))}

    def review_dir(self, key):
        return self.home / "reviews" / slug(key)

    def set(self, key, value):
        with self.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (key, json.dumps(value)))

    def take(self, key):
        with self.connect() as db:
            return db.execute("DELETE FROM settings WHERE key=?", (key,)).rowcount != 0

    def context(self, key):
        return context_dir(self.home, key) / "context.json"

    def read_context(self, key):
        try:
            return json.loads(self.context(key).read_text())
        except FileNotFoundError:
            return {}

    def write_context(self, key, snapshot):
        target = self.context(key)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target.parent,
                                         delete=False) as file:
            tmp = Path(file.name)
            try:
                json.dump(snapshot, file, ensure_ascii=False, indent=2)
                file.write("\n")
                file.close()
                tmp.replace(target)
            finally:
                tmp.unlink(missing_ok=True)
