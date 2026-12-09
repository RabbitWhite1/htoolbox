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

    @property
    def on(self) -> bool:
        """Whether this row is taken: selected, or included by another one."""
        return bool(self.implied) or self.selected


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
        self._pressed: tuple[int, int, float] | None = (
            None  # last space: section, row, time
        )
        self.console = console or Console()
        self.sec = next((i for i, s in enumerate(sections) if s.choices), 0)
        self.message = ""
        self.frozen = False  # following: no cursor, no edits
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

    def _switch(self, delta: int) -> None:
        """Jump to the next or previous non-empty section, wrapping around."""
        n = len(self.sections)
        for k in range(1, n + 1):
            j = (self.sec + delta * k) % n
            if self.sections[j].choices:
                self.sec = j
                return

    DOUBLE_PRESS = 0.5  # seconds between the two presses of a double press

    def _handle(self, key: str, pages: list[int]) -> str | None:
        result = self._handle_key(key, pages)
        self.refresh()
        return result

    def _double_press(self) -> bool:
        """Whether this space press follows one on the same row quickly enough."""
        now = time.monotonic()
        last = self._pressed
        self._pressed = (self.sec, self.cur.focus, now)
        if (
            last
            and last[:2] == (self.sec, self.cur.focus)
            and now - last[2] <= self.DOUBLE_PRESS
        ):
            self._pressed = None
            return True
        return False

    def _handle_key(self, key: str, pages: list[int]) -> str | None:
        s = self.cur
        page = max(1, pages[self.sec] - 1)
        last = len(s.choices) - 1
        self.message = ""
        if key not in ("space", "x"):
            self._pressed = None
        if key in ("up", "k"):
            self._step(-1)
        elif key in ("down", "j"):
            self._step(1)
        elif key in ("tab", "right", "l"):
            self._switch(1)
        elif key in ("backtab", "left", "h"):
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
                if self._double_press():
                    c.split = not c.split
                    self.message = (
                        f"Split out of {c.implied}: on its own now."
                        if c.split
                        else f"Merged back into {c.implied}."
                    )
                else:
                    self.message = (
                        f"Split out of {c.implied}. Double-press space to merge it back."
                        if c.split
                        else f"Included in {c.implied}. Double-press space to split it out on its own."
                    )
            else:
                c.selected = not c.selected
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
        parts = [
            ("↑↓", "move"),
            ("tab", "other list"),
            ("space", "toggle"),
            ("space×2", "split out"),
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
        active = si == self.sec and not self.frozen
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
        table.add_column("", width=1, no_wrap=True)
        table.add_column("", width=3, no_wrap=True)
        for h in s.headers:
            table.add_column(h, no_wrap=True, overflow="ellipsis")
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

    def _render(self, width: int, height: int):
        summary, problem = self.status()
        header = Text()
        header.append(self.title, style="bold")
        header.append(f"   {summary}", style="bold yellow" if problem else "bold green")

        s = self.cur
        if self.frozen and self.panel:
            details, detail_h = self.panel(max(5, height * 3 // 5))
        else:
            lines = self.details(self.sec, s.focus) if s.choices else []
            detail_h = max(4, min(len(lines) + 2, height // 3, 14))
            details = Panel(
                Text("\n".join(lines) or "(no details)", style="cyan"),
                title="details",
                title_align="left",
                border_style="dim",
                height=detail_h,
            )

        # header, help, message, details, and a rule + column header per section
        fixed = 3 + detail_h + 2 * len(self.sections)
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
        self.message = ""
        armed = False
        while True:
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
