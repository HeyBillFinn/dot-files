"""A small terminal inbox for opening or inspecting PR chats."""
import curses
import os
import shlex
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path

from . import cleanup
from .android_worktrees import (AndroidWorktrees, Checkout, REFRESH as WORKTREE_REFRESH,
                                SIZE_REFRESH, SIZES as WORKTREE_SIZES, SNAPSHOT as WORKTREE_SNAPSHOT,
                                WORKTREE_IN_USE, active_processes, directory_identity)
from .codex import session_times
from .inbox import QUICK_CAPACITY, is_remote
from .inbox_store import MINT_EDIT_HINT, is_mint_pr, linked_prs
from .preview import Block, cells, preview, printable
from .providers import ACTIVE_MERGE_SUBMISSIONS, Error, GitHub, pr_key, pr_url
from .standalone import title_for
from .store import CLOSE_GRACE, REVIEWER_LABELS
from .workspace import git_args

UP = (curses.KEY_UP, ord("k"))
DOWN = (curses.KEY_DOWN, ord("j"))
JUMP_TOP, JUMP_BOTTOM = ord("g"), ord("G")
NAVIGATE = (*UP, *DOWN, JUMP_TOP, JUMP_BOTTOM)
ENTER = (10, 13, curses.KEY_ENTER)
NEXT_VIEW = (ord("\t"), curses.KEY_RIGHT, ord("l"))
PREV_VIEW = (curses.KEY_BTAB, curses.KEY_LEFT, ord("h"))
BACKSPACE = (8, 127, curses.KEY_BACKSPACE)
ARCHIVE_KEYS = (ord("x"), ord("c"))
LINK_PR_KEY = ord("p")
CLEANUP_KEY, FORCE_KEY, CHANGES_KEY = ord("C"), ord("F"), ord("D")
VIEWS = (("sessions", "Sessions", "s"), ("quick", "Quick", "q"), ("assigned", "Reviews", "r"),
         ("mine", "My PRs", "m"), ("archived", "Archived", "a"), ("worktrees", "Worktrees", "w"))
TAB_JUMPS = {ord(key): index for index, (_, _, key) in enumerate(VIEWS)}
TAB_JUMP_HINT = " · ".join(f"{key} {label}" for _, label, key in VIEWS)
GAP = "  "
DISK_REFRESH_INTERVAL = 5
ACTIVITY_REFRESH_INTERVAL = 0.4
PR_BADGES = {"DRAFT": ("📝", "Draft"), "REVIEW_REQUIRED": ("👀", "Awaiting review"),
             "CHANGES_REQUESTED": ("🔁", "Changes requested"), "CHECKS": ("⏳", "Checks outstanding"),
             "APPROVED": ("✅", "Code owners approved and checks passed"),
             "MERGE_QUEUE": ("🚆", "In merge queue"), "MERGED": ("🟣", "Merged")}


def pr_badge(pr, *, fresh=True):
    if pr.get("state") == "merged":
        return PR_BADGES["MERGED"]
    if pr.get("state") != "open":
        return None
    decision = pr.get("review_decision")
    checks = (pr.get("checks") or {}) if fresh else {}
    if pr.get("draft"):
        key = "DRAFT"
    elif decision == "CHANGES_REQUESTED" or checks.get("owner_status") == "Changes Requested":
        key = "CHANGES_REQUESTED"
    elif checks.get("phase") == "approved" and checks.get("merge_queue_status") in ACTIVE_MERGE_SUBMISSIONS:
        key = "MERGE_QUEUE"
    elif checks.get("owner_passed"):
        # GitHub also includes legacy commit statuses and checks from other apps.
        key = "APPROVED" if not checks["outstanding"] and pr.get("check_rollup") == "SUCCESS" else "CHECKS"
    elif not checks and decision == "APPROVED":
        key = "CHECKS"
    else:
        key = "REVIEW_REQUIRED"
    return PR_BADGES[key]


def text_width(text):
    return sum(map(cells, text))


def fit(text, width, marker="…"):
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    if width <= len(marker):
        return marker[:width]
    width -= len(marker)
    for i, char in enumerate(text):
        width -= cells(char)
        if width < 0:
            return text[:i].rstrip() + marker


def line(win, y, text, style=0):
    height, width = win.getmaxyx()
    if 0 <= y < height and width > 1:
        try:
            win.move(y, 0)
            win.clrtoeol()
            win.addstr(y, 0, fit(printable(str(text)), width - 1), style)
        except curses.error:
            pass


def parse_date(value):
    try:
        if isinstance(value, str):
            try:
                date = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                value = float(value)
            else:
                return date if date.tzinfo else date.replace(tzinfo=timezone.utc)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return datetime.fromtimestamp(value, timezone.utc)
    except (ValueError, OverflowError, OSError):
        pass
    return None


def local_date(date, style="full"):
    if date is None:
        return "—"
    local = date.astimezone()
    day = f"{local:%b} {local.day}"
    if style == "date":
        return day
    clock = local.strftime("%I:%M %p").lstrip("0")
    return f"{day} {clock}" if style == "short" else f"{day}, {local.year}, {clock} {local:%Z}".rstrip()


