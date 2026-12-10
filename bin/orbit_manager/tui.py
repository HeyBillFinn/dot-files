"""Terminal inbox for Orbit and remote Codex."""
import curses
from contextlib import contextmanager
from datetime import datetime, timezone
import time
from urllib.parse import quote

from .chat import show_chat
from .orbit import API_URL
from .preview import Block, cells, preview, printable
from .providers import Error, pr_url, run
from .store import CLOSE_GRACE

VIEWS = (("sessions", "Sessions"), ("all", "All PRs"), ("mine", "My PRs"),
         ("assigned", "PRs to review"), ("workspaces", "Workspaces"), ("archived", "Archived"))
SORTS = ("Most recent chat update", "Assigned/updated", "Author")
STATUS = {"Ready": "🟢", "Working": "🔄", "Waiting": "🙋", "Starting": "⏳", "Provisioning": "⏳",
          "Routing": "⏳", "Archived": "💤", "Saved": "💾", "Suspended": "💤", "Queued": "🆕",
          "Error": "🔴", "Unconfirmed": "❓", "Offline": "⚪", "Stale": "⚪"}
UP = (curses.KEY_UP, ord("k"))
DOWN = (curses.KEY_DOWN, ord("j"))
ENTER = (10, 13, curses.KEY_ENTER)
NEXT_VIEW = (ord("\t"), curses.KEY_RIGHT)
PREV_VIEW = (curses.KEY_BTAB, curses.KEY_LEFT)
BACKSPACE = (8, 127, curses.KEY_BACKSPACE)
GAP = "  "
SEP = " · "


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


def column_widths(rows, width):
    if not rows:
        return ()
    natural = [max(map(text_width, values)) for values in zip(*rows)]
    available = max(0, width - 3 * len(GAP))
    title_min = min(available, natural[3], 3)
    sizes = []
    for size in natural[:3]:
        used = min(size, available - title_min)
        sizes.append(used)
        available -= used
    # Leave room for assignment age when it fits beside a readable title.
    if natural[4] and available >= natural[4] + len(SEP) + min(natural[3], 14):
        available -= natural[4] + len(SEP)
    return (*sizes, min(natural[3], available))


def row_text(values, sizes, width):
    parts = []
    for i, (value, size) in enumerate(zip(values, sizes)):
        text = fit(value, size, "..." if i == 3 else "…")
        parts.append(text + " " * (size - text_width(text)))
    row = GAP.join(parts)
    remaining = width - text_width(row)
    for value in values[4:]:
        if value and (size := text_width(SEP + value)) <= remaining:
            row += SEP + value
            remaining -= size
    return row.rstrip()


@contextmanager
def terminal(win):
    curses.def_prog_mode()
    curses.endwin()
    try:
        yield
    finally:
        curses.reset_prog_mode()
        win.clearok(True)


def archived(row):
    return row.get("archive_pending") is True or row.get("archived_at") is not None


def timestamp(value):
    date = parse_date(value)
    return date.timestamp() if date else 0


def chat_date(row):
    return parse_date(row.get("chat_at")) or parse_date(row.get("created"))


def assigned_at(pr):
    return (pr.get("assigned") or {}).get("assigned_at")


