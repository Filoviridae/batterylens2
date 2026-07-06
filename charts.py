"""BatteryLens chart layer -- matplotlib figure generation, returned as raw
PNG bytes (not a GTK/Qt-specific image type) so any UI toolkit can wrap the
bytes into its own image object (GdkPixbuf.Pixbuf, QPixmap, etc.) with a
thin adapter of its own. No GTK/Qt dependency here.

Also centralizes the dark-theme colour palette, since both the GTK CSS/Qt
QSS themes and these charts need to agree on the same colours.
"""

import io
import math
import datetime

import matplotlib
matplotlib.use('agg')
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import matplotlib.transforms as mtransforms
import numpy as np
from matplotlib.ticker import FuncFormatter, MaxNLocator

from battery_data import SLEEP_GAP_THRESHOLD_S, LONG_GAP_THRESHOLD_S, fmt_duration

LONG_GAP_DISPLAY_H = 0.12     # fixed on-chart width given to any condensed gap

# ── Colour palette (matches the GTK/Qt dark theme) ───────────────────────────
BG      = '#1C1C1E'
BG2     = '#2C2C2E'
BG3     = '#3A3A3C'
TEXT    = '#FFFFFF'
SUBTEXT = '#8E8E93'
GREAT   = '#34C759'
GOOD    = '#30B0C7'
FAIR    = '#FF9F0A'
POOR    = '#FF3B30'
ACTIVE  = '#007AFF'
SLEEP_LINE = '#6E6E7A'

RATING_COLORS = {'great': GREAT, 'good': GOOD, 'fair': FAIR,
                 'poor': POOR, 'active': ACTIVE, 'light': SUBTEXT}


def _fig_to_png_bytes(fig, dpi=150, tight=True):
    """Render a matplotlib figure to raw PNG bytes.

    tight=False skips bbox_inches='tight' — that crop happens after
    ax.get_position() is captured elsewhere, so it silently invalidates any
    figure-relative bbox fractions computed beforehand (needed for mapping
    cursor position to data points for hover tooltips)."""
    buf = io.BytesIO()
    kwargs = dict(bbox_inches='tight') if tight else {}
    fig.savefig(buf, format='png', dpi=dpi,
                facecolor=fig.get_facecolor(), **kwargs)
    return buf.getvalue()


def _compress_xs(pts):
    """Map each point to an on-chart x position in hours, collapsing any
    gap longer than LONG_GAP_THRESHOLD_S (e.g. the machine off/suspended
    for days) down to a small fixed width — otherwise a multi-day gap
    stretches the axis so far that the real (often much shorter) active
    portion of the session gets squashed into an unreadable sliver. The
    true skipped duration is still conveyed via a text annotation drawn
    over the condensed segment (see _draw_discharge_line), not its width.

    Returns (xs, breaks) where breaks is a list of (disp_x_start,
    disp_x_end, real_start_h, real_end_h) for each condensed gap.
    """
    xs = [0.0]
    breaks = []
    for i in range(1, len(pts)):
        gap_s = pts[i]['ts'] - pts[i-1]['ts']
        real_h = (pts[i]['ts'] - pts[0]['ts']) / 3600
        if gap_s > LONG_GAP_THRESHOLD_S:
            disp = xs[-1] + LONG_GAP_DISPLAY_H
            real_prev_h = (pts[i-1]['ts'] - pts[0]['ts']) / 3600
            breaks.append((xs[-1], disp, real_prev_h, real_h))
        else:
            disp = xs[-1] + gap_s / 3600
        xs.append(disp)
    return xs, breaks


