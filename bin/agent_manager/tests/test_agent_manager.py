import contextlib
import io
import json
import plistlib
import shlex
import sqlite3
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import DEFAULT, patch

from agent_manager import cli
from agent_manager.cli import main
from agent_manager.codex import Codex, session_times
from agent_manager.engine import Engine, RETENTION
from agent_manager.inbox_store import Tasks
from agent_manager.providers import Error, pr_key
from agent_manager.standalone import Standalone
from agent_manager.store import CLOSE_GRACE, Store
from agent_manager.tmux import Tmux, pane_status
from agent_manager.tui import Chat, Entry, agent_state, build_entries, match_entry, table_values
from agent_manager.workspace import Workspace, git, pinned_ref, pull_ref

MINE = "stripe-internal/example#42"
REVIEW = "stripe-internal/example#43"
OLD = "a" * 40
NEW = "b" * 40
THREAD = "01234567-1234-1234-1234-123456789abc"


class ScannerStartupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.state = root / "state"
        self.plist = root / "LaunchAgents" / f"{cli.LABEL}.plist"
        self.loaded = False
        self.bootstraps = 0
        self.fail_bootstrap = False

    def launchctl(self, command, **_kwargs):
        if command[1] == "bootstrap":
            self.bootstraps += 1
            if self.fail_bootstrap:
                return CompletedProcess(command, 1, "", "bootstrap failed")
            self.loaded = True
        return CompletedProcess(command, 0 if self.loaded else 1, "", "")

    def open_inbox(self, state=None):
        args = ["--user", "billfinn"]
        if state is not None:
            args += ["--state", str(state)]
        with (
            patch.multiple(cli, ROOT=self.state, launch_path=lambda: self.plist,
                           binaries=lambda: None, Tmux=DEFAULT, Codex=DEFAULT, ui=DEFAULT) as mocks,
            patch.object(cli.subprocess, "run", side_effect=self.launchctl),
            patch("sys.stdin.isatty", return_value=True),
            patch("sys.stdout.isatty", return_value=True),
        ):
            self.assertEqual(main(args), 0)
            return mocks["ui"].call_args.kwargs["scanner_error"]

    def test_first_launch_installs_and_reopens_reuse_the_service(self):
        self.assertEqual(self.open_inbox(), "")
        config = self.plist.read_bytes()
        self.assertEqual(plistlib.loads(config)["ProgramArguments"][2:],
                         ["--state", str(self.state), "--user", "billfinn", "serve"])
        self.assertEqual(self.open_inbox(), "")
        self.assertEqual(self.bootstraps, 1)

        self.loaded = False
        self.assertEqual(self.open_inbox(), "")
        self.assertEqual(self.bootstraps, 2)
        self.assertEqual(self.plist.read_bytes(), config)

    def test_bootstrap_failure_keeps_the_inbox_usable_and_allows_retry(self):
        self.fail_bootstrap = True
        self.assertEqual(self.open_inbox(), "bootstrap failed")
        self.assertFalse(self.plist.exists())
        self.fail_bootstrap = False
        self.assertEqual(self.open_inbox(), "")
        self.assertTrue(self.loaded)

    def test_alternate_state_does_not_install_a_scanner_on_launch(self):
        self.assertEqual(self.open_inbox(self.state.with_name("other-state")), "")
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.bootstraps, 0)


class ChatActivityTest(unittest.TestCase):
    def test_automatic_brief_and_reopen_do_not_change_chat_age(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"CODEX_HOME": tmp}):
            path = Path(tmp) / "history.jsonl"
            with contextlib.closing(sqlite3.connect(Path(tmp) / "state_5.sqlite")) as db, db:
                db.execute("""create table threads (id text, rollout_path text, created_at integer,
                           created_at_ms integer, updated_at_ms integer)""")
                db.execute("insert into threads values (?, ?, ?, ?, ?)",
                           (THREAD, path.name, 9, 9250, 1900000000000))

            def event(kind, seconds, **payload):
                stamp = datetime.fromtimestamp(seconds, timezone.utc).isoformat()
                return json.dumps({"type": "event_msg", "timestamp": stamp,
                                   "payload": {"type": kind, **payload}}) + "\n"

            def append(*events):
                with path.open("a") as f:
                    f.writelines(events)

            append(event("task_started", 10, turn_id="brief", turn_attribution={"turn_trigger": "exec"}),
                   event("task_complete", 30, turn_id="brief"),
                   event("thread_settings_applied", 50))
            self.assertEqual(session_times([THREAD]), ({}, {THREAD: 9.25}, set()))
            append(event("task_started", 60, turn_id="chat", turn_attribution={"turn_trigger": "user"}))
            self.assertEqual(session_times([THREAD]), ({THREAD: 60}, {THREAD: 9.25}, {THREAD}))
            answer = event("task_complete", 90, turn_id="chat")
            append(answer[:-1])
            self.assertEqual(session_times([THREAD])[0], {THREAD: 60})
            append("\n", event("thread_settings_applied", 100))
            self.assertEqual(session_times([THREAD]), ({THREAD: 90}, {THREAD: 9.25}, set()))
            append(event("thread_settings_applied", 110))
            self.assertEqual(session_times([THREAD])[0], {THREAD: 90})
            append(event("task_started", 120, turn_id="next"),
                   event("item_completed", 121, turn_id="next",
                         item={"type": "UserMessage", "client_id": "interactive-client"}))
            self.assertEqual(session_times([THREAD])[0], {THREAD: 121})
            append(event("item_completed", 124, turn_id="next", item={"type": "AgentMessage"}))
            self.assertEqual(session_times([THREAD]), ({THREAD: 124}, {THREAD: 9.25}, {THREAD}))


