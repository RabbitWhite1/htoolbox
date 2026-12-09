# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""Report what a backup run is doing: straight to the terminal, or to a live panel."""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from rich.console import Group
from rich.markup import escape
from rich.panel import Panel
from rich.progress_bar import ProgressBar
from rich.table import Table
from rich.text import Text

from .sizes import human, spinner

_PERCENT = re.compile(r"(\d{1,3})%")
_SPLIT = re.compile(rb"[\r\n]+")


class Reporter:
    """Plain reporting: messages and command output go to the terminal as they come."""

    live = False
    aborted = False

    def __init__(self, say: Callable[[str, str], None]):
        self._say = say

    def say(self, message: str, style: str = "") -> None:
        self._say(message, style)

    def begin(
        self, ops, stage: str, file: str | None = None, expected: int | None = None
    ):
        pass

    def finish(self, ops) -> None:
        pass

    def exec(
        self,
        cmd: list[str],
        cwd=None,
        input: bytes | None = None,
        capture: bool = False,
        quiet: bool = False,
    ) -> tuple[int, bytes]:
        """Run <cmd>; with <capture>, return its standard output."""
        stdout = subprocess.PIPE if capture else (subprocess.DEVNULL if quiet else None)
        r = subprocess.run(cmd, check=False, cwd=cwd, input=input, stdout=stdout)
        return r.returncode, r.stdout or b""


@dataclass
class Task:
    op: object  # hbackup Op: kind, entry, dest, status, target
    state: str = "pending"  # pending, running, then the op's final status
    stage: str = ""
    line: str = ""  # latest output of the running command
    percent: float | None = None
    file: str | None = None  # an archive being written
    expected: int | None = None  # its expected final size
    start: float | None = None
    seconds: float = 0.0


class LiveReporter(Reporter):
    """Collects the state of a run, for render() to draw; commands run captured."""

    live = True

    def __init__(self, ops):
        self.tasks = [Task(op) for op in ops]
        self._by_op = {id(t.op): t for t in self.tasks}
        self.log: list[tuple[str, str, str]] = []  # (clock, style, rich markup)
        self.started = time.monotonic()
        self.closed_at: float | None = None
        self.aborted = False
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    @property
    def closed(self) -> bool:
        return self.closed_at is not None

    def close(self) -> None:
        self.closed_at = time.monotonic()

    def say(self, message: str, style: str = "") -> None:
        self.log.append((datetime.now().strftime("%H:%M:%S"), style, message))

    def begin(
        self, ops, stage: str, file: str | None = None, expected: int | None = None
    ):
        now = time.monotonic()
        for op in ops:
            t = self._by_op[id(op)]
            t.start = t.start or now
            t.state, t.stage, t.line, t.percent = "running", stage, "", None
            t.file, t.expected = file, expected

    def finish(self, ops) -> None:
        now = time.monotonic()
        for op in ops:
            t = self._by_op[id(op)]
            t.state = op.status
            t.seconds = now - (t.start or now)
            t.file = None

    def abort(self) -> None:
        """Stop the running command; the runner stops before the next one."""
        self.aborted = True
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                proc.terminate()  # sudo relays SIGTERM to the command it runs
            except OSError:
                pass

    def _show(self, line: str) -> None:
        m = _PERCENT.search(line)
        for t in self.tasks:
            if t.state == "running":
                t.line = line
                if m:
                    t.percent = min(100.0, float(m.group(1)))

    def exec(
        self,
        cmd: list[str],
        cwd=None,
        input: bytes | None = None,
        capture: bool = False,
        quiet: bool = False,
    ) -> tuple[int, bytes]:
        if self.aborted:
            return -1, b""
        proc = subprocess.Popen(
            cmd,
            cwd=cwd,
            stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if capture else subprocess.STDOUT,
        )
        with self._lock:
            self._proc = proc
        try:
            if capture:
                out, err = proc.communicate(input)
                for line in err.decode(errors="replace").splitlines()[-3:]:
                    self.say(escape(line), "dim red")
                return proc.returncode, out
            if input is not None:

                def feed():
                    try:
                        proc.stdin.write(input)
                        proc.stdin.close()
                    except OSError:
                        pass

                threading.Thread(target=feed, daemon=True).start()
            recent: deque[str] = deque(maxlen=4)
            buf = b""
            fd = proc.stdout.fileno()
            while chunk := os.read(fd, 65536):
                *lines, buf = _SPLIT.split(buf + chunk)
                for raw in lines:
                    line = raw.decode(errors="replace").strip()
                    if line:
                        self._show(line)
                        if not _PERCENT.search(line):
                            recent.append(line)
            rc = proc.wait()
            if rc != 0 and not self.aborted:
                # Keep the command's last words: they say what went wrong.
                for line in recent:
                    self.say(escape(line), "dim red")
            return rc, b""
        finally:
            with self._lock:
                self._proc = None


