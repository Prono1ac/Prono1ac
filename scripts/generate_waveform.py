#!/usr/bin/env python3
"""Generate dual-theme transparent 52-week GitHub activity waveform SVGs."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import pathlib
import sys
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Literal
from xml.sax.saxutils import escape

VIEWBOX_WIDTH = 680
VIEWBOX_HEIGHT = 148
PAD_LEFT = 16.0
PAD_RIGHT = 16.0
PAD_TOP = 20.0
BASELINE_Y = 114.0
LABEL_Y = 136.0
NUM_WEEKS = 52
MIN_SCALE_MAX = 5
MAX_SVG_BYTES = 204_800

GRAPHQL_URL = "https://api.github.com/graphql"
GRAPHQL_QUERY = """
query($login: String!) {
  user(login: $login) {
    contributionsCollection {
      contributionCalendar {
        totalContributions
        weeks {
          contributionDays {
            date
            contributionCount
          }
        }
      }
    }
  }
}
""".strip()

FONT_FAMILY = (
    'ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", '
    "Helvetica, Arial, sans-serif"
)

MONTH_ABBR = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

THEMES: dict[Literal["light", "dark"], dict[str, str]] = {
    "light": {
        "stroke": "#4A6680",
        "fill_top_opacity": "0.16",
        "baseline_opacity": "0.22",
        "label_color": "#57606A",
    },
    "dark": {
        "stroke": "#7D9BB8",
        "fill_top_opacity": "0.20",
        "baseline_opacity": "0.24",
        "label_color": "#8B949E",
    },
}


def fetch_calendar(owner: str, token: str, timeout: int = 15) -> dict:
    """Fetch public contributionCalendar from GitHub GraphQL API."""
    payload = json.dumps(
        {"query": GRAPHQL_QUERY, "variables": {"login": owner}}
    ).encode("utf-8")
    req = urllib.request.Request(
        GRAPHQL_URL,
        data=payload,
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "github-profile-waveform-generator",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = getattr(resp, "status", 200)
            body = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(
            f"GitHub GraphQL HTTP {exc.code} for owner '{owner}': {detail}"
        ) from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"GitHub GraphQL network error for owner '{owner}': {exc.reason}"
        ) from exc

    if status != 200:
        raise RuntimeError(f"Unexpected HTTP status {status} from GitHub GraphQL")

    try:
        parsed = json.loads(body)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Invalid JSON from GitHub GraphQL: {exc}") from exc

    return extract_calendar_from_response(parsed, owner)


def extract_calendar_from_response(parsed: dict, owner: str) -> dict:
    """Validate and extract contributionCalendar dict from GraphQL JSON."""
    if not isinstance(parsed, dict):
        raise RuntimeError("GraphQL response root must be a JSON object")

    errors = parsed.get("errors")
    if errors:
        raise RuntimeError(f"GitHub GraphQL returned errors: {errors}")

    data = parsed.get("data")
    if not isinstance(data, dict) or data.get("user") is None:
        raise RuntimeError(f"GitHub GraphQL returned null user for '{owner}'")

    collection = data["user"].get("contributionsCollection")
    if not isinstance(collection, dict):
        raise RuntimeError("Missing contributionsCollection in GraphQL response")

    calendar = collection.get("contributionCalendar")
    if not isinstance(calendar, dict) or not isinstance(calendar.get("weeks"), list):
        raise RuntimeError("Missing contributionCalendar.weeks in GraphQL response")

    return calendar


def aggregate_weeks(
    calendar: dict, num_weeks: int = NUM_WEEKS
) -> tuple[list[int], list[str]]:
    """Aggregate daily counts into exact `num_weeks` ascending weekly totals."""
    if num_weeks < 2:
        raise ValueError("num_weeks must be >= 2")

    raw_weeks: list[tuple[str, int]] = []
    for week in calendar.get("weeks", []):
        days = week.get("contributionDays", [])
        if not days:
            continue
        sorted_days = sorted(days, key=lambda d: d["date"])
        first_date = str(sorted_days[0]["date"])
        total = 0
        for day in sorted_days:
            count = int(day["contributionCount"])
            if count < 0:
                raise ValueError(f"Negative contribution count on {day['date']}: {count}")
            total += count
        raw_weeks.append((first_date, total))

    raw_weeks.sort(key=lambda item: item[0])
    recent = raw_weeks[-num_weeks:]

    if not recent:
        today = dt.datetime.now(dt.timezone.utc).date()
        start_of_week = today - dt.timedelta(days=(today.weekday() + 1) % 7)
        dates = [
            (start_of_week - dt.timedelta(weeks=num_weeks - 1 - i)).isoformat()
            for i in range(num_weeks)
        ]
        return [0] * num_weeks, dates

    missing = num_weeks - len(recent)
    if missing > 0:
        earliest = dt.date.fromisoformat(recent[0][0])
        pad = [
            ((earliest - dt.timedelta(weeks=missing - i)).isoformat(), 0)
            for i in range(missing)
        ]
        recent = pad + recent

    week_dates = [item[0] for item in recent]
    counts = [item[1] for item in recent]
    return counts, week_dates


def _clamp_y(y: float) -> float:
    return max(PAD_TOP, min(BASELINE_Y, y))


def build_monotone_bezier_paths(
    counts: list[int],
    width: int = VIEWBOX_WIDTH,
    height: int = VIEWBOX_HEIGHT,
) -> tuple[str, str]:
    """Compute Fritsch-Carlson monotone cubic spline SVG stroke and area paths."""
    n = len(counts)
    if n < 2:
        raise ValueError("counts must contain at least 2 points")

    plot_w = float(width) - PAD_LEFT - PAD_RIGHT
    plot_h = BASELINE_Y - PAD_TOP
    h = plot_w / (n - 1)
    xs = [PAD_LEFT + i * h for i in range(n)]

    max_count = max(counts)
    if max_count == 0:
        stroke_d = f"M {xs[0]:.2f} {BASELINE_Y:.2f} L {xs[-1]:.2f} {BASELINE_Y:.2f}"
        area_d = f"{stroke_d} Z"
        return stroke_d, area_d

    scale_max = max(max_count, MIN_SCALE_MAX)
    ys = [_clamp_y(BASELINE_Y - (c / scale_max) * plot_h) for c in counts]

    # Secant slopes between adjacent weekly samples.
    deltas = [(ys[k + 1] - ys[k]) / h for k in range(n - 1)]

    # Initial Hermite tangents with zero slope at local extrema.
    tangents = [0.0] * n
    tangents[0] = deltas[0]
    tangents[-1] = deltas[-1]
    for i in range(1, n - 1):
        if deltas[i - 1] * deltas[i] <= 0.0:
            tangents[i] = 0.0
        else:
            tangents[i] = 0.5 * (deltas[i - 1] + deltas[i])

    # Fritsch-Carlson monotonicity constraint (prevents any overshoot/undershoot).
    for k in range(n - 1):
        d = deltas[k]
        if abs(d) < 1e-12:
            tangents[k] = 0.0
            tangents[k + 1] = 0.0
            continue
        alpha = max(0.0, tangents[k] / d)
        beta = max(0.0, tangents[k + 1] / d)
        norm = math.hypot(alpha, beta)
        if norm > 3.0:
            scale = 3.0 / norm
            tangents[k] = scale * alpha * d
            tangents[k + 1] = scale * beta * d

    segments = [f"M {xs[0]:.2f} {ys[0]:.2f}"]
    for k in range(n - 1):
        c1x = xs[k] + h / 3.0
        c1y = _clamp_y(ys[k] + (tangents[k] * h) / 3.0)
        c2x = xs[k + 1] - h / 3.0
        c2y = _clamp_y(ys[k + 1] - (tangents[k + 1] * h) / 3.0)
        segments.append(
            f"C {c1x:.2f} {c1y:.2f} {c2x:.2f} {c2y:.2f} {xs[k + 1]:.2f} {ys[k + 1]:.2f}"
        )

    stroke_d = " ".join(segments)
    area_d = (
        f"{stroke_d} L {xs[-1]:.2f} {BASELINE_Y:.2f} "
        f"L {xs[0]:.2f} {BASELINE_Y:.2f} Z"
    )
    return stroke_d, area_d


def _month_label(iso_date: str) -> str:
    parsed = dt.date.fromisoformat(iso_date)
    return MONTH_ABBR[parsed.month - 1]


def render_svg(
    counts: list[int],
    week_dates: list[str],
    theme: Literal["light", "dark"],
    owner: str,
) -> str:
    """Render a transparent-canvas waveform SVG for the specified GitHub theme."""
    if theme not in THEMES:
        raise ValueError(f"Unsupported theme: {theme}")
    if len(counts) != len(week_dates):
        raise ValueError("counts and week_dates must have the same length")

    palette = THEMES[theme]
    stroke_d, area_d = build_monotone_bezier_paths(counts)
    total_contributions = sum(counts)
    active_weeks = sum(1 for c in counts if c > 0)

    safe_owner = escape(owner)
    start_label = _month_label(week_dates[0])
    mid_label = _month_label(week_dates[len(week_dates) // 2])
    end_label = _month_label(week_dates[-1])
    mid_x = (PAD_LEFT + (VIEWBOX_WIDTH - PAD_RIGHT)) / 2.0

    area_element = ""
    if total_contributions > 0:
        area_element = f'\n  <path d="{area_d}" fill="url(#wf-area)"/>'

    svg = f"""<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {VIEWBOX_WIDTH} {VIEWBOX_HEIGHT}" width="100%" role="img" aria-labelledby="wf-title wf-desc">
  <title id="wf-title">52-week public GitHub activity waveform for {safe_owner}</title>
  <desc id="wf-desc">Weekly aggregated public contributions from {week_dates[0]} to {week_dates[-1]}: {total_contributions} total across {active_weeks} active weeks.</desc>
  <defs>
    <linearGradient id="wf-area" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="{palette['stroke']}" stop-opacity="{palette['fill_top_opacity']}"/>
      <stop offset="100%" stop-color="{palette['stroke']}" stop-opacity="0"/>
    </linearGradient>
  </defs>
  <line x1="{PAD_LEFT:.0f}" y1="{BASELINE_Y:.0f}" x2="{VIEWBOX_WIDTH - PAD_RIGHT:.0f}" y2="{BASELINE_Y:.0f}" stroke="{palette['stroke']}" stroke-opacity="{palette['baseline_opacity']}" stroke-width="1"/>{area_element}
  <path d="{stroke_d}" fill="none" stroke="{palette['stroke']}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"/>
  <g fill="{palette['label_color']}" font-family='{FONT_FAMILY}' font-size="15" font-weight="400" letter-spacing="0.02em">
    <text x="{PAD_LEFT:.0f}" y="{LABEL_Y:.0f}" text-anchor="start">{start_label}</text>
    <text x="{mid_x:.0f}" y="{LABEL_Y:.0f}" text-anchor="middle">{mid_label}</text>
    <text x="{VIEWBOX_WIDTH - PAD_RIGHT:.0f}" y="{LABEL_Y:.0f}" text-anchor="end">{end_label}</text>
  </g>
