#!/usr/bin/env python3
# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""hpower -- read-only Linux component power monitor with Rich tables.

CPU package readings use RAPL energy deltas. NVIDIA readings use nvidia-smi.
Battery charging/discharging is separate from component consumption.
Sleeping GPUs are skipped unless --wake-gpu is explicitly requested.
"""

import argparse
import csv
from contextlib import nullcontext
import datetime
import math
from pathlib import Path
import shutil
import subprocess
import time

from rich import box
from rich.console import Console
from rich.live import Live
from rich.table import Table
from rich.text import Text


def read_text(path):
    return Path(path).read_text().strip()


def number(path):
    return int(read_text(path))


def optional_text(path, default="Unknown"):
    try:
        return read_text(path)
    except OSError:
        return default


def watts(value):
    try:
        result = float(value.strip().split()[0])
        return result if math.isfinite(result) and result >= 0 else None
    except (ValueError, IndexError):
        return None


class Rapl:
    def __init__(self):
        self.packages = {}
        self.previous = {}
        for path in sorted(Path("/sys/class/powercap").glob("intel-rapl*:*")):
            name = optional_text(path / "name", "")
            if name.startswith("package-") and (path / "energy_uj").exists():
                self.packages.setdefault(name, []).append(path)
        # Prefer the MSR interface over its MMIO alias for the same package.
        for paths in self.packages.values():
            paths.sort(key=lambda p: ("mmio" in p.name, p.name))

    def sample(self):
        result = []
        for name, paths in sorted(self.packages.items()):
            error = "Unavailable"
            for path in paths:
                try:
                    before = time.monotonic()
                    energy = number(path / "energy_uj")
                    stamp = (before + time.monotonic()) / 2
                    limit = number(path / "max_energy_range_uj")
                except PermissionError:
                    error = "Permission denied; run with sudo"
                    continue
                except OSError as exc:
                    error = f"Unavailable ({exc.strerror})"
                    continue
                old = self.previous.get(name)
                self.previous[name] = (path, energy, stamp)
                power = None
                detail = "Waiting for the next sample"
                if old and old[0] == path and stamp > old[2]:
                    change = energy - old[1]
                    if change < 0:
                        change += limit
                    if change >= 0:
                        power = change / 1_000_000 / (stamp - old[2])
                        detail = f"RAPL average over {stamp - old[2]:.1f}s"
                result.append((f"CPU {name}", power, detail))
                break
            else:
                result.append((f"CPU {name}", None, error))
        if not self.packages:
            result.append(("CPU package", None, "No RAPL package counters found"))
        return result


class Nvidia:
    def __init__(self, args):
        self.args = args
        self.program = shutil.which("nvidia-smi")
        self.disabled = {}
        self.pending = []

    def sample(self):
        # Reap completed timeout children without blocking on a D-state task.
        self.pending = [p for p in self.pending if p.poll() is None]
        if self.args.no_gpu:
            return [("NVIDIA GPU", None, "Skipped (--no-gpu)")]
        if not self.program:
            return [("NVIDIA GPU", None, "nvidia-smi not found")]
        devices = []
        for path in sorted(Path("/sys/bus/pci/devices").glob("*")):
            if optional_text(path / "vendor", "") == "0x10de" and optional_text(
                path / "class", ""
            ).startswith("0x03"):
                devices.append(path)
        result = []
        for path in devices:
            label = f"NVIDIA {path.name}"
            if path.name in self.disabled:
                result.append((label, None, self.disabled[path.name]))
                continue
            state = optional_text(path / "power/runtime_status", "")
            if not self.args.wake_gpu and state != "active":
                result.append(
                    (
                        label,
                        None,
                        f"{state or 'Unknown power state'}; skipped without waking the GPU",
                    )
                )
                continue
            command = [
                self.program,
                "-i",
                path.name,
                "--query-gpu=power.draw",
                "--format=csv,noheader,nounits",
            ]
            try:
                child = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
                )
            except OSError as exc:
                result.append((label, None, f"Could not start query: {exc.strerror}"))
                continue
            try:
                stdout, stderr = child.communicate(timeout=3)
            except subprocess.TimeoutExpired:
                # kill() sends a signal but cannot guarantee termination in D
                # state. Do not call wait(), and do not create more queries.
                try:
                    child.kill()
                except ProcessLookupError:
                    pass
                child.stdout.close()
                child.stderr.close()
                self.pending.append(child)
                message = "Query timed out; disabled for this run"
                self.disabled[path.name] = message
                result.append((label, None, message))
                continue
            if child.returncode:
                message = (stderr or stdout).strip().splitlines()
                detail = message[0][:160] if message else str(child.returncode)
                self.disabled[path.name] = f"Query failed: {detail}"
                result.append((label, None, self.disabled[path.name]))
                continue
            rows = list(csv.reader(stdout.splitlines()))
            power = watts(rows[0][0]) if rows and rows[0] else None
            result.append(
                (
                    label,
                    power,
                    "Driver-reported power"
                    if power is not None
                    else "Driver did not report power",
                )
            )
        return result or [("NVIDIA GPU", None, "No NVIDIA display device found")]


class Batteries:
    def __init__(self):
        self.previous = {}

    def sample(self):
        result = []
        for path in sorted(Path("/sys/class/power_supply").glob("*")):
            if optional_text(path / "type", "") != "Battery":
                continue
            status = optional_text(path / "status")
            try:
                if (path / "power_now").exists():
                    power = abs(number(path / "power_now")) / 1_000_000
                else:
                    power = (
                        abs(number(path / "current_now") * number(path / "voltage_now"))
                        / 1e12
                    )
            except OSError:
                result.append((path.name, None, "Battery power unavailable"))
                continue
            direction = {
                "Charging": "Charging",
                "Discharging": "Discharging",
                "Full": "Full",
                "Not charging": "Not charging",
            }.get(status, status)
            note = "firmware status"
            key = "charge_now" if (path / "charge_now").exists() else "energy_now"
            try:
                quantity = number(path / key)
                previous = self.previous.get(path.name)
                self.previous[path.name] = (key, quantity)
                if previous and previous[0] == key and quantity != previous[1]:
                    direction = "Charging" if quantity > previous[1] else "Discharging"
                    note = "direction from charge/energy trend"
            except OSError:
                pass
            result.append(
                (path.name, power, f"{direction}; {note}; excluded from subtotal")
            )
        return result


def make_table(cpu_rows, gpu_rows, battery_rows, supply_root=None):
    """Render readings without adding battery flow or duplicate CPU domains."""
    timestamp = datetime.datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    table = Table(
        title=f"hpower | {timestamp}",
        box=box.ROUNDED,
        caption=(
            "Subtotal = measured CPU packages + NVIDIA GPUs; battery flow is separate. "
            "Display, memory, storage, fans, other devices and conversion losses are "
            "not measured separately. This is not whole-system or charger-input power."
        ),
        caption_style="dim",
        expand=True,
    )
    table.add_column("Component", style="cyan")
    table.add_column("Power", justify="right", no_wrap=True)
    table.add_column("Details", overflow="fold", ratio=2)
    component_rows = cpu_rows + gpu_rows
    for label, power, detail in component_rows:
        value = (
            Text(f"{power:.2f} W", style="green")
            if power is not None
            else Text("N/A", style="yellow")
        )
        table.add_row(Text(label), value, Text(detail))

    values = [power for _, power, _ in component_rows if power is not None]
    missing = any(power is None for _, power, _ in component_rows)
    subtotal = f"{sum(values):.2f} W" if values else "N/A"
    table.add_section()
    table.add_row(
        Text("Measured subtotal", style="bold"),
        Text(subtotal, style="bold yellow" if missing else "bold green"),
        Text(
            "Incomplete; not whole-system power"
            if missing
            else "CPU packages + NVIDIA GPUs only"
        ),
    )
    table.add_section()
    for label, power, detail in battery_rows:
        value = (
            Text(f"{power:.2f} W") if power is not None else Text("N/A", style="yellow")
        )
        table.add_row(Text(f"Battery {label}"), value, Text(detail))
    if not battery_rows:
        table.add_row("Battery", "N/A", "No battery found")
    supply_root = (
        Path("/sys/class/power_supply") if supply_root is None else supply_root
    )
    for path in sorted(supply_root.glob("*")):
        if optional_text(path / "type", "") == "Mains":
            online = optional_text(path / "online")
            status = {"1": "Online", "0": "Offline"}.get(online, "Unknown")
            table.add_row(Text(f"External supply {path.name}"), "--", Text(status))
    table.add_row("Charger input", "N/A", "No reliable input-power telemetry")
    return table


def interval(value):
    value = float(value)
    if not math.isfinite(value) or not 0.5 <= value <= 60:
        raise argparse.ArgumentTypeError("interval must be between 0.5 and 60 seconds")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(prog="hpower", description=__doc__)
    parser.add_argument(
        "--interval",
        type=interval,
        default=2.0,
        help="Sampling interval in seconds (default: 2).",
    )
    parser.add_argument("--once", action="store_true", help="Print one table and exit.")
    parser.add_argument(
        "--no-gpu", action="store_true", help="Do not invoke nvidia-smi."
    )
    parser.add_argument(
        "--wake-gpu",
        action="store_true",
        help="Allow querying sleeping GPUs; may increase power usage.",
    )
    args = parser.parse_args(argv)
    console = Console()
    cpu, gpu, battery = Rapl(), Nvidia(args), Batteries()
    cpu.sample()
    battery.sample()
    display = (
        Live(Text("Sampling power counters..."), console=console, auto_refresh=False)
        if console.is_terminal and not args.once
        else nullcontext()
    )
    try:
        with display as live:
            while True:
                time.sleep(args.interval)
                table = make_table(cpu.sample(), gpu.sample(), battery.sample())
                if live is not None:
                    live.update(table, refresh=True)
                else:
                    console.print(table)
                if args.once:
                    return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
