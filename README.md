# HToolbox

HToolbox is a collection of small command-line utilities and helpers for development workflows.

## Installation

Install from PyPI:

```bash
pip install htoolbox
```

Or install from source:

```bash
git clone git@github.com:RabbitWhite1/htoolbox.git $HOME/.htoolbox
cd $HOME/.htoolbox && pip install .
```

You can also install with uv:

```bash
uv tool install .
```

## Components

### vscode (codeit)

Starts VS Code server on a remote host and helps set up SSH forwarding for local access.

- Component README: [htoolbox/vscode/README.md](htoolbox/vscode/README.md)

### docker

Provides a Docker-based development environment image and usage notes.

- Component README: [htoolbox/docker/README.md](htoolbox/docker/README.md)

### downloader

Batched video downloader with rich progress output.

- Component README: [htoolbox/downloader/README.md](htoolbox/downloader/README.md)

### tmuxer

Creates and configures tmux sessions/windows/panes from CLI flags or config files.

- Component README: [htoolbox/tmuxer/README.md](htoolbox/tmuxer/README.md)

### ballast

Adaptive CPU + memory load generator that keeps total system usage near a target percentage.

- Component README: [htoolbox/ballast/README.md](htoolbox/ballast/README.md)

### hgnomectl

Controls GNOME Wayland screen power, including over SSH, without changing power management settings or the lock state.

- Component README: [htoolbox/hgnomectl/README.md](htoolbox/hgnomectl/README.md)

### hbackup

Backs up directories listed in a YAML config to local or remote destinations,
either as rsync mirrors or as deterministic archives (tar, tar.gz, tar.zst,
tar.xz, zip) that are only rewritten when they change. It supports global and
per-path excludes, and an interactive selector for choosing which operations
to run.

- Component README: [htoolbox/hbackup/README.md](htoolbox/hbackup/README.md)

### hpower

Read-only Linux component power monitor with English Rich tables. The installed
`hpower` command is implemented in [hpower.py](hpower.py).

```bash
hpower                         # refresh the table every 2 seconds
hpower --once                  # print one sample and exit
hpower --interval 5             # sample every 5 seconds
hpower --no-gpu                 # never invoke nvidia-smi
sudo "$(command -v hpower)"     # read root-only CPU RAPL counters, too
```

To run from this checkout without installing it:

```bash
~/.htoolbox/.venv/bin/python ~/.htoolbox/hpower.py --once
sudo ~/.htoolbox/.venv/bin/python ~/.htoolbox/hpower.py
```

The table shows CPU package power, NVIDIA GPU power, their measured subtotal,
battery charge/discharge power, and external supply status. RAPL package aliases
and subdomains are not counted twice. Battery power is separate from the
component subtotal. Missing sensors show `N/A`; display, memory, storage, fans,
other devices, and conversion losses are not measured separately, so the
subtotal is not whole-system consumption or charger input power.

CPU power needs readable Linux RAPL counters, usually requiring root. GPU power
requires the NVIDIA driver's `nvidia-smi`. Sleeping GPUs are skipped by default;
`--wake-gpu` allows querying them and may increase power usage. A GPU query that
times out is disabled for the rest of that run. In an interactive terminal the
table updates in place; redirected output prints successive tables. Press
Ctrl+C to stop. The tool changes no power settings or permissions.

### singularity (smagic)

Wrapper script for common singularity command workflows.

- Component README: [htoolbox/singularity/README.md](htoolbox/singularity/README.md)

### hscan

Single-file helper script in [htoolbox/hscan](htoolbox/hscan) for quick scanning tasks.

### logging.py

Shared logging utilities in [htoolbox/logging.py](htoolbox/logging.py).

### tag_version

Release helper in [tag_version](tag_version) that bumps the version in pyproject.toml and prints git tag/push commands.
