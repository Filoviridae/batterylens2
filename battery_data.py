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
import threading
import subprocess
from collections import Counter

SLEEP_GAP_THRESHOLD_S = 900  # 15 min
LONG_GAP_THRESHOLD_S = 86400  # 24h -- beyond this, condense the gap on charts

APP_DIR   = os.path.expanduser('~/.local/share/batterylens2')
HIDDEN_FILE = os.path.join(APP_DIR, 'hidden_sessions.json')
UNKNOWN_STATES_FILE = os.path.join(APP_DIR, 'unknown_states.json')
CHART_PREFS_FILE = os.path.join(APP_DIR, 'chart_prefs.json')
DISMISSED_PROC_TABS_FILE = os.path.join(APP_DIR, 'dismissed_proc_tabs.json')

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


# ── Per-process power sampling ────────────────────────────────────────────────
# Samples /proc/<pid>/stat to get each process's CPU share, then attributes the
# battery's current drain wattage (from get_battery_info) proportionally. The
# sampler thread stays parked on _sampler_active until something asks for data
# via _get_cpu_percents, so it costs nothing while the Power Usage tab is closed.

_cpu_snap = {}
_cpu_snap_lock = threading.Lock()
_cpu_total_snap = 0
_proc_tree = {}  # pid -> {'name': str, 'ppid': int}, refreshed on each snapshot


def _proc_stat(pid):
    """utime + stime (in clock ticks) for a process, or None if it's gone."""
    try:
        with open(f'/proc/{pid}/stat') as f:
            parts = f.read().split()
        return int(parts[13]) + int(parts[14])
    except Exception:
        return None


def _proc_name(pid):
    try:
        with open(f'/proc/{pid}/comm') as f:
            return f.read().strip()
    except Exception:
        return ''


def _read_proc_status(pid):
    """Return (name, ppid) from /proc/<pid>/status in one read."""
    try:
        with open(f'/proc/{pid}/status') as f:
            name = ppid = None
            for line in f:
                if line.startswith('Name:'):
                    name = line.split()[1]
                elif line.startswith('PPid:'):
                    ppid = int(line.split()[1])
                if name and ppid is not None:
                    break
        return name, ppid
    except Exception:
        return None, None


def _all_pids():
    return [int(p) for p in os.listdir('/proc') if p.isdigit()]


def _cpu_total():
    try:
        with open('/proc/stat') as f:
            parts = f.readline().split()
        return sum(int(x) for x in parts[1:])
    except Exception:
        return 0


def _take_cpu_snapshot():
    """Snapshot every process's CPU ticks and the process tree in one pass."""
    global _cpu_total_snap
    snap = {}
    tree = {}
    for pid in _all_pids():
        t = _proc_stat(pid)
        if t is not None:
            snap[pid] = t
        name, ppid = _read_proc_status(pid)
        if name:
            tree[pid] = {'name': name, 'ppid': ppid or 0}
    total = _cpu_total()
    with _cpu_snap_lock:
        _cpu_snap.clear()
        _cpu_snap.update(snap)
        _cpu_total_snap = total
        _proc_tree.clear()
        _proc_tree.update(tree)


_sampler_active = threading.Event()


def _sampler_loop():
    while True:
        _sampler_active.wait()  # blocks here when inactive — zero CPU cost
        try:
            _take_cpu_snapshot()
        except Exception:
            pass
        time.sleep(12)


threading.Thread(target=_sampler_loop, daemon=True).start()


