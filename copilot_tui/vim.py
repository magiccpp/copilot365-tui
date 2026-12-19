"""A small modal (Vim-style) editing engine for the prompt box.

The engine is pure Python and knows nothing about Textual: it owns a text
buffer, a cursor, a mode and an unnamed register, and is driven with key
tokens. A token is the typed character for printable keys (``"d"``, ``"$"``,
``" "``) and the key name for everything else (``"escape"``, ``"ctrl+r"``,
``"left"``).

Supported:

* modes: insert, normal, visual (``v``), visual line (``V``)
* motions: ``h j k l``, arrows, ``0 ^ $ _``, ``w b e W B E``, ``gg G``,
  ``f F t T`` + char, ``; ,``, ``%``, all with counts
* operators: ``d c y`` with any motion or text object, ``dd cc yy``,
  ``D C Y``, ``x X s S``, ``r`` + char, ``~``, ``J``, ``p P``
* text objects: ``iw aw iW aW``, quotes (``i" a" i' a' i` a` ``) and
  brackets (``i( a( ib``, ``i[``, ``i{ iB``, ``i<`` and the ``a`` forms)
* insert entry: ``i a I A o O``
* ``u`` undo, ``Ctrl+R`` redo, ``.`` repeat last change
"""
from __future__ import annotations

INSERT = "insert"
NORMAL = "normal"
VISUAL = "visual"
VISUAL_LINE = "visual line"

_OPERATORS = "dcy"
_PAIRS = {
    "(": ("(", ")"), ")": ("(", ")"), "b": ("(", ")"),
    "[": ("[", "]"), "]": ("[", "]"),
    "{": ("{", "}"), "}": ("{", "}"), "B": ("{", "}"),
    "<": ("<", ">"), ">": ("<", ">"),
}
_QUOTES = "\"'`"
_KEY_ALIASES = {
    "left": "h", "right": "l", "up": "k", "down": "j",
    "home": "0", "end": "$", "backspace": "h", " ": "l",
    "delete": "x",
}
_SINGLE_MOTIONS = set("hjkl0^$_wbeWBEG;,%")
_INCOMPLETE = object()


def _char_class(ch: str, big: bool) -> int:
    if ch.isspace():
        return 0
    if big or ch.isalnum() or ch == "_":
        return 1
    return 2


