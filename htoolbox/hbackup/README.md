# HToolbox - hbackup

Back up directories to local or remote destinations, either as exact rsync
mirrors or as archives that are rewritten only when their content changed.
What to back up, where, and how is described in a YAML config. Before anything
runs, you pick the operations in an interactive selector.

Requires `rsync`; `tar` (GNU, plus `gzip`/`zstd`/`xz` for compressed formats)
and `find` + `zip` for archives; `ssh` for remote destinations.

## Usage

```sh
hbackup --init                 # copy the commented example to ./hbackup.yaml
hbackup                        # choose among every destination in the config
hbackup disk                   # one named destination
hbackup /mnt/usb nas:/backup   # ad-hoc destinations (mirror unless --pack)
hbackup cloud -p 'projects/*'  # only some paths
hbackup -n                     # print the operations and exit
hbackup -y                     # run everything available without asking (cron)
```

| Option | Meaning |
| --- | --- |
| `DEST ...` | A destination name from the config, a local directory, or `[user@]host:/dir`. Default: all configured destinations. |
| `-c, --config` | Config file. Default: `$HBACKUP_CONFIG`, else `./hbackup.yaml`, else `~/.config/hbackup/config.yaml`. |
| `--pack` / `--mirror` | Use this mode for every chosen destination, overriding the config. |
| `-p, --path GLOB` | Only paths whose destination name or source path matches; repeatable. |
| `-y, --yes` | Skip the selector and run every available operation. |
| `-n, --dry-run` | Print the operations and their commands, then exit. |
| `--no-tui` | Print the operations and ask `y/N` instead of opening the selector. |
| `--progress` | Show rsync's overall progress during mirrors. |
| `--init` | Copy [example.yaml](example.yaml) to `-c`, `$HBACKUP_CONFIG` or `./hbackup.yaml` (never overwrites). |

### The selector

On a terminal, the selector shows two lists: **sources** (the config's
`paths`) above a divider, and **destinations** below it. Select each list
independently. Every selected source then goes to every selected destination;
the header shows the resulting number of operations. Pairs that cannot run,
such as a path with no format and a pack destination, are left out.

Sources are shown as a tree. When two or more paths share a leading
directory, a prefix row (e.g. `opt/`) appears with those paths indented under
it, and a chain of single directories collapses into one row (`a/b/`). The
prefix row's checkbox reflects its paths: `[x]` all, `[~]` some, `[ ]` none.
Space on it selects or deselects them all, and its size is their total.

Nothing starts selected, except what the command line chose already: sources
matched by `--path` and destinations given as `DEST` arguments. Rows that
cannot be used (a missing source, a missing or unreachable destination) are
greyed out, with the reason in the details pane.

Sizes load in the background while you choose, shown as `…` until each
arrives. Nothing on the screen is animated: it is redrawn only when you press
a key, resize the window, or a measurement arrives, so selecting text with the
mouse is not interrupted.

- **Source size** is the total of what the backup would hold, from the same
  `find` listing archives use, so it leaves out the same exclusions as the
  backup. It is prefixed with `≥` when some files could not be read; with
  `sudo: true`, `find` runs under sudo too, so it can read everything.
- **Selected size**, in the header, is the total of the selected sources.
- **Destination space** is free and total space, from `statvfs` locally or
  `df` over ssh. It turns yellow above 85% used and red above 95%.

| Key | Action |
| --- | --- |
| `↑`/`↓`, `j`/`k` | Move; crosses the divider between the lists, and from the last row into the details pane |
| `Tab`/`Shift-Tab`, `←`/`→`, `h`/`l` | Jump to the other list, or the details pane |
| `PgUp`/`PgDn`, `Home`/`End`, `g`/`G` | Move within the list; in the details pane, scroll it |
| `space` / `x` | Toggle the focused row; on a prefix row, all paths under it |
| `s` | On a greyed row (inside a selected path): back it up on its own, or merge it back |
| `e` | On a greyed row: exclude it from the selected path around it, or include it again |
| `a` | Select the whole list; press again to deselect it |
| `i` | Invert the list's selection |
| `enter` | Run the selected pairs |
| `q` / `Esc` / `Ctrl-C` | Quit without running anything |

The details pane describes the focused row. For a source, it shows its excludes
and what happens at each destination, with the exact commands for the selected
ones. For a destination, it shows the backups the selected sources make there
(even before the destination itself is selected): one line each, with what
each leaves out (`without:`) and the nested paths it holds (`includes:`), then
the sources not selected. The pane uses the room the lists leave free; if its
text still does not fit, its last line says how many lines are hidden, and its
title which lines are shown.

