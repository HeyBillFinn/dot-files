"""Create and retire only the local worktrees owned by the inbox."""
import re
from pathlib import Path

from .providers import Error, HOST, SHA, split
from .workspace import (check_worktree_files, check_worktree_removable, fetch_git, git,
                        managed_directory, remove_worktree, worktree_records)

ANDROID = "stripe-internal/android"
MINT = "stripe-internal/mint"


def tracking_ref(ref):
    return "refs/remotes/origin/" + ref.removeprefix("refs/heads/")


def origin_matches(url, repo):
    return bool(re.fullmatch(r"(?:(?:https|ssh)://(?:[^/]+@)?" + re.escape(HOST)
                             + r"/|(?:[^/@:]+@)?" + re.escape(HOST) + r":)"
                             + re.escape(repo) + r"(?:\.git)?/?", url.strip(), re.I))


def checkout_publishes_branch(cwd, repo, branch):
    """Match a PR's source against the branch or upstream in this worktree."""
    if not cwd or not (cwd / ".git").exists():
        return False
    target = "refs/heads/" + branch
    try:
        local = git(cwd, "symbolic-ref", "--quiet", "HEAD", timeout=3).strip()
        if local == target and origin_matches(git(cwd, "config", "--get", "remote.origin.url", timeout=3), repo):
            return True
        upstream = git(cwd, "for-each-ref", "--format=%(upstream:remotename)%00%(upstream:remoteref)",
                       local, timeout=3).rstrip("\n")
        remote, _, ref = upstream.partition("\0")
        return bool(ref == target and remote and remote != "." and origin_matches(
            git(cwd, "config", "--get", f"remote.{remote}.url", timeout=3), repo))
    except Error:
        return False


