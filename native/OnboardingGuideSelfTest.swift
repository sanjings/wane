// 不编进 App。本机：
// swiftc -parse-as-library -o /tmp/onboarding-guide-test \
//   native/SettingsFormLayout.swift native/OnboardingGuide.swift \
//   native/OnboardingGuideSelfTest.swift && /tmp/onboarding-guide-test

import Foundation

private struct OnboardingGuideTestFailure: Error, CustomStringConvertible {
    let description: String
}

extension OnboardingGuide {
    static func selfTest() -> Int32 {
        do {
            try runSelfTest()
            print("onboarding guide self-test ok")
            return 0
        } catch {
            fputs("\(error)\n", stderr)
            return 1
        }
    }

    private static func expect(_ condition: Bool, _ message: String) throws {
        if !condition {
            throw OnboardingGuideTestFailure(description: message)
        }
    }

    private static func runSelfTest() throws {
        precondition(codexDescription("正常") == "就绪")
        precondition(codexDescription("未登录 Codex") == "已安装，待登录")
        precondition(codexDescription("未安装 Codex") == "未安装 Codex")
        try expectCopyAndOrder()
        try expectAutoShowConditions()
        try expectSkipAllFinishes()
        try expectCompleteConfigFinishes()
        try expectResumePartialProgress()
        try expectManualReopen()
        try expectEnvironmentChecks()
        try expectAgyResultMapping()
    }

    private static func expectCopyAndOrder() throws {
        try expect(Source.allCases == [.codex, .claude, .agy, .cursor, .deepseek, .commandcode],
                   "引导步骤顺序应与默认数据源顺序一致")
        for source in Source.allCases {
            try expect(!source.title.isEmpty, "\(source) 缺少标题")
            try expect(!source.verifyHeading.isEmpty, "\(source) 缺少验证小标题")
            try expect(!source.why.isEmpty && !source.how.isEmpty && !source.verify.isEmpty,
                       "\(source) 的为什么/怎么获得/立即验证说明不能为空")
        }
        try expect(Source.codex.title == "ChatGPT（Codex）"
                       && Source.claude.title == "Claude"
                       && Source.agy.title == "Antigravity"
                       && Source.cursor.title == "Cursor / Grok Bot"
                       && Source.deepseek.title == "DeepSeek"
                       && Source.commandcode.title == "Command Code",
                   "各数据源标题应保持不变")
        try expect(Source.codex.verifyHeading == "检查登录状态"
                       && Source.claude.verifyHeading == "启用串接"
                       && Source.agy.verifyHeading == "验证额度"
                       && Source.cursor.verifyHeading == "填入后立即验证"
                       && Source.deepseek.verifyHeading == "填入后立即验证"
                       && Source.commandcode.verifyHeading == "填入后立即验证",
                   "各数据源验证小标题应与模式一致")
        try expect(Source.codex.credentialKind == nil && Source.claude.credentialKind == nil && Source.agy.credentialKind == nil,
                   "ChatGPT、Claude（statusLine）与 Antigravity 不引导提取钥匙串凭据")
        try expect(Source.cursor.credentialKind == .cursor
                       && Source.deepseek.credentialKind == .deepseek
                       && Source.commandcode.credentialKind == .commandcode,
                   "Cursor / DeepSeek / Command Code 靠钥匙串凭据")
        try expect(Source.claude.how.contains("Claude Code") && !Source.claude.how.contains("sessionKey")
                       && Source.cursor.how.contains("Bearer")
                       && Source.deepseek.how.contains("sk-") && Source.codex.how.contains("Codex CLI")
                       && Source.agy.how.contains("agy")
                       && Source.commandcode.how.contains("commandcode.ai")
                       && Source.commandcode.how.contains("Studio")
                       && Source.commandcode.how.contains("API Keys"),
                   "每一步都应说明凭据或环境怎么获得，Claude 引导使用官方 Claude Code 而不引导提取 sessionKey")
        try expect(!Source.claude.verify.isEmpty && Source.claude.verify.contains("启用并串接")
                       && Source.commandcode.verify.contains("立即验证")
                       && Source.commandcode.why.contains("5 小时")
                       && Source.commandcode.why.contains("周额度")
                       && !Source.commandcode.why.contains("每周")
                       && Source.commandcode.why.contains("月度"),
                   "Claude 引导应说明启用并串接，Command Code 应说明三类额度")
    }

