"""Seed one native Codex conversation and resume it without an RPC bridge."""
import contextlib
import json
import os
import re
import selectors
import signal
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from .providers import Error, HOST, UUID, binary, canonical, run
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


def _rollout_state(path, cache, state_type):
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("Not a Codex transcript")
    identity = (info.st_dev, info.st_ino)
    snapshot = (info.st_size, info.st_mtime_ns)
    state = cache.get(path)
    if (state is None or identity != state.identity
            or (state.snapshot and info.st_size < state.snapshot[0])
            or (state.snapshot and info.st_size == state.snapshot[0] and snapshot != state.snapshot)):
        state = cache[path] = state_type(identity)
    if snapshot != state.snapshot:
        # Read only appended records and leave an unfinished line for next time.
        with path.open("rb") as transcript:
            transcript.seek(state.offset)
            for line in transcript:
                if not line.endswith(b"\n"):
                    break
                state.record(line)
                state.offset += len(line)
        state.snapshot = snapshot
    return state


def _conversation_update(path):
    activity = _rollout_state(path, _activity_cache, _HistoryActivity)
    return activity.at, activity.turn is not None and activity.trigger == "user"


PR_LINK = re.compile(rf"https://{re.escape(HOST)}/([\w.-]+/[\w.-]+)/pull/([1-9][0-9]{{0,11}})(?![\w%-])", re.ASCII)
PR_CREATED = re.compile(
    r"\b(?:created|opened|published)\s+(?:(?:a|the|your|new|draft)\s+)*"
    r"(?:(?=https://|\[[^\]\n]+\]\(https://)|\*{0,2}(?:pull request|PR)\b)", re.I)
PR_CITATION = re.compile(
    r"[\s`:#*–—-]*(?:[\w.-]+/[\w.-]+#)?\d*[\s`:*–—-]*(?:\[[^\]\n]*\]\()?<?")
GH_CREATE = re.compile(r"\bgh[ \t]+pr[ \t]+create\b")
EXITED_OK = re.compile(r"^Process exited with code 0\s*$", re.M)


