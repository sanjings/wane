#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Property tests & exhaustive FSM verification for lib/notify.py.

Covers historical bug 394fd44 (reset jitter dedup) plus counterexamples
CE1 (Cursor ms vs s cycle slack) and CE5 (clock rollback cooldown trap).
"""

import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import notify
import report
from pbt import Gen, check_exhaustive, forall


def run_all():
    # --- P1 (CE1 + 394fd44): cycle_token normalizes ms -> s & same_notice is symmetric ---
    @forall(
        "cycle_jitter_dedup_including_cursor_ms",
        Gen.ints(1_700_000_000, 1_900_000_000),
        Gen.ints(-notify.CYCLE_SLACK_SECONDS, notify.CYCLE_SLACK_SECONDS),
        Gen.floats(50.0, 100.0),
        trials=200,
    )
    def _(base_sec, jitter, pct):
        cfg = report.normalize_config({})
        c1 = {"modelsPct": pct, "otherPct": 0.0, "cycleEnd": base_sec * 1000}
        c2 = {"modelsPct": pct, "otherPct": 0.0, "cycleEnd": (base_sec + jitter) * 1000}
        a1 = notify.collect_alerts(cfg, c1, None, None, report.level)
        a2 = notify.collect_alerts(cfg, c2, None, None, report.level)
        assert len(a1) == 1 and len(a2) == 1
        d1, l1 = notify.plan_notifications(a1, {"sent": {}}, True, base_sec - 1000, 1800)
        d2, _ = notify.plan_notifications(a2, l1, True, base_sec - 940, 1800)
        assert len(d1) == 1 and d2 == [], "jitter %ds re-fired Cursor alert" % jitter
        assert notify.same_notice(a1[0]["id"], a2[0]["id"])
        assert notify.same_notice(a2[0]["id"], a1[0]["id"])

    # --- P2 (CE1 extra): same_notice rejects malformed segment counts symmetrically ---
    @forall(
        "same_notice_malformed_segments",
        Gen.text("abc|0123", min_len=0, max_len=18),
        Gen.text("abc|0123", min_len=0, max_len=18),
        trials=250,
    )
    def _(fp1, fp2):
        r1 = notify.same_notice(fp1, fp2)
        r2 = notify.same_notice(fp2, fp1)
        assert r1 == r2, "same_notice not symmetric for %r vs %r" % (fp1, fp2)
        if fp1 != fp2 and r1:
            assert len(fp1.split("|")) == 4 and len(fp2.split("|")) == 4

    # --- P3 (CE5): clock rollback never traps recovered alerts in ledger ---
    @forall(
        "clock_rollback_untraps_recovered_ledger",
        Gen.ints(10_000, 1_800_000_000),
        Gen.ints(1, 100_000),
        Gen.ints(60, 7200),
        trials=150,
    )
    def _(sent_at, rollback, cooldown):
        ledger = {"sent": {"codex.primary": {"fingerprint": "codex.primary|warn|50|999999", "at": sent_at}}}
        deliver, nxt = notify.plan_notifications([], ledger, True, sent_at - rollback, cooldown)
        assert deliver == []
        assert "codex.primary" not in nxt["sent"], "clock rollback trapped recovered key"

    # --- P4: threshold / level / cycle change fires immediately without cooldown ---
    @forall(
        "fingerprint_change_fires_immediately",
        Gen.one_of(["warn", "danger"]),
        Gen.one_of(["warn", "danger"]),
        Gen.ints(40, 90),
        Gen.ints(40, 90),
        Gen.ints(1_700_000_000, 1_700_050_000),
        Gen.ints(0, 2000),
        trials=200,
    )
    def _(lvl1, lvl2, th1, th2, cyc1, delta):
        a1 = [{"key": "codex.primary", "level": lvl1, "threshold": th1, "cycle": str(cyc1)}]
        a2 = [{"key": "codex.primary", "level": lvl2, "threshold": th2, "cycle": str(cyc1 + delta)}]
        d1, l1 = notify.plan_notifications(a1, {"sent": {}}, True, 1000, 1800)
        d2, _ = notify.plan_notifications(a2, l1, True, 1060, 1800)
        assert len(d1) == 1
        same = (lvl1 == lvl2 and th1 == th2 and delta <= notify.CYCLE_SLACK_SECONDS)
        assert (len(d2) == 0) == same

    # --- P5: commit_deliveries atomicity under partial delivery failure ---
    @forall(
        "commit_deliveries_partial_failure",
        Gen.lists(Gen.one_of(["a", "b", "c", "d"]), min_len=1, max_len=4),
        Gen.lists(Gen.bools(), min_len=4, max_len=4),
        Gen.lists(Gen.bools(), min_len=4, max_len=4),
        trials=200,
    )
    def _(keys, had_prev, succeeded):
        uniq = list(dict.fromkeys(keys))
        prev = {
            "sent": {
                k: {"fingerprint": "%s|warn|50|1000" % k, "at": 100.0}
                for i, k in enumerate(uniq) if had_prev[i % 4]
            }
        }
        alerts = [{"key": k, "level": "danger", "threshold": 80, "cycle": "1000"} for k in uniq]
        deliver, proposed = notify.plan_notifications(alerts, prev, True, 200.0, 1800)
        delivered_keys = [item["key"] for i, item in enumerate(deliver) if succeeded[i % 4]]
        committed = notify.commit_deliveries(prev, proposed, [x["key"] for x in deliver], delivered_keys)
        for item in deliver:
            k = item["key"]
            if k in delivered_keys:
                assert committed["sent"][k]["fingerprint"] == item["id"]
            elif k in prev["sent"]:
                assert committed["sent"][k] == prev["sent"][k]
            else:
                assert k not in committed["sent"]

    # --- P6: Exhaustive FSM check of plan_notifications ---
    states_checked = check_exhaustive(
        "notify_plan_fsm",
        [
            [False, True],                       # enabled
            ["none", "same", "diff_lvl", "diff_cycle_near", "diff_cycle_far"],  # alert relation
            ["empty", "has_prev"],               # prior ledger
            ["within", "at_edge", "rollback"],   # elapsed vs cooldown
        ],
        _check_notify_fsm_state,
    )

    # --- P7: All provider alert collection + DeepSeek state + CommandCode expired/exceeded ---
    _check_provider_collectors()

    # --- P8: CLI contract (direct sys.executable, fast) ---
    _check_cli_contract()

    sys.stdout.write("notify self-test ok (exhaustive=%d states)\n" % states_checked)
    return 0


def _check_notify_fsm_state(enabled, relation, prior, elapsed):
    prev_fp = "k|warn|50|10000"
    sent_at = 5000.0
    cooldown = 1800.0
    now = {"within": sent_at + 60, "at_edge": sent_at + cooldown, "rollback": sent_at - 60}[elapsed]
    ledger = {"sent": {"k": {"fingerprint": prev_fp, "at": sent_at}}} if prior == "has_prev" else {"sent": {}}
    alert_map = {
        "none": [],
        "same": [{"key": "k", "level": "warn", "threshold": 50, "cycle": "10000"}],
        "diff_lvl": [{"key": "k", "level": "danger", "threshold": 80, "cycle": "10000"}],
        "diff_cycle_near": [{"key": "k", "level": "warn", "threshold": 50, "cycle": "10250"}],
        "diff_cycle_far": [{"key": "k", "level": "warn", "threshold": 50, "cycle": "10500"}],
    }
    deliver, nxt = notify.plan_notifications(alert_map[relation], ledger, enabled, now, cooldown)
    if not enabled:
        assert deliver == []
        # Disabled must never add new keys to sent
        if prior == "empty":
            assert nxt["sent"] == {}
    elif relation == "none":
        assert deliver == []
        if prior == "has_prev":
            expect_kept = (elapsed == "within")
            assert ("k" in nxt["sent"]) == expect_kept
    else:
        should_skip = (prior == "has_prev" and relation in ("same", "diff_cycle_near"))
        assert (len(deliver) == 0) == should_skip
        assert "k" in nxt["sent"]


def _check_provider_collectors():
    cfg = report.normalize_config({"thresholds": {"warn": 50, "danger": 80}, "deepseek": {"lowBalanceThreshold": 20}})
    assert notify.notifications_enabled({}) is True
    assert notify.notifications_enabled({"notifications": {"enabled": False}}) is False
    assert notify.notifications_enabled({"notifications": {"enabled": "false"}}) is True

    future = 4_000_000_000
    past = 1_000_000_000
    codex = {"primaryPct": 55, "primaryResetsAt": future, "secondaryPct": 85, "secondaryResetsAt": future}
    cursor = {"totalPct": 82, "modelsPct": 50, "otherPct": 10, "cycleEnd": future * 1000, "grok": {"pct": 90, "resetsAt": future}}
    claude = {
        "session": {"pct": 60, "resetsAt": future},
        "week": {"pct": 10, "resetsAt": future},
        "models": [{"label": "Opus", "pct": 81, "resetsAt": future, "key": "claude.model.opus"}],
        "extra": {"pct": 51, "resetsAt": future},
    }
    agy = {"buckets": [{"id": "gemini-5h", "label": "Gemini 5h", "usedPct": 88, "resetsAt": future}]}
    cc = {
        "fiveHour": {"pct": 40, "resetsAt": future, "exceeded": True},
        "weekly": {"pct": 95, "resetsAt": past, "exceeded": False},  # expired -> ignored
    }
    ds_low = {"total": "10", "currency": "CNY", "available": True}
    ds_unavail = {"total": "10", "currency": "CNY", "available": False}

    alerts = notify.collect_alerts(cfg, cursor, ds_low, codex, report.level, claude, agy, cc)
    keys = {a["key"]: a for a in alerts}
    for k in ("codex.primary", "codex.secondary", "cursor.total", "cursor.models", "cursor.grok",
              "claude.session", "claude.model.opus", "claude.extra", "agy.gemini-5h",
              "commandcode.fiveHour", "deepseek.balance"):
        assert k in keys, "missing alert %s" % k
    assert "cursor.other" not in keys and "commandcode.weekly" not in keys
    assert keys["commandcode.fiveHour"]["level"] == "danger"
    assert keys["deepseek.balance"]["cycle"] == "balance"

    # DeepSeek transitioning from low -> unavailable changes cycle so it fires again
    a_unavail = notify.collect_alerts(cfg, None, ds_unavail, None, report.level)
    assert a_unavail[0]["cycle"] == "unavailable"
    assert a_unavail[0]["id"] != keys["deepseek.balance"]["id"]

    # Partial failure in deliver_notifications does not block later items
    seen = []
    def flaky(item):
        seen.append(item["key"])
        if item["key"] == "codex.primary":
            raise RuntimeError("denied")
    delivered = notify.deliver_notifications([keys["codex.primary"], keys["cursor.models"]], flaky)
    assert [x["key"] for x in delivered] == ["cursor.models"] and len(seen) == 2


def _check_cli_contract():
    assert notify.cli_plan("bad")["ok"] is False
    assert notify.cli_plan(json.dumps({"alerts": [], "now": 1}))["ok"] is False
    raw = json.dumps({
        "alerts": [{"key": "codex.primary", "level": "warn", "threshold": 50, "cycle": "999", "title": "ChatGPT"}],
        "ledger": {"sent": {}},
        "enabled": True,
        "now": 100,
    })
    proc = subprocess.run(
        [sys.executable, os.path.join(ROOT, "lib", "notify.py"), "--plan-notifications"],
        input=raw, text=True, capture_output=True, timeout=10, check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["ok"] is True and len(out["deliver"]) == 1


if __name__ == "__main__":
    sys.exit(run_all())
