"""Standalone worker for an interactive Codex pane on a Mint devbox."""
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile

ROOT = Path.home() / ".local/state/agent-manager-mint"
TMUX = ["tmux", "-L", "agent-manager-mint", "-f", "/dev/null"]
KEY = re.compile(r"session-[0-9a-f]{32}\Z")
THREAD = re.compile(r"[0-9a-f-]{36}\Z")
PR_URL = re.compile(r"https://git\.corp\.stripe\.com/stripe-internal/mint/pull/[0-9]+\Z")


def command(args, *, timeout=15):
    return subprocess.run(args, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def place(key):
    if not KEY.fullmatch(key):
        raise ValueError("Invalid session key")
    return ROOT / key


def load(key):
    try:
        return json.loads((place(key) / "session.json").read_text())
    except FileNotFoundError:
        return {}


def save(key, row):
    path = place(key)
    with tempfile.NamedTemporaryFile(mode="w", dir=path, delete=False) as file:
        temp = Path(file.name)
        try:
            json.dump(row, file)
            file.close()
            temp.replace(path / "session.json")
        finally:
            temp.unlink(missing_ok=True)


def verify(branch, head):
    path = Path("/pay/src")
    if not path.is_dir():
        path = Path.home() / "stripe/mint"

    def git(*args, timeout=15):
        result = command(["git", "-c", "core.fsmonitor=false", "-C", str(path), *args], timeout=timeout)
        if result.returncode:
            raise ValueError(result.stderr.strip())
        return result.stdout.strip()

    top = Path(git("rev-parse", "--show-toplevel")).resolve()
    common = Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).resolve()
    if top != path.resolve() or common != Path(git("rev-parse", "--absolute-git-dir")).resolve():
        raise ValueError("This is not the primary Mint checkout")
    origin = git("remote", "get-url", "origin")
    if not re.fullmatch(r"(?:(?:https|ssh)://(?:[^/]+@)?git\.corp\.stripe\.com/|"
                        r"[^@]+@git\.corp\.stripe\.com:)stripe-internal/mint(?:\.git)?/?", origin, re.I):
        raise ValueError("The checkout origin does not match Mint")
    if git("branch", "--show-current") != branch:
        raise ValueError(f"The devbox primary checkout must be on {branch}")
    if head and git("rev-parse", "HEAD") != head:
        if git("status", "--porcelain"):
            raise ValueError("The Mint checkout has local changes; it was not updated")
        git("fetch", "--no-tags", "origin", "refs/heads/" + branch, timeout=110)
        if git("rev-parse", "FETCH_HEAD") != head:
            raise ValueError("The PR head changed while preparing the Mint checkout")
        git("merge", "--ff-only", "--", head, timeout=40)
        if git("rev-parse", "HEAD") != head:
            raise ValueError("The Mint checkout contains local commits; it was not reset")
    return str(top)


def tmux(*args):
    return command([*TMUX, *args])


def target(key):
    return "=agm-" + key


