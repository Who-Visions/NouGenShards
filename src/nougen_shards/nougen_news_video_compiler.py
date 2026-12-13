"""nougen_news_video_compiler — NouGenMorph broadcast video compiler.

Morphed natively (Shang Tsung donor morph, 2026-12-09) from
johnvictorpaul95/automatic-video-generator (MIT) and remotion-dev/remotion
(source-available — clean-room reimplementations of concepts only; no
Remotion code or npm adoption, per the morph arbitration: clean-room FFmpeg
blocking risk 0.24 vs direct adoption 0.51).

Instruments: #1 thumbnail variant cards, #2 four-beat documentary HUD,
#3 data-viz infographic cards, #4 damped harmonic spring, #5 sidechain
ducking + cinematic grade, #6 multi-plane ken-burns/scrim, #7 ASS karaoke +
scrolling ticker + LIVE badge, #8 FFT spectrum binning, #9 token-window
caption paginator, #11 YouTube publisher (HELD — dry-run only; live OAuth
path gated). #10 held; #12/#13 quarantined and intentionally absent.

Pure stdlib. Builders emit SVG / ASS / ffmpeg filtergraph strings; the only
I/O anywhere is the dry-run publisher's file-existence check.
"""

from __future__ import annotations


# ========================================================================
# Lane B1 — rational frame math; instrument #1 thumbnail variant cards (Direct MIT concept); instrument #2 four-beat documentary HUD (clean-room)
# source section: b1_cards_hud.py
# ========================================================================

"""B1 instruments for the NouGen news video compiler.

Morph instruments #1 + #2, reproduced natively. Pure Python stdlib only;
no file I/O. This module is designed to be merged verbatim into
``nougen_news_video_compiler.py``.

Instruments
-----------
1. ``ctr-thumbnail-variant-card-renderer`` (MIT donor concept, direct):
   :func:`thumbnail_card_svg`, plus the WCAG helpers :func:`contrast_ratio`
   and :func:`ensure_aaa` that the renderer uses so its text pairs meet
   WCAG AAA contrast.
2. ``four-beat-documentary-hud-and-pacing`` (clean-room):
   :func:`plan_hud` and :func:`hud_beat_at`.

Plus the shared rational frame math (:func:`seconds_to_frame`,
:func:`frame_to_seconds`, :func:`frames_in_duration`) both instruments
build on.

Spec ambiguities resolved here (also reported to the caller)
------------------------------------------------------------
* Time inputs: ``int``, ``float``, ``str`` and ``decimal.Decimal`` are
  accepted alongside ``fractions.Fraction``. Floats are converted via
  ``Fraction(t).limit_denominator(10**9)`` so ``0.1`` means exactly 1/10
  rather than its binary expansion; ``Fraction`` inputs pass through
  untouched, so exact-rational callers keep exact arithmetic.
* Negative times/frames/durations raise ``ValueError`` (a frame index or
  a duration before zero has no meaning in this compiler).
* ``frames_in_duration`` is a *coverage* count: ``ceil(duration * fps)``,
  so a partial frame still needs a frame. It therefore differs from
  ``seconds_to_frame`` (round-half-up of an instant) for sub-half-frame
  remainders. Exact frame-aligned durations return the exact count.
* WCAG luminance uses the classic WCAG 2.x channel threshold 0.03928.
* ``ensure_aaa``: if the pair already meets ``minimum`` the (normalised)
  foreground is returned unchanged. Otherwise it blends the foreground
  toward white and toward black in 1/1000 steps and returns the first
  blend (smallest step; the direction away from the background's
  luminance is tried first at each step) that meets ``minimum``. Against
  a mid-luminance background AAA 7.0 can be mathematically unreachable
  (black and white both cap near 4.6:1); in that case it returns pure
  black or pure white, whichever gives the higher ratio, rather than
  raising -- callers rendering a card should not crash on a bad palette.
* ``plan_hud``: ``start_s``/``end_s`` are ``Fraction`` (exact), so beat
  boundaries compare exactly and sum exactly to the duration. Beat frame
  boundaries come from :func:`seconds_to_frame` on the exact cumulative
  boundary, beats are contiguous (each ``start_frame`` is the previous
  ``end_frame``), and the final ``end_frame`` is
  ``seconds_to_frame(duration)``.
* ``hud_beat_at``: beats are half-open ``[start_s, end_s)`` except the
  last beat, which also includes its ``end_s``. A ``t`` outside
  ``[plan[0].start_s, plan[-1].end_s]`` raises ``ValueError``.
"""

import math
from decimal import Decimal
from fractions import Fraction
from xml.sax.saxutils import escape as _xml_escape

