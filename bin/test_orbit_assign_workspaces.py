import io
import json
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
from pathlib import Path
import unittest
from unittest.mock import patch


loader = SourceFileLoader("orbit_assign_workspaces", str(Path(__file__).with_name("orbit-assign-workspaces")))
spec = spec_from_loader(loader.name, loader)
cli = module_from_spec(spec)
loader.exec_module(cli)


class AssignWorkspacesTest(unittest.TestCase):
    def setUp(self):
        self.created_id = "8e1c72d5-e91f-4d27-a1a9-d9f8b7cb87f5"
        self.sessions = [
            {"id": "run", "title": "Run agent", "isRunContinuation": True, "runItemJiraKey": "APP-1"},
            {"id": "prompt", "title": "Codex agent"},
            {"id": "second", "title": "Another agent"},
            {"id": "ambiguous", "title": "Ambiguous agent"},
            {"id": "duplicate", "title": "Duplicate target"},
            {"id": "assigned", "workspaceId": "another-workspace"},
            {"id": "child", "parentSessionId": "run"},
            {"id": "archived", "archived": True},
        ]
        self.workspaces = [
            {"id": "existing", "title": "APP-1", "isPrivate": True},
            {"id": "similar", "title": "APP-2 follow-up"},
            {"id": "dup1", "title": "APP-3"},
            {"id": "dup2", "title": "APP-3"},
        ]
        self.log_reads = []
        self.writes = []

    def fake_pay(self, args, label, *, cwd=None):
        resource, action, *rest = args
        match resource, action:
            case "session", "list":
                return json.dumps({"sessions": self.sessions})
            case "workspace", "list":
                if "--cursor" not in rest:
                    return json.dumps({
                        "workspaces": self.workspaces[:1], "hasMore": True, "cursor": "page-two",
                    })
                return json.dumps({"workspaces": self.workspaces[1:]})
            case "session", "get":
                return json.dumps(next(session for session in self.sessions if session["id"] == rest[0]))
            case "session", "logs":
                self.log_reads.append(rest[0])
                if rest[0] == "prompt":
                    if "--cursor" not in rest:
                        return json.dumps({
                            "content": '{"type":"response_item","payload":{"role":"user","content":"APP-999"}}\n',
                            "has_more": True,
                            "cursor": "actual-prompt",
                        })
                    event = {"type": "event_msg", "payload": {
                        "type": "item_completed",
                        "item": {"type": "UserMessage", "content": [
                            {"type": "text", "text": "Fix https://go/jira/app-2."},
                        ]},
                    }}
                    return json.dumps({"content": json.dumps(event)})
                content = {
                    "second": "[user] Fix APP-2\n[assistant] Mention of APP-999\n",
                    "ambiguous": "[user] See APP-4 or APP-5\n",
                    "duplicate": "[user] Fix APP-3\n",
                }
                return json.dumps({"content": content[rest[0]]})
            case "workspace", "create":
                self.assertEqual(list(Path(cwd).iterdir()), [])
                self.writes.append((action, rest[0]))
                return f"Created workspace: {self.created_id}\nTitle: {rest[0]}\n"
            case "workspace", "assign":
                workspace_id, flag, session_id = rest
                self.assertEqual(flag, "--session-id")
                self.writes.append((action, workspace_id, session_id))
                return ""
        self.fail(f"Unexpected Orbit command for {label}: {args}")

    def invoke(self, args=(), answer="n"):
        output = io.StringIO()

        def confirm(prompt):
            self.assertIn("Apply 3 assignment(s)?", prompt)
            self.assertIn("APP-1: use private workspace existing", output.getvalue())
            self.assertIn("APP-2: create workspace", output.getvalue())
            self.assertFalse(self.writes)
            return answer() if callable(answer) else answer

        with (
            patch.object(cli, "pay", side_effect=self.fake_pay),
            patch("builtins.input", side_effect=confirm) as ask,
            patch("sys.argv", ["orbit-assign-workspaces", *args]),
            patch("sys.stdout", output),
            patch("sys.stderr", new_callable=io.StringIO) as errors,
        ):
            status = cli.main()
        return status, ask.call_count, output.getvalue(), errors.getvalue()

    def test_dry_run_and_decline_do_not_write(self):
        status, prompts, _, _ = self.invoke(["--dry-run"])
        self.assertEqual((status, prompts, self.writes), (0, 0, []))
        status, prompts, output, _ = self.invoke()
        self.assertEqual((status, prompts, self.writes), (0, 1, []))
        self.assertIn("No changes made.", output)

    def test_confirm_reuses_existing_workspace_and_creates_one_per_new_key(self):
        status, prompts, output, _ = self.invoke(answer="yes")
        self.assertEqual((status, prompts), (0, 1))
        self.assertEqual(self.writes, [
            ("assign", "existing", "run"),
            ("create", "APP-2"),
            ("assign", self.created_id, "prompt"),
            ("assign", self.created_id, "second"),
        ])
        self.assertEqual(set(self.log_reads), {"prompt", "second", "ambiguous", "duplicate"})
        self.assertIn("multiple Jira keys: APP-4, APP-5", output)
        self.assertIn("multiple open workspaces named APP-3", output)

    def test_confirm_skips_agents_and_workspaces_that_changed_after_preview(self):
        def changed():
            self.sessions[0]["workspaceId"] = "new-assignment"
            self.workspaces.append({"id": "new-destination", "title": "APP-2"})
            return "y"

        status, prompts, _, errors = self.invoke(answer=changed)
        self.assertEqual((status, prompts, self.writes), (1, 1, []))
        self.assertIn("Run agent (run): no longer eligible", errors)
        self.assertIn("APP-2: matching workspaces changed", errors)


if __name__ == "__main__":
    unittest.main()
