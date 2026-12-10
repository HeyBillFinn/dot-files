"""Local cache and non-blocking Explore transcript, follow-ups, and questions."""
import curses
from collections import OrderedDict
import hashlib
import json
import threading
import time

from .orbit import status
from .preview import Block, cells, draw, layout, palette, printable
from .providers import Error


def message(raw):
    text = "\n".join(block["text"] for block in raw.get("blocks", [])
                     if isinstance(block.get("text"), str)).strip()
    role = raw.get("role")
    if not text or role not in ("user", "assistant"):
        return None
    ident = raw.get("id") or hashlib.sha256(json.dumps(raw, sort_keys=True).encode()).hexdigest()
    return {"id": ident, "role": role, "text": text[:32_000], "at": raw.get("timestamp") or ""}


def merge_messages(before, received, *, earlier=False):
    # Dedupe Watch replays and paged history by Orbit message ID.
    combined = OrderedDict()
    for item in [*received, *before] if earlier else [*before, *received]:
        combined[item["id"]] = item
    messages = sorted(combined.values(), key=lambda item: item["at"])
    return messages[:240] if earlier else messages[-240:]


class Chat:
    def __init__(self, store, orbit, row):
        self.store, self.orbit, self.key = store, orbit, row["key"]
        self.ident = row["orbit_id"]
        previous = store.get("chats", self.key) or {}
        self.cursor = previous.get("cursor", "")
        self.older = previous.get("older", "")
        self.messages = previous.get("messages", [])
        self.partial = ""
        self.pending = None
        self.input_blocked = False
        self.status = row["status"]
        self.notice = "Connecting to Orbit…"
        self.sending = False
        self.stop = threading.Event()
        self.lock = threading.Lock()

    @staticmethod
    def values(event):
        return [item for raw in (event.get("thread") or {}).get("messages", []) if (item := message(raw))]

    def persist(self):
        with self.store.db(write=True) as db:
            cache = {"messages": self.messages[-60:], "cursor": self.cursor, "older": self.older}
            self.store.write(db, "chats", self.key, cache)
            row = self.store.read(db, "sessions", self.key)
            at = max((value["at"] for value in self.messages), default="")
            if row and at and at > (row.get("chat_at") or ""):
                self.store.write(db, "sessions", self.key, {**row, "chat_at": at})

    def history(self, cursor="", *, older=False):
        page = self.orbit.logs(self.ident, cursor)
        with self.lock:
            self.messages = merge_messages(self.messages, self.values(page), earlier=older)
            self.older = page.get("cursor", "") if page.get("hasMore") else ""
            self.persist()

    def apply_event(self, event):
        with self.lock:
            if "partialMessage" in event:
                pending = message({**event["partialMessage"], "role": "assistant"})
                self.partial = pending["text"] if pending else ""
            values = self.values(event)
            if values:
                self.messages = merge_messages(self.messages, values)
                self.partial = ""
            cursor = event.get("cursor")
            if cursor:
                self.cursor = cursor
                self.persist()

    def run(self):
        try:
            self.history()
        except (Error, OSError, ValueError) as exc:
            self.notice = f"History unavailable: {exc}"
        delay = 1
        while not self.stop.is_set():
            try:
                for event in self.orbit.watch(self.ident, self.cursor, self.stop):
                    delay = 1
                    self.apply_event(event)
            except (Error, OSError, ValueError) as exc:
                if "invalid cursor" in str(exc).lower():
                    with self.lock:
                        self.cursor = ""
                self.notice = f"Stream disconnected; reconnecting: {exc}"
            if self.stop.wait(delay):
                return
            delay = min(delay * 2, 10)

    def get_state(self):
        state = self.orbit.state(self.ident)
        input_state = state.get("inputState") or {}
        with self.lock:
            self.status = status(state)
            self.pending = input_state.get("pendingQuestion")
            self.input_blocked = bool(input_state.get("blocksFollowupInput") or input_state.get("needsHumanInput"))
        self.store.patch("sessions", self.key, status=self.status, status_at=time.time(),
                         orbit_modified=state.get("modified"))

    def poll(self):
        while not self.stop.is_set():
            try:
                self.get_state()
                if self.notice == "Connecting to Orbit…" or self.notice.startswith("Status unavailable:"):
                    self.notice = ""
            except (Error, OSError, ValueError) as exc:
                self.notice = f"Status unavailable: {exc}"
            self.stop.wait(4)

    def send(self, text):
        if self.sending:
            raise Error("Wait for Orbit to acknowledge the current message")
        if len(text.encode()) > 64_000 or not text.strip():
            raise Error("Use a nonempty message up to 64 KB")
        with self.lock:
            question = self.pending
            if self.input_blocked and not question:
                raise Error("Orbit is waiting for a review decision; use o to open it")
            if question and question.get("answerSubmitting"):
                raise Error("Orbit is processing your previous answer")
            self.sending = True
            self.notice = "Sending…"
        def worker():
            try:
                if question:
                    self.orbit.answer(self.ident, question["toolCallId"], text)
                    with self.lock:
                        self.pending = None
                else:
                    self.orbit.send(self.ident, text)
                self.notice = "Accepted by Orbit"
            except (Error, OSError, ValueError, KeyError) as exc:
                self.notice = f"Message not confirmed. Check the transcript before resending. {exc}"
            finally:
                self.sending = False
        threading.Thread(target=worker, daemon=True).start()

    def load_older(self):
        try:
            if self.older:
                self.history(self.older, older=True)
        except (Error, OSError, ValueError) as exc:
            self.notice = f"Could not load older messages: {exc}"

    def start(self):
        for target in (self.run, self.poll):
            threading.Thread(target=target, daemon=True).start()


