#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""额度预警：判定越线项与同周期/同阈值去重计划。不写磁盘、不联网。"""

import json
import math
import os
import sys
import time

REARM_SECONDS = 30 * 60
CYCLE_SLACK_SECONDS = 300


def notifications_enabled(cfg):
    """缺省打开；仅显式布尔 False 时关闭。"""
    section = cfg.get("notifications") if isinstance(cfg, dict) else None
    if isinstance(section, dict) and isinstance(section.get("enabled"), bool):
        return section["enabled"]
    return True


def _finite_float(value):
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def threshold_token(value):
    num = _finite_float(value)
    if num is None:
        raise ValueError("bad threshold")
    rounded = round(num, 6)
    nearest = round(rounded)
    if abs(rounded - nearest) < 1e-9:
        return str(int(nearest))
    return ("%.6f" % rounded).rstrip("0").rstrip(".")


def cycle_token(value):
    """重置时刻统一归一化为秒（毫秒级时间戳自动 /1000）；非正数返回空串。"""
    if value is None or value == "":
        return ""
    num = _finite_float(value)
    if num is None:
        return str(value) if not isinstance(value, bool) else ""
    if num <= 0:
        return ""
    if num > 1e12:
        num /= 1000.0
    nearest = round(num)
    if abs(num - nearest) < 1e-6 and abs(nearest) <= 2 ** 53:
        return str(int(nearest))
    return "%.6f" % num


def same_notice(previous_fp, new_fp):
    """同一项目、级别、阈值，且重置时刻相差不超过 CYCLE_SLACK_SECONDS（严格对称）。"""
    if previous_fp == new_fp:
        return True
    old = str(previous_fp).split("|")
    new = str(new_fp).split("|")
    if len(old) != 4 or len(new) != 4 or old[:3] != new[:3]:
        return False
    a, b = _finite_float(old[3]), _finite_float(new[3])
    if a is None or b is None:
        return False
    return abs(a - b) <= CYCLE_SLACK_SECONDS


def fingerprint(alert):
    key = str(alert["key"])
    lvl = str(alert["level"])
    if not key or not lvl:
        raise ValueError("incomplete")
    cycle = alert.get("cycle")
    return "%s|%s|%s|%s" % (key, lvl, threshold_token(alert["threshold"]), "" if cycle is None else str(cycle))


def format_amount(number):
    rounded = round(float(number), 1)
    nearest = round(rounded)
    return str(int(nearest)) if abs(rounded - nearest) < 1e-9 else "%.1f" % rounded


def _usage_alert(level_fn, source, metric, key, pct, cycle, warn, danger):
    pct_val = _finite_float(pct)
    if pct_val is None:
        return None
    state = level_fn(pct_val, warn, danger)
    if state not in ("warn", "danger"):
        return None
    threshold, word = (danger, "危险") if state == "danger" else (warn, "预警")
    alert = {
        "key": key,
        "source": source,
        "metric": metric,
        "level": state,
        "value": pct_val,
        "threshold": float(threshold),
        "cycle": cycle_token(cycle),
        "title": "%s 用量达到%s" % (source, word),
        "body": "%s 已用 %s%%，达到%s阈值 %s%%。" % (metric, format_amount(pct_val), word, format_amount(threshold)),
    }
    alert["id"] = fingerprint(alert)
    return alert


