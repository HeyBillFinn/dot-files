"""Durable task intents in Agent Manager's private database."""
import json
import time
import uuid
from pathlib import Path

from .local_checkout import ANDROID, MINT, checkout_publishes_branch
from .providers import Error, split
from .standalone import prompt_title
from .store import SESSION_LINKS


QUICK_TITLE = "Quick session"
PR_ATTACHMENT_REPOS = {"quick": None, "android": ANDROID, "minion": MINT}
MINT_EDIT_HINT = "Use a linked Orbit session for Mint. Press p on a Minion to link it, or m to start one."


def is_mint_pr(key):
    return bool(key and key.startswith(MINT + "#"))


def retired_mint_edit(row):
    # Keep the original task and thread available by ID, without scheduling or listing it.
    return row["kind"] == "edit" and row.get("automatic") and is_mint_pr(row["pr_key"])


def linked_prs(row):
    """Return the primary first. Older sessions have only their original PR."""
    source = row.get("pr_key")
    keys = row.get("pr_links", [source] if source else [])
    hidden = row.get("unlinked_prs", [])
    return list(dict.fromkeys([*keys, *(key for key in row.get("orbit_prs", []) if key not in hidden)]))


def primary_pr(row):
    keys = linked_prs(row)
    return keys[0] if keys else None


def check_pr_attachment(kind, target):
    if kind in ("edit", "review", "legacy"):
        return
    if kind not in PR_ATTACHMENT_REPOS:
        raise Error("Select a Quick, Android, or Mint Minion session to attach a PR.")
    if (repo := PR_ATTACHMENT_REPOS[kind]) and split(target)[0] != repo:
        raise Error(f"Choose a PR in {repo} for this session.")


