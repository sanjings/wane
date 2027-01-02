// 不编进 App。本机：
// swiftc -parse-as-library -o /tmp/settings-form-layout-test \
//   native/SettingsFormLayout.swift native/SettingsFormLayoutSelfTest.swift \
//   && /tmp/settings-form-layout-test

import Foundation

private struct SettingsFormLayoutTestFailure: Error, CustomStringConvertible {
    let description: String
}

extension SettingsFormLayout {
    static func selfTest() -> Int32 {
        do {
            try runSelfTest()
            print("settings form layout self-test ok")
            return 0
        } catch {
            fputs("\(error)\n", stderr)
            return 1
        }
    }

    private static func runSelfTest() throws {
        precondition(codexGuidance("未安装 Codex").contains("安装 Codex"))
        for status in ["未登录 Codex", "已安装，待登录", "登录已过期", "请重新登录 Codex"] {
            precondition(codexGuidance(status).contains("登录") && canCheckCodex(status))
        }
        for status in ["请求受限，稍后自动重试", "暂时离线", "刷新超时"] {
            precondition(codexGuidance(status).contains("自动重试"))
        }
        precondition(codexGuidance("暂时离线").contains("检查网络"))
        precondition(codexGuidance("正在检测…") == "正在检测…")
        let slOff = ClaudeStatusLineState(enabled: false, externalModified: false, error: nil)
        let slOn = ClaudeStatusLineState(enabled: true, externalModified: false, error: nil)
        let slExt = ClaudeStatusLineState(enabled: false, externalModified: true, error: nil)
        precondition(slOff.primaryAction == .enable && slOff.buttonTitle == "启用并串接" && !slOff.showsReenableAfterExternal && slOff.noticeText.isEmpty)
        precondition(slOn.primaryAction == .disable && slOn.buttonTitle == "关闭并还原" && !slOn.showsReenableAfterExternal && slOn.noticeText.isEmpty)
        precondition(slExt.primaryAction == .clearExternal && slExt.buttonTitle == "清除失效串接" && slExt.showsReenableAfterExternal && slExt.noticeText == claudeStatusLineExternalModifiedNotice)
        let uiTexts = [
            claudeStatusLineEnableTitle, claudeStatusLineDisableTitle,
            claudeStatusLineClearExternalTitle, claudeStatusLineReenableTitle,
            claudeStatusLineReenableConfirmTitle, claudeStatusLineReenableConfirmBody,
            claudeStatusLineExternalModifiedNotice, claudeStatusLineHelp,
            claudeRemoveOldKeyTitle, claudeRemoveOldKeyConfirmTitle, claudeRemoveOldKeyConfirmBody,
        ].joined(separator: " ")
        for jargon in ["enabledEpoch", "writtenCommand", "wrapper.py", "statusline-v1"] {
            precondition(!uiTexts.contains(jargon), "UI 文案不得包含工程术语: \(jargon)")
        }
        for status in ["未安装 Codex", "未登录 Codex", "登录已过期"] { precondition(canCheckCodex(status)) }
        for status in ["正常", "请求受限，稍后自动重试", "暂时离线", "刷新超时", "正在检测…"] {
            precondition(!canCheckCodex(status))
        }
        try expectSections()
        try expectCopy()
        try expectAnchors()
        try expectCloseBehavior()
        try expectOnboardingGuideDecision()
        try expectQuitAndActionRow()
        try expectHeightFitsLaptop()
        try expectProperties()
    }

