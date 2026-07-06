"""BatteryLens data layer -- battery reading, session parsing, and
on-disk persistence. Pure Python + stdlib only, no GTK/Qt dependency,
so it can be shared by any UI front end (see battery_lens_gtk.py, and
the planned PySide6 port).
"""

import os
import glob
import json
import time
import datetime
from collections import Counter

SLEEP_GAP_THRESHOLD_S = 900  # 15 min
LONG_GAP_THRESHOLD_S = 86400  # 24h -- beyond this, condense the gap on charts

APP_DIR   = os.path.expanduser('~/.local/share/batterylens')
HIDDEN_FILE = os.path.join(APP_DIR, 'hidden_sessions.json')
UNKNOWN_STATES_FILE = os.path.join(APP_DIR, 'unknown_states.json')
CHART_PREFS_FILE = os.path.join(APP_DIR, 'chart_prefs.json')

DEFAULT_CHART_PREF = {'style': 'line', 'granularity_h': 1}

# ═══════════════════════════════════════════════════════════════════════════════
# DATA LAYER  (identical logic to Flask version, no HTTP)
# ═══════════════════════════════════════════════════════════════════════════════

def _read_sys_battery():
    info = {}
    for bat_path in glob.glob('/sys/class/power_supply/BAT*'):
        name = os.path.basename(bat_path)
        bat = {'name': name}
        for key in ['capacity', 'status', 'energy_now', 'energy_full',
                    'charge_now', 'charge_full', 'voltage_now', 'current_now',
                    'power_now', 'manufacturer', 'model_name', 'technology',
                    'cycle_count', 'capacity_level']:
            fpath = os.path.join(bat_path, key)
            if os.path.exists(fpath):
                try:
                    with open(fpath) as f:
                        bat[key] = f.read().strip()
                except Exception:
                    pass
        info[name] = bat
    return info

def _read_upower_history():
    all_entries = []
    unknown_entries = []
    for fpath in glob.glob('/var/lib/upower/history-charge-*.dat'):
        try:
            with open(fpath) as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith('#'):
                        continue
                    parts = line.split('\t')
                    if len(parts) >= 3:
                        try:
                            ts  = int(parts[0])
                            val = float(parts[1])
                            state = parts[2].strip()
                            # upowerd occasionally logs bogus 'unknown' rows that
                            # aren't real state transitions; keep them out of
                            # session parsing so they don't split a session that's
                            # actually still discharging.
                            if state == 'unknown':
                                unknown_entries.append({
                                    'ts': ts, 'val': val, 'state': state,
                                    'source_file': os.path.basename(fpath)
                                })
                                continue
                            all_entries.append({
                                'ts': ts, 'val': val, 'state': state,
                                'dt': datetime.datetime.fromtimestamp(ts)
                            })
                        except (ValueError, OSError):
                            pass
        except (IOError, PermissionError):
            pass
    if unknown_entries:
        def _key(e):
            return (e['ts'], e['val'], e['state'], e['source_file'])
        saved = load_unknown_states()
        seen = {_key(e) for e in saved}
        new = []
        for e in unknown_entries:
            k = _key(e)
            if k not in seen:
                seen.add(k)
                new.append(e)
        if new:
            saved.extend(new)
            saved.sort(key=lambda e: e['ts'])
            save_unknown_states(saved)
    if not all_entries:
        return [], None
    all_entries.sort(key=lambda x: x['ts'])
    charge_cap = _detect_charge_cap(all_entries)
    return _extract_sessions(all_entries, charge_cap), _extract_charging_session(all_entries)

def _detect_charge_cap(entries):
    """Best-effort detection of the % a charging streak actually tops out
    at — either 100% (no limit set) or a battery-saver/charge-limit cap
    (commonly 80%, but vendor- and user-configurable). Used to tell "still
    plugged in, held at the limit" apart from genuine idle/off time when a
    session's history goes silent after a charging streak — the kernel
    reports 'not charging' while holding, and upowerd simply stops writing
    history rows for that state, so both look identical in the log.

    Tries the kernel's own reported threshold first (accurate, and picks
    up a changed setting immediately) — only some drivers expose this, so
    falls back to the most frequently recurring charging-streak peak in
    history (a real cap recurs across cycles; a one-off partial or full
    charge doesn't), defaulting to 100% if nothing recurs."""
    for bat_path in glob.glob('/sys/class/power_supply/BAT*'):
        for fname in ('charge_control_end_threshold', 'charge_stop_threshold'):
            fpath = os.path.join(bat_path, fname)
            if os.path.exists(fpath):
                try:
                    with open(fpath) as f:
                        val = float(f.read().strip())
                    if 0 < val <= 100:
                        return val
                except (ValueError, OSError):
                    pass

    peaks = []
    running_peak = None
    for e in entries:
        if e['state'] == 'charging':
            running_peak = e['val'] if running_peak is None else max(running_peak, e['val'])
        elif running_peak is not None:
            peaks.append(running_peak)
            running_peak = None
    if running_peak is not None:
        peaks.append(running_peak)
    if not peaks:
        return 100.0

    cap, freq = Counter(round(p) for p in peaks).most_common(1)[0]
    return float(cap) if freq >= 2 else 100.0

