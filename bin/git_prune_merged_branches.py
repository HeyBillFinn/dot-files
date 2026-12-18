#!/usr/bin/python3
"""Delete stale personal branches from the current Git repository.

This is a personal workflow script with hard-coded conventions:

* the integration branch is ``master``;
* the remote is ``origin``;
* normal personal branches start with ``billfinn/``;
* temporary branches start with ``tmp-billfinn/``; and
* dated branches use either ``billfinn/YYYYMMDD-description`` or
  ``billfinn/YYYY-MM-DD-description``.

Running the script:

1. Checks out ``master`` and fetches/prunes ``origin``. Any command failure
   stops the script.
2. Enumerates both local branches and fetched ``origin/*`` remote-tracking
   branches. Remote-only branches are included.
3. Schedules every ``tmp-billfinn/*`` branch for unconditional local and/or
   remote deletion.
4. Deletes each local or remote ``billfinn/*`` ref whose tip commit's committer
   date is at least six calendar months old. Git refs do not retain a reliable
   last-pushed timestamp, so the tip commit date is used as the branch's last
   update. This inactivity rule does not require the branch to be merged.
5. For each remaining dated ``billfinn/*`` branch dated more than three
   calendar months before today, checks its local and remote refs independently.
   A ref is scheduled for deletion only when it appears merged into
   ``origin/master``, including the squash-merge heuristic described below.
6. Deletes scheduled remote branches in batches of at most 10 refs with
   ``git push origin --delete`` so server-side hooks do not time out, then
   deletes local branches with ``git branch -D``. There are no confirmation
   prompts.

Remote pruning only removes local ``origin/*`` refs after their server-side
branches have disappeared. The explicit ``git push origin --delete`` is what
removes branches from GitHub's branch list.

The squash check creates an unreferenced temporary commit object with
``git commit-tree`` and asks ``git cherry`` whether the branch's complete
merge-base-to-tip patch matches one commit on the base branch. Normal Git
garbage collection can eventually remove the temporary object. The heuristic
can miss equivalent work applied as multiple commits or with conflict-resolution
changes.

Run this only from the intended repository. The hard-coded remote and branch
prefixes are not proof of repository identity or branch ownership, and both
local and remote deletion are destructive.
"""

import calendar
from datetime import date
import re
import subprocess
import sys


BASE_BRANCH = "master"
REMOTE_NAME = "origin"
OWNER = "billfinn"
PERSONAL_BRANCH_PREFIX = f"{OWNER}/"
TEMP_BRANCH_PREFIX = f"tmp-{OWNER}/"
MAX_BRANCH_AGE_MONTHS = 3
MAX_BRANCH_INACTIVITY_MONTHS = 6
REMOTE_DELETE_BATCH_SIZE = 10
BRANCH_DATE_PATTERN = re.compile(
    rf"^{re.escape(PERSONAL_BRANCH_PREFIX)}"
    r"(?P<date>\d{8}|\d{4}-\d{2}-\d{2})(?=[-/]|$)"
)


def run_command(command, allowed_returncodes=(0,)):
    """Run a command and raise when it returns an unexpected status."""
    print(command)
    result = subprocess.run(command, capture_output=True, text=True)

    if result.stderr:
        print(result.stderr.rstrip(), file=sys.stderr)

    if result.returncode not in allowed_returncodes:
        if result.stdout:
            print(result.stdout.rstrip(), file=sys.stderr)
        raise subprocess.CalledProcessError(
            result.returncode,
            command,
            output=result.stdout,
            stderr=result.stderr,
        )

    return result


def get_local_branches():
    """Return all local branch names."""
    result = run_command(
        ["git", "for-each-ref", "--format=%(refname:short)", "refs/heads/"]
    )
    return {branch for branch in result.stdout.splitlines() if branch}


def get_remote_branches(remote_name=REMOTE_NAME):
    """Return branch names represented by a remote's tracking refs."""
    ref_prefix = f"refs/remotes/{remote_name}/"
    result = run_command(
        ["git", "for-each-ref", "--format=%(refname)", ref_prefix]
    )
    branches = set()
    for ref_name in result.stdout.splitlines():
        if ref_name.startswith(ref_prefix):
            branch = ref_name[len(ref_prefix) :]
            if branch != "HEAD":
                branches.add(branch)
    return branches


def delete_local_branch(branch):
    """Force-delete a local branch."""
    run_command(["git", "branch", "-D", "--", branch])
    print(f"Deleted local branch: {branch}")


def delete_remote_branches(branches, remote_name=REMOTE_NAME):
    """Delete remote branches in bounded pushes to avoid hook timeouts."""
    sorted_branches = sorted(branches)
    for start in range(0, len(sorted_branches), REMOTE_DELETE_BATCH_SIZE):
        batch = sorted_branches[start : start + REMOTE_DELETE_BATCH_SIZE]
        run_command(["git", "push", remote_name, "--delete", *batch])
        for branch in batch:
            print(f"Deleted remote branch: {remote_name}/{branch}")


def get_branch_date(branch):
    """Return a personal branch's leading compact or dashed date, if valid."""
    match = BRANCH_DATE_PATTERN.match(branch)
    if not match:
        return None

    value = match.group("date").replace("-", "")
    try:
        return date(int(value[0:4]), int(value[4:6]), int(value[6:8]))
    except ValueError:
        return None


