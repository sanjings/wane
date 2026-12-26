#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wane 额度采集、缓存风控、趋势计算与结构化输出（支持单次 --json 与常驻 --worker）。"""

import base64
import hashlib
import json
import math
import os
import re
import select
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

HOME = os.path.expanduser("~")
BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE_DIR = os.path.join(BASE_DIR, "cache")
CONFIG_PATH = os.path.join(BASE_DIR, "config.json")
STATE_PATH = os.path.join(CACHE_DIR, "state.json")
CODEX_INDEX_PATH = os.path.join(CACHE_DIR, "codex-index.json")
HISTORY_DIR = os.path.join(CACHE_DIR, "history")

CURSOR_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
CURSOR_GROK_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetSandUsageStatus"
CURSOR_TOKEN_SERVICE = "cursor-access-token"
CURSOR_DB = os.path.join(HOME, "Library", "Application Support", "Cursor", "User", "globalStorage", "state.vscdb")
PLAN_NAMES = {"free": "Cursor Free", "pro": "Cursor Pro", "pro_plus": "Cursor Pro+", "ultra": "Cursor Ultra", "team": "Cursor Team"}
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
CLAUDE_ORGS_URL = "https://claude.ai/api/organizations"
CLAUDE_USAGE_URL = "https://claude.ai/api/organizations/%s/usage"
CLAUDE_KEYCHAIN_SERVICE = "claude-session-key"
CLAUDE_SESSION_PREFIX = "sk-ant-sid"
COMMANDCODE_BASE_URL = "https://api.commandcode.ai"
COMMANDCODE_CREDITS_URL = COMMANDCODE_BASE_URL + "/v1/billing/credits"
COMMANDCODE_SUBSCRIPTIONS_URL = COMMANDCODE_BASE_URL + "/v1/billing/subscriptions"
COMMANDCODE_USER_AGENT = "Wane/0.4.1"
COMMANDCODE_KEYCHAIN_SERVICE = "commandcode-api-key"
COMMANDCODE_PLAN_MONTHLY_CREDITS = {
    "individual-go": 10.0, "individual-go-v1": 10.0, "individual-goat": 70.0,
    "individual-pro": 30.0, "individual-pro-v1": 80.0, "individual-provider": 15.0,
    "individual-max": 150.0, "individual-ultra": 300.0, "teams-pro": 40.0,
}
COMMANDCODE_WINDOWS = (("fiveHour", "5小时额度"), ("weekly", "周额度"))
SOURCE_ORDER_DEFAULT = ("codex", "claude", "agy", "cursor", "deepseek", "commandcode")
CODEX_SESSIONS_DIR = os.path.join(HOME, ".codex", "sessions")
CODEX_ARCHIVED_SESSIONS_DIR = os.path.join(HOME, ".codex", "archived_sessions")
CODEX_RESET_JITTER_SECONDS = 120
AGY_TIMEOUT = 30
AGY_LABELS = (
    ("gemini-5h", "Gemini 5h"), ("gemini-weekly", "Gemini 7d"),
    ("gemini-argon-wtu-weekly", "Argon 7d"), ("3p-5h", "Claude 5h"), ("3p-weekly", "Claude 7d"),
)
AGY_SETUP_HINT = "需要本机已安装并登录的官方 Antigravity"

FETCH_CACHE_DEFAULT_SECONDS = 300
FETCH_CACHE_MIN_SECONDS = 60
BACKOFF_BASE_SECONDS = 15 * 60
BACKOFF_MAX_SECONDS = 60 * 60
MANUAL_THROTTLE_SECONDS = 10

DEFAULT_CONFIG = {
    "cursor": {"enabled": True},
    "deepseek": {"enabled": True, "keychainService": "deepseek-api-key", "lowBalanceThreshold": 20.0},
    "codex": {"enabled": True},
    "claude": {"enabled": True, "keychainService": CLAUDE_KEYCHAIN_SERVICE},
    "agy": {"enabled": False},
    "commandcode": {"enabled": False, "menu": False, "detail": False, "keychainService": COMMANDCODE_KEYCHAIN_SERVICE},
    "display": {"cacheSeconds": {"fetch": FETCH_CACHE_DEFAULT_SECONDS, "local": 20}, "showBars": True, "barWidth": 8, "sourceOrder": list(SOURCE_ORDER_DEFAULT)},
    "thresholds": {"warn": 50.0, "danger": 80.0},
    "notifications": {"enabled": True},
}
COLOR = {"ok": "#0969DA", "warn": "#FFA500", "danger": "#FF1111", "muted": "#888780", "title": "#444441"}
LABEL_TAB = 15
PERCENT_RIGHT = 168
METER_CELL_PT = 14

HISTORY_VERSION = 1
HISTORY_SOURCES = SOURCE_ORDER_DEFAULT
HISTORY_RETENTION_SECONDS = 7 * 24 * 3600
HISTORY_MAX_POINTS_PER_SERIES = 240
HISTORY_MAX_SERIES_PER_SOURCE = 32
HISTORY_RESET_SLACK_SECONDS = 300
HISTORY_MIN_SAMPLES = 2
HISTORY_MIN_SPAN_SECONDS = 5 * 60
HISTORY_RATE_WINDOW_SECONDS = 60 * 60
HISTORY_CHART_POINTS = 24

_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})?$")
_CLAUDE_SESSION_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
_HEX_DASH = frozenset("0123456789abcdefABCDEF-")
_AGY_LABEL_MAP = dict(AGY_LABELS)


# --------------------------------------------------------------------------
# 基础工具、时间与配置
# --------------------------------------------------------------------------

def _finite_number(value):
    if isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _num_or_default(value, default, minimum=None, as_int=False):
    num = _finite_number(value)
    if num is None:
        return default
    if minimum is not None and num < minimum:
        num = float(minimum)
    if as_int:
        return int(num)
    return int(num) if num.is_integer() else num


def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        out[k] = deep_merge(out[k], v) if (isinstance(v, dict) and isinstance(out.get(k), dict)) else v
    return out


def clamp_fetch_cache_seconds(value):
    return _num_or_default(value, FETCH_CACHE_DEFAULT_SECONDS, minimum=FETCH_CACHE_MIN_SECONDS)


def normalize_source_order(raw):
    ordered = []
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, str) and item in SOURCE_ORDER_DEFAULT and item not in ordered:
                ordered.append(item)
    for item in SOURCE_ORDER_DEFAULT:
        if item not in ordered:
            ordered.append(item)
    return ordered


def source_order(cfg):
    display = cfg.get("display") if isinstance(cfg, dict) else None
    return normalize_source_order(display.get("sourceOrder") if isinstance(display, dict) else None)


def source_places(cfg, key, default=True):
    section = cfg.get(key) if isinstance(cfg, dict) else None
    if not isinstance(section, dict):
        section = {}
    fallback = bool(section["enabled"]) if "enabled" in section else default
    menu = bool(section["menu"]) if "menu" in section else fallback
    detail = bool(section["detail"]) if "detail" in section else fallback
    return menu, detail


def normalize_config(user_cfg):
    cfg = deep_merge(DEFAULT_CONFIG, user_cfg if isinstance(user_cfg, dict) else {})
    display = cfg["display"] if isinstance(cfg.get("display"), dict) else dict(DEFAULT_CONFIG["display"])
    cfg["display"] = display
    cache = display["cacheSeconds"] if isinstance(display.get("cacheSeconds"), dict) else dict(DEFAULT_CONFIG["display"]["cacheSeconds"])
    display["cacheSeconds"] = cache
    cache["fetch"] = clamp_fetch_cache_seconds(cache.get("fetch"))
    cache["local"] = _num_or_default(cache.get("local"), 20, minimum=0)
    display["barWidth"] = _num_or_default(display.get("barWidth"), 8, minimum=0, as_int=True)
    display["showBars"] = bool(display.get("showBars", True))
    raw_order = display.get("sourceOrder")
    display["sourceOrder"] = normalize_source_order(raw_order) if raw_order is not None else list(SOURCE_ORDER_DEFAULT)

    thresholds = cfg["thresholds"] if isinstance(cfg.get("thresholds"), dict) else dict(DEFAULT_CONFIG["thresholds"])
    cfg["thresholds"] = thresholds
    warn = _num_or_default(thresholds.get("warn"), 50.0)
    danger = _num_or_default(thresholds.get("danger"), 80.0)
    if warn > danger:
        warn = danger
    thresholds["warn"], thresholds["danger"] = warn, danger

    ds = cfg["deepseek"] if isinstance(cfg.get("deepseek"), dict) else dict(DEFAULT_CONFIG["deepseek"])
    cfg["deepseek"] = ds
    ds["lowBalanceThreshold"] = _num_or_default(ds.get("lowBalanceThreshold"), 20.0, minimum=0.0)
    if not isinstance(ds.get("keychainService"), str) or not ds["keychainService"].strip():
        ds["keychainService"] = "deepseek-api-key"
    return cfg


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as handle:
            user_cfg = json.load(handle)
    except Exception:
        user_cfg = {}
    return normalize_config(user_cfg)


def _load_json_dict(path):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _atomic_write_json(path, data, **dump_kw):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = "%s.%d.tmp" % (path, os.getpid())
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, **dump_kw)
        os.replace(tmp, path)
    except Exception:
        pass


def load_state():
    return _load_json_dict(STATE_PATH)


def save_state(state):
    _atomic_write_json(STATE_PATH, state)


def _parse_iso_epoch(text, require_tz=False):
    """RFC 3339 / ISO-8601 解析（兼容 Python 3.9，支持任意位数小数秒与大小写 z）。"""
    if not isinstance(text, str):
        return None
    m = _ISO_RE.match(text.strip())
    if not m:
        return None
    date_part, time_part, frac, tz_part = m.groups()
    if require_tz and not tz_part:
        return None
    iso = date_part + "T" + time_part
    if frac:
        iso += "." + frac[:6].ljust(6, "0")
    if tz_part:
        if tz_part in ("Z", "z"):
            iso += "+00:00"
        elif len(tz_part) == 5:
            iso += tz_part[:3] + ":" + tz_part[3:]
        else:
            iso += tz_part
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        return None


def parse_time(value):
    if value is None or value == "":
        return 0
    num = _finite_number(value)
    if num is not None:
        return num / 1000.0 if num > 1e12 else num
    ep = _parse_iso_epoch(str(value), require_tz=False)
    return ep if ep is not None else 0


def _epoch_from_iso(ts):
    return _parse_iso_epoch(ts, require_tz=False)


# --------------------------------------------------------------------------
# 网络与 Keychain
# --------------------------------------------------------------------------

class HttpStatusError(RuntimeError):
    def __init__(self, status, message=None, retry_after=None):
        super().__init__(message or ("HTTP %s" % status))
        self.status = status
        self.retry_after = retry_after


class CredentialError(RuntimeError):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def http_json(url, method="GET", headers=None, payload=None, timeout=12):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        raise HttpStatusError(exc.code, retry_after=retry_after)
    except urllib.error.URLError as exc:
        raise RuntimeError("网络不可达（%s）" % exc.reason)
    return json.loads(raw)


def cred_id(secret):
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def current_cred_id(reader):
    try:
        return cred_id(reader())
    except (CredentialError, RuntimeError):
        return None


def normalize_token(raw):
    text = (raw or "").strip().strip('"').strip("'").strip()
    marker = text.lower().rfind("bearer ")
    if marker >= 0:
        text = text[marker + len("bearer "):].strip().strip('"').strip("'")
    parts = text.split()
    return parts[0] if parts else ""


def read_keychain_secret(service):
    try:
        res = subprocess.run(["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True, timeout=8)
    except Exception as exc:
        raise CredentialError("无法调用 Keychain（%s）" % exc)
    if res.returncode != 0:
        raise CredentialError("未配置密钥")
    key = (res.stdout or "").strip()
    if not key:
        raise CredentialError("密钥为空")
    return key


def store_keychain(service, secret, account=None):
    import pty
    account = account or os.environ.get("USER") or ""
    secret = (secret or "").strip("\r\n")
    if not account:
        raise RuntimeError("无法确定当前用户")
    if not secret:
        raise RuntimeError("没有内容")
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        ["/usr/bin/security", "add-generic-password", "-U", "-s", service, "-a", account, "-w"],
        stdin=slave, stdout=slave, stderr=slave, close_fds=True,
    )
    os.close(slave)
    blob = (secret + "\n").encode("utf-8")
    try:
        os.write(master, blob)
        os.write(master, blob)
        deadline = time.time() + 8
        while time.time() < deadline and proc.poll() is None:
            ready, _, _ = select.select([master], [], [], 0.2)
            if ready:
                try:
                    os.read(master, 4096)
                except OSError:
                    break
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=2)
            raise RuntimeError("写入 Keychain 超时")
    finally:
        os.close(master)
    if proc.returncode != 0:
        raise RuntimeError("写入 Keychain 失败（security 退出码 %s）" % proc.returncode)


def _service_name(cfg, key, default):
    section = cfg.get(key) if isinstance(cfg, dict) else None
    name = section.get("keychainService") if isinstance(section, dict) else None
    return name.strip() if (isinstance(name, str) and name.strip()) else default


def claude_service_name(cfg):
    return _service_name(cfg, "claude", CLAUDE_KEYCHAIN_SERVICE)


def commandcode_service_name(cfg):
    return _service_name(cfg, "commandcode", COMMANDCODE_KEYCHAIN_SERVICE)


# --------------------------------------------------------------------------
# Cursor / DeepSeek / Claude / Command Code
# --------------------------------------------------------------------------

def read_cursor_plan_label():
    if not os.path.exists(CURSOR_DB):
        return "Cursor"
    import sqlite3
    uri = "file:" + urllib.parse.quote(CURSOR_DB) + "?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=5)
        try:
            row = conn.execute("SELECT value FROM ItemTable WHERE key = ?", ("cursorAuth/stripeMembershipType",)).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return "Cursor"
    return PLAN_NAMES.get(((row[0] if row else "") or "").strip().lower(), "Cursor")


def _validate_cursor_token(raw):
    token = normalize_token(raw)
    if not token:
        raise CredentialError("未配置 Cursor token")
    if token.count(".") != 2:
        raise CredentialError("Cursor token 格式不对（应为三段式 JWT）")
    return token