def _get_cpu_percents():
    """
    Diffs the background snapshot against a fresh sample ~0.8s later.
    Returns {pid: pct}, where pct is % of one core (matches htop) —
    /proc/stat's total already sums all cores, so proc_delta/total_delta*100
    is correct without multiplying by core count.
    """
    _sampler_active.set()
    with _cpu_snap_lock:
        have_snap = bool(_cpu_snap)
    if not have_snap:
        _take_cpu_snapshot()  # first call: sample synchronously so it isn't empty

    with _cpu_snap_lock:
        snap1 = dict(_cpu_snap)
        total1 = _cpu_total_snap

    time.sleep(0.8)

    snap2 = {}
    for pid in _all_pids():
        t = _proc_stat(pid)
        if t is not None:
            snap2[pid] = t
    total2 = _cpu_total()

    total_delta = total2 - total1
    if total_delta <= 0:
        return {}

    result = {}
    for pid, ticks2 in snap2.items():
        ticks1 = snap1.get(pid)
        if ticks1 is not None:
            delta = ticks2 - ticks1
            if delta > 0:
                result[pid] = round(100.0 * delta / total_delta, 2)
    return result


def _build_family(root_pids, tree):
    """Walk the cached process tree from a set of root PIDs to find all descendants."""
    family = set(root_pids)
    children = {}
    for pid, info in tree.items():
        children.setdefault(info['ppid'], []).append(pid)
    queue = list(root_pids)
    while queue:
        pid = queue.pop()
        for child in children.get(pid, []):
            if child not in family:
                family.add(child)
                queue.append(child)
    return family


# ── Browser tab titles (best-effort) ──────────────────────────────────────────
# Reads whatever the browser last wrote to disk (session-restore files), not
# live tab state, so this can lag behind what's actually open by however
# often the browser autosaves its session.

def _firefox_profile_roots():
    """
    Return every plausible Firefox config root directory across all common
    install methods and distro packaging conventions:
      - Upstream Mozilla default:        ~/.mozilla/firefox
      - Fedora RPM (XDG-patched):         ~/.config/mozilla/firefox
      - Generic XDG-patched distros:       ~/.config/firefox
      - Flatpak:                          ~/.var/app/org.mozilla.firefox/.mozilla/firefox
      - Snap:                             ~/snap/firefox/common/.mozilla/firefox
                                           ~/.snap/firefox/common/.mozilla/firefox
    """
    home = os.path.expanduser('~')
    return [
        os.path.join(home, '.mozilla', 'firefox'),
        os.path.join(home, '.config', 'mozilla', 'firefox'),
        os.path.join(home, '.config', 'firefox'),
        os.path.join(home, '.var', 'app', 'org.mozilla.firefox', '.mozilla', 'firefox'),
        os.path.join(home, 'snap', 'firefox', 'common', '.mozilla', 'firefox'),
        os.path.join(home, '.snap', 'firefox', 'common', '.mozilla', 'firefox'),
    ]


def _firefox_profile_dirs(debug=None):
    """
    Find actual profile directories by parsing each root's profiles.ini --
    this is authoritative (profile folder names are randomized per-install,
    e.g. 'xxxxxxxx.default-release', so guessing via glob is unreliable).

    Modern Firefox can list several profiles in one profiles.ini and scopes
    "which one this install actually launches" per-install via an
    [InstallXXXXXXXX] Default= key -- that's authoritative and takes
    priority over the legacy per-profile Default=1 flag, which can still be
    set on a long-unused profile from years ago (exactly the case that led
    to reading a stale/inactive profile's session data here). Other
    profiles are kept as fallback in case the preferred one has no session
    file. Falls back to globbing *.default* if profiles.ini is missing/
    unparseable.
    """
    import configparser
    ordered = []

    for root in _firefox_profile_roots():
        if not os.path.isdir(root):
            continue
        if debug is not None:
            debug.append(f'checking root: {root}')

        ini_path = os.path.join(root, 'profiles.ini')
        root_profiles = []
        if os.path.isfile(ini_path):
            try:
                cfg = configparser.ConfigParser()
                cfg.read(ini_path)
                path_to_dir = {}
                install_default = None
                for section in cfg.sections():
                    if section.startswith('Profile'):
                        path = cfg[section].get('Path')
                        is_relative = cfg[section].get('IsRelative', '1') == '1'
                        if path:
                            full = os.path.join(root, path) if is_relative else path
                            if os.path.isdir(full):
                                root_profiles.append(full)
                                path_to_dir[path] = full
                    elif section.startswith('Install') and install_default is None:
                        install_default = cfg[section].get('Default')
                if install_default and install_default in path_to_dir:
                    preferred = path_to_dir[install_default]
                    root_profiles = [preferred] + [p for p in root_profiles if p != preferred]
                if debug is not None:
                    debug.append(f'  profiles.ini -> {root_profiles} (install default: {install_default})')
            except Exception as e:
                if debug is not None:
                    debug.append(f'  profiles.ini parse error: {e}')

        # Fallback: glob for *.default* style folders directly
        if not root_profiles:
            globbed = glob.glob(os.path.join(root, '*.default*'))
            if globbed:
                root_profiles = globbed
                if debug is not None:
                    debug.append(f'  glob fallback -> {globbed}')

        ordered.extend(root_profiles)

    # De-duplicate while preserving order
    seen = set()
    unique = []
    for f in ordered:
        if f not in seen:
            seen.add(f)
            unique.append(f)
    return unique


