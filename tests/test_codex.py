"""Offline Codex protocol and scheduling tests. No installed CLI or account needed."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import report

FAKE = r'''
import json, os, signal, sys, time
from pathlib import Path
assert sys.argv[1:] == ["app-server", "--stdio"]
root = Path(os.environ["HOME"])
mode = (root / "mode").read_text()
def read():
    frame = json.loads(input())
    with (root / "frames").open("a") as f:
        print(json.dumps(frame), file=f)
    return frame
def send(frame):
    print(json.dumps(frame), flush=True)
read()
if mode == "lock":
    (root / "permit").unlink()
if mode == "hang":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    child = os.fork()
    if child:
        (root / "pids").write_text(f"{os.getpid()} {child}")
    time.sleep(20)
if mode == "bad":
    print("secret")
    sys.exit()
if mode == "long":
    print("x" * 1048577)
    sys.exit()
if mode == "offline":
    sys.exit()
send({"method":"notification"})
send({"id":99,"error":{}})
send({"id":1,"result":{}})
read()
read()
if mode == "null-map":
    send({"id":2,"result":{"rateLimitsByLimitId":None,"rateLimits":{"limitId":"codex",
        "primary":{"windowDurationMins":300,"usedPercent":17,"resetsAt":2000000}}}})
elif mode == "ok":
    send({"id":2,"result":{"accountId":"secret","rateLimitsByLimitId":{
        "other":{}, "codex":{"secondary":{"windowDurationMins":300,"usedPercent":95,"resetsAt":2000000},
        "primary":{"windowDurationMins":10080,"usedPercent":42,"resetsAt":3000000}}}}})
else:
    send({"id":2,"error":json.loads(mode)})
sys.stdin.read()
'''


class CodexTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cli = self.root / "codex"
        self.cli.write_text("#!" + sys.executable + "\n" + FAKE)
        self.cli.chmod(0o700)
        self.permit = self.root / "permit"
        self.permit.touch()
        self.now = 1000000
        self.ctx = report.WorkerContext()
        self.cfg = {k: {"enabled": False} for k in report.SOURCE_ORDER_DEFAULT}
        self.cfg["codex"] = {"enabled": True, "cliPath": str(self.cli)}
        for mock in (patch.dict(os.environ, HOME=tmp.name, PATH=tmp.name),
                     patch.multiple(report, HOME=tmp.name, CACHE_DIR=tmp.name,
                                    STATE_PATH=str(self.root / "state.json"),
                                    HISTORY_DIR=str(self.root / "history"), CONFIG_PATH=str(self.root / "config.json")),
                     patch.object(report.time, "time", lambda: self.now)):
            mock.start()
            self.addCleanup(mock.stop)
        self.ctx.get_config = lambda: report.normalize_config(self.cfg)

    def frames(self):
        path = self.root / "frames"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def tick(self, delta=0, mode="ok", manual=False, recover=False, permit=True):
        self.now += delta
        if isinstance(mode, int):
            mode = json.dumps({"code": -32603, "message": "failed to fetch codex rate limits: GET https://secret failed: %s body 401" % mode})
        (self.root / "mode").write_text(mode)
        out = report.run_refresh(manual, self.ctx, recover, str(self.permit) if permit else None)
        self.assertNotIn("secret", json.dumps([out, report.load_state()]))
        return out

    def test_protocol_and_windows(self):
        out = self.tick()
        self.assertEqual(self.frames(), [
            {"method": "initialize", "id": 1, "params": {"clientInfo": {
                "name": "wane", "title": "Wane", "version": "0.5.0"}, "capabilities": {}}},
            {"method": "initialized"},
            {"method": "account/rateLimits/read", "id": 2, "params": {"excludeResetCreditDetails": True}}])
        self.assertEqual(out["columns"][0]["value"], "95%\u200a/\u200a42%")
        bucket = {"limitId": "codex", "primary": {"windowDurationMins": 300, "usedPercent": 0, "resetsAt": 8}}
        result = {"rateLimits": bucket}
        snap = report.codex_snapshot(result, 7)
        self.assertEqual(snap["primaryPct"], 0)
        self.assertNotIn("secondaryPct", snap)
        self.assertIsNone(report.codex_visible(snap, 8))
        self.assertEqual(report.codex_snapshot(dict(result, rateLimitsByLimitId=None), 7), snap)
        mapped = {"primary": dict(bucket["primary"], usedPercent=33)}
        result["rateLimitsByLimitId"] = {"other": bucket, "codex": mapped}
        self.assertEqual(report.codex_snapshot(result, 7)["primaryPct"], 33)
        for mapping in ({}, {"other": bucket}, {"codex": None}, []):
            data = dict(result, rateLimitsByLimitId=mapping)
            self.assertIsNone(report.codex_visible(report.codex_snapshot(data, 7), 7))
        for fields in ({}, {"rateLimitsByLimitId": None}):
            for identity in ({}, {"limitId": "other"}):
                data = dict(fields, rateLimits=dict(mapped, **identity))
                self.assertIsNone(report.codex_visible(report.codex_snapshot(data, 7), 7))

    def test_null_map_login_recovery(self):
        out = self.tick(mode='{"code":-32600,"message":"ChatGPT authentication required"}')
        self.assertEqual(out["codexStatus"], "未登录 Codex")
        self.tick(300)
        self.assertEqual(len(self.frames()), 3)
        out = self.tick(10, "null-map", recover=True)
        self.assertEqual(out["codexStatus"], "正常")
        self.assertIn("17%", out["columns"][0]["value"])
        self.assertNotIn("paused", report.load_state()["guardrails"]["codex"])
        self.tick(300)
        self.assertEqual(len(self.frames()), 9)

    def test_lookup_and_missing(self):
        link = self.root / "link"
        link.symlink_to(self.cli)
        self.assertEqual(report.find_codex({"codex": {}}), str(self.cli.resolve()))
        self.cfg["codex"]["cliPath"] = str(link)
        self.assertEqual(report.find_codex(self.cfg), str(self.cli.resolve()))
        self.cfg["codex"]["cliPath"] = "relative"
        self.assertEqual(self.tick()["codexStatus"], "未安装 Codex")
        self.cfg["codex"]["cliPath"] = str(self.cli)
        self.tick(299)
        self.assertFalse(self.frames())
        self.tick(1)
        self.assertEqual(len(self.frames()), 3)

    def test_ticks_and_manual(self):
        self.cfg["display"] = {"cacheSeconds": {"fetch": 60}}
        self.tick()
        for _ in range(4):
            self.tick(60)
        self.tick(59)
        self.assertEqual(len(self.frames()), 3)
        self.tick(1)
        self.cfg["display"]["cacheSeconds"]["fetch"] = 999
        self.tick(599)
        self.assertEqual(len(self.frames()), 6)
        self.tick(1)
        self.tick(1, manual=True)
        self.tick(9.9, manual=True)
        self.assertEqual(len(self.frames()), 12)
        self.tick(.1, manual=True)
        self.assertEqual(len(self.frames()), 15)

    def test_auth_restart(self):
        for mode in (401, 403, '{"code":-32600,"message":"ChatGPT authentication required"}',
                     '{"code":-32600,"message":"invalid secret 401"}'):
            self.tick(900)
            out = self.tick(300, mode)
            self.assertEqual(out["columns"][0]["value"], "--")
            if isinstance(mode, int):
                self.assertEqual(out["codexStatus"], "登录已过期")
            self.assertNotIn("codex", report.load_state())
            cfg = self.ctx.get_config
            self.ctx = report.WorkerContext()
            self.ctx.get_config = cfg
            n = len(self.frames())
            self.tick(900)
            self.tick(10, manual=True)
            self.assertEqual(len(self.frames()), n)
            self.tick(10, "offline", recover=True)
            self.tick(900)
            self.assertEqual(len(self.frames()), n + 1)
            self.assertEqual(self.tick(10, recover=True)["codexStatus"], "正常")
            self.tick(300)
            self.assertEqual(len(self.frames()), n + 7)

    def test_backoff(self):
        self.tick()
        for seconds in (900, 1800, 3600, 3600):
            out = self.tick(0, 429, manual=True)
            self.assertFalse(out["alerts"])
            self.assertIn("快照于", json.dumps(out, ensure_ascii=False))
            n = len(self.frames())
            self.tick(seconds - 10, manual=True)
            self.tick(9, recover=True)
            self.assertEqual(len(self.frames()), n)
            self.now += 1
        self.assertEqual(self.tick()["codexStatus"], "正常")

    def test_official_network_failure_restart(self):
        self.tick()
        failure = json.dumps({"code": -32603, "message":
            "failed to fetch codex rate limits: error sending request for url (https://secret) body 429"})
        out = self.tick(300, failure)
        self.assertEqual(out["codexStatus"], "暂时离线")
        self.assertIn("95%", out["columns"][0]["value"])
        self.assertFalse(out["alerts"])
        cfg = self.ctx.get_config
        self.ctx = report.WorkerContext()
        self.ctx.get_config = cfg
        out = self.tick(299)
        self.assertEqual(out["codexStatus"], "暂时离线")
        self.assertEqual(out["columns"][0]["value"], "--")
        self.assertEqual(len(self.frames()), 6)
        self.assertEqual(self.tick(1)["codexStatus"], "正常")
        self.assertEqual(len(self.frames()), 9)

    def test_unlock_due_sources(self):
        self.cfg["agy"] = {"enabled": True}
        with patch.object(report, "fetch_agy", side_effect=lambda: {"ts": self.now, "buckets": []}) as agy:
            self.tick()
            self.permit.unlink()
            self.now += 300
            self.permit.touch()
            self.tick()
            self.tick()
            self.assertEqual(agy.call_count, 2)
            self.assertEqual(len(self.frames()), 6)

    def test_status_and_sampling(self):
        with patch.object(report, "record_histories", wraps=report.record_histories) as history:
            out = self.tick()
            self.assertTrue(out["alerts"])
            self.assertIn("codex", history.call_args[0][1])
            self.tick(60)
            self.assertNotIn("codex", history.call_args[0][1])
            out = self.tick(86400, "offline")
            self.assertFalse(out["alerts"])
            self.assertNotIn("codex", history.call_args[0][1])
            notes = [r.get("title", "") for r in out["menu"]]
            self.assertTrue(any("暂时离线 · 快照于 " in n and "/" in n for n in notes))
        self.ctx.codex_ts = None
        out = self.tick(300, 429)
        self.assertEqual(out["columns"][0]["value"], "--")
        self.assertEqual(out["codexStatus"], "请求受限，稍后自动重试")
        self.assertNotIn("快照于", json.dumps(out, ensure_ascii=False))

    def test_redaction(self):
        for msg in ("body GET https://secret failed: 401", "GET secret failed: 4290",
                    "failed to fetch codex rate limits: body GET https://secret failed: 429"):
            with self.assertRaises(report.CodexRejected):
                report.raise_codex_error({"code": -32603, "message": msg})
        with self.assertRaises(report.HttpStatusError):
            report.raise_codex_error({"code": -32603, "data": {"status": 429}, "message": "GET secret failed: 401"})

    def test_bad_frames_and_offline(self):
        # 首次失败按周期退避，连续失败从首周期起翻倍；退避内不重发。
        for mode, gap in (("bad", 301), ("long", 301), ("offline", 301)):
            self.assertEqual(self.tick(gap, mode)["codexStatus"], "暂时离线")
            n = len(self.frames())
            self.assertEqual(n, {"bad": 1, "long": 2, "offline": 3}[mode])
            self.tick(299)
            self.assertEqual(len(self.frames()), n)
        n = len(self.frames())
        self.tick(900)  # 第三次失败退避 1200 秒，累计 1199 秒仍不重发。
        self.assertEqual(len(self.frames()), n)
        self.assertEqual(self.tick(1)["codexStatus"], "正常")
        self.assertEqual(len(self.frames()), n + 3)

    def test_locked_and_fallback(self):
        report.save_state({"codex": {"primaryPct": 91, "ts": self.now}})
        self.permit.unlink()
        self.assertEqual(self.tick()["columns"][0]["value"], "--")
        self.tick(600)
        self.assertFalse(self.frames())
        self.permit.touch()
        self.tick(1, "lock")
        self.assertEqual(len(self.frames()), 1)
        self.permit.touch()
        self.tick(300)
        self.tick(600, manual=True, permit=False)
        self.assertEqual(len(self.frames()), 4)

    def test_timeout_tree(self):
        with patch.object(report, "_CODEX_TIMEOUT_DEFAULT", 0.6):
            self.assertEqual(self.tick(mode="hang")["codexStatus"], "刷新超时")
        self.tick(299)
        self.assertEqual(len(self.frames()), 1)
        self.check_tree()

    def check_tree(self):
        for pid in (self.root / "pids").read_text().split():
            for _ in range(50):
                try:
                    os.kill(int(pid), 0)
                except ProcessLookupError:
                    break
                time.sleep(.02)
            else:
                self.fail("surviving process " + pid)

    def test_worker_term(self):
        (self.root / "mode").write_text("hang")
        (self.root / "config.json").write_text(json.dumps(self.cfg))
        lib = self.root / "lib"
        lib.mkdir()
        for name in ("report.py", "notify.py"):
            (lib / name).write_bytes(Path(report.__file__).with_name(name).read_bytes())
        with subprocess.Popen([sys.executable, str(lib / "report.py"), "--worker"], stdin=subprocess.PIPE, text=True) as proc:
            proc.stdin.write(json.dumps({"cmd": "refresh", "codexPermit": str(self.permit)}) + "\n")
            proc.stdin.flush()
            for _ in range(100):
                if (self.root / "pids").exists():
                    break
                time.sleep(.02)
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=3)
        self.check_tree()

    def test_reset_refill_floor_alignment_and_failure_retention(self):
        self.cfg["display"] = {"cacheSeconds": {"fetch": 600}}
        self.tick()
        t0 = self.now
        state = report.load_state()
        self.assertTrue(state["guardrails"]["codex"].get("hadSuccess"))
        self.assertNotIn("resetRefreshedAt", state["guardrails"]["codex"])

        # TTL 到期但窗口将在 90s 内重置且缓存活跃：连续 2 个 tick 顺延，reset+30s 后首个 tick 抓取
        state["codex"]["primaryResetsAt"] = t0 + 690
        report.save_state(state)
        n0 = len(self.frames())
        self.tick(600)
        self.assertEqual(len(self.frames()), n0, "first near-reset tick should defer")
        self.tick(60)
        self.assertEqual(len(self.frames()), n0, "second near-reset tick should defer")
        self.tick(60)
        self.assertEqual(len(self.frames()), n0 + 3)
        st = report.load_state()
        self.assertEqual(st["guardrails"]["codex"]["resetRefreshedAt"], t0 + 690)
        self.assertTrue(st["guardrails"]["codex"]["hadSuccess"])

        # 300s 硬下限：即使窗口已过重置点 30s，距上次尝试不足 300s 仍拦截
        t1 = self.now
        state = report.load_state()
        state["guardrails"]["codex"].pop("resetRefreshedAt", None)
        state["codex"]["primaryResetsAt"] = t1 + 100
        report.save_state(state)
        n1 = len(self.frames())
        self.tick(130)
        self.assertEqual(len(self.frames()), n1, "300s floor must block early reset refill")
        self.tick(190)
        self.assertEqual(len(self.frames()), n1 + 3)
        self.assertEqual(report.load_state()["guardrails"]["codex"]["resetRefreshedAt"], t1 + 100)

        # 上游失败仍保留 resetRefreshedAt，防同一重置点死循环
        t2 = self.now
        state = report.load_state()
        state["codex"]["primaryResetsAt"] = t2 + 400
        report.save_state(state)
        n2 = len(self.frames())
        self.tick(430, mode="offline")
        st = report.load_state()
        self.assertEqual(st["guardrails"]["codex"]["resetRefreshedAt"], t2 + 400)
        self.assertTrue(st["guardrails"]["codex"]["hadSuccess"])
        self.assertIn("failure", st["guardrails"]["codex"])
        self.assertGreater(len(self.frames()), n2)
        n3 = len(self.frames())
        self.tick(60)
        self.assertEqual(len(self.frames()), n3)
        self.assertEqual(report.load_state()["guardrails"]["codex"]["resetRefreshedAt"], t2 + 400)

    def test_reset_refresh_rolls_back_when_revoked_mid_fetch(self):
        self.cfg["display"] = {"cacheSeconds": {"fetch": 600}}
        self.tick()
        t0 = self.now
        state = report.load_state()
        state["codex"]["primaryResetsAt"] = t0 + 10
        report.save_state(state)
        n0 = len(self.frames())
        self.tick(310, mode="lock")
        self.assertEqual(len(self.frames()), n0 + 1)
        st = report.load_state()
        self.assertNotIn("resetRefreshedAt", st["guardrails"]["codex"])
        self.assertEqual(st["guardrails"]["codex"].get("attempt"), t0)

    def test_had_success_marks_successful_sampling_and_survives_auth_pause(self):
        self.tick()
        state = report.load_state()
        self.assertTrue(state["guardrails"]["codex"].get("hadSuccess"))
        out = self.tick(900, 401)
        self.assertEqual(out["columns"][0]["value"], "--")
        state = report.load_state()
        self.assertNotIn("codex", state)
        self.assertIn("paused", state["guardrails"]["codex"])
        self.assertTrue(state["guardrails"]["codex"].get("hadSuccess"))


def run():
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(CodexTest)
    assert unittest.TextTestRunner().run(suite).wasSuccessful()
