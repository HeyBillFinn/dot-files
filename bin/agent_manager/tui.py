"""A small terminal inbox for opening or inspecting PR chats."""
import curses
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timezone

from .codex import session_times
from .preview import Block, cells, preview, printable
from .providers import Error, pr_url
from .store import CLOSE_GRACE, REVIEWER_LABELS

UP = (curses.KEY_UP, ord("k"))
DOWN = (curses.KEY_DOWN, ord("j"))
ENTER = (10, 13, curses.KEY_ENTER)
NEXT_VIEW = (ord("\t"), curses.KEY_RIGHT)
PREV_VIEW = (curses.KEY_BTAB, curses.KEY_LEFT)
BACKSPACE = (8, 127, curses.KEY_BACKSPACE)
VIEWS = (("sessions", "Sessions"), ("all", "All PRs"), ("mine", "My PRs"),
         ("assigned", "PRs to review"), ("closed", "Closed Sessions"))
SORTS = (("chat", "Most recent chat update"), ("pr", "Assigned/updated"), ("author", "Author"))
STATUS = {
    "waiting": "🙋 Waiting", "working": "🔄 Working", "ready": "🟢 Ready",
    "starting": "⏳ Starting", "saved": "💾 Saved", "closed": "💤 Closed",
    "new": "🆕 New", "error": "🔴 Error",
}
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


def assignment_time(row):
    return parse_date((row["assigned"] or {}).get("assigned_at"))


def assignment_label(date, now, style):
    text = local_date(date, style)
    return f"{text} ({elapsed(date, now)})" if date is not None else text


def row_columns(row, state, chat_updated, now, *, chat_created=None):
    updated = parse_date(chat_updated)
    chat = f"Chat {elapsed(updated, now)}" if updated else "No chat yet"
    if "cwd" in row:
        if not updated and (created := parse_date(row.get("created_at"))):
            chat = f"Created {elapsed(created, now)}"
        workspace = "Edit repo" if row["repo"] else ("—" if row.get("startup") is not None else "Scratch")
        return (workspace, chat, f"{state} {row['key'][8:16]}",
                printable(row["title"]), "", "", "")
    if not updated and (created := parse_date(chat_created)):
        chat = f"Chat created {local_date(created, 'short')}"
    pr = row["pr"] or {}
    author = f"@{pr['author']}" if pr.get("author") else "Author —"
    key = row["key"].removeprefix("stripe-internal/")
    title = ("[draft] " if pr.get("draft") else "") + printable(row["title"])
    assigned_label = ""
    if row["assigned"] is not None:
        assigned = assignment_time(row)
        assigned_label = "Assigned " + (elapsed(assigned, now) if assigned else "—")
    dates = []
    for label, field in (("Updated", "updated_at"), ("Created", "created_at")):
        date = parse_date(pr.get(field))
        dates.append(f"{label} {local_date(date, 'date')}" if date else "")
    return (author, chat, f"{state} {key}", title, assigned_label, *dates)


def filter_rows(rows, query):
    terms = query.casefold().split()
    if not terms:
        return rows
    matches = []
    for row in rows:
        if "cwd" in row:
            owner = row["repo"].rsplit("/", 1)[-1] if row["repo"] else "Scratch"
        else:
            owner = "@" + ((row["pr"] or {}).get("author") or "")
        text = " ".join((row["key"], owner, row["title"])).casefold()
        if all(term in text for term in terms):
            matches.append(row)
    return matches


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
        if ci.get("status") or ci.get("failures"):
            checks = [Block(f"Status: {ci['status']}", "field")] if ci.get("status") else []
            checks.extend(Block(f"{f['job']}: {f['message']}", "field")
                          for f in list(ci.get("failures", {}).values())[:12])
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


def review_order(row):
    assigned = assignment_time(row)
    return assigned.timestamp() if assigned is not None else float("inf")


def sort_all(rows, order, updates):
    if order == "author":
        def author_key(row):
            name = (row["pr"] or {}).get("author") or ""
            return (not name, name.casefold())

        rows.sort(key=author_key)
    elif order == "pr":
        def pr_time(row):
            date = assignment_time(row) or parse_date((row["pr"] or {}).get("updated_at"))
            return date.timestamp() if date is not None else float("-inf")

        rows.sort(key=pr_time, reverse=True)
    else:
        rows.sort(key=lambda row: updates.get(row["thread"], float("-inf")), reverse=True)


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


def inbox_rows(store, queue, closed):
    if queue in ("sessions", "closed"):
        prs = store.rows(include_inactive=True)
        if queue == "sessions":
            prs = [row for row in prs if row["thread"] or row["inactive_at"] is None]
        rows = prs + store.sessions()
    else:
        rows = store.rows(None if queue == "all" else queue)
    if queue == "closed":
        return [row for row in rows if row["key"] in closed and closed[row["key"]]["closed_at"] is not None]
    return [row for row in rows if row["key"] not in closed]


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