def _lz4_block_decompress(raw):
    """
    Minimal pure-Python LZ4 block format decompressor (no dependencies).
    This is the raw LZ4 "block" format used inside Firefox's mozlz4 container --
    distinct from the LZ4 "frame" format, and simple enough to implement directly
    so we don't depend on a pip package or system binary being present.
    """
    out = bytearray()
    i = 0
    n = len(raw)
    while i < n:
        token = raw[i]
        i += 1
        lit_len = token >> 4
        if lit_len == 15:
            while True:
                b = raw[i]; i += 1
                lit_len += b
                if b != 255:
                    break
        out += raw[i:i + lit_len]
        i += lit_len

        if i >= n:
            break  # last sequence has no match section

        offset = raw[i] | (raw[i + 1] << 8)
        i += 2

        match_len = token & 0x0F
        if match_len == 15:
            while True:
                b = raw[i]; i += 1
                match_len += b
                if b != 255:
                    break
        match_len += 4

        start = len(out) - offset
        # Byte-by-byte copy (required: offset can be smaller than match_len,
        # meaning the match overlaps itself -- a bulk slice would be wrong here)
        for j in range(match_len):
            out.append(out[start + j])

    return bytes(out)


def _read_firefox_tabs(debug=None):
    """Return [{title, url}] from Firefox's session-restore file (any install method)."""
    def _mozlz4(path):
        try:
            with open(path, 'rb') as f:
                magic = f.read(8)
                if magic != b'mozLz40\0':
                    if debug is not None:
                        debug.append(f'bad magic in {path}: {magic!r}')
                    return None
                f.read(4)  # uncompressed size, little-endian (unused but part of format)
                compressed = f.read()

            # Primary path: our own pure-Python decompressor -- always available
            try:
                decompressed = _lz4_block_decompress(compressed)
                return decompressed.decode('utf-8')
            except Exception as e:
                if debug is not None:
                    debug.append(f'pure-python lz4 decompress failed on {path}: {e}')

            # Fallback 1: python lz4 package, if installed
            try:
                import lz4.block
                return lz4.block.decompress(compressed).decode('utf-8')
            except ImportError:
                pass
            except Exception as e:
                if debug is not None:
                    debug.append(f'lz4.block failed on {path}: {e}')

            # Fallback 2: system lz4 CLI, if installed
            import tempfile
            with tempfile.NamedTemporaryFile(delete=False, suffix='.bin') as tmp:
                tmp.write(compressed)
                tmp_path = tmp.name
            try:
                r = subprocess.run(['lz4', '-d', '-c', tmp_path],
                                    capture_output=True, timeout=3)
                if r.returncode == 0:
                    return r.stdout.decode('utf-8')
                elif debug is not None:
                    debug.append(f'lz4 cmd failed for {path}: {r.stderr.decode()[:100]}')
            finally:
                try: os.unlink(tmp_path)
                except Exception: pass
        except Exception as e:
            if debug is not None:
                debug.append(f'mozlz4 error on {path}: {e}')
        return None

    if debug is not None:
        debug.append(f'home={os.path.expanduser("~")}')
        for root in _firefox_profile_roots():
            debug.append(f'root exists={os.path.isdir(root)}: {root}')

    profile_dirs = _firefox_profile_dirs(debug=debug)
    if debug is not None:
        debug.append(f'resolved profile dirs: {profile_dirs}')

    session_filenames = [
        os.path.join('sessionstore-backups', 'recovery.jsonlz4'),
        'sessionstore.jsonlz4',
        os.path.join('sessionstore-backups', 'previous.jsonlz4'),
    ]

    tabs = []
    matched_file = None
    matched_mtime = None
    for prof_dir in profile_dirs:
        for fname in session_filenames:
            sf = os.path.join(prof_dir, fname)
            if not os.path.isfile(sf):
                continue
            if debug is not None:
                debug.append(f'trying session file: {sf}')
            raw_json = _mozlz4(sf)
            if not raw_json:
                continue
            try:
                session = json.loads(raw_json)
                for window in session.get('windows', []):
                    for tab in window.get('tabs', []):
                        entries = tab.get('entries', [])
                        if not entries:
                            continue
                        idx = max(0, min(tab.get('index', len(entries)) - 1, len(entries) - 1))
                        e = entries[idx]
                        title = e.get('title', '') or e.get('url', 'Untitled')
                        tabs.append({'title': title, 'url': e.get('url', '')})
                if tabs:
                    matched_file = sf
                    matched_mtime = os.path.getmtime(sf)
            except Exception as e:
                if debug is not None:
                    debug.append(f'json parse error on {sf}: {e}')
        if tabs:
            break
    if debug is not None:
        debug.append(f'final tab count: {len(tabs)} from {matched_file}')
    # mtime of the session file this came from -- these are periodic
    # autosaves, not live state, so callers can show how stale the list
    # might be instead of us implying certainty about what's actually open.
    return tabs, matched_mtime


