# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""hbackup -- back up directories to local or remote destinations.

Every path listed in the config goes to every chosen destination, at the same
relative location (<dest>/<path>). A destination is a local directory or an
scp-style remote one ([user@]host:/dir), and works in one of two modes:

  mirror  an exact copy kept with rsync --delete, with all the metadata rsync
          can carry on Linux (default).
  pack    one archive per path (<dest>/<path>.<format>), replaced only when
          its content changed. Paths without a compress format are skipped.

The operations are listed first, in an interactive selector on a terminal (or
as a plan to confirm); nothing runs until you accept.
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from fnmatch import fnmatchcase
from pathlib import Path

from rich.console import Console
from rich.markup import escape
from rich.table import Table
from rich.text import Text

from .config import (
    FORMATS,
    Config,
    ConfigError,
    DestSpec,
    PathEntry,
    default_config_path,
    example_config,
    init_config_path,
    load_config,
)
from .patterns import describe, find_prune, literal, to_rsync
from .progress import LiveReporter, Reporter
from .progress import render as render_progress
from .selector import Choice, Section, Selector
from .sizes import SizeProbe, human

# Everything rsync can carry on Linux: permissions, owner/group (numeric),
# mtime (compared at nanosecond precision) and atime, ACLs, all xattr
# namespaces (trusted.*/security.* need root), hard links, sparse holes,
# devices and specials. Reading does not change source atimes.
RSYNC_OPTS = [
    "-aAXHS",
    "--atimes",
    "--open-noatime",
    "--numeric-ids",
    "--modify-window=-1",
]

# pax format for sub-second mtime; atime and ctime are left out, and members
# come from a sorted file list, so an unchanged tree always gives the same bytes
# (that is how "did anything change" is decided).
TAR_OPTS = [
    "--format=posix",
    "--pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime",
    "--numeric-owner",
    "--acls",
    "--xattrs",
    "--xattrs-include=*",
    "--sparse",
]

# -T: never a remote terminal, even if ssh_config says `RequestTTY force`; a
# terminal rewrites the bytes (e.g. LF to CRLF) and breaks rsync's protocol.
SSH_OPTS = ["-T", "-o", "BatchMode=yes"]
SSH = ["ssh", "-n", *SSH_OPTS]
SSH_RSYNC = shlex.join(["ssh", *SSH_OPTS])  # for rsync -e

console = Console(highlight=False)


def say(message: str, style: str = "") -> None:
    stamp = datetime.now().strftime("%H:%M:%S")
    console.print(
        f"[dim]{stamp}[/] [{style}]{message}[/]"
        if style
        else f"[dim]{stamp}[/] {message}"
    )


# --- destinations ------------------------------------------------------------


@dataclass
class Destination:
    spec: DestSpec
    host: str  # empty when local
    dir: str
    error: str | None = None

    @property
    def label(self) -> str:
        return self.spec.name

    def where(self, rel: str) -> str:
        path = f"{self.dir.rstrip('/')}/{rel}"
        return f"{self.host}:{path}" if self.host else path


def parse_destination(spec: DestSpec) -> Destination:
    host, path = "", spec.spec
    # scp's rule: a colon before any slash names a host.
    if re.match(r"^[^/]+:", path):
        host, _, path = path.partition(":")
        path = path or "."
    if host:
        path = path.rstrip("/") or "/"
    else:
        path = os.path.realpath(os.path.expanduser(path))
    return Destination(spec, host, path)


def check_destination(
    d: Destination, cfg: Config, entries: list[PathEntry]
) -> str | None:
    """Why <d> cannot be written to, or None when it can."""
    if d.host:
        r = subprocess.run(
            [*SSH, "-o", "ConnectTimeout=10", d.host, "true"],
            check=False,
            capture_output=True,
            text=True,
        )
        if r.returncode:
            return f"cannot reach {d.host} over ssh without a password prompt"
        return None
    try:
        os.listdir(d.dir)  # wake an automount
    except OSError:
        pass
    if not os.path.isdir(d.dir):
        return f"{d.dir} is not a directory; create it first"
    if cfg.source_root and d.dir == str(cfg.source_root):
        return "the destination is the source root"
    for e in entries:
        if _inside(d.dir, str(e.src)):
            return f"the destination is inside {e.src}, which is backed up"
    return None


def _inside(path: str, parent: str) -> bool:
    return path == parent or path.startswith(parent.rstrip("/") + "/")


# --- commands ----------------------------------------------------------------


@dataclass
class Op:
    entry: PathEntry
    dest: Destination
    kind: str  # mirror | pack
    skip: str | None = None
    status: str = "not run"
    seconds: float = 0.0

    @property
    def target(self) -> str:
        if self.kind == "pack" and self.entry.compress:
            return self.dest.where(f"{self.entry.name}.{self.entry.compress}")
        return self.dest.where(self.entry.name)


