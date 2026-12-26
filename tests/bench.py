#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Reproducible performance benchmarks for Wane's optimized hot paths."""

import json
import os
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
import report


def _ms(sec):
    return sec * 1000.0


def bench_codex_incremental():
    with tempfile.TemporaryDirectory() as td:
        filler = json.dumps({"type": "response_item", "payload": {"text": "x" * 4000}}) + "\n"
        rl = json.dumps({
            "timestamp": "2026-12-26T09:00:00Z",
            "payload": {"rate_limits": {"limit_id": "codex", "primary": {"used_percent": 42, "resets_at": 1_800_000_000}, "secondary": {"used_percent": 15, "resets_at": 1_800_500_000}}},
        }) + "\n"
        files = []
        for i in range(30):
            p = os.path.join(td, "rollout-%02d.jsonl" % i)
            with open(p, "w", encoding="utf-8") as f:
                for _ in range(500):
                    f.write(filler)
                f.write(rl)
            files.append((1_700_000_000.0 + i, p))
        files.sort(reverse=True)

        t0 = time.perf_counter()
        report.newest_codex_limits(files)
        cold_full_ms = _ms(time.perf_counter() - t0)

        index = {}
        report.newest_codex_limits(files, index=index)
        runs = 20
        t0 = time.perf_counter()
        for _ in range(runs):
            report.newest_codex_limits(files, index=index)
        warm_hit_ms = _ms(time.perf_counter() - t0) / runs

        # Append one new turn to newest file
        with open(files[0][1], "a", encoding="utf-8") as f:
            f.write(json.dumps({
                "timestamp": "2026-12-26T09:05:00Z",
                "payload": {"rate_limits": {"limit_id": "codex", "primary": {"used_percent": 55, "resets_at": 1_800_000_000}}},
            }) + "\n")
        t0 = time.perf_counter()
        merged, _ = report.newest_codex_limits(files, index=index)
        append_inc_ms = _ms(time.perf_counter() - t0)
        assert merged["primary"]["used_percent"] == 55
        return cold_full_ms, warm_hit_ms, append_inc_ms


def bench_worker_vs_oneshot():
    py = sys.executable
    report_py = os.path.join(ROOT, "lib", "report.py")
    notify_py = os.path.join(ROOT, "lib", "notify.py")

    # 1) Cold one-shot notify --plan-notifications vs warm worker plan-notifications
    req = json.dumps({"cmd": "plan-notifications", "alerts": [], "ledger": {"sent": {}}, "enabled": True, "now": 100})
    t0 = time.perf_counter()
    for _ in range(5):
        subprocess.run([py, "-B", notify_py, "--plan-notifications"], input=req, text=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    oneshot_notify_ms = _ms(time.perf_counter() - t0) / 5

    # 2) Cold one-shot report import/dispatch vs warm worker round-trip
    t0 = time.perf_counter()
    for _ in range(5):
        subprocess.run([py, "-B", "-c", "import sys; sys.path.insert(0, %r); import report" % os.path.join(ROOT, "lib")], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True)
    cold_import_ms = _ms(time.perf_counter() - t0) / 5

    proc = subprocess.Popen([py, "-B", report_py, "--worker"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    try:
        # Warmup
        proc.stdin.write('{"cmd":"ping"}\n')
        proc.stdin.flush()
        assert json.loads(proc.stdout.readline()) == {"ok": True}

        rounds = 50
        t0 = time.perf_counter()
        for _ in range(rounds):
            proc.stdin.write(req + "\n")
            proc.stdin.flush()
            out = json.loads(proc.stdout.readline())
            assert out["ok"] is True
        worker_notify_ms = _ms(time.perf_counter() - t0) / rounds
    finally:
        proc.stdin.close()
        proc.wait(timeout=5)

    return cold_import_ms, oneshot_notify_ms, worker_notify_ms


def bench_selftests():
    py = sys.executable
    out = {}
    for name, rel in (("report", "lib/report.py"), ("notify", "lib/notify.py"), ("release_check", "lib/release_check.py")):
        t0 = time.perf_counter()
        subprocess.run([py, "-B", os.path.join(ROOT, rel), "--self-test"], stdout=subprocess.DEVNULL, check=True)
        out[name] = _ms(time.perf_counter() - t0)
    return out


def main():
    cold_codex, warm_codex, inc_codex = bench_codex_incremental()
    cold_import, oneshot_notify, worker_notify = bench_worker_vs_oneshot()
    tests = bench_selftests()

    print("=== Wane Benchmark Results ===")
    print("Codex 60MB scan (30 x 2MB): cold=%.2f ms | warm_hit=%.3f ms (%.1fx) | append_1_turn=%.3f ms (%.1fx)"
          % (cold_codex, warm_codex, cold_codex / max(warm_codex, 1e-6), inc_codex, cold_codex / max(inc_codex, 1e-6)))
    print("Notify plan dispatch: one-shot=%.2f ms | warm_worker=%.3f ms (%.1fx)"
          % (oneshot_notify, worker_notify, oneshot_notify / max(worker_notify, 1e-6)))
    print("Python import report.py (-B): %.2f ms (before refactor: ~33.5 ms)" % cold_import)
    print("Self-tests: report=%.1f ms | notify=%.1f ms (before: ~6556 ms, %.1fx) | release_check=%.1f ms"
          % (tests["report"], tests["notify"], 6556.0 / max(tests["notify"], 1e-6), tests["release_check"]))


if __name__ == "__main__":
    main()