def show_chat(win, store, orbit, row, open_orbit):
    chat = Chat(store, orbit, row)
    styles = palette(colors=True)
    bottom, composer, cursor = None, "", 0
    win.timeout(200)
    try:
        # Draw the cache before starting requests.
        started = False
        while True:
            height, width = win.getmaxyx()
            width = max(1, width - 1)
            with chat.lock:
                blocks = []
                for item in chat.messages:
                    blocks.extend([Block("You" if item["role"] == "user" else "Explore", "entry"),
                                   Block(item["text"], "markdown"), Block("")])
                if chat.partial:
                    blocks.extend([Block("Explore", "entry"), Block(chat.partial, "markdown")])
                question = chat.pending
                if question:
                    blocks.append(Block("Orbit is waiting for an answer", "warning"))
                    for item in (question.get("payload") or {}).get("questions", []):
                        if isinstance(item, dict):
                            blocks.append(Block(item.get("question", ""), "markdown"))
                            for option in item.get("options") or []:
                                if isinstance(option, dict):
                                    blocks.append(Block("• " + option.get("label", ""), "entry"))
            history = list(layout(blocks, width, styles))
            height_used = max(1, height - 5)
            end = len(history) if bottom is None else min(bottom, len(history))
            end = min(len(history), max(height_used, end))
            win.erase()
            def text(y, value, style=0):
                try:
                    width_used = 0
                    safe = []
                    for char in printable(value):
                        width_used += cells(char)
                        if width_used > width:
                            break
                        safe.append(char)
                    win.addstr(y, 0, "".join(safe), style)
                except curses.error:
                    pass
            text(0, f"Explore · {row['title']} · {chat.status}", curses.A_BOLD)
            for y, spans in enumerate(history[max(0, end - height_used):end], 1):
                draw(win, y, spans)
            text(height - 4, chat.notice)
            text(height - 3, "Enter send · PgUp/PgDn scroll · Ctrl+G older · Ctrl+O Orbit · Esc inbox")
            anchor = min(cursor, max(0, cursor - width + 12))
            text(height - 2, ("Answer › " if question else "You › ") + composer[anchor:], curses.A_REVERSE)
            try:
                win.move(height - 2, min(width - 1, (9 if question else 6) +
                                         sum(map(cells, composer[anchor:cursor]))))
                curses.curs_set(1)
            except curses.error:
                pass
            win.refresh()
            if not started:
                chat.start()
                started = True
            try:
                char = win.get_wch()
            except curses.error:
                continue
            if char == "\x1b":
                return
            if char in (curses.KEY_PPAGE, curses.KEY_UP):
                bottom = max(height_used, end - (height_used if char == curses.KEY_PPAGE else 1))
            elif char in (curses.KEY_NPAGE, curses.KEY_DOWN):
                bottom = end + (height_used if char == curses.KEY_NPAGE else 1)
                if bottom >= len(history):
                    bottom = None
            elif char == "\x07":
                threading.Thread(target=chat.load_older, daemon=True).start()
            elif char == "\x0f":
                open_orbit()
            elif char in ("\n", "\r", curses.KEY_ENTER):
                if composer.strip():
                    try:
                        chat.send(composer)
                    except Error as exc:
                        chat.notice = str(exc)
                    else:
                        composer, cursor, bottom = "", 0, None
            elif char == curses.KEY_LEFT:
                cursor = max(0, cursor - 1)
            elif char == curses.KEY_RIGHT:
                cursor = min(len(composer), cursor + 1)
            elif char in ("\x7f", "\b", curses.KEY_BACKSPACE) and cursor:
                composer = composer[:cursor - 1] + composer[cursor:]
                cursor -= 1
            elif isinstance(char, str) and char.isprintable() and len(composer) < 64_000:
                composer = composer[:cursor] + char + composer[cursor:]
                cursor += 1
    finally:
        chat.stop.set()
        win.timeout(1000)
        try:
            curses.curs_set(0)
        except curses.error:
            pass
