"""Seed one native Codex conversation and resume it without an RPC bridge."""
import contextlib
import json
import os
import selectors
import signal
import sqlite3
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .providers import Error, UUID, binary, run
from .store import DEFAULT_REVIEWER

CONFIG = (
    'features.plugins=false',
    'features.apps=false',
    'features.memories=false',
    'features.remote_control=false',
    'features.remote_plugin=false',
    'shell_environment_policy.inherit="core"',
    'mcp_servers={}',
    'mcp_servers.toolshed.enabled=false',
    'mcp_servers.nexus.enabled=false',
    'sandbox_workspace_write.network_access=false',
    'sandbox_workspace_write.writable_roots=[]',
    'sandbox_workspace_write.exclude_tmpdir_env_var=true',
    'sandbox_workspace_write.exclude_slash_tmp=true',
)
ENV = {"AGENTIC_MLE_ENABLED": "0"}


@dataclass
class _HistoryActivity:
    identity: tuple[int, int]
    offset: int = 0
    snapshot: tuple[int, int] | None = None
    turn: str | None = None
    trigger: str | None = None
    at: float | None = None

    def record(self, line):
        if not any(marker in line for marker in (b'"task_started"', b'"task_complete"', b'"turn_aborted"',
                                                 b'"UserMessage"', b'"AgentMessage"')):
            return
        try:
            event = json.loads(line)
            if not isinstance(event, dict) or event.get("type") != "event_msg":
                return
            payload = event.get("payload")
            if not isinstance(payload, dict):
                return
            kind, turn = payload.get("type"), payload.get("turn_id")
            if not isinstance(turn, str):
                return
            if kind == "task_started":
                attribution = payload.get("turn_attribution")
                # Agent Manager's unattended briefs have turn_trigger="exec".
                self.turn = turn
                self.trigger = attribution.get("turn_trigger") if isinstance(attribution, dict) else None
                if self.trigger != "user":
                    return
            elif kind == "item_completed":
                item = payload.get("item")
                if not isinstance(item, dict):
                    return
                if item.get("type") == "UserMessage" and item.get("client_id"):
                    # An interactive client can log a message without recording turn attribution.
                    if self.turn == turn and self.trigger not in (None, "user"):
                        return
                    self.turn, self.trigger = turn, "user"
                elif not (item.get("type") == "AgentMessage" and turn == self.turn and self.trigger == "user"):
                    return
            elif kind in ("task_complete", "turn_aborted") and turn == self.turn and self.trigger == "user":
                self.turn, self.trigger = None, None
            else:
                return
            stamp = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00"))
            at = (stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)).timestamp()
            self.at = at if self.at is None else max(self.at, at)
        except (AttributeError, KeyError, ValueError, OverflowError):
            pass


_activity_cache: dict[Path, _HistoryActivity] = {}


def _conversation_update(path):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        return None, False
    identity = (info.st_dev, info.st_ino)
    snapshot = (info.st_size, info.st_mtime_ns)
    activity = _activity_cache.get(path)
    if (activity is None or identity != activity.identity
            or (activity.snapshot and info.st_size < activity.snapshot[0])
            or (activity.snapshot and info.st_size == activity.snapshot[0] and snapshot != activity.snapshot)):
        activity = _activity_cache[path] = _HistoryActivity(identity)
    if snapshot != activity.snapshot:
        # Check only appended events on redraw. Retry a partial last line on the
        # next change, since Codex can still be writing it.
        with path.open("rb") as transcript:
            transcript.seek(activity.offset)
            for line in transcript:
                if not line.endswith(b"\n"):
                    break
                activity.record(line)
                activity.offset += len(line)
        activity.snapshot = snapshot
    return activity.at, activity.turn is not None and activity.trigger == "user"


