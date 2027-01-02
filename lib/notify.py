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
EXHAUSTED_MAX_AGE_SECONDS = 86400
VALID_DEPLETE_LEAD_MINUTES = (15, 30, 60)
NOTIFICATION_DEFAULTS = {
    "enabled": True,
    "deplete": True,
    "depleteLeadMinutes": 30,
    "resetRecovery": True,
    "authExpired": True,
}
SOURCE_LABELS = {
    "codex": "ChatGPT",
    "claude": "Claude",
    "cursor": "Cursor",
    "deepseek": "DeepSeek",
    "agy": "Antigravity",
    "commandcode": "Command Code",
}


def normalize_lead_minutes(value):
    num = _finite_float(value)
    if num is None or num != int(num):
        return 30
    value_int = int(num)
    return value_int if value_int in VALID_DEPLETE_LEAD_MINUTES else 30


def notification_settings(cfg):
    section = cfg.get("notifications") if isinstance(cfg, dict) else None
    section = section if isinstance(section, dict) else {}

    def flag(key):
        value = section.get(key)
        return value if isinstance(value, bool) else NOTIFICATION_DEFAULTS[key]

    return {
        "enabled": flag("enabled"),
        "deplete": flag("deplete"),
        "depleteLeadMinutes": normalize_lead_minutes(section.get("depleteLeadMinutes")),
        "resetRecovery": flag("resetRecovery"),
        "authExpired": flag("authExpired"),
    }


def notifications_enabled(cfg):
    """缺省打开；仅显式布尔 False 时关闭。"""
    return notification_settings(cfg)["enabled"]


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


def _format_eta(seconds):
    mins = max(1, int(math.ceil(float(seconds) / 60.0)))
    if mins >= 60:
        hours, rest = divmod(mins, 60)
        return ("%d 小时 %d 分钟" % (hours, rest)) if rest else ("%d 小时" % hours)
    return "%d 分钟" % mins


def _valid_source_data(data):
    return isinstance(data, dict) and not data.get("error")


def _deplete_summary(trends, source, series_key, lead_seconds):
    src = trends.get(source) if isinstance(trends, dict) else None
    summary = src.get(series_key) if isinstance(src, dict) else None
    if not isinstance(summary, dict) or summary.get("status") != "deplete":
        return None
    seconds = _finite_float(summary.get("secondsToExhaust"))
    if seconds is None or not (0 < seconds <= lead_seconds):
        return None
    if summary.get("kind") == "percent":
        latest = _finite_float(summary.get("latest"))
        if latest is None or latest >= 100.0:
            return None
    return summary, seconds


def _deplete_alert(source, metric, base_key, value, cycle, seconds, lead_minutes, balance=False, currency=None):
    if balance:
        symbol = "\u00a5" if (currency or "").upper() == "CNY" else "$"
        shown = value if value not in (None, "") else "--"
        title = "%s 余额即将耗尽" % source
        body = "余额 %s%s，按当前速度预计还能用 %s，请及时充值。" % (symbol, shown, _format_eta(seconds))
        value_num = _finite_float(value) or 0.0
    else:
        title = "%s 额度即将耗尽" % source
        body = "%s 已用 %s%%，按当前速度预计还能用 %s。" % (
            metric, format_amount(value if value is not None else 0.0), _format_eta(seconds))
        value_num = _finite_float(value) or 0.0
    alert = {
        "key": base_key + ".deplete",
        "source": source,
        "metric": metric,
        "level": "deplete",
        "value": value_num,
        "threshold": float(lead_minutes),
        "cycle": cycle_token(cycle),
        "title": title,
        "body": body,
    }
    alert["id"] = fingerprint(alert)
    return alert


