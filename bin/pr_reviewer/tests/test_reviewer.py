import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from pr_reviewer.cli import main
from pr_reviewer.codex import Codex
from pr_reviewer.engine import Engine, RETENTION
from pr_reviewer.providers import Error, pr_key
from pr_reviewer.store import Store
from pr_reviewer.workspace import Workspace, git

MINE = "stripe-internal/example#42"
REVIEW = "stripe-internal/example#43"
OLD = "a" * 40
NEW = "b" * 40
THREAD = "01234567-1234-1234-1234-123456789abc"


class GitHub:
    def __init__(self):
        self.head = OLD
        self.mine_rows = {MINE: "Authored PR"}
        self.requests = 0
        self.fail_diff = False

    def mine(self, user):
        self.requests += 1
        return self.mine_rows

    def pr(self, key):
        self.requests += 1
        return dict(head=self.head, base="c" * 40, title="Example", body="Description",
                    state="open", author="billfinn" if key == MINE else "someone")

    def diff(self, key):
        if self.fail_diff:
            raise Error("diff unavailable")
        return "diff for " + self.head

    def discussion(self, key):
        return [{"author": "reviewer", "body": "Example"}]


class CIBot:
    def __init__(self):
        self.rows = {MINE: {"assigned_at": 1}, REVIEW: {"assigned_at": 2}}

    def assigned(self):
        return self.rows

    def failures(self, key, pr):
        return {"status": "failed", "head": pr["head"]}


class FakeTmux:
    def __init__(self):
        self.panes, self.opens, self.launches = {}, [], []

    def name(self, key):
        return key

    def has(self, key):
        return key in self.panes

    def start(self, key, cwd, command):
        self.panes[key] = False
        self.launches.append((key, cwd, command))

    def attach(self, key):
        self.opens.append(key)

    def sessions(self):
        return self.panes.copy()

    def close_detached(self, key):
        self.panes.pop(key)


class FakeCodex(Codex):
    def __init__(self):
        super().__init__("/fake/codex")
        self.seeds = []

    def seed(self, cwd, prompt, thread, save_thread, stop, *, instructions):
        self.seeds.append(thread)
        save_thread(THREAD)


class FakeWorkspace:
    def __init__(self, home):
        self.home = home
        self.heads = {}
        self.checkouts = []

    def mirror(self, key):
        return Workspace(self.home).mirror(key)

    def checkout(self, key):
        return self.home / ("worktree-" + key[-2:])

    def has_checkout(self, key):
        return (self.checkout(key) / ".git").is_file()

    def reserve_checkout(self, key):
        path = self.checkout(key)
        path.mkdir(exist_ok=True)
        return path

    def has(self, key, head):
        return head in self.heads.get(key, set())

    def cache(self, store, key, pr):
        self.heads.setdefault(key, set()).add(pr["head"])

    def ensure_checkout(self, store, key, head):
        path = self.reserve_checkout(key)
        if not self.has_checkout(key):
            (path / ".git").touch()
            (path / "code.txt").write_text("published content")
            self.checkouts.append((key, head))
        return path


class EngineTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.store = Store(d.name)
        self.gh, self.ci, self.codex, self.tmux = GitHub(), CIBot(), FakeCodex(), FakeTmux()
        self.engine = Engine(self.store, self.gh, self.ci, self.codex, self.tmux, "billfinn")
        self.ws = self.engine.workspace = FakeWorkspace(self.store.home)

    def test_both_queues_can_edit_with_review_checkout_deferred_until_open(self):
        self.assertTrue(self.engine.scan("mine"))
        self.assertTrue(self.engine.scan("assigned"))
        self.engine.prepare(MINE)
        self.engine.prepare(REVIEW)
        self.assertEqual(len(self.store.rows()), 2)
        self.assertEqual(self.ws.checkouts, [(MINE, OLD)])
        mine, reviewed = self.tmux.launches
        self.assertEqual(mine[1], self.ws.checkout(MINE))
        self.assertEqual(reviewed[1], self.store.context(REVIEW).parent)
        for command in (mine[2], reviewed[2]):
            self.assertIn("workspace-write", command)
            self.assertIn("on-request", command)
        self.assertEqual(reviewed[2][-2:], ["--add-dir", str(self.ws.checkout(REVIEW))])
        with contextlib.redirect_stdout(io.StringIO()):
            self.engine.attach(REVIEW)
        self.assertEqual(self.ws.checkouts, [(MINE, OLD), (REVIEW, OLD)])
        self.assertEqual(len(self.tmux.launches), 2)
        self.assertEqual(self.tmux.opens, [REVIEW])

    def test_old_review_pane_upgrades_when_resumed(self):
        self.engine.scan("assigned")
        self.engine.prepare(REVIEW)
        self.store.update(REVIEW, chat_mode="read")
        self.engine.attach(REVIEW)
        self.assertEqual(self.ws.checkouts, [])
        self.tmux.panes.clear()
        with contextlib.redirect_stdout(io.StringIO()):
            self.engine.attach(REVIEW)
        self.assertEqual(self.store.one(REVIEW)["chat_mode"], "write")
        self.assertIn(THREAD, self.tmux.launches[-1][2])
        self.assertEqual(self.codex.seeds, [None])
        self.assertEqual(self.ws.checkouts, [(REVIEW, OLD)])

    def test_head_change_does_not_reseed_or_touch_worktree(self):
        self.engine.scan("mine")
        self.engine.prepare(MINE)
        path = self.ws.checkout(MINE) / "code.txt"
        path.write_text("my uncommitted work")
        self.gh.head = NEW
        self.engine.scan("mine")
        self.engine.prepare(MINE)
        snapshot = self.store.read_context(MINE)
        self.assertEqual(snapshot["pr"]["head"], NEW)
        self.assertEqual(snapshot["diff"], "diff for " + NEW)
        self.assertEqual(snapshot["ci"]["head"], NEW)
        self.assertEqual(self.store.one(MINE)["source_head"], NEW)
        self.assertEqual(path.read_text(), "my uncommitted work")
        self.assertEqual(self.codex.seeds, [None])
        self.assertEqual(len(self.tmux.launches), 1)

    def test_warm_open_and_cold_resume_make_no_provider_calls(self):
        self.engine.scan("mine")
        self.engine.prepare(MINE)
        requests = self.gh.requests
        self.engine.attach(MINE)
        self.assertEqual(len(self.tmux.launches), 1)
        self.tmux.panes.clear()
        self.engine.attach(MINE)
        self.assertEqual(self.gh.requests, requests)
        self.assertEqual(self.tmux.opens, [MINE, MINE])
        argv = self.tmux.launches[-1][2]
        self.assertIn(THREAD, argv)
        instructions = json.loads(next(arg.split("=", 1)[1] for arg in argv
                                       if arg.startswith("developer_instructions=")))
        self.assertIn("use native Git", instructions)
        self.assertIn(str(self.store.context(MINE)), instructions)
        self.assertIn("Ignore any earlier instructions", instructions)
        self.assertEqual(self.codex.seeds, [None])

    def test_no_diff_from_different_head_on_partial_failure(self):
        self.engine.scan("mine")
        self.gh.head, self.gh.fail_diff = NEW, True
        self.engine.scan("mine")
        snap = self.store.read_context(MINE)
        self.assertEqual(snap["pr"]["head"], NEW)
        self.assertIsNone(snap["diff"])
        self.assertIn("diff", snap["unavailable"])

    def test_expiry_requires_absence_from_both_queues_and_detach(self):
        self.engine.scan("mine")
        self.engine.scan("assigned")
        self.engine.prepare(MINE)
        self.store.discover("mine", {}, now=1)
        self.assertIsNone(self.store.one(MINE)["inactive_at"])
        self.store.discover("assigned", {}, now=1)
        self.tmux.panes[MINE] = True
        with patch("pr_reviewer.engine.time.time", return_value=RETENTION + 2):
            self.engine.tick(None, {})
            self.assertTrue(self.tmux.has(MINE))
            self.tmux.panes[MINE] = False
            self.engine.tick(None, {})
        self.assertFalse(self.tmux.has(MINE))
        self.assertEqual(self.store.one(MINE)["thread"], THREAD)
        self.assertTrue(self.ws.checkout(MINE).is_dir())


