// 不编进 App。本机：
// swiftc -parse-as-library -o /tmp/quota-notifier-test \
//   native/QuotaNotifier.swift native/SettingsConfig.swift \
//   native/SettingsFormLayout.swift native/UpdateCheck.swift \
//   native/QuotaNotifierSelfTest.swift \
//   -framework Cocoa -framework UserNotifications \
//   && /tmp/quota-notifier-test

import Foundation

private struct NotifierTestFailure: Error, CustomStringConvertible {
    let description: String
}

private final class Callbox {
    private let lock = NSLock()
    private var value: [String: Any]?
    func set(_ object: [String: Any]?) {
        lock.lock()
        value = object
        lock.unlock()
    }
    func get() -> [String: Any]? {
        lock.lock()
        defer { lock.unlock() }
        return value
    }
}

private func waitForLedger(_ url: URL, timeout: TimeInterval = 3, matches: ([String: Any]) -> Bool) -> [String: Any]? {
    let deadline = Date().addingTimeInterval(timeout)
    while Date() < deadline {
        if let data = try? Data(contentsOf: url),
           let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           matches(obj) {
            return obj
        }
        Thread.sleep(forTimeInterval: 0.02)
    }
    return nil
}

private func writeLedger(_ obj: [String: Any], to url: URL) throws {
    try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
    let data = try JSONSerialization.data(withJSONObject: obj, options: [.prettyPrinted, .sortedKeys])
    try data.write(to: url, options: .atomic)
}

@main
struct QuotaNotifierSelfTestMain {
    static func main() {
        do {
            try run()
            print("quota notifier self-test ok")
        } catch {
            fputs("\(error)\n", stderr)
            exit(1)
        }
    }

    private static func expect(_ condition: Bool, _ message: String) throws {
        if !condition { throw NotifierTestFailure(description: message) }
    }