    private static func expectProperties() throws {
        var rng: UInt64 = 0x517C_C1B7_2722_0A95
        func nextInt(_ lo: Int, _ hi: Int) -> Int {
            rng = rng &* 6364136223846793005 &+ 1442695040888963407
            return lo + Int(rng % UInt64(hi - lo + 1))
        }
        let pool = SourceID.allCases.map(\.rawValue) + ["unknown", "", "dup"]
        for _ in 0..<200 {
            let raw = (0..<nextInt(0, 10)).map { _ in pool[nextInt(0, pool.count - 1)] }
            let norm = normalizeSourceOrder(raw)
            if norm.count != SourceID.allCases.count || Set(norm) != Set(SourceID.allCases) {
                throw SettingsFormLayoutTestFailure(description: "normalizeSourceOrder 非双射排列")
            }
            if normalizeSourceOrder(norm.map(\.rawValue)) != norm {
                throw SettingsFormLayoutTestFailure(description: "normalizeSourceOrder 不幂等")
            }
            let contentW = Double(nextInt(200, 700))
            let qw = Double(nextInt(40, 120)), aw = Double(nextInt(40, 100)), sw = Double(nextInt(60, 140))
            let stW = Double(nextInt(0, 400))
            let placement = actionRowStatusPlacement(contentWidth: contentW, quitWidth: qw, applyWidth: aw, saveCloseWidth: sw, statusWidth: stW)
            if case .inline(let maxW) = placement {
                if maxW <= 0 || stW > maxW || qw + actionRowMinSideGap + stW + actionRowSpacing * 2 + aw + sw > contentW + 1e-6 {
                    throw SettingsFormLayoutTestFailure(description: "inline 状态布局溢出")
                }
            }
        }
    }

