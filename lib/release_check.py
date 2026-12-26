#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""对比 GitHub 最新正式 Release，下载、SHA-256 校验并原子替换安装目录。"""

import hashlib
import hmac
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

REPO = "sanjings/wane"
API_URL = "https://api.github.com/repos/%s/releases/latest" % REPO
MAX_BODY = 256 * 1024
TIMEOUT_SECONDS = 8
DOWNLOAD_TIMEOUT = 60
MAX_ZIP = 64 * 1024 * 1024
MAX_SHA = 4096
APP_DIR = "Wane.app"
RECOVERY_NOTE_SUFFIX = "-更新失败-恢复说明.txt"
_DOWNLOAD_HOSTS = frozenset((
    "github.com",
    "release-assets.githubusercontent.com",
    "objects.githubusercontent.com",
    "github-releases.githubusercontent.com",
    "objects-origin.githubusercontent.com",
))
_DOWNLOAD_PREFIX = "/sanjings/wane/releases/download/"
_PRESERVE = frozenset(("config.json", "cache"))
_MACHO = (b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe", b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe", b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca")
_TAG_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._+-")
_HEX = frozenset("0123456789abcdef")

_RECOVERY_DIALOG_SCRIPT = (
    "on run argv\n"
    "    set dialogText to item 1 of argv\n"
    "    set dialogTitle to item 2 of argv\n"
    '    display dialog dialogText with title dialogTitle buttons {"好"} default button "好"\n'
    "end run\n"
)


class UpdateError(Exception):
    """给用户展示的中文失败说明。"""


def _ascii_digits(text):
    return bool(text) and text.isascii() and text.isdigit()


def _pre_ok(part):
    if not part or len(part) > 20:
        return False
    if not all(ch.isascii() and (ch.isalnum() or ch == "-") for ch in part):
        return False
    return not (_ascii_digits(part) and len(part) > 1 and part.startswith("0"))


def parse_version(raw):
    """解析 SemVer（v 前缀、预发布与 +build）；全定义不抛错，非法返回 None。"""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or len(text) > 64:
        return None
    if text[0] in ("v", "V"):
        text = text[1:]
    plus = text.find("+")
    if plus != -1:
        text = text[:plus]
    if not text:
        return None
    if "-" in text:
        core, pre = text.split("-", 1)
        pre_parts = pre.split(".")
        if any(not _pre_ok(p) for p in pre_parts):
            return None
    else:
        core, pre_parts = text, []
    numbers = core.split(".")
    if not 1 <= len(numbers) <= 3:
        return None
    parsed = []
    for part in numbers:
        if not _ascii_digits(part) or (len(part) > 1 and part.startswith("0")):
            return None
        parsed.append(int(part))
    while len(parsed) < 3:
        parsed.append(0)
    return (parsed[0], parsed[1], parsed[2], tuple(pre_parts))


def _identifier_key(part):
    return (0, int(part)) if _ascii_digits(part) else (1, part)


def is_newer(remote, current):
    """SemVer 严格弱序比较：remote > current。"""
    if remote[:3] != current[:3]:
        return remote[:3] > current[:3]
    rpre, cpre = remote[3], current[3]
    if not rpre and not cpre:
        return False
    if not rpre:
        return True
    if not cpre:
        return False
    for left, right in zip(rpre, cpre):
        if left != right:
            return _identifier_key(left) > _identifier_key(right)
    return len(rpre) > len(cpre)


def _safe_token(text, limit):
    return isinstance(text, str) and 1 <= len(text) <= limit and ".." not in text and all(ch in _TAG_ALPHABET for ch in text)


def safe_tag(tag):
    return _safe_token(tag, 41)


def release_page(tag):
    return "https://github.com/%s/releases/tag/%s" % (REPO, urllib.parse.quote(tag, safe=""))


def zip_filename(tag):
    if not safe_tag(tag):
        return None
    ver = tag[1:] if tag[:1] in ("v", "V") else tag
    return ("Wane-%s-macos.zip" % ver) if (ver and safe_tag(ver)) else None


def parse_asset_url(url):
    if not isinstance(url, str) or len(url) > 512:
        return None
    parts = urllib.parse.urlparse(url)
    if (parts.scheme != "https" or parts.hostname != "github.com"
            or parts.username or parts.password or parts.port not in (None, 443)
            or parts.query or parts.fragment):
        return None
    path = urllib.parse.unquote(parts.path)
    if not path.startswith(_DOWNLOAD_PREFIX):
        return None
    rest = path[len(_DOWNLOAD_PREFIX):]
    if rest.count("/") != 1:
        return None
    tag, name = rest.split("/", 1)
    return (tag, name) if (safe_tag(tag) and _safe_token(name, 96)) else None


def package_urls(document, tag):
    expected = zip_filename(tag)
    assets = document.get("assets") if isinstance(document, dict) else None
    if expected is None or not isinstance(assets, list):
        return None
    found = {}
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name, url = asset.get("name"), asset.get("browser_download_url")
        if name == expected:
            found["zip"] = url
        elif name == expected + ".sha256":
            found["sha256"] = url
    zip_url, sha_url = found.get("zip"), found.get("sha256")
    if (parse_asset_url(zip_url) == (tag, expected)
            and parse_asset_url(sha_url) == (tag, expected + ".sha256")):
        return zip_url, sha_url
    return None


def _check_transport(url, allowed_hosts):
    parts = urllib.parse.urlparse(url)
    host = parts.hostname
    local = host in ("127.0.0.1", "localhost")
    ok = (
        host in allowed_hosts
        and parts.scheme == ("http" if local else "https")
        and not parts.username
        and not parts.password
        and ((parts.port is not None) if local else (parts.port in (None, 443)))
    )
    if not ok:
        raise UpdateError("下载地址不被允许。没有改动当前安装。")


class _GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_hosts):
        super().__init__()
        self.allowed_hosts = allowed_hosts

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_transport(newurl, self.allowed_hosts)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(url, dest, limit, allowed_hosts, disable_proxy=False):
    _check_transport(url, allowed_hosts)
    handlers = [_GuardedRedirect(allowed_hosts)]
    if disable_proxy:
        handlers.insert(0, urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    req = urllib.request.Request(url, headers={"User-Agent": "Wane", "Accept": "*/*"})
    try:
        resp = opener.open(req, timeout=DOWNLOAD_TIMEOUT)
    except UpdateError:
        raise
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        raise UpdateError("下载失败。没有改动当前安装。")
    with resp:
        _check_transport(resp.geturl(), allowed_hosts)
        if resp.status != 200:
            raise UpdateError("下载失败（HTTP %s）。没有改动当前安装。" % resp.status)
        remaining = limit
        with open(dest, "wb") as handle:
            while True:
                chunk = resp.read(min(65536, remaining + 1))
                if not chunk:
                    break
                if len(chunk) > remaining:
                    raise UpdateError("安装包过大。没有改动当前安装。")
                remaining -= len(chunk)
                handle.write(chunk)


def parse_sha256(text, zip_name):
    if not isinstance(text, str) or "\x00" in text:
        return None
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if len(lines) != 1:
        return None
    parts = lines[0].split()
    digest = parts[0].lower()
    if len(digest) != 64 or any(ch not in _HEX for ch in digest):
        return None
    if len(parts) == 1:
        return digest
    if len(parts) != 2:
        return None
    name = parts[1][1:] if parts[1].startswith("*") else parts[1]
    return digest if name == zip_name else None


def assert_zip_members(zip_path):
    try:
        archive = zipfile.ZipFile(zip_path)
    except zipfile.BadZipFile:
        raise UpdateError("解压失败。没有改动当前安装。")
    with archive:
        for info in archive.infolist():
            name = info.filename.replace("\\", "/")
            parts = [p for p in name.split("/") if p not in ("", ".")]
            if not name or name.startswith("/") or any(p == ".." for p in parts):
                raise UpdateError("安装包路径异常。没有改动当前安装。")
            if ((info.external_attr >> 16) & 0o170000) == 0o120000:
                raise UpdateError("安装包含有链接，已拒绝。没有改动当前安装。")


def extract_zip(zip_path, dest):
    if os.path.exists("/usr/bin/ditto"):
        res = subprocess.run(["/usr/bin/ditto", "-x", "-k", zip_path, dest], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if res.returncode != 0:
            raise UpdateError("解压失败。没有改动当前安装。")
        return
    with zipfile.ZipFile(zip_path) as archive:
        archive.extractall(dest)
        for info in archive.infolist():
            unix = (info.external_attr >> 16) & 0o7777
            target = os.path.join(dest, info.filename)
            if not info.is_dir() and unix and os.path.isfile(target) and not os.path.islink(target):
                os.chmod(target, stat.S_IMODE(unix))


def assert_contained(dest):
    root = os.path.realpath(dest)
    for cur, dirs, files in os.walk(root):
        for name in dirs + files:
            path = os.path.join(cur, name)
            if os.path.islink(path):
                raise UpdateError("安装包含有链接，已拒绝。没有改动当前安装。")
            real = os.path.realpath(path)
            if real != root and not real.startswith(root + os.sep):
                raise UpdateError("安装包路径异常。没有改动当前安装。")


def valid_layout(root):
    return (
        os.path.isfile(os.path.join(root, APP_DIR, "Contents", "MacOS", "wane"))
        and os.path.isfile(os.path.join(root, "quota.1m.sh"))
        and os.path.isfile(os.path.join(root, "lib", "report.py"))
    )


def locate_root(dest):
    names = [n for n in os.listdir(dest) if n != "__MACOSX" and not n.startswith(".")]
    if len(names) == 1:
        only = os.path.join(dest, names[0])
        if os.path.isdir(only) and not os.path.islink(only) and valid_layout(only):
            return only
    if valid_layout(dest):
        return dest
    raise UpdateError("安装包内容不完整。没有改动当前安装。")


def verify_signature(root):
    if not os.path.exists("/usr/bin/codesign"):
        return
    with open(os.path.join(root, APP_DIR, "Contents", "MacOS", "wane"), "rb") as handle:
        if handle.read(4) not in _MACHO:
            raise UpdateError("安装包内容不完整。没有改动当前安装。")
    res = subprocess.run(
        ["/usr/bin/codesign", "--verify", "--deep", "--strict", os.path.join(root, APP_DIR)],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    if res.returncode != 0:
        raise UpdateError("安装包签名校验没有通过。没有改动当前安装。")


def stage_archive(zip_path, sha_text):
    expected = parse_sha256(sha_text, os.path.basename(zip_path))
    if expected is None:
        raise UpdateError("校验文件无法读取。没有改动当前安装。")
    digest = hashlib.sha256()
    with open(zip_path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    if not hmac.compare_digest(digest.hexdigest(), expected):
        raise UpdateError("校验和不匹配。没有改动当前安装。")
    unpack = tempfile.mkdtemp(prefix="quota-unpack-")
    parent = None
    try:
        assert_zip_members(zip_path)
        extract_zip(zip_path, unpack)
        assert_contained(unpack)
        root = locate_root(unpack)
        parent = tempfile.mkdtemp(prefix="quota-staged-")
        staged = os.path.join(parent, os.path.basename(root))
        shutil.move(root, staged)
        return staged
    except UpdateError:
        if parent:
            shutil.rmtree(parent, ignore_errors=True)
        raise
    except Exception:
        if parent:
            shutil.rmtree(parent, ignore_errors=True)
        raise UpdateError("解压失败。没有改动当前安装。")
    finally:
        shutil.rmtree(unpack, ignore_errors=True)


def stage_release(zip_url, sha_url):
    p_zip, p_sha = parse_asset_url(zip_url), parse_asset_url(sha_url)
    if not p_zip or not p_sha:
        raise UpdateError("下载地址不被允许。没有改动当前安装。")
    expected = zip_filename(p_zip[0])
    if expected is None or p_zip[1] != expected or p_sha != (p_zip[0], expected + ".sha256"):
        raise UpdateError("下载地址不被允许。没有改动当前安装。")
    work = tempfile.mkdtemp(prefix="quota-update-")
    try:
        zp, sp = os.path.join(work, p_zip[1]), os.path.join(work, p_sha[1])
        download(zip_url, zp, MAX_ZIP, _DOWNLOAD_HOSTS)
        download(sha_url, sp, MAX_SHA, _DOWNLOAD_HOSTS)
        with open(sp, "r", encoding="utf-8", errors="replace") as handle:
            sha_text = handle.read(MAX_SHA + 1)
        if len(sha_text) > MAX_SHA:
            raise UpdateError("校验文件异常。没有改动当前安装。")
        staged = stage_archive(zp, sha_text)
        try:
            verify_signature(staged)
        except Exception:
            cleanup_stage(staged)
            raise
        return staged
    finally:
        shutil.rmtree(work, ignore_errors=True)


def _remove_path(path):
    if not os.path.lexists(path):
        return
    if os.path.isdir(path) and not os.path.islink(path):
        shutil.rmtree(path)
    else:
        os.remove(path)


def _restore(install, backup, entries):
    failures = []
    for kind, name in reversed(entries):
        dst = os.path.join(install, name)
        try:
            _remove_path(dst)
            if kind == "existing":
                saved = os.path.join(backup, name)
                if not os.path.lexists(saved):
                    raise OSError("备份项不存在: %s" % saved)
                shutil.move(saved, dst)
        except Exception as exc:
            failures.append("%s: %s" % (dst, exc))
    return failures


def recovery_note_path(install):
    install = os.path.realpath(install)
    parent = os.path.dirname(install)
    name = (os.path.basename(install) or "Wane") + RECOVERY_NOTE_SUFFIX
    return os.path.join(parent, name) if (parent and parent != install) else os.path.join(install, name)


def _write_recovery_note(install, backup, entries, failures, reason):
    existing = [n for k, n in entries if k == "existing"]
    added = [n for k, n in entries if k == "new"]
    body = "\n".join([
        "Wane 自动更新失败恢复说明",
        "回退不完整，原应用可能已缺失或处于部分写入状态，请勿依赖重启当前应用。",
        "",
        "安装目录：%s" % install,
        "备份目录：%s" % backup,
        "失败原因：%s" % reason,
        "回退失败：%s" % "；".join(failures),
        "",
        "本次更新涉及的原文件：%s" % ("、".join(existing) if existing else "无"),
        "本次新增或部分写入的项：%s" % ("、".join(added) if added else "无"),
        "原有 config.json 和 cache 未移动，仍保留在安装目录中。",
        "",
        "手动恢复步骤：退出 Wane → 移除部分写入文件 → 从备份目录移回原文件 → 验证后删除备份。",
    ]) + "\n"
    primary = recovery_note_path(install)
    for path in dict.fromkeys((primary, os.path.join(install, os.path.basename(primary)))):
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(body)
            return path
        except OSError:
            continue
    return None


def apply_update(install, staged):
    """原子替换安装目录（保留 config.json 与 cache）；失败完整回滚，否则留备份与恢复说明。"""
    install, staged = os.path.realpath(install), os.path.realpath(staged)
    if not os.path.isdir(install) or not os.path.isdir(staged):
        raise UpdateError("找不到安装目录。没有改动当前安装。")
    if install == staged or staged.startswith(install + os.sep) or install.startswith(staged + os.sep):
        raise UpdateError("安装路径异常。没有改动当前安装。")
    if not valid_layout(staged):
        raise UpdateError("安装包内容不完整。没有改动当前安装。")
    if not (os.path.isdir(os.path.join(install, APP_DIR)) or os.path.isfile(os.path.join(install, "quota.1m.sh"))):
        raise UpdateError("找不到当前安装目录。没有改动当前安装。")

    names = [n for n in sorted(os.listdir(staged)) if n not in _PRESERVE and not n.startswith(".")]
    try:
        backup = os.path.realpath(tempfile.mkdtemp(prefix="quota-update-backup-"))
    except OSError as exc:
        raise UpdateError("准备更新备份失败。没有改动当前安装。") from exc

    entries = []
    try:
        for name in names:
            src, dst = os.path.join(staged, name), os.path.join(install, name)
            if os.path.islink(src):
                raise UpdateError("安装包含有链接，已拒绝。没有改动当前安装。")
            if os.path.lexists(dst):
                shutil.move(dst, os.path.join(backup, name))
                entries.append(("existing", name))
            else:
                entries.append(("new", name))
            if os.path.isdir(src):
                shutil.copytree(src, dst, symlinks=True)
            else:
                shutil.copy2(src, dst)
        shipped, config_path = os.path.join(staged, "config.json"), os.path.join(install, "config.json")
        if not os.path.lexists(config_path) and os.path.isfile(shipped) and not os.path.islink(shipped):
            entries.append(("new", "config.json"))
            shutil.copy2(shipped, config_path)
    except Exception as exc:
        failures = _restore(install, backup, entries)
        if failures:
            reason = str(exc) if isinstance(exc, UpdateError) else "%s: %s" % (type(exc).__name__, exc)
            note = _write_recovery_note(install, backup, entries, failures, reason)
            msg = "替换安装文件失败，回退不完整；备份保留在 %s。失败原因：%s；回退失败：%s" % (backup, reason, "；".join(failures))
            if note:
                msg += "；恢复说明已保存到 %s" % note
            err = UpdateError(msg)
            err.rollback_incomplete = True
            err.backup_path = backup
            err.recovery_note_path = note
            err.rollback_failures = list(failures)
            err.failure_reason = reason
            raise err from exc
        shutil.rmtree(backup, ignore_errors=True)
        if isinstance(exc, UpdateError):
            raise
        raise UpdateError("替换安装文件失败，已恢复原来的文件。") from exc
    else:
        shutil.rmtree(backup, ignore_errors=True)


def cleanup_stage(staged):
    if not staged:
        return
    parent = os.path.dirname(os.path.realpath(staged))
    temp = os.path.realpath(tempfile.gettempdir())
    if os.path.basename(parent).startswith("quota-staged-") and parent.startswith(temp + os.sep):
        shutil.rmtree(parent, ignore_errors=True)


def wait_until_dead(pid, timeout):
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    deadline = time.time() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        if time.time() >= deadline:
            return False
        time.sleep(0.2)


def detach():
    pid = os.fork()
    if pid > 0:
        os.waitpid(pid, 0)
        os._exit(0)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        try:
            os.dup2(devnull, fd)
        except OSError:
            pass
    if devnull > 2:
        os.close(devnull)


def relaunch_app(install):
    app = os.path.join(install, APP_DIR)
    if not os.path.isdir(app) or not os.path.exists("/usr/bin/open"):
        return
    if os.path.exists("/usr/bin/xattr"):
        subprocess.run(["/usr/bin/xattr", "-dr", "com.apple.quarantine", app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(["/usr/bin/open", "-n", app], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def show_recovery_dialog(install, backup, note_path, reason=None, failures=None):
    try:
        lines = ["Wane 自动更新失败，回退不完整。", ""]
        if install:
            lines.extend(["安装目录：", str(install), ""])
        if backup:
            lines.extend(["唯一备份目录：", str(backup), ""])
        if note_path:
            lines.extend(["恢复说明文件：", str(note_path), "（已保存）" if os.path.isfile(str(note_path)) else "（未保存）"])
        else:
            lines.append("恢复说明文件：未生成")
        if reason:
            lines.extend(["", "失败原因：" + str(reason)])
        if failures:
            lines.extend(["", "回退失败：" + "；".join(str(item) for item in failures)])
        done = subprocess.run(
            ["/usr/bin/osascript", "-e", _RECOVERY_DIALOG_SCRIPT, "\n".join(lines), "Wane 更新失败恢复"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
        )
        return getattr(done, "returncode", 1) == 0
    except Exception:
        return False


def _invoke_recovery_dialog(exc, install):
    show_recovery_dialog(
        install,
        getattr(exc, "backup_path", None),
        getattr(exc, "recovery_note_path", None),
        getattr(exc, "failure_reason", None) or str(exc),
        getattr(exc, "rollback_failures", None),
    )


def _emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def interpret(document, current_raw):
    current = parse_version(current_raw)
    if current is None or not isinstance(document, dict):
        return None
    if document.get("draft") is True or document.get("prerelease") is True:
        return {"update": False}
    tag = document.get("tag_name")
    if not safe_tag(tag):
        return {"update": False}
    remote = parse_version(tag)
    if remote is None or not is_newer(remote, current):
        return {"update": False}
    out = {"update": True, "tag": tag, "url": release_page(tag)}
    urls = package_urls(document, tag)
    if urls:
        out["zip"], out["sha256"] = urls
    return out


def fetch_latest():
    req = urllib.request.Request(
        API_URL,
        headers={"Accept": "application/vnd.github+json", "User-Agent": "Wane"},
    )
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_SECONDS) as resp:
            if getattr(resp, "status", 200) != 200:
                return None
            raw = resp.read(MAX_BODY + 1)
    except (urllib.error.URLError, TimeoutError, ValueError, OSError):
        return None
    if len(raw) > MAX_BODY:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None


def apply_cli(args):
    relaunch = False
    wait_pid = None
    positional = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--relaunch":
            relaunch = True
        elif arg == "--wait-pid":
            i += 1
            if i >= len(args):
                return 1
            wait_pid = args[i]
        else:
            positional.append(arg)
        i += 1
    if len(positional) != 2:
        return 1
    install, staged = positional
    if wait_pid is not None:
        try:
            if int(wait_pid) <= 0:
                return 2
        except ValueError:
            return 2
        detach()
        if not wait_until_dead(wait_pid, 60):
            return 1
    try:
        apply_update(install, staged)
    except UpdateError as exc:
        if wait_pid is None:
            sys.stderr.write(str(exc) + "\n")
        incomplete = bool(getattr(exc, "rollback_incomplete", False))
        if incomplete and wait_pid is not None:
            try:
                _invoke_recovery_dialog(exc, install)
            except Exception:
                pass
        if relaunch and not incomplete:
            # 替换失败但已完整回滚时重新拉起旧版 App，避免用户退出后无应用运行。
            relaunch_app(install)
        return 1
    finally:
        cleanup_stage(staged)
    if relaunch:
        relaunch_app(install)
    return 0


_apply_cli = apply_cli


def self_test():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    tests_dir = os.path.join(root, "tests")
    if tests_dir not in sys.path:
        sys.path.insert(0, tests_dir)
    import test_release_check
    return test_release_check.run_all()


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv == ["--self-test"]:
        return self_test()
    if len(argv) == 2 and argv[0] == "--check-release":
        if parse_version(argv[1]) is None:
            _emit({"ok": False})
            return 0
        doc = fetch_latest()
        decision = interpret(doc, argv[1]) if doc is not None else None
        if decision is None:
            _emit({"ok": False})
            return 0
        out = {"ok": True, "update": decision["update"]}
        if decision["update"]:
            for k in ("tag", "url", "zip", "sha256"):
                if k in decision:
                    out[k] = decision[k]
        _emit(out)
        return 0
    if len(argv) == 3 and argv[0] == "--stage-release":
        try:
            _emit({"ok": True, "root": stage_release(argv[1], argv[2])})
        except UpdateError as exc:
            _emit({"ok": False, "error": str(exc)})
        except Exception:
            _emit({"ok": False, "error": "更新准备失败。没有改动当前安装。"})
        return 0
    if argv and argv[0] == "--apply-update":
        return _apply_cli(argv[1:])
    _emit({"ok": False})
    return 2


if __name__ == "__main__":
    sys.exit(main())