def _read_chrome_tabs():
    """Best-effort tab list from Chrome/Chromium-family session binary."""
    home = os.path.expanduser('~')
    session_dirs = [
        # Native packages
        f'{home}/.config/google-chrome/Default/Sessions',
        f'{home}/.config/google-chrome-beta/Default/Sessions',
        f'{home}/.config/google-chrome-unstable/Default/Sessions',
        f'{home}/.config/chromium/Default/Sessions',
        f'{home}/.config/BraveSoftware/Brave-Browser/Default/Sessions',
        f'{home}/.config/vivaldi/Default/Sessions',
        f'{home}/.config/microsoft-edge/Default/Sessions',
        # Flatpak
        f'{home}/.var/app/com.google.Chrome/config/google-chrome/Default/Sessions',
        f'{home}/.var/app/org.chromium.Chromium/config/chromium/Default/Sessions',
        f'{home}/.var/app/com.brave.Browser/config/BraveSoftware/Brave-Browser/Default/Sessions',
        f'{home}/.var/app/com.vivaldi.Vivaldi/config/vivaldi/Default/Sessions',
        # Snap
        f'{home}/snap/chromium/common/chromium/Default/Sessions',
    ]
    tabs = []
    seen = set()
    matched_mtime = None
    for d in session_dirs:
        if not os.path.isdir(d):
            continue
        candidates = sorted(
            glob.glob(os.path.join(d, 'Tabs*')) + glob.glob(os.path.join(d, 'Session*')),
            key=os.path.getmtime, reverse=True
        )
        for path in candidates[:2]:
            try:
                mtime = os.path.getmtime(path)
                with open(path, 'rb') as f:
                    raw = f.read()
                before = len(tabs)
                i = 0
                while i < len(raw) - 4:
                    length = int.from_bytes(raw[i:i + 2], 'little')
                    if 4 < length < 512 and i + 2 + length <= len(raw):
                        candidate = raw[i + 2:i + 2 + length]
                        try:
                            text = candidate.decode('utf-8')
                            if (all(31 < ord(c) < 127 or ord(c) > 159 for c in text)
                                    and text not in seen
                                    and not text.startswith('chrome://')
                                    and len(text) > 3):
                                seen.add(text)
                                if '://' in text or text.startswith('www.'):
                                    tabs.append({'title': text, 'url': text})
                                elif any(c in text for c in ' -|:') or text[0].isupper():
                                    tabs.append({'title': text, 'url': ''})
                        except Exception:
                            pass
                    i += 1
                if len(tabs) > before:
                    matched_mtime = mtime if matched_mtime is None else max(matched_mtime, mtime)
            except Exception:
                pass
        if tabs:
            break
    # mtime of the newest session file that actually contributed tabs --
    # same "periodic autosave, not live state" caveat as Firefox's reader.
    return tabs[:40], matched_mtime


