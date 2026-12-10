"""Private local index. Only Explore itself uses Orbit to store conversations."""
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import sqlite3
import time
import uuid

from .providers import Error

ROOT = Path("~/Library/Application Support/orbit-manager").expanduser()
CLOSE_GRACE = 86400


class Busy(Error):
    pass


class Store:
    def __init__(self, home=ROOT):
        self.home = Path(home).expanduser().absolute()
        self.home.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.home.is_symlink() or self.home.stat().st_mode & 0o077:
            raise Error(f"State must be a private directory: {self.home}")
        self.path = self.home / "index.sqlite3"
        with self.db() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS prs (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS workspaces (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, data TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS chats (key TEXT PRIMARY KEY, data TEXT NOT NULL);
            """)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @contextmanager
    def lock(self, name, *, wait=False):
        with (self.home / (name + ".lock")).open("a") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | (0 if wait else fcntl.LOCK_NB))
            except BlockingIOError as exc:
                raise Busy(f"{name} is already running") from exc
            yield

    @staticmethod
    def read(db, table, key):
        row = db.execute(f"SELECT data FROM {table} WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    @staticmethod
    def write(db, table, key, value):
        db.execute(f"""INSERT INTO {table} VALUES (?,?) ON CONFLICT(key)
            DO UPDATE SET data=excluded.data""", (key, json.dumps(value, ensure_ascii=False)))

    @staticmethod
    def rows(db, table):
        return {key: json.loads(data) for key, data in db.execute(f"SELECT key,data FROM {table}")}

    def get(self, table, key):
        with self.db() as db:
            return self.read(db, table, key)

    def all(self, table):
        with self.db() as db:
            return self.rows(db, table)

    def snapshot(self):
        with self.db() as db:
            db.execute("BEGIN")
            return tuple(self.rows(db, table) for table in ("prs", "workspaces", "sessions", "settings"))

    def patch(self, table, key, **fields):
        with self.db(write=True) as db:
            old = self.read(db, table, key)
            if old is None:
                raise Error(f"Unknown {table}: {key}")
            updated = {**old, **fields}
            self.write(db, table, key, updated)
            return updated

    def set(self, key, value):
        with self.db() as db:
            self.write(db, "settings", key, value)

    def take(self, key):
        with self.db() as db:
            return bool(db.execute("DELETE FROM settings WHERE key=?", (key,)).rowcount)

    def discover(self, queue, found):
        if queue not in ("mine", "assigned"):
            raise ValueError(queue)
        with self.db(write=True) as db:
            prs = self.rows(db, "prs")
            for key in sorted(prs.keys() | found.keys()):
                row = prs.get(key, {"key": key, "title": key})
                was = dict(row)
                if queue == "mine":
                    row["mine"] = key in found
                    title = found.get(key)
                else:
                    row["assigned"] = found.get(key)
                    title = (found.get(key) or {}).get("title")
                if not row.get("pr") and title:
                    row["title"] = title
                if row != was:
                    self.write(db, "prs", key, row)

    def new(self, prompt, *, project=None, pr=None, mode=None, primary=False):
        created = time.time()
        key = uuid.uuid4().hex
        title = " ".join(prompt.split())[:120] or "New session"
        with self.db(write=True) as db:
            existing = self.read(db, "prs", pr) if pr else None
            if primary and (existing or {}).get("primary"):
                return existing["primary"]
            if pr and not existing:
                raise Error(f"Unknown PR: {pr}")
            if project:
                workspace = self.read(db, "workspaces", project)
                if not workspace or workspace.get("archived_at") or workspace.get("archive_pending") is not None:
                    raise Error("The workspace is unavailable")
                pr = workspace.get("pr")
            else:
                project = uuid.uuid4().hex
                workspace = {"key": project, "title": existing["title"] if existing else title, "pr": pr,
                             "created": created}
                self.write(db, "workspaces", project, workspace)
            row = {"key": key, "project": project, "pr": pr, "title": existing["title"] if existing else title,
                   "created": created, "mode": mode, "prompt": prompt, "stage": "queued", "status": "Queued"}
            self.write(db, "sessions", key, row)
            if primary:
                self.write(db, "prs", pr, {**existing, "primary": key})
        return key

    def archive(self, key, *, workspace, archived):
        table = "workspaces" if workspace else "sessions"
        self.patch(table, key, archive_pending=archived, error=None)

    def finish_archive(self, key, *, workspace, archived, now):
        with self.db(write=True) as db:
            table = "workspaces" if workspace else "sessions"
            row = self.read(db, table, key)
            if not row or row.get("archive_pending") != archived:
                return
            row.update(archived_at=now if archived else None, archive_pending=None, error=None)
            self.write(db, table, key, row)
            if workspace:
                for session in self.rows(db, "sessions").values():
                    if session["project"] != key:
                        continue
                    if archived and session.get("archived_at") is None:
                        session.update(archived_at=now, archived_by_workspace=True)
                    elif not archived and session.get("archived_by_workspace"):
                        session.update(archived_at=None, archived_by_workspace=False, retired=False)
                    else:
                        continue
                    self.write(db, "sessions", session["key"], session)
