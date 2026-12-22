"""
JSON-lines screen for the plain-language front-end, used by the desktop app.

`python3 -m hrpatch install --json` runs the SAME install / restore / diagnose flows as the
terminal, with the SAME words and the SAME decisions (ask_word / ask_exact / ask_path stay in
app.UI and still decide). Only the transport differs: instead of drawing on a terminal, every
message goes to stdout as one JSON object per line, and every answer is read from stdin as one
JSON object per line. Nothing in build / gate / flash is touched or even aware of this.

Events written to stdout (one per line, always with "v": 1):

  {"event":"hello","flow":"install","log":"<path>"}
  {"event":"say","text":"...","spans":[[start,end,"bold"|"green"|"red"], ...]}
  {"event":"status","text":"..."}            transient line; "" clears it
  {"event":"prompt","id":3,"kind":"word","text":"...","accept":["backup","skip"]}
  {"event":"prompt","id":4,"kind":"exact","text":"...","word":"FLASH"}
  {"event":"prompt","id":5,"kind":"path","text":"...","what":"installer"}
  {"event":"critical","on":true}             flash:<part> is being sent: never kill us now
  {"event":"log","text":"..."}               anything a lower layer print()ed
  {"event":"file","path":"<path>","what":"report"}   a file was saved for the user (Show in folder)

Every "text" has been through the sanitizer (hrpatch/sanitize.py): no home folder, no serials.

Answers read from stdin (one per line):

  {"id":3,"answer":"backup"}                 the answer to prompt 3
  {"abort":true}                             same as Ctrl-C at a prompt (AppAbort)

End of input at a prompt is an abort, exactly like the terminal.
"""
from __future__ import annotations
import json, sys, threading

from .app import UI, AppAbort

PROTOCOL_VERSION = 1

# Private-use markers the styling helpers wrap text in; say() turns them into spans. They never
# reach the log or the wire as text.
_OPEN = {"bold": "\ue000", "green": "\ue001", "red": "\ue002"}
_CLOSE = "\ue00f"
_STYLE_OF = {v: k for k, v in _OPEN.items()}
_LINK, _LINK_TEXT = "\ue003", "\ue004"      # _LINK url _LINK_TEXT words _CLOSE -> [a, b, "link", url]


def _split_spans(marked: str):
    """'a \\ue000b\\ue00f' -> ('a b', [[2, 3, 'bold']]). Nesting is tolerated (inner wins its range).
    A link carries its address as a fourth item: [2, 3, 'link', 'https://...']."""
    out, spans, stack = [], [], []
    n = 0
    url = None                    # collecting a link's address (never part of the text)
    for ch in marked:
        if url is not None:
            if ch == _LINK_TEXT:
                stack.append(("link", n, "".join(url))); url = None
            else:
                url.append(ch)
        elif ch == _LINK:
            url = []
        elif ch in _STYLE_OF:
            stack.append((_STYLE_OF[ch], n))
        elif ch == _CLOSE:
            if stack:
                style, start, *more = stack.pop()
                if n > start:
                    spans.append([start, n, style, *more])
        else:
            out.append(ch)
            n += 1
    return "".join(out), spans


class _StdoutGuard:
    """Stands in for sys.stdout so a stray print() from a lower layer (the build's `[gate]` /
    `[time]` lines) becomes a well-formed `log` event instead of corrupting the JSON stream."""
    def __init__(self, emit):
        self._emit = emit
        self._buf = ""
        self._lock = threading.Lock()

    def write(self, s):
        with self._lock:
            self._buf += str(s)
            while "\n" in self._buf:
                line, self._buf = self._buf.split("\n", 1)
                if line.strip():
                    self._emit({"event": "log", "text": line})
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return False


def _force_utf8(stream, **kw):
    try:
        stream.reconfigure(encoding="utf-8", errors="backslashreplace", **kw)
    except Exception:          # not a real text stream (a test double): leave it alone
        pass


def guard_stderr(ui):
    """Send stderr through the same guard as stray prints, for the length of a flow. The shell
    shows the engine's stderr as detail lines, and a Python traceback names folders on this
    computer; through the guard every line is sanitized like everything else. Returns the stream
    to put back (app._finish does)."""
    saved = sys.stderr
    sys.stderr = _StdoutGuard(ui._emit)
    return saved