class LocalCheckout:
    def __init__(self, store, clones=None):
        self.store = store
        self.clones = clones or Path.home() / "stripe"

    @staticmethod
    def matches_clone(path, repo):
        if path.is_symlink() or not (path / ".git").is_dir():
            return False
        try:
            return origin_matches(git(path, "config", "--local", "--get", "remote.origin.url"), repo)
        except Error:
            return False

    def clone(self, repo):
        preferred = self.clones / repo.split("/")[-1]
        if self.matches_clone(preferred, repo):
            return preferred
        for path in sorted(self.clones.glob("*")):
            if path != preferred and self.matches_clone(path, repo):
                return path
        raise Error(f"No local clone of {repo} found in {self.clones}. Clone it to {preferred} and press Enter to retry.")

    @staticmethod
    def remote_default(root):
        output = git(root, "ls-remote", "--symref", "origin", "HEAD", timeout=15)
        fields = [line.split("\t")[0] for line in output.splitlines() if line.endswith("\tHEAD")]
        ref = next((field.removeprefix("ref: ") for field in fields if field.startswith("ref: refs/heads/")), None)
        head = next((field for field in fields if SHA.fullmatch(field)), None)
        if not ref or not head:
            raise Error(f"Could not find the default branch of {root}'s origin")
        return ref, head

    @staticmethod
    def default_branch(root):
        prefix = "refs/remotes/origin/"
        try:
            ref = git(root, "symbolic-ref", "refs/remotes/origin/HEAD").strip()
            if ref.startswith(prefix):
                return "refs/heads/" + ref[len(prefix):], ref
        except Error:
            pass  # Some clones have no local origin/HEAD.
        ref, _ = LocalCheckout.remote_default(root)
        return ref, tracking_ref(ref)

    def android_workspace(self, key):
        return dict(cwd=str(self.store.home / "workspaces" / key), repo=str(self.clone(ANDROID)),
                    branch=self.session_branch(key), head_repo=ANDROID)

    @staticmethod
    def session_branch(key):
        return "agent-manager/" + key.removeprefix("session-")

    @staticmethod
    def android_slot_current(slot):
        cwd = Path(slot["cwd"])
        if not managed_directory(cwd) or not slot.get("base_head"):
            return False
        try:
            heads = git(cwd, "rev-parse", "HEAD", tracking_ref(slot["base_ref"]), timeout=3).splitlines()
            branch = git(cwd, "branch", "--show-current", timeout=3).strip()
        except Error:
            return False
        return heads == [slot["base_head"]] * 2 and branch == slot["branch"]

    @staticmethod
    def branch_record(root, branch):
        ref = "branch refs/heads/" + branch
        return next((fields for fields in worktree_records(root)
                     if fields[0].startswith("worktree ") and ref in fields), None)

    @classmethod
    def branch_checkout(cls, root, branch):
        if record := cls.branch_record(root, branch):
            return Path(record[0][9:])

    def prepare(self, row, pr=None, *, base_ref=None):
        pr_key, key = row["pr_key"], row["key"]
        repo, number = split(pr_key) if pr_key else (ANDROID, None)
        root = Path(row["repo"]) if row.get("repo") else self.clone(repo)
        if row.get("repo") and not self.matches_clone(root, repo):
            raise Error(f"The original checkout at {root} is no longer a clone of {repo}")
        cwd = self.store.home / "workspaces" / key
        # A newly discovered PR may already be checked out in the user's primary clone.
        branch = pr["branch"] if pr and not row.get("automatic") else self.session_branch(key)
        source = dict(pr_branch=pr["branch"], head_repo=pr.get("head_repo")) if pr else dict(head_repo=repo)
        git(root, "check-ref-format", "--branch", branch)
        with self.store.lock("checkout-" + root.name, wait=True):
            current = self.branch_checkout(root, branch)
            if current and current.resolve() != cwd.resolve():
                raise Error(f"Branch {branch} is already checked out at {current}. Keep that checkout or free the branch.")
            if current and managed_directory(cwd):
                return dict(cwd=str(cwd), repo=str(root), branch=branch, **source)
            if managed_directory(cwd):
                raise Error(f"The managed path already exists: {cwd}")
            cwd.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            base_fields = {}
            if pr:
                cache = "refs/agent-manager/inbox/" + key
                fetch_git(root, "--no-tags", "origin", f"+refs/pull/{number}/head:{cache}", timeout=180)
                head = git(root, "rev-parse", cache).strip()
                if head != pr["head"]:
                    raise Error("The PR head changed during fetch. Press Enter to try again.")
            elif row.get("saved_head"):
                head = row["saved_head"]
            else:
                ref, base = (base_ref, tracking_ref(base_ref)) if base_ref else self.default_branch(root)
                fetch_git(root, "--no-tags", "origin", f"+{ref}:{base}", timeout=180)
                head = git(root, "rev-parse", base).strip()
                base_fields = dict(base_ref=ref, base_head=head)
            if not SHA.fullmatch(head):
                raise Error("Git did not return a commit for the checkout")
            old = git(root, "for-each-ref", "--format=%(objectname) %(refname)", "refs/heads/" + branch)
            tip = next((line.split()[0] for line in old.splitlines()
                        if line.split()[1] == "refs/heads/" + branch), None)
            if tip:
                if tip != head and head != git(root, "merge-base", tip, head).strip():
                    raise Error(f"Local branch {branch} is behind or has diverged. Update it before opening this PR.")
                git(root, "worktree", "add", "--", str(cwd), branch, timeout=240)
            else:
                git(root, "worktree", "add", "-b", branch, "--", str(cwd), head, timeout=240)
            return dict(cwd=str(cwd), repo=str(root), branch=branch, published_head=pr["head"] if pr else None,
                        **source, **base_fields)

    def retire(self, row, *, dry_run=False):
        if not row.get("repo") or not row.get("cwd"):
            return None
        root, cwd = Path(row["repo"]), Path(row["cwd"])
        with self.store.lock("checkout-" + root.name, wait=True):
            return self._retire(row, root, cwd, dry_run=dry_run)

    def _retire(self, row, root, cwd, *, dry_run=False):
        if cwd != self.store.home / "workspaces" / row["key"]:
            raise Error(f"Unexpected worktree path: {cwd}")
        if not managed_directory(cwd):
            return row.get("saved_head")
        record = self.branch_record(root, row["branch"])
        if not record or Path(record[0][9:]).resolve() != cwd.resolve():
            raise Error(f"Worktree no longer uses the session branch: {cwd}")
        head = git(cwd, "rev-parse", "HEAD").strip()
        if row["kind"] == "android":
            if not dry_run:
                check_worktree_files(cwd)
            base_ref = tracking_ref(row["base_ref"]) if row.get("base_ref") else None
            remove_worktree(root, cwd, row["branch"], base_ref=base_ref, dry_run=dry_run)
        else:
            if dry_run:
                check_worktree_removable(cwd, record)
            else:
                check_worktree_files(cwd)
            if head != row.get("published_head"):
                raise Error(f"PR worktree has commits after the saved PR head: {cwd}")
            if dry_run:
                return head
            git(root, "worktree", "remove", str(cwd), timeout=120)
            if row.get("automatic") and row["branch"] == self.session_branch(row["key"]):
                git(root, "update-ref", "-d", "refs/heads/" + row["branch"], head)
            git(root, "update-ref", "-d", "refs/agent-manager/inbox/" + row["key"])
            # Keep any manually opened PR branch.
        return head
