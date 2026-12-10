import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orbit_manager import cli, orbit
from orbit_manager.engine import Engine
from orbit_manager.providers import Error
from orbit_manager.store import CLOSE_GRACE, Store
from orbit_manager.tui import inbox_rows


PR = "stripe-internal/mint#123"
HEAD = "a" * 40


class Lifecycle(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)
        self.store = Store(self.path / "state")
        self.orbit = Mock()
        self.orbit.workspace.return_value = "workspace-1"
        self.orbit.explore.return_value = "explore-1"
        self.github = Mock()
        self.pr = {"state": "open", "head_repo": "stripe-internal/mint", "branch": "bill/feature", "head": HEAD,
                   "base": "b" * 40, "title": "Change a feature", "body": "Add support", "author": "bill"}
        self.github.pr.return_value = self.pr
        self.remote = Mock()
        self.engine = Engine(self.store, self.github, Mock(), self.orbit, self.remote, "bill",
                             router=lambda prompt: (None, "Short title"))

    def discover(self, *, mine=False):
        self.store.discover("assigned", {PR: {"title": self.pr["title"], "assigned_at": 123}})
        if mine:
            self.store.discover("mine", {PR: self.pr["title"]})
        self.store.patch("prs", PR, pr=self.pr)
        for flag in self.engine.initial.values():
            flag.set()
        self.engine.discover_jobs()
        return self.store.get("prs", PR)["primary"]

    def test_authored_and_assigned_deduplicate_to_one_native_session(self):
        key = self.discover(mine=True)
        self.engine.discover_jobs()
        sessions = self.store.all("sessions")
        self.assertEqual(list(sessions), [key])
        self.assertEqual(sessions[key]["mode"], "codex")
        box_name = "orbit-" + sessions[key]["project"][:14]
        box = {"name": box_name, "host": "box.example.com", "status": "running", "qualifier": "box-123"}
        self.remote.boxes.side_effect = [{}, {box_name: box}]
        self.remote.call.return_value = {"status": "Starting", "thread": None}
        self.engine.prepare(key)
        self.remote.provision.assert_called_once_with(box_name, "stripe-internal/mint", "bill/feature")
        call = self.remote.call.call_args
        self.assertEqual(call.args, (box, "start"))
        self.assertEqual(call.kwargs["head"], HEAD)
        self.assertIn("Why merge?", call.kwargs["seed_prompt"])
        self.orbit.explore.assert_not_called()

    def test_assigned_uses_explore_and_edit_creates_separate_session(self):
        key = self.discover()
        self.engine.prepare(key)
        source = self.store.get("sessions", key)
        self.assertEqual(source["orbit_id"], "explore-1")
        self.assertIn("Why merge?", self.orbit.explore.call_args.args[2])
        self.remote.provision.assert_not_called()
        edit = self.engine.edit(source)
        target = self.store.get("sessions", edit)
        self.assertNotEqual(edit, key)
        self.assertEqual((target["project"], target["mode"], target["review_id"]),
                         (source["project"], "codex", "explore-1"))
        self.assertEqual(self.engine.edit(source), edit)

    def test_timed_out_creation_reconciles_without_resending(self):
        key = self.discover()
        project = self.store.get("sessions", key)["project"]
        self.orbit.workspace.side_effect = Error("timed out")
        self.engine.prepare(key)
        self.assertEqual(self.store.get("sessions", key)["stage"], "uncertain")
        self.orbit.workspaces.return_value = [{"description": orbit.workspace_marker(project), "id": "workspace-1"}]
        self.orbit.explore.side_effect = Error("timed out")
        self.engine.prepare(key)
        self.assertEqual(self.store.get("sessions", key)["stage"], "uncertain")
        self.orbit.sessions.return_value = [{"sourceReference": orbit.SOURCE, "description": orbit.session_marker(key),
                                             "id": "explore-1"}]
        self.engine.refresh_all()
        self.engine.prepare(key)
        self.orbit.workspace.assert_called_once()
        self.orbit.explore.assert_called_once()
        self.assertEqual(self.store.get("sessions", key)["orbit_id"], "explore-1")

    def test_archive_requested_during_workspace_creation_skips_start(self):
        key = self.engine.enqueue("Reword this note")

        def create(_):
            self.store.archive(key, workspace=False, archived=True)
            return "workspace-1"

        self.orbit.workspace.side_effect = create
        self.engine.prepare(key)
        self.orbit.explore.assert_not_called()
        sessions = list(self.store.all("sessions").values())
        self.engine.archive_pass(sessions, self.store.all("workspaces"))
        self.assertIsNotNone(self.store.get("sessions", key)["archived_at"])

    def test_archive_cascade_undo_and_expired_native_pane(self):
        first = self.discover(mine=True)
        workspace = self.store.get("sessions", first)["project"]
        second = self.store.new("Draft summary", project=workspace, mode="explore")
        closed = time.time() - CLOSE_GRACE - 10
        box = {"host": "devbox.example.com", "status": "running"}
        self.store.patch("workspaces", workspace, box="orbit-box", box_record=box, orbit_id="workspace-1")
        self.store.patch("sessions", first, thread="thread-kept", stage="live")
        self.store.archive(second, workspace=False, archived=True)
        self.store.finish_archive(second, workspace=False, archived=True, now=closed - 1)
        self.store.archive(workspace, workspace=True, archived=True)
        with patch("orbit_manager.engine.time.time", return_value=closed):
            self.engine.archive_pass(list(self.store.all("sessions").values()), self.store.all("workspaces"))
        _, _, sessions, _ = self.store.snapshot()
        self.assertTrue(sessions[first]["archived_by_workspace"])
        self.assertFalse(sessions[second].get("archived_by_workspace"))
        self.engine.retire_expired(list(sessions.values()), now=closed + CLOSE_GRACE - 1)
        self.remote.call.assert_not_called()
        self.engine.retire_expired(list(sessions.values()), now=closed + CLOSE_GRACE + 1)
        self.remote.call.assert_called_once_with(box, "retire", key=first)
        self.store.archive(workspace, workspace=True, archived=False)
        self.engine.archive_pass(list(sessions.values()), self.store.all("workspaces"))
        restored = self.store.get("sessions", first)
        self.assertIsNone(restored["archived_at"])
        self.assertEqual(restored["thread"], "thread-kept")
        self.assertTrue(self.store.get("sessions", second)["archived_at"])

    def test_waiting_priority_search_and_pr_session_identity(self):
        reviewer = self.discover()
        other = self.engine.enqueue("Check notes")
        self.store.patch("sessions", reviewer, status="Waiting")
        prs, projects, sessions, _ = self.store.snapshot()
        order = inbox_rows("sessions", 0, "", set(), prs, projects, sessions)
        self.assertEqual([row["session"]["key"] for row in order], [reviewer, other])
        filtered = inbox_rows("all", 0, "123 mint bill", set(), prs, projects, sessions)
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["project"]["key"], sessions[reviewer]["project"])

    def test_launcher_does_not_install_when_proxy_denies_access(self):
        plist = self.path / "LaunchAgents" / "orbit-manager.plist"
        self.orbit.call.side_effect = Error(
            "ACCESS DENIED: `sc grpcurl` is not allowed from AI-agent environments. "
            "Detected agent markers: CODEX_SESSION_ID."
        )
        with (patch.object(cli, "launch_path", return_value=plist),
              patch.object(cli, "required"),
              patch.object(cli, "launchctl") as launchctl):
            with self.assertRaisesRegex(Error, "Stripe blocks sc-grpcurl"):
                cli.start_scanner(self.store, "bill", self.orbit)
        self.orbit.call.assert_called_once_with("Workspaces", owner="bill", limit=1)
        self.assertIn("outside Codex", self.store.get("settings", "launch_error"))
        self.assertFalse(plist.exists())
        launchctl.assert_not_called()


if __name__ == "__main__":
    unittest.main()