def session_times(threads):
    """Return interactive update times, creation times, and in-progress threads."""
    ids = sorted({thread for thread in threads if thread})
    if not ids:
        return {}, {}, set()
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute()
    try:
        versions = [(int(version), db) for db in home.glob("state_*.sqlite")
                    if (version := db.stem.removeprefix("state_")).isdecimal()]
        if not versions:
            return {}, {}, set()
        path = max(versions)[1]
        with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            created = "created_at" if "created_at" in columns else "NULL"
            if "created_at_ms" in columns:
                created = f"coalesce(created_at_ms / 1000.0, {created})"
            updates, creations, working = {}, {}, set()
            for start in range(0, len(ids), 900):
                batch = ids[start:start + 900]
                params = ",".join("?" for _ in batch)
                for thread, location, created_at in db.execute(
                        f"SELECT id, rollout_path, {created} FROM threads WHERE id IN ({params})", batch):
                    if isinstance(created_at, (int, float)):
                        creations[thread] = created_at
                    if isinstance(location, str) and location:
                        with contextlib.suppress(OSError, ValueError):
                            at, in_progress = _conversation_update(home / location)
                            if at is not None:
                                updates[thread] = at
                            if in_progress:
                                working.add(thread)
            return updates, creations, working
    except (OSError, sqlite3.Error):
        return {}, {}, set()


