#!/bin/bash
# 编译并打包 Wane.app
#
# 用法：bash native/build.sh
# 分发 zip（.app 与取数脚本）：bash native/package.sh
#
# 产物：native/Wane.app
# 环境变量：
#   APP_OUTPUT    .app 的输出路径。未设置时写到本脚本旁的 Wane.app。
#   APP_VERSION   写入 Info.plist 的版本，如 0.2.0 或 v0.2.0。
#                 带连字符的预发布后缀会去掉（v0.2.0-rc.1 → 0.2.0）。
#                 未设置时沿用 native/Info.plist 里的版本号。
#   APP_BUNDLE_ID 仅本地开发用：把本次构建产物的 CFBundleIdentifier 设为该值
#                 （如 dev.sanjings.wane.local），便于多份副本并存、避免菜单栏
#                 记录被覆盖。未设置时保持默认正式身份 dev.sanjings.quotabar。
#                 非法值会被拒绝并以非 0 退出；不会修改仓库内跟踪的 Info.plist。
# 说明：ad-hoc 签名（codesign --sign -），没有 Developer ID，也没有公证。
#       本机编译出来的 .app 可以直接打开。从浏览器下载的 zip 会被 Gatekeeper
#       隔离，放行步骤见 README「从 Release 安装」。

set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_NAME="Wane"
BUNDLE="${APP_OUTPUT:-$BASE_DIR/$APP_NAME.app}"
BINARY_NAME="wane"

# 校验可选的本地身份覆盖值（仅允许反向域名风格的 bundle id）。
# 仅当变量被显式设置时才视为"指定"；空串等非法值一律拒绝。
if [[ "${APP_BUNDLE_ID+set}" == "set" ]]; then
    if [[ -z "${APP_BUNDLE_ID}" ]] || [[ ! "${APP_BUNDLE_ID}" =~ ^[A-Za-z][A-Za-z0-9-]*(\.[A-Za-z0-9-]+)+$ ]]; then
        echo "APP_BUNDLE_ID 需要是合法的 bundle id（反向域名格式，如 dev.sanjings.wane.local），当前: ${APP_BUNDLE_ID}" >&2
        exit 1
    fi
fi

echo "==> 清理旧产物"
rm -rf "$BUNDLE"

echo "==> 创建 bundle 结构"
mkdir -p "$BUNDLE/Contents/MacOS" "$BUNDLE/Contents/Resources"

echo "==> 编译"
swiftc -O -o "$BUNDLE/Contents/MacOS/$BINARY_NAME" \
    "$BASE_DIR/main.swift" "$BASE_DIR/MenuDetailLayout.swift" \
    "$BASE_DIR/QuotaBarView.swift" \
    "$BASE_DIR/UpdateCheck.swift" "$BASE_DIR/SettingsConfig.swift" \
    "$BASE_DIR/SettingsFormLayout.swift" "$BASE_DIR/OnboardingGuide.swift" \
    "$BASE_DIR/AutoStart.swift" "$BASE_DIR/AutoStartSMAppService.swift" \
    "$BASE_DIR/SettingsWindow.swift" \
    "$BASE_DIR/QuotaNotifier.swift" \
    -framework Cocoa -framework UserNotifications -framework ServiceManagement

echo "==> 写入 Info.plist"
cp "$BASE_DIR/Info.plist" "$BUNDLE/Contents/Info.plist"
if [[ -n "${APP_VERSION:-}" ]]; then
    MARKETING="${APP_VERSION#v}"
    MARKETING="${MARKETING%%-*}"
    if [[ ! "$MARKETING" =~ ^[0-9]+(\.[0-9]+){0,2}$ ]]; then
        echo "APP_VERSION 需要是数字版本（如 0.2.0 或 v0.2.0），当前: ${APP_VERSION}" >&2
        exit 1
    fi
    /usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $MARKETING" "$BUNDLE/Contents/Info.plist"
    /usr/libexec/PlistBuddy -c "Set :CFBundleVersion $MARKETING" "$BUNDLE/Contents/Info.plist"
    echo "    版本: $MARKETING"
fi
if [[ "${APP_BUNDLE_ID+set}" == "set" ]]; then
    /usr/libexec/PlistBuddy -c "Set :CFBundleIdentifier ${APP_BUNDLE_ID}" "$BUNDLE/Contents/Info.plist"
    echo "    bundle id: ${APP_BUNDLE_ID}"
fi

echo "==> 图标"
cp "$BASE_DIR/AppIcon.icns" "$BUNDLE/Contents/Resources/AppIcon.icns"

echo "==> ad-hoc 签名"
codesign --force --deep --sign - "$BUNDLE" 2>&1 | tail -2

echo
echo "==> 完成"
echo "    产物: $BUNDLE"
du -sh "$BUNDLE"