def _text_blocks(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(block["text"] for block in content if isinstance(block, dict)
                         and block.get("type") in ("text", "output_text") and isinstance(block.get("text"), str))
    return ""


class _QuickPRHistory:
    def __init__(self, identity):
        self.identity, self.snapshot, self.offset = identity, None, 0
        self.creates, self.prs = set(), set()

    def add(self, match):
        if match:
            with contextlib.suppress(Error):
                self.prs.add(canonical(match[1], int(match[2])))

    def add_output(self, output):
        for line in output.splitlines():
            self.add(PR_LINK.fullmatch(line.strip()))

    def record(self, line):
        if (HOST.encode() not in line and not (b"gh" in line and b"create" in line)
                and not (self.creates and b"call_output" in line)):
            return
        try:
            event = json.loads(line)
            payload = event["payload"]
            kind = payload["type"]
            if event["type"] == "response_item":
                call = payload.get("call_id")
                if kind in ("function_call", "custom_tool_call") and payload.get("name") in ("exec_command", "exec"):
                    if call and GH_CREATE.search(payload.get("arguments") or payload.get("input") or ""):
                        self.creates.add(call)
                elif kind in ("function_call_output", "custom_tool_call_output") and call in self.creates:
                    self.creates.remove(call)
                    output = _text_blocks(payload.get("output"))
                    with contextlib.suppress(ValueError):
                        result = json.loads(output)
                        if isinstance(result, dict) and result.get("exit_code") == 0:
                            self.add_output(result.get("output") or "")
                    if EXITED_OK.search(output):
                        self.add_output(output)
                return
            if event["type"] != "event_msg":
                return
            if kind == "item_completed":
                # Native Codex shell tools record their command and result together.
                item = payload.get("item") or {}
                if (item.get("type") == "CommandExecution" and item.get("exit_code") == 0
                        and GH_CREATE.search(" ".join(item.get("command") or []))):
                    self.add_output(item.get("aggregated_output") or "")
                return
            if kind != "task_complete":
                return
            text = payload.get("last_agent_message") or ""
            for match in PR_CREATED.finditer(text):
                citation = text[match.end():match.end() + 160]
                link = PR_LINK.search(citation)
                if link and PR_CITATION.fullmatch(citation[:link.start()]):
                    self.add(link)
        except (AttributeError, KeyError, TypeError, ValueError):
            pass


_quick_pr_cache: dict[Path, _QuickPRHistory] = {}
_quick_pr_lock = threading.Lock()


@contextlib.contextmanager
def history_db():
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute()
    versions = [(int(version), db) for db in home.glob("state_*.sqlite")
                if (version := db.stem.removeprefix("state_")).isdecimal()]
    if not versions:
        raise OSError("Codex history database is not available yet")
    with contextlib.closing(sqlite3.connect(max(versions)[1].as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
        yield home, db


def quick_pr_mentions(threads):
    """Read PR creation evidence from the selected Codex threads."""
    ids = list(dict.fromkeys(threads))
    mentions = {}
    if not ids:
        return mentions
    try:
        with history_db() as (home, db):
            for start in range(0, len(ids), 900):
                batch = ids[start:start + 900]
                params = ",".join("?" for _ in batch)
                for thread, location in db.execute(
                        f"SELECT id, rollout_path FROM threads WHERE id IN ({params})", batch):
                    if isinstance(location, str) and location:
                        with _quick_pr_lock, contextlib.suppress(OSError, ValueError):
                            history = _rollout_state(home / location, _quick_pr_cache, _QuickPRHistory)
                            if history.prs:
                                mentions[thread] = history.prs.copy()
    except (OSError, sqlite3.Error):
        pass
    return mentions


def native_thread(cwd, started_at):
    """Resolve a new native thread in its task's private directory."""
    try:
        with history_db() as (_, db):
            ids = db.execute("SELECT id FROM threads WHERE cwd=? AND created_at>=? AND source='cli' LIMIT 2",
                             (str(Path(cwd).resolve()), int(started_at))).fetchall()
            if len(ids) == 1 and UUID.fullmatch(ids[0][0]):
                return ids[0][0]
    except (OSError, sqlite3.Error):
        pass
    return None


def native_title(thread):
    try:
        with history_db() as (_, db):
            row = db.execute("SELECT title, first_user_message FROM threads WHERE id=?", (thread,)).fetchone()
            if row and (first := (row[1] or "").strip()):
                title = (row[0] or "").strip() or first
                return " ".join(title.splitlines()[0].split())[:120].rstrip()
    except (OSError, sqlite3.Error):
        pass
    return None


def session_times(threads):
    """Return interactive update times, creation times, and in-progress threads."""
    ids = sorted({thread for thread in threads if thread})
    if not ids:
        return {}, {}, set()
    try:
        with history_db() as (home, db):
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

    def interactive(self, cwd, *, thread=None, instructions=None, add_dir=None, prompt=None,
                    reviewer=DEFAULT_REVIEWER, untrusted=False):
        # Interactive sessions keep the user's normal tools. The unattended
        # orientation below has its own stricter configuration.
        cmd = [self.executable]
        if thread:
            if not UUID.fullmatch(thread):
                raise Error("Invalid saved Codex session ID")
            cmd += ["resume", thread]
        cmd += ["-C", str(cwd), "--sandbox", "workspace-write", "--ask-for-approval", "on-request",
                "-c", "approvals_reviewer=" + json.dumps(reviewer)]
        if instructions is not None:
            cmd += ["-c", "developer_instructions=" + json.dumps(instructions, ensure_ascii=False)]
        if untrusted:
            cmd += ["-c", "projects." + json.dumps(str(Path(cwd).resolve())) + '.trust_level="untrusted"']
        if add_dir is not None:
            cmd += ["--add-dir", str(add_dir)]
        if prompt:
            cmd += ["--", prompt]
        return cmd

    def resume(self, thread, cwd, **kwargs):
        if not thread:
            raise Error("Invalid saved Codex session ID")
        return self.interactive(cwd, thread=thread, **kwargs)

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