def inbox_rows(view, sort, query, expanded, prs, projects, sessions):
    def entry(kind, item, *, child=False):
        pr = prs.get(item.get("pr"), {}) if kind != "pr" else item
        if kind == "pr":
            session = sessions.get(item.get("primary"), {})
        elif kind == "session":
            session = item
        else:
            children = [row for row in sessions.values() if row["project"] == item["key"] and not archived(row)]
            session = max(children, key=recent, default={})
            waiting = next((row for row in children if row["status"] == "Waiting"), None)
            if waiting:
                session = {**session, "status": "Waiting"}
        project = projects.get(session.get("project"), {}) if kind != "workspace" else item
        return dict(kind=kind, item=item, pr=pr, project=project, session=session, child=child)

    def recent(row):
        date = chat_date(row)
        return date.timestamp() if date else 0

    def match(row):
        pr, item, project = row["pr"], row["item"], row["project"]
        keywords = (pr.get("key"), (pr.get("pr") or {}).get("author"), item.get("title"),
                    item.get("repo"), project.get("repo"), project.get("title"), project.get("box"))
        search = " ".join(value for value in keywords if value).casefold()
        return all(word in search for word in query.casefold().split())

    def active(row):
        return not archived(row) and not archived(projects[row["project"]])

    def order(row):
        return (row.get("status") != "Waiting", -recent(row))

    if view in ("sessions", "archived"):
        if view == "sessions":
            rows = [entry("session", row) for row in sorted(sessions.values(), key=order) if active(row)]
        else:
            rows = [entry("workspace", row) for row in projects.values() if archived(row)]
            rows += [entry("session", row) for row in sessions.values()
                     if archived(row) and not row.get("archived_by_workspace")]
            rows.sort(key=lambda row: row["item"].get("archived_at") or float("inf"), reverse=True)
        return [row for row in rows if match(row)]
    if view == "workspaces":
        rows = []
        for item in projects.values():
            if archived(item):
                continue
            parent = entry("workspace", item)
            children = [entry("session", row, child=True) for row in sorted(sessions.values(), key=order)
                        if row["project"] == item["key"] and active(row)]
            matching = [row for row in children if match(row)]
            if match(parent) or matching:
                rows.append((parent, matching if query else children))
        rows.sort(key=lambda pair: order(pair[0]["session"]))
        return [row for parent, children in rows for row in
                ([parent, *children] if parent["item"]["key"] in expanded or query else [parent])]
    rows = []
    for item in prs.values():
        mine, assigned = item.get("mine"), item.get("assigned") is not None
        if not (mine if view == "mine" else assigned if view == "assigned" else mine or assigned):
            continue
        if (item.get("pr") or {}).get("state") == "closed":
            continue
        row = entry("pr", item)
        if not archived(row["session"]) and not archived(row["project"]) and match(row):
            rows.append(row)

    def pr_time(row):
        return timestamp(assigned_at(row["pr"]) or (row["pr"].get("pr") or {}).get("updated_at"))

    def key(row):
        author = (row["pr"].get("pr") or {}).get("author") or ""
        preferred = ((not author, author.casefold()) if view == "all" and sort == 2 else
                     -pr_time(row) if view != "all" or sort == 1 else -recent(row["session"]))
        return row["session"].get("status") != "Waiting", preferred, row["pr"]["key"]

    return sorted(rows, key=key)


def row_values(row, now, expanded):
    kind, item, pr, session = (row[name] for name in ("kind", "item", "pr", "session"))
    if archived(item):
        state = "Archived"
    else:
        state = session.get("status") or ("Workspace" if kind == "workspace" else "Queued")
    icon = STATUS.get(state, "·")
    author = (pr.get("pr") or {}).get("author")
    age = chat_date(session)
    title = item["title"]
    if kind == "workspace":
        title = ("▾ " if item["key"] in expanded else "▸ ") + title
    elif row["child"]:
        title = "  ↳ " + title
    if pr:
        title = pr["key"].split("/", 1)[1] + "  " + title
    extra = ""
    if kind != "workspace" and item.get("archive_pending") is not None:
        extra = "Restoring…" if item["archive_pending"] is False else "Archiving…"
    elif kind == "workspace" and item.get("box"):
        extra = item["box"]
    elif state == "Archived" and session.get("mode") == "codex":
        closed = session.get("archived_at")
        remaining = int(closed + CLOSE_GRACE - now.timestamp()) if closed else 0
        extra = "Chat saved" if session.get("retired") else f"Pane kept ~{max(0, remaining + 3599) // 3600}h"
    elif date := parse_date(assigned_at(pr)):
        extra = "Assigned " + elapsed(date, now)
    return tuple(printable(value).replace("\n", " ") for value in
                 (f"{icon} {state}", "@" + author if author else "—", elapsed(age, now) if age else "—",
                  title, extra))