@contextmanager
def terminal(win):
    curses.def_prog_mode()
    curses.endwin()
    try:
        yield
    finally:
        curses.reset_prog_mode()
        win.clearok(True)


def ui(store, workspace, tmux, engine, standalone, *, scanner_error=""):
    def loop(win):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        win.keypad(True)
        win.timeout(1000)
        view, sort, selected, selected_key, notice = 0, 0, 0, None, ""
        query, saved_query = "", None
        sound = store.setting("attention:bell", False)
        prior_waiting = None
        while True:
            queue = VIEWS[view][0]
            combined = queue == "all"
            all_sessions = queue == "sessions"
            closed_view = queue == "closed"
            closed = store.closed_sessions()
            rows = inbox_rows(store, queue, closed)
            total = len(rows)
            rows = filter_rows(rows, query)
            updates, creations, working = session_times(row["thread"] for row in rows)
            sessions = tmux.sessions()
            try:
                panes = tmux.pane_states() if sessions else {}
            except Error:
                panes = {}
            closed_panes = {tmux.name(key) for key, record in closed.items() if record["closed_at"] is not None}
            waiting = {name for name, state in panes.items()
                       if state == "waiting" and name in sessions and name not in closed_panes}
            if sound and prior_waiting is not None and any(not sessions[name] for name in waiting - prior_waiting):
                curses.beep()
            prior_waiting = waiting
            if closed_view:
                rows.sort(key=lambda row: closed[row["key"]]["closed_at"], reverse=True)
            elif combined:
                sort_all(rows, SORTS[sort][0], updates)
            elif all_sessions:
                rows.sort(key=lambda row: updates.get(row["thread"], row.get("created_at", float("-inf"))),
                          reverse=True)
            elif queue == "assigned":
                rows.sort(key=review_order)
            rows.sort(key=lambda row: tmux.name(row["key"]) not in waiting)
            selected = next((i for i, row in enumerate(rows) if row["key"] == selected_key),
                            min(selected, max(0, len(rows) - 1)))
            row = rows[selected] if rows else None
            if selected_key is not None:
                selected_key = row["key"] if row else None
            height, width = win.getmaxyx()
            room = max(1, height - 5)
            now = datetime.now(timezone.utc)
            offset = max(0, selected - room + 1)
            win.erase()
            tabs = "  ".join(f"[{label}]" if queue == name else label for name, label in VIEWS)
            if text_width(tabs) >= width:
                tabs = f"←  [{VIEWS[view][1]}]  →"
            line(win, 0, tabs, curses.A_BOLD)
            if closed_view:
                status = "Undo within 24h · cleanup removes chat and workspace"
                if scanner_error:
                    status = "Automatic cleanup unavailable · " + scanner_error
            elif scanner_error:
                status = "PR scanner could not start: " + scanner_error
            elif combined or all_sessions:
                order = "Most recent chat update" if all_sessions else SORTS[sort][1]
                status = f"Sort: {order} · Mine: {poll(store, 'mine')} · To review: {poll(store, 'assigned')}"
            else:
                status = poll(store, queue)
            line(win, 1, status)
            columns = []
            for item in rows:
                name = tmux.name(item["key"])
                thread = item["thread"]
                state = agent_state(item, name in sessions, panes.get(name), thread in working,
                                    item["key"] in closed)
                values = row_columns(item, STATUS[state], updates.get(thread), now, chat_created=creations.get(thread))
                if closed_view:
                    values = (values[0], cleanup_label(closed[item["key"]], now), *values[2:])
                columns.append(values)
            sizes = column_widths(columns, width - 1)
            for i, values in enumerate(columns[offset:offset + room]):
                selected_style = curses.A_REVERSE if i + offset == selected else 0
                line(win, 2 + i, row_text(values, sizes, width - 1), selected_style)
            if query and not rows:
                line(win, 2, "No matches")
            elif closed_view and not rows:
                line(win, 2, "No closed sessions")
            startup = row.get("startup") if row else None
            if saved_query is not None:
                info = f" · {len(rows)}/{total} rows"
                line(win, height - 3, "/" + query + info, curses.A_BOLD)
            elif notice:
                line(win, height - 3, notice)
            elif closed_view and row and closed[row["key"]]["cleanup_error"]:
                line(win, height - 3, "Cleanup blocked · d for details")
            elif startup is not None and row["key"] not in closed and tmux.name(row["key"]) not in sessions:
                line(win, height - 3, (startup.get("error") or "Startup was interrupted") + " · Enter to retry")
            elif query:
                line(win, height - 3, f"/{query} · {len(rows)}/{total} rows", curses.A_BOLD)
            sort_hint = " · s sort" if combined else ""
            if saved_query is not None:
                hints = "Type to filter · Enter keep · Esc cancel · Ctrl+U clear"
            else:
                clear_hint = " · Esc clear filter" if query else ""
                if closed_view:
                    hints = f"Tab/←/→ · u restore · / filter{clear_hint} · n new"
                    line(win, height - 1, "d details · v PR · r scan · q")
                else:
                    hints = f"Tab/←/→ · Enter chat · / filter{clear_hint} · n new · c close · a approvals{sort_hint}"
                    sound_hint = "on" if sound else "off"
                    line(win, height - 1, f"d details · e edit · v PR · r scan · ! sound ({sound_hint}) · q")
            line(win, height - 2, hints, curses.A_REVERSE)
            win.refresh()
            try:
                pressed = win.get_wch()
            except curses.error:
                continue
            key = ord(pressed) if isinstance(pressed, str) else pressed
            if saved_query is not None:
                before = query
                if key in ENTER:
                    query, saved_query = query.strip(), None
                elif key == 27:
                    query, saved_query = saved_query, None
                elif key in BACKSPACE:
                    query = query[:-1]
                elif key == 21:  # Ctrl+U
                    query = ""
                elif isinstance(pressed, str) and pressed.isprintable():
                    query = (query + pressed)[:256]
                if query != before:
                    selected, selected_key = 0, None
                continue
            notice = ""
            if key == 27 and query:
                query, selected, selected_key = "", 0, None
            elif key in (ord("q"), 27):
                return
            elif key == ord("/"):
                saved_query = query
            elif key == ord("!"):
                sound = not sound
                store.set("attention:bell", sound)
                notice = f"Waiting bell {'on' if sound else 'off'}"
            elif key in NEXT_VIEW or key in PREV_VIEW:
                view = (view + (1 if key in NEXT_VIEW else -1)) % len(VIEWS)
                selected, selected_key = 0, None
            elif combined and key == ord("s"):
                sort = (sort + 1) % len(SORTS)
                selected, selected_key = 0, None
            elif key in UP or key in DOWN:
                selected = min(max(0, len(rows) - 1), max(0, selected + (-1 if key in UP else 1)))
                selected_key = rows[selected]["key"] if rows else None
            elif key == ord("r"):
                for name in ("mine", "assigned") if combined or all_sessions or closed_view else (queue,):
                    store.set("scan:" + name, True)
                selected, selected_key = 0, None
            elif key == ord("n"):
                try:
                    with terminal(win):
                        prompt = input("What would you like Codex to do? ")
                    if prompt.strip():
                        selected_key = standalone.enqueue(prompt)
                        query, view = "", 0
                    else:
                        notice = "Canceled"
                except (Error, OSError, ValueError) as exc:
                    notice = str(exc)
                except (EOFError, KeyboardInterrupt):
                    notice = "Canceled"
            elif row:
                try:
                    if closed_view and key == ord("u"):
                        store.unclose_session(row["key"])
                        view, selected_key, query = 0, row["key"], ""
                        notice = "Restored to Sessions"
                    elif closed_view and (key in ENTER or key == ord("o")):
                        notice = "Press u to restore this session"
                    elif key in ENTER or key == ord("o"):
                        with terminal(win):
                            (standalone if "cwd" in row else engine).attach(row["key"])
                    elif key == ord("a") and not closed_view:
                        label = REVIEWER_LABELS[store.toggle_approvals_reviewer(row["key"])]
                        notice = f"Approvals: {label} · applies next time Codex starts"
                    elif key == ord("c") and not closed_view:
                        store.close_session(row["key"])
                        notice = "Moved to Closed Sessions · u there to restore within 24h"
                    elif key == ord("d"):
                        blocks = detail_blocks(store, workspace, row)
                        if closed_view:
                            closure = closed[row["key"]]
                            if closure["legacy"]:
                                note = "No cleanup scheduled. Restore and close again to start the 24-hour window."
                            else:
                                deadline = parse_date(closure["closed_at"] + CLOSE_GRACE)
                                note = f"Cleanup scheduled for: {local_date(deadline)}"
                            blocks.insert(1, Block(note, "field"))
                            if closure["cleanup_error"]:
                                blocks.insert(2, Block(closure["cleanup_error"], "warning"))
                        preview(win, blocks,
                                up=UP, down=DOWN, back=(27, ord('q'), *ENTER))
                    elif key == ord("v") and "cwd" not in row:
                        subprocess.run(["/usr/bin/open", pr_url(row["key"])], check=True)
                    elif key == ord("e") and "cwd" not in row and not closed_view:
                        with terminal(win):
                            print("Preparing editable PR files…", flush=True)
                            _, running = engine.enable_edit(row["key"])
                        notice = ("Worktree ready. Exit the running Codex and reopen the PR."
                                  if running else "Worktree ready. Press Enter to open it.")
                except (Error, OSError, ValueError, subprocess.CalledProcessError) as exc:
                    notice = str(exc)

    curses.wrapper(loop)
