"""Styled, scrollable terminal details with a small Markdown subset."""
import curses
import re
import unicodedata
from itertools import groupby
from typing import NamedTuple


class Block(NamedTuple):
    text: str
    kind: str = "plain"


class Span(NamedTuple):
    text: str
    attr: int = 0


INLINE = re.compile(
    r"(?<!\\)(?:\x60(?P<code>[^\x60]+)\x60"
    r"|(?P<strong>(?P<marker>\*\*|(?<!\w)__)(?=\S).+?(?<=\S)(?P=marker))"
    r"|(?P<em>(?<!\*)\*(?=\S)[^*]+?(?<=\S)\*(?!\*)|(?<!\w)_(?=\S)[^_]+?(?<=\S)_(?!\w))"
    r"|(?<!!)\[(?P<label>[^\]]+)\]\((?P<target>[^()\s]+)\))"
)
HEADING = re.compile(r"^ {0,3}#{1,6}[ \t]+(.+?)\s*$")
FENCE = re.compile(r"^ {0,3}(\x60{3,}|~{3,})(.*)$")
ITEM = re.compile(r"^([ \t]*)([-+*]|\d{1,8}[.)])[ \t]+(.*)$")
TASK = re.compile(r"^\[([ xX])\](?:[ \t]+|$)")
QUOTE = re.compile(r"^ {0,3}>[ \t]?(.*)$")
ITALIC = getattr(curses, "A_ITALIC", curses.A_UNDERLINE)


def palette(colors=False):
    styles = {"title": curses.A_BOLD, "section": curses.A_BOLD, "entry": curses.A_BOLD,
              "meta": curses.A_DIM, "warning": curses.A_BOLD, "code": curses.A_DIM}
    if colors and curses.has_colors():
        try:
            curses.use_default_colors()
            for index, (kind, color) in enumerate((
                ("section", curses.COLOR_CYAN), ("warning", curses.COLOR_YELLOW),
                ("code", curses.COLOR_GREEN),
            ), 1):
                curses.init_pair(index, color, -1)
                styles[kind] = (curses.A_NORMAL if kind == "code" else styles[kind]) | curses.color_pair(index)
        except curses.error:
            pass
    return styles


def inline(text, styles, attr=0):
    start = 0
    for match in INLINE.finditer(text):
        if match.start() > start:
            yield Span(text[start:match.start()], attr)
        start = match.end()
        if match["code"] is not None:
            yield Span(match["code"], (attr & ~curses.A_COLOR) | styles["code"] | curses.A_BOLD)
        elif match["strong"] is not None:
            yield from inline(match[0][2:-2], styles, attr | curses.A_BOLD)
        elif match["em"] is not None:
            yield from inline(match[0][1:-1], styles, attr | ITALIC)
        else:
            yield Span(match["label"], attr | curses.A_UNDERLINE)
            if match["target"] != match["label"]:
                yield Span(f" ({match['target']})", attr | curses.A_DIM)
    if start < len(text):
        yield Span(text[start:], attr)


def printable(text):
    return "".join(c if c.isprintable() else " " for c in text.expandtabs(4))


def cells(char):
    if ord(char) < 128:
        return 1
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def wrap(spans, width, prefix="", *, literal=False, repeat_prefix=False):
    fragments = [(printable(span.text), span.attr) for span in spans]
    text = "".join(part for part, _ in fragments)
    attrs = [attr for part, attr in fragments for _ in part]
    prefix = prefix[:max(0, width - 2)]
    prefix_width = sum(map(cells, prefix))
    available = max(1, width - prefix_width)
    if not text:
        yield [Span(prefix)] if prefix else []
        return
    start = 0
    while start < len(text):
        end, used = start, 0
        while end < len(text):
            size = cells(text[end])
            if used + size > available and end > start:
                break
            used += size
            end += 1
        if not literal and end < len(text) and not text[end].isspace():
            last_space = text.rfind(" ", start, end)
            if last_space > start:
                end = last_space
        stop = end if literal else start + len(text[start:end].rstrip())
        row = [Span(prefix)] if prefix else []
        for attr, run in groupby(zip(text[start:stop], attrs[start:stop]), key=lambda item: item[1]):
            row.append(Span("".join(c for c, _ in run), attr))
        yield row
        start = end
        if not literal:
            while start < len(text) and text[start].isspace():
                start += 1
        if not repeat_prefix:
            prefix = " " * prefix_width


