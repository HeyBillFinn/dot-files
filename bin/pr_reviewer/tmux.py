"""The default tmux server holds detached native Codex sessions."""
import os
import subprocess

from .codex import ENV
from .providers import Error, binary, fingerprint
from .store import slug


class Tmux:
    def __init__(self, home, executable=None):
        self.executable = executable or binary("tmux")
        self.prefix = "prr-" + fingerprint(str(home))[:8] + "-"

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

    def start(self, key, cwd, command):
        args = ["new-session", "-d", "-s", self.name(key), "-n", "codex", "-c", str(cwd)]
        # An existing tmux server has its own environment. Pass the LaunchAgent's
        # executable search path so the native CLI has the same tools when detached.
        for name, value in {**ENV, "PATH": os.environ.get("PATH", os.defpath)}.items():
            args += ["-e", f"{name}={value}"]
        result = self.call(*args, *command)
        if result.returncode:
            if self.has(key):
                return  # Lost a creation race; there is already a session.
            raise Error("tmux: " + result.stderr.strip())

    def attach(self, key):
        # tmux itself switches clients when attach-session is called inside tmux.
        result = self.call("attach-session", "-t", "=" + self.name(key), live=True)
        if result.returncode:
            raise Error("Could not attach to PR chat; check the inbox and try again")

    def close_detached(self, key):
        target = "=" + self.name(key)
        self.call("if-shell", "-F", "-t", target + ":", "#{==:#{session_attached},0}",
                  f"kill-session -t {target}")