</svg>
"""
    return svg


def validate_svg(svg_text: str, max_bytes: int = MAX_SVG_BYTES) -> int:
    """Validate well-formed SVG XML, viewBox, size bounds, and forbidden constructs."""
    encoded = svg_text.encode("utf-8")
    byte_len = len(encoded)
    if byte_len <= 0 or byte_len > max_bytes:
        raise ValueError(
            f"SVG size {byte_len} bytes outside allowed range (0, {max_bytes}]"
        )

    lowered = svg_text.lower()
    for forbidden in ("<script", "<foreignobject", "@import"):
        if forbidden in lowered:
            raise ValueError(f"SVG contains forbidden construct: {forbidden}")

    try:
        root = ET.fromstring(encoded)
    except ET.ParseError as exc:
        raise ValueError(f"Generated SVG is not valid XML: {exc}") from exc

    if not root.tag.endswith("svg"):
        raise ValueError(f"Unexpected SVG root tag: {root.tag}")

    expected_vb = f"0 0 {VIEWBOX_WIDTH} {VIEWBOX_HEIGHT}"
    actual_vb = root.attrib.get("viewBox")
    if actual_vb != expected_vb:
        raise ValueError(
            f"Unexpected SVG viewBox: {actual_vb!r} (expected {expected_vb!r})"
        )

    return byte_len


def write_step_summary(
    summary_path: str | None,
    owner: str,
    counts: list[int],
    week_dates: list[str],
    sizes: dict[str, int],
) -> None:
    """Append concise generation metrics to $GITHUB_STEP_SUMMARY if set."""
    if not summary_path:
        return
    total = sum(counts)
    active = sum(1 for c in counts if c > 0)
    lines = [
        "### Activity Waveform Build Summary",
        "",
        f"- **Owner:** `{owner}`",
        f"- **Window:** `{week_dates[0]}` to `{week_dates[-1]}` ({len(counts)} weeks)",
        f"- **Public contributions:** `{total}` across `{active}` active weeks",
        f"- **Generated SVGs:** `activity-light.svg` ({sizes['light']} B), `activity-dark.svg` ({sizes['dark']} B)",
        "",
    ]
    with pathlib.Path(summary_path).open("a", encoding="utf-8") as fh:
        fh.write("\n".join(lines))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Generate dual-theme transparent 52-week GitHub activity waveform SVGs."
    )
    parser.add_argument(
        "--out-dir",
        required=True,
        help="Directory where activity-light.svg and activity-dark.svg will be written.",
    )
    parser.add_argument(
        "--owner",
        default=os.environ.get("GITHUB_REPOSITORY_OWNER", ""),
        help="GitHub login to query (defaults to $GITHUB_REPOSITORY_OWNER).",
    )
    parser.add_argument(
        "--fixture",
        default="",
        help="Optional path to a local GraphQL JSON fixture for offline generation.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    owner = args.owner.strip()
    if not owner:
        print(
            "Error: missing owner; provide --owner or set GITHUB_REPOSITORY_OWNER.",
            file=sys.stderr,
        )
        return 1

    if args.fixture:
        raw = json.loads(pathlib.Path(args.fixture).read_text(encoding="utf-8"))
        calendar = extract_calendar_from_response(raw, owner)
    else:
        token = os.environ.get("GITHUB_TOKEN", "").strip()
        if not token:
            print(
                "Error: GITHUB_TOKEN environment variable is required when --fixture is not set.",
                file=sys.stderr,
            )
            return 1
        calendar = fetch_calendar(owner=owner, token=token)

    counts, week_dates = aggregate_weeks(calendar, num_weeks=NUM_WEEKS)
    out_dir = pathlib.Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    sizes: dict[str, int] = {}
    for theme in ("light", "dark"):
        svg_text = render_svg(counts, week_dates, theme=theme, owner=owner)
        byte_len = validate_svg(svg_text)
        out_path = out_dir / f"activity-{theme}.svg"
        out_path.write_text(svg_text, encoding="utf-8")
        sizes[theme] = byte_len

    write_step_summary(
        os.environ.get("GITHUB_STEP_SUMMARY"),
        owner=owner,
        counts=counts,
        week_dates=week_dates,
        sizes=sizes,
    )
    print(
        f"Generated waveforms for {owner}: "
        f"light={sizes['light']}B dark={sizes['dark']}B "
        f"(total={sum(counts)}, active_weeks={sum(1 for c in counts if c > 0)})"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
