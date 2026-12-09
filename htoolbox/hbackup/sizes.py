# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""Measure source sizes and destination disk space in the background."""

from __future__ import annotations

import os
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path

from .patterns import Pattern, find_prune

SPINNER = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"


def spinner() -> str:
    return SPINNER[int(time.monotonic() * 10) % len(SPINNER)]


def human(n: int) -> str:
    size = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{n} B"


@dataclass
class Measure:
    value: int | None = None  # bytes (source size), or free bytes (destination)
    total: int | None = None  # destination capacity
    partial: bool = False  # some files could not be read: value is a lower bound
    error: str | None = None
    done: bool = False


class SizeProbe:
    """Runs du/df concurrently; results appear in <sources> and <dests> by key."""

    def __init__(self, sudo: bool, jobs: int = 4):
        self.sources: dict[int, Measure] = {}
        self.dests: dict[int, Measure] = {}
        self.version = 0  # bumped whenever a result arrives
        self._lock = threading.Lock()
        self._slots = threading.Semaphore(jobs)
        self._procs: set[subprocess.Popen] = set()
        self._stopped = False
        # Use sudo only when it will not prompt: a password prompt would
        # garble the selector. Otherwise unreadable files make a lower bound.
        self._prefix = []
        if sudo:
            ok = subprocess.run(
                ["sudo", "-n", "true"], check=False, capture_output=True
            )
            if ok.returncode == 0:
                self._prefix = ["sudo", "-n"]

    # --- plumbing --------------------------------------------------------------

    def _spawn(self, target, *args) -> None:
        threading.Thread(target=target, args=args, daemon=True).start()

    def _run(self, cmd: list[str], cwd=None) -> tuple[int, str]:
        with self._slots:
            if self._stopped:
                return -1, ""
            proc = subprocess.Popen(
                cmd,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            with self._lock:
                self._procs.add(proc)
            out, _ = proc.communicate()
            with self._lock:
                self._procs.discard(proc)
            return proc.returncode, out

    def _publish(self, table: dict[int, Measure], key: int, m: Measure) -> None:
        m.done = True
        with self._lock:
            table[key] = m
            self.version += 1

    def stop(self) -> None:
        """Kill whatever is still measuring."""
        with self._lock:
            self._stopped = True
            procs = list(self._procs)
        for p in procs:
            try:
                p.kill()
            except OSError:
                pass

    # --- sources ---------------------------------------------------------------

    def source(self, key: int, src: Path, excludes: list[Pattern]) -> None:
        """Total size of what a backup of <src> holds: the same find listing.

        Apparent sizes of every entry kept, like `du -sb`, except that a file
        with several hard links counts each time.
        """
        self.sources[key] = Measure()
        base = src.name
        cmd = [
            *self._prefix,
            "find",
            base,
            *find_prune(base, excludes),
            "-printf",
            "%s\\n",
        ]
        self._spawn(self._size, key, cmd, src.parent)

    def _size(self, key: int, cmd: list[str], cwd: Path) -> None:
        rc, out = self._run(cmd, cwd=cwd)
        m = Measure()
        sizes = out.split()
        if self._stopped and rc != 0:
            m.error = "stopped"
        elif rc != 0 and not sizes:
            m.error = "find failed"
        else:
            m.value = sum(int(x) for x in sizes)
            m.partial = rc != 0  # some entries could not be read
        self._publish(self.sources, key, m)

    # --- destinations ----------------------------------------------------------

    def dest(self, key: int, host: str, path: str) -> None:
        self.dests[key] = Measure()
        self._spawn(self._df, key, host, path)

    def _df(self, key: int, host: str, path: str) -> None:
        m = Measure()
        if not host:
            try:
                st = os.statvfs(path)
                m.value = st.f_bavail * st.f_frsize
                m.total = st.f_blocks * st.f_frsize
            except OSError as exc:
                m.error = exc.strerror or "statvfs failed"
        else:
            cmd = [
                "ssh",
                "-n",
                "-T",  # no remote terminal, even with `RequestTTY force`
                "-o",
                "BatchMode=yes",
                host,
                f"df -PB1 -- {shlex.quote(path)}",
            ]
            _, out = self._run(cmd)
            lines = out.strip().splitlines()
            try:
                fields = lines[-1].split()
                m.total, m.value = int(fields[1]), int(fields[3])
            except (IndexError, ValueError):
                m.error = "df failed"
        self._publish(self.dests, key, m)
