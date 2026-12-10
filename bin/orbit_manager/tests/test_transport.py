import json
import sys
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from orbit_manager.chat import Chat
from orbit_manager.orbit import Orbit
from orbit_manager.providers import Error
from orbit_manager import remote_worker
from orbit_manager.store import Store


class Transport(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)

    def test_proxy_wrapper_rpc_and_stream_uses_cursor(self):
        command = self.path / "sc-grpcurl"
        command.write_text(f"#!{sys.executable}\n" + """import json, os, sys, time
request = json.load(sys.stdin)
assert sys.argv[-2] == "dev-agent-api.corp.stripe.com:443"
assert sys.argv[-4:-2] == ["-d", "@"]
method = sys.argv[-1].removeprefix("com.stripe.devrunner.proto.DevAgent/")
if method == "Workspaces":
    assert request == {"owner": "bill", "limit": 1}
    print('{"workspaces": []}')
else:
    assert method == "WatchSessionEvents"
    assert request == {"sessionId": "explore-1", "follow": True, "cursor": "after-this"}
    data = (json.dumps({"partialMessage": {"blocks": [{"text": "café"}]}}, ensure_ascii=False, indent=2)
            + "\\n" + json.dumps({"cursor": "next"})).encode()
    split = data.index("é".encode()) + 1
    os.write(1, data[:split])
    time.sleep(0.02)
    os.write(1, data[split:])
""")
        command.chmod(0o700)
        orbit = Orbit(executable=str(command))
        self.assertEqual(orbit.call("Workspaces", owner="bill", limit=1), {"workspaces": []})
        items = list(orbit.watch("explore-1", "after-this", threading.Event()))
        self.assertEqual(items[0]["partialMessage"]["blocks"][0]["text"], "café")
        self.assertEqual(items[1], {"cursor": "next"})

    def test_chat_persists_commits_and_never_replays_uncertain_send(self):
        store = Store(self.path / "state")
        key = store.new("Explain this", mode="explore")
        row = store.patch("sessions", key, orbit_id="explore-1")
        proxy = Mock()
        chat = Chat(store, proxy, row)
        partial = {"partialMessage": {"blocks": [{"text": "Transient"}]}}
        chat.apply_event(partial)
        self.assertIsNone(store.get("chats", key))
        message = {"id": "m1", "role": "assistant", "timestamp": "2026-12-10T10:00:00Z",
                   "blocks": [{"text": "Completed"}]}
        reply = {"thread": {"messages": [message]}, "cursor": "resume-this"}
        chat.apply_event(reply)
        chat.apply_event(reply)
        self.assertEqual(len(chat.messages), 1)
        self.assertEqual(store.get("sessions", key)["chat_at"], message["timestamp"])
        self.assertEqual(Chat(store, proxy, row).cursor, "resume-this")

        def timeout(*_):
            raise Error("call timed out")

        class InlineThread:
            def __init__(self, target, **_):
                self.target = target

            def start(self):
                self.target()

        proxy.send.side_effect = timeout
        with patch("orbit_manager.chat.threading.Thread", InlineThread):
            chat.send("Follow-up")
        proxy.send.assert_called_once_with("explore-1", "Follow-up")
        self.assertIn("not confirmed", chat.notice)

    def test_codex_activity_ignores_warmup_and_tracks_real_turns(self):
        key = "aabbccdd-1122-3344-5566-eeddccbbaa99"
        directory = self.path / "sessions" / "2026" / "12" / "10"
        directory.mkdir(parents=True)
        log = directory / f"rollout-2026-12-10-{key}.jsonl"

        def line(kind, at, **payload):
            return json.dumps({"type": "event_msg", "timestamp": at, "payload": {"type": kind, **payload}}) + "\n"

        log.write_text(line("task_started", "seed", turn_id="s", turn_attribution={"turn_trigger": "exec"}) +
                       line("task_complete", "seed-finished", turn_id="s"))
        with patch.dict("os.environ", {"CODEX_HOME": str(self.path)}):
            self.assertEqual(remote_worker.activity(key), {"chat_at": None, "busy": False})
            with log.open("a") as file:
                file.write(line("item_completed", "prompt", turn_id="u",
                                item={"type": "UserMessage", "client_id": "client-1"}))
                file.write(line("task_complete", "something-else", turn_id="x"))
            self.assertEqual(remote_worker.activity(key), {"chat_at": "prompt", "busy": True})
            with log.open("a") as file:
                file.write(line("task_complete", "done", turn_id="u"))
            self.assertEqual(remote_worker.activity(key), {"chat_at": "done", "busy": False})


if __name__ == "__main__":
    unittest.main()