    private static func expectSections() throws {
        if sections.dropLast().contains(where: { $0.advanced }) || sections.last?.advanced != true {
            throw SettingsFormLayoutTestFailure(description: "「高级」应是最后一区，并且默认不排在常用项前面")
        }
        let primary = sections.filter { !$0.advanced }
        let advanced = sections.filter(\.advanced)
        if advanced.count != 1 || advanced[0].title != "高级" {
            throw SettingsFormLayoutTestFailure(description: "应只有一个「高级」区")
        }
        if primary.map(\.title) != ["数据源", "凭据与充值", "通知", "阈值", "更新", "显示"] {
            throw SettingsFormLayoutTestFailure(description: "常用分区顺序不对：\(primary.map(\.title))")
        }
        if !advancedStartsCollapsed {
            throw SettingsFormLayoutTestFailure(description: "高级区应默认折起，钥匙串和路径不出现在首屏")
        }

        let primaryRows = primary.flatMap(\.rows)
        let advancedRows = advanced.flatMap(\.rows)
        let described = sections.flatMap(\.rows).map { String(describing: $0) }
        if Set(described).count != described.count {
            throw SettingsFormLayoutTestFailure(description: "同一行出现了两次")
        }

        if primaryRows.compactMap(sourceID) != defaultSourceOrder {
            throw SettingsFormLayoutTestFailure(description: "数据源开关应在首屏，默认顺序为 ChatGPT、Claude、Antigravity、Cursor、DeepSeek、Command Code")
        }
        if normalizeSourceOrder(nil) != defaultSourceOrder {
            throw SettingsFormLayoutTestFailure(description: "没有保存顺序时应使用默认顺序")
        }
        if normalizeSourceOrder(["deepseek", "deepseek", "nope", "codex"]).map(\.rawValue)
            != ["deepseek", "codex", "claude", "agy", "cursor", "commandcode"] {
            throw SettingsFormLayoutTestFailure(description: "顺序规范化应去重、丢掉未知项并补全")
        }
        if usagePanelOrder(normalizeSourceOrder(["cursor", "agy", "codex"])).map(\.rawValue)
            != ["cursor", "codex", "claude", "deepseek", "commandcode"] {
            throw SettingsFormLayoutTestFailure(description: "用量面板顺序不应包含 Antigravity")
        }
        for source in SourceID.allCases where advancedRows.contains(.source(source)) {
            throw SettingsFormLayoutTestFailure(description: "\(source.title) 不应放进高级")
        }
        for row in [Row.refreshPreset, .notifications, .autoUpdate, .showBars, .warn, .danger, .lowBalance, .checkUpdate]
            where !primaryRows.contains(row) || advancedRows.contains(row) {
            throw SettingsFormLayoutTestFailure(description: "常用开关或阈值不在首屏：\(row)")
        }
        if let displaySection = sections.first(where: { $0.title == "显示" }),
           displaySection.rows != [.refreshPreset, .showBars, .barWidth] {
            throw SettingsFormLayoutTestFailure(description: "「显示」区的刷新频率、进度条开关和格数顺序不对")
        }
        if refreshPresetTitles != ["自动（推荐）", "节能", "仅手动"] {
            throw SettingsFormLayoutTestFailure(description: "刷新频率三档文案不对：\(refreshPresetTitles)")
        }
        for row in [Row.deepseekService, .claudeService, .commandcodeService, .cacheFetch, .configPath]
            where primaryRows.contains(row) || !advancedRows.contains(row) {
            throw SettingsFormLayoutTestFailure(description: "钥匙串、缓存或配置路径不应出现在首屏：\(row)")
        }
        if advancedRows.first != .advancedHint || advancedRows.last != .configPath {
            throw SettingsFormLayoutTestFailure(description: "高级区应以短说明开头，配置路径放在最后")
        }
        if notificationSection?.rows != [.notifications, .notificationsDeplete,
                                         .notificationsResetRecovery, .notificationsAuthExpired,
                                         .notificationHelp]
            || updateSection?.rows.contains(.updateHelp) != true {
            throw SettingsFormLayoutTestFailure(description: "通知子项顺序或更新的短说明位置不对")
        }
        if notificationsEnabledTitle != "开启额度预警通知"
            || notificationsDepleteTitle != "即将耗尽提醒"
            || notificationsDepleteLeadTitles != ["15 分钟", "30 分钟", "60 分钟"]
            || notificationsResetRecoveryTitle != "满额重置恢复提醒"
            || notificationsResetRecoveryHelp != "仅在额度用尽后迎来窗口重置时提醒一次"
            || notificationsAuthExpiredTitle != "登录过期提醒"
            || notificationChildrenIndent != 20 || notificationSubHelpIndent != 12 {
            throw SettingsFormLayoutTestFailure(description: "通知子控件文案或缩进基准不对")
        }
        guard let credSection = sections.first(where: { $0.title == "凭据与充值" }) else {
            throw SettingsFormLayoutTestFailure(description: "缺少「凭据与充值」分区")
        }
        if credSection.advanced
            || credSection.rows != [.credential(.cursor), .credential(.deepseek),
                                    .credential(.commandcode), .commandcodeHelp, .credentialHelp] {
            throw SettingsFormLayoutTestFailure(description: "「凭据与充值」行顺序或位置不对：\(credSection)")
        }
        if CredentialKind.claude.defaultService != "claude-session-key"
            || CredentialKind.cursor.defaultService != "cursor-access-token"
            || CredentialKind.deepseek.defaultService != "deepseek-api-key"
            || CredentialKind.commandcode.defaultService != "commandcode-api-key" {
            throw SettingsFormLayoutTestFailure(description: "凭据默认钥匙串服务名不对")
        }
        if CredentialStatus(wireValue: "configured") != .configured
            || CredentialStatus(wireValue: "missing") != .missing
            || CredentialStatus(wireValue: "invalid") != .invalid
            || CredentialStatus(wireValue: "other") != nil {
            throw SettingsFormLayoutTestFailure(description: "凭据状态 wireValue 解析不对")
        }
        if CredentialStatus.configured.badgeText != "已配置"
            || CredentialStatus.missing.badgeText != "未配置"
            || CredentialStatus.invalid.badgeText != "登录已过期" {
            throw SettingsFormLayoutTestFailure(description: "凭据状态胶囊文案不对（401/403 应为登录已过期）")
        }
        if credentialButtonTitle(for: .claude, status: .missing) != "配置密钥…"
            || credentialButtonTitle(for: .claude, status: .configured) != "更换密钥…"
            || credentialButtonTitle(for: .claude, status: .invalid) != "更换密钥…"
            || credentialButtonTitle(for: .cursor, status: .missing) != "配置 Token…"
            || credentialButtonTitle(for: .cursor, status: .configured) != "更换 Token…"
            || credentialButtonTitle(for: .deepseek, status: .missing) != "配置密钥…"
            || credentialButtonTitle(for: .deepseek, status: .configured) != "更换密钥…"
            || credentialButtonTitle(for: .commandcode, status: .missing) != "配置密钥…"
            || credentialButtonTitle(for: .commandcode, status: .configured) != "更换密钥…"
            || credentialButtonTitle(for: .commandcode, status: .invalid) != "更换密钥…" {
            throw SettingsFormLayoutTestFailure(description: "凭据按钮文案不对")
        }
        if fieldLabel(for: .deepseekService) != "DeepSeek 钥匙串服务名"
            || fieldLabel(for: .claudeService) != "Claude 钥匙串服务名"
            || fieldLabel(for: .commandcodeService) != "Command Code 钥匙串服务名"
            || fieldLabel(for: .cacheFetch) != "网络缓存（秒）"
            || fieldLabel(for: .refreshPreset) != "刷新频率"
            || fieldLabel(for: .configPath) != "配置文件" {
            throw SettingsFormLayoutTestFailure(description: "字段名称不对")
        }
    }

