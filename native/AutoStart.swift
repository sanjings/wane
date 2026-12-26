// 开机自启的状态判定与数据层（不依赖 AppKit / ServiceManagement）。
// 产品策略：启动判定一律保持系统现状、不自动注册/注销；仅用户在设置里切换开关时操作登录项。

import Foundation

enum AutoStartSystemStatus: String, Equatable, CaseIterable {
    case enabled, notRegistered, requiresApproval, notFound, unsupportedSystem
}

enum AutoStartCopy {
    static let label = "开机时启动"
    static let offHelp = "登录后自动在菜单栏显示 Wane"
    static let approval = "请在系统设置的「登录项」中允许 Wane。"
    static let enableFailure = "未能开启。请在系统设置中检查登录项。"
    static let disableFailure = "未能关闭。请在系统设置的登录项中关闭 Wane。"
    static let unsupportedSystemVersion = "此开关需要 macOS 13 或更新版本。"
    static let unsupportedSystemManual = "请在系统偏好设置 → 用户与群组 → 登录项 中手动添加 Wane。"
    static let unsupportedSystem = unsupportedSystemVersion + unsupportedSystemManual
    static let confirming = "正在确认…"
    static let instantHelp = "更改立即生效。"

    static func detailText(for presentation: AutoStartPresentation, busy: Bool = false) -> String {
        if busy { return confirming }
        if let action = presentation.actionText { return action }
        return offHelp + "。" + instantHelp
    }
}

enum AutoStartNotice: Equatable, CaseIterable {
    case none, needsApproval, notFound, enableFailed, disableFailed, unsupportedSystem

    var actionText: String? {
        switch self {
        case .none: return nil
        case .needsApproval: return AutoStartCopy.approval
        case .notFound, .enableFailed: return AutoStartCopy.enableFailure
        case .disableFailed: return AutoStartCopy.disableFailure
        case .unsupportedSystem: return AutoStartCopy.unsupportedSystem
        }
    }
}

enum AutoStartOnboardingCopy {
    static let enabled = "Wane 会在登录后自动出现在菜单栏，不占用 Dock。"
    static let notEnabled = "Wane 显示在菜单栏，不占用 Dock。"
    static let requiresApproval = "Wane 显示在菜单栏。要在登录时自动启动，请在系统设置的「登录项」中允许 Wane。"
    static let enableFailed = "Wane 显示在菜单栏。未能开启自动启动，可稍后在 Wane 设置中重试。"
}

enum AutoStartOnboardingState: Equatable {
    case enabled, notEnabled, requiresApproval, enableFailed

    var sentence: String {
        switch self {
        case .enabled: return AutoStartOnboardingCopy.enabled
        case .notEnabled: return AutoStartOnboardingCopy.notEnabled
        case .requiresApproval: return AutoStartOnboardingCopy.requiresApproval
        case .enableFailed: return AutoStartOnboardingCopy.enableFailed
        }
    }
}

struct AutoStartPresentation: Equatable {
    let status: AutoStartSystemStatus
    let isOn: Bool
    let isControlEnabled: Bool
    let notice: AutoStartNotice
    let helperText: String?

    var actionText: String? { notice.actionText }

    var onboardingState: AutoStartOnboardingState {
        if notice == .needsApproval || (notice == .none && status == .requiresApproval) { return .requiresApproval }
        if notice == .enableFailed || notice == .notFound || (notice == .none && status == .notFound) { return .enableFailed }
        return (notice == .none && status == .enabled) ? .enabled : .notEnabled
    }

    static func make(status: AutoStartSystemStatus, notice: AutoStartNotice = .none) -> AutoStartPresentation {
        AutoStartPresentation(
            status: status,
            isOn: status == .enabled,
            isControlEnabled: status != .unsupportedSystem,
            notice: notice,
            helperText: status == .notRegistered && notice == .none ? AutoStartCopy.offHelp : nil)
    }

    static func statusOnly(_ status: AutoStartSystemStatus) -> AutoStartPresentation {
        let notice: AutoStartNotice
        switch status {
        case .enabled, .notRegistered: notice = .none
        case .requiresApproval: notice = .needsApproval
        case .notFound: notice = .notFound
        case .unsupportedSystem: notice = .unsupportedSystem
        }
        return make(status: status, notice: notice)
    }
}

protocol AutoStartService {
    func currentStatus() -> AutoStartSystemStatus
    func register() throws
    func unregister() throws
}

final class AutoStartStore {
    static let initializedKey = "wane.autostart.initialized"
    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) { self.defaults = defaults }

    var isInitialized: Bool {
        get { defaults.bool(forKey: Self.initializedKey) }
        set { defaults.set(newValue, forKey: Self.initializedKey) }
    }

    func markEvaluated() {
        if !isInitialized { isInitialized = true }
    }
}

struct AutoStartLaunchOutcome: Equatable {
    let attemptedRegistration: Bool
    let presentation: AutoStartPresentation
}

struct AutoStartActionResult: Equatable {
    let requestedEnabled: Bool
    let presentation: AutoStartPresentation
}

final class AutoStartController {
    private let service: AutoStartService
    private let store: AutoStartStore

    init(service: AutoStartService, store: AutoStartStore = AutoStartStore()) {
        self.service = service
        self.store = store
    }

    /// 启动时仅读取系统真实状态并记录已评估，绝不自动注册或注销登录项。
    func runLaunchCheck() -> AutoStartLaunchOutcome {
        let status = service.currentStatus()
        store.markEvaluated()
        return AutoStartLaunchOutcome(attemptedRegistration: false, presentation: .statusOnly(status))
    }

    func currentPresentation() -> AutoStartPresentation {
        .statusOnly(service.currentStatus())
    }

    func setEnabled(_ enabled: Bool) -> AutoStartActionResult {
        store.markEvaluated()
        let before = service.currentStatus()
        if before == .unsupportedSystem {
            return AutoStartActionResult(
                requestedEnabled: enabled,
                presentation: .make(status: before, notice: .unsupportedSystem))
        }
        do {
            if enabled { try service.register() } else { try service.unregister() }
        } catch {}
        let after = service.currentStatus()
        if enabled ? (after == .enabled) : (after == .notRegistered) {
            return AutoStartActionResult(requestedEnabled: enabled, presentation: .statusOnly(after))
        }
        let notice: AutoStartNotice
        if enabled {
            switch after {
            case .requiresApproval: notice = .needsApproval
            case .notFound: notice = .notFound
            case .unsupportedSystem: notice = .unsupportedSystem
            case .enabled, .notRegistered: notice = .enableFailed
            }
        } else {
            notice = after == .unsupportedSystem ? .unsupportedSystem : .disableFailed
        }
        return AutoStartActionResult(requestedEnabled: enabled, presentation: .make(status: after, notice: notice))
    }
}

struct UnsupportedAutoStartService: AutoStartService {
    func currentStatus() -> AutoStartSystemStatus { .unsupportedSystem }
    func register() throws { throw AutoStartUnsupportedError.unsupportedSystem }
    func unregister() throws { throw AutoStartUnsupportedError.unsupportedSystem }
}

enum AutoStartUnsupportedError: Error { case unsupportedSystem }