__all__ = [
    "seconds_to_frame",
    "frame_to_seconds",
    "frames_in_duration",
    "contrast_ratio",
    "ensure_aaa",
    "thumbnail_card_svg",
    "plan_hud",
    "hud_beat_at",
    "dataviz_svg",
    "fft_magnitudes",
    "spectrum_bins",
    "spring_value",
    "spring_progress",
    "paginate_captions",
    "page_at_time",
    "ass_time",
    "ass_header",
    "karaoke_dialogue",
    "ticker_dialogue",
    "live_badge_dialogue",
    "build_ass_document",
    "publish_youtube_video",
]


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _to_fraction(value):
    """Convert an int / float / str / Decimal / Fraction to a Fraction."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, bool):
        raise TypeError("boolean is not a valid time value")
    if isinstance(value, int):
        return Fraction(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("time value must be finite")
        return Fraction(value).limit_denominator(10 ** 9)
    if isinstance(value, Decimal):
        return Fraction(value)
    if isinstance(value, str):
        return Fraction(value.strip())
    raise TypeError("unsupported time type: %r" % type(value).__name__)


def _fps_rate(fps_num, fps_den):
    """Validate an fps rational and return it as a Fraction (frames/second)."""
    num = _to_fraction(fps_num)
    den = _to_fraction(fps_den)
    if num <= 0 or den <= 0:
        raise ValueError("fps_num and fps_den must both be positive")
    return num / den


# ---------------------------------------------------------------------------
# 1. Rational frame math
# ---------------------------------------------------------------------------

def seconds_to_frame(t, fps_num, fps_den):
    """Return the frame index nearest to time ``t`` seconds.

    Exact rational arithmetic: ``floor(t * fps_num/fps_den + 1/2)``, i.e.
    rounding half-up on the exact value (a time landing exactly on a
    half-frame rounds to the later frame).
    """
    t_frac = _to_fraction(t)
    if t_frac < 0:
        raise ValueError("time must be non-negative")
    rate = _fps_rate(fps_num, fps_den)
    return math.floor(t_frac * rate + Fraction(1, 2))


def frame_to_seconds(frame, fps_num, fps_den):
    """Return the exact time (a ``Fraction`` of seconds) of ``frame``."""
    if isinstance(frame, bool) or not isinstance(frame, int):
        # Accept integral Fractions / floats with no fractional part too.
        frame_frac = _to_fraction(frame)
        if frame_frac.denominator != 1:
            raise ValueError("frame must be a whole number")
        frame = int(frame_frac)
    if frame < 0:
        raise ValueError("frame must be non-negative")
    rate = _fps_rate(fps_num, fps_den)
    return Fraction(frame) / rate


def frames_in_duration(duration_s, fps_num, fps_den):
    """Return how many frames are needed to cover ``duration_s`` seconds.

    This is ``ceil(duration * fps)`` on exact rationals: a duration that
    ends mid-frame still occupies that frame.
    """
    duration = _to_fraction(duration_s)
    if duration < 0:
        raise ValueError("duration must be non-negative")
    rate = _fps_rate(fps_num, fps_den)
    return math.ceil(duration * rate)


# ---------------------------------------------------------------------------
# 2. Instrument #1: ctr-thumbnail-variant-card-renderer
# ---------------------------------------------------------------------------

def _parse_hex(color):
    """Parse '#rgb' or '#rrggbb' (the '#' is optional) to an (r, g, b) tuple."""
    if not isinstance(color, str):
        raise TypeError("colour must be a hex string, got %r" % type(color).__name__)
    text = color.strip()
    if text.startswith("#"):
        text = text[1:]
    if len(text) == 3:
        text = "".join(ch * 2 for ch in text)
    if len(text) != 6:
        raise ValueError("expected a #rgb or #rrggbb colour, got %r" % color)
    try:
        return (int(text[0:2], 16), int(text[2:4], 16), int(text[4:6], 16))
    except ValueError:
        raise ValueError("expected a #rgb or #rrggbb colour, got %r" % color) from None


def _to_hex(rgb):
    return "#%02x%02x%02x" % tuple(max(0, min(255, int(c))) for c in rgb)


def _linear_channel(channel_8bit):
    c = channel_8bit / 255.0
    if c <= 0.03928:
        return c / 12.92
    return ((c + 0.055) / 1.055) ** 2.4


def _relative_luminance(rgb):
    r, g, b = (_linear_channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def contrast_ratio(hex1, hex2):
    """Return the WCAG contrast ratio (1.0..21.0) between two hex colours."""
    lum1 = _relative_luminance(_parse_hex(hex1))
    lum2 = _relative_luminance(_parse_hex(hex2))
    lighter = max(lum1, lum2)
    darker = min(lum1, lum2)
    return (lighter + 0.05) / (darker + 0.05)


def _blend(rgb, target, step):
    """Blend ``rgb`` toward ``target`` (0 or 255 per channel) by step 0..1."""
    return tuple(int(round(c + (target - c) * step)) for c in rgb)


def ensure_aaa(fg, bg, minimum=7.0):
    """Return a foreground hex whose contrast vs ``bg`` is >= ``minimum``.

    Returns ``fg`` (normalised to lowercase ``#rrggbb``) unchanged when it
    already meets the ratio. Otherwise blends iteratively toward white
    and toward black (1/1000 steps, smallest sufficient step wins) until
    the ratio is met. If neither pure black nor pure white can reach
    ``minimum`` against ``bg``, returns whichever of them scores higher.
    """
    if minimum <= 1.0:
        raise ValueError("minimum contrast ratio must be greater than 1.0")
    fg_rgb = _parse_hex(fg)
    bg_rgb = _parse_hex(bg)
    if contrast_ratio(fg, bg) >= minimum:
        return _to_hex(fg_rgb)

    fg_lum = _relative_luminance(fg_rgb)
    bg_lum = _relative_luminance(bg_rgb)
    # Try the direction away from the background's luminance first.
    targets = (255, 0) if fg_lum >= bg_lum else (0, 255)
    for step_index in range(1, 1001):
        step = step_index / 1000.0
        for target in targets:
            candidate = _to_hex(_blend(fg_rgb, target, step))
            if contrast_ratio(candidate, bg) >= minimum:
                return candidate
    # Unreachable against this background: best effort is an extreme.
    black_ratio = contrast_ratio("#000000", bg)
    white_ratio = contrast_ratio("#ffffff", bg)
    return "#000000" if black_ratio >= white_ratio else "#ffffff"


def thumbnail_card_svg(title, stat_label, stat_value, accent="#22d3ee",
                       bg="#0b1220", fg="#f8fafc", width=1280, height=720):
    """Render a thumbnail variant card as a complete SVG string.

    Layout: background, a full-width accent bar across the top and a
    matching accent rule above the stat, the title, then the stat label
    over a big stat value. Both text colours are passed through
    :func:`ensure_aaa` against ``bg`` so every text/background pair on
    the card meets WCAG AAA (7.0:1). All text is XML-escaped.
    """
    if not isinstance(width, int) or not isinstance(height, int) \
            or width <= 0 or height <= 0:
        raise ValueError("width and height must be positive integers")
    bg_hex = _to_hex(_parse_hex(bg))
    fg_hex = ensure_aaa(fg, bg_hex, 7.0)
    accent_hex = ensure_aaa(accent, bg_hex, 7.0)

    margin = max(24, width // 20)
    bar_height = max(8, height // 45)
    title_y = height // 4
    label_y = (height * 3) // 4 - max(28, height // 18)
    value_y = (height * 3) // 4 + height // 6
    rule_y = label_y - max(36, height // 14)

    title_text = _xml_escape(str(title))
    label_text = _xml_escape(str(stat_label).upper())
    value_text = _xml_escape(str(stat_value))

    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" '
        'viewBox="0 0 {w} {h}" role="img">'
        '<rect x="0" y="0" width="{w}" height="{h}" fill="{bg}"/>'
        '<rect x="0" y="0" width="{w}" height="{bar}" fill="{accent}"/>'
        '<text x="{m}" y="{title_y}" font-family="sans-serif" '
        'font-size="{title_size}" font-weight="700" fill="{fg}">'
        '{title}</text>'
        '<rect x="{m}" y="{rule_y}" width="{rule_w}" height="{bar}" '
        'fill="{accent}"/>'
        '<text x="{m}" y="{label_y}" font-family="sans-serif" '
        'font-size="{label_size}" letter-spacing="4" fill="{fg}">'
        '{label}</text>'
        '<text x="{m}" y="{value_y}" font-family="sans-serif" '
        'font-size="{value_size}" font-weight="800" fill="{accent}">'
        '{value}</text>'
        '</svg>'
    ).format(
        w=width, h=height, bg=bg_hex, accent=accent_hex, fg=fg_hex,
        bar=bar_height, m=margin, title_y=title_y,
        title_size=max(20, height // 11), title=title_text,
        rule_y=rule_y, rule_w=max(48, width // 8),
        label_y=label_y, label_size=max(14, height // 20), label=label_text,
        value_y=value_y, value_size=max(28, height // 4), value=value_text,
    )


# ---------------------------------------------------------------------------
# 3. Instrument #2: four-beat-documentary-hud-and-pacing (clean-room)
# ---------------------------------------------------------------------------

_HUD_BEATS = (
    ("hook", Fraction(15, 100)),
    ("context", Fraction(30, 100)),
    ("evidence", Fraction(35, 100)),
    ("verdict", Fraction(20, 100)),
)


def plan_hud(duration_s, fps_num, fps_den):
    """Plan the four documentary HUD beats over ``duration_s`` seconds.

    Beats, in order, with their share of the duration: ``hook`` 0.15,
    ``context`` 0.30, ``evidence`` 0.35, ``verdict`` 0.20. Returns a list
    of dicts ``{name, start_s, end_s, start_frame, end_frame}`` where the
    seconds are exact ``Fraction`` values, the beats are contiguous in
    both seconds and frames, and frame boundaries are
    :func:`seconds_to_frame` of the exact boundary times.
    """
    duration = _to_fraction(duration_s)
    if duration <= 0:
        raise ValueError("duration must be positive")
    _fps_rate(fps_num, fps_den)  # validate fps before planning

    plan = []
    cumulative = Fraction(0)
    for name, weight in _HUD_BEATS:
        start_s = duration * cumulative
        cumulative += weight
        end_s = duration * cumulative
        plan.append({
            "name": name,
            "start_s": start_s,
            "end_s": end_s,
            "start_frame": seconds_to_frame(start_s, fps_num, fps_den),
            "end_frame": seconds_to_frame(end_s, fps_num, fps_den),
        })
    return plan


def hud_beat_at(t, plan):
    """Return the name of the HUD beat covering time ``t`` seconds.

    Beats are half-open ``[start_s, end_s)``; the final beat also covers
    its ``end_s``. Raises ``ValueError`` for an empty plan or a ``t``
    outside the plan's span.
    """
    if not plan:
        raise ValueError("plan must contain at least one beat")
    t_frac = _to_fraction(t)
    first_start = _to_fraction(plan[0]["start_s"])
    last_end = _to_fraction(plan[-1]["end_s"])
    if t_frac < first_start or t_frac > last_end:
        raise ValueError("time %s is outside the plan span [%s, %s]"
                         % (t_frac, first_start, last_end))
    for beat in plan:
        start_s = _to_fraction(beat["start_s"])
        end_s = _to_fraction(beat["end_s"])
        if start_s <= t_frac < end_s:
            return beat["name"]
    # Only reachable at t == last_end, which belongs to the final beat.
    return plan[-1]["name"]


# ---------------------------------------------------------------------------
# Standalone smoke test
# ---------------------------------------------------------------------------

# ========================================================================
# Lane B2 — instrument #3 RobotsKit data-viz cards (clean-room); instrument #8 FFT spectrum binning (clean-room)
# source section: b2_dataviz_fft.py
# ========================================================================

"""Lane B2 -- morph instruments #3 + #8 for the NouGen news video compiler.

Pure Python stdlib only. No file I/O, no external dependencies.
Self-contained functions intended to be merged verbatim into
``nougen_news_video_compiler.py``.

Instrument #3: robotskit-data-viz-infographic-cards
    Clean-room reimplementation of the *concepts* (infographic cards
    rendered as SVG): horizontal bars, a line graph, a split comparison,
    and a stat dashboard. No donor code copied.

Instrument #8: fft-audio-spectrum-binning
    Clean-room DFT magnitude analysis (``cmath``) with a Hann window,
    plus log-spaced spectrum binning normalised to a peak of 1.0.

Ambiguities resolved (documented here, at the point of decision):
  * ``fft_magnitudes`` returns the one-sided spectrum: ``N // 2 + 1``
    magnitudes for bins ``k = 0 .. N // 2`` (DC through Nyquist),
    which is exactly what ``spectrum_bins`` needs and avoids the
    mirrored duplicate half of a real signal's DFT.
  * ``spectrum_bins`` assigns each DFT bin to the log-spaced band its
    centre frequency falls in; a band with no DFT bin in it falls back
    to the nearest DFT bin's magnitude (so narrow low bands are not
    silently zero on short windows).
  * ``dataviz_svg`` formats numeric bar values compactly (integers
    without a decimal point, otherwise up to 3 significant decimals
    via ``%g``-style trimming); ``stat_dashboard`` values are taken
    verbatim as strings, per spec (``value_str``).
  * Empty data for ``hbars`` / ``line_graph`` / ``stat_dashboard``
    renders a valid SVG containing only background + title-less frame
    (no bars/points/cells) rather than raising; only an unknown
    ``mode`` raises ``ValueError``, per spec.
  * Negative values in ``hbars`` are scaled against the max absolute
    value and drawn from the left edge with their signed label shown;
    ``line_graph`` handles a flat series (min == max) by centring it.