To scroll it, move into it: `↓` from the last destination, or `Tab`. Its
border lights up; `↑`/`↓` scroll a line, `PgUp`/`PgDn` a page, `Home`/`End` to
either end, and `↑` at the top (or `Tab`) goes back to the lists. The mouse
wheel scrolls whatever has focus: hbackup turns on the terminal's alternate
scroll mode, in which the wheel sends `↑`/`↓` on a full-screen program, while
the terminal's own mouse selection keeps working. Many terminals do this by
default; hbackup leaves the mode on when it exits, so as not to turn off a
terminal's default.

### Nested paths

A configured path can be inside another one, e.g. `A` and `A/b`. In the tree,
`A` is then a row of its own, with `b` indented under it. Nesting is decided
by source directory: a path brought back after an exclusion (e.g.
`/A/tmp/keep` after `!/A/tmp`) is not inside `A`'s backup, so it stands alone.

**Selecting a path means all of it.** While `A` is selected, the rows nested
in it are greyed out as a dim `[x]`: they are part of `A`'s backup (one
`A.tar.zst`, or one mirror of `A`) and cannot be toggled. Deselect `A` to pick
`A/b` alone; the nested rows come back with the state they had.

**Press `s` on a greyed row to split it out**: it is marked
`[s] … own backup`, gets its own backup (`A/b.tar.zst`), and `A`'s backup
leaves it out. Press `s` again to merge it back. Space on a greyed row only
shows a hint.