class InboxFilterTest(unittest.TestCase):
    def test_filter_matches_pr_identity_author_and_standalone_repos(self):
        review = Entry("stripe-internal/android#27909", "Fix login", {"pr": {"author": "reviewer"}})
        authored = Entry("stripe-internal/mint#3000777", "Fix a receipt", {"pr": {"author": "billfinn"}})
        data = {"key": "session-demo", "cwd": "/tmp/example", "repo": "/stripe/android",
                "title": "Plan the release", "created_at": 120}
        standalone = Entry(data["key"], data["title"], chat=Chat(data, "Ready", 120, legacy=True))
        rows = [review, authored, standalone]
        for query, expected in (("27909", [review]), ("#27909", [review]), ("@REVIEWER", [review]),
                                ("android reviewer", [review]), ("AnDrOiD", [review, standalone]),
                                ("mint billfinn", [authored]), ("android billfinn", [])):
            self.assertEqual([entry for entry in rows if match_entry(entry, query)], expected)
        now = datetime.fromtimestamp(180, timezone.utc)
        self.assertEqual(table_values(standalone, "sessions", now)[3], "1m ago")
        standalone.chat.at = 170
        self.assertEqual(table_values(standalone, "sessions", now)[3], "just now")


class TmuxShortcutTest(unittest.TestCase):
    def test_attach_switches_clients_when_already_inside_tmux(self):
        tmux = Tmux("/tmp/agent-manager-test", executable="tmux")
        key = "session-" + "7" * 32
        target = "=" + tmux.name(key)
        with (patch.dict("os.environ", {"TMUX": "/tmp/tmux-test/socket,1,0"}, clear=True),
              patch.object(tmux, "call", return_value=CompletedProcess([], 0)) as call):
            tmux.attach(key)
        call.assert_called_once_with("switch-client", "-t", target, live=True)
        with (patch.dict("os.environ", {}, clear=True),
              patch.object(tmux, "call", return_value=CompletedProcess([], 0)) as call):
            tmux.attach(key)
        call.assert_called_once_with("attach-session", "-t", target, live=True)

    def test_visible_modal_requires_attention_but_chat_text_does_not(self):
        approval = ("Would you like to run the following command?\n"
                    "› 1. Yes, proceed\n  2. No, and tell Codex what to do differently\n"
                    "Press enter to confirm · esc to cancel\n")
        self.assertEqual(pane_status(approval), "waiting")
        self.assertEqual(pane_status("Question 1\nEnter to submit answer\n"), "waiting")
        self.assertEqual(pane_status("Reviewing approval · esc to interrupt"), "working")
        self.assertIsNone(pane_status("I asked whether you would like to run the command.\n› "))
        self.assertEqual(agent_state({"thread": THREAD}, True, "waiting", True, False), "waiting")
        self.assertEqual(agent_state({"thread": THREAD}, True, None, True, False), "working")
        self.assertEqual(agent_state({"thread": THREAD}, False, None, True, False), "saved")

    def test_worktree_exit_checks_the_prompt_before_sending_a_second_key(self):
        tmux = Tmux("/tmp/agent-manager-test")
        name = tmux.name("session-" + "7" * 32)
        for footer, second_key in (("⌃c again to quit", "C-c"), ("? for shortcuts", "C-d")):
            with self.subTest(footer=footer):
                frames = iter(("› unsent draft\n  model · Ready · Context used\n",
                               f"› Ask Codex to do anything\n  {footer}\n"))

                def result(*args):
                    outputs = {"list-panes": f"123\t%4\t{name}\n",
                               "display-message": f"{name}\t123\tcodex\t0\t0\t0\t0\t1\n",
                               "if-shell": "sent\n"}
                    return CompletedProcess(args, 0, next(frames) if args[0] == "capture-pane" else outputs[args[0]], "")

                with patch.object(tmux, "call", side_effect=result) as call:
                    tmux.request_codex_exit({123, 124}, threading.Event())
                sent = [entry.args for entry in call.call_args_list if entry.args[0] == "if-shell"]
                self.assertEqual(len(sent), 2)
                for args, key in zip(sent, ("C-c", second_key)):
                    self.assertIn("#{==:#{session_attached},0}", args[-2])
                    self.assertIn("#{==:#{pane_pid},123}", args[-2])
                    self.assertTrue(args[-1].startswith(f"send-keys -t %4 {key}"))
                    self.assertNotIn("Enter", args[-1])

    def test_worktree_exit_guards_against_other_processes_and_nonidle_panes(self):
        tmux = Tmux("/tmp/agent-manager-test")
        name = tmux.name("session-" + "7" * 32)
        idle = "› Ask Codex to do anything\n  ? for shortcuts\n"
        for session, command, attached, screen, error in (
            ("unmanaged", "codex", 0, idle, "identify"),
            (name, "vim", 0, idle, "foreground"),
            (name, "codex", 1, idle, "attached"),
            (name, "codex", 0, "• Working (esc to interrupt)\n" + idle, "idle prompt"),
            (name, "codex", 0, "› Ask Codex to do anything\nStarting · Context 0% used\n? for shortcuts", "idle prompt"),
            (name, "codex", 0, "› 1. Yes, proceed\nPress enter to confirm · esc to cancel", "idle prompt"),
        ):
            with self.subTest(error=error):
                outputs = {"list-panes": f"123\t%4\t{session}\n",
                           "display-message": f"{session}\t123\t{command}\t{attached}\t0\t0\t0\t1\n",
                           "capture-pane": screen}
                with (patch.object(tmux, "call", side_effect=lambda *args: CompletedProcess(
                        args, 0, outputs[args[0]], "")),
                      self.assertRaisesRegex(Error, error)):
                    tmux.request_codex_exit({123}, threading.Event())

    def test_adds_lowercase_shortcut_without_replacing_existing_uppercase_binding(self):
        tmux = Tmux("/tmp/agent-manager-test", executable="tmux")

        def tmux_result(*args, **_):
            return CompletedProcess(args, int(args == ("list-keys", "-T", "prefix", "g")))

        with patch.object(tmux, "call", side_effect=tmux_result) as call:
            tmux.bind_pr_keys()
        binds = [args for args, _ in call.call_args_list if args[0] == "bind-key"]
        self.assertEqual([args[3] for args in binds], ["g"])
        self.assertIn("pr --pane", binds[0][-1])

    def test_removing_last_pr_clears_the_session_environment(self):
        tmux = Tmux("/tmp/agent-manager-test", executable="tmux")
        key = "session-" + "7" * 32
        with (patch.object(tmux, "has", return_value=True),
              patch.object(tmux, "call", return_value=CompletedProcess([], 0)) as call):
            tmux.set_pr(key, None)
        call.assert_called_once_with("set-environment", "-t", "=" + tmux.name(key), "-u", "AGENT_MANAGER_PR")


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

    def checks(self, key, pr):
        return {"owner_passed": False, "owner_status": "Pending", "outstanding": {}}

    def failures(self, key, pr):
        return {"status": "failed", "head": pr["head"]}


