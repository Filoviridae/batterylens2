# BatteryLens 2

making the first one was so nice, we rebuilt it twice!

A native PySide6 (Qt) rewrite of [BatteryLens](https://github.com/Filoviridae/batterylens), a phone-style battery charge history viewer for Linux. Currently v0.1.2 -- functionally on par with the original GTK app's core viewing experience (live charts, session history, hide/restore, check-for-updates), with a couple of features (live D-Bus power signals, per-session chart style) already ported over, plus a Power Usage tab (live per-process CPU/wattage breakdown, with Firefox/Chrome tab titles) that goes beyond the original. Its own app data (hidden sessions, chart prefs) lives in `~/.local/share/batterylens2`, fully separate from the GTK app's.

## Install

One-click installer (no sudo needed -- everything installs into a private venv):
```
bash <(curl -fsSL https://raw.githubusercontent.com/Filoviridae/batterylens2/main/batterylens2-install.sh)
```
This installs to `~/.local/share/batterylens2`, sets up its own venv with PySide6/matplotlib/numpy, and adds a `batterylens2` command to `~/.local/bin`. The app menu entry and icon register themselves automatically the first time you run it.

To uninstall, see the instructions the installer prints at the end.

## Run from source

```
python3 -m venv venv
./venv/bin/pip install PySide6 matplotlib numpy
./venv/bin/python battery_lens_qt.py
```

## Releasing

`batterylens2-install.sh` is generated, not hand-written -- it embeds whatever's currently in `battery_lens_qt.py`, `battery_data.py`, `charts.py`, and the icon. Before tagging a release:
```
python3 build_installer.py
```
then commit the regenerated `batterylens2-install.sh` alongside the version bump.