| Rows | Result for a pack destination |
| --- | --- |
**Press `e` on a greyed row to exclude it**: it is marked `[e]` with its path
struck through, left out of `A`'s backup, and not backed up on its own
either. Press `e` again to include it. On a mirror destination, an existing copy of an excluded
path is left alone (rsync's `--delete` never removes excluded paths), so this
is how to sync the rest of `A` without touching `A/b`. Rows nested inside an
excluded one are no longer part of `A`'s backup: they become ordinary rows you
can select on their own.

| Rows | Result for a pack destination |
| --- | --- |
| `A` selected | `A.tar.zst`, with `A/b` inside |
| `A` selected, `A/b` split out | `A.tar.zst` without `A/b`, and `A/b.tar.zst` |
| `A` selected, `A/b` excluded | `A.tar.zst` without `A/b`; `A/b` not backed up |
| `A` not selected, `A/b` selected | `A/b.tar.zst` alone |

This works at every level: a path nested in a split-out one is part of that
one's backup, and can be split out of it in turn. A path that is part of
another one's backup follows it at each destination: where `A` is skipped
(for example, it has no format and the destination packs), so is what it
includes. For a mirror destination, splitting out changes nothing on disk:
`A` without `A/b` plus `A/b` on its own is the same tree.

Without the selector (`-y`, `--no-tui`, `-n`), every path is selected and none
is split out, so only the outermost paths run. The details pane, and the `-n`
plan, show which paths are `included` in another, and which are backed up
`without` some nested paths (backed up on their own, or excluded). The selected
size in the header counts nested paths once, and leaves out excluded ones.

### Running

Enter starts the backup without leaving the screen. The lists stay as they
were, frozen, and a progress panel replaces the details pane:

- One row per operation: pending `·`, running `▶`, `✔` done or written,
  `=` unchanged, `!` warning, `✘` failed or aborted, with its elapsed time.
- The running row shows its stage (syncing, archiving, hashing, comparing,
  copying) and a progress bar. For mirrors and remote copies the bar follows
  rsync's overall progress, and its rate and ETA are shown beside it. For a
  plain `tar` archive it compares the archive's size with the measured source
  size. Where the total is unknown (compressed archives), the bar pulses and
  the bytes written are shown.
- The panel is redrawn once a second while the backup runs, and not at all
  once it has finished, so text can be selected with the mouse.
- The last few messages (warnings, and the final lines of a failing command)
  are shown under the rows.

Press `q` (or `Esc`, `Ctrl-C`) twice to abort. The running command is stopped,
and the operations still pending are not run. Once the run ends, any key
closes the screen. The full log and the summary table are then printed to the
terminal, and the exit status is 130 for an aborted run.

Size measurements stop when the backup starts, to leave the disks to it. With
`sudo: true`, the password is asked before the selector opens; sudo is then
kept alive and never prompts behind the screen. That also lets the size
measurement read files of every owner.

The summary table lists each operation's result: `done`, `written`,
`unchanged`, `warning`, `failed` or `aborted`. The exit status is 1 if anything
failed, or if a destination named on the command line was unavailable.
Without the selector (`-y`, `--no-tui`), commands print their output directly
to the terminal and the same summary follows.

## Modes

- **mirror** (default): `rsync -aAXHS --atimes --open-noatime --numeric-ids
  --modify-window=-1 --delete` into `<dest>/<path>/`. This keeps permissions,
  numeric owners, nanosecond mtimes, atimes, ACLs, all xattrs, hard links,
  sparse files, devices and specials. Excluded files that already exist at the
  destination are kept. Set `delete: false` on a destination to keep files that
  were deleted from the source.
- **pack**: one archive per path at `<dest>/<path>.<format>`. Each archive is
  built once in `staging` and delivered to every pack destination whose copy has
  a different sha256. It is put in place through a hidden `.part` file, so a
  partial archive never has the real name. Archives are built
  deterministically, so an unchanged tree is not rewritten (for tar: pax
  format, members in a bytewise-sorted list, no atime/ctime; for compressors: `gzip -n`, `zstd`,
  `xz`). Paths with `compress: none` are skipped in pack mode.

Formats (`compress`):

| Format | Notes |
| --- | --- |
| `tar.zst` (default) | tar compressed by zstd on every core, with a 128 MiB match window (`zstd_long: 27`). The same bytes for the same tree however many cores are used. |
| `tar`, `tar.gz`, `tar.xz` | Like `tar.zst`, compressed with nothing, gzip or xz. |
| `zip` | Keeps permissions, symlinks and mtime (to 2 s) only, but opens anywhere without extra software. |
| `none` | Mirror only; skipped by pack destinations. |

Every tar format keeps permissions, numeric owners, sub-second mtime, ACLs,
every xattr namespace, hard links, sparse holes, devices and specials. Aliases:
`tgz`/`gz`, `zst`/`zstd`, `xz`.

Opening `tar.zst`: with the default `zstd_long: 27` (or `0`), archives open
without flags wherever zstd works: Linux (GNU tar, `tar xf`), Windows 11 File
Explorer and 7-Zip 24.01+. On macOS, run `brew install zstd`, then
`tar --use-compress-program=unzstd -xf file.tar.zst`, or use an app such as Keka.

Above 27 (e.g. `zstd_long: 31`, a 2 GiB window), the decompressor must be
allowed the larger window, so a plain `tar xf` refuses the archive ("Window
size larger than maximum"). Use:

```sh
tar -I 'zstd -d --long=31' -xf file.tar.zst     # or: zstd -d --long=31 -c file.tar.zst | tar xf -
```

`zstd -d --long=31` opens every zstd file, including ones made with a smaller
window or none, and allocates only what the file needs, so it is safe as a
permanent alias. Whether Windows File Explorer or 7-Zip accept a 2 GiB window
is untested.

`zstd_long` trades speed for size. On a 14.3 GiB tree: no `--long` gave
1.36 GiB in 3 s; `--long=27` 1.02 GiB in 12 s; `--long=31` 0.90 GiB in 70 s,
mostly on one core, with about 2.3 GiB of memory. Changing it changes every
archive's bytes, so the next run rewrites them once.

## Config

[example.yaml](example.yaml) is a complete, commented example; `hbackup --init`
copies it. A config can sit next to the data it backs up, like a `.gitignore`:
relative paths in it (`source_root`, `staging`, local `destinations`) are
resolved against the file's own directory, `paths` are relative to
`source_root` (by default that directory too), and `hbackup` run from there
finds `./hbackup.yaml` without `-c`.

| Key | Meaning |
| --- | --- |
| `source_root` | The directory `paths` are relative to, like a `.gitignore`'s own directory. Default: the config file's directory. Everything backed up lies under it. |
| `sudo` | Run rsync/tar/find/zip under sudo (password asked once, kept alive). Default `false`. |
| `compress` | Default format for paths that name none. Default `tar.zst`; `none` means mirror only. |
| `staging` | Where archives are built. Default `<source_root>/.hbackup-tmp`. |
| `remote_rsync` | rsync on remote destinations, e.g. `sudo rsync` or `rsync --fake-super`. `$HBACKUP_REMOTE_RSYNC` wins. |
| `rsync_args` | Extra rsync options for mirrors. |
| `zstd_long` | zstd match window for `tar.zst`, as a power of two from `10` to `31`: `27` (128 MiB) by default, or `0` for zstd's own. Above 27, restoring needs `zstd -d --long=31`. |
| `destinations` | `name: <dir or host:/dir>`, or `name: {path, mode: mirror\|pack, delete: true}`. |
| `paths` | What to back up and what to leave out: see below. |

### `paths`: what to back up, gitignore-style

`paths` follows `.gitignore` syntax and matching exactly, with the meaning
inverted: a line *includes* what it matches, a `!` line *excludes*. Write it
as a block of text:

```yaml
paths: |
  /opt/certora
  /projects/*
  /data/repos
  /data/repos.*

  # rebuilt on demand
  !.venv
  !node_modules/
  !/opt/certora/tmp
  # ...but keep this one, as its own backup
  /opt/certora/tmp/keep
```

The rules are gitignore's:

- **The last matching line wins.** For each file, the last line matching it
  (or one of its parent directories) decides: an include backs it up, a `!`
  line leaves it out. So an exclusion applies to the lines above it. A `!` line
  above all includes does nothing (reported as a warning).
- **A `/` at the start or in the middle anchors a pattern** to `source_root`:
  `/build` and `a/build` name one place. **Without one**, it matches at any
  depth: `build` is any directory (or, for `!`, any file or directory) named
  `build`. A slash-less include therefore walks the whole tree to find its
  matches; anchor it (`/docs`) when you mean the top-level one.
- **A trailing `/`** matches directories only: `!build/` leaves out directories
  named `build`, not files.
- **Wildcards:** `*`, `?` and `[...]` match within one name (including names
  starting with `.`). `**` as a whole component matches any number of
  directories: `**/foo` (anywhere), `a/**/b` (`a/b`, `a/x/b`, `a/x/y/b`), and
  a trailing `a/**` (everything inside `a`). `data/repos.*` matches
  `data/repos.final` but not `data/repos`.
- **Escapes:** `\` escapes the next character (`\*` is a literal star, `\!` and
  `\#` a literal leading `!` or `#`). Trailing spaces are ignored unless
  escaped. Blank lines and lines starting with `#` are skipped; there are no
  comments after a pattern, as in gitignore.

How hbackup uses them:

- **Each directory an include matches is a backup unit**: one mirror or one
  archive. Symbolic links are not matched or followed.
- **An exclusion covering a whole unit removes it**, e.g. `/data/repos*` then
  `!/data/repos.old`. Otherwise it is left out of the units around it.
- **Unlike git, a later include inside an excluded part takes effect**: it is
  backed up as its own unit, as with `/opt/certora/tmp/keep` above. (Git cannot
  re-include anything inside an excluded directory.) A unit inside another
  unit's backup is handled as described in [Nested paths](#nested-paths).
- **Everything backed up is under `source_root`.** To back up `/etc` and your
  home together, set `source_root: /` and write `/etc` and `/home/me`.

Exclusions are applied exactly: mirrors use the equivalent rsync filters, and
archives (tar and zip) are built from a `find` listing of what to keep, so a
mirror and an archive of the same directory hold the same files. Source sizes
in the selector use the same listing.

Per-path settings need the list form, which takes the same lines (each `!`
line quoted, since a bare `!` means something else in YAML), plus mappings:

```yaml
paths:
  - "/data/repos.*"
  - {path: /data/repos.final, compress: zip}   # a later line overrides a match
  - {path: /etc, dest: system/etc, compress: tar}
  - "!.venv"
```

A mapping takes `path`, `compress` and, for a plain path (not a pattern),
`dest`: the location at the destination, by default the path relative to
`source_root`. A later line for an already matched directory replaces its
settings without moving it. An include matching nothing, or an exclusion
that excludes nothing, is reported as a warning.

Safety checks: a source directory that does not exist is skipped. A local
destination must already exist, so a typo does not get a full backup. A
destination may not be the source root, or inside a backed-up directory. A
remote host must accept `ssh` without a password prompt. `staging` may not be
inside a backed-up directory.

With `sudo: true`, rsync, tar, find and zip run as root, and so does local
`mkdir`. For remote mirrors, ssh still runs as you (`sudo -u $USER`, with
`SSH_AUTH_SOCK` passed through), so your keys and agent apply.