def _collect_deplete_alerts(cfg, cursor, deepseek, codex, claude, agy, commandcode, trends, lead_minutes):
    import report
    if not isinstance(trends, dict):
        return []
    lead_seconds = float(lead_minutes) * 60.0
    alerts = []

    def add(source_label, metric, base_key, pct, cycle, series_key, trend_source, balance=False, currency=None, value=None):
        found = _deplete_summary(trends, trend_source, series_key, lead_seconds)
        if not found:
            return
        summary, seconds = found
        raw_value = summary.get("latest") if balance else pct
        if balance and value is not None:
            raw_value = value
        alerts.append(_deplete_alert(
            source_label, metric, base_key, raw_value, cycle, seconds, lead_minutes,
            balance=balance, currency=currency))

    if _valid_source_data(codex):
        for metric, base_key, series_key, p_key, r_key in (
            ("5小时额度", "codex.primary", "primary", "primaryPct", "primaryResetsAt"),
            ("周额度", "codex.secondary", "secondary", "secondaryPct", "secondaryResetsAt"),
        ):
            pct = _finite_float(codex.get(p_key))
            if pct is None:
                continue
            add("ChatGPT", metric, base_key, pct, codex.get(r_key) or 0, series_key, "codex")

    if _valid_source_data(cursor):
        cycle_end = cursor.get("cycleEnd") or 0
        for metric, base_key, series_key, p_key in (
            ("合计", "cursor.total", "total", "totalPct"),
            ("Cursor Models", "cursor.models", "models", "modelsPct"),
            ("Others Models", "cursor.other", "other", "otherPct"),
        ):
            pct = _finite_float(cursor.get(p_key))
            if pct is None:
                continue
            add("Cursor", metric, base_key, pct, cycle_end, series_key, "cursor")
        grok = cursor.get("grok")
        if isinstance(grok, dict):
            pct = _finite_float(grok.get("pct"))
            if pct is not None:
                add("Cursor", "Grok Bot", "cursor.grok", pct, grok.get("resetsAt") or 0, "grok", "cursor")

    if _valid_source_data(claude):
        for metric, base_key, series_key in (
            ("5小时额度", "claude.session", "session"),
            ("周额度", "claude.week", "week"),
            ("额外用量", "claude.extra", "extra"),
        ):
            window = claude.get(series_key)
            if not isinstance(window, dict):
                continue
            pct = _finite_float(window.get("pct"))
            if pct is not None:
                add("Claude", metric, base_key, pct, window.get("resetsAt") or 0, series_key, "claude")
        for model in claude.get("models") or []:
            if not isinstance(model, dict):
                continue
            pct = _finite_float(model.get("pct"))
            if pct is None:
                continue
            add("Claude", model.get("label") or "模型", model.get("key") or "claude.model",
                pct, model.get("resetsAt") or 0, report._claude_model_series_key(model), "claude")

    if _valid_source_data(agy):
        for bucket in agy.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            pct = _finite_float(bucket.get("usedPct"))
            if pct is None:
                continue
            bid = str(bucket.get("id") or "额度")
            add("Antigravity", str(bucket.get("label") or bid), "agy." + bid,
                pct, bucket.get("resetsAt") or 0, report._agy_bucket_series_key(bucket), "agy")

    if _valid_source_data(commandcode):
        now_val = time.time()
        for key, label in report.COMMANDCODE_WINDOWS:
            window = report.commandcode_active_window(commandcode.get(key), now_val)
            if window is None:
                continue
            add("Command Code", label, "commandcode." + key, window["pct"],
                window.get("resetsAt") or 0, key, "commandcode")

    if _valid_source_data(deepseek):
        found = _deplete_summary(trends, "deepseek", "balance", lead_seconds)
        if found:
            summary, seconds = found
            total = deepseek.get("total")
            value = _finite_float(summary.get("latest"))
            if value is None:
                value = _finite_float(total)
            alerts.append(_deplete_alert(
                "DeepSeek", "余额", "deepseek.balance", value, 0, seconds, lead_minutes,
                balance=True, currency=deepseek.get("currency")))
    return alerts


def _paused_cycle(guard):
    for key in ("pausedAt", "attempt", "ts"):
        value = _finite_float(guard.get(key))
        if value is not None:
            return str(int(value))
    return ""


def _auth_alert(source_key, status, cycle):
    label = SOURCE_LABELS.get(source_key, source_key)
    alert = {
        "key": source_key + ".auth",
        "source": label,
        "metric": "登录",
        "level": "auth",
        "value": float(status or 0),
        "threshold": float(status or 0),
        "cycle": str(cycle or ""),
        "title": "%s 登录已过期" % label,
        "body": "请重新登录或更新凭据，额度会恢复更新。",
    }
    alert["id"] = fingerprint(alert)
    return alert


