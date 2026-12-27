#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline fake-clock acceptance tests for Wane refresh phase 1.

No network, real credentials, system settings, or user services are touched.
All endpoints, Keychain reads, agy/codex processes are mocked in-process.
"""

import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))

import report

BASE_NOW = 1_700_000_000
EVIDENCE = []
ORIG_RUN_CAPTURE = report._run_process_capture
ORIG_CODEX_RUN = report._run_codex_app_server


def _iso(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _cursor_token(label="a"):
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode().rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"exp": 4102444800, "sub": label}).encode()).decode().rstrip("=")
    return "%s.%s.sig%s" % (header, payload, label)


class Phase1Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = float(BASE_NOW)
        self.permit = self.root / "permit"
        self.permit.touch()
        self.secrets = {
            report.CURSOR_TOKEN_SERVICE: _cursor_token("a"),
            "deepseek-api-key": "sk-ds-test",
            "claude-session-key": "sk-ant-sid-test",
            "commandcode-api-key": "cc-key-test",
        }
        self.kc_fp = [("test.keychain-db", 1, 100, 500)]
        self.http_counts = {
            "cursor_main": 0, "cursor_grok": 0, "deepseek": 0,
            "claude_orgs": 0, "claude_usage": 0,
            "cc_credits": 0, "cc_subs": 0,
        }
        self.agy_calls = {"help": 0, "usage": 0, "legacy": 0, "raw": []}
        self.codex_calls = 0
        self.http_fail = {}
        self.revoke_on = None
        self.agy_mode = "supported"
        self.agy_fail_usage = None
        self.agy_json = self._agy_payload()
        self.raw_cfg = {
            "cursor": {"enabled": True},
            "codex": {"enabled": True},
            "claude": {"enabled": True},
            "deepseek": {"enabled": True},
            "agy": {"enabled": True},
            "commandcode": {"enabled": True, "menu": True, "detail": True},
        }
        self.cfg = report.normalize_config(self.raw_cfg)
        self.ctx = report.WorkerContext()
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)
        self.fake_agy = self.root / "agy"
        self.fake_agy.write_text("#!/bin/sh\nexit 0\n")
        self.fake_agy.chmod(0o700)
        report._AGY_CAPABILITY_MEMO.clear()

        patches = [
            patch.dict(os.environ, HOME=tmp.name, PATH=tmp.name),
            patch.multiple(
                report,
                HOME=tmp.name,
                CACHE_DIR=tmp.name,
                STATE_PATH=str(self.root / "state.json"),
                HISTORY_DIR=str(self.root / "history"),
                CONFIG_PATH=str(self.root / "config.json"),
            ),
            patch.object(report.time, "time", lambda: self.now),
            patch.object(report, "read_cursor_token", lambda: self.secrets[report.CURSOR_TOKEN_SERVICE]),
            patch.object(report, "read_keychain_secret", self._read_keychain),
            patch.object(report, "_keychain_db_fingerprint", lambda: tuple(self.kc_fp)),
            patch.object(report, "http_json", self._http_json),
            patch.object(report, "claude_request", self._claude_request),
            patch.object(report, "find_agy", lambda: str(self.fake_agy)),
            patch.object(report, "_run_process_capture", self._run_agy_capture),
            patch.object(report, "find_codex", lambda cfg: "/fake/codex"),
            patch.object(report, "_run_codex_app_server", self._codex_run),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def set_now(self, offset):
        self.now = float(BASE_NOW + offset)
        return self.now

    def _read_keychain(self, service):
        if service not in self.secrets:
            raise report.CredentialError("未配置密钥")
        return self.secrets[service]

    def _agy_payload(self):
        return json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": 0.75, "reset_time": _iso(BASE_NOW + 3600)},
                {"id": "gemini-weekly", "remaining_fraction": 0.55, "reset_time": _iso(BASE_NOW + 86400)},
            ]}]}},
        })

    def _maybe_revoke(self, key):
        if self.revoke_on == key and self.permit.exists():
            self.permit.unlink()

    def _http_json(self, url, method="GET", headers=None, payload=None, timeout=12):
        if url == report.CURSOR_USAGE_URL:
            self.http_counts["cursor_main"] += 1
            self._maybe_revoke("cursor")
            if "cursor" in self.http_fail:
                raise self.http_fail["cursor"]
            return {
                "planUsage": {"autoPercentUsed": 12.0, "apiPercentUsed": 34.0,
                              "totalPercentUsed": 23.0, "includedSpend": 0, "limit": 100, "bonusSpend": 0},
                "billingCycleStart": (self.now - 3600) * 1000,
                "billingCycleEnd": (self.now + 86400) * 1000,
                "displayMessage": "",
            }
        if url == report.CURSOR_GROK_URL:
            self.http_counts["cursor_grok"] += 1
            if "cursor" in self.http_fail:
                raise self.http_fail["cursor"]
            return {"usagePercent": 56.0, "nextResetTimestampUtc": self.now + 86400}
        if url == report.DEEPSEEK_BALANCE_URL:
            self.http_counts["deepseek"] += 1
            self._maybe_revoke("deepseek")
            if "deepseek" in self.http_fail:
                raise self.http_fail["deepseek"]
            return {
                "is_available": True,
                "balance_infos": [{"currency": "CNY", "total_balance": "88.60",
                                   "granted_balance": "0", "topped_up_balance": "88.60"}],
            }
        if url == report.COMMANDCODE_CREDITS_URL:
            self.http_counts["cc_credits"] += 1
            self._maybe_revoke("commandcode")
            if "commandcode" in self.http_fail:
                raise self.http_fail["commandcode"]
            return {
                "credits": {"monthlyCredits": 8.3, "purchasedCredits": 0, "freeCredits": 0},
                "windowLimits": {
                    "fiveHour": {"used": 10, "cap": 100, "resetAt": (self.now + 3600) * 1000},
                    "weekly": {"used": 20, "cap": 200, "resetAt": (self.now + 86400) * 1000},
                },
            }
        if url == report.COMMANDCODE_SUBSCRIPTIONS_URL:
            self.http_counts["cc_subs"] += 1
            if "commandcode" in self.http_fail:
                raise self.http_fail["commandcode"]
            return {"success": True, "data": {
                "status": "active", "planId": "individual-go-v1",
                "currentPeriodStart": _iso(self.now - 3600),
                "currentPeriodEnd": _iso(self.now + 86400),
            }}
        raise AssertionError("unexpected http_json url: " + url)

    def _claude_request(self, url, session_key):
        if url == report.CLAUDE_ORGS_URL:
            self.http_counts["claude_orgs"] += 1
            self._maybe_revoke("claude")
            if "claude" in self.http_fail:
                raise self.http_fail["claude"]
            return [{"uuid": "11111111-1111-1111-1111-111111111111",
                     "capabilities": ["chat"], "billing_type": "subscription"}]
        if url.startswith(report.CLAUDE_USAGE_URL.split("%")[0]):
            self.http_counts["claude_usage"] += 1
            if "claude" in self.http_fail:
                raise self.http_fail["claude"]
            return {
                "five_hour": {"utilization": 11.0, "resets_at": _iso(self.now + 3600)},
                "seven_day": {"utilization": 22.0, "resets_at": _iso(self.now + 86400)},
            }
        raise AssertionError("unexpected claude url: " + url)

    def _run_agy_capture(self, argv, timeout, cwd=None, env=None, auth_abort=False):
        self.agy_calls["raw"].append(list(argv[1:]))
        args = tuple(argv[1:])
        if args == ("usage", "--help"):
            self.agy_calls["help"] += 1
            if self.agy_mode == "supported":
                return 0, "Usage:\n  agy usage --json\n", ""
            if self.agy_mode == "legacy":
                return 1, "", "error: unknown command 'usage'\n"
            if self.agy_mode == "probe_timeout":
                raise TimeoutError("查询超时")
            return 0, "", ""
        if args == report.AGY_USAGE_COMMAND:
            self.agy_calls["usage"] += 1
            self._maybe_revoke("agy")
            if self.agy_fail_usage == "offline":
                return 1, "", "network error\n"
            if self.agy_fail_usage == "unsupported":
                return 1, "", "unknown command 'usage'\n"
            if self.agy_fail_usage == "malformed":
                return 0, json.dumps({"status": "SUCCESS", "usage": {"guessed": True}}), ""
            return 0, self.agy_json, ""
        if args == report.AGY_LEGACY_COMMAND:
            self.agy_calls["legacy"] += 1
            self._maybe_revoke("agy")
            if self.agy_fail_usage == "offline":
                return 1, "", "network error\n"
            return 0, self.agy_json, ""
        raise AssertionError("unexpected agy argv: %r" % (args,))

    def _codex_run(self, path, allowed):
        self.codex_calls += 1
        self._maybe_revoke("codex")
        return {"rateLimitsByLimitId": {"codex": {
            "primary": {"windowDurationMins": 300, "usedPercent": 10, "resetsAt": self.now + 3600},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 20, "resetsAt": self.now + 86400},
        }}}

    def refresh(self, manual=False, recover=False, permit=True):
        path = str(self.permit) if permit else None
        return report.run_refresh(manual, self.ctx, recover, path)

    def snapshot_counts(self):
        out = dict(self.http_counts)
        out.update({
            "agy_help": self.agy_calls["help"],
            "agy_usage": self.agy_calls["usage"],
            "agy_legacy": self.agy_calls["legacy"],
            "codex": self.codex_calls,
        })
        return out

    def count_delta(self, before, after):
        return {k: after[k] - before[k] for k in before}


class ConfigDefaultsTest(unittest.TestCase):
    def test_grouped_defaults_and_legacy_preservation(self):
        defaults = report.normalize_config({})
        expected = {"codex": 300, "agy": 300, "deepseek": 300, "commandcode": 300,
                    "cursor": 600, "claude": 300}
        for key, value in expected.items():
            self.assertEqual(report.source_fetch_seconds(defaults, key), value, key)

        legacy = report.normalize_config({"display": {"cacheSeconds": {"fetch": 300}}})
        for key in report.SOURCE_DEFAULT_FETCH_SECONDS:
            self.assertEqual(report.source_fetch_seconds(legacy, key), 300, key)

        explicit600 = report.normalize_config({"display": {"cacheSeconds": {"fetch": 600}}})
        for key in report.SOURCE_DEFAULT_FETCH_SECONDS:
            self.assertEqual(report.source_fetch_seconds(explicit600, key), 600, key)

        low = report.normalize_config({"display": {"cacheSeconds": {"fetch": 60}}})
        self.assertEqual(report.source_fetch_seconds(low, "codex"), 300)
        self.assertEqual(report.source_fetch_seconds(low, "deepseek"), 60)
        high = report.normalize_config({"display": {"cacheSeconds": {"fetch": 900}}})
        self.assertEqual(report.source_fetch_seconds(high, "codex"), 600)
        self.assertEqual(report.source_fetch_seconds(high, "cursor"), 900)
        medium = report.normalize_config({"display": {"cacheSeconds": {"fetch": 450}}})
        self.assertEqual(report.source_fetch_seconds(medium, "codex"), 450)

    def test_normalize_is_idempotent_and_group_overrides_clamp(self):
        raw = {"display": {"cacheSeconds": {
            "groups": {"5m": 240, "10m": 720},
            "sources": {"codex": 900},
        }}}
        cfg = report.normalize_config(raw)
        self.assertEqual(report.source_fetch_seconds(cfg, "codex"), 600)
        self.assertEqual(report.source_fetch_seconds(cfg, "agy"), 240)
        self.assertEqual(report.source_fetch_seconds(cfg, "cursor"), 720)
        self.assertEqual(report.source_fetch_seconds(cfg, "claude"), 300)
        again = report.normalize_config(cfg)
        for key in report.SOURCE_DEFAULT_FETCH_SECONDS:
            self.assertEqual(report.source_fetch_seconds(again, key),
                             report.source_fetch_seconds(cfg, key), key)


class FakeClockRefreshTest(Phase1Base):
    def test_fake_clock_0_300_600_per_source_triggers_and_endpoints(self):
        # offset 0: every source fetches once; repeating at the same instant adds nothing.
        t0 = time.perf_counter()
        self.set_now(0)
        self.refresh()
        elapsed0 = time.perf_counter() - t0
        counts0 = self.snapshot_counts()
        self.assertEqual(counts0["cursor_main"], 1)
        self.assertEqual(counts0["cursor_grok"], 1)
        self.assertEqual(counts0["deepseek"], 1)
        self.assertEqual(counts0["claude_orgs"], 1)
        self.assertEqual(counts0["claude_usage"], 1)
        self.assertEqual(counts0["cc_credits"], 1)
        self.assertEqual(counts0["cc_subs"], 1)
        self.assertEqual(counts0["agy_help"], 1)
        self.assertEqual(counts0["agy_usage"], 1)
        self.assertEqual(counts0["agy_legacy"], 0)
        self.assertEqual(counts0["codex"], 1)

        self.refresh()
        self.assertEqual(self.snapshot_counts(), counts0, "same-instant refresh must dedupe all sources")

        # offset 300: 5-minute group + Claude due; Cursor/Grok (600s) stays cached.
        before = self.snapshot_counts()
        t300 = time.perf_counter()
        self.set_now(300)
        self.refresh()
        elapsed300 = time.perf_counter() - t300
        delta300 = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta300, {
            "cursor_main": 0, "cursor_grok": 0,
            "deepseek": 1, "claude_orgs": 1, "claude_usage": 1,
            "cc_credits": 1, "cc_subs": 1,
            "agy_help": 0, "agy_usage": 1, "agy_legacy": 0,
            "codex": 1,
        })
        again300 = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts(), again300)

        # offset 600: all defaults due, including Cursor and its shared Grok endpoint.
        before = self.snapshot_counts()
        t600 = time.perf_counter()
        self.set_now(600)
        self.refresh()
        elapsed600 = time.perf_counter() - t600
        delta600 = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta600, {
            "cursor_main": 1, "cursor_grok": 1,
            "deepseek": 1, "claude_orgs": 1, "claude_usage": 1,
            "cc_credits": 1, "cc_subs": 1,
            "agy_help": 0, "agy_usage": 1, "agy_legacy": 0,
            "codex": 1,
        })
        EVIDENCE.append({
            "t": [0, 300, 600],
            "deltas": [self.count_delta({k: 0 for k in counts0}, counts0), delta300, delta600],
            "elapsed_ms": [round(elapsed0 * 1000, 2), round(elapsed300 * 1000, 2), round(elapsed600 * 1000, 2)],
        })
        # All enabled columns present with data after a full refresh.
        payload = self.refresh()
        labels = [c["label"] for c in payload["columns"]]
        for expected in ("ChatGPT", "Claude", "Antigravity", "Cursor / Grok Bot", "DeepSeek", "CommandCode"):
            self.assertIn(expected, labels)

    def test_explicit_cache_fetch_300_sets_all_sources_to_300(self):
        self.raw_cfg["display"] = {"cacheSeconds": {"fetch": 300}}
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        self.set_now(300)
        self.refresh()
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["cursor_main"], 1)
        self.assertEqual(delta["cursor_grok"], 1)
        self.assertEqual(delta["codex"], 1)
        self.assertEqual(delta["agy_usage"], 1)


class CacheAndWindowTest(Phase1Base):
    def test_cached_payload_is_network_free_and_identity_scoped(self):
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        cached = report.cached_payload(self.ctx, now=self.now + 30)
        self.assertEqual(self.snapshot_counts(), before, "cache-only path must not hit endpoints")
        text = json.dumps(cached, ensure_ascii=False)
        self.assertIn("88.60", text)
        self.assertIn("11%\u200a/\u200a22%", text)

        # Different DeepSeek credential identity must hide the old cached value.
        self.secrets["deepseek-api-key"] = "sk-ds-new"
        self.kc_fp[0] = ("test.keychain-db", 1, 101, 510)
        self.ctx.invalidate_keychain()
        before = self.snapshot_counts()
        cached2 = report.cached_payload(self.ctx, now=self.now + 31)
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("88.60", json.dumps(cached2, ensure_ascii=False))
        self.refresh()
        after = self.snapshot_counts()
        self.assertEqual(after["deepseek"], before["deepseek"] + 1)
        self.assertEqual(after["cursor_main"], before["cursor_main"])

    def test_window_expiry_hides_each_window_independently(self):
        now = BASE_NOW
        claude = {
            "ts": now, "error": None,
            "session": {"pct": 77.0, "resetsAt": now + 100},
            "week": {"pct": 33.0, "resetsAt": now + 500},
            "models": [{"label": "Opus", "pct": 44.0, "resetsAt": now + 100}],
        }
        self.assertEqual(report.claude_visible(claude, now + 150),
                         {"ts": now, "error": None, "week": {"pct": 33.0, "resetsAt": now + 500}, "models": []})
        self.assertIsNone(report.claude_visible(claude, now + 501))

        cursor = {
            "ts": now, "error": None, "credId": "cid",
            "modelsPct": 12.0, "otherPct": 34.0, "cycleEnd": (now + 100) * 1000,
            "grok": {"pct": 56.0, "resetsAt": now + 500},
        }
        mid = report.cursor_visible(cursor, now + 150)
        self.assertNotIn("modelsPct", mid)
        self.assertIn("grok", mid)
        self.assertIsNone(report.cursor_visible(cursor, now + 501))

        commandcode = {
            "ts": now, "error": None, "credId": "cid",
            "fiveHour": {"pct": 10.0, "used": 10, "resetsAt": now + 100},
            "weekly": {"pct": 20.0, "used": 20, "resetsAt": now + 500},
            "monthly": None,
        }
        mid = report.commandcode_visible(commandcode, now + 150)
        self.assertNotIn("fiveHour", mid)
        self.assertIn("weekly", mid)
        self.assertIsNone(report.commandcode_visible(commandcode, now + 501))

        codex = {"source": "app-server-v1", "ts": now,
                 "primaryPct": 10.0, "primaryResetsAt": now + 100,
                 "secondaryPct": 20.0, "secondaryResetsAt": now + 500}
        mid = report.codex_visible(codex, now + 150)
        self.assertNotIn("primaryPct", mid)
        self.assertIn("secondaryPct", mid)
        self.assertIsNone(report.codex_visible(codex, now + 501))

        agy = {"ts": now, "buckets": [
            {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 10.0, "resetsAt": now + 100},
            {"id": "gemini-weekly", "label": "Gemini 7d", "usedPct": 20.0, "resetsAt": now + 500},
        ]}
        mid = report.apply_agy_reset(agy, now + 150)
        self.assertEqual([b["id"] for b in mid["buckets"]], ["gemini-weekly"])
        self.assertEqual(report.apply_agy_reset(agy, now + 501)["buckets"], [])

        # build_payload strips expired old values from columns and details too.
        self.set_now(150)
        cfg = report.normalize_config({"cursor": {"enabled": False}, "deepseek": {"enabled": False},
                                       "agy": {"enabled": False}, "commandcode": {"enabled": False},
                                       "codex": {"enabled": False}, "claude": {"enabled": True}})
        payload = report.build_payload(cfg, None, None, False, None, None, False,
                                       None, None, False, claude, None, False)
        self.assertNotIn("77.0%", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("44.0%", json.dumps(payload, ensure_ascii=False))
        self.assertIn("33.0%", json.dumps(payload, ensure_ascii=False))


class FailureBackoffTest(Phase1Base):
    def test_network_failure_keeps_valid_value_and_extends_retry(self):
        self.set_now(0)
        self.refresh()
        self.assertIn("88.60", json.dumps(self.refresh() if False else report.cached_payload(self.ctx, now=self.now), ensure_ascii=False))
        self.http_fail["deepseek"] = RuntimeError("网络不可达（offline）")
        before = self.snapshot_counts()
        self.set_now(300)
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        self.assertIn("88.60", json.dumps(out, ensure_ascii=False), "valid value retained on failure")
        failure_time = self.now
        # active failure blocks automatic and manual retries.
        for offset in (100, 299):
            self.set_now(300 + offset)
            self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        # second failure starts at +300 and extends next retry to +600.
        self.set_now(300 + 300)
        self.refresh()
        second = self.snapshot_counts()["deepseek"]
        self.assertEqual(second, before["deepseek"] + 2)
        second_failure = self.now
        self.set_now(second_failure - BASE_NOW + 599)
        self.refresh()
        self.assertEqual(self.snapshot_counts()["deepseek"], second)
        self.assertEqual(report._read_failure(report.load_state(), "deepseek") is not None, True)
        self.assertGreaterEqual(report._read_failure(report.load_state(), "deepseek")["until"], second_failure + 600)


class ManualAndProtectionTest(Phase1Base):
    def test_manual_skips_normal_cache_with_10s_global_cooldown(self):
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        self.set_now(1)
        self.refresh(manual=True)
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["cursor_main"], 1)
        self.assertEqual(delta["deepseek"], 1)
        self.assertEqual(delta["codex"], 1)
        before = self.snapshot_counts()
        self.set_now(10)  # 9s after manual
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before)
        self.set_now(11)  # 10s after manual
        self.refresh(manual=True)
        self.assertEqual(self.count_delta(before, self.snapshot_counts())["deepseek"], 1)

    def test_401_pauses_until_reauth_or_verify_success(self):
        self.set_now(0)
        self.refresh()
        self.http_fail["deepseek"] = report.HttpStatusError(401, "HTTP 401")
        self.set_now(300)
        out = self.refresh()
        self.assertNotIn("88.60", json.dumps(out, ensure_ascii=False))
        state = report.load_state()
        self.assertIn("deepseek", state.get("guardrails", {}))
        self.assertEqual(state["guardrails"]["deepseek"]["circuit"]["status"], 401)
        before = self.snapshot_counts()
        self.set_now(301)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"], "manual must not bypass 401 pause")
        # Failed explicit verification of a candidate key keeps the pause and old keychain untouched.
        self.set_now(320)
        self.refresh(manual=True)  # consume cooldown so explicit verify is not throttled
        self.set_now(330)
        res = report.run_verify("deepseek", "sk-ds-bad")
        self.assertFalse(res["ok"])
        self.assertTrue(report.load_state()["guardrails"]["deepseek"]["circuit"])
        # The explicit verify attempt itself made one request; it did not clear the pause.
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        # Explicit successful verification clears the pause.
        self.http_fail.pop("deepseek")
        self.set_now(350)
        res = report.run_verify("deepseek", "sk-ds-test")
        self.assertTrue(res["ok"], res)
        state = report.load_state()
        self.assertFalse((state.get("guardrails", {}).get("deepseek") or {}).get("circuit"))
        self.assertIn("88.60", json.dumps(state, ensure_ascii=False))

        # Cursor 401 similarly pauses; a new keychain identity resumes automatically.
        self.http_fail["cursor"] = report.HttpStatusError(401, "HTTP 401")
        self.set_now(920)  # Cursor was last fetched successfully at 320 (600s TTL).
        self.refresh()
        self.assertEqual(report.load_state()["guardrails"]["cursor"]["circuit"]["status"], 401)
        before_cursor = self.snapshot_counts()
        self.set_now(1000)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["cursor_main"], before_cursor["cursor_main"])
        self.http_fail.pop("cursor")
        self.secrets[report.CURSOR_TOKEN_SERVICE] = _cursor_token("b")
        self.kc_fp[0] = ("test.keychain-db", 1, 102, 520)
        self.ctx.invalidate_keychain()
        self.set_now(1100)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["cursor_main"], before_cursor["cursor_main"] + 1)
        self.assertFalse((report.load_state().get("guardrails", {}).get("cursor") or {}).get("circuit"))

    def test_429_backoff_15_30_60_and_not_bypassable_across_restart(self):
        self.set_now(0)
        self.refresh()
        self.http_fail["deepseek"] = report.HttpStatusError(429, "请求受限，稍后自动重试")
        before = self.snapshot_counts()
        self.set_now(300)
        out = self.refresh()
        self.assertIn("88.60", json.dumps(out, ensure_ascii=False))
        failure_time = self.now
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        state = report.load_state()
        backoff = state["guardrails"]["deepseek"]["backoff"]
        self.assertEqual(backoff["count"], 1)
        self.assertEqual(backoff["until"], failure_time + 900)

        # Restart: a fresh WorkerContext cannot bypass 429 via auto, manual, or explicit verify.
        cfg = self.ctx.get_config
        self.ctx = report.WorkerContext()
        self.ctx.get_config = cfg
        self.set_now(300 + 100)
        self.refresh()
        self.refresh(manual=True)
        verify = report.run_verify("deepseek", "sk-ds-test")
        self.assertFalse(verify["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # 15 -> 30 -> 60 -> 60 minutes (cumulative elapsed from first failure).
        expectations = [(900, 1800, 2), (2700, 3600, 3), (6300, 3600, 4)]
        for elapsed, delay, count in expectations:
            self.set_now(300 + elapsed)
            self.refresh(manual=True)
            self.assertIn("deepseek", report.load_state().get("guardrails", {}))
            state = report.load_state()
            b = state["guardrails"]["deepseek"]["backoff"]
            self.assertEqual(b["count"], count)
            self.assertEqual(b["until"], self.now + delay)
            self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + count)
        # manual within active backoff still blocked at cap.
        before_count = self.snapshot_counts()["deepseek"]
        self.set_now(300 + 6300 + 100)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["deepseek"], before_count)


class PauseResumeAndRevokeTest(Phase1Base):
    def test_locked_offline_pause_and_resume_catchup_once_per_due_source(self):
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        # No permit == locked/sleep/offline: no endpoint is called.
        self.set_now(300)
        self.refresh(permit=False)
        self.assertEqual(self.snapshot_counts(), before)

        # Resume at the same instant as the 300s trigger: each due source catches up exactly once.
        self.permit.touch()
        self.refresh()
        after_resume = self.snapshot_counts()
        delta = self.count_delta(before, after_resume)
        self.assertEqual(delta["deepseek"], 1)
        self.assertEqual(delta["codex"], 1)
        self.assertEqual(delta["agy_usage"], 1)
        self.assertEqual(delta["cursor_main"], 0)
        self.refresh()
        self.assertEqual(self.snapshot_counts(), after_resume, "duplicate trigger at same instant must dedupe")

    def test_revoke_rechecks_all_sources_and_discards_late_results(self):
        self.set_now(0)
        sources = ("cursor", "deepseek", "claude", "commandcode", "agy", "codex")
        for key in sources:
            report.save_state({})
            self.raw_cfg = {key: {"enabled": True, "menu": True, "detail": True}}
            self.ctx = report.WorkerContext()
            self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)
            self.permit.touch()
            self.revoke_on = key
            self.refresh()
            state = report.load_state()
            raw = state.get(key)
            self.assertFalse(isinstance(raw, dict) and raw.get("primaryPct") is not None
                             and key == "codex", "late codex result stored")
            if key != "codex":
                self.assertFalse(isinstance(raw, dict) and not raw.get("error"),
                                 "late result stored for %s" % key)
            self.assertIsNone(state.get("codex") if key == "codex" else None)
            self.permit.touch()
        # After restoring permission, all sources are rechecked and fetch again once.
        report.save_state({})
        self.raw_cfg = {
            "cursor": {"enabled": True}, "codex": {"enabled": True}, "claude": {"enabled": True},
            "deepseek": {"enabled": True}, "agy": {"enabled": True},
            "commandcode": {"enabled": True, "menu": True, "detail": True},
        }
        self.ctx = report.WorkerContext()
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)
        self.revoke_on = None
        self.permit.touch()
        before = self.snapshot_counts()
        self.refresh()
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["cursor_main"], 1)
        self.assertEqual(delta["deepseek"], 1)
        self.assertEqual(delta["claude_orgs"], 1)
        self.assertEqual(delta["cc_credits"], 1)
        self.assertEqual(delta["agy_usage"], 1)
        self.assertEqual(delta["codex"], 1)
        payload = report.cached_payload(self.ctx, now=self.now)
        self.assertIn("88.60", json.dumps(payload, ensure_ascii=False))


class AntigravityTest(Phase1Base):
    def test_prefers_usage_json_and_only_falls_back_when_clearly_legacy(self):
        self.set_now(0)
        self.agy_mode = "supported"
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], 1)
        self.assertEqual(self.agy_calls["legacy"], 0)
        self.assertIn("Antigravity", [c["label"] for c in out["columns"]])

        # Legacy CLI: help clearly reports unknown command -> legacy command used, usage never run.
        report._AGY_CAPABILITY_MEMO.clear()
        (self.root / "agy-capability.json").unlink(missing_ok=True)
        self.agy_calls.update({"help": 0, "usage": 0, "legacy": 0, "raw": []})
        self.agy_mode = "legacy"
        self.ctx = report.WorkerContext()
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)
        self.set_now(300)
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], 0)
        self.assertEqual(self.agy_calls["legacy"], 1)
        self.assertEqual(self.agy_calls["help"], 1)

    def test_unknown_probe_and_failure_never_repeat_or_fallback(self):
        self.agy_mode = "probe_timeout"
        self.agy_fail_usage = "offline"
        self.set_now(0)
        with self.assertRaises(RuntimeError):
            report._run_agy_usage(str(self.fake_agy))
        self.assertEqual(self.agy_calls["usage"], 1)
        self.assertEqual(self.agy_calls["legacy"], 0)
        self.assertEqual(self.agy_calls["help"], 1)

        # Malformed/unknown fields fail without guessing or trying the legacy command.
        report._AGY_CAPABILITY_MEMO.clear()
        (self.root / "agy-capability.json").unlink(missing_ok=True)
        self.agy_calls.update({"help": 0, "usage": 0, "legacy": 0, "raw": []})
        self.agy_mode = "supported"
        self.agy_fail_usage = "malformed"
        self.set_now(300)
        with self.assertRaises(RuntimeError):
            report.fetch_agy()
        self.assertEqual(self.agy_calls["usage"], 1)
        self.assertEqual(self.agy_calls["legacy"], 0)

        # Refresh-level failure backoff prevents repeated requests within 300s.
        report._AGY_CAPABILITY_MEMO.clear()
        (self.root / "agy-capability.json").unlink(missing_ok=True)
        self.agy_calls.update({"help": 0, "usage": 0, "legacy": 0, "raw": []})
        self.raw_cfg = {"agy": {"enabled": True}}
        self.ctx = report.WorkerContext()
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)
        self.agy_fail_usage = "offline"
        self.set_now(600)
        self.refresh()
        used = self.agy_calls["usage"]
        self.assertEqual(used, 1)
        self.set_now(700)
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], used)
        self.set_now(900)
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], used + 1)
        self.assertEqual(self.agy_calls["legacy"], 0)

    def test_auth_prompt_aborts_process_immediately(self):
        script = self.root / "agy-auth"
        pidfile = self.root / "agy-auth.pid"
        script.write_text(
            "#!/bin/sh\n"
            "echo $$ > '%s'\n"
            "echo 'Please login: authentication required' >&2\n"
            "sleep 30\n" % pidfile
        )
        script.chmod(0o700)
        start = time.perf_counter()
        with self.assertRaises(report.CredentialError):
            ORIG_RUN_CAPTURE([str(script), "usage", "--json"], 10, cwd=str(self.root),
                             env={"HOME": str(self.root)}, auth_abort=True)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 2.0)
        if pidfile.exists():
            pid = int(pidfile.read_text().strip())
            for _ in range(50):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.02)
            else:
                self.fail("agy child process still alive")


class CodexEofTest(Phase1Base):
    def test_codex_eof_does_not_resend_frames(self):
        cli = self.root / "codex-eof"
        log = self.root / "codex-eof.frames"
        cli.write_text(
            "#!" + sys.executable + "\n"
            "import json, sys\n"
            "line = sys.stdin.readline()\n"
            "open(%r, 'a').write(line)\n"
            "sys.exit(0)\n" % str(log)
        )
        cli.chmod(0o700)
        with patch.object(report, "find_codex", lambda cfg: str(cli)), \
                patch.object(report, "_run_codex_app_server", ORIG_CODEX_RUN):
            self.raw_cfg = {"codex": {"enabled": True}}
            self.ctx = report.WorkerContext()
            self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)
            self.set_now(0)
            out = self.refresh()
        lines = log.read_text().splitlines()
        self.assertEqual(len(lines), 1, "EOF must not resend protocol frames")
        self.assertEqual(json.loads(lines[0])["id"], 1)
        self.assertEqual(out["codexStatus"], "暂时离线")


def run():
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=1).run(suite)
    assert result.wasSuccessful()
    for item in EVIDENCE:
        lines = []
        for t, delta, elapsed in zip(item["t"], item["deltas"], item["elapsed_ms"]):
            triggered = {k: v for k, v in delta.items() if v}
            lines.append("t=%s triggers=%s endpoint_delta=%s elapsed_ms=%s" % (t, sorted(triggered), triggered, elapsed))
        sys.stdout.write("phase1 fake-clock: " + " | ".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(run())
