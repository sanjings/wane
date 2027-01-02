#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wane 额度采集、缓存风控、趋势计算与结构化输出（支持单次 --json 与常驻 --worker）。"""

import base64
import errno
import fcntl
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
HISTORY_DIR = os.path.join(CACHE_DIR, "history")

CURSOR_USAGE_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetCurrentPeriodUsage"
CURSOR_GROK_URL = "https://api2.cursor.sh/aiserver.v1.DashboardService/GetSandUsageStatus"
CURSOR_TOKEN_SERVICE = "cursor-access-token"
CURSOR_DB = os.path.join(HOME, "Library", "Application Support", "Cursor", "User", "globalStorage", "state.vscdb")
PLAN_NAMES = {"free": "Cursor Free", "pro": "Cursor Pro", "pro_plus": "Cursor Pro+", "ultra": "Cursor Ultra", "team": "Cursor Team"}
DEEPSEEK_BALANCE_URL = "https://api.deepseek.com/user/balance"
CLAUDE_KEYCHAIN_SERVICE = "claude-session-key"
CLAUDE_MODE_STATUSLINE = "statusline"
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
CODEX_MANUAL_RECOVERY_STATUSES = (
    "未安装 Codex", "未登录 Codex", "已安装，待登录", "登录已过期", "请重新登录 Codex",
)
CLAUDE_WAITING_FIRST_SYNC_HINT = "在 Claude Code 对话一次后自动同步"
CLAUDE_RESET_WAITING_HINT = "已重置，待 Claude Code 下次对话同步"
SOURCE_ORDER_DEFAULT = ("codex", "claude", "agy", "cursor", "deepseek", "commandcode")
AGY_TIMEOUT = 30
AGY_PROBE_TIMEOUT = 5
AGY_USAGE_COMMAND = ("usage", "--json")
AGY_LEGACY_COMMAND = ("--print", "/usage", "--output-format", "json")
AGY_CAP_SUPPORTED = "supported"
AGY_CAP_LEGACY = "legacy"
AGY_CAP_UNKNOWN = "unknown"
AGY_LABELS = (
    ("gemini-5h", "Gemini 5h"), ("gemini-weekly", "Gemini 7d"),
    ("gemini-argon-wtu-weekly", "Argon 7d"), ("3p-5h", "Claude 5h"), ("3p-weekly", "Claude 7d"),
)
AGY_SETUP_HINT = "需要本机已安装并登录的官方 Antigravity"

FETCH_CACHE_DEFAULT_SECONDS = 300
FETCH_CACHE_MIN_SECONDS = 60
CODEX_CACHE_MIN_SECONDS = 300
CODEX_CACHE_MAX_SECONDS = 600
CACHE_GROUP_5M = ("codex", "agy", "deepseek", "commandcode")
CACHE_GROUP_10M = ("cursor",)
SOURCE_DEFAULT_FETCH_SECONDS = {
    "codex": 300,
    "claude": 300,
    "agy": 300,
    "cursor": 600,
    "deepseek": 300,
    "commandcode": 300,
}
BACKOFF_BASE_SECONDS = 15 * 60
BACKOFF_MAX_SECONDS = 60 * 60
FAILURE_BACKOFF_MAX_SECONDS = 6 * 60 * 60
MANUAL_THROTTLE_SECONDS = 10

DEFAULT_CONFIG = {
    "cursor": {"enabled": True},
    "deepseek": {"enabled": True, "keychainService": "deepseek-api-key", "lowBalanceThreshold": 20.0},
    "codex": {"enabled": True},
    "claude": {"enabled": True, "mode": CLAUDE_MODE_STATUSLINE, "keychainService": CLAUDE_KEYCHAIN_SERVICE},
    "agy": {"enabled": False},
    "commandcode": {"enabled": False, "menu": False, "detail": False, "keychainService": COMMANDCODE_KEYCHAIN_SERVICE},
    "display": {"cacheSeconds": {}, "showBars": True, "barWidth": 8, "sourceOrder": list(SOURCE_ORDER_DEFAULT)},
    "thresholds": {"warn": 50.0, "danger": 80.0},
    "notifications": {
        "enabled": True,
        "deplete": True,
        "depleteLeadMinutes": 30,
        "resetRecovery": True,
        "authExpired": True,
    },
}
VALID_DEPLETE_LEAD_MINUTES = (15, 30, 60)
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
# (removed unused sessionKey constants)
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


def _fetch_number(value):
    """返回有效正数缓存秒数（已钳制下限）；缺失、布尔、非有限值返回 None。"""
    if isinstance(value, bool):
        return None
    num = _finite_number(value)
    if num is None or num <= 0:
        return None
    return max(float(FETCH_CACHE_MIN_SECONDS), num)


def _group_overrides(raw):
    out = {}
    if not isinstance(raw, dict):
        return out
    aliases = {
        "5m": "5m", "5min": "5m", "5minute": "5m", "5minutes": "5m", "fiveminute": "5m",
        "fiveminutes": "5m", "fast": "5m", "group5m": "5m", "group300": "5m",
        "10m": "10m", "10min": "10m", "10minute": "10m", "10minutes": "10m",
        "tenminute": "10m", "tenminutes": "10m", "slow": "10m", "group10m": "10m",
        "group600": "10m",
    }
    def apply(src):
        if not isinstance(src, dict):
            return
        for key, value in src.items():
            if not isinstance(key, str):
                continue
            slug = key.lower().replace("-", "").replace("_", "").replace(" ", "")
            sec = _fetch_number(value)
            if slug in aliases and sec is not None:
                out[aliases[slug]] = sec
            elif key in SOURCE_ORDER_DEFAULT and sec is not None:
                out.setdefault("sources", {})[key] = sec
    apply(raw.get("groups"))
    for map_key in ("sources", "perSource", "fetchBySource"):
        apply(raw.get(map_key))
    for key, value in raw.items():
        if key in SOURCE_ORDER_DEFAULT:
            sec = _fetch_number(value)
            if sec is not None:
                out.setdefault("sources", {})[key] = sec
    return out


VALID_REFRESH_PRESETS = ("auto", "eco", "manual")


def normalize_refresh_preset(value):
    if isinstance(value, str) and value.strip().lower() in VALID_REFRESH_PRESETS:
        return value.strip().lower()
    return "auto"


def refresh_preset(cfg):
    """返回配置中生效的全局刷新三档（auto/eco/manual）。"""
    if not isinstance(cfg, dict):
        return "auto"
    value = cfg.get("refreshPreset")
    if value is None:
        display = cfg.get("display")
        if isinstance(display, dict):
            value = display.get("refreshPreset")
    return normalize_refresh_preset(value)


def preset_base_seconds(preset, key):
    """全局三档对应的默认周期（秒）；manual 与 auto 共用自动档默认值。

    Claude statusLine 是纯被动源，不进入三档轮询周期。
    """
    preset = normalize_refresh_preset(preset)
    if key == "claude":
        return 300
    if preset == "eco":
        return 1200 if key == "cursor" else 600
    return 600 if key == "cursor" else 300


def source_fetch_seconds(cfg, key):
    """返回某个数据源当前生效的抓取周期（秒）。"""
    if key not in SOURCE_DEFAULT_FETCH_SECONDS:
        return FETCH_CACHE_DEFAULT_SECONDS
    preset = refresh_preset(cfg) if isinstance(cfg, dict) else "auto"
    default = preset_base_seconds(preset, key)
    if not isinstance(cfg, dict):
        return float(default) if key != "codex" else min(float(CODEX_CACHE_MAX_SECONDS), max(float(CODEX_CACHE_MIN_SECONDS), float(default)))
    cache = (cfg.get("display") or {}).get("cacheSeconds") if isinstance(cfg.get("display"), dict) else None
    effective = cache.get("effective") if isinstance(cache, dict) else None
    if isinstance(effective, dict):
        value = _finite_number(effective.get(key))
        if value is not None and value > 0:
            value = max(float(FETCH_CACHE_MIN_SECONDS), value)
            if key == "codex":
                value = min(float(CODEX_CACHE_MAX_SECONDS), max(float(CODEX_CACHE_MIN_SECONDS), value))
            return value
    legacy = _fetch_number(cache.get("fetch")) if isinstance(cache, dict) else None
    if legacy is not None:
        if key == "codex":
            return min(float(CODEX_CACHE_MAX_SECONDS), max(float(CODEX_CACHE_MIN_SECONDS), legacy))
        return legacy
    return float(default)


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
    raw_user = user_cfg if isinstance(user_cfg, dict) else {}
    raw_display = raw_user.get("display") if isinstance(raw_user.get("display"), dict) else {}
    raw_cache = raw_display.get("cacheSeconds") if isinstance(raw_display.get("cacheSeconds"), dict) else {}
    if "refreshPreset" not in raw_user or raw_user.get("refreshPreset") is None:
        preset = normalize_refresh_preset(raw_display.get("refreshPreset"))
    else:
        preset = normalize_refresh_preset(raw_user.get("refreshPreset"))
    already = isinstance(raw_cache.get("effective"), dict) and "_fetchExplicit" in raw_cache
    if already:
        explicit_fetch = raw_cache.get("_fetchExplicit") is True
        legacy_fetch = _finite_number(raw_cache.get("_legacyFetch")) if explicit_fetch else None
        if legacy_fetch is not None:
            legacy_fetch = max(float(FETCH_CACHE_MIN_SECONDS), legacy_fetch)
    else:
        legacy_fetch = _fetch_number(raw_cache.get("fetch"))
        explicit_fetch = legacy_fetch is not None
    overrides = _group_overrides(raw_cache)
    effective = {}
    for key in SOURCE_DEFAULT_FETCH_SECONDS:
        default = preset_base_seconds(preset, key)
        if key == "claude":
            # Claude 沿用旧的全局 fetch 或原默认 300 秒，不进入新的分组周期。
            value = legacy_fetch if explicit_fetch else default
        elif key in CACHE_GROUP_5M and "5m" in overrides:
            value = overrides["5m"]
        elif key in CACHE_GROUP_10M and "10m" in overrides:
            value = overrides["10m"]
        else:
            value = legacy_fetch if explicit_fetch else default
        per_source = overrides.get("sources") or {}
        if key != "claude" and key in per_source:
            value = per_source[key]
        if key == "codex":
            value = min(float(CODEX_CACHE_MAX_SECONDS), max(float(CODEX_CACHE_MIN_SECONDS), float(value)))
        else:
            value = max(float(FETCH_CACHE_MIN_SECONDS), float(value))
        effective[key] = value

    cfg = deep_merge(DEFAULT_CONFIG, raw_user)
    display = cfg["display"] if isinstance(cfg.get("display"), dict) else dict(DEFAULT_CONFIG["display"])
    cfg["display"] = display
    cache = display["cacheSeconds"] if isinstance(display.get("cacheSeconds"), dict) else dict(DEFAULT_CONFIG["display"]["cacheSeconds"])
    display["cacheSeconds"] = cache
    cache["fetch"] = legacy_fetch if explicit_fetch else float(FETCH_CACHE_DEFAULT_SECONDS)
    cache["_fetchExplicit"] = explicit_fetch
    cache["_legacyFetch"] = legacy_fetch
    cache["effective"] = effective
    cache.pop("local", None)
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
    cl = cfg["claude"] if isinstance(cfg.get("claude"), dict) else dict(DEFAULT_CONFIG["claude"])
    cfg["claude"] = cl
    cl["mode"] = CLAUDE_MODE_STATUSLINE
    cfg["refreshPreset"] = preset
    notif = cfg["notifications"] if isinstance(cfg.get("notifications"), dict) else dict(DEFAULT_CONFIG["notifications"])
    cfg["notifications"] = notif
    for key in ("enabled", "deplete", "resetRecovery", "authExpired"):
        if not isinstance(notif.get(key), bool):
            notif[key] = DEFAULT_CONFIG["notifications"][key]
    lead = _finite_number(notif.get("depleteLeadMinutes"))
    if lead is None or lead != int(lead) or int(lead) not in VALID_DEPLETE_LEAD_MINUTES:
        notif["depleteLeadMinutes"] = 30
    else:
        notif["depleteLeadMinutes"] = int(lead)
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
        return True
    except Exception:
        return False


def load_state():
    return _load_json_dict(STATE_PATH)


def save_state(state):
    return _atomic_write_json(STATE_PATH, state)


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


class PartialFailure(RuntimeError):
    """部分端点成功、部分受限：保留有效部分，同时让 429 等保护生效。"""
    def __init__(self, message, status=None, retry_after=None, data=None, failed=None):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        self.data = data
        self.failed = tuple(failed or ())


def http_json(url, method="GET", headers=None, payload=None, timeout=12):
    _check_refresh_allowed()
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = dict(headers or {})
    if payload is not None:
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    _check_refresh_allowed()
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


def claude_mode(cfg):
    return CLAUDE_MODE_STATUSLINE


def load_claude_statusline_state(now=None):
    try:
        from . import claude_statusline
    except ImportError:
        import claude_statusline
    paths = claude_statusline.resolve_paths(cache_dir=CACHE_DIR)
    return claude_statusline.inspect_snapshot_state(paths=paths, now=now)


def load_claude_statusline_data(now=None):
    info = load_claude_statusline_state(now=now)
    return info.get("snapshot") if info.get("state") == "active" else None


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


def _error_status(exc):
    status = getattr(exc, "status", None)
    if isinstance(status, int):
        return status
    return None


def _pick_retry_after(errors, now=None):
    best_val, best_raw = None, None
    for exc in errors:
        ra = getattr(exc, "retry_after", None)
        if ra is None:
            continue
        val = parse_retry_after(ra, now=now)
        if val is not None and (best_val is None or val > best_val):
            best_val, best_raw = val, ra
    return best_raw


def _aggregate_endpoint_errors(errors, now=None):
    """按 401/403 > 429 > 普通错误 选择最严格保护。"""
    if not errors:
        return None
    for exc in errors:
        status = _error_status(exc)
        if status in (401, 403):
            return CredentialError(str(errors[0]) if _error_status(errors[0]) in (401, 403) else str(exc), status=status)
    limited = [e for e in errors if _error_status(e) == 429]
    if limited:
        return HttpStatusError(429, str(limited[0]), retry_after=_pick_retry_after(errors, now=now))
    return errors[0]


def fetch_grok_bot(token):
    """返回独立 Grok 额度；明确无权益返回 None，网络/鉴权/限流错误向上传递。"""
    data = http_json(CURSOR_GROK_URL, method="POST",
                     headers={"Authorization": "Bearer " + token, "Connect-Protocol-Version": "1"}, payload={})
    if not isinstance(data, dict):
        raise RuntimeError("Grok Bot 接口返回格式异常")
    if data.get("includedLimitZero") is True or data.get("included_limit_zero") is True:
        return None
    if data.get("hasNonZeroIncludedLimit") is False or data.get("has_non_zero_included_limit") is False:
        return None
    raw = data.get("usagePercent") if data.get("usagePercent") is not None else data.get("usage_percent")
    pct = _finite_number(raw)
    if pct is None:
        raise RuntimeError("Grok Bot 接口缺少已用百分比")
    reset = data.get("nextResetTimestampUtc") or data.get("next_reset_timestamp_utc")
    return {"pct": pct, "resetsAt": parse_time(reset)}


def _fetch_cursor_main(tok, headers):
    try:
        data = http_json(CURSOR_USAGE_URL, method="POST", headers=headers, payload={})
    except HttpStatusError as exc:
        if exc.status in (401, 403):
            raise CredentialError("Cursor token 已失效（到期或在 Cursor 里重新登录过）", status=exc.status)
        raise
    if not isinstance(data, dict):
        raise RuntimeError("Cursor 接口返回格式异常")
    return data


def _safe_endpoint_error(exc):
    text = str(exc) or "查询失败"
    # 只保留稳定的短原因，避免把响应体/密钥写进缓存或菜单。
    for bad in ("401", "403"):
        if bad in text and any(t in text for t in ("失效", "无效", "过期", "登录")):
            return "登录已过期"
    if "429" in text or "受限" in text or "rate" in text.lower():
        return "请求受限，稍后自动重试"
    if "超时" in text:
        return "查询超时"
    if any(t in text for t in ("网络", "离线", "连接", "DNS", "timed out", "timeout", "urlopen")):
        return "暂时离线"
    if "Grok Bot" in text or "格式" in text or "缺少" in text:
        return text[:80]
    return "查询失败"


