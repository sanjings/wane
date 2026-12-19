// 不编进 App。本机：
// swiftc -parse-as-library -o /tmp/autostart-test \
//   native/AutoStart.swift native/AutoStartSelfTest.swift && /tmp/autostart-test

import Foundation

private struct AutoStartTestFailure: Error, CustomStringConvertible {
    let description: String
}

private struct FakeAutoStartError: Error {}

/// 隔离 fixture 用的假系统服务：只记录调用并返回预设状态，不触碰真实登录项。
private final class FakeAutoStartService: AutoStartService {
    var status: AutoStartSystemStatus
    var statusAfterRegister: AutoStartSystemStatus?
    var statusAfterUnregister: AutoStartSystemStatus?
    var registerError: Error?
    var unregisterError: Error?
    private(set) var registerCalls = 0
    private(set) var unregisterCalls = 0

    init(status: AutoStartSystemStatus) {
        self.status = status
    }

    func currentStatus() -> AutoStartSystemStatus { status }

    func register() throws {
        registerCalls += 1
        if let statusAfterRegister { status = statusAfterRegister }
        if let registerError { throw registerError }
    }

    func unregister() throws {
        unregisterCalls += 1
        if let statusAfterUnregister { status = statusAfterUnregister }
        if let unregisterError { throw unregisterError }
    }
}

private struct FakeEvidenceSource: AutoStartEvidenceSource {
    var receiptValue: AutoStartInstallReceipt
    var configExistsValue: Bool

    func receipt() -> AutoStartInstallReceipt { receiptValue }
    func configExists() -> Bool { configExistsValue }
}

private enum AutoStartSelfTest {
    static func run() -> Int32 {
        do {
            try runAll()
            print("autostart self-test ok")
            return 0
        } catch {
            fputs("\(error)\n", stderr)
            return 1
        }
    }

    private static func expect(_ condition: Bool, _ message: String) throws {
        if !condition {
            throw AutoStartTestFailure(description: message)
        }
    }

    private static func withStore(_ body: (AutoStartStore, UserDefaults) throws -> Void) throws {
        let suite = "wane.autostart.selftest.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        try body(AutoStartStore(defaults: defaults), defaults)
    }

    private static func withTempDir(_ body: (URL) throws -> Void) throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("wane-autostart-selftest-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        try body(dir)
    }

    private static func write(_ text: String, to url: URL) throws {
        try Data(text.utf8).write(to: url)
    }

    private static func receiptJSON(version: Int = 1, kind: String) -> String {
        "{\"version\":\(version),\"kind\":\"\(kind)\"}\n"
    }

    private static func freshEvidence(
        config: Bool = true
    ) -> FakeEvidenceSource {
        FakeEvidenceSource(receiptValue: .fresh, configExistsValue: config)
    }

    private static func unknownEvidence(
        config: Bool = true
    ) -> FakeEvidenceSource {
        FakeEvidenceSource(receiptValue: .missing, configExistsValue: config)
    }

    private static func runAll() throws {
        try expectStatusAndCopyMapping()
        try expectReceiptFileSource()
        try expectClassifierAndDecisionMatrix()
        try expectFreshInstallLaunchFlow()
        try expectExistingUpgradeAndUnknownPreserve()
        try expectFreshLaunchFailureEcho()
        try expectRefreshReadsSystemTruthWithoutMutation()
        try expectExplicitEnableAndDisable()
        try expectToggleFailureEcho()
        try expectUnsupportedSystemMacOS12Fallback()
        try expectStorePersistenceAndOnboardingIsolation()
    }

