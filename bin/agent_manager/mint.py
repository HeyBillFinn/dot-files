"""Mint task provisioning and attachment through the supported pay and SSH clients."""
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import threading
import time
from urllib.parse import quote, urlsplit

from .local_checkout import MINT
from .providers import Error, binary, fingerprint, run


STOPPED = {"stopped", "ec2stopped"}
HOSTNAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}\Z")
QA_PROXY = "devboxproxy.qa.corp.stripe.com"
PROD_PROXY = "devboxproxy.corp.stripe.com"


def box_link(box):
    value = box.get("go_dev_url") or ""
    url = urlsplit(value)
    if url.scheme == "https" and url.hostname in ("go", QA_PROXY, PROD_PROXY):
        return value
    return None


def minion_link(box):
    host = {"qa": QA_PROXY, "prod": PROD_PROXY, "production": PROD_PROXY}.get(box.get("env"))
    if host and box.get("user") and box.get("name"):
        owner, name = (quote(box[field], safe="") for field in ("user", "name"))
        return f"https://{host}/{owner}/devbox/{name}/repositories/mint"
    return box_link(box)


class Mint:
    def __init__(self, home, pay=None, ssh=None):
        self.home, self.pay, self.ssh = home, pay, ssh
        self.socket = Path("/tmp") / f"agm-mint-{os.getuid()}-{fingerprint(str(home))[:10]}"
        self._box_lock = threading.Lock()
        self._boxes = {}
        self._fresh_until = 0

    def boxes(self):
        with self._box_lock:
            if time.monotonic() < self._fresh_until:
                return self._boxes
            raw = run([self.pay or binary("pay"), "box", "list", "--raw"], data=b"", timeout=35)
            try:
                self._boxes = {item["name"]: item for item in json.loads(raw)}
            except (KeyError, TypeError, ValueError) as exc:
                raise Error("pay did not return a devbox list") from exc
            self._fresh_until = time.monotonic() + 5
            return self._boxes

    def provision(self, name, branch, *, prompt=None):
        pay = self.pay or binary("pay")
        args = [pay, "remote", "new", name, f"--repo={MINT}:{branch}",
                "--workspace=pay-server", "--default", "--skip-confirm", "--ide=none"]
        try:
            if prompt is None:
                run(args, data=b"", timeout=1200)
            else:
                # Avoid putting the Minion prompt in the command line or a browser URL.
                with tempfile.NamedTemporaryFile(mode="w", dir=self.home, prefix="minion-", encoding="utf-8") as task:
                    task.write(prompt)
                    task.flush()
                    run([*args, "--agent=codex", "--prompt-file", task.name], data=b"", timeout=1200)
        finally:
            with self._box_lock:
                self._fresh_until = 0

    def wake(self, name):
        run([self.pay or binary("pay"), "box", "start", name], data=b"", timeout=300)

    def command(self, box, args, *, live=False):
        host = box.get("host") or ""
        if not HOSTNAME.fullmatch(host):
            raise Error("The devbox does not have an SSH host yet")
        self.socket.mkdir(mode=0o700, exist_ok=True)
        if (self.socket.is_symlink() or self.socket.stat().st_uid != os.getuid()
                or self.socket.stat().st_mode & 0o077):
            raise Error("Unsafe SSH control socket directory")
        options = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "ControlMaster=auto",
                   "-o", "ControlPersist=10m", "-o", f"ControlPath={self.socket}/%C",
                   "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2",
                   "-o", "SendEnv=DEVBOX_SSH_NO_UPDATE_ACCESS"]
        return [self.ssh or binary("ssh"), *options, "-tt" if live else "-T", host, shlex.join(args)]

    def worker(self, box, action, key, **params):
        helper = Path(__file__).with_name("mint_worker.py").read_text()
        request = json.dumps(dict(action=action, key=key, worker=helper if action == "start" else None, **params))
        command = self.command(box, ["python3", "-"])
        env = (dict(os.environ, DEVBOX_SSH_NO_UPDATE_ACCESS="agent-manager-status")
               if action in ("status", "retire") else None)
        result = run(command, data=(f"REQUEST = {request!r}\n" + helper).encode(),
                     timeout=180 if action == "start" else 25, env=env)
        try:
            return json.loads(result)
        except ValueError as exc:
            raise Error("The devbox did not return Agent Manager status") from exc

    def attach(self, box, key):
        command = self.command(box, ["tmux", "-L", "agent-manager-mint", "attach-session",
                                     "-t", "=agm-" + key], live=True)
        if subprocess.run(command).returncode:
            raise Error("Could not attach to remote Codex; press r to refresh its status")