    private static func expectAutoShowConditions() throws {
        try expect(shouldAutoShow(finishedBefore: false, firstOpen: true, allSourcesUnconfigured: false),
                   "首次打开设置时应自动显示引导")
        try expect(shouldAutoShow(finishedBefore: false, firstOpen: false, allSourcesUnconfigured: true),
                   "所有数据源都未配置时应自动显示引导")
        try expect(!shouldAutoShow(finishedBefore: false, firstOpen: false, allSourcesUnconfigured: false),
                   "非首次且已有已配置数据源时不应自动显示")
        try expect(!shouldAutoShow(finishedBefore: true, firstOpen: true, allSourcesUnconfigured: true),
                   "全部跳过或完成后不应再自动显示")

        let (defaults, name) = makeDefaults()
        defer { clear(defaults, name) }
        let store = Store(defaults: defaults)
        try expect(!store.hasOpenedSettings, "新机器还没打开过设置")
        try expect(store.shouldAutoShow(allSourcesUnconfigured: false),
                   "第一次打开设置应自动显示引导")
        try expect(store.hasOpenedSettings, "打开过设置后应记录")
        try expect(!store.shouldAutoShow(allSourcesUnconfigured: false),
                   "第二次打开设置且并非全未配置时不应自动显示")
        let store2 = Store(defaults: defaults)
        store2.isFinished = true
        try expect(!store2.shouldAutoShow(allSourcesUnconfigured: true),
                   "完成过引导后即使全未配置也不自动显示")
    }

    private static func expectSkipAllFinishes() throws {
        let (defaults, name) = makeDefaults()
        defer { clear(defaults, name) }
        let store = Store(defaults: defaults)
        var session = store.resumeSession()
        try expect(session.current == .codex && session.position == 1,
                   "引导应从第一个数据源开始")
        try expect(session.skipCurrent() == .codex, "跳过应返回当前数据源")
        try expect(session.current == .claude && session.position == 2,
                   "跳过后应进入下一步")
        store.save(session)
        try expect(!store.isFinished, "只跳过一步时引导还未结束")

        while let skipped = session.skipCurrent() {
            _ = skipped
            store.save(session)
        }
        try expect(session.isComplete, "全部跳过后引导应结束")
        try expect(store.isFinished, "全部跳过后应记录完成，不再自动出现")
        try expect(store.doneSources == Set(Source.allCases), "全部跳过应记录每一步")
        try expect(!store.shouldAutoShow(allSourcesUnconfigured: true),
                   "全部跳过之后不应自动出现")
    }

    private static func expectCompleteConfigFinishes() throws {
        let (defaults, name) = makeDefaults()
        defer { clear(defaults, name) }
        let store = Store(defaults: defaults)
        var session = store.resumeSession()
        try expect(session.completeCurrent() == .codex, "完成配置应消耗当前步骤")
        store.save(session)
        try expect(session.current == .claude, "完成配置后进入下一步")
        try expect(!store.isFinished, "尚未走完时不应标记完成")

        _ = session.skipCurrent()
        while session.current != nil {
            _ = session.completeCurrent()
        }
        store.save(session)
        try expect(session.isComplete && store.isFinished,
                   "全部完成配置或跳过后应标记完成")
        try expect(store.doneSources == Set(Source.allCases), "完成配置的步骤也应记录")
        try expect(!store.shouldAutoShow(allSourcesUnconfigured: true),
                   "完成后不应自动出现")
    }