def read_cursor_token():
    try:
        res = subprocess.run(["security", "find-generic-password", "-s", CURSOR_TOKEN_SERVICE, "-w"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("读取 Keychain 失败（%s）" % exc)
    raw = (res.stdout or "").strip()
    if res.returncode != 0 or not raw:
        raise CredentialError("未配置 Cursor token")
    return _validate_cursor_token(raw)


def token_expiry(token):
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        exp = json.loads(base64.urlsafe_b64decode(payload).decode("utf-8")).get("exp")
        return int(exp) if exp else None
    except Exception:
        return None


def fetch_grok_bot(token):
    try:
        data = http_json(CURSOR_GROK_URL, method="POST", headers={"Authorization": "Bearer " + token, "Connect-Protocol-Version": "1"}, payload={})
    except Exception:
        return None
    if data.get("includedLimitZero") is True or data.get("included_limit_zero") is True:
        return None
    if data.get("hasNonZeroIncludedLimit") is False or data.get("has_non_zero_included_limit") is False:
        return None
    raw = data.get("usagePercent") if data.get("usagePercent") is not None else data.get("usage_percent")
    pct = _finite_number(raw)
    if pct is None:
        return None
    reset = data.get("nextResetTimestampUtc") or data.get("next_reset_timestamp_utc")
    return {"pct": pct, "resetsAt": parse_time(reset)}


def fetch_cursor(token=None):
    from concurrent.futures import ThreadPoolExecutor
    tok = _validate_cursor_token(token) if token is not None else read_cursor_token()
    headers = {"Authorization": "Bearer " + tok, "Connect-Protocol-Version": "1"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        grok_fut = pool.submit(fetch_grok_bot, tok)
        try:
            data = http_json(CURSOR_USAGE_URL, method="POST", headers=headers, payload={})
        except RuntimeError as exc:
            status = getattr(exc, "status", None)
            if status == 401 or (status is None and "401" in str(exc)):
                raise CredentialError("Cursor token 已失效（到期或在 Cursor 里重新登录过）", status=401)
            raise
        grok = grok_fut.result()
    plan = data.get("planUsage") or {}
    return {
        "ts": time.time(),
        "tokenExp": token_expiry(tok),
        "modelsPct": float(plan.get("autoPercentUsed") or 0.0),
        "otherPct": float(plan.get("apiPercentUsed") or 0.0),
        "totalPct": float(plan["totalPercentUsed"]) if plan.get("totalPercentUsed") is not None else None,
        "cycleStart": int(data.get("billingCycleStart") or 0),
        "cycleEnd": int(data.get("billingCycleEnd") or 0),
        "message": data.get("displayMessage") or "",
        "includedSpend": int(plan.get("includedSpend") or 0),
        "planLimit": int(plan.get("limit") or 0),
        "bonusSpend": int(plan.get("bonusSpend") or 0),
        "credId": cred_id(tok),
        "grok": grok,
    }


def verify_cursor_token(raw):
    token = normalize_token(raw)
    if not token:
        return {"ok": False, "error": "没有读到内容，请粘贴 token"}
    if token.count(".") != 2:
        return {"ok": False, "error": "格式不对：token 应是三段式 JWT（含两个点）"}
    try:
        data = http_json(CURSOR_USAGE_URL, method="POST", headers={"Authorization": "Bearer " + token, "Connect-Protocol-Version": "1"}, payload={})
    except RuntimeError as exc:
        return {"ok": False, "error": "token 无效或已过期（HTTP 401）" if "401" in str(exc) else str(exc)}
    plan = data.get("planUsage") or {}
    models, others = float(plan.get("autoPercentUsed") or 0.0), float(plan.get("apiPercentUsed") or 0.0)
    exp = token_expiry(token)
    summary = "Cursor Models %.1f%% · Others %.1f%%" % (models, others)
    if exp:
        summary += "\n有效期至 %s" % time.strftime("%Y-%m-%d", time.localtime(exp))
    return {"ok": True, "exp": exp, "modelsPct": models, "otherPct": others, "summary": summary}


def read_deepseek_key(service):
    key = normalize_token(read_keychain_secret(service))
    if not key:
        raise CredentialError("密钥为空")
    return key


def verify_deepseek_key(raw):
    key = normalize_token(raw)
    if not key:
        return {"ok": False, "error": "没有读到内容，请粘贴 API Key"}
    if not key.startswith("sk-"):
        return {"ok": False, "error": "格式不对：DeepSeek 的 Key 以 sk- 开头"}
    try:
        data = http_json(DEEPSEEK_BALANCE_URL, headers={"Authorization": "Bearer " + key})
    except RuntimeError as exc:
        return {"ok": False, "error": "密钥无效（HTTP 401）" if "401" in str(exc) else str(exc)}
    info = (data.get("balance_infos") or [{}])[0] or {}
    available = bool(data.get("is_available"))
    summary = "余额 %s%s" % (currency_symbol(info.get("currency")), info.get("total_balance") or "0")
    if not available:
        summary += "（余额不足，已无法发起请求）"
    return {"ok": True, "total": info.get("total_balance") or "", "available": available, "summary": summary}


def fetch_deepseek(service, key=None):
    secret = normalize_token(key) if key is not None else read_deepseek_key(service)
    try:
        data = http_json(DEEPSEEK_BALANCE_URL, headers={"Authorization": "Bearer " + secret})
    except RuntimeError as exc:
        status = getattr(exc, "status", None)
        if status == 401 or (status is None and "401" in str(exc)):
            raise CredentialError("DeepSeek 密钥已失效（可能被删除或重建）：见 README「配置 DeepSeek 密钥」", status=401)
        raise
    info = (data.get("balance_infos") or [{}])[0] or {}
    return {
        "ts": time.time(), "error": None, "available": bool(data.get("is_available")),
        "currency": (info.get("currency") or "").upper(), "total": info.get("total_balance") or "",
        "granted": info.get("granted_balance") or "", "toppedUp": info.get("topped_up_balance") or "",
        "credId": cred_id(secret),
    }


def normalize_claude_session(raw):
    text = (raw or "").strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        text = text[1:-1].strip()
    lower = text.lower()
    if lower.startswith("cookie:"):
        text = text.split(":", 1)[1].strip()
        lower = text.lower()
    marker = lower.rfind("sessionkey=")
    if marker >= 0:
        text = text[marker + len("sessionkey="):]
    if ";" in text:
        text = text.split(";", 1)[0]
    parts = text.strip().strip('"').strip("'").strip().split()
    return parts[0] if parts else ""


def claude_session_format_error(secret):
    if not secret:
        return "没有读到内容，请粘贴 sessionKey"
    if not secret.startswith(CLAUDE_SESSION_PREFIX) or any(ch not in _CLAUDE_SESSION_CHARS for ch in secret):
        return "sessionKey 应以 sk-ant-sid 开头"
    return None


def read_claude_key(service):
    secret = normalize_claude_session(read_keychain_secret(service))
    err = claude_session_format_error(secret)
    if err:
        raise CredentialError("密钥为空" if err.startswith("没有读到") else err)
    return secret


def claude_org_uuid(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    return text if (0 < len(text) <= 80 and all(ch in _HEX_DASH for ch in text)) else None


def iter_claude_orgs(payload):
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = next((payload[k] for k in ("organizations", "data") if isinstance(payload.get(k), list)), [])
    else:
        return []
    return [item for item in items if isinstance(item, dict)]


def select_claude_org(orgs):
    chat = []
    for org in orgs or []:
        if not isinstance(org, dict):
            continue
        uuid = claude_org_uuid(org.get("uuid") or org.get("id"))
        caps = org.get("capabilities")
        if uuid and isinstance(caps, list) and "chat" in caps:
            chat.append((org, uuid))
    if not chat:
        return None
    for org, uuid in chat:
        if "subscription" in str(org.get("billing_type") or ""):
            return uuid
    return chat[0][1]


def claude_bucket(value):
    if not isinstance(value, dict):
        return None
    raw = value.get("utilization") if value.get("utilization") is not None else value.get("percent")
    pct = _finite_number(raw)
    if pct is None or pct < 0:
        return None
    resets = value.get("resets_at") if value.get("resets_at") is not None else value.get("resetsAt")
    return {"pct": pct, "resetsAt": parse_time(resets)}


def _clean_label(text, fallback):
    raw = " ".join(str(text or "").replace("\t", " ").split())
    if not raw:
        return fallback
    return raw[:31] + "…" if len(raw) > 32 else raw


def _model_alert_key(label):
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]
    slug = "-".join(p for p in "".join(ch.lower() if ch.isascii() and ch.isalnum() else "-" for ch in label).split("-") if p)[:24]
    return ("claude.model.%s.%s" % (slug, digest)) if slug else ("claude.model.%s" % digest)


def parse_claude_usage(data):
    if not isinstance(data, dict):
        raise RuntimeError("当前账号没有订阅额度数据")
    session, week, scoped = claude_bucket(data.get("five_hour")), claude_bucket(data.get("seven_day")), []
    for entry in (data.get("limits") if isinstance(data.get("limits"), list) else []):
        window = claude_bucket(entry) if isinstance(entry, dict) else None
        if window is None:
            continue
        kind = entry.get("kind") or entry.get("type")
        if kind in ("session", "five_hour") and session is None:
            session = window
        elif kind in ("weekly_all", "seven_day", "weekly") and week is None:
            week = window
        elif kind == "weekly_scoped":
            scope = entry.get("scope") if isinstance(entry.get("scope"), dict) else {}
            model = scope.get("model") if isinstance(scope.get("model"), dict) else {}
            label = _clean_label(model.get("display_name") or model.get("name") or entry.get("display_name"), "模型")
            scoped.append({"label": label, "pct": window["pct"], "resetsAt": window["resetsAt"], "key": _model_alert_key(label)})
    if scoped:
        models = scoped
    else:
        models = []
        for k, label in (("seven_day_opus", "Opus"), ("seven_day_sonnet", "Sonnet")):
            w = claude_bucket(data.get(k))
            if w is not None:
                models.append({"label": label, "pct": w["pct"], "resetsAt": w["resetsAt"], "key": _model_alert_key(label)})
    raw_extra = data.get("extra_usage")
    extra = claude_bucket(raw_extra) if (isinstance(raw_extra, dict) and raw_extra.get("is_enabled") is True) else None
    if session is None and week is None and not models and extra is None:
        raise RuntimeError("当前账号没有订阅额度数据")
    return {"session": session, "week": week, "models": models, "extra": extra}


def claude_interpret(status, data):
    err_type, err_msg = None, ""
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            err_type, err_msg = err.get("type"), err.get("message") or ""
        elif data.get("type") == "error":
            err_type = "error"
    auth_status = status if status in (401, 403) else None
    if err_type == "permission_error":
        raise CredentialError("没有订阅用量权限（%s）" % (err_msg or "该组织不能查询用量"), status=auth_status)
    if err_type in ("authentication_error", "unauthorized") or status in (401, 403):
        raise CredentialError("Claude 密钥已失效（登录已过期或已退出）", status=auth_status)
    if err_type:
        raise RuntimeError(err_msg or "Claude 接口返回错误")
    if status >= 400:
        raise RuntimeError("HTTP %s" % status)
    if data is None:
        raise CredentialError("Claude 密钥已失效（接口没有返回额度数据）")
    return data


def claude_request(url, session_key):
    req = urllib.request.Request(url, headers={"Accept": "application/json", "Cookie": "sessionKey=" + session_key, "User-Agent": "Wane"}, method="GET")
    retry_after = None
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw, status = resp.read().decode("utf-8", errors="replace"), getattr(resp, "status", 200)
    except urllib.error.HTTPError as exc:
        raw, status = exc.read().decode("utf-8", errors="replace"), exc.code
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
    except urllib.error.URLError as exc:
        raise RuntimeError("网络不可达（%s）" % exc.reason)
    try:
        data = json.loads(raw) if raw.strip() else None
    except ValueError:
        data = None
    try:
        return claude_interpret(status, data)
    except CredentialError as exc:
        if exc.status is None and status in (401, 403):
            exc.status = status
        raise
    except RuntimeError as exc:
        if status in (401, 403, 429):
            raise HttpStatusError(status, str(exc), retry_after=retry_after)
        raise


def fetch_claude_usage(session_key, request=None):
    req = request or claude_request
    uuid = select_claude_org(iter_claude_orgs(req(CLAUDE_ORGS_URL, session_key)))
    if not uuid:
        raise CredentialError("未找到订阅组织（需要 claude.ai 的 chat 组织，不是 API 控制台）")
    return parse_claude_usage(req(CLAUDE_USAGE_URL % uuid, session_key))


def claude_summary(parsed):
    parts = []
    if parsed.get("session"):
        parts.append("5小时 %.1f%%" % parsed["session"]["pct"])
    if parsed.get("week"):
        parts.append("周额度 %.1f%%" % parsed["week"]["pct"])
    for m in parsed.get("models") or []:
        parts.append("%s %.1f%%" % (m["label"], m["pct"]))
    if parsed.get("extra"):
        parts.append("额外用量 %.1f%%" % parsed["extra"]["pct"])
    return " · ".join(parts) if parts else "已连通，但没有百分比"


def verify_claude_key(raw):
    secret = normalize_claude_session(raw)
    err = claude_session_format_error(secret)
    if err:
        return {"ok": False, "error": err}
    try:
        return {"ok": True, "summary": claude_summary(fetch_claude_usage(secret))}
    except (CredentialError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


def fetch_claude(service, key=None):
    secret = key if key is not None else read_claude_key(service)
    parsed = fetch_claude_usage(secret)
    parsed.update({"ts": time.time(), "error": None, "credId": cred_id(secret)})
    return parsed


def _commandcode_subscription(payload):
    if not isinstance(payload, dict):
        return {}
    raw = payload.get("data", payload)
    if isinstance(raw, list):
        items = [x for x in raw if isinstance(x, dict)]
        return next((x for x in items if str(x.get("status") or "").strip().lower() == "active"), items[0] if items else {})
    if isinstance(raw, dict):
        if not raw and any(k in payload for k in ("planId", "status")):
            return payload
        nested = raw.get("subscription")
        return nested if isinstance(nested, dict) else raw
    return {}


def _parse_commandcode_window(raw, now):
    if not isinstance(raw, dict):
        return None
    cap, used = _finite_number(raw.get("cap")), _finite_number(raw.get("used"))
    if cap is None or cap <= 0 or used is None or used < 0:
        return None
    raw_pct = used / cap * 100.0
    reset = parse_time(raw.get("resetAt"))
    if (not reset or reset <= now) and used > 0:
        return None
    window = {"pct": min(raw_pct, 100.0), "rawPct": raw_pct, "used": used, "cap": cap, "exceeded": bool(raw.get("exceeded") is True or used >= cap or raw_pct > 100.0)}
    if reset and reset > now:
        window["resetsAt"] = reset
    return window


def _parse_commandcode_monthly(credits, subscription, now):
    values = credits.get("credits") if isinstance(credits.get("credits"), dict) else credits
    monthly, purchased, free = (_finite_number(values.get(k)) for k in ("monthlyCredits", "purchasedCredits", "freeCredits"))
    plan_raw = next((v.strip() for v in (subscription.get("planId"), values.get("planId")) if isinstance(v, str) and v.strip()), None)
    plan_key = plan_raw.lower() if plan_raw else None
    plan_cap = COMMANDCODE_PLAN_MONTHLY_CREDITS.get(plan_key) if plan_key else None
    if str(subscription.get("status") or "").strip().lower() == "active" and plan_cap is not None and None not in (monthly, purchased, free):
        rem = max(monthly, 0.0) + max(purchased, 0.0) + max(free, 0.0)
        pool = max(float(plan_cap), monthly) + max(purchased, 0.0) + max(free, 0.0)
        if pool > 0:
            pct = min(max((pool - rem) / pool * 100.0, 0.0), 100.0)
            entry = {"kind": "percent", "pct": pct, "exceeded": pct >= 100.0, "planId": plan_key}
            end = parse_time(subscription.get("currentPeriodEnd"))
            if end > now:
                entry["resetsAt"] = end
            return entry
    return {"kind": "balance", "remaining": monthly} if monthly is not None else None


def parse_commandcode(credits_payload, subscriptions_payload, now=None):
    credits = credits_payload["data"] if (isinstance(credits_payload, dict) and isinstance(credits_payload.get("data"), dict)) else credits_payload
    if not isinstance(credits, dict):
        raise RuntimeError("接口返回异常")
    now_val = time.time() if now is None else float(now)
    limits = credits.get("windowLimits") if isinstance(credits.get("windowLimits"), dict) else {}
    parsed = {k: _parse_commandcode_window(limits.get(k), now_val) for k, _ in COMMANDCODE_WINDOWS}
    monthly = _parse_commandcode_monthly(credits, _commandcode_subscription(subscriptions_payload), now_val)
    if monthly is None and not any(parsed.values()):
        raise RuntimeError("没有可展示的额度")
    parsed.update({"monthly": monthly, "error": None})
    return parsed


def read_commandcode_key(service):
    key = normalize_token(read_keychain_secret(service))
    if not key:
        raise CredentialError("密钥为空")
    return key


def _commandcode_get(url, key):
    try:
        return http_json(url, headers={"Authorization": "Bearer " + key, "Accept": "application/json", "User-Agent": COMMANDCODE_USER_AGENT})
    except HttpStatusError as exc:
        if exc.status in (401, 403):
            raise CredentialError("Command Code 密钥无效或已失效（HTTP %d）" % exc.status, status=exc.status)
        raise
    except ValueError:
        raise RuntimeError("Command Code 接口返回格式异常")


def fetch_commandcode_usage(key, request=None, now=None):
    if request is None:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cred = pool.submit(_commandcode_get, COMMANDCODE_CREDITS_URL, key)
            f_sub = pool.submit(_commandcode_get, COMMANDCODE_SUBSCRIPTIONS_URL, key)
            credits, subs = f_cred.result(), f_sub.result()
    else:
        credits, subs = request(COMMANDCODE_CREDITS_URL, key), request(COMMANDCODE_SUBSCRIPTIONS_URL, key)
    parsed = parse_commandcode(credits, subs, now=now)
    parsed.update({"ts": time.time(), "error": None, "credId": cred_id(key)})
    return parsed


def fetch_commandcode(service, key=None):
    return fetch_commandcode_usage(normalize_token(key) if key is not None else read_commandcode_key(service))


def format_credits(value):
    num = _finite_number(value)
    if num is None:
        return "--"
    if num == 0:
        return "0"
    text = ("%.6f" % num).rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def commandcode_summary(parsed):
    parts = []
    for k, label in (("fiveHour", "5小时"), ("weekly", "周额度")):
        if parsed.get(k):
            parts.append("%s %.1f%%" % (label, parsed[k]["pct"]))
    monthly = parsed.get("monthly")
    if isinstance(monthly, dict):
        if monthly.get("kind") == "percent":
            parts.append("月度额度 %.1f%%" % monthly["pct"])
        elif monthly.get("kind") == "balance":
            parts.append("月度余额 %s" % format_credits(monthly.get("remaining")))
    return " · ".join(parts) if parts else "已连通，但没有额度数据"


def verify_commandcode_key(raw, request=None):
    key = normalize_token(raw)
    if not key:
        return {"ok": False, "error": "没有读到内容，请粘贴 API Key"}
    try:
        return {"ok": True, "summary": commandcode_summary(fetch_commandcode_usage(key, request=request))}
    except (CredentialError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}
    except Exception:
        return {"ok": False, "error": "验证失败，请检查网络后重试"}


def commandcode_active_window(window, now=None):
    if not isinstance(window, dict):
        return None
    pct = _finite_number(window.get("pct"))
    if pct is None or pct < 0:
        return None
    now_val = time.time() if now is None else float(now)
    reset = _finite_number(window.get("resetsAt"))
    if reset is not None and reset > 0 and reset > now_val:
        return {"pct": min(pct, 100.0), "resetsAt": reset, "exceeded": window.get("exceeded") is True or pct >= 100.0}
    if pct == 0.0 and _finite_number(window.get("used")) == 0.0:
        return {"pct": 0.0, "exceeded": False}
    return None


def commandcode_active_windows(data, now=None):
    if not isinstance(data, dict) or data.get("error"):
        return []
    now_val = time.time() if now is None else float(now)
    return [(k, label, w) for k, label in COMMANDCODE_WINDOWS for w in (commandcode_active_window(data.get(k), now_val),) if w is not None]


def commandcode_trend_suppressed(window):
    if not isinstance(window, dict) or window.get("exceeded") is not True:
        return False
    pct = _finite_number(window.get("pct"))
    return pct is not None and pct < 100.0


def _window_pct(window):
    if not isinstance(window, dict):
        return None
    pct = _finite_number(window.get("pct"))
    return pct if (pct is not None and pct >= 0) else None


def claude_primary_pcts(claude):
    if not isinstance(claude, dict) or claude.get("error"):
        return []
    pcts = [p for k in ("session", "week") for p in (_window_pct(claude.get(k)),) if p is not None]
    if pcts:
        return pcts
    for m in claude.get("models") or []:
        p = _window_pct(m)
        if p is not None:
            pcts.append(p)
        if len(pcts) == 2:
            break
    if pcts:
        return pcts
    extra = _window_pct(claude.get("extra"))
    return [] if extra is None else [extra]


def claude_column_value(pcts):
    if len(pcts) >= 2:
        return "%d%%\u200a/\u200a%d%%" % (int(round(pcts[0])), int(round(pcts[1])))
    return ("%d%%" % int(round(pcts[0]))) if pcts else "--"


# --------------------------------------------------------------------------
# ChatGPT Codex（增量索引扫描 + 顺序无关单调窗口合并）
# --------------------------------------------------------------------------

def apply_reset_inference(codex):
    if not codex:
        return codex
    now, out = time.time(), dict(codex)
    for pct_key, reset_key in (("primaryPct", "primaryResetsAt"), ("secondaryPct", "secondaryResetsAt")):
        try:
            resets_at = int(out.get(reset_key) or 0)
        except (TypeError, ValueError):
            resets_at = 0
        out[reset_key] = resets_at
        if resets_at and now > resets_at:
            out[pct_key] = 0.0
    return out


def _codex_num(window, key):
    return _finite_number(window.get(key)) if isinstance(window, dict) else None


def _extract_codex_obs(path, mtime, index=None):
    """按 (ino, mtime_ns, size) 增量提取单文件 rate_limits 观测，未变化文件 O(1) 跳过。"""
    try:
        st = os.stat(path)
    except OSError:
        return {"primary": [], "secondary": []}
    cached = index.get(path) if isinstance(index, dict) else None
    if (isinstance(cached, dict) and cached.get("ino") == st.st_ino
            and cached.get("mtime_ns") == st.st_mtime_ns and cached.get("size") == st.st_size):
        return cached["obs"]

    start_offset = 0
    obs = {"primary": [], "secondary": []}
    line_no = 0
    if isinstance(cached, dict) and cached.get("ino") == st.st_ino and 0 < cached.get("offset", 0) <= st.st_size:
        start_offset = cached["offset"]
        obs = {"primary": list(cached["obs"]["primary"]), "secondary": list(cached["obs"]["secondary"])}
        line_no = cached.get("line_no", 0)

    new_offset = start_offset
    try:
        with open(path, "rb") as fh:
            if start_offset:
                fh.seek(start_offset)
            while True:
                raw = fh.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    # 避免把正在写入的半行计入 offset；仍然尝试解析一次
                    end_pos = new_offset
                else:
                    end_pos = fh.tell()
                if b'"rate_limits"' in raw:
                    try:
                        obj = json.loads(raw.decode("utf-8", errors="ignore"))
                    except ValueError:
                        new_offset = end_pos
                        continue
                    limits = (obj.get("payload") or {}).get("rate_limits")
                    if isinstance(limits, dict) and limits.get("limit_id") in (None, "codex"):
                        epoch = _epoch_from_iso(obj.get("timestamp") or "")
                        line_no += 1
                        for kind in ("primary", "secondary"):
                            w = limits.get(kind)
                            pct = _codex_num(w, "used_percent")
                            if pct is None or pct < 0:
                                continue
                            reset_raw = _codex_num(w, "resets_at")
                            reset = (int(reset_raw) if reset_raw.is_integer() else reset_raw) if (reset_raw is not None and reset_raw > 0) else None
                            obs[kind].append({"reset": reset, "pct": pct, "epoch": epoch, "mtime": mtime, "order": line_no, "rl": w})
                new_offset = end_pos
    except OSError:
        return obs

    if isinstance(index, dict):
        index[path] = {"ino": st.st_ino, "mtime_ns": st.st_mtime_ns, "size": st.st_size, "offset": new_offset, "line_no": line_no, "obs": obs}
    return obs


def _merge_codex_window(records):
    """顺序无关的 1D 单链接聚类合并：同窗口（相邻 resets_at 差 <= 120s）取最大 pct。"""
    with_reset = [r for r in records if r["reset"] is not None]
    if with_reset:
        with_reset.sort(key=lambda r: r["reset"])
        # 从最高 resets_at 向左收集同一逻辑窗口簇（顺序完全无关、具交换律与结合律）
        cluster = [with_reset[-1]]
        for rec in reversed(with_reset[:-1]):
            if cluster[-1]["reset"] - rec["reset"] <= CODEX_RESET_JITTER_SECONDS:
                cluster.append(rec)
            else:
                break
        best_pct = max(cluster, key=lambda r: (r["pct"], r["reset"]))
        latest = max(cluster, key=lambda r: (
            1 if r["epoch"] is not None else 0,
            r["epoch"] if r["epoch"] is not None else -1.0,
            r["mtime"],
            r["reset"],
        ))
        merged_rl = dict(best_pct["rl"])
        merged_rl["resets_at"] = latest["reset"]
        snap = latest["epoch"] if latest["epoch"] is not None else latest["mtime"]
        return merged_rl, snap
    if not records:
        return None, None
    legacy = max(records, key=lambda r: (
        1 if r["epoch"] is not None else 0,
        r["epoch"] if r["epoch"] is not None else -1.0,
        r["mtime"],
        r["order"],
    ))
    return dict(legacy["rl"]), (legacy["epoch"] if legacy["epoch"] is not None else legacy["mtime"])


def newest_codex_limits(files, index=None):
    all_obs = {"primary": [], "secondary": []}
    for mtime, path in files:
        file_obs = _extract_codex_obs(path, mtime, index=index)
        for kind in ("primary", "secondary"):
            for rec in file_obs[kind]:
                if rec["mtime"] != mtime:
                    rec = dict(rec, mtime=mtime)
                all_obs[kind].append(rec)
    merged, snapshots = {}, []
    for kind in ("primary", "secondary"):
        rl, snap = _merge_codex_window(all_obs[kind])
        if rl is not None:
            merged[kind] = rl
            if snap is not None:
                snapshots.append(snap)
    return (merged, max(snapshots) if snapshots else None) if merged else (None, None)


def _scan_jsonl_files(roots):
    files = []
    stack = list(roots)
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            stack.append(entry.path)
                        elif entry.name.endswith(".jsonl"):
                            files.append((entry.stat(follow_symlinks=False).st_mtime, entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return files


def fetch_codex(index=None):
    roots = [p for p in (CODEX_SESSIONS_DIR, CODEX_ARCHIVED_SESSIONS_DIR) if os.path.isdir(p)]
    if not roots:
        raise RuntimeError("未找到 ~/.codex/sessions，请确认已安装 Codex CLI")
    files = _scan_jsonl_files(roots)
    if not files:
        raise RuntimeError("~/.codex/sessions 下没有会话记录")
    files.sort(reverse=True)
    top = files[:30]
    if isinstance(index, dict):
        keep = {p for _, p in top}
        for stale_p in [k for k in index if k not in keep]:
            index.pop(stale_p, None)
    best_rl, snapshot_epoch = newest_codex_limits(top, index=index)
    if best_rl is None:
        raise RuntimeError("Codex 会话中没有额度数据（需 ChatGPT 订阅登录且直连）")
    primary, secondary = best_rl.get("primary") or {}, best_rl.get("secondary") or {}
    return apply_reset_inference({
        "ts": time.time(),
        "snapshotAt": int(snapshot_epoch) if snapshot_epoch else 0,
        "primaryPct": float(primary.get("used_percent") or 0.0),
        "primaryResetsAt": int(primary.get("resets_at") or 0),
        "secondaryPct": float(secondary.get("used_percent") or 0.0),
        "secondaryResetsAt": int(secondary.get("resets_at") or 0),
    })


# --------------------------------------------------------------------------
# Antigravity (agy CLI)
# --------------------------------------------------------------------------

def apply_agy_reset(agy, now=None):
    if not agy:
        return agy
    now_val = time.time() if now is None else now
    out, buckets = dict(agy), []
    for item in agy.get("buckets") or []:
        if not isinstance(item, dict):
            continue
        b = dict(item)
        try:
            resets_at = int(b.get("resetsAt") or 0)
        except (TypeError, ValueError):
            resets_at = 0
        b["resetsAt"] = resets_at
        if resets_at and now_val > resets_at and b.get("usedPct") is not None:
            b["usedPct"] = 0.0
        buckets.append(b)
    out["buckets"] = buckets
    return out


def find_agy():
    candidates = [os.path.join(d, "agy") for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    candidates.extend([os.path.join(HOME, ".local", "bin", "agy"), "/opt/homebrew/bin/agy", "/usr/local/bin/agy"])
    return next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)

_CODEX_FRAME_MAX_BYTES = 1024 * 1024
_CODEX_TIMEOUT_DEFAULT = 10
_current_codex_proc = None


def _codex_explicit_path(cfg=None):
    if cfg is None:
        try:
            cfg = load_config()
        except Exception:
            cfg = {}
    if isinstance(cfg, dict):
        sec = cfg.get("codex") if isinstance(cfg.get("codex"), dict) else {}
        for key in ("cliPath", "codexPath", "executable", "path"):
            val = sec.get(key) if isinstance(sec, dict) else None
            if isinstance(val, str) and val.strip():
                return val.strip()
    for env_key in ("CODEX_CLI", "CODEX_CLI_PATH", "CODEX_PATH", "WANE_CODEX"):
        val = os.environ.get(env_key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def find_codex(cfg=None):
    """定位官方 codex CLI：显式配置绝对路径优先，其次 PATH 绝对目录、常见目录。"""
    global _current_codex_proc
    explicit = _codex_explicit_path(cfg)
    if explicit:
        resolved = os.path.realpath(explicit)
        if not (os.path.isfile(resolved) and os.access(resolved, os.X_OK)):
            raise RuntimeError("Codex CLI 路径无效：%s" % explicit)
        return resolved
    candidates = []
    for d in os.environ.get("PATH", "").split(os.pathsep):
        if d and os.path.isabs(d):
            candidates.append(os.path.join(d, "codex"))
    candidates.extend([
        os.path.join(HOME, ".local", "bin", "codex"),
        "/opt/homebrew/bin/codex",
        "/usr/local/bin/codex",
    ])
    for c in candidates:
        try:
            resolved = os.path.realpath(c)
        except OSError:
            resolved = c
        if os.path.isfile(resolved) and os.access(resolved, os.X_OK):
            return resolved
    return None


class CodexAuthError(CredentialError):
    pass


class CodexRateLimitError(HttpStatusError):
    pass


class CodexBackendRejected(RuntimeError):
    pass


def classify_codex_error(frame):
    """将 JSON-RPC 错误帧分类为 (category, status, safe_message)。"""
    if not isinstance(frame, dict):
        return ("unknown", None, "Codex 返回无效响应")
    err = frame.get("error")
    if not isinstance(err, dict):
        return ("unknown", None, "Codex 返回无效响应")
    code = err.get("code")
    message = err.get("message")
    safe = "Codex 请求失败"
    data = err.get("data")
    # 结构化状态优先
    status = None
    if isinstance(data, dict):
        for key in ("status", "statusCode", "httpStatus", "code"):
            val = data.get(key)
            if isinstance(val, int) and 100 <= val <= 599:
                status = val
                break
    # -32600 明确鉴权
    if code == -32600:
        text = str(message or "").lower()
        if any(t in text for t in ("codex account", "chatgpt authentication required", "authentication required", "not logged in", "unauthorized", "unauthenticated")):
            return ("auth", 401, "未登录 Codex")
        # 仅明确提示才鉴权，不把任意 -32600 当鉴权失败
    # -32603 包装上游 HTTP 错误：仅匹配已知前缀 GET ... failed: 401/403/429
    if code == -32603 or status in (401, 403, 429):
        text = str(message or "")
        import re as _re
        m = _re.search(r"GET\s+[^\s]+\s+failed:\s*(401|403|429)", text, _re.IGNORECASE)
        if m:
            st = int(m.group(1))
            if st in (401, 403):
                return ("auth", st, "登录已过期")
            if st == 429:
                return ("rate_limit", 429, "请求受限")
        if status in (401, 403):
            return ("auth", status, "登录已过期")
        if status == 429:
            return ("rate_limit", 429, "请求受限")
    if status in (401, 403):
        return ("auth", status, "登录已过期")
    if status == 429:
        return ("rate_limit", 429, "请求受限")
    # 未分类后端拒绝
    if code is not None:
        return ("backend", None, "Codex 后端拒绝请求")
    return ("unknown", None, "Codex 请求失败")


def _kill_current_codex():
    global _current_codex_proc
    p = _current_codex_proc
    if p is not None and p.poll() is None:
        try:
            os.killpg(p.pid, signal.SIGTERM)
        except OSError:
            try:
                p.terminate()
            except OSError:
                pass
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                try:
                    p.kill()
                except OSError:
                    pass
            try:
                p.wait(timeout=2)
            except Exception:
                pass
    _current_codex_proc = None


def _run_codex_app_server(bin_path, timeout=10):
    global _current_codex_proc
    deadline = time.monotonic() + max(1, int(timeout or 1))
    proc = subprocess.Popen(
        [bin_path, "app-server", "--stdio"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    _current_codex_proc = proc
    buf = bytearray()

    def send(obj):
        if proc.stdin is None:
            raise RuntimeError("Codex stdin 不可用")
        data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(data)
        proc.stdin.flush()

    def read_frame(target_id=None):
        nonlocal buf
        while True:
            if deadline - time.monotonic() <= 0:
                raise RuntimeError("刷新超时")
            if b"\n" in buf:
                idx = buf.index(b"\n")
                line = bytes(buf[:idx])
                del buf[:idx+1]
                text = line.decode("utf-8", errors="replace").strip()
                if not text:
                    continue
                if len(text) > _CODEX_FRAME_MAX_BYTES:
                    continue
                try:
                    frame = json.loads(text)
                except ValueError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if target_id is not None and frame.get("id") != target_id:
                    # 跳过通知与其它 id
                    if "method" in frame and "id" not in frame:
                        continue
                    if frame.get("id") is None:
                        continue
                    # 错误帧仍按 id 过滤
                    continue
                return frame
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise RuntimeError("刷新超时")
            fd = proc.stdout.fileno() if proc.stdout else None
            if fd is None:
                raise RuntimeError("Codex stdout 不可用")
            ready, _, _ = select.select([fd], [], [], rem)
            if not ready:
                raise RuntimeError("刷新超时")
            chunk = os.read(fd, 65536)
            if not chunk:
                raise EOFError("Codex 进程提前退出")
            buf.extend(chunk)
            if len(buf) > _CODEX_FRAME_MAX_BYTES * 2:
                raise RuntimeError("Codex 输出过大")

    result_frame = None
    try:
        send({"method": "initialize", "id": 1, "params": {"clientInfo": {"name": "wane", "title": "Wane", "version": "0.5.0"}, "capabilities": {}}})
        init_frame = read_frame(1)
        if isinstance(init_frame, dict) and init_frame.get("error"):
            cat, status, safe = classify_codex_error(init_frame)
            if cat == "auth":
                raise CodexAuthError(safe, status=status or 401)
            if cat == "rate_limit":
                raise CodexRateLimitError(429, safe)
            if cat == "backend":
                raise CodexBackendRejected(safe)
            raise RuntimeError(safe)
        send({"method": "initialized"})
        send({"method": "account/rateLimits/read", "id": 2, "params": {"excludeResetCreditDetails": True}})
        result_frame = read_frame(2)
        if isinstance(result_frame, dict) and result_frame.get("error"):
            cat, status, safe = classify_codex_error(result_frame)
            if cat == "auth":
                raise CodexAuthError(safe, status=status or 401)
            if cat == "rate_limit":
                raise CodexRateLimitError(429, safe)
            if cat == "backend":
                raise CodexBackendRejected(safe)
            raise RuntimeError(safe)
        # close stdin
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=max(0.1, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise RuntimeError("刷新超时")
        _current_codex_proc = None
        result = result_frame.get("result") if isinstance(result_frame, dict) else None
        selected = _select_codex_rate_limits(result)
        return selected, result
    except Exception:
        # terminate process group
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except OSError:
                try:
                    proc.terminate()
                except OSError:
                    pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    try:
                        proc.kill()
                    except OSError:
                        pass
                try:
                    proc.wait(timeout=2)
                except Exception:
                    pass
        _current_codex_proc = None
        raise


def _select_codex_rate_limits(result):
    if not isinstance(result, dict):
        return None
    by = result.get("rateLimitsByLimitId")
    if isinstance(by, dict):
        if "codex" in by and isinstance(by["codex"], dict):
            return by["codex"]
        # 映射缺失且仅单桶时兼容 result.rateLimits
    rl = result.get("rateLimits")
    if isinstance(rl, dict):
        lid = rl.get("limitId") if rl.get("limitId") is not None else rl.get("limit_id")
        if lid in (None, "codex"):
            return rl
    return None


def _codex_window_to_dict(window):
    if not isinstance(window, dict):
        return None
    pct = _finite_number(window.get("usedPercent") if window.get("usedPercent") is not None else window.get("used_percent"))
    if pct is None or pct < 0:
        return None
    reset_raw = window.get("resetsAt") if window.get("resetsAt") is not None else window.get("resets_at")
    reset = 0
    num = _finite_number(reset_raw)
    if num is not None and num > 0:
        reset = int(num) if num < 1e12 else int(num / 1000.0)
    elif isinstance(reset_raw, str) and reset_raw:
        ep = _parse_iso_epoch(reset_raw)
        if ep:
            reset = int(ep)
    return pct, reset


def fetch_codex(run=None, bin_path=None, now=None, timeout=None, index=None, **kwargs):
    if bin_path is None:
        bin_path = kwargs.get("codex_bin") or kwargs.get("cli") or kwargs.get("path")
    if bin_path is None and callable(run):
        try:
            r = run()
            if isinstance(r, str) and os.path.isfile(r):
                bin_path = r
            elif isinstance(r, dict) and r.get("bin_path"):
                bin_path = r.get("bin_path")
        except Exception:
            pass
    if bin_path is None:
        try:
            bin_path = find_codex()
        except RuntimeError:
            raise
    if not bin_path:
        raise RuntimeError("未安装")
    tnow = time.time() if now is None else float(now)
    timeout_val = 10 if timeout is None else timeout
    selected, _ = _run_codex_app_server(bin_path, timeout=timeout_val)
    if not isinstance(selected, dict):
        raise RuntimeError("Codex 会话中没有额度数据")
    primary = selected.get("primary") or selected.get("primaryWindow") or selected.get("primary_window")
    secondary = selected.get("secondary") or selected.get("secondaryWindow") or selected.get("secondary_window")
    p_pct, p_reset = 0.0, 0
    if isinstance(primary, dict):
        r = _codex_window_to_dict(primary)
        if r is not None:
            p_pct, p_reset = r
    s_pct, s_reset = 0.0, 0
    if isinstance(secondary, dict):
        r = _codex_window_to_dict(secondary)
        if r is not None:
            s_pct, s_reset = r
    if primary is None and secondary is None and not selected.get("primary") and not selected.get("secondary"):
        # maybe flat fields
        if "primaryPct" in selected:
            p_pct = float(selected.get("primaryPct") or 0.0)
            p_reset = int(selected.get("primaryResetsAt") or 0)
        if "secondaryPct" in selected:
            s_pct = float(selected.get("secondaryPct") or 0.0)
            s_reset = int(selected.get("secondaryResetsAt") or 0)
    if p_reset == 0 and s_reset == 0 and p_pct == 0 and s_pct == 0:
        # no usable window
        pass
    return {
        "ts": tnow,
        "primaryPct": float(p_pct),
        "primaryResetsAt": int(p_reset or 0),
        "secondaryPct": float(s_pct),
        "secondaryResetsAt": int(s_reset or 0),
    }


def parse_agy_usage(stdout, now=None):
    try:
        data = json.loads(stdout)
    except ValueError:
        raise RuntimeError("没有返回额度")
    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        raise RuntimeError("没有返回额度")
    groups = ((data.get("command") or {}).get("data") or {}).get("groups")
    found = {}
    for g in (groups if isinstance(groups, list) else []):
        for b in (g.get("buckets") or [] if isinstance(g, dict) else []):
            if not isinstance(b, dict):
                continue
            bid = b.get("id")
            label = _AGY_LABEL_MAP.get(bid)
            frac = _finite_number(b.get("remaining_fraction"))
            if not label or frac is None:
                continue
            item = {"id": bid, "label": label, "usedPct": (1.0 - min(1.0, max(0.0, frac))) * 100.0}
            ep = _parse_iso_epoch(b.get("reset_time"), require_tz=True)
            if ep:
                item["resetsAt"] = int(ep)
            found[bid] = item
    buckets = [found[bid] for bid, _ in AGY_LABELS if bid in found]
    if not buckets:
        raise RuntimeError("没有返回额度")
    return apply_agy_reset({"ts": time.time(), "buckets": buckets}, now)


def _run_agy_usage(bin_path):
    env = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL")}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    proc = subprocess.Popen(
        [bin_path, "--print", "/usage", "--output-format", "json"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=HOME, start_new_session=True,
    )
    stdout, stderr, streams = b"", b"", [proc.stdout, proc.stderr]
    deadline = time.time() + AGY_TIMEOUT
    try:
        while streams:
            if b"authentication required" in (stdout + stderr).lower():
                raise CredentialError("未登录")
            rem = deadline - time.time()
            if rem <= 0:
                raise RuntimeError("查询超时")
            ready, _, _ = select.select(streams, [], [], rem)
            for s in ready:
                chunk = os.read(s.fileno(), 65536)
                if not chunk:
                    streams.remove(s)
                elif s is proc.stdout:
                    stdout += chunk
                else:
                    stderr += chunk
        if b"authentication required" in (stdout + stderr).lower():
            raise CredentialError("未登录")
        proc.wait(timeout=max(0.0, deadline - time.time()))
    except subprocess.TimeoutExpired:
        raise RuntimeError("查询超时")
    finally:
        if proc.poll() is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            proc.wait()
        proc.stdout.close()
        proc.stderr.close()
    if proc.returncode != 0:
        raise RuntimeError("没有返回额度")
    return stdout.decode("utf-8", "replace")


def fetch_agy(run=None):
    if run is None:
        bin_path = find_agy()
        if not bin_path:
            raise RuntimeError("未安装")
        run = lambda: _run_agy_usage(bin_path)
    return parse_agy_usage(run())


# --------------------------------------------------------------------------
# 格式化、本地历史与趋势
# --------------------------------------------------------------------------

def level(pct, warn, danger):
    return "danger" if pct >= danger else ("warn" if pct >= warn else "ok")


def deepseek_balance_state(deepseek, low_balance):
    unavailable = bool(deepseek) and deepseek.get("available") is False
    total = _finite_number(deepseek.get("total")) if isinstance(deepseek, dict) else None
    low = (total <= float(low_balance)) if (total is not None and deepseek.get("total") not in (None, "")) else False
    return low, unavailable


def meter_geometry(pct, cells):
    count, val = _finite_number(cells), _finite_number(pct)
    if count is None or val is None or int(count) <= 0:
        return None
    return {"progress": max(0.0, min(100.0, val)), "meter": int(count) * METER_CELL_PT}


def currency_symbol(code):
    return "\u00a5" if (code or "").upper() == "CNY" else "$"


def fmt_clock(epoch):
    return datetime.fromtimestamp(epoch).strftime("%m/%d %H:%M") if epoch else "--"


def countdown(ms_end, with_minutes=True):
    if not ms_end:
        return ""
    delta = ms_end / 1000.0 - time.time()
    if delta <= 0:
        return "已重置"
    d, h, m = int(delta // 86400), int((delta % 86400) // 3600), int((delta % 3600) // 60)
    if d > 0:
        return ("%d 天 %d 小时 %d 分钟" % (d, h, m)) if with_minutes else ("%d 天 %d 小时" % (d, h))
    return ("%d 小时 %d 分钟" % (h, m)) if h > 0 else ("%d 分钟" % max(1, m))


def _normalize_history_reset(value):
    num = _finite_number(value)
    if num is None or num <= 0:
        return 0
    nearest = round(num)
    return int(nearest) if (abs(num - nearest) < 1e-6 and abs(nearest) <= 2 ** 53) else num


def _same_history_reset(left, right):
    a, b = _normalize_history_reset(left), _normalize_history_reset(right)
    return (a == b) if (a == 0 or b == 0) else (abs(float(a) - float(b)) <= HISTORY_RESET_SLACK_SECONDS)


def _claude_model_series_key(model):
    raw = model.get("key") if isinstance(model, dict) else None
    if isinstance(raw, str) and raw.strip():
        return "model:" + raw.strip()[:128]
    return "model:" + _clean_label(model.get("label") if isinstance(model, dict) else None, "模型")[:64]


def _agy_bucket_series_key(bucket):
    raw = (bucket.get("id") or bucket.get("label")) if isinstance(bucket, dict) else None
    return "bucket:" + _clean_label(raw, "bucket")[:64]


def _merge_history_points(existing, extra=None):
    pts = []
    for item in list(existing or []) + ([extra] if extra is not None else []):
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            ts, val = _finite_number(item[0]), _finite_number(item[1])
            if ts is not None and val is not None:
                pts.append([ts, val])
    pts.sort(key=lambda p: p[0])
    merged = []
    for ts, val in pts:
        if merged and merged[-1][0] == ts:
            merged[-1] = [ts, val]
        else:
            merged.append([ts, val])
    return merged[-HISTORY_MAX_POINTS_PER_SERIES:]


def cleanup_history_document(doc, now=None, source=None):
    source_name = source if (isinstance(source, str) and source) else (doc.get("source") if isinstance(doc, dict) and isinstance(doc.get("source"), str) else "")
    raw_series = doc.get("series") if (isinstance(doc, dict) and isinstance(doc.get("series"), dict)) else {}
    now_val = _finite_number(now)
    cutoff = (now_val - HISTORY_RETENTION_SECONDS) if now_val is not None else None
    kept = []
    for key, entry in raw_series.items():
        if not isinstance(key, str) or not key or not isinstance(entry, dict) or entry.get("kind") not in ("percent", "balance"):
            continue
        pts = _merge_history_points(entry.get("points"))
        if cutoff is not None:
            pts = [p for p in pts if p[0] >= cutoff]
        if not pts:
            continue
        series = {"kind": entry["kind"], "reset": _normalize_history_reset(entry.get("reset")), "points": pts}
        if entry["kind"] == "balance" and isinstance(entry.get("currency"), str) and entry["currency"].strip():
            series["currency"] = entry["currency"].strip().upper()
        kept.append((key, pts[-1][0], series))
    if len(kept) > HISTORY_MAX_SERIES_PER_SOURCE:
        kept.sort(key=lambda x: x[1], reverse=True)
        kept = kept[:HISTORY_MAX_SERIES_PER_SOURCE]
    kept.sort(key=lambda x: x[0])
    return {"version": HISTORY_VERSION, "source": source_name, "series": {k: s for k, _, s in kept}}


def history_path(source, history_dir=None):
    if source not in HISTORY_SOURCES:
        raise ValueError("unknown history source: %s" % source)
    return os.path.join(history_dir or HISTORY_DIR, source + ".json")


def load_history(source, now=None, history_dir=None):
    raw = _load_json_dict(history_path(source, history_dir))
    return cleanup_history_document(raw, now=now, source=source)


def append_history_samples(source, metrics, ts, history_dir=None):
    sample_ts = _finite_number(ts)
    if sample_ts is None or not isinstance(metrics, dict) or not metrics:
        return None
    doc = load_history(source, now=None, history_dir=history_dir)
    smap = doc["series"]
    touched = False
    for key, m in metrics.items():
        if not isinstance(key, str) or not key or not isinstance(m, dict) or m.get("kind") not in ("percent", "balance"):
            continue
        val = _finite_number(m.get("value"))
        if val is None:
            continue
        reset = _normalize_history_reset(m.get("reset"))
        existing = smap.get(key)
        if not isinstance(existing, dict) or existing.get("kind") != m["kind"] or not _same_history_reset(existing.get("reset"), reset):
            existing = None
        series = {"kind": m["kind"], "reset": reset, "points": _merge_history_points(existing["points"] if existing else None, [sample_ts, val])}
        if m["kind"] == "balance":
            cur = m.get("currency") if (isinstance(m.get("currency"), str) and m["currency"].strip()) else (existing.get("currency") if existing else None)
            if isinstance(cur, str) and cur.strip():
                series["currency"] = cur.strip().upper()
        smap[key] = series
        touched = True
    if not touched:
        return None
    # 仅用当前 sample_ts 做过期截断基准，避免其他系列的异常未来时间戳误清所有正常系列
    doc = cleanup_history_document({"version": HISTORY_VERSION, "source": source, "series": smap}, now=sample_ts, source=source)
    _atomic_write_json(history_path(source, history_dir), doc, sort_keys=True, separators=(",", ":"))
    return doc


def collect_history_metrics(source, data, now=None):
    if source not in HISTORY_SOURCES or not isinstance(data, dict) or data.get("error"):
        return {}
    ts = _finite_number(now)
    ts = time.time() if ts is None else ts
    out = {}

    def put_pct(k, val, reset_raw):
        v = _finite_number(val)
        r = _normalize_history_reset(reset_raw)
        if v is not None and v >= 0 and not (r and r <= ts):
            out[k] = {"kind": "percent", "value": float(v), "reset": r}

    if source == "codex":
        put_pct("primary", data.get("primaryPct"), data.get("primaryResetsAt"))
        put_pct("secondary", data.get("secondaryPct"), data.get("secondaryResetsAt"))
    elif source == "claude":
        for k in ("session", "week", "extra"):
            w = data.get(k)
            if isinstance(w, dict):
                put_pct(k, w.get("pct"), parse_time(w.get("resetsAt")))
        for m in data.get("models") or []:
            if isinstance(m, dict):
                put_pct(_claude_model_series_key(m), m.get("pct"), parse_time(m.get("resetsAt")))
    elif source == "agy":
        for b in data.get("buckets") or []:
            if isinstance(b, dict):
                put_pct(_agy_bucket_series_key(b), b.get("usedPct"), b.get("resetsAt"))
    elif source == "cursor":
        cycle_r = _normalize_history_reset(parse_time(data.get("cycleEnd")))
        if not (cycle_r and cycle_r <= ts):
            for k, f in (("models", "modelsPct"), ("other", "otherPct"), ("total", "totalPct")):
                put_pct(k, data.get(f), cycle_r)
        grok = data.get("grok")
        if isinstance(grok, dict):
            put_pct("grok", grok.get("pct"), parse_time(grok.get("resetsAt")))
    elif source == "deepseek":
        total = _finite_number(data.get("total"))
        if total is not None and total >= 0:
            m = {"kind": "balance", "value": total, "reset": 0}
            if isinstance(data.get("currency"), str) and data["currency"].strip():
                m["currency"] = data["currency"].strip().upper()
            out["balance"] = m
    elif source == "commandcode":
        for k, _ in COMMANDCODE_WINDOWS:
            w = commandcode_active_window(data.get(k), ts)
            if w is not None and _normalize_history_reset(w.get("resetsAt")) > ts:
                put_pct(k, w["pct"], w["resetsAt"])
    return out


def record_histories(cfg, fetched, now, history_dir=None):
    results = {}
    for source, data in (fetched.items() if isinstance(fetched, dict) else ()):
        if source not in HISTORY_SOURCES or not isinstance(data, dict):
            continue
        try:
            menu, detail = source_places(cfg, source, default=(source not in ("agy", "commandcode")))
            if menu or detail:
                metrics = collect_history_metrics(source, data, now)
                if metrics:
                    append_history_samples(source, metrics, now, history_dir=history_dir)
                    results[source] = True
        except Exception:
            results[source] = False
    return results


def _enough_samples(pts):
    return len(pts) >= HISTORY_MIN_SAMPLES and pts[-1][0] - pts[0][0] >= HISTORY_MIN_SPAN_SECONDS


def trend_summary(kind, points, reset_at, now, currency=None):
    now_val = _finite_number(now)
    now_val = time.time() if now_val is None else now_val
    reset = _normalize_history_reset(reset_at)
    merged = _merge_history_points(points)
    recent = [p for p in merged if p[0] >= now_val - HISTORY_RATE_WINDOW_SECONDS]
    chosen = recent if _enough_samples(recent) else (merged if _enough_samples(merged) else (recent or merged))
    span = (chosen[-1][0] - chosen[0][0]) if len(chosen) >= 2 else 0.0
    rem_reset = (reset - now_val) if reset > 0 else None
    summary = {
        "kind": kind, "latest": merged[-1][1] if merged else None, "sampleCount": len(chosen),
        "spanSeconds": span, "values": [round(float(p[1]), 6) for p in chosen[-HISTORY_CHART_POINTS:]],
        "remainingSeconds": rem_reset,
    }
    if kind == "balance":
        summary["currency"] = currency.strip().upper() if (isinstance(currency, str) and currency.strip()) else "USD"
    if reset > 0 and reset <= now_val:
        return dict(summary, status="reset", slopePerHour=None, secondsToExhaust=None, enough=False)
    if not _enough_samples(chosen):
        return dict(summary, status="insufficient", slopePerHour=None, secondsToExhaust=None, enough=None)
    slope = (chosen[-1][1] - chosen[0][1]) / (chosen[-1][0] - chosen[0][0])
    sph = slope * 3600.0
    last_val = chosen[-1][1]
    if kind == "balance":
        if last_val <= 0:
            return dict(summary, status="empty", slopePerHour=sph, secondsToExhaust=0.0, enough=False)
        if slope < 0:
            return dict(summary, status="deplete", slopePerHour=sph, secondsToExhaust=last_val / (-slope), enough=False)
        return dict(summary, status="stable", slopePerHour=sph, secondsToExhaust=None, enough=None)
    if last_val >= 100.0:
        return dict(summary, status="exhausted", slopePerHour=sph, secondsToExhaust=0.0, enough=False)
    if slope <= 0:
        return dict(summary, status="flat", slopePerHour=sph, secondsToExhaust=None, enough=(True if rem_reset is not None else None))
    secs = (100.0 - last_val) / slope
    enough = (secs >= rem_reset - 1e-6) if rem_reset is not None else False
    return dict(summary, status=("enough" if enough else "deplete"), slopePerHour=sph, secondsToExhaust=secs, enough=(enough if rem_reset is not None else None))


def format_duration(seconds):
    num = _finite_number(seconds)
    if num is None or num < 60:
        return "不足 1 分钟"
    d, h, m = int(num // 86400), int((num % 86400) // 3600), int((num % 3600) // 60)
    if d > 0:
        return ("%d 天 %d 小时" % (d, h)) if h else ("%d 天" % d)
    if h > 0:
        return ("%d 小时 %d 分钟" % (h, m)) if m else ("%d 小时" % h)
    return "%d 分钟" % max(1, m)


def format_trend_text(summary):
    if not isinstance(summary, dict):
        return None
    status, kind = summary.get("status"), summary.get("kind")
    if (kind == "balance" and status == "empty") or (kind == "percent" and status == "exhausted"):
        return "额度已用尽"
    if kind in ("balance", "percent") and status == "deplete":
        return "预计还能用 %s" % format_duration(summary.get("secondsToExhaust"))
    return None


def build_trends(cfg, data_by_source, now, history_dir=None):
    trends = {}
    for source in HISTORY_SOURCES:
        data = data_by_source.get(source) if isinstance(data_by_source, dict) else None
        if not isinstance(data, dict) or data.get("error"):
            continue
        try:
            _, detail = source_places(cfg, source, default=(source not in ("agy", "commandcode")))
            if not detail:
                continue
            metrics = collect_history_metrics(source, data, now)
            if not metrics:
                continue
            smap = load_history(source, now=now, history_dir=history_dir)["series"]
            summaries = {}
            for key, m in metrics.items():
                if source == "commandcode" and commandcode_trend_suppressed(data.get(key)):
                    continue
                s = smap.get(key)
                if isinstance(s, dict) and s.get("kind") == m["kind"] and _same_history_reset(s.get("reset"), m.get("reset")):
                    summaries[key] = trend_summary(m["kind"], s.get("points") or [], m.get("reset"), now, currency=m.get("currency") or s.get("currency"))
            if summaries:
                trends[source] = summaries
        except Exception:
            continue
    return trends


# --------------------------------------------------------------------------
# 风控状态机（401/403 熔断、429 指数退避、防连点与时钟回拨保护）
# --------------------------------------------------------------------------

def parse_retry_after(header_value, now=None):
    if header_value is None:
        return None
    text = str(header_value).strip()
    if not text:
        return None
    if text.isascii() and text.isdigit():
        return float(int(text))
    import email.utils
    try:
        parsed = email.utils.parsedate_to_datetime(text)
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    delta = parsed.timestamp() - (time.time() if now is None else float(now))
    return max(0.0, delta) if math.isfinite(delta) else None


def compute_backoff_seconds(count, retry_after=None, now=None):
    step = max(1, int(count))
    delay = min(BACKOFF_MAX_SECONDS, BACKOFF_BASE_SECONDS * (2 ** min(step - 1, 10)))
    parsed = parse_retry_after(retry_after, now=now)
    if parsed is not None:
        delay = max(delay, parsed)
    return min(float(BACKOFF_MAX_SECONDS), float(delay))


def _guardrails_entry(state, key, create=False):
    if not isinstance(state, dict):
        return None
    g = state.get("guardrails")
    if not isinstance(g, dict):
        if not create:
            return None
        g = state["guardrails"] = {}
    e = g.get(key)
    if not isinstance(e, dict):
        if not create:
            return None
        e = g[key] = {}
    return e


def _cleanup_guardrails(state, key):
    g = state.get("guardrails") if isinstance(state, dict) else None
    if isinstance(g, dict):
        if isinstance(g.get(key), dict) and not g[key]:
            g.pop(key, None)
        if not g:
            state.pop("guardrails", None)


def _read_circuit(state, key):
    e = _guardrails_entry(state, key)
    c = e.get("circuit") if e else None
    if not isinstance(c, dict):
        return None
    st, cid, err = c.get("status"), c.get("credId"), c.get("error")
    if isinstance(st, bool) or st not in (401, 403) or not isinstance(cid, str) or not cid or not isinstance(err, str) or not err:
        return None
    return {"status": st, "credId": cid, "error": err}


def _read_backoff(state, key):
    e = _guardrails_entry(state, key)
    b = e.get("backoff") if e else None
    if not isinstance(b, dict):
        return None
    cnt, until = b.get("count"), _finite_number(b.get("until"))
    if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 1 or until is None:
        return None
    err = b.get("error") if (isinstance(b.get("error"), str) and b.get("error")) else "HTTP 429"
    return {"count": cnt, "until": until, "error": err}


def _set_circuit(state, key, status, cid, error, now):
    _guardrails_entry(state, key, create=True)["circuit"] = {"status": int(status), "credId": cid, "error": error, "ts": now}


def _clear_circuit(state, key):
    e = _guardrails_entry(state, key)
    if e is not None:
        e.pop("circuit", None)
        _cleanup_guardrails(state, key)


def _set_backoff(state, key, count, until, error, now):
    _guardrails_entry(state, key, create=True)["backoff"] = {"count": int(count), "until": float(until), "error": error, "ts": now}


def _clear_backoff(state, key):
    e = _guardrails_entry(state, key)
    if e is not None:
        e.pop("backoff", None)
        _cleanup_guardrails(state, key)


def _backoff_active(backoff, now):
    return backoff is not None and 0 < (backoff["until"] - now) <= BACKOFF_MAX_SECONDS


def resolve(enabled, fetcher, cached, fresh):
    if not enabled:
        return None, None, False, False
    if fresh and cached:
        return cached, None, False, False
    try:
        return fetcher(), None, False, False
    except CredentialError as exc:
        return None, str(exc), False, True
    except Exception as exc:
        return (cached, str(exc), True, False) if cached else (None, str(exc), False, False)


def skipped_result(cached, *errors):
    first_err = next((str(e) for e in errors if e), None)
    if isinstance(cached, dict) and not cached.get("error"):
        return (cached, first_err, True, False) if first_err else (cached, None, False, False)
    if isinstance(cached, dict) and cached.get("error"):
        return None, cached["error"], False, False
    return (None, first_err, False, False) if first_err else (None, None, False, False)


def read_last_error(raw_entry, current_cid=None):
    if isinstance(raw_entry, dict):
        msg = raw_entry.get("error")
        if not msg or ("credId" in raw_entry and raw_entry.get("credId") != current_cid):
            return None
        return str(msg)
    return raw_entry if (isinstance(raw_entry, str) and raw_entry) else None


def update_last_errors(last_errors, entries, skip_network=False):
    if skip_network:
        return
    for entry in entries:
        key, data, err, stale, cache_hit = entry[:5]
        has_cid = len(entry) == 6
        if err:
            last_errors[key] = {"error": str(err), "credId": entry[5]} if has_cid else err
        elif not cache_hit and not stale and data is not None and not data.get("error"):
            last_errors.pop(key, None)


def resolve_guarded(key, enabled, fetcher, cached, fresh, state, current_cid=None,
                    manual=False, now=None, skip_fetch=False, last_error=None,
                    bypass_backoff=True, allow_circuit_clear=False, recover=False):
    if not enabled:
        return None, None, False, False
    now_val = time.time() if now is None else float(now)
    if manual:
        fresh = False
    cached = cached if isinstance(cached, dict) else None
    fallback = cached if (cached and not cached.get("error") and not (current_cid is not None and cached.get("credId") and cached.get("credId") != current_cid)) else None
    circuit = _read_circuit(state, key)
    backoff = _read_backoff(state, key)
    if backoff is not None and (backoff["until"] - now_val) > BACKOFF_MAX_SECONDS:
        _clear_backoff(state, key)
        backoff = None
    active_backoff = backoff if _backoff_active(backoff, now_val) else None

    if skip_fetch:
        cached_err = cached.get("error") if (isinstance(cached, dict) and cached.get("error") and (not cached.get("credId") or cached.get("credId") == current_cid)) else None
        circ_err = circuit["error"] if (circuit and current_cid is not None and circuit["credId"] == current_cid) else None
        return skipped_result(fallback, cached_err, read_last_error(last_error, current_cid), circ_err, active_backoff["error"] if active_backoff else None)

    if circuit is not None:
        clear = False
        if recover:
            clear = True
        elif allow_circuit_clear:
            clear = True
        elif current_cid is not None and current_cid != circuit["credId"]:
            clear = True
        elif manual and current_cid is not None:
            # 网络源手动刷新可清熔断；Codex 等无凭据源由 allow_circuit_clear/recover 控制
            clear = True
        if clear:
            _clear_circuit(state, key)
            circuit = None
            if manual:
                fresh = False
        else:
            # 凭据熔断态绝不降级展示旧缓存数值
            return None, circuit["error"], False, True

    if active_backoff is not None:
        if manual and bypass_backoff:
            fresh = False
        elif manual and not bypass_backoff:
            return (fallback, active_backoff["error"], True, False) if fallback else (None, active_backoff["error"], False, False)
        else:
            return (fallback, active_backoff["error"], True, False) if fallback else (None, active_backoff["error"], False, False)

    if fresh and fallback:
        return fallback, None, False, False

    try:
        data = fetcher()
    except CredentialError as exc:
        if getattr(exc, "status", None) in (401, 403):
            cid = current_cid if current_cid else ("codex" if key == "codex" else None)
            if cid:
                _set_circuit(state, key, exc.status, cid, str(exc), now_val)
                _clear_backoff(state, key)
        return None, str(exc), False, True
    except Exception as exc:
        status = getattr(exc, "status", None)
        if status in (401, 403):
            cid = current_cid if current_cid else ("codex" if key == "codex" else None)
            if cid:
                _set_circuit(state, key, status, cid, str(exc), now_val)
                _clear_backoff(state, key)
            return None, str(exc), False, True
        if status == 429:
            cnt = (backoff["count"] if backoff is not None else 0) + 1
            delay = compute_backoff_seconds(cnt, getattr(exc, "retry_after", None), now=now_val)
            _set_backoff(state, key, cnt, now_val + delay, str(exc), now_val)
        return (fallback, str(exc), True, False) if fallback else (None, str(exc), False, False)

    _clear_circuit(state, key)
    _clear_backoff(state, key)
    return data, None, False, False


def manual_throttled(state, now):
    if not isinstance(state, dict):
        return False
    last, now_val = _finite_number(state.get("manualTs") or 0), _finite_number(now)
    if last is None or now_val is None:
        return False
    return 0 <= (now_val - last) < MANUAL_THROTTLE_SECONDS


def network_manual_skip(manual, state, now):
    if not manual:
        return False, False
    return (False, True) if manual_throttled(state, now) else (True, False)


# --------------------------------------------------------------------------
# JSON Payload 构建
# --------------------------------------------------------------------------

def latest_ts(*sources):
    stamps = [float(x.get("ts") or 0) for x in sources if x and x.get("error") is None]
    return max(stamps) if stamps else None


def short_reason(text):
    text = (text or "").strip()
    if text and not any(t in text for t in ("未配置", "密钥为空", "权限", "没有返回额度数据")):
        if any(t in text for t in ("HTTP 401", "HTTP 403", "登录已过期", "token 已失效", "密钥已失效", "密钥无效或已失效", "token 无效或已过期")):
            return "登录已过期"
    for prefix in ("Cursor ", "DeepSeek ", "Claude ", "Antigravity ", "Command Code "):
        text = text.replace(prefix, "")
    for sep in ("（", "(", "：", "，"):
        if sep in text:
            text = text.split(sep)[0]
    return text.strip() or "不可用"


def credential_status_entry(service, has_cred=None, err=None, data=None, circuit=None, current_cid=None):
    if has_cred is False:
        status = "missing"
    else:
        msg = err or ((data or {}).get("error") if isinstance(data, dict) else None) or ""
        if "未配置" in msg or "密钥为空" in msg:
            status = "missing"
        elif circuit and circuit.get("status") in (401, 403) and (current_cid is None or circuit.get("credId") == current_cid):
            status = "invalid"
        elif any(t in msg for t in ("401", "403", "密钥已失效", "token 已失效", "已过期")):
            status = "invalid"
        else:
            status = "configured"
    return {"status": status, "service": service}


def build_credential_states(cfg, cursor=None, cursor_err=None, deepseek=None, deepseek_err=None,
                            claude=None, claude_err=None, cred_ids=None, state=None,
                            commandcode=None, commandcode_err=None):
    cred_ids = cred_ids or {}
    specs = (
        ("claude", claude_service_name(cfg), claude_err, claude),
        ("cursor", CURSOR_TOKEN_SERVICE, cursor_err, cursor),
        ("deepseek", cfg["deepseek"]["keychainService"], deepseek_err, deepseek),
        ("commandcode", commandcode_service_name(cfg), commandcode_err, commandcode),
    )
    out = {}
    for key, svc, err, data in specs:
        menu, detail = source_places(cfg, key, default=(key != "commandcode"))
        if not (menu or detail):
            continue
        out[key] = credential_status_entry(
            svc,
            has_cred=(cred_ids[key] is not None) if key in cred_ids else None,
            err=err, data=data,
            circuit=_read_circuit(state, key) if state is not None else None,
            current_cid=cred_ids.get(key),
        )
    return out


def _col_source_id(col):
    lbl = col.get("label") or ""
    if lbl.startswith("Cursor /"):
        return "cursor"
    return {"ChatGPT": "codex", "Claude": "claude", "Antigravity": "agy", "Cursor": "cursor", "DeepSeek": "deepseek", "CommandCode": "commandcode", "Command Code": "commandcode"}.get(lbl)


def build_payload(cfg, cursor, cursor_err, cursor_stale, deepseek, deepseek_err, deepseek_stale,
                  codex, codex_err, codex_stale, claude=None, claude_err=None, claude_stale=False,
                  agy=None, agy_err=None, agy_stale=False, credentials=None, trends=None,
                  commandcode=None, commandcode_err=None, commandcode_stale=False):
    warn, danger = float(cfg["thresholds"]["warn"]), float(cfg["thresholds"]["danger"])
    low_bal = float(cfg["deepseek"]["lowBalanceThreshold"])
    width, show_bars = int(cfg["display"]["barWidth"]), bool(cfg["display"]["showBars"])
    places = {k: source_places(cfg, k, default=(k not in ("agy", "commandcode"))) for k in SOURCE_ORDER_DEFAULT}
    cc_windows = commandcode_active_windows(commandcode)
    cc_err = commandcode_err or (commandcode.get("error") if isinstance(commandcode, dict) else None)
    ds_low, ds_unavail = deepseek_balance_state(deepseek, low_bal)

    # ---------- 菜单栏多列 ----------
    columns = []
    def add_col(label, value, tone):
        columns.append({"label": label, "value": value, "color": COLOR[tone]})

    if places["codex"][0]:
        if codex:
            p, s = codex.get("primaryPct", 0.0), codex.get("secondaryPct", 0.0)
            add_col("ChatGPT", "%d%%\u200a/\u200a%d%%" % (int(round(p)), int(round(s))), level(max(p, s), warn, danger))
        elif codex_err:
            add_col("ChatGPT", "--", "danger")
    if places["claude"][0]:
        cp = claude_primary_pcts(claude)
        if cp:
            add_col("Claude", claude_column_value(cp), level(max(cp), warn, danger))
        elif claude_err or (claude or {}).get("error"):
            add_col("Claude", "--", "danger")
    if places["agy"][0]:
        if agy and agy.get("buckets"):
            by_id = {b.get("id"): _finite_number(b.get("usedPct")) for b in agy["buckets"]}
            pcts = [by_id[k] for k in ("gemini-5h", "gemini-weekly") if by_id.get(k) is not None]
            if pcts:
                add_col("Antigravity", "\u200a/\u200a".join("%d%%" % int(round(p)) for p in pcts), level(max(pcts), warn, danger))
        elif agy_err:
            add_col("Antigravity", "--", "danger")
    if places["cursor"][0]:
        if cursor:
            mp, op = cursor.get("modelsPct", 0.0), cursor.get("otherPct", 0.0)
            gp = (cursor.get("grok") or {}).get("pct")
            val = "%d%%\u200a/\u200a%d%%" % (int(round(mp)), int(round(op)))
            lv = max(mp, op)
            if gp is not None:
                val += "\u200a/\u200a%d%%" % int(round(float(gp)))
                lv = max(lv, float(gp))
            add_col("Cursor / Grok Bot" if gp is not None else "Cursor", val, level(lv, warn, danger))
        elif cursor_err:
            add_col("Cursor", "--", "danger")
    if places["deepseek"][0]:
        if deepseek and deepseek.get("total"):
            add_col("DeepSeek", "%s%s" % (currency_symbol(deepseek.get("currency")), deepseek["total"]), "danger" if (ds_low or ds_unavail) else "ok")
        elif deepseek_err or (deepseek or {}).get("error"):
            add_col("DeepSeek", "--", "danger")
    if places["commandcode"][0]:
        if commandcode and not cc_err and cc_windows:
            pcts = [w["pct"] for _, _, w in cc_windows]
            tone = "danger" if any(w["exceeded"] for _, _, w in cc_windows) else level(max(pcts), warn, danger)
            add_col("CommandCode", claude_column_value(pcts), tone)
        elif commandcode or cc_err:
            add_col("CommandCode", "--", "danger")

    order = source_order(cfg)
    rank = {k: i for i, k in enumerate(order)}
    columns = [c for _, c in sorted(enumerate(columns), key=lambda x: (rank.get(_col_source_id(x[1]), len(rank)), x[0]))]

    # ---------- 下拉详情 ----------
    sep = {"kind": "sep"}
    def item(title, **kw):
        e = {"kind": "item", "title": title}
        for k, v in kw.items():
            if v:
                e[k] = v
        return e
    def meter_fields(pct):
        return (meter_geometry(pct, width) or {}) if show_bars else {}
    def section_title(name):
        return {"kind": "item", "style": "title", "segments": [{"text": name, "tone": "title", "emphasis": "semibold"}]}
    def metric_row(label, pct, forced_tone=None):
        e = {"kind": "item", "style": "metric", "tabs": [LABEL_TAB], "tabsRight": [PERCENT_RIGHT], "segments": [
            {"text": "\t%s" % label, "tone": "label"},
            {"text": "\t%.1f%%" % pct, "tone": forced_tone or level(pct, warn, danger), "emphasis": "semibold", "tabular": True},
        ]}
        e.update(meter_fields(pct))
        return e
    def note(title, tone="secondary"):
        return item(title, tone=tone, style="note", size=12, tabs=[LABEL_TAB])
    def reset_row(resets_at, label="重置时间"):
        return note("\t%s  %s · %s" % (label, fmt_clock(resets_at), countdown(resets_at * 1000, with_minutes=False)))
    def trend_row(source, key):
        summary = (trends.get(source) or {}).get(key) if isinstance(trends, dict) else None
        text = format_trend_text(summary)
        if not text:
            return None
        tone = "label" if summary.get("status") in ("exhausted", "empty") else "secondary"
        return {"kind": "item", "style": "note", "size": 12, "tabs": [LABEL_TAB], "segments": [{"text": "\t" + text, "tone": tone, "emphasis": "semibold"}]}
    def empty_rows(name, reason, follow=None, action=None, service=None, source=None):
        rows = [{"kind": "item", "style": "title", "segments": [{"text": name, "tone": "danger", "emphasis": "semibold"}, {"text": " · " + short_reason(reason), "tone": "secondary"}]}]
        if follow:
            rows.append(item(follow, action=action, service=service) if action else item(follow, tone="secondary"))
        if source:
            rows.append(item("去设置…", action="open-settings", source=source))
        return rows
    def append_window(blk, source, key, label, pct, resets_at=0, forced_tone=None, suppress_trend=False):
        blk.append(metric_row(label, pct, forced_tone=forced_tone))
        if resets_at:
            blk.append(reset_row(resets_at))
        if not suppress_trend:
            tr = trend_row(source, key)
            if tr:
                blk.append(tr)

    blocks = {k: [] for k in SOURCE_ORDER_DEFAULT}

    if places["codex"][1]:
        blk = blocks["codex"]
        if codex:
            blk.extend([sep, section_title("ChatGPT")])
            append_window(blk, "codex", "primary", "5小时额度", codex.get("primaryPct", 0.0), codex.get("primaryResetsAt", 0))
            append_window(blk, "codex", "secondary", "周额度", codex.get("secondaryPct", 0.0), codex.get("secondaryResetsAt", 0))
        elif codex_err:
            blk.extend([sep] + empty_rows("ChatGPT 不可用", codex_err, source="codex"))

    if places["claude"][1]:
        blk = blocks["claude"]
        c_rows = []
        if isinstance(claude, dict) and not claude.get("error"):
            for k, lbl in (("session", "5小时额度"), ("week", "周额度")):
                if claude.get(k):
                    c_rows.append((k, lbl, claude[k]))
            for m in claude.get("models") or []:
                if isinstance(m, dict) and m.get("pct") is not None:
                    c_rows.append((_claude_model_series_key(m), m.get("label") or "模型", m))
            if claude.get("extra"):
                c_rows.append(("extra", "额外用量", claude["extra"]))
        if c_rows:
            blk.extend([sep, section_title("Claude")])
            for k, lbl, w in c_rows:
                pct = _window_pct(w)
                if pct is not None:
                    append_window(blk, "claude", k, _clean_label(lbl, "额度"), pct, w.get("resetsAt") or 0)
        elif claude_err or (claude or {}).get("error") or isinstance(claude, dict):
            blk.extend([sep] + empty_rows("Claude 不可用", claude_err or (claude or {}).get("error") or "读取失败", "配置 Claude 密钥", action="configure-claude-key", service=claude_service_name(cfg), source="claude"))

    if places["agy"][1]:
        blk = blocks["agy"]
        if agy and agy.get("buckets"):
            blk.extend([sep, section_title("Antigravity")])
            for b in agy["buckets"]:
                append_window(blk, "agy", _agy_bucket_series_key(b), b["label"], b["usedPct"], b.get("resetsAt") or 0)
        elif agy_err:
            blk.extend([sep] + empty_rows("Antigravity 不可用", agy_err, AGY_SETUP_HINT, source="agy"))

    if places["cursor"][1]:
        blk = blocks["cursor"]
        if cursor:
            blk.append(sep)
            total_pct = cursor.get("totalPct")
            if total_pct is None:
                blk.append(section_title(read_cursor_plan_label()))
            else:
                e = {"kind": "item", "style": "title", "tabsRight": [PERCENT_RIGHT], "segments": [
                    {"text": read_cursor_plan_label(), "tone": "title", "emphasis": "semibold"},
                    {"text": "\t%.1f%%" % total_pct, "tone": level(total_pct, warn, danger), "emphasis": "semibold", "tabular": True},
                ]}
                e.update(meter_fields(total_pct))
                blk.append(e)
                tr = trend_row("cursor", "total")
                if tr:
                    blk.append(tr)
            append_window(blk, "cursor", "models", "Cursor Models", cursor.get("modelsPct", 0.0))
            append_window(blk, "cursor", "other", "Others Models", cursor.get("otherPct", 0.0))
            if cursor.get("cycleEnd"):
                blk.append(note("\t计费周期  %s → %s" % (fmt_clock(cursor.get("cycleStart", 0) / 1000.0), fmt_clock(cursor["cycleEnd"] / 1000.0))))
                blk.append(note("\t重置倒计时  %s" % countdown(cursor["cycleEnd"])))
            grok = cursor.get("grok")
            if isinstance(grok, dict) and grok.get("pct") is not None:
                append_window(blk, "cursor", "grok", "Grok Bot", float(grok["pct"]), float(grok.get("resetsAt") or 0))
            exp = cursor.get("tokenExp")
            segs = []
            if exp:
                left, txt = exp - time.time(), fmt_clock(exp)
                if left <= 0:
                    st_txt, st_tone = "Token 已过期  %s" % txt, "danger"
                elif left < 7 * 86400:
                    st_txt, st_tone = "Token %d 天后过期  %s" % (left // 86400, txt), "warn"
                else:
                    st_txt, st_tone = "Token 有效至  %s" % txt, "secondary"
                segs = [{"text": "\t" + st_txt, "tone": st_tone}, {"text": " · 更换 token"}]
            else:
                segs = [{"text": "\t更换 token"}]
            blk.append({"kind": "item", "action": "configure-cursor-token", "style": "note", "size": 12, "tabs": [LABEL_TAB], "segments": segs})
        elif cursor_err:
            blk.extend([sep] + empty_rows("Cursor 不可用", cursor_err, "配置 Cursor token", action="configure-cursor-token", source="cursor"))

    if places["deepseek"][1]:
        blk = blocks["deepseek"]
        blk.append(sep)
        ds_err = deepseek_err or (deepseek or {}).get("error") or (None if deepseek else "读取失败")
        if ds_err:
            blk.extend(empty_rows("DeepSeek 不可用", ds_err, "配置 DeepSeek 密钥", action="configure-deepseek-key", service=cfg["deepseek"]["keychainService"], source="deepseek"))
        else:
            sym = currency_symbol(deepseek.get("currency"))
            amt_tone = "danger" if ds_unavail else ("warn" if ds_low else "ok")
            blk.append({"kind": "item", "style": "title", "segments": [
                {"text": "DeepSeek", "tone": "title", "emphasis": "semibold"},
                {"text": "  余额", "tone": "label"},
                {"text": "  %s%s" % (sym, deepseek.get("total") or "--"), "tone": amt_tone, "emphasis": "semibold", "tabular": True},
            ]})
            blk.append(note("\t赠金余额 %s%s · 充值余额 %s%s" % (sym, deepseek.get("granted") or "0", sym, deepseek.get("toppedUp") or "0")))
            tr = trend_row("deepseek", "balance")
            if tr:
                blk.append(tr)
            if ds_unavail:
                blk.append(note("\t余额不足，已无法发起请求", tone="danger"))
                blk.append(item("\t去充值 ↗", href="https://platform.deepseek.com/top_up", tabs=[LABEL_TAB]))

    if places["commandcode"][1]:
        blk = blocks["commandcode"]
        if cc_err:
            blk.append(sep)
            if "未配置" in cc_err or "密钥为空" in cc_err:
                blk.append({"kind": "item", "style": "title", "segments": [{"text": "Command Code", "tone": "title", "emphasis": "semibold"}, {"text": " · " + short_reason(cc_err), "tone": "secondary"}]})
            else:
                blk.extend(empty_rows("Command Code 不可用", cc_err))
            blk.append(item("去设置…", action="open-settings", source="commandcode"))
        elif not isinstance(commandcode, dict):
            blk.extend([sep] + empty_rows("Command Code 不可用", "读取失败", source="commandcode"))
        else:
            monthly = commandcode.get("monthly")
            m_row = None
            if isinstance(monthly, dict) and monthly.get("kind") == "percent" and _finite_number(monthly.get("pct")) is not None:
                mp = min(max(_finite_number(monthly["pct"]), 0.0), 100.0)
                m_row = metric_row("月度额度", mp, forced_tone=("danger" if (monthly.get("exceeded") is True or mp >= 100.0) else level(mp, warn, danger)))
            elif isinstance(monthly, dict) and monthly.get("kind") == "balance" and _finite_number(monthly.get("remaining")) is not None:
                m_row = {"kind": "item", "style": "metric", "tabs": [LABEL_TAB], "tabsRight": [PERCENT_RIGHT], "segments": [
                    {"text": "\t月度余额", "tone": "label"}, {"text": "\t%s" % format_credits(monthly["remaining"]), "tone": "label", "tabular": True},
                ]}
            if not cc_windows and m_row is None:
                blk.extend([sep] + empty_rows("Command Code 不可用", "没有可展示的额度", source="commandcode"))
            else:
                blk.extend([sep, section_title("Command Code")])
                for k, lbl, w in cc_windows:
                    append_window(blk, "commandcode", k, lbl, w["pct"], _finite_number(w.get("resetsAt")) or 0, forced_tone=("danger" if w["exceeded"] else level(w["pct"], warn, danger)), suppress_trend=commandcode_trend_suppressed(w))
                if m_row is not None:
                    blk.append(m_row)
                    m_reset = _finite_number(monthly.get("resetsAt")) if (isinstance(monthly, dict) and monthly.get("kind") == "percent") else None
                    if m_reset and m_reset > time.time():
                        blk.append(reset_row(m_reset, label="月结时间"))

    menu = [row for k in order for row in blocks[k]] + [sep]
    sources_map = {
        "cursor": (cursor, cursor_stale), "deepseek": (deepseek, deepseek_stale), "codex": (codex, codex_stale),
        "claude": (claude, claude_stale), "agy": (agy, agy_stale), "commandcode": (commandcode, commandcode_stale),
    }
    stale = any((places[k][0] or places[k][1]) and st for k, (_, st) in sources_map.items())
    if stale:
        menu.append(item("数据为缓存值（刷新失败）", tone="warn", style="note", size=12))
    shown = {k: (d if (places[k][0] or places[k][1]) else None) for k, (d, _) in sources_map.items()}
    data_ts = latest_ts(*shown.values())
    updated_text = ("上次更新 %s" % datetime.fromtimestamp(data_ts).strftime("%H:%M:%S")) if data_ts is not None else "暂无数据"
    menu.append({"kind": "item", "refresh": True, "segments": [{"text": updated_text, "tone": "secondary"}, {"text": " · 手动刷新"}]})

    notify_on, alert_list = True, []
    try:
        import notify
        notify_on = notify.notifications_enabled(cfg)
        alert_list = notify.collect_alerts(cfg, shown["cursor"], shown["deepseek"], shown["codex"], level, shown["claude"], shown["agy"], shown["commandcode"])
    except Exception:
        alert_list = []

    if credentials is None:
        credentials = build_credential_states(
            cfg, cursor=cursor, cursor_err=cursor_err, deepseek=deepseek, deepseek_err=deepseek_err,
            claude=claude, claude_err=claude_err, commandcode=commandcode, commandcode_err=commandcode_err,
        )
    return {
        "updatedAtEpoch": time.time(), "stale": stale, "columns": columns, "menu": menu,
        "sourceOrder": order, "notificationsEnabled": notify_on, "alerts": alert_list, "credentials": credentials,
    }


# --------------------------------------------------------------------------
# 并发采集引擎与常驻 Worker
# --------------------------------------------------------------------------

def _keychain_db_fingerprint():
    """读取 login keychain 文件的 stat 指纹，未改动时常驻 worker 跳过重复 security 子进程。"""
    kc_dir = os.path.join(HOME, "Library", "Keychains")
    try:
        stamps = []
        with os.scandir(kc_dir) as it:
            for e in it:
                if e.name.endswith(".keychain-db") or e.name.endswith(".keychain"):
                    st = e.stat(follow_symlinks=False)
                    stamps.append((e.name, st.st_ino, st.st_mtime_ns, st.st_size))
        return tuple(sorted(stamps)) if stamps else None
    except OSError:
        return None


class WorkerContext:
    """常驻 worker 内存缓存：复用配置、Codex 增量索引和线程安全的 Keychain 指纹缓存。"""

    def __init__(self):
        self.cfg_sig = None
        self.cfg = None
        self.kc_lock = threading.Lock()
        self.kc_fp = None
        self.kc_secrets = {}  # (key, service) -> (secret_or_none, cred_id_or_none)

    def get_config(self):
        try:
            st = os.stat(CONFIG_PATH)
            sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if sig is not None and sig == self.cfg_sig and self.cfg is not None:
            return self.cfg
        self.cfg = load_config()
        self.cfg_sig = sig
        return self.cfg

    def invalidate_keychain(self):
        with self.kc_lock:
            self.kc_fp = None
            self.kc_secrets.clear()

    def prepare_keychain_snapshot(self, force=False):
        """进入线程池前单次校验 Keychain DB 指纹并原子返回缓存快照，消除多线程读写竞争。"""
        fp = _keychain_db_fingerprint()
        with self.kc_lock:
            if force or fp is None or fp != self.kc_fp:
                self.kc_fp = fp
                self.kc_secrets.clear()
            return fp, dict(self.kc_secrets)

    def store_keychain_results(self, fp, updates):
        if fp is None or not updates:
            return
        with self.kc_lock:
            if self.kc_fp == fp:
                self.kc_secrets.update(updates)


def _provider_service(key, cfg):
    return {
        "cursor": CURSOR_TOKEN_SERVICE,
        "claude": claude_service_name(cfg),
        "deepseek": cfg["deepseek"]["keychainService"],
        "commandcode": commandcode_service_name(cfg),
    }[key]


def _read_provider_secret_uncached(key, svc):
    readers = {
        "cursor": read_cursor_token,
        "claude": lambda: read_claude_key(svc),
        "deepseek": lambda: read_deepseek_key(svc),
        "commandcode": lambda: read_commandcode_key(svc),
    }
    try:
        secret = readers[key]()
        return secret, cred_id(secret)
    except (CredentialError, RuntimeError):
        return None, None


def _read_provider_secret(key, cfg, ctx=None, force=False):
    svc = _provider_service(key, cfg)
    cache_key = (key, svc)
    fp = None
    if ctx is not None:
        fp, snap = ctx.prepare_keychain_snapshot(force=force)
        if not force and fp is not None and cache_key in snap:
            return snap[cache_key]
    res = _read_provider_secret_uncached(key, svc)
    if ctx is not None and fp is not None:
        ctx.store_keychain_results(fp, {cache_key: res})
    return res


def run_refresh(manual=False, ctx=None, recover=False, recover_codex=False, **kwargs):
    cfg = ctx.get_config() if ctx is not None else load_config()
    state = load_state()
    now = time.time()
    manual_net, skip_net = network_manual_skip(manual, state, now)
    recover_set = set()
    if recover is True:
        recover_set.add("codex")
    if recover is False:
        pass
    if isinstance(recover, str):
        recover_set.add(recover)
    if isinstance(recover, (list, tuple, set)):
        recover_set.update(recover)
    if recover_codex or kwargs.get("recoverCodex") or kwargs.get("recover_codex"):
        recover_set.add("codex")
    if isinstance(state.get("codexRecover"), (int, float)) and state.get("codexRecover"):
        recover_set.add("codex")
        state.pop("codexRecover", None)
    last_errors = state.get("lastErrors") if isinstance(state.get("lastErrors"), dict) else {}
    ttl = cfg["display"]["cacheSeconds"]

    def cached(key):
        v = state.get(key)
        return v if isinstance(v, dict) else None

    enabled = {k: any(source_places(cfg, k, default=(k not in ("agy", "commandcode")))) for k in SOURCE_ORDER_DEFAULT}
    net_keys = ("claude", "cursor", "deepseek", "commandcode")

    # 1. 进入线程池前统一检查 Keychain 指纹，仅将未命中缓存的启用源提交线程池并发读取
    secrets, cred_snapshot = {}, {k: None for k in net_keys}
    active_net = [k for k in net_keys if enabled[k]]
    if active_net:
        kc_fp, kc_snap = ctx.prepare_keychain_snapshot(force=manual_net) if ctx is not None else (None, {})
        to_read = []
        for k in active_net:
            svc = _provider_service(k, cfg)
            ck = (k, svc)
            if not manual_net and kc_fp is not None and ck in kc_snap:
                secrets[k], cred_snapshot[k] = kc_snap[ck]
            else:
                to_read.append((k, svc, ck))
        if to_read:
            from concurrent.futures import ThreadPoolExecutor
            fetched_kc = {}
            with ThreadPoolExecutor(max_workers=len(to_read)) as pool:
                futs = {(k, ck): pool.submit(_read_provider_secret_uncached, k, svc) for k, svc, ck in to_read}
                for (k, ck), fut in futs.items():
                    res = fut.result()
                    secrets[k], cred_snapshot[k] = res
                    fetched_kc[ck] = res
            if ctx is not None and kc_fp is not None:
                ctx.store_keychain_results(kc_fp, fetched_kc)

    def is_fresh(key, local=False):
        c = cached(key)
        if not c or c.get("error"):
            return False
        if not local and key != "agy":
            cid = cred_snapshot.get(key)
            if not cid or c.get("credId") != cid:
                return False
            if key == "cursor" and "grok" not in c:
                return False
        ts = _finite_number(c.get("ts") or 0)
        limit = ttl["local"] if local else ttl["fetch"]
        return ts is not None and 0 <= (now - ts) < limit

    fresh_map = {k: (is_fresh(k, local=(k == "codex")) if enabled[k] else False) for k in SOURCE_ORDER_DEFAULT}

    # 2. 并发执行所有到期数据源采集（各源只读写各自状态槽）
    fetchers = {
        "cursor": lambda: fetch_cursor(token=secrets.get("cursor")),
        "deepseek": lambda: fetch_deepseek(cfg["deepseek"]["keychainService"], key=secrets.get("deepseek")),
        "claude": lambda: fetch_claude(claude_service_name(cfg), key=secrets.get("claude")),
        "commandcode": lambda: fetch_commandcode(commandcode_service_name(cfg), key=secrets.get("commandcode")),
        "codex": lambda: fetch_codex(),
        "agy": fetch_agy,
    }
    results = {}
    cache_hits = {k: False for k in SOURCE_ORDER_DEFAULT}
    guard_keys = net_keys + ("codex",)
    sub_states = {k: {"guardrails": {k: dict((state.get("guardrails") or {}).get(k) or {})}} for k in guard_keys}

    def run_one(k):
        if k in net_keys:
            cache_hits[k] = bool(enabled[k] and not skip_net and not manual_net and fresh_map[k] and cached(k) is not None)
            return resolve_guarded(
                k, enabled[k], fetchers[k], cached(k), fresh_map[k], sub_states[k],
                current_cid=cred_snapshot[k] if enabled[k] else None,
                manual=manual_net, skip_fetch=skip_net, last_error=last_errors.get(k), now=now,
            )
        if k == "codex":
            c = cached("codex")
            cache_hits["codex"] = bool(enabled["codex"] and not manual and fresh_map["codex"] and c is not None and not c.get("error"))
            return resolve_guarded(
                "codex", enabled["codex"], fetchers["codex"], c, fresh_map["codex"] and not manual,
                sub_states["codex"], current_cid=None, manual=manual, skip_fetch=skip_net,
                last_error=last_errors.get("codex"), now=now, bypass_backoff=False,
                allow_circuit_clear=False, recover=("codex" in recover_set),
            )
        # agy
        if not enabled["agy"]:
            return None, None, False, False
        agy_failed = cached("agyFailed") or {}
        if skip_net:
            return skipped_result(cached("agy"), agy_failed.get("error"), last_errors.get("agy"))
        fail_ts = _finite_number(agy_failed.get("ts") or 0)
        if not manual_net and fail_ts is not None and 0 <= (now - fail_ts) < ttl["fetch"]:
            c = cached("agy")
            return c, agy_failed.get("error") or "读取失败", c is not None, False
        cache_hits["agy"] = bool(fresh_map["agy"] and not manual_net and cached("agy") is not None)
        res = resolve(True, fetchers["agy"], cached("agy"), fresh_map["agy"] and not manual_net)
        return res

    active_all = [k for k in SOURCE_ORDER_DEFAULT if enabled[k]]
    if active_all:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=len(active_all)) as pool:
            futs = {k: pool.submit(run_one, k) for k in active_all}
            for k, fut in futs.items():
                results[k] = fut.result()
    for k in SOURCE_ORDER_DEFAULT:
        results.setdefault(k, (None, None, False, False))

    # 合并 guardrails 子状态回主 state
    merged_guardrails = dict(state.get("guardrails") or {})
    for k in guard_keys:
        g_entry = (sub_states[k].get("guardrails") or {}).get(k)
        if g_entry:
            merged_guardrails[k] = g_entry
        else:
            merged_guardrails.pop(k, None)
    if merged_guardrails:
        state["guardrails"] = merged_guardrails
    else:
        state.pop("guardrails", None)

    if enabled["agy"] and not skip_net:
        agy_err = results["agy"][1]
        if agy_err and agy_err != "未安装":
            state["agyFailed"] = {"ts": now, "error": agy_err}
        else:
            state.pop("agyFailed", None)
    if manual_net:
        state["manualTs"] = now

    data_map = {k: results[k][0] for k in SOURCE_ORDER_DEFAULT}
    data_map["agy"] = apply_agy_reset(data_map["agy"])

    for k in SOURCE_ORDER_DEFAULT:
        d, drop = data_map[k], results[k][3]
        if drop:
            state.pop(k, None)
        elif d is not None and not d.get("error"):
            state[k] = d

    err_entries = [
        (k, data_map[k], results[k][1], results[k][2], fresh_map[k] and not manual_net, cred_snapshot[k])
        for k in net_keys
    ] + [("codex", data_map["codex"], results["codex"][1], results["codex"][2], fresh_map["codex"] and not manual)] + [("agy", data_map["agy"], results["agy"][1], results["agy"][2], fresh_map["agy"] and not manual_net)]
    update_last_errors(last_errors, err_entries, skip_network=skip_net)
    if last_errors:
        state["lastErrors"] = last_errors
    else:
        state.pop("lastErrors", None)
    state.pop("ts", None)
    save_state(state)

    fetched = {
        k: data_map[k]
        for k in SOURCE_ORDER_DEFAULT
        if enabled[k] and not cache_hits[k] and not results[k][2] and not results[k][1]
        and (k == "codex" or not skip_net) and isinstance(data_map[k], dict) and not data_map[k].get("error")
    }
    try:
        record_histories(cfg, fetched, now)
    except Exception:
        pass
    try:
        trends = build_trends(cfg, {k: (data_map[k] if enabled[k] else None) for k in SOURCE_ORDER_DEFAULT}, now)
    except Exception:
        trends = {}

    credentials = build_credential_states(
        cfg,
        cursor=data_map["cursor"], cursor_err=results["cursor"][1],
        deepseek=data_map["deepseek"], deepseek_err=results["deepseek"][1],
        claude=data_map["claude"], claude_err=results["claude"][1],
        commandcode=data_map["commandcode"], commandcode_err=results["commandcode"][1],
        cred_ids=cred_snapshot, state=state,
    )
    return build_payload(
        cfg,
        data_map["cursor"], results["cursor"][1], results["cursor"][2],
        data_map["deepseek"], results["deepseek"][1], results["deepseek"][2],
        data_map["codex"], results["codex"][1], results["codex"][2],
        data_map["claude"], results["claude"][1], results["claude"][2],
        data_map["agy"], results["agy"][1], results["agy"][2],
        commandcode=data_map["commandcode"], commandcode_err=results["commandcode"][1], commandcode_stale=results["commandcode"][2],
        credentials=credentials, trends=trends,
    )


def run_worker():
    """常驻 NDJSON worker：消灭每 60s 的 bash + python3 进程启停与模块重解析开销。"""
    import notify
    def _handle_term(signum, frame):
        _kill_current_codex()
        raise SystemExit(0)
    try:
        signal.signal(signal.SIGTERM, _handle_term)
        signal.signal(signal.SIGINT, _handle_term)
    except Exception:
        pass
    ctx = WorkerContext()
    verifiers = {"cursor": verify_cursor_token, "deepseek": verify_deepseek_key, "claude": verify_claude_key, "commandcode": verify_commandcode_key}
    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            cmd = req.get("cmd") if isinstance(req, dict) else None
            if cmd == "ping":
                out = {"ok": True}
            elif cmd == "refresh":
                out = run_refresh(manual=bool(req.get("manual")), ctx=ctx)
            elif cmd == "plan-notifications":
                out = notify.cli_plan(req)
            elif cmd == "verify" and req.get("kind") in verifiers:
                out = verifiers[req["kind"]](req.get("secret") or "")
            elif cmd == "store-keychain":
                store_keychain(req.get("service") or "", req.get("secret") or "")
                ctx.invalidate_keychain()
                out = {"ok": True}
            else:
                out = {"ok": False, "error": "unknown command"}
        except Exception as exc:
            out = {"ok": False, "error": str(exc)}
        sys.stdout.write(json.dumps(out, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def self_test():
    tests_dir = os.path.join(BASE_DIR, "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    import test_report
    return test_report.run_all()


def main():
    argv = sys.argv[1:]
    if argv == ["--self-test"]:
        sys.exit(self_test())
    if argv == ["--worker"]:
        run_worker()
        return
    for flag, verifier in (
        ("--verify-cursor-token", verify_cursor_token),
        ("--verify-deepseek-key", verify_deepseek_key),
        ("--verify-claude-key", verify_claude_key),
        ("--verify-commandcode-key", verify_commandcode_key),
    ):
        if flag in argv:
            sys.stdout.write(json.dumps(verifier(sys.stdin.read()), ensure_ascii=False) + "\n")
            return
    if "--store-keychain" in argv:
        idx = argv.index("--store-keychain")
        if idx + 1 >= len(argv):
            sys.stderr.write("缺少 Keychain 服务名\n")
            sys.exit(2)
        try:
            store_keychain(argv[idx + 1], sys.stdin.read())
        except Exception as exc:
            sys.stderr.write("%s\n" % exc)
            sys.exit(1)
        return
    payload = run_refresh(manual=("--manual" in argv))
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