class FakeTmux:
    def __init__(self):
        self.panes, self.opens, self.launches = {}, [], []

    def name(self, key):
        return key

    def has(self, key):
        return key in self.panes

    def start(self, key, cwd, command, *, pr=None):
        self.panes[key] = False
        self.launches.append((key, cwd, command))

    def attach(self, key):
        self.opens.append(key)

    def sessions(self):
        return self.panes.copy()

    def pane_states(self):
        return {}

    def close_detached(self, key):
        self.panes.pop(key)

    def close(self, key):
        self.panes.pop(key, None)


class FakeCodex(Codex):
    def __init__(self):
        super().__init__("/fake/codex")
        self.seeds = []
        self.deleted = []

    def seed(self, cwd, prompt, thread, save_thread, stop, *, instructions=""):
        self.seeds.append(thread)
        save_thread(THREAD)

    def delete_thread(self, thread):
        self.deleted.append(thread)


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

    def test_merged_authored_pr_is_verified_directly_and_its_chats_are_kept(self):
        tasks = self.engine.tasks = Tasks(self.store)
        self.assertTrue(self.engine.scan("mine"))
        self.assertTrue(self.engine.scan("assigned"))
        self.engine.prepare(MINE)
        edit = tasks.create("edit", pr=MINE, title="Edit")
        tasks.patch(edit, thread=THREAD, phase="live")
        self.gh.mine_rows.pop(MINE)
        self.ci.rows.pop(MINE)
        self.assertTrue(self.engine.scan("assigned"))
        self.assertEqual(self.store.one(MINE)["pr"]["state"], "open")
        self.assertIn(MINE, [entry.key for entry in build_entries(self.store, tasks, self.tmux, self.ws, "sessions")])
        previous = self.gh.pr

        def merged(key):
            meta = previous(key)
            return dict(meta, state="merged", merged_at="2026-12-10T23:14:31Z") if key == MINE else meta

        with patch.object(self.gh, "pr", side_effect=merged) as query:
            self.assertTrue(self.engine.scan("mine"))
            query.assert_any_call(MINE)
        self.assertNotIn(MINE, [entry.key for entry in build_entries(self.store, tasks, self.tmux, self.ws, "sessions")])
        archived = build_entries(self.store, tasks, self.tmux, self.ws, "archived")
        self.assertEqual({row.identity for row in archived}, {MINE, edit})
        self.assertTrue(all(row.chat.merged_archive and row.key == MINE for row in archived))
        self.assertIsNone(self.store.closure(MINE))
        self.assertIsNone(tasks.get(edit).get("archived_at"))
        self.store.set("keep-merged:" + edit, True)
        restored = next(row for row in build_entries(self.store, tasks, self.tmux, self.ws, "sessions") if row.key == MINE)
        self.assertEqual(restored.identity, edit)

    def test_assignment_scan_archives_reviews_and_reopens_only_auto_archives(self):
        tasks = self.engine.tasks = Tasks(self.store)
        self.assertTrue(self.engine.scan("mine"))
        self.assertTrue(self.engine.scan("assigned"))
        review = tasks.create("review", pr=REVIEW, title="Review")
        edit = tasks.create("edit", pr=MINE, title="Edit")
        tasks.patch(review, thread=THREAD, phase="live", seeded=True)
        self.tmux.panes[review] = False
        with patch.object(self.ci, "assigned", side_effect=Error("CIBot unavailable")):
            self.assertFalse(self.engine.scan("assigned"))
        self.assertIsNone(tasks.get(review).get("archived_at"))

        assignment = self.ci.rows.pop(REVIEW)
        self.assertTrue(self.engine.scan("assigned"))
        archived_at = tasks.get(review)["archived_at"]
        self.assertTrue(self.tmux.has(review))
        self.assertIsNone(tasks.get(edit).get("archived_at"))
        entries = build_entries(self.store, tasks, self.tmux, self.ws, "archived")
        self.assertEqual([entry.chat.key for entry in entries], [review])
        self.assertTrue(self.engine.scan("assigned"))
        self.assertEqual(tasks.get(review)["archived_at"], archived_at)
        tasks.archive(review, False)
        self.assertTrue(self.engine.scan("assigned"))
        self.assertIsNone(tasks.get(review)["archived_at"])

        self.ci.rows[REVIEW] = assignment
        self.assertTrue(self.engine.scan("assigned"))
        self.ci.rows.pop(REVIEW)
        self.assertTrue(self.engine.scan("assigned"))
        self.assertIsNotNone(tasks.get(review)["archived_at"])
        self.ci.rows[REVIEW] = assignment
        self.assertTrue(self.engine.scan("assigned"))
        reopened = tasks.get(review)
        self.assertIsNone(reopened["archived_at"])
        self.assertEqual(reopened["thread"], THREAD)
        self.assertEqual(reopened["phase"], "queued")
        tasks.archive(review)
        self.ci.rows.pop(REVIEW)
        self.assertTrue(self.engine.scan("assigned"))
        self.ci.rows[REVIEW] = assignment
        self.assertTrue(self.engine.scan("assigned"))
        self.assertIsNotNone(tasks.get(review)["archived_at"])

    def test_unassigned_legacy_review_can_be_restored_and_collected(self):
        self.engine.workspace = Workspace(self.store.home)
        self.assertTrue(self.engine.scan("mine"))
        self.assertTrue(self.engine.scan("assigned"))
        self.engine.prepare(REVIEW)
        assignment = self.ci.rows.pop(REVIEW)
        self.assertTrue(self.engine.scan("assigned"))
        closed_at = self.store.closure(REVIEW)["closed_at"]
        self.engine.collect_closed(now=closed_at + CLOSE_GRACE - 1)
        self.assertTrue(self.tmux.has(REVIEW))
        self.store.unclose_session(REVIEW)
        self.assertTrue(self.engine.scan("assigned"))
        self.assertIsNone(self.store.closure(REVIEW))

        self.ci.rows[REVIEW] = assignment
        self.assertTrue(self.engine.scan("assigned"))
        self.ci.rows.pop(REVIEW)
        self.assertTrue(self.engine.scan("assigned"))
        deadline = self.store.closure(REVIEW)["closed_at"] + CLOSE_GRACE
        draft = self.store.review_dir(REVIEW) / "draft.txt"
        draft.write_text("review notes")
        self.engine.collect_closed(now=deadline)
        self.assertEqual(draft.read_text(), "review notes")
        self.assertIn("has files", self.store.closure(REVIEW)["cleanup_error"])
        draft.unlink()
        self.engine.collect_closed(now=deadline)
        self.assertFalse(self.tmux.has(REVIEW))
        self.assertFalse(self.codex.deleted)
        self.assertIsNone(self.store.closure(REVIEW))
        self.ci.rows[REVIEW] = assignment
        self.assertTrue(self.engine.scan("assigned"))
        self.assertIsNotNone(self.store.one(REVIEW)["assigned"])

    def test_review_uses_writable_scratch_without_fetching_or_checking_out_repo(self):
        self.assertTrue(self.engine.scan("mine"))
        self.assertTrue(self.engine.scan("assigned"))
        self.engine.prepare(MINE)
        self.engine.prepare(REVIEW)
        self.assertEqual(len(self.store.rows()), 2)
        self.assertEqual(self.ws.checkouts, [(MINE, OLD)])
        mine, reviewed = self.tmux.launches
        self.assertEqual(mine[1], self.ws.checkout(MINE))
        self.assertEqual(reviewed[1], self.store.review_dir(REVIEW))
        for command in (mine[2], reviewed[2]):
            self.assertIn("workspace-write", command)
            self.assertIn("on-request", command)
            self.assertIn('approvals_reviewer="auto_review"', command)
        self.assertNotIn("--add-dir", reviewed[2])
        self.engine.attach(REVIEW)
        self.assertEqual(self.ws.checkouts, [(MINE, OLD)])
        self.assertNotIn(REVIEW, self.ws.heads)
        self.assertEqual(len(self.tmux.launches), 2)
        self.assertEqual(self.tmux.opens, [REVIEW])

    def test_edit_uses_current_pr_head_and_resumes_same_review_thread(self):
        self.engine.scan("assigned")
        self.engine.prepare(REVIEW)
        self.assertEqual(self.ws.checkouts, [])
        self.gh.head = NEW
        path, running = self.engine.enable_edit(REVIEW)
        self.assertTrue(running)
        self.assertEqual(path, self.ws.checkout(REVIEW))
        self.tmux.panes.clear()
        self.engine.attach(REVIEW)
        self.assertIn(THREAD, self.tmux.launches[-1][2])
        self.assertEqual(self.tmux.launches[-1][2][-2:], ["--add-dir", str(path)])
        self.assertEqual(self.codex.seeds, [None])
        self.assertEqual(self.ws.checkouts, [(REVIEW, NEW)])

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
        self.assertIn("Use Sourcegraph", instructions)
        self.assertIn(str(self.store.context(MINE)), instructions)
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
        with patch("agent_manager.engine.time.time", return_value=RETENTION + 2):
            self.engine.tick(None, {})
            self.assertTrue(self.tmux.has(MINE))
            self.tmux.panes[MINE] = False
            self.engine.tick(None, {})
        self.assertFalse(self.tmux.has(MINE))
        self.assertEqual(self.store.one(MINE)["thread"], THREAD)
        self.assertTrue(self.ws.checkout(MINE).is_dir())

    def test_close_hides_pr_without_stopping_it_and_restore_uses_same_chat(self):
        self.ci.rows.pop(MINE, None)
        self.engine.scan("assigned")
        self.engine.prepare(REVIEW)
        self.assertEqual(self.store.toggle_approvals_reviewer(REVIEW), "user")
        self.store.close_session(REVIEW, now=20)
        tasks = Tasks(self.store)

        def keys(view):
            return [row.key for row in build_entries(self.store, tasks, self.tmux, self.ws, view)]

        self.assertTrue(self.tmux.has(REVIEW))
        for view in ("sessions", "assigned", "mine"):
            self.assertEqual(keys(view), [])
        self.assertEqual(keys("archived"), [REVIEW])
        with self.assertRaisesRegex(Error, "press u"):
            self.engine.attach(REVIEW)
        self.engine.collect_closed(now=20 + CLOSE_GRACE - 1)
        self.assertTrue(self.tmux.has(REVIEW))
        self.assertFalse(self.codex.deleted)

        self.store.unclose_session(REVIEW, now=20 + CLOSE_GRACE - 1)
        self.assertEqual(keys("sessions"), [REVIEW])
        self.engine.attach(REVIEW)
        self.assertEqual(len(self.tmux.launches), 1)
        self.tmux.panes.clear()
        self.engine.attach(REVIEW)
        self.assertNotIn(REVIEW, self.store.closed_sessions())
        self.assertIn('approvals_reviewer="user"', self.tmux.launches[-1][2])
        self.assertIn(THREAD, self.tmux.launches[-1][2])

    def test_collect_pr_at_deadline_does_not_recreate_it_on_next_scan(self):
        self.ws = self.engine.workspace = Workspace(self.store.home)
        self.engine.scan("assigned")
        self.engine.prepare(REVIEW)
        self.store.close_session(REVIEW, now=20)
        with self.assertRaisesRegex(Error, "restore window"):
            self.store.unclose_session(REVIEW, now=20 + CLOSE_GRACE)
        self.engine.collect_closed(now=20 + CLOSE_GRACE)
        self.assertFalse(self.tmux.has(REVIEW))
        self.assertEqual(self.codex.deleted, [THREAD])
        self.assertFalse(self.store.review_dir(REVIEW).exists())
        self.assertFalse(self.store.context(REVIEW).parent.exists())
        self.assertIsNone(self.store.one(REVIEW))
        self.engine.scan("assigned")
        self.engine.prepare(REVIEW)
        self.assertIsNone(self.store.one(REVIEW))
        self.assertFalse(self.store.context(REVIEW).parent.exists())
        self.assertFalse(self.tmux.has(REVIEW))

    def test_inactive_pr_expiry_does_not_stop_a_session_in_close_grace_period(self):
        self.engine.scan("mine")
        self.engine.prepare(MINE)
        self.store.discover("mine", {}, now=1)
        self.store.close_session(MINE, now=RETENTION)
        with patch("agent_manager.engine.time.time", return_value=RETENTION + 2):
            self.engine.tick(None, {})
        self.assertTrue(self.tmux.has(MINE))

    def test_old_close_stays_restorable_without_scheduling_deletion(self):
        self.engine.scan("assigned")
        self.store.set("closed:" + REVIEW, True)
        reopened_store = Store(self.store.home)
        self.assertTrue(reopened_store.closure(REVIEW)["legacy"])
        self.engine.collect_closed(now=reopened_store.closure(REVIEW)["closed_at"] + CLOSE_GRACE)
        self.assertTrue(reopened_store.one(REVIEW))
        reopened_store.unclose_session(REVIEW, now=reopened_store.closure(REVIEW)["closed_at"] + CLOSE_GRACE)
        self.assertIsNone(reopened_store.closure(REVIEW))