class Commands:
    def __init__(self, cfg: Config, progress: bool):
        self.cfg = cfg
        self.sudo = ["sudo"] if cfg.sudo else []
        self.progress = progress

    def mirror(self, e: PathEntry, d: Destination) -> list[list[str]]:
        opts = list(RSYNC_OPTS)
        if d.spec.delete:
            opts.append("--delete")
        opts += [f"--exclude={x}" for p in e.excludes for x in to_rsync(p)]
        opts += self.cfg.rsync_args
        if self.progress:
            opts.append("--info=progress2")
        target = f"{d.dir.rstrip('/')}/{e.name}"
        if not d.host:
            return [
                [*self.sudo, "mkdir", "-p", target],
                [*self.sudo, "rsync", *opts, f"{e.src}/", f"{target}/"],
            ]
        ssh = SSH_RSYNC
        if self.cfg.sudo:
            # ssh runs as the invoking user, so their keys and agent apply.
            env = (
                ["env", f"SSH_AUTH_SOCK={os.environ['SSH_AUTH_SOCK']}"]
                if os.environ.get("SSH_AUTH_SOCK")
                else []
            )
            ssh = shlex.join(["sudo", "-u", _user(), *env, "ssh", *SSH_OPTS])
        return [
            [*SSH, d.host, f"mkdir -p {shlex.quote(target)}"],
            [
                *self.sudo,
                "rsync",
                *opts,
                "-e",
                ssh,
                f"--rsync-path={self.cfg.remote_rsync}",
                f"{e.src}/",
                f"{d.host}:{target}/",
            ],
        ]

    def listing(self, e: PathEntry, null: bool) -> list[str]:
        """find, run in the parent of the directory, printing what to archive.

        Exclusions are exact gitignore matches, as find regexes (tar's own
        --exclude cannot express "**" or "directories only").
        """
        base = e.src.name
        action = "-print0" if null else "-print"
        return [*self.sudo, "find", base, *find_prune(base, e.excludes), action]

    def tar(self, e: PathEntry, built: str) -> tuple[list[str], list[str]]:
        """(find, tar), both run in the parent of the directory.

        tar archives exactly the NUL-separated names it reads, sorted, without
        recursing, so the archive holds what the find listed and nothing else.
        """
        opts = list(TAR_OPTS)
        compressor = FORMATS[e.compress]
        if compressor and e.compress == "tar.zst" and self.cfg.zstd_long:
            compressor += f" --long={self.cfg.zstd_long}"
        if compressor:
            opts += ["-I", compressor]
        tar = [
            *self.sudo,
            "tar",
            *opts,
            "--null",
            "--no-recursion",
            "-T",
            "-",
            "-cf",
            built,
        ]
        return self.listing(e, null=True), tar

    def zip(self, e: PathEntry, built: str) -> tuple[list[str], list[str]]:
        """(find, zip), both run in the parent of the directory."""
        # -X: no owner/atime fields, which would make every archive of an
        # unchanged tree different. -y: links stay links.
        return self.listing(e, null=False), [
            *self.sudo,
            "zip",
            "-X",
            "-y",
            "-q",
            built,
            "-@",
        ]

    def build_display(self, e: PathEntry, built: str) -> str:
        if e.compress == "zip":
            find, archiver = self.zip(e, built)
            sort = "LC_ALL=C sort"
        else:
            find, archiver = self.tar(e, built)
            sort = "LC_ALL=C sort -z"
        return (
            f"cd {shlex.quote(str(e.src.parent))} && {shlex.join(find)} "
            f"| {sort} | {shlex.join(archiver)}"
        )

    def display(self, op: Op, staging: str) -> list[str]:
        if op.kind == "mirror":
            return [shlex.join(c) for c in self.mirror(op.entry, op.dest)]
        built = f"{staging}/{op.entry.src.name}.{op.entry.compress}"
        return [
            self.build_display(op.entry, built),
            f"# then replace {op.target} with it, unless their sha256 are equal",
            "# (the archive is built once for all destinations of this path)",
        ]


def _user() -> str:
    import pwd

    return pwd.getpwuid(os.getuid()).pw_name


# --- planning ----------------------------------------------------------------


def make_plan(
    entries: list[PathEntry], dests: list[Destination]
) -> dict[tuple[int, int], Op]:
    """The operation for every (entry index, destination index) pair, on its own."""
    pairs = {}
    for i, e in enumerate(entries):
        for j, d in enumerate(dests):
            op = Op(e, d, d.spec.mode)
            if not e.src.is_dir():
                op.skip = f"missing source directory {e.src}"
            elif op.kind == "pack" and e.compress is None:
                op.skip = "no compress format, so it is only mirrored"
            elif d.error:
                op.skip = d.error
            pairs[i, j] = op
    return pairs


def _under(path: Path, parent: Path) -> bool:
    return path != parent and path.is_relative_to(parent)


def nest_parents(entries: list[PathEntry]) -> list[int | None]:
    """For each entry, the closest other entry whose backup contains it.

    An entry inside a part another one excludes (e.g. `a/tmp/keep` after
    `!a/tmp`) is not in that one's backup, so it is not nested in it.
    """
    parents: list[int | None] = []
    for e in entries:
        best = None
        for k, o in enumerate(entries):
            if (
                _under(e.src, o.src)
                and not o.leaves_out(e.src)
                and (best is None or len(o.src.parts) > len(entries[best].src.parts))
            ):
                best = k
        parents.append(best)
    return parents


def owner_of(
    i: int, parents: list[int | None], active: set[int], excluded=frozenset()
) -> int | None:
    """The closest entry in <active> whose backup contains entry <i>, or None.

    An <excluded> entry on the way is left out of that backup, with all it holds.
    """
    p = parents[i]
    while p is not None:
        if p in active:
            return p
        if p in excluded:
            return None
        p = parents[p]
    return None


@dataclass
class Plan:
    ops: list[Op]  # what runs, entry by entry
    # Per (entry, destination) taken by the selection: ("run", Op), ("covered",
    # index of the entry whose backup includes it), or ("skip", reason).
    at: dict[tuple[int, int], tuple[str, object]]


