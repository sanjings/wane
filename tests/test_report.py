#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Property tests & exhaustive FSM verification for lib/report.py.

Covers ALL historical report.py bug fixes (38-commit audit) plus counterexamples
CE2, CE4, CE5, CE6, CE7, CE9, CE10, plus incremental Codex scan & worker mode.
"""

import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import report
from pbt import Gen, check_exhaustive, forall


def _write_jsonl(path, records):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec) + "\n")


def _codex_rec(ts, p_pct=None, p_reset=None, s_pct=None, s_reset=None, limit_id="codex"):
    rl = {}
    if limit_id is not None:
        rl["limit_id"] = limit_id
    if p_pct is not None:
        rl["primary"] = {"used_percent": p_pct}
        if p_reset is not None:
            rl["primary"]["resets_at"] = p_reset
    if s_pct is not None:
        rl["secondary"] = {"used_percent": s_pct}
        if s_reset is not None:
            rl["secondary"]["resets_at"] = s_reset
    return {"timestamp": ts, "payload": {"rate_limits": rl}}


def run_all():
    # --- P1 (CE6 + 06f2a88 + b295452 + 27c9fca): Codex merge commutativity & monotonicity ---
    @forall(
        "codex_merge_order_independent_and_monotonic",
        Gen.ints(1, 5),
        Gen.ints(0, 99999),
        trials=120,
    )
    def _(n_records, subseed):
        rng = random.Random(subseed)
        base_reset = 1_800_000_000
        # Generate records across 1 or 2 windows with jitter within each window
        recs = []
        w2 = rng.choice([False, True])
        for i in range(n_records):
            in_w2 = w2 and (i == n_records - 1 or rng.random() < 0.4)
            anchor = base_reset + (18000 if in_w2 else 0)
            jitter = rng.randint(-50, 50)
            pct = round(rng.uniform(0.0, 100.0), 1)
            ts = "2026-12-26T09:%02d:%02dZ" % (i // 60, i % 60)
            recs.append(_codex_rec(ts, p_pct=pct, p_reset=anchor + jitter, s_pct=pct / 2, s_reset=base_reset + 500_000 + jitter))
        # Also sprinkle a non-codex premium bucket that MUST be ignored
        recs.append(_codex_rec("2026-12-26T10:00:00Z", p_pct=99.0, p_reset=base_reset + 999999, limit_id="premium"))
        with tempfile.TemporaryDirectory() as td:
            p1 = os.path.join(td, "f1.jsonl")
            p2 = os.path.join(td, "f2.jsonl")
            _write_jsonl(p1, recs)
            perm = list(recs)
            rng.shuffle(perm)
            _write_jsonl(p2, perm)
            m1, s1 = report.newest_codex_limits([(200.0, p1)])
            m2, s2 = report.newest_codex_limits([(200.0, p2)])
            assert m1 == m2 and s1 == s2, "order-dependent Codex merge: %r vs %r" % (m1, m2)
            # Monotonicity: max pct in the winning (highest) window must win
            valid = [r["payload"]["rate_limits"]["primary"] for r in recs if r["payload"]["rate_limits"].get("limit_id") == "codex"]
            max_reset = max(x["resets_at"] for x in valid)
            latest_window_pcts = [x["used_percent"] for x in valid if max_reset - x["resets_at"] <= 1000]
            assert m1["primary"]["used_percent"] == max(latest_window_pcts)

    # Explicit CE6 regression: chained jitter [90%@10000, 80%@10080, 50%@10130]
    with tempfile.TemporaryDirectory() as td:
        r1 = _codex_rec("2026-12-26T09:00:00Z", p_pct=90, p_reset=10000)
        r2 = _codex_rec("2026-12-26T09:01:00Z", p_pct=80, p_reset=10080)
        r3 = _codex_rec("2026-12-26T09:02:00Z", p_pct=50, p_reset=10130)
        pa, pb = os.path.join(td, "a.jsonl"), os.path.join(td, "b.jsonl")
        _write_jsonl(pa, [r1, r2, r3])
        _write_jsonl(pb, [r3, r2, r1])
        ma, _ = report.newest_codex_limits([(100.0, pa)])
        mb, _ = report.newest_codex_limits([(100.0, pb)])
        assert ma["primary"]["used_percent"] == 90 and mb["primary"]["used_percent"] == 90

    # --- P2 (27c9fca + incremental cache): archived sessions + byte-offset incremental parity ---
    _check_codex_archived_and_incremental()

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
        assert report._epoch_from_iso(text) is not None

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
        assert cfg["display"]["cacheSeconds"]["local"] >= 0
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


def _check_codex_archived_and_incremental():
    with tempfile.TemporaryDirectory() as td:
        active_dir = os.path.join(td, "sessions")
        arch_dir = os.path.join(td, "archived_sessions")
        p1 = os.path.join(active_dir, "a.jsonl")
        p2 = os.path.join(arch_dir, "b.jsonl")
        _write_jsonl(p1, [_codex_rec("2026-12-26T09:00:00Z", p_pct=20, p_reset=1900000000)])
        _write_jsonl(p2, [_codex_rec("2026-12-26T09:05:00Z", p_pct=45, p_reset=1900000000, s_pct=12, s_reset=1900500000)])
        index = {}
        files = [(100.0, p1), (105.0, p2)]
        m_full, s_full = report.newest_codex_limits(files)
        m_inc, s_inc = report.newest_codex_limits(files, index=index)
        assert m_full == m_inc and s_full == s_inc
        assert m_inc["primary"]["used_percent"] == 45 and m_inc["secondary"]["used_percent"] == 12
        # Append a new higher record to p1 -> incremental seek must pick it up identically to full scan
        with open(p1, "a", encoding="utf-8") as f:
            f.write(json.dumps(_codex_rec("2026-12-26T09:10:00Z", p_pct=60, p_reset=1900000000)) + "\n")
        files2 = [(110.0, p1), (105.0, p2)]
        m_full2, s_full2 = report.newest_codex_limits(files2)
        m_inc2, s_inc2 = report.newest_codex_limits(files2, index=index)
        assert m_full2 == m_inc2 and s_full2 == s_inc2
        assert m_inc2["primary"]["used_percent"] == 60

        # Verify fetch_codex scans BOTH sessions and archived_sessions
        old_s, old_a = report.CODEX_SESSIONS_DIR, report.CODEX_ARCHIVED_SESSIONS_DIR
        report.CODEX_SESSIONS_DIR, report.CODEX_ARCHIVED_SESSIONS_DIR = active_dir, arch_dir
        try:
            got = report.fetch_codex(index=index)
            assert got["primaryPct"] == 60.0 and got["secondaryPct"] == 12.0
        finally:
            report.CODEX_SESSIONS_DIR, report.CODEX_ARCHIVED_SESSIONS_DIR = old_s, old_a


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

    # Claude multi-sessionKey cookie picks the last one
    assert report.normalize_claude_session("Cookie: sessionKey=old; sessionKey=sk-ant-sid-new; a=1") == "sk-ant-sid-new"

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
    assert [c["label"] for c in payload["columns"]] == ["DeepSeek", "ChatGPT"]

    # Worker NDJSON ping + plan-notifications over stdin/stdout
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "lib", "report.py"), "--worker"],
        input='{"cmd":"ping"}\n{"cmd":"plan-notifications","alerts":[],"ledger":{"sent":{}},"enabled":true,"now":100}\n',
        text=True, capture_output=True, timeout=10, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert lines[0] == {"ok": True}
    assert lines[1] == {"ok": True, "deliver": [], "ledger": {"sent": {}}}

    # WorkerContext Keychain cache thread safety & pre-pool fingerprint snapshot
    _check_worker_keychain_concurrency()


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


if __name__ == "__main__":
    sys.exit(run_all())
