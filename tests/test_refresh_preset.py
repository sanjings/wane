#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Regression tests for the global refresh preset (refreshPreset)."""

import json
import os
import sys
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
            "auto": {"codex": 300, "agy": 300, "deepseek": 300,
                     "commandcode": 300, "claude": 300, "cursor": 600},
            "eco": {"codex": 600, "agy": 600, "deepseek": 600,
                    "commandcode": 600, "claude": 300, "cursor": 1200},
            "manual": {"codex": 300, "agy": 300, "deepseek": 300,
                       "commandcode": 300, "claude": 300, "cursor": 600},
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

    def test_group_and_per_source_custom_seconds_are_preserved(self):
        raw = {"display": {"cacheSeconds": {
            "groups": {"5m": 240, "10m": 720},
            "sources": {"deepseek": 180},
        }}}
        for preset in ("auto", "eco", "manual"):
            cfg = report.normalize_config(dict(raw, refreshPreset=preset))
            self.assertEqual(report.source_fetch_seconds(cfg, "agy"), 240, preset)
            self.assertEqual(report.source_fetch_seconds(cfg, "cursor"), 720, preset)
            self.assertEqual(report.source_fetch_seconds(cfg, "deepseek"), 180, preset)
            self.assertEqual(report.source_fetch_seconds(cfg, "claude"), 300, preset)


class RefreshPresetEcoCadenceTest(phase1.Phase1Base):
    def setUp(self):
        super().setUp()
        self.raw_cfg["refreshPreset"] = "eco"
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

    def test_eco_uses_600_and_1200_second_cadence(self):
        self.set_now(0)
        self.refresh()
        initial = self.snapshot_counts()
        for offset in (300, 599):
            self.set_now(offset)
            self.refresh()
            self.assertEqual(self.snapshot_counts(), initial, offset)
        self.set_now(600)
        self.refresh()
        delta = self.count_delta(initial, self.snapshot_counts())
        for key in ("deepseek", "cc_credits", "cc_subs", "agy_usage", "codex"):
            self.assertEqual(delta[key], 1, key)
        self.assertEqual(delta["cursor_main"], 0)
        self.assertEqual(delta["cursor_grok"], 0)
        at_600 = self.snapshot_counts()
        self.set_now(900)
        self.refresh()
        self.assertEqual(self.snapshot_counts(), at_600)
        self.set_now(1200)
        self.refresh()
        delta_1200 = self.count_delta(at_600, self.snapshot_counts())
        self.assertEqual(delta_1200["cursor_main"], 1)
        self.assertEqual(delta_1200["cursor_grok"], 1)
        self.assertEqual(delta_1200["deepseek"], 1)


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

    def test_manual_preset_shows_valid_cache_and_manual_click_queries(self):
        self.set_now(0)
        self.refresh(manual=True)
        after_initial = self.snapshot_counts()
        self.assertGreater(after_initial["deepseek"], 0)
        cached = report.cached_payload(self.ctx, now=self.now + 10)
        self.assertEqual(self.snapshot_counts(), after_initial)
        cached_text = json.dumps(cached, ensure_ascii=False)
        self.assertIn("88.60", cached_text)
        self.assertIn("Cursor / Grok Bot", cached_text)

        # Automatic refresh after TTL keeps the valid cache without any network call.
        self.set_now(300)
        auto_payload = self.refresh()
        self.assertEqual(self.snapshot_counts(), after_initial)
        self.assertIn("88.60", json.dumps(auto_payload, ensure_ascii=False))

        # Manual click refreshes again.
        self.set_now(301)
        self.refresh(manual=True)
        delta = self.count_delta(after_initial, self.snapshot_counts())
        self.assertEqual(delta["deepseek"], 1)
        self.assertEqual(delta["cursor_main"], 1)
        self.assertEqual(delta["codex"], 1)


class RefreshPresetProtectionTest(phase1.Phase1Base):
    def setUp(self):
        super().setUp()
        self.raw_cfg = {
            "cursor": {"enabled": False},
            "codex": {"enabled": False},
            "claude": {"enabled": False, "mode": "statusline"},
            "deepseek": {"enabled": True},
            "agy": {"enabled": False},
            "commandcode": {"enabled": False},
            "refreshPreset": "manual",
        }
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

    def test_manual_preset_keeps_10s_cooldown_and_429_backoff(self):
        self.set_now(0)
        self.refresh(manual=True)
        before = self.snapshot_counts()
        self.set_now(1)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before, "10 秒内手动连点不应重复请求")
        self.http_fail["deepseek"] = report.HttpStatusError(429, "请求受限，稍后自动重试")
        before = self.snapshot_counts()
        self.set_now(20)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        backoff = report.load_state()["guardrails"]["deepseek"]["backoff"]
        self.assertEqual(backoff["until"], self.now + 15 * 60)
        before = self.snapshot_counts()
        self.set_now(100)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before, "429 退避期间手动刷新不可绕过")
        self.http_fail.pop("deepseek")
        self.set_now(20 + 15 * 60)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)