def markdown(text, width, styles):
    fence = None
    for raw in text.replace("\r\n", "\n").split("\n"):
        match = FENCE.match(raw)
        if fence:
            if match and match[1][0] == fence[0] and len(match[1]) >= len(fence) and not match[2].strip():
                fence = None
            else:
                yield from wrap([Span(raw, styles["code"])], width, "  ", literal=True)
        elif match:
            fence = match[1]
            info = match[2].strip()
            if info:
                yield from wrap([Span(info, styles["meta"])], width, "  ")
        elif match := HEADING.match(raw):
            heading = re.sub(r"[ \t]+#+$", "", match[1])
            yield from wrap(inline(heading, styles, styles["section"]), width)
        elif match := ITEM.match(raw):
            marker = f"{match[2]} " if match[2][0].isdigit() else "• "
            body = match[3]
            if task := TASK.match(body):
                marker = "☐ " if task[1] == " " else "☑ "
                body = body[task.end():]
            indent = min(len(match[1].expandtabs(4)), 8, width // 4)
            yield from wrap(inline(body, styles), width, " " * indent + marker)
        elif match := QUOTE.match(raw):
            yield from wrap(inline(match[1], styles, ITALIC), width, "│ ", repeat_prefix=True)
        else:
            yield from wrap(inline(raw, styles), width)


def layout(blocks, width, styles):
    for block in blocks:
        if block.kind == "markdown":
            yield from markdown(block.text, width, styles)
            continue
        for line in block.text.split("\n"):
            if block.kind == "field" and ":" in line:
                label, value = line.split(":", 1)
                spans = [Span(label + ":", curses.A_BOLD), Span(value)]
            else:
                spans = [Span(line, styles.get(block.kind, 0))]
            yield from wrap(spans, width)


def draw(win, y, spans):
    x = 0
    for span in spans:
        try:
            win.addstr(y, x, span.text, span.attr)
        except curses.error:
            pass
        x += sum(map(cells, span.text))


def preview(win, blocks, *, up, down, back, actions="Esc/Enter back", update=None):
    styles = palette(colors=True)
    offset, previous_width = 0, None
    win.timeout(200 if update else -1)
    try:
        while True:
            if update and (loaded := update()) is not None:
                blocks, update, previous_width = loaded, None, None
                win.timeout(-1)
            height, width = win.getmaxyx()
            width = max(1, width - 1)
            if previous_width != width:
                rows = list(layout(blocks, width, styles))
                previous_width = width
            room = max(1, height - 1)
            last = max(0, len(rows) - room)
            offset = min(max(offset, 0), last)
            win.erase()
            for y, row in enumerate(rows[offset:offset + room]):
                draw(win, y, row)
            footer = f"{offset + 1}–{min(offset + room, len(rows))}/{len(rows)} · {actions} · ↑/↓ scroll · Space page · Home/End"
            draw(win, height - 1, [Span(footer[:width], curses.A_REVERSE)])
            win.refresh()
            key = win.getch()
            if key in back:
                return key
            if key in up:
                offset -= 1
            elif key in down:
                offset += 1
            elif key in (ord(" "), curses.KEY_NPAGE):
                offset += room
            elif key == curses.KEY_PPAGE:
                offset -= room
            elif key == curses.KEY_HOME:
                offset = 0
            elif key == curses.KEY_END:
                offset = last
    finally:
        win.timeout(1000)
