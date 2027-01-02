// 设置窗口的分区、文案和高度。不依赖 AppKit，方便单独自测。
//
// 常用开关在前面。钥匙串服务名、缓存秒数和配置文件路径收在「高级」里，
// 默认折起来。窗口高度不超过屏幕可见区域，多出来的内容在窗口里滚动。

import Foundation

enum SettingsFormLayout {
    static let windowWidth: Double = 440

    /// 标题栏大约高度，用来从可见区域里留出窗口框。
    static let titleBarHeight: Double = 28
    /// 可见区域边缘留出的空隙，避免窗口贴住菜单栏或 Dock。
    static let visibleFrameMargin: Double = 16
    /// 内容少于此高度时仍给窗口一个能放下按钮的尺寸。
    static let minimumContentHeight: Double = 80

    /// 验收用的常见笔记本屏幕高度（点）。
    static let referenceScreenHeight: Double = 900
    /// 估算可见区域时扣掉的菜单栏和 Dock。运行时用 NSScreen.visibleFrame，已经不含这两块。
    static let referenceMenuBarHeight: Double = 37
    static let referenceDockHeight: Double = 64

    static let advancedStartsCollapsed = true
    static let anchorHighlightDuration: TimeInterval = 1.9
    static let anchorHighlightCornerRadius: Double = 6
    static let anchorScrollDuration: TimeInterval = 0.3
    static let anchorTopMarginMin: Double = 20

    static let applyTitle = "应用"
    static let saveAndCloseTitle = "保存并关闭"
    static let quitTitle = "退出 Wane"
    static let updateInstallingStatus = "正在安装更新，请稍候"
    static let configErrorHelp = "没有改动文件。修好 config.json 后关掉窗口再打开。"

    /// 底部操作行：左右各留 20pt 内边距，两个按钮组之间至少留 24pt。
    static let actionRowHorizontalInset: Double = 20
    static let actionRowSpacing: Double = 8
    static let actionRowMinSideGap: Double = 24

    static func actionRowContentWidth(windowWidth: Double = windowWidth) -> Double {
        windowWidth - actionRowHorizontalInset * 2
    }

    /// 状态文字放到操作行上方时，三按钮加最小左右间距仍需要的最小宽度。
    static func actionRowMinimumWidth(
        quitWidth: Double,
        applyWidth: Double,
        saveCloseWidth: Double,
        spacing: Double = actionRowSpacing,
        minSideGap: Double = actionRowMinSideGap
    ) -> Double {
        quitWidth + minSideGap + applyWidth + saveCloseWidth + spacing
    }

    enum ActionRowStatusPlacement: Equatable {
        case inline(maxWidth: Double)
        case aboveRow
    }

    /// 状态文字较短时留在右侧按钮组内，并限制最大宽度；
    /// 放不下时挪到操作行上方，绝不压缩按钮或两侧间距。
    static func actionRowStatusPlacement(
        contentWidth: Double,
        quitWidth: Double,
        applyWidth: Double,
        saveCloseWidth: Double,
        statusWidth: Double,
        spacing: Double = actionRowSpacing,
        minSideGap: Double = actionRowMinSideGap
    ) -> ActionRowStatusPlacement {
        let inlineMaxWidth = contentWidth
            - quitWidth - minSideGap - applyWidth - saveCloseWidth - spacing * 2
        if inlineMaxWidth > 0 && statusWidth <= inlineMaxWidth {
            return .inline(maxWidth: inlineMaxWidth)
        }
        return .aboveRow
    }

    struct QuitControlState: Equatable {
        var title: String
        var isEnabled: Bool
        var statusOverride: String?
        var toolTip: String?
        var accessibilityHelp: String?
    }

    /// 安装更新期间禁用「退出 Wane」，标题不变，并在状态位和辅助提示里说明原因。
    static func quitControlState(isInstallingUpdate: Bool) -> QuitControlState {
        QuitControlState(
            title: quitTitle,
            isEnabled: !isInstallingUpdate,
            statusOverride: isInstallingUpdate ? updateInstallingStatus : nil,
            toolTip: isInstallingUpdate ? updateInstallingStatus : nil,
            accessibilityHelp: isInstallingUpdate ? updateInstallingStatus : nil)
    }

    enum QuitAction: Equatable {
        case ignore
        case quitWithoutSaving
    }

    /// 退出不弹确认、不写入草稿；安装更新期间忽略手动退出。
    static func quitAction(isInstallingUpdate: Bool) -> QuitAction {
        isInstallingUpdate ? .ignore : .quitWithoutSaving
    }

