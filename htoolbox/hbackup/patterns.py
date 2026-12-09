# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""Gitignore patterns, read with the meaning inverted: a line includes, "!" excludes.

A pattern follows gitignore's rules:
  - a "/" at the start or in the middle anchors it to source_root; otherwise
    it matches at any depth ("build" is "**/build");
  - a trailing "/" makes it match directories only;
  - "*", "?" and "[...]" match within one name; "**" as a whole component
    matches any number of directories ("a/**/b", "**/b"), and a trailing
    "/**" matches everything inside;
  - "\\" escapes the next character; trailing spaces are dropped unless escaped.

A pattern is kept as components relative to source_root (or, once derived,
to a backed-up directory). Components are fnmatch globs whose literal "*",
"?" and "[" are written as "[*]", "[?]" and "[[]".
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase

_GLOB = re.compile(r"[*?\[]")


@dataclass(frozen=True)
class Pattern:
    parts: tuple[str, ...]  # glob components; "**" = any number of directories
    dir_only: bool = False


_ESCAPED = re.compile(r"\[([*?\[])\]")


def plain(comp: str) -> str | None:
    """The literal name a component stands for, or None if it has wildcards."""
    if comp == "**" or _GLOB.search(_ESCAPED.sub("", comp)):
        return None
    return _ESCAPED.sub(r"\1", comp)


def is_glob(p: Pattern) -> bool:
    return any(plain(c) is None for c in p.parts)


def _unescape(text: str) -> str:
    """Resolve backslash escapes; an escaped glob character becomes a [x] class."""
    out, i = [], 0
    while i < len(text):
        ch = text[i]
        if ch == "\\" and i + 1 < len(text):
            nxt = text[i + 1]
            out.append(f"[{nxt}]" if nxt in "*?[" else nxt)
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def parse(text: str, where: str) -> tuple[bool, Pattern]:
    """(negate, pattern) for one gitignore line, which is neither blank nor a comment."""
    # Trailing spaces are ignored unless escaped with a backslash.
    end = len(text)
    while end > 0 and text[end - 1] == " " and not (end > 1 and text[end - 2] == "\\"):
        end -= 1
    line = text[:end]
    negate = line.startswith("!")
    if negate:
        line = line[1:]
    dir_only = line.endswith("/") and not line.endswith("\\/")
    line = line.rstrip("/")
    anchored = "/" in line
    line = line.lstrip("/")
    if not line:
        raise ValueError(f"{where}: {text!r} matches nothing (an empty pattern)")
    parts = []
    for raw in line.split("/"):
        if raw in ("", ".", ".."):
            raise ValueError(
                f"{where}: {text!r} may not contain empty, '.' or '..' parts"
            )
        # "**" is special only as a whole component; elsewhere it is a "*".
        parts.append("**" if raw == "**" else _unescape(raw))
    if parts[-1] == "**":
        parts.append("*")  # "a/**": everything inside a, not a itself
    if not anchored:
        parts.insert(0, "**")  # no "/" before the end: at any depth
    # Collapse "**/**".
    collapsed = [
        p for k, p in enumerate(parts) if not (p == "**" and k and parts[k - 1] == "**")
    ]
    return negate, Pattern(tuple(collapsed), dir_only)


def literal(rel: str) -> Pattern:
    """A pattern matching exactly the directory at relative path <rel>."""
    parts = tuple(re.sub(r"([*?\[])", r"[\1]", c) for c in rel.split("/"))
    return Pattern(parts, dir_only=True)


def match(parts: tuple[str, ...], rel: tuple[str, ...]) -> bool:
    """Whether glob components <parts> match path components <rel> exactly."""
    if not parts:
        return not rel
    if parts[0] == "**":
        return any(match(parts[1:], rel[k:]) for k in range(len(rel) + 1))
    return bool(rel) and fnmatchcase(rel[0], parts[0]) and match(parts[1:], rel[1:])


