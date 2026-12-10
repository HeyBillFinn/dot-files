"""Read-only GitHub and CIBot providers."""
import hashlib
import json
import re
import shutil
import subprocess
from pathlib import Path

HOST = "git.corp.stripe.com"
REPO = re.compile(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\Z")
SHA = re.compile(r"[0-9a-f]{40}\Z")
UUID = re.compile(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}\Z")


class Error(RuntimeError):
    pass


def canonical(repo, number):
    if not isinstance(repo, str) or not REPO.fullmatch(repo) or any(
        part in (".", "..") for part in repo.split("/")
    ) or type(number) is not int or number < 1:
        raise Error("Invalid GitHub PR identity")
    return f"{repo.lower()}#{number}"


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def run(argv, *, data=None, cwd=None, timeout=40):
    try:
        result = subprocess.run(argv, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error(f"{Path(argv[0]).name}: {exc}") from exc
    if result.returncode:
        raise Error(f"{Path(argv[0]).name}: {result.stderr.decode(errors='replace').strip()[-900:]}")
    return result.stdout.decode(errors="replace")


def binary(name):
    path = shutil.which(name)
    if not path:
        raise Error(f"{name} is required; configure PATH before installation")
    return path


def parse_json(raw):
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise Error("Provider returned invalid JSON") from exc


class GitHub:
    def __init__(self, gh=None):
        self.gh = gh or binary("gh")

    def get(self, route, *, pages=False, accept=None):
        args = [self.gh, "api", "--hostname", HOST, "--method", "GET"]
        if pages:
            args += ["--paginate", "--slurp"]
        if accept:
            args += ["-H", "Accept: " + accept]
        raw = run([*args, route])
        return raw if accept else parse_json(raw)

    def mine(self, user):
        from urllib.parse import urlencode
        query = urlencode({"q": f"is:pr is:open author:{user}", "per_page": 100})
        pages = self.get(f"search/issues?{query}", pages=True)
        if pages and (any(page.get("incomplete_results") for page in pages)
                      or pages[0].get("total_count", 0) > 1000):
            raise Error("GitHub author search did not return a complete listing")
        prefix = f"https://{HOST}/api/v3/repos/"
        result = {}
        for page in pages:
            for row in page["items"]:
                if row["repository_url"].startswith(prefix):
                    repo = row["repository_url"][len(prefix):]
                    result[canonical(repo, row["number"])] = row["title"]
        return result

    def pr(self, key):
        repo, number = split(key)
        row = self.get(f"repos/{repo}/pulls/{number}")
        head, base = row["head"], row["base"]
        if not SHA.fullmatch(head["sha"]) or not SHA.fullmatch(base["sha"]):
            raise Error("GitHub returned an invalid PR commit")
        return {"head": head["sha"], "base": base["sha"], "branch": head["ref"],
                "base_branch": base["ref"], "head_repo": (head.get("repo") or {}).get("full_name"),
                "title": row["title"], "body": row.get("body") or "", "state": row["state"],
                "author": row["user"]["login"], "draft": row.get("draft", False),
                "updated_at": row.get("updated_at"), "created_at": row.get("created_at")}

    def diff(self, key):
        repo, number = split(key)
        return self.get(f"repos/{repo}/pulls/{number}", accept="application/vnd.github.v3.diff")

    def discussion(self, key):
        repo, number = split(key)
        messages = []
        for kind, route in (("comment", f"issues/{number}/comments"),
                            ("inline", f"pulls/{number}/comments"),
                            ("review", f"pulls/{number}/reviews")):
            for page in self.get(f"repos/{repo}/{route}?per_page=100", pages=True):
                for row in page:
                    body = row.get("body") or ""
                    if kind == "review" and not body.strip() and row.get("state") != "CHANGES_REQUESTED":
                        continue
                    messages.append({
                        "kind": kind, "author": (row.get("user") or {}).get("login"),
                        "at": row.get("updated_at") or row.get("submitted_at") or row.get("created_at"),
                        "url": row.get("html_url"), "path": row.get("path"), "line": row.get("line"),
                        "body": body[:4000],
                    })
        return sorted(messages, key=lambda row: row["at"] or "")[-80:]


def split(key):
    repo, n = key.rsplit("#", 1)
    number = int(n)
    if canonical(repo, number) != key:
        raise Error("Invalid canonical PR identifier")
    return repo, number


def pr_url(key):
    repo, number = split(key)
    return f"https://{HOST}/{repo}/pull/{number}"


def pr_key(value):
    from urllib.parse import urlsplit

    if "://" in value:
        url = urlsplit(value)
        parts = url.path.strip("/").split("/")
        if (url.scheme != "https" or url.netloc.lower() != HOST or len(parts) < 4
                or parts[2] != "pull"):
            raise Error(f"Use a PR URL on {HOST} or owner/repo#number")
        repo, n = "/".join(parts[:2]), parts[3]
    else:
        repo, sep, n = value.rpartition("#")
        if not sep:
            raise Error("Use a PR URL or owner/repo#number")
    if not re.fullmatch(r"[1-9][0-9]{0,11}", n):
        raise Error("Invalid pull request number")
    return canonical(repo, int(n))


class CodeReview:
    def __init__(self, command=None):
        self.command = command or binary("sc-curl")

    def assigned(self):
        response = parse_json(run([self.command, "-fsS", "--max-time", "30",
                                   "https://cibot.corp.stripe.com/api/user/pulls_to_review"]))
        return {canonical(row["repo"], row["pr_num"]): {
                    "head": row.get("head_commit_id"), "assigned_at": row.get("reviewer_assigned_at"),
                    "title": row.get("title", "")}
                for row in response["prs_to_review"] if row.get("origin") == HOST}



    def get(self, route, query=None):
        from urllib.parse import urlencode
        url = "https://cibot.corp.stripe.com" + route
        if query:
            url += "?" + urlencode(query)
        result = parse_json(run([self.command, "-fsS", "--max-time", "20", url], timeout=25))
        if not isinstance(result, dict):
            raise Error("CIBot returned an unexpected response")
        return result

    def failures(self, key, pr):
        repo, _ = split(key)
        group_list = self.get("/api/build_groups", {
            "origin": HOST, "repo": repo, "branch": pr["branch"], "limit": 10})
        groups = group_list.get("build_groups")
        if not isinstance(groups, list):
            raise Error("CIBot did not return build groups")
        group = next((g for g in groups if g.get("commit_id") == pr["head"]), None)
        if group is None:
            return {"status": "No build group for this head yet", "failures": {}}
        failures = {}
        # Use the latest attempt per job. A successful or pending retry supersedes a failure.
        latest = {}
        for build in group.get("builds", []):
            job = build.get("job_name")
            if isinstance(job, str) and job:
                previous = latest.get(job)
                if previous is None or build_time(build) > build_time(previous):
                    latest[job] = build
        for job, build in latest.items():
            if str(build.get("status", "")).upper() not in {
                "TESTS FAILED", "BUILD FAILED", "JOB RUN FAILED", "INFRA FAILED", "FAILED",
                "TIMED OUT", "LOG-TRIGGERED FAILURE", "FAILURE",
            }:
                continue
            token = build.get("token")
            if not isinstance(token, str) or not re.fullmatch(r"bui_[A-Za-z0-9]+", token):
                raise Error("CIBot returned an invalid build token")
            # Even when the build status omits per-test attribution, the detail includes it.
            data = self.get("/api/builds/" + token)
            actual = data.get("commit_id") or (data.get("build") or {}).get("git_commit_sha")
            if actual and actual != pr["head"]:
                continue
            for failure in normalize_failures(pr["head"], job, build, data):
                failures[failure["id"]] = failure
        return {"status": str(group.get("status") or "unknown"), "failures": failures}


def build_time(item):
    for name in ("created", "created_at", "build_submitted_at", "submitted_at", "time_created",
                 "started", "started_at", "start_time"):
        value = item.get(name)
        if isinstance(value, (str, int, float)) and value:
            return str(value).zfill(24)
    return ""


def normalize_failures(head, job, build, data):
    entries = (data.get("test_results") or {}).get("failure") or data.get("test_failures") or data.get("failures") or []
    if not isinstance(entries, list):
        raise Error("CIBot returned unexpected failure details")
    token = build["token"]
    group_attributes = {**data, **(data.get("build") or {}),
                        **{k: v for k, v in build.items() if v is not None}}
    status = str(build.get("status", "")).upper()
    if not entries:
        cards = data.get("app_failure_log_cards") or data.get("infra_failure_log_cards") or []
        entries = [{**group_attributes, "message": status,
                    "body": json.dumps(cards, ensure_ascii=False)[:5000] if cards else ""}]
    out = []
    for entry in entries:
        uid = str(entry.get("test_uid") or entry.get("bazel_target") or job)
        message = str(entry.get("message") or entry.get("failure_message")
                      or entry.get("error_message") or entry.get("result") or "")
        body = str(entry.get("body") or "")
        attribution = entry.get("attribution_class") or group_attributes.get("attribution_class")
        category = entry.get("failure_category") or group_attributes.get("failure_category")
        retry = entry.get("retry_class") or group_attributes.get("retry_class")
        excluded = (entry.get("flagged_as_unrelated") or entry.get("infra_flake")
                    or group_attributes.get("infra_flake") or attribution in {"infra", "dependency"}
                    or category == "infra_flake" or retry == "retryable"
                    or status in {"TIMED OUT", "INFRA FAILED", "LOG-TRIGGERED FAILURE"}
                    or bool(not data.get("app_failure_log_cards") and data.get("infra_failure_log_cards")))
        # Unknown job-level errors with no evidence need triage. A reported failing test
        # or repository/build failure is actionable even on providers lacking attribution.
        known = (attribution == "code" or category in {
            "test_failure", "build_generation_failure", "cross_namespace_violation", "lint_failure"
        } or status in {"TESTS FAILED", "BUILD FAILED", "JOB RUN FAILED"}
            or bool(data.get("app_failure_log_cards"))
            or bool(entry.get("test_uid") and (message or body)))
        item_id = "ci:" + fingerprint([head, job, uid])[:24]
        out.append({"id": item_id, "job": job, "test": uid, "token": token,
                    "url": "https://cibot.corp.stripe.com/builds/" + token,
                    "actionable": bool(known and not excluded), "attribution": attribution,
                    "message": message[:1200], "body": body[:5000]})
    return out