    private static func expectStatusAndCopyMapping() throws {
        let on = AutoStartPresentation.statusOnly(.enabled)
        try expect(on.isOn && on.status == .enabled && on.notice == .none
                       && on.actionText == nil && on.helperText == nil && on.isControlEnabled,
                   "系统已开启时开关应为开、可操作且无额外提示")

        let off = AutoStartPresentation.statusOnly(.notRegistered)
        try expect(!off.isOn && off.status == .notRegistered && off.notice == .none
                       && off.actionText == nil && off.isControlEnabled,
                   "系统未注册时开关应为关、可操作且无失败提示")
        try expect(off.helperText == AutoStartCopy.offHelp
                       && off.helperText == "登录后自动在菜单栏显示 Wane",
                   "未开启且无错误时应说明登录后自动显示在菜单栏")

        let approval = AutoStartPresentation.statusOnly(.requiresApproval)
        try expect(!approval.isOn && approval.isControlEnabled && approval.notice == .needsApproval
                       && approval.actionText == AutoStartCopy.approval
                       && approval.actionText == "请在系统设置的「登录项」中允许 Wane。"
                       && approval.helperText == nil,
                   "需批准时应显示关、可操作，并引导到系统设置的「登录项」允许 Wane")

        let notFound = AutoStartPresentation.statusOnly(.notFound)
        try expect(!notFound.isOn && notFound.isControlEnabled && notFound.notice == .notFound
                       && notFound.actionText == AutoStartCopy.enableFailure,
                   "找不到登录项时应显示关、可操作和开启失败提示")

        let unsupported = AutoStartPresentation.statusOnly(.unsupportedSystem)
        try expect(!unsupported.isOn && unsupported.status == .unsupportedSystem
                       && !unsupported.isControlEnabled
                       && unsupported.notice == .unsupportedSystem
                       && unsupported.actionText == AutoStartCopy.unsupportedSystem
                       && unsupported.helperText == nil,
                   "macOS 12 等不支持自动开启时开关应禁用并给出提示")

        try expect(AutoStartCopy.label == "开机时启动", "开关标签应为开机时启动")
        try expect(AutoStartCopy.enableFailure == "未能开启。请在系统设置中检查登录项。",
                   "开启失败文案应与设计稿一致")
        try expect(AutoStartCopy.disableFailure == "未能关闭。请在系统设置的登录项中关闭 Wane。",
                   "关闭失败文案应与设计稿一致")
        try expect(AutoStartCopy.unsupportedSystem.contains("此开关需要 macOS 13 或更新版本。")
                       && AutoStartCopy.unsupportedSystem.contains("系统偏好设置 → 用户与群组 → 登录项")
                       && AutoStartCopy.unsupportedSystem.contains("手动添加 Wane"),
                   "macOS 12 降级提示应包含版本条件并保留手动添加指引")

        // 首次引导短句（设计需求 03）：只按真实状态选句，未确认成功不承诺已自启。
        try expect(on.onboardingState == .enabled
                       && on.onboardingState.sentence == "Wane 会在登录后自动出现在菜单栏，不占用 Dock。",
                   "已确认开启时引导应说明登录后自动出现且不占 Dock")
        try expect(off.onboardingState == .notEnabled
                       && off.onboardingState.sentence == "Wane 显示在菜单栏，不占用 Dock。",
                   "主动关闭或状态未确认时引导不得承诺自动启动")
        try expect(approval.onboardingState == .requiresApproval
                       && approval.onboardingState.sentence
                           == "Wane 显示在菜单栏。要在登录时自动启动，请在系统设置的「登录项」中允许 Wane。",
                   "等待系统批准时引导应指向系统设置的登录项")
        try expect(unsupported.onboardingState == .notEnabled
                       && unsupported.onboardingState.sentence == "Wane 显示在菜单栏，不占用 Dock。",
                   "旧系统引导不得承诺自动启动")
        for failed in [AutoStartPresentation.statusOnly(.notFound),
                       AutoStartPresentation.make(status: .notRegistered, notice: .enableFailed)] {
            try expect(failed.onboardingState == .enableFailed
                           && failed.onboardingState.sentence
                               == "Wane 显示在菜单栏。未能开启自动启动，可稍后在 Wane 设置中重试。",
                       "开启失败时引导应说明可在 Wane 设置中重试")
        }

        let allCopy = [AutoStartCopy.label, AutoStartCopy.offHelp, AutoStartCopy.approval,
                       AutoStartCopy.enableFailure, AutoStartCopy.disableFailure,
                       AutoStartCopy.unsupportedSystem, AutoStartOnboardingCopy.enabled,
                       AutoStartOnboardingCopy.notEnabled, AutoStartOnboardingCopy.requiresApproval,
                       AutoStartOnboardingCopy.enableFailed]
        for text in allCopy {
            let lower = text.lowercased()
            for banned in ["smappservice", "bundle id", "bundleid", "bundle", "api",
                           "userdefaults", "receipt", "config.json", "notregistered",
                           "requiresapproval", "sqlite", "swift"] {
                try expect(!lower.contains(banned), "用户文案不应出现工程术语 \(banned)：\(text)")
            }
        }
    }

