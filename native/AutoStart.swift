// 开机自启的状态判定与数据层。不依赖 AppKit / ServiceManagement，方便单独自测。
//
// 产品策略（v0.4.2 确认）：
// - 仅当能可靠识别为「全新安装」且没有历史关闭/移除选择时，才在启动时默认注册。
// - SMAppService 的 .notRegistered 同时覆盖「从未注册」和「用户在系统设置里移除」；
//   缺少初始化标记、notRegistered、新路径、空目录、存在 config.json 都不足以认定全新，
//   一律按「未知」处理，并在结果里列出缺口。
// - 升级与未知都保持系统现状：已开启保持开启；未注册不自动注册；待批准不显示为已开启。
// - 初始化标记在每次启动判定处理后写入；之后即使系统移除也不再自动重新开启。
// - 只有用户在设置里主动打开开关（setEnabled(true)）才重新注册。
//
// 全新安装凭据（version=2）：安装脚本只有在目标目录原本不存在、且用户级安装台账里没有
// 任何既有 Wane 安装/偏好状态时，才签发 kind=fresh 凭据。凭据绑定安装目录规范路径、
// 安装 ID，并与用户级台账中的首装 token 一致；App 校验全部通过才算可靠首装。
// 升级、换路径、空目录、复制旧配置/旧凭据、旧版 v1 凭据或台账缺失/不匹配都归为
// 既有安装或未知，保持现状不自动注册。设置入口仍可手动开启。

import Foundation

/// 系统登录项的真实状态，对应 SMAppService.Status 的四种状态；macOS 12 等不支持自动
/// 注册的系统使用 unsupportedSystem。
enum AutoStartSystemStatus: String, Equatable, CaseIterable {
    case enabled
    case notRegistered
    case requiresApproval
    case notFound
    case unsupportedSystem
}

/// 面向用户的文案，按 v0.4.2 设计需求 02 准备；设置界面接入待审。
enum AutoStartCopy {
    static let label = "开机时启动"
    /// 未开启时用于说明作用，仅在无错误/待批准提示时显示。
    static let offHelp = "登录后自动在菜单栏显示 Wane"
    static let approval = "请在系统设置的「登录项」中允许 Wane。"
    static let enableFailure = "未能开启。请在系统设置中检查登录项。"
    static let disableFailure = "未能关闭。请在系统设置的登录项中关闭 Wane。"
    static let unsupportedSystemVersion = "此开关需要 macOS 13 或更新版本。"
    static let unsupportedSystemManual = "请在系统偏好设置 → 用户与群组 → 登录项 中手动添加 Wane。"
    static let unsupportedSystem = unsupportedSystemVersion + unsupportedSystemManual
}

enum AutoStartNotice: Equatable {
    case none
    case needsApproval
    case notFound
    case enableFailed
    case disableFailed
    case unsupportedSystem

    var actionText: String? {
        switch self {
        case .none:
            return nil
        case .needsApproval:
            return AutoStartCopy.approval
        case .notFound, .enableFailed:
            return AutoStartCopy.enableFailure
        case .disableFailed:
            return AutoStartCopy.disableFailure
        case .unsupportedSystem:
            return AutoStartCopy.unsupportedSystem
        }
    }
}

/// 首次引导的状态短句，按 v0.4.2 设计需求 03 准备；引导界面接入待审。
enum AutoStartOnboardingCopy {
    static let enabled = "Wane 会在登录后自动出现在菜单栏，不占用 Dock。"
    static let notEnabled = "Wane 显示在菜单栏，不占用 Dock。"
    static let requiresApproval = "Wane 显示在菜单栏。要在登录时自动启动，请在系统设置的「登录项」中允许 Wane。"
    static let enableFailed = "Wane 显示在菜单栏。未能开启自动启动，可稍后在 Wane 设置中重试。"
}

/// 引导只使用已确认的自动启动状态：未确认成功时不得承诺已自启。
enum AutoStartOnboardingState: Equatable {
    case enabled
    case notEnabled
    case requiresApproval
    case enableFailed

    var sentence: String {
        switch self {
        case .enabled:
            return AutoStartOnboardingCopy.enabled
        case .notEnabled:
            return AutoStartOnboardingCopy.notEnabled
        case .requiresApproval:
            return AutoStartOnboardingCopy.requiresApproval
        case .enableFailed:
            return AutoStartOnboardingCopy.enableFailed
        }
    }
}

struct AutoStartPresentation: Equatable {
    let status: AutoStartSystemStatus
    let isOn: Bool
    /// macOS 12 等旧系统上设置行应禁用。
    let isControlEnabled: Bool
    let notice: AutoStartNotice
    let helperText: String?

    var actionText: String? { notice.actionText }

