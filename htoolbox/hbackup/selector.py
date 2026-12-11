# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""A keyboard-driven multi-select of stacked lists, drawn with Rich on the alternate screen."""

from __future__ import annotations

import os
import re
import select
import sys
import termios
import time
import tty
from collections.abc import Callable
from dataclasses import dataclass
from typing import Self

from rich.cells import cell_len
from rich.console import Console, Group
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text


@dataclass
class Choice:
    # One table row, or a function giving it when drawn (for values that load later).
    cells: list[str | Text] | Callable[[], list[str | Text]]
    selected: bool = False
    disabled: str | None = None  # why it cannot be selected
    # A group row: the indices of the rows it stands for. Its checkbox shows
    # their state ([x] all, [~] some, [ ] none) and toggles them together.
    children: list[int] | None = None
    # Set (by the refresh hook) while another row's selection includes this
    # one: the name of that row. Such a row is greyed out and not toggled, but
    # a quick double press of space splits it out on its own (`split`).
    implied: str | None = None
    split: bool = False
    # Also only while implied: left out of the including row, and not taken on
    # its own either (toggled with "e").
    excluded: bool = False

    @property
    def on(self) -> bool:
        """Whether this row is taken: selected, or included by another one."""
        return (bool(self.implied) and not self.excluded) or self.selected


@dataclass
class Section:
    title: str
    headers: list[str]
    choices: list[Choice]
    focus: int = 0  # remembered when the cursor is in another section
    top: int = 0  # first visible row

    def enabled(self) -> list[int]:
        """Selectable rows; group rows are never selected themselves."""
        return [
            i
            for i, c in enumerate(self.choices)
            if c.children is None and not c.disabled
        ]

    def free(self) -> list[int]:
        """Rows that can be toggled now: enabled and not included by another."""
        return [i for i in self.enabled() if not self.choices[i].implied]

    def kids(self, c: Choice) -> list[int]:
        return [k for k in c.children or [] if not self.choices[k].disabled]

    def selected(self) -> list[int]:
        """Rows taken on their own: selected, or split out of the one including them."""
        return [
            i
            for i in self.enabled()
            if (
                self.choices[i].split
                if self.choices[i].implied
                else self.choices[i].selected
            )
        ]


_SEQUENCES = {
    "\x1b[A": "up",
    "\x1bOA": "up",
    "\x1b[B": "down",
    "\x1bOB": "down",
    "\x1b[C": "right",
    "\x1bOC": "right",
    "\x1b[D": "left",
    "\x1bOD": "left",
    "\x1b[Z": "backtab",
    "\x1b[5~": "pgup",
    "\x1b[6~": "pgdn",
    "\x1b[H": "home",
    "\x1bOH": "home",
    "\x1b[1~": "home",
    "\x1b[7~": "home",
    "\x1b[F": "end",
    "\x1bOF": "end",
    "\x1b[4~": "end",
    "\x1b[8~": "end",
}
_CHARS = {"\r": "enter", "\n": "enter", " ": "space", "\t": "tab", "\x03": "ctrl-c"}
_ESC_RE = re.compile(rb"\x1b(\[[0-9;?]*[ -/]*[@-~]|O.)")


class _KeyReader:
    def __init__(self, fd: int):
        self.fd = fd
        self.buf = b""

    def _fill(self, timeout: float) -> bool:
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if ready:
            self.buf += os.read(self.fd, 1024)
        return bool(ready)

    def read(self, timeout: float) -> str | None:
        """The next key name, or None when nothing was typed within <timeout>."""
        if not self.buf and not self._fill(timeout):
            return None
        if self.buf.startswith(b"\x1b"):
            if len(self.buf) == 1:
                self._fill(0.05)  # a lone ESC, or the start of a sequence
            m = _ESC_RE.match(self.buf)
            if m:
                self.buf = self.buf[m.end() :]
                return _SEQUENCES.get(m.group(0).decode("latin-1"), "unknown")
            self.buf = self.buf[1:]
            return "esc"
        ch = self.buf[:1].decode("latin-1")
        self.buf = self.buf[1:]
        return _CHARS.get(ch, ch)


