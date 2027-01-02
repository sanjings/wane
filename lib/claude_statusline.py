#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude Code 官方 statusLine 自愿串接：挂载、还原、状态查询与本地快照读写。

仅在用户显式启用时修改 ~/.claude/settings.json；
默认关闭，不读取 ~/.claude/.credentials.json，不访问网络，不落盘敏感字段。
"""

import argparse
import copy
import errno
import fcntl
import json
import math
import os
import re
import shlex
import stat
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone

SNAPSHOT_SOURCE = "statusline-v1"
MAX_STDIN_BYTES = 1024 * 1024  # 1 MiB
RESET_CYCLE_SLACK_SECONDS = 300
DEFAULT_WRAPPER_TIMEOUT = 10.0

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CACHE_DIR = os.path.join(BASE_DIR, "cache")

_ISO_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|z|[+-]\d{2}:?\d{2})?$")

ERROR_SETTINGS_FORMAT = "配置文件格式异常，未做修改"
ERROR_EXTERNAL_MODIFIED = "检测到外部修改了 statusLine 配置，未自动覆盖"
ERROR_WRITE_FAILED = "无法写入配置文件，请检查目录权限"
ERROR_NOT_ENABLED = "尚未启用 statusLine 串接"


def resolve_paths(
    home=None,
    cache_dir=None,
    settings_path=None,
    wrapper_path=None,
    backup_path=None,
    snapshot_path=None,
    lock_path=None,
    settings_lock_path=None,
):
    """解析所有相关路径，支持参数与环境变量覆盖以便隔离测试。"""
    env = os.environ
    home_dir = home or env.get("WANE_STATUSLINE_HOME") or os.path.expanduser("~")
    c_dir = cache_dir or env.get("WANE_STATUSLINE_CACHE_DIR") or DEFAULT_CACHE_DIR
    s_path = settings_path or env.get("WANE_CLAUDE_SETTINGS_PATH") or os.path.join(home_dir, ".claude", "settings.json")
    default_wrapper_dir = env.get("WANE_STATUSLINE_DIR") or os.path.join(
        home_dir, "Library", "Application Support", "Wane", "statusline"
    )
    w_path = wrapper_path or env.get("WANE_STATUSLINE_WRAPPER_PATH") or os.path.join(default_wrapper_dir, "wrapper.py")
    b_path = backup_path or env.get("WANE_STATUSLINE_BACKUP_PATH") or os.path.join(c_dir, "claude-statusline-backup.json")
    snap_path = snapshot_path or env.get("WANE_STATUSLINE_SNAPSHOT_PATH") or os.path.join(c_dir, "claude-statusline.json")
    l_path = lock_path or env.get("WANE_STATUSLINE_LOCK_PATH") or os.path.join(c_dir, "claude-statusline.lock")
    sl_path = settings_lock_path or os.path.join(os.path.dirname(b_path) or c_dir, "claude-statusline-settings.lock")
    return {
        "home": home_dir,
        "cache_dir": c_dir,
        "settings_path": s_path,
        "wrapper_path": w_path,
        "backup_path": b_path,
        "snapshot_path": snap_path,
        "lock_path": l_path,
        "settings_lock_path": sl_path,
    }


def _finite_number(value):
    if isinstance(value, bool) or value is None:
        return None
    if not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def parse_resets_at(value):
    """解析 resets_at：支持 Unix 秒、Unix 毫秒、ISO 8601 字符串；缺值或非法返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            return None
        return num / 1000.0 if num > 1e12 else num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        # 纯数字字符串（秒或毫秒）
        try:
            num = float(text)
            if math.isfinite(num) and num > 0:
                return num / 1000.0 if num > 1e12 else num
            return None
        except ValueError:
            pass
        m = _ISO_RE.match(text)
        if not m:
            return None
        date_part, time_part, frac, tz_part = m.groups()
        iso_str = "%sT%s" % (date_part, time_part)
        if frac:
            iso_str += "." + frac[:6].ljust(6, "0")
        if tz_part in (None, "Z", "z"):
            iso_str += "+00:00"
        else:
            if len(tz_part) == 5:
                tz_part = tz_part[:3] + ":" + tz_part[3:]
            iso_str += tz_part
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if math.isfinite(ts) and ts > 0 else None
        except ValueError:
            return None
    return None