    /// 首次引导短句对应的状态；主动关闭、状态未确认与旧系统都按未开启处理。
    var onboardingState: AutoStartOnboardingState {
        if notice == .needsApproval || (notice == .none && status == .requiresApproval) {
            return .requiresApproval
        }
        if notice == .enableFailed || notice == .notFound
            || (notice == .none && status == .notFound) {
            return .enableFailed
        }
        if notice == .none && status == .enabled {
            return .enabled
        }
        return .notEnabled
    }

    static func make(status: AutoStartSystemStatus, notice: AutoStartNotice = .none) -> AutoStartPresentation {
        AutoStartPresentation(
            status: status,
            isOn: status == .enabled,
            isControlEnabled: status != .unsupportedSystem,
            notice: notice,
            helperText: status == .notRegistered && notice == .none ? AutoStartCopy.offHelp : nil)
    }

    /// 只按系统真实状态展示；需批准 / 找不到 / 不支持自动开启时给出下一步提示。
    static func statusOnly(_ status: AutoStartSystemStatus) -> AutoStartPresentation {
        let notice: AutoStartNotice
        switch status {
        case .enabled, .notRegistered:
            notice = .none
        case .requiresApproval:
            notice = .needsApproval
        case .notFound:
            notice = .notFound
        case .unsupportedSystem:
            notice = .unsupportedSystem
        }
        return make(status: status, notice: notice)
    }
}

/// 安装来源证据的校验结果。只有 .verifiedFirstInstall 需要同时通过：
/// 凭据 v2、安装目录规范路径匹配、fresh 类型带安装 ID 与首装 token、用户级台账
/// 记录同一 token/路径/安装 ID。新路径、空目录和 config.json 存在都不是证据。
enum AutoStartInstallProof: Equatable {
    case verifiedFirstInstall
    case upgrade
    case existing
    case unknown(gaps: [AutoStartInstallEvidenceGap])
}

enum AutoStartInstallEvidenceGap: String, Equatable, CaseIterable {
    case installReceiptMissing
    case installReceiptInvalid
    case installReceiptPathMismatch
    case firstInstallLedgerMissing
    case firstInstallLedgerInvalid
    case firstInstallTokenMismatch
    case initializationMarkerMissing
    case systemNotRegistered
    case systemStateUnavailable
}

enum AutoStartExistingReason: String, Equatable {
    case historyMarker
    case upgradeReceipt
    case existingReceipt
    case activeSystemStatus
}

enum AutoStartInstallClass: Equatable {
    case freshInstall
    case existingInstall(AutoStartExistingReason)
    case unknown(gaps: [AutoStartInstallEvidenceGap])
}

struct AutoStartEvidence: Equatable {
    let hasHistory: Bool
    let installProof: AutoStartInstallProof
    let systemStatus: AutoStartSystemStatus
}

enum AutoStartInstallClassifier {
    /// 判定顺序：已有历史标记 > 升级/既有安装凭据 > 系统里已有开启/待批准状态 >
    /// 通过路径与台账校验的可靠首装 > 未知（列出证据缺口）。新路径、空目录、
    /// config.json 是否存在都不参与判定。
    static func classify(_ evidence: AutoStartEvidence) -> AutoStartInstallClass {
        if evidence.hasHistory { return .existingInstall(.historyMarker) }
        switch evidence.installProof {
        case .upgrade:
            return .existingInstall(.upgradeReceipt)
        case .existing:
            return .existingInstall(.existingReceipt)
        case .verifiedFirstInstall:
            break
        case .unknown(let gaps):
            if evidence.systemStatus == .enabled || evidence.systemStatus == .requiresApproval {
                return .existingInstall(.activeSystemStatus)
            }
            return .unknown(gaps: gaps + systemGaps(for: evidence))
        }
        if evidence.systemStatus == .enabled || evidence.systemStatus == .requiresApproval {
            return .existingInstall(.activeSystemStatus)
        }
        return .freshInstall
    }

    private static func systemGaps(for evidence: AutoStartEvidence) -> [AutoStartInstallEvidenceGap] {
        var result: [AutoStartInstallEvidenceGap] = []
        if !evidence.hasHistory {
            result.append(.initializationMarkerMissing)
        }
        switch evidence.systemStatus {
        case .notRegistered:
            result.append(.systemNotRegistered)
        case .notFound, .unsupportedSystem:
            result.append(.systemStateUnavailable)
        case .enabled, .requiresApproval:
            break
        }
        return result
    }
}

enum AutoStartLaunchAction: Equatable {
    case registerFreshInstall
    case preserve
}

enum AutoStartLaunchDecision {
    /// 只有「可靠全新」且系统明确未注册时才默认注册；其余一律保持系统现状。
    static func decide(
        classification: AutoStartInstallClass,
        status: AutoStartSystemStatus
    ) -> AutoStartLaunchAction {
        if classification == .freshInstall && status == .notRegistered {
            return .registerFreshInstall
        }
        return .preserve
    }
}