def exclusive_quick_link(row):
    """An automatically linked Quick chat stands in for the PR's own session."""
    return row["kind"] == "quick" and bool(row["pr_key"]) and not row.get("pr_manually_linked")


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
            rows = map(self.decode, db.execute("SELECT * FROM inbox_tasks"))
            return [row for row in rows if not retired_mint_edit(row)]

    def get(self, key):
        with self.store.connect() as db:
            return self.decode(db.execute("SELECT * FROM inbox_tasks WHERE key=?", (key,)).fetchone())

    def create(self, kind, *, prompt=None, pr=None, title=None, slot=None, automatic=False):
        if kind not in ("quick", "review", "android", "edit", "minion"):
            raise ValueError(kind)
        title = prompt_title(prompt) if prompt is not None else title
        if not title or (kind in ("review", "edit")) != bool(pr):
            raise Error("A PR is required for this kind of session")
        if kind == "edit" and is_mint_pr(pr):
            raise Error(MINT_EDIT_HINT)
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
                for existing in self.for_pr(db, pr):
                    if exclusive_quick_link(existing):
                        if kind == "edit" and not automatic and existing.get("archived_at"):
                            raise Error("Restore the linked Quick session from Archived")
                        return existing["key"]
                    if (existing["kind"] in compatible
                            and (kind == "review" or automatic or not existing.get("archived_at"))):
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
            self.write(db, row)
            return row

    @staticmethod
    def write(db, row):
        data = {k: v for k, v in row.items() if k not in ("key", "pr_key", "kind")}
        db.execute("UPDATE inbox_tasks SET pr=?, data=? WHERE key=?",
                   (row["pr_key"], json.dumps(data, ensure_ascii=False), row["key"]))

    def patch(self, key, **fields):
        return self.change(key, lambda _: fields)

    @classmethod
    def for_pr(cls, db, pr):
        for record in db.execute("SELECT * FROM inbox_tasks WHERE pr=? OR instr(data, ?) > 0", (pr, pr)):
            row = cls.decode(record)
            if not retired_mint_edit(row) and pr in linked_prs(row):
                yield row

    @classmethod
    def _has_pr_session(cls, db, pr):
        if db.execute("SELECT 1 FROM prs WHERE key=? AND (seeded OR thread IS NOT NULL)", (pr,)).fetchone():
            return True
        return any(cls.for_pr(db, pr))

    def has_pr_session(self, pr):
        with self.store.connect() as db:
            return self._has_pr_session(db, pr)

    def link_pr(self, key, pr):
        """Attach a PR to a session, keeping a Quick association exclusive."""
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = self.decode(db.execute("SELECT * FROM inbox_tasks WHERE key=?", (key,)).fetchone())
            if (not row or pr in row.get("unlinked_prs", [])
                    or row.get("archived_at") or row.get("collected_at")):
                return False
            links = linked_prs(row)
            if links and (row["kind"] != "quick" or pr in links):
                return False
            if row["kind"] == "quick":
                if self._has_pr_session(db, pr):
                    return False
            elif any(exclusive_quick_link(self.decode(item)) for item in db.execute(
                    "SELECT * FROM inbox_tasks WHERE pr=? AND kind='quick'", (pr,))):
                return False
            if links:
                row["pr_links"] = [*links, pr]
            else:
                row["pr_key"] = pr
                row.pop("pr_links", None)
            self.write(db, row)
            return True

    def link_android_pr(self, key, pr):
        repo, branch = pr.get("head_repo"), pr.get("branch")
        if split(key)[0] != ANDROID or pr["state"] != "open" or not repo or not branch:
            return
        active = [row for row in self.rows() if not row.get("archived_at") and not row.get("collected_at")]
        if any(key in linked_prs(row) and (row["kind"] in ("android", "edit") or exclusive_quick_link(row))
               for row in active):
            return
        matches = [row for row in active if row["kind"] == "android" and not row["pr_key"] and row.get("cwd")
                   and checkout_publishes_branch(Path(row["cwd"]), repo, branch)]
        if len(matches) == 1:
            self.link_pr(matches[0]["key"], key)

    def change_links(self, key, expected, action, target, *, pr=None, user=None, legacy=False):
        """Commit a link change and its PR metadata together, without changing checkouts."""
        from .android_worktrees import REFRESH

        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if legacy:
                saved = db.execute("SELECT value FROM settings WHERE key=?", (SESSION_LINKS + key,)).fetchone()
                links = json.loads(saved[0]) if saved else ([key] if "#" in key else [])
                row = dict(key=key, kind="legacy", pr_links=links)
            else:
                row = self.decode(db.execute("SELECT * FROM inbox_tasks WHERE key=?", (key,)).fetchone())
            if not row or linked_prs(row) != expected:
                raise Error("The session's PR links changed. Select the session and try again.")
            if row.get("repo") and db.execute("SELECT 1 FROM worktree_removals WHERE path=? AND state != 'blocked'",
                                               (str(Path(row["cwd"]).resolve()),)).fetchone():
                raise Error("Clear the worktree removal request before setting its PR link.")
            links = list(expected)
            hidden = set(row.get("unlinked_prs", []))
            if action == "add":
                if target in links:
                    raise Error("This PR is already linked.")
                check_pr_attachment(row["kind"], target)
                hidden.discard(target)
                links.append(target)
                if row.get("archived_at") or (expected and all(
                        self.merged(db, item) for item in expected)):
                    links = [target, *expected]
                    if row.get("archived_at") and not legacy:
                        row.update(self.restore_fields(row))
                self.cache_pr(db, target, pr, user)
                row["pr_manually_linked"] = True
            elif action == "remove":
                links.remove(target)
                hidden.add(target)
            elif action == "primary":
                index = links.index(target)
                links = links[index:] + links[:index]
            else:
                raise ValueError(action)
            if legacy:
                db.execute("INSERT OR REPLACE INTO settings VALUES (?,?)", (SESSION_LINKS + key, json.dumps(links)))
            else:
                # Review/edit workers still need the original PR to prepare their workspace.
                if row["kind"] not in ("review", "edit"):
                    row["pr_key"] = links[0] if links else None
                row.update(pr_links=links, unlinked_prs=sorted(hidden))
                self.write(db, row)
                if row.get("repo") and row["kind"] == "android":
                    db.execute("INSERT OR REPLACE INTO settings VALUES (?, 'true')", (REFRESH,))
            return links

    @staticmethod
    def merged(db, key):
        cached = db.execute("SELECT pr FROM prs WHERE key=?", (key,)).fetchone()
        return bool(cached and cached[0] and json.loads(cached[0]).get("state") == "merged")

    @staticmethod
    def cache_pr(db, target, pr, user):
        meta = {k: v for k, v in pr.items() if k != "body"}
        cached = db.execute("SELECT pr FROM prs WHERE key=?", (target,)).fetchone()
        if cached and cached[0]:
            cached = json.loads(cached[0])
            if cached.get("head") == pr["head"] and "checks" in cached:
                meta["checks"] = cached["checks"]
        mine = pr["author"].casefold() == user.casefold()
        db.execute("""INSERT INTO prs(key, title, pr, mine) VALUES (?, ?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET title=excluded.title, pr=excluded.pr,
                mine=MAX(prs.mine, excluded.mine)""", (target, pr["title"], json.dumps(meta), mine))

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
            if not linked_prs(row):
                return None
            if any(key in assigned for key in linked_prs(row)):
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