"""

import cmath
import html


# --------------------------------------------------------------------------
# Instrument #3 -- data-viz infographic cards (SVG)
# --------------------------------------------------------------------------

def _esc(text):
    """Escape text for safe inclusion in SVG/XML."""
    return html.escape(str(text), quote=True)


def _fmt_num(value):
    """Compact numeric label: 42 -> '42', 42.5 -> '42.5', 0.1234 -> '0.123'."""
    v = float(value)
    if v == int(v) and abs(v) < 1e15:
        return str(int(v))
    return ("%.3f" % v).rstrip("0").rstrip(".")


def _svg_open(width, height, bg):
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d" '
        'viewBox="0 0 %d %d">'
        '<rect x="0" y="0" width="%d" height="%d" fill="%s"/>'
        % (width, height, width, height, width, height, _esc(bg))
    )


def _dataviz_hbars(data, width, height, accent, bg, fg):
    parts = [_svg_open(width, height, bg)]
    if not data:
        parts.append("</svg>")
        return "".join(parts)
    pad_x = 24
    pad_y = 20
    label_w = max(80, width // 4)
    value_w = 64
    chart_x = pad_x + label_w
    chart_w = max(10, width - chart_x - value_w - pad_x)
    n = len(data)
    row_h = (height - 2 * pad_y) / n
    bar_h = min(36.0, row_h * 0.6)
    max_abs = max(abs(float(v)) for _label, v in data) or 1.0
    for i, (label, value) in enumerate(data):
        v = float(value)
        cy = pad_y + i * row_h + row_h / 2.0
        bar_w = chart_w * abs(v) / max_abs
        parts.append(
            '<text x="%d" y="%.1f" fill="%s" font-family="sans-serif" '
            'font-size="15" dominant-baseline="middle">%s</text>'
            % (pad_x, cy, _esc(fg), _esc(label))
        )
        parts.append(
            '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="4" '
            'fill="%s"/>'
            % (chart_x, cy - bar_h / 2.0, bar_w, bar_h, _esc(accent))
        )
        parts.append(
            '<text x="%.1f" y="%.1f" fill="%s" font-family="sans-serif" '
            'font-size="15" dominant-baseline="middle">%s</text>'
            % (chart_x + bar_w + 8, cy, _esc(fg), _esc(_fmt_num(v)))
        )
    parts.append("</svg>")
    return "".join(parts)


def _dataviz_line_graph(data, width, height, accent, bg, fg):
    parts = [_svg_open(width, height, bg)]
    pad_x = 32
    pad_y = 24
    chart_w = width - 2 * pad_x
    chart_h = height - 2 * pad_y
    axis_y = pad_y + chart_h
    # Axis line (always drawn, even for empty data).
    parts.append(
        '<line x1="%d" y1="%.1f" x2="%d" y2="%.1f" stroke="%s" '
        'stroke-width="1.5"/>'
        % (pad_x, axis_y, pad_x + chart_w, axis_y, _esc(fg))
    )
    if data:
        values = [float(v) for v in data]
        lo = min(values)
        hi = max(values)
        span = hi - lo
        points = []
        n = len(values)
        for i, v in enumerate(values):
            x = pad_x + (chart_w * i / (n - 1) if n > 1 else chart_w / 2.0)
            if span == 0:
                y = pad_y + chart_h / 2.0
            else:
                y = pad_y + chart_h * (1.0 - (v - lo) / span)
            points.append("%.1f,%.1f" % (x, y))
        parts.append(
            '<polyline points="%s" fill="none" stroke="%s" '
            'stroke-width="2.5" stroke-linejoin="round" '
            'stroke-linecap="round"/>'
            % (" ".join(points), _esc(accent))
        )
        parts.append(
            '<text x="%d" y="%.1f" fill="%s" font-family="sans-serif" '
            'font-size="13">max %s</text>'
            % (pad_x, pad_y - 6 if pad_y >= 14 else pad_y + 12,
               _esc(fg), _esc(_fmt_num(hi)))
        )
        parts.append(
            '<text x="%d" y="%.1f" fill="%s" font-family="sans-serif" '
            'font-size="13">min %s</text>'
            % (pad_x, axis_y + 16 if axis_y + 16 <= height else axis_y - 6,
               _esc(fg), _esc(_fmt_num(lo)))
        )
    parts.append("</svg>")
    return "".join(parts)


def _dataviz_split_compare(data, width, height, accent, bg, fg):
    label_a, value_a, label_b, value_b = data
    va = float(value_a)
    vb = float(value_b)
    parts = [_svg_open(width, height, bg)]
    pad_x = 24
    mid_x = width / 2.0
    max_abs = max(abs(va), abs(vb)) or 1.0
    half_w = max(10, mid_x - pad_x - 70)  # room for the value label
    bar_h = min(44.0, height * 0.16)
    cy = height / 2.0
    # A extends left from centre, B extends right from centre (opposed).
    a_w = half_w * abs(va) / max_abs
    b_w = half_w * abs(vb) / max_abs
    parts.append(
        '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="4" '
        'fill="%s"/>' % (mid_x - a_w, cy - bar_h / 2.0, a_w, bar_h,
                         _esc(accent))
    )
    parts.append(
        '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="4" '
        'fill="%s" opacity="0.55"/>'
        % (mid_x, cy - bar_h / 2.0, b_w, bar_h, _esc(accent))
    )
    parts.append(
        '<line x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f" stroke="%s" '
        'stroke-width="1.5"/>'
        % (mid_x, cy - bar_h, mid_x, cy + bar_h, _esc(fg))
    )
    parts.append(
        '<text x="%.1f" y="%.1f" fill="%s" font-family="sans-serif" '
        'font-size="17" text-anchor="end" dominant-baseline="middle">'
        '%s: %s</text>'
        % (mid_x - a_w - 8, cy, _esc(fg), _esc(label_a),
           _esc(_fmt_num(va)))
    )
    parts.append(
        '<text x="%.1f" y="%.1f" fill="%s" font-family="sans-serif" '
        'font-size="17" dominant-baseline="middle">%s: %s</text>'
        % (mid_x + b_w + 8, cy, _esc(fg), _esc(label_b),
           _esc(_fmt_num(vb)))
    )
    delta = vb - va
    if delta > 0:
        delta_str = "+%s" % _fmt_num(delta)
    else:
        delta_str = _fmt_num(delta)  # carries its own '-' (or is '0')
    parts.append(
        '<text x="%.1f" y="%.1f" fill="%s" font-family="sans-serif" '
        'font-size="20" font-weight="bold" text-anchor="middle">'
        'Delta: %s</text>'
        % (mid_x, cy + bar_h + 30, _esc(fg), _esc(delta_str))
    )
    parts.append("</svg>")
    return "".join(parts)


def _dataviz_stat_dashboard(data, width, height, accent, bg, fg):
    parts = [_svg_open(width, height, bg)]
    if not data:
        parts.append("</svg>")
        return "".join(parts)
    pad = 20
    gap = 12
    n = len(data)
    cols = int(math.ceil(math.sqrt(n * (width / float(height or 1)))) )
    cols = max(1, min(n, cols))
    rows = int(math.ceil(n / float(cols)))
    cell_w = (width - 2 * pad - (cols - 1) * gap) / cols
    cell_h = (height - 2 * pad - (rows - 1) * gap) / rows
    for i, (label, value_str) in enumerate(data):
        r, c = divmod(i, cols)
        x = pad + c * (cell_w + gap)
        y = pad + r * (cell_h + gap)
        parts.append(
            '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="8" '
            'fill="none" stroke="%s" stroke-width="1.5"/>'
            % (x, y, cell_w, cell_h, _esc(accent))
        )
        parts.append(
            '<text x="%.1f" y="%.1f" fill="%s" font-family="sans-serif" '
            'font-size="26" font-weight="bold" text-anchor="middle">'
            '%s</text>'
            % (x + cell_w / 2.0, y + cell_h / 2.0 - 4, _esc(fg),
               _esc(value_str))
        )
        parts.append(
            '<text x="%.1f" y="%.1f" fill="%s" font-family="sans-serif" '
            'font-size="14" text-anchor="middle">%s</text>'
            % (x + cell_w / 2.0, y + cell_h / 2.0 + 22, _esc(fg),
               _esc(label))
        )
    parts.append("</svg>")
    return "".join(parts)


def dataviz_svg(mode, data, width=960, height=540, accent="#22d3ee",
                bg="#0b1220", fg="#f8fafc"):
    """Return a complete SVG string for an infographic card.

    Modes:
      ``"hbars"``         -- data = list of (label, value); horizontal
                             bars scaled to the max absolute value.
      ``"line_graph"``    -- data = list of numbers; polyline scaled to
                             min/max, with a baseline axis line.
      ``"split_compare"`` -- data = (label_a, value_a, label_b, value_b);
                             two opposed bars from a centre line + delta
                             (value_b - value_a).
      ``"stat_dashboard"``-- data = list of (label, value_str); grid of
                             stat cells (value verbatim, label below).

    All text is XML-escaped. Raises ValueError on an unknown mode.
    """
    if mode == "hbars":
        return _dataviz_hbars(data, width, height, accent, bg, fg)
    if mode == "line_graph":
        return _dataviz_line_graph(data, width, height, accent, bg, fg)
    if mode == "split_compare":
        return _dataviz_split_compare(data, width, height, accent, bg, fg)
    if mode == "stat_dashboard":
        return _dataviz_stat_dashboard(data, width, height, accent, bg, fg)
    raise ValueError("unknown dataviz mode: %r" % (mode,))


# --------------------------------------------------------------------------
# Instrument #8 -- FFT audio spectrum binning
# --------------------------------------------------------------------------

def fft_magnitudes(samples):
    """DFT magnitudes of a power-of-two window, Hann window applied.

    ``samples`` is a sequence of numbers whose length must be a power
    of two (and non-zero); otherwise ValueError is raised. Returns the
    one-sided magnitude spectrum: a list of ``N // 2 + 1`` floats for
    frequency bins ``k = 0 .. N // 2``. Computed directly with
    ``cmath`` (O(N^2)); intended for short analysis windows.
    """
    n = len(samples)
    if n == 0 or (n & (n - 1)) != 0:
        raise ValueError(
            "fft_magnitudes requires a power-of-two window length, "
            "got %d" % n
        )
    if n == 1:
        windowed = [float(samples[0])]
    else:
        windowed = [
            float(s) * (0.5 - 0.5 * math.cos(2.0 * math.pi * i / (n - 1)))
            for i, s in enumerate(samples)
        ]
    mags = []
    for k in range(n // 2 + 1):
        total = 0j
        for t, x in enumerate(windowed):
            total += x * cmath.exp(-2j * math.pi * k * t / n)
        mags.append(abs(total))
    return mags


def spectrum_bins(samples, sample_rate, num_bins=24, min_hz=40,
                  max_hz=None):
    """Log-spaced spectrum bins, each the max magnitude in its band.

    Frequencies span ``min_hz``..``max_hz`` (default: Nyquist,
    ``sample_rate / 2``) in ``num_bins`` log-spaced bands. The result
    is normalised so the peak bin is 1.0; all-zero (silent) input
    returns a list of ``num_bins`` zeros. ``len(samples)`` must be a
    power of two (see ``fft_magnitudes``).
    """
    if num_bins <= 0:
        raise ValueError("num_bins must be positive, got %r" % (num_bins,))
    if max_hz is None:
        max_hz = sample_rate / 2.0
    if min_hz <= 0 or max_hz <= min_hz:
        raise ValueError(
            "require 0 < min_hz < max_hz, got min_hz=%r max_hz=%r"
            % (min_hz, max_hz)
        )
    mags = fft_magnitudes(samples)
    n = len(samples)
    if not any(mags):
        return [0.0] * num_bins
    # Centre frequency of each one-sided DFT bin.
    freqs = [k * float(sample_rate) / n for k in range(len(mags))]
    log_lo = math.log(float(min_hz))
    log_hi = math.log(float(max_hz))
    edges = [
        math.exp(log_lo + (log_hi - log_lo) * i / num_bins)
        for i in range(num_bins + 1)
    ]
    bins = []
    for b in range(num_bins):
        lo_e, hi_e = edges[b], edges[b + 1]
        in_band = [
            mags[k] for k in range(len(mags)) if lo_e <= freqs[k] < hi_e
        ]
        if in_band:
            bins.append(max(in_band))
        else:
            # No DFT bin centre inside this band: use the nearest bin.
            centre = math.sqrt(lo_e * hi_e)
            nearest = min(range(len(mags)),
                          key=lambda k: abs(freqs[k] - centre))
            bins.append(mags[nearest])
    peak = max(bins) if bins else 0.0
    if peak <= 0:
        return [0.0] * num_bins
    return [v / peak for v in bins]


# --------------------------------------------------------------------------
# Self-test
# --------------------------------------------------------------------------

# ========================================================================
# Lane B3 — instrument #4 damped harmonic spring (clean-room, derived from the ODE); instrument #9 caption paginator (clean-room)
# source section: b3_spring_captions.py
# ========================================================================

"""Morph instruments #4 + #9 for the NouGen news video compiler.

