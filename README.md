# BatteryLens 2

making the first one was so nice, we rebuilt it twice!

A native PySide6 (Qt) rewrite of [BatteryLens](https://github.com/Filoviridae/batterylens), a phone-style battery charge history viewer for Linux. Currently v0.1.1 -- functionally on par with the original GTK app's core viewing experience (live charts, session history, hide/restore, check-for-updates), with a couple of features (live D-Bus power signals, per-session chart style) already ported over, plus a new Power Usage tab (live per-process CPU/wattage breakdown, with Firefox/Chrome tab titles) that goes beyond the original.

Run with:
```
python3 -m venv venv
./venv/bin/pip install PySide6 matplotlib numpy
./venv/bin/python battery_lens_qt.py
```