def activity(thread):
    if not thread or not THREAD.fullmatch(thread):
        return None
    home = Path(os.environ.get("CODEX_HOME") or (Path.home() / ".codex"))
    for path in (home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl"):
        with path.open("rb") as file:
            length = file.seek(0, 2)
            file.seek(max(0, length - 256 * 1024))
            if length > 256 * 1024:
                file.readline()
            stamp = None
            for line in file:
                if b'"UserMessage"' in line or b'"task_started"' in line:
                    with contextlib.suppress(ValueError, AttributeError):
                        event = json.loads(line)
                        item = event.get("payload", {})
                        if (event.get("type") == "event_msg"
                                and ((item.get("turn_attribution") or {}).get("turn_trigger") == "user"
                                     or (item.get("item") or {}).get("client_id"))):
                            stamp = event.get("timestamp") or stamp
            return stamp
    return None


def status(key):
    row = load(key)
    live = tmux("has-session", "-t", target(key)).returncode == 0
    if not live:
        state = "Error" if row.get("error") else "Saved" if row.get("thread") else "Offline"
    elif not row.get("seeded"):
        state = "Warming"
    else:
        screen = tmux("capture-pane", "-p", "-t", target(key) + ":").stdout.casefold().splitlines()
        lines = [line.strip() for line in screen if line.strip()]
        footer = " ".join(lines[-4:])
        menu = " ".join(lines[-16:])
        state = ("Waiting" if (("press enter to confirm" in footer and "esc to cancel" in footer
                                and any(text in menu for text in ("yes, proceed", "allow once", "don't ask again")))
                               or "to submit answer" in footer) else
                 "Working" if "esc to interrupt" in footer or "reviewing approval" in footer else "Ready")
    return dict(status=state, thread=row.get("thread"), chat_at=activity(row.get("thread")), error=row.get("error"),
                cwd=row.get("cwd"))


def start(request):
    key = request["key"]
    path = place(key)
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise ValueError("Invalid remote session directory")
    with (path / "launch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if tmux("has-session", "-t", target(key)).returncode == 0:
            return status(key)
        row = load(key)
        row["cwd"] = verify(request["branch"], None if row.get("thread") else request["head"])
        if not PR_URL.fullmatch(request["pr"]):
            raise ValueError("Invalid Mint PR URL")
        row.update(prompt=request["prompt"], instructions=request["instructions"], error=None)
        save(key, row)
        helper = path / "worker.py"
        helper.write_text(request["worker"])
        args = shlex.join([sys.executable, str(helper), key])
        name = "agm-" + key
        result = tmux("new-session", "-d", "-P", "-F", "#{session_name}", "-s", name,
                      "-n", "codex", "-c", row["cwd"], "exec " + args)
        if result.returncode or result.stdout.strip() != name:
            raise RuntimeError(result.stderr.strip() or "tmux did not start Codex")
        tmux("set-option", "-t", target(key), "status-right-length", "100")
        tmux("set-option", "-t", target(key), "status-right", request["pr"] + "  |  Ctrl+b d: inbox")
        return status(key)


def launch(key):
    row = load(key)
    try:
        if not row.get("seeded"):
            args = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
                    "-c", 'approval_policy="never"', "-c", "developer_instructions=" + json.dumps(
                        "Use only the supplied PR evidence. Do not run tools or edit anything."), "-c",
                    'features.plugins=false', "-c", 'features.apps=false', "-c", 'mcp_servers={}']
            if row.get("thread"):
                args += ["resume", row["thread"]]
            try:
                result = subprocess.run([*args, "-"], input=row["prompt"], text=True,
                                        stdout=subprocess.PIPE, cwd=place(key), timeout=180)
                output, code = result.stdout, result.returncode
            except subprocess.TimeoutExpired as exc:
                output, code = (exc.stdout or b"").decode(errors="replace"), 1
            for line in output.splitlines():
                with contextlib.suppress(ValueError, AttributeError):
                    event = json.loads(line)
                    candidate = event.get("thread_id") or ""
                    if event.get("type") == "thread.started" and THREAD.fullmatch(candidate):
                        if row.get("thread") not in (None, candidate):
                            raise RuntimeError("Codex resumed a different thread")
                        row["thread"] = candidate
                        save(key, row)
            if code or not row.get("thread"):
                raise RuntimeError("Codex could not prepare the PR brief on this devbox")
            row.update(seeded=True)
            row.pop("prompt", None)
            save(key, row)
        args = ["codex", "resume", row["thread"], "-C", row["cwd"], "--sandbox", "workspace-write",
                "--ask-for-approval", "on-request", "-c", 'approvals_reviewer="auto_review"',
                "-c", "developer_instructions=" + json.dumps(row["instructions"])]
        os.execvp(args[0], args)
    except Exception as exc:
        row["error"] = str(exc)
        save(key, row)
        raise


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["PATH"] = f"{Path.home()}/.local/bin:{Path.home()}/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)
    try:
        if "REQUEST" in globals():
            request = json.loads(REQUEST)
            key, action = request["key"], request["action"]
            place(key)
            if action == "start":
                reply = start(request)
            elif action == "retire":
                result = tmux("kill-session", "-t", target(key))
                if result.returncode and not any(msg in result.stderr for msg in
                                                 ("can't find session", "no server running", "No such file")):
                    raise RuntimeError(result.stderr.strip())
                reply = {}
            elif action == "status":
                reply = status(key)
            else:
                raise ValueError("Unknown Mint session operation")
            print(json.dumps(reply))
        else:
            launch(sys.argv[1])
    except Exception as exc:
        print(f"Agent Manager: {exc}", file=sys.stderr)
        raise SystemExit(1)
