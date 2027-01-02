#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Claude 官方 statusLine 自愿串接离线测试（完全在隔离临时目录中运行，绝不触碰真实 HOME）。"""

import fcntl
import hashlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from unittest import mock

LIB_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "lib")
if LIB_DIR not in sys.path:
    sys.path.insert(0, LIB_DIR)

import claude_statusline as csl
import report


class ClaudeStatusLineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="wane-sl-test-")
        self.home = os.path.join(self.tmp.name, "home")
        self.cache_dir = os.path.join(self.tmp.name, "cache")
        os.makedirs(self.home, exist_ok=True)
        os.makedirs(self.cache_dir, exist_ok=True)
        self.paths = csl.resolve_paths(home=self.home, cache_dir=self.cache_dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _run_wrapper(self, payload_bytes, env_extra=None, cwd=None):
        env = os.environ.copy()
        env["HOME"] = self.home
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, self.paths["wrapper_path"]],
            input=payload_bytes,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            cwd=cwd or self.tmp.name,
            timeout=10,
        )

    def test_enable_and_disable_without_existing_settings_file(self):
        # 初始无 ~/.claude/settings.json
        self.assertFalse(os.path.exists(self.paths["settings_path"]))
        st0 = csl.get_status(self.paths)
        self.assertTrue(st0["ok"])
        self.assertFalse(st0["enabled"])

        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        self.assertTrue(en["enabled"])
        self.assertTrue(os.path.isfile(self.paths["settings_path"]))
        self.assertTrue(os.path.isfile(self.paths["wrapper_path"]))
        self.assertTrue(os.path.isfile(self.paths["backup_path"]))

        # 备份权限应为 0600
        backup_mode = stat.S_IMODE(os.stat(self.paths["backup_path"]).st_mode)
        self.assertEqual(backup_mode, 0o600)

        with open(self.paths["backup_path"], "r", encoding="utf-8") as fh:
            bk = json.load(fh)
        self.assertFalse(bk["originalFileExisted"])
        self.assertFalse(bk["hadStatusLineKey"])
        self.assertIsNone(bk["originalStatusLine"])
        self.assertEqual(bk["writtenCommand"], en["writtenCommand"])
        self.assertEqual(bk["enabledEpoch"], en["enabledEpoch"])

        # 关闭并还原：原文件不存在且删后为空，应删除 settings.json 与 wrapper
        dis = csl.disable_statusline(self.paths)
        self.assertTrue(dis["ok"])
        self.assertFalse(dis["enabled"])
        self.assertFalse(os.path.exists(self.paths["settings_path"]))
        self.assertFalse(os.path.exists(self.paths["wrapper_path"]))
        self.assertFalse(os.path.exists(self.paths["backup_path"]))

    def test_enable_preserves_top_level_keys_padding_mode_and_passthrough(self):
        # 构造原有自定义 statusLine 脚本：回显 stdin、cwd、env 并输出 stderr 和非零退出码
        orig_script = os.path.join(self.tmp.name, "orig_statusline.py")
        with open(orig_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import os, sys\n"
                "data = sys.stdin.buffer.read()\n"
                "sys.stdout.write('ORIG_OUT:' + data.decode('utf-8', 'replace') + '|CWD=' + os.getcwd() + '|TAG=' + os.environ.get('MY_TAG', ''))\n"
                "sys.stderr.write('ORIG_ERR_MSG')\n"
                "sys.exit(7)\n"
            )
        orig_cmd = "%s %s" % (sys.executable, orig_script)
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        original_settings = {
            "theme": "dark",
            "permissions": {"allow": ["Read"]},
            "statusLine": {
                "type": "command",
                "command": orig_cmd,
                "padding": 2,
            },
        }
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump(original_settings, fh, indent=2)
        os.chmod(self.paths["settings_path"], 0o640)

        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])

        # 保留原有顶层键、padding 与 file mode
        self.assertEqual(stat.S_IMODE(os.stat(self.paths["settings_path"]).st_mode), 0o640)
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            updated = json.load(fh)
        self.assertEqual(updated["theme"], "dark")
        self.assertEqual(updated["permissions"], {"allow": ["Read"]})
        self.assertEqual(updated["statusLine"]["padding"], 2)
        self.assertEqual(updated["statusLine"]["command"], en["writtenCommand"])

        # 运行 wrapper：stdin/stdout/stderr/cwd/env/非零退出码全原样透传，且仅白名单写快照
        future_5h = int(time.time()) + 3600
        future_7d = int(time.time()) + 86400
        payload = {
            "cwd": "/secret/work/dir",
            "workspace": {"current_dir": "/secret/work/dir"},
            "transcript_path": "/secret/transcript.jsonl",
            "unknown_field": "must-not-persist",
            "rate_limits": {
                "five_hour": {"used_percentage": 35.5, "resets_at": future_5h},
                "seven_day": {"used_percentage": 18.0, "resets_at": future_7d},
            },
        }
        raw_in = json.dumps(payload).encode("utf-8")
        proc = self._run_wrapper(raw_in, env_extra={"MY_TAG": "hello-tag"}, cwd=self.home)
        self.assertEqual(proc.returncode, 7)
        self.assertEqual(proc.stderr.decode("utf-8"), "ORIG_ERR_MSG")
        out_str = proc.stdout.decode("utf-8")
        self.assertIn("ORIG_OUT:" + json.dumps(payload), out_str)
        self.assertIn("CWD=" + os.path.realpath(self.home), out_str)
        self.assertIn("TAG=hello-tag", out_str)

        # 检查快照权限与白名单字段（严禁落盘敏感字段）
        self.assertEqual(stat.S_IMODE(os.stat(self.paths["snapshot_path"]).st_mode), 0o600)
        with open(self.paths["snapshot_path"], "r", encoding="utf-8") as fh:
            snap_text = fh.read()
            snap = json.loads(snap_text)
        self.assertEqual(snap["source"], "statusline-v1")
        self.assertEqual(snap["enabledEpoch"], en["enabledEpoch"])
        self.assertEqual(snap["session"]["pct"], 35.5)
        self.assertEqual(snap["week"]["pct"], 18.0)
        for forbidden in ("cwd", "workspace", "transcript_path", "unknown_field", "MY_TAG", "hello-tag"):
            self.assertNotIn(forbidden, snap_text)

        # 关闭并还原：应无损还原原 statusLine 与 file mode
        dis = csl.disable_statusline(self.paths)
        self.assertTrue(dis["ok"])
        self.assertEqual(stat.S_IMODE(os.stat(self.paths["settings_path"]).st_mode), 0o640)
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            restored = json.load(fh)
        self.assertEqual(restored, original_settings)
        self.assertFalse(os.path.exists(self.paths["wrapper_path"]))
        self.assertFalse(os.path.exists(self.paths["snapshot_path"]))

    def test_reject_non_standard_json_and_jsonc(self):
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        raw_jsonc = '{\n  // user comment\n  "theme": "dark",\n}\n'
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            fh.write(raw_jsonc)

        res = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], csl.ERROR_SETTINGS_FORMAT)
        # 原文件必须毫发无损，不生成 wrapper 或 backup
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), raw_jsonc)
        self.assertFalse(os.path.exists(self.paths["wrapper_path"]))
        self.assertFalse(os.path.exists(self.paths["backup_path"]))

    def test_external_modification_preserves_user_settings_and_wrapper(self):
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])

        # 模拟用户外部修改了 statusLine.command
        user_settings = {"statusLine": {"type": "command", "command": "/usr/local/bin/my-custom-sl"}}
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump(user_settings, fh)

        st = csl.get_status(self.paths)
        self.assertFalse(st["enabled"])
        self.assertTrue(st["externalModified"])

        dis = csl.disable_statusline(self.paths)
        self.assertFalse(dis["ok"])
        self.assertTrue(dis["externalModified"])
        self.assertEqual(dis["error"], csl.ERROR_EXTERNAL_MODIFIED)

        # 必须保留用户当前配置与 wrapper，仅清除 Wane 状态（backup 与 snapshot）
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), user_settings)
        self.assertTrue(os.path.isfile(self.paths["wrapper_path"]))
        self.assertFalse(os.path.exists(self.paths["backup_path"]))
        self.assertFalse(os.path.exists(self.paths["snapshot_path"]))

    def test_anti_self_recursion_env_and_realpath(self):
        # 1. WANE_STATUSLINE_ACTIVE=1 阻止递归执行原命令
        marker = os.path.join(self.tmp.name, "called.txt")
        orig_cmd = "%s -c %r" % (sys.executable, "open(%r, 'a').write('x')" % marker)
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump({"statusLine": {"type": "command", "command": orig_cmd}}, fh)

        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])

        proc = self._run_wrapper(b"{}", env_extra={"WANE_STATUSLINE_ACTIVE": "1"})
        self.assertEqual(proc.returncode, 0)
        self.assertFalse(os.path.exists(marker))

        # 2. 原命令经软链指向 wrapper 自身时，enable 不会将其链为 original_command，且 wrapper realpath 检查也会防递归
        csl.disable_statusline(self.paths)
        os.makedirs(os.path.dirname(self.paths["wrapper_path"]), exist_ok=True)
        symlink_path = os.path.join(self.tmp.name, "wrapper_link.py")
        os.symlink(self.paths["wrapper_path"], symlink_path)
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump({"statusLine": {"type": "command", "command": "%s %s" % (sys.executable, symlink_path)}}, fh)
        en2 = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en2["ok"])
        proc2 = self._run_wrapper(b"{}")
        self.assertEqual(proc2.returncode, 0)

    def test_concurrent_merge_out_of_order_cycle_reset_and_single_window(self):
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        now = time.time()
        r5 = int(now) + 3600
        r7 = int(now) + 86400

        # 1. 首次写入双窗
        p1 = {"rate_limits": {"five_hour": {"used_percentage": 40.0, "resets_at": r5},
                              "seven_day": {"used_percentage": 20.0, "resets_at": r7}}}
        self.assertEqual(self._run_wrapper(json.dumps(p1).encode()).returncode, 0)

        # 2. 乱序旧会话上报更低 pct（同周期，resets_at 差 <= 300s）：绝不回退
        p2 = {"rate_limits": {"five_hour": {"used_percentage": 25.0, "resets_at": r5 + 60},
                              "seven_day": {"used_percentage": 10.0, "resets_at": r7 - 30}}}
        self.assertEqual(self._run_wrapper(json.dumps(p2).encode()).returncode, 0)
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertEqual(snap["session"]["pct"], 40.0)
        self.assertEqual(snap["week"]["pct"], 20.0)

        # 3. 单窗缺失（只有 seven_day 更新更高 pct，five_hour 缺失）：保留 five_hour，更新 seven_day
        p3 = {"rate_limits": {"seven_day": {"used_percentage": 28.5, "resets_at": r7}}}
        self.assertEqual(self._run_wrapper(json.dumps(p3).encode()).returncode, 0)
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertEqual(snap["session"]["pct"], 40.0)
        self.assertEqual(snap["week"]["pct"], 28.5)

        # 4. 异常 JSON 不覆盖旧有效窗口
        self.assertEqual(self._run_wrapper(b"{not-valid-json").returncode, 0)
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertEqual(snap["session"]["pct"], 40.0)
        self.assertEqual(snap["week"]["pct"], 28.5)

        # 5. 跨周期（five_hour resets_at 前进 > 300s）：允许 pct 下降至新周期值，且 seven_day 保持不变
        p4 = {"rate_limits": {"five_hour": {"used_percentage": 5.0, "resets_at": r5 + 18000}}}
        self.assertEqual(self._run_wrapper(json.dumps(p4).encode()).returncode, 0)
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertEqual(snap["session"]["pct"], 5.0)
        self.assertEqual(snap["week"]["pct"], 28.5)

    def test_lock_contention_silently_skips_without_stdout(self):
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        os.makedirs(os.path.dirname(self.paths["lock_path"]), exist_ok=True)
        fd = os.open(self.paths["lock_path"], os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            p = {"rate_limits": {"five_hour": {"used_percentage": 55.0, "resets_at": int(time.time()) + 3600}}}
            proc = self._run_wrapper(json.dumps(p).encode())
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(proc.stdout, b"")
            self.assertEqual(proc.stderr, b"")
            self.assertFalse(os.path.exists(self.paths["snapshot_path"]))
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def test_resets_at_formats_invalid_values_and_no_fake_zero(self):
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        now = time.time()

        # 首次 API 响应前（缺 rate_limits 或 used_percentage 为 None/非法）：不伪造 0.0%
        for bad_payload in (
            {},
            {"rate_limits": {}},
            {"rate_limits": {"five_hour": {"used_percentage": None}, "seven_day": {"used_percentage": "bad"}}},
            {"rate_limits": {"five_hour": {"used_percentage": False}, "seven_day": {"used_percentage": -5}}},
        ):
            self.assertEqual(self._run_wrapper(json.dumps(bad_payload).encode()).returncode, 0)
            self.assertIsNone(csl.load_validated_snapshot(self.paths, now=now))

        # resets_at 兼容秒、毫秒、ISO 8601；非法 resets_at 忽略为 None（不影响有效 pct）
        future_sec = int(now) + 7200
        future_ms = (int(now) + 14400) * 1000
        future_iso = datetime.fromtimestamp(future_sec, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        self.assertAlmostEqual(csl.parse_resets_at(future_sec), future_sec, places=1)
        self.assertAlmostEqual(csl.parse_resets_at(future_ms), future_ms / 1000.0, places=1)
        self.assertAlmostEqual(csl.parse_resets_at(future_iso), future_sec, places=1)
        self.assertIsNone(csl.parse_resets_at("not-a-date"))
        self.assertIsNone(csl.parse_resets_at(-100))
        self.assertIsNone(csl.parse_resets_at(True))

        # 上游明确返回 used_percentage = 0 且无 resets_at -> 有效 0.0%，不带重置时间
        p_zero = {"rate_limits": {"five_hour": {"used_percentage": 0, "resets_at": "invalid-ignored"}}}
        self.assertEqual(self._run_wrapper(json.dumps(p_zero).encode()).returncode, 0)
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["session"]["pct"], 0.0)
        self.assertIsNone(snap["session"]["resetsAt"])
        self.assertIsNone(snap["week"])

        # 过期隐藏：resetsAt <= now 时裁剪
        p_exp = {"rate_limits": {"five_hour": {"used_percentage": 60.0, "resets_at": future_iso}}}
        self.assertEqual(self._run_wrapper(json.dumps(p_exp).encode()).returncode, 0)
        self.assertIsNotNone(csl.load_validated_snapshot(self.paths, now=future_sec - 10))
        self.assertIsNone(csl.load_validated_snapshot(self.paths, now=future_sec + 1))

    def test_cross_restart_validation_epoch_and_written_command(self):
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        now = time.time()
        p = {"rate_limits": {"five_hour": {"used_percentage": 33.0, "resets_at": int(now) + 3600}}}
        self.assertEqual(self._run_wrapper(json.dumps(p).encode()).returncode, 0)

        # 正常跨重启校验通过
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertIsNotNone(snap)
        self.assertEqual(snap["session"]["pct"], 33.0)

        # enabledEpoch 不一致 -> 拒绝展示
        with open(self.paths["snapshot_path"], "r", encoding="utf-8") as fh:
            bad_snap = json.load(fh)
        bad_snap["enabledEpoch"] = "stale-epoch"
        with open(self.paths["snapshot_path"], "w", encoding="utf-8") as fh:
            json.dump(bad_snap, fh)
        self.assertIsNone(csl.load_validated_snapshot(self.paths, now=now))

        # 恢复 enabledEpoch，但 settings.json 中 writtenCommand 被外部改掉 -> 拒绝展示
        bad_snap["enabledEpoch"] = en["enabledEpoch"]
        with open(self.paths["snapshot_path"], "w", encoding="utf-8") as fh:
            json.dump(bad_snap, fh)
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump({"statusLine": {"type": "command", "command": "/bin/echo hi"}}, fh)
        self.assertIsNone(csl.load_validated_snapshot(self.paths, now=now))

    def test_report_statusline_mode_zero_network_no_guardrails_and_payload_rendering(self):
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        cfg = report.normalize_config({
            "cursor": {"enabled": False},
            "deepseek": {"enabled": False},
            "codex": {"enabled": False},
            "agy": {"enabled": False},
            "commandcode": {"enabled": False},
            "claude": {"enabled": True, "menu": True, "detail": True, "mode": "statusline"},
        })
        self.assertEqual(report.claude_mode(cfg), "statusline")
        # 存量未设 mode 默认 statusline（旧 sessionKey 渠道已下线）
        self.assertEqual(report.claude_mode(report.normalize_config({"claude": {"enabled": True}})), "statusline")

        with mock.patch.object(report, "CACHE_DIR", self.cache_dir), \
             mock.patch.object(report, "STATE_PATH", os.path.join(self.cache_dir, "state.json")), \
             mock.patch.object(report, "HISTORY_DIR", os.path.join(self.cache_dir, "history")), \
             mock.patch.object(report, "load_config", return_value=cfg), \
             mock.patch.dict(os.environ, {"WANE_STATUSLINE_HOME": self.home, "WANE_STATUSLINE_CACHE_DIR": self.cache_dir}):

            # 1. 首次 API 响应前：菜单栏显示 --（muted），详情固定双槽位显示 --，不计入 credentials，不消耗 manualTs
            payload_empty = report.run_refresh(manual=True)
            col = next(c for c in payload_empty["columns"] if c["label"] == "Claude")
            self.assertEqual(col["value"], "--")
            self.assertEqual(col["color"], report.COLOR["muted"])
            self.assertNotIn("claude", payload_empty.get("credentials") or {})
            menu_titles = [m.get("title") or "" for m in payload_empty["menu"]]
            self.assertTrue(any("5小时额度" in t and "--" in t for t in menu_titles))
            self.assertTrue(any("周额度" in t and "--" in t for t in menu_titles))
            state = report.load_state()
            self.assertNotIn("manualTs", state)
            self.assertNotIn("claude", state.get("guardrails") or {})

            # 2. 上游明确返回 5h=0.0%（无 resets_at），周窗缺失：菜单栏 0% / --，详情 0.0% 且无重置时间行
            p_zero = {"rate_limits": {"five_hour": {"used_percentage": 0}}}
            self.assertEqual(self._run_wrapper(json.dumps(p_zero).encode()).returncode, 0)
            payload_zero = report.cached_payload()
            col_zero = next(c for c in payload_zero["columns"] if c["label"] == "Claude")
            self.assertEqual(col_zero["value"], "0%\u200a/\u200a--")
            segs = [
                "".join(s.get("text", "") for s in m.get("segments") or [])
                for m in payload_zero["menu"]
                if m.get("style") == "metric"
            ]
            self.assertTrue(any("5小时额度" in s and "0.0%" in s for s in segs))
            self.assertFalse(any("重置时间" in (m.get("title") or "") for m in payload_zero["menu"]))

            # 3. 双窗有效且超过阈值：菜单栏双槽位 + 通知复用 notify.py
            future = int(time.time()) + 3600
            p_high = {"rate_limits": {
                "five_hour": {"used_percentage": 85.0, "resets_at": future},
                "seven_day": {"used_percentage": 55.0, "resets_at": future + 86400},
            }}
            self.assertEqual(self._run_wrapper(json.dumps(p_high).encode()).returncode, 0)
            payload_high = report.run_refresh(manual=False)
            col_high = next(c for c in payload_high["columns"] if c["label"] == "Claude")
            self.assertEqual(col_high["value"], "85%\u200a/\u200a55%")
            self.assertEqual(col_high["color"], report.COLOR["danger"])
            alert_keys = {a["key"] for a in payload_high.get("alerts") or []}
            self.assertIn("claude.session", alert_keys)
            self.assertIn("claude.week", alert_keys)

    def test_merge_window_old_cycle_replay_and_missing_resets_at(self):
        now = time.time()
        old_r = int(now) + 3600
        new_r = old_r + 18000

        # 1. 旧周期高 pct 乱序回放（old_r - new_r > 300）：绝不覆盖新周期低 pct
        merged = csl.merge_window(
            {"pct": 5.0, "resetsAt": new_r},
            {"pct": 92.0, "resetsAt": old_r},
            now,
        )
        self.assertEqual(merged["pct"], 5.0)
        self.assertEqual(merged["resetsAt"], new_r)

        # 2. 旧无 resetsAt，新有 resetsAt：采纳新窗口（即使新 pct 更低也不永久锁死）
        merged2 = csl.merge_window(
            {"pct": 50.0, "resetsAt": None},
            {"pct": 12.0, "resetsAt": new_r},
            now,
        )
        self.assertEqual(merged2["pct"], 12.0)
        self.assertEqual(merged2["resetsAt"], new_r)

        # 3. 旧有 resetsAt，新无 resetsAt：不丢弃已有 resetsAt
        merged3 = csl.merge_window(
            {"pct": 20.0, "resetsAt": new_r},
            {"pct": 80.0, "resetsAt": None},
            now,
        )
        self.assertEqual(merged3["pct"], 20.0)
        self.assertEqual(merged3["resetsAt"], new_r)

        # 端到端通过 wrapper 进程验证一致行为
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        self.assertEqual(
            self._run_wrapper(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 50.0}}}).encode()).returncode,
            0,
        )
        self.assertEqual(
            self._run_wrapper(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 12.0, "resets_at": new_r}}}).encode()).returncode,
            0,
        )
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertEqual(snap["session"]["pct"], 12.0)
        self.assertEqual(snap["session"]["resetsAt"], new_r)

        # 旧周期高 pct 回放 & 无 resets_at 回放均被忽略
        self.assertEqual(
            self._run_wrapper(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 95.0, "resets_at": old_r}}}).encode()).returncode,
            0,
        )
        self.assertEqual(
            self._run_wrapper(json.dumps({"rate_limits": {"five_hour": {"used_percentage": 88.0}}}).encode()).returncode,
            0,
        )
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertEqual(snap["session"]["pct"], 12.0)
        self.assertEqual(snap["session"]["resetsAt"], new_r)

    def test_oversized_stdin_streams_full_payload_without_truncation(self):
        orig_script = os.path.join(self.tmp.name, "hash_stdin.py")
        with open(orig_script, "w", encoding="utf-8") as fh:
            fh.write(
                "import hashlib, sys\n"
                "data = sys.stdin.buffer.read()\n"
                "sys.stdout.write(f'{len(data)}:{hashlib.sha256(data).hexdigest()}')\n"
                "sys.stderr.write('BIG_ERR')\n"
                "sys.exit(9)\n"
            )
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump({"statusLine": {"type": "command", "command": "%s %s" % (sys.executable, orig_script)}}, fh)

        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])

        # 构造 > 1 MiB 载荷（约 1.5 MiB）
        big_payload = (b'{"padding":"' + (b"x" * (1536 * 1024)) + b'"}')
        expected_hash = hashlib.sha256(big_payload).hexdigest()
        proc = self._run_wrapper(big_payload)
        self.assertEqual(proc.returncode, 9)
        self.assertEqual(proc.stderr.decode("utf-8"), "BIG_ERR")
        self.assertEqual(proc.stdout.decode("utf-8"), "%d:%s" % (len(big_payload), expected_hash))
        # 超长 stdin 跳过快照解析，不写快照
        self.assertFalse(os.path.exists(self.paths["snapshot_path"]))

    def test_enable_readonly_claude_dir_rolls_back_cleanly(self):
        claude_dir = os.path.dirname(self.paths["settings_path"])
        os.makedirs(claude_dir, exist_ok=True)
        os.chmod(claude_dir, 0o555)
        try:
            res = csl.enable_statusline(self.paths, python_bin=sys.executable)
            self.assertFalse(res["ok"])
            self.assertFalse(res["enabled"])
            self.assertEqual(res["error"], csl.ERROR_WRITE_FAILED)
            # 必须回滚 backup 与 wrapper，且 status 不误报 externalModified
            self.assertFalse(os.path.exists(self.paths["backup_path"]))
            self.assertFalse(os.path.exists(self.paths["wrapper_path"]))
            st = csl.get_status(self.paths)
            self.assertFalse(st["enabled"])
            self.assertFalse(st["externalModified"])

            # CLI main() 也应输出干净 JSON 且返回非 0
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = csl.main(["enable", "--home", self.home, "--cache-dir", self.cache_dir])
            self.assertEqual(rc, 1)
            parsed = json.loads(buf.getvalue())
            self.assertFalse(parsed["ok"])
            self.assertEqual(parsed["error"], csl.ERROR_WRITE_FAILED)
        finally:
            os.chmod(claude_dir, 0o755)

    def test_external_modification_of_sibling_field_padding_not_clobbered(self):
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump({"statusLine": {"type": "command", "command": "/bin/echo orig", "padding": 3}}, fh)

        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])

        # 用户外部修改了非 command 的同级字段 padding: 3 -> 9
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            edited = json.load(fh)
        edited["statusLine"]["padding"] = 9
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump(edited, fh)

        st = csl.get_status(self.paths)
        self.assertFalse(st["enabled"])
        self.assertTrue(st["externalModified"])

        dis = csl.disable_statusline(self.paths)
        self.assertFalse(dis["ok"])
        self.assertTrue(dis["externalModified"])
        self.assertEqual(dis["error"], csl.ERROR_EXTERNAL_MODIFIED)

        # 不覆盖用户修改后的 padding=9，并保留 wrapper，清除 Wane 备份与快照
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            after = json.load(fh)
        self.assertEqual(after["statusLine"]["padding"], 9)
        self.assertTrue(os.path.isfile(self.paths["wrapper_path"]))
        self.assertFalse(os.path.exists(self.paths["backup_path"]))

    def test_reject_non_standard_json_nan_and_infinity(self):
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        for bad_raw in ('{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'):
            with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
                fh.write(bad_raw)
            res = csl.enable_statusline(self.paths, python_bin=sys.executable)
            self.assertFalse(res["ok"], "should reject %s" % bad_raw)
            self.assertEqual(res["error"], csl.ERROR_SETTINGS_FORMAT)
            with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
                self.assertEqual(fh.read(), bad_raw)
            self.assertFalse(os.path.exists(self.paths["backup_path"]))
            self.assertFalse(os.path.exists(self.paths["wrapper_path"]))

    def test_inspect_snapshot_state_four_states_and_read_only(self):
        now = time.time()
        info = csl.inspect_snapshot_state(self.paths, now=now)
        self.assertEqual(info["state"], "disabled")
        self.assertFalse(info["enabled"])
        self.assertFalse(info["externalModified"])
        self.assertIsNone(info["snapshot"])
        self.assertEqual(info["expiredWindows"], [])

        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        cred_path = os.path.join(self.home, ".claude", ".credentials.json")
        os.makedirs(os.path.dirname(cred_path), exist_ok=True)
        with open(cred_path, "w", encoding="utf-8") as fh:
            fh.write('{"must":"not be read"}')

        opened = []
        real_open = open
        def spy_open(file, *args, **kwargs):
            opened.append(os.path.abspath(os.fspath(file)))
            return real_open(file, *args, **kwargs)

        def inspect_safe(now_val):
            opened.clear()
            with mock.patch("builtins.open", side_effect=spy_open), \
                 mock.patch("subprocess.run", side_effect=AssertionError("subprocess used")), \
                 mock.patch.object(csl.os, "open", side_effect=AssertionError("os.open used")), \
                 mock.patch.object(csl.fcntl, "flock", side_effect=AssertionError("lock used")):
                res = csl.inspect_snapshot_state(self.paths, now=now_val)
            self.assertFalse([p for p in opened if p.endswith(".credentials.json")], opened)
            return res

        def tree_state():
            out = {}
            for root, _dirs, files in os.walk(self.tmp.name):
                for name in files:
                    path = os.path.join(root, name)
                    st = os.stat(path)
                    out[path] = (st.st_size, st.st_mtime_ns, stat.S_IMODE(st.st_mode))
            return out

        before = tree_state()
        info = inspect_safe(now)
        self.assertEqual(info["state"], "waiting_first_sync")
        self.assertTrue(info["enabled"])
        self.assertIsNone(info["snapshot"])
        self.assertEqual(info["expiredWindows"], [])
        self.assertEqual(tree_state(), before)
        self.assertIsNone(csl.load_validated_snapshot(self.paths, now=now))

        def write_snap(session, week, ts=None):
            with open(self.paths["snapshot_path"], "w", encoding="utf-8") as fh:
                json.dump({
                    "source": csl.SNAPSHOT_SOURCE,
                    "enabledEpoch": en["enabledEpoch"],
                    "ts": now if ts is None else ts,
                    "session": session, "week": week,
                }, fh)

        future = int(now) + 3600
        later = future + 86400
        write_snap({"pct": 28.0, "resetsAt": future}, {"pct": 46.0, "resetsAt": later})
        before = tree_state()
        info = inspect_safe(now)
        self.assertEqual(info["state"], "active")
        self.assertEqual(info["expiredWindows"], [])
        self.assertEqual(info["snapshot"]["session"]["pct"], 28.0)
        self.assertEqual(info["snapshot"]["week"]["pct"], 46.0)
        self.assertEqual(tree_state(), before)
        self.assertEqual(csl.load_validated_snapshot(self.paths, now=now), info["snapshot"])

        write_snap({"pct": 28.0, "resetsAt": int(now) - 10}, {"pct": 46.0, "resetsAt": later})
        before = tree_state()
        info = inspect_safe(now)
        self.assertEqual(info["state"], "active")
        self.assertEqual(info["expiredWindows"], ["session"])
        self.assertIsNone(info["snapshot"]["session"])
        self.assertEqual(info["snapshot"]["week"]["pct"], 46.0)
        self.assertEqual(info["raw"]["session"]["resetsAt"], int(now) - 10)
        self.assertEqual(tree_state(), before)
        snap = csl.load_validated_snapshot(self.paths, now=now)
        self.assertIsNone(snap["session"])
        self.assertEqual(snap["week"]["pct"], 46.0)

        write_snap({"pct": 28.0, "resetsAt": int(now) - 10}, {"pct": 46.0, "resetsAt": int(now) - 5})
        before = tree_state()
        info = inspect_safe(now)
        self.assertEqual(info["state"], "expired")
        self.assertIsNone(info["snapshot"])
        self.assertEqual(info["expiredWindows"], ["session", "week"])
        self.assertIsNotNone(info["raw"])
        self.assertEqual(tree_state(), before)
        self.assertIsNone(csl.load_validated_snapshot(self.paths, now=now))

        user_settings = {"statusLine": {"type": "command", "command": "/bin/echo custom"}}
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump(user_settings, fh)
        before = tree_state()
        info = inspect_safe(now)
        self.assertEqual(info["state"], "disabled")
        self.assertFalse(info["enabled"])
        self.assertTrue(info["externalModified"])
        self.assertIsNone(info["snapshot"])
        self.assertEqual(info["expiredWindows"], [])
        self.assertEqual(tree_state(), before)
        with open(self.paths["settings_path"], "r", encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), user_settings)
        self.assertIsNone(csl.load_validated_snapshot(self.paths, now=now))

    def test_report_claude_four_states_and_expired_sync_hint(self):
        cfg = report.normalize_config({
            "cursor": {"enabled": False},
            "deepseek": {"enabled": False},
            "codex": {"enabled": False},
            "agy": {"enabled": False},
            "commandcode": {"enabled": False},
            "claude": {"enabled": True, "menu": True, "detail": True, "mode": "statusline"},
        })

        def entry_text(entry):
            if entry.get("segments"):
                return "".join(seg.get("text", "") for seg in entry["segments"])
            return entry.get("title") or ""

        with mock.patch.object(report, "CACHE_DIR", self.cache_dir), \
             mock.patch.object(report, "STATE_PATH", os.path.join(self.cache_dir, "state.json")), \
             mock.patch.object(report, "HISTORY_DIR", os.path.join(self.cache_dir, "history")), \
             mock.patch.object(report, "load_config", return_value=cfg), \
             mock.patch.dict(os.environ, {"WANE_STATUSLINE_HOME": self.home, "WANE_STATUSLINE_CACHE_DIR": self.cache_dir}):
            payload = report.run_refresh(manual=True)
            texts = [entry_text(m) for m in payload["menu"]]
            self.assertIn("Claude · 未启用 statusLine", texts)
            actions = [m for m in payload["menu"] if m.get("action") == "open-settings"]
            self.assertEqual(len(actions), 1)
            self.assertEqual(actions[0].get("source"), "claude")
            self.assertFalse(any("5小时额度" in t for t in texts))
            self.assertFalse(any("已重置" in t for t in texts))

            en = csl.enable_statusline(self.paths, python_bin=sys.executable)
            self.assertTrue(en["ok"])
            payload = report.run_refresh(manual=False)
            texts = [entry_text(m) for m in payload["menu"]]
            self.assertIn("\t5小时额度  --", texts)
            self.assertIn("\t周额度  --", texts)
            self.assertIn("\t在 Claude Code 对话一次后自动同步", texts)
            self.assertFalse(any(m.get("action") == "open-settings" for m in payload["menu"]))

            now = time.time()
            future = int(now) + 3600
            later = future + 86400
            def write_snap(session, week):
                with open(self.paths["snapshot_path"], "w", encoding="utf-8") as fh:
                    json.dump({
                        "source": csl.SNAPSHOT_SOURCE, "enabledEpoch": en["enabledEpoch"],
                        "ts": now, "session": session, "week": week,
                    }, fh)
            write_snap({"pct": 28.0, "resetsAt": future}, {"pct": 46.0, "resetsAt": later})
            payload = report.run_refresh(manual=False)
            col = next(c for c in payload["columns"] if c["label"] == "Claude")
            self.assertEqual(col["value"], "28%\u200a/\u200a46%")
            self.assertFalse(any("已重置" in entry_text(m) for m in payload["menu"]))

            write_snap({"pct": 28.0, "resetsAt": int(now) - 10}, {"pct": 46.0, "resetsAt": later})
            payload = report.run_refresh(manual=False)
            col = next(c for c in payload["columns"] if c["label"] == "Claude")
            self.assertEqual(col["value"], "--\u200a/\u200a46%")
            texts = [entry_text(m) for m in payload["menu"]]
            self.assertIn("\t5小时额度  --", texts)
            self.assertIn("\t已重置，待 Claude Code 下次对话同步", texts)
            self.assertFalse(any("28.0%" in t for t in texts))

            write_snap({"pct": 28.0, "resetsAt": int(now) - 10}, {"pct": 46.0, "resetsAt": int(now) - 5})
            payload = report.run_refresh(manual=False)
            col = next(c for c in payload["columns"] if c["label"] == "Claude")
            self.assertEqual(col["value"], "--")
            texts = [entry_text(m) for m in payload["menu"]]
            self.assertIn("\t5小时额度  --", texts)
            self.assertIn("\t周额度  --", texts)
            self.assertEqual(texts.count("\t已重置，待 Claude Code 下次对话同步"), 1)
            self.assertFalse(any("46.0%" in t for t in texts))

            with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
                json.dump({"statusLine": {"type": "command", "command": "/bin/echo custom"}}, fh)
            payload = report.run_refresh(manual=False)
            texts = [entry_text(m) for m in payload["menu"]]
            self.assertIn("Claude · 未启用 statusLine", texts)
            actions = [m for m in payload["menu"] if m.get("action") == "open-settings"]
            self.assertEqual(len(actions), 1)
            self.assertFalse(any("已重置" in t for t in texts))

    def test_enable_without_backup_never_saves_self_wrapper_as_original(self):
        os.makedirs(os.path.dirname(self.paths["settings_path"]), exist_ok=True)
        with open(self.paths["settings_path"], "w", encoding="utf-8") as fh:
            json.dump({"statusLine": {"type": "command", "command": "%s %s" % (sys.executable, self.paths["wrapper_path"])}}, fh)
        en = csl.enable_statusline(self.paths, python_bin=sys.executable)
        self.assertTrue(en["ok"])
        with open(self.paths["backup_path"], "r", encoding="utf-8") as fh:
            bk = json.load(fh)
        self.assertFalse(bk["hadStatusLineKey"])
        self.assertIsNone(bk["originalStatusLine"])


if __name__ == "__main__":
    unittest.main()