    private static func expectCopy() throws {
        let expectedNotification = "达到预警、危险、即将耗尽、满额重置恢复或登录过期时各提醒一次。同一重置周期不重复。关掉后不再发送。"
        let expectedCredential = "密钥仅写入本机钥匙串，不保存在配置文件中；更换后会立即校验并刷新，无需点击「应用」。"
        let expectedCommandcode = "API Key 获取路径：commandcode.ai → Studio → API Keys。只存本机钥匙串，不读取命令行登录文件。"
        let expectedUpdate = "默认只在菜单提示，点一下打开 Release 页面。勾选并保存后，确认过才会安装，配置和缓存会保留。"
        let expectedSave = "「应用」写入后不关窗口，下一轮刷新生效。「保存并关闭」成功后才关闭。直接关掉不会保存。"
        let expectedAdvanced = "服务名要和钥匙串条目一致。网络缓存最低 60 秒，一般不用改。"
        if notificationHelp != expectedNotification || credentialHelp != expectedCredential
            || commandcodeHelp != expectedCommandcode
            || updateHelp != expectedUpdate || saveHelp != expectedSave || advancedHint != expectedAdvanced {
            throw SettingsFormLayoutTestFailure(description: "说明文案应是短句")
        }
        for text in [notificationHelp, credentialHelp, commandcodeHelp, updateHelp, saveHelp, advancedHint] {
            if text.contains("/") || text.contains("~") || text.count > 80 {
                throw SettingsFormLayoutTestFailure(description: "说明里不该出现完整路径，也应保持短句：\(text)")
            }
        }
        if !saveHelp.contains(applyTitle) || !saveHelp.contains(saveAndCloseTitle) {
            throw SettingsFormLayoutTestFailure(description: "保存说明应同时提到「应用」和「保存并关闭」")
        }
        if applyTitle != "应用" || saveAndCloseTitle != "保存并关闭" {
            throw SettingsFormLayoutTestFailure(description: "按钮标题应保持「应用」和「保存并关闭」")
        }
    }

    private static func expectAnchors() throws {
        let expected: [SourceID: Row] = [
            .codex: .source(.codex),
            .claude: .source(.claude),
            .agy: .source(.agy),
            .cursor: .credential(.cursor),
            .deepseek: .credential(.deepseek),
            .commandcode: .credential(.commandcode),
        ]
        let allRows = sections.flatMap(\.rows)
        for source in SourceID.allCases {
            let row = settingsAnchorRow(for: source)
            if expected[source] != row {
                throw SettingsFormLayoutTestFailure(description: "\(source.rawValue) 的「去设置…」锚点行不对：\(row)")
            }
            if allRows.filter({ $0 == row }).count != 1 {
                throw SettingsFormLayoutTestFailure(description: "\(source.rawValue) 的锚点行必须在设置窗里唯一出现")
            }
            if settingsAnchorRow(forSourceRaw: source.rawValue) != row {
                throw SettingsFormLayoutTestFailure(description: "按源 rawValue 映射锚点行失败：\(source.rawValue)")
            }
        }
        if settingsAnchorRow(forSourceRaw: "unknown") != nil {
            throw SettingsFormLayoutTestFailure(description: "未知来源不应映射到锚点行")
        }
        if anchorHighlightDuration != 1.9 || anchorScrollDuration <= 0 || anchorHighlightCornerRadius != 6 {
            throw SettingsFormLayoutTestFailure(description: "锚点高亮/滚动参数应保持约 1.9s 与 6pt 圆角")
        }
        if anchorScrollOrigin(targetY: 300, targetHeight: 40, viewportHeight: 400, contentHeight: 1200) != 120 {
            throw SettingsFormLayoutTestFailure(description: "目标行应居中滚动")
        }
        if anchorScrollOrigin(targetY: 50, targetHeight: 40, viewportHeight: 400, contentHeight: 1200) != 0 {
            throw SettingsFormLayoutTestFailure(description: "顶部目标不应滚过文档起点")
        }
        if anchorScrollOrigin(targetY: 1100, targetHeight: 40, viewportHeight: 400, contentHeight: 1200) != 800 {
            throw SettingsFormLayoutTestFailure(description: "底部目标不应滚过文档末尾")
        }
        if anchorScrollOrigin(targetY: 200, targetHeight: 20, viewportHeight: 100, contentHeight: 300) != 160 {
            throw SettingsFormLayoutTestFailure(description: "视口小于目标边距时应保持 20pt 顶部留白")
        }
    }

