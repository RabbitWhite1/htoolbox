# Copyright (c) 2025 Zhanghan Wang
# SPDX-License-Identifier: MIT

"""Control GNOME Wayland screen power through Mutter's session D-Bus API."""

import argparse
import os
import subprocess
import sys

DISPLAY_CONFIG = "org.gnome.Mutter.DisplayConfig"
DISPLAY_CONFIG_PATH = "/org/gnome/Mutter/DisplayConfig"
SCREEN_MODES = {"on": 0, "off": 3}


def set_screen_power(mode: int) -> None:
    """Set Mutter's runtime PowerSaveMode without changing the lock state."""
    env = os.environ.copy()
    if not env.get("DBUS_SESSION_BUS_ADDRESS"):
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{os.getuid()}/bus"

    subprocess.run(
        [
            "gdbus",
            "call",
            "--session",
            "--dest",
            DISPLAY_CONFIG,
            "--object-path",
            DISPLAY_CONFIG_PATH,
            "--method",
            "org.freedesktop.DBus.Properties.Set",
            DISPLAY_CONFIG,
            "PowerSaveMode",
            f"<int32 {mode}>",
        ],
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=10,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="hgnomectl",
        description="Control GNOME Wayland screen power without changing the lock state.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    screen = commands.add_parser(
        "screen",
        help="Turn screen power on or off.",
        description=(
            "Change runtime screen power only. This does not lock or unlock GNOME. "
            "Turning the screen off may interrupt Sunshine capture."
        ),
    )
    screen.add_argument(
        "state", choices=SCREEN_MODES, help="Requested screen power state."
    )
    args = parser.parse_args(argv)

    try:
        set_screen_power(SCREEN_MODES[args.state])
    except FileNotFoundError:
        print(
            "hgnomectl: gdbus was not found. Install it and ensure it is on PATH.",
            file=sys.stderr,
        )
        return 1
    except subprocess.CalledProcessError as exc:
        detail = (
            exc.stderr.strip() or exc.stdout.strip() or "No error details returned."
        )
        print(
            f"hgnomectl: screen {args.state} failed (gdbus exit {exc.returncode}): {detail}\n"
            "Run as the GNOME desktop user and check DBUS_SESSION_BUS_ADDRESS.",
            file=sys.stderr,
        )
        return 1
    except subprocess.TimeoutExpired:
        print(
            "hgnomectl: the screen power request timed out after 10 seconds.",
            file=sys.stderr,
        )
        return 1
    except OSError as exc:
        print(f"hgnomectl: could not run gdbus: {exc}", file=sys.stderr)
        return 1

    print(f"Screen power {args.state} requested.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