def parse_statusline_window(raw_window, now=None):
    """白名单解析单个 rate_limits 窗口（仅 used_percentage 与 resets_at）。"""
    if not isinstance(raw_window, dict):
        return None
    pct = _finite_number(raw_window.get("used_percentage"))
    if pct is None or pct < 0:
        return None
    resets_at = parse_resets_at(raw_window.get("resets_at"))
    now_val = time.time() if now is None else float(now)
    if resets_at is not None and resets_at <= now_val:
        return None
    return {"pct": pct, "resetsAt": resets_at}


def _prune_window(window, now_val):
    if not isinstance(window, dict):
        return None
    pct = _finite_number(window.get("pct"))
    if pct is None or pct < 0:
        return None
    resets_at = parse_resets_at(window.get("resetsAt"))
    if resets_at is not None and resets_at <= now_val:
        return None
    return {"pct": pct, "resetsAt": resets_at}


def merge_window(old_win, new_win, now_val):
    """按单窗独立合并规则合并旧/新窗口：
    - 过期窗口先裁剪；
    - 新窗口缺失时保留旧未过期窗口；
    - 双方都有 resetsAt：新超过旧 >300s 视为新周期允许下降；旧超过新 >300s 视为旧周期乱序回放予以忽略；同周期仅 new_pct >= old_pct 时更新；
    - 旧无 resetsAt 且新有 resetsAt 时采纳新窗口；
    - 旧有 resetsAt 且新无 resetsAt 时保留旧窗口（不丢弃已有 resetsAt）。
    """
    old_live = _prune_window(old_win, now_val)
    new_live = _prune_window(new_win, now_val)
    if new_live is None:
        return old_live
    if old_live is None:
        return new_live
    old_r = old_live.get("resetsAt")
    new_r = new_live.get("resetsAt")
    if old_r is not None and new_r is not None:
        if (new_r - old_r) > RESET_CYCLE_SLACK_SECONDS:
            return new_live
        if (old_r - new_r) > RESET_CYCLE_SLACK_SECONDS:
            return old_live
        return new_live if new_live["pct"] >= old_live["pct"] else old_live
    if old_r is None and new_r is not None:
        return new_live
    if old_r is not None and new_r is None:
        return old_live
    return new_live if new_live["pct"] >= old_live["pct"] else old_live


def _atomic_write_text(path, text, mode=0o600):
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=parent, prefix=".wane-tmp-", suffix=".tmp")
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_path, path)
    except Exception:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _reject_json_constant(token):
    raise ValueError("non-standard JSON constant: %s" % token)


def _atomic_write_json(path, obj, mode=0o600):
    text = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    _atomic_write_text(path, text, mode=mode)


def _read_json_dict_strict(path):
    """严格按标准 JSON 读取对象文件（拒绝 NaN/Infinity）。返回 (exists, mode, data, error_msg)。"""
    if not os.path.exists(path):
        return False, None, None, None
    try:
        st = os.stat(path)
        mode = stat.S_IMODE(st.st_mode)
        with open(path, "r", encoding="utf-8") as handle:
            raw = handle.read()
    except OSError:
        return True, None, None, ERROR_SETTINGS_FORMAT
    try:
        data = json.loads(raw, parse_constant=_reject_json_constant)
    except (ValueError, TypeError):
        return True, mode, None, ERROR_SETTINGS_FORMAT
    if not isinstance(data, dict):
        return True, mode, None, ERROR_SETTINGS_FORMAT
    return True, mode, data, None


def _command_points_to_wrapper(command, wrapper_path):
    if not isinstance(command, str) or not command.strip():
        return False
    target_real = os.path.realpath(wrapper_path)
    if wrapper_path in command or target_real in command:
        return True
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    for tok in tokens:
        if tok == wrapper_path or os.path.realpath(tok) == target_real:
            return True
    return False


def _build_written_command(python_bin, wrapper_path):
    py = python_bin or sys.executable or "/usr/bin/python3"
    return "%s %s" % (shlex.quote(py), shlex.quote(wrapper_path))


