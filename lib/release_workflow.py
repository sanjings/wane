#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Wane 手动发布流程的离线校验与辅助脚本。

仅由手动 GitHub Actions 工作流调用，不参与应用运行，也不访问 GitHub API。
工作流通过 gh api 取回数据后交这里判断，便于在本地用 fixture 覆盖正反路径。

子命令：
  build-inputs            校验构建输入格式并输出安全值
  validate-build          校验手动构建请求
  check-build-collisions  创建 Draft Release 前复核重名标签/Release
  build-notes             校验 dist 产物并生成候选 Draft Release 说明
  publish-inputs          校验发布输入格式并输出安全值
  validate-publish        校验候选 Draft Release 是否可晋升
  verify-assets           校验 zip 与 .sha256 及经批准摘要
  compare-decisions       发布前复核状态未变化
  verify-published        校验发布接口返回
"""

import argparse
import hashlib
import hmac
import json
import os
import plistlib
import re
import subprocess
import sys
import zipfile

try:
    from . import release_check
except ImportError:
    import release_check


REQUIRED_CI_CHECKS = (
    "Python, shell, and native structure",
    "Swift build and self-tests (macOS)",
)

MAIN_DISPATCH_REF = "refs/heads/main"
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_TAG_RE = re.compile(
    r"^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_MAX_SHA_FILE = 4096


class ReleaseError(Exception):
    """给工作流操作者看的一句中文。"""


def normalize_commit_sha(raw):
    if not isinstance(raw, str) or not _SHA_RE.fullmatch(raw):
        raise ReleaseError("commit_sha 必须是完整的 40 位小写十六进制 SHA")
    return raw


def normalize_sha256(raw):
    if not isinstance(raw, str) or not _SHA256_RE.fullmatch(raw):
        raise ReleaseError("sha256 必须是完整的 64 位小写十六进制摘要")
    return raw


def normalize_tag(raw):
    if not isinstance(raw, str) or raw != raw.strip():
        raise ReleaseError("tag 格式异常")
    if not _TAG_RE.fullmatch(raw) or not release_check.safe_tag(raw):
        raise ReleaseError("tag 必须是 vMAJOR.MINOR.PATCH 形式，例如 v0.4.3")
    if release_check.parse_version(raw) is None:
        raise ReleaseError("tag 不符合 SemVer 规则")
    return raw


def tag_details(raw):
    tag = normalize_tag(raw)
    parsed = release_check.parse_version(tag)
    version = "%d.%d.%d" % (parsed[0], parsed[1], parsed[2])
    zip_name = release_check.zip_filename(tag)
    if not zip_name:
        raise ReleaseError("tag 无法生成安装包文件名")
    return {
        "tag": tag,
        "version": version,
        "prerelease": bool(parsed[3]),
        "zip_name": zip_name,
        "sha_name": zip_name + ".sha256",
    }


def require_main_dispatch(dispatch_ref):
    if dispatch_ref != MAIN_DISPATCH_REF:
        raise ReleaseError("工作流必须从 main 分支手动触发（当前引用: %s）" % dispatch_ref)


def _run_git(repo, args):
    if not isinstance(repo, str) or not repo:
        raise ReleaseError("仓库路径无效")
    try:
        return subprocess.run(
            ["git", "-C", repo] + args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )
    except OSError as exc:
        raise ReleaseError("无法执行 git: %s" % exc)


def ensure_commit_on_main(repo, commit_sha, main_ref):
    sha = normalize_commit_sha(commit_sha)
    if not isinstance(main_ref, str) or not main_ref:
        raise ReleaseError("main 引用无效")
    exists = _run_git(repo, ["cat-file", "-e", sha + "^{commit}"])
    if exists.returncode != 0:
        raise ReleaseError("指定的提交不在本地仓库中: %s" % sha)
    resolved = _run_git(repo, ["rev-parse", "--verify", main_ref + "^{commit}"])
    if resolved.returncode != 0:
        raise ReleaseError("无法解析 main 引用: %s" % main_ref)
    ancestor = _run_git(repo, ["merge-base", "--is-ancestor", sha, main_ref])
    if ancestor.returncode != 0:
        raise ReleaseError("指定提交不在 main 的提交历史中: %s" % sha)


def read_plist(path):
    try:
        with open(path, "rb") as handle:
            document = plistlib.load(handle)
    except (OSError, ValueError, plistlib.InvalidFileException):
        raise ReleaseError("无法读取 Info.plist")
    if not isinstance(document, dict):
        raise ReleaseError("Info.plist 格式异常")
    return document


def validate_version_metadata(plist, details):
    short = plist.get("CFBundleShortVersionString")
    bundle = plist.get("CFBundleVersion")
    if not isinstance(short, str) or not isinstance(bundle, str):
        raise ReleaseError("Info.plist 缺少字符串版本字段")
    if short != bundle:
        raise ReleaseError(
            "Info.plist CFBundleShortVersionString=%s 与 CFBundleVersion=%s 不一致"
            % (short, bundle)
        )
    if short != details["version"]:
        raise ReleaseError(
            "Info.plist 版本 %s 与 tag %s 的版本 %s 不一致"
            % (short, details["tag"], details["version"])
        )


def _load_json(path, label):
    try:
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        raise ReleaseError("无法读取 %s: %s" % (label, path))


def _collect_list_pages(payload, label):
    if isinstance(payload, list):
        if all(isinstance(page, list) for page in payload):
            flat = []
            for page in payload:
                flat.extend(page)
            return flat
        return payload
    raise ReleaseError("%s 格式异常" % label)


def _collect_check_runs(payload):
    if isinstance(payload, dict):
        runs = payload.get("check_runs")
        if not isinstance(runs, list):
            raise ReleaseError("CI 检查结果缺少 check_runs")
        pages = [runs]
    elif isinstance(payload, list):
        pages = []
        if payload and all(isinstance(item, dict) and "name" in item for item in payload):
            pages = [payload]
        else:
            for page in payload:
                if isinstance(page, dict):
                    runs = page.get("check_runs")
                    if not isinstance(runs, list):
                        raise ReleaseError("CI 检查结果缺少 check_runs")
                    pages.append(runs)
                elif isinstance(page, list):
                    pages.append(page)
                else:
                    raise ReleaseError("CI 检查结果格式异常")
    else:
        raise ReleaseError("CI 检查结果格式异常")
    collected = []
    for page in pages:
        for run in page:
            if not isinstance(run, dict):
                raise ReleaseError("CI 检查结果格式异常")
            collected.append(run)
    return collected


def _int_value(value):
    if isinstance(value, bool):
        return 0
    if isinstance(value, int):
        return value
    return 0


def validate_ci_checks(commit_sha, payload):
    sha = normalize_commit_sha(commit_sha)
    runs = _collect_check_runs(payload)
    for name in REQUIRED_CI_CHECKS:
        matches = [run for run in runs if run.get("name") == name]
        if not matches:
            raise ReleaseError("缺少必需的 CI 检查: %s" % name)
        for run in matches:
            head = run.get("head_sha")
            if head is not None and head != sha:
                raise ReleaseError("CI 检查 %s 的提交与指定提交不一致" % name)
            app = run.get("app")
            if isinstance(app, dict):
                slug = app.get("slug")
                if slug is not None and slug != "github-actions":
                    raise ReleaseError("CI 检查 %s 的来源不是 GitHub Actions" % name)
        latest = max(
            matches,
            key=lambda run: (
                _int_value(run.get("id")),
                str(run.get("started_at") or ""),
            ),
        )
        if latest.get("status") != "completed":
            raise ReleaseError("CI 检查 %s 尚未完成: %s" % (name, latest.get("status")))
        if latest.get("conclusion") != "success":
            raise ReleaseError("CI 检查 %s 未成功: %s" % (name, latest.get("conclusion")))
    return list(REQUIRED_CI_CHECKS)


def _collect_refs(payload):
    refs = _collect_list_pages(payload, "tag refs")
    for ref in refs:
        if not isinstance(ref, dict):
            raise ReleaseError("tag refs 格式异常")
    return refs


def find_exact_tag_ref(tag, payload):
    expected = "refs/tags/" + tag
    matches = [ref for ref in _collect_refs(payload) if ref.get("ref") == expected]
    if len(matches) > 1:
        raise ReleaseError("tag refs 数据重复: %s" % tag)
    return matches[0] if matches else None


def _collect_releases(payload):
    releases = _collect_list_pages(payload, "releases")
    for release in releases:
        if not isinstance(release, dict):
            raise ReleaseError("releases 格式异常")
    return releases


def validate_no_collisions(tag, refs_payload, releases_payload):
    details = tag_details(tag)
    if find_exact_tag_ref(details["tag"], refs_payload) is not None:
        raise ReleaseError("标签已存在，拒绝覆盖: %s" % details["tag"])
    for release in _collect_releases(releases_payload):
        if release.get("tag_name") == details["tag"]:
            raise ReleaseError("Release 已存在（含 Draft），拒绝覆盖: %s" % details["tag"])


def validate_build_request(
    tag,
    commit_sha,
    plist,
    checks_payload,
    refs_payload,
    releases_payload,
    repo,
    main_ref,
    dispatch_ref,
):
    require_main_dispatch(dispatch_ref)
    details = tag_details(tag)
    sha = normalize_commit_sha(commit_sha)
    ensure_commit_on_main(repo, sha, main_ref)
    validate_version_metadata(plist, details)
    validate_ci_checks(sha, checks_payload)
    validate_no_collisions(details["tag"], refs_payload, releases_payload)
    return {
        "ok": True,
        "tag": details["tag"],
        "commit_sha": sha,
        "version": details["version"],
        "prerelease": details["prerelease"],
        "zip_name": details["zip_name"],
    }


def compute_sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def validate_zip_archive(zip_path, details):
    root_name = "Wane-%s-macos" % details["tag"][1:]
    try:
        with zipfile.ZipFile(zip_path) as archive:
            infos = archive.infolist()
            if not infos:
                raise ReleaseError("候选 zip 为空")
            for info in infos:
                name = info.filename.replace("\\", "/")
                if not name or name.startswith("/"):
                    raise ReleaseError("候选 zip 路径异常")
                parts = [part for part in name.split("/") if part not in ("", ".")]
                if any(part == ".." for part in parts):
                    raise ReleaseError("候选 zip 路径异常")
                mode = info.external_attr >> 16
                if (mode & 0o170000) == 0o120000:
                    raise ReleaseError("候选 zip 含有链接")
                if name == root_name or name.startswith(root_name + "/"):
                    continue
                raise ReleaseError("候选 zip 顶层目录异常，应为 %s/" % root_name)
            broken = archive.testzip()
            if broken is not None:
                raise ReleaseError("候选 zip 损坏: %s" % broken)
    except zipfile.BadZipFile:
        raise ReleaseError("候选 zip 不是有效的 zip 文件")


def verify_dist_assets(tag, directory, approved_sha256=None):
    details = tag_details(tag)
    approved = None
    if approved_sha256 is not None:
        approved = normalize_sha256(approved_sha256)
    try:
        entries = sorted(os.listdir(directory))
    except OSError:
        raise ReleaseError("找不到资产目录: %s" % directory)
    expected = sorted([details["zip_name"], details["sha_name"]])
    if entries != expected:
        raise ReleaseError(
            "资产目录内容不符，期望 %s，实际 %s" % (expected, entries)
        )
    zip_path = os.path.join(directory, details["zip_name"])
    sha_path = os.path.join(directory, details["sha_name"])
    if not os.path.isfile(zip_path) or not os.path.isfile(sha_path):
        raise ReleaseError("候选资产不是普通文件")
    try:
        if os.path.getsize(sha_path) > _MAX_SHA_FILE:
            raise ReleaseError(".sha256 文件异常")
        with open(sha_path, "r", encoding="utf-8", errors="strict") as handle:
            sha_text = handle.read(_MAX_SHA_FILE + 1)
    except ReleaseError:
        raise
    except (OSError, UnicodeError):
        raise ReleaseError("无法读取 .sha256 文件")
    if len(sha_text) > _MAX_SHA_FILE:
        raise ReleaseError(".sha256 文件异常")
    declared = release_check.parse_sha256(sha_text, details["zip_name"])
    if declared is None:
        raise ReleaseError(".sha256 文件格式或文件名不匹配")
    actual = compute_sha256(zip_path)
    if not hmac.compare_digest(actual, declared):
        raise ReleaseError("zip 与 .sha256 校验和不匹配")
    if approved is not None and not hmac.compare_digest(actual, approved):
        raise ReleaseError("zip 摘要与经批准的 sha256 不一致")
    validate_zip_archive(zip_path, details)
    return {
        "tag": details["tag"],
        "version": details["version"],
        "prerelease": details["prerelease"],
        "digest": actual,
        "zip_name": details["zip_name"],
        "sha_name": details["sha_name"],
    }


def build_notes(tag, commit_sha, digest):
    details = tag_details(tag)
    sha = normalize_commit_sha(commit_sha)
    approved = normalize_sha256(digest)
    return (
        "预编译的 macOS 菜单栏应用（ad-hoc 签名）。zip 内是 `Wane.app`，以及同层的 "
        "`quota.1m.sh`、`lib/report.py`、`lib/notify.py`、`lib/release_check.py`、"
        "`config.json`。请整份解压后打开 .app。\n\n"
        "构建提交: `%s`\n"
        "安装包: `%s`\n"
        "SHA-256: `%s`\n\n"
        "Gatekeeper 会拦截从浏览器下载的 ad-hoc 应用。解压后在该目录执行 "
        "`xattr -dr com.apple.quarantine .`，再打开。细节见仓库 README「从 Release 安装」。\n\n"
        "校验：Release 里的 `.zip.sha256` 是 `shasum -a 256` 的结果。\n\n"
        "应用会在菜单里提示更新的正式 Release。默认点一下打开 Release 页面，不下载。"
        "设置里打开「允许立即安装新版本」后，可以校验 zip 并在确认后替换当前解压目录。"
        % (sha, details["zip_name"], approved)
    )


def _positive_int(value):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def validate_publish_request(
    tag,
    commit_sha,
    approved_sha256,
    releases_payload,
    refs_payload,
    repo,
    main_ref,
    dispatch_ref,
):
    require_main_dispatch(dispatch_ref)
    details = tag_details(tag)
    sha = normalize_commit_sha(commit_sha)
    approved = normalize_sha256(approved_sha256)
    ensure_commit_on_main(repo, sha, main_ref)

    releases = _collect_releases(releases_payload)
    matching = [
        release for release in releases
        if release.get("tag_name") == details["tag"]
    ]
    if not matching:
        raise ReleaseError("找不到候选 Draft Release: %s" % details["tag"])
    if len(matching) > 1:
        raise ReleaseError("存在多个同名 Release/Draft，拒绝继续: %s" % details["tag"])
    release = matching[0]
    if release.get("draft") is not True:
        raise ReleaseError("同名 Release 已发布，拒绝覆盖或重复发布: %s" % details["tag"])
    target = release.get("target_commitish")
    if not isinstance(target, str) or target != sha:
        raise ReleaseError("候选 Draft Release 绑定的提交与经批准提交不一致")
    prerelease = release.get("prerelease")
    if not isinstance(prerelease, bool):
        raise ReleaseError("候选 Draft Release 的预发布标记格式异常")
    if prerelease != details["prerelease"]:
        raise ReleaseError("候选 Draft Release 的预发布标记与 tag 不一致")

    release_id = _positive_int(release.get("id"))
    if release_id is None:
        raise ReleaseError("候选 Draft Release 的 id 异常")
    assets = release.get("assets")
    if not isinstance(assets, list):
        raise ReleaseError("候选 Release 资产列表异常")
    expected_names = {details["zip_name"], details["sha_name"]}
    asset_map = {}
    for asset in assets:
        if not isinstance(asset, dict):
            raise ReleaseError("候选 Release 资产格式异常")
        name = asset.get("name")
        if not isinstance(name, str):
            raise ReleaseError("候选 Release 资产名异常")
        if name in asset_map:
            raise ReleaseError("候选 Release 资产重复: %s" % name)
        if name not in expected_names:
            raise ReleaseError("候选 Release 含有非预期资产: %s" % name)
        asset_id = _positive_int(asset.get("id"))
        if asset_id is None:
            raise ReleaseError("候选 Release 资产 id 异常: %s" % name)
        state = asset.get("state")
        if state is not None and state != "uploaded":
            raise ReleaseError("候选 Release 资产未处于 uploaded 状态: %s" % name)
        size = asset.get("size")
        if size is not None and _positive_int(size) is None:
            raise ReleaseError("候选 Release 资产大小异常: %s" % name)
        asset_map[name] = asset_id
    if set(asset_map) != expected_names:
        missing = sorted(expected_names - set(asset_map))
        raise ReleaseError("候选 Release 缺少资产: %s" % ", ".join(missing))

    tag_ref = find_exact_tag_ref(details["tag"], refs_payload)
    if tag_ref is not None:
        target_obj = tag_ref.get("object")
        if not isinstance(target_obj, dict):
            raise ReleaseError("标签引用格式异常")
        if target_obj.get("type") != "commit":
            raise ReleaseError(
                "标签未直接指向提交（仅支持轻量标签）: %s" % target_obj.get("type")
            )
        if target_obj.get("sha") != sha:
            raise ReleaseError("标签指向的提交与经批准提交不一致")

    return {
        "action": "promote",
        "tag": details["tag"],
        "commit_sha": sha,
        "approved_sha256": approved,
        "version": details["version"],
        "prerelease": details["prerelease"],
        "zip_name": details["zip_name"],
        "sha_name": details["sha_name"],
        "release_id": release_id,
        "assets": {
            details["zip_name"]: asset_map[details["zip_name"]],
            details["sha_name"]: asset_map[details["sha_name"]],
        },
    }


def compare_decisions(expected, current):
    if not isinstance(expected, dict) or not isinstance(current, dict):
        raise ReleaseError("发布前校验结果格式异常")
    keys = (
        "action",
        "tag",
        "commit_sha",
        "approved_sha256",
        "version",
        "prerelease",
        "zip_name",
        "sha_name",
        "release_id",
        "assets",
    )
    for key in keys:
        if expected.get(key) != current.get(key):
            raise ReleaseError("发布前状态已变化，已停止: %s 不一致" % key)


def verify_published_response(expected, response):
    if not isinstance(expected, dict) or not isinstance(response, dict):
        raise ReleaseError("发布响应格式异常")
    if response.get("id") != expected.get("release_id"):
        raise ReleaseError("发布响应中的 Release id 与候选不一致")
    if response.get("draft") is not False:
        raise ReleaseError("Release 未成功发布（仍为草稿）")
    if response.get("tag_name") != expected.get("tag"):
        raise ReleaseError("发布响应中的 tag 与经批准 tag 不一致")
    if response.get("target_commitish") != expected.get("commit_sha"):
        raise ReleaseError("发布响应中的目标提交与经批准提交不一致")
    prerelease = response.get("prerelease")
    if not isinstance(prerelease, bool) or prerelease != expected.get("prerelease"):
        raise ReleaseError("发布响应中的预发布标记与预期不一致")
    assets = response.get("assets")
    if not isinstance(assets, list):
        raise ReleaseError("发布响应资产列表异常")
    mapping = {}
    for asset in assets:
        if not isinstance(asset, dict):
            raise ReleaseError("发布响应资产格式异常")
        name = asset.get("name")
        asset_id = _positive_int(asset.get("id"))
        if not isinstance(name, str) or asset_id is None or name in mapping:
            raise ReleaseError("发布响应资产格式异常")
        mapping[name] = asset_id
    if mapping != expected.get("assets"):
        raise ReleaseError("发布响应中的资产与候选不一致")


def _write_json(path, payload):
    if not path:
        return
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _write_github_output(path, mapping):
    if not path:
        return
    with open(path, "a", encoding="utf-8") as handle:
        for key, value in mapping.items():
            if isinstance(value, bool):
                text = "true" if value else "false"
            else:
                text = str(value)
            if "\n" in text or "\r" in text:
                raise ReleaseError("输出值包含换行: %s" % key)
            handle.write("%s=%s\n" % (key, text))


def _emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")


def cmd_build_inputs(args):
    details = tag_details(args.tag)
    sha = normalize_commit_sha(args.commit_sha)
    _write_github_output(
        args.github_output,
        {"tag": details["tag"], "sha": sha},
    )
    _emit({
        "ok": True,
        "tag": details["tag"],
        "sha": sha,
        "version": details["version"],
        "prerelease": details["prerelease"],
    })


def cmd_validate_build(args):
    details = tag_details(args.tag)
    result = validate_build_request(
        args.tag,
        args.commit_sha,
        read_plist(args.plist),
        _load_json(args.checks_json, "CI 检查结果"),
        _load_json(args.refs_json, "tag refs"),
        _load_json(args.releases_json, "releases"),
        args.repo,
        args.main_ref,
        args.dispatch_ref,
    )
    _write_json(args.output, result)
    _write_github_output(
        args.github_output,
        {
            "version": details["version"],
            "prerelease": details["prerelease"],
            "zip_name": details["zip_name"],
        },
    )
    _emit(result)


def cmd_check_build_collisions(args):
    validate_no_collisions(
        args.tag,
        _load_json(args.refs_json, "tag refs"),
        _load_json(args.releases_json, "releases"),
    )
    _emit({"ok": True, "tag": normalize_tag(args.tag)})


def cmd_build_notes(args):
    verified = verify_dist_assets(args.tag, args.dir)
    notes = build_notes(args.tag, args.commit_sha, verified["digest"])
    with open(args.output, "w", encoding="utf-8") as handle:
        handle.write(notes)
        if not notes.endswith("\n"):
            handle.write("\n")
    _emit({
        "ok": True,
        "tag": verified["tag"],
        "digest": verified["digest"],
        "zip_name": verified["zip_name"],
    })


def cmd_publish_inputs(args):
    details = tag_details(args.tag)
    sha = normalize_commit_sha(args.commit_sha)
    digest = normalize_sha256(args.sha256)
    _write_github_output(
        args.github_output,
        {"tag": details["tag"], "sha": sha, "sha256": digest},
    )
    _emit({
        "ok": True,
        "tag": details["tag"],
        "sha": sha,
        "sha256": digest,
    })


def cmd_validate_publish(args):
    decision = validate_publish_request(
        args.tag,
        args.commit_sha,
        args.sha256,
        _load_json(args.releases_json, "releases"),
        _load_json(args.refs_json, "tag refs"),
        args.repo,
        args.main_ref,
        args.dispatch_ref,
    )
    _write_json(args.output, decision)
    _write_github_output(
        args.github_output,
        {
            "tag": decision["tag"],
            "commit_sha": decision["commit_sha"],
            "sha256": decision["approved_sha256"],
            "version": decision["version"],
            "prerelease": decision["prerelease"],
            "zip_name": decision["zip_name"],
            "sha_name": decision["sha_name"],
            "release_id": decision["release_id"],
            "zip_asset_id": decision["assets"][decision["zip_name"]],
            "sha_asset_id": decision["assets"][decision["sha_name"]],
        },
    )
    _emit(decision)


def cmd_verify_assets(args):
    result = verify_dist_assets(args.tag, args.dir, args.approved_sha256)
    _emit({"ok": True, "digest": result["digest"], "zip_name": result["zip_name"]})


def cmd_compare_decisions(args):
    compare_decisions(
        _load_json(args.expected, "预期发布校验结果"),
        _load_json(args.current, "当前发布校验结果"),
    )
    _emit({"ok": True})


def cmd_verify_published(args):
    verify_published_response(
        _load_json(args.expected, "预期发布校验结果"),
        _load_json(args.response, "发布响应"),
    )
    _emit({"ok": True})


def build_parser():
    parser = argparse.ArgumentParser(description="Wane 手动发布流程辅助脚本")
    subparsers = parser.add_subparsers(dest="command", required=True)

    sub = subparsers.add_parser("build-inputs")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--commit-sha", required=True)
    sub.add_argument("--github-output")
    sub.set_defaults(func=cmd_build_inputs)

    sub = subparsers.add_parser("validate-build")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--commit-sha", required=True)
    sub.add_argument("--plist", required=True)
    sub.add_argument("--checks-json", required=True)
    sub.add_argument("--refs-json", required=True)
    sub.add_argument("--releases-json", required=True)
    sub.add_argument("--repo", required=True)
    sub.add_argument("--main-ref", required=True)
    sub.add_argument("--dispatch-ref", required=True)
    sub.add_argument("--output")
    sub.add_argument("--github-output")
    sub.set_defaults(func=cmd_validate_build)

    sub = subparsers.add_parser("check-build-collisions")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--refs-json", required=True)
    sub.add_argument("--releases-json", required=True)
    sub.set_defaults(func=cmd_check_build_collisions)

    sub = subparsers.add_parser("build-notes")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--commit-sha", required=True)
    sub.add_argument("--dir", required=True)
    sub.add_argument("--output", required=True)
    sub.set_defaults(func=cmd_build_notes)

    sub = subparsers.add_parser("publish-inputs")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--commit-sha", required=True)
    sub.add_argument("--sha256", required=True)
    sub.add_argument("--github-output")
    sub.set_defaults(func=cmd_publish_inputs)

    sub = subparsers.add_parser("validate-publish")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--commit-sha", required=True)
    sub.add_argument("--sha256", required=True)
    sub.add_argument("--releases-json", required=True)
    sub.add_argument("--refs-json", required=True)
    sub.add_argument("--repo", required=True)
    sub.add_argument("--main-ref", required=True)
    sub.add_argument("--dispatch-ref", required=True)
    sub.add_argument("--output")
    sub.add_argument("--github-output")
    sub.set_defaults(func=cmd_validate_publish)

    sub = subparsers.add_parser("verify-assets")
    sub.add_argument("--tag", required=True)
    sub.add_argument("--dir", required=True)
    sub.add_argument("--approved-sha256")
    sub.set_defaults(func=cmd_verify_assets)

    sub = subparsers.add_parser("compare-decisions")
    sub.add_argument("--expected", required=True)
    sub.add_argument("--current", required=True)
    sub.set_defaults(func=cmd_compare_decisions)

    sub = subparsers.add_parser("verify-published")
    sub.add_argument("--expected", required=True)
    sub.add_argument("--response", required=True)
    sub.set_defaults(func=cmd_verify_published)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        args.func(args)
    except ReleaseError as exc:
        sys.stderr.write("错误: %s\n" % exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