class JsonUI(UI):
    in_app = True           # the flows pick the app's own wording (ui.t) instead of terminal commands

    def __init__(self, logger=None, debug=False, *, flow="", stdin=None, stdout=None):
        # The wire is UTF-8 with "\n" line ends on every platform, whatever the computer's own
        # code page is. A frozen engine ignores PYTHONUTF8 / PYTHONIOENCODING, and on Windows the
        # default (cp1252 and "\r\n") cannot even carry a character outside it (an arrow, a typographic quote).
        if stdout is None:
            _force_utf8(sys.stdout, newline="\n")
        if stdin is None:
            _force_utf8(sys.stdin)
        self._wire_out = stdout if stdout is not None else sys.stdout
        self._wire_in = stdin if stdin is not None else sys.stdin
        self._wire_lock = threading.Lock()
        self._next_id = 0
        self._meta = None
        super().__init__(logger=logger, debug=debug)
        # Never a terminal: no ANSI, no cursor tricks. Every tty-only branch in the flows falls back
        # to its plain ui.say() form, which is what we forward.
        self.in_tty = self.out_tty = self.color = False
        if stdout is None:
            sys.stdout = _StdoutGuard(self._emit)
        self._emit({"event": "hello", "flow": flow,
                    "log": getattr(logger, "path", "") if logger else ""})

    # ---- wire
    # Every event whose text a person can read and copy goes through the one sanitizer
    # (Logger.scrub: unlock code, MX5 serial, home folder, other devices' serials). The only path
    # that stays as it is on the wire is `hello.log` and `file.path`: the window never shows
    # those, it hands them to the system to reveal the file.
    _TEXT_EVENTS = ("say", "status", "prompt", "log")

    def _emit(self, obj):
        obj = {"v": PROTOCOL_VERSION, **obj}
        if obj.get("event") in self._TEXT_EVENTS and obj.get("text"):
            clean = self.scrub(obj["text"])
            if clean != obj["text"]:
                obj["text"] = clean
                obj.pop("spans", None)        # positions no longer fit the text; plain is right
        line = json.dumps(obj, ensure_ascii=False)
        with self._wire_lock:
            self._wire_out.write(line + "\n")
            self._wire_out.flush()

    # ---- styling: mark, don't colour
    def _sgr(self, s, code):
        style = {"1": "bold", "32": "green", "1;31": "red"}.get(code)
        return f"{_OPEN[style]}{s}{_CLOSE}" if style else s

    def link(self, words):
        from .app import LINKS
        return f"{_LINK}{LINKS[words]}{_LINK_TEXT}{words}{_CLOSE}"

    def saved_file(self, path, what):
        self._emit({"event": "file", "path": str(path), "what": str(what)})

    # ---- output
    def say(self, msg=""):
        text, spans = _split_spans(str(msg))
        ev = {"event": "say", "text": text}
        if spans:
            ev["spans"] = spans
        self._emit(ev)
        if self.logger:
            self.logger.write(text)

    def status(self, msg):
        self._emit({"event": "status", "text": _split_spans(str(msg))[0]})

    def _clear_status(self):
        pass

    # ---- the one-way "writing has begun" signal. app._flash_with_timer sets this attribute just
    # before the write starts; surfacing it lets the desktop shell refuse to close or kill us.
    @property
    def _flashing_started(self):
        return self.__dict__.get("_flashing", False)

    @_flashing_started.setter
    def _flashing_started(self, value):
        was = self.__dict__.get("_flashing", False)
        self.__dict__["_flashing"] = bool(value)
        if value:
            self._emit({"event": "critical", "on": True})
        elif was:
            # the check flow goes on after its write (it waits for the report): unlock Stop / Quit
            self._emit({"event": "critical", "on": False})

    # ---- input: the base class still decides; we only describe the prompt and fetch one line
    def _raw_input(self, prompt):
        self._next_id += 1
        pid = self._next_id
        meta = self._meta or {"kind": "line"}
        text = _split_spans(str(prompt))[0]
        self._emit({"event": "prompt", "id": pid, "text": text, **meta})
        while True:
            line = self._wire_in.readline()
            if line == "":
                raise AppAbort()
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError:
                continue                      # not ours; keep waiting for a well-formed answer
            if not isinstance(msg, dict):
                continue
            if msg.get("abort"):
                raise AppAbort()
            if msg.get("id") != pid:
                continue                      # a late answer to an earlier prompt: ignore
            answer = str(msg.get("answer", ""))
            if self.logger:
                self.logger.write(text + answer)
            if meta.get("kind") == "path":
                answer = _quote_for_clean_path(answer)
            return answer

    def ask_word(self, prompt, accept, *, retries=100):
        self._meta = {"kind": "word", "accept": list(accept)}
        try:
            return super().ask_word(prompt, accept, retries=retries)
        finally:
            self._meta = None

    def ask_exact(self, prompt, word):
        self._meta = {"kind": "exact", "word": word}
        try:
            return super().ask_exact(prompt, word)
        finally:
            self._meta = None

    def ask_path(self, prompt, what):
        self._meta = {"kind": "path", "what": what}
        try:
            return super().ask_path(prompt, what)
        finally:
            self._meta = None


def _quote_for_clean_path(path: str) -> str:
    """A file dialog gives a literal path. app._clean_path treats an unquoted backslash as a shell
    escape (right for a path dragged into a terminal, wrong for `C:\\Users\\...`), and leaves a
    quoted string alone — so hand it over quoted. A path that itself contains a quote character is
    escaped character by character instead, which _clean_path undoes exactly."""
    if not path:
        return path
    for q in ('"', "'"):
        if q not in path:
            return f"{q}{path}{q}"
    return "".join("\\" + ch for ch in path)