def _deepseek_alert(deepseek, low_balance):
    if not isinstance(deepseek, dict) or deepseek.get("error"):
        return None
    import report
    low, unavailable = report.deepseek_balance_state(deepseek, low_balance)
    if not low and not unavailable:
        return None
    symbol = "\u00a5" if (deepseek.get("currency") or "").upper() == "CNY" else "$"
    raw_total = deepseek.get("total")
    shown = raw_total if raw_total not in (None, "") else "--"
    value = _finite_float(raw_total) or 0.0
    if unavailable and low:
        title, cycle = "DeepSeek 余额不足", "unavailable"
        body = "余额 %s%s，已低于阈值 %s，且已无法发起请求。" % (symbol, shown, format_amount(low_balance))
    elif unavailable:
        title, cycle = "DeepSeek 余额不足", "unavailable"
        body = "余额 %s%s，已无法发起请求。" % (symbol, shown)
    else:
        title, cycle = "DeepSeek 余额低于阈值", "balance"
        body = "余额 %s%s，已低于阈值 %s。" % (symbol, shown, format_amount(low_balance))
    alert = {
        "key": "deepseek.balance",
        "source": "DeepSeek",
        "metric": "余额",
        "level": "danger",
        "value": value,
        "threshold": float(low_balance),
        "cycle": cycle,
        "title": title,
        "body": body,
    }
    alert["id"] = fingerprint(alert)
    return alert


def _window_alert(level_fn, source, metric, key, window, warn, danger, require_future=False):
    if not isinstance(window, dict) or window.get("error"):
        return None
    pct_val = _finite_float(window.get("pct"))
    if pct_val is None or pct_val < 0:
        return None
    reset = _finite_float(window.get("resetsAt")) or 0.0
    if require_future and (reset <= 0 or reset <= time.time()):
        return None
    eff_fn = (lambda _p, _w, _d: "danger") if (
        require_future and (window.get("exceeded") is True or pct_val >= 100.0)
    ) else level_fn
    return _usage_alert(eff_fn, source, metric, key, pct_val, reset, warn, danger)


def collect_alerts(cfg, cursor, deepseek, codex, level_fn, claude=None, agy=None, commandcode=None):
    warn = float(cfg["thresholds"]["warn"])
    danger = float(cfg["thresholds"]["danger"])
    low_balance = float(cfg["deepseek"]["lowBalanceThreshold"])
    alerts = []

    def add(alert):
        if alert:
            alerts.append(alert)

    if isinstance(codex, dict) and not codex.get("error"):
        now_ts = time.time()
        for metric, key, p_key, r_key in (
            ("5小时额度", "codex.primary", "primaryPct", "primaryResetsAt"),
            ("周额度", "codex.secondary", "secondaryPct", "secondaryResetsAt"),
        ):
            reset = codex.get(r_key) or 0
            if codex.get(p_key) is None or not reset or reset <= now_ts:
                continue
            add(_usage_alert(level_fn, "ChatGPT", metric, key, codex[p_key], reset, warn, danger))

    if isinstance(cursor, dict):
        cycle_end = cursor.get("cycleEnd") or 0
        if cursor.get("totalPct") is not None:
            add(_usage_alert(level_fn, "Cursor", "合计", "cursor.total", cursor["totalPct"], cycle_end, warn, danger))
        add(_usage_alert(level_fn, "Cursor", "Cursor Models", "cursor.models", cursor.get("modelsPct", 0.0), cycle_end, warn, danger))
        add(_usage_alert(level_fn, "Cursor", "Others Models", "cursor.other", cursor.get("otherPct", 0.0), cycle_end, warn, danger))
        grok = cursor.get("grok")
        if isinstance(grok, dict) and grok.get("pct") is not None:
            add(_usage_alert(level_fn, "Cursor", "Grok Bot", "cursor.grok", grok["pct"], grok.get("resetsAt") or 0, warn, danger))

    if isinstance(claude, dict) and not claude.get("error"):
        add(_window_alert(level_fn, "Claude", "5小时额度", "claude.session", claude.get("session"), warn, danger))
        add(_window_alert(level_fn, "Claude", "周额度", "claude.week", claude.get("week"), warn, danger))
        for model in claude.get("models") or []:
            if isinstance(model, dict):
                add(_window_alert(level_fn, "Claude", model.get("label") or "模型", model.get("key") or "claude.model", model, warn, danger))
        add(_window_alert(level_fn, "Claude", "额外用量", "claude.extra", claude.get("extra"), warn, danger))

    if isinstance(agy, dict) and not agy.get("error"):
        for bucket in agy.get("buckets") or []:
            if isinstance(bucket, dict) and bucket.get("usedPct") is not None:
                bid = str(bucket.get("id") or "额度")
                add(_usage_alert(level_fn, "Antigravity", str(bucket.get("label") or bid), "agy." + bid, bucket["usedPct"], bucket.get("resetsAt") or 0, warn, danger))

    if isinstance(commandcode, dict) and not commandcode.get("error"):
        add(_window_alert(level_fn, "Command Code", "5小时额度", "commandcode.fiveHour", commandcode.get("fiveHour"), warn, danger, require_future=True))
        add(_window_alert(level_fn, "Command Code", "周额度", "commandcode.weekly", commandcode.get("weekly"), warn, danger, require_future=True))

    add(_deepseek_alert(deepseek, low_balance))
    return alerts


