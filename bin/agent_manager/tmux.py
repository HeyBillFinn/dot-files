"""The default tmux server holds detached native Codex sessions."""
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

from .codex import ENV
from .providers import Error, binary, fingerprint, pr_key, pr_url
from .store import slug


PANE_BOUNDARY = "__agm_pane__"


def pane_status(screen):
    lines = [line.strip().casefold() for line in screen.splitlines() if line.strip()]
    footer = " ".join(lines[-4:])
    menu = " ".join(lines[-16:])
    if ("press enter to confirm" in footer and "esc to cancel" in footer
            and any(option in menu for option in ("yes, proceed", "allow once", "allow for this session",
                                                   "no, and tell codex", "don't ask again"))):
        return "waiting"
    if ("to submit answer" in footer or "submit with unanswered questions?" in menu
            or ("prev question" in footer and "next question" in footer)):
        return "waiting"
    if "esc to interrupt" in footer or "reviewing approval" in footer:
        return "working"
    return None


class Tmux:
    def __init__(self, home, executable=None):
        self.executable = executable or binary("tmux")
        self.prefix = "agm-" + fingerprint(str(home))[:8] + "-"

    def name(self, key):
        return self.prefix + slug(key)

    def call(self, *args, live=False):
        try:
            return subprocess.run([self.executable, *args], text=True,
                                  capture_output=not live, timeout=None if live else 12)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise Error(f"tmux: {exc}") from exc

    def sessions(self):
        result = self.call("list-sessions", "-F", "#{session_name}\t#{session_attached}")
        sessions = {}
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                name, sep, attached = line.partition("\t")
                if sep and name.startswith(self.prefix):
                    sessions[name] = attached != "0"
        return sessions

    def has(self, key):
        return self.call("has-session", "-t", "=" + self.name(key)).returncode == 0

    def pane_states(self):
        result = self.call("list-panes", "-a",
                           "-F", "#{session_name}\t#{pane_id}\t#{pane_height}\t#{pane_in_mode}\t#{pane_dead}")
        if result.returncode:
            return {}
        names, args = {}, []
        for line in result.stdout.splitlines():
            fields = line.split("\t")
            if len(fields) != 5:
                continue
            name, pane, height, in_mode, dead = fields
            if (not name.startswith(self.prefix) or in_mode != "0" or dead != "0"
                    or not re.fullmatch(r"%[0-9]+", pane) or not height.isdecimal()):
                continue
            names[pane] = name
            if args:
                args.append(";")
            args.extend(("display-message", "-p", "-t", pane, PANE_BOUNDARY + "#{pane_id}", ";",
                         "capture-pane", "-p", "-t", pane, "-S", str(max(0, int(height) - 24))))
        if not args:
            return {}
        result = self.call(*args)
        frames = re.split(rf"(?m)^{PANE_BOUNDARY}(%[0-9]+)\n", result.stdout)
        states = {}
        for pane, screen in zip(frames[1::2], frames[2::2]):
            if pane in names and (status := pane_status(screen)):
                name = names[pane]
                if states.get(name) != "waiting":
                    states[name] = status
        return states

    def start(self, key, cwd, command, *, pr=None):
        args = ["new-session", "-d", "-s", self.name(key), "-n", "codex", "-c", str(cwd)]
        # An existing tmux server has its own environment. Pass the LaunchAgent's
        # executable search path so the native CLI has the same tools when detached.
        env = {**ENV, "PATH": os.environ.get("PATH", os.defpath)}
        if home := os.environ.get("CODEX_HOME"):
            env["CODEX_HOME"] = home
        if pr:
            env["AGENT_MANAGER_PR"] = pr_key(pr)
        for name, value in env.items():
            args += ["-e", f"{name}={value}"]
        result = self.call(*args, *command)
        if result.returncode:
            if self.has(key):
                return  # Lost a creation race; there is already a session.
            raise Error("tmux: " + result.stderr.strip())
        if pr:
            self.bind_pr_keys()

    def bind_pr_keys(self):
        script = Path(__file__).resolve().parent.parent / "agent-manager"
        shell = shlex.join([sys.executable, str(script), "pr", "--pane", "#{pane_id}"])
        guard = "#{&&:#{m:agm-*,#{session_name}},#{AGENT_MANAGER_PR}}"
        for key in ("g", "G"):
            if self.call("list-keys", "-T", "prefix", key).returncode != 0:
                self.call("bind-key", "-T", "prefix", key, "if-shell", "-F", guard,
                          "run-shell -b " + shlex.quote(shell))

    def pr_link(self, pane):
        if not pane or not re.fullmatch(r"%[0-9]+", pane):
            raise Error("Run this inside an Agent Manager PR pane")
        res = self.call("display-message", "-p", "-t", pane, "#{session_name}\t#{AGENT_MANAGER_PR}")
        name, _, key = res.stdout.rstrip("\n").partition("\t")
        if res.returncode or not name.startswith("agm-") or not key:
            raise Error("No PR attached to this Agent Manager pane")
        return pr_url(pr_key(key))

    def attach(self, key):
        if "#" in key:
            self.bind_pr_keys()
        # tmux itself switches clients when attach-session is called inside tmux.
        result = self.call("attach-session", "-t", "=" + self.name(key), live=True)
        if result.returncode:
            raise Error("Could not attach to Codex; check the inbox and try again")

    def close_detached(self, key):
        target = "=" + self.name(key)
        self.call("if-shell", "-F", "-t", target + ":", "#{==:#{session_attached},0}",
                  f"kill-session -t {target}")

    def close(self, key):
        result = self.call("kill-session", "-t", "=" + self.name(key))
        if result.returncode:
            message = result.stderr.strip()
            if (message.startswith(("can't find session:", "no server running on "))
                    or (message.startswith("error connecting to ") and message.endswith("(No such file or directory)"))):
                return
            raise Error("tmux: " + message)
