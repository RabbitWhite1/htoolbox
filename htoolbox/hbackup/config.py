# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""Configuration loading and validation for hbackup."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from importlib import resources
from pathlib import Path

import yaml

from .patterns import Pattern, derive, is_glob, match, matches_member, parse, plain

LOCAL_CONFIG = Path("hbackup.yaml")
USER_CONFIG = Path("~/.config/hbackup/config.yaml")
CONFIG_ENV = "HBACKUP_CONFIG"

# Archive format -> compressor that GNU tar runs through -I (None: none / not tar).
# Every compressor is run in a deterministic mode, so an unchanged tree gives
# the same bytes and an unchanged archive is not rewritten.
FORMATS: dict[str, str | None] = {
    "tar": None,
    "tar.gz": "gzip -n",
    "tar.zst": "zstd -q -T0",
    "tar.xz": "xz -T0",
    "zip": None,
}
FORMAT_ALIASES: dict[str, str | None] = {
    "none": None,
    "off": None,
    "tgz": "tar.gz",
    "gz": "tar.gz",
    "gzip": "tar.gz",
    "zst": "tar.zst",
    "zstd": "tar.zst",
    "xz": "tar.xz",
}
MODES = ("mirror", "pack")
# Format for paths that name none, when the config sets no `compress`: tar keeps
# all metadata, zstd is fast, multi-threaded and deterministic.
DEFAULT_FORMAT = "tar.zst"
# zstd long-distance matching for tar.zst: a 2**N-byte match window (128 MiB at
# 27), or 0 for zstd's own (2 MiB at level 3). 27 is the largest window any zstd
# decompresses without flags; above it, opening needs `zstd -d --long=31`.
DEFAULT_ZSTD_LONG = 27

_TOP_KEYS = {
    "source_root",
    "sudo",
    "compress",
    "staging",
    "remote_rsync",
    "rsync_args",
    "zstd_long",
    "destinations",
    "exclude",  # removed: reported with a hint
    "paths",
}
_DEST_KEYS = {"path", "mode", "delete"}
_PATH_KEYS = {"path", "dest", "compress"}


class ConfigError(Exception):
    """The configuration file is missing or invalid."""


@dataclass
class PathEntry:
    src: Path  # absolute source directory
    name: str  # location at each destination, relative to the destination
    compress: str | None
    # What is left out, relative to src (see patterns.py): the "!" lines that
    # come after this entry, derived for its directory.
    excludes: list[Pattern] = field(default_factory=list)

    def excludes_member(self, rel: tuple[str, ...], is_dir: bool) -> bool:
        """Whether the entry at <rel> (relative to src) is left out of the backup."""
        return any(matches_member(p, rel, is_dir) for p in self.excludes)

    def leaves_out(self, path: Path) -> bool:
        """Whether the directory <path>, inside src, is left out of the backup."""
        return self.excludes_member(path.relative_to(self.src).parts, True)


@dataclass
class DestSpec:
    name: str
    spec: str  # local directory or [user@]host:/dir
    mode: str = "mirror"
    delete: bool = True
    named: bool = True  # defined in the config, not given on the command line


@dataclass
class Config:
    file: Path | None
    source_root: Path
    sudo: bool
    staging: Path
    remote_rsync: str
    rsync_args: list[str]
    zstd_long: int
    destinations: dict[str, DestSpec]
    paths: list[PathEntry]
    warnings: list[str] = field(default_factory=list)  # e.g. patterns matching nothing


def _zstd_long(value) -> int:
    if value is False or value is None:
        return 0
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not (value == 0 or 10 <= value <= 31)
    ):
        raise ConfigError(
            f"zstd_long: expected 0 (off) or a window log from 10 to 31, got {value!r}"
        )
    return value


def default_config_path() -> Path:
    """$HBACKUP_CONFIG, else ./hbackup.yaml, else ~/.config/hbackup/config.yaml."""
    if os.environ.get(CONFIG_ENV):
        return Path(os.environ[CONFIG_ENV]).expanduser()
    if LOCAL_CONFIG.is_file():
        return LOCAL_CONFIG.resolve()
    return USER_CONFIG.expanduser()


def init_config_path() -> Path:
    """Where --init writes without -c: $HBACKUP_CONFIG, else ./hbackup.yaml."""
    return Path(os.environ.get(CONFIG_ENV) or LOCAL_CONFIG).expanduser().absolute()


def example_config() -> str:
    """The commented example config shipped with the package."""
    return (resources.files(__package__) / "example.yaml").read_text()


def parse_format(value, where: str) -> str | None:
    if value is None or value is False:
        return None
    if not isinstance(value, str):
        raise ConfigError(f"{where}: expected a format name, got {value!r}")
    v = value.strip().lower()
    if v in FORMATS:
        return v
    if v in FORMAT_ALIASES:
        return FORMAT_ALIASES[v]
    choices = ", ".join(["none", *FORMATS])
    raise ConfigError(f"{where}: unknown format {value!r} (use {choices})")