class GitTest(unittest.TestCase):
    def test_source_follows_github_across_push_and_force_push(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            ws = Workspace(store.home)
            mirror = ws.mirror(MINE)
            mirror.mkdir(parents=True)
            git(mirror, "init", "--bare")
            origin = Path(folder) / "origin"
            origin.mkdir()
            git(origin, "init")
            git(origin, "config", "user.email", "reviewer@example.test")
            git(origin, "config", "user.name", "Reviewer")
            (origin / "src").mkdir()
            (origin / "src" / "outside.txt").write_text("first source version\nsecond line\n")
            (origin / "src" / "link").symlink_to("/etc/passwd")
            git(origin, "add", ".")
            git(origin, "commit", "-m", "first")
            old = git(origin, "rev-parse", "HEAD").strip()
            git(origin, "update-ref", "refs/pull/42/head", old)

            from pr_reviewer.workspace import fetch_git
            original_fetch = fetch_git

            def local_fetch(path, *args, timeout):
                args = [str(origin) if a.startswith("https://") else a for a in args]
                original_fetch(path, *args, timeout=timeout)

            def source(*args, status=0):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    result = main(["--state", folder, "source", MINE, *args])
                self.assertEqual(result, status, err.getvalue())
                return out.getvalue(), err.getvalue()

            with patch("pr_reviewer.workspace.fetch_git", side_effect=local_fetch):
                ws.cache(store, MINE, {"head": old, "base": old})
                self.assertTrue(ws.reserve_checkout(MINE).is_dir())
                self.assertFalse(ws.has_checkout(MINE))
                checkout = ws.ensure_checkout(store, MINE, old)
                (checkout / "src" / "outside.txt").write_text("unpublished local edit")
                (origin / "src" / "outside.txt").write_text("latest published version")
                git(origin, "add", ".")
                git(origin, "commit", "-m", "latest")
                new = git(origin, "rev-parse", "HEAD").strip()
                git(origin, "update-ref", "refs/pull/42/head", new)
                with patch("pr_reviewer.cli.GitHub") as gh:
                    gh.return_value.pr.return_value = {"head": new, "base": old}
                    out, _ = source("search", "latest published")
                    self.assertIn(f"{new}:src/outside.txt", out)
                    gh.return_value.pr.assert_called_once_with(MINE)
                self.assertEqual(ws.cached_head(MINE), old)
                ws.cache(store, MINE, {"head": new, "base": old})
                self.assertEqual(ws.ensure_checkout(store, MINE, new), checkout)

            self.assertEqual(ws.checkout_head(MINE), old)
            self.assertEqual((checkout / "src" / "outside.txt").read_text(), "unpublished local edit")
            with patch("pr_reviewer.cli.GitHub", side_effect=Error("offline")) as gh:
                out, err = source(old, "read", "src/outside.txt")
                self.assertEqual(out, "1: latest published version\n")
                self.assertIn(f"last synced GitHub head {new}", err)
                self.assertEqual(source("list", "--cached")[0], "src/\n")
                gh.assert_not_called()
                out, err = source("read", "src/outside.txt", status=1)
                self.assertEqual(out, "")
                self.assertIn("Could not check the GitHub PR head", err)
            with self.assertRaises(Error):
                ws.source(MINE, old, "read", "src/link")
            with self.assertRaises(Error):
                ws.source(REVIEW, new, "read", "src/outside.txt")
            git(checkout, "restore", "src/outside.txt")
            git(checkout, "merge", "--ff-only", "refs/pr-reviewer/pulls/42")
            self.assertEqual(ws.checkout_head(MINE), new)
            git(origin, "commit", "--allow-empty", "-m", "racing push")
            raced = git(origin, "rev-parse", "HEAD").strip()
            git(origin, "update-ref", "refs/pull/42/head", old)
            with (patch("pr_reviewer.cli.GitHub") as gh,
                  patch("pr_reviewer.workspace.fetch_git", side_effect=local_fetch)):
                gh.return_value.pr.side_effect = [{"head": raced, "base": old}, {"head": old, "base": old}]
                out, _ = source("read", "src/outside.txt", "--start", "2")
                self.assertEqual(out, "2: second line\n")
                self.assertFalse(ws.has(MINE, raced))
            ws.cache(store, MINE, {"head": old, "base": old})
            self.assertEqual(ws.cached_head(MINE), old)
            self.assertEqual(ws.checkout_head(MINE), new)

    def test_pr_keys_accept_permalink_and_reject_other_hosts(self):
        self.assertEqual(pr_key("https://git.corp.stripe.com/Stripe-Internal/Example/pull/42/files"), MINE)
        self.assertEqual(pr_key("Stripe-Internal/Example#42"), MINE)
        with self.assertRaises(Error):
            pr_key("https://example.test/stripe-internal/example/pull/42")


class NativeCodexTest(unittest.TestCase):
    def test_failed_seed_persists_id_and_retry_resumes_it(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "codex"
            path.write_text("#!" + sys.executable + "\n"
                            "import json, sys\n"
                            "arg = next(a for a in sys.argv if a.startswith('developer_instructions='))\n"
                            "assert json.loads(arg.split('=', 1)[1]) == 'Use native Git'\n"
                            "print(json.dumps({'type':'thread.started','thread_id':'" + THREAD + "'}))\n"
                            "if 'resume' not in sys.argv:\n"
                            "    sys.exit(1)\n"
                            "assert sys.argv[sys.argv.index('resume')+1] == '" + THREAD + "'\n"
                            "print(json.dumps({'type':'turn.completed'}))\n")
            path.chmod(0o700)
            codex = Codex(str(path))
            saved = []
            import threading
            stop = threading.Event()
            with self.assertRaises(Error):
                codex.seed(folder, "test", None, saved.append, stop, instructions="Use native Git")
            self.assertEqual(saved, [THREAD])
            codex.seed(folder, "test", saved[0], saved.append, stop, instructions="Use native Git")
            self.assertEqual(saved, [THREAD, THREAD])


if __name__ == "__main__":
    unittest.main()
