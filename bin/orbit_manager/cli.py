"""Local inbox, background scanner, and read-only transport diagnostics."""
import argparse
import getpass
import logging
import os
from pathlib import Path
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys

from .engine import Engine
from .orbit import Orbit
from .providers import CodeReview, Error, GitHub, binary
from .remote import Remote
from .store import ROOT, Store
from .tui import poll, ui

LABEL = "com.stripe.personal.orbit-manager"
DOMAIN = f"gui/{os.getuid()}"
SCRIPT = Path(__file__).resolve().parent.parent / "orbit-manager"


def launch_path():
    return Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")


def launchctl(*args, check=True):
    try:
        result = subprocess.run(["/bin/launchctl", *args], text=True, capture_output=True, timeout=10)
    except subprocess.TimeoutExpired as exc:
        raise Error(f"launchctl {args[0]} timed out") from exc
    if check and result.returncode:
        raise Error(result.stderr.strip() or f"launchctl exited {result.returncode}")
    return result


def required(*names):
    for name in names:
        binary(name)


def preflight(orbit, user):
    try:
        orbit.call("Workspaces", owner=user, limit=1)
    except Error as exc:
        if "not allowed from AI-agent environments" in str(exc):
            raise Error(
                "Stripe blocks sc-grpcurl from agent shells.\n"
                "Run orbit-manager in a Mac terminal outside Codex."
            ) from exc
        raise Error(f"Orbit through Stripe proxy is unavailable: {exc}") from exc


def ensure_scanner(store, user, orbit):
    path = launch_path()
    program = [sys.executable, str(SCRIPT), "--state", str(store.home), "--user", user, "serve"]
    with store.lock("launch-agent", wait=True):
        existed = path.exists()
        if existed:
            with path.open("rb") as f:
                config = plistlib.load(f)
            if not isinstance(config, dict) or config.get("ProgramArguments", [])[2:] != program[2:]:
                raise Error("The installed Orbit Manager uses a different state directory or login")
            if launchctl("print", f"{DOMAIN}/{LABEL}", check=False).returncode == 0:
                return path
        required("sc-grpcurl", "sc-curl", "gh", "pay", "ssh", "codex")
        preflight(orbit, user)
        if not existed:
            path.parent.mkdir(parents=True, exist_ok=True)
            paths = [p for p in os.environ.get("PATH", "").split(os.pathsep) if p.startswith("/")]
            paths += [p for p in ("/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin") if p not in paths]
            env = {"PATH": os.pathsep.join(paths), "GIT_TERMINAL_PROMPT": "0"}
            for name in ("CODEX_HOME", "SC_ENABLE_GO_SC_ENTRYPOINT"):
                if os.environ.get(name):
                    env[name] = os.environ[name]
            config = {"Label": LABEL, "ProgramArguments": program, "KeepAlive": True, "ThrottleInterval": 60,
                      "EnvironmentVariables": env, "StandardOutPath": str(store.home / "service.log"),
                      "StandardErrorPath": str(store.home / "service.log")}
            with path.open("xb") as f:
                plistlib.dump(config, f)
        try:
            launchctl("bootstrap", DOMAIN, str(path))
        except (Error, OSError):
            if not existed:
                path.unlink()
            raise
    return path


def scanner_status(store):
    job = launchctl("print", f"{DOMAIN}/{LABEL}", check=False)
    if job.returncode:
        phase = "not loaded" if launch_path().exists() else "not installed"
    else:
        state = re.search(r"(?m)^\s*state = (\S+)", job.stdout)
        phase = state[1] if state else "loaded"
    print(f"Orbit Manager scanner: {phase}")
    _, projects, sessions, settings = store.snapshot()
    print(f"{len(sessions)} sessions · {len(projects)} workspaces · {poll(settings)}")
    for key in ("launch_error", "service_error", "orbit_error", "devbox_error"):
        if settings.get(key):
            print(settings[key])


def dispatch(args):
    user = args.user
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", user):
        raise Error("Use --user with your Stripe login")
    if args.command == "uninstall":
        path = launch_path()
        if path.exists():
            if launchctl("print", f"{DOMAIN}/{LABEL}", check=False).returncode == 0:
                launchctl("bootout", DOMAIN, str(path))
            path.unlink()
        return 0
    if args.command == "doctor":
        preflight(Orbit(), user)
        print("Orbit Workspaces is reachable through Stripe certproxy.", flush=True)
        required("sc-curl", "gh", "pay", "ssh", "codex")
        print("GitHub, CIBot, Codex, pay and SSH command dependencies found.")
        return 0
    if args.command is None and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        raise Error("Opening the inbox requires a terminal")

    store = Store(args.state)
    orbit = Orbit(executable=shutil.which("sc-grpcurl") or "sc-grpcurl")
    if args.command == "status":
        scanner_status(store)
        return 0
    if args.command == "install":
        print(f"PR scanner enabled: {start_scanner(store, user, orbit)}")
        return 0

    remote = Remote(store.home, pay=shutil.which("pay") or "pay", ssh=shutil.which("ssh") or "ssh")
    if args.command == "serve":
        try:
            preflight(orbit, user)
            engine = Engine(store, GitHub(), CodeReview(), orbit, remote, user)
        except Error as exc:
            store.set("service_error", str(exc))
            raise
        store.set("service_error", "")
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: engine.stop.set())
        engine.serve()
    else:
        scanner_error = "Scanner disabled (start serve separately to use this state directory)."
        if args.state.expanduser().absolute() == ROOT and not args.offline:
            try:
                print("Checking Orbit Manager scanner…", file=sys.stderr, flush=True)
                start_scanner(store, user, orbit)
                scanner_error = ""
            except (Error, OSError, ValueError) as exc:
                scanner_error = str(exc)
        ui(store, orbit, remote, Engine(store, None, None, orbit, remote, user), scanner_error=scanner_error)
    return 0


def start_scanner(store, user, orbit):
    try:
        path = ensure_scanner(store, user, orbit)
    except (Error, OSError, ValueError, plistlib.InvalidFileException) as exc:
        store.set("launch_error", str(exc))
        raise Error(str(exc)) from exc
    store.set("launch_error", "")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(prog="orbit-manager", description="Inbox for Orbit Explore and remote Codex")
    parser.add_argument("--state", type=Path, default=ROOT)
    parser.add_argument("--user", default=getpass.getuser(), help="Stripe login")
    parser.add_argument("--offline", action="store_true", help="open the inbox without starting the scanner")
    commands = parser.add_subparsers(dest="command")
    for name, help_text in (
        ("doctor", "check read-only Orbit access through Stripe's proxy"), ("install", "enable the local scanner"),
        ("uninstall", "disable the local scanner and keep its state"), ("status", "inspect the cached scanner status"),
        ("serve", "run the scanner in the foreground"),
    ):
        commands.add_parser(name, help=help_text)
    try:
        os.umask(0o077)
        return dispatch(parser.parse_args(argv))
    except KeyboardInterrupt:
        return 130
    except (Error, OSError, ValueError, sqlite3.Error) as exc:
        print(f"orbit-manager: {exc}", file=sys.stderr)
        return 1
