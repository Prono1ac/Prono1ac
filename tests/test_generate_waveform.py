"""Unit tests for scripts/generate_waveform.py."""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import generate_waveform as gw  # noqa: E402


def _make_calendar(weekly_counts: list[int], end_date: str = "2026-12-06") -> dict:
    end = dt.date.fromisoformat(end_date)
    weeks = []
    n = len(weekly_counts)
    for idx, count in enumerate(weekly_counts):
        week_start = end - dt.timedelta(weeks=n - 1 - idx)
        weeks.append(
            {
                "contributionDays": [
                    {"date": week_start.isoformat(), "contributionCount": count}
                ]
            }
        )
    return {"totalContributions": sum(weekly_counts), "weeks": weeks}


def _extract_path_y_values(path_d: str) -> list[float]:
    tokens = re.findall(r"[A-Za-z]|-?\d+(?:\.\d+)?", path_d)
    ys: list[float] = []
    i = 0
    cmd = ""
    while i < len(tokens):
        tok = tokens[i]
        if tok.isalpha():
            cmd = tok
            i += 1
            continue
        if cmd in ("M", "L"):
            ys.append(float(tokens[i + 1]))
            i += 2
        elif cmd == "C":
            ys.extend([float(tokens[i + 1]), float(tokens[i + 3]), float(tokens[i + 5])])
            i += 6
        else:
            i += 1
    return ys


class TestGenerateWaveform(unittest.TestCase):
    def test_all_zero_weeks(self) -> None:
        cal = _make_calendar([0] * 52)
        counts, dates = gw.aggregate_weeks(cal, num_weeks=52)
        self.assertEqual(len(counts), 52)
        self.assertEqual(sum(counts), 0)

        stroke_d, area_d = gw.build_monotone_bezier_paths(counts)
        for y in _extract_path_y_values(stroke_d):
            self.assertAlmostEqual(y, gw.BASELINE_Y)
        for y in _extract_path_y_values(area_d):
            self.assertAlmostEqual(y, gw.BASELINE_Y)

        svg = gw.render_svg(counts, dates, theme="light", owner="Prono1ac")
        byte_len = gw.validate_svg(svg)
        self.assertGreater(byte_len, 0)
        self.assertLess(byte_len, 50_000)

    def test_single_commit_floor(self) -> None:
        counts = [0] * 52
        counts[25] = 1
        stroke_d, _ = gw.build_monotone_bezier_paths(counts)
        ys = _extract_path_y_values(stroke_d)
        min_y = min(ys)
        plot_h = gw.BASELINE_Y - gw.PAD_TOP
        peak_height = gw.BASELINE_Y - min_y
        # With MIN_SCALE_MAX = 5, a single commit must not exceed 20% of plot height.
        self.assertLessEqual(peak_height, plot_h * 0.2 + 0.05)
        self.assertGreater(peak_height, 0.0)

    def test_short_history_padding(self) -> None:
        cal = _make_calendar([3, 7, 2], end_date="2026-12-06")
        counts, dates = gw.aggregate_weeks(cal, num_weeks=52)
        self.assertEqual(len(counts), 52)
        self.assertEqual(len(dates), 52)
        self.assertEqual(counts[:49], [0] * 49)
        self.assertEqual(counts[49:], [3, 7, 2])
        self.assertEqual(dates[-1], "2026-12-06")
        # Dates must be strictly ascending by 7 days.
        for a, b in zip(dates, dates[1:]):
            delta = dt.date.fromisoformat(b) - dt.date.fromisoformat(a)
            self.assertEqual(delta.days, 7)

    def test_monotone_no_undershoot(self) -> None:
        pattern = [0, 40, 0, 25, 0, 1, 35, 0, 0, 18, 0, 12, 0] * 4
        self.assertEqual(len(pattern), 52)
        stroke_d, area_d = gw.build_monotone_bezier_paths(pattern)
        for path in (stroke_d, area_d):
            ys = _extract_path_y_values(path)
            self.assertTrue(ys)
            for y in ys:
                self.assertGreaterEqual(y, gw.PAD_TOP - 1e-6)
                self.assertLessEqual(y, gw.BASELINE_Y + 1e-6)

    def test_dual_theme_svg_invariants(self) -> None:
        counts = [(i * 7) % 19 if i % 3 else 0 for i in range(52)]
        cal = _make_calendar(counts)
        agg_counts, dates = gw.aggregate_weeks(cal)

        expected_colors = {"light": "#4A6680", "dark": "#7D9BB8"}
        for theme, stroke_hex in expected_colors.items():
            svg = gw.render_svg(agg_counts, dates, theme=theme, owner="Prono1ac")
            size = gw.validate_svg(svg)
            self.assertLess(size, 50_000)
            self.assertIn(stroke_hex, svg)
            self.assertNotIn("<rect", svg.lower())
            self.assertNotIn("<script", svg.lower())
            self.assertNotIn("<foreignobject", svg.lower())
            self.assertNotIn("@import", svg.lower())

            root = ET.fromstring(svg.encode("utf-8"))
            self.assertEqual(root.attrib.get("role"), "img")
            texts = [el.text for el in root.iter() if el.tag.endswith("text")]
            self.assertEqual(len(texts), 3)

    def test_graphql_error_raises(self) -> None:
        with self.assertRaises(RuntimeError):
            gw.extract_calendar_from_response(
                {"errors": [{"message": "API rate limit exceeded"}]}, "Prono1ac"
            )
        with self.assertRaises(RuntimeError):
            gw.extract_calendar_from_response({"data": {"user": None}}, "Prono1ac")

    def test_cli_offline_fixture_generation(self) -> None:
        cal = _make_calendar([0, 2, 5, 1, 8, 0, 3, 12] + [0] * 44)
        payload = {
            "data": {
                "user": {
                    "contributionsCollection": {"contributionCalendar": cal}
                }
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            fixture_path = tmp_path / "fixture.json"
            out_dir = tmp_path / "out"
            summary_path = tmp_path / "summary.md"
            fixture_path.write_text(json.dumps(payload), encoding="utf-8")

            old_summary = gw.os.environ.get("GITHUB_STEP_SUMMARY")
            gw.os.environ["GITHUB_STEP_SUMMARY"] = str(summary_path)
            try:
                rc = gw.main(
                    [
                        "--out-dir",
                        str(out_dir),
                        "--owner",
                        "Prono1ac",
                        "--fixture",
                        str(fixture_path),
                    ]
                )
            finally:
                if old_summary is None:
                    gw.os.environ.pop("GITHUB_STEP_SUMMARY", None)
                else:
                    gw.os.environ["GITHUB_STEP_SUMMARY"] = old_summary

            self.assertEqual(rc, 0)
            for name in ("activity-light.svg", "activity-dark.svg"):
                f = out_dir / name
                self.assertTrue(f.is_file())
                gw.validate_svg(f.read_text(encoding="utf-8"))
            self.assertIn("Prono1ac", summary_path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
