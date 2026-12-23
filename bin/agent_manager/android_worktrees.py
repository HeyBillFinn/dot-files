"""Discover Android checkouts and reclaim those for merged pull requests."""
import json
import logging
import os
import re
import sqlite3
import stat
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode

from .cleanup import disk_usage
from .inbox_store import linked_prs
from .local_checkout import ANDROID
from .providers import Error, GitHub, SHA, canonical, fingerprint, run, split
from .store import Busy, CLOSE_GRACE
from .workspace import check_worktree_removable, git, git_args, managed_directory, worktree_records


SNAPSHOT = "worktrees:android"
REFRESH = "worktrees:refresh"
SIZES = "worktrees:sizes"
SIZE_REFRESH = "worktrees:refresh-sizes"
SCAN_INTERVAL = 300
REMOVAL_RETRY = 5
FORCE_TIMEOUT = 30 * 60
EXIT_TIMEOUT = 10
WORKTREE_IN_USE = "A process is using this worktree."
PATH_PR = re.compile(r"(?:^|/)android-pr-([1-9][0-9]*)(?=$|[-_./])", re.I)
BRANCH_PR = re.compile(r"(?:^|/)pr-([1-9][0-9]*)(?=$|[-_/])", re.I)


def directory_identity(info):
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime", None)]


def merged_time(pr):
    if pr and pr.get("state") == "merged" and isinstance(pr.get("merged_at"), str):
        try:
            date = datetime.fromisoformat(pr["merged_at"].replace("Z", "+00:00"))
            if date.tzinfo is not None:
                return date.timestamp()
        except ValueError:
            pass
    return None


@dataclass(frozen=True)
class Checkout:
    root: str
    record: list
    primary: bool = False
    mirror: bool = False
    key: str | None = None
    pr: dict | None = None
    note: str = ""
    size: int | None = None

    @property
    def path(self):
        return Path(self.record[0][9:])

    @property
    def head(self):
        return next((field[5:] for field in self.record if field.startswith("HEAD ")), "")

    @property
    def branch(self):
        return next((field[18:] for field in self.record if field.startswith("branch refs/heads/")), "")

    @property
    def title(self):
        return f"{self.path.name} · {self.key.removeprefix('stripe-internal/')}" if self.key else self.path.name


@dataclass(frozen=True)
class ProcessDirectory:
    pid: int
    command: str
    cwd: Path


def active_processes():
    # Inspect process working directories without walking the checkout filesystem.
    output = run(["/usr/sbin/lsof", "-nP", "-a", "-u", str(os.getuid()), "-d", "cwd", "-F0pcn"], timeout=10)
    rows = {}
    pid, command = None, ""
    for part in output.split("\x00"):
        field = part.lstrip("\n")
        if field.startswith("p"):
            pid, command = int(field[1:]) if field[1:].isdecimal() else None, ""
        elif field.startswith("c"):
            command = field[1:]
        elif pid is not None and field.startswith("n/"):
            rows[pid] = ProcessDirectory(pid, command or "Unknown process", Path(field[1:]).resolve())
    rows.setdefault(os.getpid(), ProcessDirectory(os.getpid(), "agent-manager", Path.cwd().resolve()))
    return list(rows.values())


class WorktreeInUse(Error):
    def __init__(self, processes):
        super().__init__(f"{WORKTREE_IN_USE} Close it and try again.")
        self.pids = {process.pid for process in processes}


