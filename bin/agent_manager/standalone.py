"""Create and reopen named Codex sessions outside the PR inbox."""
import os
import shlex
import sys
import threading
import uuid
from pathlib import Path

from .providers import Error
from .store import SESSION_ID
from .workspace import git

SCRIPT = Path(__file__).resolve().parent.parent / "agent-manager"


def title_for(value):
    title = " ".join(value.split())
    if not title or len(title) > 120:
        raise Error("Use a session name of 1–120 characters")
    return title


def prompt_title(prompt):
    if not prompt.strip() or "\0" in prompt or len(prompt.encode()) > 64000:
        raise Error("Use a nonempty prompt of up to 64 KB")
    return " ".join(prompt.strip().splitlines()[0].split())[:120].rstrip()


class Standalone:
    def __init__(self, store, codex, tmux):
        self.store, self.codex, self.tmux = store, codex, tmux

    def _location(self):
        key = "session-" + uuid.uuid4().hex
        return key, self.store.home / "workspaces" / key

    def _plan(self, prompt):
        root = Path.home() / "stripe"
        # Linked worktrees have a .git file. Prefer the original clones.
        repos = {path.name: path for path in root.glob("*")
                 if not path.is_symlink() and (path / ".git").is_dir()}
        print("Choosing a workspace…", file=sys.stderr, flush=True)
        selected, name = self.codex.route(prompt, sorted(repos))
        repo = self._repo(repos[selected]) if selected is not None else None
        print(f"Workspace: {repo}" if repo else "Workspace: Scratch", file=sys.stderr, flush=True)
        return repo, " ".join(name.split())[:120].rstrip()

    @staticmethod
    def _repo(repo):
        root = Path(repo).expanduser().resolve()
        return Path(git(root, "rev-parse", "--show-toplevel").strip())

    @staticmethod
    def _workspace(key, cwd, repo):
        if repo:
            head = git(repo, "rev-parse", "--verify", "HEAD^{commit}").strip()
            cwd.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            git(repo, "worktree", "add", "-b", "agent-manager/" + key.removeprefix("session-"),
                str(cwd), head, timeout=240)
        else:
            cwd.mkdir(mode=0o700, parents=True)

    def create(self, *, name=None, repo=None, prompt=None, scratch=False):
        key, cwd = self._location()
        fallback = prompt_title(prompt) if prompt is not None else None
        if prompt and repo is None and not scratch:
            repo, suggested_name = self._plan(prompt)
            name = name or suggested_name
        elif repo is not None:
            repo = self._repo(repo)
        title = title_for(name if name is not None else fallback or (repo.name if repo else "Scratch"))
        self._workspace(key, cwd, repo)
        self.store.add_session(key, title, cwd, repo, prompt=prompt)
        return key

    def enqueue(self, prompt):
        key, cwd = self._location()
        self.store.add_session(key, prompt_title(prompt), cwd, None, prompt=prompt, pending=True)
        self._start_queued(key)
        return key

    def _start_queued(self, key):
        # Preparation runs in its own pane and keeps going if the inbox closes.
        with self.store.lock("pane-" + key):
            self.store.require_open(key)
            if not self.tmux.has(key):
                self.store.set("start:" + key, {})
                try:
                    self.tmux.start(key, self.store.home, [sys.executable, str(SCRIPT), "--state",
                                                           str(self.store.home), "_prepare-session", key])
                except (Error, OSError) as exc:
                    self.store.set("start:" + key, {"error": str(exc)})
                    raise

    def run_queued(self, key):
        if not SESSION_ID.fullmatch(key):
            raise Error("Invalid session ID")
        with self.store.lock("chat-" + key):
            if self.store.setting("start:" + key) is None:
                raise Error("No queued session to prepare")
            prompt = self.store.setting("prompt:" + key)
            try:
                row = self.store.session(key)
                cwd = Path(row["cwd"])
                if not cwd.is_dir():
                    repo, title = self._plan(prompt)
                    self.store.configure_session(key, title, repo)
                    self._workspace(key, cwd, repo)
                command = self._resume(key, row, prompt)
                os.chdir(cwd)
                self.store.finish_session_start(key)
                # Exec closes the non-inherited chat lock descriptor.
                os.execvp(command[0], command)
            except (Error, OSError, ValueError) as exc:
                self.store.set("prompt:" + key, prompt)
                self.store.set("start:" + key, {"error": str(exc)})
                raise

    def _resume(self, key, row, prompt):
        thread = row["thread"]
        cwd = Path(row["cwd"])
        if not cwd.is_dir():
            raise Error(f"Session workspace is missing: {cwd}")
        if not thread:
            print("Preparing Codex…", flush=True)
            self.codex.seed(cwd, "Confirm you are ready for my first task in one sentence.",
                            None, lambda value: self.store.save_session_thread(key, value),
                            threading.Event())
            thread = self.store.session(key)["thread"]
        return self.codex.resume(thread, cwd, prompt=prompt, reviewer=self.store.approvals_reviewer(key))

    def attach(self, key):
        if not SESSION_ID.fullmatch(key):
            raise Error("Invalid session ID")
        self.store.require_open(key)
        if not self.tmux.has(key):
            if self.store.setting("start:" + key) is not None:
                self._start_queued(key)
            else:
                with self.store.lock("chat-" + key):
                    self.store.require_open(key)
                    if not self.tmux.has(key):
                        row = self.store.session(key)
                        prompt = self.store.setting("prompt:" + key)
                        command = self._resume(key, row, prompt)
                        # Quote the whole command so tmux cannot interpret a trailing semicolon.
                        with self.store.lock("pane-" + key):
                            self.store.require_open(key)
                            self.tmux.start(key, Path(row["cwd"]),
                                            ["exec " + shlex.join(command)] if prompt else command,
                                            pr=self.store.legacy_primary(key))
                            if prompt:
                                self.store.take("prompt:" + key)
        self.tmux.attach(key)