protocol AutoStartService {
    func currentStatus() -> AutoStartSystemStatus
    func register() throws
    func unregister() throws
}

protocol AutoStartEvidenceSource {
    func installProof() -> AutoStartInstallProof
}

/// 从安装目录读取安装脚本写入的凭据，并与用户级首装台账交叉校验。
struct FileAutoStartEvidenceSource: AutoStartEvidenceSource {
    static let receiptFileName = ".wane-install-receipt.json"
    static let receiptVersion = 2
    static let ledgerFileName = "install-ledger.json"
    static let ledgerVersion = 1

    let installDirectory: URL
    let stateDirectory: URL

    static var defaultStateDirectory: URL {
        if let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask).first {
            return base.appendingPathComponent("Wane", isDirectory: true)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library", isDirectory: true)
            .appendingPathComponent("Application Support", isDirectory: true)
            .appendingPathComponent("Wane", isDirectory: true)
    }

    init(installDirectory: URL, stateDirectory: URL = FileAutoStartEvidenceSource.defaultStateDirectory) {
        self.installDirectory = installDirectory
        self.stateDirectory = stateDirectory
    }

    /// 从 config.json 的路径定位安装目录，和 Python 侧 `cd -P` 后的目录一致。
    init?(configPath: String?, stateDirectory: URL = FileAutoStartEvidenceSource.defaultStateDirectory) {
        guard let configPath, configPath.contains("/") else { return nil }
        let resolved = (configPath as NSString).resolvingSymlinksInPath
        let directory = (resolved as NSString).deletingLastPathComponent
        guard !directory.isEmpty else { return nil }
        self.init(
            installDirectory: URL(fileURLWithPath: directory, isDirectory: true),
            stateDirectory: stateDirectory)
    }

    var receiptURL: URL {
        installDirectory.appendingPathComponent(Self.receiptFileName)
    }

    var ledgerURL: URL {
        stateDirectory.appendingPathComponent(Self.ledgerFileName)
    }

    func installProof() -> AutoStartInstallProof {
        guard FileManager.default.fileExists(atPath: receiptURL.path) else {
            return .unknown(gaps: [.installReceiptMissing])
        }
        guard
            let data = try? Data(contentsOf: receiptURL),
            let file = try? JSONDecoder().decode(ReceiptFile.self, from: data),
            file.version == Self.receiptVersion
        else {
            return .unknown(gaps: [.installReceiptInvalid])
        }
        guard file.kind == "fresh" || file.kind == "upgrade" || file.kind == "existing" else {
            return .unknown(gaps: [.installReceiptInvalid])
        }
        guard let receiptPath = file.installPath, !receiptPath.isEmpty else {
            return .unknown(gaps: [.installReceiptInvalid])
        }
        guard Self.canonicalPath(receiptPath) == canonicalInstallPath else {
            return .unknown(gaps: [.installReceiptPathMismatch])
        }
        switch file.kind {
        case "upgrade":
            return .upgrade
        case "existing":
            return .existing
        default:
            break
        }
        guard
            let installId = file.installId, !installId.isEmpty,
            let token = file.firstInstallToken, !token.isEmpty
        else {
            return .unknown(gaps: [.installReceiptInvalid])
        }
        guard FileManager.default.fileExists(atPath: ledgerURL.path) else {
            return .unknown(gaps: [.firstInstallLedgerMissing])
        }
        guard
            let ledgerData = try? Data(contentsOf: ledgerURL),
            let ledger = try? JSONDecoder().decode(LedgerFile.self, from: ledgerData),
            ledger.version == Self.ledgerVersion
        else {
            return .unknown(gaps: [.firstInstallLedgerInvalid])
        }
        guard
            let ledgerId = ledger.installId, ledgerId == installId,
            let ledgerToken = ledger.firstInstallToken, !ledgerToken.isEmpty,
            ledgerToken == token,
            let ledgerPath = ledger.firstInstallPath, !ledgerPath.isEmpty,
            Self.canonicalPath(ledgerPath) == canonicalInstallPath
        else {
            return .unknown(gaps: [.firstInstallTokenMismatch])
        }
        return .verifiedFirstInstall
    }

    private var canonicalInstallPath: String {
        Self.canonicalPath(installDirectory.path)
    }

    private static func canonicalPath(_ path: String) -> String {
        // Foundation 的 resolvingSymlinksInPath 不会展开 /var 这类顶层别名；
        // 用 realpath 与安装脚本 `cd -P` 保持同一规范路径。
        var resolved: String
        if let real = realpath(path, nil) {
            resolved = String(cString: real)
            free(real)
        } else {
            resolved = (path as NSString).resolvingSymlinksInPath
        }
        while resolved.count > 1 && resolved.hasSuffix("/") {
            resolved.removeLast()
        }
        return resolved
    }