def _render_wrapper_source(snapshot_path, lock_path, enabled_epoch, original_command):
    """生成独立单文件 Python wrapper（仅使用 stdlib，无 Wane 仓库导入依赖）。"""
    return """#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# Wane Claude Code statusLine wrapper (auto-generated; stdlib only).

import fcntl
import json
import math
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone

SNAPSHOT_SOURCE = %(source)s
SNAPSHOT_PATH = %(snapshot_path)s
LOCK_PATH = %(lock_path)s
ENABLED_EPOCH = %(enabled_epoch)s
ORIGINAL_COMMAND = %(original_command)s
MAX_STDIN_BYTES = 1048576
RESET_CYCLE_SLACK = 300.0
DEFAULT_TIMEOUT = 10.0

_ISO_RE = re.compile(r"^(\\d{4}-\\d{2}-\\d{2})[T ](\\d{2}:\\d{2}:\\d{2})(?:\\.(\\d+))?(Z|z|[+-]\\d{2}:?\\d{2})?$")


def _finite_number(value):
    if isinstance(value, bool) or value is None or not isinstance(value, (int, float)):
        return None
    val = float(value)
    return val if math.isfinite(val) else None


def _parse_resets_at(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num) or num <= 0:
            return None
        return num / 1000.0 if num > 1e12 else num
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            num = float(text)
            if math.isfinite(num) and num > 0:
                return num / 1000.0 if num > 1e12 else num
            return None
        except ValueError:
            pass
        m = _ISO_RE.match(text)
        if not m:
            return None
        date_part, time_part, frac, tz_part = m.groups()
        iso_str = date_part + "T" + time_part
        if frac:
            iso_str += "." + frac[:6].ljust(6, "0")
        if tz_part in (None, "Z", "z"):
            iso_str += "+00:00"
        else:
            if len(tz_part) == 5:
                tz_part = tz_part[:3] + ":" + tz_part[3:]
            iso_str += tz_part
        try:
            dt = datetime.fromisoformat(iso_str)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if math.isfinite(ts) and ts > 0 else None
        except ValueError:
            return None
    return None


def _parse_window(raw_win, now_val):
    if not isinstance(raw_win, dict):
        return None
    pct = _finite_number(raw_win.get("used_percentage"))
    if pct is None or pct < 0:
        return None
    resets_at = _parse_resets_at(raw_win.get("resets_at"))
    if resets_at is not None and resets_at <= now_val:
        return None
    return {"pct": pct, "resetsAt": resets_at}


def _prune_window(win, now_val):
    if not isinstance(win, dict):
        return None
    pct = _finite_number(win.get("pct"))
    if pct is None or pct < 0:
        return None
    resets_at = _parse_resets_at(win.get("resetsAt"))
    if resets_at is not None and resets_at <= now_val:
        return None
    return {"pct": pct, "resetsAt": resets_at}


def _merge_window(old_win, new_win, now_val):
    old_live = _prune_window(old_win, now_val)
    new_live = _prune_window(new_win, now_val)
    if new_live is None:
        return old_live
    if old_live is None:
        return new_live
    old_r = old_live.get("resetsAt")
    new_r = new_live.get("resetsAt")
    if old_r is not None and new_r is not None:
        if (new_r - old_r) > RESET_CYCLE_SLACK:
            return new_live
        if (old_r - new_r) > RESET_CYCLE_SLACK:
            return old_live
        return new_live if new_live["pct"] >= old_live["pct"] else old_live
    if old_r is None and new_r is not None:
        return new_live
    if old_r is not None and new_r is None:
        return old_live
    return new_live if new_live["pct"] >= old_live["pct"] else old_live


def _reject_json_constant(token):
    raise ValueError("non-standard JSON constant: " + str(token))


def _update_snapshot(raw_bytes):
    if not raw_bytes or len(raw_bytes) > MAX_STDIN_BYTES:
        return
    try:
        payload = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_json_constant)
    except Exception:
        return
    if not isinstance(payload, dict):
        return
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return
    now_val = time.time()
    new_session = _parse_window(rl.get("five_hour"), now_val)
    new_week = _parse_window(rl.get("seven_day"), now_val)
    if new_session is None and new_week is None:
        return

    snap_dir = os.path.dirname(os.path.abspath(SNAPSHOT_PATH))
    lock_dir = os.path.dirname(os.path.abspath(LOCK_PATH))
    os.makedirs(snap_dir, exist_ok=True)
    os.makedirs(lock_dir, exist_ok=True)

    lock_fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return
        existing = {}
        try:
            if os.path.isfile(SNAPSHOT_PATH):
                with open(SNAPSHOT_PATH, "r", encoding="utf-8") as fh:
                    loaded = json.load(fh)
                if (isinstance(loaded, dict)
                        and loaded.get("source") == SNAPSHOT_SOURCE
                        and loaded.get("enabledEpoch") == ENABLED_EPOCH):
                    existing = loaded
        except Exception:
            existing = {}

        merged_session = _merge_window(existing.get("session"), new_session, now_val)
        merged_week = _merge_window(existing.get("week"), new_week, now_val)
        if merged_session is None and merged_week is None:
            return

        snapshot = {
            "source": SNAPSHOT_SOURCE,
            "enabledEpoch": ENABLED_EPOCH,
            "ts": now_val,
            "session": merged_session,
            "week": merged_week,
        }
        tmp_fd, tmp_path = tempfile.mkstemp(dir=snap_dir, prefix=".claude-statusline-", suffix=".tmp")
        try:
            os.fchmod(tmp_fd, 0o600)
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
                json.dump(snapshot, fh, ensure_ascii=False, allow_nan=False)
                fh.write("\\n")
            os.replace(tmp_path, SNAPSHOT_PATH)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(lock_fd)
        except OSError:
            pass


def _is_self_command(command):
    if not command:
        return False
    self_real = os.path.realpath(__file__)
    try:
        tokens = shlex.split(command)
    except ValueError:
        return self_real in command
    for tok in tokens:
        if os.path.realpath(tok) == self_real:
            return True
    return False


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
    except Exception:
        raw = b""
    oversized = len(raw) > MAX_STDIN_BYTES
    if not oversized:
        try:
            _update_snapshot(raw)
        except Exception:
            pass

    if not ORIGINAL_COMMAND:
        return 0
    if os.environ.get("WANE_STATUSLINE_ACTIVE") == "1":
        return 0
    if _is_self_command(ORIGINAL_COMMAND):
        return 0

    child_env = os.environ.copy()
    child_env["WANE_STATUSLINE_ACTIVE"] = "1"
    try:
        timeout_val = float(os.environ.get("WANE_STATUSLINE_TIMEOUT", str(DEFAULT_TIMEOUT)))
        if not math.isfinite(timeout_val) or timeout_val <= 0:
            timeout_val = DEFAULT_TIMEOUT
    except ValueError:
        timeout_val = DEFAULT_TIMEOUT

    if not oversized:
        try:
            proc = subprocess.run(
                ORIGINAL_COMMAND,
                shell=True,
                input=raw,
                env=child_env,
                cwd=os.getcwd(),
                timeout=timeout_val,
            )
            return proc.returncode
        except subprocess.TimeoutExpired:
            return 124
        except Exception:
            return 1

    try:
        proc = subprocess.Popen(
            ORIGINAL_COMMAND,
            shell=True,
            stdin=subprocess.PIPE,
            env=child_env,
            cwd=os.getcwd(),
        )
    except Exception:
        return 1

    def _pump_stdin():
        try:
            if raw:
                proc.stdin.write(raw)
            while True:
                chunk = sys.stdin.buffer.read(65536)
                if not chunk:
                    break
                proc.stdin.write(chunk)
        except Exception:
            pass
        finally:
            try:
                proc.stdin.close()
            except Exception:
                pass

    pump = threading.Thread(target=_pump_stdin, daemon=True)
    pump.start()
    try:
        rc = proc.wait(timeout=timeout_val)
        pump.join(timeout=1.0)
        return rc
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except Exception:
            pass
        return 124
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
""" % {
        "source": repr(SNAPSHOT_SOURCE),
        "snapshot_path": repr(snapshot_path),
        "lock_path": repr(lock_path),
        "enabled_epoch": repr(enabled_epoch),
        "original_command": repr(original_command),
    }


