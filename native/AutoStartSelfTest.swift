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

extension AutoStartController {
    static func selfTest() -> Int32 {
        do {
            try runSelfTest()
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

    private static func makeStore() -> (store: AutoStartStore, defaults: UserDefaults, suite: String) {
        let suite = "wane.autostart.selftest.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defaults.removePersistentDomain(forName: suite)
        return (AutoStartStore(defaults: defaults), defaults, suite)
    }

    private static func runSelfTest() throws {
        try expectStatusAndCopyMapping()
        try expectLaunchDecisionMatrix()
        try expectStorePersistence()
        try expectFirstLaunchDefaultRegisterAndRespectSystemRemoval()
        try expectExistingSystemStateRespected()
        try expectFirstLaunchFailureEcho()
        try expectRefreshReadsSystemTruthWithoutMutation()
        try expectToggleImmediateAndReflectsTruth()
        try expectExplicitDisableStopsFutureAutoRegister()
        try expectToggleFailureEcho()
    }

    private static func expectStatusAndCopyMapping() throws {
        let on = AutoStartPresentation.statusOnly(.enabled)
        try expect(on.isOn && on.status == .enabled && on.notice == .none && on.actionText == nil,
                   "系统已开启时开关应为开且无提示")
        try expect(on.helperText == AutoStartCopy.enabledHelp
                       && on.helperText?.contains("菜单栏") == true
                       && on.helperText?.contains("不占 Dock") == true,
                   "开启时应说明只在菜单栏显示、不占 Dock")

        let off = AutoStartPresentation.statusOnly(.notRegistered)
        try expect(!off.isOn && off.status == .notRegistered && off.notice == .none
                       && off.actionText == nil && off.helperText == nil,
                   "系统未注册时开关应为关、无失败提示")

        let approval = AutoStartPresentation.statusOnly(.requiresApproval)
        try expect(!approval.isOn && approval.notice == .needsApproval
                       && approval.actionText == AutoStartCopy.enableFailure
                       && approval.helperText == nil,
                   "需批准/系统受限时应显示关和可行动提示")

        let notFound = AutoStartPresentation.statusOnly(.notFound)
        try expect(!notFound.isOn && notFound.notice == .notFound
                       && notFound.actionText == AutoStartCopy.enableFailure,
                   "找不到登录项时应显示关和可行动提示")

        try expect(AutoStartCopy.label == "开机时启动", "开关标签应为开机时启动")
        for notice in [AutoStartNotice.needsApproval, .notFound, .enableFailed, .disableFailed] {
            guard let text = notice.actionText else {
                throw AutoStartTestFailure(description: "\(notice) 缺少可行动提示")
            }
            try expect(text.contains("系统设置 → 通用 → 登录项与扩展"),
                       "\(notice) 的提示应给出系统设置路径")
        }
        try expect(AutoStartCopy.disableFailure.contains("关闭 Wane"),
                   "关闭失败文案应指向关闭 Wane")

        let allCopy = [AutoStartCopy.label, AutoStartCopy.enabledHelp,
                       AutoStartCopy.enableFailure, AutoStartCopy.disableFailure]
        for text in allCopy {
            let lower = text.lowercased()
            for banned in ["smappservice", "bundle id", "bundleid", "bundle identifier", "api"] {
                try expect(!lower.contains(banned), "用户文案不应出现工程术语 \(banned)：\(text)")
            }
        }
    }

    private static func expectLaunchDecisionMatrix() throws {
        for status in AutoStartSystemStatus.allCases {
            try expect(AutoStartLaunchDecision.decide(isInitialized: true, status: status) == .alreadyInitialized,
                       "已初始化后任何系统状态都不应再自动注册：\(status)")
            let expected: AutoStartLaunchDecision = status == .notRegistered
                ? .markInitializedAndRegister
                : .markInitializedOnly(status)
            try expect(AutoStartLaunchDecision.decide(isInitialized: false, status: status) == expected,
                       "首次启动判定矩阵不正确：\(status)")
        }
    }

    private static func expectStorePersistence() throws {
        let (store, defaults, suite) = makeStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        try expect(!store.isInitialized, "新安装还没有首次启动标记")
        try expect(store.consumeFirstLaunch(), "第一次启动应消费首次启动标记")
        try expect(store.isInitialized && !store.consumeFirstLaunch(),
                   "第二次启动不应再次消费首次启动标记")

        let reopened = AutoStartStore(defaults: defaults)
        try expect(reopened.isInitialized && !reopened.consumeFirstLaunch(),
                   "标记应跨实例持久化")
        reopened.isInitialized = false
        try expect(!reopened.isInitialized && reopened.consumeFirstLaunch(),
                   "清除标记后应重新视为首次启动")
    }

    private static func expectFirstLaunchDefaultRegisterAndRespectSystemRemoval() throws {
        let (store, defaults, suite) = makeStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        let service = FakeAutoStartService(status: .notRegistered)
        service.statusAfterRegister = .enabled
        let controller = AutoStartController(service: service, store: store)

        let first = controller.runFirstLaunchIfNeeded()
        try expect(first.attemptedRegistration && service.registerCalls == 1,
                   "首次启动且系统未注册时应尝试注册一次")
        try expect(first.presentation.isOn && first.presentation.notice == .none
                       && first.presentation.helperText == AutoStartCopy.enabledHelp,
                   "首次注册成功后应显示真实开启状态")
        try expect(store.isInitialized, "首次启动处理后应写入本地标记")

        // 模拟用户在系统设置里移除 Wane：系统状态回到未注册。
        service.status = .notRegistered
        let afterSystemRemoval = AutoStartController(service: service, store: store)
            .runFirstLaunchIfNeeded()
        try expect(!afterSystemRemoval.attemptedRegistration && service.registerCalls == 1,
                   "系统移除后再次启动不得自动重新注册")
        try expect(!afterSystemRemoval.presentation.isOn
                       && afterSystemRemoval.presentation.notice == .none,
                   "系统移除后应如实显示关闭")

        // 升级后换一个 Store 实例读同一份 UserDefaults，也不得重开。
        let afterUpgrade = AutoStartController(
            service: service,
            store: AutoStartStore(defaults: defaults)).runFirstLaunchIfNeeded()
        try expect(!afterUpgrade.attemptedRegistration && service.registerCalls == 1,
                   "版本更新后不得重新打开")
    }

    private static func expectExistingSystemStateRespected() throws {
        for status in [AutoStartSystemStatus.enabled, .requiresApproval, .notFound] {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: status)
            let controller = AutoStartController(service: service, store: store)

            let outcome = controller.runFirstLaunchIfNeeded()
            try expect(!outcome.attemptedRegistration && service.registerCalls == 0,
                       "系统已有明确状态时不得抢先注册：\(status)")
            try expect(outcome.presentation == .statusOnly(status),
                       "应展示系统真实状态：\(status)")
            try expect(store.isInitialized, "已有的系统状态也应记为已初始化：\(status)")

            let again = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(!again.attemptedRegistration && service.registerCalls == 0,
                       "后续启动不得注册：\(status)")
        }
    }

    private static func expectFirstLaunchFailureEcho() throws {
        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.registerError = FakeAutoStartError()
            let outcome = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                       "首次启动应尝试注册")
            try expect(!outcome.presentation.isOn && outcome.presentation.status == .notRegistered,
                       "注册抛错后回显真实未注册状态，不假装成功")
            try expect(outcome.presentation.notice == .enableFailed
                           && outcome.presentation.actionText == AutoStartCopy.enableFailure,
                       "注册失败应给出可行动提示")
            try expect(store.isInitialized, "失败也是一次性首次启动处理，后续不自动重试")
            let again = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(!again.attemptedRegistration && service.registerCalls == 1,
                       "首次注册失败后再次启动不自动重试")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            let outcome = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                       "首次启动应尝试注册")
            try expect(!outcome.presentation.isOn
                           && outcome.presentation.notice == .enableFailed
                           && outcome.presentation.actionText == AutoStartCopy.enableFailure,
                       "注册返回成功但系统状态仍未注册时不能假装成功")
            try expect(store.isInitialized, "首次启动处理后应写入标记")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .requiresApproval
            let outcome = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                       "首次启动应尝试注册")
            try expect(!outcome.presentation.isOn
                           && outcome.presentation.status == .requiresApproval
                           && outcome.presentation.notice == .needsApproval
                           && outcome.presentation.actionText == AutoStartCopy.enableFailure,
                       "注册后需要批准时应回显需批准状态与提示")
            try expect(store.isInitialized, "需批准状态应记为已初始化，避免下次重复注册")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .notFound
            let outcome = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                       "首次启动应尝试注册")
            try expect(!outcome.presentation.isOn
                           && outcome.presentation.notice == .notFound
                           && outcome.presentation.actionText == AutoStartCopy.enableFailure,
                       "找不到登录项时应回显真实状态与可行动提示")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .enabled
            service.registerError = FakeAutoStartError()
            let outcome = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
            try expect(outcome.attemptedRegistration && service.registerCalls == 1,
                       "首次启动应尝试注册")
            try expect(outcome.presentation.isOn && outcome.presentation.notice == .none,
                       "即使调用抛错，回读系统确已开启时按真实状态显示为开")
        }
    }

    private static func expectRefreshReadsSystemTruthWithoutMutation() throws {
        let (store, defaults, suite) = makeStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        let service = FakeAutoStartService(status: .enabled)
        let controller = AutoStartController(service: service, store: store)

        let on = controller.currentPresentation()
        try expect(on.isOn && on.notice == .none, "刷新应读取系统真实开启状态")
        try expect(!store.isInitialized, "只是刷新展示不应写入首次启动标记")
        try expect(service.registerCalls == 0 && service.unregisterCalls == 0,
                   "刷新状态不应注册或注销")

        service.status = .notRegistered
        let off = controller.currentPresentation()
        try expect(!off.isOn && off.notice == .none, "系统移除后重新打开设置应显示关闭")

        service.status = .requiresApproval
        let approval = controller.currentPresentation()
        try expect(!approval.isOn && approval.notice == .needsApproval
                       && approval.actionText == AutoStartCopy.enableFailure,
                   "系统禁用后重新打开设置应显示需批准与提示")
        try expect(service.registerCalls == 0 && service.unregisterCalls == 0,
                   "刷新状态全程不应触碰系统登录项")
    }

    private static func expectToggleImmediateAndReflectsTruth() throws {
        let (store, defaults, suite) = makeStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        let service = FakeAutoStartService(status: .notRegistered)
        service.statusAfterRegister = .enabled
        let controller = AutoStartController(service: service, store: store)

        let enabled = controller.setEnabled(true)
        try expect(enabled.requestedEnabled && enabled.presentation.isOn
                       && enabled.presentation.notice == .none,
                   "打开开关应立即注册并显示开启")
        try expect(service.registerCalls == 1 && store.isInitialized,
                   "打开开关应调用注册并写入已初始化标记")

        service.statusAfterUnregister = .notRegistered
        let disabled = controller.setEnabled(false)
        try expect(!disabled.requestedEnabled && !disabled.presentation.isOn
                       && disabled.presentation.notice == .none,
                   "关闭开关应立即注销并显示关闭")
        try expect(service.unregisterCalls == 1 && store.isInitialized,
                   "关闭开关应调用注销并保持已初始化标记")

        // 外部在系统设置里改动后，重新打开设置读系统真实状态。
        service.status = .enabled
        let externallyEnabled = controller.currentPresentation()
        try expect(externallyEnabled.isOn && externallyEnabled.notice == .none,
                   "系统设置里重新开启后应显示开")
        try expect(service.registerCalls == 1 && service.unregisterCalls == 1,
                   "读取状态不应新增注册或注销调用")

        service.status = .requiresApproval
        let externallyDisabled = controller.currentPresentation()
        try expect(!externallyDisabled.isOn
                       && externallyDisabled.notice == .needsApproval,
                   "系统设置里关闭后应显示需批准")

        service.status = .notRegistered
        let relaunched = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
        try expect(!relaunched.attemptedRegistration && service.registerCalls == 1,
                   "开关操作后系统移除，再次启动不得自动重新注册")
    }

    private static func expectExplicitDisableStopsFutureAutoRegister() throws {
        let (store, defaults, suite) = makeStore()
        defer { defaults.removePersistentDomain(forName: suite) }
        let service = FakeAutoStartService(status: .enabled)
        service.statusAfterUnregister = .notRegistered
        let controller = AutoStartController(service: service, store: store)

        let disabled = controller.setEnabled(false)
        try expect(!disabled.presentation.isOn && disabled.presentation.notice == .none,
                   "App 内关闭后应显示关闭")
        try expect(service.unregisterCalls == 1 && store.isInitialized,
                   "App 内关闭应写入已初始化标记")

        let relaunched = AutoStartController(service: service, store: store).runFirstLaunchIfNeeded()
        try expect(!relaunched.attemptedRegistration && service.registerCalls == 0,
                   "App 内关闭后重启不得自动重新注册")
        try expect(!relaunched.presentation.isOn, "重启后仍显示关闭")
    }

    private static func expectToggleFailureEcho() throws {
        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.registerError = FakeAutoStartError()
            let result = AutoStartController(service: service, store: store).setEnabled(true)
            try expect(result.requestedEnabled && !result.presentation.isOn
                           && result.presentation.status == .notRegistered,
                       "开启失败时开关应回到真实关闭状态")
            try expect(result.presentation.notice == .enableFailed
                           && result.presentation.actionText == AutoStartCopy.enableFailure,
                       "开启失败应在原项给出可行动提示")
            try expect(store.isInitialized, "用户操作开关后应记录已初始化")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .requiresApproval
            let result = AutoStartController(service: service, store: store).setEnabled(true)
            try expect(!result.presentation.isOn
                           && result.presentation.status == .requiresApproval
                           && result.presentation.notice == .needsApproval
                           && result.presentation.actionText == AutoStartCopy.enableFailure,
                       "开启后需批准时开关应回显关并提示允许 Wane")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .notRegistered)
            service.statusAfterRegister = .notFound
            let result = AutoStartController(service: service, store: store).setEnabled(true)
            try expect(!result.presentation.isOn
                           && result.presentation.notice == .notFound
                           && result.presentation.actionText == AutoStartCopy.enableFailure,
                       "开启后找不到登录项时应回显真实状态与提示")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .enabled)
            service.unregisterError = FakeAutoStartError()
            let result = AutoStartController(service: service, store: store).setEnabled(false)
            try expect(!result.requestedEnabled && result.presentation.isOn
                           && result.presentation.status == .enabled,
                       "取消失败时开关应保持真实开启状态")
            try expect(result.presentation.notice == .disableFailed
                           && result.presentation.actionText == AutoStartCopy.disableFailure,
                       "取消失败应给出关闭 Wane 的可行动提示")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .enabled)
            let result = AutoStartController(service: service, store: store).setEnabled(false)
            try expect(result.presentation.isOn
                           && result.presentation.notice == .disableFailed
                           && result.presentation.actionText == AutoStartCopy.disableFailure,
                       "注销返回成功但系统仍开启时不能假装关闭")
        }

        do {
            let (store, defaults, suite) = makeStore()
            defer { defaults.removePersistentDomain(forName: suite) }
            let service = FakeAutoStartService(status: .enabled)
            service.statusAfterUnregister = .notRegistered
            service.unregisterError = FakeAutoStartError()
            let result = AutoStartController(service: service, store: store).setEnabled(false)
            try expect(!result.presentation.isOn && result.presentation.notice == .none,
                       "即使调用抛错，回读系统确已注销时按真实状态显示为关")
        }
    }
}

@main
struct AutoStartSelfTestMain {
    static func main() {
        exit(AutoStartController.selfTest())
    }
}
