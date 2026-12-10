"""PR Reviewer commands and per-user LaunchAgent setup."""
import argparse
import logging
import os
import plistlib
import signal
import subprocess
import sys
from pathlib import Path

from .codex import Codex
from .engine import CADENCE, Engine
from .providers import SHA, CodeReview, Error, GitHub, binary, pr_key
from .store import ROOT, Store
from .tmux import Tmux
from .tui import details, poll, ui
from .workspace import HeadChanged, Workspace

LABEL = "com.stripe.personal.pr-reviewer"
SCRIPT = Path(__file__).resolve().parent.parent / "pr-reviewer"


def launch_path():
    return Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")


def launchctl(*args):
    result = subprocess.run(["/bin/launchctl", *args], text=True, capture_output=True)
    if result.returncode:
        raise Error(result.stderr.strip() or f"launchctl exited {result.returncode}")


def install(store, user):
    dest = launch_path()
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        raise Error(f"{dest} is already installed; uninstall before reinstalling")
    paths = [p for p in os.environ.get("PATH", "").split(":") if p.startswith("/")]
    for directory in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if directory not in paths:
            paths.append(directory)
    env = {"PATH": ":".join(paths), "GIT_TERMINAL_PROMPT": "0"}
    for name in ("TMUX_TMPDIR", "CODEX_HOME"):
        if os.environ.get(name):
            env[name] = os.environ[name]
    plist = {
        "Label": LABEL, "ProgramArguments": [sys.executable, str(SCRIPT), "--state",
                                            str(store.home), "--user", user, "serve"],
        "KeepAlive": True, "ThrottleInterval": 30, "EnvironmentVariables": env,
        "StandardOutPath": str(store.home / "service.log"),
        "StandardErrorPath": str(store.home / "service.log"),
    }
    with dest.open("xb") as f:
        plistlib.dump(plist, f)
    try:
        launchctl("bootstrap", f"gui/{os.getuid()}", str(dest))
    except Error:
        dest.unlink()
        raise
    print(f"Installed {dest}")


def parser():
    p = argparse.ArgumentParser(prog="pr-reviewer")
    p.add_argument("--state", type=Path, default=ROOT)
    p.add_argument("--user", default=os.environ.get("USER") or os.environ.get("LOGNAME"))
    cmds = p.add_subparsers(dest="command")
    for action in ("serve", "status", "install", "uninstall", "doctor"):
        cmds.add_parser(action)
    scan = cmds.add_parser("scan")
    scan.add_argument("queue", choices=(*CADENCE, "all"), default="all", nargs="?")
    scan.add_argument("--foreground", action="store_true",
                      help="refresh context with the service stopped, without starting Codex")
    for action in ("show", "open"):
        cmds.add_parser(action).add_argument("pr", help="PR URL or owner/repo#number")
    source = cmds.add_parser("source", help="inspect source at the current GitHub PR head")
    source.add_argument("pr")
    source.add_argument("action", metavar="{list,read,search}")
    source.add_argument("value", nargs="?")
    source.add_argument("legacy_value", nargs="?", help=argparse.SUPPRESS)
    source.add_argument("--cached", action="store_true", help="use the last synced head without network access")
    source.add_argument("--start", type=int, default=1)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return dispatch(args)
    except KeyboardInterrupt:
        return 130
    except (Error, OSError, ValueError) as exc:
        print(f"pr-reviewer: {exc}", file=sys.stderr)
        return 1


def binaries():
    for name in ("git", "gh", "sc-curl", "tmux", "codex"):
        binary(name)


def source(args):
    key = pr_key(args.pr)
    action, value, cached = args.action, args.value, args.cached
    # Older read-only chats still issue the offline form with a positional SHA.
    if SHA.fullmatch(action):
        action, value, cached = value, args.legacy_value, True
    elif args.legacy_value is not None:
        raise Error("Expected at most one path or search term")
    if action not in ("list", "read", "search"):
        raise Error("Use list, read, or search")
    workspace = Workspace(args.state.expanduser().absolute())
    if cached:
        head = workspace.cached_head(key)
        print(f"Using last synced GitHub head {head}", file=sys.stderr)
    else:
        for attempt in range(2):
            try:
                pr = GitHub().pr(key)
            except Error as exc:
                raise Error(f"Could not check the GitHub PR head (use --cached for offline reads): {exc}") from exc
            head = pr["head"]
            if workspace.has(key, head):
                break
            try:
                workspace.cache(Store(workspace.home), key, pr, publish=False)
                break
            except HeadChanged:
                if attempt:
                    raise
    print(workspace.source(key, head, action, "." if value is None else value, args.start))
    return 0


def dispatch(args):
    os.umask(0o077)
    cmd = args.command
    if cmd == "doctor":
        binaries()
        print("Git, GitHub CLI, sc-curl, tmux, and Codex found")
        return 0
    if cmd == "uninstall":
        dest = launch_path()
        if dest.exists():
            launchctl("bootout", f"gui/{os.getuid()}", str(dest))
            dest.unlink()
        return 0
    if cmd == "source":
        return source(args)

    store = Store(args.state)
    workspace = Workspace(store.home)
    if cmd == "show":
        row = store.one(pr_key(args.pr))
        if not row:
            raise Error("PR was not found in the inbox")
        print(details(store, workspace, row))
        return 0
    if cmd == "status":
        tmux = Tmux(store.home)
        sessions = tmux.sessions()
        for queue in CADENCE:
            rows = store.rows(queue)
            warm = sum(tmux.name(row["key"]) in sessions for row in rows)
            errors = sum(bool(row["chat_error"]) for row in rows)
            print(f"{queue}: {warm}/{len(rows)} warm, {errors} errors · {poll(store, queue)}")
        return 0
    if cmd == "scan" and not args.foreground:
        for queue in CADENCE if args.queue == "all" else [args.queue]:
            store.set("scan:" + queue, True)
        return 0

    user = args.user
    if not user or not user.replace("-", "").replace("_", "").isalnum():
        raise Error("Set --user to your GitHub Enterprise login")
    if cmd == "install":
        binaries()
        install(store, user)
        return 0
    if cmd in (None, "open") and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise Error("Opening the inbox or a Codex chat requires a terminal")

    tmux = Tmux(store.home)
    if cmd in ("serve", "scan"):
        providers = GitHub(), CodeReview()
    else:
        providers = None, None
    engine = Engine(store, *providers, Codex(), tmux, user)
    if cmd == "serve":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        signal.signal(signal.SIGTERM, lambda *_: engine.stop.set())
        signal.signal(signal.SIGINT, lambda *_: engine.stop.set())
        engine.serve()
    elif cmd == "scan":
        with store.lock("service"):
            ok = True
            for queue in CADENCE if args.queue == "all" else [args.queue]:
                scanned = engine.scan(queue)
                print(f"{queue}: {len(store.rows(queue))} PRs · {poll(store, queue)}")
                ok = ok and scanned
            return 0 if ok else 1
    elif cmd == "open":
        engine.attach(pr_key(args.pr))
    else:
        ui(store, workspace, tmux, engine.attach)
    return 0