class GitTest(unittest.TestCase):
    def test_reclaim_pr_releases_only_its_worktree_and_refs_in_shared_mirror(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            ws = Workspace(store.home)
            repo = store.home / "origin"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "-c", "user.name=Agent Manager", "-c", "user.email=agent-manager@example.test",
                "commit", "--allow-empty", "-qm", "base")
            head = git(repo, "rev-parse", "HEAD").strip()
            mirror = ws.mirror(MINE)
            mirror.mkdir(parents=True)
            git(mirror, "init", "-q", "--bare")
            git(mirror, "fetch", "--no-tags", str(repo), "HEAD:" + pinned_ref(42, head))
            for number in (42, 43):
                git(mirror, "update-ref", pinned_ref(number, head), head)
                git(mirror, "update-ref", pull_ref(number), head)
                git(mirror, "update-ref", f"refs/agent-manager/fetches/{number}", head)
            first = ws.ensure_checkout(store, MINE, head)
            other = ws.ensure_checkout(store, REVIEW, head)
            ws.reclaim_pr(store, MINE)
            self.assertFalse(first.exists())
            self.assertTrue(other.exists())
            self.assertFalse(ws.has(MINE, head))
            self.assertTrue(ws.has(REVIEW, head))
            self.assertNotIn(pull_ref(42), git(mirror, "for-each-ref", "--format=%(refname)").splitlines())
            ws.reclaim_pr(store, REVIEW)
            self.assertFalse(mirror.exists())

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

            from agent_manager.workspace import fetch_git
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

            with patch("agent_manager.workspace.fetch_git", side_effect=local_fetch):
                ws.cache(store, MINE, {"head": old, "base": old})
                self.assertFalse(ws.has_checkout(MINE))
                checkout = ws.ensure_checkout(store, MINE, old)
                (checkout / "src" / "outside.txt").write_text("unpublished local edit")
                (origin / "src" / "outside.txt").write_text("latest published version")
                git(origin, "add", ".")
                git(origin, "commit", "-m", "latest")
                new = git(origin, "rev-parse", "HEAD").strip()
                git(origin, "update-ref", "refs/pull/42/head", new)
                with patch("agent_manager.cli.GitHub") as gh:
                    gh.return_value.pr.return_value = {"head": new, "base": old}
                    out, _ = source("search", "latest published")
                    self.assertIn(f"{new}:src/outside.txt", out)
                    gh.return_value.pr.assert_called_once_with(MINE)
                self.assertEqual(ws.cached_head(MINE), old)
                ws.cache(store, MINE, {"head": new, "base": old})
                self.assertEqual(ws.ensure_checkout(store, MINE, new), checkout)

            self.assertEqual(ws.checkout_head(MINE), old)
            self.assertEqual((checkout / "src" / "outside.txt").read_text(), "unpublished local edit")
            with patch("agent_manager.cli.GitHub", side_effect=Error("offline")) as gh:
                out, err = source("read", "src/outside.txt", "--cached")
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
            git(checkout, "merge", "--ff-only", "refs/agent-manager/pulls/42")
            self.assertEqual(ws.checkout_head(MINE), new)
            git(origin, "commit", "--allow-empty", "-m", "racing push")
            raced = git(origin, "rev-parse", "HEAD").strip()
            git(origin, "update-ref", "refs/pull/42/head", old)
            with (patch("agent_manager.cli.GitHub") as gh,
                  patch("agent_manager.workspace.fetch_git", side_effect=local_fetch)):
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