def elapsed(date, now):
    minutes = max(0, int((now - date).total_seconds() // 60))
    hours, minutes = divmod(minutes, 60)
    days, hours = divmod(hours, 24)
    if days:
        return f"{days}d {hours}h ago" if hours else f"{days}d ago"
    if hours:
        return f"{hours}h {minutes}m ago" if minutes else f"{hours}h ago"
    return f"{minutes}m ago" if minutes else "just now"


def assignment_time(row):
    return parse_date((row["assigned"] or {}).get("assigned_at"))


def assignment_label(date, now, style):
    text = local_date(date, style)
    return f"{text} ({elapsed(date, now)})" if date is not None else text


def detail_blocks(store, workspace, row):
    approvals = Block(f"Approvals on launch: {REVIEWER_LABELS[store.approvals_reviewer(row['key'])]}", "field")
    if "cwd" in row:
        return [Block(row["title"], "title"), Block(f"Session: {row['key']}", "field"),
                Block(f"Workspace: {row['cwd']}", "field"),
                Block(f"Codex thread: {row['thread'] or 'not started'}", "field"), approvals]
    pr, key = row["pr"] or {}, row["key"]
    snapshot = store.read_context(key)
    blocks = [
        Block(f"{key} — {row['title']}", "title"),
        Block(pr_url(key), "meta"),
        Block(f"Author: @{pr['author']}" if pr.get("author") else "Author: —", "field"),
        approvals,
    ]

    def section(title, items):
        blocks.extend((Block(""), Block(title, "section"), *items))

    if row["assigned"] is not None:
        assigned = assignment_label(assignment_time(row), datetime.now(timezone.utc), "full")
        blocks.append(Block(f"Assigned: {assigned}", "field"))
    if pr:
        if badge := pr_badge(pr, fresh=not row.get("scan_error")):
            blocks.append(Block(f"PR state: {badge[0]} {badge[1]}", "field"))
        blocks.extend((Block(f"Created: {local_date(parse_date(pr.get('created_at')))}", "field"),
                       Block(f"Last updated: {local_date(parse_date(pr.get('updated_at')))}", "field")))
    if snapshot:
        description = snapshot["pr"]["body"]
        section("Description", [Block(description, "markdown") if description
                                else Block("No description.", "meta")])

        discussion = snapshot.get("discussion", [])
        recent = discussion[-12:]
        entries = []
        for message in recent:
            if entries:
                entries.append(Block(""))
            author = "@" + message["author"] if message.get("author") else "Unknown author"
            kind = {"review": "Review", "inline": "Inline comment"}.get(message.get("kind"), "Comment")
            date = local_date(parse_date(message.get("at")))
            entries.append(Block(f"{author} · {kind} · {date}", "entry"))
            if path := message.get("path"):
                location = f"{path}:{message['line']}" if message.get("line") else path
                entries.append(Block(location, "meta"))
            if body := message.get("body"):
                entries.append(Block(body, "markdown"))
        if not entries:
            available = "discussion" not in snapshot.get("unavailable", {})
            entries.append(Block("No discussion yet." if available else "Discussion unavailable.", "meta"))
        heading = f"Discussion · latest {len(recent)}" if len(recent) < len(discussion) else "Discussion"
        section(heading, entries)

        ci = snapshot.get("ci") or {}
        checks = []
        if current := pr.get("checks"):
            if phase := current.get("phase"):
                checks.append(Block(f"CIBot phase: {phase}", "field"))
            if status := current.get("merge_queue_status"):
                checks.append(Block(f"Merge Queue: {status}", "field"))
            elif error := current.get("merge_queue_error"):
                checks.append(Block(f"Merge Queue status unavailable: {error}", "warning"))
            checks.append(Block(f"CIBot code owner approval: {current['owner_status']}", "field"))
            outstanding = current["outstanding"]
            if outstanding:
                checks.extend(Block(f"{name}: {state}", "field") for name, state in list(outstanding.items())[:8])
                if len(outstanding) > 8:
                    checks.append(Block(f"{len(outstanding) - 8} more CIBot checks outstanding", "field"))
        if pr.get("check_rollup"):
            checks.append(Block(f"GitHub checks: {pr['check_rollup'].lower()}", "field"))
        if ci.get("status"):
            checks.append(Block(f"CIBot build group: {ci['status']}", "field"))
        checks.extend(Block(f"{f['job']}: {f['message']}", "field")
                      for f in list(ci.get("failures", {}).values())[:12])
        if checks:
            section("Checks", checks)
    else:
        blocks.extend((Block(""), Block("PR content has not been fetched yet.", "meta")))

    session = []
    if pr:
        session.append(Block(f"Published PR head: {pr['head']}", "field"))
    if row["thread"]:
        session.append(Block("Codex session: " + row["thread"], "field"))
    worktree = workspace.checkout(key)
    if workspace.has_checkout(key):
        session.append(Block(f"Worktree: {worktree}", "field"))
        head = workspace.checkout_head(key)
        if head and head != pr.get("head"):
            session.append(Block(f"Worktree HEAD differs: {head}. Local files and commits were kept.", "warning"))
    if snapshot:
        timestamp = local_date(parse_date(snapshot["observed_at"]))
        session.append(Block(f"Context updated: {timestamp}", "field"))
    if session:
        section("Session and source", session)

    alerts = [Block(f"{label}: {row[field]}", "warning") for field, label in
              (("scan_error", "PR refresh"), ("source_error", "Source"), ("chat_error", "Chat"))
              if row[field]]
    alerts.extend(Block(f"{name}: refresh unavailable ({error})", "warning")
                  for name, error in snapshot.get("unavailable", {}).items())
    if alerts:
        section("Refresh issues", alerts)
    return blocks


def details(store, workspace, row):
    # Keep show suitable for piping, with the original Markdown text.
    return "\n".join(block.text for block in detail_blocks(store, workspace, row))


def poll(store, queue):
    status = store.setting("poll:" + queue, {})
    if status.get("running"):
        return "scanning"
    if store.setting("scan:" + queue):
        return "scan queued"
    if status.get("error"):
        return "scan error: " + status["error"]
    if status.get("at"):
        return "scanned " + time.strftime("%H:%M", time.localtime(status["at"]))
    return "waiting for the first scan"


def agent_state(row, running, pane_state, working, closed):
    if closed:
        return "closed"
    startup = row.get("startup")
    if startup is not None:
        return "starting" if running and not startup.get("error") else "error"
    if running:
        return pane_state or ("working" if working else "ready")
    if row.get("chat_error"):
        return "error"
    if row.get("seeded", row["thread"]):
        return "saved"
    return "new" if "cwd" in row else "starting"


def cleanup_label(closure, now):
    if closure["legacy"]:
        return "Kept (old close)"
    if closure["cleanup_error"]:
        return "Cleanup blocked"
    remaining = int(closure["closed_at"] + CLOSE_GRACE - now.timestamp())
    if remaining < 60:
        return "Cleanup soon"
    hours, minutes = divmod(remaining // 60, 60)
    return f"Cleanup in {hours}h {minutes}m" if hours else f"Cleanup in {minutes}m"


def disk_size(size):
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def cleanup_blocks(worktrees, *, result=False, merged=False):
    now = datetime.now(timezone.utc)
    ready = [tree for tree in worktrees if tree.size is not None]
    total = disk_size(sum(tree.size for tree in ready))
    count = f"{len(ready)} worktree" + ("" if len(ready) == 1 else "s")
    summary = (f"Removed {count} (estimated {total})" if result else
               f"{count} ready · estimated {total} reclaimable")
    blocks = [Block("Worktree cleanup", "title"), Block(summary, "field")]
    if not result:
        blocks.append(Block("Estimates cover checkout files. Shared Git data is excluded.", "meta"))
        if not merged and any(tree.older for tree in ready):
            blocks.append(Block("Older sessions follow their existing cleanup policy, which can also remove chat history.", "meta"))
        if not worktrees:
            blocks.append(Block("No merged PR worktrees found." if merged else "No worktrees are scheduled for cleanup."))
    for tree in worktrees:
        date = parse_date(tree.pr["merged_at"] if merged else tree.archived_at)
        event = "Merged" if merged else "Archived"
        state = tree.note or f"Ready · {disk_size(tree.size)}"
        if result and tree.size is not None:
            state += f" · {disk_size(tree.size)} estimated"
        blocks.extend((Block(""), Block(tree.title, "section"),
                       Block(f"{event}: {assignment_label(date, now, 'full')}", "field"),
                       Block(state, "field" if tree.size is not None else "warning"),
                       Block(str(tree.path), "meta")))
    return blocks


@contextmanager
def terminal(win):
    curses.def_prog_mode()
    curses.endwin()
    try:
        yield
    finally:
        curses.reset_prog_mode()
        win.clearok(True)


TYPES = {"android": "Android", "minion": "Minion", "review": "Review",
         "quick": "Quick", "edit": "Edit PR", "legacy": "Codex"}
ICONS = {"Waiting": "🙋", "Working": "🔄", "Ready": "🟢", "Warming": "⏳",
         "Preparing": "⏳", "Provisioning": "⏳", "Queued": "⏳", "Error": "🔴"}
LAUNCH = {"a": ("android", "Android"), "m": ("minion", "Mint Minion")}


def timestamp(value):
    date = parse_date(value)
    return date.timestamp() if date else 0


@dataclass
class Chat:
    data: dict
    state: str
    at: float
    archived: bool = False
    legacy: bool = False
    writable: bool = False
    attached: bool = False
    merged_archive: bool = False
    custom_title: str | None = None
    pinned_at: float = 0

    @property
    def key(self):
        return self.data["key"]

    @property
    def title(self):
        return self.custom_title or self.data["title"]

    @property
    def kind(self):
        if self.legacy:
            return "legacy" if "cwd" in self.data else "edit" if self.writable else "review"
        return self.data["kind"]


@dataclass
class Entry:
    key: str
    title: str
    pr: dict | None = None
    chat: Chat | None = None
    prs: dict = field(default_factory=dict)
    worktree: Checkout | None = None
    worktree_stat: os.stat_result | None = None
    worktree_size: dict | None = None
    worktree_removal: dict | None = None

    @property
    def identity(self):
        return self.chat.key if self.chat else self.key

    @property
    def assigned(self):
        return max((date for pr in self.prs.values() if pr and (date := assignment_time(pr))), default=None)

    @property
    def pinned_at(self):
        return self.chat.pinned_at if self.chat else 0

    @property
    def waiting(self):
        return bool(self.chat and self.chat.state == "Waiting")

    @property
    def at(self):
        if self.worktree:
            if self.worktree.pr:
                return timestamp(self.worktree.pr.get("updated_at"))
            return self.worktree_stat.st_mtime if self.worktree_stat else 0
        pr = (self.pr or {}).get("pr") or {}
        return self.chat.at if self.chat else timestamp(pr.get("updated_at"))

    @property
    def mine(self):
        return bool(self.pr and self.pr["mine"])


def read_activity(tmux, threads):
    updates, creations, working = session_times(threads)
    try:
        sessions = tmux.sessions()
        panes = tmux.pane_states() if sessions else {}
    except Error:
        sessions, panes = {}, {}
    return updates, creations, working, sessions, panes


def build_entries(store, tasks, tmux, workspace, view, *, observe=None, archive_changes=None):
    prs = {row["key"]: row for row in store.rows(include_inactive=True)}
    archive_changes = archive_changes or {}
    closed, legacy = {}, []
    if view != "quick":
        closed = store.closed_sessions()
        legacy_links = store.legacy_links()
        legacy = [row for row in prs.values() if row["seeded"] or row["thread"]] + store.sessions()
        for row in legacy:
            key = row["key"]
            row["pr_links"] = legacy_links.get(key, [key] if key in prs else [])
            if key in archive_changes:
                if (at := archive_changes[key]) is None:
                    closed.pop(key, None)
                else:
                    closed[key] = {"closed_at": at, "cleanup_error": None}
    task_rows = [row for row in tasks.rows() if view != "quick" or row["kind"] == "quick"]
    custom_titles = store.session_titles()
    pins = store.session_pins()
    threads = tuple(row.get("thread") for row in (*legacy, *task_rows)
                    if "kind" not in row or not is_remote(row))
    activity = (observe(threads) if observe else read_activity(tmux, threads)) if threads else None
    updates, creations, working, sessions, panes = activity or ({}, {}, set(), {}, {})
    entries = []

    def add(chat):
        links = {key: prs.get(key) for key in linked_prs(chat.data)}
        if view in ("mine", "assigned") and not any(
                pr and (pr["mine"] if view == "mine" else pr["assigned"] is not None)
                and (pr["pr"] or {}).get("state", "open") == "open" for pr in links.values()):
            return
        chat.custom_title = custom_titles.get(chat.key)
        chat.pinned_at = pins.get(chat.key, 0)
        primary = next(iter(links), chat.key)
        entries.append(Entry(primary, chat.title, links.get(primary), chat, links))

    def merged_archive(row):
        keys = linked_prs(row)
        if not keys or row["key"] in archive_changes:
            return None
        metadata = [(prs.get(key) or {}).get("pr") or {} for key in keys]
        if all(pr.get("state") == "merged" for pr in metadata) and not store.setting("keep-merged:" + row["key"]):
            return max(timestamp(pr.get("merged_at")) or timestamp(pr.get("updated_at")) for pr in metadata)
        return None

    for row in legacy:
        key, thread = row["key"], row["thread"]
        pr = prs.get(key)
        closure = closed.get(key)
        if closure and closure["closed_at"] is None:
            continue
        merged = merged_archive(row) if not closure else None
        archived = bool(closure) or merged is not None
        if archived != (view == "archived"):
            continue
        name = tmux.name(key)
        state = agent_state(row, name in sessions, panes.get(name), thread in working, archived).title()
        at = (closure["closed_at"] if closure else merged if merged is not None else
              updates.get(thread) or creations.get(thread) or row.get("created_at", 0))
        writable = bool(row.get("repo") or (pr and (pr["mine"] or pr["edit"]) and workspace.has_checkout(key)))
        add(Chat(row, state, at, archived, True, writable, sessions.get(name, False),
                 merged_archive=merged is not None))
    for row in task_rows:
        archived_at = archive_changes.get(row["key"], row.get("archived_at"))
        merged = merged_archive(row) if archived_at is None else None
        archived = archived_at is not None or merged is not None
        if archived != (view == "archived"):
            continue
        thread = row.get("thread")
        at, state, attached = timestamp(row.get("chat_at")), row["status"], False
        if not is_remote(row):
            name = tmux.name(row.get("pane_key") or row["key"])
            attached = sessions.get(name, False)
            at = max(at, updates.get(thread, 0)) or creations.get(thread)
            if row["phase"] == "live" and activity is not None:
                state = ((panes.get(name) or ("working" if thread in working else "ready")).title()
                         if name in sessions else "Saved" if thread else "Stopped")
        add(Chat(row, "Archived" if archived else state, archived_at or merged or at or row["created_at"],
                 archived, writable=row["kind"] in ("edit", "android"), attached=attached, merged_archive=merged is not None))
    def sort_key(entry):
        at = entry.at
        if view == "assigned":
            at = assigned.timestamp() if (assigned := entry.assigned) else float("-inf")
        return entry.pinned_at, entry.waiting, at

    entries.sort(key=sort_key, reverse=True)
    return entries


def match_entry(entry, query):
    if tree := entry.worktree:
        pr = tree.pr or {}
        text = " ".join((entry.key, tree.key or "", tree.branch, pr.get("state", ""),
                         pr.get("title", ""))).casefold()
        return all(term in text for term in query.casefold().split())
    parts = [entry.key, entry.title]
    if entry.chat:
        parts.extend((entry.chat.key, entry.chat.title, TYPES[entry.chat.kind],
                      str(entry.chat.data.get("repo") or "").rsplit("/", 1)[-1]))
    for key, info in (entry.prs or {entry.key: entry.pr}).items():
        pr = (info or {}).get("pr") or {}
        parts.extend((key, (info or {}).get("title", ""), "@" + (pr.get("author") or "")))
    text = " ".join(parts).casefold()
    return all(term in text for term in query.casefold().split())


def worktree_entries(inventory, sizes=None, removals=None):
    sizes = sizes or {}
    removals = removals or {}
    trees = {path: Checkout(**job["checkout"]) for path, job in removals.items()}
    for data in inventory.get("rows", []):
        tree = Checkout(**data)
        trees[str(tree.path)] = tree
    entries = []
    for path, tree in trees.items():
        try:
            info = tree.path.lstat()
        except OSError:
            info = None
        if info is not None and not stat.S_ISDIR(info.st_mode):
            info = None
        job = removals.get(path)
        if info is None and not job:
            continue
        size = sizes.get(path) if info else None
        if size and size["identity"] != directory_identity(info):
            size = None  # A different checkout now occupies the same directory path.
        entries.append(Entry(path, tree.title, worktree=tree, worktree_stat=info, worktree_size=size, worktree_removal=job))
    return sorted(entries, key=lambda entry: (entry.worktree.primary, -entry.at, entry.key))


def table_values(entry, view, now):
    if tree := entry.worktree:
        pr = tree.pr or {}
        merge = pr.get("state", "").title() or ("Unknown" if tree.key else "—")
        location = str(tree.path)
        if tree.path.is_relative_to(Path.home()):
            location = "~/" + str(tree.path.relative_to(Path.home()))
        date = local_date(parse_date(entry.at) if entry.at else None, "short")
        if not pr and entry.worktree_stat:
            date += " dir"
        size = disk_size(entry.worktree_size["bytes"]) if entry.worktree_size else "—"
        return (tree.key.removeprefix("stripe-internal/") if tree.key else "—", merge,
                date, size, pr.get("title") or "—", location)
    chat, pr = entry.chat, (entry.pr or {}).get("pr") or {}
    author = pr.get("author")
    author_label = f"@{author}" if author else "—"
    state = chat.state
    if state in ICONS:
        state = f"{ICONS[state]} {state}"
    if chat and chat.archived:
        row = chat.data
        state = ("Cleanup blocked" if row.get("cleanup_error") else
                 "Collected" if row.get("collected_at") else "Kept" if chat.merged_archive else state)
    label = next(iter(entry.prs), "").removeprefix("stripe-internal/") or "—"
    if len(entry.prs) > 1:
        label = f"+{len(entry.prs) - 1} " + label
    if label != "—" and (badge := pr_badge(pr, fresh=not (entry.pr or {}).get("scan_error"))):
        label = f"{badge[0]} {label}"
    title = entry.title
    if chat and chat.data.get("brief_head") and (chat.data.get("brief_pr", chat.data.get("pr_key")) != entry.key
            or pr.get("head") and chat.data["brief_head"] != pr["head"]):
        title = "[brief stale] " + title
    if entry.pinned_at:
        title = "* " + title
    if view == "assigned":
        date = entry.assigned
        return state, author_label, elapsed(date, now) if date else "—", label, title
    at = parse_date(chat.at) if chat and chat.at else None
    age = elapsed(at, now) if at else "—"
    kind = TYPES[chat.kind]
    if view == "archived":
        return state, kind, author_label, label, age, title
    if view == "sessions" and kind == "Review" and author:
        kind = f"Review ({author})"
    return state, kind, label, age, title


def table_line(values, sizes, width, *, directory=False, removal_state=""):
    result = []
    for value, size in zip(values[:-1], sizes):
        value = fit(printable(value), size)
        result.append(value + " " * (size - text_width(value)))
    prefix = GAP.join(result) + GAP
    if removal_state:
        prefix += f"[{removal_state.title()}] "
    value, available = printable(values[-1]), width - text_width(prefix)
    if directory and text_width(value) > available:
        basename = value.rsplit("/", 1)[-1]
        tail_width = available - len(".../")
        leading = tail_width - text_width(basename)
        if leading >= 0:
            return prefix + fit(value, leading, "") + ".../" + basename
        if tail_width > len("..."):
            return prefix + ".../" + fit(basename, tail_width, "...")
    return prefix + fit(value, available, "...")


def table_sizes(columns, width, *, directory=False):
    sizes = [max(map(text_width, values)) for values in zip(*(row[:-1] for row in columns))]
    available = max(0, width - len(sizes) * len(GAP) - (20 if directory else 10))
    if directory:
        # Share the remaining space between the title and path.
        remaining = max(0, width - len(sizes) * len(GAP) - sum(sizes[:-1]))
        sizes[-1] = min(sizes[-1], remaining // 2)
    while sum(sizes) > available:
        largest = max(range(len(sizes)), key=sizes.__getitem__)
        sizes[largest] -= 1
    return sizes


def task_details(row, *, title=None):
    fields = (("Session", row["key"]), ("Status", row["status"]), ("Workspace", row.get("cwd")),
              ("Branch", row.get("branch")), ("Devbox", row.get("box_name")), ("Codex thread", row.get("thread")),
              ("Orbit", row.get("url") if row.get("orbit_id") else None), ("Orbit status", row.get("orbit_detail")),
              ("Approvals", "Auto review" if not is_remote(row) else None),
              ("Created", local_date(parse_date(row["created_at"]))))
    blocks = [Block(title or row["title"], "title")]
    blocks.extend(Block(f"{label}: {value}", "field") for label, value in fields if value)
    blocks.extend(Block(("Primary PR: " if i == 0 else "PR: ") + pr_url(key), "field")
                  for i, key in enumerate(linked_prs(row)))
    for name in ("error", "cleanup_error"):
        if row.get(name):
            blocks.append(Block(row[name], "warning"))
    return blocks


def worktree_process_details(path, tmux):
    try:
        path = path.resolve()
        processes = [process for process in active_processes() if process.cwd.is_relative_to(path)]
    except (Error, OSError) as exc:
        return [Block(f"Couldn't check which processes use this worktree: {exc}", "warning")]
    if not processes:
        return [Block("No processes are using this worktree now. Press F twice to retry.", "field")]
    panes = {}
    with suppress(Error):
        panes = tmux.panes_for_pids({process.pid for process in processes})
    blocks = [Block("Processes using this worktree now", "section"),
              Block("F twice can exit an idle, detached Agent Manager Codex pane. "
                    "Move any other processes out of this checkout before retrying.", "meta")]
    for process in sorted(processes, key=lambda item: (item.pid not in panes, item.pid)):
        detail = f"{process.command} (PID {process.pid})"
        if pane := panes.get(process.pid):
            detail += f" · tmux pane {pane[0]} in {pane[1]}"
        if process.cwd != path:
            detail += f" · cwd: {process.cwd.relative_to(path)}"
        blocks.append(Block(detail))
    return blocks


def worktree_details(entry, tmux):
    tree = entry.worktree
    pr = tree.pr or {}
    info = entry.worktree_stat
    dates = []
    if info:
        if (created := getattr(info, "st_birthtime", None)) is not None:
            dates.append(Block(f"Directory created: {local_date(parse_date(created))}", "field"))
        dates.append(Block(f"Directory modified: {local_date(parse_date(info.st_mtime))}", "field"))
    measured = entry.worktree_size
    size = (f"{disk_size(measured['bytes'])} (measured {local_date(parse_date(measured['at']))})"
            if measured else "— (press S in Worktrees to measure)")
    removal = []
    if job := entry.worktree_removal:
        removal.append(Block(f"Removal: {job['state'].title()} · requested {local_date(parse_date(job['queued_at']))}", "field"))
        if job["error"]:
            removal.append(Block(f"Last attempt: {job['error']}", "warning"))
    if any(WORKTREE_IN_USE in text for text in (tree.note or "", (job or {}).get("error") or "")):
        removal.extend(worktree_process_details(tree.path, tmux))
    return [Block(tree.title, "title"), Block(f"Directory: {tree.path}", "field"),
            *removal,
            *dates, Block(f"Disk usage: {size}", "field"),
            Block(f"Checkout: {'Primary' if tree.primary else tree.branch or 'Detached'} at {tree.head[:12]}", "field"),
            Block(f"PR: {pr_url(tree.key) if tree.key else 'No association found'}", "field"),
            *([Block(f"PR title: {pr['title']}", "field")] if pr.get("title") else []),
            Block(f"Merge status: {pr.get('state', 'unknown').title()}", "field"),
            Block(f"PR updated: {local_date(parse_date(pr.get('updated_at')))}", "field"),
            Block(f"Merged at: {local_date(parse_date(pr.get('merged_at')))}", "field"),
            *([Block(tree.note, "warning")] if tree.note else [])]


def worktree_change_blocks(lines):
    tracked, untracked, ignored = [], [], []
    for raw in lines[:1000]:
        line = raw.decode(errors="replace").rstrip("\r\n")
        if line.startswith("?? "):
            untracked.append(line[3:])
        elif line.startswith("!! "):
            ignored.append(line[3:])
        else:
            tracked.append(line)
    blocks = []
    if not tracked and not untracked:
        blocks.append(Block("No staged, unstaged, or untracked changes."))
    if tracked:
        blocks.extend((Block("Tracked changes", "section"),
                       Block("Left: staged. Right: unstaged. M modified · A added · D deleted · R renamed · U conflict.", "meta"),
                       Block("\n".join(tracked), "code")))
    for title, paths in (("Untracked files", untracked), ("Ignored files and directories", ignored)):
        if paths:
            blocks.extend((Block(title, "section"), Block("\n".join(paths), "code")))
    if len(lines) > 1000:
        blocks.append(Block("Showing the first 1,000 Git status entries.", "meta"))
    return blocks


def show_worktree_changes(win, entry):
    tree = entry.worktree
    blocks = [Block("Worktree changes", "title"), Block(f"Directory: {tree.path}", "field"),
              Block("Force removal deletes all files in this directory, including ignored files.", "meta")]
    if tree.note:
        blocks.append(Block(f"Scanner note: {tree.note}", "warning"))
    keys = dict(up=UP, down=DOWN, back=(*ENTER, ord("q"), 27))
    try:
        if (entry.worktree_stat is None or directory_identity(tree.path.lstat()) != directory_identity(entry.worktree_stat)
                or not (tree.path / ".git").exists()):
            raise Error("The selected checkout changed or was removed. Rescan first.")
        args = git_args(tree.path, "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=all",
                        "--ignored=matching", "--ignore-submodules=none")
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                  start_new_session=True) as proc:
                deadline = time.monotonic() + 30

                def stop_status():
                    if proc.poll() is None:
                        with suppress(ProcessLookupError):
                            os.killpg(proc.pid, signal.SIGKILL)

                def load():
                    result = proc.poll()
                    if result is None and time.monotonic() < deadline:
                        return None
                    if result is None:
                        stop_status()
                        return blocks + [Block("Git status timed out. It could not check for changes.", "warning")]
                    errors.seek(0)
                    detail = errors.read(4096).decode(errors="replace").strip()
                    if result:
                        return blocks + [Block(detail or f"Git status exited with code {result}.", "warning")]
                    output.seek(0)
                    warnings = [Block(detail, "warning")] if detail else []
                    return blocks + warnings + worktree_change_blocks(list(islice(output, 1001)))

                try:
                    preview(win, blocks + [Block("Reading Git status…", "field")], **keys, update=load)
                finally:
                    stop_status()
    except (Error, OSError) as exc:
        preview(win, blocks + [Block(str(exc), "warning")], **keys)


def press(win):
    try:
        value = win.get_wch()
    except curses.error:
        return None, None
    return (ord(value) if isinstance(value, str) else value), value


def paste(win, limit):
    """Read a bracketed paste after Escape, preserving newline characters."""
    win.timeout(60)
    try:
        read = []
        for value in "[200~":
            _, raw = press(win)
            if raw is not None:
                read.append(raw)
            if raw != value:
                # Escape can be followed immediately by another inbox key.
                for char in reversed(read):
                    (curses.unget_wch if isinstance(char, str) else curses.ungetch)(char)
                return None
        result = []
        ending = "\x1b[201~"
        tail = ""
        win.timeout(1000)
        while True:
            _, raw = press(win)
            if raw is None:
                return "".join(result)
            if not isinstance(raw, str):
                continue
            tail = (tail + raw)[-len(ending):]
            if len(result) < limit + len(ending):
                result.append(raw)
            if tail == ending:
                if len(result) < limit + len(ending):
                    del result[-len(ending):]
                return "".join(char for char in result[:limit] if char.isprintable() or char in "\n\t")
    finally:
        win.timeout(400)


def compose(win, label, *, submit="launch"):
    """Edit a prompt in place; return to the current screen as soon as it is submitted."""
    sys.stdout.write("\x1b[?2004h")
    sys.stdout.flush()
    try:
        return edit_prompt(win, label, submit)
    finally:
        sys.stdout.write("\x1b[?2004l")
        sys.stdout.flush()
        try:
            curses.curs_set(0)
        except curses.error:
            pass


def edit_in_editor(win, filename, *, initial=""):
    editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vim") or ["vim"]
    with tempfile.TemporaryDirectory(prefix="agent-manager-edit-") as directory:
        draft = Path(directory) / filename
        draft.touch(mode=0o600)
        if initial:
            draft.write_text(initial, encoding="utf-8")
        with terminal(win):
            result = subprocess.run([*editor, str(draft)])
        if result.returncode == 0:
            text = draft.read_text(encoding="utf-8")
            return text if text.strip() else None
    return None


def edit_prompt(win, label, submit):
    value, cursor = "", 0
    while True:
        height, width = win.getmaxyx()
        prefix = fit(label, max(1, width // 2)) + " › "
        space = max(1, width - text_width(prefix) - 2)
        start = cursor
        while start > 0 and text_width(value[start - 1:cursor]) < space:
            start -= 1
        line(win, height - 2, prefix + fit(value[start:], space, ""), curses.A_REVERSE)
        line(win, height - 1, f"Enter {submit} · Esc cancel · Ctrl+U clear")
        try:
            win.move(height - 2, min(width - 1, text_width(prefix + value[start:cursor])))
            curses.curs_set(1)
        except curses.error:
            pass
        win.refresh()
        key, raw = press(win)
        if key in ENTER:
            return value.strip()
        if key == 27:
            insertion = paste(win, 64000 - len(value))
            if insertion is None:
                return None
            value = value[:cursor] + insertion + value[cursor:]
            cursor += len(insertion)
            continue
        if key in BACKSPACE and cursor:
            value, cursor = value[:cursor - 1] + value[cursor:], cursor - 1
        elif key == curses.KEY_DC:
            value = value[:cursor] + value[cursor + 1:]
        elif key == curses.KEY_LEFT:
            cursor = max(0, cursor - 1)
        elif key == curses.KEY_RIGHT:
            cursor = min(len(value), cursor + 1)
        elif key in (curses.KEY_HOME, 1):
            cursor = 0
        elif key in (curses.KEY_END, 5):
            cursor = len(value)
        elif key == 21:
            value, cursor = "", 0
        elif isinstance(raw, str) and raw.isprintable() and len(value) < 64000:
            value, cursor = value[:cursor] + raw + value[cursor:], cursor + 1


def open_url(url):
    subprocess.run(["/usr/bin/open", url], check=True)


def pick_pr(win, entry, *, remove=False):
    """Choose a link without changing the session's primary PR."""
    keys = list(entry.prs)
    index = 0
    action = "Unlink" if remove else "View"
    while keys:
        height, _ = win.getmaxyx()
        room = max(1, height - 4)
        start = max(0, index - room + 1)
        win.erase()
        line(win, 0, f"{action} PR · {entry.title}", curses.A_BOLD)
        line(win, 1, f"{index + 1}/{len(keys)} · P cycles the primary PR in the inbox")
        for i in range(start, min(len(keys), start + room)):
            key = keys[i]
            info = entry.prs[key] or {}
            pr = info.get("pr") or {}
            label = key.removeprefix("stripe-internal/")
            suffix = "  [primary]" if i == 0 else ""
            title = info.get("title") or pr.get("title") or ""
            line(win, 2 + i - start, f"{label}{suffix}  {title}", curses.A_REVERSE if i == index else 0)
        if remove:
            line(win, height - 2, "Only removes the link from this session.")
        line(win, height - 1, f"↑/↓ or j/k select · Enter {action.lower()} · Esc cancel", curses.A_REVERSE)
        win.refresh()
        key, _ = press(win)
        if key in (27, ord("q")):
            return None
        if key in ENTER:
            return keys[index]
        if key in UP:
            index = max(0, index - 1)
        elif key in DOWN:
            index = min(len(keys) - 1, index + 1)


def open_chat(win, chat, tasks, inbox, engine, standalone):
    """Open a chat, or return False while preparation is pending."""
    key, row = chat.key, chat.data
    if chat.legacy:
        with terminal(win):
            (standalone if "cwd" in row else engine).attach(key)
    elif row["kind"] == "minion":
        if url := row.get("url"):
            open_url(url)
        else:
            if row["phase"] == "error":
                tasks.retry(key)
            return False
    elif is_remote(row):
        if row["phase"] == "error":
            tasks.retry(key)
            return False
        if row["status"] in ("Saved", "Suspended", "Offline", "Error"):
            tasks.patch(key, wake=True, status="Preparing")
            return False
        if row["status"] not in ("Ready", "Waiting", "Working"):
            return False
        with terminal(win):
            inbox.mint.attach(row["box"], key)
    else:
        pane = row.get("pane_key") or key
        if row["phase"] != "live" or not engine.tmux.has(pane):
            tasks.request_open(key)
            return False
        with terminal(win):
            engine.tmux.attach(pane)
    return True


def save_archive(store, tasks, chat, *, archived, merged):
    if not chat.merged_archive:
        if chat.legacy:
            (store.close_session if archived else store.unclose_session)(chat.key)
        else:
            tasks.archive(chat.key, archived)
    if not archived and merged:
        store.set("keep-merged:" + chat.key, True)


HELP = [
    Block("Inbox keys", "title"), Block("↑/↓ or j/k select · gg top · G bottom · Tab/←/→/h/l change tab"),
    Block("g then tab key: " + TAB_JUMP_HINT + " · g Esc cancel"),
    Block("Enter or o open the session · v or Space view a PR or choose among linked PRs"),
    Block("p add PR · - unlink PR · P cycle primary PR for tmux prefix+g"),
    Block("e edit authored PR · d details · +N in the PR column counts additional links"),
    Block("n New Codex session · a Edit Android prompt · m Edit Mint Minion prompt"),
    Block("In Vim: :wq save · :cq cancel   |   In the inbox: / start a new filter · Esc clear filter · r rescan"),
    Block("s paste a PR link and assign it to yourself"),
    Block("* pin or unpin the selected session · Most recently pinned first"),
    Block("PR: " + " · ".join(f"{icon} {name}" for icon, name in PR_BADGES.values())),
    Block("t rename session · x/c archive · u restore from Archived · ! waiting bell · i backend status · q quit"),
    Block("In Archived: C preview worktree cleanup and estimated space"),
    Block("In Worktrees: D local changes · F queue removal · u clear a queued or blocked request"),
    Block("r rescan · S refresh sizes · C preview merged PR cleanup"),
    Block("From Codex: tmux prefix then d returns to an inbox started outside tmux."),
    Block("If you started the inbox inside tmux, use prefix then L to switch back."),
]


def ui(store, workspace, tmux, engine, standalone, *, tasks, inbox, scanner_error="", initial=None):
    android_worktrees = AndroidWorktrees(inbox)
    archive_jobs = {}
    relink_job = None

    def archive_error(at, future):
        try:
            future.result()
        except (Error, OSError, ValueError, sqlite3.Error) as exc:
            action = "archive" if at is not None else "restore"
            return f"Could not {action} session: {exc}"

    def relink_notice(action, target, future):
        try:
            warning = future.result()
            text = {"add": "Linked", "remove": "Unlinked", "primary": "Primary PR"}[action]
            return True, f"{text} {target}" + (f" · {warning}" if warning else "")
        except (Error, KeyError, OSError, ValueError, sqlite3.Error) as exc:
            return False, f"Could not update PR links: {exc}"

    def loop(win):
        nonlocal relink_job
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        curses.set_escdelay(50)
        win.keypad(True)
        win.timeout(400)
        view, selected, selected_id, notice = 0, 0, None, ""
        query, saved_query = "", None
        sound = store.setting("attention:bell", False)
        prior_waiting = None
        pending = None
        jump_pending = False
        cleanup_job, cleanup_report = None, None
        activity, activity_job, next_activity_check = None, None, 0
        initial_target = initial
        refresh_entries = True
        next_disk_check, free_space = 0, "Free: —"

        def observe(threads):
            nonlocal activity, activity_job, next_activity_check
            # Render with the last sample while the worker reads tmux and Codex history.
            if activity_job and activity_job.done():
                activity = activity_job.result()
                activity_job = None
            tick = time.monotonic()
            if activity_job is None and tick >= next_activity_check:
                activity_job = activity_worker.submit(read_activity, tmux, threads)
                next_activity_check = tick + ACTIVITY_REFRESH_INTERVAL
            return activity

        while True:
            if relink_job and relink_job[-1].done():
                session, source_view, action, target, future = relink_job
                relink_job = None
                linked, notice = relink_notice(action, target, future)
                if (linked and action == "add" and view == source_view and VIEWS[view][0] == "archived"
                        and selected_id in (session, None) and saved_query is None and not jump_pending):
                    view, selected_id, query = 0, session, ""
                refresh_entries = True
            mode = VIEWS[view][0]
            for session, (at, future) in list(archive_jobs.items()):
                if not future.done():
                    continue
                del archive_jobs[session]
                refresh_entries = True
                if error := archive_error(at, future):
                    notice = error
            if cleanup_job and cleanup_job[1].done():
                stage, future = cleanup_job
                cleanup_job = None
                refresh_entries = True
                try:
                    cleanup_report = (stage, future.result())
                except (Error, OSError, ValueError) as exc:
                    notice = f"Worktree cleanup: {exc}"
            if cleanup_report and saved_query is None and not jump_pending:
                stage, worktrees = cleanup_report
                merged = stage.startswith("merged-")
                if mode == ("worktrees" if merged else "archived"):
                    cleanup_report = None
                    can_collect = stage.endswith("estimate") and any(tree.size is not None for tree in worktrees)
                    selected_key = preview(win, cleanup_blocks(worktrees, result=stage.endswith("collect"), merged=merged),
                                           up=UP, down=DOWN, back=(*ENTER, ord("q"), 27, CLEANUP_KEY),
                                           actions="C collect · Esc/Enter back" if can_collect else "Esc/Enter back")
                    if selected_key == CLEANUP_KEY and can_collect:
                        future = (cleanup_worker.submit(android_worktrees.apply, worktrees) if merged else
                                  cleanup_worker.submit(cleanup.collect, inbox, worktrees))
                        cleanup_job = ("merged-collect" if merged else "collect", future)
                    continue
            if refresh_entries:
                if mode == "worktrees":
                    inventory = store.setting(WORKTREE_SNAPSHOT, {})
                    measurements = store.setting(WORKTREE_SIZES, {})
                    entries = worktree_entries(inventory, measurements.get("rows", {}), android_worktrees.removals())
                else:
                    # Show queued archive changes immediately; the next refresh
                    # reads the committed state or rolls back a failed save.
                    changes = {key: at for key, (at, _) in archive_jobs.items()}
                    entries = build_entries(store, tasks, tmux, workspace, mode, observe=observe,
                                            archive_changes=changes)
                quick = f"Quick: {store.setting('quick:ready', 0)}/{QUICK_CAPACITY} ready"
                android_error = store.setting("android:error")
                android_state = ("ready" if store.setting("android:ready") else
                                 "blocked" if android_error else "warming")
                if mode == "sessions":
                    status = f"Recent chat · Mine: {poll(store, 'mine')} · Reviews: {poll(store, 'assigned')}"
                elif mode == "quick":
                    status = "Recent chat · Quick sessions"
                elif mode == "assigned":
                    status = f"Newest assignments · {poll(store, 'assigned')}"
                elif mode == "mine":
                    status = f"Recent chat · {poll(store, 'mine')}"
                elif mode == "worktrees":
                    status = (f"Android worktrees · Scanned {local_date(parse_date(inventory['at']), 'short')}"
                              if inventory.get('at') else
                              "Waiting for the first Android worktree scan")
                    if inventory.get("pruning"):
                        status += " · Checking merged worktrees for cleanup"
                    elif "removed" in inventory:
                        status += f" · Pruned {inventory['removed']}"
                    if inventory.get("error"):
                        status = "Worktree scan failed · " + inventory["error"]
                    if measurements.get("progress"):
                        done, count = measurements["progress"]
                        status += f" · Measuring sizes {done}/{count}" if count else " · Finding worktrees to measure"
                    elif store.setting(SIZE_REFRESH):
                        status += " · Size refresh queued"
                    elif measurements.get("error"):
                        status += " · " + measurements["error"]
                    elif measurements.get("failed"):
                        status += f" · {measurements['failed']} sizes unavailable"
                else:
                    status = "Merged chats are kept · Android PR checkouts are managed in Worktrees"
            refresh_entries = True
            if initial_target:
                entry = next((item for item in entries if item.identity == initial_target), None)
                if entry is None:
                    entry = next((item for item in entries if initial_target in item.prs), None)
                if entry:
                    selected_id = pending = entry.identity
                elif is_mint_pr(initial_target):
                    notice = MINT_EDIT_HINT
                elif (pr := store.one(initial_target)) and pr["mine"] and not scanner_error:
                    selected_id = pending = tasks.create("edit", title=pr["title"], pr=initial_target)
                    initial_target = None
                    continue
                else:
                    notice = "This session is not active. Check Archived."
                initial_target = None
            total = len(entries)
            waiting = {item.identity for item in entries if item.waiting and not item.chat.attached}
            if mode in ("sessions", "quick") and (activity is not None or activity_job is None):
                if sound and prior_waiting is not None and waiting - prior_waiting:
                    curses.beep()
                prior_waiting = waiting
            rows = [entry for entry in entries if match_entry(entry, query)]
            retained = next((i for i, row in enumerate(rows) if row.identity == selected_id), None)
            selected = retained if retained is not None else min(selected, max(0, len(rows) - 1))
            row = rows[selected] if rows else None
            selected_id = row.identity if row else None
            chat = row.chat if row else None
            pr_action = "add PR" if row and row.prs else "attach PR"
            if pending:
                target = chat if selected_id == pending else None
                ready = target and (target.data.get("url") if target.kind == "minion" else
                                    target.state in ("Ready", "Waiting", "Working", "Saved"))
                if not target:
                    pending = None
                elif ready:
                    try:
                        if open_chat(win, target, tasks, inbox, engine, standalone):
                            pending = None
                    except (Error, OSError, ValueError, subprocess.CalledProcessError) as exc:
                        notice = str(exc)
                        pending = None
                    if pending is None:
                        continue
                elif target.state in ("Error", "Unconfirmed", "Stopped"):
                    notice = target.data.get("error") or (
                        "The Codex pane exited. Press Enter to try reopening it." if target.state == "Stopped" else target.state)
                    pending = None
            height, width = win.getmaxyx()
            room = max(1, height - 6)
            now = datetime.now(timezone.utc)
            tick = time.monotonic()
            if tick >= next_disk_check:
                try:
                    free_space = f"Free: {disk_size(shutil.disk_usage(store.home).free)}"
                except OSError:
                    free_space = "Free: —"
                next_disk_check = tick + DISK_REFRESH_INTERVAL
            offset = max(0, selected - room + 1)
            win.erase()
            labels = [f"[{label}]" if mode == name else label for name, label, _ in VIEWS]
            tabs = "  ".join(labels)
            indicators = f"{quick} · Android: {android_state} · {free_space}"
            if text_width(tabs) + text_width(indicators) + 3 > width:
                tabs = " ".join(labels)
            if text_width(tabs) + text_width(indicators) + 3 > width:
                indicators = f"{quick.removesuffix(' ready')} · {free_space}"
            if text_width(tabs) + text_width(indicators) + 3 > width:
                indicators = free_space
            if text_width(tabs) + text_width(indicators) + 3 > width:
                tabs = f"←  [{VIEWS[view][1]}]  →"
            tabs = fit(tabs, width - text_width(indicators) - 3)
            gap = max(0, width - text_width(tabs) - text_width(indicators) - 1)
            line(win, 0, tabs + " " * gap + indicators, curses.A_BOLD)
            line(win, 1, ("Scanner unavailable · i for status" if scanner_error else status))
            if mode == "assigned":
                header = ("STATE", "AUTHOR", "ASSIGNED", "PR", "TITLE")
            elif mode == "archived":
                header = ("STATE", "TYPE", "AUTHOR", "PR", "CHAT", "TITLE")
            elif mode == "worktrees":
                header = ("PR", "MERGE", "UPDATED", "SIZE", "PR TITLE", "WORKTREE DIRECTORY")
            else:
                header = ("STATE", "TYPE", "PR", "CHAT", "TITLE")
            columns = [header, *(table_values(item, mode, now) for item in rows)]
            sizes = table_sizes(columns, width - 1, directory=mode == "worktrees")
            line(win, 2, table_line(header, sizes, width - 1), curses.A_BOLD)
            for i, entry in enumerate(rows[offset:offset + room]):
                style = curses.A_REVERSE if i + offset == selected else 0
                state = entry.worktree_removal["state"] if entry.worktree_removal else ""
                line(win, 3 + i, table_line(columns[1 + offset + i], sizes, width - 1,
                                            directory=mode == "worktrees", removal_state=state), style)
            if not rows:
                empty = "quick sessions" if mode == "quick" else VIEWS[view][1].lower()
                line(win, 3, "No matches" if query else f"No {empty} yet")
            filtered = len(rows)
            cleanup_status = ""
            if cleanup_job and mode in ("archived", "worktrees"):
                cleanup_status = ("Checking worktrees and estimating space…" if cleanup_job[0].endswith("estimate") else
                                  "Collecting worktrees…")
            feedback = (f"/{query} · {filtered}/{total}" if saved_query is not None else
                        notice or ("Checking PR link…" if relink_job else "") or
                        ("Saving archive changes…" if archive_jobs else "") or cleanup_status or
                        (chat.data.get("error") if chat else "") or
                        ((row.worktree_removal or {}).get("error") if row else "") or
                        (row.worktree.note if row and row.worktree else "") or
                        (f"/{query} · {filtered}/{total}" if query else ""))
            line(win, height - 3, feedback)
            if jump_pending:
                line(win, height - 2, "g → " + TAB_JUMP_HINT, curses.A_REVERSE)
                line(win, height - 1, "gg top · Esc cancel")
            elif saved_query is not None:
                enter_hint = "Enter apply filter" if mode == "worktrees" else "Enter open"
                line(win, height - 2, f"Type to filter · ↑/↓ select · {enter_hint} · / clear · Esc cancel", curses.A_REVERSE)
            else:
                pin_action = "* unpin" if chat and chat.pinned_at else "* pin"
                if mode == "worktrees":
                    actions = "D changes · F queue removal · u clear request · S sizes · C cleanup"
                elif mode == "archived":
                    actions = f"u restore · {pin_action} · p {pr_action} · t rename · C worktree cleanup"
                else:
                    actions = f"Enter open · {pin_action} · t rename · n new · a Android · m Mint · x/c archive"
                hints = actions + " · / filter · ? keys"
                if text_width(hints) >= width:
                    hints = actions.replace(" · ", "  ") + "  /  ? keys"
                line(win, height - 2, hints, curses.A_REVERSE)
                shortcuts = (f"o session · v PR · p {pr_action} · - unlink · P primary · d details · Tab tabs"
                             if mode != "worktrees" else "Tab tabs · g jump · v PR · d details · r rescan · i status")
                line(win, height - 1, shortcuts)
            win.refresh()
            key, raw = press(win)
            if key is None:
                continue
            if saved_query is not None:
                if key in ENTER:
                    query, saved_query = query.strip(), None
                    if mode == "worktrees":
                        notice = ""
                        continue
                elif key not in (curses.KEY_UP, curses.KEY_DOWN):
                    if key == 27:
                        query, saved_query = saved_query, None
                    elif key in BACKSPACE:
                        query = query[:-1]
                    elif key in (ord("/"), 21):
                        query = ""
                    elif isinstance(raw, str) and raw.isprintable():
                        query = (query + raw)[:256]
                    selected, selected_id = 0, None
                    continue
            notice = ""
            target_view = None
            if jump_pending:
                jump_pending = False
                target_view = TAB_JUMPS.get(key)
                if target_view is None and key != JUMP_TOP:
                    continue  # Esc and unrecognized suffixes cancel only the prefix.
            elif key == JUMP_TOP:
                pending = None
                jump_pending = True
                refresh_entries = False
                continue
            if key in (*NAVIGATE, *NEXT_VIEW, *PREV_VIEW, *ARCHIVE_KEYS, LINK_PR_KEY, 27) or key in map(ord, "/namst*P-"):
                pending = None
            try:
                if target_view is not None or key in (*NEXT_VIEW, *PREV_VIEW):
                    view = (target_view if target_view is not None else
                            (view + (1 if key in NEXT_VIEW else -1)) % len(VIEWS))
                    selected, selected_id = 0, None
                    prior_waiting = None
                elif key == 27 and query:
                    query, selected, selected_id = "", 0, None
                elif key == ord("q"):
                    return
                elif key == ord("/"):
                    saved_query, query = query, ""
                    selected, selected_id = 0, None
                elif key == ord("!"):
                    sound = not sound
                    store.set("attention:bell", sound)
                    notice = f"Waiting bell {'on' if sound else 'off'}"
                elif key in NAVIGATE:
                    last = max(0, len(rows) - 1)
                    if key == JUMP_TOP:
                        selected = 0
                    elif key == JUMP_BOTTOM:
                        selected = last
                    else:
                        selected = min(last, max(0, selected + (-1 if key in UP else 1)))
                    selected_id = rows[selected].identity if rows else None
                    # Cursor moves redraw the snapshot. Idle polling and other
                    # actions still refresh Codex history and tmux state.
                    refresh_entries = False
                elif key == ord("r"):
                    if mode == "worktrees":
                        store.set(WORKTREE_REFRESH, True)
                        notice = "Android worktree scan queued"
                    else:
                        for name in ("mine", "assigned"):
                            store.set("scan:" + name, True)
                        store.set("inbox:refresh", True)
                        notice = "Both PR scans queued"
                elif key == ord("S") and mode == "worktrees":
                    if scanner_error:
                        raise Error(scanner_error)
                    if not measurements.get("progress"):
                        store.set(SIZE_REFRESH, True)
                elif key == CLEANUP_KEY and mode in ("archived", "worktrees"):
                    if cleanup_job is None:
                        cleanup_job = (("merged-estimate", cleanup_worker.submit(android_worktrees.preview))
                                       if mode == "worktrees" else ("estimate", cleanup_worker.submit(cleanup.estimate, inbox)))
                    else:
                        notice = f"{cleanup_status} Wait for it to finish."
                elif key == FORCE_KEY:
                    if mode != "worktrees":
                        notice = "Press gw and select a worktree to queue removal."
                    elif not row:
                        notice = "No worktree selected."
                    elif row.worktree_removal and row.worktree_removal["state"] != "blocked":
                        notice = "Removal is already queued for this worktree."
                    elif row.worktree.primary:
                        notice = "The primary checkout cannot be removed."
                    elif row.worktree_stat is None:
                        notice = "The checkout directory is missing. Press u to clear the request."
                    else:
                        tree = row.worktree
                        blocks = [Block("Queue force removal?", "title"), Block(f"Directory: {tree.path}", "field"),
                                  Block("This unregisters the worktree and deletes the entire directory, including local changes and ignored files.",
                                        "warning"),
                                  Block("If an idle, detached Agent Manager Codex is using the worktree, it will be asked to exit. "
                                        "This can clear an unsent draft.", "warning"),
                                  Block(f"Checkout: {tree.branch or 'Detached'} at {tree.head[:12]}", "field"),
                                  Block("Git keeps the local branch. A detached commit gets a recovery branch.")]
                        while (choice := preview(win, blocks, up=UP, down=DOWN,
                                                 back=(*ENTER, ord("q"), 27, FORCE_KEY, CHANGES_KEY),
                                                 actions="F queue removal · D local changes · Esc/Enter cancel")) == CHANGES_KEY:
                            show_worktree_changes(win, row)
                        if choice == FORCE_KEY:
                            if not android_worktrees.enqueue_removal(tree, row.worktree_stat, quit_codex=True):
                                notice = "Removal is already queued for this worktree."
                        else:
                            notice = "Force removal canceled."
                elif key == ord("u") and mode == "worktrees":
                    if row and android_worktrees.cancel_removal(row.key):
                        notice = "Removal request cleared."
                    else:
                        notice = "No queued or blocked removal to clear."
                elif key == ord("s"):
                    if link := compose(win, "PR link", submit="assign to me"):
                        target = GitHub().assign_self(link)
                        store.set("scan:assigned", True)
                        notice = f"Assigned {target} to you · Reviews refresh queued"
                elif key in (LINK_PR_KEY, ord("-"), ord("P")):
                    if relink_job:
                        notice = "A PR link change is already in progress."
                    elif not chat:
                        notice = "Select a session to manage PR links."
                    elif chat.key in archive_jobs:
                        notice = "Wait for this session's archive change to finish."
                    else:
                        links = list(row.prs)
                        if key == LINK_PR_KEY:
                            link = compose(win, "PR link", submit=pr_action)
                            if not link:
                                continue
                            action, target = "add", pr_key(link.strip())
                        elif key == ord("-"):
                            if not links:
                                raise Error("This session has no linked PRs.")
                            action, target = "remove", pick_pr(win, row, remove=True)
                            if not target:
                                continue
                        else:
                            if len(links) < 2:
                                raise Error("Link another PR with p to cycle the primary.")
                            action, target = "primary", links[1]
                        future = relink_worker.submit(inbox.change_links, chat.data, links, action, target,
                                                      legacy=chat.legacy)
                        relink_job = (chat.key, view, action, target, future)
                elif key == ord("*"):
                    if chat:
                        store.set_session_pinned(chat.key, not chat.pinned_at)
                    else:
                        notice = "Select a session to pin."
                elif key == ord("t"):
                    if not chat:
                        notice = "Select a session to rename."
                    elif draft := edit_in_editor(win, "session-title.txt", initial=chat.title + "\n"):
                        if draft.rstrip("\n") != chat.title and (title := title_for(draft)) != chat.title:
                            store.set_session_title(chat.key, title)
                            notice = "Session renamed."
                elif key == ord("n"):
                    target = inbox.new_quick()
                    if mode != "quick":
                        view = 0
                    selected_id, query = target, ""
                    with terminal(win):
                        tmux.attach(target)
                elif raw in LAUNCH:
                    kind, label = LAUNCH[raw]
                    if prompt := edit_in_editor(win, f"{kind}-prompt.md"):
                        target = inbox.new_android(prompt) if kind == "android" else tasks.create(kind, prompt=prompt)
                        view, selected_id, query = 0, target, ""
                        notice = f"{label} queued"
                    else:
                        notice = f"{label} launch canceled"
                elif key in (ord("?"), ord("i")):
                    blocks = HELP if key == ord("?") else [
                        Block("Backend status", "title"), Block(f"Authored PRs: {poll(store, 'mine')}", "field"),
                        Block(f"Reviews: {poll(store, 'assigned')}", "field"),
                        Block(f"Quick Codex pool: {quick}", "field"),
                        Block(f"Warm Android worktree: {android_state}", "field"),
                        *(Block(error, "warning") for error in (scanner_error,
                          store.setting("quick:error"), store.setting("android:error"), store.setting("mint:error")) if error),
                    ]
                    preview(win, blocks, up=UP, down=DOWN, back=(*ENTER, ord("q"), 27))
                elif row and row.worktree:
                    tree = row.worktree
                    if key == ord("v") and tree.key:
                        open_url(pr_url(tree.key))
                    elif key == ord("d"):
                        preview(win, worktree_details(row, tmux), up=UP, down=DOWN, back=(*ENTER, ord("q"), 27))
                    elif key == CHANGES_KEY:
                        show_worktree_changes(win, row)
                elif row and key in (ord("v"), ord(" ")):
                    if not row.prs:
                        notice = "No linked PRs. Press p to attach one."
                    elif target := (pick_pr(win, row) if len(row.prs) > 1 else next(iter(row.prs))):
                        open_url(pr_url(target))
                elif chat and relink_job and chat.key == relink_job[0] and key in (*ARCHIVE_KEYS, *ENTER, ord("u"), ord("o"), ord("e")):
                    notice = "Wait for this session's PR change to finish."
                elif chat and chat.key in archive_jobs and key in (*ARCHIVE_KEYS, *ENTER, ord("u"), ord("o"), ord("e")):
                    notice = "Saving this session's archive change…"
                elif row and key == ord("d"):
                    blocks = detail_blocks(store, workspace, row.pr) if row.pr else []
                    if chat:
                        if not chat.legacy:
                            blocks += task_details(chat.data, title=chat.title)
                        elif not row.pr:
                            blocks += detail_blocks(store, workspace, {**chat.data, "title": chat.title})
                        elif chat.custom_title:
                            blocks.append(Block(f"Session title: {chat.title}", "field"))
                        if chat.key in archive_jobs:
                            blocks.append(Block("Saving this session's archive change…", "field"))
                        elif chat.merged_archive:
                            blocks.append(Block("PR merged. Chat kept. See Worktrees for Android checkout cleanup.", "field"))
                        elif chat.legacy and chat.archived:
                            closure = store.closure(chat.key)
                            blocks.append(Block(cleanup_label(closure, now), "field"))
                            if closure["cleanup_error"]:
                                blocks.append(Block(closure["cleanup_error"], "warning"))
                    preview(win, blocks or [Block(row.title, "title")], up=UP, down=DOWN,
                            back=(*ENTER, ord("q"), 27))
                elif row and mode == "archived":
                    if key == ord("u") and chat:
                        merged = ((row.pr or {}).get("pr") or {}).get("state") == "merged"
                        archive_jobs[chat.key] = (None, archive_worker.submit(
                            save_archive, store, tasks, chat, archived=False, merged=merged))
                        view, selected_id, query = 0, row.identity, ""
                    elif key in ENTER:
                        notice = "Press u to restore this session"
                elif row and chat and key in ARCHIVE_KEYS:
                    archive_jobs[chat.key] = (time.time(), archive_worker.submit(
                        save_archive, store, tasks, chat, archived=True, merged=False))
                elif row and key == ord("e") and row.pr:
                    if not row.mine:
                        raise Error("Editable sessions are for authored PRs")
                    if is_mint_pr(row.key):
                        raise Error(MINT_EDIT_HINT)
                    target = chat.key if chat.writable else tasks.create("edit", title=row.pr["title"], pr=row.key)
                    if target != chat.key:
                        view, selected_id, query = 0, target, ""
                    elif open_chat(win, chat, tasks, inbox, engine, standalone):
                        continue
                    pending = target
                    notice = "Preparing a writable session…"
                elif chat and key in (*ENTER, ord("o")):
                    if not open_chat(win, chat, tasks, inbox, engine, standalone):
                        pending = chat.key
                        notice = chat.data.get("error") or "Preparing session…"
            except (Error, OSError, ValueError, sqlite3.Error, subprocess.CalledProcessError) as exc:
                notice = str(exc)

    with (ThreadPoolExecutor(max_workers=1, thread_name_prefix="worktree-cleanup") as cleanup_worker,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-archive") as archive_worker,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-relink") as relink_worker,
          ThreadPoolExecutor(max_workers=1, thread_name_prefix="session-activity") as activity_worker):
        try:
            curses.wrapper(loop)
        finally:
            inbox.stop.set()
    # Finish queued writes on exit, and report any errors that arrived after curses closed.
    for at, future in archive_jobs.values():
        if error := archive_error(at, future):
            print(f"agent-manager: {error}", file=sys.stderr)
    if relink_job:
        _, notice = relink_notice(*relink_job[-3:])
        print(f"agent-manager: {notice}", file=sys.stderr)
