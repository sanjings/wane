#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Property tests & exhaustive FSM verification for lib/report.py.

Covers ALL historical report.py bug fixes (38-commit audit) plus counterexamples
CE2, CE4, CE5, CE6, CE7, CE9, CE10, plus Codex stdio & worker mode.
"""

import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import report
from pbt import Gen, check_exhaustive, forall


def run_all():
    # --- P3 (CE7): RFC 3339 / ISO-8601 parsing with 1-9 fractional digits & z/Z ---
    @forall(
        "iso_rfc3339_parsing",
        Gen.ints(0, 9),
        Gen.one_of(["Z", "z", "+00:00", "+08:00", "-05:00"]),
        trials=100,
    )
    def _(frac_digits, tz):
        frac = ("." + "123456789"[:frac_digits]) if frac_digits else ""
        text = "2026-12-26T09:00:00%s%s" % (frac, tz)
        ep = report.parse_time(text)
        assert ep > 1_700_000_000, "failed to parse %r -> %r" % (text, ep)
        assert report._parse_iso_epoch(text) is not None

    # --- P4 (c1d8d77 + CE9): normalize_config safety & invariants ---
    @forall(
        "normalize_config_total_and_safe",
        Gen.floats(-100, 1000, specials=True),
        Gen.one_of([None, "oops", True, False, -5, 0, 20, float("nan")]),
        Gen.one_of([None, "bad", True, -10, 50, 90, 150]),
        Gen.one_of([None, "bad", False, 10, 50, 80]),
        Gen.lists(Gen.one_of(["codex", "claude", "agy", "cursor", "deepseek", "commandcode", "unknown", 123]), 0, 10),
        trials=250,
    )
    def _(fetch_s, local_s, warn_v, danger_v, order_raw):
        cfg = report.normalize_config({
            "display": {"cacheSeconds": {"fetch": fetch_s, "local": local_s}, "sourceOrder": order_raw, "barWidth": local_s},
            "thresholds": {"warn": warn_v, "danger": danger_v},
            "deepseek": {"lowBalanceThreshold": local_s},
        })
        assert cfg["display"]["cacheSeconds"]["fetch"] >= report.FETCH_CACHE_MIN_SECONDS
        assert "local" not in cfg["display"]["cacheSeconds"]
        assert math.isfinite(cfg["thresholds"]["warn"]) and math.isfinite(cfg["thresholds"]["danger"])
        assert cfg["thresholds"]["warn"] <= cfg["thresholds"]["danger"]
        assert cfg["display"]["barWidth"] >= 0
        order = cfg["display"]["sourceOrder"]
        assert len(order) == len(report.SOURCE_ORDER_DEFAULT)
        assert set(order) == set(report.SOURCE_ORDER_DEFAULT)
        # Idempotence
        assert report.normalize_source_order(order) == order

    # --- P5 (CE4 + CE5 + CE10 + c1d8d77 + 2c76ac5 + e3e3623 + 62f99ea): Exhaustive resolve_guarded FSM ---
    fsm_states = _exhaustive_resolve_guarded_fsm()

    # --- P6 (c1d8d77 + 7edcce5): compute_backoff_seconds bounds & manual_throttled rollback safety ---
    @forall("backoff_bounds_and_monotonicity", Gen.ints(-5, 50), Gen.optional(Gen.ints(0, 10000)), trials=200)
    def _(count, retry_after):
        b1 = report.compute_backoff_seconds(count, str(retry_after) if retry_after is not None else None, now=1000)
        b2 = report.compute_backoff_seconds(max(1, count) + 1, str(retry_after) if retry_after is not None else None, now=1000)
        assert report.BACKOFF_BASE_SECONDS <= b1 <= report.BACKOFF_MAX_SECONDS
        assert b1 <= b2 <= report.BACKOFF_MAX_SECONDS
        if retry_after is not None:
            assert b1 >= min(float(retry_after), float(report.BACKOFF_MAX_SECONDS))

    @forall("manual_throttled_clock_rollback", Gen.floats(-1e9, 2e9, specials=True), Gen.floats(-1e9, 2e9, specials=True), trials=200)
    def _(last_ts, now_ts):
        res = report.manual_throttled({"manualTs": last_ts}, now_ts)
        if not (math.isfinite(last_ts) and math.isfinite(now_ts)):
            assert res is False
        elif now_ts < last_ts:
            assert res is False
        else:
            assert res == ((now_ts - last_ts) < report.MANUAL_THROTTLE_SECONDS)

    # --- P7 (CE2 + 39ebf2e + 35a39e5 + 64ce875): token normalization, disabled sources, auth expired ---
    _check_credentials_and_disabled_sources()

    # --- P8 (ee361b4 + 2a80735 + aa93fc7 + 9b6ac8d + e9c2f74 + 592931c): Command Code properties ---
    _check_commandcode_properties()

    # --- P9 (CE5 history + 22c77fa + 7092976 + 016a8bf + e49058d): History & Trend properties ---
    _check_history_and_trends()

    # --- P10: Menu payload, Agy parsing, Worker NDJSON protocol ---
    _check_menu_agy_and_worker()
    _check_reset_schedule_and_expired_hints()
    _check_commit2_recovery_rows()
    _check_commit3_notifications_payload()
    import test_codex
    test_codex.run()
    import test_refresh_phase1
    test_refresh_phase1.run()
    import test_refresh_preset
    test_refresh_preset.run()

    sys.stdout.write("report self-test ok (guardrails-fsm=%d states)\n" % fsm_states)
    return 0


def _exhaustive_resolve_guarded_fsm():
    """Exhaustively prove ALL invariants of resolve_guarded over discrete abstract domain."""
    now = 10_000.0
    def check_state(enabled, cached_kind, fresh, circuit_kind, backoff_kind, manual, skip_fetch, outcome):
        state = {}
        cid = "cid-A"
        cached = {
            "none": None,
            "same_cid": {"ts": now - 10, "credId": cid, "val": 42},
            "other_cid": {"ts": now - 10, "credId": "cid-OLD", "val": 99},
            "err_entry": {"ts": now - 10, "credId": cid, "error": "cached-err"},
        }[cached_kind]
        if circuit_kind == "same_cid":
            report._set_circuit(state, "cursor", 401, cid, "HTTP 401", now - 60)
        elif circuit_kind == "other_cid":
            report._set_circuit(state, "cursor", 401, "cid-OLD", "HTTP 401", now - 60)
        if backoff_kind == "active":
            report._set_backoff(state, "cursor", 1, now + 900, "HTTP 429", now - 10)
        elif backoff_kind == "expired":
            report._set_backoff(state, "cursor", 1, now - 10, "HTTP 429", now - 1000)
        elif backoff_kind == "rollback_far":
            report._set_backoff(state, "cursor", 1, now + report.BACKOFF_MAX_SECONDS + 5000, "HTTP 429", now + 5000)

        called = [0]
        def fetcher():
            called[0] += 1
            if outcome == "ok":
                return {"ts": now, "credId": cid, "val": 77}
            if outcome == "cred_401":
                raise report.CredentialError("token expired", status=401)
            if outcome == "http_403":
                raise report.HttpStatusError(403, "HTTP 403")
            if outcome == "http_429":
                raise report.HttpStatusError(429, "HTTP 429", retry_after="60")
            raise RuntimeError("timeout")

        data, err, stale, drop = report.resolve_guarded(
            "cursor", enabled, fetcher, cached, fresh, state,
            current_cid=cid, manual=manual, now=now, skip_fetch=skip_fetch,
            last_error={"error": "prev-err", "credId": cid} if cached_kind == "same_cid" and skip_fetch else None,
        )

        # Invariant 1: Disabled never calls fetcher and returns empty
        if not enabled:
            assert called[0] == 0 and data is None and err is None and not stale and not drop
            return
        # Invariant 2: skip_fetch NEVER calls fetcher and NEVER resurrects expired backoff (CE4)
        if skip_fetch:
            assert called[0] == 0
            if backoff_kind == "expired" and cached_kind == "none" and circuit_kind != "same_cid":
                assert err != "HTTP 429", "CE4: resurrected expired backoff"
            return
        # Invariant 3: Never return cached data belonging to a DIFFERENT credential
        if data is not None and cached_kind == "other_cid" and called[0] == 0:
            raise AssertionError("leaked cached data from other_cid")
        # Invariant 4: Active same-cid circuit blocks automatic fetches and NEVER shows stale old quota (CE10)
        if circuit_kind == "same_cid" and not manual:
            assert called[0] == 0 and data is None and err is not None and not stale
            return
        # Invariant 5: Active non-rolled-back backoff blocks automatic fetches
        if backoff_kind == "active" and not manual:
            assert called[0] == 0 and err == "HTTP 429"
            return
        # Invariant 6: HTTP 401/403 from fetcher sets circuit, drops cache, NEVER shows stale quota (CE10)
        if called[0] == 1 and outcome in ("cred_401", "http_403"):
            assert data is None and drop is True and not stale
            c = report._read_circuit(state, "cursor")
            assert c is not None and c["credId"] == cid
        # Invariant 7: Success clears both circuit and backoff
        if called[0] == 1 and outcome == "ok":
            assert data["val"] == 77 and err is None and not stale and not drop
            assert report._read_circuit(state, "cursor") is None
            assert report._read_backoff(state, "cursor") is None
        # Invariant 8: 429 sets bounded backoff
        if called[0] == 1 and outcome == "http_429":
            b = report._read_backoff(state, "cursor")
            assert b is not None and 0 < b["until"] - now <= report.BACKOFF_MAX_SECONDS

    return check_exhaustive(
        "resolve_guarded_fsm",
        [
            [False, True],                                       # enabled
            ["none", "same_cid", "other_cid", "err_entry"],      # cached
            [False, True],                                       # fresh
            ["none", "same_cid", "other_cid"],                   # circuit
            ["none", "active", "expired", "rollback_far"],       # backoff
            [False, True],                                       # manual
            [False, True],                                       # skip_fetch
            ["ok", "cred_401", "http_403", "http_429", "net"],   # fetcher outcome
        ],
        check_state,
    )


def _check_credentials_and_disabled_sources():
    # CE2: Quoted DeepSeek key normalizes identically in verify & read paths
    for raw in ['"sk-abc123"', "'sk-abc123'", "Bearer sk-abc123", "Authorization: Bearer sk-abc123"]:
        assert report.normalize_token(raw) == "sk-abc123"
    orig_kc = report.read_keychain_secret
    report.read_keychain_secret = lambda svc: '  "sk-abc123"  '
    try:
        assert report.read_deepseek_key("deepseek-api-key") == "sk-abc123"
    finally:
        report.read_keychain_secret = orig_kc

    # 旧 sessionKey 解析已下线

    # 35a39e5: 401/403 unified short reason -> 登录已过期 & credential status invalid
    for msg in ("HTTP 401", "HTTP 403", "Cursor token 已失效", "DeepSeek 密钥已失效", "Claude 密钥已失效", "Command Code 密钥无效或已失效（HTTP 403）"):
        assert report.short_reason(msg) == "登录已过期", "unexpected short_reason for %r" % msg
        entry = report.credential_status_entry("svc", has_cred=True, err=msg)
        assert entry["status"] == "invalid"
    assert report.short_reason("未配置 Cursor token") == "未配置 token"

    # 39ebf2e: Disabled sources never appear in credentials
    cfg = report.normalize_config({
        "cursor": {"enabled": False},
        "claude": {"enabled": False},
        "deepseek": {"enabled": True},
        "commandcode": {"enabled": False},
    })
    creds = report.build_credential_states(cfg, deepseek={"total": "50"}, cred_ids={"deepseek": "cid1"})
    assert list(creds.keys()) == ["deepseek"] and creds["deepseek"]["status"] == "configured"


def _check_commandcode_properties():
    now = 1_800_000_000.0
    @forall(
        "commandcode_window_idle_and_expired",
        Gen.floats(0.0, 200.0),
        Gen.floats(1.0, 100.0),
        Gen.ints(-3600, 3600),
        Gen.bools(),
        trials=200,
    )
    def _(used, cap, reset_delta, flag_exceeded):
        raw = {"used": used, "cap": cap, "resetAt": now + reset_delta, "exceeded": flag_exceeded}
        w = report._parse_commandcode_window(raw, now)
        if reset_delta <= 0 and used > 0:
            assert w is None
        else:
            assert w is not None and 0.0 <= w["pct"] <= 100.0
            active = report.commandcode_active_window(w, now)
            if reset_delta > 0:
                assert active is not None
            elif used == 0:
                assert active == {"pct": 0.0, "exceeded": False}

    # 9b6ac8d & e9c2f74: idle 0% for both 5h and weekly
    parsed = report.parse_commandcode(
        {"windowLimits": {"fiveHour": {"used": 0, "cap": 100, "resetAt": 0}, "weekly": {"used": 0, "cap": 500, "resetAt": 0}},
         "credits": {"monthlyCredits": 20, "purchasedCredits": 0, "freeCredits": 0}},
        {"data": [{"status": "active", "planId": "individual-pro", "currentPeriodEnd": now + 86400}]},
        now=now,
    )
    assert parsed["fiveHour"]["pct"] == 0.0 and parsed["weekly"]["pct"] == 0.0
    assert parsed["monthly"]["kind"] == "percent" and parsed["monthly"]["resetsAt"] == now + 86400

    # 592931c: exceeded <100% suppresses trend; 100% keeps exhausted
    assert report.commandcode_trend_suppressed({"exceeded": True, "pct": 70.0}) is True
    assert report.commandcode_trend_suppressed({"exceeded": True, "pct": 100.0}) is False
    assert report.commandcode_trend_suppressed({"exceeded": False, "pct": 70.0}) is False


def _check_reset_schedule_and_expired_hints():
    now = 1_800_000_000.0
    agy_due = {"ts": now - 100, "buckets": [
        {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 40.0, "resetsAt": now - 120},
        {"id": "3p-5h", "label": "Claude 5h", "usedPct": 50.0, "resetsAt": now - 80},
    ]}
    # manual preset and claude never trigger/align
    for preset in ("manual",):
        res = report.evaluate_reset_schedule("agy", agy_due, now, 300, {}, preset, 60, now - 100)
        assert not res["reset_due"] and not res["align_defer"]
    claude_raw = {"ts": now - 100, "session": {"pct": 10.0, "resetsAt": now - 80}}
    res = report.evaluate_reset_schedule("claude", claude_raw, now, 300, {}, "auto", 60, now - 100)
    assert not res["reset_due"] and not res["align_defer"]

    # 30 <= now - r <= 86400, r > prev + 300, monotonic max target
    res = report.evaluate_reset_schedule("agy", agy_due, now, 300, {}, "auto", 60, now - 100)
    assert res["reset_due"] and res["target"] == now - 80
    assert res["reset_refreshed_at"] == now - 80
    # stored max resetsAt prevents the sibling bucket ping-pong and dead loops
    assert not report.evaluate_reset_schedule(
        "agy", agy_due, now, 300, {"resetRefreshedAt": now - 80}, "auto", 60, now - 100)["reset_due"]
    new_cycle = {"ts": now - 100, "buckets": [
        {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 40.0, "resetsAt": now - 80},
    ]}
    assert report.evaluate_reset_schedule(
        "agy", new_cycle, now, 300, {"resetRefreshedAt": now - 1000}, "auto", 60, now - 100)["reset_due"]
    # within 30s after reset / older than 24h are not due
    recent = {"ts": now - 100, "buckets": [{"id": "gemini-5h", "usedPct": 10.0, "resetsAt": now - 29}]}
    assert not report.evaluate_reset_schedule("agy", recent, now, 300, {}, "auto", 60, now - 100)["reset_due"]
    stale_old = {"ts": now - 100, "buckets": [{"id": "gemini-5h", "usedPct": 10.0, "resetsAt": now - 86401}]}
    assert not report.evaluate_reset_schedule("agy", stale_old, now, 300, {}, "auto", 60, now - 100)["reset_due"]
    # r <= prev + 300 does not re-trigger
    assert not report.evaluate_reset_schedule(
        "agy", agy_due, now, 300, {"resetRefreshedAt": now - 380}, "auto", 60, now - 100)["reset_due"]
    assert report.evaluate_reset_schedule(
        "agy", agy_due, now, 300, {"resetRefreshedAt": now - 390}, "auto", 60, now - 100)["reset_due"]
    # hard interval floors: 60s for agy/cursor/commandcode, 300s for codex
    assert not report.evaluate_reset_schedule("agy", agy_due, now, 300, {}, "auto", 0, now - 59)["reset_due"]
    assert report.evaluate_reset_schedule("agy", agy_due, now, 300, {}, "auto", 0, now - 60)["reset_due"]
    codex_due = {"source": "app-server-v1", "ts": now - 400,
                 "primaryPct": 50.0, "primaryResetsAt": now - 80}
    assert not report.evaluate_reset_schedule("codex", codex_due, now, 300, {}, "auto", 60, now - 299)["reset_due"]
    assert report.evaluate_reset_schedule("codex", codex_due, now, 300, {}, "auto", 60, now - 300)["reset_due"]
    # clock rollback prev > now + 86400 clears and allows a fresh decision
    res = report.evaluate_reset_schedule(
        "agy", agy_due, now, 300, {"resetRefreshedAt": now + 86401}, "auto", 60, now - 100)
    assert res["clear_refreshed"] and res["reset_due"]

    # 90s alignment: TTL due + active cache + near reset -> defer; not due otherwise
    cursor_near = {"ts": now - 120, "credId": "cid", "modelsPct": 10.0, "otherPct": 20.0,
                   "cycleEnd": int((now + 40) * 1000), "grok": {"pct": 5.0, "resetsAt": now + 3600}}
    res = report.evaluate_reset_schedule("cursor", cursor_near, now, 120, {}, "auto", 60, now - 120)
    assert res["align_defer"] and not res["reset_due"]
    assert not report.evaluate_reset_schedule("cursor", cursor_near, now, 600, {}, "auto", 60, now - 120)["align_defer"]
    cursor_far = dict(cursor_near, cycleEnd=int((now + 120) * 1000))
    assert not report.evaluate_reset_schedule("cursor", cursor_far, now, 120, {}, "auto", 60, now - 120)["align_defer"]
    assert not report.evaluate_reset_schedule("cursor", cursor_near, now, 120, {}, "manual", 60, now - 120)["align_defer"]

    # Expired hint rows (12pt secondary, one line per source, no forged 0%)
    def make_cfg(preset="auto", **sources):
        raw = {
            "refreshPreset": preset,
            "cursor": {"enabled": False},
            "deepseek": {"enabled": False},
            "codex": {"enabled": False, "menu": True, "detail": True},
            "claude": {"enabled": False, "menu": True, "detail": True, "mode": "statusline"},
            "agy": {"enabled": False, "menu": True, "detail": True},
            "commandcode": {"enabled": False, "menu": True, "detail": True},
        }
        for key, enabled in sources.items():
            raw[key]["enabled"] = enabled
        return report.normalize_config(raw)

    def entry_text(entry):
        if entry.get("segments"):
            return "".join(seg.get("text", "") for seg in entry["segments"])
        return entry.get("title") or ""

    def hint_entries(payload, text):
        return [m for m in payload["menu"] if entry_text(m) == "\t" + text]

    real_now = time.time()
    past = int(real_now - 100)
    future = int(real_now + 3600)
    codex_raw = {"source": "app-server-v1", "ts": int(real_now) - 200,
                 "primaryPct": 40.0, "primaryResetsAt": past,
                 "secondaryPct": 22.0, "secondaryResetsAt": future}
    cfg_codex = make_cfg(codex=True)
    payload = report.build_payload(cfg_codex, None, None, False, None, None, False, codex_raw, None, False)
    hints = hint_entries(payload, "已重置，稍后自动更新")
    assert len(hints) == 1, payload["menu"]
    hint = hints[0]
    assert hint.get("style") == "note" and hint.get("size") == 12 and hint.get("tone") == "secondary"
    assert hint.get("tabs") == [report.LABEL_TAB]
    texts = [entry_text(m) for m in payload["menu"]]
    assert texts.index("\t5小时额度  --") < texts.index("\t已重置，稍后自动更新") < next(
        i for i, t in enumerate(texts) if "22.0%" in t)
    assert not any("40.0%" in t for t in texts)
    assert {c["label"]: c["value"] for c in payload["columns"]}["ChatGPT"] == "--\u200a/\u200a22%"

    # manual preset -> manual hint
    cfg_manual = make_cfg("manual", codex=True)
    payload_m = report.build_payload(cfg_manual, None, None, False, None, None, False, codex_raw, None, False)
    assert len(hint_entries(payload_m, "已重置，待手动刷新")) == 1
    assert not hint_entries(payload_m, "已重置，稍后自动更新")

    # claude hint overrides preset wording
    claude_raw = {"ts": int(real_now) - 200,
                  "session": {"pct": 40.0, "resetsAt": past},
                  "week": {"pct": 30.0, "resetsAt": future}, "models": []}
    cfg_claude = make_cfg("manual", claude=True)
    payload_c = report.build_payload(cfg_claude, None, None, False, None, None, False,
                                     None, None, False, claude_raw, None, False)
    assert len(hint_entries(payload_c, "已重置，待 Claude Code 下次对话同步")) == 1
    assert not hint_entries(payload_c, "已重置，待手动刷新")
    assert not any("40.0%" in entry_text(m) for m in payload_c["menu"])

    # circuit/backoff blocks auto wording
    for guard in (
        {"circuit": {"status": 401, "credId": "cid", "error": "登录已过期", "ts": real_now}},
        {"backoff": {"count": 1, "until": real_now + 600, "error": "HTTP 429", "ts": real_now}},
    ):
        payload_b = report.build_payload(cfg_codex, None, None, False, None, None, False, codex_raw, None, False,
                                         guardrails={"codex": guard})
        assert not any("已重置" in entry_text(m) for m in payload_b["menu"])

    # all-window-expired sources keep -- and one combined hint
    agy_raw = {"ts": int(real_now) - 200, "buckets": [
        {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 25.0, "resetsAt": past},
        {"id": "gemini-weekly", "label": "Gemini 7d", "usedPct": 45.0, "resetsAt": past},
    ]}
    payload_a = report.build_payload(make_cfg(agy=True), None, None, False, None, None, False,
                                     None, None, False, agy=agy_raw)
    assert {c["label"]: c["value"] for c in payload_a["columns"]}["Antigravity"] == "--"
    assert len(hint_entries(payload_a, "已重置，稍后自动更新")) == 1
    a_texts = [entry_text(m) for m in payload_a["menu"]]
    assert "\tGemini 5h  --" in a_texts and "\tGemini 7d  --" in a_texts

    cc_raw = {"ts": int(real_now) - 200,
              "fiveHour": {"pct": 10.0, "used": 10, "cap": 100, "resetsAt": past},
              "weekly": {"pct": 20.0, "used": 20, "cap": 100, "resetsAt": past},
              "monthly": None, "error": None}
    payload_cc = report.build_payload(make_cfg(commandcode=True), None, None, False, None, None, False,
                                      None, None, False, commandcode=cc_raw)
    assert {c["label"]: c["value"] for c in payload_cc["columns"]}["CommandCode"] == "--"
    assert len(hint_entries(payload_cc, "已重置，稍后自动更新")) == 1
    cc_texts = [entry_text(m) for m in payload_cc["menu"]]
    assert "\t5小时额度  --" in cc_texts and "\t周额度  --" in cc_texts
    assert not any("10.0%" in t or "20.0%" in t for t in cc_texts)

    cursor_raw = {"ts": int(real_now) - 200, "credId": "cid",
                  "modelsPct": 12.0, "otherPct": 34.0, "cycleEnd": past * 1000,
                  "grok": {"pct": 56.0, "resetsAt": past}, "tokenExp": future}
    payload_cur = report.build_payload(make_cfg(cursor=True), cursor_raw, None, False, None, None, False,
                                       None, None, False)
    assert {c["label"]: c["value"] for c in payload_cur["columns"]}["Cursor"] == "--"
    assert len(hint_entries(payload_cur, "已重置，稍后自动更新")) == 1
    cur_texts = [entry_text(m) for m in payload_cur["menu"]]
    assert "\tCursor Models  --" in cur_texts and "\tOthers Models  --" in cur_texts and "\tGrok Bot  --" in cur_texts
    assert not any("12.0%" in t or "34.0%" in t or "56.0%" in t for t in cur_texts)


def _check_commit2_recovery_rows():
    real_now = time.time()
    future = int(real_now + 3600)
    later = int(real_now + 86400)

    def make_cfg(preset="auto", **sources):
        raw = {
            "refreshPreset": preset,
            "cursor": {"enabled": False},
            "deepseek": {"enabled": False},
            "codex": {"enabled": False},
            "claude": {"enabled": False, "mode": "statusline"},
            "agy": {"enabled": False},
            "commandcode": {"enabled": False},
        }
        for key, enabled in sources.items():
            raw[key] = {"enabled": bool(enabled)}
            if enabled:
                raw[key].update({"menu": True, "detail": True})
        raw["claude"]["mode"] = "statusline"
        return report.normalize_config(raw)

    def entry_text(entry):
        if entry.get("segments"):
            return "".join(seg.get("text", "") for seg in entry["segments"])
        return entry.get("title") or ""

    # ChatGPT 5 类人工恢复态补「去设置…」，3 类临时态不加
    cfg_codex = make_cfg(codex=True)
    for status in report.CODEX_MANUAL_RECOVERY_STATUSES:
        payload = report.build_payload(cfg_codex, None, None, False, None, None, False,
                                       None, status, False)
        texts = [entry_text(m) for m in payload["menu"]]
        assert status in texts, payload["menu"]
        actions = [m for m in payload["menu"] if m.get("action") == "open-settings"]
        assert len(actions) == 1 and actions[0].get("title") == "去设置…" and actions[0].get("source") == "codex"
    codex_live = {"source": "app-server-v1", "ts": int(real_now) - 10,
                  "primaryPct": 42.0, "primaryResetsAt": future,
                  "secondaryPct": 18.0, "secondaryResetsAt": later}
    for status in ("请求受限，稍后自动重试", "暂时离线", "刷新超时"):
        payload = report.build_payload(cfg_codex, None, None, False, None, None, False,
                                       codex_live, status, True)
        assert not any(m.get("action") == "open-settings" for m in payload["menu"])
        assert not any(entry_text(m) == "去设置…" for m in payload["menu"])

    # Cursor / DeepSeek 未配置或 401 仅留 1 行主操作，不追加重复「去设置…」
    cfg_cursor = make_cfg(cursor=True)
    for err in ("未配置 Cursor token", "Cursor token 已失效（到期或在 Cursor 里重新登录过）",
                "登录已过期", "HTTP 401"):
        payload = report.build_payload(cfg_cursor, None, err, False, None, None, False,
                                       None, None, False)
        actions = [m.get("action") for m in payload["menu"] if m.get("action")]
        assert actions == ["configure-cursor-token"], payload["menu"]
        assert not any(m.get("title") == "去设置…" for m in payload["menu"])
    cfg_ds = make_cfg(deepseek=True)
    for err in ("未配置 DeepSeek 密钥", "登录已过期", "HTTP 401"):
        payload = report.build_payload(cfg_ds, None, None, False, None, err, False,
                                       None, None, False)
        actions = [m.get("action") for m in payload["menu"] if m.get("action")]
        assert actions == ["configure-deepseek-key"], payload["menu"]
        assert not any(m.get("title") == "去设置…" for m in payload["menu"])

    # Cursor token：正常有效期（>=7 天）或无 exp 时不常驻该行；<7 天琥珀 warn；过期 danger
    base_cursor = {"ts": int(real_now) - 10, "credId": "cid",
                   "modelsPct": 12.0, "otherPct": 34.0,
                   "cycleEnd": int((real_now + 86400) * 1000),
                   "grok": {"pct": 56.0, "resetsAt": later}}
    def token_rows(token_exp):
        data = dict(base_cursor, tokenExp=token_exp)
        payload = report.build_payload(cfg_cursor, data, None, False, None, None, False,
                                       None, None, False)
        return [m for m in payload["menu"] if m.get("action") == "configure-cursor-token"], payload
    rows, payload = token_rows(int(real_now + 10 * 86400))
    assert rows == [], payload["menu"]
    assert "Token 有效至" not in json.dumps(payload, ensure_ascii=False)
    assert not any("Token " in entry_text(m) for m in payload["menu"])
    rows, payload = token_rows(None)
    assert rows == [], payload["menu"]
    rows, _ = token_rows(int(real_now + 3 * 86400 + 3600))
    assert len(rows) == 1, payload["menu"]
    row = rows[0]
    joined = "".join(seg.get("text", "") for seg in row["segments"])
    assert "Token 3 天后过期" in joined and " · 更换 token" in joined, row
    assert row["segments"][0].get("tone") == "warn"
    rows, _ = token_rows(int(real_now - 3600))
    assert len(rows) == 1, payload["menu"]
    row = rows[0]
    joined = "".join(seg.get("text", "") for seg in row["segments"])
    assert "Token 已过期" in joined and " · 更换 token" in joined, row
    assert row["segments"][0].get("tone") == "danger"

    # Claude 四态渲染
    cfg_claude = make_cfg(claude=True)
    payload = report.build_payload(cfg_claude, None, None, False, None, None, False,
                                   None, None, False, None, None, False,
                                   claude_state={"state": "disabled", "externalModified": False, "expiredWindows": []})
    texts = [entry_text(m) for m in payload["menu"]]
    assert "Claude · 未启用 statusLine" in texts, payload["menu"]
    actions = [m for m in payload["menu"] if m.get("action") == "open-settings"]
    assert len(actions) == 1 and actions[0].get("source") == "claude"
    assert not any("5小时额度" in t for t in texts)

    payload = report.build_payload(cfg_claude, None, None, False, None, None, False,
                                   None, None, False, None, None, False,
                                   claude_state={"state": "waiting_first_sync", "externalModified": False, "expiredWindows": []})
    texts = [entry_text(m) for m in payload["menu"]]
    assert "\t5小时额度  --" in texts and "\t周额度  --" in texts
    assert "\t在 Claude Code 对话一次后自动同步" in texts
    assert not any(m.get("action") == "open-settings" for m in payload["menu"])

    claude_live = {"source": "statusline-v1", "ts": int(real_now) - 10,
                   "session": None, "week": {"pct": 46.0, "resetsAt": later},
                   "models": [], "extra": None, "error": None}
    payload = report.build_payload(cfg_claude, None, None, False, None, None, False,
                                   None, None, False, claude_live, None, False,
                                   claude_state={"state": "active", "externalModified": False,
                                                 "expiredWindows": ["session"]})
    assert {c["label"]: c["value"] for c in payload["columns"]}["Claude"] == "--\u200a/\u200a46%"
    texts = [entry_text(m) for m in payload["menu"]]
    assert "\t5小时额度  --" in texts
    assert texts.index("\t5小时额度  --") < texts.index("\t已重置，待 Claude Code 下次对话同步") < next(
        i for i, t in enumerate(texts) if "46.0%" in t)
    assert not any("28.0%" in t for t in texts)

    payload = report.build_payload(cfg_claude, None, None, False, None, None, False,
                                   None, None, False, None, None, False,
                                   claude_state={"state": "expired", "externalModified": False,
                                                 "expiredWindows": ["session"]})
    texts = [entry_text(m) for m in payload["menu"]]
    assert "\t5小时额度  --" in texts and "\t周额度  --" not in texts
    assert texts.count("\t已重置，待 Claude Code 下次对话同步") == 1
    assert {c["label"]: c["value"] for c in payload["columns"]}["Claude"] == "--"


def _check_history_and_trends():
    # CE5: corrupt future timestamp in one series on disk must NOT wipe normal series on append
    with tempfile.TemporaryDirectory() as td:
        report.append_history_samples("codex", {"secondary": {"kind": "percent", "value": 20, "reset": 2_000_000}}, 1_000_000 + 20 * 86400, history_dir=td)
        report.append_history_samples("codex", {"primary": {"kind": "percent", "value": 10, "reset": 2_000_000}}, 1_000_060, history_dir=td)
        doc = report.load_history("codex", history_dir=td)
        assert "primary" in doc["series"] and "secondary" in doc["series"]

    # Trend summary invariants
    @forall("trend_summary_bounds", Gen.floats(0, 99), Gen.floats(0, 100), Gen.ints(300, 3600), trials=150)
    def _(v1, v2, span):
        now = 1_800_000_000.0
        pts = [[now - span, v1], [now, v2]]
        s = report.trend_summary("percent", pts, now + 7200, now)
        if v2 >= 100.0:
            assert s["status"] == "exhausted" and report.format_trend_text(s) == "额度已用尽"
        elif v2 <= v1:
            assert s["status"] == "flat" and report.format_trend_text(s) is None
        else:
            assert s["status"] in ("enough", "deplete")
            assert s["secondsToExhaust"] > 0
            assert (report.format_trend_text(s) is not None) == (s["status"] == "deplete")


def _check_menu_agy_and_worker():
    # Agy parsing + reset inference
    raw_agy = json.dumps({
        "status": "SUCCESS",
        "command": {"data": {"groups": [{"buckets": [
            {"id": "gemini-5h", "remaining_fraction": 0.25, "reset_time": "2026-12-26T15:00:00Z"},
            {"id": "unknown-bucket", "remaining_fraction": 0.1},
        ]}]}},
    })
    parsed = report.parse_agy_usage(raw_agy, now=1_700_000_000)
    assert len(parsed["buckets"]) == 1 and abs(parsed["buckets"][0]["usedPct"] - 75.0) < 1e-6

    # Menu detail geometry + payload ordering
    assert report.meter_geometry(150, 8) == {"progress": 100.0, "meter": 112}
    assert report.meter_geometry(-3, 8) == {"progress": 0.0, "meter": 112}
    assert report.meter_geometry(50, 0) is None
    cfg = report.normalize_config({"display": {"sourceOrder": ["deepseek", "codex"]}})
    payload = report.build_payload(
        cfg, None, None, False,
        {"total": "15.0", "currency": "CNY", "available": True, "ts": 100}, None, False,
        {"primaryPct": 20, "secondaryPct": 10, "ts": 200}, None, False,
    )
    assert [c["label"] for c in payload["columns"]] == ["DeepSeek", "ChatGPT", "Claude"]

    # Worker NDJSON ping + plan-notifications over stdin/stdout
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "lib", "report.py"), "--worker"],
        input='{"cmd":"ping"}\n{"cmd":"plan-notifications","alerts":[],"ledger":{"sent":{}},"enabled":true,"now":100}\n',
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert lines[0] == {"ok": True}
    assert lines[1] == {"ok": True, "deliver": [], "ledger": {"sent": {}, "exhausted": {}}}

    # WorkerContext Keychain cache thread safety & pre-pool fingerprint snapshot
    _check_worker_keychain_concurrency()

    # Unified 5h window display (Plan A): ChatGPT / Antigravity / Command Code
    _check_five_hour_window_unified()


def _check_worker_keychain_concurrency():
    from concurrent.futures import ThreadPoolExecutor
    ctx = report.WorkerContext()
    fp_state = [("login.keychain-db", 1, 100, 500)]
    orig_fp = report._keychain_db_fingerprint
    report._keychain_db_fingerprint = lambda: tuple(fp_state)
    try:
        fp1, snap1 = ctx.prepare_keychain_snapshot(force=False)
        assert fp1 == tuple(fp_state) and snap1 == {}
        ctx.store_keychain_results(fp1, {("cursor", "svc"): ("tok1", "cid1")})
        fp2, snap2 = ctx.prepare_keychain_snapshot(force=False)
        assert fp2 == fp1 and snap2[("cursor", "svc")] == ("tok1", "cid1")

        # Stale fp write must be ignored after fingerprint changes
        fp_state[0] = ("login.keychain-db", 1, 200, 520)
        fp3, snap3 = ctx.prepare_keychain_snapshot(force=False)
        assert fp3 != fp1 and snap3 == {}
        ctx.store_keychain_results(fp1, {("cursor", "svc"): ("stale", "stale")})
        _, snap4 = ctx.prepare_keychain_snapshot(force=False)
        assert snap4 == {}, "stale fingerprint write leaked into cache"

        # Stress concurrent prepare/store/invalidate across 8 threads
        def worker(i):
            for step in range(40):
                if step % 7 == 0:
                    ctx.invalidate_keychain()
                fp, _ = ctx.prepare_keychain_snapshot(force=(step % 11 == 0))
                ctx.store_keychain_results(fp, {("k%d" % (i % 4), "svc"): ("s%d" % step, "c%d" % step)})
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(worker, range(8)))
    finally:
        report._keychain_db_fingerprint = orig_fp


def _check_five_hour_window_unified():
    """Verify Plan A across ChatGPT, Antigravity, and Command Code for:
    1. Live idle 0% (no future resetsAt) -> 0.0% without reset row.
    2. Expired cache (now >= resetsAt) -> never forge 0.0%, use -- placeholder.
    3. Single-window missing -> fixed dual slots with -- in menubar & panel.
    """
    now = time.time()
    future_7d = int(now + 86400)
    future_5h = int(now + 3600)
    past = int(now - 60)

    cfg = report.normalize_config({
        "cursor": {"enabled": False},
        "deepseek": {"enabled": False},
        "claude": {"enabled": False},
        "codex": {"enabled": True, "menu": True, "detail": True},
        "agy": {"enabled": True, "menu": True, "detail": True},
        "commandcode": {"enabled": True, "menu": True, "detail": True},
    })

    def col_map(payload):
        return {c["label"]: c["value"] for c in payload["columns"]}

    def menu_lines(payload):
        lines = []
        for entry in payload["menu"]:
            if entry.get("kind") == "sep":
                continue
            if entry.get("segments"):
                lines.append("".join(s.get("text", "") for s in entry["segments"]))
            elif entry.get("title"):
                lines.append(entry["title"])
        return lines

    def section_lines(payload, heading):
        lines = menu_lines(payload)
        start = lines.index(heading)
        out = []
        for line in lines[start + 1:]:
            if line in ("ChatGPT", "Antigravity", "Command Code") or line.startswith("上次更新") or line == "暂无数据":
                break
            out.append(line)
        return out

    # --- 1. Live idle 0% (upstream returns used=0 without future reset) ---
    codex_idle = report.codex_snapshot({
        "rateLimits": {
            "limitId": "codex",
            "primary": {"windowDurationMins": 300, "usedPercent": 0, "resetsAt": 0},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 22.0, "resetsAt": future_7d},
        }
    }, now)
    assert codex_idle["primaryPct"] == 0.0 and "primaryResetsAt" not in codex_idle
    # Non-zero with missing/past reset must still be rejected
    codex_bad_past = report.codex_snapshot({
        "rateLimits": {
            "limitId": "codex",
            "primary": {"windowDurationMins": 300, "usedPercent": 15.0, "resetsAt": past},
            "secondary": {"windowDurationMins": 10080, "usedPercent": 22.0, "resetsAt": future_7d},
        }
    }, now)
    assert "primaryPct" not in codex_bad_past

    iso_future_7d = datetime.fromtimestamp(future_7d, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    iso_past = datetime.fromtimestamp(past, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    agy_idle = report.parse_agy_usage(json.dumps({
        "status": "SUCCESS",
        "command": {"data": {"groups": [{"buckets": [
            {"id": "gemini-5h", "remaining_fraction": 1.0, "reset_time": iso_past},
            {"id": "gemini-weekly", "remaining_fraction": 0.646, "reset_time": iso_future_7d},
            {"id": "3p-5h", "remaining_fraction": 1.0},
            {"id": "3p-weekly", "remaining_fraction": 0.253, "reset_time": iso_future_7d},
        ]}]}},
    }), now=now)
    agy_by_id = {b["id"]: b for b in agy_idle["buckets"]}
    assert agy_by_id["gemini-5h"]["usedPct"] == 0.0 and agy_by_id["gemini-5h"]["resetsAt"] == 0
    assert agy_by_id["3p-5h"]["usedPct"] == 0.0 and agy_by_id["3p-5h"]["resetsAt"] == 0

    cc_idle = report.parse_commandcode(
        {
            "windowLimits": {
                "fiveHour": {"used": 0, "cap": 100, "resetAt": 0},
                "weekly": {"used": 27.7, "cap": 100, "resetAt": future_7d * 1000},
            },
            "credits": {"monthlyCredits": 55.6, "purchasedCredits": 0, "freeCredits": 0},
        },
        {"data": [{"status": "active", "planId": "individual-pro", "currentPeriodEnd": future_7d * 1000}]},
        now=now,
    )

    p_idle = report.build_payload(
        cfg, None, None, False, None, None, False,
        codex_idle, None, False,
        agy=agy_idle, commandcode=cc_idle,
    )
    cols_idle = col_map(p_idle)
    assert cols_idle["ChatGPT"] == "0%\u200a/\u200a22%", cols_idle
    assert cols_idle["Antigravity"] == "0%\u200a/\u200a35%", cols_idle
    assert cols_idle["CommandCode"] == "0%\u200a/\u200a28%", cols_idle

    codex_sec = section_lines(p_idle, "ChatGPT")
    assert "\t5小时额度\t0.0%" in codex_sec and "\t周额度\t22.0%" in codex_sec, codex_sec
    assert sum(1 for l in codex_sec if "重置时间" in l) == 1, codex_sec  # only weekly has reset row

    agy_sec = section_lines(p_idle, "Antigravity")
    assert "\tGemini 5h\t0.0%" in agy_sec and "\tGemini 7d\t35.4%" in agy_sec, agy_sec
    assert "\tClaude 5h\t0.0%" in agy_sec and "\tClaude 7d\t74.7%" in agy_sec, agy_sec
    assert sum(1 for l in agy_sec if "重置时间" in l) == 2, agy_sec  # only 7d rows have reset row

    cc_sec = section_lines(p_idle, "Command Code")
    assert "\t5小时额度\t0.0%" in cc_sec and "\t周额度\t27.7%" in cc_sec, cc_sec
    assert sum(1 for l in cc_sec if "重置时间" in l) == 1, cc_sec  # only weekly has reset row

    # --- 2. Expired cache (now >= resetsAt) -> never forge 0.0%, show -- ---
    codex_exp = {
        "source": "app-server-v1", "ts": past - 100,
        "primaryPct": 0.0, "primaryResetsAt": past,
        "secondaryPct": 22.0, "secondaryResetsAt": future_7d,
    }
    agy_exp = {
        "ts": past - 100,
        "buckets": [
            {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 0.0, "resetsAt": past},
            {"id": "gemini-weekly", "label": "Gemini 7d", "usedPct": 35.4, "resetsAt": future_7d},
            {"id": "3p-5h", "label": "Claude 5h", "usedPct": 12.0, "resetsAt": past},
            {"id": "3p-weekly", "label": "Claude 7d", "usedPct": 74.7, "resetsAt": future_7d},
        ],
    }
    cc_exp = {
        "ts": past - 100,
        "fiveHour": {"pct": 0.0, "used": 0.0, "cap": 100.0, "resetsAt": past, "exceeded": False},
        "weekly": {"pct": 27.7, "used": 27.7, "cap": 100.0, "resetsAt": future_7d, "exceeded": False},
        "monthly": {"kind": "percent", "pct": 44.4, "exceeded": False, "resetsAt": future_7d},
        "error": None,
    }
    # Direct active-window check: cached 0% with expired resetsAt must NOT return 0.0%
    assert report.commandcode_active_window(cc_exp["fiveHour"], now) is None
    assert "primaryPct" not in report.codex_visible(codex_exp, now)
    assert [b["id"] for b in report.apply_agy_reset(agy_exp, now)["buckets"]] == ["gemini-weekly", "3p-weekly"]

    p_exp = report.build_payload(
        cfg, None, None, False, None, None, False,
        codex_exp, None, False,
        agy=agy_exp, commandcode=cc_exp,
    )
    cols_exp = col_map(p_exp)
    assert cols_exp["ChatGPT"] == "--\u200a/\u200a22%", cols_exp
    assert cols_exp["Antigravity"] == "--\u200a/\u200a35%", cols_exp
    assert cols_exp["CommandCode"] == "--\u200a/\u200a28%", cols_exp

    codex_exp_sec = section_lines(p_exp, "ChatGPT")
    assert "\t5小时额度  --" in codex_exp_sec and "\t周额度\t22.0%" in codex_exp_sec, codex_exp_sec
    assert not any("0.0%" in l for l in codex_exp_sec), codex_exp_sec

    agy_exp_sec = section_lines(p_exp, "Antigravity")
    assert "\tGemini 5h  --" in agy_exp_sec and "\tGemini 7d\t35.4%" in agy_exp_sec, agy_exp_sec
    assert "\tClaude 5h  --" in agy_exp_sec and "\tClaude 7d\t74.7%" in agy_exp_sec, agy_exp_sec
    assert not any("0.0%" in l for l in agy_exp_sec), agy_exp_sec

    cc_exp_sec = section_lines(p_exp, "Command Code")
    assert "\t5小时额度  --" in cc_exp_sec and "\t周额度\t27.7%" in cc_exp_sec, cc_exp_sec
    assert not any("0.0%" in l for l in cc_exp_sec), cc_exp_sec

    # --- 3. Single-window missing (weekly missing, 5h present; and Gemini-only without Claude group) ---
    codex_only_5h = {
        "source": "app-server-v1", "ts": now,
        "primaryPct": 12.0, "primaryResetsAt": future_5h,
    }
    agy_only_gemini_5h = {
        "ts": now,
        "buckets": [
            {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 12.0, "resetsAt": future_5h},
        ],
    }
    cc_only_5h = {
        "ts": now,
        "fiveHour": {"pct": 12.0, "used": 12.0, "cap": 100.0, "resetsAt": future_5h, "exceeded": False},
        "monthly": None,
        "error": None,
    }
    p_miss = report.build_payload(
        cfg, None, None, False, None, None, False,
        codex_only_5h, None, False,
        agy=agy_only_gemini_5h, commandcode=cc_only_5h,
    )
    cols_miss = col_map(p_miss)
    assert cols_miss["ChatGPT"] == "12%\u200a/\u200a--", cols_miss
    assert cols_miss["Antigravity"] == "12%\u200a/\u200a--", cols_miss
    assert cols_miss["CommandCode"] == "12%\u200a/\u200a--", cols_miss

    assert "\t周额度  --" in section_lines(p_miss, "ChatGPT")
    agy_miss_sec = section_lines(p_miss, "Antigravity")
    assert "\tGemini 5h\t12.0%" in agy_miss_sec and "\tGemini 7d  --" in agy_miss_sec, agy_miss_sec
    # Claude pair absent entirely -> must not fabricate Claude placeholder rows
    assert not any("Claude" in l for l in agy_miss_sec), agy_miss_sec
    assert "\t周额度  --" in section_lines(p_miss, "Command Code")

    # Command Code with monthly only (no 5h/weekly windows) -> must not fabricate 5h/weekly -- rows
    cc_monthly_only = {
        "ts": now,
        "monthly": {"kind": "percent", "pct": 44.4, "exceeded": False, "resetsAt": future_7d},
        "error": None,
    }
    p_cc_m = report.build_payload(
        cfg, None, None, False, None, None, False,
        None, None, False,
        commandcode=cc_monthly_only,
    )
    cc_m_sec = section_lines(p_cc_m, "Command Code")
    assert "\t月度额度\t44.4%" in cc_m_sec and not any("--" in l for l in cc_m_sec), cc_m_sec


def _check_commit3_notifications_payload():
    now = time.time()
    future = int(now + 3600)
    today_ts = datetime.now().replace(hour=0, minute=5, second=0, microsecond=0).timestamp()
    yesterday_ts = datetime.fromtimestamp(now).replace(hour=0, minute=5, second=0, microsecond=0).timestamp() - 3600

    # build_trends must include menu-only sources (previously gated on detail).
    with tempfile.TemporaryDirectory() as tmp:
        reset = int(now + 7200)
        report.append_history_samples(
            "codex", {"primary": {"kind": "percent", "value": 60.0, "reset": reset}}, now - 600, history_dir=tmp)
        report.append_history_samples(
            "codex", {"primary": {"kind": "percent", "value": 70.0, "reset": reset}}, now, history_dir=tmp)
        menu_only = report.normalize_config({
            "codex": {"enabled": True, "menu": True, "detail": False},
            "claude": {"enabled": False, "menu": False, "detail": False},
            "agy": {"enabled": False, "menu": False, "detail": False},
            "cursor": {"enabled": False, "menu": False, "detail": False},
            "deepseek": {"enabled": False, "menu": False, "detail": False},
            "commandcode": {"enabled": False, "menu": False, "detail": False},
        })
        data = {"source": "app-server-v1", "ts": now,
                "primaryPct": 70.0, "primaryResetsAt": reset,
                "secondaryPct": 10.0, "secondaryResetsAt": reset}
        trends = report.build_trends(menu_only, {"codex": data}, now, history_dir=tmp)
        assert "codex" in trends and trends["codex"]["primary"]["status"] == "deplete", trends

    cfg = report.normalize_config({
        "refreshPreset": "auto",
        "codex": {"enabled": True, "menu": True, "detail": True},
        "claude": {"enabled": True, "menu": True, "detail": True, "mode": "statusline"},
        "agy": {"enabled": True, "menu": True, "detail": True},
        "cursor": {"enabled": False, "menu": False, "detail": False},
        "deepseek": {"enabled": True, "menu": True, "detail": True},
        "commandcode": {"enabled": True, "menu": True, "detail": True},
        "notifications": {"resetRecovery": False},
    })
    codex_data = {"source": "app-server-v1", "ts": today_ts,
                  "primaryPct": 70.0, "primaryResetsAt": future,
                  "secondaryPct": 100.0, "secondaryResetsAt": future}
    claude_data = {"source": "statusline-v1", "ts": today_ts + 120,
                   "session": {"pct": 30.0, "resetsAt": future},
                   "week": {"pct": 100.0, "resetsAt": future},
                   "models": [{"key": "claude.model.opus", "label": "Opus", "pct": 100.0, "resetsAt": future}],
                   "extra": None, "error": None}
    agy_data = {"ts": today_ts + 60, "buckets": [
        {"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 100.0, "resetsAt": future},
    ]}
    cc_data = {"ts": today_ts + 90,
               "fiveHour": {"pct": 55.0, "used": 55, "cap": 100, "resetsAt": future, "exceeded": False},
               "weekly": {"pct": 100.0, "used": 100, "cap": 100, "resetsAt": future, "exceeded": True},
               "monthly": {"kind": "percent", "pct": 80.0, "resetsAt": future, "exceeded": False},
               "error": None}
    ds_data = {"ts": today_ts + 180, "total": "10", "currency": "CNY", "available": True, "granted": "0", "toppedUp": "10"}
    payload = report.build_payload(
        cfg, None, None, False, ds_data, None, False,
        codex_data, None, False,
        claude=claude_data, agy=agy_data, commandcode=cc_data,
        guardrails={"cursor": {"manualTs": now - 4}},
        state={"manualTs": now - 2},
    )
    assert payload["notifyResetRecovery"] is False
    assert payload["hasActiveSources"] is True
    assert payload["refreshPreset"] == "auto"
    # Footer active timestamp ignores the newer Claude snapshot and uses active sources only.
    active = max(codex_data["ts"], agy_data["ts"], cc_data["ts"], ds_data["ts"])
    assert abs(payload["activeUpdatedAt"] - active) < 1e-6, payload["activeUpdatedAt"]
    assert abs(payload["claudeUpdatedAt"] - claude_data["ts"]) < 1e-6
    assert abs(payload["manualCooldownUntil"] - (now - 2 + report.MANUAL_THROTTLE_SECONDS)) < 0.1
    windows = {w["key"]: w for w in payload["notifyWindows"]}
    for expected in ("codex.primary", "codex.secondary", "claude.session", "claude.week",
                     "claude.model.opus", "agy.gemini-5h", "commandcode.fiveHour", "commandcode.weekly"):
        assert expected in windows, (expected, sorted(windows))
    assert "deepseek.balance" not in windows
    assert "commandcode.monthly" not in windows
    assert windows["codex.primary"]["pct"] == 70.0 and windows["codex.primary"]["cycle"] == str(future)
    assert windows["codex.secondary"]["pct"] == 100.0
    assert windows["agy.gemini-5h"]["pct"] == 100.0 and windows["agy.gemini-5h"]["source"] == "Antigravity"
    assert windows["commandcode.weekly"]["exceeded"] is True

    footer_entry = next(m for m in payload["menu"] if m.get("footerRole") == "refresh")
    footer_text = "".join(seg.get("text", "") for seg in footer_entry["segments"])
    assert footer_text == "上次更新 %s · 手动刷新" % datetime.fromtimestamp(active).strftime("%H:%M"), footer_text
    assert payload["footer"]["footerRole"] == "refresh"
    assert footer_entry.get("refresh") is True

    # Manual preset: same-day keeps 上次更新, cross-day omits it.
    manual_cfg = report.normalize_config({
        "refreshPreset": "manual",
        "codex": {"enabled": True, "menu": True, "detail": True},
        "claude": {"enabled": False, "menu": False, "detail": False, "mode": "statusline"},
        "agy": {"enabled": False, "menu": False, "detail": False},
        "cursor": {"enabled": False, "menu": False, "detail": False},
        "deepseek": {"enabled": False, "menu": False, "detail": False},
        "commandcode": {"enabled": False, "menu": False, "detail": False},
    })
    same_payload = report.build_payload(
        manual_cfg, None, None, False, None, None, False,
        dict(codex_data, ts=today_ts), None, False)
    same_entry = next(m for m in same_payload["menu"] if m.get("footerRole") == "refresh")
    same_text = "".join(seg.get("text", "") for seg in same_entry["segments"])
    assert same_text == "仅手动 · 上次更新 %s · 手动刷新" % datetime.fromtimestamp(today_ts).strftime("%H:%M"), same_text
    cross_payload = report.build_payload(
        manual_cfg, None, None, False, None, None, False,
        dict(codex_data, ts=yesterday_ts), None, False)
    cross_entry = next(m for m in cross_payload["menu"] if m.get("footerRole") == "refresh")
    cross_text = "".join(seg.get("text", "") for seg in cross_entry["segments"])
    assert cross_text == "仅手动 · %s · 手动刷新" % datetime.fromtimestamp(yesterday_ts).strftime("%m/%d %H:%M"), cross_text
    assert "上次更新" not in cross_text

    # Claude-only mode uses claudeUpdatedAt and 重新读取.
    claude_only = report.normalize_config({
        "codex": {"enabled": False, "menu": False, "detail": False},
        "claude": {"enabled": True, "menu": True, "detail": True, "mode": "statusline"},
        "agy": {"enabled": False, "menu": False, "detail": False},
        "cursor": {"enabled": False, "menu": False, "detail": False},
        "deepseek": {"enabled": False, "menu": False, "detail": False},
        "commandcode": {"enabled": False, "menu": False, "detail": False},
    })
    claude_payload = report.build_payload(
        claude_only, None, None, False, None, None, False,
        None, None, False, claude=claude_data)
    assert claude_payload["hasActiveSources"] is False
    assert claude_payload["activeUpdatedAt"] is None
    assert abs(claude_payload["claudeUpdatedAt"] - claude_data["ts"]) < 1e-6
    claude_entry = next(m for m in claude_payload["menu"] if m.get("footerRole") == "refresh")
    claude_text = "".join(seg.get("text", "") for seg in claude_entry["segments"])
    assert claude_text == "Claude 同步于 %s · 重新读取" % datetime.fromtimestamp(claude_data["ts"]).strftime("%H:%M"), claude_text

    # Auth expiry alert integration + no false positive for unconfigured credential.
    auth_cfg = report.normalize_config({
        "codex": {"enabled": False},
        "claude": {"enabled": False, "mode": "statusline"},
        "agy": {"enabled": False},
        "cursor": {"enabled": True, "menu": True, "detail": True},
        "deepseek": {"enabled": False},
        "commandcode": {"enabled": False},
    })
    guard = {"cursor": {"circuit": {"status": 401, "credId": "cred-1234567890", "error": "HTTP 401", "ts": now}}}
    configured = {"cursor": {"status": "configured", "service": "cursor-access-token"}}
    missing = {"cursor": {"status": "missing", "service": "cursor-access-token"}}
    auth_payload = report.build_payload(
        auth_cfg, None, None, False, None, None, False, None, None, False,
        guardrails=guard, credentials=configured)
    assert any(a["key"] == "cursor.auth" for a in auth_payload["alerts"]), auth_payload["alerts"]
    missing_payload = report.build_payload(
        auth_cfg, None, None, False, None, None, False, None, None, False,
        guardrails=guard, credentials=missing)
    assert not any(a["key"] == "cursor.auth" for a in missing_payload["alerts"])
    codex_auth_cfg = report.normalize_config({
        "codex": {"enabled": True, "menu": True, "detail": True},
        "cursor": {"enabled": False}, "claude": {"enabled": False},
        "agy": {"enabled": False}, "deepseek": {"enabled": False}, "commandcode": {"enabled": False},
    })
    codex_auth_payload = report.build_payload(
        codex_auth_cfg, None, None, False, None, None, False, None, None, False,
        guardrails={"codex": {"paused": "登录已过期", "hadSuccess": True, "pausedAt": now - 30}})
    assert any(a["key"] == "codex.auth" for a in codex_auth_payload["alerts"])
    no_success_payload = report.build_payload(
        codex_auth_cfg, None, None, False, None, None, False, None, None, False,
        guardrails={"codex": {"paused": "登录已过期", "pausedAt": now - 30}})
    assert not any(a["key"] == "codex.auth" for a in no_success_payload["alerts"])
    agy_auth_cfg = report.normalize_config({
        "codex": {"enabled": False}, "cursor": {"enabled": False},
        "claude": {"enabled": False}, "agy": {"enabled": True, "menu": True, "detail": True},
        "deepseek": {"enabled": False}, "commandcode": {"enabled": False},
    })
    agy_payload = report.build_payload(
        agy_auth_cfg, None, None, False, None, None, False, None, None, False,
        guardrails={"agy": {"paused": "未登录", "pausedAt": now - 20}},
        state={"agyLastSuccessAt": now - 500})
    assert any(a["key"] == "agy.auth" for a in agy_payload["alerts"])
    agy_no_success = report.build_payload(
        agy_auth_cfg, None, None, False, None, None, False, None, None, False,
        guardrails={"agy": {"paused": "未登录", "pausedAt": now - 20}}, state={})
    assert not any(a["key"] == "agy.auth" for a in agy_no_success["alerts"])


if __name__ == "__main__":
    sys.exit(run_all())