def fetch_cursor(token=None):
    from concurrent.futures import ThreadPoolExecutor
    tok = _validate_cursor_token(token) if token is not None else read_cursor_token()
    headers = {"Authorization": "Bearer " + tok, "Connect-Protocol-Version": "1"}
    with ThreadPoolExecutor(max_workers=2) as pool:
        main_fut = pool.submit(_fetch_cursor_main, tok, headers)
        grok_fut = pool.submit(fetch_grok_bot, tok)
        main_data, main_err, grok, grok_err = None, None, None, None
        try:
            main_data = main_fut.result()
        except Exception as exc:
            main_err = exc
        try:
            grok = grok_fut.result()
        except Exception as exc:
            grok_err = exc
    errors = [e for e in (main_err, grok_err) if e is not None]
    combined = _aggregate_endpoint_errors(errors, now=time.time())
    if isinstance(combined, CredentialError):
        raise combined

    main_ok = main_data is not None
    main_result = None
    if main_ok:
        plan = main_data.get("planUsage") or {}
        main_result = {
            "ts": time.time(),
            "tokenExp": token_expiry(tok),
            "modelsPct": float(plan.get("autoPercentUsed") or 0.0),
            "otherPct": float(plan.get("apiPercentUsed") or 0.0),
            "totalPct": float(plan["totalPercentUsed"]) if plan.get("totalPercentUsed") is not None else None,
            "cycleStart": int(main_data.get("billingCycleStart") or 0),
            "cycleEnd": int(main_data.get("billingCycleEnd") or 0),
            "message": main_data.get("displayMessage") or "",
            "includedSpend": int(plan.get("includedSpend") or 0),
            "planLimit": int(plan.get("limit") or 0),
            "bonusSpend": int(plan.get("bonusSpend") or 0),
            "credId": cred_id(tok),
            "grok": grok if grok_err is None else None,
        }
        if grok_err is not None:
            # 无权益时 grok 为 None 且没有 grokError；失败则明确记下原因。
            main_result["grokError"] = _safe_endpoint_error(grok_err)
    elif grok_err is None:
        # 主池失败但 Grok 成功（或明确无权益）：保留本次 Grok 结果或清空状态，
        # 同时按部分失败处理，让主池旧值由同身份缓存按窗口补齐。
        main_result = {
            "ts": time.time(), "tokenExp": token_expiry(tok), "credId": cred_id(tok),
            "grok": grok,
            "mainError": _safe_endpoint_error(main_err) if main_err is not None else "查询失败",
        }

    if isinstance(combined, HttpStatusError) and combined.status == 429:
        raise PartialFailure(str(combined), status=429, retry_after=getattr(combined, "retry_after", None), data=main_result)
    if combined is not None:
        if main_err is not None and main_result is not None:
            # 只有 Grok 成功且主池失败：作为部分失败保留结果并进入失败等待。
            raise PartialFailure(_safe_endpoint_error(main_err), data=main_result)
        if main_result is not None:
            # 主池成功、Grok 临时失败：保留主池结果，同时按部分失败进入退避；旧值不参与采样/告警。
            raise PartialFailure(_safe_endpoint_error(grok_err or combined), data=main_result)
        if isinstance(main_err, Exception):
            raise main_err
        raise combined
    if main_result is None:
        raise RuntimeError("Cursor 接口返回异常")
    return main_result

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


def _clean_label(text, fallback):
    raw = " ".join(str(text or "").replace("\t", " ").split())
    if not raw:
        return fallback
    return raw[:31] + "…" if len(raw) > 32 else raw


def _model_alert_key(label):
    digest = hashlib.sha256(label.encode("utf-8")).hexdigest()[:12]
    slug = "-".join(p for p in "".join(ch.lower() if ch.isascii() and ch.isalnum() else "-" for ch in label).split("-") if p)[:24]
    return ("claude.model.%s.%s" % (slug, digest)) if slug else ("claude.model.%s" % digest)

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
    _check_refresh_allowed()
    if request is None:
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_cred = pool.submit(_commandcode_get, COMMANDCODE_CREDITS_URL, key)
            f_sub = pool.submit(_commandcode_get, COMMANDCODE_SUBSCRIPTIONS_URL, key)
            credits, subs, cred_err, sub_err = None, None, None, None
            try:
                credits = f_cred.result()
            except Exception as exc:
                cred_err = exc
            try:
                subs = f_sub.result()
            except Exception as exc:
                sub_err = exc
    else:
        credits = subs = cred_err = sub_err = None
        try:
            credits = request(COMMANDCODE_CREDITS_URL, key)
        except Exception as exc:
            cred_err = exc
        try:
            subs = request(COMMANDCODE_SUBSCRIPTIONS_URL, key)
        except Exception as exc:
            sub_err = exc
    now_val = time.time() if now is None else now
    errors = [e for e in (cred_err, sub_err) if e is not None]
    failed = tuple(name for name, err in (("credits", cred_err), ("subscriptions", sub_err)) if err is not None)
    combined = _aggregate_endpoint_errors(errors, now=now_val)
    if isinstance(combined, CredentialError):
        raise combined

    parsed = None
    if credits is not None:
        try:
            parsed = parse_commandcode(credits, subs if subs is not None else {}, now=now_val)
        except Exception:
            if combined is None and sub_err is not None:
                raise
            # 一个端点失败、另一个端点结果不足以解析：由 combined 决定更严格保护。
            if combined is None:
                raise
        if parsed is not None:
            parsed.update({"ts": time.time(), "error": None, "credId": cred_id(key)})
    if isinstance(combined, HttpStatusError) and combined.status == 429:
        raise PartialFailure(str(combined), status=429, retry_after=getattr(combined, "retry_after", None),
                             data=parsed, failed=failed)
    if combined is not None:
        if parsed is not None:
            # 一个端点成功、另一个普通失败：保留有效部分并记录部分失败。
            raise PartialFailure(str(combined), data=parsed, failed=failed)
        raise combined
    if parsed is None:
        raise RuntimeError("Command Code 接口返回异常")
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


def _verify_secret(kind, raw):
    if kind == "cursor":
        token = normalize_token(raw)
        if not token:
            return None, "没有读到内容，请粘贴 token"
        if token.count(".") != 2:
            return None, "格式不对：token 应是三段式 JWT（含两个点）"
        return token, None
    if kind == "deepseek":
        key = normalize_token(raw)
        if not key:
            return None, "没有读到内容，请粘贴 API Key"
        if not key.startswith("sk-"):
            return None, "格式不对：DeepSeek 的 Key 以 sk- 开头"
        return key, None
    if kind == "commandcode":
        key = normalize_token(raw)
        if not key:
            return None, "没有读到内容，请粘贴 API Key"
        return key, None
    return None, "未知的验证类型"


def _verify_summary(kind, secret, data):
    if kind == "cursor":
        models = _finite_number(data.get("modelsPct"))
        other = _finite_number(data.get("otherPct"))
        if models is not None and other is not None:
            summary = "Cursor Models %.1f%% · Others %.1f%%" % (models, other)
        else:
            grok = (data.get("grok") or {}).get("pct") if isinstance(data.get("grok"), dict) else None
            summary = "Cursor 已连通" + (" · Grok Bot %.1f%%" % float(grok) if grok is not None else "")
        exp = _finite_number(data.get("tokenExp")) or token_expiry(secret)
        if exp:
            summary += "\n有效期至 %s" % time.strftime("%Y-%m-%d", time.localtime(int(exp)))
        return summary
    if kind == "deepseek":
        sym = currency_symbol(data.get("currency"))
        summary = "余额 %s%s" % (sym, data.get("total") or "0")
        if data.get("available") is False:
            summary += "（余额不足，已无法发起请求）"
        return summary
    if kind == "commandcode":
        return commandcode_summary(data)
    if kind == "agy":
        parts = ["%s %.1f%%" % (b.get("label") or b.get("id"), float(b.get("usedPct") or 0.0))
                 for b in (data.get("buckets") or []) if isinstance(b, dict)]
        return " · ".join(parts) if parts else "Antigravity 已连通"
    return "验证成功"


def _store_verified_guard(state, kind, entry):
    g = state.get("guardrails")
    if not isinstance(g, dict):
        if not entry:
            return
        g = state["guardrails"] = {}
    if entry:
        g[kind] = entry
    else:
        g.pop(kind, None)
        if not g:
            state.pop("guardrails", None)