def detail_blocks(row):
    item, pr, project, session = (row[name] for name in ("item", "pr", "project", "session"))
    blocks = [Block(item["title"], "title")]

    def section(title, entries):
        blocks.extend((Block(""), Block(title, "section"), *entries))

    if pr:
        info = pr.get("pr") or {}
        blocks.extend((Block(pr_url(pr["key"]), "meta"),
                       Block("Author: " + ("@" + info["author"] if info.get("author") else "—"), "field")))
        for label, value in (("Assigned", assigned_at(pr)), ("Created", info.get("created_at")),
                             ("Updated", info.get("updated_at"))):
            if date := parse_date(value):
                blocks.append(Block(f"{label}: {local_date(date)}", "field"))
        if info:
            section("Description", [Block(info.get("body") or "No description.", "markdown")])
            discussion = []
            for comment in pr.get("discussion", [])[-12:]:
                author = comment.get("author") or "Unknown"
                date = local_date(parse_date(comment.get("at")))
                discussion.extend((Block(f"@{author} · {comment['kind'].title()} · {date}", "entry"),
                                   Block(comment.get("body") or "", "markdown"), Block("")))
            section("Recent discussion", discussion or [Block("No cached discussion.", "meta")])
            ci = pr.get("ci") or {}
            if ci:
                section("Checks", [Block("Status: " + (ci.get("status") or "Unknown"), "field"),
                                   *(Block(f"{f['job']}: {f['message']}", "field")
                                     for f in list(ci.get("failures", {}).values())[:12])])
    fields = [(label, value) for label, value in (
        ("Mode", session.get("mode")), ("Status", session.get("status")), ("Devbox", project.get("box")),
        ("Repository", project.get("repo")), ("Branch", project.get("branch")),
        ("Codex thread", session.get("thread")), ("Orbit session", session.get("orbit_id")),
        ("Orbit workspace", project.get("orbit_id")), ("Last chat", local_date(chat_date(session)) if session else None),
    ) if value]
    if fields:
        section("Session and workspace", [Block(f"{label}: {value}", "field") for label, value in fields])
    if session.get("prompt") and session.get("error"):
        section("Initial prompt", [Block(session["prompt"], "markdown")])
    warnings = list(dict.fromkeys(value for value in
                    (session.get("error"), project.get("error"), pr.get("scan_error"),
                     *(pr.get("unavailable") or {}).values()) if value))
    if warnings:
        section("Issues", [Block(value, "warning") for value in warnings])
    return blocks


def prompt(win, label, *, initial="", update=None):
    text, position = initial, len(initial)
    try:
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        while True:
            if update:
                update(text)
            height, width = win.getmaxyx()
            begin = min(position, max(0, position - width + len(label) + 2))
            win.move(height - 1, 0)
            win.clrtoeol()
            line(win, height - 1, label + text[begin:], curses.A_REVERSE)
            win.move(height - 1, min(width - 1, len(label) + text_width(text[begin:position])))
            win.refresh()
            try:
                key = win.get_wch()
            except curses.error:
                continue
            if key == "\x1b":
                return None
            if key in ("\r", "\n", curses.KEY_ENTER):
                return text
            if key in ("\x7f", "\b", curses.KEY_BACKSPACE) and position:
                text, position = text[:position - 1] + text[position:], position - 1
            elif key == curses.KEY_LEFT:
                position = max(0, position - 1)
            elif key == curses.KEY_RIGHT:
                position = min(len(text), position + 1)
            elif key == "\x15":
                text, position = "", 0
            elif isinstance(key, str) and key.isprintable() and len(text) < 64_000:
                text, position = text[:position] + key + text[position:], position + 1
    finally:
        try:
            curses.curs_set(0)
        except curses.error:
            pass


def open_url(url):
    run(["/usr/bin/open", url], timeout=5)


def open_orbit(row):
    session, project = row["session"], row["project"]
    if row["kind"] != "workspace" and session.get("orbit_id"):
        open_url(API_URL + "/sessions/" + quote(session["orbit_id"], safe=""))
    elif project.get("orbit_id"):
        open_url(API_URL + "/workspaces/" + quote(project["orbit_id"], safe=""))
    else:
        raise Error("Orbit has not created this workspace yet")


def poll(settings):
    names = (("mine", "My PRs"), ("assigned", "Review PRs"))
    values = []
    for key, label in names:
        state = settings.get("poll:" + key, {})
        if state.get("running"):
            phase = "scanning"
        elif state.get("error"):
            phase = "failed: " + state["error"]
        elif date := parse_date(state.get("at")):
            phase = date.astimezone().strftime("%H:%M")
        else:
            phase = "waiting"
        values.append(f"{label}: {phase}")
    return SEP.join(values)


def health_issues(settings, scanner_error):
    return list(dict.fromkeys(error for error in (
        scanner_error, settings.get("service_error"), settings.get("orbit_error"),
        settings.get("devbox_error"),
        *(settings.get("poll:" + queue, {}).get("error") for queue in ("mine", "assigned")),
    ) if error))