    static let notificationsEnabledTitle = "开启额度预警通知"
    static let notificationsDepleteTitle = "即将耗尽提醒"
    static let notificationsDepleteLeadPrefix = "提前"
    static let notificationsDepleteLeadTitles = ["15 分钟", "30 分钟", "60 分钟"]
    static let notificationsResetRecoveryTitle = "满额重置恢复提醒"
    static let notificationsResetRecoveryHelp = "仅在额度用尽后迎来窗口重置时提醒一次"
    static let notificationsAuthExpiredTitle = "登录过期提醒"
    static let notificationChildrenIndent: Double = 20
    static let notificationSubHelpIndent: Double = 12
    static let notificationHelp = "达到预警、危险、即将耗尽、满额重置恢复或登录过期时各提醒一次。同一重置周期不重复。关掉后不再发送。"
    static let credentialHelp = "密钥仅写入本机钥匙串，不保存在配置文件中；更换后会立即校验并刷新，无需点击「应用」。"
    static let commandcodeHelp = "API Key 获取路径：commandcode.ai → Studio → API Keys。只存本机钥匙串，不读取命令行登录文件。"
    static let updateHelp = "默认只在菜单提示，点一下打开 Release 页面。勾选并保存后，确认过才会安装，配置和缓存会保留。"
    static let saveHelp = "「应用」写入后不关窗口，下一轮刷新生效。「保存并关闭」成功后才关闭。直接关掉不会保存。"
    static let advancedHint = "服务名要和钥匙串条目一致。网络缓存最低 60 秒，一般不用改。"
    static let refreshPresetTitles = ["自动（推荐）", "节能", "仅手动"]

    // 旧 Claude 数据来源切换已下线，仅保留 statusLine
    static let claudeStatusLineEnableTitle = "启用并串接"
    static let claudeStatusLineDisableTitle = "关闭并还原"
    static let claudeStatusLineClearExternalTitle = "清除失效串接"
    static let claudeStatusLineReenableTitle = "重新启用并串接"
    static let claudeStatusLineReenableConfirmTitle = "重新启用并串接"
    static let claudeStatusLineReenableConfirmBody = "检测到外部修改了 ~/.claude/settings.json 中的 statusLine 配置。继续将覆盖当前串接配置并保留原有脚本输出。确定继续吗？"
    static let claudeStatusLineExternalModifiedNotice = "检测到外部修改了 statusLine 配置，未自动覆盖"
    static let claudeStatusLineHelp = "仅在你启用后串接 ~/.claude/settings.json，保留原有 statusLine 脚本输出；关闭时校验并还原原配置。"
    static let claudeRemoveOldKeyTitle = "移除旧密钥"
    static let claudeRemoveOldKeyConfirmTitle = "移除旧密钥"
    static let claudeRemoveOldKeyConfirmBody = "将从本机钥匙串中删除旧的 Claude sessionKey 条目，不影响 statusLine 数据来源。确定移除吗？"

    enum ClaudeStatusLinePrimaryAction: Equatable {
        case enable
        case disable
        case clearExternal
    }

    struct ClaudeStatusLineState: Equatable {
        var enabled: Bool
        var externalModified: Bool
        var error: String?

        var primaryAction: ClaudeStatusLinePrimaryAction {
            if enabled { return .disable }
            if externalModified { return .clearExternal }
            return .enable
        }

        var buttonTitle: String {
            switch primaryAction {
            case .disable: return SettingsFormLayout.claudeStatusLineDisableTitle
            case .clearExternal: return SettingsFormLayout.claudeStatusLineClearExternalTitle
            case .enable: return SettingsFormLayout.claudeStatusLineEnableTitle
            }
        }

        var showsReenableAfterExternal: Bool {
            !enabled && externalModified
        }

        var noticeText: String {
            if let error, !error.isEmpty { return error }
            if externalModified { return SettingsFormLayout.claudeStatusLineExternalModifiedNotice }
            return ""
        }
    }

    enum SourceID: String, Equatable, CaseIterable {
        case cursor
        case codex
        case deepseek
        case claude
        case agy
        case commandcode

        var title: String {
            switch self {
            case .cursor: return "Cursor"
            case .codex: return "ChatGPT"
            case .deepseek: return "DeepSeek"
            case .claude: return "Claude"
            case .agy: return "Antigravity"
            case .commandcode: return "Command Code"
            }
        }
    }

