// 系统通知与权限引导。越线与去重决策委托 Python（优先走常驻 worker，失败回退一次性脚本）。

import Cocoa
import UserNotifications

struct QuotaAlert: Codable, Equatable {
    let id: String
    let key: String
    let source: String
    let metric: String
    let level: String
    let value: Double
    let threshold: Double
    let cycle: String
    let title: String
    let body: String
    let companionKeys: [String]?
}

struct NotifyWindow: Codable, Equatable {
    let key: String
    let source: String
    let metric: String
    let pct: Double
    let exceeded: Bool
    let cycle: String
}

enum QuotaNotifier {
    private static let queue = DispatchQueue(label: "dev.sanjings.quotabar.notifier")
    private static let presenter = Presenter()
    private static var allowPrompt = false

    static func install() {
        let assign = { UNUserNotificationCenter.current().delegate = presenter }
        if Thread.isMainThread { assign() } else { DispatchQueue.main.sync(execute: assign) }
    }

    static func allowPromptAgain() {
        queue.async { allowPrompt = true }
    }

    static func deliver(
        alerts: [QuotaAlert],
        enabled: Bool,
        scriptPath: String,
        windows: [NotifyWindow] = [],
        resetRecovery: Bool = true,
        planner: ((Data) -> Data?)? = nil
    ) {
        queue.async {
            deliverOnQueue(
                alerts: alerts, enabled: enabled, scriptPath: scriptPath,
                windows: windows, resetRecovery: resetRecovery, planner: planner)
        }
    }

    private static func deliverOnQueue(
        alerts: [QuotaAlert],
        enabled: Bool,
        scriptPath: String,
        windows: [NotifyWindow],
        resetRecovery: Bool,
        planner: ((Data) -> Data?)?
    ) {
        guard let url = ledgerURL(scriptPath: scriptPath) else { return }
        let initial = load(url)
        var disk = initial
        if allowPrompt {
            allowPrompt = false
            disk.permission.deferred = false
        }
        let effectiveWindows = (enabled && resetRecovery) ? windows : []
        if (alerts.isEmpty || !enabled) && disk.sent.isEmpty && disk.exhausted.isEmpty && effectiveWindows.isEmpty {
            if disk != initial { save(disk, to: url) }
            return
        }
        guard let plan = runPlan(
            scriptPath: scriptPath, alerts: alerts, sent: disk.sent, exhausted: disk.exhausted,
            windows: effectiveWindows, resetRecovery: resetRecovery, enabled: enabled, planner: planner)
        else {
            if disk != initial { save(disk, to: url) }
            return
        }

        var delivered = Set<String>()
        if !plan.deliver.isEmpty, authorize(&disk) {
            for alert in plan.deliver where post(alert) {
                delivered.insert(alert.key)
            }
        }
        disk = reconcile(disk: disk, plan: plan, delivered: delivered)
        if disk != initial { save(disk, to: url) }
    }

    static func reconcile(disk: LedgerDisk, plan: Plan, delivered: Set<String>) -> LedgerDisk {
        var next = disk
        var sent = plan.ledger.sent
        var exhausted = plan.ledger.exhausted
        for alert in plan.deliver where !delivered.contains(alert.key) {
            if let old = disk.sent[alert.key] { sent[alert.key] = old } else { sent.removeValue(forKey: alert.key) }
            for companion in alert.companionKeys ?? [] {
                if let old = disk.sent[companion] { sent[companion] = old } else { sent.removeValue(forKey: companion) }
            }
            if alert.key.hasSuffix(".recovered") {
                let base = String(alert.key.dropLast(".recovered".count))
                if let old = disk.exhausted[base] { exhausted[base] = old } else { exhausted.removeValue(forKey: base) }
            }
        }
        next.sent = sent
        next.exhausted = exhausted
        return next
    }