def collect_auth_alerts(cfg, guardrails, credentials, agy_last_success_at):
    import report
    settings = notification_settings(cfg)
    if not settings["authExpired"]:
        return []
    guardrails = guardrails if isinstance(guardrails, dict) else {}
    credentials = credentials if isinstance(credentials, dict) else {}
    out = []
    for key in ("codex", "claude", "cursor", "deepseek", "agy", "commandcode"):
        if not any(report.source_places(cfg, key, default=(key not in ("agy", "commandcode")))):
            continue
        entry = guardrails.get(key) if isinstance(guardrails.get(key), dict) else {}
        if key == "codex":
            paused = entry.get("paused")
            if isinstance(paused, str) and paused.strip() and entry.get("hadSuccess") is True:
                out.append(_auth_alert(key, 0, _paused_cycle(entry)))
            continue
        if key == "agy":
            paused = entry.get("paused")
            success_at = _finite_float(agy_last_success_at)
            if isinstance(paused, str) and paused.strip() and success_at is not None and success_at > 0:
                out.append(_auth_alert(key, 0, _paused_cycle(entry)))
            continue
        circuit = entry.get("circuit") if isinstance(entry.get("circuit"), dict) else None
        if circuit is None:
            continue
        status = circuit.get("status")
        if isinstance(status, bool) or status not in (401, 403):
            continue
        cid = circuit.get("credId")
        if not isinstance(cid, str) or not cid:
            continue
        cred_entry = credentials.get(key) if isinstance(credentials.get(key), dict) else None
        if cred_entry is not None:
            cred_status = cred_entry.get("status")
            if cred_status not in ("configured", "invalid"):
                continue
        out.append(_auth_alert(key, status, cid[:12]))
    return out


def collect_alerts(cfg, cursor, deepseek, codex, level_fn, claude=None, agy=None, commandcode=None,
                   trends=None, guardrails=None, credentials=None, agy_last_success_at=None):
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
    settings = notification_settings(cfg)
    if settings["deplete"]:
        alerts.extend(_collect_deplete_alerts(
            cfg, cursor, deepseek, codex, claude, agy, commandcode, trends, settings["depleteLeadMinutes"]))
    if guardrails is not None or credentials is not None or agy_last_success_at is not None:
        alerts.extend(collect_auth_alerts(cfg, guardrails, credentials, agy_last_success_at))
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


def _load_exhausted(ledger):
    exhausted = {}
    raw = ledger.get("exhausted") if isinstance(ledger, dict) else None
    if not isinstance(raw, dict):
        return exhausted
    for key, rec in raw.items():
        if not isinstance(rec, dict):
            continue
        cycle_raw = rec.get("cycle")
        cycle = "" if cycle_raw in (None, "") else cycle_token(cycle_raw)
        at = _finite_float(rec.get("at"))
        exhausted[str(key)] = {"cycle": cycle, "at": at if at is not None else 0.0}
    return exhausted


def _cycle_close(left, right):
    if str(left) == str(right):
        return True
    a = _finite_float(cycle_token(left)) if left not in (None, "") else None
    b = _finite_float(cycle_token(right)) if right not in (None, "") else None
    if a is None or b is None:
        return False
    return abs(a - b) <= CYCLE_SLACK_SECONDS


def _recovered_alert(base_key, source, metric, pct, cycle):
    label = source if source else "额度"
    alert = {
        "key": base_key + ".recovered",
        "source": source,
        "metric": metric,
        "level": "recovered",
        "value": pct,
        "threshold": 0.0,
        "cycle": cycle,
        "title": "%s 额度已恢复" % label,
        "body": "%s 的新周期额度已恢复可用（已用 %s%%）。" % (metric, format_amount(pct)),
    }
    alert["id"] = fingerprint(alert)
    return alert