def resolve(
    entries: list[PathEntry],
    pairs: dict[tuple[int, int], Op],
    parents: list[int | None],
    active_entries,
    chosen_dests,
    excluded_entries=(),
) -> Plan:
    """Turn a selection into operations, minding paths nested in other paths.

    <active_entries> are the paths backed up on their own. A path inside one of
    them is part of its backup (wherever that runs), unless it is active too:
    then it has its own backup, left out of the one around it. An entry in
    <excluded_entries> is left out of the backup around it, and not backed up.
    """
    active = set(active_entries)
    excluded = set(excluded_entries)
    variants: dict[tuple[int, tuple[str, ...]], PathEntry] = {}
    at: dict[tuple[int, int], tuple[str, object]] = {}
    found = []
    owners = {i: owner_of(i, parents, active, excluded) for i in range(len(entries))}
    for j in chosen_dests:
        for i in range(len(entries)):
            base = pairs[i, j]
            if i not in active:
                k = owners[i]
                if k is None:
                    continue  # not taken
                if i in excluded:
                    at[i, j] = ("skip", f"excluded from {entries[k].name}")
                    continue
                if pairs[k, j].skip:
                    at[i, j] = ("skip", f"part of {entries[k].name}, skipped here")
                else:
                    at[i, j] = ("covered", k)
                continue
            if base.skip:
                at[i, j] = ("skip", base.skip)
                continue
            # Leave out the paths nested in this one that have their own backup
            # or are excluded (only the outermost: what is inside goes with them).
            e = entries[i]
            extra = tuple(
                entries[x].src.relative_to(e.src).as_posix()
                for x in sorted(active | excluded)
                if owners[x] == i
            )
            if extra:
                if (i, extra) not in variants:
                    variants[i, extra] = replace(
                        e, excludes=[*e.excludes, *(literal(x) for x in extra)]
                    )
                e = variants[i, extra]
            op = Op(e, base.dest, base.kind)
            at[i, j] = ("run", op)
            found.append((i, j, op))
    found.sort(key=lambda t: (t[0], t[1]))
    return Plan([op for _, _, op in found], at)


def _left_out(op: Op, original: PathEntry) -> list[str]:
    """Nested paths resolve() left out of <op>: own backup, or excluded."""
    return [describe(p) for p in op.entry.excludes[len(original.excludes) :]]


def _kind_text(op: Op) -> Text:
    if op.kind == "mirror":
        return Text("mirror", style="blue")
    return Text(f"pack {op.entry.compress or ''}".strip(), style="magenta")


def print_plan(
    entries: list[PathEntry],
    dests: list[Destination],
    plan: Plan,
    cmds: Commands,
    staging: str,
) -> None:
    for i, e in enumerate(entries):
        rows = [(j, plan.at[i, j]) for j in range(len(dests)) if (i, j) in plan.at]
        if not rows:
            continue
        console.print(f"[bold]● {escape(e.name)}[/]  [dim]{escape(str(e.src))}[/]")
        for j, (what, x) in rows:
            label = dests[j].label
            if what == "covered":
                console.print(
                    Text(
                        f"  included     → {label}: inside {entries[x].name}",
                        style="dim",
                    )
                )
                continue
            if what == "skip":
                console.print(Text(f"  skip         → {label}: {x}", style="yellow"))
                continue
            kind = _kind_text(x)
            kind.pad_right(12 - len(kind))
            console.print(Text("  ") + kind + Text(f" → {label}: {x.target}"))
            left = _left_out(x, e)
            if left:
                console.print(
                    Text(
                        f"      without: {'  '.join(left)}",
                        style="yellow",
                    )
                )
            for c in cmds.display(x, staging):
                console.print(Text(f"      {c}", style="dim cyan"), soft_wrap=True)
        console.print()


@dataclass
class TreeRow:
    label: str
    depth: int
    entry: int | None = None  # a path: its index in the entries
    members: list[int] | None = None  # a shared prefix: every path under it


def source_tree(names: list[str]) -> list[TreeRow]:
    """Rows for <names>, with a prefix row over each set of paths sharing a directory.

    Paths keep their order, each set appearing where its first path is. A chain
    of single directories is one prefix row ("a/b/"). A configured path that
    others are nested in is a row itself, with the nested ones indented under it.
    """
    rows: list[TreeRow] = []

    def build(items: list[tuple[int, list[str]]], depth: int) -> None:
        groups: dict[str, list[tuple[int, list[str]]]] = {}
        for idx, parts in items:
            groups.setdefault(parts[0] if parts else "", []).append((idx, parts))
        for key, members in groups.items():
            if len(members) == 1:
                idx, parts = members[0]
                rows.append(TreeRow("/".join(parts) or ".", depth, entry=idx))
                continue
            label = [key]
            members = [(i, p[1:]) for i, p in members]
            while all(p for _, p in members) and len({p[0] for _, p in members}) == 1:
                label.append(members[0][1][0])
                members = [(i, p[1:]) for i, p in members]
            own = [i for i, p in members if not p]
            if own:
                # A configured path that others are nested in: its own row.
                rows.append(TreeRow("/".join(label), depth, entry=own[0]))
            else:
                rows.append(
                    TreeRow(
                        "/".join(label) + "/", depth, members=[i for i, _ in members]
                    )
                )
            build([(i, p) for i, p in members if p], depth + 1)

    build([(i, n.split("/")) for i, n in enumerate(names)], 0)
    return rows


def _source_problem(e: PathEntry) -> str | None:
    if not e.src.is_dir():
        return f"missing source directory {e.src}"
    return None