    private static func authorize(_ disk: inout LedgerDisk) -> Bool {
        install()
        guard let status = currentStatus() else { return false }
        switch status {
        case .authorized, .provisional:
            return true
        case .denied:
            explainDenied(&disk)
            return false
        case .notDetermined:
            if disk.permission.deferred { return false }
            let proceed = confirm(
                "允许额度预警通知",
                "ChatGPT、Claude、Cursor、Antigravity 的用量达到设置里的预警或危险阈值，或者 DeepSeek 余额低于阈值时，会发一条系统通知。用的就是设置面板里的那些数字。同一阈值在同一次重置周期里只提醒一次。\n\n点「继续」后，系统会询问是否允许「Wane」发送通知。",
                confirmTitle: "继续", cancelTitle: "以后再说")
            if !proceed {
                disk.permission.deferred = true
                return false
            }
            if requestAccess() { return true }
            if currentStatus() == .denied { explainDenied(&disk) }
            return false
        default:
            return false
        }
    }

    private static func explainDenied(_ disk: inout LedgerDisk) {
        if disk.permission.deniedExplained { return }
        let open = confirm(
            "需要打开通知权限",
            "额度预警发不出去，是因为系统通知权限没开。请到「系统设置 → 通知 → Wane」允许通知。菜单栏上的额度不受影响。",
            confirmTitle: "打开系统设置", cancelTitle: "以后再说")
        disk.permission.deniedExplained = true
        if open {
            let target = ProcessInfo.processInfo.operatingSystemVersion.majorVersion >= 13
                ? "x-apple.systempreferences:com.apple.Notifications-Settings.extension"
                : "x-apple.systempreferences:com.apple.preference.notifications"
            if let url = URL(string: target) {
                DispatchQueue.main.async { NSWorkspace.shared.open(url) }
            }
        }
    }

    private static func confirm(_ title: String, _ body: String, confirmTitle: String, cancelTitle: String) -> Bool {
        var allowed = false
        let show = {
            let alert = NSAlert()
            alert.alertStyle = .informational
            alert.messageText = title
            alert.informativeText = body
            alert.addButton(withTitle: confirmTitle)
            alert.addButton(withTitle: cancelTitle)
            NSApp.activate(ignoringOtherApps: true)
            allowed = alert.runModal() == .alertFirstButtonReturn
        }
        if Thread.isMainThread { show() } else { DispatchQueue.main.sync(execute: show) }
        return allowed
    }

    private static func currentStatus() -> UNAuthorizationStatus? {
        let sem = DispatchSemaphore(value: 0)
        var status: UNAuthorizationStatus?
        UNUserNotificationCenter.current().getNotificationSettings { s in status = s.authorizationStatus; sem.signal() }
        return sem.wait(timeout: .now() + 8) == .timedOut ? nil : status
    }

    private static func requestAccess() -> Bool {
        let sem = DispatchSemaphore(value: 0)
        var granted = false
        UNUserNotificationCenter.current().requestAuthorization(options: [.alert, .sound]) { ok, _ in granted = ok; sem.signal() }
        sem.wait()
        return granted
    }

    private static func post(_ alert: QuotaAlert) -> Bool {
        let content = UNMutableNotificationContent()
        content.title = alert.title
        content.body = alert.body
        content.sound = .default
        content.threadIdentifier = alert.key
        let req = UNNotificationRequest(identifier: alert.id.isEmpty ? alert.key : alert.id, content: content, trigger: nil)
        let sem = DispatchSemaphore(value: 0)
        var posted = false
        UNUserNotificationCenter.current().add(req) { err in posted = (err == nil); sem.signal() }
        return sem.wait(timeout: .now() + 8) == .timedOut ? false : posted
    }

    private static func runPlan(
        scriptPath: String,
        alerts: [QuotaAlert],
        sent: [String: SentRecord],
        exhausted: [String: ExhaustedRecord],
        windows: [NotifyWindow],
        resetRecovery: Bool,
        enabled: Bool,
        planner: ((Data) -> Data?)?
    ) -> Plan? {
        let req = PlanRequest(
            cmd: "plan-notifications",
            alerts: alerts,
            ledger: .init(sent: sent, exhausted: exhausted),
            enabled: enabled,
            now: Date().timeIntervalSince1970,
            windows: windows,
            resetRecovery: resetRecovery)
        guard let data = try? JSONEncoder().encode(req) else { return nil }
        let reply: Data?
        if let planned = planner?(data) {
            reply = planned
        } else if let out = ProcessRunner.run(executable: scriptPath, arguments: ["--plan-notifications"], stdin: data, timeout: 8),
                  out.status == 0 {
            reply = out.data
        } else {
            reply = nil
        }
        guard let reply, let plan = try? JSONDecoder().decode(Plan.self, from: reply), plan.ok else { return nil }
        return plan
    }

