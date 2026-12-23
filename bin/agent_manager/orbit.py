"""Launch and track Agent Manager's private Orbit coding sessions."""
import json
from pathlib import Path
import subprocess
import time

from .local_checkout import MINT
from .providers import HOST, Error, UUID, binary, parse_json, run


ORIGIN = "https://orbit.corp.stripe.com"
API = "dev-agent-api.corp.stripe.com"
SERVICE = "com.stripe.devrunner.proto.DevAgent"
CODEX = "AGENT_TYPE_DEV_AGENT_CODEX"
READ_RPC_BACKOFF = (0.5, 1, 2)


def session_url(ident):
    if not isinstance(ident, str) or not UUID.fullmatch(ident):
        raise Error("Orbit did not return a valid session ID")
    return f"{ORIGIN}/sessions/{ident}"


def source(key):
    return "agent-manager/" + key


class Orbit:
    def command(self):
        return [binary("grpcurl"), "-plaintext", "-authority", API, "-max-time", "20", "-d", "@",
                "unix://" + str(Path.home() / ".stripeproxy")]

    def call(self, method, params, command=None):
        argv = [*(command or self.command()), f"{SERVICE}/{method}"]
        data = json.dumps(params).encode()
        backoff = iter(READ_RPC_BACKOFF if method in ("Sessions", "GetSessionState") else ())
        while True:
            try:
                raw = run(argv, data=data, timeout=25)
                break
            except Error as exc:
                message = str(exc).casefold()
                deadline = (isinstance(exc.__cause__, subprocess.TimeoutExpired)
                            or "deadlineexceeded" in message or "context deadline exceeded" in message)
                if not deadline or (delay := next(backoff, None)) is None:
                    raise
                time.sleep(delay)
        response = parse_json(raw)
        if not isinstance(response, dict):
            raise Error(f"Unexpected Orbit response for {method}")
        return response

    def start(self, row, command):
        return self.call("StartCodingSession", dict(
            prompt=row["prompt"], buildWorkspace="pay-server", workspaceOrg="stripe-internal",
            agentType=CODEX, sourceReference=source(row["key"]), hasInitialImages=False,
            isPrivate=True), command)

    def find(self, user, key):
        response = self.call("Sessions", dict(author=user, limit=2, filter=dict(
            sourceReference=source(key), agentTypes=[CODEX], archiveFilter="SESSION_ARCHIVE_FILTER_ALL")))
        sessions = [session for session in response.get("sessions", [])
                    if session.get("sourceReference") == source(key)]
        if len(sessions) > 1 or response.get("hasMore"):
            raise Error("More than one Orbit session matched this request")
        return sessions[0] if sessions else None

    def state(self, ident):
        session = self.call("GetSessionState", dict(sessionId=ident)).get("session")
        if not isinstance(session, dict) or session.get("id") != ident:
            raise Error("Orbit did not return the requested session")
        return session


def minion_fields(session):
    name = str(session.get("status", "")).removeprefix("SESSION_STATUS_")
    state = {"PENDING": "Provisioning", "NEEDS_INPUT": "Waiting", "WORKING": "Working",
             "IDLE": "Ready", "COMPLETED": "Ready", "ERRORED": "Error",
             "DISCONNECTED": "Offline"}.get(name, "Unknown")
    if (session.get("inputState") or {}).get("needsHumanInput"):
        state = "Waiting"
    detail = session.get("statusDetail")
    fields = dict(status=state, orbit_detail=detail, error=(detail or "Orbit session failed") if state == "Error" else None)
    properties = session.get("properties", [])
    # A single Orbit session can work on a stack of PRs, even on one devbox.
    prs = []
    for prop in properties:
        pr = prop.get("pullRequest") or {}
        number = str(pr.get("number", ""))
        if (pr.get("origin") == HOST and f"{pr.get('org')}/{pr.get('repo')}" == MINT
                and number.isascii() and number.isdigit() and not number.startswith("0")):
            prs.append(f"{MINT}#{number}")
    fields["orbit_prs"] = list(dict.fromkeys(prs))
    branches = {item["branch"] for prop in properties if (item := prop.get("repoBranch"))
                and item.get("org") == "stripe-internal" and item.get("repo") == "mint" and item.get("branch")}
    if len(branches) == 1:
        fields["branch"] = branches.pop()
    for prop in properties:
        if box := (prop.get("devbox") or {}).get("name") or prop.get("devboxId"):
            fields["box_name"] = box
            break
    return fields