def _check_keys(data: dict, allowed: set[str], where: str) -> None:
    unknown = set(data) - allowed
    if unknown:
        raise ConfigError(
            f"{where}: unknown keys {', '.join(sorted(map(str, unknown)))} "
            f"(allowed: {', '.join(sorted(allowed))})"
        )


def _str(value, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: expected a non-empty string, got {value!r}")
    return value.strip()


def _bool(value, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where}: expected true or false, got {value!r}")
    return value


def _str_list(value, where: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        raise ConfigError(f"{where}: expected a string or a list of strings")
    return [_str(v, f"{where}[{i}]") for i, v in enumerate(value)]


def _abs(value: str, base: Path) -> Path:
    p = Path(os.path.expanduser(value))
    if not p.is_absolute():
        p = base / p
    return Path(os.path.abspath(p))


@dataclass
class _Rule:
    index: int  # position in `paths`: later lines win
    negate: bool  # "!pattern": exclude
    pattern: Pattern  # relative to source_root
    text: str  # as written, for messages
    where: str
    item: dict = field(default_factory=dict)  # per-path settings of an include


def _rule_lines(raw) -> list[tuple[str, dict, str]]:
    """(line, settings, where) for each pattern line of `paths`.

    `paths` is a block of text read like a .gitignore (one pattern per line;
    blank lines and lines starting with "#" are skipped), or a YAML list of
    such lines and {path, dest, compress} mappings.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        out = []
        for n, line in enumerate(raw.splitlines(), 1):
            # As in a .gitignore: blank lines and "#" lines are skipped, and the
            # line is otherwise taken as written (parse() drops trailing spaces).
            if line.strip() and not line.startswith("#"):
                out.append((line, {}, f"paths line {n}"))
        return out
    if not isinstance(raw, list):
        raise ConfigError("paths: expected a block of lines or a list")
    out = []
    for i, item in enumerate(raw):
        where = f"paths[{i}]"
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, dict):
            raise ConfigError(f"{where}: expected a path or a mapping")
        if "exclude" in item:
            raise ConfigError(
                f"{where}: `exclude` is replaced by '!pattern' lines in `paths`,"
                " placed after this entry"
            )
        _check_keys(item, _PATH_KEYS, where)
        text = _str(item.get("path"), f"{where}.path")
        if text.startswith("#"):
            continue  # a comment, as in a .gitignore
        out.append((text, item, where))
    return out


def _parse_rules(raw) -> list[_Rule]:
    rules = []
    for index, (text, item, where) in enumerate(_rule_lines(raw)):
        try:
            negate, pattern = parse(text, where)
        except ValueError as exc:
            raise ConfigError(str(exc)) from None
        if negate and len(item) > 1:
            raise ConfigError(f"{where}: a '!' line takes no other keys")
        rules.append(_Rule(index, negate, pattern, text, where, item))
    return rules


def _find_dirs(root: Path, p: Pattern, cache: dict) -> list[Path]:
    """Directories under <root> matching include pattern <p>, sorted.

    A pattern without wildcards names one directory, whether it exists or not.
    Symbolic links are not followed or matched, as git does not.
    """
    if not is_glob(p):
        return [root.joinpath(*(plain(c) for c in p.parts))]
    fixed: list[str] = []
    for c in p.parts:
        if plain(c) is None:
            break
        fixed.append(plain(c))
    rest = p.parts[len(fixed) :]
    start = root.joinpath(*fixed)
    deep = "**" in rest
    key = (start, deep, None if deep else rest)
    if key not in cache:
        found = []
        for dirpath, dirnames, _ in os.walk(start):
            rel = Path(dirpath).relative_to(start).parts
            keep = []
            for d in dirnames:
                if os.path.islink(os.path.join(dirpath, d)):
                    continue
                # Without "**", only a matching name at this depth can lead to a match.
                if deep or (len(rel) < len(rest) and fnmatchcase(d, rest[len(rel)])):
                    keep.append(d)
                    found.append((*rel, d))
            dirnames[:] = keep if (deep or len(rel) + 1 < len(rest)) else []
        cache[key] = found
    return sorted(start.joinpath(*rel) for rel in cache[key] if match(rest, rel))


def _parse_destinations(raw, base: Path) -> dict[str, DestSpec]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError("destinations: expected a mapping of name -> destination")
    dests = {}
    for name, value in raw.items():
        where = f"destinations.{name}"
        if isinstance(value, str):
            value = {"path": value}
        if not isinstance(value, dict):
            raise ConfigError(f"{where}: expected a path or a mapping")
        _check_keys(value, _DEST_KEYS, where)
        spec = _str(value.get("path"), f"{where}.path")
        if not re.match(r"^[^/]+:", spec):  # local (scp's rule for a host)
            # Like the config's other paths: relative to the file's directory.
            spec = str(_abs(spec, base))
        mode = value.get("mode", "mirror")
        if mode not in MODES:
            raise ConfigError(f"{where}.mode: expected one of {', '.join(MODES)}")
        dests[str(name)] = DestSpec(
            name=str(name),
            spec=spec,
            mode=mode,
            delete=_bool(value.get("delete", True), f"{where}.delete"),
        )
    return dests


def load_config(path: Path) -> Config:
    try:
        raw = yaml.safe_load(path.read_text())
    except FileNotFoundError:
        raise ConfigError(
            f"config file not found: {path} (create one with `hbackup --init`, or pass -c)"
        ) from None
    except yaml.YAMLError as exc:
        hint = ""
        if "constructor for the tag '!" in str(exc):
            hint = "\nQuote entries that start with '!', e.g.  - \"!dir/sub\""
        raise ConfigError(f"{path}: invalid YAML: {exc}{hint}") from None
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: expected a mapping at the top level")
    _check_keys(raw, _TOP_KEYS, "top level")
    base = path.parent.resolve()

    # Like a .gitignore, paths are relative to the config's own directory
    # unless source_root says otherwise.
    root = raw.get("source_root")
    root = _abs(_str(root, "source_root"), base) if root else base
    default_compress = (
        parse_format(raw["compress"], "compress")
        if "compress" in raw
        else DEFAULT_FORMAT
    )
    staging = raw.get("staging")
    if staging:
        staging = _abs(_str(staging, "staging"), base)
    else:
        staging = root / ".hbackup-tmp"

    if "exclude" in raw:
        raise ConfigError(
            "exclude: now part of `paths`, gitignore-style: write each exclusion"
            " as a '!pattern' line after the paths it applies to"
        )
    rules = _parse_rules(raw.get("paths"))
    warnings: list[str] = []

    def rel_of(src: Path) -> tuple[str, ...]:
        return src.relative_to(root).parts

    def make_entry(src: Path, rule: _Rule, later: list[_Rule]) -> PathEntry:
        item, where = rule.item, rule.where
        name = src.relative_to(root).as_posix()
        if "dest" in item:
            name = _str(item["dest"], f"{where}.dest").strip("/")
        if not name or name == "." or any(p in ("..", ".") for p in name.split("/")):
            raise ConfigError(
                f"{where}: needs a `dest` (got destination name {name!r})"
            )
        compress = (
            parse_format(item["compress"], f"{where}.compress")
            if "compress" in item
            else default_compress
        )
        # Last match wins: only the exclusions below an entry apply to it.
        excludes: list[Pattern] = []
        for r in later:
            for parts in derive(r.pattern.parts, rel_of(src)):
                if parts:  # () would be the directory itself: already removed
                    excludes.append(Pattern(parts, r.pattern.dir_only))
        return PathEntry(src, name, compress, list(dict.fromkeys(excludes)))

    # Gitignore, inverted: a line adds every directory it matches as a backup
    # unit, a "!" line excludes, and the last matching line wins.
    units: dict[Path, _Rule] = {}  # a later line for a directory replaces it in place
    walks: dict = {}
    for rule in rules:
        if not rule.negate:
            if is_glob(rule.pattern) and "dest" in rule.item:
                raise ConfigError(f"{rule.where}: a pattern cannot have a `dest`")
            matches = _find_dirs(root, rule.pattern, walks)
            if is_glob(rule.pattern) and not matches:
                warnings.append(f"{rule.where}: {rule.text!r} matches no directory")
            for src in matches:
                units[src] = rule
            continue
        gone = [src for src in units if matches_member(rule.pattern, rel_of(src), True)]
        for src in gone:
            del units[src]
        inside = any(any(derive(rule.pattern.parts, rel_of(src))) for src in units)
        if not units and not gone:
            warnings.append(
                f"{rule.where}: {rule.text!r} has no effect: an exclusion applies"
                " to the lines above it"
            )
        elif not gone and not inside:
            warnings.append(f"{rule.where}: {rule.text!r} excludes nothing")

    negations = [r for r in rules if r.negate]
    entries = [
        make_entry(src, rule, [r for r in negations if r.index > rule.index])
        for src, rule in units.items()
    ]

    seen: dict[str, Path] = {}
    for e in entries:
        if e.name in seen:
            raise ConfigError(
                f"paths: {seen[e.name]} and {e.src} both go to {e.name!r}; set `dest`"
            )
        seen[e.name] = e.src
        if staging == e.src or staging.is_relative_to(e.src):
            raise ConfigError(
                f"staging ({staging}) is inside {e.src}, which is backed up; move it"
            )

    return Config(
        file=path,
        source_root=root,
        sudo=_bool(raw.get("sudo", False), "sudo"),
        staging=staging,
        remote_rsync=os.environ.get("HBACKUP_REMOTE_RSYNC")
        or _str(raw.get("remote_rsync", "rsync"), "remote_rsync"),
        rsync_args=_str_list(raw.get("rsync_args"), "rsync_args"),
        zstd_long=_zstd_long(raw.get("zstd_long", DEFAULT_ZSTD_LONG)),
        destinations=_parse_destinations(raw.get("destinations"), base),
        paths=entries,
        warnings=warnings,
    )
