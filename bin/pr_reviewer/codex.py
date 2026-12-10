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
from pathlib import Path

from .providers import Error, UUID, binary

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


def session_updates(threads):
    """Read the latest saved activity for the requested local Codex threads."""
    ids = sorted({thread for thread in threads if thread})
    if not ids:
        return {}
    home = Path(os.environ.get("CODEX_HOME") or "~/.codex").expanduser().absolute()
    try:
        versions = [(int(version), db) for db in home.glob("state_*.sqlite")
                    if (version := db.stem.removeprefix("state_")).isdecimal()]
        if not versions:
            return {}
        path = max(versions)[1]
        with contextlib.closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.1)) as db:
            columns = {row[1] for row in db.execute("PRAGMA table_info(threads)")}
            stamp = "coalesce(updated_at_ms / 1000.0, updated_at)" if "updated_at_ms" in columns else "updated_at"
            history = "rollout_path" if "rollout_path" in columns else "NULL"
            updates = {}
            for start in range(0, len(ids), 900):
                batch = ids[start:start + 900]
                params = ",".join("?" for _ in batch)
                for thread, at, location in db.execute(
                        f"SELECT id, {stamp}, {history} FROM threads WHERE id IN ({params})", batch):
                    at = at if isinstance(at, (float, int)) else None
                    if isinstance(location, str) and location:
                        # An active thread can append history before flushing its SQLite row.
                        with contextlib.suppress(OSError, ValueError):
                            info = (home / location).stat()
                            if stat.S_ISREG(info.st_mode) and (at is None or info.st_mtime > at):
                                at = info.st_mtime
                    if at is not None:
                        updates[thread] = at
            return updates
    except (OSError, sqlite3.Error):
        return {}


class Codex:
    def __init__(self, executable=None):
        self.executable = executable or binary("codex")

    def config(self, instructions):
        settings = (*CONFIG, "developer_instructions=" + json.dumps(instructions, ensure_ascii=False))
        return [arg for setting in settings for arg in ("-c", setting)]

    def resume(self, thread, cwd, *, instructions, add_dir=None):
        if not UUID.fullmatch(thread):
            raise Error("Invalid saved Codex session ID")
        # Per-invocation trust; Engine keeps assigned PRs in the private context directory.
        cmd = [self.executable, "resume", thread, "-C", str(cwd),
               "--sandbox", "workspace-write", "--ask-for-approval", "on-request",
               *self.config(instructions), "-c",
               "projects={" + json.dumps(str(Path(cwd).resolve())) + '={trust_level="trusted"}}']
        if add_dir is not None:
            cmd += ["--add-dir", str(add_dir)]
        return cmd

    def seed(self, cwd, prompt, thread, save_thread, stop, *, instructions):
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
        raise Error("Reviewer stopped" if stop.is_set() else "Codex preparation timed out")