def _load_sent(ledger):
    sent = {}
    raw = ledger.get("sent") if isinstance(ledger, dict) else None
    if not isinstance(raw, dict):
        return sent
    for key, rec in raw.items():
        if isinstance(rec, dict) and rec.get("fingerprint"):
            at = _finite_float(rec.get("at"))
            sent[str(key)] = {"fingerprint": str(rec["fingerprint"]), "at": at if at is not None else 0.0}
    return sent


def plan_notifications(alerts, ledger, enabled, now, cooldown):
    """决定本轮待发通知并返回新账本（不修改入参）。时钟回拨时释放已恢复条目。"""
    sent = _load_sent(ledger)
    now_val = float(now)
    seen = set()
    deliver = []
    for alert in (alerts if isinstance(alerts, list) else []):
        if not isinstance(alert, dict):
            continue
        key = str(alert.get("key") or "")
        if not key:
            continue
        try:
            fp = fingerprint(alert)
        except Exception:
            continue
        seen.add(key)
        if not enabled:
            continue
        prev = sent.get(key)
        if prev and same_notice(prev["fingerprint"], fp):
            continue
        item = dict(alert, id=fp, key=key)
        deliver.append(item)
        sent[key] = {"fingerprint": fp, "at": now_val}

    limit = _finite_float(cooldown)
    limit = limit if (limit is not None and limit >= 0) else 0.0
    for key in list(sent):
        if key not in seen:
            elapsed = now_val - float(sent[key]["at"])
            if elapsed < 0 or elapsed >= limit:
                del sent[key]
    return deliver, {"sent": sent}


def commit_deliveries(previous, proposed, deliver_keys, delivered_keys):
    prev_sent = _load_sent(previous)
    sent = _load_sent(proposed)
    delivered = set(delivered_keys or [])
    for key in deliver_keys or []:
        key = str(key)
        if key not in delivered:
            if key in prev_sent:
                sent[key] = dict(prev_sent[key])
            else:
                sent.pop(key, None)
    return {"sent": sent}


def deliver_notifications(items, post):
    delivered = []
    for item in items:
        try:
            post(item)
        except Exception:
            continue
        delivered.append(item)
    return delivered


def cli_plan(raw):
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(payload, dict) or not isinstance(payload.get("enabled"), bool):
            raise ValueError("invalid")
        now = _finite_float(payload.get("now"))
        if now is None:
            raise ValueError("now")
        cooldown = float(payload["cooldown"]) if "cooldown" in payload else REARM_SECONDS
        deliver, new_ledger = plan_notifications(
            payload.get("alerts") or [],
            payload.get("ledger") or {"sent": {}},
            payload["enabled"],
            now,
            cooldown,
        )
        return {"ok": True, "deliver": deliver, "ledger": new_ledger}
    except Exception:
        return {"ok": False, "deliver": [], "ledger": {"sent": {}}}


def self_test():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tests_dir = os.path.join(root, "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    import test_notify
    return test_notify.run_all()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--self-test"]:
        return self_test()
    if argv == ["--plan-notifications"]:
        sys.stdout.write(json.dumps(cli_plan(sys.stdin.read()), ensure_ascii=False) + "\n")
        return 0
    sys.stderr.write("未知参数\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