    private struct ReceiptFile: Decodable {
        let version: Int
        let kind: String
        let installPath: String?
        let installId: String?
        let firstInstallToken: String?
    }

    private struct LedgerFile: Decodable {
        let version: Int
        let installId: String?
        let firstInstallToken: String?
        let firstInstallPath: String?
    }
}

/// 找不到安装目录时（例如脚本来自 PATH）没有可用凭据，按未知处理。
struct MissingAutoStartEvidenceSource: AutoStartEvidenceSource {
    func installProof() -> AutoStartInstallProof { .unknown(gaps: [.installReceiptMissing]) }
}

/// UserDefaults 持久化。只存「启动判定已处理」历史标记，不存凭据，不写 config.json。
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

    /// 每次启动判定处理完都写入；之后只作为历史证据，不再承担「是否默认开启」的判断。
    func markEvaluated() {
        if !isInitialized {
            isInitialized = true
        }
    }
}

struct AutoStartLaunchOutcome: Equatable {
    let classification: AutoStartInstallClass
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
    private let evidenceSource: AutoStartEvidenceSource

    init(
        service: AutoStartService,
        store: AutoStartStore,
        evidenceSource: AutoStartEvidenceSource
    ) {
        self.service = service
        self.store = store
        self.evidenceSource = evidenceSource
    }

    /// App 启动时调用一次，不抛错、不阻塞菜单与取数。
    /// 只有可靠全新安装才尝试注册；升级、未知和非未注册状态都只读取并保持现状。
    func runLaunchCheck() -> AutoStartLaunchOutcome {
        let statusBefore = service.currentStatus()
        let evidence = AutoStartEvidence(
            hasHistory: store.isInitialized,
            installProof: evidenceSource.installProof(),
            systemStatus: statusBefore)
        let classification = AutoStartInstallClassifier.classify(evidence)
        let action = AutoStartLaunchDecision.decide(
            classification: classification,
            status: statusBefore)
        store.markEvaluated()

        switch action {
        case .preserve:
            return AutoStartLaunchOutcome(
                classification: classification,
                attemptedRegistration: false,
                presentation: .statusOnly(statusBefore))
        case .registerFreshInstall:
            do {
                try service.register()
            } catch {
                // 调用结果不作数，下面重新读取的系统状态才是真实状态。
            }
            let statusAfter = service.currentStatus()
            if statusAfter == .enabled {
                return AutoStartLaunchOutcome(
                    classification: classification,
                    attemptedRegistration: true,
                    presentation: .statusOnly(statusAfter))
            }
            return AutoStartLaunchOutcome(
                classification: classification,
                attemptedRegistration: true,
                presentation: .make(
                    status: statusAfter,
                    notice: Self.enableFailureNotice(for: statusAfter)))
        }
    }

    /// 每次打开设置或刷新时调用：只读系统真实状态，不改标记，也不注册或注销。
    func currentPresentation() -> AutoStartPresentation {
        .statusOnly(service.currentStatus())
    }

    /// 设置开关切换后立即调用。之后无论结果都回读系统真实状态，失败不假装成功。
    /// 用户主动开启是唯一会重新注册登录项的入口。
    func setEnabled(_ enabled: Bool) -> AutoStartActionResult {
        store.markEvaluated()
        let statusBefore = service.currentStatus()
        if statusBefore == .unsupportedSystem {
            return AutoStartActionResult(
                requestedEnabled: enabled,
                presentation: .make(status: statusBefore, notice: .unsupportedSystem))
        }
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
            notice = Self.enableFailureNotice(for: statusAfter)
        } else if statusAfter == .unsupportedSystem {
            notice = .unsupportedSystem
        } else {
            notice = .disableFailed
        }
        return AutoStartActionResult(
            requestedEnabled: enabled,
            presentation: .make(status: statusAfter, notice: notice))
    }

    private static func enableFailureNotice(for status: AutoStartSystemStatus) -> AutoStartNotice {
        switch status {
        case .requiresApproval:
            return .needsApproval
        case .notFound:
            return .notFound
        case .unsupportedSystem:
            return .unsupportedSystem
        case .enabled, .notRegistered:
            return .enableFailed
        }
    }
}

/// macOS 12 等不支持 SMAppService 的系统：不自动注册，只返回可行动的提示数据。
struct UnsupportedAutoStartService: AutoStartService {
    func currentStatus() -> AutoStartSystemStatus {
        .unsupportedSystem
    }

    func register() throws {
        throw AutoStartUnsupportedError.unsupportedSystem
    }

    func unregister() throws {
        throw AutoStartUnsupportedError.unsupportedSystem
    }
}

enum AutoStartUnsupportedError: Error {
    case unsupportedSystem
}
