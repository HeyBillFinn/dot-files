"""Agent Manager commands and per-user LaunchAgent setup."""
import argparse
import logging
import os
import plistlib
import signal
import sqlite3
import subprocess
import sys
from pathlib import Path

from .codex import Codex
from .engine import CADENCE, Engine
from .inbox import Inbox
from .inbox_store import MINT_EDIT_HINT, Tasks, is_mint_pr, linked_prs
from .providers import CodeReview, Error, GitHub, binary, pr_key
from .standalone import Standalone, title_for
from .store import ROOT, Store
from .tmux import Tmux
from .tui import details, poll, task_details, ui
from .workspace import HeadChanged, Workspace

LABEL = "com.stripe.personal.agent-manager"
SCANNER_VERSION = "inbox-22"
DOMAIN = f"gui/{os.getuid()}"
SCRIPT = Path(__file__).resolve().parent.parent / "agent-manager"


def launch_path():
    return Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")


def launchctl(*args, check=True):
    try:
        result = subprocess.run(["/bin/launchctl", *args], text=True, capture_output=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise Error(f"launchctl {args[0]} timed out") from exc
    if check and result.returncode:
        raise Error(result.stderr.strip() or f"launchctl exited {result.returncode}")
    return result


def scanner_user(user):
    if not user.replace("-", "").replace("_", "").isalnum():
        raise Error("Set --user to your GitHub Enterprise login")


def install(store, user, dest):
    scanner_user(user)
    binaries()
    dest.parent.mkdir(parents=True, exist_ok=True)
    paths = [p for p in os.environ.get("PATH", "").split(":") if p.startswith("/")]
    for directory in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"):
        if directory not in paths:
            paths.append(directory)
    env = {"PATH": ":".join(paths), "GIT_TERMINAL_PROMPT": "0", "AGENT_MANAGER_SCANNER": SCANNER_VERSION}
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
        launchctl("bootstrap", DOMAIN, str(dest))
    except (Error, OSError):
        dest.unlink()
        raise


def ensure_scanner(store, user):
    dest = launch_path()
    with store.lock("launch-agent", wait=True):
        if not dest.exists():
            install(store, user, dest)
        else:
            with dest.open("rb") as f:
                config = plistlib.load(f)
            program = config.get("ProgramArguments") if isinstance(config, dict) else None
            if not isinstance(program, list) or program[2:3] != ["--state"]:
                raise Error("LaunchAgent configuration has no state directory")
            if program[3:4] != [str(store.home)]:
                raise Error("LaunchAgent uses a different state directory")
            if config.get("EnvironmentVariables", {}).get("AGENT_MANAGER_SCANNER") != SCANNER_VERSION:
                if launchctl("print", f"{DOMAIN}/{LABEL}", check=False).returncode == 0:
                    launchctl("bootout", DOMAIN, str(dest))
                dest.unlink()
                install(store, user, dest)
                return dest
            if launchctl("print", f"{DOMAIN}/{LABEL}", check=False).returncode:
                launchctl("bootstrap", DOMAIN, str(dest))
    return dest


def parser():
    p = argparse.ArgumentParser(prog="agent-manager")
    p.add_argument("--state", type=Path, default=ROOT)
    p.add_argument("--user", default=os.environ.get("USER") or os.environ.get("LOGNAME"))
    cmds = p.add_subparsers(dest="command")
    for action in ("serve", "status", "install", "uninstall", "doctor", "sessions"):
        cmds.add_parser(action)
    scan = cmds.add_parser("scan")
    scan.add_argument("queue", choices=(*CADENCE, "all"), default="all", nargs="?")
    scan.add_argument("--foreground", action="store_true",
                      help="refresh context with the service stopped, without starting Codex")
    for action in ("show", "open"):
        cmds.add_parser(action).add_argument("target", help="session ID, PR URL, or owner/repo#number")
    cmds.add_parser("_prepare-session").add_argument("session")
    new = cmds.add_parser("new", help="create a session from a task prompt")
    new.add_argument("prompt", nargs="?", help="the first task to send to Codex")
    new.add_argument("--name")
    mode = new.add_mutually_exclusive_group()
    mode.add_argument("--repo", type=Path, help="use this local checkout instead of choosing one")
    mode.add_argument("--scratch", action="store_true", help="use a private directory without a Git worktree")
    new.add_argument("--no-open", action="store_true", help="create the workspace without opening Codex")
    rename = cmds.add_parser("rename", help="change the title shown for a session in Agent Manager")
    rename.add_argument("session")
    rename.add_argument("name")
    cmds.add_parser("edit", help="prepare an editable worktree for a PR conversation").add_argument("pr")
    cmds.add_parser("pr", help="open the PR attached to the current tmux pane").add_argument("--pane")
    source = cmds.add_parser("source", help="inspect source at the current GitHub PR head")
    source.add_argument("pr")
    source.add_argument("action", choices=("list", "read", "search"))
    source.add_argument("value", nargs="?", default=".")
    source.add_argument("--cached", action="store_true", help="use the last synced head without network access")
    source.add_argument("--start", type=int, default=1)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    try:
        return dispatch(args)
    except KeyboardInterrupt:
        return 130
    except sqlite3.DatabaseError as exc:
        path = args.state.expanduser().absolute() / "agent-manager.sqlite3"
        print(f"agent-manager: Could not read or update {path}: {exc}", file=sys.stderr)
        if (getattr(exc, "sqlite_errorname", "").startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB"))
                or "malformed" in str(exc) or "file is not a database" in str(exc)):
            print("Keep the state directory and any SQLite sidecar files for recovery.", file=sys.stderr)
        return 1
    except (Error, OSError, ValueError) as exc:
        print(f"agent-manager: {exc}", file=sys.stderr)
        return 1


def binaries():
    for name in ("git", "gh", "sc-curl", "codex", "tmux"):
        binary(name)


def source(args):
    key = pr_key(args.pr)
    workspace = Workspace(args.state.expanduser().absolute())
    if args.cached:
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
    print(workspace.source(key, head, args.action, args.value, args.start))
    return 0


def dispatch(args):
    os.umask(0o077)
    cmd = args.command
    if cmd == "doctor":
        binaries()
        print("Git, GitHub CLI, sc-curl, Codex, and tmux found")
        return 0
    if cmd == "uninstall":
        dest = launch_path()
        if dest.exists():
            launchctl("bootout", DOMAIN, str(dest))
            dest.unlink()
        return 0
    if cmd == "source":
        return source(args)
    if cmd == "pr":
        url = Tmux(args.state).pr_link(args.pane or os.environ.get("TMUX_PANE"))
        if subprocess.run(["/usr/bin/open", url]).returncode:
            raise Error("Could not open the PR in your browser")
        return 0

    store = Store(args.state)
    tasks = Tasks(store)
    workspace = Workspace(store.home)
    if cmd == "show":
        if args.target.startswith("session-"):
            title = store.session_title(args.target)
            if row := tasks.get(args.target):
                print("\n".join(block.text for block in task_details(row, title=title)))
            else:
                row = store.session(args.target)
                print(f"{title or row['title']}\nSession: {row['key']}\nWorkspace: {row['cwd']}\n"
                      f"Codex thread: {row['thread'] or 'not started'}")
            return 0
        row = store.one(pr_key(args.target))
        if not row:
            raise Error("PR was not found in the inbox")
        print(details(store, workspace, row))
        return 0
    if cmd == "sessions":
        closed = store.closed_sessions()
        titles = store.session_titles()
        for row in store.sessions():
            if row["key"] not in closed:
                print(f"{row['key']}\t{titles.get(row['key'], row['title'])}\t{row['cwd']}")
        for row in tasks.rows():
            if not row.get("archived_at"):
                print(f"{row['key']}\t{titles.get(row['key'], row['title'])}\t{row.get('cwd') or row['status']}")
        return 0
    if cmd == "rename":
        title = title_for(args.name)
        if not tasks.get(args.session):
            store.session(args.session)  # Validate older standalone session IDs too.
        store.set_session_title(args.session, title)
        return 0
    if cmd == "status":
        tmux = Tmux(store.home)
        try:
            sessions = tmux.sessions()
        except Error:
            sessions = {}
        closed = store.closed_sessions()
        for queue in CADENCE:
            rows = [row for row in store.rows(queue) if row["key"] not in closed]
            linked = {key for row in tasks.rows() if row.get("phase") == "live"
                      and not row.get("archived_at") and tmux.name(row.get("pane_key") or row["key"]) in sessions
                      for key in linked_prs(row)}
            warm = sum(tmux.name(row["key"]) in sessions or row["key"] in linked for row in rows)
            errors = sum(bool(row["chat_error"]) for row in rows)
            print(f"{queue}: {warm}/{len(rows)} warm, {errors} errors · {poll(store, queue)}")
        print(f"Quick: {store.setting('quick:ready', 0)}/5 ready")
        if error := store.setting("quick:error"):
            print(error)
        return 0
    if cmd == "scan" and not args.foreground:
        for queue in CADENCE if args.queue == "all" else [args.queue]:
            store.set("scan:" + queue, True)
        return 0

    user = args.user or ""
    if cmd in ("serve", "scan"):
        scanner_user(user)
    if cmd == "install":
        print(f"PR scanner enabled: {ensure_scanner(store, user)}")
        return 0
    needs_terminal = cmd in (None, "open") or (cmd == "new" and not args.no_open)
    if needs_terminal and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise Error("Opening the inbox or a Codex chat requires a terminal")

    tmux = Tmux(store.home)
    if cmd in ("serve", "scan"):
        providers = GitHub(), CodeReview()
    else:
        providers = None, None
    engine = Engine(store, *providers, Codex(), tmux, user, tasks=tasks)
    standalone = Standalone(store, engine.codex, tmux)
    inbox = Inbox(engine, tasks)

    def open_inbox(initial=None):
        scanner_error = ""
        if store.home == ROOT:
            try:
                ensure_scanner(store, user)
            except (Error, OSError, ValueError) as exc:
                scanner_error = str(exc)
        ui(store, workspace, tmux, engine, standalone, tasks=tasks, inbox=inbox,
           scanner_error=scanner_error, initial=initial)

    if cmd == "serve":
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        signal.signal(signal.SIGTERM, lambda *_: engine.stop.set())
        signal.signal(signal.SIGINT, lambda *_: engine.stop.set())
        engine.serve(inbox)
    elif cmd == "scan":
        with store.lock("service"):
            ok = True
            for queue in CADENCE if args.queue == "all" else [args.queue]:
                scanned = engine.scan(queue)
                print(f"{queue}: {len(store.rows(queue))} PRs · {poll(store, queue)}")
                ok = ok and scanned
            return 0 if ok else 1
    elif cmd == "_prepare-session":
        standalone.run_queued(args.session)
    elif cmd == "new":
        prompt = args.prompt
        if prompt is None and not (args.name or args.repo or args.scratch or args.no_open):
            try:
                prompt = input("What would you like Codex to do? ")
            except EOFError:
                return 0
            if not prompt.strip():
                return 0
        if prompt and not args.repo:
            title = title_for(args.name) if args.name else None
            key = tasks.create("quick", prompt=prompt)
            if title:
                tasks.patch(key, title=title)
            print(key, flush=True)
            if not args.no_open:
                open_inbox(key)
        else:
            if args.repo and args.repo.expanduser().resolve() == Path.home() / "stripe" / "mint":
                raise Error("Use m in the inbox for a Mint Minion, or open an existing Orbit session")
            key = standalone.create(name=args.name, repo=args.repo, prompt=prompt, scratch=args.scratch)
            print(key, flush=True)
            if not args.no_open:
                standalone.attach(key)
    elif cmd == "edit":
        key = pr_key(args.pr)
        if is_mint_pr(key):
            raise Error(MINT_EDIT_HINT)
        row = store.one(key)
        if not row or not row["mine"]:
            raise Error("Only open authored PRs in the inbox can have editing sessions")
        existing = next((task for task in tasks.rows() if key in linked_prs(task)
                         and task["kind"] in ("android", "edit") and not task.get("archived_at")), None)
        print(existing["key"] if existing else tasks.create("edit", pr=key, title=row["title"]))
    else:
        initial = None
        if cmd == "open":
            initial = args.target if args.target.startswith("session-") else pr_key(args.target)
            if initial.startswith("session-"):
                if not tasks.get(initial):
                    store.session(initial)
            elif not store.one(initial):
                raise Error("PR was not found in the inbox")
        open_inbox(initial)
    return 0