    private static func run() throws {
        let base = ProcessInfo.processInfo.environment["TMPDIR"] ?? NSTemporaryDirectory()
        let root = URL(fileURLWithPath: base, isDirectory: true)
            .appendingPathComponent("wane-notifier-test-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }

        func makeScript(_ dir: URL) throws -> String {
            try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
            let script = dir.appendingPathComponent("quota.1m.sh")
            try Data("#!/bin/sh\n".utf8).write(to: script)
            return script.path
        }
        func ledgerURL(scriptPath: String) -> URL {
            URL(fileURLWithPath: ConfigStore.configPath(besideScript: scriptPath)!)
                .deletingLastPathComponent()
                .appendingPathComponent("cache", isDirectory: true)
                .appendingPathComponent("notify-ledger.json")
        }

        // 1. Empty disk + empty alerts + no windows: early return never calls planner.
        let earlyDir = root.appendingPathComponent("early", isDirectory: true)
        let earlyScript = try makeScript(earlyDir)
        let earlyURL = ledgerURL(scriptPath: earlyScript)
        let earlyCalls = Callbox()
        QuotaNotifier.deliver(
            alerts: [], enabled: true, scriptPath: earlyScript, windows: [], resetRecovery: true,
            planner: { data in
                earlyCalls.set((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])
                return Data(#"{"ok":true,"deliver":[],"ledger":{"sent":{},"exhausted":{}}}"#.utf8)
            })
        Thread.sleep(forTimeInterval: 0.25)
        try expect(earlyCalls.get() == nil, "empty alerts/ledger/windows should early-return")
        try expect(!FileManager.default.fileExists(atPath: earlyURL.path), "early return should not create ledger")

        // 2. Windows drive planning; exhausted ledger and permission persist.
        let planDir = root.appendingPathComponent("plan", isDirectory: true)
        let planScript = try makeScript(planDir)
        let planURL = ledgerURL(scriptPath: planScript)
        let planRequest = Callbox()
        let window = NotifyWindow(
            key: "codex.primary", source: "ChatGPT", metric: "5小时额度",
            pct: 100.0, exceeded: false, cycle: "1000")
        QuotaNotifier.deliver(
            alerts: [], enabled: true, scriptPath: planScript, windows: [window], resetRecovery: true,
            planner: { data in
                planRequest.set((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])
                return Data(#"{"ok":true,"deliver":[],"ledger":{"sent":{},"exhausted":{"codex.primary":{"cycle":"1000","at":123.0}}}}"#.utf8)
            })
        guard let planSaved = waitForLedger(planURL, matches: { ($0["exhausted"] as? [String: Any])?["codex.primary"] != nil }) else {
            throw NotifierTestFailure(description: "exhausted ledger was not written")
        }
        let planBody = planRequest.get()
        let requestWindows = planBody?["windows"] as? [[String: Any]]
        try expect(requestWindows?.first?["key"] as? String == "codex.primary", "window was not sent to planner")
        try expect(planBody?["resetRecovery"] as? Bool == true, "resetRecovery request flag missing")
        let requestLedger = planBody?["ledger"] as? [String: Any]
        try expect(requestLedger?["exhausted"] is [String: Any] && requestLedger?["sent"] is [String: Any],
                   "planner request ledger should carry sent and exhausted")
        let savedRecord = (planSaved["exhausted"] as? [String: Any])?["codex.primary"] as? [String: Any]
        try expect(savedRecord?["cycle"] as? String == "1000", "exhausted cycle lost")
        try expect((savedRecord?["at"] as? NSNumber)?.doubleValue == 123.0, "exhausted at lost")
        let savedPermission = planSaved["permission"] as? [String: Any]
        try expect((savedPermission?["deferred"] as? NSNumber)?.boolValue == false
                   && (savedPermission?["deniedExplained"] as? NSNumber)?.boolValue == false,
                   "permission block missing after save")

        // 3. Disabled switch clears exhausted/sent but preserves permission; windows are dropped.
        try writeLedger([
            "permission": ["deferred": false, "deniedExplained": true],
            "sent": ["codex.primary": ["fingerprint": "codex.primary|warn|50|1000", "at": 50.0]],
            "exhausted": ["codex.primary": ["cycle": "1000", "at": 60.0]],
        ], to: planURL)
        let disabledRequest = Callbox()
        QuotaNotifier.deliver(
            alerts: [], enabled: false, scriptPath: planScript, windows: [window], resetRecovery: true,
            planner: { data in
                disabledRequest.set((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])
                return Data(#"{"ok":true,"deliver":[],"ledger":{"sent":{},"exhausted":{}}}"#.utf8)
            })
        guard let cleared = waitForLedger(planURL, matches: {
            (($0["exhausted"] as? [String: Any])?.isEmpty == true)
                && (($0["sent"] as? [String: Any])?.isEmpty == true)
        }) else {
            throw NotifierTestFailure(description: "disabled switch did not clear ledger")
        }
        let disabledBody = disabledRequest.get()
        try expect((disabledBody?["windows"] as? [Any])?.isEmpty == true, "disabled switch sent windows")
        try expect(disabledBody?["enabled"] as? Bool == false, "disabled flag not sent")
        let preserved = cleared["permission"] as? [String: Any]
        try expect((preserved?["deniedExplained"] as? NSNumber)?.boolValue == true,
                   "permission was not preserved when clearing ledger")

        // 4. resetRecovery=false drops windows in request and clears exhausted.
        try writeLedger([
            "permission": ["deferred": false, "deniedExplained": false],
            "sent": [:],
            "exhausted": ["codex.primary": ["cycle": "1000", "at": 60.0]],
        ], to: planURL)
        let resetOffRequest = Callbox()
        QuotaNotifier.deliver(
            alerts: [], enabled: true, scriptPath: planScript, windows: [window], resetRecovery: false,
            planner: { data in
                resetOffRequest.set((try? JSONSerialization.jsonObject(with: data)) as? [String: Any])
                return Data(#"{"ok":true,"deliver":[],"ledger":{"sent":{},"exhausted":{}}}"#.utf8)
            })
        guard waitForLedger(planURL, matches: {
            (($0["exhausted"] as? [String: Any])?.isEmpty == true)
        }) != nil else {
            throw NotifierTestFailure(description: "resetRecovery=false did not clear exhausted")
        }
        let resetOffBody = resetOffRequest.get()
        try expect(resetOffBody?["resetRecovery"] as? Bool == false, "resetRecovery=false not sent")
        try expect((resetOffBody?["windows"] as? [Any])?.isEmpty == true,
                   "resetRecovery=false still sent windows")

        // 5. reconcile() rolls back companion + recovered entries on failed delivery, keeps on success.
        let planJSON = """
        {
          "ok": true,
          "deliver": [
            {"id":"codex.primary.deplete|deplete|30|1000","key":"codex.primary.deplete",
             "source":"ChatGPT","metric":"5小时额度","level":"deplete","value":80.0,
             "threshold":30.0,"cycle":"1000","title":"t","body":"b",
             "companionKeys":["codex.primary"]},
            {"id":"codex.secondary.recovered|recovered|0|2000","key":"codex.secondary.recovered",
             "source":"ChatGPT","metric":"周额度","level":"recovered","value":10.0,
             "threshold":0.0,"cycle":"2000","title":"t2","body":"b2"}
          ],
          "ledger": {
            "sent": {
              "codex.primary.deplete": {"fingerprint":"codex.primary.deplete|deplete|30|1000","at":100.0},
              "codex.primary": {"fingerprint":"codex.primary|warn|50|1000","at":100.0},
              "codex.secondary.recovered": {"fingerprint":"codex.secondary.recovered|recovered|0|2000","at":100.0}
            },
            "exhausted": {}
          }
        }
        """
        let plan = try JSONDecoder().decode(Plan.self, from: Data(planJSON.utf8))
        var disk = LedgerDisk()
        disk.sent["codex.primary"] = SentRecord(fingerprint: "codex.primary|warn|50|900", at: 10.0)
        disk.exhausted["codex.secondary"] = ExhaustedRecord(cycle: "1000", at: 20.0)
        let rolled = QuotaNotifier.reconcile(disk: disk, plan: plan, delivered: [])
        try expect(rolled.sent["codex.primary.deplete"] == nil, "failed deplete stayed in sent")
        try expect(rolled.sent["codex.primary"] == disk.sent["codex.primary"],
                   "failed deplete companion did not roll back")
        try expect(rolled.sent["codex.secondary.recovered"] == nil,
                   "failed recovered stayed in sent")
        try expect(rolled.exhausted["codex.secondary"] == disk.exhausted["codex.secondary"],
                   "failed recovered exhausted marker not restored")
        let kept = QuotaNotifier.reconcile(
            disk: disk, plan: plan, delivered: ["codex.primary.deplete", "codex.secondary.recovered"])
        try expect(kept.sent["codex.primary.deplete"]?.fingerprint == "codex.primary.deplete|deplete|30|1000",
                   "delivered deplete missing")
        try expect(kept.sent["codex.primary"]?.fingerprint == "codex.primary|warn|50|1000",
                   "delivered deplete companion missing")
        try expect(kept.sent["codex.secondary.recovered"] != nil, "delivered recovered missing")
        try expect(kept.exhausted["codex.secondary"] == nil, "delivered recovered still exhausted")
    }
}
