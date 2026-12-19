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
    var proof: AutoStartInstallProof

    func installProof() -> AutoStartInstallProof { proof }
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

    private static func canonical(_ url: URL) -> String {
        var resolved: String
        if let real = realpath(url.path, nil) {
            resolved = String(cString: real)
            free(real)
        } else {
            resolved = (url.path as NSString).resolvingSymlinksInPath
        }
        while resolved.count > 1 && resolved.hasSuffix("/") {
            resolved.removeLast()
        }
        return resolved
    }

    private static func writeJSON(_ object: [String: Any], to url: URL) throws {
        let data = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        try data.write(to: url, options: .atomic)
    }

    private static func makeInstallDir(
        _ root: URL,
        name: String,
        config: String? = "{\"display\":{}}\n"
    ) throws -> URL {
        let dir = root.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        if let config {
            try write(config, to: dir.appendingPathComponent("config.json"))
        }
        return dir
    }

    private static func makeStateDir(_ root: URL, name: String = "state") throws -> URL {
        let dir = root.appendingPathComponent(name, isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        return dir
    }

    private static func writeReceipt(
        installDir: URL,
        version: Int = 2,
        kind: String,
        installPath: String? = nil,
        installId: String? = nil,
        token: String? = nil
    ) throws {
        var payload: [String: Any] = ["version": version, "kind": kind]
        if let installPath { payload["installPath"] = installPath }
        if let installId { payload["installId"] = installId }
        if let token { payload["firstInstallToken"] = token }
        try writeJSON(
            payload,
            to: installDir.appendingPathComponent(FileAutoStartEvidenceSource.receiptFileName))
    }

    private static func writeLedger(
        stateDir: URL,
        version: Int = 1,
        installId: String = "",
        token: String = "",
        firstInstallPath: String = ""
    ) throws {
        try writeJSON(
            [
                "version": version,
                "installId": installId,
                "firstInstallToken": token,
                "firstInstallPath": firstInstallPath,
            ],
            to: stateDir.appendingPathComponent(FileAutoStartEvidenceSource.ledgerFileName))
    }

    private static func simulateFreshInstall(
        installDir: URL,
        stateDir: URL,
        installId: String = UUID().uuidString,
        token: String = UUID().uuidString
    ) throws {
        try writeReceipt(
            installDir: installDir,
            kind: "fresh",
            installPath: canonical(installDir),
            installId: installId,
            token: token)
        try writeLedger(
            stateDir: stateDir,
            installId: installId,
            token: token,
            firstInstallPath: canonical(installDir))
    }

    private static func simulateExistingInstall(
        installDir: URL,
        kind: String = "existing"
    ) throws {
        try writeReceipt(
            installDir: installDir,
            kind: kind,
            installPath: canonical(installDir),
            installId: UUID().uuidString)
    }

    private static func freshEvidence() -> FakeEvidenceSource {
        FakeEvidenceSource(proof: .verifiedFirstInstall)
    }

    private static func unknownEvidence() -> FakeEvidenceSource {
        FakeEvidenceSource(proof: .unknown(gaps: [.installReceiptMissing]))
    }

    private static func runAll() throws {
        try expectStatusAndCopyMapping()
        try expectFileEvidenceSource()
        try expectClassifierAndDecisionMatrix()
        try expectReliableFirstInstallFileFixture()
        try expectFreshInstallLaunchFlow()
        try expectExistingUpgradeAndUnknownPreserve()
        try expectFreshLaunchFailureEcho()
        try expectChangePathAndEmptyDirectoryNeverAutoStart()
        try expectAfterRemovalUpdateAndPathChangeNeverAutoStart()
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

    private static func expectFileEvidenceSource() throws {
        try withTempDir { root in
            let stateDir = try makeStateDir(root)
            let installDir = try makeInstallDir(root, name: "install")
            let source = FileAutoStartEvidenceSource(
                installDirectory: installDir,
                stateDirectory: stateDir)
            let receiptURL = installDir.appendingPathComponent(FileAutoStartEvidenceSource.receiptFileName)
            let ledgerURL = stateDir.appendingPathComponent(FileAutoStartEvidenceSource.ledgerFileName)

            try expect(source.installProof() == .unknown(gaps: [.installReceiptMissing]),
                       "没有凭据文件时应为缺失缺口")

            try write("not json\n", to: receiptURL)
            try expect(source.installProof() == .unknown(gaps: [.installReceiptInvalid]),
                       "损坏的凭据应为无效")

            // 旧版 v1 fresh 凭据来自按目标目录状态写 fresh 的实现，不能作为首装证据。
            try write("{\"version\":1,\"kind\":\"fresh\"}\n", to: receiptURL)
            try expect(source.installProof() == .unknown(gaps: [.installReceiptInvalid]),
                       "旧版 v1 fresh 凭据不得通过首装校验")

            try writeReceipt(installDir: installDir, version: 2, kind: "future",
                             installPath: canonical(installDir))
            try expect(source.installProof() == .unknown(gaps: [.installReceiptInvalid]),
                       "未知类型凭据应为无效")

            try writeReceipt(installDir: installDir, kind: "upgrade", installPath: canonical(installDir))
            try expect(source.installProof() == .upgrade, "路径匹配的 upgrade 凭据应识别为升级")

            try writeReceipt(installDir: installDir, kind: "existing", installPath: canonical(installDir))
            try expect(source.installProof() == .existing, "路径匹配的 existing 凭据应识别为既有安装")

            try writeReceipt(installDir: installDir, kind: "existing",
                             installPath: canonical(root.appendingPathComponent("other")))
            try expect(source.installProof() == .unknown(gaps: [.installReceiptPathMismatch]),
                       "复制到其他路径的凭据应因路径不匹配被拒绝")

            try writeReceipt(installDir: installDir, kind: "fresh",
                             installPath: canonical(installDir),
                             installId: "id-1", token: "token-1")
            try expect(source.installProof() == .unknown(gaps: [.firstInstallLedgerMissing]),
                       "缺少用户级首装台账时不得认定为可靠首装")

            try write("not json\n", to: ledgerURL)
            try expect(source.installProof() == .unknown(gaps: [.firstInstallLedgerInvalid]),
                       "损坏的首装台账应为无效")

            try writeLedger(stateDir: stateDir, installId: "id-1", token: "token-2",
                            firstInstallPath: canonical(installDir))
            try expect(source.installProof() == .unknown(gaps: [.firstInstallTokenMismatch]),
                       "台账 token 不一致时不得认定为可靠首装")

            try writeLedger(stateDir: stateDir, installId: "id-2", token: "token-1",
                            firstInstallPath: canonical(installDir))
            try expect(source.installProof() == .unknown(gaps: [.firstInstallTokenMismatch]),
                       "台账安装 ID 不一致时不得认定为可靠首装")

            try writeLedger(stateDir: stateDir, installId: "id-1", token: "token-1",
                            firstInstallPath: canonical(root.appendingPathComponent("other")))
            try expect(source.installProof() == .unknown(gaps: [.firstInstallTokenMismatch]),
                       "台账首装路径不一致时不得认定为可靠首装")

            try writeLedger(stateDir: stateDir, installId: "id-1", token: "token-1",
                            firstInstallPath: canonical(installDir))
            try expect(source.installProof() == .verifiedFirstInstall,
                       "凭据路径、安装 ID 与台账 token 全部匹配才识别为可靠首装")

            let configURL = installDir.appendingPathComponent("config.json")
            let fromConfigPath = FileAutoStartEvidenceSource(configPath: configURL.path, stateDirectory: stateDir)
            try expect(fromConfigPath != nil
                           && fromConfigPath?.installProof() == .verifiedFirstInstall,
                       "应从 config.json 路径推导安装目录并读取同目录凭据与台账")
            try expect(FileAutoStartEvidenceSource(configPath: nil, stateDirectory: stateDir) == nil,
                       "没有安装路径时不能构造文件凭据源")
            try expect(FileAutoStartEvidenceSource(configPath: "config.json", stateDirectory: stateDir) == nil,
                       "仅文件名无法定位安装目录")

            let missing = MissingAutoStartEvidenceSource()
            try expect(missing.installProof() == .unknown(gaps: [.installReceiptMissing]),
                       "缺少安装路径时应按未知凭据处理")
        }
    }

    private static func expectClassifierAndDecisionMatrix() throws {
        let fresh = AutoStartEvidence(
            hasHistory: false, installProof: .verifiedFirstInstall, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(fresh) == .freshInstall,
                   "无历史、通过路径与台账校验的可靠首装且系统未注册才识别为全新安装")
        try expect(AutoStartLaunchDecision.decide(classification: .freshInstall, status: .notRegistered)
                       == .registerFreshInstall,
                   "可靠全新且未注册时应默认注册")

        let history = AutoStartEvidence(
            hasHistory: true, installProof: .verifiedFirstInstall, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(history) == .existingInstall(.historyMarker),
                   "已有初始化标记应归旧安装并保留现状")

        let upgrade = AutoStartEvidence(
            hasHistory: false, installProof: .upgrade, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(upgrade) == .existingInstall(.upgradeReceipt),
                   "upgrade 凭据应归升级安装并保留现状")

        let existing = AutoStartEvidence(
            hasHistory: false, installProof: .existing, systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(existing) == .existingInstall(.existingReceipt),
                   "existing 凭据应归既有安装并保留现状")

        for status in [AutoStartSystemStatus.enabled, .requiresApproval] {
            let active = AutoStartEvidence(
                hasHistory: false, installProof: .unknown(gaps: [.installReceiptMissing]),
                systemStatus: status)
            try expect(AutoStartInstallClassifier.classify(active)
                           == .existingInstall(.activeSystemStatus),
                       "系统已有开启/待批准状态应归旧安装并保留现状：\(status)")
        }

        let oldMissingReceipt = AutoStartEvidence(
            hasHistory: false, installProof: .unknown(gaps: [.installReceiptMissing]),
            systemStatus: .notRegistered)
        try expect(AutoStartInstallClassifier.classify(oldMissingReceipt)
                       == .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                          .systemNotRegistered]),
                   "无凭据旧安装应归未知；notRegistered 不足以认定全新")

        let pathMismatch = AutoStartEvidence(
            hasHistory: false, installProof: .unknown(gaps: [.installReceiptPathMismatch]),
            systemStatus: .notFound)
        try expect(AutoStartInstallClassifier.classify(pathMismatch)
                       == .unknown(gaps: [.installReceiptPathMismatch, .initializationMarkerMissing,
                                          .systemStateUnavailable]),
                   "路径不匹配凭据和不可用系统状态应归未知并列出缺口")

        let unsupportedUnknown = AutoStartEvidence(
            hasHistory: false, installProof: .unknown(gaps: [.installReceiptMissing]),
            systemStatus: .unsupportedSystem)
        try expect(AutoStartInstallClassifier.classify(unsupportedUnknown)
                       == .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                          .systemStateUnavailable]),
                   "macOS 12 缺凭据时应归未知并记录系统状态不可用缺口")

        let classes: [AutoStartInstallClass] = [
            .freshInstall,
            .existingInstall(.historyMarker),
            .existingInstall(.upgradeReceipt),
            .existingInstall(.existingReceipt),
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

    private static func expectReliableFirstInstallFileFixture() throws {
        try withTempDir { root in
            let stateDir = try makeStateDir(root)
            let installDir = try makeInstallDir(root, name: "fresh-install")
            try simulateFreshInstall(installDir: installDir, stateDir: stateDir)
            let source = FileAutoStartEvidenceSource(
                installDirectory: installDir,
                stateDirectory: stateDir)
            try expect(source.installProof() == .verifiedFirstInstall,
                       "干净目标目录 + 包自带 config.json + 匹配台账应识别为可靠首装")

            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.statusAfterRegister = .enabled
                let outcome = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: source).runLaunchCheck()
                try expect(outcome.classification == .freshInstall && outcome.attemptedRegistration,
                           "可靠首装首次启动应尝试注册")
                try expect(service.registerCalls == 1 && service.unregisterCalls == 0,
                           "可靠首装只调用注册一次")
                try expect(outcome.presentation.isOn && outcome.presentation.notice == .none,
                           "注册成功后显示系统真实开启状态")
                try expect(store.isInitialized, "启动判定处理后写入初始化标记")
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
                evidenceSource: FakeEvidenceSource(proof: .upgrade))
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
            let proof: AutoStartInstallProof
            let status: AutoStartSystemStatus
            let expectedClass: AutoStartInstallClass
            let expectedNotice: AutoStartNotice
        }

        let cases: [Case] = [
            Case(name: "升级安装",
                 proof: .upgrade,
                 status: .notRegistered,
                 expectedClass: .existingInstall(.upgradeReceipt),
                 expectedNotice: .none),
            Case(name: "既有安装凭据",
                 proof: .existing,
                 status: .notRegistered,
                 expectedClass: .existingInstall(.existingReceipt),
                 expectedNotice: .none),
            Case(name: "旧安装缺凭据",
                 proof: .unknown(gaps: [.installReceiptMissing]),
                 status: .notRegistered,
                 expectedClass: .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                                .systemNotRegistered]),
                 expectedNotice: .none),
            Case(name: "旧安装缺凭据且系统已开启",
                 proof: .unknown(gaps: [.installReceiptMissing]),
                 status: .enabled,
                 expectedClass: .existingInstall(.activeSystemStatus),
                 expectedNotice: .none),
            Case(name: "旧安装缺凭据且待批准",
                 proof: .unknown(gaps: [.installReceiptMissing]),
                 status: .requiresApproval,
                 expectedClass: .existingInstall(.activeSystemStatus),
                 expectedNotice: .needsApproval),
            Case(name: "凭据路径不匹配且系统不可用",
                 proof: .unknown(gaps: [.installReceiptPathMismatch]),
                 status: .notFound,
                 expectedClass: .unknown(gaps: [.installReceiptPathMismatch,
                                                .initializationMarkerMissing,
                                                .systemStateUnavailable]),
                 expectedNotice: .notFound),
            Case(name: "无证据来源",
                 proof: .unknown(gaps: [.installReceiptMissing]),
                 status: .notRegistered,
                 expectedClass: .unknown(gaps: [.installReceiptMissing, .initializationMarkerMissing,
                                                .systemNotRegistered]),
                 expectedNotice: .none),
            Case(name: "可靠首装凭据但系统找不到",
                 proof: .verifiedFirstInstall,
                 status: .notFound,
                 expectedClass: .freshInstall,
                 expectedNotice: .notFound),
        ]

        for item in cases {
            try withStore { store, _ in
                let service = FakeAutoStartService(status: item.status)
                let controller = AutoStartController(
                    service: service,
                    store: store,
                    evidenceSource: FakeEvidenceSource(proof: item.proof))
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
                    evidenceSource: FakeEvidenceSource(proof: item.proof)).runLaunchCheck()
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

    private static func expectChangePathAndEmptyDirectoryNeverAutoStart() throws {
        try withTempDir { root in
            let stateDir = try makeStateDir(root)
            let oldInstall = try makeInstallDir(root, name: "old-path",
                                                config: "{\"profile\":\"old\"}\n")
            try simulateFreshInstall(installDir: oldInstall, stateDir: stateDir)

            // a) 新路径且包自带 config.json：无论旧版 v1 fresh、复制旧凭据还是新凭据，都不得误开。
            do {
                let newPath = try makeInstallDir(root, name: "new-path-bundled-config")
                try writeReceipt(installDir: newPath, version: 1, kind: "fresh")
                let source = FileAutoStartEvidenceSource(
                    installDirectory: newPath, stateDirectory: stateDir)
                try expect(source.installProof() == .unknown(gaps: [.installReceiptInvalid]),
                           "a) 新路径 + 包自带 config.json + 旧版 v1 fresh 不得作为首装证据")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0
                                   && service.unregisterCalls == 0,
                               "a) 新路径 + 包自带 config.json 不得自动注册")
                    try expect(outcome.presentation == .statusOnly(.notRegistered),
                               "a) 应保持系统未注册现状")
                }
            }
            do {
                let newPath = try makeInstallDir(root, name: "new-path-mismatched-fresh")
                let newId = UUID().uuidString
                let newToken = UUID().uuidString
                try writeReceipt(
                    installDir: newPath, kind: "fresh",
                    installPath: canonical(newPath), installId: newId, token: newToken)
                let source = FileAutoStartEvidenceSource(
                    installDirectory: newPath, stateDirectory: stateDir)
                try expect(source.installProof() == .unknown(gaps: [.firstInstallTokenMismatch]),
                           "a) 新路径 fresh 凭据与既有台账不匹配应归未知")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                               "a) 新路径凭据与台账不匹配不得自动注册")
                }
            }
            do {
                let newPath = try makeInstallDir(root, name: "new-path-existing-receipt")
                try simulateExistingInstall(installDir: newPath)
                let source = FileAutoStartEvidenceSource(
                    installDirectory: newPath, stateDirectory: stateDir)
                try expect(source.installProof() == .existing,
                           "a) 新路径由当前安装脚本写入 existing 凭据")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                               "a) 新路径 existing 凭据不得自动注册")
                }
            }

            // b) 新路径复制旧配置：手工复制目录/配置或安装脚本换路径均不得误开。
            do {
                let newPath = try makeInstallDir(root, name: "new-path-copied-config",
                                                 config: "{\"profile\":\"old\"}\n")
                let source = FileAutoStartEvidenceSource(
                    installDirectory: newPath, stateDirectory: stateDir)
                try expect(source.installProof() == .unknown(gaps: [.installReceiptMissing]),
                           "b) 新路径复制旧配置但没有凭据应归未知")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                               "b) 新路径复制旧配置不得自动注册")
                }
            }
            do {
                let copiedDir = try makeInstallDir(root, name: "new-path-copied-whole-dir",
                                                   config: "{\"profile\":\"old\"}\n")
                try writeReceipt(
                    installDir: copiedDir, kind: "fresh",
                    installPath: canonical(oldInstall),
                    installId: "old-id", token: "old-token")
                try writeLedger(
                    stateDir: stateDir, installId: "old-id", token: "old-token",
                    firstInstallPath: canonical(oldInstall))
                let source = FileAutoStartEvidenceSource(
                    installDirectory: copiedDir, stateDirectory: stateDir)
                try expect(source.installProof() == .unknown(gaps: [.installReceiptPathMismatch]),
                           "b) 整目录复制到新路径后凭据路径不匹配应归未知")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                               "b) 整目录复制到新路径不得自动注册")
                }
            }

            // c) 空目录：安装前已存在空目录时不得签发/接受可靠首装凭据。
            try withTempDir { root2 in
                let freshState = try makeStateDir(root2)
                let emptyTarget = root2.appendingPathComponent("empty-dir", isDirectory: true)
                try FileManager.default.createDirectory(at: emptyTarget, withIntermediateDirectories: true)
                let source = FileAutoStartEvidenceSource(
                    installDirectory: emptyTarget, stateDirectory: freshState)
                try expect(source.installProof() == .unknown(gaps: [.installReceiptMissing]),
                           "c) 空目录没有凭据时归未知")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                               "c) 空目录不得自动注册")
                }

                try simulateExistingInstall(installDir: emptyTarget)
                try write("{\"display\":{}}\n", to: emptyTarget.appendingPathComponent("config.json"))
                try expect(source.installProof() == .existing,
                           "c) 空目录安装后应写入 existing 而非 fresh")
                try withStore { store, _ in
                    let service = FakeAutoStartService(status: .notRegistered)
                    service.statusAfterRegister = .enabled
                    let outcome = AutoStartController(
                        service: service, store: store, evidenceSource: source).runLaunchCheck()
                    try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                               "c) 空目录安装并带 config.json 后仍不得自动注册")
                }
            }
        }
    }

    private static func expectAfterRemovalUpdateAndPathChangeNeverAutoStart() throws {
        try withTempDir { root in
            let stateDir = try makeStateDir(root)
            let installA = try makeInstallDir(root, name: "install-a")
            try simulateFreshInstall(installDir: installA, stateDir: stateDir)
            let sourceA = FileAutoStartEvidenceSource(
                installDirectory: installA, stateDirectory: stateDir)

            try withStore { store, defaults in
                let service = FakeAutoStartService(status: .notRegistered)
                service.statusAfterRegister = .enabled
                let first = AutoStartController(
                    service: service, store: store, evidenceSource: sourceA).runLaunchCheck()
                try expect(first.classification == .freshInstall && first.attemptedRegistration
                               && service.registerCalls == 1,
                           "d) 可靠首装首次启动应默认注册一次")
                try expect(store.isInitialized, "d) 首次启动写入初始化标记")

                // 用户在系统设置里移除登录项。
                service.status = .notRegistered
                try withStore { noMarkerStore, _ in
                    // 旧用户没有标记、系统 notRegistered，升级同路径写入 upgrade 凭据也不能误开。
                    noMarkerStore.isInitialized = false
                    try simulateExistingInstall(installDir: installA, kind: "upgrade")
                    let upgraded = AutoStartController(
                        service: service,
                        store: noMarkerStore,
                        evidenceSource: sourceA).runLaunchCheck()
                    try expect(upgraded.classification == .existingInstall(.upgradeReceipt)
                                   && !upgraded.attemptedRegistration
                                   && service.registerCalls == 1,
                               "d) 移除后重启升级，即使没有历史标记也不得自动注册")
                }

                // 换路径：新目录写 existing 凭据并带包自带 config.json。
                let installB = try makeInstallDir(root, name: "install-b")
                try simulateExistingInstall(installDir: installB)
                let sourceB = FileAutoStartEvidenceSource(
                    installDirectory: installB, stateDirectory: stateDir)
                let movedWithHistory = AutoStartController(
                    service: service,
                    store: AutoStartStore(defaults: defaults),
                    evidenceSource: sourceB).runLaunchCheck()
                try expect(movedWithHistory.classification == .existingInstall(.historyMarker)
                               && !movedWithHistory.attemptedRegistration
                               && service.registerCalls == 1,
                           "d) 移除后换路径重启不得自动注册")

                try withStore { noMarkerStore, _ in
                    let movedNoMarker = AutoStartController(
                        service: service,
                        store: noMarkerStore,
                        evidenceSource: sourceB).runLaunchCheck()
                    try expect(movedNoMarker.classification == .existingInstall(.existingReceipt)
                                   && !movedNoMarker.attemptedRegistration
                                   && service.registerCalls == 1,
                               "d) 移除后换路径且无历史标记也不得自动注册")
                }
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

            // 没有可靠首装凭据的旧安装也能靠用户主动打开开关重新注册。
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

        // 非全新 fixture（空目录/换路径）仍可由用户手动开启自启。
        try withTempDir { root in
            let stateDir = try makeStateDir(root)
            let installDir = try makeInstallDir(root, name: "existing-manual")
            try simulateExistingInstall(installDir: installDir)
            let source = FileAutoStartEvidenceSource(
                installDirectory: installDir, stateDirectory: stateDir)
            try withStore { store, _ in
                let service = FakeAutoStartService(status: .notRegistered)
                service.statusAfterRegister = .enabled
                let controller = AutoStartController(
                    service: service, store: store, evidenceSource: source)
                let launch = controller.runLaunchCheck()
                try expect(!launch.attemptedRegistration && service.registerCalls == 0,
                           "既有安装启动判定不自动注册")
                let enabled = controller.setEnabled(true)
                try expect(enabled.presentation.isOn && service.registerCalls == 1,
                           "既有安装仍可通过用户手动开启自启")
            }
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
                               .systemStateUnavailable,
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