def _smart_xticks(ax, xs, pts=None, breaks=None, max_h=None):
    # Smaller candidates matter for a freshly-started active session, which
    # might only have ~1 hour (or less) of data. Pick whichever step lands
    # the tick count closest to the middle of a 4-9 tick sweet spot, rather
    # than the first exact match — consecutive candidates' [4,9]-tick windows
    # don't all overlap (e.g. 0.1h and 0.25h leave a gap around 0.9-1.0h), so
    # "first match, else 24h" used to silently fall through to a useless
    # single "0h, 24h" tick pair for durations landing in one of those gaps.
    nice = [0.05, 0.1, 0.25, 0.5, 1, 2, 3, 4, 6, 8, 12, 24]
    disp_max = max_h if max_h is not None else (xs[-1] if xs else 0)
    # matplotlib silently widens the axis to fit any tick outside the current
    # xlim (confirmed: set_xticks([x]) with x > xlim[1] moves xlim[1] to x) —
    # so an off-by-one tick past disp_max doesn't just look odd, it blows the
    # compressed axis back out to whatever that stray tick's position was.
    # Every candidate list below must be hard-clipped to disp_max.
    eps = 1e-9

    if not breaks:
        step = min(nice, key=lambda s: abs(disp_max / s - 6))
        ticks = [t for t in np.arange(0, disp_max + step, step) if t <= disp_max + eps]
        ax.set_xticks(ticks)
        ax.set_xticklabels([f'{x:.0f}h' if x == int(x) else f'{x:.1f}h' for x in ticks],
                           color=SUBTEXT, fontsize=8)
        return

    # One or more gaps were condensed, so a single global step (picked from
    # the mostly-condensed real duration) is the wrong tool — it's either
    # so coarse the real (usually short) active portion gets zero ticks, or
    # it lands candidates inside the condensed span with nowhere sane to put
    # them. Instead, tick each contiguous "run" between condensed gaps on
    # its own scale: real hours map 1:1 to display hours *within* a run (by
    # construction of _compress_xs), so each run gets exactly the same
    # nice-step treatment as an uncondensed chart, just offset to where that
    # run actually sits.
    real_last_h = (pts[-1]['ts'] - pts[0]['ts']) / 3600
    real_max_h = real_last_h + max(0, disp_max - xs[-1])

    runs = []  # (real_start_h, real_end_h, disp_start, disp_end)
    real_cursor, disp_cursor = 0.0, 0.0
    for disp_start, disp_end, real_start_h, real_end_h in breaks:
        runs.append((real_cursor, real_start_h, disp_cursor, disp_start))
        real_cursor, disp_cursor = real_end_h, disp_end
    runs.append((real_cursor, real_max_h, disp_cursor, disp_max))

    tick_positions, tick_labels = [], []
    seen = set()
    for real_start_h, real_end_h, disp_start, disp_end in runs:
        span = real_end_h - real_start_h
        if span <= eps:
            candidates = [real_start_h]
        else:
            step = min(nice, key=lambda s: abs(span / s - 6))
            lo = math.floor((real_start_h - eps) / step) * step
            candidates = [c for c in np.arange(lo, real_end_h + step, step)
                          if real_start_h - eps <= c <= real_end_h + eps]
        for c in candidates:
            frac = (c - real_start_h) / span if span > eps else 0
            d = disp_start + frac * (disp_end - disp_start)
            if d > disp_max + eps:
                continue
            key = round(d, 4)
            if key in seen:
                continue
            seen.add(key)
            tick_positions.append(d)
            tick_labels.append(f'{c:.0f}h' if c == int(c) else f'{c:.1f}h')

    ax.set_xticks(tick_positions)
    ax.set_xticklabels(tick_labels, color=SUBTEXT, fontsize=8)


def _fmt_gap_duration(hours):
    d, h = int(hours // 24), int(hours % 24)
    if d > 0:
        return f'{d}d {h}h' if h else f'{d}d'
    return fmt_duration(hours)


def _style_ax(ax, fig):
    ax.set_facecolor(BG2)
    fig.patch.set_facecolor(BG2)
    ax.yaxis.grid(True, color=BG3, linewidth=0.7)
    ax.set_axisbelow(True)
    ax.xaxis.grid(False)
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.spines['bottom'].set_color(BG3)
    ax.spines['left'].set_visible(False)
    ax.tick_params(colors=SUBTEXT, which='both', length=0, labelsize=8)
    # Let matplotlib auto-pick gridlines that actually fall within whatever
    # ylim gets set later, instead of fixed 0/25/50/75/100 positions — those
    # go missing entirely on a zoomed-in range (e.g. a fresh active session
    # that's only dropped a few percent), leaving just one visible gridline.
    # integer=True forces whole-number tick positions — without it, a
    # gridline can land at e.g. 97.5% while its label is rounded to "98%",
    # making a data point that's genuinely at 98% look off the line.
    ax.yaxis.set_major_locator(MaxNLocator(nbins=5, steps=[1, 2, 5, 10], integer=True))
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f'{v:.0f}%'))