def run_verify(kind, raw, ctx=None, permit=None):
    """设置页显式验证：复用 guardrails（429/失败等待/throttle 不可绕过），
    成功时把本次结果写为同身份有效缓存，避免随后刷新重复请求同一凭据。"""
    if kind not in ("cursor", "deepseek", "commandcode", "agy"):
        return {"ok": False, "error": "未知的验证类型"}
    secret = None
    if kind != "agy":
        secret, format_err = _verify_secret(kind, raw)
        if format_err:
            return {"ok": False, "error": format_err}
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(os.path.join(CACHE_DIR, "refresh.lock"), "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                # 整轮刷新仍持有状态锁时立即返回，不让设置页子进程等待到超时。
                return {"ok": False, "error": "正在刷新，请稍后重试", "busy": True}
            raise
        try:
            return _verify_guarded(kind, secret, ctx=ctx, permit=permit)
        finally:
            try:
                fcntl.flock(lock, fcntl.LOCK_UN)
            except OSError:
                pass


def _verify_guard_slot(kind, cid):
    return "%s:%s" % (kind, cid)


def _read_candidate_guard(state, kind, cid):
    if not isinstance(state, dict) or not cid:
        return {}
    guards = state.get("verifyGuards")
    entry = guards.get(_verify_guard_slot(kind, cid)) if isinstance(guards, dict) else None
    if not isinstance(entry, dict):
        return {}
    try:
        return json.loads(json.dumps(entry))
    except (TypeError, ValueError):
        return {}


def _store_candidate_guard(state, kind, cid, entry):
    if not isinstance(state, dict) or not cid:
        return
    guards = state.get("verifyGuards")
    if entry:
        if not isinstance(guards, dict):
            guards = state["verifyGuards"] = {}
        guards[_verify_guard_slot(kind, cid)] = entry
        if len(guards) > 32:
            for key in list(guards.keys())[:-32]:
                guards.pop(key, None)
    elif isinstance(guards, dict):
        guards.pop(_verify_guard_slot(kind, cid), None)
        if not guards:
            state.pop("verifyGuards", None)


def _candidate_guard_error(state, kind, cid, now, ttl):
    entry = _read_candidate_guard(state, kind, cid)
    if not entry:
        return None
    sub = {"guardrails": {kind: entry}}
    # 显式重验是 401/403 的恢复路径，候选凭据自己的熔断不拦截再次验证；
    # 429 退避与普通失败等待仍必须跨重启持久拦截。
    backoff = _read_backoff(sub, kind)
    if _backoff_active(backoff, now):
        return backoff["error"]
    failure = _read_failure(sub, kind)
    if _failure_active(failure, now, ttl):
        return failure["error"]
    return None


def _agy_last_success_ts(state):
    """agy 最近一次成功调度时间，仅用于到期判断，不授权跨进程展示或认领。"""
    if not isinstance(state, dict):
        return None
    ts = _finite_number(state.get("agyLastSuccessAt"))
    if ts is not None:
        return ts
    raw = state.get("agy")
    if isinstance(raw, dict) and not raw.get("error"):
        return _finite_number(raw.get("ts"))
    return None


def _record_agy_success(state, data):
    if not isinstance(state, dict) or not isinstance(data, dict) or data.get("error"):
        return
    ts = _finite_number(data.get("ts"))
    if ts is not None:
        state["agyLastSuccessAt"] = ts


def _verify_guarded(kind, secret, ctx=None, permit=None):
    global _runtime_allowed
    cfg = ctx.get_config() if ctx is not None else load_config()
    state = load_state()
    if not isinstance(state.get("lastErrors"), dict):
        state["lastErrors"] = {}
    now = time.time()
    ttl = source_fetch_seconds(cfg, kind)
    guard_map = state.get("guardrails") if isinstance(state.get("guardrails"), dict) else {}
    prior_guard = guard_map.get(kind) if isinstance(guard_map.get(kind), dict) else {}
    try:
        prior_guard = json.loads(json.dumps(prior_guard))
    except (TypeError, ValueError):
        prior_guard = {}
    if manual_throttled(prior_guard, now) or manual_throttled(state, now):
        return {"ok": False, "error": "操作过于频繁，请 10 秒后再试", "throttled": True}
    cid = cred_id(secret) if secret is not None else None
    current_cid = None
    if kind in ("cursor", "deepseek", "claude", "commandcode"):
        try:
            _, current_cid = _read_provider_secret(kind, cfg, ctx, force=False)
        except Exception:
            current_cid = None
        if current_cid is None:
            raw_cached = state.get(kind)
            if isinstance(raw_cached, dict) and isinstance(raw_cached.get("credId"), str) and raw_cached.get("credId"):
                current_cid = raw_cached.get("credId")
    same_identity = True if kind == "agy" else (
        cid is not None and current_cid is not None and cid == current_cid)
    candidate_slot = bool(kind != "agy" and not same_identity and cid)
    if candidate_slot:
        blocked = _candidate_guard_error(state, kind, cid, now, ttl)
        if blocked:
            return {"ok": False, "error": blocked}
    base_guard = _read_candidate_guard(state, kind, cid) if candidate_slot else prior_guard
    sub = {"guardrails": {kind: json.loads(json.dumps(base_guard))}}
    if kind == "agy":
        fetcher = fetch_agy
    elif kind == "cursor":
        fetcher = lambda: fetch_cursor(token=secret)
    elif kind == "deepseek":
        fetcher = lambda: fetch_deepseek(cfg["deepseek"]["keychainService"], key=secret)
    else:
        fetcher = lambda: fetch_commandcode(commandcode_service_name(cfg), key=secret)
    previous_allowed = _runtime_allowed
    _runtime_allowed = _run_allowed(permit, ctx)
    try:
        data, err, stale, drop = resolve_guarded(
            kind, True, fetcher, None, False, sub, current_cid=cid,
            manual=False, now=now, recover=True, ttl=ttl)
    finally:
        _runtime_allowed = previous_allowed

    new_guard = (sub.get("guardrails") or {}).get(kind) or {}
    cancelled = data is None and err is None
    if cancelled:
        # 撤权/退出/被 10 秒内已有请求拦截：本次没有发起网络请求，恢复原 guard 状态。
        if candidate_slot:
            _store_candidate_guard(state, kind, cid, base_guard or None)
        else:
            _store_verified_guard(state, kind, prior_guard)
        return {"ok": False, "error": "已暂停"}
    attempted = _finite_number(new_guard.get("manualTs")) == now
    if data is not None and err is None and not drop and not (isinstance(data, dict) and data.get("error")):
        if candidate_slot:
            _store_candidate_guard(state, kind, cid, None)
        else:
            _store_verified_guard(state, kind, new_guard)
        state[kind] = data
        if kind == "agy":
            _record_agy_success(state, data)
        last_errors = state.get("lastErrors")
        if isinstance(last_errors, dict):
            last_errors.pop(kind, None)
            if not last_errors:
                state.pop("lastErrors", None)
        if kind == "agy":
            state.pop("agyFailed", None)
            if ctx is not None:
                ctx.agy_ts = data.get("ts")
        if attempted:
            state["manualTs"] = now
        save_state(state)
        return {"ok": True, "summary": _verify_summary(kind, secret, data)}
    # 明确验证失败：429/网络失败等待等新保护必须落盘；同身份 401/403 必须清缓存并持久暂停。
    # 试填与旧身份不同的新凭据失败时，把候选凭据自己的等待写入独立槽位；
    # 旧身份的缓存、暂停与退避保持原样，只记录全局冷却时间戳。
    if candidate_slot:
        candidate_guard = json.loads(json.dumps(new_guard)) if isinstance(new_guard, dict) and new_guard else {}
        _store_candidate_guard(state, kind, cid, candidate_guard)
        if attempted:
            state["manualTs"] = now
        save_state(state)
        message = err or (data.get("error") if isinstance(data, dict) else None) or "验证失败"
        return {"ok": False, "error": str(message)}
    if same_identity:
        committed = json.loads(json.dumps(new_guard)) if isinstance(new_guard, dict) else {}
    else:
        committed = json.loads(json.dumps(prior_guard)) if isinstance(prior_guard, dict) else {}
        if attempted:
            committed["manualTs"] = now
    new_circuit = _read_circuit({"guardrails": {kind: new_guard}}, kind)
    if same_identity and kind in ("cursor", "deepseek", "commandcode"):
        if new_circuit is not None and (cid is None or new_circuit["credId"] == cid):
            state.pop(kind, None)
    elif same_identity and kind == "agy":
        paused = new_guard.get("paused")
        if isinstance(paused, str) and paused:
            state.pop("agy", None)
            state["agyFailed"] = {"ts": now, "error": paused}
    _store_verified_guard(state, kind, committed)
    if attempted:
        state["manualTs"] = now
    if not state.get("lastErrors"):
        state.pop("lastErrors", None)
    save_state(state)
    message = err or (data.get("error") if isinstance(data, dict) else None) or "验证失败"
    return {"ok": False, "error": str(message)}


def commandcode_active_window(window, now=None):
    if not isinstance(window, dict):
        return None
    pct = _finite_number(window.get("pct"))
    if pct is None or pct < 0:
        return None
    now_val = time.time() if now is None else float(now)
    reset = _finite_number(window.get("resetsAt"))
    if reset is not None and reset > 0:
        if reset > now_val:
            return {"pct": min(pct, 100.0), "resetsAt": reset, "exceeded": window.get("exceeded") is True or pct >= 100.0}
        # 缓存已过重置点，绝不延续或伪造 0.0%
        return None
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
        # 已过重置时间的桶直接移除，不把旧用量改写成 0% 或继续展示。
        if resets_at and now_val >= resets_at:
            continue
        buckets.append(b)
    out["buckets"] = buckets
    return out


def find_agy():
    candidates = [os.path.join(d, "agy") for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    candidates.extend([os.path.join(HOME, ".local", "bin", "agy"), "/opt/homebrew/bin/agy", "/usr/local/bin/agy"])
    return next((c for c in candidates if os.path.isfile(c) and os.access(c, os.X_OK)), None)

# ChatGPT: only the installed CLI owns authentication and network access.
_CODEX_FRAME_MAX_BYTES = 1024 * 1024
_CODEX_TIMEOUT_DEFAULT = 10
_stopping = False
_runtime_allowed = None


class RefreshCancelled(RuntimeError):
    pass


def _check_refresh_allowed():
    cb = _runtime_allowed
    if _stopping or (cb is not None and not cb()):
        raise RefreshCancelled("已暂停")


def _refresh_allowed():
    cb = _runtime_allowed
    return not _stopping and (cb is None or bool(cb()))


def find_codex(cfg):
    explicit = cfg["codex"].get("cliPath") if isinstance(cfg.get("codex"), dict) else None
    if explicit is not None:
        candidates = [explicit]
    else:
        dirs = os.environ.get("PATH", "").split(os.pathsep)
        dirs.extend(["/opt/homebrew/bin", "/usr/local/bin", os.path.join(HOME, ".local/bin")])
        candidates = [os.path.join(d, "codex") for d in dirs if os.path.isabs(d)]
    for path in candidates:
        if isinstance(path, str) and os.path.isabs(path):
            real = os.path.realpath(path)
            if os.path.isfile(real) and os.access(real, os.X_OK):
                return real
    raise FileNotFoundError("未安装 Codex")


class CodexRejected(RuntimeError):
    """Pause until an explicit successful check, without guessing an HTTP status."""


def raise_codex_error(error):
    if not isinstance(error, dict):
        raise ValueError()
    data = error.get("data")
    message = str(error.get("message") or "")
    code = error.get("code")
    status = None
    if isinstance(data, dict):
        for key in ("status", "statusCode", "httpStatus", "httpStatusCode"):
            if re.fullmatch(r"[1-5]\d\d", str(data.get(key))):
                status = int(data[key])
                break
    if status is None and code == -32600 and re.search(
            r"codex account|chatgpt authentication required|not logged in", message, re.I):
        raise CodexRejected("未登录 Codex")
    if status is None and code == -32603:
        # Strip only the known wrapper. A response body may itself contain HTTP text.
        detail = re.sub(r"^failed to (?:fetch|read|get) (?:(?:codex|account) )?rate limits: ",
                        "", message, count=1, flags=re.I)
        match = re.match(r"^GET \S+ failed: (401|403|429)\b", detail, re.I)
        if match:
            status = int(match[1])
        elif re.match(r"^(?:error sending request|connection refused|network is unreachable|dns error|"
                      r"network error|error trying to connect|tcp connect error)\b", detail, re.I):
            raise ConnectionError()
    if status == 429:
        raise HttpStatusError(429, "请求受限，稍后自动重试")
    if status in (401, 403):
        raise CredentialError("登录已过期", status)
    raise CodexRejected("请重新登录 Codex")


def _stop_codex(proc):
    # The group can outlive its leader (e.g. an npm wrapper).
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=0.15)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError:
        if proc.poll() is None:
            proc.kill()
    proc.wait()


def _run_codex_app_server(path, allowed):
    deadline = time.monotonic() + _CODEX_TIMEOUT_DEFAULT

    def remaining():
        if _stopping or not allowed():
            raise InterruptedError()
        left = deadline - time.monotonic()
        if left <= 0:
            raise TimeoutError()
        return left

    remaining()
    proc = subprocess.Popen([path, "app-server", "--stdio"], start_new_session=True,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    buf = bytearray()

    def send(frame):
        remaining()
        proc.stdin.write(json.dumps(frame).encode() + b"\n")
        proc.stdin.flush()

    def receive(expected):
        while True:
            left = remaining()
            end = buf.find(b"\n")
            if (len(buf) if end < 0 else end) > _CODEX_FRAME_MAX_BYTES:
                raise ValueError()
            if end < 0:
                if not select.select([proc.stdout], [], [], min(left, 0.05))[0]:
                    continue
                chunk = os.read(proc.stdout.fileno(), 65536)
                if not chunk:
                    raise EOFError()
                buf.extend(chunk)
                continue
            frame = json.loads(buf[:end].decode("utf-8"))
            del buf[:end + 1]
            if not isinstance(frame, dict):
                raise ValueError()
            if type(frame.get("id")) is not int or frame["id"] != expected:
                continue
            if "error" in frame:
                raise_codex_error(frame["error"])
            if not isinstance(frame.get("result"), dict):
                raise ValueError()
            return frame["result"]

    try:
        send({"method": "initialize", "id": 1, "params": {
            "clientInfo": {"name": "wane", "title": "Wane", "version": "0.5.0"}, "capabilities": {}}})
        receive(1)
        send({"method": "initialized"})
        send({"method": "account/rateLimits/read", "id": 2,
              "params": {"excludeResetCreditDetails": True}})
        result = receive(2)
        proc.stdin.close()
        while proc.poll() is None:
            try:
                proc.wait(timeout=min(remaining(), 0.05))
            except subprocess.TimeoutExpired:
                continue
        remaining()
        return result
    except BaseException:
        _stop_codex(proc)
        raise
    finally:
        proc.stdout.close()
        proc.stdin.close()


def codex_snapshot(result, now):
    buckets = result.get("rateLimitsByLimitId")
    if buckets is not None:
        bucket = buckets.get("codex") if isinstance(buckets, dict) else None
    else:
        bucket = result.get("rateLimits")
        if not isinstance(bucket, dict) or bucket.get("limitId") != "codex":
            bucket = None
    snapshot = {"source": "app-server-v1", "ts": now}
    if not isinstance(bucket, dict):
        return snapshot
    for window in (bucket.get("primary"), bucket.get("secondary")):
        if not isinstance(window, dict):
            continue
        minutes = window.get("windowDurationMins")
        key = "primary" if minutes == 300 else "secondary" if minutes == 10080 else None
        pct = _finite_number(window.get("usedPercent"))
        reset = _finite_number(window.get("resetsAt"))
        if not key or pct is None or pct < 0:
            continue
        if reset and now < reset < 253402214400:
            snapshot[key + "Pct"] = pct
            snapshot[key + "ResetsAt"] = int(reset)
        elif pct == 0.0 and (not reset or reset <= now):
            # 实时采样明确返回空闲 0%（无未来重置时间）：保留 0.0% 且不带重置时间
            snapshot[key + "Pct"] = 0.0
    return snapshot


def codex_visible(snapshot, now):
    if not snapshot or snapshot.get("source") != "app-server-v1":
        return None
    out = dict(snapshot)
    for key in ("primary", "secondary"):
        pct = _finite_number(out.get(key + "Pct"))
        reset = _finite_number(out.get(key + "ResetsAt"))
        if pct is None or pct < 0:
            out.pop(key + "Pct", None)
            out.pop(key + "ResetsAt", None)
        elif reset is not None and reset > 0:
            if reset <= now:
                out.pop(key + "Pct", None)
                out.pop(key + "ResetsAt", None)
        elif pct != 0.0:
            out.pop(key + "Pct", None)
            out.pop(key + "ResetsAt", None)
    return out if "primaryPct" in out or "secondaryPct" in out else None


def resolve_codex(cfg, state, now, manual, recover, allowed, ctx):
    guard = _guardrails_entry(state, "codex", create=True)
    errors = state.setdefault("lastErrors", {})
    paused = guard.get("paused")
    backoff = _read_backoff(state, "codex")
    limited = _backoff_active(backoff, now)
    failure = _read_failure(state, "codex")
    ttl = min(CODEX_CACHE_MAX_SECONDS, max(CODEX_CACHE_MIN_SECONDS, source_fetch_seconds(cfg, "codex")))
    failure_horizon = max(float(FAILURE_BACKOFF_MAX_SECONDS), float(ttl))
    if failure is not None and (failure["until"] - now) > failure_horizon:
        _clear_failure(state, "codex")
        failure = None
    waiting_failure = failure if _failure_active(failure, now, ttl) else None
    last = _finite_number(guard.get("attempt"))
    due = last is None or now - last >= ttl
    # Only reuse a snapshot observed by this worker. A restart loses login continuity.
    raw_codex = state.get("codex") if isinstance(state.get("codex"), dict) else None
    ctx_trusted = bool(ctx and raw_codex and ctx.codex_ts == raw_codex.get("ts") and not paused)
    cached = codex_visible(raw_codex, now) if ctx_trusted else None
    raw_for_schedule = raw_codex if ctx_trusted else None
    error = errors.get("codex")
    if paused and not limited:
        error = paused
    if waiting_failure and not error:
        error = waiting_failure["error"]
    schedule = {"reset_due": False, "align_defer": False, "reset_refreshed_at": None, "clear_refreshed": False}
    if not manual and not recover:
        schedule = evaluate_reset_schedule(
            "codex", raw_for_schedule, now, ttl, guard, refresh_preset(cfg), 300, last)
        if schedule.get("clear_refreshed") and "resetRefreshedAt" in guard:
            guard.pop("resetRefreshedAt", None)
            save_state(state)
    reset_due = bool(schedule.get("reset_due"))
    align_defer = bool(schedule.get("align_defer"))
    throttle = manual_throttled(guard, now) or ((manual or recover) and manual_throttled(state, now))
    auto_blocked = ((not due) or align_defer) and not reset_due
    if limited or waiting_failure or (paused and not recover) or not allowed() or _stopping or throttle or (
            not manual and not recover and auto_blocked):
        return cached, error, bool(error and cached), False

    prev_attempt = guard.get("attempt")
    prev_manual = guard.get("manualTs")
    prev_reset = guard.get("resetRefreshedAt")
    reset_marked = False
    guard["attempt"] = now
    if manual or recover:
        guard["manualTs"] = now
    if reset_due and schedule.get("reset_refreshed_at") is not None:
        guard["resetRefreshedAt"] = max(_finite_number(prev_reset) or 0.0, float(schedule["reset_refreshed_at"]))
        reset_marked = True
    if not save_state(state):
        return cached, paused or "暂时离线", bool(cached), False
    limited_429 = False
    def rollback_cancelled():
        # 中途撤权/退出：不消耗本轮尝试，不覆盖已有错误与快照。
        if prev_attempt is None:
            guard.pop("attempt", None)
        else:
            guard["attempt"] = prev_attempt
        # 撤回本次手动时间记录，恢复此前值，避免撤权消耗冷却或丢失旧节流时间。
        if (manual or recover) and guard.get("manualTs") == now:
            if prev_manual is None:
                guard.pop("manualTs", None)
            else:
                guard["manualTs"] = prev_manual
        if reset_marked:
            if prev_reset is None:
                guard.pop("resetRefreshedAt", None)
            else:
                guard["resetRefreshedAt"] = prev_reset
        save_state(state)
        return cached, error, bool(error and cached), False
    try:
        result = _run_codex_app_server(find_codex(cfg), allowed)
        # 子进程结束与落盘之间再次复核许可，拒绝撤权/退出后的迟到结果。
        _check_refresh_allowed()
        if not allowed():
            raise InterruptedError()
        snapshot = codex_snapshot(result, time.time())
        if paused and not codex_visible(snapshot, time.time()):
            raise CodexRejected(paused)
    except (InterruptedError, RefreshCancelled):
        return rollback_cancelled()
    except (CredentialError, CodexRejected) as exc:
        if _stopping or not allowed():
            return rollback_cancelled()
        error = str(exc)
        if not (isinstance(guard.get("paused"), str) and guard.get("paused")):
            guard["pausedAt"] = now
        guard["paused"] = error
        guard.pop("backoff", None)
        _clear_failure(state, "codex")
        cached = None
    except HttpStatusError as exc:
        if _stopping or not allowed():
            return rollback_cancelled()
        count = (backoff["count"] if backoff else 0) + 1
        error = str(exc)
        limited_429 = True
        _set_backoff(state, "codex", count, now + compute_backoff_seconds(count), error, now)
        _clear_failure(state, "codex")
    except FileNotFoundError:
        if _stopping or not allowed():
            return rollback_cancelled()
        error, cached = "未安装 Codex", None
        count = (failure["count"] if failure is not None else 0) + 1
        _set_failure(state, "codex", count, now + compute_failure_retry_seconds(ttl, count), error, now)
    except TimeoutError:
        if _stopping or not allowed():
            return rollback_cancelled()
        error = "刷新超时"
        count = (failure["count"] if failure is not None else 0) + 1
        _set_failure(state, "codex", count, now + compute_failure_retry_seconds(ttl, count), error, now)
    except Exception:
        if _stopping or not allowed():
            return rollback_cancelled()
        error = "暂时离线"
        count = (failure["count"] if failure is not None else 0) + 1
        _set_failure(state, "codex", count, now + compute_failure_retry_seconds(ttl, count), error, now)
    else:
        guard.pop("paused", None)
        guard.pop("backoff", None)
        guard["hadSuccess"] = True
        _clear_failure(state, "codex")
        errors.pop("codex", None)
        state["codex"] = snapshot
        if ctx:
            ctx.codex_ts = snapshot["ts"]
        save_state(state)
        return codex_visible(snapshot, time.time()), None, False, True
    if paused and not limited_429:
        error = paused
    errors["codex"] = error
    if not cached:
        state.pop("codex", None)
    save_state(state)
    return cached, error, bool(cached), False


def parse_agy_usage(stdout, now=None):
    try:
        data = json.loads(stdout)
    except (TypeError, ValueError):
        raise RuntimeError("没有返回额度")
    if not isinstance(data, dict):
        raise RuntimeError("没有返回额度")
    if data.get("status") is not None and data.get("status") != "SUCCESS":
        raise RuntimeError("没有返回额度")
    # 旧命令的已观察结构是 status=SUCCESS → command.data.groups[].buckets[]。
    # 新 usage --json 的真实结构尚未在目标环境验证；只接受同一套已知桶字段的
    # 常见包裹位置，不猜测任何新的字段名。结构不符就失败，绝不改跑第二条命令。
    candidates = []
    command = data.get("command")
    if isinstance(command, dict):
        command_data = command.get("data")
        if isinstance(command_data, dict):
            if isinstance(command_data.get("groups"), list):
                candidates.append(command_data["groups"])
            if isinstance(command_data.get("buckets"), list):
                candidates.append([{"buckets": command_data["buckets"]}])
    if isinstance(data.get("groups"), list):
        candidates.append(data["groups"])
    if isinstance(data.get("buckets"), list):
        candidates.append([{"buckets": data["buckets"]}])
    inner = data.get("data")
    if isinstance(inner, dict):
        if isinstance(inner.get("groups"), list):
            candidates.append(inner["groups"])
        if isinstance(inner.get("buckets"), list):
            candidates.append([{"buckets": inner["buckets"]}])
    groups = next((c for c in candidates if c), [])
    now_val = time.time() if now is None else float(now)
    found = {}
    for g in groups:
        if not isinstance(g, dict):
            continue
        buckets = g.get("buckets")
        for b in (buckets if isinstance(buckets, list) else []):
            if not isinstance(b, dict):
                continue
            bid = b.get("id")
            label = _AGY_LABEL_MAP.get(bid)
            frac = _finite_number(b.get("remaining_fraction"))
            if not label or frac is None:
                continue
            used_pct = (1.0 - min(1.0, max(0.0, frac))) * 100.0
            item = {"id": bid, "label": label, "usedPct": used_pct}
            ep = _parse_iso_epoch(b.get("reset_time"), require_tz=True)
            if ep and (ep > now_val or used_pct > 0.0):
                item["resetsAt"] = int(ep)
            found[bid] = item
    buckets = [found[bid] for bid, _ in AGY_LABELS if bid in found]
    if not buckets:
        raise RuntimeError("没有返回额度")
    for bucket in buckets:
        try:
            bucket["resetsAt"] = int(bucket.get("resetsAt") or 0)
        except (TypeError, ValueError):
            bucket["resetsAt"] = 0
    return {"ts": time.time(), "buckets": buckets}


_AGY_CAPABILITY_MEMO = {}


def _agy_env():
    env = {k: v for k, v in os.environ.items() if k not in ("GEMINI_API_KEY", "GOOGLE_GEMINI_BASE_URL")}
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


def _process_group_alive(pgid):
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _kill_process_group(proc):
    if proc is None:
        return
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        try:
            if proc.poll() is None:
                proc.terminate()
        except OSError:
            pass
    deadline = time.monotonic() + 0.2
    while proc.poll() is None and time.monotonic() < deadline:
        try:
            proc.wait(timeout=max(0.01, min(0.05, deadline - time.monotonic())))
        except subprocess.TimeoutExpired:
            pass
    while _process_group_alive(pgid) and time.monotonic() < deadline:
        time.sleep(0.01)
    # 即使父进程先退出或子进程忽略 SIGTERM，也要对整个进程组补 SIGKILL。
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        try:
            if proc.poll() is None:
                proc.kill()
        except OSError:
            pass
    if proc.poll() is None:
        try:
            proc.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            pass
    else:
        try:
            proc.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            pass


_AGY_AUTH_PATTERN = (
    r"authentication required|not logged in|login required|please (?:log ?in|sign ?in)|unauthorized|"
    r"invalid (?:token|session|credential)|http\s*(?:401|403)\b|"
    r"status(?:\s+code)?\s*[:=]?\s*(?:401|403)\b|\b403\s+forbidden\b"
)
_AGY_AUTH_RE = re.compile(_AGY_AUTH_PATTERN, re.I)
# 警告前缀行（WARNING/[WARN]）仍参与认证判定，但仅凭弱提示 login required 不足以触发。
_AGY_AUTH_WARNING_PATTERN = (
    r"authentication required|not logged in|please (?:log ?in|sign ?in)|unauthori[sz]ed|"
    r"invalid (?:token|session|credential)|http\s*(?:401|403)\b|"
    r"status(?:\s+code)?\s*[:=]?\s*(?:401|403)\b|\b403\s+forbidden\b"
)
_AGY_AUTH_WARNING_RE = re.compile(_AGY_AUTH_WARNING_PATTERN, re.I)
_AGY_WARNING_PREFIX_RE = re.compile(
    r"^\s*(?:\[\s*warn(?:ing)?\s*\]|warn(?:ing)?\b)\s*[:：-]?",
    re.I,
)
_AGY_AUTH_PROMPT_RE = re.compile(
    r"please\s+(?:log\s?in|sign\s?in)|authentication required|not logged in|unauthori[sz]ed",
    re.I,
)
# 仅过滤无关插件警告（如 optional plugin: login required），警告前缀行本身仍需参与判定。
_AGY_WARNING_LINE_RE = re.compile(
    r"\boptional[-_\s]+plugin\b|"
    r"\bplugin\b[^\n]{0,80}\b(?:optional|notice|skipp?ed|disabled|ignored|deprecated)\b|"
    r"\boptional\b[^\n]{0,80}\bplugin\b",
    re.I,
)
_AGY_UNSUPPORTED_RE = re.compile(
    r"unknown (?:command|subcommand)|unrecognized (?:command|subcommand|argument|option|flag)|"
    r"unexpected argument|invalid (?:choice|subcommand|command)|no such (?:command|subcommand)|"
    r"not a (?:valid )?(?:command|subcommand)|unknown option", re.I)
_AGY_TAIL_AUTH_GRACE = 0.4


def _agy_auth_pattern(*texts):
    for text in texts:
        if not text:
            continue
        for line in text.splitlines():
            if _AGY_WARNING_LINE_RE.search(line):
                continue
            pattern = _AGY_AUTH_WARNING_RE if _AGY_WARNING_PREFIX_RE.search(line) else _AGY_AUTH_RE
            if pattern.search(line):
                return True
    return False


def _agy_prompt_pattern(*texts):
    for text in texts:
        if not text:
            continue
        lines = [line for line in text.splitlines() if not _AGY_WARNING_LINE_RE.search(line)]
        if lines and _AGY_AUTH_PROMPT_RE.search("\n".join(lines)):
            return True
    return False


def _agy_split_tail(data):
    """按换行拆出已完成行与未完成尾行；流式阶段只对完整行立即分类。"""
    idx = data.rfind(b"\n")
    if idx < 0:
        return b"", data
    return data[:idx + 1], data[idx + 1:]


def _run_process_capture(argv, timeout, cwd=None, env=None, auth_abort=False):
    """带单调时钟超时、撤权/退出取消与整组清理的子进程读取。"""
    _check_refresh_allowed()
    proc = subprocess.Popen(
        list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        env=env, cwd=cwd, start_new_session=True,
    )
    stdout, stderr, streams = b"", b"", [proc.stdout, proc.stderr]
    deadline = time.monotonic() + max(0.01, float(timeout))
    tail_auth_since = None
    try:
        while streams:
            _check_refresh_allowed()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("查询超时")
            ready, _, _ = select.select(streams, [], [], min(0.1, remaining))
            for stream in ready:
                chunk = os.read(stream.fileno(), 65536)
                if not chunk:
                    streams.remove(stream)
                elif stream is proc.stdout:
                    stdout += chunk
                else:
                    stderr += chunk
            if auth_abort:
                out_done, out_tail = _agy_split_tail(stdout)
                err_done, err_tail = _agy_split_tail(stderr)
                if _agy_auth_pattern(out_done.decode("utf-8", "replace"),
                                     err_done.decode("utf-8", "replace")):
                    raise CredentialError("未登录")
                if _agy_prompt_pattern(out_tail.decode("utf-8", "replace"),
                                       err_tail.decode("utf-8", "replace")):
                    if tail_auth_since is None:
                        tail_auth_since = time.monotonic()
                    if time.monotonic() - tail_auth_since >= _AGY_TAIL_AUTH_GRACE:
                        raise CredentialError("未登录")
                else:
                    tail_auth_since = None
        if auth_abort and _agy_auth_pattern(
                stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")):
            raise CredentialError("未登录")
        while True:
            _check_refresh_allowed()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("查询超时")
            try:
                proc.wait(timeout=min(0.1, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        _check_refresh_allowed()
        if auth_abort and _agy_auth_pattern(
                stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")):
            raise CredentialError("未登录")
        return proc.returncode, stdout.decode("utf-8", "replace"), stderr.decode("utf-8", "replace")
    except BaseException:
        _kill_process_group(proc)
        raise
    finally:
        if proc.poll() is None or _process_group_alive(proc.pid):
            _kill_process_group(proc)
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()


def _agy_rate_limit_pattern(text):
    return bool(re.search(r"\b429\b|rate[- ]?limit|too many requests", text, re.I))


def _agy_fingerprint(bin_path):
    real = os.path.realpath(bin_path)
    try:
        st = os.stat(real)
        return "%s|%d|%d|%d" % (real, st.st_ino, st.st_mtime_ns, st.st_size)
    except OSError:
        return real


def _agy_capability_path():
    return os.path.join(CACHE_DIR, "agy-capability.json")


def _read_agy_capability_cache():
    doc = _load_json_dict(_agy_capability_path())
    return doc if isinstance(doc, dict) else {}


def _write_agy_capability_cache(doc):
    try:
        if len(doc) > 32:
            # 保留最近探测的少量指纹，避免频繁升级图标时缓存无限增长。
            items = sorted(doc.items(), key=lambda kv: _finite_number((kv[1] or {}).get("probedAt")) or 0)
            doc = dict(items[-32:])
        _atomic_write_json(_agy_capability_path(), doc)
    except Exception:
        pass


def _probe_agy_usage(bin_path):
    """只运行本地 help，判断是否支持 `usage --json`。

    返回三态：明确支持、明确旧版不支持、无法判定。无法判定时仍优先尝试
    `usage --json`，绝不在一次失败请求后再跑第二条命令。
    """
    try:
        rc, stdout, stderr = _run_process_capture(
            [bin_path, "usage", "--help"], AGY_PROBE_TIMEOUT, cwd=HOME, env=_agy_env())
    except RefreshCancelled:
        raise
    except Exception:
        return AGY_CAP_UNKNOWN
    text = (stdout + "\n" + stderr).strip()
    low = text.lower()
    if rc == 0:
        # 帮助只列通用 Usage/用法 时不足以判定旧版或支持；只有同一行明确写出
        # usage ... --json 才判支持，其余保持未知并在下一轮优先尝试 usage --json。
        if any(re.search(r"\busage\b", line) and "--json" in line for line in low.splitlines()):
            return AGY_CAP_SUPPORTED
        return AGY_CAP_UNKNOWN
    if _AGY_UNSUPPORTED_RE.search(low):
        return AGY_CAP_LEGACY
    return AGY_CAP_UNKNOWN


def _agy_capability_mode(bin_path):
    fp = _agy_fingerprint(bin_path)
    memo = _AGY_CAPABILITY_MEMO.get(fp)
    if memo in (AGY_CAP_SUPPORTED, AGY_CAP_LEGACY, AGY_CAP_UNKNOWN):
        return memo
    cache = _read_agy_capability_cache()
    entry = cache.get(fp)
    if isinstance(entry, dict):
        mode = entry.get("mode")
        if mode in (AGY_CAP_SUPPORTED, AGY_CAP_LEGACY, AGY_CAP_UNKNOWN):
            _AGY_CAPABILITY_MEMO[fp] = mode
            return mode
        if isinstance(entry.get("supportsUsageJson"), bool):
            mode = AGY_CAP_SUPPORTED if entry["supportsUsageJson"] else AGY_CAP_LEGACY
            _AGY_CAPABILITY_MEMO[fp] = mode
            return mode
    mode = _probe_agy_usage(bin_path)
    _AGY_CAPABILITY_MEMO[fp] = mode
    _record_agy_capability(bin_path, mode)
    return mode


def _record_agy_capability(bin_path, mode):
    if mode not in (AGY_CAP_SUPPORTED, AGY_CAP_LEGACY, AGY_CAP_UNKNOWN):
        return
    fp = _agy_fingerprint(bin_path)
    _AGY_CAPABILITY_MEMO[fp] = mode
    cache = _read_agy_capability_cache()
    cache[fp] = {"supportsUsageJson": mode == AGY_CAP_SUPPORTED, "mode": mode, "probedAt": time.time()}
    _write_agy_capability_cache(cache)


def agy_supports_usage_json(bin_path):
    """按可执行文件指纹缓存帮助能力；只有明确旧版不支持时才使用旧命令。"""
    return _agy_capability_mode(bin_path) != AGY_CAP_LEGACY


def _run_agy_usage(bin_path, command=None):
    mode = _agy_capability_mode(bin_path) if command is None else None
    args = tuple(command) if command is not None else (
        AGY_LEGACY_COMMAND if mode == AGY_CAP_LEGACY else AGY_USAGE_COMMAND)
    rc, stdout, stderr = _run_process_capture(
        [bin_path] + list(args), AGY_TIMEOUT, cwd=HOME, env=_agy_env(), auth_abort=True)
    looked = (stdout + "\n" + stderr).lower()
    if _agy_auth_pattern(stdout, stderr):
        raise CredentialError("未登录")
    if _agy_rate_limit_pattern(looked) and (rc != 0 or not stdout.strip()):
        raise HttpStatusError(429, "请求受限，稍后自动重试")
    if rc != 0:
        if mode != AGY_CAP_LEGACY and _AGY_UNSUPPORTED_RE.search(looked):
            # 明确识别出旧版不支持：记住供后续刷新使用旧命令，但本次不重发第二条请求。
            _record_agy_capability(bin_path, AGY_CAP_LEGACY)
            raise RuntimeError("当前版本不支持 usage --json")
        raise RuntimeError("没有返回额度")
    return stdout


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
            menu, detail = source_places(cfg, source, default=(source not in ("agy", "commandcode")))
            if not (menu or detail):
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


def compute_failure_retry_seconds(ttl, count):
    base = max(float(FETCH_CACHE_MIN_SECONDS), float(ttl))
    cap = max(base, float(FAILURE_BACKOFF_MAX_SECONDS))
    step = max(1, int(count))
    if step <= 1:
        return base
    try:
        delay = base * (2 ** min(step - 1, 10))
    except OverflowError:
        delay = cap
    return float(min(delay, cap))


def _read_failure(state, key):
    e = _guardrails_entry(state, key)
    f = e.get("failure") if e else None
    if not isinstance(f, dict):
        return None
    cnt, until = f.get("count"), _finite_number(f.get("until"))
    if isinstance(cnt, bool) or not isinstance(cnt, int) or cnt < 1 or until is None:
        return None
    err = f.get("error") if (isinstance(f.get("error"), str) and f.get("error")) else "网络不可达"
    return {"count": cnt, "until": until, "error": err}


def _set_failure(state, key, count, until, error, now):
    _guardrails_entry(state, key, create=True)["failure"] = {
        "count": int(count), "until": float(until), "error": error, "ts": now,
    }


def _clear_failure(state, key):
    e = _guardrails_entry(state, key)
    if e is not None:
        e.pop("failure", None)
        _cleanup_guardrails(state, key)


def _failure_active(failure, now, ttl=None):
    if failure is None:
        return False
    horizon = max(float(FAILURE_BACKOFF_MAX_SECONDS), float(ttl or FETCH_CACHE_DEFAULT_SECONDS))
    delta = failure["until"] - now
    return 0 < delta <= horizon


def _read_paused(state, key):
    e = _guardrails_entry(state, key)
    paused = e.get("paused") if e else None
    return paused if isinstance(paused, str) and paused else None


def _set_paused(state, key, error, now=None):
    entry = _guardrails_entry(state, key, create=True)
    was_paused = entry.get("paused") if isinstance(entry.get("paused"), str) and entry.get("paused") else None
    entry["paused"] = str(error)
    now_val = _finite_number(now)
    if now_val is not None and (not was_paused or _finite_number(entry.get("pausedAt")) is None):
        entry["pausedAt"] = now_val


def _clear_paused(state, key):
    e = _guardrails_entry(state, key)
    if e is not None:
        e.pop("paused", None)
        e.pop("pausedAt", None)
        _cleanup_guardrails(state, key)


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


_CURSOR_MAIN_FIELDS = (
    "modelsPct", "otherPct", "totalPct", "cycleStart", "cycleEnd",
    "includedSpend", "planLimit", "bonusSpend", "message",
)


def _cursor_main_live(data, now):
    if not isinstance(data, dict):
        return False
    if "modelsPct" not in data or "otherPct" not in data:
        return False
    end = _timestamp_seconds(data.get("cycleEnd"))
    return not (end is not None and end <= now)


def _commandcode_monthly_live(monthly, now):
    if not isinstance(monthly, dict):
        return False
    if monthly.get("kind") == "percent":
        reset = _timestamp_seconds(monthly.get("resetsAt"))
        return not (reset is not None and reset <= now)
    if monthly.get("kind") == "balance":
        return _finite_number(monthly.get("remaining")) is not None
    return False


def _merge_partial_data(key, partial, fallback, now, failed=()):
    """单端失败时保留同身份仍有效的失败端旧值与原始重置时间。"""
    if not isinstance(partial, dict):
        return None
    out = dict(partial)
    if not isinstance(fallback, dict) or fallback.get("error"):
        return out
    if key == "cursor":
        if not ("modelsPct" in out and "otherPct" in out):
            if _cursor_main_live(fallback, now):
                for field in _CURSOR_MAIN_FIELDS:
                    if field in fallback:
                        out[field] = fallback[field]
        if out.get("grok") is None and "grokError" in out:
            old = fallback.get("grok")
            if isinstance(old, dict) and old.get("pct") is not None and _window_live(old, now):
                out["grok"] = json.loads(json.dumps(old))
            else:
                out.pop("grok", None)
        return out
    if key == "commandcode":
        if "subscriptions" in failed:
            old = fallback.get("monthly")
            if _commandcode_monthly_live(old, now):
                out["monthly"] = json.loads(json.dumps(old))
        if "credits" in failed:
            for name, _label in COMMANDCODE_WINDOWS:
                old_w = fallback.get(name)
                if commandcode_active_window(old_w, now) is not None and out.get(name) is None:
                    out[name] = json.loads(json.dumps(old_w))
        return out
    return out


def _source_window_resets(key, raw):
    """Return {window_id: resetsAt_seconds} for windows present in a raw snapshot."""
    out = {}
    if not isinstance(raw, dict) or raw.get("error"):
        return out
    if key == "codex":
        if raw.get("source") != "app-server-v1":
            return out
        for name in ("primary", "secondary"):
            if _finite_number(raw.get(name + "Pct")) is None:
                continue
            r = _finite_number(raw.get(name + "ResetsAt"))
            if r is not None and r > 0:
                out[name] = r
    elif key == "agy":
        for bucket in raw.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bid = bucket.get("id")
            if not isinstance(bid, str) or not bid or _finite_number(bucket.get("usedPct")) is None:
                continue
            r = _finite_number(bucket.get("resetsAt"))
            if r is not None and r > 0:
                out[bid] = r
    elif key == "cursor":
        if (_finite_number(raw.get("modelsPct")) is not None
                and _finite_number(raw.get("otherPct")) is not None):
            r = _timestamp_seconds(raw.get("cycleEnd"))
            if r is not None and r > 0:
                out["main"] = r
        grok = raw.get("grok")
        if isinstance(grok, dict) and _finite_number(grok.get("pct")) is not None:
            r = _timestamp_seconds(grok.get("resetsAt"))
            if r is not None and r > 0:
                out["grok"] = r
    elif key == "commandcode":
        for name, _label in COMMANDCODE_WINDOWS:
            w = raw.get(name)
            if isinstance(w, dict) and _finite_number(w.get("pct")) is not None:
                r = _timestamp_seconds(w.get("resetsAt"))
                if r is not None and r > 0:
                    out[name] = r
        monthly = raw.get("monthly")
        if (isinstance(monthly, dict) and monthly.get("kind") == "percent"
                and _finite_number(monthly.get("pct")) is not None):
            r = _timestamp_seconds(monthly.get("resetsAt"))
            if r is not None and r > 0:
                out["monthly"] = r
    elif key == "claude":
        for name in ("session", "week"):
            w = raw.get(name)
            if isinstance(w, dict) and _finite_number(w.get("pct")) is not None:
                r = _timestamp_seconds(w.get("resetsAt"))
                if r is not None and r > 0:
                    out[name] = r
    return out


def evaluate_reset_schedule(key, raw, now, ttl, guard, preset, min_interval, last_ts):
    """Pure decision for cross-reset refresh and pre-reset alignment.

    Returns a dict with:
      reset_due: bool            # an expired window needs one targeted fetch
      target: float | None       # max eligible expired resetsAt
      reset_refreshed_at: float | None  # monotonic value to persist before fetch
      align_defer: bool          # defer TTL-due fetch until after a near reset
      clear_refreshed: bool      # stored resetRefreshedAt invalidated by clock rollback
    """
    out = {
        "reset_due": False,
        "target": None,
        "reset_refreshed_at": None,
        "align_defer": False,
        "clear_refreshed": False,
    }
    now_val = _finite_number(now)
    if now_val is None:
        return out
    guard = guard if isinstance(guard, dict) else {}
    prev = _finite_number(guard.get("resetRefreshedAt"))
    if prev is not None and prev > now_val + 86400.0:
        prev = None
        out["clear_refreshed"] = True
    if key in ("claude", "deepseek") or normalize_refresh_preset(preset) == "manual":
        return out
    windows = list(_source_window_resets(key, raw).values())
    if not windows:
        return out
    required_gap = 300.0 if key == "codex" else 60.0
    given_gap = _finite_number(min_interval)
    if given_gap is not None and given_gap > required_gap:
        required_gap = given_gap
    last = _finite_number(last_ts)
    interval_ok = last is None or (now_val - last) >= required_gap
    prev_threshold = (prev or 0.0) + 300.0
    due_targets = []
    near_reset = False
    for r in windows:
        if 0.0 < (r - now_val) <= 90.0:
            near_reset = True
        elapsed = now_val - r
        if 30.0 <= elapsed <= 86400.0 and r > prev_threshold:
            due_targets.append(r)
    if due_targets and interval_ok:
        target = max(due_targets)
        out["reset_due"] = True
        out["target"] = target
        out["reset_refreshed_at"] = max(prev or 0.0, target)
        return out
    ttl_val = _finite_number(ttl)
    ttl_due = ttl_val is None or last is None or (now_val - last) >= ttl_val
    if ttl_due and near_reset and visible_source_data(key, raw, now_val) is not None:
        out["align_defer"] = True
    return out


def _failure_fallback(key, fallback, now):
    if not isinstance(fallback, dict) or fallback.get("error"):
        return fallback
    if key in ("cursor", "commandcode", "claude", "agy"):
        return visible_source_data(key, fallback, now)
    return fallback


def resolve_guarded(key, enabled, fetcher, cached, fresh, state, current_cid=None,
                    manual=False, now=None, skip_fetch=False, last_error=None,
                    recover=False, ttl=None, reset_due=False):
    if not enabled:
        return None, None, False, False
    now_val = time.time() if now is None else float(now)
    ttl_val = _finite_number(ttl)
    if ttl_val is None or ttl_val <= 0:
        ttl_val = float(SOURCE_DEFAULT_FETCH_SECONDS.get(key, FETCH_CACHE_DEFAULT_SECONDS))
    fresh_for_ttl = fresh
    if manual or recover:
        fresh = False
    cached = cached if isinstance(cached, dict) else None
    net_identity = key in ("claude", "cursor", "deepseek", "commandcode")
    if cached and not cached.get("error"):
        if net_identity:
            fallback = cached if (current_cid and cached.get("credId") == current_cid) else None
        else:
            fallback = cached if (current_cid is None or not cached.get("credId") or cached.get("credId") == current_cid) else None
    else:
        fallback = None
    if key == "agy" and not fresh_for_ttl:
        # agy 无法核对身份：TTL 到期后失败/超时/退避不得回退旧值，只能等待下一次成功采样。
        fallback = None
    circuit = _read_circuit(state, key)
    backoff = _read_backoff(state, key)
    if backoff is not None and (backoff["until"] - now_val) > BACKOFF_MAX_SECONDS:
        _clear_backoff(state, key)
        backoff = None
    active_backoff = backoff if _backoff_active(backoff, now_val) else None
    failure = _read_failure(state, key)
    failure_horizon = max(float(FAILURE_BACKOFF_MAX_SECONDS), float(ttl_val))
    if failure is not None and (failure["until"] - now_val) > failure_horizon:
        _clear_failure(state, key)
        failure = None
    active_failure = failure if _failure_active(failure, now_val, ttl_val) else None
    paused = _read_paused(state, key) if key == "agy" else None
    if paused is not None and not recover:
        return None, paused, False, True

    if skip_fetch:
        cached_err = cached.get("error") if (isinstance(cached, dict) and cached.get("error") and (not cached.get("credId") or cached.get("credId") == current_cid)) else None
        circ_err = circuit["error"] if (circuit and (current_cid is None or circuit["credId"] == current_cid)) else None
        fail_err = active_failure["error"] if active_failure else None
        return skipped_result(fallback, cached_err, read_last_error(last_error, current_cid), circ_err,
                              active_backoff["error"] if active_backoff else None, fail_err)

    if circuit is not None:
        if current_cid is None:
            # 凭据当前不可读不能解除 401/403 暂停，也不能展示旧缓存。
            return None, circuit["error"], False, True
        if current_cid != circuit["credId"]:
            # 凭据已重新认证（指纹变化），允许重新验证。
            _clear_circuit(state, key)
            circuit = None
        elif not recover:
            # 同一凭据的普通手动刷新不能解除熔断；只有明确重验成功才恢复。
            return None, circuit["error"], False, True

    if active_backoff is not None:
        # 429 退避（含 Retry-After）不可被手动、重验或重启绕过。
        fb = _failure_fallback(key, fallback, now_val)
        return (fb, active_backoff["error"], True, False) if fb else (None, active_backoff["error"], False, False)

    if active_failure is not None:
        fb = _failure_fallback(key, fallback, now_val)
        return (fb, active_failure["error"], True, False) if fb else (None, active_failure["error"], False, False)

    guard = _guardrails_entry(state, key, create=True)
    if (manual or recover) and manual_throttled(guard, now_val):
        return fallback, None, False, False

    if fresh and not manual and not recover and not reset_due:
        return fallback, None, False, False

    previous_manual = guard.get("manualTs")
    marked_manual = False
    previous_reset = guard.get("resetRefreshedAt")
    reset_marked = False
    if reset_due:
        target = None
        if isinstance(reset_due, bool):
            prev_num = _finite_number(previous_reset)
            threshold = (prev_num or 0.0) + 300.0
            candidates = [
                r for r in _source_window_resets(key, cached).values()
                if 30.0 <= (now_val - r) <= 86400.0 and r > threshold
            ]
            if candidates:
                target = max(candidates)
        else:
            target = _finite_number(reset_due)
        if target is not None:
            guard["resetRefreshedAt"] = max(_finite_number(previous_reset) or 0.0, target)
            reset_marked = True
    def undo_manual():
        if marked_manual:
            if previous_manual is None:
                guard.pop("manualTs", None)
            else:
                guard["manualTs"] = previous_manual
            _cleanup_guardrails(state, key)
    def undo_reset():
        if reset_marked:
            if previous_reset is None:
                guard.pop("resetRefreshedAt", None)
            else:
                guard["resetRefreshedAt"] = previous_reset
    try:
        _check_refresh_allowed()
        if manual or recover:
            guard["manualTs"] = now_val
            marked_manual = True
        data = fetcher()
        # 采集完成后再复核一次：中途撤权/断网/退出取得的迟到结果不得落盘。
        _check_refresh_allowed()
    except RefreshCancelled:
        undo_reset()
        undo_manual()
        return fallback, None, False, False
    except InterruptedError:
        undo_reset()
        undo_manual()
        fb = _failure_fallback(key, fallback, now_val)
        return (fb, last_error, bool(last_error and fb), False) if fb else (None, last_error, False, False)
    except PartialFailure as exc:
        if not _refresh_allowed():
            undo_reset()
            undo_manual()
            return fallback, None, False, False
        status = getattr(exc, "status", None)
        if status in (401, 403):
            if current_cid:
                _set_circuit(state, key, status, current_cid, str(exc), now_val)
            _clear_backoff(state, key)
            _clear_failure(state, key)
            return None, str(exc), False, True
        partial = exc.data if (isinstance(exc.data, dict) and not exc.data.get("error")) else None
        merged = _merge_partial_data(key, partial, fallback, now_val, getattr(exc, "failed", ()))
        if status == 429:
            cnt = (backoff["count"] if backoff is not None else 0) + 1
            delay = compute_backoff_seconds(cnt, getattr(exc, "retry_after", None), now=now_val)
            _set_backoff(state, key, cnt, now_val + delay, str(exc), now_val)
            _clear_failure(state, key)
            if merged is not None:
                # 保留另一个有效端点的结果和同身份旧值，但整源按失败标快照；不进历史/趋势/新告警。
                return merged, str(exc), True, False
            fb = _failure_fallback(key, fallback, now_val)
            return (fb, str(exc), True, False) if fb else (None, str(exc), False, False)
        count = (failure["count"] if failure is not None else 0) + 1
        delay = compute_failure_retry_seconds(ttl_val, count)
        _set_failure(state, key, count, now_val + delay, str(exc), now_val)
        if merged is not None:
            return merged, str(exc), True, False
        fb = _failure_fallback(key, fallback, now_val)
        return (fb, str(exc), True, False) if fb else (None, str(exc), False, False)
    except CredentialError as exc:
        if not _refresh_allowed():
            undo_reset()
            undo_manual()
            return fallback, None, False, False
        status = getattr(exc, "status", None)
        if status in (401, 403):
            if key == "agy":
                _clear_backoff(state, key)
                _clear_failure(state, key)
                _set_paused(state, key, str(exc), now_val)
            elif current_cid:
                _set_circuit(state, key, status, current_cid, str(exc), now_val)
            _clear_backoff(state, key)
            _clear_failure(state, key)
            return None, str(exc), False, True
        if key == "agy":
            _clear_backoff(state, key)
            _clear_failure(state, key)
            _set_paused(state, key, str(exc), now_val)
        else:
            _clear_failure(state, key)
        return None, str(exc), False, True
    except Exception as exc:
        if not _refresh_allowed():
            undo_reset()
            undo_manual()
            return fallback, None, False, False
        status = getattr(exc, "status", None)
        if status in (401, 403):
            if current_cid:
                _set_circuit(state, key, status, current_cid, str(exc), now_val)
            _clear_backoff(state, key)
            _clear_failure(state, key)
            return None, str(exc), False, True
        if status == 429:
            cnt = (backoff["count"] if backoff is not None else 0) + 1
            delay = compute_backoff_seconds(cnt, getattr(exc, "retry_after", None), now=now_val)
            _set_backoff(state, key, cnt, now_val + delay, str(exc), now_val)
            _clear_failure(state, key)
            fb = _failure_fallback(key, fallback, now_val)
            return (fb, str(exc), True, False) if fb else (None, str(exc), False, False)
        if key == "agy" and str(exc) == "未安装":
            fb = _failure_fallback(key, fallback, now_val)
            return (fb, str(exc), True, False) if fb else (None, str(exc), False, False)
        count = (failure["count"] if failure is not None else 0) + 1
        delay = compute_failure_retry_seconds(ttl_val, count)
        _set_failure(state, key, count, now_val + delay, str(exc), now_val)
        fb = _failure_fallback(key, fallback, now_val)
        return (fb, str(exc), True, False) if fb else (None, str(exc), False, False)

    _clear_circuit(state, key)
    _clear_backoff(state, key)
    _clear_failure(state, key)
    _clear_paused(state, key)
    if isinstance(data, dict) and data.get("error"):
        return None, str(data.get("error")), False, True
    return data, None, False, False


def manual_throttled(state, now):
    if not isinstance(state, dict) or "manualTs" not in state:
        return False
    last, now_val = _finite_number(state.get("manualTs")), _finite_number(now)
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


def _timestamp_seconds(value):
    num = _finite_number(value)
    if num is None or num <= 0:
        return None
    return num / 1000.0 if num > 1e12 else num


def _window_live(window, now):
    if not isinstance(window, dict):
        return False
    reset = _timestamp_seconds(window.get("resetsAt"))
    return not (reset is not None and reset <= now)


def claude_visible(claude, now=None):
    if not isinstance(claude, dict) or claude.get("error"):
        return None
    now_val = time.time() if now is None else float(now)
    out = dict(claude)
    live = 0
    for key in ("session", "week", "extra"):
        window = out.get(key)
        if isinstance(window, dict):
            if _window_live(window, now_val):
                live += 1
            else:
                out.pop(key, None)
    models = []
    for item in out.get("models") or []:
        if isinstance(item, dict) and _window_live(item, now_val):
            models.append(item)
            live += 1
    out["models"] = models
    return out if live else None


def cursor_visible(cursor, now=None):
    if not isinstance(cursor, dict) or cursor.get("error"):
        return None
    now_val = time.time() if now is None else float(now)
    out = dict(cursor)
    cycle_end = _timestamp_seconds(out.get("cycleEnd"))
    main_live = ("modelsPct" in out and "otherPct" in out) and not (cycle_end is not None and cycle_end <= now_val)
    if not main_live:
        for key in ("modelsPct", "otherPct", "totalPct", "cycleStart", "cycleEnd",
                    "includedSpend", "planLimit", "bonusSpend", "message"):
            out.pop(key, None)
    grok = out.get("grok")
    grok_live = isinstance(grok, dict) and grok.get("pct") is not None and _window_live(grok, now_val)
    if not grok_live:
        out.pop("grok", None)
    if not main_live and not grok_live:
        return None
    return out


def commandcode_visible(data, now=None):
    if not isinstance(data, dict) or data.get("error"):
        return None
    now_val = time.time() if now is None else float(now)
    out = dict(data)
    active = 0
    for key, _ in COMMANDCODE_WINDOWS:
        if commandcode_active_window(out.get(key), now_val) is None:
            out.pop(key, None)
        else:
            active += 1
    monthly = out.get("monthly")
    if isinstance(monthly, dict) and monthly.get("kind") == "percent":
        reset = _timestamp_seconds(monthly.get("resetsAt"))
        if reset is not None and reset <= now_val:
            out.pop("monthly", None)
            monthly = None
    has_monthly = isinstance(monthly, dict) and (
        (monthly.get("kind") == "percent" and _finite_number(monthly.get("pct")) is not None) or
        (monthly.get("kind") == "balance" and _finite_number(monthly.get("remaining")) is not None))
    return out if (active or has_monthly) else None


def visible_source_data(key, data, now=None):
    now_val = time.time() if now is None else float(now)
    if key == "codex":
        return codex_visible(data, now_val)
    if key == "agy":
        if not isinstance(data, dict):
            return None
        out = apply_agy_reset(data, now_val)
        return out if out.get("buckets") else None
    if key == "claude":
        return claude_visible(data, now_val)
    if key == "cursor":
        return cursor_visible(data, now_val)
    if key == "commandcode":
        return commandcode_visible(data, now_val)
    if isinstance(data, dict) and data.get("error"):
        return None
    return data


def _col_source_id(col):
    lbl = col.get("label") or ""
    if lbl.startswith("Cursor /"):
        return "cursor"
    return {"ChatGPT": "codex", "Claude": "claude", "Antigravity": "agy", "Cursor": "cursor", "DeepSeek": "deepseek", "CommandCode": "commandcode", "Command Code": "commandcode"}.get(lbl)


def build_notify_windows(cfg, data_by_source, stale_flags, now):
    """构造满额重置恢复提醒可用的滚动窗口（排除 DeepSeek 余额与 Command Code 月度）。"""
    import notify
    windows = []
    data = data_by_source if isinstance(data_by_source, dict) else {}
    stale = stale_flags if isinstance(stale_flags, dict) else {}
    now_val = _finite_number(now)
    now_val = time.time() if now_val is None else now_val

    def add(key, source, metric, pct_val, cycle_raw, exceeded=False):
        pct_num = _finite_number(pct_val)
        if pct_num is None:
            return
        cycle = "" if cycle_raw in (None, "") else notify.cycle_token(cycle_raw)
        windows.append({
            "key": key,
            "source": source,
            "metric": metric,
            "pct": float(pct_num),
            "exceeded": bool(exceeded),
            "cycle": cycle,
        })

    codex = data.get("codex")
    if not stale.get("codex") and isinstance(codex, dict) and not codex.get("error"):
        for key, label, sk in (
            ("codex.primary", "5小时额度", "primary"),
            ("codex.secondary", "周额度", "secondary"),
        ):
            add(key, "ChatGPT", label, codex.get(sk + "Pct"), codex.get(sk + "ResetsAt"))

    claude = data.get("claude")
    if not stale.get("claude") and isinstance(claude, dict) and not claude.get("error"):
        for key, label in (("session", "5小时额度"), ("week", "周额度"), ("extra", "额外用量")):
            window = claude.get(key)
            if isinstance(window, dict):
                add("claude." + key, "Claude", label, window.get("pct"), window.get("resetsAt"),
                    exceeded=window.get("exceeded") is True)
        for model in claude.get("models") or []:
            if not isinstance(model, dict):
                continue
            add(model.get("key") or "claude.model", "Claude", model.get("label") or "模型",
                model.get("pct"), model.get("resetsAt"), exceeded=model.get("exceeded") is True)

    agy = data.get("agy")
    if not stale.get("agy") and isinstance(agy, dict) and not agy.get("error"):
        for bucket in agy.get("buckets") or []:
            if not isinstance(bucket, dict):
                continue
            bid = str(bucket.get("id") or "额度")
            add("agy." + bid, "Antigravity", str(bucket.get("label") or bid),
                bucket.get("usedPct"), bucket.get("resetsAt"), exceeded=bucket.get("exceeded") is True)

    cursor = data.get("cursor")
    if not stale.get("cursor") and isinstance(cursor, dict) and not cursor.get("error"):
        has_main = (_finite_number(cursor.get("modelsPct")) is not None
                    and _finite_number(cursor.get("otherPct")) is not None)
        cycle_end = cursor.get("cycleEnd")
        if has_main:
            if _finite_number(cursor.get("totalPct")) is not None:
                add("cursor.total", "Cursor", "合计", cursor.get("totalPct"), cycle_end)
            add("cursor.models", "Cursor", "Cursor Models", cursor.get("modelsPct"), cycle_end)
            add("cursor.other", "Cursor", "Others Models", cursor.get("otherPct"), cycle_end)
        grok = cursor.get("grok")
        if isinstance(grok, dict):
            add("cursor.grok", "Cursor", "Grok Bot", grok.get("pct"), grok.get("resetsAt"),
                exceeded=grok.get("exceeded") is True)

    commandcode = data.get("commandcode")
    if not stale.get("commandcode") and isinstance(commandcode, dict) and not commandcode.get("error"):
        for key, label in COMMANDCODE_WINDOWS:
            window = commandcode_active_window(commandcode.get(key), now_val)
            if window is not None:
                add("commandcode." + key, "Command Code", label, window["pct"],
                    window.get("resetsAt"), exceeded=window.get("exceeded") is True)
    return windows


def _manual_cooldown_until(now, guardrails, state=None, extra_manual_ts=None):
    stamps = []
    now_val = _finite_number(now)

    def take(value):
        num = _finite_number(value)
        if num is not None and (now_val is None or 0 <= now_val - num):
            stamps.append(num)

    if isinstance(state, dict):
        take(state.get("manualTs"))
    take(extra_manual_ts)
    if isinstance(guardrails, dict):
        for entry in guardrails.values():
            if isinstance(entry, dict):
                take(entry.get("manualTs"))
    if not stamps:
        return 0.0
    return max(stamps) + float(MANUAL_THROTTLE_SECONDS)


def _footer_time_label(ts, now, with_date=True):
    stamp = _finite_number(ts)
    if stamp is None or stamp <= 0:
        return None
    dt = datetime.fromtimestamp(stamp)
    now_dt = datetime.fromtimestamp(now)
    if with_date and dt.date() != now_dt.date():
        return dt.strftime("%m/%d %H:%M")
    return dt.strftime("%H:%M")


def _footer_segments(ts, now, has_active, preset, claude_enabled=False):
    label = _footer_time_label(ts, now)
    if label is None:
        return [{"text": "暂无数据", "tone": "secondary"}, {"text": " · 手动刷新"}]
    if has_active:
        if preset == "manual":
            same_day = datetime.fromtimestamp(ts).date() == datetime.fromtimestamp(now).date()
            prefix = ("仅手动 · 上次更新 %s" % label) if same_day else ("仅手动 · %s" % label)
        else:
            prefix = "上次更新 %s" % label
        return [{"text": prefix, "tone": "secondary"}, {"text": " · 手动刷新"}]
    if claude_enabled:
        return [{"text": "Claude 同步于 %s" % label, "tone": "secondary"}, {"text": " · 重新读取"}]
    return [{"text": "暂无数据", "tone": "secondary"}, {"text": " · 手动刷新"}]


def build_payload(cfg, cursor, cursor_err, cursor_stale, deepseek, deepseek_err, deepseek_stale,
                  codex, codex_err, codex_stale, claude=None, claude_err=None, claude_stale=False,
                  agy=None, agy_err=None, agy_stale=False, credentials=None, trends=None,
                  commandcode=None, commandcode_err=None, commandcode_stale=False,
                  reset_raw=None, guardrails=None, claude_state=None,
                  state=None, agy_last_success_at=None, cred_ids=None):
    now = time.time()
    if guardrails is None and isinstance(state, dict) and isinstance(state.get("guardrails"), dict):
        guardrails = state.get("guardrails")
    if agy_last_success_at is None and isinstance(state, dict):
        agy_last_success_at = state.get("agyLastSuccessAt")
    warn, danger = float(cfg["thresholds"]["warn"]), float(cfg["thresholds"]["danger"])
    low_bal = float(cfg["deepseek"]["lowBalanceThreshold"])
    width, show_bars = int(cfg["display"]["barWidth"]), bool(cfg["display"]["showBars"])
    places = {k: source_places(cfg, k, default=(k not in ("agy", "commandcode"))) for k in SOURCE_ORDER_DEFAULT}
    raw_inputs = {
        "codex": codex, "claude": claude, "cursor": cursor, "deepseek": deepseek,
        "agy": agy, "commandcode": commandcode,
    }
    if isinstance(reset_raw, dict):
        for k, v in reset_raw.items():
            if k in raw_inputs and isinstance(v, dict):
                raw_inputs[k] = v
    codex = codex_visible(codex, now)
    cursor = visible_source_data("cursor", cursor, now)
    claude = visible_source_data("claude", claude, now)
    agy = visible_source_data("agy", agy, now)
    commandcode = visible_source_data("commandcode", commandcode, now)
    expired_maps = {}
    for _src in ("codex", "claude", "agy", "cursor", "commandcode"):
        _resets = _source_window_resets(_src, raw_inputs.get(_src))
        expired_maps[_src] = {k: r for k, r in _resets.items() if r <= now}
    if isinstance(claude_state, dict):
        _claude_state_name = claude_state.get("state")
        _claude_expired = [w for w in (claude_state.get("expiredWindows") or []) if w in ("session", "week")]
        if _claude_state_name == "active" and _claude_expired:
            for w in _claude_expired:
                expired_maps["claude"].setdefault(w, 0.0)
        elif _claude_state_name == "expired":
            for w in (_claude_expired or ["session", "week"]):
                expired_maps["claude"].setdefault(w, 0.0)
        elif _claude_state_name in ("disabled", "waiting_first_sync"):
            expired_maps["claude"] = {}
    cc_windows = commandcode_active_windows(commandcode, now)
    cc_err = commandcode_err or (commandcode.get("error") if isinstance(commandcode, dict) else None)
    ds_low, ds_unavail = deepseek_balance_state(deepseek, low_bal)

    # ---------- 菜单栏多列 ----------
    columns = []
    def add_col(label, value, tone):
        columns.append({"label": label, "value": value, "color": COLOR[tone]})

    codex = codex_visible(codex, time.time())
    codex_status = codex_err or ("正常" if codex else "暂无数据")
    if places["codex"][0]:
        values = [(codex or {}).get(k + "Pct") for k in ("primary", "secondary")]
        valid = [v for v in values if v is not None]
        value = "\u200a/\u200a".join("--" if v is None else "%d%%" % round(v) for v in values)
        add_col("ChatGPT", value if valid else "--", level(max(valid), warn, danger) if valid else "muted")
    if places["claude"][0]:
        if claude_mode(cfg) == CLAUDE_MODE_STATUSLINE:
            values = [_window_pct((claude or {}).get(k)) for k in ("session", "week")]
            valid = [v for v in values if v is not None]
            value = "\u200a/\u200a".join("--" if v is None else "%d%%" % int(round(v)) for v in values)
            add_col("Claude", value if valid else "--", level(max(valid), warn, danger) if valid else "muted")
        # 旧 sessionKey 渠道已下线
    if places["agy"][0]:
        if agy and agy.get("buckets"):
            by_id = {b.get("id"): _finite_number(b.get("usedPct")) for b in agy["buckets"]}
            values = [by_id.get(k) for k in ("gemini-5h", "gemini-weekly")]
            valid = [v for v in values if v is not None]
            if valid:
                value = "\u200a/\u200a".join("--" if v is None else "%d%%" % int(round(v)) for v in values)
                add_col("Antigravity", value, level(max(valid), warn, danger))
            elif expired_maps["agy"]:
                add_col("Antigravity", "--", "muted")
        elif agy_err:
            add_col("Antigravity", "--", "danger")
        elif expired_maps["agy"]:
            add_col("Antigravity", "--", "muted")
    if places["cursor"][0]:
        if cursor:
            has_main = _finite_number(cursor.get("modelsPct")) is not None and _finite_number(cursor.get("otherPct")) is not None
            mp, op = (cursor.get("modelsPct", 0.0), cursor.get("otherPct", 0.0)) if has_main else (None, None)
            gp = (cursor.get("grok") or {}).get("pct") if isinstance(cursor.get("grok"), dict) else None
            if has_main:
                val = "%d%%\u200a/\u200a%d%%" % (int(round(mp)), int(round(op)))
                lv = max(mp, op)
            else:
                val = "--\u200a/\u200a--"
                lv = None
            if gp is not None:
                val += "\u200a/\u200a%d%%" % int(round(float(gp)))
                lv = max(lv, float(gp)) if lv is not None else float(gp)
            if lv is not None:
                add_col("Cursor / Grok Bot" if gp is not None else "Cursor", val, level(lv, warn, danger))
            elif expired_maps["cursor"]:
                add_col("Cursor", "--", "muted")
        elif cursor_err:
            add_col("Cursor", "--", "danger")
        elif expired_maps["cursor"]:
            add_col("Cursor", "--", "muted")
    if places["deepseek"][0]:
        if deepseek and deepseek.get("total"):
            add_col("DeepSeek", "%s%s" % (currency_symbol(deepseek.get("currency")), deepseek["total"]), "danger" if (ds_low or ds_unavail) else "ok")
        elif deepseek_err or (deepseek or {}).get("error"):
            add_col("DeepSeek", "--", "danger")
    if places["commandcode"][0]:
        if commandcode and cc_windows:
            cc_by_key = {k: w for k, _, w in cc_windows}
            values = [cc_by_key[k]["pct"] if k in cc_by_key else None for k, _ in COMMANDCODE_WINDOWS]
            pcts = [w["pct"] for _, _, w in cc_windows]
            tone = "danger" if any(w["exceeded"] for _, _, w in cc_windows) else level(max(pcts), warn, danger)
            value = "\u200a/\u200a".join("--" if v is None else "%d%%" % int(round(v)) for v in values)
            add_col("CommandCode", value, tone)
        elif commandcode or cc_err:
            add_col("CommandCode", "--", "danger" if cc_err else "muted")
        elif expired_maps["commandcode"]:
            add_col("CommandCode", "--", "muted")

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
    _preset_now = refresh_preset(cfg)
    _guard_map = guardrails if isinstance(guardrails, dict) else {}
    def reset_hint_text(source):
        if not expired_maps.get(source):
            return None
        if source == "claude":
            return CLAUDE_RESET_WAITING_HINT
        if _preset_now == "manual":
            return "已重置，待手动刷新"
        g = _guard_map.get(source) if isinstance(_guard_map, dict) else None
        if isinstance(g, dict) and g:
            if isinstance(g.get("circuit"), dict):
                return None
            paused_msg = g.get("paused")
            if isinstance(paused_msg, str) and paused_msg:
                return None
            gstate = {"guardrails": {source: g}}
            if _backoff_active(_read_backoff(gstate, source), now):
                return None
            if _failure_active(_read_failure(gstate, source), now):
                return None
        return "已重置，稍后自动更新"
    def insert_reset_hint(blk, source, last_expired_idx):
        hint = reset_hint_text(source)
        if not hint:
            return
        row = note("\t" + hint)
        if last_expired_idx is None:
            blk.append(row)
        else:
            blk.insert(last_expired_idx + 1, row)
    def reset_row(resets_at, label="重置时间"):
        return note("\t%s  %s · %s" % (label, fmt_clock(resets_at), countdown(resets_at * 1000, with_minutes=False)))
    stale_flags = {
        "codex": bool(codex_stale and codex), "claude": bool(claude_stale and claude),
        "agy": bool(agy_stale and agy), "cursor": bool(cursor_stale and cursor),
        "deepseek": bool(deepseek_stale and deepseek),
        "commandcode": bool(commandcode_stale and commandcode),
    }
    def trend_row(source, key):
        if stale_flags.get(source):
            return None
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
        blk.extend([sep, section_title("ChatGPT")])
        exp_codex = expired_maps["codex"]
        show_codex_windows = bool(codex) or bool(exp_codex)
        codex_manual_recovery = str(codex_err or "") in CODEX_MANUAL_RECOVERY_STATUSES
        if codex_err or not show_codex_windows:
            line = codex_status
            if codex:
                stamp = datetime.fromtimestamp(codex["ts"])
                line += " · 快照于 " + stamp.strftime("%H:%M" if stamp.date() == datetime.fromtimestamp(time.time()).date() else "%m/%d %H:%M")
            blk.append(note(line))
            if codex_manual_recovery:
                blk.append(item("去设置…", action="open-settings", source="codex"))
        last_expired_idx = None
        for key, label in (("primary", "5小时额度"), ("secondary", "周额度")):
            if codex and key + "Pct" in codex:
                append_window(blk, "codex", key, label, codex[key + "Pct"], codex.get(key + "ResetsAt") or 0, suppress_trend=codex_stale)
                if key in exp_codex:
                    last_expired_idx = len(blk) - 1
            elif show_codex_windows:
                blk.append(note("\t" + label + "  --"))
                if key in exp_codex:
                    last_expired_idx = len(blk) - 1
        insert_reset_hint(blk, "codex", last_expired_idx)

    if places["claude"][1]:
        blk = blocks["claude"]
        if claude_mode(cfg) == CLAUDE_MODE_STATUSLINE:
            claude_state_name = claude_state.get("state") if isinstance(claude_state, dict) else None
            if claude_state_name == "disabled":
                blk.append(sep)
                blk.append({"kind": "item", "style": "title", "segments": [
                    {"text": "Claude", "tone": "title", "emphasis": "semibold"},
                    {"text": " · 未启用 statusLine", "tone": "secondary"},
                ]})
                blk.append(item("去设置…", action="open-settings", source="claude"))
            elif claude_state_name == "waiting_first_sync":
                blk.extend([sep, section_title("Claude")])
                blk.append(note("\t5小时额度  --"))
                blk.append(note("\t周额度  --"))
                blk.append(note("\t" + CLAUDE_WAITING_FIRST_SYNC_HINT))
            elif claude_state_name == "expired":
                blk.extend([sep, section_title("Claude")])
                claude_expired = [w for w in (claude_state.get("expiredWindows") or []) if w in ("session", "week")]
                ordered = [(k, lbl) for k, lbl in (("session", "5小时额度"), ("week", "周额度"))
                           if k in claude_expired]
                if not ordered:
                    ordered = [("session", "5小时额度"), ("week", "周额度")]
                for _, lbl in ordered:
                    blk.append(note("\t" + lbl + "  --"))
                blk.append(note("\t" + CLAUDE_RESET_WAITING_HINT))
            else:
                blk.extend([sep, section_title("Claude")])
                exp_claude = expired_maps["claude"]
                last_expired_idx = None
                for k, lbl in (("session", "5小时额度"), ("week", "周额度")):
                    w = claude.get(k) if isinstance(claude, dict) and not claude.get("error") else None
                    pct = _window_pct(w)
                    if pct is not None:
                        append_window(blk, "claude", k, lbl, pct, w.get("resetsAt") or 0)
                    else:
                        blk.append(note("\t" + lbl + "  --"))
                    if k in exp_claude:
                        last_expired_idx = len(blk) - 1
                insert_reset_hint(blk, "claude", last_expired_idx)
        # 旧 sessionKey 渠道已下线：仅 statusLine 被动路径

    if places["agy"][1]:
        blk = blocks["agy"]
        exp_agy = expired_maps["agy"]
        if (agy and agy.get("buckets")) or exp_agy:
            blk.extend([sep, section_title("Antigravity")])
            by_id = {b.get("id"): b for b in (agy or {}).get("buckets") or [] if isinstance(b, dict) and b.get("id")}
            active_ids = set(by_id) | set(exp_agy)
            paired_active = {
                bid
                for pair in (("gemini-5h", "gemini-weekly"), ("3p-5h", "3p-weekly"))
                if any(k in active_ids for k in pair)
                for bid in pair
            }
            rendered = set()
            last_expired_idx = None
            for bid, label in AGY_LABELS:
                b = by_id.get(bid)
                if b is not None:
                    append_window(blk, "agy", _agy_bucket_series_key(b), b["label"], b["usedPct"], b.get("resetsAt") or 0)
                    rendered.add(bid)
                    if bid in exp_agy:
                        last_expired_idx = len(blk) - 1
                elif bid in active_ids or bid in paired_active:
                    blk.append(note("\t" + label + "  --"))
                    rendered.add(bid)
                    if bid in exp_agy:
                        last_expired_idx = len(blk) - 1
            for b in (agy or {}).get("buckets") or []:
                if isinstance(b, dict) and b.get("id") not in rendered:
                    append_window(blk, "agy", _agy_bucket_series_key(b), b["label"], b["usedPct"], b.get("resetsAt") or 0)
            insert_reset_hint(blk, "agy", last_expired_idx)
        elif agy_err:
            blk.extend([sep] + empty_rows("Antigravity 不可用", agy_err, AGY_SETUP_HINT, source="agy"))

    if places["cursor"][1]:
        blk = blocks["cursor"]
        exp_cursor = expired_maps["cursor"]
        if cursor or exp_cursor:
            blk.append(sep)
            has_main = _finite_number((cursor or {}).get("modelsPct")) is not None and _finite_number((cursor or {}).get("otherPct")) is not None
            last_expired_idx = None
            if has_main:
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
                    end_s = _timestamp_seconds(cursor.get("cycleEnd")) or 0
                    start_s = _timestamp_seconds(cursor.get("cycleStart")) or 0
                    blk.append(note("\t计费周期  %s → %s" % (fmt_clock(start_s), fmt_clock(end_s))))
                    blk.append(note("\t重置倒计时  %s" % countdown(end_s * 1000)))
            elif "main" in exp_cursor:
                blk.append(section_title(read_cursor_plan_label()))
                blk.append(note("\tCursor Models  --"))
                blk.append(note("\tOthers Models  --"))
                last_expired_idx = len(blk) - 1
            grok = cursor.get("grok") if isinstance(cursor, dict) else None
            if isinstance(grok, dict) and grok.get("pct") is not None and _window_live(grok, now):
                append_window(blk, "cursor", "grok", "Grok Bot", float(grok["pct"]), _timestamp_seconds(grok.get("resetsAt")) or 0)
                if "grok" in exp_cursor:
                    last_expired_idx = len(blk) - 1
            elif "grok" in exp_cursor:
                blk.append(note("\tGrok Bot  --"))
                last_expired_idx = len(blk) - 1
            token_src = cursor if isinstance(cursor, dict) else raw_inputs.get("cursor")
            exp = token_src.get("tokenExp") if isinstance(token_src, dict) else None
            if exp:
                left, txt = exp - time.time(), fmt_clock(exp)
                if left <= 0:
                    segs = [{"text": "\tToken 已过期  %s" % txt, "tone": "danger"}, {"text": " · 更换 token"}]
                elif left < 7 * 86400:
                    segs = [{"text": "\tToken %d 天后过期  %s" % (left // 86400, txt), "tone": "warn"}, {"text": " · 更换 token"}]
                else:
                    segs = []
                if segs:
                    blk.append({"kind": "item", "action": "configure-cursor-token", "style": "note", "size": 12, "tabs": [LABEL_TAB], "segments": segs})
            insert_reset_hint(blk, "cursor", last_expired_idx)
        elif cursor_err:
            blk.extend([sep] + empty_rows("Cursor 不可用", cursor_err, "配置 Cursor token", action="configure-cursor-token"))

    if places["deepseek"][1]:
        blk = blocks["deepseek"]
        blk.append(sep)
        ds_err = deepseek_err or (deepseek or {}).get("error") or (None if deepseek else "读取失败")
        if ds_err:
            blk.extend(empty_rows("DeepSeek 不可用", ds_err, "配置 DeepSeek 密钥", action="configure-deepseek-key", service=cfg["deepseek"]["keychainService"]))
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
        exp_cc = expired_maps["commandcode"]
        monthly = commandcode.get("monthly") if isinstance(commandcode, dict) else None
        m_row = None
        if isinstance(monthly, dict) and monthly.get("kind") == "percent" and _finite_number(monthly.get("pct")) is not None:
            mp = min(max(_finite_number(monthly["pct"]), 0.0), 100.0)
            m_row = metric_row("月度额度", mp, forced_tone=("danger" if (monthly.get("exceeded") is True or mp >= 100.0) else level(mp, warn, danger)))
        elif isinstance(monthly, dict) and monthly.get("kind") == "balance" and _finite_number(monthly.get("remaining")) is not None:
            m_row = {"kind": "item", "style": "metric", "tabs": [LABEL_TAB], "tabsRight": [PERCENT_RIGHT], "segments": [
                {"text": "\t月度余额", "tone": "label"}, {"text": "\t%s" % format_credits(monthly["remaining"]), "tone": "label", "tabular": True},
            ]}
        if not cc_windows and m_row is None and not exp_cc:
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
                blk.extend([sep] + empty_rows("Command Code 不可用", "没有可展示的额度", source="commandcode"))
        else:
            blk.extend([sep, section_title("Command Code")])
            last_expired_idx = None
            if cc_windows or any(k in exp_cc for k, _ in COMMANDCODE_WINDOWS):
                cc_by_key = {k: w for k, _, w in cc_windows}
                for k, lbl in COMMANDCODE_WINDOWS:
                    w = cc_by_key.get(k)
                    if w is not None:
                        append_window(blk, "commandcode", k, lbl, w["pct"], _finite_number(w.get("resetsAt")) or 0, forced_tone=("danger" if w["exceeded"] else level(w["pct"], warn, danger)), suppress_trend=commandcode_trend_suppressed(w))
                        if k in exp_cc:
                            last_expired_idx = len(blk) - 1
                    else:
                        blk.append(note("\t" + lbl + "  --"))
                        if k in exp_cc:
                            last_expired_idx = len(blk) - 1
            if m_row is not None:
                blk.append(m_row)
                m_reset = _finite_number(monthly.get("resetsAt")) if (isinstance(monthly, dict) and monthly.get("kind") == "percent") else None
                if m_reset and m_reset > now:
                    blk.append(reset_row(m_reset, label="月结时间"))
            elif "monthly" in exp_cc:
                blk.append(note("\t月度额度  --"))
                last_expired_idx = len(blk) - 1
            insert_reset_hint(blk, "commandcode", last_expired_idx)

    menu = [row for k in order for row in blocks[k]] + [sep]
    sources_map = {
        "cursor": (cursor, cursor_stale and cursor is not None), "deepseek": (deepseek, deepseek_stale and deepseek is not None),
        "codex": (codex, codex_stale and codex is not None),
        "claude": (claude, claude_stale and claude is not None), "agy": (agy, agy_stale and agy is not None),
        "commandcode": (commandcode, commandcode_stale and commandcode is not None),
    }
    stale = any((places[k][0] or places[k][1]) and st for k, (_, st) in sources_map.items())
    if any(st and any(places[k]) for k, (_, st) in sources_map.items() if k != "codex"):
        menu.append(item("数据为缓存值（刷新失败）", tone="warn", style="note", size=12))
    shown = {k: (d if (places[k][0] or places[k][1]) else None) for k, (d, _) in sources_map.items()}
    active_keys = tuple(k for k in SOURCE_ORDER_DEFAULT if k != "claude")
    has_active_sources = any(places[k][0] or places[k][1] for k in active_keys)
    claude_enabled = places["claude"][0] or places["claude"][1]
    active_updated_at = latest_ts(*(shown.get(k) for k in active_keys)) if has_active_sources else None
    claude_updated_at = None
    if claude_enabled:
        for candidate in (raw_inputs.get("claude"), shown.get("claude")):
            if isinstance(candidate, dict) and not candidate.get("error"):
                ts_val = _finite_number(candidate.get("ts"))
                if ts_val is not None and ts_val > 0:
                    claude_updated_at = ts_val
                    break
    primary_ts = active_updated_at if has_active_sources else claude_updated_at
    footer_segments = _footer_segments(primary_ts, now, has_active_sources, _preset_now, claude_enabled)
    menu.append({
        "kind": "item", "refresh": True, "footerRole": "refresh",
        "segments": footer_segments,
    })
    notify_windows = build_notify_windows(cfg, shown, stale_flags, now)
    manual_cooldown_until = _manual_cooldown_until(now, _guard_map, state=state)

    if credentials is None:
        credential_state = state if isinstance(state, dict) else ({"guardrails": _guard_map} if _guard_map else None)
        credentials = build_credential_states(
            cfg, cursor=cursor, cursor_err=cursor_err, deepseek=deepseek, deepseek_err=deepseek_err,
            claude=claude, claude_err=claude_err, commandcode=commandcode, commandcode_err=commandcode_err,
            cred_ids=cred_ids, state=credential_state,
        )

    notify_on, alert_list, notify_reset_recovery = True, [], True
    try:
        import notify
        notify_on = notify.notifications_enabled(cfg)
        notify_reset_recovery = notify.notification_settings(cfg)["resetRecovery"]
        alert_cursor = None if cursor_stale or cursor_err else shown["cursor"]
        alert_deepseek = None if deepseek_stale or deepseek_err else shown["deepseek"]
        alert_claude = None if claude_stale or claude_err else shown["claude"]
        alert_agy = None if agy_stale or agy_err else shown["agy"]
        alert_commandcode = None if commandcode_stale or commandcode_err else shown["commandcode"]
        alert_codex = None if codex_stale or codex_err else shown["codex"]
        alert_list = notify.collect_alerts(
            cfg, alert_cursor, alert_deepseek, alert_codex, level, alert_claude, alert_agy, alert_commandcode,
            trends=trends,
            guardrails=_guard_map,
            credentials=credentials,
            agy_last_success_at=agy_last_success_at,
        )
    except Exception:
        alert_list = []

    return {
        "codexStatus": codex_status, "updatedAtEpoch": time.time(), "stale": stale, "columns": columns, "menu": menu,
        "sourceOrder": order, "notificationsEnabled": notify_on, "alerts": alert_list, "credentials": credentials,
        "notifyWindows": notify_windows, "notifyResetRecovery": notify_reset_recovery,
        "manualCooldownUntil": manual_cooldown_until,
        "activeUpdatedAt": active_updated_at, "claudeUpdatedAt": claude_updated_at,
        "refreshPreset": _preset_now, "hasActiveSources": has_active_sources,
        "footer": {"footerRole": "refresh"},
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
    """常驻 worker 内存缓存：复用配置和线程安全的 Keychain 指纹缓存。"""

    def __init__(self):
        self.codex_ts = None
        self.agy_ts = None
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
        "deepseek": cfg["deepseek"]["keychainService"],
        "commandcode": commandcode_service_name(cfg),
    }[key]


def _read_provider_secret_uncached(key, svc):
    readers = {
        "cursor": read_cursor_token,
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


def _run_allowed(permit, ctx):
    if permit is None:
        return lambda: False
    return lambda: bool(permit and os.path.isfile(permit))


def _read_credentials(cfg, enabled, ctx=None, force=False):
    net_keys = ("cursor", "deepseek", "commandcode")
    secrets, cred_snapshot = {}, {k: None for k in ("cursor", "deepseek", "commandcode")}
    active_net = [k for k in net_keys if enabled.get(k)]
    if not active_net:
        return secrets, cred_snapshot
    kc_fp, kc_snap = ctx.prepare_keychain_snapshot(force=force) if ctx is not None else (None, {})
    to_read = []
    for k in active_net:
        svc = _provider_service(k, cfg)
        ck = (k, svc)
        if not force and kc_fp is not None and ck in kc_snap:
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
    return secrets, cred_snapshot


def run_refresh(manual=False, ctx=None, recover_codex=False, permit=None):
    # Serialize the state transaction across worker and single-shot fallback.
    os.makedirs(CACHE_DIR, exist_ok=True)
    with open(os.path.join(CACHE_DIR, "refresh.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _refresh(manual, ctx, recover_codex, _run_allowed(permit, ctx))


def _refresh(manual, ctx, recover_codex, allowed):
    global _runtime_allowed
    cfg = ctx.get_config() if ctx is not None else load_config()
    state = load_state()
    now = time.time()
    if _finite_number(state.get("agyLastSuccessAt")) is None:
        agy_success = _agy_last_success_ts(state)
        if agy_success is not None:
            state["agyLastSuccessAt"] = agy_success
    manual_net, skip_net = network_manual_skip(manual, state, now)
    if refresh_preset(cfg) == "manual" and not manual:
        skip_net = True
    if not isinstance(state.get("lastErrors"), dict):
        state["lastErrors"] = {}
    last_errors = state["lastErrors"]
    if not isinstance(state.get("codex"), dict) or state["codex"].get("source") != "app-server-v1":
        state.pop("codex", None)
        if not (state.get("guardrails") or {}).get("codex"):
            last_errors.pop("codex", None)

    def cached(key):
        v = state.get(key)
        if not isinstance(v, dict):
            return None
        if key == "agy":
            # agy 身份无法核对：只有同一 worker 亲自成功采样才可展示、兜底或认领；
            # verifiedAt 与磁盘缓存命中都不构成可信交接。
            if ctx is None:
                return None
            ts = _finite_number(v.get("ts"))
            ctx_ts = _finite_number(getattr(ctx, "agy_ts", None))
            if ts is None or ctx_ts != ts:
                return None
        return v

    enabled = {k: any(source_places(cfg, k, default=(k not in ("agy", "commandcode")))) for k in SOURCE_ORDER_DEFAULT}
    claude_is_sl = claude_mode(cfg) == CLAUDE_MODE_STATUSLINE
    net_keys = ("cursor", "deepseek", "commandcode") if claude_is_sl else ("claude", "cursor", "deepseek", "commandcode")
    guarded_keys = net_keys + ("agy",)
    if recover_codex:
        enabled["codex"] = True

    # 1. 进入线程池前统一检查 Keychain 指纹，仅将未命中缓存的启用源提交线程池并发读取
    secrets, cred_snapshot = _read_credentials(cfg, enabled, ctx, force=manual_net)

    def is_fresh(key):
        if key == "agy":
            # 查询到期只看最近成功调度时间（普通采样与独立验证都保留），不等于允许展示旧值。
            ts = _agy_last_success_ts(state)
            limit = source_fetch_seconds(cfg, "agy")
            return ts is not None and 0 <= (now - ts) < limit
        c = cached(key)
        if not c or c.get("error"):
            return False
        if key not in ("agy", "codex"):
            cid = cred_snapshot.get(key)
            if not cid or c.get("credId") != cid:
                return False
            if key == "cursor" and "grok" not in c:
                return False
        ts = _finite_number(c.get("ts") or 0)
        limit = source_fetch_seconds(cfg, key)
        return ts is not None and 0 <= (now - ts) < limit

    fresh_map = {k: (is_fresh(k) if enabled[k] else False) for k in SOURCE_ORDER_DEFAULT}

    # 2. 并发执行所有到期数据源采集（各源只读写各自状态槽）
    fetchers = {
        "cursor": lambda: fetch_cursor(token=secrets.get("cursor")),
        "deepseek": lambda: fetch_deepseek(cfg["deepseek"]["keychainService"], key=secrets.get("deepseek")),
        "commandcode": lambda: fetch_commandcode(commandcode_service_name(cfg), key=secrets.get("commandcode")),
        "agy": fetch_agy,
    }
    results = {}
    cache_hits = {k: False for k in SOURCE_ORDER_DEFAULT}
    fetched_ok = {k: False for k in SOURCE_ORDER_DEFAULT}
    fetched_raw = {}
    claude_status_info = {}
    sub_states = {k: {"guardrails": {k: dict((state.get("guardrails") or {}).get(k) or {})}} for k in guarded_keys}

    def run_one(k):
        if k == "claude" and claude_is_sl:
            info = load_claude_statusline_state(now=now)
            claude_status_info.clear()
            claude_status_info.update(info)
            snap = info.get("snapshot") if info.get("state") == "active" else None
            fetched_ok["claude"] = bool(snap)
            return snap, None, False, False
        if k in net_keys or k == "agy":
            ttl_k = source_fetch_seconds(cfg, k)
            raw_k = cached(k)
            cache_hits[k] = bool(enabled[k] and not skip_net and not manual_net and fresh_map[k] and raw_k is not None)

            def wrapped_fetch():
                data = fetchers[k]()
                fetched_ok[k] = True
                if k == "agy":
                    fetched_raw["data"] = data
                return data

            if k == "agy" and not enabled[k]:
                return None, None, False, False
            schedule_raw = raw_k
            if k in net_keys and isinstance(schedule_raw, dict):
                cid = cred_snapshot.get(k)
                if schedule_raw.get("credId") != cid:
                    schedule_raw = None
            guard_box = sub_states[k].setdefault("guardrails", {})
            guard_k = guard_box.get(k) if isinstance(guard_box.get(k), dict) else {}
            schedule = evaluate_reset_schedule(
                k, schedule_raw, now, ttl_k, guard_k, refresh_preset(cfg),
                300 if k == "codex" else 60,
                schedule_raw.get("ts") if isinstance(schedule_raw, dict) else None)
            if schedule.get("clear_refreshed") and isinstance(guard_box.get(k), dict):
                guard_box[k].pop("resetRefreshedAt", None)
            allow_reset = (not manual_net) and (not skip_net)
            eff_fresh = fresh_map[k] or (bool(schedule.get("align_defer")) and allow_reset)
            reset_due_arg = schedule.get("target") if (schedule.get("reset_due") and allow_reset) else False
            result = resolve_guarded(
                k, enabled[k], wrapped_fetch, raw_k, eff_fresh, sub_states[k],
                current_cid=cred_snapshot[k] if k in net_keys and enabled[k] else None,
                manual=manual_net, skip_fetch=skip_net, last_error=last_errors.get(k), now=now, ttl=ttl_k,
                reset_due=reset_due_arg,
            )
            if k == "agy" and ctx is not None:
                data_k, err_k, stale_k, drop_k = result
                raw = fetched_raw.get("data")
                if (isinstance(raw, dict) and data_k is raw and err_k is None and not stale_k
                        and not drop_k and not raw.get("error")):
                    # 仅本 worker 亲自成功采集的结果可认领；缓存命中与失败兜底都不认领。
                    ctx.agy_ts = raw.get("ts")
            return result
        if k == "codex":
            data, err, stale, sampled = resolve_codex(
                cfg, state, now, manual_net, recover_codex,
                 lambda: ((not skip_net) or recover_codex) and allowed(), ctx)
            cache_hits[k] = not sampled
            fetched_ok[k] = bool(sampled and err is None and not stale)
            return data, err, stale, False
        return None, None, False, False

    active_all = [k for k in SOURCE_ORDER_DEFAULT if enabled[k]]
    previous_allowed = _runtime_allowed
    _runtime_allowed = allowed
    try:
        if active_all:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=len(active_all)) as pool:
                futs = {k: pool.submit(run_one, k) for k in active_all}
                for k, fut in futs.items():
                    results[k] = fut.result()
    finally:
        _runtime_allowed = previous_allowed
    for k in SOURCE_ORDER_DEFAULT:
        results.setdefault(k, (None, None, False, False))

    # 合并 guardrails 子状态回主 state
    merged_guardrails = dict(state.get("guardrails") or {})
    for k in guarded_keys:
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

    # 只有真正发起过手动/重验请求才消耗全局 10 秒冷却；被 401/403、429 等更严保护拦截的不消耗。
    attempted_any = False
    for k in guarded_keys:
        g = (sub_states[k].get("guardrails") or {}).get(k) or {}
        if _finite_number(g.get("manualTs")) == now:
            attempted_any = True
            break
    if not attempted_any:
        cg = (state.get("guardrails") or {}).get("codex") or {}
        if _finite_number(cg.get("manualTs")) == now:
            attempted_any = True
    if (manual_net or recover_codex) and attempted_any:
        state["manualTs"] = now

    data_map = {k: results[k][0] for k in SOURCE_ORDER_DEFAULT}

    for k in SOURCE_ORDER_DEFAULT:
        d, drop = data_map[k], results[k][3]
        if k == "codex" or (k == "claude" and claude_is_sl):
            continue
        if drop:
            state.pop(k, None)
        elif k == "agy":
            if (d is not None and not d.get("error")
                    and results["agy"][1] is None and not results["agy"][2]):
                state["agy"] = d
                _record_agy_success(state, d)
            elif d is None and results[k][1]:
                state.pop("agy", None)
        elif k in ("cursor", "commandcode") and d is not None and not d.get("error"):
            # 失败降级不得覆盖原快照（避免丢失过期窗口的原始 resetsAt）；仅成功或部分失败带来新 ts 时写回。
            old_snapshot = state.get(k) if isinstance(state.get(k), dict) else None
            old_ts = _finite_number(old_snapshot.get("ts")) if old_snapshot is not None else None
            new_ts = _finite_number(d.get("ts"))
            success = results[k][1] is None and not results[k][2]
            partial_new_ts = (
                results[k][1] is not None and results[k][2]
                and new_ts is not None and (old_ts is None or new_ts > old_ts)
            )
            if success or partial_new_ts:
                state[k] = d
        elif d is not None and not d.get("error"):
            state[k] = d
        elif d is None and results[k][1] and k in ("cursor", "commandcode", "claude", "agy"):
            state.pop(k, None)

    err_entries = [
        (k, data_map[k], results[k][1], results[k][2],
         fresh_map[k] and not manual_net and not fetched_ok[k], cred_snapshot[k])
        for k in net_keys
    ] + [("agy", data_map["agy"], results["agy"][1], results["agy"][2],
          fresh_map["agy"] and not manual_net and not fetched_ok["agy"])]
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
        if enabled[k] and fetched_ok[k] and not skip_net
        and isinstance(data_map[k], dict) and not data_map[k].get("error")
        and not results[k][1] and not results[k][2]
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
    reset_raw = {}
    raw_codex_state = state.get("codex") if isinstance(state.get("codex"), dict) else None
    if (raw_codex_state and ctx is not None
            and raw_codex_state.get("source") == "app-server-v1"
            and getattr(ctx, "codex_ts", None) == raw_codex_state.get("ts")):
        reset_raw["codex"] = raw_codex_state
    for k in ("cursor", "commandcode"):
        raw_state = state.get(k) if isinstance(state.get(k), dict) else None
        if raw_state is not None and cred_snapshot.get(k) and raw_state.get("credId") == cred_snapshot.get(k):
            reset_raw[k] = raw_state
    raw_agy_state = state.get("agy") if isinstance(state.get("agy"), dict) else None
    if (raw_agy_state is not None and ctx is not None
            and getattr(ctx, "agy_ts", None) == raw_agy_state.get("ts")
            and not (state.get("guardrails") or {}).get("agy", {}).get("paused")):
        reset_raw["agy"] = raw_agy_state
    raw_claude = claude_status_info.get("raw") if isinstance(claude_status_info, dict) else None
    if isinstance(raw_claude, dict):
        reset_raw["claude"] = raw_claude
    return build_payload(
        cfg,
        data_map["cursor"], results["cursor"][1], results["cursor"][2],
        data_map["deepseek"], results["deepseek"][1], results["deepseek"][2],
        data_map["codex"], results["codex"][1], results["codex"][2],
        data_map["claude"], results["claude"][1], results["claude"][2],
        data_map["agy"], results["agy"][1], results["agy"][2],
        commandcode=data_map["commandcode"], commandcode_err=results["commandcode"][1], commandcode_stale=results["commandcode"][2],
        credentials=credentials, trends=trends,
        reset_raw=reset_raw, guardrails=state.get("guardrails") or {},
        claude_state=claude_status_info or None,
        state=state,
    )


def cached_payload(ctx=None, now=None):
    """仅读本地状态与当前身份，返回按当前时间裁剪后的有效缓存快照；不发任何网络请求。"""
    cfg = ctx.get_config() if ctx is not None else load_config()
    state = load_state()
    now_val = time.time() if now is None else float(now)
    enabled = {k: any(source_places(cfg, k, default=(k not in ("agy", "commandcode")))) for k in SOURCE_ORDER_DEFAULT}
    claude_is_sl = claude_mode(cfg) == CLAUDE_MODE_STATUSLINE
    net_keys = ("cursor", "deepseek", "commandcode") if claude_is_sl else ("claude", "cursor", "deepseek", "commandcode")
    secrets, cred_snapshot = _read_credentials(cfg, enabled, ctx, force=False)
    last_errors = state.get("lastErrors") if isinstance(state.get("lastErrors"), dict) else {}

    err_map = {k: None for k in SOURCE_ORDER_DEFAULT}
    stale_map = {k: False for k in SOURCE_ORDER_DEFAULT}
    data_map = {k: None for k in SOURCE_ORDER_DEFAULT}
    reset_raw = {}
    claude_status_info = {}

    def guard_for(key):
        g = state.get("guardrails") if isinstance(state.get("guardrails"), dict) else {}
        return g.get(key) if isinstance(g.get(key), dict) else {}

    # Codex 仍要求本进程内观察过的快照，磁盘旧值不能跨重启认账号。
    if enabled["codex"]:
        raw_codex = state.get("codex") if isinstance(state.get("codex"), dict) else None
        ctx_ts = getattr(ctx, "codex_ts", None) if ctx is not None else None
        ctx_trusted = bool(ctx and isinstance(raw_codex, dict)
                           and raw_codex.get("source") == "app-server-v1"
                           and ctx_ts == raw_codex.get("ts"))
        codex_snapshot = codex_visible(raw_codex, now_val) if ctx_trusted else None
        cg = guard_for("codex")
        if cg.get("paused"):
            codex_snapshot = None
            err_map["codex"] = str(cg.get("paused"))
        else:
            if ctx_trusted:
                reset_raw["codex"] = raw_codex
            codex_err = last_errors.get("codex")
            if codex_err:
                err_map["codex"] = str(codex_err)
                stale_map["codex"] = bool(codex_snapshot)
            backoff = _read_backoff(state, "codex")
            if _backoff_active(backoff, now_val):
                err_map["codex"] = backoff["error"]
                stale_map["codex"] = bool(codex_snapshot)
            failure = _read_failure(state, "codex")
            if _failure_active(failure, now_val):
                err_map["codex"] = failure["error"]
                stale_map["codex"] = bool(codex_snapshot)
        data_map["codex"] = codex_snapshot

    if enabled["claude"] and claude_is_sl:
        claude_status_info = load_claude_statusline_state(now=now_val)
        info_snap = claude_status_info.get("snapshot") if claude_status_info.get("state") == "active" else None
        data_map["claude"] = visible_source_data("claude", info_snap, now_val)
        raw_claude = claude_status_info.get("raw")
        if isinstance(raw_claude, dict):
            reset_raw["claude"] = raw_claude

    for k in net_keys:
        if not enabled[k]:
            continue
        raw = state.get(k) if isinstance(state.get(k), dict) else None
        g = guard_for(k)
        guard_state = {"guardrails": {k: g}}
        circuit = _read_circuit(guard_state, k)
        cid = cred_snapshot.get(k)
        if circuit is not None and (cid is None or circuit["credId"] == cid):
            err_map[k] = circuit["error"]
            continue
        if cid is None or not raw or raw.get("credId") != cid:
            # 身份不可确认时不展示磁盘旧值；若处于明确的失败等待仍显示原因。
            if cid is None and not raw:
                failure = _read_failure(guard_state, k)
                if _failure_active(failure, now_val):
                    err_map[k] = failure["error"]
            continue
        visible = visible_source_data(k, raw, now_val)
        if visible is not None:
            data_map[k] = visible
        if k in ("cursor", "commandcode"):
            reset_raw[k] = raw
        backoff = _read_backoff(guard_state, k)
        failure = _read_failure(guard_state, k)
        le = read_last_error(last_errors.get(k), cid)
        err = None
        if _backoff_active(backoff, now_val):
            err = backoff["error"]
        elif _failure_active(failure, now_val):
            err = failure["error"]
        elif le:
            err = le
        if err:
            err_map[k] = err
            stale_map[k] = bool(visible is not None)

    if enabled["agy"]:
        raw = state.get("agy") if isinstance(state.get("agy"), dict) else None
        g = guard_for("agy")
        guard_state = {"guardrails": {"agy": g}}
        paused = g.get("paused") if isinstance(g.get("paused"), str) and g.get("paused") else None
        ctx_ts = getattr(ctx, "agy_ts", None) if ctx is not None else None
        if paused:
            visible = None
        else:
            ctx_ok = bool(raw and ctx is not None and ctx_ts == raw.get("ts"))
            if ctx_ok:
                reset_raw["agy"] = raw
            visible = visible_source_data("agy", raw, now_val) if ctx_ok else None
        if visible is not None:
            data_map["agy"] = visible
        backoff = _read_backoff(guard_state, "agy")
        failure = _read_failure(guard_state, "agy")
        le = last_errors.get("agy")
        legacy_failed = state.get("agyFailed") if isinstance(state.get("agyFailed"), dict) else None
        if not le and legacy_failed and legacy_failed.get("error"):
            le = legacy_failed["error"]
        err = None
        if paused:
            err = paused
        elif _backoff_active(backoff, now_val):
            err = backoff["error"]
        elif _failure_active(failure, now_val):
            err = failure["error"]
        elif le:
            err = str(le)
        if err:
            err_map["agy"] = err
            stale_map["agy"] = bool(visible is not None)

    credentials = build_credential_states(
        cfg,
        cursor=data_map["cursor"], cursor_err=err_map["cursor"],
        deepseek=data_map["deepseek"], deepseek_err=err_map["deepseek"],
        claude=data_map["claude"], claude_err=err_map["claude"],
        commandcode=data_map["commandcode"], commandcode_err=err_map["commandcode"],
        cred_ids=cred_snapshot, state=state,
    )
    try:
        trends = build_trends(cfg, {k: (data_map[k] if enabled[k] else None) for k in SOURCE_ORDER_DEFAULT}, now_val)
    except Exception:
        trends = {}
    return build_payload(
        cfg,
        data_map["cursor"], err_map["cursor"], stale_map["cursor"],
        data_map["deepseek"], err_map["deepseek"], stale_map["deepseek"],
        data_map["codex"], err_map["codex"], stale_map["codex"],
        data_map["claude"], err_map["claude"], stale_map["claude"],
        data_map["agy"], err_map["agy"], stale_map["agy"],
        commandcode=data_map["commandcode"], commandcode_err=err_map["commandcode"], commandcode_stale=stale_map["commandcode"],
        credentials=credentials, trends=trends,
        reset_raw=reset_raw, guardrails=state.get("guardrails") or {},
        claude_state=claude_status_info or None,
        state=state,
    )


def _handle_stop_signal(signum, frame):
    global _stopping
    _stopping = True
    raise SystemExit(0)


def _install_stop_signals():
    signal.signal(signal.SIGTERM, _handle_stop_signal)
    signal.signal(signal.SIGINT, _handle_stop_signal)


def run_worker():
    """常驻 NDJSON worker：消灭每 60s 的 bash + python3 进程启停与模块重解析开销。"""
    import notify
    _install_stop_signals()
    ctx = WorkerContext()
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
                out = run_refresh(manual=bool(req.get("manual")), ctx=ctx,
                                  recover_codex=req.get("recoverCodex") is True, permit=req.get("codexPermit"))
            elif cmd == "cached":
                out = cached_payload(ctx)
            elif cmd == "plan-notifications":
                out = notify.cli_plan(req)
            elif cmd == "verify" and req.get("kind") in ("cursor", "deepseek", "commandcode", "agy"):
                out = run_verify(req.get("kind"), req.get("secret") or "", ctx=ctx, permit=req.get("permit"))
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
    _install_stop_signals()
    permit = None
    if "--permit" in argv:
        idx = argv.index("--permit")
        if idx + 1 < len(argv):
            permit = argv[idx + 1]
    for flag, kind in (
        ("--verify-cursor-token", "cursor"),
        ("--verify-deepseek-key", "deepseek"),
        ("--verify-commandcode-key", "commandcode"),
        ("--verify-agy", "agy"),
    ):
        if flag in argv:
            sys.stdout.write(json.dumps(run_verify(kind, sys.stdin.read(), permit=permit), ensure_ascii=False) + "\n")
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
    payload = cached_payload() if ("--cache-only" in argv or "--cached" in argv) else run_refresh(manual=("--manual" in argv), permit=permit)
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    main()
