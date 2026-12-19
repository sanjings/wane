// macOS 13+ 的真实登录项适配器。只在这里调用 SMAppService；纯逻辑与自测不依赖它。
// 适配器不执行任何注册动作，只有 App 启动判定为可靠全新安装或用户在设置里主动开启时，
// 由 AutoStartController 调用 register()/unregister()。

import Foundation
import ServiceManagement

@available(macOS 13.0, *)
final class SMAppServiceAutoStartService: AutoStartService {
    private let service: SMAppService

    init(service: SMAppService = .mainApp) {
        self.service = service
    }

    func currentStatus() -> AutoStartSystemStatus {
        switch service.status {
        case .enabled:
            return .enabled
        case .notRegistered:
            return .notRegistered
        case .requiresApproval:
            return .requiresApproval
        case .notFound:
            return .notFound
        @unknown default:
            // 未知系统状态按不可用处理，不当作未注册去自动注册。
            return .notFound
        }
    }

    func register() throws {
        try service.register()
    }

    func unregister() throws {
        try service.unregister()
    }
}

/// macOS 13+ 使用 SMAppService.mainApp；macOS 12 等旧系统返回不支持自动注册的降级服务。
enum AutoStartServiceFactory {
    static func make() -> AutoStartService {
        if #available(macOS 13.0, *) {
            return SMAppServiceAutoStartService()
        }
        return UnsupportedAutoStartService()
    }
}
