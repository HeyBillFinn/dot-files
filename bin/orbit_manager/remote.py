"""Manage only the devboxes and tmux sessions recorded in our own index."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess

from .providers import Error, binary, fingerprint, run

BOX = re.compile(r"[a-z][a-z0-9-]{0,45}\Z")
HOST = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}\Z")
REPO = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*/[a-zA-Z0-9][a-zA-Z0-9_.-]*\Z")
STOPPED = {"stopped", "ec2stopped"}


class Remote:
    def __init__(self, home, *, pay=None, ssh=None):
        self.pay = pay or binary("pay")
        self.ssh = ssh or binary("ssh")
        self.control = Path("/tmp") / f"orbm-{os.getuid()}-{fingerprint(str(home))[:10]}"

    def boxes(self):
        raw = run([self.pay, "box", "list", "--raw"], data=b"", timeout=45)
        try:
            boxes = json.loads(raw)
        except ValueError as exc:
            raise Error("pay box list did not return JSON") from exc
        if not isinstance(boxes, list):
            raise Error("pay box list returned an unexpected response")
        return {box["name"]: box for box in boxes if isinstance(box, dict) and box.get("name")}

    def provision(self, box, repo, branch):
        if not BOX.fullmatch(box) or not REPO.fullmatch(repo):
            raise Error("Invalid devbox name or repository")
        args = [self.pay, "remote", "new", box, f"--repo={repo}:{branch}", "--default", "--skip-confirm",
                "--ide=none"]
        if repo == "stripe-internal/mint":
            args.append("--workspace=pay-server")
        run(args, data=b"", timeout=1200)

    def wake(self, box):
        if not BOX.fullmatch(box):
            raise Error("Invalid devbox name")
        run([self.pay, "box", "start", box], data=b"", timeout=360)

    def command(self, box, args, *, live=False, background=False):
        host = box.get("host") or ""
        if not HOST.fullmatch(host):
            raise Error("Devbox does not have a valid SSH host yet")
        self.control.mkdir(mode=0o700, exist_ok=True)
        if (self.control.is_symlink() or self.control.stat().st_uid != os.getuid()
                or self.control.stat().st_mode & 0o077):
            raise Error(f"Unsafe SSH socket directory: {self.control}")
        # Use the normal devbox SSH configuration installed by pay.
        options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
                   "-o", "ControlMaster=auto", "-o", "ControlPersist=10m",
                   "-o", f"ControlPath={self.control}/%C", "-o", "ServerAliveInterval=10",
                   "-o", "ServerAliveCountMax=2"]
        if background:
            options += ["-o", "SetEnv=DEVBOX_SSH_NO_UPDATE_ACCESS=orbit-manager-status"]
        return [self.ssh, *options, *(["-tt"] if live else ["-T"]), host, shlex.join(args)]

    def call(self, box, action, *, background=False, **params):
        source = Path(__file__).with_name("remote_worker.py").read_text()
        if action == "start":
            params["worker"] = source
        request = json.dumps(dict(action=action, **params), ensure_ascii=True)
        script = f"REQUEST = {request!r}\n" + source
        result = run(self.command(box, ["python3", "-"], background=background),
                     data=script.encode(), timeout=300 if action == "start" else 35)
        try:
            return json.loads(result)
        except ValueError as exc:
            raise Error("Devbox did not return Orbit Manager status") from exc

    def attach(self, box, key):
        result = subprocess.run(self.command(box, ["tmux", "-L", "orbit-manager", "attach-session",
                                                  "-t", "=orbm-" + key], live=True))
        if result.returncode:
            raise Error("Could not attach to the pane. Press r to refresh, then try again.")