class VimEngine:
    def __init__(self, text: str = "", start_mode: str = INSERT) -> None:
        self.lines: list[str] = [""]
        self.row = 0
        self.col = 0
        self.mode = start_mode
        self.register: tuple[str, bool] = ("", False)  # (text, linewise)
        self.anchor: tuple[int, int] | None = None
        self._undo: list[tuple[list[str], int, int]] = []
        self._redo: list[tuple[list[str], int, int]] = []
        self._pending: list[str] = []
        self._last_change: list[str] | None = None
        self._recording: list[str] | None = None
        self._record_always = False
        self._insert_base: str | None = None
        self._last_find: tuple[str, str] | None = None
        self._replaying = False
        self.load(text)

    # ------------------------------------------------------------------ state
    @property
    def text(self) -> str:
        return "\n".join(self.lines)

    @property
    def cursor(self) -> tuple[int, int]:
        return (self.row, self.col)

    @property
    def pending(self) -> str:
        return "".join(self._pending)

    def load(self, text: str, cursor: tuple[int, int] | None = None) -> None:
        """Replace the buffer (e.g. after an edit made outside the engine)."""
        self.lines = text.split("\n") or [""]
        if cursor is not None:
            self.row, self.col = cursor
        self._clamp()

    def set_cursor(self, cursor: tuple[int, int]) -> None:
        self.row, self.col = cursor
        self._clamp()

    def reset(self, mode: str = INSERT) -> None:
        """Forget everything about the current buffer (after a prompt is sent)."""
        self.lines = [""]
        self.row = self.col = 0
        self.mode = mode
        self.anchor = None
        self._undo.clear()
        self._redo.clear()
        self._pending.clear()
        self._recording = None
        self._insert_base = None

    def selection(self) -> tuple[tuple[int, int], tuple[int, int]] | None:
        """Visual selection as (start, end) with an exclusive end, or None."""
        if self.mode not in (VISUAL, VISUAL_LINE) or self.anchor is None:
            return None
        a, b = sorted([self.anchor, (self.row, self.col)])
        if self.mode == VISUAL_LINE:
            return (a[0], 0), (b[0], len(self.lines[b[0]]))
        return a, (b[0], min(b[1] + 1, len(self.lines[b[0]])))

    # ---------------------------------------------------------------- helpers
    def _max_col(self, row: int | None = None) -> int:
        line = self.lines[self.row if row is None else row]
        if self.mode == INSERT:
            return len(line)
        return max(len(line) - 1, 0)

    def _clamp(self) -> None:
        self.row = max(0, min(self.row, len(self.lines) - 1))
        self.col = max(0, min(self.col, self._max_col()))

    def _off(self, row: int, col: int) -> int:
        return sum(len(line) + 1 for line in self.lines[:row]) + col

    def _pos(self, off: int) -> tuple[int, int]:
        off = max(0, off)
        for row, line in enumerate(self.lines):
            if off <= len(line):
                return row, off
            off -= len(line) + 1
        return len(self.lines) - 1, len(self.lines[-1])

    def _first_nonblank(self, row: int) -> int:
        line = self.lines[row]
        return len(line) - len(line.lstrip())

    def _snap(self) -> None:
        self._undo.append((list(self.lines), self.row, self.col))
        del self._undo[:-200]
        self._redo.clear()

    def _set_text(self, text: str) -> None:
        self.lines = text.split("\n") or [""]

    # ----------------------------------------------------------------- insert
    def _enter_insert(self, tokens: list[str] | None, *, changed: bool) -> None:
        """Switch to insert mode. ``changed`` = the command already edited text."""
        if not changed:
            self._snap()
        self.mode = INSERT
        self.anchor = None
        self._insert_base = self.text
        if not self._replaying:
            self._recording = None if tokens is None else list(tokens)
            self._record_always = changed

    def record_insert(self, token: str) -> None:
        """Note a key the host widget handled itself while in insert mode."""
        if self._recording is not None:
            self._recording.append(token)

    def leave_insert(self) -> None:
        """Escape from insert mode. Call after syncing the buffer via load()."""
        if self.mode != INSERT:
            return
        dirty = self._insert_base is not None and self.text != self._insert_base
        if self._undo and self._undo[-1][0] == self.lines:
            self._undo.pop()
        if self._recording is not None and (dirty or self._record_always):
            self._last_change = self._recording + ["escape"]
        self._recording = None
        self._insert_base = None
        self.mode = NORMAL
        self.col = max(self.col - 1, 0)
        self._clamp()

    def _insert_token(self, token: str) -> None:
        """Apply an insert-mode key inside the engine (used by ``.`` replay)."""
        line = self.lines[self.row]
        if token == "escape":
            self.leave_insert()
        elif token in ("ctrl+j", "shift+enter", "enter"):
            self.lines[self.row:self.row + 1] = [line[:self.col], line[self.col:]]
            self.row += 1
            self.col = 0
        elif token == "backspace":
            if self.col > 0:
                self.lines[self.row] = line[:self.col - 1] + line[self.col:]
                self.col -= 1
            elif self.row > 0:
                prev = self.lines[self.row - 1]
                self.lines[self.row - 1:self.row + 1] = [prev + line]
                self.row -= 1
                self.col = len(prev)
        elif token == "delete":
            if self.col < len(line):
                self.lines[self.row] = line[:self.col] + line[self.col + 1:]
        elif token == "left":
            self.col = max(self.col - 1, 0)
        elif token == "right":
            self.col = min(self.col + 1, len(line))
        elif token in ("up", "down"):
            self.row = max(0, min(self.row + (1 if token == "down" else -1), len(self.lines) - 1))
            self.col = min(self.col, len(self.lines[self.row]))
        elif token == "home":
            self.col = 0
        elif token == "end":
            self.col = len(line)
        elif len(token) == 1 or token == "tab":
            text = "\t" if token == "tab" else token
            self.lines[self.row] = line[:self.col] + text + line[self.col:]
            self.col += len(text)

    # ------------------------------------------------------------------- feed
    def feed(self, token: str) -> bool:
        """Handle one key in normal/visual mode. Returns False if not consumed."""
        if self.mode == INSERT:
            self._insert_token(token)
            return True
        if token == "escape":
            if self._pending:
                self._pending.clear()
                return True
            if self.mode in (VISUAL, VISUAL_LINE):
                self._leave_visual()
                return True
            return False
        if len(token) != 1 and token not in _KEY_ALIASES and token != "ctrl+r":
            if not self._pending:
                return False  # app-level key (ctrl+n, ctrl+q, tab, ...)
            self._pending.clear()
            return True
        self._pending.append(token)
        tokens = list(self._pending)
        result = self._run(tokens)
        if result is not _INCOMPLETE:
            self._pending.clear()
        if self.mode != INSERT:
            self._clamp()
        return True

    def _leave_visual(self) -> None:
        self.mode = NORMAL
        self.anchor = None
        self._clamp()

    # ---------------------------------------------------------------- parsing
    @staticmethod
    def _read_count(tokens: list[str], i: int) -> tuple[int | None, int]:
        digits = ""
        while i < len(tokens) and tokens[i].isdigit() and (digits or tokens[i] != "0"):
            digits += tokens[i]
            i += 1
        return (int(digits) if digits else None), i

    def _parse_motion(self, tokens: list[str], i: int):
        """Return (name, arg), None for 'not a motion', or _INCOMPLETE."""
        token = _KEY_ALIASES.get(tokens[i], tokens[i])
        rest = len(tokens) - i - 1
        if token == "x":  # the delete-key alias is a command, not a motion
            return None
        if token in "fFtT":
            if rest == 0:
                return _INCOMPLETE
            return (token, tokens[i + 1]) if len(tokens[i + 1]) == 1 else None
        if token == "g":
            if rest == 0:
                return _INCOMPLETE
            return ("gg", None) if tokens[i + 1] == "g" else None
        if token in _SINGLE_MOTIONS and rest == 0:
            return (token, None)
        return None

    def _run(self, tokens: list[str]):
        count1, i = self._read_count(tokens, 0)
        if i >= len(tokens):
            return _INCOMPLETE
        token = tokens[i]
        visual = self.mode in (VISUAL, VISUAL_LINE)

        if visual:
            return self._run_visual(tokens, i, count1)

        if token in _OPERATORS:
            count2, j = self._read_count(tokens, i + 1)
            if j >= len(tokens):
                return _INCOMPLETE
            count = (count1 or 1) * (count2 or 1)
            has_count = count1 is not None or count2 is not None
            nxt = tokens[j]
            if nxt == token:
                last = min(self.row + count - 1, len(self.lines) - 1)
                return self._operate(token, (self.row, 0), (last, 0), True, False, tokens)
            if nxt in "ia":
                if j + 1 >= len(tokens):
                    return _INCOMPLETE
                span = self._text_object(nxt, tokens[j + 1], count)
                if span is None:
                    return None
                start, end = span
                return self._operate(token, self._pos(start), self._pos(end), False, False, tokens)
            motion = self._parse_motion(tokens, j)
            if motion is _INCOMPLETE or motion is None:
                return motion
            name, arg = motion
            if token == "c" and name in "wW" and not self.lines[self.row][self.col:self.col + 1].isspace() \
                    and self.lines[self.row]:
                name = "e" if name == "w" else "E"  # cw behaves like ce on a word
            target = self._motion(name, arg, count, has_count, for_op=True)
            if target is None:
                return None
            row, col, linewise, inclusive = target
            return self._operate(token, (self.row, self.col), (row, col), linewise, inclusive, tokens)

        motion = self._parse_motion(tokens, i)
        if motion is _INCOMPLETE:
            return _INCOMPLETE
        if motion is not None:
            target = self._motion(motion[0], motion[1], count1 or 1, count1 is not None, for_op=False)
            if target is not None:
                self.row, self.col = target[0], target[1]
            return None
        if token == "r":
            if i + 1 >= len(tokens):
                return _INCOMPLETE
            return self._replace_char(tokens[i + 1], count1 or 1, tokens)
        if len(tokens) - i > 1:
            return None
        return self._simple(_KEY_ALIASES.get(token, token), count1 or 1, tokens)

    # ---------------------------------------------------------------- motions
    def _word_motion(self, name: str, count: int, for_op: bool) -> tuple[int, int]:
        text = self.text
        n = len(text)
        big = name.isupper()
        i = start = self._off(self.row, self.col)
        cls = lambda k: _char_class(text[k], big)  # noqa: E731
        for _ in range(count):
            if name in "wW":
                if i < n and cls(i):
                    c = cls(i)
                    while i < n and cls(i) == c:
                        i += 1
                while i < n and cls(i) == 0:
                    # an empty line counts as a word
                    if text[i] == "\n" and i + 1 < n and text[i + 1] == "\n":
                        i += 1
                        break
                    i += 1
            elif name in "bB":
                i -= 1
                while i > 0 and cls(i) == 0:
                    i -= 1
                if i <= 0:
                    i = 0
                    break
                c = cls(i)
                while i > 0 and cls(i - 1) == c:
                    i -= 1
            else:  # e / E
                i += 1
                while i < n and cls(i) == 0:
                    i += 1
                if i >= n:
                    i = max(n - 1, 0)
                    break
                c = cls(i)
                while i + 1 < n and cls(i + 1) == c:
                    i += 1
        if name in "wW" and for_op and "\n" in text[start:i]:
            # dw on the last word of a line does not join the next line
            i = start + text[start:i].rindex("\n")
        return self._pos(min(i, n))

    def _find(self, kind: str, char: str, count: int, repeat: bool = False) -> int | None:
        line = self.lines[self.row]
        col = self.col
        for step in range(count):
            if kind in "ft":
                begin = col + 1 + (1 if repeat and kind == "t" and step == 0 and line[col + 1:col + 2] == char else 0)
                col = line.find(char, begin)
            else:
                end = col - (1 if repeat and kind == "T" and step == 0 and col > 0 and line[col - 1] == char else 0)
                col = line.rfind(char, 0, max(end, 0))
            if col < 0:
                return None
        if kind == "t":
            col -= 1
        elif kind == "T":
            col += 1
        return col

    def _match_bracket(self) -> tuple[int, int] | None:
        text = self.text
        i = self._off(self.row, self.col)
        line_end = i + len(self.lines[self.row]) - self.col
        while i < line_end and text[i] not in "()[]{}":
            i += 1
        if i >= line_end:
            return None
        ch = text[i]
        opener, closer = _PAIRS[ch]
        step = 1 if ch == opener else -1
        depth = 0
        while 0 <= i < len(text):
            if text[i] == (opener if step == 1 else closer):
                depth += 1
            elif text[i] == (closer if step == 1 else opener):
                depth -= 1
                if depth == 0:
                    return self._pos(i)
            i += step
        return None

    def _motion(self, name: str, arg: str | None, count: int, has_count: bool, for_op: bool):
        """Return (row, col, linewise, inclusive) or None if the motion fails."""
        row, col = self.row, self.col
        line = self.lines[row]
        last_row = len(self.lines) - 1
        if name == "h":
            return row, max(col - count, 0), False, False
        if name == "l":
            limit = len(line) if for_op else max(len(line) - 1, 0)
            return row, min(col + count, limit), False, False
        if name in "jk":
            new = max(0, min(row + (count if name == "j" else -count), last_row))
            if new == row and for_op:
                return None
            return new, min(col, max(len(self.lines[new]) - 1, 0)), True, False
        if name == "0":
            return row, 0, False, False
        if name == "^":
            return row, self._first_nonblank(row), False, False
        if name == "_":
            new = min(row + count - 1, last_row)
            return new, self._first_nonblank(new), True, False
        if name == "$":
            new = min(row + count - 1, last_row)
            return new, max(len(self.lines[new]) - 1, 0), False, True
        if name in "wWbB":
            r, c = self._word_motion(name, count, for_op)
            return r, c, False, False
        if name in "eE":
            r, c = self._word_motion(name, count, for_op)
            return r, c, False, True
        if name in ("G", "gg"):
            new = min(count - 1, last_row) if has_count else (last_row if name == "G" else 0)
            return new, self._first_nonblank(new), True, False
        if name == "%":
            match = self._match_bracket()
            return None if match is None else (match[0], match[1], False, True)
        repeat = name in ";,"
        if repeat:
            if self._last_find is None:
                return None
            kind, arg = self._last_find
            if name == ",":
                kind = kind.swapcase()
        else:
            kind = name
            self._last_find = (kind, arg or "")
        found = self._find(kind, arg or "", count, repeat)
        if found is None:
            return None
        return row, found, False, kind in "ft"

    # ----------------------------------------------------------- text objects
    def _text_object(self, scope: str, kind: str, count: int = 1) -> tuple[int, int] | None:
        """Return flat (start, end) offsets, end exclusive."""
        text = self.text
        cur = self._off(self.row, self.col)
        line_start = self._off(self.row, 0)
        line_end = line_start + len(self.lines[self.row])
        if kind in "wW":
            if line_start == line_end:
                return None
            big = kind == "W"
            cur = min(cur, line_end - 1)
            cls = _char_class(text[cur], big)
            a = b = cur
            while a > line_start and _char_class(text[a - 1], big) == cls:
                a -= 1
            while b + 1 < line_end and _char_class(text[b + 1], big) == cls:
                b += 1
            b += 1
            if scope == "a" and cls != 0:
                end = b
                while end < line_end and text[end].isspace():
                    end += 1
                if end == b:  # no trailing blanks: take leading ones
                    while a > line_start and text[a - 1].isspace():
                        a -= 1
                b = end
            elif scope == "a" and b < line_end:  # on blanks: include the next word
                nxt = _char_class(text[b], big)
                while b < line_end and _char_class(text[b], big) == nxt:
                    b += 1
            return a, b
        if kind in _QUOTES:
            line = self.lines[self.row]
            marks = [k for k, ch in enumerate(line) if ch == kind]
            pairs = list(zip(marks[0::2], marks[1::2]))
            chosen = next((p for p in pairs if p[0] <= self.col <= p[1]), None) \
                or next((p for p in pairs if p[0] > self.col), None)
            if chosen is None:
                return None
            a, b = chosen
            if scope == "i":
                return line_start + a + 1, line_start + b
            end = b + 1
            while end < len(line) and line[end] == " ":
                end += 1
            return line_start + a, line_start + end
        if kind in _PAIRS:
            if not text:
                return None
            opener, closer = _PAIRS[kind]
            depth = 0
            a = cur = min(cur, len(text) - 1)
            while a >= 0:
                if text[a] == closer and a != cur:
                    depth += 1
                elif text[a] == opener:
                    if depth == 0:
                        break
                    depth -= 1
                a -= 1
            if a < 0:
                return None
            depth = 0
            b = a
            while b < len(text):
                if text[b] == opener:
                    depth += 1
                elif text[b] == closer:
                    depth -= 1
                    if depth == 0:
                        break
                b += 1
            if b >= len(text):
                return None
            return (a + 1, b) if scope == "i" else (a, b + 1)
        return None

    # -------------------------------------------------------------- operators
    def _operate(self, op, start, end, linewise, inclusive, tokens):
        if linewise:
            r1, r2 = sorted((start[0], end[0]))
            self.register = ("\n".join(self.lines[r1:r2 + 1]), True)
            if op == "y":
                self.row, self.col = r1, min(self.col, max(len(self.lines[r1]) - 1, 0))
                return None
            self._snap()
            if op == "d":
                del self.lines[r1:r2 + 1]
                if not self.lines:
                    self.lines = [""]
                self.row = min(r1, len(self.lines) - 1)
                self.col = self._first_nonblank(self.row)
                self._changed(tokens)
            else:
                self.lines[r1:r2 + 1] = [""]
                self.row, self.col = r1, 0
                self._enter_insert(tokens, changed=True)
            return None
        a, b = sorted((self._off(*start), self._off(*end)))
        if inclusive:
            b += 1
        text = self.text
        b = min(b, len(text))
        self.register = (text[a:b], False)
        if op == "y":
            self.row, self.col = self._pos(a)
            return None
        self._snap()
        self._set_text(text[:a] + text[b:])
        self.row, self.col = self._pos(a)
        if op == "c":
            self._enter_insert(tokens, changed=True)
        else:
            self._changed(tokens)
        return None

    def _changed(self, tokens: list[str] | None) -> None:
        if tokens is not None and not self._replaying:
            self._last_change = list(tokens)

    def _replace_char(self, char: str, count: int, tokens: list[str]):
        line = self.lines[self.row]
        if len(char) != 1 or self.col + count > len(line):
            return None
        self._snap()
        self.lines[self.row] = line[:self.col] + char * count + line[self.col + count:]
        self.col += count - 1
        self._changed(tokens)
        return None

    def _paste(self, before: bool, count: int, tokens: list[str]) -> None:
        text, linewise = self.register
        if not text and not linewise:
            return
        self._snap()
        if linewise:
            new = text.split("\n") * count
            at = self.row if before else self.row + 1
            self.lines[at:at] = new
            self.row, self.col = at, self._first_nonblank(at)
        else:
            flat = self.text
            off = self._off(self.row, self.col)
            if not before and self.lines[self.row]:
                off += 1
            chunk = text * count
            self._set_text(flat[:off] + chunk + flat[off:])
            self.row, self.col = self._pos(off + len(chunk) - 1)
        self._changed(tokens)

    def _simple(self, token: str, count: int, tokens: list[str]):
        line = self.lines[self.row]
        if token in "xX":
            a, b = (self.col, min(self.col + count, len(line))) if token == "x" \
                else (max(self.col - count, 0), self.col)
            if a == b:
                return None
            self._snap()
            self.register = (line[a:b], False)
            self.lines[self.row] = line[:a] + line[b:]
            self.col = a
            self._changed(tokens)
        elif token in "DC":
            self._snap()
            self.register = (line[self.col:], False)
            self.lines[self.row] = line[:self.col]
            if token == "C":
                self._enter_insert(tokens, changed=True)
            else:
                self._changed(tokens)
        elif token == "Y":
            last = min(self.row + count - 1, len(self.lines) - 1)
            self.register = ("\n".join(self.lines[self.row:last + 1]), True)
        elif token == "s":
            self._snap()
            end = min(self.col + count, len(line))
            self.register = (line[self.col:end], False)
            self.lines[self.row] = line[:self.col] + line[end:]
            self._enter_insert(tokens, changed=True)
        elif token == "S":
            self._snap()
            self.register = (line, True)
            self.lines[self.row] = ""
            self.col = 0
            self._enter_insert(tokens, changed=True)
        elif token == "i":
            self._enter_insert(tokens, changed=False)
        elif token == "a":
            self._enter_insert(tokens, changed=False)
            self.col = min(self.col + 1, len(line))
        elif token == "I":
            self._enter_insert(tokens, changed=False)
            self.col = self._first_nonblank(self.row)
        elif token == "A":
            self._enter_insert(tokens, changed=False)
            self.col = len(line)
        elif token in "oO":
            self._snap()
            at = self.row + 1 if token == "o" else self.row
            self.lines.insert(at, "")
            self.row, self.col = at, 0
            self._enter_insert(tokens, changed=True)
        elif token in "pP":
            self._paste(token == "P", count, tokens)
        elif token == "u":
            if self._undo:
                self._redo.append((list(self.lines), self.row, self.col))
                self.lines, self.row, self.col = self._undo.pop()
        elif token == "ctrl+r":
            if self._redo:
                self._undo.append((list(self.lines), self.row, self.col))
                self.lines, self.row, self.col = self._redo.pop()
        elif token == "~":
            end = min(self.col + count, len(line))
            if end == self.col:
                return None
            self._snap()
            self.lines[self.row] = line[:self.col] + line[self.col:end].swapcase() + line[end:]
            self.col = end
            self._changed(tokens)
        elif token == "J":
            joins = max(count - 1, 1)
            if self.row >= len(self.lines) - 1:
                return None
            self._snap()
            for _ in range(joins):
                if self.row >= len(self.lines) - 1:
                    break
                left = self.lines[self.row].rstrip()
                right = self.lines[self.row + 1].lstrip()
                self.col = len(left)
                self.lines[self.row:self.row + 2] = [left + (" " if left and right else "") + right]
            self._changed(tokens)
        elif token == "v":
            self.mode, self.anchor = VISUAL, (self.row, self.col)
        elif token == "V":
            self.mode, self.anchor = VISUAL_LINE, (self.row, self.col)
        elif token == ".":
            self._repeat()
        return None

    def _repeat(self) -> None:
        if not self._last_change:
            return
        self._replaying = True
        try:
            pending: list[str] = []
            for token in self._last_change:
                if self.mode == INSERT:
                    self._insert_token(token)
                else:
                    pending.append(token)
                    if self._run(list(pending)) is not _INCOMPLETE:
                        pending.clear()
                    if self.mode != INSERT:
                        self._clamp()
        finally:
            self._replaying = False
            if self.mode == INSERT:  # incomplete recording; never leave insert stuck
                self.leave_insert()

    # ----------------------------------------------------------------- visual
    def _run_visual(self, tokens: list[str], i: int, count1: int | None):
        token = tokens[i]
        count = count1 or 1
        if token in "ia" and self.mode == VISUAL:
            if i + 1 >= len(tokens):
                return _INCOMPLETE
            span = self._text_object(token, tokens[i + 1], count)
            if span is not None and span[1] > span[0]:
                self.anchor = self._pos(span[0])
                self.row, self.col = self._pos(span[1] - 1)
            return None
        motion = self._parse_motion(tokens, i)
        if motion is _INCOMPLETE:
            return _INCOMPLETE
        if motion is not None:
            target = self._motion(motion[0], motion[1], count, count1 is not None, for_op=False)
            if target is not None:
                self.row, self.col = target[0], target[1]
            return None
        if len(tokens) - i > 1:
            return None
        token = _KEY_ALIASES.get(token, token)
        if token == "o" and self.anchor is not None:
            self.anchor, (self.row, self.col) = (self.row, self.col), self.anchor
            return None
        if token in "vV":
            new_mode = VISUAL if token == "v" else VISUAL_LINE
            if new_mode == self.mode:
                self._leave_visual()
            else:
                self.mode = new_mode
            return None
        if token not in "dxycsDXYCSpP~J":
            return None
        span = self.selection()
        if span is None:
            return None
        (r1, c1), (r2, c2) = span
        linewise = self.mode == VISUAL_LINE or token in "DXYCS"
        self.mode, self.anchor = NORMAL, None
        if token == "J":
            self.row = r1
            return self._simple("J", r2 - r1 + 1, None)
        if token == "~":
            self._snap()
            a, b = self._off(r1, c1), self._off(r2, c2)
            text = self.text
            self._set_text(text[:a] + text[a:b].swapcase() + text[b:])
            self.row, self.col = r1, c1
            return None
        if token in "pP":
            text = self.register[0]
            if not text:
                return None
            self._snap()
            if linewise:
                self.lines[r1:r2 + 1] = text.split("\n")
                self.row, self.col = r1, self._first_nonblank(r1)
            else:
                a, b = self._off(r1, c1), self._off(r2, c2)
                flat = self.text
                self._set_text(flat[:a] + text + flat[b:])
                self.row, self.col = self._pos(a + len(text) - 1)
            return None
        op = {"x": "d", "X": "d", "D": "d", "Y": "y", "s": "c", "S": "c", "C": "c"}.get(token, token)
        self.row, self.col = r1, c1
        return self._operate(op, (r1, c1), (r2, c2), linewise, False, None)