def _draw_discharge_line(ax, pts, xs, ys, color, show_points=False):
    """Draw solid line for active periods, dashed for sleep gaps."""
    active_xs, active_ys = [xs[0]], [ys[0]]
    any_sleep = False
    first_sleep = True
    first_active = [True]
    # Bigger + a contrasting edge — the chart is rendered at high DPI then
    # downscaled to fit the display width, so small same-color markers
    # shrink into the line itself and disappear after that downscale
    point_kwargs = dict(marker='o', markersize=6,
                         markeredgewidth=1, markeredgecolor=BG2) if show_points else {}

    def flush(rxs, rys):
        if len(rxs) < 2:
            return
        ax.fill_between(rxs, rys, alpha=0.2, color=color, zorder=3)
        lbl = 'Active' if first_active[0] else None
        ax.plot(rxs, rys, color=color, linewidth=2.5,
                solid_capstyle='round', zorder=5, label=lbl, **point_kwargs)
        if first_active[0]:
            ax.plot(rxs[0], rys[0], 'o', color=color, markersize=7,
                    zorder=6, markerfacecolor=BG2, markeredgewidth=2)
            first_active[0] = False

    for i in range(1, len(pts)):
        gap = pts[i]['ts'] - pts[i-1]['ts']
        if gap > SLEEP_GAP_THRESHOLD_S:
            any_sleep = True
            flush(active_xs, active_ys)
            lbl = 'Sleeping' if first_sleep else None
            ax.plot([xs[i-1], xs[i]], [ys[i-1], ys[i]],
                    color=SLEEP_LINE, linewidth=1.5, linestyle='--',
                    alpha=0.7, zorder=4, label=lbl, **point_kwargs)
            first_sleep = False
            if gap > LONG_GAP_THRESHOLD_S:
                # Condensed on the x-axis (see _compress_xs) to a near-zero
                # width — the actual duration is shown in a badge above the
                # chart (_show_session_detail), not here. This just marks the
                # break as a long sleep with the same moon glyph, so it reads
                # as "more of the same, just longer" rather than a new symbol.
                mid_x = (xs[i-1] + xs[i]) / 2
                moon_y = min(max(ys[i-1], ys[i]) + 4, 97)
                offset_t = mtransforms.offset_copy(
                    ax.transData, fig=ax.figure, x=2.2, y=2.6, units='points')
                ax.scatter([mid_x], [moon_y], s=46, color=SLEEP_LINE, zorder=7,
                           linewidths=0)
                ax.scatter([mid_x], [moon_y], s=38, color=BG2, zorder=8,
                           transform=offset_t, linewidths=0)
            active_xs, active_ys = [xs[i]], [ys[i]]
        else:
            active_xs.append(xs[i])
            active_ys.append(ys[i])

    flush(active_xs, active_ys)
    ax.plot(xs[-1], ys[-1], 'o', color=color, markersize=7, zorder=6)

    if any_sleep:
        ax.legend(fontsize=8, facecolor=BG2, edgecolor=BG3,
                  labelcolor=SUBTEXT, loc='upper right')


