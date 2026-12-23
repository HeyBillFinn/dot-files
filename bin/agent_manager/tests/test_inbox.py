import json
import shlex
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from agent_manager import cleanup
from agent_manager.android_worktrees import (AndroidWorktrees, Checkout, ProcessDirectory, REFRESH, SIZES,
                                             SNAPSHOT, directory_identity)
from agent_manager.codex import Codex
from agent_manager.engine import Engine
from agent_manager.inbox import ANDROID_SLOT, Inbox, QUICK_CAPACITY, QUICK_POOL
from agent_manager.inbox_store import Tasks, linked_prs
from agent_manager.local_checkout import ANDROID, MINT, LocalCheckout
from agent_manager.orbit import Orbit, session_url
from agent_manager.providers import CodeReview, Error, GitHub as GitHubProvider, pr_url
from agent_manager.store import CLOSE_GRACE, Store, slug
from agent_manager.tui import build_entries, match_entry, open_chat, pr_badge, table_values, ui, worktree_entries
from agent_manager.workspace import git, worktree_records

MINE = ANDROID + "#42"
REVIEW = MINT + "#43"
NEWER = ANDROID + "#44"
MINT_PR = MINT + "#45"
HEAD = "a" * 40


def pr(title, branch, repo, author="billfinn", **fields):
    return dict(state="open", title=title, branch=branch, head_repo=repo, head=HEAD, author=author, **fields)


def android_clone(home):
    remote, root = home / "android-remote", home / "android"
    remote.mkdir()
    git(remote, "init", "--initial-branch=master")
    git(remote, "-c", "user.email=agent@example.test", "-c", "user.name=Test",
        "commit", "--allow-empty", "-m", "initial")
    git(home, "clone", str(remote), str(root))
    origin = "https://git.corp.stripe.com/stripe-internal/android"
    git(root, "remote", "set-url", "origin", origin)
    git(root, "config", f"url.{remote}.insteadOf", origin)
    return remote, root


class GitHub:
    def __init__(self):
        self.requests = []
        self.metadata = {}

    def pr(self, key):
        self.requests.append(key)
        return self.metadata[key]


class NativeTmux:
    def __init__(self):
        self.panes, self.states = {}, {}
        self.started, self.submitted, self.attached, self.closed = [], [], [], []
        self.pr_links = {}
        self.delivery = True

    def name(self, key):
        slug(key)
        return key

    def sessions(self):
        return self.panes.copy()

    def pane_states(self):
        return self.states.copy()

    def has(self, key):
        return key in self.panes

    def start(self, key, cwd, command, *, pr=None):
        self.name(key)
        self.started.append((key, cwd, command, pr))
        self.panes[key] = False

    def set_pr(self, key, pr):
        if self.has(key):
            self.pr_links[key] = pr

    def blank_composer(self, key):
        return key if self.panes.get(key) is False else None

    def submit(self, pane, prompt, *, buffer):
        self.submitted.append((pane, prompt))
        if not self.delivery:
            raise Error("tmux disconnected before confirming delivery")

    def attach(self, key):
        self.attached.append(key)

    def close(self, key):
        self.closed.append(key)
        self.panes.pop(key, None)


class MintClient:
    def __init__(self):
        self.known = {}
        self.created = []
        self.queries = []
        self.ambiguous = False

    def boxes(self):
        return self.known

    def provision(self, name, branch, prompt=None):
        self.created.append((name, branch, prompt))
        if self.ambiguous:
            raise Error("Provisioning connection timed out")

    def worker(self, box, action, key, **options):
        self.queries.append((box["name"], action, key, options))
        return {"status": "Ready", "thread": str(uuid.uuid4())}


class InboxTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.store = Store(Path(root.name) / "inbox")
        self.tasks = Tasks(self.store)
        self.tmux = NativeTmux()
        self.mint = MintClient()
        self.gh = GitHub()
        self.stop = threading.Event()
        self.seeds = []
        codex = Codex("codex")
        codex.seed = self.seed
        self.engine = SimpleNamespace(store=self.store, codex=codex, tmux=self.tmux,
                                      gh=self.gh, stop=self.stop, user="billfinn")
        self.inbox = Inbox(self.engine, self.tasks, mint=self.mint)
        self.workspace = SimpleNamespace(has_checkout=lambda key: False)

    def seed(self, cwd, prompt, thread, save, stop, *, instructions):
        self.seeds.append((cwd, prompt, thread, instructions))
        thread = thread or str(uuid.uuid4())
        save(thread)

    def add_pr(self, queue, key, value, **entry):
        discovered = {r["key"]: r["title"] if queue == "mine" else r["assigned"]
                      for r in self.store.rows(queue)}
        self.store.discover(queue, {**discovered, key: value["title"] if queue == "mine" else
                                    {"title": value["title"], **entry}})
        self.store.update(key, pr=value)
        self.store.write_context(key, dict(pr={**value, "body": "Regression fix"},
                                           diff="test diff", diff_truncated=False, unavailable={}))
        self.gh.metadata[key] = value

    def build(self, mode="sessions"):
        return build_entries(self.store, self.tasks, self.tmux, self.workspace, mode)

    def scanner(self, mine):
        self.gh.mine = lambda _user: mine
        self.gh.diff = lambda _key: "test diff"
        self.gh.discussion = lambda _key: []
        ci = SimpleNamespace(checks=lambda *_: {}, failures=lambda *_: {})
        return Engine(self.store, self.gh, ci, self.inbox.codex, self.tmux, "billfinn", tasks=self.tasks)

    def test_discovery_warms_reviews_and_keeps_previously_cached_drafts_on_demand(self):
        self.add_pr("mine", MINE, pr("My Android draft", "bill/branch", ANDROID, draft=True))
        self.add_pr("assigned", REVIEW, pr("Review me", "reviewer/branch", MINT, "reviewer"), assigned_at=55)
        self.add_pr("assigned", NEWER, pr("Newest", "reviewer/newer", ANDROID, "reviewer"), assigned_at=66)
        self.inbox.discover()
        self.inbox.discover()
        reviews = self.tasks.rows()
        self.assertEqual([task["pr_key"] for task in reviews], [NEWER, REVIEW])
        self.assertFalse(self.gh.requests)
        self.assertFalse(self.build("mine"))  # A PR alone isn't a session.
        chat = self.tasks.create("quick", prompt="Discussion")
        self.tasks.patch(chat, pr_key=MINE)
        row, = self.build("mine")
        self.assertEqual(table_values(row, "mine", datetime.now(timezone.utc))[2], "📝 android#42")
        self.assertTrue(match_entry(row, "42 android @billfinn"))
        self.assertEqual([entry.key for entry in self.build("assigned")], [NEWER, REVIEW])
        for review in reviews:
            self.inbox.work(review["key"])
            ready = self.tasks.get(review["key"])
            self.assertEqual(ready["status"], "Ready")
            self.assertIsNone(ready.get("repo"))
            self.assertIn("Why merge?", self.seeds[-1][1])
            pane, cwd, command, linked_pr = self.tmux.started[-1]
            self.assertEqual(linked_pr, review["pr_key"])
            self.assertEqual(cwd.parent, self.store.home / "reviews")
            argv = shlex.split(command[0])[1:]
            self.assertEqual(argv[1:3], ["resume", ready["thread"]])
            self.assertIn("checkout-free", " ".join(argv))
            self.assertIn('approvals_reviewer="auto_review"', argv)
            with patch("agent_manager.tui.terminal"):
                chat = next(entry.chat for entry in self.build() if entry.key == linked_pr)
                self.assertTrue(open_chat(None, chat, self.tasks, self.inbox, self.engine, None))
            self.assertEqual(self.tmux.attached[-1], pane)
        self.assertFalse(self.mint.queries)

    def test_each_chat_has_its_own_row_waiting_state_and_archive(self):
        self.add_pr("mine", MINE, pr("My Android", "bill/branch", ANDROID))
        self.add_pr("mine", MINT_PR, pr("Mint", "bill/mint", MINT))
        android = self.tasks.create("android", prompt="Fix a test")
        self.tasks.patch(android, pr_key=MINE, branch="bill/branch", head_repo=ANDROID, status="Ready")
        other = self.tasks.create("review", title="Read it", pr=MINE)
        self.tasks.patch(other, phase="live", status="Ready")
        self.tmux.panes[other] = False
        self.tmux.states[other] = "waiting"
        self.inbox.discover()
        entries = self.build()
        self.assertEqual([entry.identity for entry in entries], [other, android])
        self.assertEqual([entry.waiting for entry in entries], [True, False])
        self.assertTrue(all(entry.key == MINE for entry in entries))
        self.tasks.archive(android)
        self.assertEqual(self.build("mine")[0].chat.key, other)
        self.tasks.archive(other)
        self.assertFalse(self.build())
        self.assertEqual({entry.identity for entry in self.build("archived")}, {android, other})
        self.tasks.archive(android, False)
        self.assertEqual(self.build("mine")[0].chat.key, android)

    def test_relink_merged_android_keeps_workspace_and_beats_stale_pr_cleanup(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.engine = self.scanner({})
        key = self.inbox.new_android("Keep working on this")
        self.inbox.work(key)
        thread = str(uuid.uuid4())
        original = self.tasks.patch(key, pr_key=MINE, thread=thread)
        cwd = Path(original["cwd"])
        git(cwd, "branch", "-m", "bill/pr-42-original")
        notes = cwd / "notes.txt"
        notes.write_text("ongoing work\n")
        merged = dict(pr("Old PR", "bill/pr-42-original", ANDROID), state="merged",
                      merged_at="2025-01-01T00:00:00Z")
        self.add_pr("mine", MINE, merged)
        self.add_pr("mine", NEWER, pr("Follow-up", "bill/follow-up", ANDROID))
        duplicate = self.tasks.create("edit", pr=NEWER, title="Automatically warmed", automatic=True)
        self.tasks.patch(duplicate, phase="live")
        self.tmux.panes[duplicate] = False
        self.tmux.states[duplicate] = "waiting"
        archived, = self.build("archived")
        self.assertEqual(archived.chat.key, key)

        scanner = AndroidWorktrees(self.inbox)
        tree = next(tree for tree in scanner.checkouts(root, False) if tree.path == cwd.resolve())
        old_snapshot = replace(tree, key=MINE, pr=merged)
        self.assertTrue(scanner.enqueue_removal(old_snapshot, cwd.stat()))
        with self.assertRaisesRegex(Error, "Clear the worktree removal request"):
            self.inbox.relink_pr(key, MINE, NEWER)
        self.assertTrue(scanner.cancel_removal(tree.path))

        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
              patch("agent_manager.tui.press", side_effect=[(ord(c), c) for c in "gapq"]),
              patch("agent_manager.tui.compose", return_value=pr_url(NEWER))):
            ui(self.store, self.workspace, self.tmux, self.inbox.engine, None, tasks=self.tasks, inbox=self.inbox)
        self.stop.clear()
        self.assertFalse(self.build("archived"))
        sessions = self.build()
        self.assertEqual({entry.identity for entry in sessions}, {key, duplicate})
        session = next(entry for entry in sessions if entry.identity == key)
        self.assertEqual(list(session.prs), [NEWER, MINE])
        self.assertEqual((session.chat.data["thread"], session.chat.data["cwd"]), (thread, str(cwd)))
        self.assertEqual(git(cwd, "branch", "--show-current").strip(), "bill/pr-42-original")
        self.assertEqual(notes.read_text(), "ongoing work\n")
        self.assertEqual(self.tmux.pr_links[key], NEWER)
        self.assertFalse(self.tmux.closed)
        self.assertEqual(len(self.tmux.started), 1)

        with self.assertRaisesRegex(Error, "worktree's PR changed"):
            scanner.remove(old_snapshot)
        self.inbox.change_links(session.chat.data, [NEWER, MINE], "primary", MINE)
        with self.assertRaisesRegex(Error, "not been confirmed merged"):
            scanner.remove(old_snapshot)
        self.assertEqual(notes.read_text(), "ongoing work\n")
        self.inbox.change_links(session.chat.data, [MINE, NEWER], "primary", NEWER)
        with patch.object(scanner, "pull", return_value=dict(self.gh.metadata[NEWER], key=NEWER)) as lookup:
            checkout = next(tree for tree in scanner.discover() if tree.path == cwd.resolve())
        lookup.assert_called_once_with(44)
        self.assertEqual(checkout.key, NEWER)

    def test_manual_android_attachment_overrides_branch_pr_without_moving_worktree(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.engine = self.scanner({})
        key = self.inbox.new_android("Continue in this worktree")
        self.inbox.work(key)
        original = self.tasks.patch(key, thread=str(uuid.uuid4()))
        cwd = Path(original["cwd"])
        original_branch = "bill/pr-42-original"
        git(cwd, "branch", "-m", original_branch)
        notes = cwd / "notes.txt"
        notes.write_text("ongoing work\n")
        self.gh.metadata[NEWER] = pr("New Android PR", "bill/different-branch", ANDROID)
        with self.assertRaisesRegex(Error, "Choose a PR in stripe-internal/android"):
            self.inbox.relink_pr(key, None, MINT_PR)

        scanner = AndroidWorktrees(self.inbox)
        tree = next(tree for tree in scanner.checkouts(root, False) if tree.path == cwd.resolve())
        self.assertTrue(scanner.enqueue_removal(tree, cwd.stat()))
        with self.assertRaisesRegex(Error, "Clear the worktree removal request"):
            self.inbox.relink_pr(key, None, NEWER)
        self.assertIsNone(self.tasks.get(key)["pr_key"])
        self.assertTrue(scanner.cancel_removal(tree.path))
        self.store.take(REFRESH)

        self.inbox.relink_pr(key, None, NEWER)
        attached = self.tasks.get(key)
        self.assertEqual((attached["pr_key"], attached["thread"], attached["cwd"]),
                         (NEWER, original["thread"], str(cwd)))
        self.assertEqual(git(cwd, "branch", "--show-current").strip(), original_branch)
        self.assertEqual(notes.read_text(), "ongoing work\n")
        self.assertEqual(self.tmux.pr_links[key], NEWER)
        self.assertTrue(self.store.setting(REFRESH))
        with patch.object(scanner, "pull", return_value=dict(self.gh.metadata[NEWER], key=NEWER)) as lookup:
            checkout = next(tree for tree in scanner.discover() if tree.path == cwd.resolve())
        lookup.assert_called_once_with(44)
        self.assertEqual(checkout.key, NEWER)

    def test_first_android_pr_refresh_links_renamed_branch_before_listed(self):
        home = self.store.home.parent
        android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        key = self.inbox.new_android("Fix the test")
        self.inbox.work(key)
        original = self.tasks.get(key)
        branch = "bill/renamed"
        git(original["cwd"], "branch", "-m", branch)
        self.store.discover("mine", {MINE: "Existing chat's PR"})
        self.assertEqual([row.key for row in self.build()], [key])

        self.gh.metadata[MINE] = pr("Existing chat's PR", branch, ANDROID, base=HEAD, body="")
        self.assertTrue(self.scanner({MINE: "Existing chat's PR"}).scan("mine"))

        for view in ("sessions", "mine"):
            row, = self.build(view)
            self.assertEqual((row.key, row.chat.key), (MINE, key))
            self.assertEqual(row.chat.data["cwd"], original["cwd"])
        self.assertEqual(self.tasks.get(key)["branch"], original["branch"])
        self.assertEqual([task["key"] for task in self.tasks.rows()], [key])
        self.assertEqual(len(self.tmux.started), 1)

    def test_new_android_pr_warms_in_private_worktree_and_keeps_existing_checkout(self):
        home = self.store.home.parent
        remote, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        branch, title = "bill/topic", "Continue my Android draft"
        base = git(remote, "rev-parse", "HEAD").strip()
        git(remote, "switch", "-c", branch)
        (remote / "changes.txt").write_text("published\n")
        git(remote, "add", "changes.txt")
        git(remote, "-c", "user.email=agent@example.test", "-c", "user.name=Test", "commit", "-m", title)
        published = git(remote, "rev-parse", "HEAD").strip()
        git(remote, "update-ref", "refs/pull/42/head", published)
        git(root, "fetch", "origin", branch)
        git(root, "switch", "-c", branch, "FETCH_HEAD")
        (root / "changes.txt").write_text("uncommitted\n")
        self.gh.metadata[MINE] = pr(title, branch, ANDROID, base=base, body="Fix the regression", draft=True) | {
            "head": published}
        engine = self.inbox.engine = self.scanner({MINE: title})

        self.assertTrue(engine.scan("mine"))
        queued, = self.tasks.rows()
        self.assertEqual((queued["kind"], queued["pr_key"], queued["status"]), ("edit", MINE, "Queued"))
        self.inbox.work(queued["key"])

        row, = self.build("mine")
        chat = row.chat
        self.assertTrue(chat.writable)
        self.assertEqual(chat.state, "Ready")
        pane, cwd, command, linked_pr = self.tmux.started[0]
        self.assertEqual((pane, linked_pr, cwd), (chat.key, MINE, Path(chat.data["cwd"])))
        self.assertNotEqual(git(cwd, "branch", "--show-current").strip(), branch)
        self.assertEqual(git(cwd, "rev-parse", "HEAD").strip(), published)
        self.assertEqual((cwd / "changes.txt").read_text(), "published\n")
        self.assertEqual(git(root, "branch", "--show-current").strip(), branch)
        self.assertEqual(git(root, "rev-parse", "HEAD").strip(), published)
        self.assertEqual((root / "changes.txt").read_text(), "uncommitted\n")
        argv = shlex.split(command[0])
        self.assertEqual(argv[2:4], ["resume", chat.data["thread"]])
        self.assertIn("workspace-write", argv)
        self.assertIn(f"The published PR source is branch '{branch}'", " ".join(argv))
        self.assertIn("Fix the regression", self.seeds[0][1])
        with patch("agent_manager.tui.terminal"):
            self.assertTrue(open_chat(None, chat, self.tasks, self.inbox, engine, None))
        self.assertEqual(self.tmux.attached, [pane])

        self.assertTrue(engine.scan("mine"))
        self.tasks.archive(chat.key)
        self.tasks.patch(chat.key, archived_at=time.time() - CLOSE_GRACE - 1)
        self.inbox.retire(self.tasks.get(chat.key))
        self.assertFalse(cwd.exists())
        self.assertEqual((root / "changes.txt").read_text(), "uncommitted\n")
        self.assertTrue(engine.scan("mine"))
        self.assertEqual([task["key"] for task in self.tasks.rows()], [chat.key])
        archived, = self.build("archived")
        self.assertEqual(archived.chat.key, chat.key)

    def test_android_link_matches_upstream_repo_and_skips_archived_or_ambiguous_chats(self):
        home = self.store.home.parent
        android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        first = self.inbox.new_android("One")
        second = self.inbox.new_android("Two")
        for key in (first, second):
            self.inbox.work(key)
        one = self.tasks.get(first)
        fork, published = "billfinn/android", "bill/published"
        git(one["cwd"], "remote", "add", "fork", f"git.corp.stripe.com:{fork}.git")
        git(one["cwd"], "update-ref", "refs/remotes/fork/" + published, "HEAD")
        for key in (first, second):
            git(self.tasks.get(key)["cwd"], "branch", "--set-upstream-to=fork/" + published)

        self.tasks.link_android_pr(MINE, pr("Wrong repo", published, ANDROID))
        self.assertIsNone(self.tasks.get(first)["pr_key"])
        self.tasks.link_android_pr(MINE, pr("Ambiguous source", published, fork))
        self.assertTrue(all(row["pr_key"] is None for row in self.tasks.rows()))
        self.tasks.archive(second)
        self.tasks.link_android_pr(MINE, pr("Clear match", published, fork))
        self.assertEqual(self.tasks.get(first)["pr_key"], MINE)
        self.assertIsNone(self.tasks.get(second)["pr_key"])

    def fill_pool(self):
        for _ in range(QUICK_CAPACITY + 1):
            self.inbox.fill_quick_pool()

    def test_s_adds_authenticated_user_and_requests_an_assignment_scan(self):
        link = "https://git.corp.stripe.com/stripe-internal/android/pull/42/files#diff-example"
        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
              patch("agent_manager.tui.press", side_effect=[(ord("s"), "s"), (ord("q"), "q")]),
              patch("agent_manager.tui.compose", return_value=link),
              patch("agent_manager.tui.GitHub", return_value=GitHubProvider("gh")),
              patch("agent_manager.providers.run", return_value="") as run):
            ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        run.assert_called_once_with(["gh", "pr", "edit", link.split("/files")[0], "--add-assignee", "@me"], timeout=30)
        self.assertTrue(self.store.setting("scan:assigned"))

    def test_n_attaches_to_warm_codex_without_composing_a_prompt(self):
        self.fill_pool()
        slot = self.store.setting(QUICK_POOL)[0]
        key = slot["pane_key"]
        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
              patch("agent_manager.tui.terminal"),
              patch("agent_manager.tui.press", side_effect=[(ord("n"), "n"), (ord("q"), "q")]),
              patch("agent_manager.tui.compose") as compose):
            ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        compose.assert_not_called()
        self.assertEqual(self.tmux.attached, [key])
        self.assertEqual(len(self.tmux.started), QUICK_CAPACITY)
        self.assertFalse(self.tmux.submitted)
        self.assertNotIn(slot, self.store.setting(QUICK_POOL))
        entry, = self.build()
        self.assertEqual(entry.chat.key, key)
        self.assertEqual(entry.chat.data["cwd"], slot["cwd"])

        thread = str(uuid.uuid4())
        codex_home = self.store.home / "codex"
        codex_home.mkdir()
        with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as db, db:
            db.execute("""CREATE TABLE threads (id TEXT, cwd TEXT, source TEXT, created_at REAL,
                          rollout_path TEXT, title TEXT, first_user_message TEXT)""")
            db.execute("INSERT INTO threads VALUES (?, ?, 'cli', ?, NULL, ?, ?)",
                       (thread, str(Path(slot["cwd"]).resolve()), slot["started_at"],
                        "Explain the checkout process\nUse a short example", "Explain checkouts"))
        with patch.dict("os.environ", {"CODEX_HOME": str(codex_home)}):
            self.inbox.discover()
            entry, = self.build()
        self.assertEqual(entry.title, "Explain the checkout process")
        self.assertEqual(entry.chat.data["thread"], thread)

    def test_new_quick_starts_an_attachable_pane_when_pool_is_empty(self):
        key = self.inbox.new_quick()
        self.assertTrue(self.tmux.has(key))
        self.assertEqual(self.tasks.get(key)["phase"], "live")
        self.assertFalse(self.inbox.quick_slots())
        self.assertFalse(self.tmux.submitted)

    def test_new_quick_claims_a_ready_pane_while_refill_is_checking_it(self):
        self.fill_pool()
        key = self.store.setting(QUICK_POOL)[0]["pane_key"]
        probing, release = threading.Event(), threading.Event()
        blank = self.tmux.blank_composer

        def slow_probe(pane):
            probing.set()
            if not release.wait(5):
                raise RuntimeError("The Quick launch did not release the refill test")
            return blank(pane)

        with (patch.object(self.tmux, "blank_composer", side_effect=slow_probe),
              ThreadPoolExecutor(max_workers=2) as workers):
            refill = workers.submit(self.inbox.fill_quick_pool)
            try:
                self.assertTrue(probing.wait(2))
                self.assertEqual(workers.submit(self.inbox.new_quick).result(timeout=2), key)
                self.assertEqual(len(self.tmux.started), QUICK_CAPACITY)
            finally:
                release.set()
            refill.result()
        self.assertEqual(len(self.store.setting(QUICK_POOL)), QUICK_CAPACITY)
        self.assertNotIn(key, {slot["pane_key"] for slot in self.store.setting(QUICK_POOL)})

    def test_navigation_refreshes_sessions_after_input_goes_idle(self):
        self.inbox.new_quick()
        self.inbox.new_quick()
        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        keys = [(ord("j"), "j"), (ord("k"), "k"), (None, None), (ord("q"), "q")]
        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
              patch("agent_manager.tui.press", side_effect=keys),
              patch("agent_manager.tui.build_entries", wraps=build_entries) as refresh):
            ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        self.assertEqual(refresh.call_count, 2)

    def test_star_toggles_pin_above_waiting_and_keeps_selection(self):
        key = self.tasks.create("quick", prompt="Older chat")
        waiting = self.tasks.create("quick", prompt="Needs attention")
        self.tasks.patch(waiting, status="Waiting")
        win = Mock()
        win.getmaxyx.return_value = (24, 80)
        screen = {}
        win.erase.side_effect = screen.clear
        win.addstr.side_effect = lambda y, _x, text, style: screen.update({y: (text, style)})

        def keys():
            self.assertIn("Needs attention", screen[3][0])
            yield "j"
            yield "*"
            self.assertIn("* Older chat", screen[3][0])
            self.assertTrue(screen[3][1])
            self.assertIn("* unpin", screen[22][0])
            self.assertIn("x/c archive", screen[22][0])
            self.assertIn(key, Store(self.store.home).session_pins())
            self.assertEqual(self.build("quick")[0].key, key)
            yield "*"
            self.assertIn("Needs attention", screen[3][0])
            self.assertIn("Older chat", screen[4][0])
            self.assertNotIn("* Older chat", screen[4][0])
            self.assertTrue(screen[4][1])
            yield "q"

        win.get_wch.side_effect = keys()
        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win))):
            ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        self.assertFalse(self.store.session_pins())

    def test_newest_pin_leads_even_when_sessions_share_a_pr(self):
        self.add_pr("assigned", REVIEW, pr("Older", "reviewer/older", MINT, "reviewer"), assigned_at=55)
        self.add_pr("assigned", NEWER, pr("Newer", "reviewer/newer", ANDROID, "reviewer"), assigned_at=66)
        review = self.tasks.create("review", pr=REVIEW, title="Review chat")
        newer = self.tasks.create("review", pr=NEWER, title="Newer chat")
        quick = self.tasks.create("quick", prompt="Linked chat")
        self.tasks.patch(review, pr_relinked_at=100)
        with patch("agent_manager.store.time.time", side_effect=[1, 2]):
            self.store.set_session_pinned(newer, True)
            self.store.set_session_pinned(quick, True)
        self.tasks.patch(quick, pr_key=REVIEW)
        first, second, third = self.build("assigned")
        self.assertEqual([first.identity, second.identity, third.identity], [quick, newer, review])
        self.assertEqual(table_values(first, "assigned", datetime.now(timezone.utc))[-1], "* Linked chat")
        self.store.set_session_pinned(quick, False)
        first, *others = self.build("assigned")
        self.assertEqual(first.identity, newer)
        self.assertTrue(all(not row.pinned_at for row in others))

    def test_archive_moves_row_while_database_writer_and_pane_poll_are_blocked(self):
        self.tasks.create("quick", prompt="Keep this chat")
        key = self.tasks.create("android", prompt="Archive this workspace")
        polling, release = threading.Event(), threading.Event()
        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        screen = {}
        win.erase.side_effect = screen.clear
        win.addstr.side_effect = lambda y, _x, text, _style: screen.update({y: text})

        def slow_panes():
            polling.set()
            if not release.wait(5):
                raise AssertionError("The TUI waited for the pane poll")
            return {}

        def keys():
            self.assertTrue(polling.wait(2))
            yield ord("x"), "x"
            self.assertIsNone(self.tasks.get(key).get("archived_at"))
            self.assertNotIn("Archive this workspace", "\n".join(screen.values()))
            self.assertIn("Keep this chat", "\n".join(screen.values()))
            yield ord("g"), "g"
            yield ord("a"), "a"
            self.assertIn("Archive this workspace", "\n".join(screen.values()))
            self.assertIsNone(self.tasks.get(key).get("archived_at"))
            yield ord("q"), "q"

        with self.store.connect() as writer:
            writer.execute("BEGIN IMMEDIATE")

            def run_ui(loop):
                try:
                    loop(win)
                finally:
                    writer.rollback()
                    release.set()

            with (patch.object(self.tmux, "sessions", side_effect=slow_panes),
                  patch("agent_manager.tui.curses.curs_set"),
                  patch("agent_manager.tui.curses.set_escdelay"),
                  patch("agent_manager.tui.curses.wrapper", side_effect=run_ui),
                  patch("agent_manager.tui.press", side_effect=keys())):
                ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        self.assertIsNotNone(self.tasks.get(key).get("archived_at"))
        self.assertFalse(self.tmux.closed)

    def test_authored_scan_links_quick_chat_from_history_before_warming_an_edit(self):
        merely_mentioned = self.inbox.new_quick()
        created = self.inbox.new_quick()
        other_created = self.inbox.new_quick()
        link, other_link = pr_url(MINE), pr_url(NEWER)
        codex_home = self.store.home / "codex"
        codex_home.mkdir()

        def record(kind, **payload):
            return json.dumps({"type": kind, "payload": payload}) + "\n"

        histories = {
            merely_mentioned: [
                record("response_item", type="message", role="user",
                       content=[{"type": "input_text", "text": f"Look at {link}"}]),
                record("event_msg", type="task_complete", last_agent_message=f"I looked at {link}."),
                record("event_msg", type="item_completed", item={
                    "type": "CommandExecution", "command": ["gh", "pr", "create"],
                    "exit_code": 1, "aggregated_output": f"{other_link}\n",
                }),
            ],
            created: [
                record("event_msg", type="task_complete", last_agent_message=f"Opened [PR #42]({link})."),
            ],
            other_created: [
                record("event_msg", type="task_complete",
                       last_agent_message=f"Opened [Mint PR]({pr_url(MINT_PR)})."),
                record("event_msg", type="item_completed", item={
                    "type": "CommandExecution", "command": ["/bin/bash", "-lc", "gh pr create --draft"],
                    "exit_code": 0, "aggregated_output": f"Output:\n{other_link}\n",
                }),
                record("event_msg", type="task_complete",
                       last_agent_message=f"[Draft PR #44]({other_link}) adds the change."),
            ],
        }
        with closing(sqlite3.connect(codex_home / "state_5.sqlite")) as db, db:
            db.execute("""CREATE TABLE threads (id TEXT, cwd TEXT, source TEXT, created_at REAL,
                          rollout_path TEXT, title TEXT, first_user_message TEXT)""")
            for key, records in histories.items():
                row = self.tasks.get(key)
                thread, path = str(uuid.uuid4()), codex_home / (key + ".jsonl")
                path.write_text("".join(records))
                db.execute("INSERT INTO threads VALUES (?, ?, 'cli', ?, ?, 'Chat', 'Prompt')",
                           (thread, str(Path(row["cwd"]).resolve()), row["started_at"], path.name))
        at = datetime.fromtimestamp(time.time() + 2, timezone.utc).isoformat()
        before = datetime.fromtimestamp(time.time() - 60, timezone.utc).isoformat()
        self.add_pr("mine", MINT_PR, pr("An older PR", "bill/old", MINT, base=HEAD, body="", created_at=before))
        self.gh.metadata[MINE] = pr("One", "bill/one", ANDROID, base=HEAD, body="", created_at=at)
        self.gh.metadata[NEWER] = pr("Two", "bill/two", ANDROID, base=HEAD, body="", created_at=at)
        engine = self.scanner({MINE: "One", NEWER: "Two", MINT_PR: "An older PR"})
        before_context = {}

        def diff(key):
            before_context[key] = next((row.chat.key if row.chat else None
                                        for row in self.build("mine") if row.key == key), None)
            return "test diff"

        self.gh.diff = diff
        self.tmux.states[created] = "waiting"
        win = Mock()
        win.getmaxyx.return_value = (24, 120)

        def keys():
            # Select the originating Quick chat before the first activity sample.
            # Linking it changes its row key while another chat moves to the top.
            yield ord("j"), "j"
            self.assertTrue(engine.scan("mine"))
            self.tmux.states = {other_created: "waiting"}
            yield None, None
            yield ord("v"), "v"
            yield ord("q"), "q"

        with (patch.dict("os.environ", {"CODEX_HOME": str(codex_home)}),
              patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
              patch("agent_manager.tui.press", side_effect=keys()),
              patch("agent_manager.tui.open_url") as browser):
            ui(self.store, self.workspace, self.tmux, engine, None, tasks=self.tasks, inbox=self.inbox)
            browser.assert_called_once_with(link)
            self.assertTrue(engine.scan("mine"))
            self.inbox.discover()

        self.assertEqual({row["key"]: row["pr_key"] for row in self.tasks.rows()},
                         {merely_mentioned: None, created: MINE, other_created: NEWER})
        self.assertEqual(before_context, {MINE: created, NEWER: other_created})
        self.assertEqual(self.tmux.pr_links, {created: MINE, other_created: NEWER})
        self.assertEqual(len(self.tmux.started), 3)
        self.assertFalse(self.tmux.closed)
        self.assertFalse(self.seeds)
        self.assertEqual([row.chat.key for row in self.build("mine") if row.key == MINE], [created])
        self.assertEqual(self.tasks.create("edit", pr=MINE, title="One"), created)
        self.assertEqual(self.tasks.create("review", pr=MINE, title="One"), created)

    def test_new_authored_pr_waits_for_metadata_before_showing_a_row(self):
        engine = self.scanner({MINE: "My PR"})
        with patch.object(self.gh, "pr", side_effect=Error("Metadata unavailable")):
            engine.scan("mine")
        self.assertTrue(self.store.one(MINE)["scan_error"])
        self.assertFalse(self.build("mine"))

    def test_quick_pr_link_cannot_take_over_an_existing_session(self):
        quick = self.inbox.new_quick()
        other_quick = self.inbox.new_quick()
        self.add_pr("mine", MINE, pr("Older authored PR", "bill/older", ANDROID))
        self.store.update(MINE, thread=str(uuid.uuid4()))
        self.tasks.create("review", pr=REVIEW, title="Review")
        self.tasks.create("edit", pr=NEWER, title="Edit")
        self.assertTrue(self.tasks.link_pr(other_quick, MINT_PR))
        for key in (MINE, REVIEW, NEWER, MINT_PR):
            with self.subTest(pr=key):
                self.assertFalse(self.tasks.link_pr(quick, key))
        self.assertIsNone(self.tasks.get(quick)["pr_key"])

    def test_p_attaches_a_pr_and_keeps_the_quick_chat_selected(self):
        self.add_pr("mine", MINT_PR, pr("Mint PR", "bill/mint", MINT))
        edit = self.tasks.create("minion", prompt="Mint discussion")
        self.tasks.patch(edit, pr_key=MINT_PR)
        key = self.inbox.new_quick()
        original = self.tasks.patch(key, title="Quick discussion", thread=str(uuid.uuid4()))
        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        screen = {}
        win.erase.side_effect = screen.clear
        win.addstr.side_effect = lambda y, _x, text, style: screen.update({y: (text, style)})
        committed, release = threading.Event(), threading.Event()
        set_pr = self.tmux.set_pr

        def slow_shortcut(pane, target):
            set_pr(pane, target)
            committed.set()
            if not release.wait(5):
                raise AssertionError("The inbox did not redraw while tmux was busy")

        def keys():
            self.assertIn("p attach PR", screen[23][0])
            yield ord("p"), "p"
            self.assertTrue(committed.wait(2))
            yield None, None
            self.assertTrue(any("Quick discussion" in text and "mint#45" in text and style for text, style in screen.values()))
            release.set()
            yield ord("v"), "v"
            yield ord("q"), "q"

        def run_ui(loop):
            try:
                loop(win)
            finally:
                release.set()

        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=run_ui),
              patch("agent_manager.tui.press", side_effect=keys()),
              patch("agent_manager.tui.compose", return_value=pr_url(MINT_PR)) as composer,
              patch("agent_manager.tui.open_url") as browser,
              patch.object(self.tmux, "set_pr", side_effect=slow_shortcut)):
            ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        composer.assert_called_once_with(win, "PR link", submit="attach PR")
        browser.assert_called_once_with(pr_url(MINT_PR))
        self.assertEqual(self.tmux.pr_links, {key: MINT_PR})
        self.assertEqual(len(self.tmux.started), 1)
        attached = self.tasks.get(key)
        self.assertEqual((attached["pr_key"], attached["thread"], attached["cwd"]),
                         (MINT_PR, original["thread"], original["cwd"]))
        self.assertIn(pr_url(MINT_PR), self.inbox.scope(attached))
        self.assertEqual({entry.identity for entry in self.build("mine")}, {edit, key})

    def test_manual_quick_attachment_adds_an_unseen_pr_without_replacing_its_review(self):
        key = self.tasks.create("quick", prompt="Discuss this change")
        target = pr("Review subject", "reviewer/change", MINT, "reviewer")
        self.gh.metadata[REVIEW] = dict(target, state="closed")
        with self.assertRaisesRegex(Error, "Choose an open PR"):
            self.inbox.relink_pr(key, None, REVIEW)
        self.assertIsNone(self.tasks.get(key)["pr_key"])

        self.gh.metadata[REVIEW] = target
        self.inbox.relink_pr(key, None, REVIEW)
        with self.assertRaisesRegex(Error, "PR link changed"):
            self.inbox.relink_pr(key, None, MINT_PR)
        quick, = self.build("quick")
        self.assertEqual((quick.key, quick.pr["title"], quick.chat.key), (REVIEW, target["title"], key))

        self.add_pr("assigned", REVIEW, target, assigned_at=55)
        self.inbox.discover()
        self.assertEqual({row.chat.kind for row in self.build("assigned")}, {"quick", "review"})

    def test_quick_claims_warm_pane_and_resumes_exact_thread_after_exit(self):
        self.fill_pool()
        slots = self.store.setting(QUICK_POOL)
        self.assertEqual(len(slots), QUICK_CAPACITY)
        self.assertEqual(self.store.setting("quick:ready"), QUICK_CAPACITY)
        self.assertFalse(self.tasks.rows())
        prompt = "Explain idempotence\nUse an example"
        key = self.tasks.create("quick", prompt=prompt)
        ident, at = str(uuid.uuid4()), time.time()
        self.inbox.work(key)
        row = self.tasks.get(key)
        pane = row["pane_key"]
        self.assertEqual(pane, slots[0]["pane_key"])
        self.assertEqual(len(self.tmux.started), QUICK_CAPACITY)
        self.assertEqual(self.tmux.submitted, [(pane, prompt)])
        self.assertIsNone(row["prompt"])
        self.inbox.fill_quick_pool()
        self.assertEqual(len(self.store.setting(QUICK_POOL)), QUICK_CAPACITY)
        self.assertNotIn(pane, {slot["pane_key"] for slot in self.store.setting(QUICK_POOL)})
        with patch("agent_manager.inbox.native_thread", return_value=ident) as find_thread:
            self.inbox.discover()
        find_thread.assert_called_once_with(row["cwd"], row["started_at"])
        self.inbox.recover()
        self.tmux.states[pane] = "waiting"
        with (patch("agent_manager.tui.session_times", return_value=({ident: at}, {}, set())),
              patch("agent_manager.tui.terminal")):
            entry, = self.build()
            self.assertTrue(entry.waiting)
            self.assertEqual(entry.chat.at, at)
            self.assertTrue(open_chat(None, entry.chat, self.tasks, self.inbox, self.engine, None))
        self.assertEqual(self.tmux.attached, [pane])
        self.tmux.panes.pop(pane)
        entry, = self.build()
        self.assertEqual(entry.chat.state, "Saved")
        self.assertFalse(open_chat(None, entry.chat, self.tasks, self.inbox, self.engine, None))
        self.inbox.work(key)
        self.assertEqual(self.tmux.started[-1][0], pane)
        self.assertEqual(shlex.split(self.tmux.started[-1][2][0])[2:4], ["resume", ident])
        self.assertEqual(self.tmux.submitted, [(pane, prompt)])

    def test_ambiguous_initial_prompt_is_not_replayed(self):
        self.fill_pool()
        self.tmux.delivery = False
        key = self.tasks.create("quick", prompt="One prompt")
        self.inbox.work(key)
        row = self.tasks.get(key)
        self.assertEqual(row["phase"], "error")
        self.assertTrue(row["prompt_uncertain"])
        self.inbox.recover()
        self.tasks.request_open(key)
        self.inbox.work(key)
        self.assertEqual(self.tasks.get(key)["phase"], "live")
        self.assertEqual(self.tmux.submitted, [(row["pane_key"], "One prompt")])

    def test_quick_without_ready_pool_starts_native_codex_with_literal_prompt(self):
        prompt = "-explain \n`$HOME`"
        key = self.tasks.create("quick", prompt=prompt)
        self.inbox.work(key)
        pane, _, command, _ = self.tmux.started[0]
        self.assertEqual(pane, key)
        self.assertEqual(shlex.split(command[0])[-2:], ["--", prompt])
        self.assertFalse(self.tmux.submitted)

    def test_android_uses_warm_worktree_and_replenishes_without_reclaiming_it(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.fill_android_slot()
        slot = self.store.setting(ANDROID_SLOT)
        self.assertTrue(self.store.setting("android:ready"))
        self.assertFalse(self.tasks.rows())
        pane, cwd, command, _ = self.tmux.started[0]
        self.assertEqual(cwd, Path(slot["cwd"]))
        self.assertEqual(git(cwd, "branch", "--show-current").strip(), slot["branch"])
        self.assertEqual(command[command.index("-C") + 1], str(cwd))
        self.assertIn(f'projects."{cwd.resolve()}".trust_level="untrusted"', command)

        prompt = "Fix the Android test\n\n  Preserve indentation\n"
        key = self.inbox.new_android(prompt)
        self.assertEqual(key, pane)
        # A scanner restart may find the pool record left behind after claiming.
        self.store.set(ANDROID_SLOT, slot)
        self.inbox.work(key)
        row = self.tasks.get(key)
        self.assertEqual(row["phase"], "live")
        self.assertIsNone(row["prompt"])
        self.assertEqual(self.tmux.submitted, [(key, prompt)])
        self.assertEqual(len(self.tmux.started), 1)

        self.inbox.fill_android_slot()
        new_slot = self.store.setting(ANDROID_SLOT)
        self.assertNotEqual(new_slot["pane_key"], key)
        self.assertNotEqual(new_slot["branch"], row["branch"])
        self.assertTrue(cwd.exists())
        self.assertEqual(git(root, "branch", "--show-current").strip(), "master")

    def test_android_falls_back_when_slot_expired_and_replaces_stale_worktree(self):
        home = self.store.home.parent
        remote, _ = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.fill_android_slot()
        slot = self.store.setting(ANDROID_SLOT)
        git(remote, "-c", "user.email=agent@example.test", "-c", "user.name=Test",
            "commit", "--allow-empty", "-m", "advance default branch")
        head = git(remote, "rev-parse", "HEAD").strip()
        self.store.set(ANDROID_SLOT, dict(slot, checked_at=0))

        key = self.inbox.new_android("Do it now")
        self.assertNotEqual(key, slot["pane_key"])
        self.inbox.work(key)
        row = self.tasks.get(key)
        self.assertEqual(git(row["cwd"], "rev-parse", "HEAD").strip(), head)
        self.assertEqual(shlex.split(self.tmux.started[-1][2][0])[-2:], ["--", "Do it now"])
        self.assertFalse(self.tmux.submitted)

        def git_without_full_ref_walk(path, *args, **kwargs):
            if args[:2] == ("for-each-ref", "--contains"):
                raise Error("Checking all Android refs timed out")
            return git(path, *args, **kwargs)

        with patch("agent_manager.workspace.git", side_effect=git_without_full_ref_walk):
            self.inbox.fill_android_slot()
        self.assertFalse(Path(slot["cwd"]).exists())
        self.assertEqual(self.tmux.closed, [slot["pane_key"]])
        self.assertEqual(self.store.setting(ANDROID_SLOT)["base_head"], head)

    def test_android_refills_when_a_stale_spare_has_local_changes(self):
        home = self.store.home.parent
        remote, root = android_clone(home)
        (remote / "tracked.txt").write_text("from master")
        git(remote, "add", "tracked.txt")
        git(remote, "-c", "user.email=agent@example.test", "-c", "user.name=Test", "commit", "-m", "Add file")
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.fill_android_slot()
        stale = self.store.setting(ANDROID_SLOT)
        stale_cwd, stale_key = Path(stale["cwd"]), stale["pane_key"]
        (stale_cwd / "tracked.txt").unlink()
        self.tmux.panes.pop(stale_key)

        self.inbox.fill_android_slot()

        replacement = self.store.setting(ANDROID_SLOT)
        self.assertTrue(self.store.setting("android:ready"))
        self.assertNotEqual(replacement["pane_key"], stale_key)
        self.assertEqual((Path(replacement["cwd"]) / "tracked.txt").read_text(), "from master")
        self.assertEqual(replacement["base_head"], git(remote, "rev-parse", "HEAD").strip())
        self.assertEqual(git(root, "rev-parse", "refs/heads/" + stale["branch"]).strip(), stale["base_head"])
        self.assertEqual(git(stale_cwd, "status", "--porcelain").splitlines(), [" D tracked.txt"])
        archived, = self.build("archived")
        self.assertEqual(archived.key, stale_key)
        self.assertIn("local changes", archived.chat.data["cleanup_error"])
        self.assertEqual(self.inbox.new_android("Work on Android"), replacement["pane_key"])

    def test_saved_app_server_review_resumes_without_dropping_history(self):
        self.add_pr("assigned", REVIEW, pr("Review", "reviewer/branch", MINT, "reviewer"))
        key = self.tasks.create("review", title="Review", pr=REVIEW)
        cwd, thread = self.store.home / "reviews" / key, str(uuid.uuid4())
        self.tasks.patch(key, phase="live", status="Waiting", seeded=True, thread=thread, cwd=str(cwd), chat_at=50)
        self.inbox.recover()
        self.assertEqual(self.tasks.get(key)["phase"], "queued")
        self.inbox.work(key)
        row = self.tasks.get(key)
        self.assertEqual((row["cwd"], row["thread"], row["chat_at"]), (str(cwd), thread, 50))
        self.assertEqual(shlex.split(self.tmux.started[-1][2][0])[2:4], ["resume", thread])
        self.assertFalse(self.seeds)

    def test_collection_saves_thread_and_closes_only_claimed_pane(self):
        self.fill_pool()
        key = self.tasks.create("quick", prompt="One prompt")
        self.inbox.work(key)
        row = self.tasks.patch(key, archived_at=time.time() - CLOSE_GRACE - 1)
        ident = str(uuid.uuid4())
        with patch("agent_manager.inbox.native_thread", return_value=ident):
            self.inbox.retire(row)
        self.assertEqual(self.tmux.closed, [row["pane_key"]])
        self.assertIsNotNone(self.tasks.get(key)["collected_at"])
        self.assertFalse(Path(row["cwd"]).exists())
        self.tasks.archive(key, False)
        self.inbox.work(key)
        self.assertEqual(shlex.split(self.tmux.started[-1][2][0])[2:4], ["resume", ident])
        self.assertEqual(len(self.tmux.submitted), 1)

    def test_worktree_cleanup_previews_archive_age_and_space_and_rechecks_before_removal(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        now = time.time()
        old = now - CLOSE_GRACE - 3600

        def prepare(title, archived_at=None):
            key = self.tasks.create("android", prompt=title)
            row = self.tasks.patch(key, **self.inbox.checkout.prepare(self.tasks.get(key)), archived_at=archived_at)
            return key, Path(row["cwd"])

        clean, clean_path = prepare("Clean", old)
        changed, changed_path = prepare("Modified after preview", old)
        dirty, dirty_path = prepare("Dirty", old)
        recent, recent_path = prepare("Recent", now - 60)
        attached, attached_path = prepare("Attached", old)
        active, active_path = prepare("Active")
        self.tmux.panes[attached] = True
        (dirty_path / "keep.txt").write_text("unsaved")
        with (root / ".git" / "info" / "exclude").open("a") as excludes:
            excludes.write("\ncache.bin\n")
        (clean_path / "cache.bin").write_bytes(b"data" * 16_384)

        plan = cleanup.estimate(self.inbox, now=now)
        items = {tree.key: tree for tree in plan}
        self.assertEqual(set(items), {clean, changed, dirty, recent, attached})
        self.assertEqual(items[clean].archived_at, old)
        self.assertGreaterEqual(items[clean].size, 65_536)
        self.assertIn("local changes", items[dirty].note)
        self.assertIn("restore window", items[recent].note)
        self.assertIn("still attached", items[attached].note)
        self.assertTrue(all(tree.path.is_dir() for tree in plan))
        self.assertFalse(self.tmux.closed)

        (changed_path / "new.txt").write_text("keep this too")
        results = {tree.key: tree for tree in cleanup.collect(self.inbox, plan)}
        self.assertEqual(set(results), {clean, changed})
        self.assertEqual(results[clean].size, items[clean].size)
        self.assertIn("local changes", results[changed].note)
        self.assertFalse(clean_path.exists())
        self.assertEqual((changed_path / "new.txt").read_text(), "keep this too")
        self.assertTrue(all(path.is_dir() for path in (dirty_path, recent_path, attached_path, active_path)))
        self.assertIsNotNone(self.tasks.get(clean)["collected_at"])
        self.assertIsNone(self.tasks.get(active).get("collected_at"))

    def test_worktree_cleanup_can_collect_a_closed_older_pr_worktree(self):
        engine = self.scanner({})
        self.inbox.engine = engine
        self.add_pr("mine", MINE, pr("Older PR", "bill/branch", ANDROID))
        home = self.store.home.parent
        remote, _ = android_clone(home)
        mirror, path = engine.workspace.mirror(MINE), engine.workspace.checkout(MINE)
        mirror.parent.mkdir()
        path.parent.mkdir()
        git(home, "clone", "--mirror", str(remote), str(mirror))
        git(mirror, "worktree", "add", "-b", "agent-manager/42", str(path), "HEAD")
        self.store.close_session(MINE, now=time.time() - CLOSE_GRACE - 1)

        tree, = cleanup.estimate(self.inbox)
        self.assertTrue(tree.older)
        self.assertEqual(tree.path, path)
        self.assertIsNotNone(tree.size)
        self.assertTrue(path.exists())
        result, = cleanup.collect(self.inbox, [tree])
        self.assertEqual(result.note, "Removed")
        self.assertFalse(path.exists())
        self.assertIsNone(self.store.closure(MINE)["closed_at"])

    def test_android_worktrees_prune_independently_and_force_preserves_detached_commit(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.engine = self.scanner({})
        head = git(root, "rev-parse", "HEAD").strip()

        def worktree(name, branch):
            path = home / name
            git(root, "worktree", "add", *(["-b", branch] if branch else ["--detach"]), str(path), head)
            return path

        clean = worktree("android-pr-42", "bill/pr-42-merge-master")
        dirty = worktree("android-pr-43", None)
        open_pr = worktree("android-pr-44", "bill/topic")
        recent = worktree("not-numbered", "bill/recent")
        unlinked = worktree("unlinked checkout", "bill/unlinked")
        published_dirty = worktree("android-pr-46", "bill/published-dirty")
        git(dirty, "-c", "user.email=agent@example.test", "-c", "user.name=Test",
            "commit", "--allow-empty", "-m", "unpublished")
        unpublished = git(dirty, "rev-parse", "HEAD").strip()
        (dirty / "local.txt").write_text("discard only when forced")
        (open_pr / "local.txt").write_text("force can also remove an open PR's untracked files")
        (published_dirty / "keep.txt").write_text("has a published HEAD but local files")
        now = time.time()

        def github(path):
            if "head=stripe-internal%3Abill%2Funlinked" in path:
                return []
            number = 45 if "head=stripe-internal%3Abill%2Frecent" in path else int(path.rsplit("/", 1)[-1])
            merged = datetime.fromtimestamp(now - (60 if number == 45 else CLOSE_GRACE + 60), timezone.utc).isoformat()
            row = dict(number=number, title=f"PR {number}", state="open" if number == 44 else "closed",
                       merged_at=None if number == 44 else merged, updated_at=merged,
                       head=dict(sha=head, ref="bill/recent", repo={"full_name": ANDROID}), base=dict(ref="master"))
            return [row] if number == 45 else row

        client = SimpleNamespace(get=github)
        manager = AndroidWorktrees(self.inbox, client, processes=lambda: [])
        manager.refresh()
        self.assertFalse(clean.exists())
        self.assertEqual(git(root, "rev-parse", "refs/heads/bill/pr-42-merge-master").strip(), head)
        self.assertTrue(dirty.is_dir())
        self.assertTrue(open_pr.is_dir())
        self.assertTrue(recent.is_dir())
        self.assertTrue((published_dirty / "keep.txt").is_file())
        snapshot = self.store.setting(SNAPSHOT)
        self.assertEqual(snapshot["removed"], 1)
        trees = [Checkout(**data) for data in snapshot["rows"]]
        by_path = {tree.path.resolve(): tree for tree in trees}
        self.assertEqual(by_path[recent.resolve()].key, ANDROID + "#45")
        self.assertEqual(by_path[open_pr.resolve()].pr["state"], "open")
        self.assertIsNone(by_path[unlinked.resolve()].key)
        dirty_tree = by_path[dirty.resolve()]
        self.assertIn("not confirmed published", dirty_tree.note)
        self.assertTrue((dirty / "local.txt").is_file())
        manager.gh = Mock()
        manager.gh.get.side_effect = AssertionError("Force removal does not need GitHub")
        with self.assertRaisesRegex(Error, "existing linked worktree"):
            manager.enqueue_removal(by_path[root.resolve()], root.stat())
        manager.processes = lambda: [ProcessDirectory(123, "codex", dirty.resolve())]
        self.assertTrue(manager.enqueue_removal(dirty_tree, dirty.stat()))
        self.assertTrue(manager.process_removal())
        blocked = manager.removals()[str(dirty.resolve())]
        self.assertEqual(blocked["state"], "blocked")
        self.assertIn("using this worktree", blocked["error"])
        manager.processes = lambda: []
        self.assertTrue(manager.enqueue_removal(dirty_tree, dirty.stat()))
        self.assertTrue(manager.process_removal())
        self.assertFalse(dirty.exists())
        saved = git(root, "for-each-ref", "--format=%(objectname)", "refs/heads/agent-manager/recovered/")
        self.assertEqual(saved.strip(), unpublished)
        for path in (open_pr, recent, unlinked):
            tree = by_path[path.resolve()]
            with self.assertRaisesRegex(Error, "merged at least 24 hours ago"):
                manager.remove(tree)
            git_dir = Path(git(path, "rev-parse", "--absolute-git-dir").strip())
            self.assertTrue(git_dir.is_dir())
            self.assertTrue(manager.enqueue_removal(tree, path.stat()))
            self.assertTrue(manager.process_removal())
            self.assertFalse(path.exists())
            self.assertFalse(git_dir.exists())
            self.assertNotIn(tree.record, worktree_records(root))
            self.assertEqual(git(root, "rev-parse", "refs/heads/" + tree.branch).strip(), head)

    def test_removal_queue_survives_reopening_and_retries_busy_checkout(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        linked, canceled = home / "linked", home / "canceled"
        git(root, "worktree", "add", "-b", "test-force", str(linked))
        git(root, "worktree", "add", "--detach", str(canceled), "HEAD")
        manager = AndroidWorktrees(self.inbox, processes=lambda: [])
        by_path = {tree.path: tree for tree in manager.checkouts(root, False)}
        tree = by_path[linked.resolve()]
        self.assertTrue(manager.enqueue_removal(tree, linked.stat()))
        self.assertFalse(manager.enqueue_removal(tree, linked.stat()))
        self.assertTrue(manager.enqueue_removal(by_path[canceled.resolve()], canceled.stat()))
        background = AndroidWorktrees(SimpleNamespace(store=Store(self.store.home), stop=self.stop),
                                      processes=lambda: [])
        self.assertEqual(len(background.removals()), 2)
        self.assertTrue(background.cancel_removal(canceled.resolve()))
        with self.store.lock("checkout-" + root.name), patch("agent_manager.android_worktrees.REMOVAL_RETRY", 0):
            self.assertTrue(background.process_removal())
            self.assertTrue(linked.is_dir())
            job = background.removals()[str(tree.path)]
            self.assertEqual(job["state"], "queued")
            self.assertIn("checkout lock", job["error"])
        self.assertTrue(background.process_removal())
        self.assertFalse(background.removals())
        self.assertFalse(linked.exists())
        self.assertNotIn(tree.record, worktree_records(root))
        self.assertTrue(canceled.is_dir())

    def test_removal_queue_refuses_to_delete_a_replacement_directory(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        linked = home / "linked"
        git(root, "worktree", "add", "--detach", str(linked), "HEAD")
        manager = AndroidWorktrees(self.inbox, processes=lambda: [])
        tree, = (tree for tree in manager.checkouts(root, False) if not tree.primary)
        self.assertTrue(manager.enqueue_removal(tree, linked.stat(), quit_codex=True))
        linked.rename(home / "old-linked")
        linked.mkdir()
        (linked / ".git").write_bytes((home / "old-linked" / ".git").read_bytes())
        (linked / "new.txt").write_text("keep this replacement")
        self.assertTrue(manager.process_removal())
        self.assertEqual((linked / "new.txt").read_text(), "keep this replacement")
        job = manager.removals()[str(tree.path)]
        self.assertEqual(job["state"], "blocked")
        self.assertIn("directory was replaced", job["error"])

    def test_force_removal_waits_for_codex_to_release_the_worktree(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        linked = home / "linked"
        git(root, "worktree", "add", "-b", "test-force", str(linked))
        blockers = [ProcessDirectory(123, "codex", linked.resolve())]
        tmux = Mock()
        manager = AndroidWorktrees(SimpleNamespace(store=self.store, stop=self.stop, tmux=tmux),
                                   processes=lambda: blockers)
        tree, = (tree for tree in manager.checkouts(root, False) if not tree.primary)

        # A request already in the DB before this feature can't exit a pane.
        self.assertTrue(manager.enqueue_removal(tree, linked.stat()))
        with self.store.connect() as db:
            db.execute("UPDATE worktree_removals SET identity=?", (json.dumps(directory_identity(linked.stat())),))
        self.assertTrue(manager.process_removal())
        self.assertEqual(manager.removals()[str(tree.path)]["state"], "blocked")
        tmux.request_codex_exit.assert_not_called()

        self.assertTrue(manager.enqueue_removal(tree, linked.stat(), quit_codex=True))
        with patch("agent_manager.android_worktrees.EXIT_TIMEOUT", 0):
            self.assertTrue(manager.process_removal())
        tmux.request_codex_exit.assert_called_once_with({123}, self.stop)
        self.assertTrue(linked.is_dir())
        self.assertIn("still in use", manager.removals()[str(tree.path)]["error"])

        tmux.request_codex_exit.side_effect = lambda *_: blockers.clear()
        self.assertTrue(manager.enqueue_removal(tree, linked.stat(), quit_codex=True))
        self.assertTrue(manager.process_removal())
        self.assertFalse(manager.removals())
        self.assertFalse(linked.exists())
        tmux.close.assert_not_called()

    def test_worktree_sizes_survive_reopening_but_not_replacing_the_directory(self):
        home = self.store.home.parent
        _, root = android_clone(home)
        self.inbox.checkout = LocalCheckout(self.store, home)
        self.inbox.engine = self.scanner({})
        linked = home / "linked"
        git(root, "worktree", "add", "--detach", str(linked), "HEAD")
        (linked / "cache.bin").write_bytes(b"data" * 16_384)
        manager = AndroidWorktrees(self.inbox, Mock())
        manager.refresh_sizes()

        cache = Store(self.store.home).setting(SIZES)
        self.assertEqual(cache["failed"], 0)
        measured = cache["rows"][str(linked.resolve())]
        self.assertGreaterEqual(measured["bytes"], 65_536)
        self.assertGreater(measured["at"], 0)
        manager.gh.get.assert_not_called()
        inventory = dict(rows=[asdict(tree) for tree in manager.checkouts(root, False) if not tree.primary])
        entry, = worktree_entries(inventory, cache["rows"])
        self.assertEqual(entry.worktree_size, measured)

        linked.rename(home / "old-linked")
        linked.mkdir()
        entry, = worktree_entries(inventory, cache["rows"])
        self.assertIsNone(entry.worktree_size)

    def test_ambiguous_minion_submission_reconciles_without_resubmitting(self):
        self.mint.ambiguous = True
        key = self.tasks.create("minion", prompt="Fix Mint")
        self.tasks.patch(key, backend=None)  # A Minion created before Orbit support.
        self.inbox.work(key)
        self.assertEqual(self.tasks.get(key)["status"], "Unconfirmed")
        self.inbox.recover()
        self.inbox.work(key)
        name, branch, prompt = self.mint.created[0]
        self.assertEqual(len(self.mint.created), 1)
        self.assertTrue(branch.startswith("billfinn/"))
        self.assertEqual(prompt, "Fix Mint")
        self.mint.known[name] = dict(name=name, user="billfinn", env="qa", status="running")
        self.inbox.work(key)
        self.assertEqual(self.tasks.get(key)["status"], "Box ready")
        self.assertEqual(self.tasks.get(key)["url"],
                         f"https://devboxproxy.qa.corp.stripe.com/billfinn/devbox/{name}/repositories/mint")
        self.tasks.patch(key, archived_at=time.time() - CLOSE_GRACE - 1)
        self.inbox.retire(self.tasks.get(key))
        self.assertFalse(self.mint.queries)
        self.assertTrue(self.tasks.get(key)["collected_at"])

    def test_minion_opens_orbit_before_devbox_is_ready(self):
        key = self.tasks.create("minion", prompt="Fix Mint")
        ident = str(uuid.uuid4())
        with (patch.object(self.inbox.orbit, "command", return_value=["grpcurl"]),
              patch.object(self.inbox.orbit, "call", return_value=dict(sessionId=ident, branchName="bill/fix")) as call):
            self.inbox.work(key)
        method, request, _ = call.call_args.args
        self.assertEqual(method, "StartCodingSession")
        self.assertEqual(request["buildWorkspace"], "pay-server")
        self.assertEqual(request["prompt"], "Fix Mint")
        self.assertTrue(request["isPrivate"])
        self.assertIs(request["hasInitialImages"], False)
        self.assertFalse(self.mint.created)
        entry, = self.build()
        self.assertEqual(entry.chat.state, "Provisioning")
        self.assertEqual(entry.chat.data["branch"], "bill/fix")
        with patch("agent_manager.tui.open_url") as browser:
            self.assertTrue(open_chat(None, entry.chat, self.tasks, self.inbox, self.engine, None))
        browser.assert_called_once_with(session_url(ident))

    def test_p_attaches_mint_pr_to_existing_minion(self):
        key = self.tasks.create("minion", prompt="Fix Mint")
        ident = str(uuid.uuid4())
        url = session_url(ident)
        self.tasks.patch(key, orbit_id=ident, url=url, branch="bill/working-branch", phase="remote")
        self.gh.metadata[MINT_PR] = pr("Mint PR", "bill/pr-branch", MINT)
        with self.assertRaisesRegex(Error, "Choose a PR in stripe-internal/mint"):
            self.inbox.relink_pr(key, None, MINE)

        win = Mock()
        win.getmaxyx.return_value = (24, 120)
        with (patch("agent_manager.tui.curses.curs_set"),
              patch("agent_manager.tui.curses.set_escdelay"),
              patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
              patch("agent_manager.tui.press", side_effect=[(ord(c), c) for c in "pq"]),
              patch("agent_manager.tui.compose", return_value=pr_url(MINT_PR)) as composer):
            ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
        composer.assert_called_once_with(win, "PR link", submit="attach PR")
        self.assertEqual(self.gh.requests, [MINT_PR])
        entry, = self.build()
        self.assertEqual((entry.key, entry.chat.key, entry.chat.data["orbit_id"], entry.chat.data["branch"]),
                         (MINT_PR, key, ident, "bill/working-branch"))
        with patch("agent_manager.tui.open_url") as browser:
            self.assertTrue(open_chat(None, entry.chat, self.tasks, self.inbox, self.engine, None))
        browser.assert_called_once_with(url)

    def test_orbit_reconciles_lost_launch_response_without_resubmitting(self):
        key = self.tasks.create("minion", prompt="Fix Mint")
        ident = str(uuid.uuid4())
        session = dict(id=ident, sourceReference=f"agent-manager/{key}", status="SESSION_STATUS_NEEDS_INPUT",
                       main={"messages": [{"id": "assistant-message"}]}, modified="2026-08-01T10:10:00Z")
        responses = [Error("no reply"), {}, {"sessions": [session]}, {"session": session},
                     {"session": {**session, "modified": "2026-08-01T11:11:00Z"}}]
        with (patch.object(self.inbox.orbit, "command", return_value=["grpcurl"]),
              patch.object(self.inbox.orbit, "call", side_effect=responses) as call):
            self.inbox.work(key)
            self.assertEqual(self.tasks.get(key)["status"], "Unconfirmed")
            self.inbox.recover()
            self.inbox.work(key)
            self.assertEqual(self.tasks.get(key)["status"], "Unconfirmed")
            self.inbox.work(key)
            self.inbox.work(key)
        row = self.tasks.get(key)
        self.assertEqual([item.args[0] for item in call.call_args_list],
                         ["StartCodingSession", "Sessions", "Sessions", "GetSessionState", "GetSessionState"])
        self.assertEqual(row["url"], session_url(ident))
        self.assertEqual(row["status"], "Waiting")
        self.assertEqual(row["chat_at"], session["modified"])

    def test_authored_mint_uses_only_orbit_and_keeps_old_automatic_threads_dormant(self):
        self.gh.metadata[MINT_PR] = pr("Mint", "bill/mint", MINT, base=HEAD, body="")
        self.inbox.engine = self.scanner({MINT_PR: "Mint"})
        self.assertTrue(self.inbox.engine.scan("mine"))
        self.assertFalse(self.tasks.rows())
        self.assertFalse(self.build())
        self.assertIsNone(self.store.one(MINT_PR)["scan_error"])
        with self.assertRaisesRegex(Error, "Orbit"):
            self.tasks.create("edit", pr=MINT_PR, title="Mint")
        old = self.tasks.create("edit", pr=MINE, title="Old edit", automatic=True)
        self.tasks.patch(old, pr_key=MINT_PR, phase="remote", wake=True, thread="saved")
        self.inbox.work(old)
        self.assertEqual(self.tasks.get(old)["thread"], "saved")
        self.assertFalse(self.tasks.rows())
        self.assertFalse(self.tasks.has_pr_session(MINT_PR))
        minion = self.tasks.create("minion", prompt="Make the change")
        self.tasks.patch(minion, branch="bill/mint", head_repo=MINT, box_name="existing", status="Ready")
        self.inbox.discover()
        entry, = self.build("mine")
        self.assertEqual(entry.identity, minion)
        self.assertFalse(self.mint.created)
        self.assertFalse(self.mint.queries)

    def test_orbit_stack_picker_and_manual_unlink_survive_refresh(self):
        self.add_pr("mine", REVIEW, pr("First change", "bill/first", MINT))
        self.add_pr("mine", MINT_PR, pr("Second change", "bill/second", MINT))
        ident = str(uuid.uuid4())
        key = self.tasks.create("minion", prompt="One Orbit session")
        self.tasks.patch(key, orbit_id=ident, url=session_url(ident), phase="remote", pr_key=REVIEW)
        state = dict(status="SESSION_STATUS_IDLE", properties=[
            dict(pullRequest=dict(origin="git.corp.stripe.com", org="stripe-internal", repo="mint", number=n))
            for n in ["43", "45", "45"]])
        with patch.object(self.inbox.orbit, "state", return_value=state):
            self.inbox.work(key)
            entry, = self.build()
            self.assertEqual(list(entry.prs), [REVIEW, MINT_PR])
            self.assertTrue(match_entry(entry, "45 second"))
            self.assertIn("+1", table_values(entry, "sessions", datetime.now(timezone.utc))[2])
            win = Mock()
            win.getmaxyx.return_value = (24, 100)
            # Enter opens Orbit. Cancel the first v picker, then view the second PR.
            win.get_wch.side_effect = iter("\nv\x1bvj\noq")
            with (patch("agent_manager.tui.curses.curs_set"),
                  patch("agent_manager.tui.curses.set_escdelay"),
                  patch("agent_manager.tui.curses.wrapper", side_effect=lambda loop: loop(win)),
                  patch("agent_manager.tui.open_url") as browser):
                ui(self.store, self.workspace, self.tmux, self.engine, None, tasks=self.tasks, inbox=self.inbox)
            self.assertEqual([c.args[0] for c in browser.call_args_list],
                             [session_url(ident), pr_url(MINT_PR), session_url(ident)])
            self.stop.clear()
            self.store.update(REVIEW, pr=dict(self.gh.metadata[REVIEW], state="merged"))
            self.assertEqual(self.build()[0].identity, key)
            self.inbox.change_links(entry.chat.data, list(entry.prs), "remove", REVIEW)
            self.inbox.work(key)
            self.assertEqual(list(self.build()[0].prs), [MINT_PR])
            self.inbox.change_links(self.tasks.get(key), [MINT_PR], "remove", MINT_PR)
            self.inbox.work(key)
            self.inbox.discover()
            self.assertFalse(self.build()[0].prs)
            self.assertFalse(self.tmux.pr_links)

    def test_multiple_pr_links_cycle_primary_and_clear_tmux_without_changing_chat(self):
        key = self.inbox.new_quick()
        for target in (MINE, NEWER):
            self.gh.metadata[target] = pr("Authored", "bill/pr", ANDROID)
            self.inbox.relink_pr(key, self.tasks.get(key)["pr_key"], target)
        self.assertEqual(linked_prs(Tasks(self.store).get(key)), [MINE, NEWER])
        self.assertEqual(self.tmux.pr_links[key], MINE)
        self.assertEqual(len(self.build("mine")), 1)
        self.assertIn(pr_url(MINE), self.inbox.scope(self.tasks.get(key)))
        self.inbox.change_links(self.tasks.get(key), [MINE, NEWER], "primary", NEWER)
        self.assertEqual(self.tmux.pr_links[key], NEWER)
        self.assertEqual(list(self.build()[0].prs), [NEWER, MINE])
        with self.assertRaisesRegex(Error, "links changed"):
            self.inbox.change_links(self.tasks.get(key), [MINE, NEWER], "remove", MINE)
        self.inbox.change_links(self.tasks.get(key), [NEWER, MINE], "remove", NEWER)
        self.assertEqual(self.tmux.pr_links[key], MINE)
        self.inbox.change_links(self.tasks.get(key), [MINE], "remove", MINE)
        self.assertIsNone(self.tmux.pr_links[key])
        self.assertFalse(self.tasks.link_pr(key, MINE))
        self.assertFalse(self.build()[0].prs)
        self.assertEqual(self.build()[0].identity, key)
        self.assertEqual(len(self.tmux.started), 1)

    def test_legacy_chat_can_change_primary_and_drop_all_links(self):
        key = "session-" + uuid.uuid4().hex
        self.store.add_session(key, "Old chat", self.store.home, None)
        self.tmux.panes[key] = False
        for target in (MINE, REVIEW):
            self.gh.metadata[target] = pr("Subject", "bill/topic", target.split("#")[0])
            row, = self.build()
            self.inbox.change_links(row.chat.data, list(row.prs), "add", target, legacy=True)
        self.assertEqual(self.store.legacy_primary(key), MINE)
        for target in (MINE, REVIEW):
            row, = self.build()
            self.assertEqual(row.identity, key)
            self.assertEqual(self.tmux.pr_links[key], target)
            self.inbox.change_links(row.chat.data, list(row.prs), "remove", target, legacy=True)
        self.assertIsNone(self.store.legacy_primary(key))
        self.assertIsNone(self.tmux.pr_links[key])
        self.assertFalse(self.build()[0].prs)

    def test_detecting_another_quick_pr_keeps_primary_and_honors_manual_unlink(self):
        key = self.inbox.new_quick()
        self.assertTrue(self.tasks.link_pr(key, MINE))
        self.assertTrue(self.tasks.link_pr(key, NEWER))
        self.assertEqual(list(self.build()[0].prs), [MINE, NEWER])
        self.inbox.change_links(self.tasks.get(key), [MINE, NEWER], "remove", NEWER)
        self.assertFalse(self.tasks.link_pr(key, NEWER))
        self.assertEqual(list(self.build()[0].prs), [MINE])


class PRStateTest(unittest.TestCase):
    def test_rejects_malformed_assignment_list(self):
        ci = CodeReview("sc-curl")
        for response in ({"prs_to_review": {}}, {"prs_to_review": [{}]}):
            with (patch("agent_manager.providers.run", return_value=json.dumps(response)),
                  self.assertRaisesRegex(Error, "assignment list")):
                ci.assigned()

    def test_green_badge_requires_latest_cibot_checks_and_code_owner_approval(self):
        pr = dict(state="open", head=HEAD, base_branch="master", review_decision="APPROVED", check_rollup="SUCCESS")
        metadata = dict(state="open", head_commit_id=HEAD, base_branch="master")

        def run(name, status="completed", conclusion="success"):
            return dict(name=name, commit_id=HEAD, check_details=dict(status=status, conclusion=conclusion))

        owner = "codeowner-approval-v2"
        data = dict(pull_request=metadata, check_runs=[run(owner), run("build"), run("build", conclusion="failure")])
        ci = CodeReview("sc-curl")
        with patch.object(ci, "get", return_value=data):
            pr["checks"] = ci.checks(REVIEW, pr)
            self.assertEqual(pr_badge(pr)[0], "✅")
            self.assertEqual(pr_badge({**pr, "check_rollup": "PENDING"})[0], "⏳")
            self.assertEqual(pr_badge(pr, fresh=False)[0], "⏳")
            data["check_runs"].insert(0, run("build", "queued", None))
            pr["checks"] = ci.checks(REVIEW, pr)
            self.assertEqual(pr_badge(pr)[0], "⏳")
            data["check_runs"].insert(0, run(owner, "in_progress", None))
            pr["checks"] = ci.checks(REVIEW, pr)
            self.assertEqual(pr_badge(pr)[0], "👀")
            metadata["head_commit_id"] = "b" * 40
            with self.assertRaisesRegex(Error, "different PR revision"):
                ci.checks(REVIEW, pr)

    def test_cibot_checks_legacy_code_owner_approval(self):
        pr = dict(state="open", head=HEAD, base_branch="master", check_rollup="SUCCESS")
        ci = CodeReview("sc-curl")
        checks = dict(pull_request=dict(state="open", head_commit_id=HEAD, base_branch="master"), check_runs=[])
        with patch.object(ci, "get", side_effect=[checks, {"head_sha": HEAD, "summary": {"status": "Approved"}}]) as get:
            pr["checks"] = ci.checks(REVIEW, pr)
        self.assertTrue(get.call_args.args[0].endswith("/code_owners_reviews"))
        self.assertEqual(pr_badge(pr)[0], "✅")

    def test_merge_queue_badge_uses_active_submission_for_current_pr_head(self):
        pr = dict(state="open", head=HEAD, base_branch="master", check_rollup="PENDING")
        submission_id = str(uuid.uuid4())
        metadata = dict(state="open", head_commit_id=HEAD, base_branch="master", phase="approved",
                        submission_id=submission_id)
        owner_check = dict(name="codeowner-approval-v2", commit_id=HEAD,
                           check_details=dict(status="completed", conclusion="success"))
        data = dict(pull_request=metadata, check_runs=[owner_check])
        change = dict(origin="git.corp.stripe.com", owner="stripe-internal", repo="mint", prNumber=43,
                      headSha=HEAD, baseBranch="")
        ci = CodeReview("sc-curl")

        def checks(response):
            with patch.object(ci, "get", side_effect=[data, response]) as get:
                result = ci.checks(REVIEW, pr)
            get.assert_called_with(f"/api/mergeq/submissions/{submission_id}")
            return result

        submission = dict(id=submission_id, status="IN_TREE_OB", change=change)
        pr["checks"] = checks(submission)
        self.assertEqual(pr_badge(pr)[0], "🚆")  # Merge Queue runs its own integration checks.
        self.assertNotEqual(pr_badge(pr, fresh=False)[0], "🚆")
        pr["check_rollup"] = "SUCCESS"
        for status in ("FAILED", "ABORTED", "MERGE_FAILED", "MERGED", "STATUS_INVALID"):
            with self.subTest(status=status):
                pr["checks"] = checks(dict(submission, status=status))
                self.assertEqual(pr_badge(pr)[0], "✅")
        for invalid in (dict(submission, change=dict(change, headSha="b" * 40)),
                        dict(submission, change=dict(change, baseBranch="release")),
                        Error("Merge Queue unavailable")):
            pr["checks"] = checks(invalid)
            self.assertIn("merge_queue_error", pr["checks"])
            self.assertEqual(pr_badge(pr)[0], "✅")

    def test_github_review_decision_takes_priority_over_individual_votes(self):
        value = dict(headRefOid=HEAD, baseRefOid="b" * 40, headRefName="reviewer/change", baseRefName="master",
                     title="Fix regressions", body="", state="OPEN", author={"login": "reviewer"},
                     isDraft=False, reviewDecision="REVIEW_REQUIRED",
                     latestOpinionatedReviews={"nodes": [{"state": "APPROVED"}]})
        response = {"data": {"repository": {"pullRequest": value}}}
        gh = GitHubProvider("gh")
        with patch("agent_manager.providers.run", side_effect=lambda *args, **kwargs: json.dumps(response)):
            self.assertEqual(gh.pr(REVIEW)["review_decision"], "REVIEW_REQUIRED")
            value["reviewDecision"] = None
            self.assertEqual(gh.pr(REVIEW)["review_decision"], "APPROVED")
            value["latestOpinionatedReviews"]["nodes"].append({"state": "CHANGES_REQUESTED"})
            self.assertEqual(gh.pr(REVIEW)["review_decision"], "CHANGES_REQUESTED")


class OrbitDeadlineTest(unittest.TestCase):
    deadline = ('grpcurl: Error invoking method "com.stripe.devrunner.proto.DevAgent/GetSessionState": '
                "rpc error: code = DeadlineExceeded desc = failed to query for service descriptor: "
                "context deadline exceeded")

    def test_retries_read_after_reflection_deadline(self):
        ident = str(uuid.uuid4())
        reply = {"session": {"id": ident}}
        with (patch.object(Orbit, "command", return_value=["grpcurl"]),
              patch("agent_manager.orbit.run", side_effect=[Error(self.deadline), json.dumps(reply)]) as run,
              patch("agent_manager.orbit.time.sleep") as sleep):
            self.assertEqual(Orbit().state(ident), reply["session"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0], run.call_args_list[1])
        sleep.assert_called_once()

    def test_deadline_retries_are_bounded_and_do_not_repeat_a_launch(self):
        for method, message, attempts in (("GetSessionState", self.deadline, 4),
                                          ("Sessions", "permission denied", 1),
                                          ("StartCodingSession", self.deadline, 1)):
            with (self.subTest(method=method),
                  patch("agent_manager.orbit.run", side_effect=Error(message)) as run,
                  patch("agent_manager.orbit.time.sleep"),
                  self.assertRaisesRegex(Error, "deadline exceeded|permission denied")):
                Orbit().call(method, {}, ["grpcurl"])
            self.assertEqual(run.call_count, attempts)


class CheckoutTest(unittest.TestCase):
    def test_concurrent_android_worktrees_and_safe_retirement(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            remote, root = android_clone(home)
            git(root, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
            store = Store(home / "state")
            checkout, tasks = LocalCheckout(store, home), Tasks(store)

            def prepare(prompt):
                key = tasks.create("android", prompt=prompt)
                return tasks.patch(key, **checkout.prepare(tasks.get(key)))

            first, second = prepare("One\nMore details"), prepare("Two")
            self.assertEqual(first["title"], "One")
            self.assertEqual(first["prompt"], "One\nMore details")
            self.assertEqual(first["repo"], str(root))
            self.assertEqual(git(root, "branch", "--show-current").strip(), "master")
            self.assertNotEqual(first["branch"], second["branch"])
            self.assertIsNotNone(checkout.retire(first))
            self.assertFalse(Path(first["cwd"]).exists())
            path = Path(second["cwd"])
            (path / "draft").write_text("keep")
            with self.assertRaisesRegex(Error, "local changes"):
                checkout.retire(second)
            git(path, "add", "draft")
            git(path, "-c", "user.email=agent@example.test", "-c", "user.name=Test", "commit", "-m", "keep it")
            with self.assertRaisesRegex(Error, "not saved elsewhere"):
                checkout.retire(second)
            self.assertEqual((path / "draft").read_text(), "keep")

            published = git(remote, "rev-parse", "HEAD").strip()
            git(remote, "update-ref", "refs/pull/42/head", published)
            key = tasks.create("edit", pr=MINE, title="Continue my PR")
            value = pr("Continue my PR", "bill/topic", ANDROID)
            edit = tasks.patch(key, **checkout.prepare(tasks.get(key), {**value, "head": published}))
            self.assertEqual(git(Path(edit["cwd"]), "branch", "--show-current").strip(), "bill/topic")
            self.assertEqual(git(Path(edit["cwd"]), "rev-parse", "HEAD").strip(), published)
            self.assertEqual(checkout.retire(edit), published)
            self.assertEqual(git(root, "rev-parse", "refs/heads/bill/topic").strip(), published)


if __name__ == "__main__":
    unittest.main()