class RefreshPresetStatusLineTest(phase1.Phase1Base):
    def setUp(self):
        super().setUp()
        self.raw_cfg["claude"] = {"enabled": True, "mode": "statusline"}
        self.raw_cfg["refreshPreset"] = "manual"
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

    def test_statusline_passive_source_still_loads_in_manual_preset(self):
        snapshot = {"session": {"pct": 5.0, "resetsAt": None},
                    "week": {"pct": 10.0, "resetsAt": None},
                    "source": "statusline-v1"}
        info = {"state": "active", "snapshot": snapshot, "expiredWindows": [], "raw": None}
        with patch.object(report, "load_claude_statusline_state", return_value=info) as mocked:
            self.set_now(0)
            self.refresh()
            self.assertGreaterEqual(mocked.call_count, 1)


class RefreshPresetPrecedenceTest(unittest.TestCase):
    def test_top_level_auto_not_overridden_by_display_eco(self):
        raw = {"refreshPreset": "auto", "display": {"refreshPreset": "eco"}}
        cfg = report.normalize_config(raw)
        self.assertEqual(cfg["refreshPreset"], "auto")
        self.assertEqual(report.refresh_preset(cfg), "auto")
        self.assertEqual(report.refresh_preset(raw), "auto")

    def test_display_fallback_when_top_level_missing(self):
        cfg = report.normalize_config({"display": {"refreshPreset": "eco"}})
        self.assertEqual(cfg["refreshPreset"], "eco")
        self.assertEqual(report.refresh_preset(cfg), "eco")


class RefreshPresetRecoverCodexTest(phase1.Phase1Base):
    def setUp(self):
        super().setUp()
        self.raw_cfg["refreshPreset"] = "manual"
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

    def test_recover_codex_only_triggers_codex(self):
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        self.set_now(300)
        self.refresh(recover=True)
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["codex"], 1)
        for key in ("cursor_main", "cursor_grok", "deepseek", "claude_orgs",
                    "claude_usage", "cc_credits", "cc_subs", "agy_usage"):
            self.assertEqual(delta[key], 0, key)


class RefreshPresetResetBehaviorTest(phase1.Phase1Base):
    def _only(self, key, preset="auto"):
        cfg = {
            "cursor": {"enabled": False},
            "codex": {"enabled": False},
            "claude": {"enabled": False, "mode": "statusline"},
            "deepseek": {"enabled": False},
            "agy": {"enabled": False},
            "commandcode": {"enabled": False},
            "refreshPreset": preset,
        }
        cfg[key] = {"enabled": True, "menu": True, "detail": True}
        return cfg

    def _expired_agy_payload(self):
        past = phase1.BASE_NOW - 50
        return json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": 0.75, "reset_time": phase1._iso(past)},
                {"id": "gemini-weekly", "remaining_fraction": 0.55,
                 "reset_time": phase1._iso(phase1.BASE_NOW + 86400)},
            ]}]}},
        })

    def test_manual_preset_never_triggers_reset_refresh_and_shows_manual_hint(self):
        self.reset_state(self._only("agy", "manual"))
        self.agy_json = self._expired_agy_payload()
        self.set_now(0)
        self.refresh(manual=True)
        before = self.snapshot_counts()
        self.assertIn("agy", report.load_state())
        for offset in (130, 400):
            self.set_now(offset)
            out = self.refresh()
            self.assertEqual(self.snapshot_counts(), before, offset)
            state = report.load_state()
            self.assertNotIn("resetRefreshedAt",
                             state.get("guardrails", {}).get("agy", {}), offset)
            text = json.dumps(out, ensure_ascii=False)
            self.assertIn("已重置，待手动刷新", text, offset)
            self.assertNotIn("稍后自动更新", text, offset)
            self.assertNotIn("25.0%", text, offset)

    def test_eco_preset_still_runs_targeted_reset_refill(self):
        self.reset_state(self._only("agy", "eco"))
        past = phase1.BASE_NOW - 50
        self.agy_json = self._expired_agy_payload()
        self.set_now(0)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        # eco 的 TTL 为 600s，60s 时仍新鲜，但跨重置点补刷按 60s 下限定向触发一次
        self.set_now(60)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        self.assertEqual(report.load_state()["guardrails"]["agy"]["resetRefreshedAt"], int(past))


def run():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    assert result.wasSuccessful()
    return 0


if __name__ == "__main__":
    sys.exit(run())