def ui(store, orbit, remote, engine, *, scanner_error=""):
    def loop(win):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        win.keypad(True)
        win.timeout(1000)
        curses.set_escdelay(100)
        view, sort, index, pinned, query, notice = 0, 0, 0, None, "", ""
        notice_until = 0
        expanded = set()
        previous_waiting = None

        def draw(rows, current, settings):
            height, width = win.getmaxyx()
            room = max(1, height - 5)
            issues = health_issues(settings, scanner_error)
            tabs = GAP.join(f"[{label}]" if i == view else label for i, (_, label) in enumerate(VIEWS))
            if text_width(tabs) >= width:
                tabs = "←  [" + VIEWS[view][1] + "]  →"
            win.erase()
            line(win, 0, tabs, curses.A_BOLD)
            order = ("Newest archive first" if view == 5 else SORTS[sort] if view == 1 else
                     "Assigned/updated" if view in (2, 3) else SORTS[0])
            line(win, 1, f"{len(rows)} rows · {order}" + (f" · Filter: {query}" if query else ""), curses.A_DIM)
            if rows:
                now = datetime.now(timezone.utc)
                values = [("Status", "Author", "Chat", "Title", ""),
                          *(row_values(row, now, expanded) for row in rows)]
                sizes = column_widths(values, width - 1)
                line(win, 2, row_text(values[0], sizes, width - 1), curses.A_BOLD)
                offset = max(0, current - room + 1)
                for i, value in enumerate(values[offset + 1:offset + room + 1], offset):
                    line(win, i - offset + 3, row_text(value, sizes, width - 1),
                         curses.A_REVERSE if i == current else 0)
            else:
                empty = "No matches." if query else "No entries yet. Press n to start a session."
                if scanner_error or settings.get("service_error"):
                    empty = "Scanner stopped. Press ! for startup details."
                line(win, 3, empty)
            if issues:
                reason = issues[0].splitlines()[0]
                status = "! status · " + reason
            else:
                status = poll(settings)
            status = notice or status
            line(win, height - 2, status)
            line(win, height - 1, "Enter open · n new · / filter · r refresh · ! status · ? keys · q quit",
                 curses.A_DIM)
            win.refresh()

        def identity(row):
            return row["kind"], row["item"]["key"]

        while True:
            prs, projects, sessions, settings = store.snapshot()
            queue = VIEWS[view][0]
            rows = inbox_rows(queue, sort, query, expanded, prs, projects, sessions)
            index = next((i for i, row in enumerate(rows) if identity(row) == pinned),
                         min(index, max(0, len(rows) - 1)))
            row = rows[index] if rows else None
            waiting = {key for key, item in sessions.items() if item["status"] == "Waiting"
                       and not archived(item) and not archived(projects[item["project"]])}
            if settings.get("bell") and previous_waiting is not None and waiting - previous_waiting:
                curses.beep()
            previous_waiting = waiting
            draw(rows, index, settings)
            key = win.getch()
            if key == -1 or key == curses.KEY_RESIZE:
                if notice_until < time.monotonic():
                    notice = ""
                continue
            notice = ""
            if key in (ord("q"), 27):
                if key == 27 and query:
                    query, index, pinned = "", 0, None
                    continue
                return
            if key in NEXT_VIEW or key in PREV_VIEW:
                view = (view + (1 if key in NEXT_VIEW else -1)) % len(VIEWS)
                index, pinned = 0, None
                continue
            if key in (*UP, *DOWN, curses.KEY_HOME, curses.KEY_END, curses.KEY_PPAGE, curses.KEY_NPAGE):
                room = max(1, win.getmaxyx()[0] - 5)
                index = ({curses.KEY_HOME: 0, curses.KEY_END: len(rows) - 1,
                          curses.KEY_PPAGE: index - room, curses.KEY_NPAGE: index + room}.get(
                              key, index + (-1 if key in UP else 1)))
                index = max(0, min(index, len(rows) - 1))
                pinned = identity(rows[index]) if rows else None
                continue
            try:
                if key == ord("/"):
                    def filter_now(value):
                        nonlocal query
                        query = value
                        draw(inbox_rows(queue, sort, query, expanded, prs, projects, sessions), 0, settings)
                    old = query
                    value = prompt(win, "Filter: ", initial=query, update=filter_now)
                    query = old if value is None else value
                    index, pinned = 0, None
                elif key == ord("r"):
                    engine.refresh_all()
                    notice = ("Scanner stopped. Press ! for startup details." if scanner_error
                              else "PRs and chat status refresh queued.")
                elif key == ord("s") and queue == "all":
                    sort, index, pinned = (sort + 1) % len(SORTS), 0, None
                elif key == ord("b"):
                    sound = not settings.get("bell", False)
                    store.set("bell", sound)
                    notice = "Waiting bell enabled." if sound else "Waiting bell muted."
                elif key == ord("?"):
                    blocks = [Block("Orbit Manager keys", "title"), Block(
                        "↑/↓ or j/k select · ←/→ or Tab switch tabs\n"
                        "Enter open chat or expand workspace · n new · N new in workspace\n"
                        "e separate editing session for an Explore review · o Orbit · v GitHub PR\n"
                        "d details · / filter · Esc clears filter · s changes All PRs sort · r rescans · ! status\n"
                        "c archive session or workspace · u restore in Archived · b toggle waiting bell\n"
                        "Remote Codex: Ctrl+B then d returns to the inbox · q closes the inbox",
                        "entry")]
                    preview(win, blocks, up=UP, down=DOWN, back=(27, ord("q"), *ENTER))
                elif key == ord("!"):
                    blocks = [Block("Orbit Manager status", "title"), Block(poll(settings), "field")]
                    for error in health_issues(settings, scanner_error):
                        blocks.extend((Block(""), Block(error, "warning")))
                    preview(win, blocks, up=UP, down=DOWN, back=(27, ord("q"), *ENTER))
                elif key in (ord("n"), ord("N")):
                    project = (row or {}).get("project") or {}
                    if key == ord("N") and not project:
                        raise Error("Select a workspace or one of its sessions")
                    value = prompt(win, "New session › ")
                    if value and value.strip():
                        ident = engine.enqueue(value, project=project["key"] if key == ord("N") else None)
                        view, index, pinned, query = 0, 0, ("session", ident), ""
                        notice = "Session queued in the background."
                elif not row:
                    continue
                elif key == ord("d"):
                    preview(win, detail_blocks(row), up=UP, down=DOWN, back=(27, ord("q"), *ENTER))
                elif key == ord("o"):
                    open_orbit(row)
                elif key == ord("v"):
                    if not row["pr"]:
                        raise Error("This entry has no PR")
                    open_url(pr_url(row["pr"]["key"]))
                elif key in (ord("c"), ord("u")):
                    closing = key == ord("c")
                    workspace = row["kind"] == "workspace"
                    item = row["item"] if workspace else row["session"]
                    if not item:
                        raise Error("No session has been queued for this PR yet")
                    if closing != (queue != "archived"):
                        raise Error("Use c in the inbox or u in Archived")
                    store.archive(item["key"], workspace=workspace, archived=closing)
                    pinned = None
                    notice = "Archive queued." if closing else "Restore queued."
                elif key == ord("e"):
                    if not row["session"]:
                        raise Error("Select an Explore PR review")
                    ident = engine.edit(row["session"])
                    view, index, pinned, query = 0, 0, ("session", ident), ""
                    notice = "Editing session queued."
                elif key in ENTER:
                    item, session, project = row["item"], row["session"], row["project"]
                    pinned = identity(row)
                    if queue == "archived":
                        raise Error("Press u to restore first")
                    if row["kind"] == "workspace":
                        pinned = identity(row)
                        if item["key"] in expanded:
                            expanded.remove(item["key"])
                        else:
                            expanded.add(item["key"])
                    elif not session:
                        raise Error("The scanner has not queued this PR yet")
                    elif session.get("orbit_id"):
                        show_chat(win, store, orbit, session, lambda: open_orbit(row))
                    elif (session.get("mode") == "codex" and session["stage"] == "live"
                          and session["status"] in ("Starting", "Ready", "Waiting", "Working")
                          and project.get("box_record")):
                        with terminal(win):
                            remote.attach(project["box_record"], session["key"])
                        store.set("refresh", True)
                    elif session["status"] in ("Saved", "Suspended", "Offline") or session["stage"] == "error":
                        engine.queue_resume(session["key"])
                        notice = "Start queued. Press Enter once the session is ready."
                    else:
                        notice = session.get("error") or f"{session['status']} · waiting for launch"
            except (Error, OSError, ValueError) as exc:
                notice = str(exc)
            notice_until = time.monotonic() + 6
    curses.wrapper(loop)