    private static func expectReceiptFileSource() throws {
        try withTempDir { dir in
            let configURL = dir.appendingPathComponent("config.json")
            let receiptURL = dir.appendingPathComponent(FileAutoStartEvidenceSource.receiptFileName)
            let source = FileAutoStartEvidenceSource(
                installDirectory: dir,
                configPath: configURL.path)

            try expect(source.receipt() == .missing, "没有凭据文件时应为 missing")
            try expect(!source.configExists(), "没有 config.json 时 configExists 应为 false")

            try write("{}\n", to: configURL)
            try expect(source.configExists(), "存在 config.json 时 configExists 应为 true")

            try write("not json\n", to: receiptURL)
            try expect(source.receipt() == .invalid, "损坏的凭据应为 invalid")

            try write(receiptJSON(version: 2, kind: "fresh"), to: receiptURL)
            try expect(source.receipt() == .invalid, "未知版本凭据应为 invalid")

            try write(receiptJSON(kind: "later"), to: receiptURL)
            try expect(source.receipt() == .invalid, "未知类型凭据应为 invalid")

            try write(receiptJSON(kind: "fresh"), to: receiptURL)
            try expect(source.receipt() == .fresh, "fresh 凭据应解析为 fresh")

            try write(receiptJSON(kind: "upgrade"), to: receiptURL)
            try expect(source.receipt() == .upgrade, "upgrade 凭据应解析为 upgrade")

            let fromConfigPath = FileAutoStartEvidenceSource(configPath: configURL.path)
            try expect(fromConfigPath != nil && fromConfigPath?.receipt() == .upgrade,
                       "应从 config.json 路径推导安装目录并读取同目录凭据")
            try expect(FileAutoStartEvidenceSource(configPath: nil) == nil,
                       "没有安装路径时不能构造文件凭据源")
            try expect(FileAutoStartEvidenceSource(configPath: "config.json") == nil,
                       "仅文件名无法定位安装目录")

            let missing = MissingAutoStartEvidenceSource()
            try expect(missing.receipt() == .missing && !missing.configExists(),
                       "缺少安装路径时应按未知凭据处理")
        }
    }

