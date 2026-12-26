#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Property tests & exhaustive fault-injection verification for lib/release_check.py.

Covers historical bugs cad4510, eb940e6, 16a458c, 2625bcc, plus counterexample
CE3 (Unicode non-ASCII digit crash in parse_version / is_newer).
"""

import hashlib
import io
import os
import shutil
import stat
import sys
import tempfile
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "lib"))
sys.path.insert(0, os.path.join(ROOT, "tests"))

import release_check as rc
from pbt import Gen, check_exhaustive, forall


def _gen_semver_str():
    def gen(rng):
        prefix = rng.choice(["", "v", "V"])
        major, minor, patch = rng.randint(0, 12), rng.randint(0, 12), rng.randint(0, 12)
        base = "%s%d.%d.%d" % (prefix, major, minor, patch)
        if rng.random() < 0.45:
            parts = [rng.choice(["0", "1", "2", "10", "alpha", "beta", "rc", "a-1"]) for _ in range(rng.randint(1, 3))]
            base += "-" + ".".join(parts)
        if rng.random() < 0.25:
            base += "+build.%d" % rng.randint(1, 9)
        return base
    return gen


def _write_tree(root, marker):
    binary = os.path.join(root, rc.APP_DIR, "Contents", "MacOS")
    os.makedirs(binary, exist_ok=True)
    os.makedirs(os.path.join(root, "lib"), exist_ok=True)
    with open(os.path.join(binary, "wane"), "wb") as f:
        f.write(marker)
    with open(os.path.join(root, "quota.1m.sh"), "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\n")
    with open(os.path.join(root, "lib", "report.py"), "w", encoding="utf-8") as f:
        f.write("# %s\n" % marker.decode("ascii", "replace"))
    with open(os.path.join(root, "config.json"), "w", encoding="utf-8") as f:
        f.write('{"from":"pkg"}\n')


def _zip_bytes(entries):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            info.external_attr = mode << 16
            zf.writestr(info, data)
    return buf.getvalue()


def _snapshot_tree(root):
    snap = {}
    for cur, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            full = os.path.join(cur, name)
            rel = os.path.relpath(full, root)
            with open(full, "rb") as f:
                snap[rel] = f.read()
    return snap


def run_all():
    # --- P1 (CE3): parse_version totality & no crash on arbitrary Unicode ---
    alphabet = "vV0123456789.-+ab²³١٠\n\t /\\"
    @forall("parse_version_totality", Gen.text(alphabet, 0, 28), trials=400)
    def _(raw):
        parsed = rc.parse_version(raw)
        if parsed is not None:
            assert len(parsed) == 4
            assert all(isinstance(x, int) and x >= 0 for x in parsed[:3])
            assert rc.is_newer(parsed, parsed) is False
            # Compare against canonical release without crashing
            rc.is_newer(parsed, (0, 0, 0, ()))
            rc.is_newer((0, 0, 0, ()), parsed)

    for bad in ("", "v", "1.2.3.4", "01.0.0", "1.02.0", "1.0.0-", "1.0.0-01", "v1.².0", "v1.0.0-²", "v1.١.0", None, 1):
        assert rc.parse_version(bad) is None, "should reject %r" % (bad,)

    # --- P2: is_newer is a strict weak ordering (irreflexive, asymmetric, transitive) ---
    @forall("semver_strict_weak_order", _gen_semver_str(), _gen_semver_str(), _gen_semver_str(), trials=300)
    def _(s1, s2, s3):
        a, b, c = rc.parse_version(s1), rc.parse_version(s2), rc.parse_version(s3)
        assert a is not None and b is not None and c is not None
        assert not rc.is_newer(a, a)
        if rc.is_newer(a, b):
            assert not rc.is_newer(b, a)
        if rc.is_newer(a, b) and rc.is_newer(b, c):
            assert rc.is_newer(a, c)
        # Incomparability equivalence: neither a>b nor b>a implies equal tuples
        if not rc.is_newer(a, b) and not rc.is_newer(b, a):
            assert a == b

    # --- P3: interpret security invariants (no draft/prerelease/foreign html_url/foreign asset) ---
    @forall(
        "interpret_security_contract",
        Gen.bools(),
        Gen.bools(),
        Gen.one_of(["https://evil.example/x", "https://github.com/sanjings/wane/releases/download/v9.9.9/Wane-9.9.9-macos.zip"]),
        trials=120,
    )
    def _(draft, pre, asset_url):
        doc = {
            "tag_name": "v9.9.9",
            "draft": draft,
            "prerelease": pre,
            "html_url": "https://evil.example/phish",
            "assets": [
                {"name": "Wane-9.9.9-macos.zip", "browser_download_url": asset_url},
                {"name": "Wane-9.9.9-macos.zip.sha256", "browser_download_url": asset_url + ".sha256"},
            ],
        }
        res = rc.interpret(doc, "0.1.0")
        if draft or pre:
            assert res == {"update": False}
        else:
            assert res["update"] is True
            assert res["url"] == "https://github.com/sanjings/wane/releases/tag/v9.9.9"
            if asset_url.startswith("https://evil"):
                assert "zip" not in res and "sha256" not in res
            else:
                assert res["zip"] == asset_url and res["sha256"] == asset_url + ".sha256"

    # --- P4: parse_sha256 rejects wrong filename / bad hex / multiline ---
    @forall("parse_sha256_strict", Gen.text("0123456789abcdefABCDEFg \n#*Wane-1.0.0-macos.zip", 0, 90), trials=200)
    def _(raw):
        digest = rc.parse_sha256(raw, "Wane-1.0.0-macos.zip")
        if digest is not None:
            assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest)

    # --- P5: zip safety (path traversal, absolute path, symlink always rejected) ---
    for evil_name, mode in [("../escape.txt", 0o644), ("/abs.txt", 0o644), ("Wane-1.0.0-macos/link", stat.S_IFLNK | 0o777)]:
        with tempfile.TemporaryDirectory() as td:
            zp = os.path.join(td, "Wane-1.0.0-macos.zip")
            raw = _zip_bytes([(evil_name, b"x", mode)])
            with open(zp, "wb") as f:
                f.write(raw)
            sha = "%s  Wane-1.0.0-macos.zip\n" % hashlib.sha256(raw).hexdigest()
            try:
                rc.stage_archive(zp, sha)
                raise AssertionError("accepted evil zip entry: %s" % evil_name)
            except rc.UpdateError:
                pass

    # --- P6 (cad4510, eb940e6, 16a458c): Exhaustive fault-injection on apply_update/_restore ---
    states_checked = _exhaustive_apply_update_model_check()

    # --- P7 (2625bcc): AppleScript recovery dialog passes arbitrary paths via fixed argv only ---
    @forall(
        "recovery_dialog_no_script_injection",
        Gen.text('abc/"\'\\\n`$();{}中文 ', 1, 28),
        Gen.text('err"\'\\\n`$()', 0, 24),
        trials=80,
    )
    def _(weird_path, weird_err):
        captured = []
        orig_run = rc.subprocess.run
        class FakeDone:
            returncode = 0
        def fake_run(argv, **kwargs):
            captured.append(argv)
            return FakeDone()
        rc.subprocess.run = fake_run
        try:
            ok = rc.show_recovery_dialog(weird_path, weird_path + ".bak", weird_path + ".txt", weird_err, [weird_err])
        finally:
            rc.subprocess.run = orig_run
        assert ok is True and len(captured) == 1
        argv = captured[0]
        assert argv[0] == "/usr/bin/osascript" and argv[1] == "-e"
        assert argv[2] == rc._RECOVERY_DIALOG_SCRIPT  # script text never interpolated!
        assert len(argv) == 5 and weird_path in argv[3]

    # --- P8: stage_archive valid happy path + bad digest rejection ---
    with tempfile.TemporaryDirectory() as td:
        folder = "Wane-9.9.9-macos"
        raw = _zip_bytes([
            (folder + "/Wane.app/Contents/MacOS/wane", b"binary", 0o755),
            (folder + "/quota.1m.sh", b"#!/bin/sh\n", 0o755),
            (folder + "/lib/report.py", b"# ok\n", 0o644),
            (folder + "/config.json", b"{}\n", 0o644),
        ])
        zp = os.path.join(td, "Wane-9.9.9-macos.zip")
        with open(zp, "wb") as f:
            f.write(raw)
        digest = hashlib.sha256(raw).hexdigest()
        staged = rc.stage_archive(zp, "%s  Wane-9.9.9-macos.zip\n" % digest)
        try:
            assert rc.valid_layout(staged)
        finally:
            rc.cleanup_stage(staged)
        try:
            rc.stage_archive(zp, "%s  Wane-9.9.9-macos.zip\n" % ("0" * 64))
            raise AssertionError("accepted mismatched sha256")
        except rc.UpdateError:
            pass

    # --- P9: apply_cli rollback relaunch & 60s wait timeout regression ---
    _check_apply_cli_relaunch_semantics()

    sys.stdout.write("release_check self-test ok (fault-matrix=%d states)\n" % states_checked)
    return 0


def _check_apply_cli_relaunch_semantics():
    """Verify --wait-pid <pid> --relaunch waits 60s, relaunches old app on clean rollback,
    and suppresses relaunch + invokes recovery dialog on incomplete rollback."""
    for mode in ("success", "clean_rollback", "incomplete_rollback"):
        events = []
        orig = (rc.detach, rc.wait_until_dead, rc.apply_update, rc.relaunch_app, rc._invoke_recovery_dialog, rc.cleanup_stage)
        rc.detach = lambda: events.append("detach")
        rc.wait_until_dead = lambda pid, timeout: (events.append(("wait", pid, timeout)) or True)
        rc.relaunch_app = lambda inst: events.append(("relaunch", inst))
        rc._invoke_recovery_dialog = lambda exc, inst: events.append(("dialog", inst))
        rc.cleanup_stage = lambda st: events.append(("cleanup", st))
        if mode == "success":
            rc.apply_update = lambda inst, st: events.append(("apply", inst, st))
        elif mode == "clean_rollback":
            def fail_clean(inst, st):
                raise rc.UpdateError("替换安装文件失败，已恢复原来的文件。")
            rc.apply_update = fail_clean
        else:
            def fail_incomplete(inst, st):
                err = rc.UpdateError("回退不完整")
                err.rollback_incomplete = True
                err.backup_path = "/tmp/bak"
                raise err
            rc.apply_update = fail_incomplete
        try:
            code = rc.apply_cli(["/inst", "/staged", "--wait-pid", "12345", "--relaunch"])
        finally:
            rc.detach, rc.wait_until_dead, rc.apply_update, rc.relaunch_app, rc._invoke_recovery_dialog, rc.cleanup_stage = orig

        assert ("wait", "12345", 60) in events, "wait_until_dead must use 60s timeout: %r" % (events,)
        assert ("cleanup", "/staged") in events
        if mode == "success":
            assert code == 0 and ("relaunch", "/inst") in events and ("dialog", "/inst") not in events
        elif mode == "clean_rollback":
            assert code == 1 and ("relaunch", "/inst") in events, "clean rollback must relaunch old app: %r" % (events,)
            assert ("dialog", "/inst") not in events
        else:
            assert code == 1 and ("relaunch", "/inst") not in events, "incomplete rollback must NOT relaunch: %r" % (events,)
            assert ("dialog", "/inst") in events


def _exhaustive_apply_update_model_check():
    """Exhaustively inject copy failure at every step + optional restore failure."""
    # Staged has 4 non-preserved items (INSTALL.txt=new, Wane.app=existing, lib=existing, quota.1m.sh=existing)
    # Test: fail_at in {none, 0, 1, 2, 3} x restore_fail in {False, True} x has_config in {False, True}
    def check_case(fail_step, restore_fail, has_config):
        with tempfile.TemporaryDirectory() as td:
            install = os.path.join(td, "install")
            staged = os.path.join(td, "staged")
            _write_tree(install, b"OLD")
            _write_tree(staged, b"NEW")
            with open(os.path.join(staged, "INSTALL.txt"), "w", encoding="utf-8") as f:
                f.write("new-note\n")
            os.makedirs(os.path.join(install, "cache"), exist_ok=True)
            with open(os.path.join(install, "cache", "state.json"), "w", encoding="utf-8") as f:
                f.write('{"keep":1}\n')
            if has_config:
                with open(os.path.join(install, "config.json"), "w", encoding="utf-8") as f:
                    f.write('{"user":true}\n')
            else:
                os.remove(os.path.join(install, "config.json"))
            before = _snapshot_tree(install)

            orig_copy2 = shutil.copy2
            orig_copytree = shutil.copytree
            orig_move = shutil.move
            step_counter = [0]

            def guarded_copy(fn):
                def wrapper(src, dst, *a, **kw):
                    idx = step_counter[0]
                    step_counter[0] += 1
                    if fail_step is not None and idx == fail_step:
                        raise OSError("injected copy error at %d" % idx)
                    return fn(src, dst, *a, **kw)
                return wrapper

            restore_hit = [False]
            def guarded_move(src, dst, *a, **kw):
                if restore_fail and os.path.basename(os.path.dirname(src)).startswith("quota-update-backup-"):
                    if not restore_hit[0]:
                        restore_hit[0] = True
                        raise OSError("injected restore error")
                return orig_move(src, dst, *a, **kw)

            shutil.copy2 = guarded_copy(orig_copy2)
            shutil.copytree = guarded_copy(orig_copytree)
            shutil.move = guarded_move
            try:
                if fail_step is None:
                    rc.apply_update(install, staged)
                    after = _snapshot_tree(install)
                    assert after["Wane.app/Contents/MacOS/wane"] == b"NEW"
                    assert after["cache/state.json"] == b'{"keep":1}\n'
                    if has_config:
                        assert after["config.json"] == b'{"user":true}\n'
                    else:
                        assert after["config.json"] == b'{"from":"pkg"}\n'
                else:
                    raised = None
                    try:
                        rc.apply_update(install, staged)
                    except rc.UpdateError as exc:
                        raised = exc
                    assert raised is not None, "expected UpdateError"
                    if getattr(raised, "rollback_incomplete", False):
                        # Invariant: backup directory exists & recovery note written
                        backup = getattr(raised, "backup_path", None)
                        note = getattr(raised, "recovery_note_path", None)
                        assert backup and os.path.isdir(backup)
                        assert note and os.path.isfile(note)
                        shutil.rmtree(backup, ignore_errors=True)
                    else:
                        # Invariant: exact byte-for-byte rollback to before state
                        assert _snapshot_tree(install) == before
            finally:
                shutil.copy2 = orig_copy2
                shutil.copytree = orig_copytree
                shutil.move = orig_move

    return check_exhaustive(
        "apply_update_fault_matrix",
        [[None, 0, 1, 2, 3], [False, True], [False, True]],
        check_case,
    )


if __name__ == "__main__":
    sys.exit(run_all())