    private static func expectCloseBehavior() throws {
        if shouldCloseWindow(after: .apply, succeeded: true)
            || shouldCloseWindow(after: .apply, succeeded: false)
            || shouldCloseWindow(after: .saveAndClose, succeeded: false) {
            throw SettingsFormLayoutTestFailure(description: "「应用」不应关窗口；校验失败时「保存并关闭」也不应关")
        }
        if !shouldCloseWindow(after: .saveAndClose, succeeded: true) {
            throw SettingsFormLayoutTestFailure(description: "「保存并关闭」只在写入成功后关闭")
        }
    }

    private static func expectOnboardingGuideDecision() throws {
        // 升级老用户：未完成引导但已有可配置数据源 → 锚点定位，不重播引导。
        if shouldPlayOnboardingGuide(isFinished: false, allSourcesUnconfigured: false, autoShow: true)
            || shouldPlayOnboardingGuide(isFinished: false, allSourcesUnconfigured: false, autoShow: false) {
            throw SettingsFormLayoutTestFailure(description: "升级老用户点击「去设置…」不应自动弹出引导")
        }
        // 纯新用户：全部数据源未配置且未完成引导 → 自动弹出引导。
        if !shouldPlayOnboardingGuide(isFinished: false, allSourcesUnconfigured: true, autoShow: true) {
            throw SettingsFormLayoutTestFailure(description: "纯新用户应自动弹出引导")
        }
        // 已完成/跳过引导、或非自动引导场景 → 不自动弹出。
        if shouldPlayOnboardingGuide(isFinished: true, allSourcesUnconfigured: true, autoShow: false)
            || shouldPlayOnboardingGuide(isFinished: true, allSourcesUnconfigured: false, autoShow: true)
            || shouldPlayOnboardingGuide(isFinished: false, allSourcesUnconfigured: true, autoShow: false) {
            throw SettingsFormLayoutTestFailure(description: "已完成引导或非自动引导场景不应重播引导")
        }
    }