def interactive(
    cfg: Config,
    entries: list[PathEntry],
    dests: list[Destination],
    pairs: dict[tuple[int, int], Op],
    cmds: Commands,
    staging: str,
    title: str,
    preselect_sources: bool,
    preselect_dests: bool,
) -> tuple[list[Op], LiveReporter] | None:
    """Pick sources and destinations, then run them with progress under the lists.

    Source sizes and destination free space are measured in the background
    and appear as they arrive. Returns the operations run and their report,
    or None when the user quits without running anything.
    """
    parents = nest_parents(entries)
    problems = [_source_problem(e) for e in entries]
    probe = SizeProbe(sudo=bool(cmds.sudo))
    for i, e in enumerate(entries):
        if not problems[i]:
            probe.source(i, e.src, e.excludes)
    for j, d in enumerate(dests):
        if not d.error:
            probe.dest(j, d.host, d.dir)

    def size_cell(i: int) -> Text:
        m = probe.sources.get(i)
        if m is None:
            return Text("—", style="dim")
        if not m.done:
            return Text("…", style="yellow")  # measuring; static, see live
        if m.error:
            return Text(m.error, style="dim" if m.error == "stopped" else "red")
        return Text(("≥ " if m.partial else "") + human(m.value))

    def space_cell(j: int) -> Text:
        m = probe.dests.get(j)
        if m is None:
            return Text("—", style="dim")
        if not m.done:
            return Text("…", style="yellow")  # measuring; static, see live
        if m.error:
            return Text(m.error, style="red")
        used = 1 - m.value / m.total if m.total else 0
        style = "red" if used > 0.95 else "yellow" if used > 0.85 else ""
        return Text(f"{human(m.value)} free of {human(m.total)}", style=style)

    def total_cell(add: list[int], subtract: list[int] = ()) -> Text:
        """Sizes of <add> minus those of <subtract>, as far as they are known yet."""
        plus = [probe.sources[i] for i in add if i in probe.sources]
        minus = [probe.sources[i] for i in subtract if i in probe.sources]
        if not plus:
            return Text("—", style="dim")
        value = sum(m.value or 0 for m in plus if m.done)
        value -= sum(m.value or 0 for m in minus if m.done)
        total = human(max(0, value))
        if any(not m.done for m in [*plus, *minus]):
            return Text(f"~{total} …", style="yellow")
        partial = any(m.partial or m.error for m in [*plus, *minus])
        return Text(("≥ " if partial else "") + total)

    def outermost(members: list[int]) -> list[int]:
        """<members> without those nested in another member (already counted)."""
        inside = set(members)
        return [i for i in members if parents[i] not in inside]

    def leaf_cells(k: int, r: TreeRow):
        e = entries[r.entry]

        def path_cell() -> Text:
            c = sources.choices[k]
            excluded = bool(c.implied and c.excluded)
            cell = Text("  " * r.depth)
            cell.append(r.label, style="strike dim" if excluded else "")
            if c.implied and c.split:
                cell.append("  own backup", style="cyan")
            return cell

        return lambda: [
            path_cell(),
            e.compress or Text("mirror only", style="dim"),
            size_cell(r.entry),
            str(e.src),
        ]

    def group_cells(r: TreeRow):
        formats = {entries[i].compress or "mirror only" for i in r.members}
        fmt = formats.pop() if len(formats) == 1 else "mixed"
        common = os.path.commonpath([str(entries[i].src) for i in r.members])
        return lambda: [
            Text("  " * r.depth + r.label, style="bold"),
            Text(fmt, style="dim"),
            total_cell(outermost(r.members)),
            Text(common + "/", style="dim"),
        ]

    def dest_cells(j: int, d: Destination):
        mode_style = "blue" if d.spec.mode == "mirror" else "magenta"
        return lambda: [
            d.label,
            Text(d.spec.mode, style=mode_style),
            space_cell(j),
            f"{d.host}:{d.dir}" if d.host else d.dir,
        ]

    tree = source_tree([e.name for e in entries])
    row_of = {r.entry: k for k, r in enumerate(tree) if r.entry is not None}
    sources = Section(
        "Sources",
        ["path", "format", "size", "source"],
        [
            Choice(cells=group_cells(r), children=[row_of[i] for i in r.members])
            if r.members is not None
            else Choice(
                cells=leaf_cells(k, r),
                selected=preselect_sources,
                disabled=problems[r.entry],
            )
            for k, r in enumerate(tree)
        ],
    )
    targets = Section(
        "Destinations",
        ["name", "mode", "space", "location"],
        [
            Choice(
                cells=dest_cells(j, d),
                selected=preselect_dests,
                disabled=d.error,
            )
            for j, d in enumerate(dests)
        ],
    )

    def picked_entries() -> list[int]:
        """Paths backed up on their own: selected, or split out of a parent."""
        return [tree[k].entry for k in sources.selected()]

    def picked_excluded() -> list[int]:
        """Paths excluded from the selected path that includes them."""
        return [
            r.entry
            for k, r in enumerate(tree)
            if r.entry is not None
            and sources.choices[k].implied
            and sources.choices[k].excluded
            and not sources.choices[k].disabled
        ]

    def refresh() -> None:
        """Mark the rows a selected parent includes: greyed, unless split out."""
        memo: dict[int, int | None] = {}

        def owner(i: int) -> int | None:
            if i not in memo:
                memo[i] = None
                p = parents[i]
                while p is not None and memo[i] is None:
                    if is_active(p):
                        memo[i] = p
                    elif is_excluded(p):
                        break  # left out, with everything in it
                    p = parents[p]
            return memo[i]

        def is_excluded(i: int) -> bool:
            c = sources.choices[row_of[i]]
            return c.excluded and not c.disabled and owner(i) is not None

        def is_active(i: int) -> bool:
            c = sources.choices[row_of[i]]
            if c.disabled:
                return False
            return c.split if owner(i) is not None else c.selected

        for i in range(len(entries)):
            k = owner(i)
            sources.choices[row_of[i]].implied = (
                entries[k].name if k is not None else None
            )

    def plan() -> Plan:
        return resolve(
            entries,
            pairs,
            parents,
            picked_entries(),
            targets.selected(),
            picked_excluded(),
        )

    def selected_size() -> str:
        # The outermost paths taken (everything nested is inside them), minus
        # the outermost excluded ones.
        active, excluded = set(picked_entries()), set(picked_excluded())
        add = [i for i in active if owner_of(i, parents, active, excluded) is None]
        sub = [
            x for x in excluded if owner_of(x, parents, active, excluded) is not None
        ]
        return total_cell(add, sub).plain.replace("—", "0 B")

    def status() -> tuple[str, str | None]:
        ns = len(sources.selected())
        nd = len(targets.selected())
        k = len(plan().ops)
        summary = (
            f"{ns} source(s) ({selected_size()}) × {nd} destination(s)"
            f" → {k} operation(s)"
        )
        if not ns or not nd:
            return summary, "Select at least one source and one destination."
        if not k:
            return summary, "None of the selected pairs can run; see the details."
        return summary, None

    def op_line(op: Op, name: str) -> str:
        if op.skip:
            return f"{name}: skip, {op.skip}"
        kind = "mirror" if op.kind == "mirror" else f"pack {op.entry.compress}"
        return f"{name}: {kind} → {op.target}"

    def pair_lines(p: Plan, i: int, j: int, name: str, commands: bool) -> list[str]:
        """What happens to entry <i> at destination <j>, if both are selected."""
        state = p.at.get((i, j))
        if state is None:  # not both selected: what would happen
            return [f"[ ] {op_line(pairs[i, j], name)}"]
        what, x = state
        if what == "covered":
            return [f"[x] {name}: included in {entries[x].name}"]
        if what == "skip":
            return [f"[x] {name}: skip, {x}"]
        lines = [f"[x] {op_line(x, name)}"]
        left = _left_out(x, entries[i])
        if left:
            lines.append(f"      without: {'  '.join(left)}")
        if commands:
            lines += [
                f"      {c}" if c.startswith("#") else f"      $ {c}"
                for c in cmds.display(x, staging)
                if not c.startswith("# (")
            ]
        return lines

    def details(section: int, row: int) -> list[str]:
        p = plan()
        if section == 0 and tree[row].members is not None:
            r = tree[row]
            size = total_cell(outermost(r.members)).plain
            lines = [f"{r.label}   {len(r.members)} paths   size: {size}", ""]
            for i in r.members:
                e = entries[i]
                box = "[x]" if sources.choices[row_of[i]].selected else "[ ]"
                note = (
                    f"unavailable: {problems[i]}" if problems[i] else size_cell(i).plain
                )
                lines.append(f"{box} {e.name}   {e.compress or 'mirror only'}   {note}")
            return lines
        if section == 0:
            i = tree[row].entry
            e = entries[i]
            fmt = e.compress or "none (mirror only)"
            lines = [f"{e.src}   format: {fmt}   size: {size_cell(i).plain}"]
            c = sources.choices[row]
            if c.implied and c.excluded:
                lines.append(
                    f"Excluded: left out of {c.implied}'s backup, and not backed up."
                    " Press e to include it again."
                )
            elif c.implied and c.split:
                lines.append(
                    f"Backed up on its own, and left out of {c.implied}'s backup."
                    " Press s to merge it back."
                )
            elif c.implied:
                lines.append(
                    f"Part of {c.implied}'s backup, which is selected."
                    " Press s to back it up on its own, or e to exclude it."
                )
            if e.excludes:
                lines.append("exclude: " + "  ".join(describe(p) for p in e.excludes))
            lines.append("")
            for j, d in enumerate(dests):
                lines += pair_lines(p, i, j, d.label, commands=True)
            return lines
        d = dests[row]
        where = f"{d.host}:{d.dir}" if d.host else d.dir
        lines = [f"{where}   mode: {d.spec.mode}   space: {space_cell(row).plain}"]
        if d.spec.mode == "mirror":
            lines[0] += f", delete: {'yes' if d.spec.delete else 'no'}"
        if d.error:
            lines.append(f"Unavailable: {d.error}")
        if not targets.choices[row].selected:
            lines.append("Not selected; if it were:")
        lines.append("")
        # What the selected sources do here, one line per backup: as if this
        # destination were selected, so the plan can be read before choosing it.
        dp = resolve(
            entries, pairs, parents, picked_entries(), [row], picked_excluded()
        )
        for i, e in enumerate(entries):
            what, x = dp.at.get((i, row), (None, None))
            if what == "run":
                lines.append(op_line(x, e.name))
                left = _left_out(x, e)
                if left:
                    lines.append(f"      without: {'  '.join(left)}")
                inside = [
                    entries[k].src.relative_to(e.src).as_posix()
                    for k in range(len(entries))
                    if dp.at.get((k, row)) == ("covered", i)
                ]
                if inside:
                    lines.append(f"      includes: {', '.join(inside)}")
            elif what == "skip" and not str(x).startswith("excluded from"):
                lines.append(f"{e.name}: skip, {x}")  # excluded: in a "without"
        others = [e.name for i, e in enumerate(entries) if (i, row) not in dp.at]
        if len(others) == len(entries):
            lines.append("No source selected.")
        elif others:
            lines.append(f"not selected: {', '.join(others)}")
        return lines

    def expected(e: PathEntry) -> int | None:
        """Plain tar archives grow to about the source size: a progress total."""
        if e.compress != "tar":
            return None
        for k, o in enumerate(entries):
            m = probe.sources.get(k)
            if o.src == e.src and m and m.done and m.value and not m.error:
                return m.value
        return None

    selector = Selector(
        [sources, targets],
        title=title,
        details=details,
        status=status,
        console=console,
        # Redraw only when a measurement arrives: no animation, so the screen
        # stays still and a mouse selection in the terminal is not cleared.
        live=lambda: probe.version,
        refresh=refresh,
    )
    try:
        with selector as ui:
            if ui.select() is None:
                return None
            probe.stop()  # leave the disks to the backup
            ops = plan().ops
            rep = LiveReporter(ops)
            runner = Runner(cfg, cmds, rep, expected=expected)

            def work() -> None:
                try:
                    runner.execute(ops)
                except Exception as exc:  # noqa: BLE001 -- shown in the panel, not lost
                    rep.say(escape(f"hbackup error: {exc!r}"), "bold red")
                finally:
                    runner.cleanup()
                    rep.close()

            worker = threading.Thread(target=work, daemon=True)
            worker.start()
            ui.follow(
                lambda rows: render_progress(rep, rows), lambda: rep.closed, rep.abort
            )
            worker.join()
    finally:
        probe.stop()
    return ops, rep