    private static func ledgerURL(scriptPath: String) -> URL? {
        ConfigStore.configPath(besideScript: scriptPath).map {
            URL(fileURLWithPath: $0).deletingLastPathComponent()
                .appendingPathComponent("cache", isDirectory: true)
                .appendingPathComponent("notify-ledger.json")
        }
    }

    private static func load(_ url: URL) -> LedgerDisk {
        guard let data = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return LedgerDisk() }
        var disk = LedgerDisk()
        if let sent = obj["sent"] as? [String: Any] {
            for (k, v) in sent {
                if let rec = v as? [String: Any], let fp = rec["fingerprint"] as? String {
                    disk.sent[k] = SentRecord(fingerprint: fp, at: (rec["at"] as? NSNumber)?.doubleValue ?? 0)
                }
            }
        }
        if let exhausted = obj["exhausted"] as? [String: Any] {
            for (k, v) in exhausted {
                guard let rec = v as? [String: Any] else { continue }
                let cycle: String
                if let text = rec["cycle"] as? String {
                    cycle = text
                } else if let number = rec["cycle"] as? NSNumber {
                    cycle = number.stringValue
                } else {
                    cycle = ""
                }
                let at = (rec["at"] as? NSNumber)?.doubleValue ?? 0
                disk.exhausted[k] = ExhaustedRecord(cycle: cycle, at: at)
            }
        }
        if let perm = obj["permission"] as? [String: Any] {
            disk.permission.deferred = (perm["deferred"] as? NSNumber)?.boolValue ?? false
            disk.permission.deniedExplained = (perm["deniedExplained"] as? NSNumber)?.boolValue ?? false
        }
        return disk
    }

    private static func save(_ disk: LedgerDisk, to url: URL) {
        let sent = disk.sent.mapValues { ["fingerprint": $0.fingerprint, "at": $0.at] as [String: Any] }
        let exhausted = disk.exhausted.mapValues { ["cycle": $0.cycle, "at": $0.at] as [String: Any] }
        let obj: [String: Any] = [
            "permission": ["deferred": disk.permission.deferred, "deniedExplained": disk.permission.deniedExplained],
            "sent": sent,
            "exhausted": exhausted,
        ]
        do {
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
            let data = try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
            var text = String(data: data, encoding: .utf8) ?? ""
            if !text.hasSuffix("\n") { text += "\n" }
            try Data(text.utf8).write(to: url, options: .atomic)
        } catch {}
    }
}

struct SentRecord: Codable, Equatable { var fingerprint: String; var at: Double }
struct ExhaustedRecord: Codable, Equatable { var cycle: String; var at: Double }
struct PermissionState: Equatable { var deferred = false; var deniedExplained = false }
struct LedgerDisk: Equatable {
    var sent: [String: SentRecord] = [:]
    var exhausted: [String: ExhaustedRecord] = [:]
    var permission = PermissionState()
}
struct PlanRequest: Encodable {
    struct Box: Encodable { let sent: [String: SentRecord]; let exhausted: [String: ExhaustedRecord] }
    let cmd: String; let alerts: [QuotaAlert]; let ledger: Box; let enabled: Bool; let now: Double
    let windows: [NotifyWindow]; let resetRecovery: Bool
}
struct Plan: Decodable {
    struct Box: Decodable {
        let sent: [String: SentRecord]
        let exhausted: [String: ExhaustedRecord]
        init(from decoder: Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            sent = (try? c.decode([String: SentRecord].self, forKey: .sent)) ?? [:]
            exhausted = (try? c.decode([String: ExhaustedRecord].self, forKey: .exhausted)) ?? [:]
        }
        enum CodingKeys: String, CodingKey { case sent, exhausted }
    }
    let ok: Bool; let deliver: [QuotaAlert]; let ledger: Box
}

private final class Presenter: NSObject, UNUserNotificationCenterDelegate {
    func userNotificationCenter(
        _ center: UNUserNotificationCenter,
        willPresent notification: UNNotification,
        withCompletionHandler completionHandler: @escaping (UNNotificationPresentationOptions) -> Void
    ) {
        if #available(macOS 11.0, *) { completionHandler([.banner, .list, .sound]) }
        else { completionHandler([.alert, .sound]) }
    }
}
