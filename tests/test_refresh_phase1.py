#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Offline fake-clock acceptance tests for Wane refresh phase 1.

No network, real credentials, system settings, or user services are touched.
All endpoints, Keychain reads, agy/codex processes are mocked in-process.
"""

import base64
import fcntl
import json
import os
import re
import select
import shutil
import signal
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
        self.grok_entitlement = None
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

    def _agy_payload_for(self, used5=25.0, used_week=45.0):
        return json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": (100.0 - used5) / 100.0,
                 "reset_time": _iso(BASE_NOW + 3600)},
                {"id": "gemini-weekly", "remaining_fraction": (100.0 - used_week) / 100.0,
                 "reset_time": _iso(BASE_NOW + 86400)},
            ]}]}},
        })

    def _agy_payload(self):
        return self._agy_payload_for()

    def _maybe_revoke(self, key):
        if self.revoke_on == key and self.permit.exists():
            self.permit.unlink()

    def _http_json(self, url, method="GET", headers=None, payload=None, timeout=12):
        if url == report.CURSOR_USAGE_URL:
            self.http_counts["cursor_main"] += 1
            self._maybe_revoke("cursor")
            if "cursor_main" in self.http_fail:
                raise self.http_fail["cursor_main"]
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
            if "cursor_grok" in self.http_fail:
                raise self.http_fail["cursor_grok"]
            if "cursor" in self.http_fail:
                raise self.http_fail["cursor"]
            if self.grok_entitlement == "none":
                return {"includedLimitZero": True}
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
            if "cc_credits" in self.http_fail:
                raise self.http_fail["cc_credits"]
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
            if "cc_subs" in self.http_fail:
                raise self.http_fail["cc_subs"]
            if "commandcode" in self.http_fail:
                raise self.http_fail["commandcode"]
            return {"success": True, "data": {
                "status": "active", "planId": "individual-go-v1",
                "currentPeriodStart": _iso(self.now - 3600),
                "currentPeriodEnd": _iso(self.now + 86400),
            }}
        raise AssertionError("unexpected http_json url: " + url)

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
            if self.agy_mode == "usage_only":
                return 0, "Usage: agy [command]\n", ""
            if self.agy_mode == "usage_generic_json":
                return 0, "Usage: agy [command]\nOptions:\n  --json   output JSON\n", ""
            return 0, "", ""
        if args == report.AGY_USAGE_COMMAND:
            self.agy_calls["usage"] += 1
            self._maybe_revoke("agy")
            if self.agy_fail_usage == "offline":
                return 1, "", "network error\n"
            if self.agy_fail_usage == "auth":
                return 1, "", "Please login: authentication required\n"
            if self.agy_fail_usage == "forbidden":
                return 1, "", "HTTP 403 Forbidden\n"
            if self.agy_fail_usage == "http_401":
                return 1, "", "HTTP 401\n"
            if self.agy_fail_usage == "timeout":
                raise TimeoutError("查询超时")
            if self.agy_fail_usage == "rate_limit":
                return 1, "", "HTTP 429 Too Many Requests\n"
            if self.agy_fail_usage == "empty":
                return 0, "", ""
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

    def verify(self, kind, raw, permit=True, ctx=None):
        path = str(self.permit) if permit else None
        return report.run_verify(kind, raw, ctx=self.ctx if ctx is None else ctx, permit=path)

    def restart_ctx(self):
        cfg = self.ctx.get_config
        self.ctx = report.WorkerContext()
        self.ctx.get_config = cfg

    def reset_state(self, cfg=None):
        if cfg is not None:
            self.raw_cfg = cfg
        report.save_state({})
        self.ctx = report.WorkerContext()
        self.ctx.get_config = lambda: report.normalize_config(self.raw_cfg)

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

    def test_swift_verify_budget_covers_agy_inner_timeouts(self):
        source = (Path(ROOT) / "native" / "main.swift").read_text()
        match = re.search(r"refreshVerifyBudget:\s*TimeInterval\s*=\s*(\d+(?:\.\d+)?)", source)
        self.assertIsNotNone(match, "missing Swift refreshVerifyBudget")
        budget = float(match.group(1))
        self.assertGreaterEqual(budget, report.AGY_PROBE_TIMEOUT + report.AGY_TIMEOUT + 5,
                                "Swift outer budget must cover agy probe+usage")
        self.assertGreaterEqual(source.count("timeout: refreshVerifyBudget"), 2,
                                "verify and verify-agy should share the outer budget")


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
        self.assertEqual(counts0["claude_orgs"], 0)
        self.assertEqual(counts0["claude_usage"], 0)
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
            "deepseek": 1, "claude_orgs": 0, "claude_usage": 0,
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
            "deepseek": 1, "claude_orgs": 0, "claude_usage": 0,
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
        res = self.verify("deepseek", "sk-ds-bad")
        self.assertFalse(res["ok"])
        self.assertTrue(report.load_state()["guardrails"]["deepseek"]["circuit"])
        # The explicit verify attempt itself made one request; it did not clear the pause.
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        # Explicit successful verification clears the pause.
        self.http_fail.pop("deepseek")
        self.set_now(350)
        res = self.verify("deepseek", "sk-ds-test")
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
        verify = self.verify("deepseek", "sk-ds-test")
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
        self.assertEqual(delta["claude_orgs"], 0)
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

    def test_agy_unknown_identity_not_reused_across_processes(self):
        self.set_now(0)
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], 1)
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        self.assertEqual(report.load_state()["agyLastSuccessAt"], self.now)
        cached1 = report.cached_payload(self.ctx, now=self.now + 10)
        self.assertIn("25%", json.dumps(cached1, ensure_ascii=False))

        before = self.snapshot_counts()
        self.restart_ctx()
        cached2 = report.cached_payload(self.ctx, now=self.now + 10)
        self.assertEqual(self.snapshot_counts(), before)
        text = json.dumps(cached2, ensure_ascii=False)
        self.assertNotIn("25%", text)
        self.assertNotIn("Antigravity", text)

        # 普通采样后的新 worker 保留最近成功调度时间：TTL 内不提前查询，未亲自采样前也不展示旧值。
        self.set_now(10)
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"])
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("Antigravity", json.dumps(out, ensure_ascii=False))

        # 到 TTL 自动查询一次并确认本进程显示。
        self.set_now(300)
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"] + 1)
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now), ensure_ascii=False))

    def test_agy_auth_failure_persists_pause_until_real_verify_success(self):
        self.set_now(0)
        out = self.refresh()
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        self.agy_fail_usage = "auth"
        self.set_now(300)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
        self.assertNotIn("agy", state)
        text = json.dumps(out, ensure_ascii=False)
        self.assertNotIn("25%", text)
        self.assertIn("未登录", text)

        self.restart_ctx()
        self.set_now(400)
        before = self.snapshot_counts()
        self.refresh()
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"])
        payload = report.cached_payload(self.ctx, now=self.now + 1)
        ptext = json.dumps(payload, ensure_ascii=False)
        self.assertNotIn("25%", ptext)
        self.assertIn("未登录", ptext)

        # Real re-verification that still fails auth keeps the pause.
        self.set_now(410)
        res = self.verify("agy", "")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
        self.assertNotIn("agy", state)

        self.agy_fail_usage = None
        self.set_now(425)
        before = self.snapshot_counts()
        res = self.verify("agy", "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}))
        self.assertIn("agy", state)
        self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False))

        before = self.snapshot_counts()
        self.set_now(426)
        self.refresh()
        self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"])

    def test_agy_http_403_pauses_and_clears_value_like_401(self):
        for idx, mode in enumerate(("forbidden", "http_401")):
            self.reset_state({"agy": {"enabled": True}})
            self.agy_fail_usage = None
            self.set_now(idx * 5000)
            before = self.snapshot_counts()
            out = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            self.assertIn("45%", json.dumps(out, ensure_ascii=False))
            self.agy_fail_usage = mode
            self.set_now(idx * 5000 + 300)
            before = self.snapshot_counts()
            out = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            state = report.load_state()
            self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录", mode)
            self.assertNotIn("failure", state["guardrails"]["agy"], mode)
            self.assertNotIn("agy", state, mode)
            text = json.dumps(out, ensure_ascii=False)
            self.assertNotIn("25%", text, mode)
            self.assertNotIn("45%", text, mode)
            self.assertIn("未登录", text, mode)

            # 10 秒、300 秒和 600 秒之后都不会重查（不像普通失败等待会翻倍重试）。
            self.restart_ctx()
            for offset in (301, 310, 500, 600):
                self.set_now(idx * 5000 + offset)
                before = self.snapshot_counts()
                self.refresh()
                self.refresh(manual=True)
                self.assertEqual(self.agy_calls["usage"], before["agy_usage"], "%s at %s" % (mode, offset))
            cached = report.cached_payload(self.ctx, now=self.now + 1)
            ctext = json.dumps(cached, ensure_ascii=False)
            self.assertNotIn("25%", ctext, mode)
            self.assertNotIn("45%", ctext, mode)
            self.assertIn("未登录", ctext, mode)

            # 真实重新验证失败仍保持暂停；成功后才清值恢复并复用结果。
            self.set_now(idx * 5000 + 700)
            before = self.snapshot_counts()
            res = self.verify("agy", "")
            self.assertFalse(res["ok"], mode)
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            self.assertEqual(report.load_state()["guardrails"]["agy"]["paused"], "未登录", mode)
            self.assertNotIn("agy", report.load_state(), mode)
            self.agy_fail_usage = None
            self.set_now(idx * 5000 + 920)
            before = self.snapshot_counts()
            res = self.verify("agy", "")
            self.assertTrue(res["ok"], res)
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            state = report.load_state()
            self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}), mode)
            self.assertNotIn("failure", state.get("guardrails", {}).get("agy", {}), mode)
            self.assertIn("agy", state, mode)
            self.assertIn("45%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False))
            before = self.snapshot_counts()
            self.set_now(idx * 5000 + 921)
            self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"], mode)

    def test_agy_verify_and_worker_context_identity_rules(self):
        # 同一 worker 真实验证成功后：保留复用与展示，立即自动刷新只补到期源（累计 usage +0）。
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(1300)
        before = self.snapshot_counts()
        res = self.verify("agy", "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["agy"]["ts"], self.now)
        self.assertEqual(state["agyLastSuccessAt"], self.now)
        self.assertNotIn("verifiedAt", state["agy"])
        self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                        ensure_ascii=False))
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        after = self.snapshot_counts()
        self.assertEqual(after["deepseek"], before["deepseek"] + 1)
        self.assertEqual(after["codex"], before["codex"] + 1)
        self.assertEqual(after["cursor_main"], before["cursor_main"] + 1)
        self.assertEqual(after["claude_orgs"], before["claude_orgs"])
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False))

        # 实际独立验证上下文（单次进程 ctx=None）：新 worker 保留最近成功调度时间，
        # 1/299.99 秒内不提前查询；但未亲自成功采样前既不显示 A、不认领，也不因缓存命中回填 ctx。
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(1300)
        before = self.snapshot_counts()
        res = report.run_verify("agy", "", ctx=None, permit=str(self.permit))
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["agy"]["ts"], self.now)
        self.assertEqual(state["agyLastSuccessAt"], self.now)
        self.assertNotIn("verifiedAt", state["agy"])
        self.restart_ctx()
        self.set_now(1301)
        for step in ("cached", "refresh", "refresh", "cached"):
            before_step = self.snapshot_counts()
            if step == "cached":
                payload = report.cached_payload(self.ctx, now=self.now)
            else:
                payload = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before_step["agy_usage"],
                             "step=%s at +1s must not query" % step)
            text = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("25%", text, "step=%s at +1s must stay hidden" % step)
            self.assertNotIn("Antigravity", text, "step=%s at +1s must stay hidden" % step)

        # 连续新进程（互不共享 ctx）在到期前同样不查询、不展示旧值。
        self.restart_ctx()
        before = self.snapshot_counts()
        cached = report.cached_payload(self.ctx, now=self.now)
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"], "second new process at +1s must not query")
        self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))

        # 299.99 秒仍未到期（增量 0）；300 秒整到期自动查一次（增量 +1）；301 秒不重查（增量 0）。
        self.set_now(1599.99)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"], "299.99s must remain within TTL")
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))

        self.set_now(1600)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, "300s must query once")
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        state = report.load_state()
        self.assertEqual(state["agy"]["ts"], self.now)
        self.assertEqual(state["agyLastSuccessAt"], self.now)
        self.assertNotIn("verifiedAt", state["agy"])
        self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now), ensure_ascii=False))

        # 打开菜单与定时触发同刻重合不额外调用。
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"])
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))

        self.set_now(1601)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"], "301s must reuse fresh result")
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        after = self.snapshot_counts()
        self.assertEqual(after["deepseek"], before["deepseek"] + 1, "other due source still queries normally")
        self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False))

        # 成功后换新进程仍因无可信交接隐藏旧值，但保留调度时间不提前查询。
        self.restart_ctx()
        before = self.snapshot_counts()
        cached = report.cached_payload(self.ctx, now=self.now)
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"])
        self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))

    def test_agy_new_worker_hides_on_expiry_timeout_backoff_and_identity_switch(self):
        # 独立验证后新 worker：到期查询超时、429 退避、未知响应及换账号 B=35% 时都不得泄露旧 A=25%。
        for idx, mode in enumerate(("timeout", "rate_limit", "malformed")):
            self.reset_state({"agy": {"enabled": True}})
            self.agy_fail_usage = None
            self.agy_json = self._agy_payload_for()
            self.set_now(idx * 1000)
            res = report.run_verify("agy", "", ctx=None, permit=str(self.permit))
            self.assertTrue(res["ok"], res)
            self.restart_ctx()
            self.set_now(idx * 1000 + 300)
            self.agy_fail_usage = mode
            before = self.snapshot_counts()
            out = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            text = json.dumps(out, ensure_ascii=False)
            self.assertNotIn("25%", text, mode)
            self.assertNotIn("45%", text, mode)
            cached = report.cached_payload(self.ctx, now=self.now + 1)
            self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False), mode)
            state = report.load_state()
            guard = state.get("guardrails", {}).get("agy", {})
            if mode == "rate_limit":
                self.assertIn("backoff", guard, mode)
            else:
                self.assertIn("failure", guard, mode)
            # 退避/失败等待期间后续触发仍隐藏且不重发。
            self.set_now(idx * 1000 + 310)
            before = self.snapshot_counts()
            out = self.refresh(manual=True)
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"], mode)
            self.assertNotIn("25%", json.dumps(out, ensure_ascii=False), mode)
            self.assertNotIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                      ensure_ascii=False), mode)

        # 到期后换身份返回 B=35%：只显示新值，不残留 A=25%；403 清空旧值并暂停。
        for idx, mode in enumerate(("switch_b", "forbidden")):
            self.reset_state({"agy": {"enabled": True}})
            self.agy_fail_usage = None
            self.agy_json = self._agy_payload_for()
            self.set_now(idx * 1000 + 1300)
            res = report.run_verify("agy", "", ctx=None, permit=str(self.permit))
            self.assertTrue(res["ok"], res)
            self.restart_ctx()
            self.set_now(idx * 1000 + 1600)
            if mode == "switch_b":
                self.agy_json = self._agy_payload_for(35.0, 55.0)
            else:
                self.agy_fail_usage = "forbidden"
            before = self.snapshot_counts()
            out = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            text = json.dumps(out, ensure_ascii=False)
            self.assertNotIn("25%", text, mode)
            self.assertNotIn("45%", text, mode)
            if mode == "switch_b":
                self.assertIn("35%", text)
                self.assertIn("55%", text)
                self.assertIn("35%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                              ensure_ascii=False))
            else:
                self.assertIn("未登录", text)
                self.assertNotIn("agy", report.load_state(), mode)
                self.assertNotIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                          ensure_ascii=False))

    def test_agy_same_worker_expiry_failure_hides_old_value(self):
        # 同 worker 亲自采样 A 后，TTL 到期遇超时或 429 退避也不回退旧值；TTL 内仍保留同 worker 复用。
        for idx, mode in enumerate(("timeout", "rate_limit")):
            self.reset_state({"agy": {"enabled": True}})
            self.agy_fail_usage = None
            self.set_now(idx * 1000)
            out = self.refresh()
            self.assertIn("25%", json.dumps(out, ensure_ascii=False))
            self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                           ensure_ascii=False))
            # TTL 内同 worker 正常复用，不重复查询。
            before = self.snapshot_counts()
            self.set_now(idx * 1000 + 100)
            out = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"], mode)
            self.assertIn("25%", json.dumps(out, ensure_ascii=False), mode)
            # 到期失败/退避：隐藏旧值。
            self.set_now(idx * 1000 + 300)
            self.agy_fail_usage = mode
            before = self.snapshot_counts()
            out = self.refresh()
            self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1, mode)
            self.assertNotIn("25%", json.dumps(out, ensure_ascii=False), mode)
            self.assertNotIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                      ensure_ascii=False), mode)

    def test_agy_installed_binary_alone_is_not_verified(self):
        self.assertIsNotNone(report.find_agy())
        for idx, mode in enumerate(("empty", "malformed", "auth")):
            self.reset_state()
            self.agy_fail_usage = mode
            self.set_now(idx * 2000)
            before = self.snapshot_counts()
            res = self.verify("agy", "")
            self.assertFalse(res["ok"], mode)
            self.assertEqual(self.snapshot_counts()["agy_usage"], before["agy_usage"] + 1)
            state = report.load_state()
            self.assertNotIn("agy", state)
            if mode == "auth":
                self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
            cached = report.cached_payload(self.ctx, now=self.now)
            self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))


class AgyStreamClassificationTest(Phase1Base):
    """合成 agy 替身：分流 stdout/stderr 与警告内容，覆盖认证提示与无关警告。"""

    def setUp(self):
        super().setUp()
        self.usage_log = self.root / "agy-usage.log"
        real_capture = patch.object(report, "_run_process_capture", ORIG_RUN_CAPTURE)
        real_capture.start()
        self.addCleanup(real_capture.stop)

    def _usage_count(self):
        return self.usage_log.read_text().count("x") if self.usage_log.exists() else 0

    def _install_fake(self, body):
        self.fake_agy.write_text(
            "#!" + sys.executable + "\n"
            "import sys, time\n"
            "args = sys.argv[1:]\n"
            "if args == ['usage', '--help']:\n"
            "    sys.stdout.write('Usage:\\n  agy usage --json\\n')\n"
            "    sys.exit(0)\n"
            "if args != ['usage', '--json']:\n"
            "    sys.exit(2)\n"
            "open(%r, 'a').write('x')\n" % str(self.usage_log)
            + body
        )
        self.fake_agy.chmod(0o700)
        report._AGY_CAPABILITY_MEMO.clear()
        (self.root / "agy-capability.json").unlink(missing_ok=True)

    @staticmethod
    def _json_body(payload, order="before", warning="optional plugin: login required"):
        if order == "before":
            return (
                "sys.stderr.write(%r)\n"
                "sys.stderr.flush()\n"
                "time.sleep(0.15)\n"
                "sys.stdout.write(%r)\n"
                "sys.stdout.flush()\n"
                "sys.exit(0)\n" % (warning + "\n", payload)
            )
        return (
            "sys.stdout.write(%r)\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.15)\n"
            "sys.stderr.write(%r)\n"
            "sys.stderr.flush()\n"
            "sys.exit(0)\n" % (payload, warning + "\n")
        )

    def test_unrelated_stderr_warning_keeps_valid_result_in_both_orders(self):
        for order in ("before", "after"):
            for path in ("refresh", "verify"):
                with self.subTest(order=order, path=path):
                    self.usage_log.unlink(missing_ok=True)
                    self.reset_state({"agy": {"enabled": True}})
                    self.set_now(0)
                    self._install_fake(self._json_body(self._agy_payload(), order))
                    before = self._usage_count()
                    if path == "refresh":
                        out = self.refresh()
                        self.assertEqual(self._usage_count(), before + 1)
                        text = json.dumps(out, ensure_ascii=False)
                        self.assertIn("25%", text)
                        self.assertIn("45%", text)
                    else:
                        res = self.verify("agy", "")
                        self.assertTrue(res["ok"], res)
                        self.assertEqual(self._usage_count(), before + 1)
                    state = report.load_state()
                    self.assertIn("agy", state)
                    self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}))
                    cached = json.dumps(report.cached_payload(self.ctx, now=self.now), ensure_ascii=False)
                    self.assertIn("25%", cached)
                    self.assertIn("45%", cached)
                    before_refresh = self._usage_count()
                    out = self.refresh()
                    self.assertEqual(self._usage_count(), before_refresh, "must not duplicate within TTL")
                    text = json.dumps(out, ensure_ascii=False)
                    self.assertIn("25%", text)
                    self.assertIn("45%", text)

    def test_warning_variants_are_ignored_but_explicit_prompt_blocks(self):
        warnings = (
            "optional plugin: login required",
            "warning: login required",
            "[WARN] optional-plugin: authentication required",
            "Optional plugin 'gemini' requires login required",
            "login required (optional plugin)",
        )
        for idx, warning in enumerate(warnings):
            with self.subTest(warning=warning):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(0)
                self._install_fake(self._json_body(self._agy_payload(), "before", warning))
                out = self.refresh()
                self.assertIn("25%", json.dumps(out, ensure_ascii=False), warning)
                state = report.load_state()
                self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}), warning)

        self.usage_log.unlink(missing_ok=True)
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(0)
        self._install_fake(
            "sys.stderr.write('optional plugin: login required\\n')\n"
            "sys.stderr.write('Please login: authentication required\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(30)\n"
            "sys.exit(1)\n"
        )
        start = time.perf_counter()
        with self.assertRaises(report.CredentialError):
            report._run_agy_usage(str(self.fake_agy))
        self.assertLess(time.perf_counter() - start, 2.0)
        start = time.perf_counter()
        out = self.refresh()
        self.assertLess(time.perf_counter() - start, 2.0)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
        self.assertNotIn("agy", state)
        self.assertIn("未登录", json.dumps(out, ensure_ascii=False))

    def test_empty_exit_1_and_permission_denied_use_existing_failure_feedback(self):
        cases = (
            ("empty_exit_1", "sys.exit(1)\n"),
            ("permission_denied", "sys.stderr.write('permission denied\\n'); sys.exit(1)\n"),
            ("permission_denied_403", "sys.stderr.write('403 permission denied\\n'); sys.exit(1)\n"),
            ("warning_permission_denied",
             "sys.stderr.write('WARNING: permission denied\\n'); sys.exit(1)\n"),
            ("warning_permission_denied_403",
             "sys.stderr.write('WARNING: 403 permission denied\\n'); sys.exit(1)\n"),
            ("warning_only_login_required",
             "sys.stderr.write('optional plugin: login required\\n'); sys.exit(1)\n"),
            ("warning_login_required",
             "sys.stderr.write('warning: login required\\n'); sys.exit(1)\n"),
        )
        for idx, (mode, body) in enumerate(cases):
            with self.subTest(mode=mode):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(idx * 1000)
                self._install_fake(body)
                out = self.refresh()
                state = report.load_state()
                guard = state.get("guardrails", {}).get("agy", {})
                self.assertNotIn("paused", guard, mode)
                self.assertIn("failure", guard, mode)
                self.assertNotIn("agy", state, mode)
                text = json.dumps(out, ensure_ascii=False)
                self.assertIn("没有返回额度", text, mode)
                self.assertNotIn("未登录", text, mode)
                self.assertNotIn("登录已过期", text, mode)

                res = self.verify("agy", "")
                self.assertFalse(res["ok"], mode)
                self.assertEqual(res["error"], "没有返回额度", mode)
                guard = report.load_state().get("guardrails", {}).get("agy", {})
                self.assertNotIn("paused", guard, mode)

    def test_real_fake_401_403_clears_value_and_persists_pause(self):
        for idx, (label, bad) in enumerate((
            ("http_401", "HTTP 401\n"),
            ("http_403_forbidden", "HTTP 403 Forbidden\n"),
        )):
            with self.subTest(label=label):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(0)
                payload = self._agy_payload()
                self._install_fake("sys.stdout.write(%r); sys.stdout.flush(); sys.exit(0)\n" % payload)
                out = self.refresh()
                self.assertIn("25%", json.dumps(out, ensure_ascii=False))
                self._install_fake("sys.stderr.write(%r); sys.stderr.flush(); sys.exit(1)\n" % bad)
                self.set_now(300)
                before = self._usage_count()
                out = self.refresh()
                self.assertEqual(self._usage_count(), before + 1)
                state = report.load_state()
                self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
                self.assertNotIn("agy", state)
                text = json.dumps(out, ensure_ascii=False)
                self.assertNotIn("25%", text)
                self.assertNotIn("45%", text)
                self.assertIn("未登录", text)

                self.restart_ctx()
                self.set_now(400)
                before = self._usage_count()
                self.refresh()
                self.refresh(manual=True)
                self.assertEqual(self._usage_count(), before)
                cached = json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False)
                self.assertIn("未登录", cached)
                self.assertNotIn("25%", cached)

                self.set_now(410)
                res = self.verify("agy", "")
                self.assertFalse(res["ok"])
                self.assertEqual(self._usage_count(), before + 1)
                self.assertEqual(report.load_state()["guardrails"]["agy"]["paused"], "未登录")
                self.assertNotIn("agy", report.load_state())

                self._install_fake("sys.stdout.write(%r); sys.stdout.flush(); sys.exit(0)\n" % payload)
                self.set_now(425)
                res = self.verify("agy", "")
                self.assertTrue(res["ok"], res)
                state = report.load_state()
                self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}))
                self.assertIn("agy", state)
                self.assertIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                                ensure_ascii=False))

    def _assert_success_visible(self, text, label=""):
        self.assertIn("25%", text, label)
        self.assertIn("45%", text, label)
        state = report.load_state()
        self.assertIn("agy", state, label)
        self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}), label)
        cached = json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False)
        self.assertIn("25%", cached, label)
        self.assertIn("45%", cached, label)

    def _install_success(self, payload=None):
        payload = self._agy_payload() if payload is None else payload
        self._install_fake(
            "sys.stdout.write(%r)\n"
            "sys.stdout.flush()\n"
            "sys.exit(0)\n" % payload)

    def test_warning_prefixed_auth_lines_clear_value_and_persist_pause(self):
        cases = (
            ("warning_http_401", "WARNING: HTTP 401 Unauthorized\n"),
            ("warning_http_403", "WARNING: HTTP 403 Forbidden\n"),
            ("warn_usage_http_403", "[WARN] usage request failed: HTTP 403 Forbidden\n"),
        )
        for idx, (label, line) in enumerate(cases):
            for path in ("refresh", "verify"):
                with self.subTest(label=label, path=path):
                    base = idx * 1000
                    self.usage_log.unlink(missing_ok=True)
                    self.reset_state({"agy": {"enabled": True}})
                    self.set_now(base)
                    self._install_success()
                    out = self.refresh()
                    self.assertIn("25%", json.dumps(out, ensure_ascii=False), label)
                    self.assertIn("45%", json.dumps(out, ensure_ascii=False), label)

                    self._install_fake(
                        "sys.stderr.write(%r)\n"
                        "sys.stderr.flush()\n"
                        "sys.exit(1)\n" % line)
                    self.set_now(base + 300)
                    before = self._usage_count()
                    if path == "refresh":
                        out = self.refresh()
                        self.assertEqual(self._usage_count(), before + 1, label)
                        text = json.dumps(out, ensure_ascii=False)
                        self.assertNotIn("25%", text, label)
                        self.assertNotIn("45%", text, label)
                        self.assertIn("未登录", text, label)
                    else:
                        res = self.verify("agy", "")
                        self.assertFalse(res["ok"], res)
                        self.assertEqual(res["error"], "未登录", label)
                        self.assertEqual(self._usage_count(), before + 1, label)
                    state = report.load_state()
                    self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录", label)
                    self.assertNotIn("agy", state, label)

                    self.restart_ctx()
                    self.set_now(base + 400)
                    before = self._usage_count()
                    self.refresh()
                    self.set_now(base + 401)
                    self.refresh(manual=True)
                    self.assertEqual(self._usage_count(), before, label)
                    cached = json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                        ensure_ascii=False)
                    self.assertIn("未登录", cached, label)
                    self.assertNotIn("25%", cached, label)

                    self.set_now(base + 415)
                    before = self._usage_count()
                    res = self.verify("agy", "")
                    self.assertFalse(res["ok"], res)
                    self.assertEqual(self._usage_count(), before + 1, label)
                    self.assertEqual(report.load_state()["guardrails"]["agy"]["paused"], "未登录", label)
                    self.assertNotIn("agy", report.load_state(), label)

                    self._install_success()
                    self.set_now(base + 430)
                    before = self._usage_count()
                    res = self.verify("agy", "")
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(self._usage_count(), before + 1, label)
                    self._assert_success_visible(
                        json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False),
                        label)

    def test_eof_classifies_unterminated_auth_warning_tail(self):
        self.usage_log.unlink(missing_ok=True)
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(0)
        self._install_fake(
            "sys.stderr.write('WARNING: HTTP 401 Unauthorized')\n"
            "sys.stderr.flush()\n"
            "sys.exit(1)\n")
        out = self.refresh()
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
        self.assertNotIn("agy", state)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("未登录", text)
        self.assertNotIn("25%", text)

    def test_warning_prefixed_login_prompt_interrupts_promptly(self):
        bodies = (
            ("with_newline",
             "sys.stderr.write('[WARN] Please log in to continue\\n')\n"
             "sys.stderr.flush()\n"
             "time.sleep(4)\n"
             "sys.exit(1)\n"),
            ("without_newline",
             "sys.stderr.write('[WARN] Please log in to continue')\n"
             "sys.stderr.flush()\n"
             "time.sleep(4)\n"
             "sys.exit(1)\n"),
        )
        for idx, (label, body) in enumerate(bodies):
            with self.subTest(label=label):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(idx * 1000)
                self._install_fake(body)
                start = time.perf_counter()
                with self.assertRaises(report.CredentialError):
                    report._run_agy_usage(str(self.fake_agy))
                self.assertLess(time.perf_counter() - start, 2.0, label)
                start = time.perf_counter()
                out = self.refresh()
                self.assertLess(time.perf_counter() - start, 2.0, label)
                state = report.load_state()
                self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录", label)
                self.assertNotIn("agy", state, label)
                self.assertIn("未登录", json.dumps(out, ensure_ascii=False), label)

    def test_standalone_login_prompt_after_plugin_warning_still_blocks(self):
        self.usage_log.unlink(missing_ok=True)
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(0)
        self._install_fake(
            "sys.stderr.write('optional plugin: login required\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(0.15)\n"
            "sys.stderr.write('Please log in: authentication required\\n')\n"
            "sys.stderr.flush()\n"
            "time.sleep(4)\n"
            "sys.exit(1)\n")
        start = time.perf_counter()
        with self.assertRaises(report.CredentialError):
            report._run_agy_usage(str(self.fake_agy))
        self.assertLess(time.perf_counter() - start, 2.0)
        out = self.refresh()
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
        self.assertNotIn("agy", state)
        self.assertIn("未登录", json.dumps(out, ensure_ascii=False))

    def test_split_login_required_tail_with_plugin_suffix_keeps_valid_result(self):
        payload = self._agy_payload()
        bodies = (
            ("tail_then_suffix",
             "sys.stderr.write('login required')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.15)\n"
             "sys.stderr.write(' (optional plugin)\\n')\n"
             "sys.stderr.flush()\n"
             "sys.stdout.write(%r)\n"
             "sys.stdout.flush()\n"
             "sys.exit(0)\n" % payload),
            ("multi_chunk",
             "sys.stderr.write('login requ')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.05)\n"
             "sys.stderr.write('ired (optional plu')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.05)\n"
             "sys.stderr.write('gin)\\n')\n"
             "sys.stderr.flush()\n"
             "sys.stdout.write(%r)\n"
             "sys.stdout.flush()\n"
             "sys.exit(0)\n" % payload),
            ("unterminated_eof",
             "sys.stderr.write('login required (optional plugin)')\n"
             "sys.stderr.flush()\n"
             "sys.stdout.write(%r)\n"
             "sys.stdout.flush()\n"
             "sys.exit(0)\n" % payload),
        )
        for idx, (label, body) in enumerate(bodies):
            for path in ("refresh", "verify"):
                with self.subTest(chunk=label, path=path):
                    self.usage_log.unlink(missing_ok=True)
                    self.reset_state({"agy": {"enabled": True}})
                    self.set_now(idx * 1000)
                    self._install_fake(body)
                    before = self._usage_count()
                    if path == "refresh":
                        out = self.refresh()
                        self.assertEqual(self._usage_count(), before + 1, label)
                        text = json.dumps(out, ensure_ascii=False)
                        self._assert_success_visible(text, label)
                    else:
                        res = self.verify("agy", "")
                        self.assertTrue(res["ok"], res)
                        self.assertEqual(self._usage_count(), before + 1, label)
                        cached = json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                            ensure_ascii=False)
                        self._assert_success_visible(cached, label)
                    before_refresh = self._usage_count()
                    out = self.refresh()
                    self.assertEqual(self._usage_count(), before_refresh, label)
                    text = json.dumps(out, ensure_ascii=False)
                    self.assertIn("25%", text, label)
                    self.assertIn("45%", text, label)

    def test_warning_prefixed_login_required_with_valid_json_keeps_result(self):
        payload = self._agy_payload()
        for idx, order in enumerate(("before", "after")):
            for path in ("refresh", "verify"):
                with self.subTest(order=order, path=path):
                    self.usage_log.unlink(missing_ok=True)
                    self.reset_state({"agy": {"enabled": True}})
                    self.set_now(idx * 1000)
                    self._install_fake(self._json_body(payload, order, "warning: login required"))
                    before = self._usage_count()
                    if path == "refresh":
                        out = self.refresh()
                        self.assertEqual(self._usage_count(), before + 1, order)
                        self._assert_success_visible(
                            json.dumps(out, ensure_ascii=False), order)
                    else:
                        res = self.verify("agy", "")
                        self.assertTrue(res["ok"], res)
                        self.assertEqual(self._usage_count(), before + 1, order)
                        self._assert_success_visible(
                            json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                       ensure_ascii=False), order)
                    before_refresh = self._usage_count()
                    out = self.refresh()
                    self.assertEqual(self._usage_count(), before_refresh, order)
                    text = json.dumps(out, ensure_ascii=False)
                    self.assertIn("25%", text, order)
                    self.assertIn("45%", text, order)

    def test_warning_prefixed_login_required_unterminated_tail_keeps_result(self):
        payload = self._agy_payload()
        for idx, path in enumerate(("refresh", "verify")):
            with self.subTest(path=path):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(idx * 1000)
                self._install_fake(
                    "sys.stderr.write('warning: login required')\n"
                    "sys.stderr.flush()\n"
                    "sys.stdout.write(%r)\n"
                    "sys.stdout.flush()\n"
                    "sys.exit(0)\n" % payload)
                before = self._usage_count()
                if path == "refresh":
                    out = self.refresh()
                    self.assertEqual(self._usage_count(), before + 1)
                    self._assert_success_visible(json.dumps(out, ensure_ascii=False))
                else:
                    res = self.verify("agy", "")
                    self.assertTrue(res["ok"], res)
                    self.assertEqual(self._usage_count(), before + 1)
                    self._assert_success_visible(
                        json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                   ensure_ascii=False))

    def test_chunked_429_keeps_rate_limit_without_auth_pause(self):
        cases = (
            ("http_429_chunks",
             "sys.stderr.write('HTTP 429')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.05)\n"
             "sys.stderr.write(' Too Many Requests\\n')\n"
             "sys.stderr.flush()\n"
             "sys.exit(1)\n"),
            ("warning_login_required_http_429",
             "sys.stderr.write('warning: login required\\n')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.05)\n"
             "sys.stderr.write('HTTP 429 Too Many Requests\\n')\n"
             "sys.stderr.flush()\n"
             "sys.exit(1)\n"),
        )
        for idx, (label, body) in enumerate(cases):
            with self.subTest(label=label):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(idx * 1000)
                self._install_fake(body)
                out = self.refresh()
                state = report.load_state()
                guard = state.get("guardrails", {}).get("agy", {})
                self.assertEqual(guard.get("backoff", {}).get("count"), 1, label)
                self.assertNotIn("paused", guard, label)
                self.assertNotIn("agy", state, label)
                self.assertIn("受限", json.dumps(out, ensure_ascii=False), label)
                before = self._usage_count()
                self.set_now(idx * 1000 + 20)
                res = self.verify("agy", "")
                self.assertFalse(res["ok"], res)
                self.assertIn("受限", res["error"], label)
                self.assertEqual(self._usage_count(), before, label)
                guard = report.load_state().get("guardrails", {}).get("agy", {})
                self.assertNotIn("paused", guard, label)

    def test_revocation_during_stream_discards_late_result_and_does_not_pause(self):
        payload = self._agy_payload()
        self.usage_log.unlink(missing_ok=True)
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(0)
        self._install_fake(
            "sys.stdout.write(%r)\n"
            "sys.stdout.flush()\n"
            "time.sleep(0.05)\n"
            "import os\n"
            "os.unlink(%r)\n"
            "time.sleep(0.2)\n"
            "sys.exit(1)\n" % (payload, str(self.permit)))
        before = self._usage_count()
        out = self.refresh()
        self.assertEqual(self._usage_count(), before + 1)
        state = report.load_state()
        self.assertNotIn("agy", state)
        guard = state.get("guardrails", {}).get("agy", {})
        self.assertNotIn("paused", guard)
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("25%", json.dumps(report.cached_payload(self.ctx, now=self.now + 1),
                                          ensure_ascii=False))
        self.permit.touch()

    def test_chunked_auth_warning_lines_classify_after_newline(self):
        cases = (
            ("warning_http_401_chunks",
             "sys.stderr.write('WARNING: HTTP 401')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.05)\n"
             "sys.stderr.write(' Unauthorized\\n')\n"
             "sys.stderr.flush()\n"
             "sys.exit(1)\n"),
            ("warn_please_login_chunks",
             "sys.stderr.write('[WARN] Please log')\n"
             "sys.stderr.flush()\n"
             "time.sleep(0.05)\n"
             "sys.stderr.write(' in to continue\\n')\n"
             "sys.stderr.flush()\n"
             "sys.exit(1)\n"),
        )
        for idx, (label, body) in enumerate(cases):
            with self.subTest(label=label):
                self.usage_log.unlink(missing_ok=True)
                self.reset_state({"agy": {"enabled": True}})
                self.set_now(idx * 1000)
                self._install_fake(body)
                out = self.refresh()
                state = report.load_state()
                self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录", label)
                self.assertNotIn("agy", state, label)
                self.assertIn("未登录", json.dumps(out, ensure_ascii=False), label)

    def test_permission_denied_keeps_existing_pause_and_neutral_feedback(self):
        self.usage_log.unlink(missing_ok=True)
        self.reset_state({"agy": {"enabled": True}})
        self.set_now(0)
        self._install_fake(
            "sys.stderr.write('WARNING: HTTP 401 Unauthorized\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(1)\n")
        out = self.refresh()
        self.assertEqual(report.load_state()["guardrails"]["agy"]["paused"], "未登录")
        self.assertIn("未登录", json.dumps(out, ensure_ascii=False))

        self._install_fake(
            "sys.stderr.write('WARNING: 403 permission denied\\n')\n"
            "sys.stderr.flush()\n"
            "sys.exit(1)\n")
        self.set_now(20)
        before = self._usage_count()
        res = self.verify("agy", "")
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["error"], "没有返回额度", res)
        self.assertEqual(self._usage_count(), before + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["paused"], "未登录")
        self.assertNotIn("agy", state)
        self.set_now(21)
        self.refresh()
        self.refresh(manual=True)
        self.assertEqual(self._usage_count(), before + 1)

        self._install_success()
        self.set_now(400)
        before = self._usage_count()
        res = self.verify("agy", "")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self._usage_count(), before + 1)
        self._assert_success_visible(
            json.dumps(report.cached_payload(self.ctx, now=self.now + 1), ensure_ascii=False))


class VerifyChainTest(Phase1Base):
    def test_verify_revoke_and_busy_lock_never_reach_endpoints(self):
        self.set_now(0)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-test", permit=False)
        self.assertFalse(res["ok"])
        self.assertIn("暂停", res["error"])
        self.assertEqual(self.snapshot_counts(), before)

        self.permit.unlink()
        res = self.verify("deepseek", "sk-ds-test", permit=True)
        self.assertFalse(res["ok"])
        self.assertIn("暂停", res["error"])
        self.assertEqual(self.snapshot_counts(), before)
        self.permit.touch()

        lock_path = os.path.join(report.CACHE_DIR, "refresh.lock")
        outer = open(lock_path, "a")
        fcntl.flock(outer, fcntl.LOCK_EX)
        try:
            start = time.perf_counter()
            res = self.verify("deepseek", "sk-ds-test")
            elapsed = time.perf_counter() - start
        finally:
            fcntl.flock(outer, fcntl.LOCK_UN)
            outer.close()
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("busy"))
        self.assertLess(elapsed, 0.5, "verify waited on whole-round refresh lock: %.3fs" % elapsed)
        self.assertEqual(self.snapshot_counts(), before)

    def test_verify_global_and_per_source_cooldown(self):
        self.set_now(0)
        self.refresh()
        self.set_now(1)
        self.refresh(manual=True)
        before = self.snapshot_counts()
        self.set_now(3)
        res = self.verify("deepseek", "sk-ds-test")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("throttled"))
        self.assertEqual(self.snapshot_counts(), before)

        self.set_now(11)  # 10s after the manual refresh at t=1
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-test")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        self.assertEqual(report.load_state().get("manualTs"), self.now)

        # Verify attempt consumes global 10s cooldown: 2s later manual refresh sends nothing.
        self.set_now(13)
        before = self.snapshot_counts()
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before)

        # Per-source cooldown alone still blocks verify even without a global timestamp.
        state = report.load_state()
        state.pop("manualTs", None)
        state["guardrails"]["deepseek"]["manualTs"] = self.now - 2
        report.save_state(state)
        self.set_now(15)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-test")
        self.assertFalse(res["ok"])
        self.assertTrue(res.get("throttled"))
        self.assertEqual(self.snapshot_counts(), before)

    def test_verify_respects_429_and_failure_backoff_without_consuming_cooldown(self):
        self.set_now(0)
        self.http_fail["deepseek"] = report.HttpStatusError(429, "请求受限，稍后自动重试")
        self.refresh()
        self.assertEqual(self.snapshot_counts()["deepseek"], 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["deepseek"]["backoff"]["count"], 1)
        self.assertEqual(state["guardrails"]["deepseek"]["backoff"]["until"], self.now + 900)
        before = self.snapshot_counts()
        self.set_now(20)
        res = self.verify("deepseek", "sk-ds-test")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("manualTs", report.load_state())
        self.set_now(21)
        res = self.verify("deepseek", "sk-ds-test")
        self.assertFalse(res["ok"])
        self.assertNotIn("manualTs", report.load_state())
        self.assertEqual(self.snapshot_counts(), before)

        # Network failure wait behaves the same for Cursor, and blocked verify leaves cooldown free.
        self.set_now(600)
        self.http_fail["cursor_main"] = RuntimeError("网络不可达（offline）")
        self.refresh()
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["cursor"]["failure"]["count"], 1)
        before = self.snapshot_counts()
        self.set_now(650)
        res = self.verify("cursor", self.secrets[report.CURSOR_TOKEN_SERVICE])
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("manualTs", report.load_state())

        # Once 429 backoff expires, verify is allowed again (proving blocked attempts consumed nothing).
        self.http_fail.pop("deepseek")
        self.set_now(900)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-test")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

    def test_verify_same_identity_first_401_403_clears_cache_and_persists_pause(self):
        for idx, status in enumerate((401, 403)):
            self.reset_state({"deepseek": {"enabled": True}})
            self.http_fail.pop("deepseek", None)
            self.secrets["deepseek-api-key"] = "sk-ds-test"
            self.kc_fp[0] = ("test.keychain-db", 1, 110 + idx, 600 + idx)
            self.ctx.invalidate_keychain()
            self.set_now(idx * 1000)
            out = self.refresh()
            self.assertIn("88.60", json.dumps(out, ensure_ascii=False))
            self.http_fail["deepseek"] = report.HttpStatusError(status, "HTTP %d" % status)
            self.set_now(idx * 1000 + 300)
            before = self.snapshot_counts()
            res = self.verify("deepseek", "sk-ds-test")
            self.assertFalse(res["ok"])
            self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
            state = report.load_state()
            self.assertNotIn("deepseek", state)
            circuit = state["guardrails"]["deepseek"]["circuit"]
            self.assertEqual(circuit["status"], status)
            self.assertEqual(circuit["credId"], report.cred_id("sk-ds-test"))

            # Pause survives worker restart and keeps both auto and manual refresh off the endpoint.
            self.restart_ctx()
            payload = report.cached_payload(self.ctx, now=self.now + 10)
            self.assertNotIn("88.60", json.dumps(payload, ensure_ascii=False))
            self.assertEqual(payload["credentials"]["deepseek"]["status"], "invalid")
            before = self.snapshot_counts()
            self.refresh()
            self.set_now(idx * 1000 + 302)
            self.refresh(manual=True)
            self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"])

    def test_verify_new_credential_failure_does_not_pollute_old_identity(self):
        self.set_now(0)
        self.refresh()
        old_cid = report.cred_id("sk-ds-test")
        self.assertEqual(report.load_state()["deepseek"]["credId"], old_cid)
        self.http_fail["deepseek"] = report.HttpStatusError(401, "HTTP 401")
        self.set_now(300)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-new-b")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        state = report.load_state()
        self.assertEqual(state["deepseek"]["credId"], old_cid)
        self.assertIn("88.60", json.dumps(state["deepseek"], ensure_ascii=False))
        self.assertNotIn("circuit", state.get("guardrails", {}).get("deepseek", {}))
        self.assertEqual(self.secrets["deepseek-api-key"], "sk-ds-test")
        payload = report.cached_payload(self.ctx, now=self.now + 1)
        self.assertIn("88.60", json.dumps(payload, ensure_ascii=False))

        # The failed candidate attempt still consumes the global cooldown.
        self.set_now(302)
        before2 = self.snapshot_counts()
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before2)

        # When old identity is already paused, a failing new candidate keeps the old pause intact.
        self.reset_state({"deepseek": {"enabled": True}})
        self.http_fail["deepseek"] = report.HttpStatusError(401, "HTTP 401")
        self.set_now(500)
        self.refresh()
        circuit = report.load_state()["guardrails"]["deepseek"]["circuit"]
        self.assertEqual(circuit["credId"], old_cid)
        self.set_now(520)
        res = self.verify("deepseek", "sk-ds-new-b")
        self.assertFalse(res["ok"])
        state = report.load_state()
        circuit = state["guardrails"]["deepseek"]["circuit"]
        self.assertEqual(circuit["credId"], old_cid)
        self.assertEqual(circuit["status"], 401)
        self.assertNotIn("deepseek", state)

    def test_verify_candidate_failures_wait_independently_and_persist(self):
        # 首次配置：没有旧身份，429 必须写入候选凭据自己的持久等待。
        self.reset_state({"deepseek": {"enabled": True}})
        self.secrets.pop("deepseek-api-key", None)
        self.http_fail["deepseek"] = report.HttpStatusError(429, "请求受限，稍后自动重试")
        self.set_now(0)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-first")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        state = report.load_state()
        self.assertNotIn("deepseek", state)
        self.assertNotIn("deepseek", state.get("guardrails", {}))
        slot = state["verifyGuards"]["deepseek:%s" % report.cred_id("sk-ds-first")]
        self.assertEqual(slot["backoff"]["count"], 1)
        self.assertEqual(slot["backoff"]["until"], self.now + 900)

        # 全局 10 秒冷却内更换候选凭据不发请求（不提前创建候选等待）。
        self.restart_ctx()
        self.set_now(5)
        res = self.verify("deepseek", "sk-ds-other")
        self.assertTrue(res.get("throttled"))
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # 10 秒后：全局冷却已过，但 429 等待仍拦截，不发请求。
        self.set_now(11)
        res = self.verify("deepseek", "sk-ds-first")
        self.assertFalse(res["ok"])
        self.assertIn("受限", res["error"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # 重启（新 WorkerContext）后仍不能重发。
        self.restart_ctx()
        self.set_now(30)
        res = self.verify("deepseek", "sk-ds-first")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # 等待过期后同一候选可以再次验证；成功时只清自己的候选等待。
        self.http_fail.pop("deepseek")
        self.set_now(900)
        res = self.verify("deepseek", "sk-ds-first")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 2)
        state = report.load_state()
        self.assertNotIn("verifyGuards", state)
        self.assertEqual(state["deepseek"]["credId"], report.cred_id("sk-ds-first"))

        # 更换凭据失败：旧身份已有同身份 429 等待时，新候选仍独立尝试并落盘自己的等待，
        # 旧身份的缓存、等待与暂停完全不动。
        self.reset_state({"deepseek": {"enabled": True}})
        self.secrets["deepseek-api-key"] = "sk-ds-old"
        self.kc_fp[0] = ("test.keychain-db", 1, 120, 620)
        self.ctx.invalidate_keychain()
        self.http_fail = {}
        self.set_now(1000)
        self.refresh()
        self.http_fail["deepseek"] = report.HttpStatusError(429, "请求受限，稍后自动重试")
        self.set_now(1300)
        self.refresh()
        old_state = report.load_state()
        old_backoff = old_state["guardrails"]["deepseek"]["backoff"]
        self.assertEqual(old_backoff["count"], 1)
        before = self.snapshot_counts()
        self.set_now(1320)
        self.http_fail["deepseek"] = RuntimeError("网络不可达（offline）")
        res = self.verify("deepseek", "sk-ds-replacement")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["deepseek"]["backoff"], old_backoff)
        self.assertEqual(state.get("deepseek"), old_state.get("deepseek"))
        slot = state["verifyGuards"]["deepseek:%s" % report.cred_id("sk-ds-replacement")]
        self.assertEqual(slot["failure"]["count"], 1)
        self.assertNotIn("backoff", slot)
        # 候选自己的网络失败等待跨重启持久，10 秒后也不重发。
        self.restart_ctx()
        self.http_fail.pop("deepseek")
        self.set_now(1350)
        res = self.verify("deepseek", "sk-ds-replacement")
        self.assertFalse(res["ok"])
        self.assertTrue("离线" in res["error"] or "offline" in res["error"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        # 旧身份 429 等待仍保持；新候选换不同身份（已过全局冷却）仍受自己的失败等待约束。
        self.assertIn("backoff", report.load_state()["guardrails"]["deepseek"])

    def test_verify_first_config_403_recovers_on_explicit_reverify(self):
        # 首配 DeepSeek 403 后，同一候选在明确重验时应可恢复；10 秒冷却与旧身份隔离保留。
        self.reset_state({"deepseek": {"enabled": True}})
        self.secrets.pop("deepseek-api-key", None)
        self.http_fail["deepseek"] = report.HttpStatusError(403, "HTTP 403")
        self.set_now(0)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-first")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        state = report.load_state()
        self.assertNotIn("deepseek", state)
        slot = state["verifyGuards"]["deepseek:%s" % report.cred_id("sk-ds-first")]
        self.assertEqual(slot["circuit"]["status"], 403)
        self.assertEqual(state["manualTs"], self.now)

        # 全局 10 秒冷却内仍拦截，不发请求。
        self.restart_ctx()
        self.set_now(5)
        res = self.verify("deepseek", "sk-ds-first")
        self.assertTrue(res.get("throttled"))
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # 冷却过后，明确重验不再被候选自身的 403 熔断拦截，成功即恢复并清掉候选槽。
        self.http_fail.pop("deepseek")
        self.set_now(11)
        res = self.verify("deepseek", "sk-ds-first")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 2)
        state = report.load_state()
        self.assertNotIn("verifyGuards", state)
        self.assertEqual(state["deepseek"]["credId"], report.cred_id("sk-ds-first"))
        self.assertEqual(state["manualTs"], self.now)

    def test_verify_candidate_401_403_reverify_recovers_while_isolating_old_identity(self):
        self.set_now(0)
        self.refresh()
        old_state = report.load_state()
        old_cid = old_state["deepseek"]["credId"]
        self.http_fail["deepseek"] = report.HttpStatusError(403, "HTTP 403")
        self.set_now(300)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-forbidden")
        self.assertFalse(res["ok"])
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        state = report.load_state()
        self.assertEqual(state["deepseek"], old_state["deepseek"])
        self.assertNotIn("deepseek", state.get("guardrails", {}))
        slot = state["verifyGuards"]["deepseek:%s" % report.cred_id("sk-ds-forbidden")]
        self.assertEqual(slot["circuit"]["status"], 403)
        self.assertEqual(slot["circuit"]["credId"], report.cred_id("sk-ds-forbidden"))
        # 旧身份有效缓存与身份保护不变。
        cached = report.cached_payload(self.ctx, now=self.now)
        self.assertIn("88.60", json.dumps(cached, ensure_ascii=False))
        self.assertEqual(cached["credentials"]["deepseek"]["status"], "configured")
        self.assertEqual(old_cid, report.cred_id("sk-ds-test"))

        # 全局 10 秒冷却内同一候选不发请求。
        self.set_now(302)
        res = self.verify("deepseek", "sk-ds-forbidden")
        self.assertTrue(res.get("throttled"))
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # 冷却过后同一候选明确重验可恢复；旧身份缓存只在不成功的验证期间保持隔离。
        self.http_fail.pop("deepseek")
        self.set_now(311)
        res = self.verify("deepseek", "sk-ds-forbidden")
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 2)
        state = report.load_state()
        self.assertNotIn("verifyGuards", state)
        self.assertEqual(state["deepseek"]["credId"], report.cred_id("sk-ds-forbidden"))
        self.assertNotIn("circuit", state.get("guardrails", {}).get("deepseek", {}))

    def test_verify_success_reuses_result_and_refresh_only_fills_due(self):
        self.set_now(0)
        self.refresh()
        self.set_now(300)
        before = self.snapshot_counts()
        res = self.verify("deepseek", "sk-ds-new")
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["summary"].startswith("余额"))
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)

        # User saves the verified credential; the next automatic round reuses verified data.
        self.secrets["deepseek-api-key"] = "sk-ds-new"
        self.kc_fp[0] = ("test.keychain-db", 1, 200, 600)
        self.ctx.invalidate_keychain()
        after_verify = self.snapshot_counts()
        self.refresh()
        delta = self.count_delta(after_verify, self.snapshot_counts())
        self.assertEqual(delta["deepseek"], 0)
        self.assertEqual(delta["cursor_main"], 0)
        self.assertEqual(delta["claude_orgs"], 0)
        self.assertEqual(delta["cc_credits"], 1)
        self.assertEqual(delta["codex"], 1)
        self.assertEqual(delta["agy_usage"], 1)
        self.assertEqual(report.load_state()["deepseek"]["credId"], report.cred_id("sk-ds-new"))

    def test_settings_single_shot_verify_then_resident_refresh_total_one_call(self):
        # 设置真实路径：单次进程验证成功后写入 Keychain，常驻 worker 立即刷新复用结果，累计只查 1 次。
        self.reset_state({"deepseek": {"enabled": True}})
        self.secrets.pop("deepseek-api-key", None)
        self.kc_fp[0] = ("test.keychain-db", 1, 120, 620)
        self.ctx.invalidate_keychain()
        self.set_now(300)
        before = self.snapshot_counts()
        res = report.run_verify("deepseek", "sk-ds-first", ctx=None, permit=str(self.permit))
        self.assertTrue(res["ok"], res)
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        # 模拟设置页把已验证凭据写入 Keychain 后立即触发常驻 worker 自动刷新。
        self.secrets["deepseek-api-key"] = "sk-ds-first"
        self.kc_fp[0] = ("test.keychain-db", 1, 200, 600)
        self.ctx.invalidate_keychain()
        self.set_now(301)
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["deepseek"], before["deepseek"] + 1)
        self.assertIn("88.60", json.dumps(out, ensure_ascii=False))
        self.assertEqual(report.load_state()["deepseek"]["credId"], report.cred_id("sk-ds-first"))

    def test_recover_codex_then_manual_deepseek_within_cooldown_zero_calls(self):
        self.set_now(0)
        self.refresh()
        before = self.snapshot_counts()
        base = float(BASE_NOW + 2)
        calls = {"n": 0}

        def drifting():
            calls["n"] += 1
            return base if calls["n"] == 1 else base + 0.001

        self.now = base
        with patch.object(report.time, "time", drifting):
            self.refresh(recover=True)
        state = report.load_state()
        self.assertEqual(state.get("manualTs"), base)
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["codex"], 1)
        self.assertEqual(delta["deepseek"], 0)

        self.now = base + 2  # Codex recover was 2s ago; manual refresh must be rate limited.
        before = self.snapshot_counts()
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before)
        self.assertEqual(self.count_delta(before, self.snapshot_counts())["deepseek"], 0)

    def test_codex_recover_after_other_source_manual_respects_global_cooldown(self):
        self.reset_state({"deepseek": {"enabled": True}, "codex": {"enabled": False}})
        self.set_now(0)
        self.refresh()
        self.set_now(1)
        before = self.snapshot_counts()
        self.refresh(manual=True)
        self.assertEqual(self.count_delta(before, self.snapshot_counts())["deepseek"], 1)
        self.assertEqual(report.load_state().get("manualTs"), self.now)
        # Other source manual refresh 1s ago: Codex recheck must be blocked by global 10s cooldown.
        before = self.snapshot_counts()
        self.set_now(2)
        self.refresh(recover=True)
        self.assertEqual(self.snapshot_counts()["codex"], before["codex"])
        self.assertEqual(report.load_state().get("manualTs"), float(BASE_NOW + 1))

        # 10s after that manual attempt, Codex recheck is allowed once and consumes global cooldown.
        self.set_now(11)
        before = self.snapshot_counts()
        self.refresh(recover=True)
        self.assertEqual(self.snapshot_counts()["codex"], before["codex"] + 1)
        self.assertEqual(report.load_state().get("manualTs"), self.now)
        # DeepSeek manual refresh 1s after Codex recheck is blocked by global cooldown.
        before = self.snapshot_counts()
        self.set_now(12)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts(), before)

        # Same rule when another source was just verified explicitly.
        self.reset_state({"deepseek": {"enabled": True}, "codex": {"enabled": False}})
        self.set_now(100)
        res = self.verify("deepseek", "sk-ds-test")
        self.assertTrue(res["ok"], res)
        self.assertEqual(report.load_state().get("manualTs"), self.now)
        before = self.snapshot_counts()
        self.set_now(101)
        self.refresh(recover=True)
        self.assertEqual(self.snapshot_counts()["codex"], before["codex"])
        self.set_now(111)
        self.refresh(recover=True)
        self.assertEqual(self.snapshot_counts()["codex"], before["codex"] + 1)


class CursorEndpointTest(Phase1Base):
    def test_cursor_main_network_failure_keeps_old_main_and_grok_and_backs_off(self):
        self.set_now(0)
        self.refresh()
        old_state = report.load_state()["cursor"]
        old_cycle_end = old_state["cycleEnd"]
        self.assertEqual(old_state["grok"], {"pct": 56.0, "resetsAt": BASE_NOW + 86400})
        self.http_fail["cursor_main"] = RuntimeError("网络不可达（offline）")
        self.set_now(600)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("cursor", fetched)
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["cursor_main"], 1)
        self.assertEqual(delta["cursor_grok"], 1)
        text = json.dumps(out, ensure_ascii=False)
        for kept in ("12%", "34%", "56%"):
            self.assertIn(kept, text)
        self.assertFalse(out["alerts"], "stale/partial values must not trigger alerts")
        state = report.load_state()
        failure = state["guardrails"]["cursor"]["failure"]
        self.assertEqual(failure["count"], 1)
        self.assertEqual(failure["until"], self.now + 600)
        self.assertEqual(state["cursor"]["credId"], report.cred_id(self.secrets[report.CURSOR_TOKEN_SERVICE]))
        self.assertEqual(state["cursor"]["modelsPct"], 12.0)
        self.assertEqual(state["cursor"]["otherPct"], 34.0)
        self.assertEqual(state["cursor"]["cycleEnd"], old_cycle_end)
        self.assertEqual(state["cursor"]["grok"]["resetsAt"], self.now + 86400)

        cached = report.cached_payload(self.ctx, now=self.now + 10)
        ctext = json.dumps(cached, ensure_ascii=False)
        for kept in ("12%", "34%", "56%"):
            self.assertIn(kept, ctext)
        self.assertFalse(cached["alerts"])

        self.set_now(700)
        before = self.snapshot_counts()
        self.refresh(manual=True)
        after = self.snapshot_counts()
        self.assertEqual(after["cursor_main"], before["cursor_main"])
        self.assertEqual(after["cursor_grok"], before["cursor_grok"])

    def test_cursor_grok_network_failure_keeps_main_and_preserves_old_grok_value_time(self):
        self.set_now(0)
        self.refresh()
        old_grok = {"pct": 56.0, "resetsAt": BASE_NOW + 86400}
        self.assertEqual(report.load_state()["cursor"]["grok"], old_grok)
        self.http_fail["cursor_grok"] = RuntimeError("网络不可达（offline）")
        self.set_now(600)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("cursor", fetched)
        delta = self.count_delta(before, self.snapshot_counts())
        self.assertEqual(delta["cursor_main"], 1)
        self.assertEqual(delta["cursor_grok"], 1)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("12%", text)
        self.assertIn("34%", text)
        self.assertIn("56%", text)
        self.assertFalse(out["alerts"])
        state = report.load_state()
        self.assertEqual(state["cursor"]["grok"], old_grok)
        failure = state["guardrails"]["cursor"]["failure"]
        self.assertEqual(failure["count"], 1)
        self.assertEqual(failure["until"], self.now + 600)

        cached = report.cached_payload(self.ctx, now=self.now + 10)
        ctext = json.dumps(cached, ensure_ascii=False)
        self.assertIn("12%", ctext)
        self.assertIn("56%", ctext)
        self.assertFalse(cached["alerts"])

        self.set_now(700)
        before = self.snapshot_counts()
        self.refresh(manual=True)
        after = self.snapshot_counts()
        self.assertEqual(after["cursor_main"], before["cursor_main"])
        self.assertEqual(after["cursor_grok"], before["cursor_grok"])
        self.restart_ctx()
        self.set_now(1100)
        self.refresh(manual=True)
        after = self.snapshot_counts()
        self.assertEqual(after["cursor_main"], before["cursor_main"])
        self.assertEqual(after["cursor_grok"], before["cursor_grok"])

        expired = report.cached_payload(self.ctx, now=BASE_NOW + 86401)
        self.assertNotIn("56%", json.dumps(expired, ensure_ascii=False))
        self.assertIn("12%", json.dumps(expired, ensure_ascii=False))
        self.set_now(90000)
        out = self.refresh()
        state = report.load_state()
        self.assertIsNone(state["cursor"].get("grok"))
        self.assertNotIn("56%", json.dumps(out, ensure_ascii=False))

        self.reset_state({"cursor": {"enabled": True}})
        self.http_fail = {}
        self.grok_entitlement = None
        self.set_now(100000)
        self.refresh()
        self.secrets[report.CURSOR_TOKEN_SERVICE] = _cursor_token("b")
        self.kc_fp[0] = ("test.keychain-db", 1, 150, 650)
        self.ctx.invalidate_keychain()
        self.http_fail["cursor_grok"] = RuntimeError("网络不可达（offline）")
        self.set_now(100600)
        out = self.refresh()
        state = report.load_state()
        self.assertEqual(state["cursor"]["credId"], report.cred_id(_cursor_token("b")))
        self.assertIsNone(state["cursor"].get("grok"))
        self.assertNotIn("56%", json.dumps(out, ensure_ascii=False))
        self.assertIn("12%", json.dumps(out, ensure_ascii=False))

    def test_cursor_single_endpoint_429_and_no_entitlement(self):
        self.reset_state({"cursor": {"enabled": True}})
        self.set_now(0)
        self.refresh()
        old_grok = {"pct": 56.0, "resetsAt": BASE_NOW + 86400}
        # Grok 429 while main pool succeeds: keep main and old same-identity Grok value/time, back off.
        self.http_fail["cursor_grok"] = report.HttpStatusError(429, "请求受限，稍后自动重试", retry_after="1200")
        self.set_now(600)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("cursor", fetched)
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        state = report.load_state()
        backoff = state["guardrails"]["cursor"]["backoff"]
        self.assertEqual(backoff["count"], 1)
        self.assertEqual(backoff["until"], self.now + 1200)
        self.assertNotIn("failure", state["guardrails"]["cursor"])
        text = json.dumps(out, ensure_ascii=False)
        for kept in ("12%", "34%", "56%"):
            self.assertIn(kept, text)
        self.assertEqual(state["cursor"]["grok"], old_grok)
        self.assertFalse(out["alerts"])
        cached = report.cached_payload(self.ctx, now=self.now + 10)
        self.assertIn("56%", json.dumps(cached, ensure_ascii=False))
        self.assertFalse(cached["alerts"])

        before = self.snapshot_counts()
        self.set_now(700)
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"])
        self.restart_ctx()
        self.set_now(1700)  # 1100s after failure, still inside 1200s backoff
        self.refresh(manual=True)
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"])
        self.assertEqual(self.snapshot_counts()["cursor_grok"], before["cursor_grok"])

        # Main pool 429 while Grok succeeds: keep old main value/time and fresh Grok, back off.
        self.reset_state({"cursor": {"enabled": True}})
        self.http_fail = {}
        self.grok_entitlement = None
        self.set_now(4000)
        self.refresh()
        old_main_cycle = report.load_state()["cursor"]["cycleEnd"]
        self.http_fail = {"cursor_main": report.HttpStatusError(429, "请求受限，稍后自动重试", retry_after="1800")}
        self.set_now(4600)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("cursor", fetched)
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        self.assertEqual(self.snapshot_counts()["cursor_grok"], before["cursor_grok"] + 1)
        state = report.load_state()
        backoff = state["guardrails"]["cursor"]["backoff"]
        self.assertEqual(backoff["count"], 1)
        self.assertEqual(backoff["until"], self.now + 1800)
        self.assertEqual(state["cursor"]["modelsPct"], 12.0)
        self.assertEqual(state["cursor"]["otherPct"], 34.0)
        self.assertEqual(state["cursor"]["cycleEnd"], old_main_cycle)
        self.assertEqual(state["cursor"]["grok"]["resetsAt"], self.now + 86400)
        text = json.dumps(out, ensure_ascii=False)
        for kept in ("12%", "34%", "56%"):
            self.assertIn(kept, text)
        self.assertFalse(out["alerts"])

        # Grok no entitlement is not a failure and clears the old Grok value.
        self.reset_state({"cursor": {"enabled": True}})
        self.http_fail = {}
        self.grok_entitlement = None
        self.set_now(8000)
        self.refresh()
        self.grok_entitlement = "none"
        self.set_now(8600)
        out = self.refresh()
        state = report.load_state()
        self.assertIsNone(state["cursor"].get("grok"))
        self.assertNotIn("backoff", state.get("guardrails", {}).get("cursor", {}))
        self.assertNotIn("failure", state.get("guardrails", {}).get("cursor", {}))
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("12%", text)
        self.assertNotIn("56%", text)
        self.assertNotIn("Cursor / Grok Bot", [c["label"] for c in out["columns"]])
        cached = report.cached_payload(self.ctx, now=self.now + 1)
        self.assertNotIn("56%", json.dumps(cached, ensure_ascii=False))

    def test_commandcode_partial_endpoint_failures_retain_valid_values_and_time(self):
        cc_cfg = {"cursor": {"enabled": False}, "codex": {"enabled": False},
                  "claude": {"enabled": False}, "deepseek": {"enabled": False},
                  "agy": {"enabled": False},
                  "commandcode": {"enabled": True, "menu": True, "detail": True}}
        self.reset_state(cc_cfg)
        self.set_now(0)
        self.refresh()
        old_state = report.load_state()["commandcode"]
        old_monthly = old_state["monthly"]
        self.assertEqual(old_monthly["kind"], "percent")
        self.assertEqual(old_monthly["resetsAt"], BASE_NOW + 86400)

        # Subscriptions endpoint network failure while credits succeeds: keep old monthly percent+time,
        # update windows, enter failure wait and never sample/alert.
        self.http_fail["cc_subs"] = RuntimeError("网络不可达（offline）")
        self.set_now(600)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("commandcode", fetched)
        self.assertEqual(self.snapshot_counts()["cc_credits"], before["cc_credits"] + 1)
        self.assertEqual(self.snapshot_counts()["cc_subs"], before["cc_subs"] + 1)
        state = report.load_state()
        self.assertEqual(state["commandcode"]["monthly"], old_monthly)
        self.assertEqual(state["commandcode"]["fiveHour"]["resetsAt"], self.now + 3600)
        failure = state["guardrails"]["commandcode"]["failure"]
        self.assertEqual(failure["count"], 1)
        self.assertEqual(failure["until"], self.now + 300)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("月度额度", text)
        self.assertIn("10%", text)
        self.assertFalse(out["alerts"])
        cached = report.cached_payload(self.ctx, now=self.now + 10)
        self.assertIn("月度额度", json.dumps(cached, ensure_ascii=False))
        self.assertFalse(cached["alerts"])
        self.set_now(700)
        before = self.snapshot_counts()
        self.refresh(manual=True)
        after = self.snapshot_counts()
        self.assertEqual(after["cc_credits"], before["cc_credits"])
        self.assertEqual(after["cc_subs"], before["cc_subs"])

        # Credits endpoint 429 while subscriptions succeeds: keep old windows/monthly and back off.
        self.reset_state(cc_cfg)
        self.http_fail = {}
        self.set_now(2000)
        self.refresh()
        old_state = report.load_state()["commandcode"]
        self.http_fail = {"cc_credits": report.HttpStatusError(429, "请求受限，稍后自动重试", retry_after="1500")}
        self.set_now(2300)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("commandcode", fetched)
        state = report.load_state()
        self.assertEqual(state["commandcode"]["fiveHour"], old_state["fiveHour"])
        self.assertEqual(state["commandcode"]["weekly"], old_state["weekly"])
        self.assertEqual(state["commandcode"]["monthly"], old_state["monthly"])
        backoff = state["guardrails"]["commandcode"]["backoff"]
        self.assertEqual(backoff["count"], 1)
        self.assertEqual(backoff["until"], self.now + 1500)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("月度额度", text)
        self.assertFalse(out["alerts"])
        self.set_now(2400)
        before = self.snapshot_counts()
        self.refresh(manual=True)
        after = self.snapshot_counts()
        self.assertEqual(after["cc_credits"], before["cc_credits"])
        self.assertEqual(after["cc_subs"], before["cc_subs"])

        # Subscriptions endpoint 429 while credits succeeds: same retention and backoff.
        self.reset_state(cc_cfg)
        self.http_fail = {}
        self.set_now(5000)
        self.refresh()
        old_state = report.load_state()["commandcode"]
        self.http_fail = {"cc_subs": report.HttpStatusError(429, "请求受限，稍后自动重试", retry_after="1800")}
        self.set_now(5600)
        before = self.snapshot_counts()
        with patch.object(report, "record_histories", wraps=report.record_histories) as hist:
            out = self.refresh()
            fetched = hist.call_args[0][1] if hist.called else {}
            self.assertNotIn("commandcode", fetched)
        state = report.load_state()
        self.assertEqual(state["commandcode"]["monthly"], old_state["monthly"])
        self.assertEqual(state["guardrails"]["commandcode"]["backoff"]["until"], self.now + 1800)
        self.assertIn("月度额度", json.dumps(out, ensure_ascii=False))
        self.assertFalse(out["alerts"])


class WindowIdentityVisibilityTest(Phase1Base):
    def test_cached_payload_hides_expired_or_unknown_windows_independently_offline(self):
        self.set_now(0)
        self.refresh()
        state = report.load_state()
        now = self.now
        state["cursor"]["modelsPct"] = 61.5
        state["cursor"]["otherPct"] = 62.5
        state["cursor"]["totalPct"] = 63.5
        state["cursor"]["cycleEnd"] = int((now + 100) * 1000)
        state["cursor"]["grok"] = {"pct": 66.5, "resetsAt": now + 500}
        state["claude"] = {"ts": now, "error": None, "credId": report.cred_id("sk-ant-sid-test"),
                           "session": {"pct": 71.5, "resetsAt": now + 100},
                           "week": {"pct": 72.5, "resetsAt": now + 500},
                           "models": [], "extra": None}
        state["commandcode"]["fiveHour"] = {"pct": 73.5, "used": 73, "resetsAt": now + 100}
        state["commandcode"]["weekly"] = {"pct": 74.5, "used": 74, "resetsAt": now + 500}
        state["commandcode"]["monthly"] = None
        state["codex"] = {"source": "app-server-v1", "ts": now, "primaryPct": 75.5,
                          "primaryResetsAt": now + 100, "secondaryPct": 76.5, "secondaryResetsAt": now + 500}
        state["agy"]["buckets"] = [
            {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 77.5, "resetsAt": now + 100},
            {"id": "gemini-weekly", "label": "Gemini 7d", "usedPct": 78.5, "resetsAt": now + 500},
        ]
        report.save_state(state)
        # Simulate this worker process having observed current agy/codex snapshots.
        self.ctx.codex_ts = now
        self.ctx.agy_ts = now
        before = self.snapshot_counts()

        mid = report.cached_payload(self.ctx, now=now + 150)
        text = json.dumps(mid, ensure_ascii=False)
        for expired in ("61.5%", "62.5%", "63.5%", "71.5%", "73.5%", "75.5%", "77.5%"):
            self.assertNotIn(expired, text, expired)
        for live in ("66.5%", "74.5%", "76.5%", "78.5%", "88.60"):
            self.assertIn(live, text, live)
        self.assertEqual(self.snapshot_counts(), before)

        late = report.cached_payload(self.ctx, now=now + 501)
        ltext = json.dumps(late, ensure_ascii=False)
        for expired in ("66.5%", "74.5%", "76.5%", "78.5%"):
            self.assertNotIn(expired, ltext, expired)
        self.assertIn("88.60", ltext)
        self.assertEqual(self.snapshot_counts(), before)

        # Unknown identity (new worker process without same-process observation) hides agy/codex.
        self.restart_ctx()
        unknown = report.cached_payload(self.ctx, now=now + 150)
        utext = json.dumps(unknown, ensure_ascii=False)
        self.assertNotIn("76.5%", utext)
        self.assertNotIn("78.5%", utext)
        for live in ("66.5%", "74.5%", "88.60"):
            self.assertIn(live, utext)
        self.assertEqual(self.snapshot_counts(), before)

    def test_codex_restart_hides_old_snapshot_then_recovers_when_due(self):
        self.raw_cfg = {"codex": {"enabled": True}}
        self.reset_state()
        self.set_now(0)
        self.refresh()
        self.assertEqual(self.codex_calls, 1)
        state = report.load_state()
        state["lastErrors"] = {"codex": "暂时离线"}
        state["guardrails"] = {"codex": {"failure": {"count": 1, "until": self.now + 300,
                                                      "error": "暂时离线", "ts": self.now}}}
        report.save_state(state)

        self.restart_ctx()
        before = self.snapshot_counts()
        self.now = BASE_NOW + 100
        payload = report.cached_payload(self.ctx, now=self.now)
        self.assertNotIn("10%", json.dumps(payload, ensure_ascii=False))
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["codex"], before["codex"])
        self.assertNotIn("10%", json.dumps(out, ensure_ascii=False))

        self.set_now(300)
        out = self.refresh()
        self.assertEqual(self.snapshot_counts()["codex"], before["codex"] + 1)
        self.assertEqual(out["codexStatus"], "正常")
        self.assertIn("10%", json.dumps(out, ensure_ascii=False))
        cached = report.cached_payload(self.ctx, now=self.now + 1)
        self.assertIn("10%", json.dumps(cached, ensure_ascii=False))


class AgyHelpAndCleanupTest(Phase1Base):
    def test_help_usage_only_does_not_misjudge_legacy_or_support(self):
        for mode in ("usage_only", "usage_generic_json"):
            self.agy_mode = mode
            report._AGY_CAPABILITY_MEMO.clear()
            (self.root / "agy-capability.json").unlink(missing_ok=True)
            self.assertEqual(report._probe_agy_usage(str(self.fake_agy)), report.AGY_CAP_UNKNOWN, mode)
            report._AGY_CAPABILITY_MEMO.clear()
            (self.root / "agy-capability.json").unlink(missing_ok=True)
            self.reset_state()
            self.agy_calls.update({"help": 0, "usage": 0, "legacy": 0, "raw": []})
            self.set_now(0)
            out = self.refresh()
            self.assertEqual(self.agy_calls["legacy"], 0, mode)
            self.assertEqual(self.agy_calls["usage"], 1, mode)
            self.assertIn("Antigravity", [c["label"] for c in out["columns"]])

    def test_codex_launch_rechecks_permit_before_spawn(self):
        marker = self.root / "codex-launched"
        script = self.root / "fake-codex-launch"
        script.write_text("#!/bin/sh\ntouch '%s'\nexit 0\n" % marker)
        script.chmod(0o700)
        with self.assertRaises(InterruptedError):
            ORIG_CODEX_RUN(str(script), lambda: False)
        self.assertFalse(marker.exists(), "codex spawned after permit revocation")

    def test_permit_revoked_before_spawn_blocks_process_launch(self):
        marker = self.root / "launched"
        script = self.root / "touch-script"
        script.write_text("#!/bin/sh\ntouch '%s'\necho '{}'\n" % marker)
        script.chmod(0o700)
        prev = report._runtime_allowed
        report._runtime_allowed = lambda: False
        try:
            with self.assertRaises(report.RefreshCancelled):
                ORIG_RUN_CAPTURE([str(script)], 2, cwd=str(self.root), env={"HOME": str(self.root)})
            with patch.object(report, "_run_process_capture", ORIG_RUN_CAPTURE):
                with self.assertRaises(report.RefreshCancelled):
                    report._probe_agy_usage(str(script))
        finally:
            report._runtime_allowed = prev
        self.assertFalse(marker.exists(), "child was spawned after permit revocation")

    def test_process_group_cleaned_when_parent_exits_or_child_ignores_sigterm(self):
        for label, tail in (
            ("parent-exits-first", "exit 0\n"),
            ("parent-waits", "wait\n"),
        ):
            pidfile = self.root / ("%s.pid" % label)
            script = self.root / ("%s.sh" % label)
            script_body = (
                "#!/bin/sh\n"
                "/bin/sh -c 'echo $$ > \"$1\"; trap \"\" TERM; while :; do /bin/sleep 1; done' _ \"$1\" &\n"
                "while [ ! -s \"$1\" ]; do /bin/sleep 0.01; done\n"
            ) + tail
            script.write_text(script_body.replace("$1", str(pidfile)))
            script.chmod(0o700)
            with self.assertRaises(TimeoutError, msg=label):
                ORIG_RUN_CAPTURE([str(script), str(pidfile)], 1.2,
                                 cwd=os.path.realpath(str(self.root)), env={"HOME": str(self.root)})
            self.assertTrue(pidfile.exists(), label)
            pid = int(pidfile.read_text().strip())
            alive = True
            for _ in range(100):
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.02)
            self.assertFalse(alive, "%s child pid %d survived cleanup" % (label, pid))

    def test_sigterm_cancellation_cleans_captured_child_group(self):
        pidfile = self.root / "sigterm-child.pid"
        script = self.root / "sigterm-hang.sh"
        script.write_text(
            "#!/bin/sh\n"
            "/bin/sh -c 'echo $$ > \"$1\"; trap \"\" TERM; while :; do /bin/sleep 1; done' _ \"$1\" &\n"
            "wait\n".replace("$1", str(pidfile)))
        script.chmod(0o700)
        helper = self.root / "sigterm_runner.py"
        helper.write_text(
            "import sys\n"
            "sys.path.insert(0, %r)\n"
            "import report\n"
            "report._install_stop_signals()\n"
            "try:\n"
            "    report._run_process_capture([%r, %r], 30, cwd=%r)\n"
            "except BaseException:\n"
            "    pass\n" % (
                os.path.join(ROOT, "lib"), str(script), str(pidfile),
                os.path.realpath(str(self.root))))
        proc = subprocess.Popen([sys.executable, str(helper)], start_new_session=True,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.time() + 3
            while not pidfile.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(pidfile.exists(), "captured child did not start")
            child_pid = int(pidfile.read_text().strip())
            os.kill(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3)
            alive = True
            for _ in range(100):
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    alive = False
                    break
                time.sleep(0.02)
            self.assertFalse(alive, "child pid %d survived SIGTERM cancellation" % child_pid)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)


class AgyWorkerProtocolTest(unittest.TestCase):
    """真实 Python worker NDJSON 协议与单次 CLI 的离线端到端验证。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.root = root
        libdir = root / "lib"
        libdir.mkdir()
        shutil.copyfile(os.path.join(ROOT, "lib", "report.py"), libdir / "report.py")
        shutil.copyfile(os.path.join(ROOT, "lib", "notify.py"), libdir / "notify.py")
        bindir = root / "bin"
        bindir.mkdir()
        self.count_file = root / "agy-usage.count"
        self.forbidden_file = root / "agy-forbidden"
        self.unknown_file = root / "agy-unknown"
        self.warning_file = root / "agy-warning"
        self.payload_file = root / "agy-payload.json"
        payload = json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": 0.75, "reset_time": _iso(time.time() + 3600)},
                {"id": "gemini-weekly", "remaining_fraction": 0.55, "reset_time": _iso(time.time() + 86400)},
            ]}]}},
        })
        fake = bindir / "agy"
        fake.write_text(
            "#!/bin/sh\n"
            "case \"$1 $2\" in\n"
            "  'usage --help') printf 'Usage:\\n  agy usage --json\\n'; exit 0;;\n"
            "  'usage --json')\n"
            "    printf x >> '%s'\n"
            "    if [ -f '%s' ]; then printf 'optional plugin: login required\\n' >&2; fi\n"
            "    if [ -f '%s' ]; then echo 'HTTP 403 Forbidden' >&2; exit 1; fi\n"
            "    if [ -f '%s' ]; then printf '%%s\\n' '{\"status\":\"SUCCESS\",\"usage\":{\"guessed\":true}}'; exit 0; fi\n"
            "    if [ -f '%s' ]; then cat '%s'; exit 0; fi\n"
            "    printf '%%s\\n' '%s'\n"
            "    exit 0;;\n"
            "esac\n"
            "exit 2\n" % (self.count_file, self.warning_file, self.forbidden_file, self.unknown_file,
                           self.payload_file, self.payload_file, payload)
        )
        fake.chmod(0o700)
        config = {
            "cursor": {"enabled": False}, "deepseek": {"enabled": False},
            "codex": {"enabled": False}, "claude": {"enabled": False},
            "agy": {"enabled": True}, "commandcode": {"enabled": False},
        }
        (root / "config.json").write_text(json.dumps(config))
        self.permit = root / "permit"
        self.permit.touch()
        self.report_py = str(libdir / "report.py")
        self.env = dict(os.environ)
        self.env["HOME"] = str(root)
        self.env["PATH"] = str(bindir) + ":/usr/bin:/bin"

    def _start_worker(self):
        proc = subprocess.Popen(
            [sys.executable, self.report_py, "--worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=self.env,
        )

        def stop():
            if proc.poll() is None:
                try:
                    proc.stdin.close()
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                try:
                    stream.close()
                except Exception:
                    pass
        self.addCleanup(stop)
        return proc

    def _stop_worker(self, proc):
        if proc.poll() is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)

    def _request(self, proc, obj):
        proc.stdin.write((json.dumps(obj) + "\n").encode("utf-8"))
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], 10)
        if not ready:
            self.fail("worker response timed out")
        line = proc.stdout.readline()
        if not line:
            stderr = proc.stderr.read1(4096).decode("utf-8", "replace") if proc.poll() is not None else ""
            self.fail("worker EOF: %s" % stderr)
        return json.loads(line.decode("utf-8"))

    def _usage_count(self):
        return self.count_file.read_text().count("x") if self.count_file.exists() else 0

    def _state(self):
        return json.loads((self.root / "cache" / "state.json").read_text(encoding="utf-8"))

    def _rewind_state(self, seconds):
        path = self.root / "cache" / "state.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        agy = state.get("agy")
        if isinstance(agy, dict):
            for key in ("ts", "verifiedAt"):
                if isinstance(agy.get(key), (int, float)):
                    agy[key] -= seconds
        if isinstance(state.get("agyLastSuccessAt"), (int, float)):
            state["agyLastSuccessAt"] -= seconds
        if isinstance(state.get("manualTs"), (int, float)):
            state["manualTs"] -= seconds
        guards = state.get("guardrails")
        if isinstance(guards, dict):
            for entry in guards.values():
                if isinstance(entry, dict) and isinstance(entry.get("manualTs"), (int, float)):
                    entry["manualTs"] -= seconds
        path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    def _refresh_command(self):
        return {"cmd": "refresh", "manual": False, "codexPermit": str(self.permit), "recoverCodex": False}

    def test_single_shot_verify_then_new_process_hides_and_queries_once_at_expiry(self):
        before = self._usage_count()
        single = subprocess.run(
            [sys.executable, self.report_py, "--verify-agy", "--permit", str(self.permit)],
            input="", capture_output=True, text=True, env=self.env, timeout=20,
        )
        self.assertEqual(single.returncode, 0, single.stderr)
        self.assertTrue(json.loads(single.stdout)["ok"], single.stdout)
        self.assertEqual(self._usage_count(), before + 1)
        state = self._state()
        self.assertEqual(state["agy"]["ts"], state["agyLastSuccessAt"])
        self.assertNotIn("verifiedAt", state["agy"])

        # 连续新进程 cached→refresh×2→cached：TTL 内保留最近成功调度时间，不提前查询也不显示 A。
        proc = self._start_worker()
        before_seq = self._usage_count()
        cached = self._request(proc, {"cmd": "cached"})
        self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))
        for _ in range(2):
            out = self._request(proc, self._refresh_command())
            self.assertEqual(self._usage_count(), before_seq)
            self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))
        cached = self._request(proc, {"cmd": "cached"})
        self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))
        self._stop_worker(proc)

        proc = self._start_worker()
        cached = self._request(proc, {"cmd": "cached"})
        self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before_seq)
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))
        self.assertNotIn("25%", json.dumps(self._request(proc, {"cmd": "cached"}), ensure_ascii=False))
        self._stop_worker(proc)

        # 未到期（约 298 秒偏移）仍不查询、不显示；越过 TTL 只自动查一次并确认本进程显示。
        self._rewind_state(298)
        proc = self._start_worker()
        before_mid = self._usage_count()
        cached = self._request(proc, {"cmd": "cached"})
        self.assertNotIn("25%", json.dumps(cached, ensure_ascii=False))
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before_mid)
        self.assertNotIn("25%", json.dumps(out, ensure_ascii=False))

        self._rewind_state(2)
        before_expire = self._usage_count()
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before_expire + 1)
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        cached = self._request(proc, {"cmd": "cached"})
        self.assertIn("25%", json.dumps(cached, ensure_ascii=False))
        # 同刻再次刷新不重发。
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before_expire + 1)
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        self._stop_worker(proc)

    def test_new_worker_identity_switch_b_403_unknown_hides_old_value(self):
        def reset_case():
            for path in (self.count_file, self.forbidden_file, self.unknown_file,
                         self.payload_file, self.root / "cache" / "state.json"):
                path.unlink(missing_ok=True)

        for mode in ("switch_b", "forbidden", "unknown"):
            with self.subTest(mode=mode):
                reset_case()
                before = self._usage_count()
                single = subprocess.run(
                    [sys.executable, self.report_py, "--verify-agy", "--permit", str(self.permit)],
                    input="", capture_output=True, text=True, env=self.env, timeout=20,
                )
                self.assertEqual(single.returncode, 0, single.stderr)
                self.assertTrue(json.loads(single.stdout)["ok"], single.stdout)
                self.assertEqual(self._usage_count(), before + 1)
                proc = self._start_worker()
                self.assertNotIn("25%", json.dumps(self._request(proc, {"cmd": "cached"}),
                                                  ensure_ascii=False))
                self._rewind_state(301)
                if mode == "switch_b":
                    self.payload_file.write_text(json.dumps({
                        "status": "SUCCESS",
                        "command": {"data": {"groups": [{"buckets": [
                            {"id": "gemini-5h", "remaining_fraction": 0.65,
                             "reset_time": _iso(time.time() + 3600)},
                            {"id": "gemini-weekly", "remaining_fraction": 0.45,
                             "reset_time": _iso(time.time() + 86400)},
                        ]}]}},
                    }))
                elif mode == "forbidden":
                    self.forbidden_file.write_text("1")
                else:
                    self.unknown_file.write_text("1")
                before_expire = self._usage_count()
                out = self._request(proc, self._refresh_command())
                self.assertEqual(self._usage_count(), before_expire + 1, mode)
                text = json.dumps(out, ensure_ascii=False)
                self.assertNotIn("25%", text, mode)
                self.assertNotIn("45%", text, mode)
                if mode == "switch_b":
                    self.assertIn("35%", text)
                    self.assertIn("55%", text)
                    self.assertIn("35%", json.dumps(self._request(proc, {"cmd": "cached"}), ensure_ascii=False))
                elif mode == "forbidden":
                    self.assertIn("未登录", text)
                    cached = json.dumps(self._request(proc, {"cmd": "cached"}), ensure_ascii=False)
                    self.assertNotIn("25%", cached)
                    self.assertIn("未登录", cached)
                else:
                    self.assertIn("Antigravity", text)
                    cached = json.dumps(self._request(proc, {"cmd": "cached"}), ensure_ascii=False)
                    self.assertNotIn("25%", cached)
                self._stop_worker(proc)
                if self.count_file.exists():
                    self.count_file.unlink()

    def test_worker_ignores_unrelated_stderr_warning_and_keeps_valid_result(self):
        self.warning_file.write_text("1")
        proc = self._start_worker()
        before = self._usage_count()
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before + 1)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("25%", text)
        self.assertIn("45%", text)
        self.assertNotIn("未登录", text)
        state = self._state()
        self.assertNotIn("paused", state.get("guardrails", {}).get("agy", {}))
        cached = self._request(proc, {"cmd": "cached"})
        self.assertIn("25%", json.dumps(cached, ensure_ascii=False))
        self.assertEqual(self._usage_count(), before + 1)
        self._stop_worker(proc)

    def test_resident_worker_verify_refresh_403_recovery_display(self):
        proc = self._start_worker()
        before = self._usage_count()
        res = self._request(proc, {"cmd": "verify", "kind": "agy", "secret": "", "permit": str(self.permit)})
        self.assertTrue(res["ok"], res)
        self.assertEqual(self._usage_count(), before + 1)
        cached = self._request(proc, {"cmd": "cached"})
        ctext = json.dumps(cached, ensure_ascii=False)
        self.assertIn("25%", ctext)
        self.assertIn("45%", ctext)
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before + 1)
        self.assertIn("25%", json.dumps(out, ensure_ascii=False))
        # 到期刷新遇 403：清空旧值并显示未登录。
        self._rewind_state(301)
        self.forbidden_file.write_text("1")
        before = self._usage_count()
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before + 1)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("未登录", text)
        self.assertNotIn("25%", text)
        self.assertNotIn("45%", text)
        # 恢复后重新验证成功：状态与值恢复显示，随后自动刷新复用结果（+0）。
        self.forbidden_file.unlink()
        before = self._usage_count()
        res = self._request(proc, {"cmd": "verify", "kind": "agy", "secret": "", "permit": str(self.permit)})
        self.assertTrue(res["ok"], res)
        self.assertEqual(self._usage_count(), before + 1)
        cached = self._request(proc, {"cmd": "cached"})
        ctext = json.dumps(cached, ensure_ascii=False)
        self.assertIn("25%", ctext)
        self.assertIn("45%", ctext)
        out = self._request(proc, self._refresh_command())
        self.assertEqual(self._usage_count(), before + 1)
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("25%", text)
        self.assertIn("45%", text)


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