# --- running -----------------------------------------------------------------


class Runner:
    """Runs operations, telling <rep> what happens (the terminal or a live panel)."""

    def __init__(
        self,
        cfg: Config,
        cmds: Commands,
        rep: Reporter,
        expected: Callable[[PathEntry], int | None] = lambda e: None,
    ):
        self.cfg = cfg
        self.cmds = cmds
        self.rep = rep
        self.sudo = cmds.sudo
        self.expected = expected  # the size an archive of the entry should reach
        self.work: str | None = None

    def run(self, cmd: list[str], **kwargs) -> int:
        return self.rep.exec(cmd, **kwargs)[0]

    def _failed(self, op: Op) -> str:
        return "aborted" if self.rep.aborted else "failed"

    def mirror(self, op: Op) -> None:
        make, copy = self.cmds.mirror(op.entry, op.dest)
        self.rep.say(
            f"Syncing {escape(str(op.entry.src))} → {escape(op.target)}", "green"
        )
        self.rep.begin([op], "preparing")
        if self.run(make):
            op.status = self._failed(op)
            self.rep.say(f"Could not create {escape(op.target)}.", "bold red")
            return
        self.rep.begin([op], "syncing")
        rc = self.run(copy)
        if rc == 24:  # files vanished while being read
            op.status = "warning"
            self.rep.say(
                f"Some files in {escape(str(op.entry.src))} vanished while being copied.",
                "yellow",
            )
        elif rc and self.rep.aborted:
            op.status = "aborted"
            self.rep.say(f"Stopped syncing {escape(op.target)}.", "yellow")
        elif rc:
            op.status = "failed"
            self.rep.say(
                f"rsync failed (exit {rc}) for {escape(op.target)}.", "bold red"
            )
        else:
            op.status = "done"
            self.rep.say(f"Done: {escape(op.target)}", "blue")

    def _build(self, e: PathEntry, built: str) -> bool:
        self.run([*self.sudo, "rm", "-f", "--", built])
        if e.compress == "zip":
            find, zipc = self.cmds.zip(e, built)
            rc, listing = self.rep.exec(find, cwd=e.src.parent, capture=True)
            if rc:
                return False
            names = b"\n".join(sorted(listing.splitlines())) + b"\n"
            rc = self.run(zipc, cwd=e.src.parent, input=names)
        else:
            find, tar = self.cmds.tar(e, built)
            rc, listing = self.rep.exec(find, cwd=e.src.parent, capture=True)
            if rc:
                return False
            # Sorted bytewise, so an unchanged tree gives the same archive.
            names = sorted(n for n in listing.split(b"\0") if n)
            rc = self.run(
                tar, cwd=e.src.parent, input=b"\0".join(names) + b"\0", quiet=True
            )
            # GNU tar: 1 = some file changed while being read (the archive is
            # still complete), 2 = fatal. A failed archive never replaces a good one.
            if rc == 1:
                self.rep.say(
                    f"Some files in {escape(str(e.src))} changed while being archived.",
                    "yellow",
                )
                rc = 0
        if rc == 0 and self.sudo:
            rc = self.run([*self.sudo, "chown", f"{os.getuid()}:{os.getgid()}", built])
        return rc == 0

    def _existing_hash(self, d: Destination, target: str) -> str | None:
        if not d.host:
            try:
                with open(target, "rb") as f:
                    return hashlib.file_digest(f, "sha256").hexdigest()
            except OSError:
                return None
        q = shlex.quote(target)
        _, out = self.rep.exec(
            [*SSH, d.host, f"[ -f {q} ] && sha256sum {q}"], capture=True
        )
        words = out.split()
        return words[0].decode() if words else None

    def _install(self, built: str, d: Destination, target: str, move: bool) -> bool:
        """Put a finished archive in place; a partial one never has the real name."""
        parent, name = os.path.split(target)
        part = f"{parent}/.{name}.part"
        if not d.host:
            try:
                os.makedirs(parent, exist_ok=True)
                if move:
                    shutil.move(built, part)
                else:
                    shutil.copyfile(built, part)
                os.replace(part, target)
                return True
            except OSError as exc:
                self.rep.say(f"{escape(str(exc))}", "red")
                return False
        progress = ["--info=progress2"] if self.rep.live else []
        return (
            self.run([*SSH, d.host, f"mkdir -p {shlex.quote(parent)}"]) == 0
            and self.run(
                [
                    "rsync",
                    *progress,
                    "-e",
                    SSH_RSYNC,
                    built,
                    f"{d.host}:{part}",
                ]
            )
            == 0
            and self.run(
                [*SSH, d.host, f"mv {shlex.quote(part)} {shlex.quote(target)}"]
            )
            == 0
        )

    def pack(self, e: PathEntry, ops: list[Op]) -> None:
        """Archive one path once and deliver it to every destination whose copy differs."""
        self.rep.say(f"Packing ({e.compress}) {escape(str(e.src))}", "green")
        if self.work is None:
            os.makedirs(self.cfg.staging, exist_ok=True)
            self.work = tempfile.mkdtemp(prefix="hbackup.", dir=self.cfg.staging)
        built = f"{self.work}/{e.src.name}.{e.compress}"
        self.rep.begin(ops, "archiving", file=built, expected=self.expected(e))
        if not self._build(e, built):
            self.rep.say(
                f"{e.compress} failed for {escape(str(e.src))}; existing archives are kept.",
                "bold red",
            )
            self.run([*self.sudo, "rm", "-f", "--", built])
            for op in ops:
                op.status = self._failed(op)
            return
        self.rep.begin(ops, "hashing")
        with open(built, "rb") as f:
            digest = hashlib.file_digest(f, "sha256").hexdigest()
        for i, op in enumerate(ops):
            if self.rep.aborted:
                break
            target = f"{op.dest.dir.rstrip('/')}/{e.name}.{e.compress}"
            self.rep.begin([op], "comparing")
            if self._existing_hash(op.dest, target) == digest:
                op.status = "unchanged"
                self.rep.say(f"No changes; keeping {escape(op.target)}", "blue")
            else:
                self.rep.begin([op], "copying")
                if self._install(built, op.dest, target, move=i == len(ops) - 1):
                    op.status = "written"
                    self.rep.say(f"Wrote {escape(op.target)}", "green")
                else:
                    op.status = self._failed(op)
                    self.rep.say(f"Could not write {escape(op.target)}", "bold red")
            self.rep.finish([op])
        if os.path.exists(built):
            os.remove(built)

    def execute(self, ops: list[Op]) -> None:
        by_entry: dict[int, list[Op]] = {}
        for op in ops:
            by_entry.setdefault(id(op.entry), []).append(op)
        for group in by_entry.values():
            for op in group:
                if op.kind == "mirror" and not self.rep.aborted:
                    start = time.monotonic()
                    self.mirror(op)
                    op.seconds = time.monotonic() - start
                    self.rep.finish([op])
                    if not self.rep.live:
                        console.print()
            packs = [op for op in group if op.kind == "pack"]
            if packs and not self.rep.aborted:
                start = time.monotonic()
                self.pack(packs[0].entry, packs)
                for op in packs:
                    op.seconds = (time.monotonic() - start) / len(packs)
                self.rep.finish([op for op in packs if op.status != "not run"])
                if not self.rep.live:
                    console.print()

    def cleanup(self) -> None:
        if self.work and os.path.isdir(self.work):
            if self.sudo:
                subprocess.run([*self.sudo, "rm", "-rf", "--", self.work], check=False)
            else:
                shutil.rmtree(self.work, ignore_errors=True)