_ICONS = {
    "pending": ("·", "dim"),
    "done": ("✔", "green"),
    "written": ("✔", "green"),
    "unchanged": ("=", "blue"),
    "warning": ("!", "yellow"),
    "failed": ("✘", "bold red"),
    "aborted": ("✘", "yellow"),
    "not run": ("–", "dim"),
}


def _clock(seconds: float) -> str:
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _info(t: Task):
    """The state of task <t>: its result, or a progress bar and detail while it runs."""
    if t.state != "running":
        return Text(t.state, style=_ICONS.get(t.state, ("", ""))[1])
    # total=None makes Rich's bar pulse: running, amount unknown.
    total, completed, detail = None, 0.0, Text(t.line, style="dim")
    if t.file:
        try:
            size = os.path.getsize(t.file)
        except OSError:
            size = 0
        if t.expected:
            total, completed = t.expected, min(size, t.expected * 0.99)
            percent = completed / t.expected * 100
            detail = Text(f"{percent:3.0f}%  {human(size)} / {human(t.expected)}")
        else:
            detail = Text(f"{human(size)} written")
    elif t.percent is not None:
        total, completed = 100, t.percent
    row = Table.grid(padding=(0, 1))
    row.add_column(no_wrap=True)
    row.add_column(width=20)
    row.add_column(no_wrap=True, overflow="ellipsis")
    row.add_row(
        Text(t.stage, style="yellow"),
        ProgressBar(total=total, completed=completed, width=20),
        detail,
    )
    return row


def render(rep: LiveReporter, max_rows: int) -> tuple[Panel, int]:
    """The progress panel, at most <max_rows> tall, and its height."""
    tasks = rep.tasks
    done = [t for t in tasks if t.state not in ("pending", "running")]
    end = rep.closed_at or time.monotonic()
    title = Text()
    if rep.closed:
        failed = sum(t.state == "failed" for t in tasks)
        state = "aborted" if rep.aborted else "finished"
        title.append(f" {state} in {_clock(end - rep.started)} ", style="bold")
        title.append(f" {len(done)}/{len(tasks)} ran", style="green")
        if failed:
            title.append(f", {failed} failed", style="bold red")
        title.append(" · press any key to close ", style="bold reverse")
    else:
        title.append(f" running {_clock(end - rep.started)} ", style="bold")
        title.append(f" {len(done)}/{len(tasks)} ")
        if rep.aborted:
            title.append(" aborting… ", style="bold yellow")

    logs = rep.log[-3:]
    inner = max(1, max_rows - 2)
    task_rows = min(len(tasks), max(1, inner - len(logs)))
    logs = logs[-max(0, inner - task_rows) :] if inner > task_rows else []
    # Keep the running task in view.
    focus = next(
        (k for k, t in enumerate(tasks) if t.state in ("running", "pending")),
        len(tasks) - 1,
    )
    top = max(0, min(focus - task_rows // 2, len(tasks) - task_rows))

    table = Table.grid(padding=(0, 1), expand=True)
    table.add_column(width=1)
    table.add_column(no_wrap=True)
    table.add_column(no_wrap=True, overflow="ellipsis", max_width=40)
    table.add_column(no_wrap=True, overflow="ellipsis", max_width=16)
    table.add_column(no_wrap=True, overflow="ellipsis", ratio=1)
    table.add_column(no_wrap=True, justify="right")
    for t in tasks[top : top + task_rows]:
        op = t.op
        if t.state == "running":
            icon = Text(spinner(), style="yellow")
        elif t.state == "pending" and rep.closed:
            icon = Text(*_ICONS["not run"])
        else:
            icon = Text(*_ICONS.get(t.state, ("?", "")))
        kind = "mirror" if op.kind == "mirror" else f"pack {op.entry.compress}"
        elapsed = time.monotonic() - t.start if t.state == "running" else t.seconds
        info = (
            Text("not run", style="dim")
            if t.state == "pending" and rep.closed
            else _info(t)
        )
        table.add_row(
            icon,
            Text(kind, style="blue" if op.kind == "mirror" else "magenta"),
            op.entry.name,
            "→ " + op.dest.label,
            info,
            _clock(elapsed) if t.start else "",
        )
    parts = [table]
    for clock, style, message in logs:
        line = Text(f"{clock} ", style="dim")
        line.append_text(Text.from_markup(message, style=style))
        line.no_wrap, line.overflow = True, "ellipsis"
        parts.append(line)
    height = task_rows + len(logs) + 2
    border = (
        "red" if rep.closed and any(t.state == "failed" for t in tasks) else "magenta"
    )
    return Panel(
        Group(*parts),
        title=title,
        title_align="left",
        border_style=border,
        height=height,
    ), height
