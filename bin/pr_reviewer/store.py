"""Private inbox index and atomic context files."""
import contextlib
import fcntl
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

from .providers import Error, fingerprint, split

ROOT = Path("~/Library/Application Support/pr-reviewer").expanduser()


def slug(key):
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
        if (self.home / "inbox.sqlite3").exists():
            raise Error("Legacy reviewer data is present. Finish the one-time cutover before starting.")
        self.path = self.home / "chat-inbox.sqlite3"
        with self.connect() as db:
            db.executescript("""
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS prs (
                    key TEXT PRIMARY KEY, title TEXT NOT NULL, mine INTEGER NOT NULL DEFAULT 0,
                    assigned TEXT, pr TEXT, scan_error TEXT, chat_error TEXT, source_error TEXT, source_head TEXT,
                    thread TEXT, seeded INTEGER NOT NULL DEFAULT 0, chat_mode TEXT,
                    retry_at REAL NOT NULL DEFAULT 0, inactive_at REAL
                );
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            """)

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
            yield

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
                db.execute(f"""INSERT INTO prs(key,title,{queue}) VALUES (?,?,?)
                    ON CONFLICT(key) DO UPDATE SET {queue}=excluded.{queue}""", (key, title, flag))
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