    /// 从未调整过顺序时，设置列表、菜单栏、下拉详情都用这个顺序。
    /// Grok Bot 在 Cursor 块里，不单独出现。
    static let defaultSourceOrder: [SourceID] = [.codex, .claude, .agy, .cursor, .deepseek, .commandcode]

    /// 丢掉未知和重复的 id，缺的按默认顺序补在后面。
    static func normalizeSourceOrder(_ raw: [String]?) -> [SourceID] {
        var ordered: [SourceID] = []
        var seen = Set<String>()
        for item in raw ?? [] {
            guard let id = SourceID(rawValue: item), !seen.contains(item) else { continue }
            seen.insert(item)
            ordered.append(id)
        }
        for id in defaultSourceOrder where !seen.contains(id.rawValue) {
            ordered.append(id)
            seen.insert(id.rawValue)
        }
        return ordered
    }

    /// 用量面板子菜单没有 Antigravity，其余跟同一顺序。
    static func usagePanelOrder(_ order: [SourceID]) -> [SourceID] {
        order.filter { $0 != .agy }
    }

    enum CredentialKind: String, Equatable, CaseIterable {
        case claude
        case cursor
        case deepseek
        case commandcode

        var title: String {
            switch self {
            case .claude: return "Claude"
            case .cursor: return "Cursor"
            case .deepseek: return "DeepSeek"
            case .commandcode: return "Command Code"
            }
        }

        var defaultService: String {
            switch self {
            case .claude: return "claude-session-key"
            case .cursor: return "cursor-access-token"
            case .deepseek: return "deepseek-api-key"
            case .commandcode: return "commandcode-api-key"
            }
        }
    }

    enum CredentialStatus: Equatable {
        case configured
        case missing
        case invalid

        init?(wireValue: String) {
            switch wireValue {
            case "configured": self = .configured
            case "missing": self = .missing
            case "invalid": self = .invalid
            default: return nil
            }
        }

        var badgeText: String {
            switch self {
            case .configured: return "已配置"
            case .missing: return "未配置"
            case .invalid: return "登录已过期"
            }
        }
    }

    static func credentialButtonTitle(for kind: CredentialKind, status: CredentialStatus) -> String {
        switch (kind, status) {
        case (.cursor, .missing): return "配置 Token…"
        case (.cursor, .configured), (.cursor, .invalid): return "更换 Token…"
        case (.claude, .missing), (.deepseek, .missing), (.commandcode, .missing):
            return "配置密钥…"
        case (.claude, .configured), (.claude, .invalid),
             (.deepseek, .configured), (.deepseek, .invalid),
             (.commandcode, .configured), (.commandcode, .invalid):
            return "更换密钥…"
        }
    }

    enum Row: Equatable {
        case source(SourceID)
        case credential(CredentialKind)
        case commandcodeHelp
        case credentialHelp
        case notifications
        case notificationsDeplete
        case notificationsResetRecovery
        case notificationsAuthExpired
        case notificationHelp
        case warn
        case danger
        case lowBalance
        case showBars
        case barWidth
        case refreshPreset
        case autoUpdate
        case updateHelp
        case checkUpdate
        case updateStatus
        case advancedHint
        case deepseekService
        case claudeService
        case commandcodeService
        case cacheFetch
        case configPath
    }

    struct Section: Equatable {
        var title: String
        var advanced: Bool
        var rows: [Row]
    }

    static let sections: [Section] = [
        Section(title: "数据源", advanced: false, rows: defaultSourceOrder.map { .source($0) }),
        Section(
            title: "凭据与充值",
            advanced: false,
            rows: [.credential(.cursor), .credential(.deepseek),
                   .credential(.commandcode), .commandcodeHelp, .credentialHelp]),
        Section(
            title: "通知",
            advanced: false,
            rows: [.notifications, .notificationsDeplete, .notificationsResetRecovery,
                   .notificationsAuthExpired, .notificationHelp]),
        Section(title: "阈值", advanced: false, rows: [.warn, .danger, .lowBalance]),
        Section(title: "更新", advanced: false, rows: [.autoUpdate, .updateHelp, .checkUpdate, .updateStatus]),
        Section(title: "显示", advanced: false, rows: [.refreshPreset, .showBars, .barWidth]),
        Section(
            title: "高级",
            advanced: true,
            rows: [.advancedHint, .deepseekService, .claudeService, .commandcodeService,
                   .cacheFetch, .configPath]),
    ]

    enum SaveAction: Equatable {
        case apply
        case saveAndClose
    }