def plan_notifications(alerts, ledger, enabled, now, cooldown, windows=None, reset_recovery=True):
    """决定本轮待发通知并返回新账本（不修改入参）。时钟回拨时释放已恢复条目。"""
    sent = _load_sent(ledger)
    exhausted = _load_exhausted(ledger)
    now_val = float(now)
    enabled = bool(enabled)
    if not enabled or not reset_recovery:
        exhausted = {}
    normalized = []
    seen = set()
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
        normalized.append((alert, key, fp))

    deliver = []
    if enabled:
        entries_by_key = {}
        for alert, key, fp in normalized:
            entries_by_key.setdefault(key, []).append((alert, fp))

        def deliverable(key, fp):
            prev = sent.get(key)
            return not (prev and same_notice(prev["fingerprint"], fp))

        paired_static = {}
        suppressed_static = set()
        for alert, key, fp in normalized:
            if alert.get("level") != "deplete" or not key.endswith(".deplete"):
                continue
            base = key[:-len(".deplete")]
            if not base or not deliverable(key, fp):
                continue
            for static_alert, static_fp in entries_by_key.get(base) or []:
                if static_alert.get("level") not in ("warn", "danger"):
                    continue
                if _finite_float(static_alert.get("threshold")) is None:
                    continue
                if not _cycle_close(alert.get("cycle"), static_alert.get("cycle")):
                    continue
                if deliverable(base, static_fp):
                    paired_static[key] = (base, static_fp)
                    suppressed_static.add(base)
                break

        for alert, key, fp in normalized:
            if key in suppressed_static:
                continue
            prev = sent.get(key)
            if prev and same_notice(prev["fingerprint"], fp):
                continue
            item = dict(alert, id=fp, key=key)
            pair = paired_static.get(key)
            if pair:
                base, static_fp = pair
                item["companionKeys"] = [base]
                sent[base] = {"fingerprint": static_fp, "at": now_val}
            deliver.append(item)
            sent[key] = {"fingerprint": fp, "at": now_val}

    limit = _finite_float(cooldown)
    limit = limit if (limit is not None and limit >= 0) else 0.0
    for key in list(sent):
        if key not in seen:
            elapsed = now_val - float(sent[key]["at"])
            if elapsed < 0 or elapsed >= limit:
                del sent[key]

    if enabled and reset_recovery and isinstance(windows, list):
        for key in list(exhausted):
            rec = exhausted[key]
            at = rec["at"]
            if at > now_val or (now_val - at) > EXHAUSTED_MAX_AGE_SECONDS:
                del exhausted[key]
        for window in windows:
            if not isinstance(window, dict):
                continue
            base = window.get("key") or window.get("baseKey")
            if not isinstance(base, str) or not base:
                continue
            pct = _finite_float(window.get("pct"))
            if pct is None:
                continue
            exceeded = window.get("exceeded") is True
            raw_cycle = window.get("cycle")
            if raw_cycle in (None, ""):
                raw_cycle = window.get("resetsAt")
            ctoken = "" if raw_cycle in (None, "") else cycle_token(raw_cycle)
            if pct >= 100.0 or exceeded:
                exhausted[base] = {"cycle": ctoken, "at": now_val}
                continue
            old = exhausted.get(base)
            if not old:
                continue
            old_cycle = _finite_float(old["cycle"]) if old["cycle"] else None
            new_cycle = _finite_float(ctoken) if ctoken else None
            if new_cycle is not None and old_cycle is not None:
                recovered = (new_cycle - old_cycle) > CYCLE_SLACK_SECONDS
            elif new_cycle is None and old_cycle is not None:
                recovered = now_val >= old_cycle
            else:
                recovered = False
            if not recovered:
                continue
            alert = _recovered_alert(
                base, str(window.get("source") or ""), str(window.get("metric") or "额度"), pct, ctoken)
            key = alert["key"]
            prev = sent.get(key)
            if not (prev and same_notice(prev["fingerprint"], alert["id"])):
                deliver.append(alert)
                sent[key] = {"fingerprint": alert["id"], "at": now_val}
            exhausted.pop(base, None)

    new_ledger = {"sent": sent, "exhausted": exhausted}
    if isinstance(ledger, dict) and "permission" in ledger:
        new_ledger["permission"] = ledger["permission"]
    return deliver, new_ledger


def commit_deliveries(previous, proposed, deliver_keys, delivered_keys, items=None):
    prev_sent = _load_sent(previous)
    sent = _load_sent(proposed)
    prev_exhausted = _load_exhausted(previous)
    exhausted = _load_exhausted(proposed)
    delivered = set(delivered_keys or [])
    by_key = {}
    for item in items or []:
        if isinstance(item, dict) and item.get("key"):
            by_key[str(item["key"])] = item

    def revert_sent(key):
        if key in prev_sent:
            sent[key] = dict(prev_sent[key])
        else:
            sent.pop(key, None)

    for original in deliver_keys or []:
        key = str(original)
        if key in delivered:
            continue
        revert_sent(key)
        item = by_key.get(key)
        for companion in (item.get("companionKeys") if isinstance(item, dict) else None) or []:
            if isinstance(companion, str) and companion:
                revert_sent(companion)
        if key.endswith(".recovered"):
            base = key[:-len(".recovered")]
            if base in prev_exhausted:
                exhausted[base] = dict(prev_exhausted[base])
            else:
                exhausted.pop(base, None)
    out = {"sent": sent, "exhausted": exhausted}
    if isinstance(proposed, dict) and "permission" in proposed:
        out["permission"] = proposed["permission"]
    return out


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
        windows = payload.get("windows") if "windows" in payload else payload.get("notifyWindows")
        reset_raw = payload.get("resetRecovery", payload.get("notifyResetRecovery", True))
        reset_recovery = reset_raw if isinstance(reset_raw, bool) else True
        deliver, new_ledger = plan_notifications(
            payload.get("alerts") or [],
            payload.get("ledger") or {"sent": {}},
            payload["enabled"],
            now,
            cooldown,
            windows=windows,
            reset_recovery=reset_recovery,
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
