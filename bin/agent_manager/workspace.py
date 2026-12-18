"""Shared Git objects and private PR worktrees."""
import contextlib
import os
import re
import shutil
import signal
import subprocess
import tempfile
from pathlib import Path

from .providers import Error, HOST, SHA, fingerprint, run, split
from .store import slug

MINT = "stripe-internal/mint"


class HeadChanged(Error):
    pass


def pull_ref(number):
    return f"refs/agent-manager/pulls/{number}"


def git_args(path, *args):
    return ["git", "-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-C", str(path), *args]


def git(path, *args, timeout=40):
    return run(git_args(path, *args), timeout=timeout)


def fetch_git(path, *args, timeout):
    # Git runs SSH and index-pack as children. Stop the group so a timed-out
    # fetch cannot keep writing its pack after the mirror lock is released.
    try:
        with subprocess.Popen(["git", "-C", str(path), "fetch", *args],
                              stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, start_new_session=True,
                              env=dict(os.environ, GIT_TERMINAL_PROMPT="0")) as proc:
            try:
                _, stderr = proc.communicate(timeout=timeout)
            except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    _, stderr = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    _, stderr = proc.communicate()
                if isinstance(exc, KeyboardInterrupt):
                    raise
                detail = stderr.decode(errors="replace").strip()
                raise Error(f"Git fetch timed out after {timeout}s"
                            + (f": {detail[-500:]}" if detail else "")) from exc
            if proc.returncode:
                raise Error(f"Git fetch: {stderr.decode(errors='replace').strip()[-800:]}")
    except OSError as exc:
        raise Error(f"Git fetch: {exc}") from exc


def pinned_ref(number, head):
    if not isinstance(head, str) or not SHA.fullmatch(head):
        raise Error("Invalid PR commit")
    return f"refs/agent-manager/commits/{number}/{head}"


def managed_directory(path):
    if path.parent.is_symlink() or path.is_symlink() or (path.exists() and not path.is_dir()):
        raise Error(f"Unexpected managed directory: {path}")
    return path.is_dir()


def remove_directory(path):
    if managed_directory(path):
        shutil.rmtree(path)


def check_worktree_files(path):
    if git(path, "--no-optional-locks", "status", "--porcelain", "--ignore-submodules=none",
           "--untracked-files=all").strip():
        raise Error(f"Worktree has local changes: {path}")


def worktree_records(repo):
    return [record.split("\0") for record in
            git(repo, "worktree", "list", "--porcelain", "-z").split("\0\0")]


def check_worktree_removable(path, record):
    if any(field == "locked" or field.startswith("locked ") for field in record):
        raise Error(f"Worktree is locked: {path}")
    check_worktree_files(path)
    if Path(git(path, "rev-parse", "--absolute-git-dir").strip(), "modules").is_dir():
        raise Error(f"Worktree has initialized submodules: {path}")


def remove_worktree(repo, path, branch, *, published_prefix=None, base_ref=None, dry_run=False):
    exists = managed_directory(path)
    branch_ref = "refs/heads/" + branch
    resolved = path.resolve()
    record = next((fields for fields in worktree_records(repo)
                   if fields[0].startswith("worktree ") and Path(fields[0][9:]).resolve() == resolved), None)
    if exists and not record:
        raise Error(f"Worktree is not registered with its original repository: {path}")
    if dry_run and exists:
        check_worktree_removable(path, record)

    branches = dict(line.split() for line in git(
        repo, "for-each-ref", "--format=%(refname) %(objectname)", branch_ref).splitlines())
    branch_tip = branches.get(branch_ref)
    tips = {branch_tip} if branch_tip else set()
    if exists:
        # A user may have switched to a detached commit while working here.
        tips.add(git(path, "rev-parse", "--verify", "HEAD").strip())
    for tip in tips:
        if base_ref and base_ref != branch_ref:
            try:
                git(repo, "merge-base", "--is-ancestor", tip, base_ref, timeout=5)
            except Error:
                pass  # The commit might still be saved on a different branch.
            else:
                continue
        refs = git(repo, "for-each-ref", "--contains", tip, "--format=%(refname)").splitlines()
        if not any(ref != branch_ref and (
                ref.startswith(("refs/heads/", "refs/remotes/", "refs/tags/"))
                or (published_prefix and ref.startswith(published_prefix))) for ref in refs):
            raise Error(f"Worktree or branch has commits that are not saved elsewhere: {path} ({branch})")

    if dry_run:
        return
    # Git refuses dirty, locked, and otherwise unsafe worktrees without --force.
    if record:
        git(repo, "worktree", "remove", str(path), timeout=120)
    if branch_tip:
        git(repo, "branch", "-D", "--", branch)