def keep_sudo_alive() -> threading.Event:
    """Refresh the sudo ticket every minute until the returned event is set."""
    stop = threading.Event()

    def loop():
        while not stop.wait(60):
            subprocess.run(["sudo", "-n", "-v"], check=False, capture_output=True)

    threading.Thread(target=loop, daemon=True).start()
    return stop


STATUS_STYLE = {
    "done": "green",
    "written": "green",
    "unchanged": "blue",
    "warning": "yellow",
    "failed": "bold red",
    "aborted": "yellow",
    "not run": "dim",
}


def print_summary(ops: list[Op]) -> None:
    table = Table(title="hbackup summary", title_style="bold", header_style="bold")
    table.add_column("mode")
    table.add_column("path")
    table.add_column("destination")
    table.add_column("result")
    table.add_column("time", justify="right")
    for op in ops:
        table.add_row(
            _kind_text(op),
            op.entry.name,
            op.dest.label,
            Text(op.status, style=STATUS_STYLE.get(op.status, "")),
            f"{op.seconds:.1f}s" if op.seconds else "",
        )
    console.print(table)


# --- command line ------------------------------------------------------------


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="hbackup",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "destinations",
        nargs="*",
        metavar="DEST",
        help="a destination name from the config, a local directory, or "
        "[user@]host:/dir (default: every destination in the config)",
    )
    p.add_argument(
        "-c",
        "--config",
        type=Path,
        help="config file (default: $HBACKUP_CONFIG, ./hbackup.yaml, or ~/.config/hbackup/config.yaml)",
    )
    mode = p.add_mutually_exclusive_group()
    mode.add_argument(
        "--pack",
        dest="mode",
        action="store_const",
        const="pack",
        help="pack to every chosen destination",
    )
    mode.add_argument(
        "--mirror",
        dest="mode",
        action="store_const",
        const="mirror",
        help="mirror to every chosen destination",
    )
    p.add_argument(
        "-p",
        "--path",
        action="append",
        default=[],
        metavar="GLOB",
        help="only paths whose name or source matches GLOB; repeatable",
    )
    p.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="run every available operation without asking",
    )
    p.add_argument(
        "-n", "--dry-run", action="store_true", help="print the operations and exit"
    )
    p.add_argument(
        "--no-tui",
        action="store_true",
        help="print the operations and ask y/N instead of the interactive selector",
    )
    p.add_argument(
        "--progress",
        action="store_true",
        help="show rsync's overall progress for mirrors",
    )
    p.add_argument(
        "--init",
        action="store_true",
        help="write a commented example config (to -c, $HBACKUP_CONFIG, or ./hbackup.yaml) and exit",
    )
    return p.parse_args(argv)


