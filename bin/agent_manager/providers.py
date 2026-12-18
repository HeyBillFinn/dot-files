"""GitHub and CIBot providers."""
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
# Merge Queue's active submission statuses, plus INIT from the public API.
ACTIVE_MERGE_SUBMISSIONS = {
    "INIT", "QUEUED", "QUEUED_OB", "IN_BUILD_QUEUE_OB", "IN_TREE_OB", "TESTING_CHANGE",
    "TESTS_SUCCEEDED", "QUEUED_MERGE", "BYPASS", "REPLICATION_PREPARE", "REPLICATION_PROCEED",
}

PR_QUERY = """
query PullRequest($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      headRefOid baseRefOid headRefName baseRefName
      headRepository { nameWithOwner }
      title body state author { login } isDraft updatedAt createdAt mergedAt
      reviewDecision
      latestOpinionatedReviews(last: 50) { nodes { state } }
      commits(last: 1) { nodes { commit { oid statusCheckRollup { state } } } }
    }
  }
}
"""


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


def run(argv, *, data=None, cwd=None, timeout=40, env=None, pass_fds=()):
    try:
        result = subprocess.run(argv, input=data, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, cwd=cwd, timeout=timeout, env=env, pass_fds=pass_fds)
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

    def assign_self(self, target):
        key = pr_key(target.strip())
        run([self.gh, "pr", "edit", pr_url(key), "--add-assignee", "@me"], timeout=30)
        return key

    def pr(self, key):
        repo, number = split(key)
        owner, name = repo.split("/")
        request = dict(query=PR_QUERY, variables=dict(owner=owner, repo=name, number=number))
        result = parse_json(run([self.gh, "api", "graphql", "--hostname", HOST, "--input", "-"],
                                data=json.dumps(request).encode()))
        row = (((result.get("data") or {}).get("repository") or {}).get("pullRequest"))
        if not row:
            raise Error(f"GitHub did not return PR metadata for {key}")
        head, base = row["headRefOid"], row["baseRefOid"]
        if not SHA.fullmatch(head) or not SHA.fullmatch(base):
            raise Error("GitHub returned an invalid PR commit")
        decision = row.get("reviewDecision")
        if decision is None:
            # GitHub has no aggregate when review requirements aren't configured.
            votes = {node["state"] for node in (row.get("latestOpinionatedReviews") or {}).get("nodes", []) if node}
            decision = next((state for state in ("CHANGES_REQUESTED", "APPROVED") if state in votes),
                            "REVIEW_REQUIRED")
        commit = next((node["commit"] for node in (row.get("commits") or {}).get("nodes", [])
                       if node and node.get("commit") and node["commit"].get("oid") == head), {})
        return {"head": head, "base": base, "branch": row["headRefName"],
                "base_branch": row["baseRefName"], "head_repo": (row.get("headRepository") or {}).get("nameWithOwner"),
                "title": row["title"], "body": row.get("body") or "", "state": row["state"].lower(),
                "author": (row.get("author") or {}).get("login", ""), "draft": row["isDraft"],
                "review_decision": decision, "check_rollup": (commit.get("statusCheckRollup") or {}).get("state"),
                "updated_at": row.get("updatedAt"), "created_at": row.get("createdAt"), "merged_at": row.get("mergedAt")}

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
        rows = response.get("prs_to_review") if isinstance(response, dict) else None
        if not isinstance(rows, list) or any(
                not isinstance(row, dict) or not isinstance(row.get("origin"), str) or not row["origin"]
                for row in rows):
            raise Error("CIBot did not return an assignment list")
        return {canonical(row["repo"], row["pr_num"]): {
                    "head": row.get("head_commit_id"), "assigned_at": row.get("reviewer_assigned_at"),
                    "title": row.get("title", "")}
                for row in rows if row["origin"] == HOST}



    def get(self, route, query=None):
        from urllib.parse import urlencode
        url = "https://cibot.corp.stripe.com" + route
        if query:
            url += "?" + urlencode(query)
        result = parse_json(run([self.command, "-fsS", "--max-time", "20", url], timeout=25))
        if not isinstance(result, dict):
            raise Error("CIBot returned an unexpected response")
        return result

    def checks(self, key, pr):
        repo, number = split(key)
        result = self.get(f"/api/{HOST}/{repo}/pull/{number}")
        metadata, runs = result.get("pull_request"), result.get("check_runs")
        if not isinstance(metadata, dict) or not isinstance(runs, list):
            raise Error("CIBot did not return PR checks")
        if (metadata.get("head_commit_id") != pr["head"] or metadata.get("state") != "open"
                or metadata.get("base_branch") != pr["base_branch"]):
            raise Error("CIBot checks are for a different PR revision")

        latest = {}
        for run in runs:  # CIBot returns all attempts newest first.
            if not isinstance(run, dict) or not isinstance(run.get("name"), str) or run.get("commit_id") != pr["head"]:
                raise Error("CIBot returned a check without a name or for a different commit")
            check = run.get("check_details")
            if not isinstance(check, dict) or not isinstance(check.get("status"), str):
                raise Error("CIBot returned a check without a status")
            latest.setdefault(run["name"], (check["status"], check.get("conclusion")))

        owner_check = "codeowner-approval-v2"
        if owner_check in latest:
            state, conclusion = latest.pop(owner_check)
            owner_passed = (state, conclusion) == ("completed", "success")
            owner_status = "Approved" if owner_passed else (conclusion or state).replace("_", " ").capitalize()
        else:
            # Older repositories publish a commit status instead of a CIBot check run.
            owners = self.get(f"/api/pulls/{HOST}/{repo}/{number}/code_owners_reviews")
            summary = owners.get("summary")
            if owners.get("head_sha") != pr["head"] or not isinstance(summary, dict):
                raise Error("CIBot did not return code owner approval for the current commit")
            owner_status = summary.get("status") or "Unknown"
            owner_passed = owner_status in ("Approved", "Superuser Approved", "Approved by a Stripe", "Exempted")

        checks = dict(owner_status=owner_status, owner_passed=owner_passed, phase=metadata.get("phase"),
                      outstanding={name: (conclusion or "unknown") if state == "completed" else state
                                   for name, (state, conclusion) in latest.items()
                                   if state != "completed" or conclusion not in ("success", "neutral", "skipped")})
        submission_id = metadata.get("submission_id")
        if checks["phase"] == "approved" and isinstance(submission_id, str) and UUID.fullmatch(submission_id):
            try:
                checks["merge_queue_status"] = self.merge_queue_status(key, pr, submission_id)
            except Error as exc:
                checks["merge_queue_error"] = str(exc)
        return checks

    def merge_queue_status(self, key, pr, submission_id):
        repo, number = split(key)
        owner, name = repo.split("/")
        submission = self.get(f"/api/mergeq/submissions/{submission_id}")
        change, status = submission.get("change"), submission.get("status")
        if (submission.get("id") != submission_id or not isinstance(change, dict)
                or not isinstance(status, str) or not status):
            raise Error("CIBot did not return a Merge Queue submission")
        if (change.get("origin") != HOST or change.get("prNumber") != number
                or str(change.get("owner", "")).casefold() != owner or str(change.get("repo", "")).casefold() != name
                or change.get("headSha") != pr["head"]
                or (change.get("baseBranch") and change["baseBranch"] != pr["base_branch"])):
            raise Error("Merge Queue submission is for a different PR revision")
        return status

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
