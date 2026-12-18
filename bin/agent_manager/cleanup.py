"""Preview and collect only registered worktrees from the archive queue."""
import time
from dataclasses import dataclass, replace
from pathlib import Path

from .inbox import ANDROID_SLOT, is_remote
from .providers import Error, run
from .store import CLOSE_GRACE, SESSION_ID
from .workspace import managed_directory, remove_worktree


@dataclass(frozen=True)
class Worktree:
    key: str
    title: str
    path: Path
    archived_at: float
    older: bool = False
    size: int | None = None
    note: str = ""


def disk_usage(path):
    # Allocated blocks, without following symlinks or descending into other volumes.
    return int(run(["du", "-skx", str(path)], timeout=120).split(None, 1)[0]) * 1024


def archived_worktrees(inbox):
    store, engine = inbox.store, inbox.engine
    spare = (store.setting(ANDROID_SLOT) or {}).get("pane_key")
    for row in inbox.tasks.rows():
        if (row["key"] != spare and row.get("archived_at") and not row.get("collected_at")
                and row["kind"] in ("android", "edit") and not is_remote(row)
                and row.get("cwd") and row.get("repo")):
            yield Worktree(row["key"], row["title"], Path(row["cwd"]), row["archived_at"]), row

    older = {row["key"]: row for row in store.sessions()}
    for key, closure in store.closed_sessions().items():
        if closure["legacy"] or closure["closed_at"] is None:
            continue
        if SESSION_ID.fullmatch(key):
            row = older.get(key)
            if not row or not row["repo"]:
                continue
            path, title = Path(row["cwd"]), row["title"]
        else:
            row = store.one(key) or {}
            path, title = engine.workspace.checkout(key), row.get("title") or key
        yield Worktree(key, title, path, closure["closed_at"], older=True), row


def estimate(inbox, *, now=None):
    """Return archive dates, safety checks, and allocated size without closing anything."""
    store, engine = inbox.store, inbox.engine
    now = time.time() if now is None else now
    panes = inbox.tmux.sessions()
    worktrees = []
    for tree, row in sorted(archived_worktrees(inbox), key=lambda item: item[0].archived_at):
        if inbox.stop.is_set():
            break
        try:
            if not managed_directory(tree.path):
                continue  # Already removed, possibly by the scanner.
            if now < tree.archived_at + CLOSE_GRACE:
                tree = replace(tree, note="Within the 24-hour restore window")
            elif panes.get(inbox.tmux.name(row.get("pane_key") or tree.key)):
                tree = replace(tree, note="A tmux client is still attached")
            else:
                if not tree.older:
                    inbox.checkout.retire(row, dry_run=True)
                elif SESSION_ID.fullmatch(tree.key):
                    if tree.path != store.home / "workspaces" / tree.key:
                        raise Error(f"Unexpected session workspace: {tree.path}")
                    branch = "agent-manager/" + tree.key.removeprefix("session-")
                    remove_worktree(Path(row["repo"]), tree.path, branch, dry_run=True)
                else:
                    engine.workspace.reclaim_pr(store, tree.key, dry_run=True)
                if managed_directory(tree.path):
                    tree = replace(tree, size=disk_usage(tree.path))
                else:
                    continue
        except (Error, OSError, ValueError) as exc:
            if not tree.path.exists() and not tree.path.is_symlink():
                continue
            tree = replace(tree, note=str(exc))
        worktrees.append(tree)
    return worktrees


def collect(inbox, worktrees):
    """Apply the previewed candidates; the regular collectors verify state again."""
    results = []
    for tree in worktrees:
        if tree.size is None or inbox.stop.is_set():
            continue
        try:
            expected = (tree.archived_at, tree.path)
            if tree.older:
                collected = tree.key in inbox.engine.collect_closed(worktrees={tree.key: expected})
                closure = inbox.store.closure(tree.key) or {}
                error = closure.get("cleanup_error")
            else:
                collected = inbox.retire({"key": tree.key}, worktree=expected)
                error = None
            if collected:
                results.append(replace(tree, note="Removed"))
                continue
            note = error or "Skipped (state changed, busy, or already collected)"
        except (Error, OSError) as exc:
            note = str(exc)
        results.append(replace(tree, size=None, note=note))
    return results
