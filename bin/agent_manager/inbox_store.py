"""Durable task intents in Agent Manager's private database."""
import json
import time
import uuid
from pathlib import Path

from .local_checkout import ANDROID, checkout_publishes_branch
from .providers import Error, split
from .standalone import prompt_title


QUICK_TITLE = "Quick session"


class Tasks:
    def __init__(self, store):
        self.store = store
        with store.connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS inbox_tasks (
                    key TEXT PRIMARY KEY, pr TEXT, kind TEXT NOT NULL, data TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS inbox_task_pr ON inbox_tasks(pr, kind);
            """)

    @staticmethod
    def decode(row):
        return {**json.loads(row["data"]), "key": row["key"], "pr_key": row["pr"],
                "kind": row["kind"]} if row else None

    def rows(self):
        with self.store.connect() as db:
            return [self.decode(row) for row in db.execute("SELECT * FROM inbox_tasks")]

    def get(self, key):
        with self.store.connect() as db:
            return self.decode(db.execute("SELECT * FROM inbox_tasks WHERE key=?", (key,)).fetchone())

    def create(self, kind, *, prompt=None, pr=None, title=None, slot=None, automatic=False):
        if kind not in ("quick", "review", "android", "edit", "minion"):
            raise ValueError(kind)
        title = prompt_title(prompt) if prompt is not None else title
        if not title or (kind in ("review", "edit")) != bool(pr):
            raise Error("A PR is required for this kind of session")
        key = slot["pane_key"] if slot else "session-" + uuid.uuid4().hex
        row = dict(slot or {}, title=title, created_at=time.time(), status="Queued", phase="queued", prompt=prompt)
        if kind == "minion":
            row["backend"] = "orbit"
        if automatic:
            row["automatic"] = True
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if pr:
                compatible = ("edit", "android") if kind == "edit" else (kind,)
                for existing in db.execute("SELECT * FROM inbox_tasks WHERE pr=?", (pr,)):
                    if existing["kind"] == "quick":
                        if kind == "edit" and not automatic and self.decode(existing).get("archived_at"):
                            raise Error("Restore the linked Quick session from Archived")
                        return existing["key"]
                    if (existing["kind"] in compatible
                            and (kind == "review" or automatic or not self.decode(existing).get("archived_at"))):
                        return existing["key"]
            db.execute("INSERT INTO inbox_tasks VALUES (?, ?, ?, ?)", (key, pr, kind, json.dumps(row)))
        return key

    def register_quick(self, slot):
        key = slot["pane_key"]
        row = {**slot, "title": QUICK_TITLE, "created_at": time.time(), "status": "Ready", "phase": "live"}
        with self.store.connect() as db:
            db.execute("INSERT INTO inbox_tasks VALUES (?, NULL, 'quick', ?)", (key, json.dumps(row)))
        return key

    def preserve_android_spare(self, slot, error, *, thread=None):
        key = slot["pane_key"]
        now = time.time()
        row = dict(slot, title="Previous Android spare", created_at=slot.get("started_at") or now,
                   status="Saved", phase="live", archived_at=now, cleanup_error=error, thread=thread)
        if not thread:
            row.pop("started_at", None)
        with self.store.connect() as db:
            db.execute("INSERT INTO inbox_tasks VALUES (?, NULL, 'android', ?) ON CONFLICT(key) DO NOTHING",
                       (key, json.dumps(row)))

    def change(self, key, fn):
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.decode(db.execute("SELECT * FROM inbox_tasks WHERE key=?", (key,)).fetchone())
            if not row:
                raise Error("Unknown session")
            fields = fn(row)
            if fields is None:
                return row
            row.update(fields)
            data = {k: v for k, v in row.items() if k not in ("key", "pr_key", "kind")}
            db.execute("UPDATE inbox_tasks SET pr=?, data=? WHERE key=?",
                       (row["pr_key"], json.dumps(data, ensure_ascii=False), key))
            return row

    def patch(self, key, **fields):
        return self.change(key, lambda _: fields)

    @staticmethod
    def _has_pr_session(db, pr):
        return db.execute("""SELECT 1 FROM inbox_tasks WHERE pr=?
            UNION ALL SELECT 1 FROM prs WHERE key=? AND (seeded OR thread IS NOT NULL)
            LIMIT 1""", (pr, pr)).fetchone() is not None

    def has_pr_session(self, pr):
        with self.store.connect() as db:
            return self._has_pr_session(db, pr)

    def link_pr(self, key, pr):
        """Attach a PR to a session, keeping a Quick association exclusive."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.decode(db.execute("SELECT * FROM inbox_tasks WHERE key=?", (key,)).fetchone())
            if not row or row["pr_key"] or row.get("archived_at") or row.get("collected_at"):
                return False
            if row["kind"] == "quick":
                if self._has_pr_session(db, pr):
                    return False
            elif db.execute("SELECT 1 FROM inbox_tasks WHERE pr=? AND kind='quick'", (pr,)).fetchone():
                return False
            db.execute("UPDATE inbox_tasks SET pr=? WHERE key=?", (pr, key))
            return True

    def link_android_pr(self, key, pr):
        repo, branch = pr.get("head_repo"), pr.get("branch")
        if split(key)[0] != ANDROID or pr["state"] != "open" or not repo or not branch:
            return
        active = [row for row in self.rows() if not row.get("archived_at") and not row.get("collected_at")]
        if any(row["pr_key"] == key and row["kind"] in ("android", "edit", "quick") for row in active):
            return
        matches = [row for row in active if row["kind"] == "android" and not row["pr_key"] and row.get("cwd")
                   and checkout_publishes_branch(Path(row["cwd"]), repo, branch)]
        if len(matches) == 1:
            self.link_pr(matches[0]["key"], key)

    def request_open(self, key):
        def update(row):
            if row.get("archived_at"):
                raise Error("Restore the session first")
            if row["phase"] not in ("queued", "preparing"):
                return dict(phase="queued", status="Queued", error=None)
        return self.change(key, update)

    def retry(self, key):
        def update(row):
            if row["phase"] != "error" or row.get("archived_at"):
                return None
            return dict(phase="queued", status="Queued", error=None)
        return self.change(key, update)

    @staticmethod
    def restore_fields(row):
        fields = dict(archived_at=None, cleanup_error=None)
        if row.get("collected_at"):
            fields.update(collected_at=None)
            if row["kind"] != "minion":
                fields.update(phase="queued", status="Queued", wake=bool(row.get("box")))
        return fields

    def reconcile_reviews(self, assigned):
        now = time.time()

        def update(row):
            state = row.get("assignment_archive")
            if row["pr_key"] in assigned:
                if state == "archived":
                    return {**self.restore_fields(row), "assignment_archive": None,
                            "phase": "queued", "status": "Queued"}
                if state == "restored":
                    return {"assignment_archive": None}
            elif not row.get("archived_at") and state != "restored":
                return {"archived_at": now, "assignment_archive": "archived"}
            return None

        for row in self.rows():
            if row["kind"] == "review" and update(row) is not None:
                with self.store.lock("inbox-archive-" + row["key"], wait=True):
                    self.change(row["key"], update)

    def archive(self, key, archived=True):
        def update(row):
            if archived:
                return {"archived_at": row.get("archived_at") or time.time()}
            fields = self.restore_fields(row)
            if row["kind"] == "review":
                fields["assignment_archive"] = "restored"
            return fields

        with self.store.lock("inbox-archive-" + key):
            return self.change(key, update)