_FF_NAMES = {'firefox', 'firefox-bin', 'Firefox', 'firefox-esr'}
_CHROME_NAMES = {'chrome', 'chromium', 'chromium-browser', 'chrome.exe',
                  'google-chrome', 'google-chrome-stable', 'google-chrome-beta',
                  'brave', 'brave-browser', 'vivaldi', 'vivaldi-bin',
                  'msedge', 'microsoft-edge', 'microsoft-edge-stable'}
_SYSTEM_PREFIXES = ('kworker', 'kthread', 'ksoftirq', 'migration', 'rcu',
                     'watchdog', 'irq/', 'kswapd', 'kcompact', 'kblockd',
                     'writeback', 'oom_reaper', 'khungtask', 'kauditd')


def get_process_power():
    """
    Per-process power breakdown: watts = drain_w * (process_cpu_share / total_cpu_active).
    Groups Firefox and Chrome/Chromium into their own families (walking the
    process tree, since a browser spawns many child processes); everything
    else groups by process name. Browser tab titles aren't wired in yet —
    'tabs' is always [] for now.
    """
    drain_w = (get_battery_info() or {}).get('drain_w', 0.0)

    cpu_pcts = _get_cpu_percents()
    if not cpu_pcts:
        return {'drain_w': drain_w, 'total_cpu': 0, 'groups': [], 'sampled_at': ''}

    with _cpu_snap_lock:
        tree = dict(_proc_tree)

    procs = []
    for pid, cpu in cpu_pcts.items():
        if cpu < 0.05:
            continue
        info = tree.get(pid, {})
        name = info.get('name') or _proc_name(pid)
        if not name:
            continue
        procs.append({'pid': pid, 'name': name, 'cpu': cpu, 'ppid': info.get('ppid', 0)})
    procs.sort(key=lambda p: p['cpu'], reverse=True)

    total_cpu = sum(p['cpu'] for p in procs)

    ff_roots  = {pid for pid, info in tree.items() if info['name'] in _FF_NAMES}
    chr_roots = {pid for pid, info in tree.items() if info['name'] in _CHROME_NAMES}
    ff_family  = _build_family(ff_roots, tree)
    chr_family = _build_family(chr_roots, tree)

    # Only pay for session-file reads when the browser is actually running.
    ff_tabs,  ff_saved_at  = _read_firefox_tabs() if ff_family else ([], None)
    chr_tabs, chr_saved_at = _read_chrome_tabs()  if chr_family else ([], None)

    def _fmt_saved_at(mtime):
        return datetime.datetime.fromtimestamp(mtime).strftime('%-I:%M %p') if mtime else None

    groups = []

    def _make_group(label, icon, family_pids, tabs, tabs_saved_at, color):
        # Built straight from family_pids (a process-tree scan, independent
        # of CPU usage) rather than intersecting with the CPU-filtered
        # `procs` list -- a browser sitting idle in the background can
        # legitimately read 0% CPU across every one of its processes for a
        # whole sample, and it should show up as "still open, 0% / 0W"
        # rather than disappear as if it had quit.
        if not family_pids:
            return None
        grp_cpu = sum(cpu_pcts.get(pid, 0) for pid in family_pids)
        est_w = drain_w * (grp_cpu / total_cpu) if total_cpu > 0 else 0
        members = sorted(
            ({'pid': pid, 'name': tree[pid]['name'], 'cpu': round(cpu_pcts.get(pid, 0), 2)}
             for pid in family_pids if pid in tree),
            key=lambda x: -x['cpu'])[:8]
        return {
            'label': label, 'icon': icon, 'color': color,
            'cpu': round(grp_cpu, 1), 'est_w': round(est_w, 2),
            'procs': members,
            'tabs': tabs, 'tab_count': len(tabs), 'tabs_saved_at': _fmt_saved_at(tabs_saved_at),
        }

    ff_group  = _make_group('Firefox', '🦊', ff_family, ff_tabs, ff_saved_at, '#FF6B35')
    chr_group = _make_group('Chrome / Chromium', '🌐', chr_family, chr_tabs, chr_saved_at, '#4285F4')
    if ff_group:  groups.append(ff_group)
    if chr_group: groups.append(chr_group)

    browser_pids = ff_family | chr_family
    name_groups = {}
    for p in procs:
        if p['pid'] in browser_pids:
            continue
        ng = name_groups.setdefault(p['name'], {'cpu': 0, 'procs': []})
        ng['cpu'] += p['cpu']
        ng['procs'].append(p)

    for name, ng in sorted(name_groups.items(), key=lambda x: -x[1]['cpu']):
        if ng['cpu'] < 0.1:
            continue
        is_sys = name.startswith(_SYSTEM_PREFIXES)
        color = '#8E8E93' if is_sys else '#30B0C7'
        est_w = drain_w * (ng['cpu'] / total_cpu) if total_cpu > 0 else 0
        groups.append({
            'label': name, 'icon': '⚙️' if is_sys else '📦', 'color': color,
            'cpu': round(ng['cpu'], 1), 'est_w': round(est_w, 2),
            'procs': [{'pid': p['pid'], 'name': p['name'], 'cpu': round(p['cpu'], 2)}
                      for p in sorted(ng['procs'], key=lambda x: -x['cpu'])[:4]],
            'tabs': [], 'tab_count': 0, 'system': is_sys,
        })

    groups.sort(key=lambda g: -g['cpu'])

    return {
        'drain_w': round(drain_w, 2),
        'total_cpu': round(total_cpu, 1),
        'groups': groups[:20],
        'sampled_at': datetime.datetime.now().strftime('%-I:%M:%S %p'),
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

# ── Dismissed browser-tab entries (Power Usage tab) ───────────────────────────
# The UI lets the user hide a stale-looking Firefox/Chrome tab entry from the
# list without actually closing the real tab (see _tab_key in
# battery_lens_qt.py). Persisted so a dismissed entry doesn't pop back up the
# next time the app starts, since there's no live "this tab really closed"
# signal to key off of -- just the user's own judgment call.

def load_dismissed_proc_tabs():
    try:
        with open(DISMISSED_PROC_TABS_FILE) as f:
            return {tuple(entry) for entry in json.load(f)}
    except (FileNotFoundError, json.JSONDecodeError):
        return set()

def save_dismissed_proc_tabs(keys):
    try:
        os.makedirs(APP_DIR, exist_ok=True)
        with open(DISMISSED_PROC_TABS_FILE, 'w') as f:
            json.dump([list(k) for k in keys], f, indent=2)
    except Exception:
        pass