def _extract_sessions(entries, charge_cap=100.0):
    sessions = []
    current = None
    prev_entry = None

    def _close(cur, active=False):
        if not cur or len(cur['points']) < 2:
            return None
        last = cur['points'][-1]
        cur['end']      = last['dt']
        cur['end_ts']   = last['ts']
        cur['end_pct']  = last['val']
        cur['duration_h'] = (cur['end_ts'] - cur['start_ts']) / 3600
        if cur['duration_h'] < 0.08:
            return None
        s = _finalize(cur, charge_cap)
        s['active'] = active
        return s

    for e in entries:
        if e['state'] == 'discharging':
            if current is None:
                current = {'start': e['dt'], 'start_ts': e['ts'],
                           'start_pct': e['val'], 'points': [e]}
                # A long gap since the last log entry of any kind (lid
                # closed, machine off/suspended) sits between sessions and
                # would otherwise be lost entirely. Bridge it with the real
                # prior reading so the sleep-gap logic in _finalize picks it
                # up automatically — extending duration/idle and drawing the
                # true drop on the chart, without touching active_drain.
                if prev_entry is not None and e['ts'] - prev_entry['ts'] > SLEEP_GAP_THRESHOLD_S:
                    lead = {'ts': prev_entry['ts'], 'val': prev_entry['val'],
                            'dt': prev_entry['dt'], 'state': prev_entry['state']}
                    current['points'].insert(0, lead)
                    current['start']    = lead['dt']
                    current['start_ts'] = lead['ts']
                    current['start_pct'] = lead['val']
            else:
                current['points'].append(e)
        else:
            s = _close(current)
            if s:
                sessions.append(s)
            current = None
        prev_entry = e

    if current and len(current['points']) >= 2:
        last = current['points'][-1]
        recency_s = time.time() - last['ts']
        is_active = recency_s < 1800
        s = _close(current, active=is_active)
        if s:
            sessions.append(s)

    return sessions

def _extract_charging_session(entries):
    """Returns the current in-progress charging streak — the contiguous run
    of 'charging' entries at the tail of the (sorted) log — or None if the
    device isn't currently charging or upowerd hasn't logged enough of it
    yet. Mirrors the 'active' discharge-session recency check above."""
    if not entries or entries[-1]['state'] != 'charging':
        return None
    if time.time() - entries[-1]['ts'] >= 1800:
        return None

    pts = []
    for e in reversed(entries):
        if e['state'] != 'charging':
            break
        pts.append(e)
    pts.reverse()
    if len(pts) < 2:
        return None

    start, end = pts[0], pts[-1]
    duration_h = (end['ts'] - start['ts']) / 3600
    if duration_h <= 0:
        return None
    rate = (end['val'] - start['val']) / duration_h

    return {
        'start': start['dt'], 'start_ts': start['ts'],
        'start_pct': round(start['val']), 'current_pct': round(end['val']),
        'points': pts, 'duration_h': duration_h, 'rate_pct_per_h': rate,
    }