class Selector:
    """Pick any number of rows in each stacked section, then follow what happens.

    Use it as a context manager: it owns the terminal (alternate screen, keys
    read one by one, Ctrl-C delivered as a key) until the block ends. select()
    returns, per section, the indices of the selected rows, or None when the
    user cancels. follow() keeps the lists on screen, frozen, with a panel
    below them (e.g. progress) until that is done and a key is pressed. <details>(section, row) gives the lines shown for the
    focused row; <status>() gives a summary for the header and, when accepting
    is not possible yet, the reason. The screen is redrawn whenever <live>()
    returns something new, e.g. when background results arrive.
    """

    def __init__(
        self,
        sections: list[Section],
        title: str,
        details: Callable[[int, int], list[str]],
        status: Callable[[], tuple[str, str | None]],
        console: Console | None = None,
        live: Callable[[], object] | None = None,
        refresh: Callable[[], None] | None = None,
    ):
        self.sections = sections
        self.title = title
        self.details = details
        self.status = status
        self.live = live or (lambda: None)
        # Recomputes the rows' `implied` after every change of selection.
        self.refresh = refresh or (lambda: None)
        self.console = console or Console()
        self.sec = next((i for i, s in enumerate(sections) if s.choices), 0)
        self.message = ""
        self.frozen = False  # following: no cursor, no edits
        # Focus can also be in the details pane, below the lists, to scroll it.
        self.in_details = False
        self.detail_top = 0  # first line shown
        self._detail_of: tuple[int, int] | None = None  # the row it describes
        self._detail_max = 0  # largest useful detail_top
        self._detail_shown = 1  # lines in view (a page)
        self.panel: Callable[[int], tuple[object, int]] | None = None
        self.done: Callable[[], bool] = lambda: False
        for s in sections:
            for c in s.choices:
                if c.disabled:
                    c.selected = False
        self.refresh()

    # --- state ---------------------------------------------------------------

    @property
    def cur(self) -> Section:
        return self.sections[self.sec]

    def _step(self, delta: int) -> None:
        """Move one row, crossing into the next or previous non-empty section."""
        s = self.cur
        target = s.focus + delta
        if 0 <= target < len(s.choices):
            s.focus = target
            return
        stop = len(self.sections) if delta > 0 else -1
        for j in range(self.sec + delta, stop, delta):
            if self.sections[j].choices:
                self.sec = j
                self.cur.focus = 0 if delta > 0 else len(self.cur.choices) - 1
                return
        if delta > 0 and not self.frozen:
            self.in_details = True  # down past the last row: into the details

    def _edge(self, last: bool) -> bool:
        """Whether the cursor is in the last (or first) non-empty section."""
        filled = [j for j, x in enumerate(self.sections) if x.choices]
        return bool(filled) and self.sec == (filled[-1] if last else filled[0])

    def _details_key(self, key: str) -> str | None:
        """Keys while the details pane has focus: scroll it, or leave it."""
        page = max(1, self._detail_shown - 1)  # one line of overlap
        if key in ("up", "k"):
            if self.detail_top > 0:
                self.detail_top -= 1
            else:
                self.in_details = False  # up at the top: back to the lists
        elif key in ("down", "j"):
            self.detail_top = min(self._detail_max, self.detail_top + 1)
        elif key == "pgup":
            self.detail_top = max(0, self.detail_top - page)
        elif key == "pgdn":
            self.detail_top = min(self._detail_max, self.detail_top + page)
        elif key in ("home", "g"):
            self.detail_top = 0
        elif key in ("end", "G"):
            self.detail_top = self._detail_max
        elif key in ("tab", "right", "l"):
            self.in_details = False
            self.sec = next((j for j, x in enumerate(self.sections) if x.choices), 0)
        elif key in ("backtab", "left", "h"):
            self.in_details = False
        elif key == "enter":
            _, problem = self.status()
            if problem is None:
                return "accept"
            self.message = f"{problem} (q to quit)"
        elif key in ("q", "esc", "ctrl-c"):
            return "cancel"
        else:
            self.message = (
                "In the details: ↑↓ PgUp PgDn Home End scroll; tab, or ↑ at the top,"
                " goes back to the lists."
            )
        return None

    def _switch(self, delta: int) -> None:
        """Jump to the next or previous non-empty section, wrapping around."""
        n = len(self.sections)
        for k in range(1, n + 1):
            j = (self.sec + delta * k) % n
            if self.sections[j].choices:
                self.sec = j
                return

    def _handle(self, key: str, pages: list[int]) -> str | None:
        result = self._handle_key(key, pages)
        self.refresh()
        return result

    def _handle_key(self, key: str, pages: list[int]) -> str | None:
        s = self.cur
        page = max(1, pages[self.sec] - 1)
        last = len(s.choices) - 1
        self.message = ""
        if self.in_details:
            return self._details_key(key)
        if key in ("up", "k"):
            self._step(-1)
        elif key in ("down", "j"):
            self._step(1)
        elif key in ("tab", "right", "l"):
            if self._edge(last=True):
                self.in_details = True  # lists, then the details, then around
            else:
                self._switch(1)
        elif key in ("backtab", "left", "h"):
            if self._edge(last=False):
                self.in_details = True
            else:
                self._switch(-1)
        elif key == "pgup":
            s.focus = max(0, s.focus - page)
        elif key == "pgdn":
            s.focus = min(last, s.focus + page)
        elif key in ("home", "g"):
            s.focus = 0
        elif key in ("end", "G"):
            s.focus = last
        elif key in ("space", "x"):
            c = s.choices[s.focus]
            if c.children is not None:
                kids = [k for k in s.kids(c) if not s.choices[k].implied]
                if not kids:
                    self.message = "Nothing in this group can be toggled."
                else:
                    value = not all(s.choices[k].selected for k in kids)
                    for k in kids:
                        s.choices[k].selected = value
                    what = "Selected" if value else "Deselected"
                    self.message = f"{what} {len(kids)} rows in the group."
            elif c.disabled:
                self.message = f"Unavailable: {c.disabled}"
            elif c.implied:
                if c.excluded:
                    self.message = (
                        f"Excluded from {c.implied}. Press e to include it again."
                    )
                elif c.split:
                    self.message = (
                        f"Split out of {c.implied}. Press s to merge it back."
                    )
                else:
                    self.message = (
                        f"Included in {c.implied}. Press s to split it out on its"
                        " own, or e to exclude it."
                    )
            else:
                c.selected = not c.selected
        elif key == "s":
            c = s.choices[s.focus]
            if c.children is None and c.implied and not c.disabled:
                c.split = not c.split
                c.excluded = False
                self.message = (
                    f"Split out of {c.implied}: on its own now."
                    if c.split
                    else f"Merged back into {c.implied}."
                )
            else:
                self.message = (
                    "Only a row inside a selected one can be split out;"
                    " select this one with space instead."
                )
        elif key == "e":
            c = s.choices[s.focus]
            if c.children is None and c.implied and not c.disabled:
                c.excluded = not c.excluded
                c.split = False
                self.message = (
                    f"Excluded from {c.implied}: not backed up."
                    if c.excluded
                    else f"Included in {c.implied} again."
                )
            else:
                self.message = (
                    "Only a row inside a selected one can be excluded;"
                    " deselect this one instead."
                )
        elif key == "a":
            free = s.free()
            value = not all(s.choices[i].selected for i in free)
            # Every row, included ones too, so none comes back selected later.
            for i in s.enabled():
                s.choices[i].selected = value
            what = "Selected" if value else "Deselected"
            self.message = f"{what} all {s.title.lower()}."
        elif key == "i":
            for i in s.free():
                s.choices[i].selected = not s.choices[i].selected
            self.message = f"Inverted the {s.title.lower()}."
        elif key == "enter":
            _, problem = self.status()
            if problem is None:
                return "accept"
            self.message = f"{problem} (q to quit)"
        elif key in ("q", "esc", "ctrl-c"):
            return "cancel"
        return None

    # --- drawing -------------------------------------------------------------

    def _help(self) -> Text:
        if self.frozen:
            parts = [("any key", "close")] if self.done() else [("q q", "abort")]
            text = Text()
            for key, what in parts:
                text.append(f" {key} ", style="bold reverse")
                text.append(f" {what}  ", style="dim")
            return text
        if self.in_details:
            parts = [
                ("↑↓ PgUp PgDn", "scroll details"),
                ("tab", "back to lists"),
                ("enter", "run"),
                ("q", "quit"),
            ]
            text = Text()
            for key, what in parts:
                text.append(f" {key} ", style="bold reverse")
                text.append(f" {what}  ", style="dim")
            return text
        parts = [
            ("↑↓", "move"),
            ("tab", "other list"),
            ("space", "toggle"),
            ("s", "split out"),
            ("e", "exclude"),
            ("a", "all/none"),
            ("i", "invert"),
            ("enter", "run"),
            ("q", "quit"),
        ]
        text = Text()
        for key, what in parts:
            text.append(f" {key} ", style="bold reverse")
            text.append(f" {what}  ", style="dim")
        return text

    @staticmethod
    def _share(needs: list[int], avail: int) -> list[int]:
        """Split <avail> rows between sections, one at a time, as each needs."""
        rows = [min(1, n) for n in needs]
        avail -= sum(rows)
        while avail > 0 and any(r < n for r, n in zip(rows, needs)):
            for i, n in enumerate(needs):
                if avail > 0 and rows[i] < n:
                    rows[i] += 1
                    avail -= 1
        return rows

    def _table(self, si: int, rows: int) -> tuple[Rule, Table]:
        s = self.sections[si]
        active = si == self.sec and not self.frozen and not self.in_details
        if s.focus < s.top:
            s.top = s.focus
        elif s.focus >= s.top + rows:
            s.top = s.focus - rows + 1
        s.top = max(0, min(s.top, max(0, len(s.choices) - rows)))
        shown = range(s.top, min(len(s.choices), s.top + rows))

        n_sel = len(s.selected())
        title = Text()
        title.append(f" {s.title} ", style="bold reverse" if active else "bold")
        title.append(
            f" {n_sel}/{len(s.enabled())} selected ",
            style="green" if n_sel else "yellow",
        )
        if len(shown) < len(s.choices):
            title.append(
                f"· rows {shown.start + 1}–{shown.stop} of {len(s.choices)} ",
                style="dim",
            )
        rule = Rule(title, align="left", style="magenta" if active else "dim")

        table = Table(
            box=None,
            expand=True,
            padding=(0, 1),
            show_edge=False,
            header_style="bold dim",
        )
        table.add_column("", width=1, min_width=1, no_wrap=True)
        table.add_column("", width=3, min_width=3, no_wrap=True)
        for n, h in enumerate(s.headers):
            # When the table is too wide, the last column (a long path) gives way.
            last = n == len(s.headers) - 1
            table.add_column(
                h, no_wrap=True, overflow="ellipsis", ratio=1 if last else None
            )
        for i in shown:
            c = s.choices[i]
            kids = s.kids(c)
            n_kids = sum(s.choices[k].on for k in kids)
            if c.children is not None and not kids:
                box = Text("[-]", style="dim")
            elif c.children is not None:
                if n_kids == len(kids):
                    box = Text("[x]", style="bold green")
                elif n_kids:
                    box = Text("[~]", style="bold yellow")
                else:
                    box = Text("[ ]")
            elif c.disabled:
                box = Text("[-]", style="dim")
            elif c.implied and c.excluded:
                box = Text("[e]", style="bold red")  # left out of the including row
            elif c.implied and c.split:
                box = Text("[s]", style="bold cyan")  # split out on its own
            elif c.implied:
                box = Text("[x]", style="dim")  # taken as part of another row
            elif c.selected:
                box = Text("[x]", style="bold green")
            else:
                box = Text("[ ]")
            focused = active and i == s.focus
            style = "dim" if c.disabled or (c.implied and not c.split) else ""
            if c.children is not None:
                style = "bold" if kids else "bold dim"
            if focused:
                style += " on grey23"
            table.add_row(
                Text("❯", style="bold magenta") if focused else "",
                box,
                *(c.cells() if callable(c.cells) else c.cells),
                style=style.strip() or None,
            )
        return rule, table

    @staticmethod
    def _fit(
        lines: list[str], width: int, room: int, top: int = 0
    ) -> tuple[Text, int, int, int, int]:
        """<lines> wrapped in <width> columns, shown from line <top> in <room> rows.

        Returns (text, rows used, top actually used, largest useful top, lines
        shown). When lines remain below, the last row says how many.
        """
        width, room = max(10, width), max(1, room)
        heights = [max(1, -(-cell_len(line) // width)) for line in lines]
        # The largest top from which everything left fits without a notice.
        max_top = len(lines) - 1
        while max_top > 0 and sum(heights[max_top - 1 :]) <= room:
            max_top -= 1
        if sum(heights) <= room:
            max_top = 0
        top = max(0, min(top, max_top))
        if sum(heights[top:]) <= room:
            return (
                Text("\n".join(lines[top:]), style="cyan"),
                sum(heights[top:]),
                top,
                max_top,
                len(lines) - top,
            )
        shown, used = [], 0
        for line, h in zip(lines[top:], heights[top:]):
            if used + h > room - 1:
                break
            shown.append(line)
            used += h
        text = Text("\n".join(shown), style="cyan")
        more = len(lines) - top - len(shown)
        text.append(f"\n… {more} more line(s)", style="yellow")
        return text, used + 1, top, max_top, len(shown)

    def _render(self, width: int, height: int):
        summary, problem = self.status()
        header = Text()
        header.append(self.title, style="bold")
        header.append(f"   {summary}", style="bold yellow" if problem else "bold green")

        s = self.cur
        # header, help, message, and a rule + column header per section
        chrome = 3 + 2 * len(self.sections)
        if self.frozen and self.panel:
            details, detail_h = self.panel(max(5, height * 3 // 5))
        else:
            lines = self.details(self.sec, s.focus) if s.choices else []
            # The pane takes the room the lists do not need, and at least a
            # third of the screen when they do (they scroll).
            spare = height - chrome - sum(len(x.choices) for x in self.sections)
            room = max(4, max(spare, height // 3))
            lines = lines or ["(no details)"]
            if self._detail_of != (self.sec, s.focus):  # another row: from the top
                self._detail_of, self.detail_top = (self.sec, s.focus), 0
            body, used, self.detail_top, self._detail_max, shown = self._fit(
                lines, width - 4, room - 2, self.detail_top
            )
            self._detail_shown = shown
            title = Text("details", style="bold" if self.in_details else "")
            if self._detail_max:
                first = self.detail_top + 1
                title.append(f" · lines {first}–{first + shown - 1} of {len(lines)}")
                used = room - 2  # a steady size while scrolling
            if self.in_details:
                title.append(" · ↑↓ PgUp PgDn to scroll", style="dim")
            details = Panel(
                body,
                title=title,
                title_align="left",
                border_style="magenta" if self.in_details else "dim",
                height=used + 2,
            )
            detail_h = used + 2

        fixed = chrome + detail_h
        avail = max(len(self.sections), height - fixed)
        rows = self._share([len(x.choices) for x in self.sections], avail)
        parts = [header, self._help()]
        for si in range(len(self.sections)):
            parts += list(self._table(si, max(1, rows[si])))
        parts += [details, Text(self.message, style="yellow")]
        return Group(*parts), rows

    # --- loop ----------------------------------------------------------------

    def __enter__(self) -> Self:
        self._fd = sys.stdin.fileno()
        self._saved = termios.tcgetattr(self._fd)
        tty.setcbreak(self._fd, termios.TCSANOW)  # keep keys typed while loading
        attrs = termios.tcgetattr(self._fd)
        attrs[3] &= ~termios.ISIG  # Ctrl-C is a key here, not a signal to children
        termios.tcsetattr(self._fd, termios.TCSANOW, attrs)
        self._keys = _KeyReader(self._fd)
        self._screen = self.console.screen(hide_cursor=True)
        self._screen.__enter__()
        # Alternate scroll mode: on the full screen, the mouse wheel arrives as
        # up/down keys, so it scrolls whatever has focus, while the terminal
        # keeps its own mouse selection (full mouse reporting would take that
        # over). Many terminals do this already; it is left on afterwards,
        # since turning it off could disable a terminal's default.
        self.console.file.write("\x1b[?1007h")
        self.console.file.flush()
        return self

    def __exit__(self, *exc) -> None:
        try:
            self._screen.__exit__(*exc)
        finally:
            termios.tcsetattr(self._fd, termios.TCSADRAIN, self._saved)

    def _draw(self) -> list[int]:
        size = self.console.size
        view, pages = self._render(size.width, size.height)
        self._screen.update(view)
        return pages

    def select(self) -> list[list[int]] | None:
        size, key, token = None, None, object()
        pages = [1] * len(self.sections)
        while True:
            live = self.live()
            if key is not None or size != self.console.size or live != token:
                size, token = self.console.size, live
                pages = self._draw()
            key = self._keys.read(0.1)
            if key is None:
                continue
            result = self._handle(key, pages)
            if result == "accept":
                return [x.selected() for x in self.sections]
            if result == "cancel":
                return None

    FOLLOW_REDRAW = 1.0  # seconds between redraws of the progress panel

    def follow(
        self,
        panel: Callable[[int], tuple[object, int]],
        done: Callable[[], bool],
        abort: Callable[[], None],
    ) -> None:
        """Show <panel> under the frozen lists until <done>() and a key is pressed.

        q, Esc or Ctrl-C twice calls <abort>().
        """
        self.frozen, self.panel, self.done = True, panel, done
        self.in_details = False
        self.message = ""
        armed = False
        key, size, finished, drawn = None, None, None, 0.0
        while True:
            # Redraw on a key, a resize, the end of the run, or once a second
            # while it runs: every redraw clears a mouse selection in the terminal.
            now, is_done = time.monotonic(), done()
            if (
                key is not None
                or size != self.console.size
                or is_done != finished
                or (not is_done and now - drawn >= self.FOLLOW_REDRAW)
            ):
                size, finished, drawn = self.console.size, is_done, now
                self._draw()
            key = self._keys.read(0.1)
            if key is None:
                continue
            if done():
                return
            if key in ("q", "esc", "ctrl-c"):
                if armed:
                    abort()
                    self.message = "Aborting: stopping the running command…"
                else:
                    armed = True
                    self.message = "Press q again to abort the backup."
            else:
                armed = False
                self.message = ""