class Codex:
    def __init__(self, executable=None):
        self.executable = executable or binary("codex")

    def config(self, instructions):
        settings = (*CONFIG, "developer_instructions=" + json.dumps(instructions, ensure_ascii=False))
        return [arg for setting in settings for arg in ("-c", setting)]

    def route(self, prompt, repos):
        instructions = (
            "Choose a workspace and short title for a new Codex session. Only classify the request; "
            "do not perform it or call tools. Pick a listed checkout for code changes, builds, or tasks "
            "that need local source. Use null for writing, translation, general research, or when no "
            "single checkout is clearly needed. Prefer the canonical clone (for example android over "
            "android-2) unless the user names a specific clone. Return a concise title."
        )
        schema = {
            "type": "object",
            "properties": {"repo": {"type": ["string", "null"], "enum": [None, *repos]},
                           "title": {"type": "string"}},
            "required": ["repo", "title"],
            "additionalProperties": False,
        }
        with tempfile.TemporaryDirectory(prefix="agent-manager-route-") as directory:
            cwd = Path(directory)
            shape, output = cwd / "schema.json", cwd / "route.json"
            shape.write_text(json.dumps(schema), encoding="utf-8")
            request = json.dumps({"prompt": prompt, "checkouts": repos}, ensure_ascii=False)
            run([self.executable, "exec", "--ephemeral", "--skip-git-repo-check", "--sandbox", "read-only",
                 "-c", 'approval_policy="never"', "-c", 'model_reasoning_effort="low"',
                 *self.config(instructions), "--output-schema", str(shape), "--output-last-message", str(output),
                 "-"], cwd=cwd, data=request.encode(), timeout=60)
            try:
                choice = json.loads(output.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise Error("Codex did not return a workspace choice") from exc
        if (not isinstance(choice, dict) or "repo" not in choice or choice["repo"] not in [None, *repos]
                or not isinstance(choice.get("title"), str) or not choice["title"].strip()):
            raise Error("Codex returned an invalid workspace choice")
        return choice["repo"], choice["title"]

    def resume(self, thread, cwd, *, instructions=None, add_dir=None, prompt=None, reviewer=DEFAULT_REVIEWER):
        if not UUID.fullmatch(thread):
            raise Error("Invalid saved Codex session ID")
        # Interactive sessions keep the user's normal tools. The unattended
        # orientation below has its own stricter configuration.
        cmd = [self.executable, "resume", thread, "-C", str(cwd),
               "--sandbox", "workspace-write", "--ask-for-approval", "on-request",
               "-c", "approvals_reviewer=" + json.dumps(reviewer)]
        if instructions is not None:
            cmd += ["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)]
        if add_dir is not None:
            cmd += ["--add-dir", str(add_dir)]
        if prompt:
            cmd += ["--", prompt]
        return cmd

    def delete_thread(self, thread):
        if not UUID.fullmatch(thread):
            raise Error("Invalid saved Codex session ID")
        # Let Codex remove its own rollouts, index entries, and child threads.
        with subprocess.Popen([self.executable, "app-server", "--listen", "stdio://"],
                              cwd=tempfile.gettempdir(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, start_new_session=True, env={**os.environ, **ENV}) as p:
            try:
                self._delete_request(p, thread)
                p.stdin.close()
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(timeout=3)
            finally:
                if p.poll() is None:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(p.pid, signal.SIGKILL)

    @staticmethod
    def _delete_request(p, thread):
        def send(message):
            p.stdin.write(json.dumps(message).encode() + b"\n")
            p.stdin.flush()

        with selectors.DefaultSelector() as sel:
            sel.register(p.stdout, selectors.EVENT_READ)
            deadline = time.monotonic() + 30
            buffer = bytearray()

            def receive(request_id):
                while time.monotonic() < deadline:
                    if b"\n" not in buffer:
                        if not sel.select(max(0, deadline - time.monotonic())):
                            break
                        data = os.read(p.stdout.fileno(), 8192)
                        if not data:
                            raise Error("Codex app server exited during session cleanup")
                        buffer.extend(data)
                        if len(buffer) > 1024 * 1024:
                            break
                        continue
                    end = buffer.index(b"\n")
                    raw = buffer[:end]
                    del buffer[:end + 1]
                    try:
                        reply = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(reply, dict) and reply.get("id") == request_id:
                        if "result" in reply:
                            return
                        error = reply.get("error", {}).get("message", "Invalid response")
                        if request_id == 2 and error == f"no rollout found for thread id {thread}":
                            return  # Already collected, including after a partially completed cleanup.
                        raise Error(f"Codex session cleanup: {error}")
                raise Error("Codex app server did not respond during session cleanup")

            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "agent-manager", "version": "1"},
                "capabilities": {"experimentalApi": True},
            }})
            receive(1)
            send({"method": "initialized"})
            send({"id": 2, "method": "thread/delete", "params": {"threadId": thread}})
            receive(2)

    def seed(self, cwd, prompt, thread, save_thread, stop, *, instructions=""):
        if thread and not UUID.fullmatch(thread):
            raise Error("Invalid saved Codex session ID")
        command = [self.executable, "exec", "--json", "--skip-git-repo-check",
                   "--sandbox", "read-only", "-c", 'approval_policy="never"', *self.config(instructions)]
        if thread:
            command += ["resume", thread]
        command.append(prompt)
        with tempfile.TemporaryFile() as err:
            with subprocess.Popen(command, cwd=cwd, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=err, start_new_session=True,
                                  env={**os.environ, **ENV}) as p:
                try:
                    completed = self.events(p, thread, save_thread, stop)
                    status = p.wait(timeout=5)
                finally:
                    if p.poll() is None:
                        with contextlib.suppress(ProcessLookupError):
                            os.killpg(p.pid, signal.SIGKILL)
                if status or not completed:
                    err.seek(max(0, err.tell() - 1800))
                    detail = err.read().decode(errors="replace").strip()
                    raise Error("Codex could not prepare this chat" + (": " + detail if detail else ""))

    @staticmethod
    def events(p, thread, save_thread, stop):
        deadline = time.monotonic() + 180
        data = b""
        completed = False
        with selectors.DefaultSelector() as sel:
            sel.register(p.stdout, selectors.EVENT_READ)
            while time.monotonic() < deadline and not stop.is_set():
                if not sel.select(0.5):
                    continue
                chunk = os.read(p.stdout.fileno(), 8192)
                if not chunk:
                    return completed and thread is not None
                data += chunk
                if len(data) > 1024 * 1024:
                    raise Error("Codex returned an oversized event")
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict):
                        continue
                    if event.get("type") == "thread.started":
                        candidate = event.get("thread_id")
                        if not isinstance(candidate, str) or not UUID.fullmatch(candidate):
                            raise Error("Codex returned an invalid session ID")
                        if thread is not None and candidate != thread:
                            raise Error("Codex resumed a different conversation")
                        thread = candidate
                        save_thread(thread)
                    elif event.get("type") == "turn.completed":
                        completed = True
        raise Error("Agent Manager stopped" if stop.is_set() else "Codex preparation timed out")