class StandaloneTest(unittest.TestCase):
    def test_collect_closed_scratch_removes_draft_settings_and_only_its_pane(self):
        with tempfile.TemporaryDirectory() as folder:
            store, codex, tmux = Store(folder), FakeCodex(), FakeTmux()
            manager = Standalone(store, codex, tmux)
            key = manager.create(scratch=True, prompt="Draft a note")
            other = manager.enqueue("Unrelated session")
            engine = Engine(store, None, None, codex, tmux, "billfinn")
            store.save_session_thread(key, THREAD)
            cwd = Path(store.session(key)["cwd"])
            tmux.start(key, cwd, [])
            (cwd / "draft.md").write_text("Saved draft")
            store.toggle_approvals_reviewer(key)
            store.close_session(key, now=1)
            with self.assertRaisesRegex(Error, "press u"):
                manager.attach(key)
            engine.collect_closed(now=1 + CLOSE_GRACE)
            self.assertFalse(cwd.exists())
            self.assertFalse(tmux.has(key))
            self.assertTrue(tmux.has(other))
            self.assertEqual(codex.deleted, [THREAD])
            self.assertIsNone(store.closure(key))
            self.assertIsNone(store.setting("prompt:" + key))
            self.assertIsNone(store.setting("reviewer:" + key))
            self.assertEqual([r["key"] for r in store.sessions()], [other])

    def test_collect_clean_worktree_preserves_dirty_worktree_and_unique_commits(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "agent-manager@example.test")
            git(repo, "config", "user.name", "Agent Manager Test")
            (repo / "tracked").write_text("original")
            git(repo, "add", "tracked")
            git(repo, "commit", "-qm", "base")
            store, codex, tmux = Store(root / "state"), FakeCodex(), FakeTmux()
            manager = Standalone(store, codex, tmux)
            engine = Engine(store, None, None, codex, tmux, "billfinn")
            clean, dirty, committed = (manager.create(repo=repo) for _ in range(3))
            clean_cwd, dirty_cwd, committed_cwd = (Path(store.session(key)["cwd"])
                                                  for key in (clean, dirty, committed))
            (dirty_cwd / "tracked").write_text("local edit")
            git(committed_cwd, "commit", "--allow-empty", "-qm", "local commit")
            for key in (clean, dirty, committed):
                store.close_session(key, now=1)
            with self.assertLogs(level="WARNING"):
                engine.collect_closed(now=1 + CLOSE_GRACE)
            self.assertFalse(clean_cwd.exists())
            refs = git(repo, "for-each-ref", "--format=%(refname)", "refs/heads/agent-manager/")
            self.assertNotIn(clean.removeprefix("session-"), refs)
            self.assertIn(committed.removeprefix("session-"), refs)
            self.assertEqual((dirty_cwd / "tracked").read_text(), "local edit")
            self.assertEqual((repo / "tracked").read_text(), "original")
            self.assertIn("not saved elsewhere", store.closure(committed)["cleanup_error"])
            self.assertTrue(store.closure(dirty)["cleanup_error"])

    def test_queued_session_launches_detached_and_preserves_prompt_on_failure(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            store = Store(home / "state")
            codex, tmux = FakeCodex(), FakeTmux()
            manager = Standalone(store, codex, tmux)
            prompt = "Draft a release note"
            with (
                patch.object(Path, "home", return_value=home),
                patch.object(codex, "route", return_value=(None, "Release note")) as route,
                patch("agent_manager.standalone.os.chdir"),
                patch("agent_manager.standalone.os.execvp", side_effect=[OSError("could not exec"), None]) as launch,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                key = manager.enqueue(prompt)
                self.assertEqual(tmux.launches[-1][2][-2:], ["_prepare-session", key])
                self.assertEqual(tmux.opens, [])
                route.assert_not_called()
                with self.assertRaises(OSError):
                    manager.run_queued(key)
                row = store.sessions()[0]
                self.assertEqual(row["title"], "Release note")
                self.assertEqual(row["startup"]["error"], "could not exec")
                self.assertEqual(store.setting("prompt:" + key), prompt)

                tmux.panes.clear()
                manager.attach(key)
                self.assertEqual(tmux.opens, [key])
                manager.run_queued(key)
                self.assertEqual(launch.call_args.args[1][-2:], ["--", prompt])
                self.assertIsNone(store.setting("prompt:" + key))
                self.assertIsNone(store.sessions()[0]["startup"])
                route.assert_called_once_with(prompt, [])

    def test_prompt_chooses_a_clone_and_is_sent_only_on_first_open(self):
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder)
            repo = home / "stripe" / "android"
            repo.mkdir(parents=True)
            git(repo, "init", "-q")
            git(repo, "-c", "user.name=Agent Manager", "-c", "user.email=agent-manager@example.test",
                "commit", "--allow-empty", "-qm", "base")
            git(repo, "worktree", "add", "--detach", str(repo.with_name("linked")), "HEAD")
            store = Store(home / "state")
            codex, tmux = FakeCodex(), FakeTmux()
            manager = Standalone(store, codex, tmux)
            prompt = 'Fix the "login" test;'
            with (
                patch.object(Path, "home", return_value=home),
                patch.object(codex, "route", return_value=("android", "Fix Android login test")) as route,
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                key = manager.create(prompt=prompt)
                route.assert_called_once_with(prompt, ["android"])
                row = store.session(key)
                self.assertEqual(row["repo"], str(repo.resolve()))
                self.assertEqual(row["title"], "Fix Android login test")
                self.assertEqual(git(row["cwd"], "rev-parse", "HEAD"), git(repo, "rev-parse", "HEAD"))
                self.assertFalse(tmux.launches)
                self.assertEqual(store.setting("prompt:" + key), prompt)
                manager.attach(key)
                self.assertEqual(shlex.split(tmux.launches[-1][2][0])[-2:], ["--", prompt])
                tmux.panes.clear()
                manager.attach(key)
                self.assertNotIn(prompt, tmux.launches[-1][2])
                self.assertEqual(codex.seeds, [None])

    def test_scratch_reopens_without_reseeding_or_losing_files(self):
        with tempfile.TemporaryDirectory() as folder:
            store = Store(folder)
            codex, tmux = FakeCodex(), FakeTmux()
            manager = Standalone(store, codex, tmux)
            key = manager.create(name="Draft a note")
            cwd = Path(store.session(key)["cwd"])
            self.assertIsNone(store.session(key)["repo"])
            (cwd / "draft.md").write_text("Saved draft")
            with contextlib.redirect_stdout(io.StringIO()):
                manager.attach(key)
            tmux.panes.clear()
            manager.attach(key)
            self.assertEqual(codex.seeds, [None])
            self.assertIn(THREAD, tmux.launches[-1][2])
            self.assertEqual((cwd / "draft.md").read_text(), "Saved draft")

    def test_repo_sessions_have_separate_branches_and_working_files(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            repo = root / "repo"
            repo.mkdir()
            git(repo, "init", "-q")
            git(repo, "config", "user.email", "agent-manager@example.test")
            git(repo, "config", "user.name", "Agent Manager Test")
            primary = repo / "tracked.txt"
            primary.write_text("committed")
            git(repo, "add", "tracked.txt")
            git(repo, "commit", "-qm", "base")
            primary.write_text("local edit")
            store = Store(root / "manager state")
            manager = Standalone(store, FakeCodex(), FakeTmux())
            paths = [Path(store.session(manager.create(repo=repo))["cwd"]) for _ in range(2)]
            self.assertNotEqual(*(git(path, "branch", "--show-current") for path in paths))
            self.assertEqual((paths[0] / "tracked.txt").read_text(), "committed")
            (paths[0] / "tracked.txt").write_text("session edit")
            self.assertEqual((paths[1] / "tracked.txt").read_text(), "committed")
            self.assertEqual(primary.read_text(), "local edit")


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