class ResetRefreshTest(Phase1Base):
    def _only(self, key, **extra):
        cfg = {
            "cursor": {"enabled": False},
            "codex": {"enabled": False},
            "claude": {"enabled": False, "mode": "statusline"},
            "deepseek": {"enabled": False},
            "agy": {"enabled": False},
            "commandcode": {"enabled": False},
        }
        cfg[key] = dict({"enabled": True, "menu": True, "detail": True}, **extra)
        return cfg

    def test_agy_raw_buckets_reset_refill_and_cross_restart_identity(self):
        self.reset_state(self._only("agy"))
        past = BASE_NOW - 50
        self.agy_json = json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": 0.75, "reset_time": _iso(past)},
                {"id": "gemini-weekly", "remaining_fraction": 0.55, "reset_time": _iso(BASE_NOW + 86400)},
            ]}]}},
        })
        self.set_now(0)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        state = report.load_state()
        buckets = {b["id"]: b for b in state["agy"]["buckets"]}
        self.assertEqual(buckets["gemini-5h"]["resetsAt"], int(past))
        self.assertEqual(buckets["gemini-5h"]["usedPct"], 25.0)
        self.assertEqual({c["label"]: c["value"] for c in out["columns"]}["Antigravity"],
                         "--\u200a/\u200a45%")
        text = json.dumps(out, ensure_ascii=False)
        self.assertIn("已重置，稍后自动更新", text)
        self.assertNotIn("25.0%", text)
        # 60s 后仍在 TTL 内，但跨重置点定向补刷一次，并写入目标 resetsAt
        self.set_now(60)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["resetRefreshedAt"], int(past))
        # 同一重置点高水位拦截，不再重复请求
        self.set_now(120)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        self.assertEqual(report.load_state()["guardrails"]["agy"]["resetRefreshedAt"], int(past))
        # 跨重启：磁盘仍保留原始桶，但新进程未亲自采样前不展示也不触发补刷
        self.restart_ctx()
        cached = report.cached_payload(self.ctx, now=self.now + 10)
        ctext = json.dumps(cached, ensure_ascii=False)
        self.assertNotIn("Antigravity", ctext)
        self.assertNotIn("45%", ctext)
        self.assertNotIn("已重置", ctext)
        self.assertIn("gemini-5h", [b["id"] for b in report.load_state()["agy"]["buckets"]])
        self.set_now(130)
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("Antigravity", json.dumps(out, ensure_ascii=False))

    def test_cursor_pre_reset_align_and_fresh_ttl_reset_refill(self):
        self.reset_state(self._only("cursor"))
        self.set_now(0)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        state = report.load_state()
        state["cursor"]["grok"]["resetsAt"] = BASE_NOW + 690
        report.save_state(state)
        # TTL 到期但 Grok 将在 90s 后重置且缓存仍活跃：连续 2 个 tick 顺延，重置后 30s 的首个 tick 抓取
        for offset in (600, 660):
            self.set_now(offset)
            before = self.snapshot_counts()
            self.refresh()
            self.assertEqual(self.snapshot_counts(), before, offset)
        self.set_now(720)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        self.assertEqual(self.snapshot_counts()["cursor_grok"], before["cursor_grok"] + 1)
        self.assertEqual(report.load_state()["guardrails"]["cursor"]["resetRefreshedAt"],
                         BASE_NOW + 690)
        # 重置点落在 TTL 内：fresh TTL 仍按 60s 下限定向补刷一次
        state = report.load_state()
        state["cursor"]["cycleEnd"] = int((BASE_NOW + 1000) * 1000)
        report.save_state(state)
        self.set_now(1030)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        self.assertEqual(report.load_state()["guardrails"]["cursor"]["resetRefreshedAt"],
                         BASE_NOW + 1000)

    def test_reset_refresh_intercepted_by_lock_circuit_backoff_and_revoke(self):
        self.reset_state(self._only("cursor"))
        self.set_now(0)
        self.refresh()
        base_state = json.loads(json.dumps(report.load_state()))

        def stage(guard=None):
            st = json.loads(json.dumps(base_state))
            st["cursor"]["cycleEnd"] = int((BASE_NOW + 100) * 1000)
            st.pop("lastErrors", None)
            if guard is None:
                st.pop("guardrails", None)
            else:
                st["guardrails"] = {"cursor": guard}
            report.save_state(st)

        # 锁屏/无许可：不请求，resetRefreshedAt 回滚
        stage()
        self.set_now(130)
        before = self.snapshot_counts()
        out = self.refresh(permit=False)
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("resetRefreshedAt",
                         report.load_state().get("guardrails", {}).get("cursor", {}))
        self.assertIn("已重置，稍后自动更新", json.dumps(out, ensure_ascii=False))

        # 401 熔断：不请求，不写 resetRefreshedAt
        cid = report.cred_id(self.secrets[report.CURSOR_TOKEN_SERVICE])
        stage({"circuit": {"status": 401, "credId": cid, "error": "Cursor token 已失效", "ts": self.now}})
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("resetRefreshedAt",
                         report.load_state().get("guardrails", {}).get("cursor", {}))

        # 429 退避：不请求，不写 resetRefreshedAt，且不显示自动更新提示
        stage({"backoff": {"count": 1, "until": self.now + 600, "error": "HTTP 429", "ts": self.now}})
        before = self.snapshot_counts()
        out = self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        self.assertNotIn("resetRefreshedAt",
                         report.load_state().get("guardrails", {}).get("cursor", {}))
        self.assertNotIn("稍后自动更新", json.dumps(out, ensure_ascii=False))

        # 采集途中撤权：回滚 resetRefreshedAt
        stage()
        self.set_now(131)
        self.revoke_on = "cursor"
        before = self.snapshot_counts()
        self.refresh()
        self.revoke_on = None
        self.permit.touch()
        self.assertEqual(self.snapshot_counts()["cursor_main"], before["cursor_main"] + 1)
        self.assertNotIn("resetRefreshedAt",
                         report.load_state().get("guardrails", {}).get("cursor", {}))

    def test_commandcode_reset_refill_under_fresh_ttl_honors_60s_floor(self):
        self.reset_state(self._only("commandcode"))
        self.set_now(0)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts()["cc_credits"], before["cc_credits"] + 1)
        state = report.load_state()
        state["commandcode"]["fiveHour"]["resetsAt"] = BASE_NOW + 100
        report.save_state(state)
        self.set_now(70)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        self.set_now(129)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts(), before)
        self.set_now(130)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.snapshot_counts()["cc_credits"], before["cc_credits"] + 1)
        self.assertEqual(self.snapshot_counts()["cc_subs"], before["cc_subs"] + 1)
        self.assertEqual(report.load_state()["guardrails"]["commandcode"]["resetRefreshedAt"],
                         BASE_NOW + 100)

    def test_agy_dual_expired_buckets_high_water_prevents_ping_pong_and_lag_loop(self):
        self.reset_state(self._only("agy"))
        past1 = BASE_NOW - 100
        past2 = BASE_NOW - 60
        self.agy_json = json.dumps({
            "status": "SUCCESS",
            "command": {"data": {"groups": [{"buckets": [
                {"id": "gemini-5h", "remaining_fraction": 0.75, "reset_time": _iso(past1)},
                {"id": "gemini-weekly", "remaining_fraction": 0.55, "reset_time": _iso(past2)},
            ]}]}},
        })
        self.set_now(0)
        out = self.refresh()
        state = report.load_state()
        self.assertEqual({b["id"]: b["resetsAt"] for b in state["agy"]["buckets"]},
                         {"gemini-5h": int(past1), "gemini-weekly": int(past2)})
        self.assertEqual({c["label"]: c["value"] for c in out["columns"]}["Antigravity"], "--")
        self.assertEqual(json.dumps(out, ensure_ascii=False).count("已重置，稍后自动更新"), 1)
        self.set_now(60)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["resetRefreshedAt"], int(past2))
        # 上游仍返回旧重置点：后续 tick 不重复补刷
        for offset in (120, 180, 240):
            self.set_now(offset)
            before = self.snapshot_counts()
            self.refresh()
            self.assertEqual(self.snapshot_counts(), before)
        # TTL 到期后只走正常 TTL 刷新，高水位保持不变
        self.set_now(360)
        before = self.snapshot_counts()
        self.refresh()
        self.assertEqual(self.agy_calls["usage"], before["agy_usage"] + 1)
        state = report.load_state()
        self.assertEqual(state["guardrails"]["agy"]["resetRefreshedAt"], int(past2))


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
