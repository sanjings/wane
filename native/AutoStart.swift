// 开机自启的状态判定与数据层。不依赖 AppKit / ServiceManagement，方便单独自测。
//
// 系统登录项状态由调用方通过 AutoStartService 提供，后续由 macOS 13+ 的
// SMAppService.mainApp 适配器实现；本文件不直接调用系统 API，也不注册任何登录项。
//
// 关于「系统移除」与「首次未注册」的区分：
// - SMAppService 的 .notRegistered 同时覆盖「从未注册」和「用户在系统设置里移除」，
//   仅靠系统状态无法区分。
// - 本地只持久化一个「首次启动判定已处理」标记。首次启动处理（无论注册成功与否）后
//   立刻写入；之后启动、升级或重建都只读取系统真实状态，绝不自动重新注册。只有用户
//   在 App 内主动打开开关时才重新注册。
// - 本版本之前就已由用户从系统设置移除的旧安装没有这个标记，与从未注册无法区分，
//   按首次启动规则默认注册。这是标记方案的已知边界，不做猜测性探测。

import Foundation

/// 系统登录项的真实状态，对应 SMAppService.Status 的四种状态。
enum AutoStartSystemStatus: String, Equatable, CaseIterable {
    case enabled
    case notRegistered
    case requiresApproval
    case notFound
}

/// 面向用户的文案候选。界面布局与最终文案待 PMO / 产品审后接入。
enum AutoStartCopy {
    static let label = "开机时启动"
    static let enabledHelp = "开机时自动出现在菜单栏，不占 Dock"
    static let enableFailure = "无法自动开启，请在系统设置 → 通用 → 登录项与扩展 中允许 Wane"
    static let disableFailure = "无法自动关闭，请在系统设置 → 通用 → 登录项与扩展 中关闭 Wane"
}

enum AutoStartNotice: Equatable {
    case none
    case needsApproval
    case notFound
    case enableFailed
    case disableFailed

    var actionText: String? {
        switch self {
        case .none:
            return nil
        case .needsApproval, .notFound, .enableFailed:
            return AutoStartCopy.enableFailure
        case .disableFailed:
            return AutoStartCopy.disableFailure
        }
    }
}

struct AutoStartPresentation: Equatable {
    let status: AutoStartSystemStatus
    let isOn: Bool
    let notice: AutoStartNotice
    let helperText: String?

    var actionText: String? { notice.actionText }

    static func make(status: AutoStartSystemStatus, notice: AutoStartNotice = .none) -> AutoStartPresentation {
        AutoStartPresentation(
            status: status,
            isOn: status == .enabled,
            notice: notice,
            helperText: status == .enabled ? AutoStartCopy.enabledHelp : nil)
    }

    /// 只按系统真实状态展示；需批准 / 找不到时给出下一步提示。
    static func statusOnly(_ status: AutoStartSystemStatus) -> AutoStartPresentation {
        let notice: AutoStartNotice
        switch status {
        case .enabled, .notRegistered:
            notice = .none
        case .requiresApproval:
            notice = .needsApproval
        case .notFound:
            notice = .notFound
        }
        return make(status: status, notice: notice)
    }
}

/// 首次启动判定。系统已经是开启 / 需批准 / 找不到时只记录已初始化，不抢着注册；
/// 只有「未初始化且系统明确未注册」才尝试默认注册。
enum AutoStartLaunchDecision: Equatable {
    case alreadyInitialized
    case markInitializedOnly(AutoStartSystemStatus)
    case markInitializedAndRegister

    static func decide(isInitialized: Bool, status: AutoStartSystemStatus) -> AutoStartLaunchDecision {
        if isInitialized { return .alreadyInitialized }
        if status == .notRegistered { return .markInitializedAndRegister }
        return .markInitializedOnly(status)
    }
}

protocol AutoStartService {
    func currentStatus() -> AutoStartSystemStatus
    func register() throws
    func unregister() throws
}

/// UserDefaults 持久化。只存「首次启动判定已处理」标记，不存凭据，不写 config.json。
/// 状态展示始终以系统真实状态为准，不用本地缓存代替。
final class AutoStartStore {
    static let initializedKey = "wane.autostart.initialized"

    private let defaults: UserDefaults

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
    }

    var isInitialized: Bool {
        get { defaults.bool(forKey: Self.initializedKey) }
        set { defaults.set(newValue, forKey: Self.initializedKey) }
    }

    /// 原子地标记首次启动已处理：只有第一次返回 true，之后启动都返回 false。
    @discardableResult
    func consumeFirstLaunch() -> Bool {
        if isInitialized { return false }
        isInitialized = true
        return true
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

    init(service: AutoStartService, store: AutoStartStore) {
        self.service = service
        self.store = store
    }

    /// App 启动时调用一次，不抛错、不阻塞菜单与取数。
    /// 首次启动按规则尝试注册；之后只读取系统真实状态，不会重新注册。
    func runFirstLaunchIfNeeded() -> AutoStartLaunchOutcome {
        let statusBefore = service.currentStatus()
        let firstLaunch = store.consumeFirstLaunch()
        let decision = AutoStartLaunchDecision.decide(isInitialized: !firstLaunch, status: statusBefore)
        switch decision {
        case .alreadyInitialized:
            return AutoStartLaunchOutcome(
                attemptedRegistration: false,
                presentation: .statusOnly(statusBefore))
        case .markInitializedOnly(let status):
            return AutoStartLaunchOutcome(
                attemptedRegistration: false,
                presentation: .statusOnly(status))
        case .markInitializedAndRegister:
            do {
                try service.register()
            } catch {
                // 调用结果不作数，下面重新读取的系统状态才是真实状态。
            }
            let statusAfter = service.currentStatus()
            if statusAfter == .enabled {
                return AutoStartLaunchOutcome(
                    attemptedRegistration: true,
                    presentation: .statusOnly(statusAfter))
            }
            let notice: AutoStartNotice
            switch statusAfter {
            case .requiresApproval:
                notice = .needsApproval
            case .notFound:
                notice = .notFound
            case .enabled, .notRegistered:
                notice = .enableFailed
            }
            return AutoStartLaunchOutcome(
                attemptedRegistration: true,
                presentation: .make(status: statusAfter, notice: notice))
        }
    }

    /// 每次打开设置或刷新时调用：只读系统真实状态，不改标记，也不注册或注销。
    func currentPresentation() -> AutoStartPresentation {
        .statusOnly(service.currentStatus())
    }

    /// 设置开关切换后立即调用。之后无论结果都回读系统真实状态，失败不假装成功。
    func setEnabled(_ enabled: Bool) -> AutoStartActionResult {
        // 用户已经明确操作过开关，之后系统里再移除也不得自动重开。
        store.isInitialized = true
        do {
            if enabled {
                try service.register()
            } else {
                try service.unregister()
            }
        } catch {
            // 忽略错误本身，以回读到的系统状态为准。
        }
        let statusAfter = service.currentStatus()
        let succeeded = enabled ? statusAfter == .enabled : statusAfter == .notRegistered
        if succeeded {
            return AutoStartActionResult(
                requestedEnabled: enabled,
                presentation: .statusOnly(statusAfter))
        }
        let notice: AutoStartNotice
        if enabled {
            switch statusAfter {
            case .requiresApproval:
                notice = .needsApproval
            case .notFound:
                notice = .notFound
            case .enabled, .notRegistered:
                notice = .enableFailed
            }
        } else {
            notice = .disableFailed
        }
        return AutoStartActionResult(
            requestedEnabled: enabled,
            presentation: .make(status: statusAfter, notice: notice))
    }
}