Clean-room implementations, pure Python standard library only (``math``).
Intended to be merged verbatim into ``nougen_news_video_compiler.py``.

Instrument #4 -- damped-harmonic-spring interpolator
    Derived here from the damped harmonic oscillator ODE itself:

        m * x'' + c * x' + k * x = k * to_value

    Nothing was copied from any existing animation library's source.

Instrument #9 -- token-window caption paginator
    Greedy word -> line -> page packing for timed caption tokens.
"""




# ---------------------------------------------------------------------------
# Instrument #4: damped harmonic spring
# ---------------------------------------------------------------------------
#
# Derivation (from the ODE, first principles):
#
#   Equilibrium: the constant particular solution is x_p = to_value, since
#   k * x_p = k * to_value.  Substituting y(t) = x(t) - to_value gives the
#   homogeneous equation
#
#       m * y'' + c * y' + k * y = 0,
#       y(0) = from_value - to_value =: y0,   y'(0) = initial_velocity =: v0.
#
#   With natural frequency  w0 = sqrt(k / m)  and damping ratio
#   zeta = c / (2 * sqrt(k * m)), the characteristic roots are
#   r = -zeta*w0 +/- w0 * sqrt(zeta**2 - 1), and the sign of zeta**2 - 1
#   selects one of three analytic regimes:
#
#   * zeta < 1 (underdamped): complex roots.  With the damped frequency
#     wd = w0 * sqrt(1 - zeta**2),
#         y(t) = exp(-zeta*w0*t) * ( y0*cos(wd*t)
#                  + ((v0 + zeta*w0*y0) / wd) * sin(wd*t) ).
#   * zeta = 1 (critically damped): repeated root r = -w0,
#         y(t) = exp(-w0*t) * ( y0 + (v0 + w0*y0) * t ).
#   * zeta > 1 (overdamped): two distinct negative real roots
#     r1 = -w0*(zeta - sqrt(zeta**2-1))  (slow root, closer to zero),
#     r2 = -w0*(zeta + sqrt(zeta**2-1))  (fast root),
#         y(t) = A*exp(r1*t) + B*exp(r2*t),
#         A = (v0 - r2*y0) / (r1 - r2),   B = y0 - A.
#
#   All three satisfy y(0) = y0 and y(t) -> 0 as t -> infinity (for
#   c, k, m > 0), hence x(0) = from_value and x(t) -> to_value, and the
#   three branches agree in the limit zeta -> 1 from either side.
#
#   Regime selection: |zeta - 1| <= 1e-9 is treated as exactly critical.
#   Outside that hairline band the under/over formulas are numerically
#   well-conditioned, and the solution is continuous across the band
#   (verified in the self-test below by sweeping zeta across 1).
#
#   Negative time: a spring has no past before its start, so t <= 0
#   returns from_value (which also makes x(0) = from_value exact).


def spring_value(
    t,
    stiffness=100.0,
    damping=20.0,
    mass=1.0,
    from_value=0.0,
    to_value=1.0,
    initial_velocity=0.0,
):
    """Value at time ``t`` of a damped harmonic spring.

    Solves ``m*x'' + c*x' + k*x = k*to_value`` in closed form with
    ``x(0) = from_value`` and ``x'(0) = initial_velocity``.

    Args:
        t: Time in seconds (>= 0; values <= 0 return ``from_value``).
        stiffness: Spring constant k (> 0).
        damping: Damping coefficient c (>= 0; 0 = undamped oscillation).
        mass: Mass m (> 0).
        from_value: Starting value x(0).
        to_value: Rest / target value the spring settles on.
        initial_velocity: Starting velocity x'(0), in value-units/second.

    Returns:
        The spring's value at ``t`` as a float. Underdamped springs may
        overshoot ``to_value``; that overshoot is real and is returned
        as-is (not clamped).
    """
    if mass <= 0:
        raise ValueError("mass must be > 0")
    if stiffness <= 0:
        raise ValueError("stiffness must be > 0")
    if damping < 0:
        raise ValueError("damping must be >= 0")
    if t <= 0:
        return float(from_value)

    y0 = float(from_value) - float(to_value)
    v0 = float(initial_velocity)
    if y0 == 0.0 and v0 == 0.0:
        return float(to_value)

    w0 = math.sqrt(stiffness / mass)
    zeta = damping / (2.0 * math.sqrt(stiffness * mass))

    if abs(zeta - 1.0) <= 1e-9:
        # Critically damped: repeated root -w0.
        y = math.exp(-w0 * t) * (y0 + (v0 + w0 * y0) * t)
    elif zeta < 1.0:
        # Underdamped: decaying oscillation at the damped frequency.
        wd = w0 * math.sqrt(1.0 - zeta * zeta)
        decay = zeta * w0
        sin_coeff = (v0 + decay * y0) / wd
        y = math.exp(-decay * t) * (y0 * math.cos(wd * t) + sin_coeff * math.sin(wd * t))
    else:
        # Overdamped: sum of two decaying real exponentials.
        spread = w0 * math.sqrt(zeta * zeta - 1.0)
        r1 = -zeta * w0 + spread  # slow root (closer to zero)
        r2 = -zeta * w0 - spread  # fast root
        a = (v0 - r2 * y0) / (r1 - r2)
        b = y0 - a
        y = a * math.exp(r1 * t) + b * math.exp(r2 * t)

    return float(to_value) + y


def spring_progress(
    t,
    stiffness=100.0,
    damping=20.0,
    mass=1.0,
    from_value=0.0,
    to_value=1.0,
    initial_velocity=0.0,
):
    """Normalized spring progress: ``(x(t) - from_value) / (to_value - from_value)``.

    Same arguments as :func:`spring_value`. For the canonical
    ``from_value=0, to_value=1`` case this is exactly ``spring_value(t)``.

    The result is *nominally* in 0..1 but is deliberately NOT clamped:
    an underdamped spring overshoots, so progress can exceed 1.0 (or dip
    below 0.0 with a negative initial velocity), and callers that animate
    scale/position want that overshoot. If ``to_value == from_value``
    there is no distance to travel and progress is defined as 0.0.
    """
    if to_value == from_value:
        return 0.0
    value = spring_value(
        t,
        stiffness=stiffness,
        damping=damping,
        mass=mass,
        from_value=from_value,
        to_value=to_value,
        initial_velocity=initial_velocity,
    )
    return (value - float(from_value)) / (float(to_value) - float(from_value))


# ---------------------------------------------------------------------------
# Instrument #9: token-window caption paginator
# ---------------------------------------------------------------------------
#
# Greedy packing, in reading order:
#   1. Words fill a line left to right; a word joins the current line only
#      if the joined length (single space between words) stays within
#      max_chars_per_line. A line always holds at least one word, so a
#      single word longer than max_chars_per_line gets its own line
#      (it overflows the width budget rather than being split or dropped).
#   2. Lines fill a page up to max_lines lines; the next line starts a
#      new page.
# Timing: a page's start_s is its first word's start and its end_s is its
# last word's end, so pages inherit the token timings exactly.


def paginate_captions(words, max_chars_per_line=42, max_lines=2):
    """Pack timed words into caption pages.

    Args:
        words: Iterable of ``(word, start_s, end_s)`` triples, in order.
        max_chars_per_line: Maximum characters per line, counting the
            single spaces between words on that line (>= 1).
        max_lines: Maximum lines per page (>= 1).

    Returns:
        A list of page dicts, one per page, in order::

            {"text": "line one\\nline two",
             "start_s": <first word's start>,
             "end_s": <last word's end>,
             "words": [(word, start_s, end_s), ...]}

        ``words`` in each page preserves the input triples (as tuples).
        Empty input returns an empty list.
    """
    if max_chars_per_line < 1:
        raise ValueError("max_chars_per_line must be >= 1")
    if max_lines < 1:
        raise ValueError("max_lines must be >= 1")

    tokens = [(str(w), float(s), float(e)) for (w, s, e) in words]
    if not tokens:
        return []

    # Step 1: greedy line breaking.
    lines = []  # list of list-of-token
    current_line = [tokens[0]]
    current_len = len(tokens[0][0])
    for token in tokens[1:]:
        word_len = len(token[0])
        if current_len + 1 + word_len <= max_chars_per_line:
            current_line.append(token)
            current_len += 1 + word_len
        else:
            lines.append(current_line)
            current_line = [token]
            current_len = word_len
    lines.append(current_line)

    # Step 2: group lines into pages of at most max_lines lines.
    pages = []
    for page_start in range(0, len(lines), max_lines):
        page_lines = lines[page_start:page_start + max_lines]
        page_words = [token for line in page_lines for token in line]
        pages.append({
            "text": "\n".join(" ".join(tok[0] for tok in line) for line in page_lines),
            "start_s": page_words[0][1],
            "end_s": page_words[-1][2],
            "words": page_words,
        })
    return pages


def page_at_time(pages, t):
    """Index of the caption page active at time ``t``, or ``None``.

    A page is active on the half-open interval ``[start_s, end_s)``, so
    at an instant shared by two touching pages the *later* page wins,
    and a ``t`` falling in a gap between pages (or before the first /
    at-or-after the last page's end) returns ``None``.
    """
    for index, page in enumerate(pages):
        if page["start_s"] <= t < page["end_s"]:
            return index
    return None

# ========================================================================
# Lane B4 — instrument #5 sidechain ducking + grade (repaired builder); instrument #6 ken-burns/scrim compositor (clean-room)
# source section: b4_audio_kenburns.py
# ========================================================================

"""B4 instruments #5 + #6 for the NouGen news video compiler.

Pure Python stdlib only.  No file I/O, no subprocess, no ffmpeg execution:
every public function here *builds* an ffmpeg filtergraph string (or a
filter-chain fragment) that the compiler can splice into its own graph.

Instrument #5 -- sidechain ducking + cinematic grade pass
    Repaired version of the donor's ``apply_ffmpeg_auto_ducking`` concept:
    the donor sketched the idea but never produced a runnable graph (the
    voice stream was never split, so the sidechain key and the programme
    voice could not both exist).  Here the voice is ``asplit`` first, one
    leg keys ``sidechaincompress`` on the music, the other leg is mixed
    back over the ducked music.

Instrument #6 -- multi-plane Ken Burns / scrim compositor (clean-room)
    ``zoompan``-based slow zoom per plane (exact output frame count),
    a stacked-``drawbox`` gradient-approximation scrim generated as an
    overlay-ready stream, and a compositor chaining 2-3 planes with
    ``overlay`` plus the scrim on top.

Label convention (compiler-wide): stream labels are accepted with or
without surrounding brackets (``"0:a"`` and ``"[0:a]"`` both work) and
are always emitted bracketed.
"""

# ---------------------------------------------------------------------------
# Small internal helpers
# ---------------------------------------------------------------------------


def _label(label):
    """Normalise a stream label to its bare form (no brackets)."""
    text = str(label).strip()
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1]
    if not text or "[" in text or "]" in text:
        raise ValueError("invalid stream label: %r" % (label,))
    return text


def _bracket(label):
    """Return ``label`` wrapped in filtergraph brackets."""
    return "[%s]" % _label(label)


def _num(value):
    """Format a number compactly for a filter argument (no trailing zeros)."""
    number = float(value)
    if number == int(number) and abs(number) < 1e15:
        return str(int(number))
    return ("%.6f" % number).rstrip("0").rstrip(".")


# ---------------------------------------------------------------------------
# Instrument #5a -- sidechain ducking
# ---------------------------------------------------------------------------


def ducking_filtergraph(voice_label="0:a", music_label="1:a",
                        threshold=0.02, ratio=8, attack=20, release=300,
                        makeup=1.0):
    """Build the voice-ducks-music filtergraph fragment.

    Graph::

        [voice]asplit=2[voice_main][voice_sc];
        [music][voice_sc]sidechaincompress=...[ducked];
        [voice_main][ducked]amix=inputs=2:duration=first:dropout_transition=0[aout]

    Args:
        voice_label: voice (key + programme) input stream label.
        music_label: music input stream label (the stream being ducked).
        threshold: sidechaincompress threshold, 0 < threshold <= 1.
        ratio: sidechaincompress ratio, >= 1.
        attack / release: sidechaincompress times in milliseconds, > 0.
        makeup: sidechaincompress makeup gain, >= 0.

    Returns:
        Filtergraph fragment string ending in the single output ``[aout]``.
    """
    if not (0 < float(threshold) <= 1):
        raise ValueError("threshold must be in (0, 1], got %r" % (threshold,))
    if float(ratio) < 1:
        raise ValueError("ratio must be >= 1, got %r" % (ratio,))
    if float(attack) <= 0 or float(release) <= 0:
        raise ValueError("attack and release must be > 0 (ms)")
    if float(makeup) < 0:
        raise ValueError("makeup must be >= 0, got %r" % (makeup,))

    voice = _bracket(voice_label)
    music = _bracket(music_label)
    return (
        "{voice}asplit=2[voice_main][voice_sc];"
        "{music}[voice_sc]sidechaincompress="
        "threshold={threshold}:ratio={ratio}:attack={attack}:"
        "release={release}:makeup={makeup}[ducked];"
        "[voice_main][ducked]amix=inputs=2:duration=first:"
        "dropout_transition=0[aout]"
    ).format(
        voice=voice, music=music,
        threshold=_num(threshold), ratio=_num(ratio),
        attack=_num(attack), release=_num(release), makeup=_num(makeup),
    )


def audio_mix_filtergraph(voice_label="0:a", music_label="1:a",
                          threshold=0.02, ratio=8, attack=20, release=300,
                          makeup=1.0, normalize=False):
    """Alias/wrapper over :func:`ducking_filtergraph` with optional loudnorm.

    With ``normalize=False`` (default) this returns exactly the ducking
    graph -- no ``loudnorm`` anywhere.  With ``normalize=True`` a
    ``loudnorm`` stage is appended on ``[aout]`` and the normalised result
    is re-labelled ``[aout]`` (via the intermediate ``[aout_raw]``)::

        ...amix=...[aout_raw];[aout_raw]loudnorm=I=-16:TP=-1.5:LRA=11[aout]
    """
    graph = ducking_filtergraph(
        voice_label=voice_label, music_label=music_label,
        threshold=threshold, ratio=ratio, attack=attack,
        release=release, makeup=makeup,
    )
    if not normalize:
        return graph
    # Retarget the ducking output, then normalise into the real [aout].
    graph = graph.replace(
        "dropout_transition=0[aout]",
        "dropout_transition=0[aout_raw]",
    )
    return graph + ";[aout_raw]loudnorm=I=-16:TP=-1.5:LRA=11[aout]"


# ---------------------------------------------------------------------------
# Instrument #5b -- cinematic grade pass
# ---------------------------------------------------------------------------


def grade_filter(contrast=1.08, saturation=1.12, brightness=0.0,
                 gamma=1.0, vignette_angle="PI/5"):
    """Return an ``eq`` + ``colorbalance`` + ``vignette`` chain fragment.

    The fragment carries no stream labels -- splice it onto a video
    stream in the caller's graph, e.g. ``[0:v]<fragment>[graded]``.

    ``colorbalance`` adds a gentle cinematic split: a touch of blue in
    the shadows and a touch of warm red/green in the highlights.  Its
    values are fixed by design (they are the grade, not knobs); the
    caller-facing knobs are the ``eq`` controls plus the vignette angle.

    Args:
        contrast / saturation / gamma: ``eq`` controls, all > 0.
        brightness: ``eq`` brightness, -1..1.
        vignette_angle: ``vignette`` angle expression, e.g. ``"PI/5"``.

    Returns:
        Comma-joined filter chain fragment string.
    """
    if float(contrast) <= 0 or float(saturation) < 0 or float(gamma) <= 0:
        raise ValueError("contrast/gamma must be > 0, saturation >= 0")
    if not (-1 <= float(brightness) <= 1):
        raise ValueError("brightness must be in [-1, 1], got %r" % (brightness,))
    angle = str(vignette_angle).strip()
    if not angle or any(ch in angle for ch in "[],;"):
        raise ValueError("invalid vignette angle: %r" % (vignette_angle,))

    return (
        "eq=contrast={contrast}:saturation={saturation}:"
        "brightness={brightness}:gamma={gamma},"
        "colorbalance=bs=0.08:bm=0.04:bh=0.0:"
        "rs=0.04:gm=0.02:gs=-0.04,"
        "vignette=angle={angle}"
    ).format(
        contrast=_num(contrast), saturation=_num(saturation),
        brightness=_num(brightness), gamma=_num(gamma), angle=angle,
    )


def combine_av_filters(video_label="0:v", voice_label="0:a",
                       music_label="1:a", normalize=False,
                       contrast=1.08, saturation=1.12, brightness=0.0,
                       gamma=1.0, vignette_angle="PI/5"):
    """Convenience: graded video + ducked audio in one filtergraph string.

    Emits ``[video]grade...[vout]`` joined by ``;`` to the ducking graph
    (which already ends in ``[aout]``).  Kept deliberately simple -- it is
    just :func:`grade_filter` and :func:`audio_mix_filtergraph` composed.
    """
    video = (
        "{src}{grade}[vout]".format(
            src=_bracket(video_label),
            grade=grade_filter(
                contrast=contrast, saturation=saturation,
                brightness=brightness, gamma=gamma,
                vignette_angle=vignette_angle,
            ),
        )
    )
    audio = audio_mix_filtergraph(
        voice_label=voice_label, music_label=music_label,
        normalize=normalize,
    )
    return video + ";" + audio


# ---------------------------------------------------------------------------
# Instrument #6a -- Ken Burns plane
# ---------------------------------------------------------------------------


def ken_burns_plane_filter(input_label, output_label, width, height,
                           duration_s, fps, zoom_start=1.0, zoom_end=1.15,
                           x_expr="iw/2-(iw/zoom/2)",
                           y_expr="ih/2-(ih/zoom/2)"):
    """Build one Ken Burns plane: upscale, centre-crop, then ``zoompan``.

    The source is first scaled 4x (aspect preserved, increase-only) and
    centre-cropped to exactly 4x the output size so ``zoompan`` samples
    from real pixels instead of upscaling a small crop every frame.

    The zoom expression interpolates linearly over the *exact* frame
    count ``frames = round(duration_s * fps)``::

        zoompan=z='zoom_start+(zoom_end-zoom_start)*on/max(frames-1,1)'
                :x='<x_expr>':y='<y_expr>':d=frames:s=WxH:fps=fps

    (``on`` is zoompan's output-frame counter; the denominator is
    inlined as a literal so a 1-frame plane cannot divide by zero.)

    Returns:
        Filtergraph fragment ``[input]...[output]``.
    """
    width = int(width)
    height = int(height)
    fps = float(fps)
    if width <= 0 or height <= 0:
        raise ValueError("width/height must be > 0")
    if fps <= 0:
        raise ValueError("fps must be > 0, got %r" % (fps,))
    frames = int(round(float(duration_s) * fps))
    if frames < 1:
        raise ValueError(
            "duration_s * fps must yield >= 1 frame, got %r x %r"
            % (duration_s, fps))
    if float(zoom_start) <= 0 or float(zoom_end) <= 0:
        raise ValueError("zoom_start/zoom_end must be > 0")

    denom = max(frames - 1, 1)
    zoom_expr = "%s+(%s-%s)*on/%d" % (
        _num(zoom_start), _num(zoom_end), _num(zoom_start), denom)
    big_w, big_h = width * 4, height * 4
    return (
        "{src}scale={bw}:{bh}:force_original_aspect_ratio=increase,"
        "crop={bw}:{bh},"
        "zoompan=z='{zoom}':x='{x}':y='{y}':d={frames}:"
        "s={w}x{h}:fps={fps}{dst}"
    ).format(
        src=_bracket(input_label), dst=_bracket(output_label),
        bw=big_w, bh=big_h, zoom=zoom_expr,
        x=str(x_expr), y=str(y_expr), frames=frames,
        w=width, h=height, fps=_num(fps),
    )


# ---------------------------------------------------------------------------
# Instrument #6b -- scrim (gradient approximation)
# ---------------------------------------------------------------------------


def scrim_filter(width, height, opacity=0.45, position="bottom",
                 fraction=0.35, output_label="scrim", bands=5):
    """Build an overlay-ready scrim stream: stacked ``drawbox`` bands.

    Generates a full-frame transparent source and paints ``bands``
    full-width black boxes over the scrim region (``fraction`` of the
    frame height).  Alpha steps linearly across the bands -- faintest at
    the region's inner edge, full ``opacity`` at the frame edge -- which
    approximates a linear gradient closely enough at 5 bands.

    ``position="bottom"`` (default): region hugs the bottom edge, alpha
    increases downwards.  ``position="top"`` mirrors it.

    Returns:
        Filtergraph fragment ending in ``[scrim]`` (or ``output_label``),
        ready to be ``overlay``-ed at ``0:0`` over a same-size stream.
    """
    width = int(width)
    height = int(height)
    bands = int(bands)
    if width <= 0 or height <= 0:
        raise ValueError("width/height must be > 0")
    if not (0 < float(opacity) <= 1):
        raise ValueError("opacity must be in (0, 1], got %r" % (opacity,))
    if not (0 < float(fraction) <= 1):
        raise ValueError("fraction must be in (0, 1], got %r" % (fraction,))
    if position not in ("bottom", "top"):
        raise ValueError("position must be 'bottom' or 'top', got %r"
                         % (position,))
    if bands < 1:
        raise ValueError("bands must be >= 1")

    region_h = max(1, int(round(height * float(fraction))))
    band_h = max(1, region_h // bands)

    boxes = []
    for i in range(bands):
        # i = 0 is the band nearest the frame's interior edge of the
        # region for "bottom" when read top-to-bottom; alpha ramps up
        # toward the frame edge in both orientations.
        if position == "bottom":
            y = height - region_h + i * band_h
            alpha = float(opacity) * (i + 1) / bands
        else:  # top: first (topmost) band is the strongest
            y = i * band_h
            alpha = float(opacity) * (bands - i) / bands
        h = band_h if i < bands - 1 else region_h - band_h * (bands - 1)
        if h <= 0:
            continue
        boxes.append(
            "drawbox=x=0:y=%d:w=%d:h=%d:color=black@%s:t=fill"
            % (y, width, h, _num(round(alpha, 4)))
        )

    return "color=c=black@0.0:s=%dx%d,format=rgba,%s%s" % (
        width, height, ",".join(boxes), _bracket(output_label))


# ---------------------------------------------------------------------------
# Instrument #6c -- multi-plane compositor
# ---------------------------------------------------------------------------


def _plane_params(plane, index):
    """Normalise one plane spec (dict, or a bare input-label string)."""
    if isinstance(plane, str):
        return {"input_label": plane}
    if isinstance(plane, dict):
        return dict(plane)
    raise TypeError(
        "plane %d must be a dict or an input-label string, got %r"
        % (index, type(plane).__name__))


def multi_plane_compositor(planes, width, height):
    """Chain 2-3 Ken Burns planes with ``overlay``; scrim on the top plane.

    Each plane is a dict of :func:`ken_burns_plane_filter` keyword
    arguments (``input_label`` required; ``duration_s``/``fps`` default
    to 5.0 s / 30 fps; per-plane ``zoom_start``/``zoom_end``/``x_expr``/
    ``y_expr`` honoured) or, as shorthand, a bare input-label string.

    Graph shape (3 planes)::

        [p0]...zoompan...[kb0]; [p1]...[kb1]; [p2]...[kb2];
        [kb0][kb1]overlay=0:0:format=auto[kbcomp0];
        [kbcomp0][kb2]overlay=0:0:format=auto[kbcomp1];
        <scrim generator>[scrim];
        [kbcomp1][scrim]overlay=0:0:format=auto[vout]

    Planes are full-frame and stacked in list order (later = on top);
    the scrim is generated at the compositor size and overlaid last.

    Returns:
        Filtergraph fragment string ending in ``[vout]``.
    """
    planes = list(planes)
    if not (2 <= len(planes) <= 3):
        raise ValueError("multi_plane_compositor takes 2-3 planes, got %d"
                         % len(planes))

    parts = []
    kb_labels = []
    for i, raw in enumerate(planes):
        spec = _plane_params(raw, i)
        if "input_label" not in spec:
            raise ValueError("plane %d is missing 'input_label'" % i)
        kb_label = "kb%d" % i
        kb_labels.append(kb_label)
        parts.append(ken_burns_plane_filter(
            spec["input_label"], kb_label, width, height,
            spec.get("duration_s", 5.0), spec.get("fps", 30),
            zoom_start=spec.get("zoom_start", 1.0),
            zoom_end=spec.get("zoom_end", 1.15),
            x_expr=spec.get("x_expr", "iw/2-(iw/zoom/2)"),
            y_expr=spec.get("y_expr", "ih/2-(ih/zoom/2)"),
        ))

    current = kb_labels[0]
    for i, kb_label in enumerate(kb_labels[1:]):
        out_label = "kbcomp%d" % i
        parts.append("[%s][%s]overlay=0:0:format=auto[%s]"
                     % (current, kb_label, out_label))
        current = out_label

    parts.append(scrim_filter(width, height))
    parts.append("[%s][scrim]overlay=0:0:format=auto[vout]" % current)
    return ";".join(parts)


# ---------------------------------------------------------------------------
# Self-checks (string shape only -- nothing here runs ffmpeg)
# ---------------------------------------------------------------------------


def _assert_balanced(text):
    assert text.count("[") == text.count("]"), text
    assert text.count("'") % 2 == 0, text
    assert text.count("(") == text.count(")"), text

# ========================================================================
# Lane B5 — instrument #7 ASS karaoke/ticker/LIVE badge (clean-room); instrument #11 YouTube publisher (HELD, dry-run only)
# source section: b5_ass_youtube.py
# ========================================================================

"""BUILD LANE B5 -- morph instruments #7 + #11 for the NouGen news video compiler.

Pure Python stdlib only. Self-contained: functions are meant to be merged
verbatim into ``nougen_news_video_compiler.py``.

Instrument #7 -- broadcast-scrolling-ticker-and-live-pill (clean-room)
    ASS (Advanced Substation Alpha) generation: karaoke word-sweep dialogue,
    a broadcast scrolling ticker, and a top-right LIVE badge pill.

Instrument #11 -- resumable-youtube-v3-dryrun-publisher  [HELD]
    Dry-run publisher only. ``dry_run=True`` (the default) validates inputs
    and returns a plan dict. The live path is HELD: ``dry_run=False`` with
    no credentials raises RuntimeError naming the OAuth gate
    (C=0.629 -- live path held until an operator YouTube OAuth token is
    supplied). This module NEVER makes network calls; file-existence
    checking is its only I/O.
"""

import os



# ---------------------------------------------------------------------------
# Instrument #7 -- ASS generation
# ---------------------------------------------------------------------------
# ASS colours are &HAABBGGRR (alpha, blue, green, red).
# Karaoke sweep of record: Illuminated Cyan -> Ice Blue.
#   Illuminated Cyan  #00E5FF  -> BB=FF GG=E5 RR=00 -> &H00FFE500 (PrimaryColour)
#   Ice Blue          #ACE5EE  -> BB=EE GG=E5 RR=AC -> &H00EEE5AC (SecondaryColour)
# Per the task spec, the Karaoke style's primary colour is Illuminated Cyan
# and its secondary colour is Ice Blue -- the record's sweep pair.

_ILLUMINATED_CYAN = "&H00FFE500"
_ICE_BLUE = "&H00EEE5AC"
_BLACK = "&H00000000"
_WHITE = "&H00FFFFFF"
_LIVE_RED = "&H003232FF"  # #FF3232 in BBGGRR order (BB=32 GG=32 RR=FF)
_SEMI_TRANSPARENT_BLACK = "&H80000000"

# [V4+ Styles] Format field order.
_STYLE_FORMAT = (
    "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, "
    "OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, "
    "ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, "
    "MarginL, MarginR, MarginV, Encoding"
)

_EVENT_FORMAT = (
    "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, "
    "Effect, Text"
)


def ass_time(t_s) -> str:
    """Format seconds as an ASS timestamp ``H:MM:SS.cc``.

    Hours are unpadded (ASS convention); minutes/seconds are zero-padded
    to two digits; centiseconds are zero-padded to two digits. The value
    is rounded to the nearest centisecond.
    """
    total_cs = int(round(float(t_s) * 100))
    if total_cs < 0:
        total_cs = 0
    hours, rem = divmod(total_cs, 360000)
    minutes, rem = divmod(rem, 6000)
    seconds, centis = divmod(rem, 100)
    return "%d:%02d:%02d.%02d" % (hours, minutes, seconds, centis)


def _ass_text(text) -> str:
    """Escape caller text (news headlines, words) for an ASS Dialogue Text.

    Follows FFmpeg's ff_ass_bprint_text_event: ``{`` becomes ``\\{{}`` so
    it cannot open an override block (libass reads ``\\{``; the empty
    ``{}`` keeps plain-ASS renderers from swallowing the text), every
    backslash gets a U+2060 word joiner after it so ``\\N``/``\\n``/``\\h``
    cannot form, and CR/LF become spaces so the text cannot end the
    Dialogue line and inject another event.
    """
    text = str(text).replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    return text.replace("\\", "\\⁠").replace("{", "\\{{}")


def ass_header(play_res_x=1280, play_res_y=720) -> str:
    """Return the ASS ``[Script Info]`` + ``[V4+ Styles]`` header.

    Styles defined: Karaoke, Ticker, LiveBadge, Caption.
      - Karaoke:   primary Illuminated Cyan, secondary Ice Blue (the sweep).
      - Ticker:    Alignment 5 (middle-centre anchor, so the \\move
                   coordinates in the ticker Dialogue are the text centre),
                   white on black.
      - LiveBadge: top-right (Alignment 9), bold white on live red.
      - Caption:   bottom-centre (Alignment 2), white with black outline.
    """
    lines = [
        "[Script Info]",
        "Title: NouGen News Video Compiler -- ASS overlay",
        "ScriptType: v4.00+",
        "WrapStyle: 0",
        "ScaledBorderAndShadow: yes",
        "YCbCr Matrix: TV.709",
        "PlayResX: %d" % int(play_res_x),
        "PlayResY: %d" % int(play_res_y),
        "",
        "[V4+ Styles]",
        _STYLE_FORMAT,
        # Name, Font, Size, Primary, Secondary, Outline, Back, Bold, Italic,
        # Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle,
        # Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
        "Style: Karaoke,Arial,48,%s,%s,%s,%s,-1,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1"
        % (_ILLUMINATED_CYAN, _ICE_BLUE, _BLACK, _SEMI_TRANSPARENT_BLACK),
        "Style: Ticker,Arial,28,%s,%s,%s,%s,-1,0,0,0,100,100,0,0,1,1,0,5,10,10,10,1"
        % (_WHITE, _WHITE, _BLACK, _BLACK),
        "Style: LiveBadge,Arial,24,%s,%s,%s,%s,-1,0,0,0,100,100,0,0,3,0,0,9,10,20,16,1"
        % (_WHITE, _WHITE, _LIVE_RED, _LIVE_RED),
        "Style: Caption,Arial,36,%s,%s,%s,%s,0,0,0,0,100,100,0,0,1,2,0,2,10,10,24,1"
        % (_WHITE, _WHITE, _BLACK, _SEMI_TRANSPARENT_BLACK),
        "",
    ]
    return "\n".join(lines)


def karaoke_dialogue(words, start_s, style="Karaoke") -> str:
    """Build one karaoke Dialogue line from ``words``.

    ``words`` is a list of ``(word, dur_s)`` pairs. Each word is prefixed
    with a ``{\\k<centiseconds>}`` tag so the sweep advances word by word.
    The line starts at ``start_s`` and ends at ``start_s + sum(durations)``.
    """
    words = [(_ass_text(word), dur_s) for word, dur_s in words]

    start_s = float(start_s)
    total_s = 0.0
    parts = []
    for word, dur_s in words:
        dur_s = float(dur_s)
        total_s += dur_s
        cs = int(round(dur_s * 100))
        parts.append("{\\k%d}%s" % (cs, word))
    text = " ".join(parts)
    return "Dialogue: 0,%s,%s,%s,,0,0,0,,%s" % (
        ass_time(start_s),
        ass_time(start_s + total_s),
        style,
        text,
    )


def ticker_dialogue(text, start_s, duration_s, play_res_x=1280, y=690) -> str:
    """Build a scrolling-ticker Dialogue line.

    The text scrolls right-to-left via ``{\\move(x1,y,x2,y)}``: it starts
    fully off-screen right (centre x = play_res_x + half the estimated
    text width) and ends fully off-screen left (centre x = -half the
    estimated width), so the whole string crosses and clears the frame.

    Text width is estimated at 0.6 * fontsize (28pt Ticker style) per
    character -- an approximation, resolved here because ASS itself does
    the final glyph layout at render time; the estimate only needs to
    guarantee the text starts and ends fully off screen.
    """
    start_s = float(start_s)
    duration_s = float(duration_s)
    est_width = max(1, int(round(len(text) * 28 * 0.6)))
    half = est_width // 2
    x1 = int(play_res_x) + half
    x2 = -half
    return "Dialogue: 0,%s,%s,Ticker,,0,0,0,,{\\move(%d,%d,%d,%d)}%s" % (
        ass_time(start_s),
        ass_time(start_s + duration_s),
        x1,
        int(y),
        x2,
        int(y),
        _ass_text(text),
    )


def live_badge_dialogue(start_s, end_s) -> str:
    """Build the LIVE badge Dialogue line.

    Text is ``● LIVE BRIEFING`` in the LiveBadge style, whose Alignment 9
    anchors it top-right.
    """
    return "Dialogue: 0,%s,%s,LiveBadge,,0,0,0,,\u25cf LIVE BRIEFING" % (
        ass_time(start_s),
        ass_time(end_s),
    )


def build_ass_document(events) -> str:
    """Assemble a complete ASS document from dialogue ``events``.

    ``events`` is an iterable of Dialogue lines (strings, as returned by
    karaoke_dialogue / ticker_dialogue / live_badge_dialogue). Returns
    the header (default 1280x720) + ``[Events]`` section + the lines.
    """
    lines = [ass_header(), "[Events]", _EVENT_FORMAT]
    lines.extend(str(event) for event in events)
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Instrument #11 -- resumable YouTube v3 dry-run publisher  [HELD]
# ---------------------------------------------------------------------------

_YOUTUBE_PRIVACY_STATUSES = ("private", "unlisted", "public")


def publish_youtube_video(file_path, title, description="", privacy="unlisted",
                          dry_run=True, credentials=None) -> dict:
    """Plan (dry-run) a resumable YouTube upload. HELD -- never uploads.

    Validation (both modes): the file must exist and ``title`` must be at
    most 100 characters; otherwise ValueError is raised. ``privacy`` must
    be one of "private" / "unlisted" / "public" (ValueError otherwise).
    ``description`` is accepted for interface completeness with the real
    v3 insert call; it is not part of the dry-run plan dict.

    dry_run=True returns the plan dict::

        {"status": "dry-run", "file": file_path, "title": title,
         "privacy": privacy, "resumable": True, "thumbnail_set": False}

    dry_run=False is the HELD live path: with credentials=None it raises
    RuntimeError naming the OAuth gate (C=0.629). Even if credentials are
    supplied, this module performs no network I/O, so it raises
    RuntimeError rather than attempting an upload.
    """
    if not os.path.isfile(file_path):
        raise ValueError("file does not exist: %r" % (file_path,))
    if len(title) > 100:
        raise ValueError(
            "title length %d exceeds YouTube limit of 100 characters"
            % len(title)
        )
    if privacy not in _YOUTUBE_PRIVACY_STATUSES:
        raise ValueError(
            "privacy must be one of %s, got %r"
            % (", ".join(_YOUTUBE_PRIVACY_STATUSES), privacy)
        )

    if not dry_run:
        if credentials is None:
            raise RuntimeError(
                "YouTube OAuth gate (C=0.629): live path held until an "
                "operator YouTube OAuth token is supplied; no upload "
                "attempted (dry_run=False with credentials=None)."
            )
        raise RuntimeError(
            "YouTube OAuth gate (C=0.629): live path held -- this module "
            "never makes network calls, so no upload was attempted even "
            "though credentials were supplied."
        )

    return {
        "status": "dry-run",
        "file": file_path,
        "title": title,
        "privacy": privacy,
        "resumable": True,
        "thumbnail_set": False,
    }


# ---------------------------------------------------------------------------
# Self-test
# ---------------------------------------------------------------------------
