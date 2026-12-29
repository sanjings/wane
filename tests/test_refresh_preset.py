#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for the global refresh preset (refreshPreset)."""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import report
import test_refresh_phase1 as phase1


class RefreshPresetConfigTest(unittest.TestCase):
    def test_three_tier_period_mapping(self):
        expected = {
            "auto": {"codex": 300, "cursor": 600},
            "eco": {"codex": 600, "cursor": 1200},
        }
        for preset, values in expected.items():
            cfg = report.normalize_config({"refreshPreset": preset})
            self.assertEqual(cfg["refreshPreset"], preset)
            for key, seconds in values.items():
                self.assertEqual(report.source_fetch_seconds(cfg, key), seconds, (preset, key))

    def test_invalid_preset_defaults_to_auto(self):
        cfg = report.normalize_config({"refreshPreset": "nope"})
        self.assertEqual(cfg["refreshPreset"], "auto")
        self.assertEqual(report.source_fetch_seconds(cfg, "codex"), 300)
        self.assertEqual(report.source_fetch_seconds(cfg, "cursor"), 600)

    def test_legacy_custom_seconds_are_preserved(self):
        cfg = report.normalize_config({"refreshPreset": "eco",
                                      "display": {"cacheSeconds": {"fetch": 450}}})
        # An explicit per-user fetch value keeps winning over the preset default.
        self.assertEqual(report.source_fetch_seconds(cfg, "codex"), 450)
        self.assertEqual(report.source_fetch_seconds(cfg, "cursor"), 450)
        self.assertEqual(cfg["refreshPreset"], "eco")


class RefreshPresetManualTest(phase1.Phase1Base):
    def setUp(self):
        super().setUp()
        self.raw_cfg["refreshPreset"] = "manual"
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

    def test_manual_preset_auto_run_does_not_query_but_manual_does(self):
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        # Automatic (timer) refresh at TTL must not hit any endpoint.
        self.set_now(300)
        self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        # Manual refresh still queries.
        self.set_now(301)
        self.refresh(manual=True)
        self.assertGreater(self.snapshot_counts()["deepseek"], before["deepseek"])


class RefreshPresetStatusLineTest(phase1.Phase1Base):
    def setUp(self):
        super().setUp()
        self.raw_cfg["claude"] = {"enabled": True, "mode": "statusline"}
        self.raw_cfg["refreshPreset"] = "manual"
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

    def test_statusline_passive_source_still_loads_in_manual_preset(self):
        with patch.object(report, "load_claude_statusline_data",
                          return_value={"five_hour": {"pct": 5.0, "resetsAt": None}}) as mocked:
            self.set_now(0)
            self.refresh()
            self.assertGreaterEqual(mocked.call_count, 1)


if __name__ == "__main__":
    unittest.main()