    private static func expectResumePartialProgress() throws {
        let (defaults, name) = makeDefaults()
        defer { clear(defaults, name) }
        let store = Store(defaults: defaults)
        let _ = store.shouldAutoShow(allSourcesUnconfigured: true)
        var session = store.resumeSession()
        _ = session.skipCurrent()
        _ = session.completeCurrent()
        store.save(session)
        try expect(store.doneSources == [.codex, .claude], "已处理的步骤应落盘")

        let resumed = Store(defaults: defaults).resumeSession()
        try expect(resumed.current == .agy && resumed.position == 3,
                   "再次打开设置应从未处理的步骤继续")
        try expect(store.shouldAutoShow(allSourcesUnconfigured: true),
                   "尚未走完且全未配置时仍应自动显示")
    }

    private static func expectManualReopen() throws {
        let (defaults, name) = makeDefaults()
        defer { clear(defaults, name) }
        let store = Store(defaults: defaults)
        var session = store.resumeSession()
        while session.current != nil {
            _ = session.skipCurrent()
        }
        store.save(session)
        try expect(store.isFinished, "走完后应标记完成")

        let manual = store.manualSession()
        try expect(manual.current == .codex && manual.done.isEmpty,
                   "手动再次打开应从头展示每一步")
        try expect(store.isFinished, "手动再次打开不改变已完成的自动显示策略")

        let focused = store.manualSession(focus: .deepseek)
        try expect(focused.current == .deepseek && focused.sources.count == Source.allCases.count,
                   "从菜单「去设置…」进入时应先展示对应数据源，并保留其余步骤")
        try expect(Set(focused.sources) == Set(Source.allCases), "聚焦不应丢步骤")

        var rerun = manual
        while rerun.current != nil {
            _ = rerun.completeCurrent()
        }
        store.save(rerun)
        try expect(store.isFinished && store.doneSources == Set(Source.allCases),
                   "手动完成后仍保持完成状态")
    }

    private static func expectEnvironmentChecks() throws {
        let tempBase = ProcessInfo.processInfo.environment["TMPDIR"] ?? NSTemporaryDirectory()
        let root = URL(fileURLWithPath: tempBase, isDirectory: true)
            .appendingPathComponent("wane-onboarding-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        try expect(!Environment.codexConfigured(home: root.path, searchPaths: []),
                   "没有 codex 可执行文件时应视为未配置")
        let binDir = root.appendingPathComponent(".local/bin", isDirectory: true)
        try FileManager.default.createDirectory(at: binDir, withIntermediateDirectories: true)
        let codex = binDir.appendingPathComponent("codex")
        try "x".write(to: codex, atomically: true, encoding: .utf8)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: codex.path)
        try expect(Environment.codexConfigured(home: root.path, searchPaths: [binDir.path]),
                   "存在 codex 可执行文件时应视为已配置")