    private static func expectQuitAndActionRow() throws {
        if quitTitle != "退出 Wane" || updateInstallingStatus != "正在安装更新，请稍候"
            || configErrorHelp != "没有改动文件。修好 config.json 后关掉窗口再打开。" {
            throw SettingsFormLayoutTestFailure(description: "退出按钮、更新中提示或配置兜底说明文案不对")
        }
        let normal = quitControlState(isInstallingUpdate: false)
        if normal.title != quitTitle || !normal.isEnabled || normal.statusOverride != nil
            || normal.toolTip != nil || normal.accessibilityHelp != nil {
            throw SettingsFormLayoutTestFailure(description: "正常状态下退出按钮应可用且不带更新提示")
        }
        let installing = quitControlState(isInstallingUpdate: true)
        if installing.title != quitTitle || installing.isEnabled
            || installing.statusOverride != updateInstallingStatus
            || installing.toolTip != updateInstallingStatus
            || installing.accessibilityHelp != updateInstallingStatus {
            throw SettingsFormLayoutTestFailure(description: "安装更新期间应禁用退出并按原文提示")
        }
        if quitAction(isInstallingUpdate: false) != .quitWithoutSaving
            || quitAction(isInstallingUpdate: true) != .ignore {
            throw SettingsFormLayoutTestFailure(description: "正常时退出应直接放弃草稿，更新中应忽略")
        }

        let contentWidth = actionRowContentWidth()
        if contentWidth != 400 {
            throw SettingsFormLayoutTestFailure(description: "440pt 窗宽扣掉左右 20pt 后应剩 400pt")
        }
        let quitWidth = 92.0
        let applyWidth = 60.0
        let saveCloseWidth = 108.0
        let minimumWidth = actionRowMinimumWidth(
            quitWidth: quitWidth, applyWidth: applyWidth, saveCloseWidth: saveCloseWidth)
        if minimumWidth > contentWidth {
            throw SettingsFormLayoutTestFailure(description: "三按钮与 24pt 最小间距应能放进 400pt")
        }
        if minimumWidth != quitWidth + 24 + applyWidth + saveCloseWidth + 8 {
            throw SettingsFormLayoutTestFailure(description: "操作行最小宽度应保留 24pt 左右间距和 8pt 按钮间距")
        }
        let expectedInlineMax = contentWidth - quitWidth - 24 - applyWidth - saveCloseWidth - 16
        if actionRowStatusPlacement(
            contentWidth: contentWidth, quitWidth: quitWidth, applyWidth: applyWidth,
            saveCloseWidth: saveCloseWidth, statusWidth: 40) != .inline(maxWidth: expectedInlineMax) {
            throw SettingsFormLayoutTestFailure(description: "短状态文字应留在右侧按钮组内")
        }
        if actionRowStatusPlacement(
            contentWidth: contentWidth, quitWidth: quitWidth, applyWidth: applyWidth,
            saveCloseWidth: saveCloseWidth, statusWidth: expectedInlineMax) != .inline(maxWidth: expectedInlineMax) {
            throw SettingsFormLayoutTestFailure(description: "刚好放下的状态文字不应被挪走")
        }
        if actionRowStatusPlacement(
            contentWidth: contentWidth, quitWidth: quitWidth, applyWidth: applyWidth,
            saveCloseWidth: saveCloseWidth, statusWidth: expectedInlineMax + 1) != .aboveRow {
            throw SettingsFormLayoutTestFailure(description: "超长状态文字应挪到操作行上方，不能挤压按钮")
        }
        if quitWidth + 24 + 40 + 8 + applyWidth + 8 + saveCloseWidth > contentWidth {
            throw SettingsFormLayoutTestFailure(description: "行内状态文字与按钮组不应挤占两侧 24pt 间距")
        }
    }

    private static func expectHeightFitsLaptop() throws {
        let screen = 900.0
        let visible = referenceVisibleHeight(screenHeight: screen)
        if visible + referenceMenuBarHeight + referenceDockHeight != screen {
            throw SettingsFormLayoutTestFailure(description: "900 点屏幕的可见高度估算不一致")
        }
        if referenceVisibleHeight() != visible {
            throw SettingsFormLayoutTestFailure(description: "缺省应按 900 点屏幕估算可见高度")
        }
        let cap = maxContentHeight(visibleHeight: visible)
        if contentHeight(fitting: 2000, visibleHeight: visible) != cap {
            throw SettingsFormLayoutTestFailure(description: "超出屏幕的内容区应被限制在可见高度内")
        }
        if contentHeight(fitting: 400, visibleHeight: visible) != 400 {
            throw SettingsFormLayoutTestFailure(description: "内容不满一屏时应按内容收缩窗口")
        }
        if contentHeight(fitting: 10, visibleHeight: visible) != minimumContentHeight {
            throw SettingsFormLayoutTestFailure(description: "过短的内容仍应留下最小高度")
        }
        let frame = cap + titleBarHeight
        if frame > visible || frame + referenceMenuBarHeight + referenceDockHeight > screen {
            throw SettingsFormLayoutTestFailure(description: "约 900 点高的屏幕上，窗口框会超出屏幕：内容区 \(cap)")
        }
        if windowWidth != 440 {
            throw SettingsFormLayoutTestFailure(description: "设置窗口宽度应保持 440")
        }
    }

    private static var notificationSection: Section? {
        sections.first { $0.title == "通知" }
    }

    private static var updateSection: Section? {
        sections.first { $0.title == "更新" }
    }

    private static func sourceID(_ row: Row) -> SourceID? {
        if case .source(let source) = row { return source }
        return nil
    }
}

@main
struct SettingsFormLayoutSelfTestMain {
    static func main() {
        exit(SettingsFormLayout.selfTest())
    }
}
