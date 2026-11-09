# HToolbox - hgnomectl

Control GNOME Wayland screen power over the desktop user's session D-Bus,
including from SSH. Requires a running GNOME Wayland session and `gdbus` on PATH.
Install HToolbox as described in the [project README](../../README.md).

## Usage

```sh
hgnomectl screen on
hgnomectl screen off
hgnomectl screen --help
```

Both operations use `org.freedesktop.DBus.Properties.Set` on
`org.gnome.Mutter.DisplayConfig` at `/org/gnome/Mutter/DisplayConfig`.
They set `PowerSaveMode` to an `int32` value of `0` (on) or `3` (off), respectively.
They share the same D-Bus call logic.

The command exits with status `0` when Mutter accepts the request, `1` for an
execution or D-Bus error, and `2` for invalid arguments. Errors are reported to
stderr, including the D-Bus error details when available. Requests time out
after 10 seconds.

## SSH and Sunshine/Moonlight

Connect as the same user who is logged into the GNOME desktop:

```sh
# Before starting a Moonlight stream that uses Sunshine KMS capture:
ssh desktop-user@laptop 'hgnomectl screen on'

# After remote use has ended and you have confirmed GNOME is locked:
ssh desktop-user@laptop 'hgnomectl screen off'
```

If `DBUS_SESSION_BUS_ADDRESS` is missing or empty, `hgnomectl` uses
`unix:path=/run/user/<current-user-uid>/bus` for its child process. An existing
address is preserved. You can also specify the address explicitly on the target:

```sh
export DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$(id -u)/bus"
hgnomectl screen on
```

Screen power changes affect only the current runtime state. They do not write
persistent power management settings, survive a reboot, or lock or unlock GNOME.
The command does not check whether GNOME is locked; confirm that separately
before turning the screen off. GNOME may subsequently change screen power in
response to idle policy or user input.

Turning display output off may prevent Sunshine from capturing frames. A
successful request does not guarantee capture is ready or keep the screen awake.
Mutter exposes this as a global screen power setting, so it may also affect
connected external displays; it does not select the laptop's built-in panel.
Hardware and driver behavior can vary. See the
[Mutter DisplayConfig API](https://gitlab.gnome.org/GNOME/mutter/-/blob/main/data/dbus-interfaces/org.gnome.Mutter.DisplayConfig.xml).