        let bin = root.appendingPathComponent("bin", isDirectory: true)
        try FileManager.default.createDirectory(at: bin, withIntermediateDirectories: true)
        try expect(Environment.agyExecutable(searchPaths: [bin.path]) == nil,
                   "没有 agy 时不应找到")
        let agy = bin.appendingPathComponent("agy")
        try Data("#!/bin/sh\n".utf8).write(to: agy)
        try expect(Environment.agyExecutable(searchPaths: [bin.path]) == nil,
                   "没有执行权限的 agy 不应算可用")
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: agy.path)
        try expect(Environment.agyExecutable(searchPaths: [bin.path]) == agy.path,
                   "可执行的 agy 应被找到")
        try expect(Environment.configured(.agy, home: root.path, agyPaths: [bin.path]),
                   "环境检查应覆盖 Antigravity")
        try expect(Environment.configured(.codex, home: root.path, codexPaths: [binDir.path]),
                   "环境检查应覆盖 ChatGPT")
        try expect(!Environment.configured(.cursor, home: root.path)
                       && !Environment.configured(.deepseek, home: root.path)
                       && !Environment.configured(.claude, home: root.path)
                       && !Environment.configured(.commandcode, home: root.path),
                   "凭据类数据源不按本机环境判断，也不读取命令行登录文件")
    }

    private static func expectAgyResultMapping() throws {
        try expect(Source.agy.verify == "点击『立即验证』时，Wane 会尝试通过 agy 查询 Antigravity 额度。"
                       && Source.agy.verifyHeading == "验证额度",
                   "Antigravity 验证说明与小标题应为已批准的逐字文案")
        let success = OnboardingGuide.agyCheckResult(ok: true, error: nil)
        try expect(success == .success && success.notice == nil,
                   "Antigravity 验证成功无需错误提示")

        let notInstalled = OnboardingGuide.agyCheckResult(ok: false, error: "未安装")
        try expect(notInstalled == .notInstalled, "未安装应映射为未安装")
        try expect(notInstalled.notice?.contains("安装") == true, "未安装应复用安装提示")

        let paused = OnboardingGuide.agyCheckResult(ok: false, error: "已暂停：锁屏、睡眠或离线期间不验证")
        try expect(paused == .paused("已暂停：锁屏、睡眠或离线期间不验证"), "暂停应映射为暂停")
        try expect(paused.notice == "已暂停：锁屏、睡眠或离线期间不验证", "暂停应复用现有准确提示")

        let rateLimited = OnboardingGuide.agyCheckResult(ok: false, error: "请求受限，稍后自动重试")
        try expect(rateLimited == .rateLimited("请求受限，稍后自动重试"), "限流应映射为限流")
        try expect(rateLimited.notice == "请求受限，稍后自动重试", "限流应复用现有准确提示")

        let notLoggedIn = OnboardingGuide.agyCheckResult(ok: false, error: "未登录")
        try expect(notLoggedIn == .notLoggedIn, "未登录应映射为未登录")
        try expect(notLoggedIn.notice == "未登录", "未登录应复用现有准确提示")
        let forbidden = OnboardingGuide.agyCheckResult(ok: false, error: "HTTP 403 Forbidden")
        try expect(forbidden == .notLoggedIn, "HTTP 403 是鉴权失败依据，应映射为未登录")
        try expect(forbidden.notice == "未登录", "鉴权失败应复用现有未登录反馈")

        let permissionDenied = OnboardingGuide.agyCheckResult(ok: false, error: "permission denied")
        try expect(permissionDenied == .failed("permission denied"),
                   "单纯权限拒绝不应映射为鉴权失败")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: permissionDenied) == .missing,
                   "单纯权限拒绝不应显示登录已过期")
        try expect(permissionDenied.notice == "permission denied",
                   "单纯权限拒绝应复用原错误反馈")

        let warningPermissionDenied = OnboardingGuide.agyCheckResult(
            ok: false, error: "WARNING: 403 permission denied")
        try expect(warningPermissionDenied == .failed("WARNING: 403 permission denied"),
                   "带警告前缀的权限拒绝不应映射为鉴权失败")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: warningPermissionDenied) == .missing,
                   "带警告前缀的权限拒绝不应显示登录已过期")

        let warningHttp401 = OnboardingGuide.agyCheckResult(
            ok: false, error: "WARNING: HTTP 401 Unauthorized")
        try expect(warningHttp401 == .notLoggedIn, "警告前缀 HTTP 401 应映射为未登录")
        try expect(warningHttp401.notice == "未登录", "警告前缀 HTTP 401 应复用未登录反馈")
        let warningHttp403 = OnboardingGuide.agyCheckResult(
            ok: false, error: "WARNING: HTTP 403 Forbidden")
        try expect(warningHttp403 == .notLoggedIn, "警告前缀 HTTP 403 应映射为未登录")
        let warnUsage403 = OnboardingGuide.agyCheckResult(
            ok: false, error: "[WARN] usage request failed: HTTP 403 Forbidden")
        try expect(warnUsage403 == .notLoggedIn, "[WARN] 行内的 HTTP 403 应映射为未登录")
        let warnPleaseLogin = OnboardingGuide.agyCheckResult(
            ok: false, error: "[WARN] Please log in to continue")
        try expect(warnPleaseLogin == .notLoggedIn, "[WARN] 明确登录提示应映射为未登录")
        let warningLoginRequired = OnboardingGuide.agyCheckResult(
            ok: false, error: "warning: login required")
        try expect(warningLoginRequired == .notLoggedIn, "警告前缀的 login required 不应整行忽略")

        let warningOnly = OnboardingGuide.agyCheckResult(ok: false, error: "optional plugin: login required")
        try expect(warningOnly != .notLoggedIn, "无关警告不应映射为未登录")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: warningOnly) != .invalid,
                   "无关警告不应显示登录已过期")
        let splitPluginLine = OnboardingGuide.agyCheckResult(
            ok: false, error: "login required (optional plugin)")
        try expect(splitPluginLine != .notLoggedIn, "分段的插件警告行不应映射为未登录")
        let mixedPrompt = OnboardingGuide.agyCheckResult(
            ok: false, error: "optional plugin: login required\nPlease login: authentication required")
        try expect(mixedPrompt == .notLoggedIn, "警告行之外的明确登录提示仍应映射为未登录")

        let timeout = OnboardingGuide.agyCheckResult(ok: false, error: "查询超时")
        try expect(timeout == .failed("查询超时") && timeout.notice == "查询超时",
                   "普通超时应保留准确错误反馈")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: timeout) == .missing,
                   "普通超时不能映射为登录已过期")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: timeout).badgeText != "登录已过期",
                   "普通超时状态不应显示登录已过期")

        let parseFailure = OnboardingGuide.agyCheckResult(ok: false, error: "脚本返回了无法解析的结果")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: parseFailure) == .missing,
                   "解析失败不能映射为登录已过期")
        try expect(parseFailure.notice == "脚本返回了无法解析的结果",
                   "解析失败应保留准确错误反馈")

        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: nil) == .missing,
                   "仅检测到 agy 已安装不等于配置成功")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: false, result: nil) == .missing,
                   "未安装 agy 应为未配置")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: notLoggedIn) == .invalid
                       && notLoggedIn.notice == "未登录",
                   "仅鉴权失败依据显示登录已过期，并保留未登录提示")
        try expect(OnboardingGuide.agyEnvironmentStatus(installed: true, result: success) == .configured,
                   "真实校验成功后才显示已配置")

        let timeoutFeedback = OnboardingGuide.agyGuideFeedback(installed: true, result: timeout)
        try expect(timeoutFeedback.status == .missing
                       && timeoutFeedback.statusText == "当前状态：未配置"
                       && timeoutFeedback.notice == "查询超时",
                   "超时后的状态与提示应在同屏同时给出")
        let authFeedback = OnboardingGuide.agyGuideFeedback(installed: true, result: notLoggedIn)
        try expect(authFeedback.status == .invalid
                       && authFeedback.statusText == "当前状态：登录已过期"
                       && authFeedback.notice == "未登录",
                   "鉴权失败后的状态与提示应在同屏同时给出")
    }

    private static func makeDefaults() -> (UserDefaults, String) {
        let name = "wane.onboarding.selftest.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: name)!
        defaults.removePersistentDomain(forName: name)
        return (defaults, name)
    }

    private static func clear(_ defaults: UserDefaults, _ name: String) {
        defaults.removePersistentDomain(forName: name)
    }
}

@main
struct OnboardingGuideSelfTestMain {
    static func main() {
        exit(OnboardingGuide.selfTest())
    }
}
