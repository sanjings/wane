// 不编进 App。本机：
// swiftc -parse-as-library -o /tmp/autostart-test \
//   native/AutoStart.swift native/AutoStartSelfTest.swift && /tmp/autostart-test

import Foundation

private struct AutoStartTestFailure: Error, CustomStringConvertible { let description: String }
private struct FakeAutoStartError: Error {}

private final class FakeAutoStartService: AutoStartService {
    var status: AutoStartSystemStatus
    var onRegister: (() throws -> AutoStartSystemStatus)?
    var onUnregister: (() throws -> AutoStartSystemStatus)?
    private(set) var registerCalls = 0
    private(set) var unregisterCalls = 0

    init(_ status: AutoStartSystemStatus) { self.status = status }
    func currentStatus() -> AutoStartSystemStatus { status }
    func register() throws {
        registerCalls += 1
        if let fn = onRegister { status = try fn() } else { status = .enabled }
    }
    func unregister() throws {
        unregisterCalls += 1
        if let fn = onUnregister { status = try fn() } else { status = .notRegistered }
    }
}

private enum AutoStartSelfTest {
    static func expect(_ cond: Bool, _ msg: String) throws {
        if !cond { throw AutoStartTestFailure(description: msg) }
    }

    static func withStore(_ body: (AutoStartStore, UserDefaults) throws -> Void) throws {
        let suite = "wane.selftest.autostart.\(UUID().uuidString)"
        guard let defaults = UserDefaults(suiteName: suite) else {
            throw AutoStartTestFailure(description: "无法创建测试 UserDefaults")
        }
        defaults.removePersistentDomain(forName: suite)
        defer { defaults.removePersistentDomain(forName: suite) }
        try body(AutoStartStore(defaults: defaults), defaults)
    }

    static func runAll() throws {
        // 1. 穷举 5 statuses × 6 notices × 2 busy = 60 个展示态不变量
        var presentationStates = 0
        for status in AutoStartSystemStatus.allCases {
            for notice in AutoStartNotice.allCases {
                let p = AutoStartPresentation.make(status: status, notice: notice)
                try expect(p.isOn == (status == .enabled), "isOn 必须严格等于 enabled")
                try expect(p.isControlEnabled == (status != .unsupportedSystem), "macOS 12 必须禁用开关")
                // 未确认成功时引导绝不承诺已自启
                if status != .enabled || notice != .none {
                    try expect(p.onboardingState != .enabled, "未确认开启不得承诺已自启: \(status)/\(notice)")
                } else {
                    try expect(p.onboardingState == .enabled, "已确认开启应显示开启文案")
                }
                for busy in [false, true] {
                    presentationStates += 1
                    let detail = AutoStartCopy.detailText(for: p, busy: busy)
                    try expect(!detail.isEmpty, "detailText 不可为空")
                    if busy {
                        try expect(detail == AutoStartCopy.confirming, "busy 必须显示确认中")
                    } else if let action = p.actionText {
                        try expect(detail == action, "有提示时仅显示提示不叠加")
                    }
                }
            }
        }

        // 2. 穷举启动检查（5 statuses × 2 history = 10 态）：绝不调用 register/unregister
        for status in AutoStartSystemStatus.allCases {
            for hadHistory in [false, true] {
                try withStore { store, _ in
                    store.isInitialized = hadHistory
                    let svc = FakeAutoStartService(status)
                    let ctrl = AutoStartController(service: svc, store: store)
                    let out = ctrl.runLaunchCheck()
                    try expect(!out.attemptedRegistration, "启动检查不得自动注册")
                    try expect(svc.registerCalls == 0 && svc.unregisterCalls == 0, "启动检查不得改动登录项")
                    try expect(out.presentation == .statusOnly(status), "启动呈现必须回显系统真实态")
                    try expect(store.isInitialized, "启动检查后必写已评估标记")
                    // currentPresentation 只读不改状态
                    try expect(ctrl.currentPresentation() == .statusOnly(status), "刷新只读系统态")
                    try expect(svc.registerCalls == 0 && svc.unregisterCalls == 0, "刷新不得触发注册")
                }
            }
        }

        // 3. 穷举 setEnabled 转移矩阵（5 before × 2 desired × 5 after × 2 throws = 100 态）
        var transitionStates = 0
        for before in AutoStartSystemStatus.allCases {
            for desired in [true, false] {
                for after in AutoStartSystemStatus.allCases {
                    for shouldThrow in [false, true] {
                        transitionStates += 1
                        try withStore { store, _ in
                            let svc = FakeAutoStartService(before)
                            let handler: () throws -> AutoStartSystemStatus = {
                                if shouldThrow { throw FakeAutoStartError() }
                                return after
                            }
                            svc.onRegister = handler
                            svc.onUnregister = handler
                            let ctrl = AutoStartController(service: svc, store: store)
                            let res = ctrl.setEnabled(desired)
                            if before == .unsupportedSystem {
                                try expect(svc.registerCalls == 0 && svc.unregisterCalls == 0, "旧系统不得调注册接口")
                                try expect(res.presentation.notice == .unsupportedSystem && !res.presentation.isControlEnabled, "旧系统提示错误")
                                return
                            }
                            let finalStatus = shouldThrow ? before : after
                            try expect(res.presentation.status == finalStatus, "必须以回读真实态为准")
                            try expect(res.presentation.isOn == (finalStatus == .enabled), "isOn 忠实反映真实态")
                            let ok = desired ? (finalStatus == .enabled) : (finalStatus == .notRegistered)
                            if ok {
                                try expect(res.presentation == .statusOnly(finalStatus), "成功时无失败提示")
                            } else {
                                try expect(res.presentation.notice != .none, "未达目标态必须给出明确提示")
                            }
                        }
                    }
                }
            }
        }

        // 4. UnsupportedAutoStartService 契约
        let unsupported = UnsupportedAutoStartService()
        try expect(unsupported.currentStatus() == .unsupportedSystem, "旧系统状态")
        var regThrew = false
        do { try unsupported.register() } catch { regThrew = true }
        try expect(regThrew, "旧系统 register 必抛错")

        print("autostart self-test ok (exhaustive=\(presentationStates + transitionStates + 10) states)")
    }
}

@main
struct AutoStartSelfTestMain {
    static func main() {
        do {
            try AutoStartSelfTest.runAll()
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }
}
