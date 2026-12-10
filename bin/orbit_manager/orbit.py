"""Orbit requests and the resumable Explore event stream."""
import codecs
import json
import os
import selectors
import signal
import subprocess
import tempfile
from contextlib import suppress

from .providers import Error, HOST, binary, run, split

SOURCE = "orbit-manager"
API_URL = "https://orbit.corp.stripe.com"
RPC_HOST = "dev-agent-api.corp.stripe.com:443"
RPC_SERVICE = "com.stripe.devrunner.proto.DevAgent"


def workspace_marker(key):
    return f"Created by Orbit Manager. Workspace key: {key}"


def session_marker(key):
    return f"Created by Orbit Manager. Conversation key: {key}"


def status(session):
    if (session.get("inputState") or {}).get("needsHumanInput"):
        return "Waiting"
    name = str(session.get("status", "")).removeprefix("SESSION_STATUS_")
    return {"NEEDS_INPUT": "Waiting", "PENDING": "Starting", "WORKING": "Working",
            "IDLE": "Ready", "COMPLETED": "Ready", "ERRORED": "Error",
            "DISCONNECTED": "Offline"}.get(name, "Unknown")


class Orbit:
    def __init__(self, executable=None):
        self.executable = executable or binary("sc-grpcurl")

    def argv(self, method, *, stream=False):
        return [self.executable, "-max-time", "300" if stream else "25", "-d", "@",
                RPC_HOST, f"{RPC_SERVICE}/{method}"]

    def call(self, method, **params):
        data = run(self.argv(method), data=json.dumps(params).encode(), timeout=40)
        try:
            result = json.loads(data)
        except ValueError as exc:
            raise Error(f"Invalid Orbit JSON for {method}") from exc
        if not isinstance(result, dict):
            raise Error(f"Unexpected Orbit response for {method}")
        return result

    def pages(self, method, field, **params):
        seen = set()
        while True:
            page = self.call(method, limit=200, **params)
            yield from page.get(field, [])
            if not page.get("hasMore"):
                return
            cursor = page.get("cursor")
            if not cursor or cursor in seen:
                raise Error(f"Invalid Orbit pagination cursor for {method}")
            seen.add(cursor)
            params["cursor"] = cursor

    def workspaces(self, user, *, archived=False):
        return self.pages("Workspaces", "workspaces", owner=user, filter={"archived": archived},
                          sort="WORKSPACE_SORT_MODIFIED_AT")

    def sessions(self, user, **filters):
        return self.pages("Sessions", "sessions", author=user,
                          filter={"archiveFilter": "SESSION_ARCHIVE_FILTER_ALL",
                                  "agentTypes": ["AGENT_TYPE_DEVAGENT"], **filters},
                          sort="SESSION_SORT_MODIFIED_AT")

    def workspace(self, row):
        value = self.call("CreateWorkspace", title=row["title"], description=workspace_marker(row["key"]),
                          public=False)
        return value["workspace"]["id"]

    def explore(self, row, project, prompt, instructions):
        properties = []
        if row.get("pr"):
            repo, number = split(row["pr"])
            org, name = repo.split("/")
            properties.append({"type": "SESSION_PROPERTY_TYPE_PULL_REQUEST",
                               "pullRequest": {"origin": HOST, "org": org, "repo": name, "number": str(number)}})
        result = self.call("StartSession", workspaceId=project["orbit_id"], isPrivate=True,
                           title=row["title"], description=session_marker(row["key"]), sourceReference=SOURCE,
                           prompt=prompt, systemPrompt=instructions, nativeQueue=True,
                           systemPromptPreset="SYSTEM_PROMPT_PRESET_EXPLORE_PLAN", properties=properties)
        return result["sessionId"]

    def logs(self, session, cursor=""):
        return self.call("GetSessionLogs", sessionId=session, limit=60, direction="LOG_DIRECTION_BACKWARD",
                         **({"cursor": cursor} if cursor else {}))

    def state(self, session):
        return self.call("GetSessionState", sessionId=session)["session"]

    def send(self, session, message):
        return self.call("Next", sessionId=session, msg=message)

    def answer(self, session, call, text):
        return self.call("AnswerQuestion", sessionId=session, toolCallId=call, freeText=text)

    def watch(self, session, cursor, stop):
        # A Watch cursor is persisted only after applying its committed events.
        args = {"sessionId": session, "follow": True, "cursor": cursor}
        with (
            tempfile.TemporaryFile() as errors,
            subprocess.Popen(self.argv("WatchSessionEvents", stream=True), stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=errors, start_new_session=True) as proc,
            selectors.DefaultSelector() as selector,
        ):
            try:
                proc.stdin.write(json.dumps(args).encode())
                proc.stdin.close()
                selector.register(proc.stdout, selectors.EVENT_READ)
                buffer = ""
                decoder = codecs.getincrementaldecoder("utf-8")()
                parser = json.JSONDecoder()
                while not stop.is_set():
                    if not selector.select(0.25):
                        continue
                    chunk = os.read(proc.stdout.fileno(), 65536)
                    if not chunk:
                        if proc.wait(timeout=3):
                            errors.seek(max(0, errors.tell() - 1200))
                            raise Error(errors.read().decode(errors="replace").strip() or "Orbit stream closed")
                        return
                    buffer += decoder.decode(chunk)
                    while buffer := buffer.lstrip():
                        try:
                            value, end = parser.raw_decode(buffer)
                        except ValueError:
                            break  # grpcurl prints a series of pretty-printed JSON objects.
                        buffer = buffer[end:]
                        if isinstance(value, dict):
                            yield value
                    if len(buffer) > 16 * 1024 * 1024:
                        raise Error("Orbit returned an oversized stream event")
            finally:
                if proc.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGTERM)
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        with suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)