def get_ref_last_commit_date(ref_name):
    """Return a ref tip's committer date as a calendar date."""
    result = run_command(["git", "show", "-s", "--format=%cs", ref_name])
    value = result.stdout.strip()
    if not value:
        raise ValueError(f"No commit date found for ref: {ref_name}")
    return date.fromisoformat(value)


def calendar_months_before(value, months):
    """Return the calendar date the requested number of months before value."""
    if months < 0:
        raise ValueError("months must not be negative")

    month_index = value.year * 12 + value.month - 1 - months
    year, zero_based_month = divmod(month_index, 12)
    month = zero_based_month + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


def is_branch_squash_merged(branch, base):
    """Return whether the branch's net patch matches one commit on ``base``.

    Create an unreferenced commit whose parent is the merge base and whose tree
    is the branch tip, then use ``git cherry`` to compare that synthetic net
    patch with commits on ``base``. A ``-`` prefix means an equivalent patch is
    already present.
    """
    merge_base = run_command(["git", "merge-base", base, branch]).stdout.strip()
    tree = run_command(["git", "rev-parse", f"{branch}^{{tree}}"]).stdout.strip()
    temp_commit = run_command(
        ["git", "commit-tree", tree, "-p", merge_base, "-m", "temp squash check"]
    ).stdout.strip()
    result = run_command(["git", "cherry", base, temp_commit])
    return result.stdout.strip().startswith("-")


def is_branch_merged(branch, base):
    """Return whether a ref is reachable from or squash-merged into ``base``."""
    ancestor_result = run_command(
        ["git", "merge-base", "--is-ancestor", branch, base],
        allowed_returncodes=(0, 1),
    )
    if ancestor_result.returncode == 0:
        return True

    return is_branch_squash_merged(branch, base)


def print_branch_list(label, branches):
    """Print a deletion summary."""
    print(f"{label}:")
    if not branches:
        print("  (none)")
        return
    for branch in sorted(branches):
        print(f"  {branch}")


def main(today=None):
    """Find and delete temporary or old merged personal branches."""
    today = today or date.today()
    branch_date_cutoff = calendar_months_before(today, MAX_BRANCH_AGE_MONTHS)
    inactivity_cutoff = calendar_months_before(
        today, MAX_BRANCH_INACTIVITY_MONTHS
    )
    remote_base = f"{REMOTE_NAME}/{BASE_BRANCH}"

    run_command(["git", "checkout", BASE_BRANCH])
    run_command(["git", "remote", "update", REMOTE_NAME, "--prune"])
    run_command(["git", "rev-parse", "--verify", f"{remote_base}^{{commit}}"])

    local_branches = get_local_branches()
    remote_branches = get_remote_branches()
    all_branches = local_branches | remote_branches

    local_deletions = {
        branch
        for branch in local_branches
        if branch.startswith(TEMP_BRANCH_PREFIX)
    }
    remote_deletions = {
        branch
        for branch in remote_branches
        if branch.startswith(TEMP_BRANCH_PREFIX)
    }

    print(
        f"Branch tips last updated on or before {inactivity_cutoff.isoformat()} "
        f"are at least {MAX_BRANCH_INACTIVITY_MONTHS} months inactive."
    )
    print(
        f"Dated branches must be before {branch_date_cutoff.isoformat()} "
        f"to be more than {MAX_BRANCH_AGE_MONTHS} months old."
    )
    for branch in sorted(all_branches):
        if branch.startswith(TEMP_BRANCH_PREFIX):
            continue
        if not branch.startswith(PERSONAL_BRANCH_PREFIX):
            continue

        if branch in local_branches:
            last_updated = get_ref_last_commit_date(branch)
            if last_updated <= inactivity_cutoff:
                print(
                    f"Deleting inactive local branch: {branch} "
                    f"(last updated {last_updated.isoformat()})"
                )
                local_deletions.add(branch)
            else:
                branch_date = get_branch_date(branch)
                if branch_date is None:
                    print(f"Keeping active undated local branch: {branch}")
                elif branch_date >= branch_date_cutoff:
                    print(
                        f"Keeping recent local branch: {branch} "
                        f"({branch_date.isoformat()})"
                    )
                else:
                    print(f"Checking old local branch: {branch}")
                    if is_branch_merged(branch, remote_base):
                        local_deletions.add(branch)
                    else:
                        print(f"Keeping old unmerged local branch: {branch}")

        if branch in remote_branches:
            remote_branch = f"{REMOTE_NAME}/{branch}"
            last_updated = get_ref_last_commit_date(remote_branch)
            if last_updated <= inactivity_cutoff:
                print(
                    f"Deleting inactive remote branch: {remote_branch} "
                    f"(last updated {last_updated.isoformat()})"
                )
                remote_deletions.add(branch)
            else:
                branch_date = get_branch_date(branch)
                if branch_date is None:
                    print(f"Keeping active undated remote branch: {remote_branch}")
                elif branch_date >= branch_date_cutoff:
                    print(
                        f"Keeping recent remote branch: {remote_branch} "
                        f"({branch_date.isoformat()})"
                    )
                else:
                    print(f"Checking old remote branch: {remote_branch}")
                    if is_branch_merged(remote_branch, remote_base):
                        remote_deletions.add(branch)
                    else:
                        print(
                            f"Keeping old unmerged remote branch: {remote_branch}"
                        )

    delete_remote_branches(remote_deletions)
    for branch in sorted(local_deletions):
        delete_local_branch(branch)

    print_branch_list("Deleted remote branches", remote_deletions)
    print_branch_list("Deleted local branches", local_deletions)


if __name__ == "__main__":
    main()
