"""Remote helper sent over SSH as Python source. No install or local shell eval."""
from contextlib import contextmanager, suppress
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time

HOME = Path.home()
ROOT = HOME / ".local/state/orbit-manager"
KEY = re.compile(r"[a-f0-9]{32}\Z")
THREAD = re.compile(r"[a-f0-9-]{36}\Z")
TMUX = ["tmux", "-L", "orbit-manager", "-f", "/dev/null"]


def invoke(args, *, cwd=None, check=True):
    return subprocess.run(args, cwd=cwd, text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          check=check, timeout=12)


def location(key):
    if not KEY.fullmatch(key):
        raise ValueError("Invalid remote session key")
    return ROOT / key


def load(key):
    try:
        return json.loads((location(key) / "session.json").read_text())
    except FileNotFoundError:
        return {}


def save(key, row):
    target = location(key) / "session.json"
    with tempfile.NamedTemporaryFile(mode="w", dir=target.parent, delete=False) as f:
        temp = Path(f.name)
        try:
            json.dump(row, f)
            f.close()
            temp.replace(target)
        finally:
            temp.unlink(missing_ok=True)


def tmux(*args, check=False):
    return invoke([*TMUX, *args], check=check)


def target(key):
    return "=orbm-" + key


@contextmanager
def lock(directory):
    with (directory / "launch.lock").open("a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def checkout(repo, branch, head, existing=False):
    name = repo.split("/")[-1]
    path = Path("/pay/src") if repo.casefold() == "stripe-internal/mint" else HOME / "stripe" / name
    if not path.is_dir():
        path = HOME / "stripe" / name
    def git(*args, timeout=12):
        result = subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(path), *args],
                                capture_output=True, text=True, timeout=timeout)
        if result.returncode:
            raise ValueError(result.stderr.strip() or "Git could not verify the primary checkout")
        return result.stdout.strip()
    top = Path(git("rev-parse", "--show-toplevel"))
    if top.resolve() != path.resolve():
        raise ValueError(f"{path} isn't the primary checkout for {repo}")
    url = git("remote", "get-url", "origin")
    if not re.fullmatch(r"(?:(?:https|ssh)://(?:[^/]+@)?git\.corp\.stripe\.com/|"
                        r"[^@]+@git\.corp\.stripe\.com:)" + re.escape(repo) + r"(?:\.git)?/?", url, re.I):
        raise ValueError(f"The devbox checkout does not belong to {repo}")
    actual = git("branch", "--show-current")
    if actual != branch:
        raise ValueError(f"Expected branch {branch}; the devbox is on {actual or 'detached HEAD'}")
    if not existing and head and git("rev-parse", "HEAD") != head:
        if git("status", "--porcelain"):
            raise ValueError("The devbox checkout has local changes; it was not updated")
        git("fetch", "--no-tags", "origin", "refs/heads/" + branch, timeout=120)
        if git("rev-parse", "FETCH_HEAD") != head:
            raise ValueError("The PR head changed during checkout; retry the session")
        git("merge", "--ff-only", "--", head, timeout=120)
        if git("rev-parse", "HEAD") != head:
            raise ValueError("The devbox branch contains local commits; it was not reset")
    return str(top)


def activity(thread):
    if not thread or not THREAD.fullmatch(thread):
        return {}
    home = Path(os.environ.get("CODEX_HOME") or HOME / ".codex")
    # Filename is the exact thread ID, not a workspace or modification-time match.
    paths = list((home / "sessions").glob(f"*/*/*/rollout-*-{thread}.jsonl"))
    if not paths:
        return {}
    last, active, trigger = None, None, None
    try:
        with paths[0].open("rb") as f:
            size = f.seek(0, 2)
            f.seek(max(0, size - 512 * 1024))
            if size > 512 * 1024:
                f.readline()
            for line in f:
                if not any(token in line for token in (b'"task_started"', b'"task_complete"', b'"turn_aborted"',
                                                        b'"UserMessage"', b'"AgentMessage"')):
                    continue
                with suppress(ValueError, AttributeError):
                    value = json.loads(line)
                    if value.get("type") != "event_msg":
                        continue
                    msg = value.get("payload") or {}
                    kind, turn = msg.get("type"), msg.get("turn_id")
                    if not turn:
                        continue
                    if kind == "task_started":
                        active, trigger = turn, (msg.get("turn_attribution") or {}).get("turn_trigger")
                        if trigger != "user":
                            continue
                    elif kind == "item_completed":
                        item = msg.get("item") or {}
                        if item.get("type") == "UserMessage" and item.get("client_id"):
                            if active == turn and trigger not in (None, "user"):
                                continue
                            active, trigger = turn, "user"
                        elif not (item.get("type") == "AgentMessage" and active == turn and trigger == "user"):
                            continue
                    elif kind in ("task_complete", "turn_aborted") and active == turn and trigger == "user":
                        active, trigger = None, None
                    else:
                        continue
                    last = value.get("timestamp") or last
    except OSError:
        pass
    return {"chat_at": last, "busy": trigger == "user"}


def pane_status(screen):
    lines = [line.strip().casefold() for line in screen.splitlines() if line.strip()]
    footer = " ".join(lines[-4:])
    if ("press enter to confirm" in footer and "esc to cancel" in footer
            and any(option in " ".join(lines[-16:]) for option in ("yes, proceed", "allow once",
                   "allow for this session", "no, and tell codex", "don't ask again"))):
        return "Waiting"
    if ("to submit answer" in footer or "submit with unanswered questions?" in footer
            or ("prev question" in footer and "next question" in footer)):
        return "Waiting"
    if "esc to interrupt" in footer or "reviewing approval" in footer:
        return "Working"
    return None