def make_detail_png(session, dpi=150, show_points=False):
    """Returns (png_bytes, meta) — meta captures the axes' bounding box as a
    figure-relative fraction (independent of any later display scaling) plus
    the data range, so a hover handler can map cursor position back to the
    nearest data point without re-deriving matplotlib's tight_layout math."""
    pts = session['points']
    xs, breaks = _compress_xs(pts)
    ys  = [p['val'] for p in pts]
    color = RATING_COLORS.get(
        'active' if session.get('active') else session['usage_rating'], GOOD)

    xlim = (min(xs) - 0.05, max(xs) + 0.05)
    ylim = (max(0, min(ys) - 10), 100)

    fig, ax = plt.subplots(figsize=(6.5, 2.8))
    _style_ax(ax, fig)
    ax.set_xlim(*xlim)
    ax.set_ylim(*ylim)
    _draw_discharge_line(ax, pts, xs, ys, color, show_points=show_points)
    _smart_xticks(ax, xs, pts=pts, breaks=breaks)
    plt.tight_layout(pad=0.4)
    bbox = ax.get_position()
    png_bytes = _fig_to_png_bytes(fig, dpi, tight=False)
    plt.close(fig)

    meta = {
        'bbox': (bbox.x0, bbox.y0, bbox.x1, bbox.y1),
        'xlim': xlim,
        'ylim': ylim,
        'points': [
            (x, p['val'], datetime.datetime.fromtimestamp(p['ts']).strftime('%-I:%M %p'))
            for x, p in zip(xs, pts)
        ],
    }
    return png_bytes, meta