    /// 设置窗打开时只有全部数据源未配置且未完成引导的纯新用户才自动弹出引导；
    /// 已完成/跳过引导、已有任意已配置数据源或非自动引导场景，都直接定位到对应配置行。
    static func shouldPlayOnboardingGuide(isFinished: Bool, allSourcesUnconfigured: Bool, autoShow: Bool) -> Bool {
        !isFinished && allSourcesUnconfigured && autoShow
    }

    /// 只有「保存并关闭」并且写入成功时才关窗口。校验失败或「应用」都不关。
    static func shouldCloseWindow(after action: SaveAction, succeeded: Bool) -> Bool {
        action == .saveAndClose && succeeded
    }

    /// 900 点屏幕扣掉菜单栏和 Dock 之后的可见高度。运行时优先用真实的 visibleFrame。
    static func referenceVisibleHeight(screenHeight: Double = referenceScreenHeight) -> Double {
        screenHeight - referenceMenuBarHeight - referenceDockHeight
    }

    /// visibleHeight 是屏幕可见高度（已不含菜单栏和 Dock）。返回值是内容区上限，不含标题栏。
    static func maxContentHeight(visibleHeight: Double) -> Double {
        max(0, visibleHeight - titleBarHeight - visibleFrameMargin)
    }

    static func contentHeight(fitting: Double, visibleHeight: Double) -> Double {
        let natural = max(fitting, minimumContentHeight)
        return min(natural, maxContentHeight(visibleHeight: visibleHeight))
    }

    /// 菜单「去设置…」锚点：ChatGPT/Claude/Antigravity 定位数据源行，Cursor/DeepSeek/Command Code 定位凭据行。
    static func settingsAnchorRow(for source: SourceID) -> Row {
        switch source {
        case .codex: return .source(.codex)
        case .claude: return .source(.claude)
        case .agy: return .source(.agy)
        case .cursor: return .credential(.cursor)
        case .deepseek: return .credential(.deepseek)
        case .commandcode: return .credential(.commandcode)
        }
    }

    static func settingsAnchorRow(forSourceRaw raw: String) -> Row? {
        guard let source = SourceID(rawValue: raw) else { return nil }
        return settingsAnchorRow(for: source)
    }

    /// 将目标行滚动到视口内并尽量居中，顶部至少留 20pt，底部不超过文档末尾。
    static func anchorScrollOrigin(
        targetY: Double,
        targetHeight: Double,
        viewportHeight: Double,
        contentHeight: Double
    ) -> Double {
        let margin = max(anchorTopMarginMin, (viewportHeight - targetHeight) / 2)
        let desired = targetY - margin
        let maxY = max(0, contentHeight - viewportHeight)
        return min(max(0, desired), maxY)
    }

    static func fieldLabel(for row: Row) -> String {
        switch row {
        case .warn: return "预警"
        case .danger: return "危险"
        case .lowBalance: return "低余额阈值"
        case .barWidth: return "进度条格数"
        case .deepseekService: return "DeepSeek 钥匙串服务名"
        case .claudeService: return "Claude 钥匙串服务名"
        case .commandcodeService: return "Command Code 钥匙串服务名"
        case .cacheFetch: return "网络缓存（秒）"
        case .refreshPreset: return "刷新频率"
        case .configPath: return "配置文件"
        case .source, .credential, .commandcodeHelp, .credentialHelp, .notifications, .notificationHelp,
             .notificationsDeplete, .notificationsResetRecovery, .notificationsAuthExpired,
             .showBars, .autoUpdate, .updateHelp, .checkUpdate, .updateStatus, .advancedHint:
            return ""
        }
    }
}

extension SettingsFormLayout {
    static func codexGuidance(_ status: String) -> String {
        switch status {
        case "未安装 Codex": return "请安装 Codex，登录后重新检测"
        case "已安装，待登录", "未登录 Codex": return "请在 Codex 登录 ChatGPT 后重新检测"
        case "登录已过期": return "登录已过期，请在 Codex 重新登录后检测"
        case "请重新登录 Codex": return "请在 Codex 重新登录后检测"
        case "暂时离线": return "暂时离线，请检查网络，稍后自动重试"
        case "刷新超时": return "刷新超时，稍后自动重试"
        default: return status
        }
    }

    static func canCheckCodex(_ status: String) -> Bool {
        ["未安装 Codex", "已安装，待登录", "未登录 Codex", "登录已过期", "请重新登录 Codex"].contains(status)
    }
}