def status(key, *, in_tmux=None):
    row = load(key)
    info = activity(row.get("thread"))
    if in_tmux is None:
        in_tmux = tmux("has-session", "-t", target(key)).returncode == 0
    error = row.get("error")
    if not in_tmux and row.get("prompt_handed_off") and not info.get("chat_at") and not error:
        error = "Codex did not confirm the initial message. It is available in Details."
    if error and not in_tmux:
        state = "Error"
    elif row.get("phase") == "preparing" and in_tmux:
        state = "Starting"
    elif in_tmux:
        capture = tmux("capture-pane", "-p", "-t", target(key) + ":")
        state = pane_status(capture.stdout) or ("Working" if info.get("busy") else "Ready")
    else:
        state = "Saved" if row.get("thread") else "Offline"
    return {"status": state, "thread": row.get("thread"), "chat_at": info.get("chat_at"), "error": error}


def start(request):
    key = request["key"]
    directory = location(key)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError("Unexpected remote workspace symlink")
    with lock(directory):
        if tmux("has-session", "-t", target(key)).returncode == 0:
            return status(key, in_tmux=True)
        row = load(key)
        saved = bool(row)
        if not saved:
            row = {field: request.get(field) for field in ("prompt", "instructions", "seed_prompt", "repo",
                                                          "branch", "head", "shared")}
        row["cwd"] = checkout(row["repo"], row["branch"], request.get("head"),
                              existing=bool(row.get("thread") or row["shared"]))
        if not shutil.which("codex"):
            raise ValueError("Codex is not installed on the devbox")
        row.update(error=None, phase="preparing")
        save(key, row)
        script = directory / "worker.py"
        script.write_text(request["source"])
        cmd = shlex.join([sys.executable, str(script), key])
        name = "orbm-" + key
        result = tmux("new-session", "-d", "-P", "-F", "#{session_name}", "-s", name,
                      "-n", "codex", "-c", row["cwd"], "exec " + cmd)
        if result.returncode or result.stdout.strip() != name:
            raise RuntimeError(result.stderr.strip() or "tmux did not confirm the session")
        return {"status": "Starting", "thread": row.get("thread")}


def launch(key):
    row = load(key)
    try:
        if not row.get("thread") or not row.get("seeded"):
            cmd = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", "read-only",
                   "-c", 'approval_policy="never"', "-c", 'features.plugins=false',
                   "-c", 'features.apps=false', "-c", 'mcp_servers={}',
                   "-c", "developer_instructions=" + json.dumps(
                       "Use only the supplied text for this first turn. Do not run tools or edit anything.")]
            if row.get("thread"):
                cmd += ["resume", row["thread"]]
            # stdin keeps the initial prompt out of the process arguments.
            try:
                proc = subprocess.run([*cmd, "-"], input=row["seed_prompt"] or "Confirm readiness in one sentence.",
                                      text=True, stdout=subprocess.PIPE, timeout=240)
                output, returncode = proc.stdout, proc.returncode
            except subprocess.TimeoutExpired as exc:
                output, returncode = (exc.stdout or b"").decode(errors="replace"), 1
            for line in output.splitlines():
                with suppress(ValueError, AttributeError):
                    event = json.loads(line)
                    thread = event.get("thread_id")
                    if event.get("type") == "thread.started" and isinstance(thread, str) and THREAD.fullmatch(thread):
                        if row.get("thread") not in (None, thread):
                            raise RuntimeError("Codex returned a different thread")
                        row["thread"] = thread
                        save(key, row)
            if returncode or not row.get("thread"):
                raise RuntimeError("Codex did not finish the warm-up")
            row["seeded"] = True
            row.pop("seed_prompt", None)
        command = ["codex", "resume", row["thread"], "-C", row["cwd"], "--sandbox", "workspace-write",
                   "--ask-for-approval", "on-request", "-c", 'approvals_reviewer="auto_review"',
                   "-c", "developer_instructions=" + json.dumps(row.get("instructions") or "")]
        if row.get("prompt"):
            command += ["--", row["prompt"]]
        row.update(phase="running", error=None)
        # Only an exec failure may trigger a retry of the user's initial message.
        pending = row.pop("prompt", None)
        if pending:
            row["prompt_handed_off"] = True
        save(key, row)
        try:
            os.execvp(command[0], command)
        except OSError:
            row["prompt"] = pending
            if pending:
                row["prompt_handed_off"] = False
            raise
    except Exception as exc:
        row["error"] = str(exc)
        save(key, row)
        raise


def rpc(request):
    action = request["action"]
    if action == "snapshot":
        listed = tmux("list-sessions", "-F", "#{session_name}")
        names = set(listed.stdout.splitlines())
        return {key: status(key, in_tmux="orbm-" + key in names) for key in request["keys"]}
    if action == "start":
        return start(request)
    if action == "retire":
        key = request["key"]
        location(key)
        result = tmux("kill-session", "-t", target(key))
        if result.returncode and not any(text in result.stderr for text in (
                "can't find session", "no server running", "No such file or directory")):
            raise RuntimeError(result.stderr.strip())
        return {}
    raise ValueError("Unknown devbox request")


if __name__ == "__main__":
    os.umask(0o077)
    os.environ["PATH"] = f"{HOME}/.local/bin:{HOME}/bin:/usr/local/bin:" + os.environ.get("PATH", os.defpath)
    try:
        if "REQUEST" in globals():
            request = json.loads(REQUEST)
            if request["action"] == "start":
                # The RPC stdin also carries the helper to persist in the pane.
                request["source"] = request.pop("worker")
            print(json.dumps(rpc(request)))
        else:
            launch(sys.argv[1])
    except Exception as exc:
        print(f"Orbit Manager: {exc}", file=sys.stderr)
        raise SystemExit(1)