class Workspace:
    def __init__(self, home):
        self.home = home

    def mirror(self, key):
        repo, _ = split(key)
        return self.home / "mirrors" / fingerprint(repo)[:24]

    def checkout(self, key):
        return self.home / "worktrees" / slug(key)

    def has_checkout(self, key):
        path = self.checkout(key)
        return not path.is_symlink() and (path / ".git").is_file()

    def reclaim_pr(self, store, key, *, dry_run=False):
        _, number = split(key)
        mirror, path = self.mirror(key), self.checkout(key)
        with store.lock("mirror-" + mirror.name, wait=True):
            if not managed_directory(mirror):
                if managed_directory(path):
                    raise Error(f"Worktree's Git cache is missing: {path}")
                return
            pins = f"refs/agent-manager/commits/{number}/"
            remove_worktree(mirror, path, f"agent-manager/{number}", published_prefix=pins, dry_run=dry_run)
            if dry_run:
                return
            refs = git(mirror, "for-each-ref", "--format=%(refname)").splitlines()
            owned = [ref for ref in refs if ref.startswith(pins) or ref in (
                pull_ref(number), f"refs/agent-manager/fetches/{number}")]
            for ref in owned:
                git(mirror, "update-ref", "-d", ref)
            worktrees = git(mirror, "worktree", "list", "--porcelain", "-z").split("\0")
            if len(owned) == len(refs) and sum(field.startswith("worktree ") for field in worktrees) == 1:
                remove_directory(mirror)

    def mint_reference(self, mirror, base):
        checkout = Path.home() / "stripe" / "mint"
        remote = rf"(?:(?:https|ssh)://(?:[^/\s]+@)?{re.escape(HOST)}/|[^/\s]+@{re.escape(HOST)}:){MINT}(?:\.git)?/?"
        try:
            if (not re.fullmatch(remote, git(checkout, "config", "--get", "remote.origin.url").strip())
                    or git(checkout, "rev-parse", "--is-shallow-repository").strip() != "false"):
                return None
            # Refuse partial clones: review source must remain readable offline.
            try:
                git(checkout, "config", "--get-regexp", r"^remote\..*\.promisor$")
            except Error:
                pass
            else:
                return None
            common = Path(git(checkout, "rev-parse", "--path-format=absolute",
                              "--git-common-dir").strip()).resolve()
            objects = common / "objects"
            if not objects.is_dir() or "\n" in str(objects):
                return None
            tip = None
            if isinstance(base, str) and SHA.fullmatch(base):
                try:
                    git(checkout, "cat-file", "-e", f"{base}^{{commit}}")
                    tip = base
                except Error:
                    pass
            if not tip:
                tip = git(checkout, "rev-parse", "--verify", "refs/remotes/origin/master^{commit}").strip()
            if not SHA.fullmatch(tip):
                return None
        except Error:
            return None

        # Only the manager cache changes. Git keeps shared objects in the
        # regular checkout and stores fetched PR objects in the private mirror.
        alternates = mirror / "objects" / "info" / "alternates"
        previous = alternates.read_text().splitlines() if alternates.exists() else []
        if str(objects) not in previous:
            with tempfile.NamedTemporaryFile(mode="w", dir=alternates.parent, delete=False) as file:
                temp = Path(file.name)
                try:
                    file.write("\n".join([*previous, str(objects)]) + "\n")
                    file.close()
                    temp.replace(alternates)
                finally:
                    temp.unlink(missing_ok=True)
        return tip

    def cache(self, store, key, pr, *, publish=True):
        repo, number = split(key)
        mirror = self.mirror(key)
        head = pr["head"]
        pin = pinned_ref(number, head)
        with store.lock("mirror-" + mirror.name, wait=True):
            mirror.mkdir(mode=0o700, parents=True, exist_ok=True)
            if mirror.is_symlink():
                raise Error("Unexpected Git cache symlink")
            if not (mirror / "HEAD").exists():
                git(mirror, "init", "-q", "--bare", ".")
            if not self.has(key, head):
                remote = f"https://{HOST}/{repo}.git"
                fetched = f"refs/agent-manager/fetches/{number}"
                tip = self.mint_reference(mirror, pr["base"]) if repo == MINT else None
                options = ("--negotiation-tip", tip) if tip else ("--depth=32",)
                fetch_git(mirror, "--no-tags", "--no-recurse-submodules", "--no-auto-maintenance",
                          *options, remote, f"+refs/pull/{number}/head:{fetched}",
                          timeout=120 if tip else 300)
                if git(mirror, "rev-parse", "--verify", fetched).strip() != head:
                    raise HeadChanged("PR head changed during source fetch; try again")
                git(mirror, "update-ref", pin, head)
            # Only the inbox sync moves this ref. Live reads may see a newer head
            # before the service has refreshed the rest of the PR context.
            if publish:
                git(mirror, "update-ref", pull_ref(number), head)

    def cached_head(self, key):
        _, number = split(key)
        try:
            return git(self.mirror(key), "--no-lazy-fetch", "rev-parse", "--verify",
                       pull_ref(number) + "^{commit}").strip()
        except Error as exc:
            raise Error("No synced PR source yet; wait for a scan or run source without --cached") from exc

    def has(self, key, head):
        _, number = split(key)
        try:
            return git(self.mirror(key), "rev-parse", "--verify",
                       pinned_ref(number, head) + "^{commit}").strip() == head
        except Error:
            return False

    def ensure_checkout(self, store, key, head):
        mirror, path = self.mirror(key), self.checkout(key)
        _, number = split(key)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with store.lock("mirror-" + mirror.name, wait=True):
            if path.is_symlink():
                raise Error("Unexpected checkout symlink")
            if not (path / ".git").is_file():
                if path.exists() and (not path.is_dir() or any(path.iterdir())):
                    raise Error(f"Managed worktree is missing: {path}")
                if not self.has(key, head):
                    raise Error("Published PR commit is not cached yet")
                # Keep a local branch and fixed path so a refresh never replaces your files or commits.
                git(mirror, "worktree", "add", "-b", f"agent-manager/{number}",
                    str(path), head, timeout=240)
            if not (path / ".git").is_file():
                raise Error(f"Managed worktree is missing: {path}")
            common = git(path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
            if Path(common).resolve() != mirror.resolve():
                raise Error(f"Worktree does not belong to Agent Manager: {path}")
        return path

    def checkout_head(self, key):
        try:
            return git(self.checkout(key), "rev-parse", "--verify", "HEAD").strip()
        except Error:
            return None

    def source(self, key, head, action, value, start=1):
        if not self.has(key, head):
            raise Error(f"PR source for {head} is not cached")
        mirror = self.mirror(key)
        if action == "search":
            if not value or "\n" in value or len(value) > 256:
                raise Error("Search expects a nonempty single-line literal of at most 256 characters")
            return grep(mirror, head, value)

        relative = Path(value)
        if relative.is_absolute() or len(value) > 1024 or any(
                part in (".git", "..") for part in relative.parts):
            raise Error("Use a relative source path")
        if not 1 <= start:
            raise Error("Starting line must be positive")
        if relative == Path("."):
            entry = ("040000", "tree", head, "-")
        else:
            raw = git(mirror, "--no-lazy-fetch", "--literal-pathspecs",
                      "ls-tree", "-l", "-z", head, "--", relative.as_posix()).rstrip("\0")
            fields, tab, name = raw.partition("\t")
            if not tab or name != relative.as_posix():
                raise Error("Path is absent from the PR commit")
            entry = fields.split()
        mode, kind, oid, size = entry
        if action == "list" and kind == "tree":
            raw = git(mirror, "--no-lazy-fetch", "ls-tree", "-z", oid)
            entries = [entry.split("\t", 1) for entry in raw.split("\0") if entry]
            names = [name + ("/" if meta.split()[1] == "tree" else "") for meta, name in entries]
            return "\n".join(names[:500]) + ("\n[listing truncated]" if len(names) > 500 else "")
        if action != "read" or kind != "blob" or mode not in ("100644", "100755"):
            raise Error("Use list for directories and read for regular tracked files")
        if int(size) > 1024 * 1024:
            raise Error("Source file exceeds 1 MiB")
        data = git(mirror, "--no-lazy-fetch", "cat-file", "blob", oid)
        if "\0" in data:
            raise Error("Binary files are not supported")
        lines = data.splitlines()
        return "\n".join(f"{n}: {line[:4000]}" for n, line in
                         enumerate(lines[start - 1:start + 119], start))[:30000]


def grep(mirror, head, value):
    command = ["git", "-C", str(mirror), "--no-lazy-fetch", "grep", "-nIF",
               "-m", "3", "-e", value, head, "--"]
    # Bound output in the child too, so common literals in Mint stay cheap to inspect.
    import selectors
    import time

    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        with selectors.DefaultSelector() as sel:
            sel.register(p.stdout, selectors.EVENT_READ)
            limit, data = 30000, b""
            deadline = time.monotonic() + 25
            while len(data) < limit:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not sel.select(remaining):
                    p.kill()
                    raise Error("Source search timed out")
                chunk = os.read(p.stdout.fileno(), min(8192, limit - len(data)))
                if not chunk:
                    break
                data += chunk
            if len(data) == limit:
                p.terminate()
                data = data.rsplit(b"\n", 1)[0] + b"\n[results truncated]\n"
            elif p.wait(timeout=5) not in (0, 1):
                raise Error("Source search failed")
            return data.decode(errors="replace").rstrip()