class AndroidWorktrees:
    def __init__(self, inbox, gh=None, processes=active_processes):
        self.inbox, self.store, self.stop = inbox, inbox.store, inbox.stop
        self.gh = gh
        self.processes = processes

    def processes_in(self, path):
        path = path.resolve()
        return [process for process in self.processes() if process.cwd.is_relative_to(path)]

    def pull(self, selector):
        """Fetch current GitHub state, including PRs absent from the inbox."""
        gh = self.gh or GitHub()
        if type(selector) is int:
            rows = [gh.get(f"repos/{ANDROID}/pulls/{selector}")]
        else:
            query = urlencode(dict(state="all", head=f"{ANDROID.split('/')[0]}:{selector}", per_page=2))
            rows = gh.get(f"repos/{ANDROID}/pulls?{query}")
            rows = [row for row in rows if row["head"].get("ref") == selector
                    and ((row["head"].get("repo") or {}).get("full_name") or "").lower() == ANDROID]
        if len(rows) > 1:
            raise Error("Multiple PRs use this branch")
        if not rows:
            return None
        row = rows[0]
        if type(selector) is int and row["number"] != selector:
            raise Error("GitHub returned a different PR")
        if not SHA.fullmatch(row["head"]["sha"]):
            raise Error("GitHub returned an invalid PR head")
        return dict(key=canonical(ANDROID, row["number"]), title=row["title"],
                    state="merged" if row.get("merged_at") else row["state"],
                    merged_at=row.get("merged_at"), updated_at=row.get("updated_at"),
                    head=row["head"]["sha"], target=row["base"]["ref"])

    def repositories(self):
        checkout, workspace = self.inbox.checkout, self.inbox.engine.workspace
        for root in sorted(checkout.clones.iterdir()) if checkout.clones.is_dir() else ():
            if checkout.matches_clone(root, ANDROID):
                yield root.resolve(), False
        mirror = workspace.mirror(ANDROID + "#1")
        # Agent Manager's bare Git cache has a repo-specific path and no origin remote.
        if managed_directory(mirror):
            yield mirror, True

    @staticmethod
    def checkouts(root, mirror):
        return [Checkout(str(root), record, primary=i == 0, mirror=mirror)
                for i, record in enumerate(worktree_records(root))
                if record[0].startswith("worktree ") and "bare" not in record]

    def linked_tasks(self):
        return {Path(row["cwd"]).resolve(): row for row in self.inbox.tasks.rows()
                if row.get("cwd") and (row["pr_key"] or "").startswith(ANDROID + "#")}

    def discover(self):
        direct = self.linked_tasks()
        workspace = self.inbox.engine.workspace
        found, selectors = [], set()
        for root, mirror in self.repositories():
            trees = self.checkouts(root, mirror)
            branches = {"refs/heads/" + tree.branch for tree in trees if tree.branch and not tree.primary}
            aliases = {}
            if branches:
                refs = git(root, "for-each-ref", "--format=%(refname:short)%00%(upstream:remotename)%00%(upstream:remoteref)",
                           *sorted(branches))
                aliases = {branch: ref[11:] for branch, remote, ref in (line.split("\0") for line in refs.splitlines())
                           if remote == "origin" and ref.startswith("refs/heads/")}
            for tree in trees:
                if tree.primary:
                    found.append((tree, None))
                    continue
                numbers = {int(n) for n in (*PATH_PR.findall(str(tree.path)), *BRANCH_PR.findall(tree.branch))}
                if task := direct.get(tree.path.resolve()):
                    number = split(task["pr_key"])[1]
                    if task.get("pr_manually_linked") or task.get("pr_relinked_at"):
                        numbers = {number}  # Manual links override old directory or branch names.
                    else:
                        numbers.add(number)
                if mirror and re.fullmatch(r"agent-manager/[1-9][0-9]*", tree.branch):
                    number = int(tree.branch.split("/")[1])
                    if tree.path == workspace.checkout(canonical(ANDROID, number)):
                        numbers.add(number)
                if len(numbers) > 1:
                    found.append((replace(tree, note="Conflicting PR numbers"), None))
                    continue
                selector = next(iter(numbers), None) if numbers else aliases.get(tree.branch, tree.branch) or None
                if selector is not None:
                    selectors.add(selector)
                if type(selector) is int:
                    tree = replace(tree, key=canonical(ANDROID, selector))
                found.append((tree, selector))

        def lookup(selector):
            if self.stop.is_set():
                return None, ""
            try:
                return self.pull(selector), ""
            except (Error, KeyError, TypeError, ValueError) as exc:
                return None, str(exc).splitlines()[0]

        with ThreadPoolExecutor(max_workers=6) as workers:
            queries = {selector: workers.submit(lookup, selector) for selector in selectors}
            rows = []
            for tree, selector in found:
                if selector is not None:
                    pr, note = queries[selector].result()
                    tree = replace(tree, pr=pr, key=pr["key"] if pr else tree.key, note=note)
                rows.append(tree)
        return sorted(rows, key=lambda tree: (tree.primary, str(tree.path)))

    @staticmethod
    def eligible(tree, now):
        when = merged_time(tree.pr)
        return not tree.primary and when is not None and now >= when + CLOSE_GRACE

    def checked(self, tree, *, identity=None):
        records = worktree_records(tree.root)
        current = next((record for record in records[1:] if record[0] == tree.record[0]), None)
        missing = False
        if identity is not None:
            try:
                info = tree.path.lstat()
            except FileNotFoundError:
                missing = True
                if current is None:
                    return False  # Both the directory and registration are already gone.
            else:
                if not stat.S_ISDIR(info.st_mode) or directory_identity(info) != identity:
                    raise Error("Worktree directory was replaced. Rescan and confirm removal again.")
        if current and any(field.startswith("locked") for field in current):
            raise Error("Worktree is locked")
        if missing and current:
            current = [field for field in current if not field.startswith("prunable")]
        if current != tree.record:
            raise Error("Worktree moved, changed branch or commit, or is already gone. Rescan first.")
        exists = managed_directory(tree.path)
        if missing and exists:
            raise Error("Worktree directory reappeared. Rescan and confirm removal again.")
        if not missing and (not exists or not (tree.path / ".git").is_file()):
            raise Error("Worktree directory is missing or is no longer a linked checkout")
        if not SHA.fullmatch(tree.head):
            raise Error("Worktree HEAD is invalid")
        if not missing and (processes := self.processes_in(tree.path)):
            raise WorktreeInUse(processes)
        return True

    @staticmethod
    def check_published(tree):
        if tree.head == tree.pr["head"]:
            return
        for ref in (tree.pr["head"], "refs/remotes/origin/" + tree.pr["target"]):
            try:
                git(tree.root, "merge-base", "--is-ancestor", tree.head, ref, timeout=10)
            except Error:
                continue
            return
        raise Error("Worktree HEAD is not confirmed published; F can remove it while keeping the commit")

    def inspect(self, tree):
        self.checked(tree)
        check_worktree_removable(tree.path, tree.record)
        self.check_published(tree)
        return disk_usage(tree.path)

    def wait_for_codex_exit(self, tree, pids):
        try:
            self.inbox.tmux.request_codex_exit(pids, self.stop)
        except Error as exc:
            if self.processes_in(tree.path):
                raise Error(f"{WORKTREE_IN_USE} {exc}") from exc
            return
        deadline = time.monotonic() + EXIT_TIMEOUT
        while self.processes_in(tree.path):
            if time.monotonic() >= deadline or self.stop.wait(0.25):
                raise Error(f"{WORKTREE_IN_USE} Asked Codex to exit, but the directory is still in use. "
                            "Press d to see what's holding it open.")

    def remove(self, tree, *, identity=None, quit_codex=False):
        force = identity is not None
        if tree.primary:
            raise Error("The primary checkout cannot be removed")
        if not force and not self.eligible(tree, time.time()):
            raise Error("Only linked worktrees for PRs merged at least 24 hours ago can be removed")
        lock = ("mirror-" if tree.mirror else "checkout-") + Path(tree.root).name
        with self.store.lock(lock) as lock_fd:
            if not force and (task := self.linked_tasks().get(tree.path.resolve())):
                if task["pr_key"] != tree.key:
                    raise Error("The worktree's PR changed. Rescan before removing it.")
                for key in linked_prs(task):
                    if key == tree.key:
                        continue
                    when = merged_time((self.store.one(key) or {}).get("pr"))
                    if when is None or time.time() < when + CLOSE_GRACE:
                        raise Error(f"Linked PR {key} has not been confirmed merged for 24 hours.")
            try:
                if not self.checked(tree, identity=identity):
                    return
            except WorktreeInUse as exc:
                if not (force and quit_codex):
                    raise
                self.wait_for_codex_exit(tree, exc.pids)
                if not self.checked(tree, identity=identity):
                    return
            if not force:
                self.check_published(tree)
            if not tree.branch and (force or tree.mirror):
                # A named branch already protects its tip. Preserve detached commits too.
                ref = "refs/heads/agent-manager/recovered/" + fingerprint([str(tree.path), tree.head])[:24]
                try:
                    existing = git(tree.root, "rev-parse", "--verify", ref).strip()
                except Error:
                    git(tree.root, "update-ref", ref, tree.head, "")
                else:
                    if existing != tree.head:
                        raise Error("A different commit already uses the recovery branch")
            if force:
                # Keep the repo locked if the service is restarted while Git is still deleting files.
                run(git_args(tree.root, "worktree", "remove", "--force", "--", str(tree.path)),
                    timeout=FORCE_TIMEOUT, pass_fds=(lock_fd,))
            else:
                git(tree.root, "worktree", "remove", "--", str(tree.path), timeout=120)

    def preview(self):
        now = time.time()
        result = []
        for tree in self.discover():
            if self.stop.is_set():
                break
            if tree.primary or merged_time(tree.pr) is None:
                continue
            try:
                if not self.eligible(tree, now):
                    raise Error("Within 24 hours of PR merge")
                result.append(replace(tree, size=self.inspect(tree)))
            except (Error, OSError, ValueError) as exc:
                result.append(replace(tree, note=str(exc)))
        return result

    def apply(self, worktrees):
        result = []
        for tree in worktrees:
            if self.stop.is_set():
                break
            if tree.size is not None:
                try:
                    self.remove(tree)
                    result.append(replace(tree, note="Removed"))
                except (Error, OSError) as exc:
                    result.append(replace(tree, size=None, note=str(exc)))
        self.store.set(REFRESH, True)
        return result

    def enqueue_removal(self, tree, info, *, quit_codex=False):
        if tree.primary or info is None or not stat.S_ISDIR(info.st_mode):
            raise Error("Select an existing linked worktree to queue removal")
        confirmation = dict(directory=directory_identity(info), quit_codex=quit_codex)
        with self.store.connect() as db:
            return bool(db.execute("""INSERT INTO worktree_removals(path, checkout, identity, state, queued_at)
                VALUES (?, ?, ?, 'queued', ?) ON CONFLICT(path) DO UPDATE SET checkout=excluded.checkout,
                identity=excluded.identity, state='queued', queued_at=excluded.queued_at, retry_at=0, error=NULL
                WHERE worktree_removals.state='blocked'""",
                                   (str(tree.path), json.dumps(asdict(tree)), json.dumps(confirmation),
                                    time.time())).rowcount)

    def removals(self):
        with self.store.connect() as db:
            return {row["path"]: dict(row, checkout=json.loads(row["checkout"]))
                    for row in db.execute("SELECT path, checkout, state, queued_at, error FROM worktree_removals")}

    def cancel_removal(self, path):
        with self.store.connect() as db:
            return bool(db.execute("DELETE FROM worktree_removals WHERE path=? AND state IN ('queued', 'blocked')",
                                   (str(path),)).rowcount)

    def process_removal(self):
        with self.store.connect() as db:
            job = db.execute("""SELECT * FROM worktree_removals WHERE state='queued' AND retry_at<=?
                ORDER BY queued_at, path LIMIT 1""", (time.time(),)).fetchone()
            if job is None:
                return False
            claimed = db.execute("""UPDATE worktree_removals SET state='removing', error=NULL
                WHERE path=? AND queued_at=? AND state='queued'""", (job["path"], job["queued_at"])).rowcount
        if not claimed:
            return True
        try:
            tree = Checkout(**json.loads(job["checkout"]))
            confirmation = json.loads(job["identity"])
            if isinstance(confirmation, list):
                confirmation = dict(directory=confirmation)  # Older requests did not authorize exiting Codex.
            identity = confirmation.get("directory") if isinstance(confirmation, dict) else None
            if not isinstance(identity, list) or len(identity) != 3:
                raise Error("Missing worktree confirmation. Press F twice to retry.")
            self.remove(tree, identity=identity, quit_codex=confirmation.get("quit_codex") is True)
        except Busy:
            with self.store.connect() as db:
                db.execute("UPDATE worktree_removals SET state='queued', retry_at=?, error=? WHERE path=?",
                           (time.time() + REMOVAL_RETRY, "Waiting for the Android checkout lock", job["path"]))
        except (Error, OSError, ValueError) as exc:
            with self.store.connect() as db:
                db.execute("UPDATE worktree_removals SET state='blocked', error=? WHERE path=?",
                           (str(exc), job["path"]))
            logging.warning("Worktree removal blocked for %s: %s", job["path"], exc)
        else:
            with self.store.connect() as db:
                db.execute("DELETE FROM worktree_removals WHERE path=?", (job["path"],))
            self.store.set(REFRESH, True)
            logging.info("Removed queued Android worktree: %s", job["path"])
        return True

    def removal_loop(self):
        recovering = True
        while not self.stop.is_set():
            try:
                if recovering:
                    # Engine.serve holds the service lock, so no other worker can own these requests.
                    with self.store.connect() as db:
                        db.execute("UPDATE worktree_removals SET state='queued', retry_at=0 WHERE state='removing'")
                    recovering = False
                if self.process_removal():
                    continue
            except sqlite3.Error as exc:
                logging.warning("Android worktree removal queue: %s", exc)
                recovering = True
            self.stop.wait(1)

    def refresh_sizes(self):
        snapshot = self.store.setting(SIZES, {})
        self.store.set(SIZES, dict(snapshot, progress=(0, 0), error=None))
        paths = sorted({tree.path for root, mirror in self.repositories()
                        for tree in self.checkouts(root, mirror)})
        previous = snapshot.get("rows", {})
        rows = {str(path): previous[str(path)] for path in paths if str(path) in previous}
        self.store.set(SIZES, dict(rows=rows, progress=(0, len(paths))))
        failed = 0
        for count, path in enumerate(paths, 1):
            if self.stop.is_set():
                return
            try:
                info = path.lstat()
                if not stat.S_ISDIR(info.st_mode):
                    raise Error("Expected a checkout directory")
                identity = directory_identity(info)
                size = disk_usage(path)
                if identity != directory_identity(path.lstat()):
                    raise Error("Checkout directory changed during measurement")
                rows[str(path)] = dict(identity=identity, bytes=size, at=time.time())
            except (Error, OSError, ValueError) as exc:
                rows.pop(str(path), None)
                failed += 1
                logging.warning("Measuring worktree %s: %s", path, exc)
            self.store.set(SIZES, dict(rows=rows, progress=(count, len(paths))))
        self.store.set(SIZES, dict(rows=rows, at=time.time(), failed=failed))

    def size_loop(self):
        snapshot = self.store.setting(SIZES, {})
        if snapshot.get("progress"):
            self.store.set(SIZES, dict(snapshot, progress=None, error="Size refresh interrupted"))
        while not self.stop.is_set():
            try:
                if self.store.setting(SIZE_REFRESH) and self.store.take(SIZE_REFRESH):
                    self.refresh_sizes()
            except (Error, OSError, sqlite3.Error) as exc:
                logging.warning("Android worktree size refresh: %s", exc)
                snapshot = self.store.setting(SIZES, {})
                self.store.set(SIZES, dict(snapshot, progress=None, error=str(exc)))
            self.stop.wait(2)

    def refresh(self):
        trees = self.discover()
        now, removed, kept = time.time(), 0, []
        if self.stop.is_set():
            return
        self.store.set(SNAPSHOT, dict(at=now, rows=[asdict(tree) for tree in trees], pruning=True))
        for tree in trees:
            if self.stop.is_set():
                return
            if self.eligible(tree, now):
                try:
                    self.remove(tree)
                except (Error, OSError) as exc:
                    tree = replace(tree, note=str(exc))
                else:
                    removed += 1
                    logging.info("Pruned Android worktree for %s: %s", tree.key, tree.path)
                    continue
            kept.append(tree)
        self.store.set(SNAPSHOT, dict(at=now, rows=[asdict(tree) for tree in kept], removed=removed))

    def loop(self):
        next_scan = 0
        while not self.stop.is_set():
            if time.monotonic() >= next_scan or self.store.setting(REFRESH):
                try:
                    self.store.take(REFRESH)
                    self.refresh()
                except (Error, OSError, sqlite3.Error) as exc:
                    logging.warning("Android worktree scan: %s", exc)
                    snapshot = self.store.setting(SNAPSHOT, {})
                    self.store.set(SNAPSHOT, dict(snapshot, error=str(exc)))
                next_scan = time.monotonic() + SCAN_INTERVAL
            self.stop.wait(2)