def _with_settings_lock(lock_path, fn):
    os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return fn()
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        try:
            os.close(fd)
        except OSError:
            pass


def _load_backup(backup_path):
    if not os.path.isfile(backup_path):
        return None
    try:
        with open(backup_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            return None
        if not isinstance(data.get("writtenCommand"), str) or not isinstance(data.get("enabledEpoch"), str):
            return None
        return data
    except Exception:
        return None


def _remove_if_exists(path):
    try:
        os.unlink(path)
    except OSError as exc:
        if exc.errno != errno.ENOENT:
            raise


def _statusline_matches_backup(settings_data, backup):
    if not isinstance(settings_data, dict):
        return False
    current_sl = settings_data.get("statusLine")
    if not isinstance(current_sl, dict):
        return False
    written_sl = backup.get("writtenStatusLine")
    if isinstance(written_sl, dict):
        return current_sl == written_sl
    return current_sl.get("command") == backup.get("writtenCommand")


def get_status(paths=None):
    """查询当前 statusLine 串接状态（只读，不修改任何文件）。"""
    p = paths or resolve_paths()
    backup = _load_backup(p["backup_path"])
    exists, _, settings_data, settings_err = _read_json_dict_strict(p["settings_path"])

    if backup is None:
        return {
            "ok": True,
            "enabled": False,
            "externalModified": False,
            "enabledEpoch": None,
            "writtenCommand": None,
            "hasOriginalCommand": False,
            "wrapperPath": p["wrapper_path"],
            "settingsPath": p["settings_path"],
        }

    matches = (
        exists
        and settings_err is None
        and _statusline_matches_backup(settings_data, backup)
    )
    orig = backup.get("originalStatusLine")
    has_orig_cmd = isinstance(orig, dict) and isinstance(orig.get("command"), str) and bool(orig["command"].strip())
    return {
        "ok": True,
        "enabled": bool(matches),
        "externalModified": not bool(matches),
        "enabledEpoch": backup.get("enabledEpoch") if matches else None,
        "writtenCommand": backup.get("writtenCommand") if matches else None,
        "hasOriginalCommand": has_orig_cmd,
        "wrapperPath": p["wrapper_path"],
        "settingsPath": p["settings_path"],
    }


def enable_statusline(paths=None, python_bin=None):
    """显式启用并串接 ~/.claude/settings.json 的 statusLine。"""
    p = paths or resolve_paths()

    def _do():
        exists, file_mode, settings_data, settings_err = _read_json_dict_strict(p["settings_path"])
        if settings_err is not None:
            return {"ok": False, "enabled": False, "error": ERROR_SETTINGS_FORMAT}

        data = copy.deepcopy(settings_data) if exists else {}
        existing_backup = _load_backup(p["backup_path"])

        raw_sl = data.get("statusLine")
        if "statusLine" in data and raw_sl is not None and not isinstance(raw_sl, dict):
            return {"ok": False, "enabled": False, "error": ERROR_SETTINGS_FORMAT}

        # 如果已经处于本机启用状态且配置完整匹配，保持幂等且不覆盖原始备份
        if (
            existing_backup is not None
            and _statusline_matches_backup(data, existing_backup)
            and os.path.isfile(p["wrapper_path"])
        ):
            return {
                "ok": True,
                "enabled": True,
                "alreadyEnabled": True,
                "enabledEpoch": existing_backup["enabledEpoch"],
                "writtenCommand": existing_backup["writtenCommand"],
            }

        had_key = "statusLine" in data
        orig_sl = copy.deepcopy(raw_sl) if isinstance(raw_sl, dict) else None
        orig_cmd = None
        if isinstance(orig_sl, dict) and isinstance(orig_sl.get("command"), str):
            cand = orig_sl["command"].strip()
            if _command_points_to_wrapper(cand, p["wrapper_path"]):
                # 缺失备份时若配置已指向本机 wrapper，绝不将 wrapper 自身保存为 originalStatusLine
                had_key = False
                orig_sl = None
                orig_cmd = None
            elif cand:
                orig_cmd = cand

        enabled_epoch = uuid.uuid4().hex
        written_command = _build_written_command(python_bin, p["wrapper_path"])
        # 构造新的 statusLine，保留除 command 外原有字段（如 padding）
        new_sl = copy.deepcopy(orig_sl) if isinstance(orig_sl, dict) else {}
        if "type" not in new_sl:
            new_sl["type"] = "command"
        new_sl["command"] = written_command

        backup_record = {
            "hadStatusLineKey": had_key,
            "originalStatusLine": orig_sl,
            "originalFileExisted": exists,
            "writtenCommand": written_command,
            "writtenStatusLine": copy.deepcopy(new_sl),
            "writtenAt": time.time(),
            "enabledEpoch": enabled_epoch,
        }

        prev_backup_bytes = None
        if os.path.isfile(p["backup_path"]):
            try:
                with open(p["backup_path"], "rb") as fh:
                    prev_backup_bytes = fh.read()
            except OSError:
                prev_backup_bytes = None
        prev_wrapper_bytes = None
        prev_wrapper_mode = 0o700
        if os.path.isfile(p["wrapper_path"]):
            try:
                prev_wrapper_mode = stat.S_IMODE(os.stat(p["wrapper_path"]).st_mode)
                with open(p["wrapper_path"], "rb") as fh:
                    prev_wrapper_bytes = fh.read()
            except OSError:
                prev_wrapper_bytes = None

        def _rollback():
            try:
                if prev_backup_bytes is None:
                    _remove_if_exists(p["backup_path"])
                else:
                    _atomic_write_text(p["backup_path"], prev_backup_bytes.decode("utf-8"), mode=0o600)
            except Exception:
                pass
            try:
                if prev_wrapper_bytes is None:
                    _remove_if_exists(p["wrapper_path"])
                else:
                    _atomic_write_text(p["wrapper_path"], prev_wrapper_bytes.decode("utf-8"), mode=prev_wrapper_mode)
            except Exception:
                pass

        try:
            # 1. 写入 0600 备份（在修改 settings.json 之前）
            _atomic_write_json(p["backup_path"], backup_record, mode=0o600)

            # 2. 写入独立单文件 wrapper（0700）
            wrapper_src = _render_wrapper_source(
                snapshot_path=p["snapshot_path"],
                lock_path=p["lock_path"],
                enabled_epoch=enabled_epoch,
                original_command=orig_cmd,
            )
            _atomic_write_text(p["wrapper_path"], wrapper_src, mode=0o700)

            # 3. 写入新的 statusLine
            data["statusLine"] = new_sl

            # 4. 原子写入 settings.json，保留原有文件权限（新建则 0600）
            target_mode = file_mode if (exists and file_mode is not None) else 0o600
            _atomic_write_json(p["settings_path"], data, mode=target_mode)
        except OSError:
            _rollback()
            return {"ok": False, "enabled": False, "error": ERROR_WRITE_FAILED}

        # 5. 清除旧周期快照，避免跨启用周期复用旧值
        _remove_if_exists(p["snapshot_path"])

        return {
            "ok": True,
            "enabled": True,
            "alreadyEnabled": False,
            "enabledEpoch": enabled_epoch,
            "writtenCommand": written_command,
        }

    try:
        return _with_settings_lock(p["settings_lock_path"], _do)
    except OSError:
        return {"ok": False, "enabled": False, "error": ERROR_WRITE_FAILED}


def disable_statusline(paths=None):
    """校验并无损还原 ~/.claude/settings.json；外部修改时保留用户配置与 wrapper，清 Wane 状态并报错。"""
    p = paths or resolve_paths()

    def _do():
        backup = _load_backup(p["backup_path"])
        if backup is None:
            _remove_if_exists(p["snapshot_path"])
            return {"ok": True, "enabled": False, "externalModified": False}

        exists, file_mode, settings_data, settings_err = _read_json_dict_strict(p["settings_path"])

        if not exists or settings_err is not None or not _statusline_matches_backup(settings_data, backup):
            # 外部修改（含 command 或 padding 等同级字段变更）：保留用户当前 settings.json，保留 wrapper，清除 Wane 状态并报错
            _remove_if_exists(p["backup_path"])
            _remove_if_exists(p["snapshot_path"])
            return {
                "ok": False,
                "enabled": False,
                "externalModified": True,
                "error": ERROR_EXTERNAL_MODIFIED,
            }

        data = copy.deepcopy(settings_data)
        if backup.get("hadStatusLineKey"):
            data["statusLine"] = copy.deepcopy(backup.get("originalStatusLine"))
            _atomic_write_json(p["settings_path"], data, mode=file_mode if file_mode is not None else 0o600)
        else:
            data.pop("statusLine", None)
            if not backup.get("originalFileExisted") and len(data) == 0:
                _remove_if_exists(p["settings_path"])
            else:
                _atomic_write_json(p["settings_path"], data, mode=file_mode if file_mode is not None else 0o600)

        # 还原成功后再删 wrapper、备份和快照
        _remove_if_exists(p["wrapper_path"])
        _remove_if_exists(p["backup_path"])
        _remove_if_exists(p["snapshot_path"])
        return {"ok": True, "enabled": False, "externalModified": False}

    return _with_settings_lock(p["settings_lock_path"], _do)


def _snapshot_window_state(window, now_val):
    if not isinstance(window, dict):
        return None, None
    pct = _finite_number(window.get("pct"))
    if pct is None or pct < 0:
        return None, None
    resets_at = parse_resets_at(window.get("resetsAt"))
    normalized = {"pct": pct, "resetsAt": resets_at}
    if resets_at is not None and resets_at <= now_val:
        return "expired", normalized
    return "live", normalized


def inspect_snapshot_state(paths=None, now=None):
    """纯只读检查 Claude statusLine 快照的四态：disabled / waiting_first_sync / active / expired。

    不写盘、不加锁、不启动子进程，也不读取 ~/.claude/.credentials.json。
    active 时 snapshot 只含仍有效窗口，expiredWindows 列出已过期窗口（含单窗过期）；
    expired 表示快照中所有窗口都已过期，需要等 Claude Code 下次对话同步。
    """
    p = paths or resolve_paths()
    now_val = time.time() if now is None else float(now)
    st = get_status(p)
    out = {
        "state": "disabled",
        "enabled": False,
        "externalModified": bool(st.get("externalModified")),
        "enabledEpoch": None,
        "snapshot": None,
        "raw": None,
        "expiredWindows": [],
    }
    if not st.get("enabled") or not st.get("enabledEpoch"):
        return out
    epoch = st["enabledEpoch"]
    out["enabled"] = True
    out["enabledEpoch"] = epoch
    out["state"] = "waiting_first_sync"
    if not os.path.isfile(p["snapshot_path"]):
        return out
    try:
        with open(p["snapshot_path"], "r", encoding="utf-8") as fh:
            snap = json.load(fh)
    except Exception:
        return out
    if not isinstance(snap, dict):
        return out
    if snap.get("source") != SNAPSHOT_SOURCE:
        return out
    if snap.get("enabledEpoch") != epoch:
        return out

    ts = _finite_number(snap.get("ts"))
    ts_val = ts if ts is not None else now_val
    raw_windows = {}
    live_windows = {}
    expired = []
    for name in ("session", "week"):
        kind, win = _snapshot_window_state(snap.get(name), now_val)
        if kind == "live":
            live_windows[name] = win
            raw_windows[name] = win
        elif kind == "expired":
            expired.append(name)
            raw_windows[name] = win
    raw = {"ts": ts_val}
    if raw_windows:
        raw.update(raw_windows)
    if live_windows:
        out["state"] = "active"
        out["snapshot"] = {
            "source": SNAPSHOT_SOURCE,
            "enabledEpoch": epoch,
            "ts": ts_val,
            "session": live_windows.get("session"),
            "week": live_windows.get("week"),
            "models": [],
            "extra": None,
            "error": None,
        }
        out["expiredWindows"] = expired
        out["raw"] = raw
        return out
    if expired:
        out["state"] = "expired"
        out["expiredWindows"] = expired
        out["raw"] = raw
    return out


def load_validated_snapshot(paths=None, now=None):
    """读取经跨重启校验的 statusLine 快照（inspect_snapshot_state 的薄包装）。"""
    info = inspect_snapshot_state(paths=paths, now=now)
    return info.get("snapshot") if info.get("state") == "active" else None


def _parse_args(argv):
    parser = argparse.ArgumentParser(description="Wane Claude statusLine manager")
    parser.add_argument("action", choices=("enable", "disable", "status"))
    parser.add_argument("--home", default=None)
    parser.add_argument("--cache-dir", default=None)
    parser.add_argument("--settings-path", default=None)
    parser.add_argument("--wrapper-path", default=None)
    parser.add_argument("--backup-path", default=None)
    parser.add_argument("--snapshot-path", default=None)
    parser.add_argument("--lock-path", default=None)
    parser.add_argument("--python-bin", default=None)
    return parser.parse_args(argv)


def main(argv=None):
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    paths = resolve_paths(
        home=args.home,
        cache_dir=args.cache_dir,
        settings_path=args.settings_path,
        wrapper_path=args.wrapper_path,
        backup_path=args.backup_path,
        snapshot_path=args.snapshot_path,
        lock_path=args.lock_path,
    )
    try:
        if args.action == "status":
            res = get_status(paths)
        elif args.action == "enable":
            res = enable_statusline(paths, python_bin=args.python_bin)
        else:
            res = disable_statusline(paths)
    except OSError:
        res = {"ok": False, "enabled": False, "error": ERROR_WRITE_FAILED}
    sys.stdout.write(json.dumps(res, ensure_ascii=False) + "\n")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