def matches_member(p: Pattern, rel: tuple[str, ...], is_dir: bool) -> bool:
    """Whether <p> leaves out the entry at <rel>: it or one of its parents matches."""
    for k in range(1, len(rel) + 1):
        if p.dir_only and k == len(rel) and not is_dir:
            continue
        if match(p.parts, rel[:k]):
            return True
    return False


def derive(parts: tuple[str, ...], prefix: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The patterns that <parts> becomes inside the directory at <prefix>.

    <parts> matches prefix + X exactly when one of the results matches X; an
    empty result means it matches the directory itself.
    """
    if not prefix:
        return [parts]
    if not parts:
        return []
    if parts[0] == "**":
        out = derive(parts[1:], prefix) + derive(parts, prefix[1:])
    elif fnmatchcase(prefix[0], parts[0]):
        out = derive(parts[1:], prefix[1:])
    else:
        out = []
    return list(dict.fromkeys(out))


def describe(p: Pattern) -> str:
    """Gitignore-like text for a pattern (relative to where it is derived)."""
    return "/".join(p.parts) + ("/" if p.dir_only else "")


def to_rsync(p: Pattern) -> list[str]:
    """rsync --exclude patterns for <p>, relative to the transfer's root.

    rsync's "*" stays within a name and "**" crosses "/", but "a/**/b" does
    not match "a/b", so each inner "**" also gets a variant without it.
    """
    parts = list(p.parts)
    anchored = not (parts and parts[0] == "**")
    if not anchored:
        parts = parts[1:]  # an unanchored rsync pattern matches at any depth
    if not parts:
        parts = ["*"]
    options = [[c] if c != "**" else [None, c] for c in parts]
    out = []
    for combo in itertools.product(*options):
        body = "/".join(c for c in combo if c is not None)
        if not body:
            continue
        out.append(("/" if anchored else "") + body + ("/" if p.dir_only else ""))
    return list(dict.fromkeys(out))


_ERE_SPECIAL = set(".^$*+?()[]{}|\\")


def _ere(text: str) -> str:
    return "".join("\\" + c if c in _ERE_SPECIAL else c for c in text)


def _glob_ere(comp: str) -> str:
    """POSIX extended regex for one glob component; nothing in it matches "/"."""
    out, i, n = [], 0, len(comp)
    while i < n:
        ch = comp[i]
        if ch == "*":
            out.append("[^/]*")
        elif ch == "?":
            out.append("[^/]")
        elif ch == "[":
            j = i + 1
            if j < n and comp[j] in "!^":
                j += 1
            if j < n and comp[j] == "]":
                j += 1
            while j < n and comp[j] != "]":
                j += 1
            if j >= n:
                out.append("\\[")  # unterminated: a literal "["
            else:
                body = comp[i + 1 : j]
                if body[:1] in ("!", "^"):
                    body = "^/" + body[1:]  # a negated class must not match "/"
                out.append("[" + body.replace("\\", "\\\\") + "]")
                i = j
        else:
            out.append(_ere(ch))
        i += 1
    return "".join(out)


def to_find_regex(base: str, p: Pattern) -> str:
    """A `find -regextype posix-extended -regex` matching <p> under <base>."""
    rx = _ere(base)
    for comp in p.parts:
        rx += "(/[^/]+)*" if comp == "**" else "/" + _glob_ere(comp)
    return rx


def find_prune(base: str, patterns: list[Pattern]) -> list[str]:
    """find arguments, after the start point <base>, that skip what <patterns> match.

    Follow them with an action such as -print: it then runs for every entry
    kept. A pruned directory is not entered, so its contents are left out too.
    """
    tests: list[str] = []
    for p in patterns:
        tests += ["-regex", to_find_regex(base, p)]
        if p.dir_only:
            tests += ["-type", "d"]
        tests.append("-o")
    return ["-regextype", "posix-extended", "(", *tests, "-false", ")", "-prune", "-o"]