    private static func expectClassifierAndDecisionMatrix() throws {
        let fresh = AutoStartEvidence(
            hasHistory: false, receipt: .fresh, configExists: true, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(fresh) == .freshInstall,
                   "无历史、有效 fresh 凭据、配置存在且系统未注册才识别为全新安装")
        try expect(AutoStartLaunchDecision.decide(classification: .freshInstall, status: .notRegistered)
                       == .registerFreshInstall,
                   "可靠全新且未注册时应默认注册")

        let freshNoConfig = AutoStartEvidence(
            hasHistory: false, receipt: .fresh, configExists: false, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(freshNoConfig)
                       == .unknown(gaps: [.initializationMarkerMissing, .configMissing, .systemNotRegistered]),
                   "全新凭据但缺 config.json 应归未知并列出缺口")

        let history = AutoStartEvidence(
            hasHistory: true, receipt: .fresh, configExists: true, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(history) == .existingInstall(.historyMarker),
                   "已有初始化标记应归旧安装并保留现状")

        let upgrade = AutoStartEvidence(
            hasHistory: false, receipt: .upgrade, configExists: true, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(upgrade) == .existingInstall(.upgradeReceipt),
                   "upgrade 凭据应归升级安装并保留现状")

        for status in [AutoStartSystemStatus.enabled, .requiresApproval] {
            let active = AutoStartEvidence(
                hasHistory: false, receipt: .missing, configExists: true, systemStatus: status)
            try expect(AutoStartInstallClassifier.classify(active)
                           == .existingInstall(.activeSystemStatus),
                       "系统已有开启/待批准状态应归旧安装并保留现状：\(status)")
        }

        let oldNoReceipt = AutoStartEvidence(
            hasHistory: false, receipt: .missing, configExists: true, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(oldNoReceipt)
                       == .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                          .systemNotRegistered]),
                   "无凭据旧安装应归未知；notRegistered 不足以认定全新")

        let invalidReceipt = AutoStartEvidence(
            hasHistory: false, receipt: .invalid, configExists: true, systemStatus: .notFound)
        try expect(AutoStartInstallClassifier.classify(invalidReceipt)
                       == .unknown(gaps: [.installReceiptInvalid, .initializationMarkerMissing,
                                          .systemStateUnavailable]),
                   "损坏凭据和不可用系统状态应归未知并列出缺口")

        let unsupportedUnknown = AutoStartEvidence(
            hasHistory: false, receipt: .missing, configExists: false, systemStatus: .unsupportedSystem)
        try expect(AutoStartInstallClassifier.classify(unsupportedUnknown)
                       == .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                          .configMissing, .systemStateUnavailable]),
                   "macOS 12 缺凭据时应归未知并记录系统状态不可用缺口")

        let classes: [AutoStartInstallClass] = [
            .freshInstall,
            .existingInstall(.historyMarker),
            .existingInstall(.upgradeReceipt),
            .existingInstall(.activeSystemStatus),
            .unknown(gaps: [.installReceiptMissing]),
        ]
        for classification in classes {
            for status in AutoStartSystemStatus.allCases {
                let expected: AutoStartLaunchAction =
                    classification == .freshInstall && status == .notRegistered
                    ? .registerFreshInstall
                    : .preserve
                try expect(AutoStartLaunchDecision.decide(classification: classification, status: status)
                               == expected,
                           "启动判定只允许可靠全新且未注册时注册：\(classification) / \(status)")
            }
        }
    }

    private static func expectFreshInstallLaunchFlow() throws {
        try withStore { store, defaults in
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .enabled
            let controller = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence())

            let first = controller.runLaunchCheck()
            try expect(first.classification == .freshInstall && first.attemptedRegistration,
                       "可靠全新安装首次启动应识别为全新并尝试注册")
            try expect(service.registerCalls == 1 && service.unregisterCalls == 0,
                       "全新安装只应调用注册一次，不调用注销")
            try expect(first.presentation.isOn && first.presentation.notice == .none
                           && first.presentation.helperText == nil,
                       "注册成功后应显示系统真实开启状态且无额外提示")
            try expect(store.isInitialized, "启动判定处理后应写入初始化标记")

            // 用户在系统设置里移除 Wane 后再次启动：不得自动重新注册。
            service.status = .notRegistered
            let afterRemoval = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).runLaunchCheck()
            try expect(afterRemoval.classification == .existingInstall(.historyMarker),
                       "写入标记后应归为已有历史安装")
            try expect(!afterRemoval.attemptedRegistration && service.registerCalls == 1,
                       "系统移除后再次启动不得自动重新注册")
            try expect(afterRemoval.presentation == .statusOnly(.notRegistered),
                       "系统移除后应如实显示关闭且无失败提示")

            // 新 Store 读同一份隔离 UserDefaults，也不能重开。
            let reopened = AutoStartController(
                service: service,
                store: AutoStartStore(defaults: defaults),
                evidenceSource: freshEvidence()).runLaunchCheck()
            try expect(!reopened.attemptedRegistration && service.registerCalls == 1,
                       "重开 Store 后仍不得自动注册")

            // 自动更新把凭据改为 upgrade 后再次启动也不能重开。
            service.status = .notRegistered
            let afterUpdate = AutoStartController(
                service: service,
                store: AutoStartStore(defaults: defaults),
                evidenceSource: FakeEvidenceSource(receiptValue: .upgrade, configExistsValue: true))
                .runLaunchCheck()
            try expect(afterUpdate.classification == .existingInstall(.historyMarker)
                           && !afterUpdate.attemptedRegistration
                           && service.registerCalls == 1,
                       "更新写入 upgrade 凭据后再次启动不得自动重新注册")
        }

        // 全新凭据但系统已开启 / 待批准：均保留现状，不调用注册。
        for (status, expectedNotice) in [
            (AutoStartSystemStatus.enabled, AutoStartNotice.none),
            (.requiresApproval, .needsApproval),
        ] {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: status)
                let outcome = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).runLaunchCheck()
                try expect(outcome.classification == .existingInstall(.activeSystemStatus),
                           "系统已有状态应归旧安装：\(status)")
                try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                           "已有系统状态不得抢先注册：\(status)")
                try expect(outcome.presentation.status == status
                               && outcome.presentation.notice == expectedNotice
                               && outcome.presentation.isOn == (status == .enabled),
                           "应展示系统真实状态：\(status)")
                try expect(store.isInitialized, "处理启动判定后应写入标记：\(status)")
            }
        }

        try withStore { store, _ in
            let service = FakeAutoStartService(status: .notFound)
            let outcome = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).runLaunchCheck()
            try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                       "系统找不到登录项时不得尝试注册")
            try expect(!outcome.presentation.isOn && outcome.presentation.notice == .notFound
                           && outcome.presentation.actionText == AutoStartCopy.enableFailure,
                       "系统找不到登录项时应显示关和可行动提示")
        }
    }

    private static func expectExistingUpgradeAndUnknownPreserve() throws {
        struct Case {
            let name: String
            let evidence: AutoStartEvidence
            let status: AutoStartSystemStatus
            let expectedClass: AutoStartInstallClass
            let expectedNotice: AutoStartNotice
        }

        let cases: [Case] = [
            Case(name: "升级安装",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .upgrade,
                                             configExists: true, systemStatus: .notRegistered),
                 status: .notRegistered,
                 expectedClass: .existingInstall(.upgradeReceipt),
                 expectedNotice: .none),
            Case(name: "旧安装缺凭据",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .missing,
                                             configExists: true, systemStatus: .notRegistered),
                 status: .notRegistered,
                 expectedClass: .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                                .systemNotRegistered]),
                 expectedNotice: .none),
            Case(name: "旧安装缺凭据且系统已开启",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .missing,
                                             configExists: true, systemStatus: .enabled),
                 status: .enabled,
                 expectedClass: .existingInstall(.activeSystemStatus),
                 expectedNotice: .none),
            Case(name: "旧安装缺凭据且待批准",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .missing,
                                             configExists: true, systemStatus: .requiresApproval),
                 status: .requiresApproval,
                 expectedClass: .existingInstall(.activeSystemStatus),
                 expectedNotice: .needsApproval),
            Case(name: "全新凭据但缺配置",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .fresh,
                                             configExists: false, systemStatus: .notRegistered),
                 status: .notRegistered,
                 expectedClass: .unknown(gaps: [.initializationMarkerMissing, .configMissing,
                                                .systemNotRegistered]),
                 expectedNotice: .none),
            Case(name: "损坏凭据且系统不可用",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .invalid,
                                             configExists: true, systemStatus: .notFound),
                 status: .notFound,
                 expectedClass: .unknown(gaps: [.installReceiptInvalid, .initializationMarkerMissing,
                                                .systemStateUnavailable]),
                 expectedNotice: .notFound),
            Case(name: "无证据来源",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .missing,
                                             configExists: false, systemStatus: .notRegistered),
                 status: .notRegistered,
                 expectedClass: .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                                .configMissing, .systemNotRegistered]),
                 expectedNotice: .none),
            Case(name: "全新凭据但系统找不到",
                 evidence: AutoStartEvidence(hasHistory: false, receipt: .fresh,
                                             configExists: true, systemStatus: .notFound),
                 status: .notFound,
                 expectedClass: .freshInstall,
                 expectedNotice: .notFound),
        ]

        for item in cases {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: item.status)
                let source = FakeEvidenceSource(
                    receiptValue: item.evidence.receipt,
                    configExistsValue: item.evidence.configExists)
                let controller = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: source)
                let outcome = controller.runLaunchCheck()
                try expect(outcome.classification == item.expectedClass,
                           "\(item.name) 分类不正确：\(outcome.classification)")
                try expect(!outcome.attemptedRegistration
                               && service.registerCalls == 0 && service.unregisterCalls == 0,
                           "\(item.name) 不得自动注册或注销")
                try expect(outcome.presentation.status == item.status
                               && outcome.presentation.notice == item.expectedNotice
                               && outcome.presentation.isOn == (item.status == .enabled),
                           "\(item.name) 应保持系统真实状态")
                try expect(store.isInitialized, "\(item.name) 处理后应写入初始化标记")

                let again = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: source).runLaunchCheck()
                try expect(!again.attemptedRegistration
                               && again.classification == .existingInstall(.historyMarker),
                           "\(item.name) 再次启动应归为已有历史且不注册")
            }
        }
    }

    private static func expectFreshLaunchFailureEcho() throws {
        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.registerError = FakeAutoStartError()
                let outcome = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).runLaunchCheck()
                try expect(outcome.classification == .freshInstall
                               && outcome.attemptedRegistration && service.registerCalls == 1,
                           "全新安装首次启动应尝试注册")
                try expect(!outcome.presentation.isOn && outcome.presentation.status == .notRegistered
                               && outcome.presentation.notice == .enableFailed
                               && outcome.presentation.actionText == AutoStartCopy.enableFailure,
                           "注册抛错后回显真实未注册状态与可行动提示")
                try expect(store.isInitialized, "注册失败也是一次性处理，后续不自动重试")
                let again = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).runLaunchCheck()
                try expect(!again.attemptedRegistration && service.registerCalls == 1,
                           "注册失败后再次启动不得自动重试")
            }
        }

        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                let outcome = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).runLaunchCheck()
                try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                           "全新安装应尝试注册")
                try expect(!outcome.presentation.isOn && outcome.presentation.status == .notRegistered
                               && outcome.presentation.notice == .enableFailed,
                           "注册调用返回但系统仍未注册时不能假装成功")
                try expect(store.isInitialized, "处理后应写入标记")
            }
        }

        for (afterStatus, notice, actionText) in [
            (AutoStartSystemStatus.requiresApproval, AutoStartNotice.needsApproval,
             AutoStartCopy.approval),
            (.notFound, .notFound, AutoStartCopy.enableFailure),
        ] {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.statusAfterRegister = afterStatus
                let outcome = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).runLaunchCheck()
                try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                           "全新安装应尝试注册：\(afterStatus)")
                try expect(!outcome.presentation.isOn && outcome.presentation.status == afterStatus
                               && outcome.presentation.notice == notice
                               && outcome.presentation.actionText == actionText
                               && outcome.presentation.helperText == nil,
                           "回显真实状态与提示：\(afterStatus)")
                try expect(store.isInitialized, "处理后应写入标记，避免下次重复注册：\(afterStatus)")
            }
        }

        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.statusAfterRegister = .enabled
                service.registerError = FakeAutoStartError()
                let outcome = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).runLaunchCheck()
                try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                           "全新安装应尝试注册")
                try expect(outcome.presentation.isOn && outcome.presentation.notice == .none,
                           "调用抛错但系统实际已开启时按真实状态显示为开")
            }
        }
    }

    private static func expectRefreshReadsSystemTruthWithoutMutation() throws {
        try withStore { store, _ in
            let service = FakeAutoStartService(status: .enabled)
            let controller = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence())

            for status in AutoStartSystemStatus.allCases {
                service.status = status
                let presentation = controller.currentPresentation()
                try expect(presentation == .statusOnly(status),
                           "刷新应只读取系统真实状态：\(status)")
                try expect(presentation.isOn == (status == .enabled),
                           "只有 enabled 显示为开：\(status)")
            }
            try expect(!store.isInitialized, "只刷新展示不应写入初始化标记")
            try expect(service.registerCalls == 0 && service.unregisterCalls == 0,
                       "刷新状态全程不应注册或注销")
        }
    }

    private static func expectExplicitEnableAndDisable() throws {
        try withStore { store, _ in
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .enabled
            service.statusAfterUnregister = .notRegistered
            let controller = AutoStartController(
                service: service,
                store: store,
                evidenceSource: unknownEvidence())

            // 没有全新凭据的旧安装也能靠用户主动打开开关重新注册。
            let enabled = controller.setEnabled(true)
            try expect(enabled.requestedEnabled && enabled.presentation.isOn
                           && enabled.presentation.notice == .none,
                       "用户主动开启应立即注册并显示真实开启")
            try expect(service.registerCalls == 1 && service.unregisterCalls == 0,
                       "主动开启只调用注册")
            try expect(store.isInitialized, "主动操作后应写入初始化标记")

            let disabled = controller.setEnabled(false)
            try expect(!disabled.requestedEnabled && !disabled.presentation.isOn
                           && disabled.presentation.notice == .none
                           && disabled.presentation.actionText == nil
                           && disabled.presentation.helperText == AutoStartCopy.offHelp,
                       "用户主动关闭应立即注销并显示关闭且无错误提示")
            try expect(service.unregisterCalls == 1, "主动关闭只调用注销一次")

            // 系统设置里重新开启 / 移除后，只读展示；移除后再次启动不得自动重开。
            service.status = .enabled
            let externallyEnabled = controller.currentPresentation()
            try expect(externallyEnabled.isOn && externallyEnabled.notice == .none,
                       "系统设置里重新开启后应显示开")
            try expect(service.registerCalls == 1 && service.unregisterCalls == 1,
                       "读取状态不应新增注册或注销调用")

            service.status = .requiresApproval
            let approval = controller.currentPresentation()
            try expect(!approval.isOn && approval.notice == .needsApproval
                           && approval.actionText == AutoStartCopy.approval,
                       "系统禁用后应显示未开启、需批准与允许 Wane 的提示")

            service.status = .notRegistered
            let relaunched = AutoStartController(
                service: service,
                store: store,
                evidenceSource: unknownEvidence()).runLaunchCheck()
            try expect(!relaunched.attemptedRegistration && service.registerCalls == 1,
                       "用户操作过开关后即使系统移除也不得自动重新注册")
            try expect(!relaunched.presentation.isOn && relaunched.presentation.notice == .none,
                       "系统移除后应如实显示关闭")
        }

        // 全新安装自动开启后，用户在 App 里关闭，后续启动不重开。
        try withStore { store, _ in
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .enabled
            service.statusAfterUnregister = .notRegistered
            let controller = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence())
            let first = controller.runLaunchCheck()
            try expect(first.attemptedRegistration && first.presentation.isOn,
                       "全新安装首次启动应自动开启")
            let disabled = controller.setEnabled(false)
            try expect(!disabled.presentation.isOn && disabled.presentation.notice == .none,
                       "关闭后应显示关闭")
            let relaunched = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).runLaunchCheck()
            try expect(!relaunched.attemptedRegistration && service.registerCalls == 1,
                       "App 内关闭后重启不得自动重新注册")
        }
    }

    private static func expectToggleFailureEcho() throws {
        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.registerError = FakeAutoStartError()
                let result = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).setEnabled(true)
                try expect(result.requestedEnabled && !result.presentation.isOn
                               && result.presentation.status == .notRegistered,
                           "开启失败时开关应回到真实关闭状态")
                try expect(result.presentation.notice == .enableFailed
                               && result.presentation.actionText == AutoStartCopy.enableFailure
                               && result.presentation.helperText == nil,
                           "开启失败应给出检查登录项的提示，且不与未开启说明叠加")
                try expect(store.isInitialized, "用户操作开关后应记录初始化标记")
            }
        }

        for (afterStatus, notice, actionText) in [
            (AutoStartSystemStatus.requiresApproval, AutoStartNotice.needsApproval,
             AutoStartCopy.approval),
            (.notFound, .notFound, AutoStartCopy.enableFailure),
        ] {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.statusAfterRegister = afterStatus
                let result = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).setEnabled(true)
                try expect(!result.presentation.isOn
                               && result.presentation.status == afterStatus
                               && result.presentation.notice == notice
                               && result.presentation.actionText == actionText
                               && result.presentation.helperText == nil,
                           "开启失败应回显真实状态与提示：\(afterStatus)")
            }
        }

        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .enabled)
                service.unregisterError = FakeAutoStartError()
                let result = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).setEnabled(false)
                try expect(!result.requestedEnabled && result.presentation.isOn
                               && result.presentation.status == .enabled,
                           "关闭失败时开关应保持真实开启状态")
                try expect(result.presentation.notice == .disableFailed
                               && result.presentation.actionText == AutoStartCopy.disableFailure,
                           "关闭失败应给出关闭 Wane 的可行动提示")
            }
        }

        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .enabled)
                let result = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).setEnabled(false)
                try expect(result.presentation.isOn
                               && result.presentation.notice == .disableFailed
                               && result.presentation.actionText == AutoStartCopy.disableFailure,
                           "注销调用返回但系统仍开启时不能假装关闭")
            }
        }

        do {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .enabled)
                service.statusAfterUnregister = .notRegistered
                service.unregisterError = FakeAutoStartError()
                let result = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: freshEvidence()).setEnabled(false)
                try expect(!result.presentation.isOn && result.presentation.notice == .none,
                           "调用抛错但系统实际已注销时按真实状态显示为关")
            }
        }
    }

    private static func expectUnsupportedSystemMacOS12Fallback() throws {
        let unsupportedService = UnsupportedAutoStartService()
        try expect(unsupportedService.currentStatus() == .unsupportedSystem,
                   "macOS 12 降级服务应返回 unsupportedSystem")
        do {
            try unsupportedService.register()
            try expect(false, "不支持的系统上 register 不应静默成功")
        } catch AutoStartUnsupportedError.unsupportedSystem {
        } catch {
            try expect(false, "不支持的系统上 register 应抛出 unsupportedSystem，实际：\(error)")
        }
        do {
            try unsupportedService.unregister()
            try expect(false, "不支持的系统上 unregister 不应静默成功")
        } catch AutoStartUnsupportedError.unsupportedSystem {
        } catch {
            try expect(false, "不支持的系统上 unregister 应抛出 unsupportedSystem，实际：\(error)")
        }

        try withStore { store, _ in
            let service = FakeAutoStartService(status: .unsupportedSystem)
            let outcome = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).runLaunchCheck()
            try expect(!outcome.attemptedRegistration
                           && service.registerCalls == 0 && service.unregisterCalls == 0,
                       "macOS 12 即使识别为全新也不得尝试注册")
            try expect(outcome.presentation == .statusOnly(.unsupportedSystem)
                           && outcome.presentation.actionText == AutoStartCopy.unsupportedSystem,
                       "macOS 12 应返回不支持自动开启提示与手动添加路径")
            try expect(store.isInitialized, "处理启动判定后应写入初始化标记")

            let enableResult = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).setEnabled(true)
            try expect(!enableResult.presentation.isOn
                           && enableResult.presentation.notice == .unsupportedSystem
                           && service.registerCalls == 0,
                       "macOS 12 主动开启也不得调用注册")

            let disableResult = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).setEnabled(false)
            try expect(!disableResult.presentation.isOn
                           && disableResult.presentation.notice == .unsupportedSystem
                           && service.unregisterCalls == 0,
                       "macOS 12 主动关闭也不得调用注销")
        }

        try withStore { store, _ in
            let outcome = AutoStartController(
                service: unsupportedService,
                store: store,
                evidenceSource: MissingAutoStartEvidenceSource()).runLaunchCheck()
            try expect(!outcome.attemptedRegistration
                           && outcome.classification == .unknown(gaps: [
                               .installReceiptMissing, .initializationMarkerMissing,
                               .configMissing, .systemStateUnavailable,
                           ]),
                       "macOS 12 且缺少安装证据时按未知处理并列缺口")
            try expect(outcome.presentation == .statusOnly(.unsupportedSystem),
                       "macOS 12 缺安装证据时也返回不支持提示")
        }
    }

    private static func expectStorePersistenceAndOnboardingIsolation() throws {
        try withStore { store, defaults in
            try expect(!store.isInitialized, "新安装还没有初始化标记")
            store.markEvaluated()
            try expect(store.isInitialized, "处理启动判定后应写入初始化标记")
            store.markEvaluated()
            try expect(store.isInitialized, "重复写入标记应保持幂等")

            let reopened = AutoStartStore(defaults: defaults)
            try expect(reopened.isInitialized, "初始化标记应跨实例持久化")
            reopened.isInitialized = false
            try expect(!reopened.isInitialized, "隔离测试内可清除标记")
        }

        // 旧用户已有首次配置引导状态：自启判定不得修改或删除引导键，也不新增引导键。
        try withStore { store, defaults in
            defaults.set(true, forKey: "wane.onboarding.finished")
            defaults.set(true, forKey: "wane.onboarding.opened")
            defaults.set(["codex"], forKey: "wane.onboarding.doneSources")
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .enabled
            _ = AutoStartController(
                service: service,
                store: store,
                evidenceSource: freshEvidence()).runLaunchCheck()
            try expect(defaults.bool(forKey: "wane.onboarding.finished"),
                       "旧用户的首次引导完成标记应保留")
            try expect(defaults.bool(forKey: "wane.onboarding.opened"),
                       "旧用户的首次引导已打开标记应保留")
            try expect(defaults.stringArray(forKey: "wane.onboarding.doneSources") == ["codex"],
                       "旧用户的引导已配置数据源应保留")
            try expect(defaults.bool(forKey: AutoStartStore.initializedKey),
                       "自启判定应写入自己的标记键")
        }

        // 新用户：自启判定不创建任何首次配置引导键，避免提前标记已引导。
        try withStore { store, defaults in
            let service = FakeAutoStartService(status: .notRegistered)
            let controller = AutoStartController(
                service: service,
                store: store,
                evidenceSource: MissingAutoStartEvidenceSource())
            _ = controller.runLaunchCheck()
            try expect(defaults.object(forKey: "wane.onboarding.finished") == nil,
                       "自启判定不得写入首次引导完成标记")
            try expect(defaults.object(forKey: "wane.onboarding.opened") == nil,
                       "自启判定不得写入首次引导已打开标记")
            try expect(defaults.object(forKey: "wane.onboarding.doneSources") == nil,
                       "自启判定不得写入首次引导数据源标记")
        }
    }
}

@main
struct AutoStartSelfTestMain {
    static func main() {
        exit(AutoStartSelfTest.run())
    }
}