def _finalize(s, charge_cap=100.0):
    pts   = s['points']
    drain = s['start_pct'] - s['end_pct']
    dur_h = s['duration_h']

    # A session's first point can be a synthetic "lead" bridging back
    # across a charging→discharging boundary (see _extract_sessions). If
    # that lead was 'charging' and peaked at/near the detected charge
    # limit, the gap right after it is very likely "still plugged in, held
    # at the cap" rather than genuine idle/off time — upowerd's log can't
    # tell these apart (both just go silent), so this is a best-effort
    # label, not a certainty. Capped at LONG_GAP_THRESHOLD_S: a real
    # multi-day gap ending at the cap is far more likely a genuine
    # suspend/shutdown than someone sitting plugged in for days on end —
    # confirmed against real data, where a 65h gap ending at 80% was a
    # verified reboot, and a 1h49m gap ending at 80% was verified as
    # "still at the laptop, just plugged in."
    first_gap_at_limit = (
        len(pts) > 1 and pts[0]['state'] != 'discharging'
        and abs(pts[0]['val'] - charge_cap) <= 1.5
        and (pts[1]['ts'] - pts[0]['ts']) <= LONG_GAP_THRESHOLD_S
    )

    intervals = [pts[i]['ts'] - pts[i-1]['ts'] for i in range(1, len(pts))]
    active_s = 0
    active_drain = 0
    sleep_gaps = []
    for i in range(1, len(pts)):
        gap = pts[i]['ts'] - pts[i-1]['ts']
        if gap > SLEEP_GAP_THRESHOLD_S:
            sleep_gaps.append((pts[i-1]['ts'], pts[i]['ts'], pts[i-1]['val']))
        else:
            active_s += gap
            active_drain += pts[i-1]['val'] - pts[i]['val']
    active_h = active_s / 3600

    # Rating/projection is defined (see FULL_EQUIV_TOOLTIP) as the rate
    # observed during active/screen-on time — use active_drain, not the
    # whole-session drain, so a long sleep/off gap (which can lose many
    # percentage points with zero real usage) never skews it.
    if active_drain > 0 and active_h > 0:
        full_equiv_h = active_h * (100 / active_drain)
    elif active_drain > 0:
        full_equiv_h = dur_h * (100 / active_drain)
    else:
        full_equiv_h = active_h or dur_h

    if active_h < 0.5:    usage = 'light'
    elif full_equiv_h >= 7:   usage = 'great'
    elif full_equiv_h >= 4.5: usage = 'good'
    elif full_equiv_h >= 2.5: usage = 'fair'
    else:                     usage = 'poor'

    return {
        'start': s['start'], 'end': s['end'],
        'start_ts': s['start_ts'], 'end_ts': s['end_ts'],
        'start_pct': round(s['start_pct']),
        'end_pct':   round(s['end_pct']),
        'duration_h':  dur_h,
        'active_h':    round(active_h, 3),
        'full_equiv_h': full_equiv_h,
        'drain_pct':   round(drain),
        'usage_rating': usage,
        'sleep_gaps':  sleep_gaps,
        'first_gap_at_limit': first_gap_at_limit,
        'charge_cap':  charge_cap,
        'points':      pts,
        'active':      False,
    }

def fmt_duration(hours):
    h = int(hours)
    m = int((hours - h) * 60)
    if h == 0: return f"{m}m"
    if m == 0: return f"{h}h"
    return f"{h}h {m}m"

def fmt_time_range(start_dt, end_dt):
    s = start_dt.strftime('%-I:%M %p')
    e = end_dt.strftime('%-I:%M %p')
    if start_dt.date() != end_dt.date():
        e = end_dt.strftime('%b %-d, ') + e
    return f"{s} – {e}"

def get_battery_info():
    info = _read_sys_battery()
    if not info:
        return None
    b = list(info.values())[0]
    drain_w = 0.0
    try:
        pn = int(b.get('power_now', 0))
        if pn > 0:
            drain_w = pn / 1_000_000
    except Exception:
        pass
    if drain_w == 0:
        try:
            v = int(b.get('voltage_now', 0)) / 1_000_000
            i = int(b.get('current_now', 0)) / 1_000_000
            drain_w = v * abs(i)
        except Exception:
            pass
    return {
        'status':     b.get('status', 'Unknown'),
        'capacity':   b.get('capacity', '?'),
        'model':      b.get('model_name', b.get('manufacturer', 'Battery')),
        'technology': b.get('technology', ''),
        'cycle_count': b.get('cycle_count', ''),
        'drain_w':    round(drain_w, 2),
    }


# ── Unknown-state entries persistence ─────────────────────────────────────────
# upowerd occasionally logs bogus rows (val=0, state='unknown') that aren't
# real charge/discharge transitions. They're dropped from session parsing
# (see _read_upower_history) but kept here in case the raw data is ever
# useful for debugging upowerd behaviour.

def load_unknown_states():
    try:
        with open(UNKNOWN_STATES_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return []

def save_unknown_states(entries):
    try:
        with open(UNKNOWN_STATES_FILE, 'w') as f:
            json.dump(entries, f, indent=2)
    except Exception:
        pass

# ── Hidden sessions persistence ───────────────────────────────────────────────

def load_hidden_ts():
    try:
        with open(HIDDEN_FILE) as f:
            return set(json.load(f))
    except (FileNotFoundError, json.JSONDecodeError):
        return set()

def save_hidden_ts(ts_set):
    try:
        with open(HIDDEN_FILE, 'w') as f:
            json.dump(list(ts_set), f)
    except Exception:
        pass

def resolve_hidden_idxs(sessions, hidden_ts):
    result = set()
    for i, s in enumerate(sessions):
        if int(s['start_ts']) in hidden_ts:
            result.add(i)
    return result

# ── Per-session chart style persistence ───────────────────────────────────────
# Keyed by session start_ts (same identity used for hidden sessions) so a
# session keeps its line/bar + granularity choice across app restarts even
# though sessions are re-derived from the raw upower log every launch.

def load_chart_prefs():
    try:
        with open(CHART_PREFS_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}

def save_chart_prefs(prefs):
    try:
        with open(CHART_PREFS_FILE, 'w') as f:
            json.dump(prefs, f, indent=2)
    except Exception:
        pass

def get_chart_pref(prefs, session):
    return prefs.get(str(int(session['start_ts'])), DEFAULT_CHART_PREF)
