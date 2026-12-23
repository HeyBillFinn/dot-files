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
QUIT_HINT = re.compile(r"^(?:⌃|ctrl\+)([cd]) again to quit(?:$|\s)", re.I)
RUN_STATE = re.compile(r"(?:^| · )(Ready|Starting|Working|Waiting|Thinking)(?=$| · | {2,})")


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


def codex_exit_state(screen):
    """Require recognizable Codex input chrome, not just the absence of a busy status."""
    lines = [line.strip() for line in screen.splitlines() if line.strip()]
    for i in range(len(lines) - 2, max(-1, len(lines) - 12), -1):
        if not re.match(r"^›(?:$| (?![ \t]*\d+[.)]))", lines[i]):
            continue
        nearby = "\n".join(lines[max(0, i - 6):])
        if pane_status(nearby) or re.search(r"to interrupt\b|to queue\b", nearby, re.I):
            return None
        footer = lines[max(i + 1, len(lines) - 3):]
        states = {match[1] for line in footer for match in RUN_STATE.finditer(line)}
        if states - {"Ready"}:
            return None
        if hint := QUIT_HINT.match(footer[-1]):
            return "C-" + hint[1].lower()
        if "? for shortcuts" in footer[-1] or footer[-1].startswith("← for agents"):
            return "empty"
        if "Ready" in states:
            return "ready"
        break
    return None


class Tmux:
    def __init__(self, home, executable=None):
        self.executable = executable
        self.prefix = "agm-" + fingerprint(str(home))[:8] + "-"

    def name(self, key):
        return self.prefix + slug(key)

    def call(self, *args, live=False, data=None):
        try:
            return subprocess.run([self.executable or binary("tmux"), *args], text=True, input=data,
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

    def panes_for_pids(self, pids):
        result = self.call("list-panes", "-a", "-F", "#{pane_pid}\t#{pane_id}\t#{session_name}")
        panes = {}
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                fields = line.split("\t", 2)
                if len(fields) == 3 and fields[0].isdecimal() and (pid := int(fields[0])) in pids:
                    panes[pid] = (fields[1], fields[2])
        return panes

    def request_codex_exit(self, pids, stop):
        """Give a detached Codex pane its normal quit keystroke."""
        matches = [(pid, pane, name) for pid, (pane, name) in self.panes_for_pids(pids).items()
                   if re.fullmatch(r"%[0-9]+", pane) and name.startswith(self.prefix)
                   and re.fullmatch(r"[A-Za-z0-9_-]+", name)]
        if len(matches) != 1:
            raise Error("Couldn't identify a single Agent Manager Codex pane to exit.")
        pid, pane, name = matches[0]
        expected = dict(session_name=name, pane_pid=str(pid), pane_current_command="codex",
                        session_attached="0", pane_in_mode="0", pane_dead="0", pane_input_off="0",
                        window_linked_sessions="1")
        fmt = "\t".join(f"#{{{field}}}" for field in expected)
        meta = self.call("display-message", "-p", "-t", pane, fmt)
        fields = dict(zip(expected, meta.stdout.rstrip("\n").split("\t")))
        if fields.get("session_attached") not in (None, "0"):
            raise Error("The Codex pane is attached. Detach it and press F twice to retry.")
        if meta.returncode or fields != expected:
            raise Error("Couldn't verify a detached Agent Manager pane with Codex in the foreground.")

        def capture():
            return self.call("capture-pane", "-p", "-t", pane)

        # Recheck the pane from inside tmux when sending the key. In particular, a
        # user may have attached since the screen capture or the pane may be gone.
        guard = "1"
        for field, value in expected.items():
            guard = f"#{{&&:{guard},#{{==:#{{{field}}},{value}}}}}"

        def send(key):
            if stop.is_set():
                raise Error("Removal stopped before asking Codex to exit.")
            result = self.call("if-shell", "-F", "-t", pane, guard,
                               f"send-keys -t {pane} {key} ; display-message -p sent")
            if result.returncode or result.stdout.strip() != "sent":
                raise Error("The Codex pane changed before it could be asked to exit. Press F twice to retry.")

        frame = capture()
        state = codex_exit_state(frame.stdout)
        if frame.returncode or state not in ("empty", "ready"):
            raise Error("The Codex pane isn't at a confirmed idle prompt. Wait for it to finish or exit it, then retry.")
        key = "C-d" if state == "empty" else "C-c"
        send(key)
        # Ctrl+C can clear a draft. Send Ctrl+D once Codex shows the empty
        # composer, or repeat the key if this version displays a quit hint.
        for _ in range(8):
            if stop.wait(0.1):
                break
            frame = capture()
            if frame.returncode:
                break
            state = codex_exit_state(frame.stdout)
            if state == key or (key == "C-c" and state == "empty"):
                send(key if state == key else "C-d")
                break

    def has(self, key):
        return self.call("has-session", "-t", "=" + self.name(key)).returncode == 0

    def blank_composer(self, key):
        result = self.call("display-message", "-p", "-t", "=" + self.name(key) + ":",
                           "#{pane_id}\t#{session_attached}")
        pane, _, attached = result.stdout.strip().partition("\t")
        if result.returncode or not re.fullmatch(r"%[0-9]+", pane) or attached != "0":
            return None
        screen = self.call("capture-pane", "-p", "-t", pane)
        footer = "\n".join(screen.stdout.rstrip().splitlines()[-8:])
        if (not screen.returncode and re.search(r"(?m)^[ \t]*›(?:$| (?![ \t]*\d+[.)]))", footer)
                and "· Starting ·" not in footer and not pane_status(footer)):
            return pane
        return None

    def submit(self, pane, prompt, *, buffer):
        # Paste literal text (including newlines) before sending one Enter.
        if not re.fullmatch(r"%[0-9]+", pane) or any(not c.isprintable() and c not in "\n\t" for c in prompt):
            raise Error("Invalid text or tmux pane for the initial prompt")
        result = self.call("load-buffer", "-b", buffer, "-", ";", "paste-buffer", "-p", "-r", "-d",
                           "-b", buffer, "-t", pane, ";", "send-keys", "-t", pane, "Enter", data=prompt)
        if result.returncode:
            raise Error("Could not send the initial prompt to Codex: " + result.stderr.strip())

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

    def set_pr(self, key, pr):
        if not self.has(key):
            return  # A saved chat will get the PR environment when it resumes.
        args = ["AGENT_MANAGER_PR", pr_key(pr)] if pr else ["-u", "AGENT_MANAGER_PR"]
        result = self.call("set-environment", "-t", "=" + self.name(key), *args)
        if result.returncode:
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
        action = "switch-client" if os.environ.get("TMUX") else "attach-session"
        result = self.call(action, "-t", "=" + self.name(key), live=True)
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