def _bucket_session(session, granularity_h):
    """Bucket a session's points into fixed granularity_h-hour buckets from
    the first reading onward. A bucket is 'real' if an actual sample falls
    within half a bucket-width of its mark, else 'idle' — held at the last
    real value seen so far (approved over a no-data marker: see the idle-bar
    mockup discussion). Unlike the line chart, this needs no long-gap/
    compression handling at all — every bucket is the same width regardless
    of how long a real gap behind it actually was."""
    pts = session['points']
    start_ts, end_ts = pts[0]['ts'], pts[-1]['ts']
    bucket_s = granularity_h * 3600
    tol_s = bucket_s / 2
    n_buckets = int((end_ts - start_ts) // bucket_s) + 1

    buckets = []
    pi = 0
    last_val = pts[0]['val']
    for b in range(n_buckets + 1):
        bucket_ts = start_ts + b * bucket_s
        while pi + 1 < len(pts) and pts[pi + 1]['ts'] <= bucket_ts + tol_s:
            pi += 1
        nearest = pts[pi]
        is_real = abs(nearest['ts'] - bucket_ts) <= tol_s
        val = nearest['val'] if is_real else last_val
        if is_real:
            last_val = val
        buckets.append({'ts': bucket_ts, 'val': val, 'real': is_real})
    return buckets


def make_detail_bar_png(session, granularity_h=1, dpi=150):
    """Bar-chart alternative to make_detail_png -- same (png_bytes, meta)
    interface so the existing hover wiring works unchanged. Right-aligned
    y-axis and date-boundary separators mirror the approved mockup."""
    buckets = _bucket_session(session, granularity_h)
    color = RATING_COLORS.get(
        'active' if session.get('active') else session['usage_rating'], GOOD)
    n = len(buckets)
    bar_w = 0.82

    fig, ax = plt.subplots(figsize=(6.5, 2.8))
    _style_ax(ax, fig)
    ax.yaxis.tick_right()
    ax.yaxis.set_label_position('right')
    ax.yaxis.set_major_locator(MaxNLocator(nbins=3, steps=[5, 10], integer=True))
    xlim = (-0.6, n - 0.4)
    ylim = (0, 100)
    ax.set_xlim(*xlim)
    ax.set_ylim(*ylim)

    # Rounded-top bars (matches the approved Motorola-style mockup). A plain
    # ax.bar() can't round corners, so each bar is a FancyBboxPatch instead.
    # mutation_aspect must equal (axes pixel width / axes pixel height) /
    # (x data-range / y data-range) — i.e. pixels-per-x-unit divided by
    # pixels-per-y-unit — so the rounding looks circular in actual on-screen
    # pixels despite x (bucket index, range ~n) and y (0-100%) living on
    # wildly different data scales. Getting the ratio direction backwards
    # here silently produces a mutation_aspect ~30-150x too small and the
    # rounding vanishes rather than looking stretched, which is what made
    # this bug so easy to mistake for "no rounding at all, in any version."
    xrange_data = (n - 0.4) - (-0.6)
    yrange_data = 100
    axes_px_aspect = 2.38  # measured axes-box width/height once chrome/labels are laid out
    mutation_aspect = axes_px_aspect * (yrange_data / xrange_data)
    for i, b in enumerate(buckets):
        val = b['val']
        if val <= 0:
            continue
        patch = mpatches.FancyBboxPatch(
            (i - bar_w / 2, 0), bar_w, val,
            boxstyle='round,pad=0,rounding_size=0.16',
            mutation_aspect=mutation_aspect, linewidth=0, zorder=3,
            facecolor=color if b['real'] else SLEEP_LINE,
            alpha=1.0 if b['real'] else 0.55)
        ax.add_patch(patch)

    tick_positions, tick_labels = [], []
    prev_date = None
    last_date_label_i = None
    # A day boundary can fall just a few buckets after the previous one (a
    # session starting late in the day), which would overlap the previous
    # date label's text — the dashed boundary line is cheap to always draw,
    # but the text itself is only worth showing with enough room to read.
    min_label_gap = max(8, round(n * 0.10))
    label_every = max(1, round(6 / granularity_h))
    for i, b in enumerate(buckets):
        dt = datetime.datetime.fromtimestamp(b['ts'])
        if dt.date() != prev_date:
            ax.axvline(x=i - 0.5, color=BG3, linewidth=1, linestyle='--', zorder=1)
            if last_date_label_i is None or i - last_date_label_i >= min_label_gap:
                ax.text(i - 0.5, 102, dt.strftime('%a %-m/%d'), fontsize=8,
                        color=SUBTEXT, ha='left', fontweight='600')
                last_date_label_i = i
            prev_date = dt.date()
        elif i % label_every == 0:
            tick_positions.append(i)
            tick_labels.append(dt.strftime('%-I%p').lower())
    ax.set_xticks(tick_positions)
    ax.set_xticklabels(tick_labels, color=SUBTEXT, fontsize=8)

    plt.tight_layout(pad=0.4)
    bbox = ax.get_position()
    png_bytes = _fig_to_png_bytes(fig, dpi, tight=False)
    plt.close(fig)

    meta = {
        'bbox': (bbox.x0, bbox.y0, bbox.x1, bbox.y1),
        'xlim': xlim,
        'ylim': ylim,
        'points': [
            (i, b['val'], datetime.datetime.fromtimestamp(b['ts']).strftime('%-I:%M %p')
             + ('' if b['real'] else ' (idle)'))
            for i, b in enumerate(buckets)
        ],
    }
    return png_bytes, meta


def make_overview_png(sessions, dpi=150):
    recent = [s for s in sessions if not s.get('active')][:10]
    recent.reverse()
    if not recent:
        return None
    labels = [s['start'].strftime('%b %-d') for s in recent]
    values = [min(s['full_equiv_h'], 14) for s in recent]
    colors = [RATING_COLORS.get(s['usage_rating'], GOOD) for s in recent]

    fig, ax = plt.subplots(figsize=(6.5, 2.5))
    _style_ax(ax, fig)
    bars = ax.bar(range(len(labels)), values, color=colors, width=0.6, zorder=3)
    for bar, val in zip(bars, values):
        ax.text(bar.get_x() + bar.get_width() / 2, bar.get_height() + 0.1,
                f'{val:.1f}h', ha='center', va='bottom',
                color=TEXT, fontsize=7.5, fontweight='600')
    ax.set_xticks(range(len(labels)))
    ax.set_xticklabels(labels, color=SUBTEXT, fontsize=8)
    ax.set_ylim(0, max(values) * 1.35 + 0.5)
    ax.set_yticks([])
    ax.spines['left'].set_visible(False)
    plt.tight_layout(pad=0.4)
    png_bytes = _fig_to_png_bytes(fig, dpi)
    plt.close(fig)
    return png_bytes


def make_estimate_png(session, avg_rate, current_pct, rolling_rate, dpi=150):
    pts  = session['points']
    xs, breaks = _compress_xs(pts)
    ys   = [p['val'] for p in pts]
    now_h = xs[-1]

    fig, ax = plt.subplots(figsize=(6.5, 2.8))
    _style_ax(ax, fig)

    proj_end = now_h + (current_pct / avg_rate) if avg_rate > 0 else now_h + 2
    ax.set_xlim(-0.05, max(xs[-1] + 0.5, proj_end + 0.3))
    ax.set_ylim(0, 100)

    _draw_discharge_line(ax, pts, xs, ys, ACTIVE)

    if avg_rate > 0:
        pxs = np.linspace(now_h, proj_end, 60)
        pys = [max(0, current_pct - avg_rate * (x - now_h)) for x in pxs]
        ax.plot(pxs, pys, color=SUBTEXT, linewidth=1.5, linestyle='--',
                label='Session avg est.', alpha=0.7, zorder=6)

    if rolling_rate and rolling_rate > 0:
        rend = now_h + (current_pct / rolling_rate)
        rxs  = np.linspace(now_h, rend, 60)
        rys  = [max(0, current_pct - rolling_rate * (x - now_h)) for x in rxs]
        ax.plot(rxs, rys, color=FAIR, linewidth=2, linestyle=':',
                label='Current load est.', alpha=0.9, zorder=6)

    ax.axvspan(now_h, ax.get_xlim()[1], alpha=0.04, color='white')
    ax.legend(fontsize=8, facecolor=BG2, edgecolor=BG3,
              labelcolor=SUBTEXT, loc='upper right')
    _smart_xticks(ax, xs, pts=pts, breaks=breaks, max_h=ax.get_xlim()[1])
    plt.tight_layout(pad=0.4)
    png_bytes = _fig_to_png_bytes(fig, dpi)
    plt.close(fig)
    return png_bytes


def make_sparkline_png(session, dpi=120):
    pts = session['points']
    xs, _breaks = _compress_xs(pts)
    ys  = [p['val'] for p in pts]
    color = RATING_COLORS.get(
        'active' if session.get('active') else session['usage_rating'], GOOD)

    fig, ax = plt.subplots(figsize=(2.8, 0.75))
    fig.patch.set_alpha(0)
    ax.set_facecolor('none')
    ax.fill_between(xs, ys, alpha=0.18, color=color)
    ax.plot(xs, ys, color=color, linewidth=1.8, solid_capstyle='round')
    ax.plot(xs[-1], ys[-1], 'o', color=color, markersize=4, zorder=5)
    ax.set_xlim(min(xs) - 0.03, max(xs) + 0.03)
    ax.set_ylim(max(0, min(ys) - 8), min(105, max(ys) + 8))
    ax.axis('off')
    plt.tight_layout(pad=0)

    buf = io.BytesIO()
    fig.savefig(buf, format='png', dpi=dpi, bbox_inches='tight',
                transparent=True, pad_inches=0)
    plt.close(fig)
    return buf.getvalue()


def make_charging_png(charging, dpi=150):
    pts = charging['points']
    xs  = [(p['ts'] - pts[0]['ts']) / 3600 for p in pts]
    ys  = [p['val'] for p in pts]

    fig, ax = plt.subplots(figsize=(6.5, 2.8))
    _style_ax(ax, fig)
    ax.set_xlim(min(xs) - 0.02, max(xs) + 0.02)
    ax.set_ylim(max(0, min(ys) - 5), min(100, max(ys) + 5))
    ax.fill_between(xs, ys, alpha=0.2, color=GREAT, zorder=3)
    ax.plot(xs, ys, color=GREAT, linewidth=2.5, solid_capstyle='round', zorder=5)
    ax.plot(xs[-1], ys[-1], 'o', color=GREAT, markersize=7, zorder=6)
    _smart_xticks(ax, max(xs) or 0.1)
    plt.tight_layout(pad=0.4)
    png_bytes = _fig_to_png_bytes(fig, dpi)
    plt.close(fig)
    return png_bytes
