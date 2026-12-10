"""A small terminal inbox for opening or inspecting PR chats."""
import curses
import subprocess
import time
from datetime import datetime, timezone

from .codex import session_updates
from .preview import Block, cells, preview, printable
from .providers import HOST, Error

UP = (curses.KEY_UP, ord("k"))
DOWN = (curses.KEY_DOWN, ord("j"))
ENTER = (10, 13, curses.KEY_ENTER)
NEXT_VIEW = (ord("\t"), curses.KEY_RIGHT)
PREV_VIEW = (curses.KEY_BTAB, curses.KEY_LEFT)
VIEWS = (("mine", "My PRs"), ("assigned", "Assigned reviews"), ("all", "All PRs"))
SORTS = (("chat", "Most recent chat update"), ("pr", "Assigned/updated"), ("author", "Author"))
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


def row_columns(row, state, chat_updated, now):
    pr = row["pr"] or {}
    author = f"@{pr['author']}" if pr.get("author") else "Author —"
    updated = parse_date(chat_updated)
    chat = "Chat " + (elapsed(updated, now) if updated else "—")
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
    pr, key = row["pr"] or {}, row["key"]
    snapshot = store.read_context(key)
    blocks = [
        Block(f"{key} — {row['title']}", "title"),
        Block(f"https://{HOST}/{key.replace('#', '/pull/')}", "meta"),
        Block(f"Author: @{pr['author']}" if pr.get("author") else "Author: —", "field"),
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


def ui(store, workspace, tmux, attach):
    def loop(win):
        try:
            curses.curs_set(0)
        except curses.error:
            pass
        win.keypad(True)
        win.timeout(1000)
        view, sort, selected, selected_key, notice = 0, 0, 0, None, ""
        while True:
            queue = VIEWS[view][0]
            combined = queue == "all"
            rows = store.rows(None if combined else queue)
            updates = session_updates(row["thread"] for row in rows)
            if combined:
                sort_all(rows, SORTS[sort][0], updates)
            elif queue == "assigned":
                rows.sort(key=review_order)
            selected = next((i for i, row in enumerate(rows) if row["key"] == selected_key),
                            min(selected, max(0, len(rows) - 1)))
            row = rows[selected] if rows else None
            if selected_key is not None:
                selected_key = row["key"] if row else None
            sessions = tmux.sessions()
            height, width = win.getmaxyx()
            room = max(1, height - 5)
            now = datetime.now(timezone.utc)
            offset = max(0, selected - room + 1)
            win.erase()
            tabs = "    ".join(f"[{label}]" if queue == name else label for name, label in VIEWS)
            line(win, 0, tabs, curses.A_BOLD)
            status = (f"Sort: {SORTS[sort][1]} · Mine: {poll(store, 'mine')} · Assigned: {poll(store, 'assigned')}"
                      if combined else poll(store, queue))
            line(win, 1, status)
            columns = []
            for item in rows:
                if tmux.name(item["key"]) in sessions:
                    state = "read-only" if item["chat_mode"] == "read" else "ready"
                elif item["chat_error"]:
                    state = "error"
                elif item["seeded"]:
                    state = "saved"
                else:
                    state = "preparing"
                columns.append(row_columns(item, state, updates.get(item["thread"]), now))
            sizes = column_widths(columns, width - 1)
            for i, values in enumerate(columns[offset:offset + room]):
                selected_style = curses.A_REVERSE if i + offset == selected else 0
                line(win, 2 + i, row_text(values, sizes, width - 1), selected_style)
            line(win, height - 3, notice)
            sort_hint = " · s sort" if combined else ""
            line(win, height - 2, f"Tab/←/→ views · Enter Codex · d details{sort_hint} · v GitHub · r scan · q quit",
                 curses.A_REVERSE)
            win.refresh()
            key = win.getch()
            if key == -1:
                continue
            notice = ""
            if key in (ord("q"), 27):
                return
            if key in NEXT_VIEW or key in PREV_VIEW:
                view = (view + (1 if key in NEXT_VIEW else -1)) % len(VIEWS)
                selected, selected_key = 0, None
            elif combined and key == ord("s"):
                sort = (sort + 1) % len(SORTS)
                selected, selected_key = 0, None
            elif key in UP or key in DOWN:
                selected = min(max(0, len(rows) - 1), max(0, selected + (-1 if key in UP else 1)))
                selected_key = rows[selected]["key"] if rows else None
            elif key == ord("r"):
                for name in ("mine", "assigned") if combined else (queue,):
                    store.set("scan:" + name, True)
                selected, selected_key = 0, None
            elif row:
                try:
                    if key in ENTER or key == ord("o"):
                        curses.def_prog_mode()
                        curses.endwin()
                        try:
                            attach(row["key"])
                        finally:
                            curses.reset_prog_mode()
                            win.clearok(True)
                    elif key == ord("d"):
                        preview(win, detail_blocks(store, workspace, row),
                                up=UP, down=DOWN, back=(27, ord('q'), *ENTER))
                    elif key == ord("v"):
                        url = f"https://{HOST}/{row['key'].replace('#', '/pull/')}"
                        subprocess.run(["/usr/bin/open", url], check=True)
                except (Error, OSError, ValueError, subprocess.CalledProcessError) as exc:
                    notice = str(exc)

    curses.wrapper(loop)