def choose_destinations(
    cfg: Config, names: list[str], mode: str | None
) -> list[Destination]:
    specs: list[DestSpec] = []
    if not names:
        specs = list(cfg.destinations.values())
        if not specs:
            raise ConfigError(
                "no destination given and none in the config's `destinations`"
            )
    for n in names:
        if n in cfg.destinations:
            specs.append(cfg.destinations[n])
        else:
            specs.append(DestSpec(name=n, spec=n, named=False))
    if mode:
        specs = [DestSpec(**{**s.__dict__, "mode": mode}) for s in specs]
    return [parse_destination(s) for s in specs]


def main(argv=None) -> int:
    args = parse_args(argv)
    if args.init:
        path = (args.config or init_config_path()).expanduser()
        if path.exists():
            console.print(
                f"[red]{escape(str(path))} already exists; not overwriting it.[/]"
            )
            return 1
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(example_config())
        console.print(
            f"Wrote an example config to [bold]{escape(str(path))}[/]; edit it, then run hbackup."
        )
        return 0

    path = (args.config or default_config_path()).expanduser()
    try:
        cfg = load_config(path)
        dests = choose_destinations(cfg, args.destinations, args.mode)
    except ConfigError as exc:
        console.print(f"[bold red]hbackup:[/] {escape(str(exc))}")
        return 2
    for warning in cfg.warnings:
        console.print(f"[yellow]hbackup: {escape(warning)}[/]")

    entries = cfg.paths
    if args.path:
        entries = [
            e
            for e in entries
            if any(
                fnmatchcase(e.name, g)
                or fnmatchcase(str(e.src), g)
                or e.name == g.strip("/")
                for g in args.path
            )
        ]
    if not entries:
        console.print(
            "[bold red]hbackup:[/] no paths to back up (check `paths` and --path)."
        )
        return 2

    with console.status("Checking destinations..."):
        for d in dests:
            d.error = check_destination(d, cfg, entries)
    explicit_failure = False
    for d in dests:
        if d.error:
            console.print(
                f"[yellow]Destination {escape(d.label)} is unavailable: {escape(d.error)}[/]"
            )
            explicit_failure |= not d.spec.named or d.label in args.destinations

    cmds = Commands(cfg, args.progress)
    staging = f"{cfg.staging}/hbackup.XXXXXX"
    pairs = make_plan(entries, dests)
    # Without the selector, everything is selected: nested paths are then
    # backed up as part of the paths containing them.
    parents = nest_parents(entries)
    top = [i for i in range(len(entries)) if parents[i] is None]
    full = resolve(entries, pairs, parents, top, range(len(dests)))
    available = full.ops
    title = f"hbackup · {path}"

    if args.dry_run:
        print_plan(entries, dests, full, cmds, staging)
        return 0
    if not available:
        print_plan(entries, dests, full, cmds, staging)
        console.print("[bold red]Nothing can be run.[/]")
        return 1
    if args.yes:
        selected = available
    elif sys.stdin.isatty() and sys.stdout.isatty() and not args.no_tui:
        stop_sudo = None
        if cfg.sudo:
            # Ask now: a password prompt cannot show while the selector is
            # up. This also lets du measure files of every owner.
            console.print("[bold]This config runs commands under sudo.[/]")
            if subprocess.run(["sudo", "-v"], check=False).returncode:
                return 1
            stop_sudo = keep_sudo_alive()
            cmds.sudo = ["sudo", "-n"]  # never prompt behind the selector
        cmds.progress = True  # rsync's overall progress feeds the panel
        try:
            # Nothing starts selected, except what the command line chose:
            # sources given with --path and destinations given as arguments.
            result = interactive(
                cfg,
                entries,
                dests,
                pairs,
                cmds,
                staging,
                title,
                preselect_sources=bool(args.path),
                preselect_dests=bool(args.destinations),
            )
        finally:
            if stop_sudo:
                stop_sudo.set()
        if result is None:
            console.print("Nothing was run.")
            return 0
        selected, live = result
        # The screen is gone: keep a record of the run in the terminal.
        for clock, style, message in live.log:
            line = Text(f"{clock} ", style="dim")
            line.append_text(Text.from_markup(message, style=style))
            console.print(line)
        console.print()
        return conclude(selected, explicit_failure, live.aborted)
    else:
        print_plan(entries, dests, full, cmds, staging)
        if not sys.stdin.isatty():
            console.print(
                "[bold red]stdin is not a terminal; pass -y to run without asking.[/]"
            )
            return 2
        try:
            answer = console.input(
                f"[bold]Run these {len(available)} operations? [y/N] [/]"
            )
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            console.print("Nothing was run.")
            return 0
        selected = available

    console.print(f"[bold]Running {len(selected)} operation(s).[/]\n")
    stop_sudo = None
    if cfg.sudo:
        if subprocess.run(["sudo", "-v"], check=False).returncode:
            return 1
        stop_sudo = keep_sudo_alive()
    runner = Runner(cfg, cmds, Reporter(say))
    try:
        runner.execute(selected)
    except KeyboardInterrupt:
        console.print("\n[bold red]Interrupted.[/]")
        print_summary(selected)
        return 130
    finally:
        runner.cleanup()
        if stop_sudo:
            stop_sudo.set()
    return conclude(selected, explicit_failure, aborted=False)


def conclude(selected: list[Op], explicit_failure: bool, aborted: bool) -> int:
    """Print the summary table; the exit status of the run."""
    print_summary(selected)
    if aborted:
        console.print("[bold yellow]Backup aborted.[/]")
        return 130
    failed = [op for op in selected if op.status == "failed"]
    if failed or explicit_failure:
        console.print("[bold red]Backup finished with failures.[/]")
        return 1
    console.print("[bold green]Backup completed.[/]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
