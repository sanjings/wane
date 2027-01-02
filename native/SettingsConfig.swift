// 读写与 quota.1m.sh 同目录的 config.json，保留面板未展示的字段。

import Foundation

enum ConfigStoreError: LocalizedError {
    case notObject
    case unreadable(String)

    var errorDescription: String? {
        switch self {
        case .notObject: return "config.json 的顶层不是对象。"
        case .unreadable(let detail): return detail
        }
    }
}

enum ConfigStore {
    static let defaultCacheFetchSeconds = 300
    static let minimumCacheFetchSeconds = 60
    static let depleteLeadMinutesOptions = [15, 30, 60]
    static let defaultDepleteLeadMinutes = 30

    static func normalizeDepleteLeadMinutes(_ value: Any?) -> Int {
        guard let number = value as? NSNumber, !isBool(number), number.doubleValue.isFinite else {
            return defaultDepleteLeadMinutes
        }
        let doubleValue = number.doubleValue
        guard doubleValue == doubleValue.rounded(), abs(doubleValue) <= Double(Int.max) else {
            return defaultDepleteLeadMinutes
        }
        let intValue = Int(doubleValue)
        return depleteLeadMinutesOptions.contains(intValue) ? intValue : defaultDepleteLeadMinutes
    }

    static func configPath(besideScript scriptPath: String) -> String? {
        guard scriptPath.contains("/") else { return nil }
        let dir = ((scriptPath as NSString).resolvingSymlinksInPath as NSString).deletingLastPathComponent
        return dir.isEmpty ? nil : (dir as NSString).appendingPathComponent("config.json")
    }

    static func load(from path: String) throws -> NSMutableDictionary {
        guard FileManager.default.fileExists(atPath: path) else { return NSMutableDictionary() }
        let data: Data
        do { data = try Data(contentsOf: URL(fileURLWithPath: path)) }
        catch { throw ConfigStoreError.unreadable(error.localizedDescription) }
        if data.isEmpty { return NSMutableDictionary() }
        let obj: Any
        do { obj = try JSONSerialization.jsonObject(with: data, options: [.mutableContainers]) }
        catch { throw ConfigStoreError.unreadable("config.json 无法解析：\(error.localizedDescription)") }
        guard let root = obj as? NSMutableDictionary else { throw ConfigStoreError.notObject }
        return root
    }

    static func save(_ root: NSMutableDictionary, to path: String) throws {
        let data = try JSONSerialization.data(
            withJSONObject: root,
            options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
        var text = String(data: data, encoding: .utf8) ?? ""
        if !text.hasSuffix("\n") { text += "\n" }
        try Data(text.utf8).write(to: URL(fileURLWithPath: path), options: .atomic)
    }

    static func child(_ key: String, in parent: NSMutableDictionary) -> NSMutableDictionary {
        if let existing = parent[key] as? NSMutableDictionary { return existing }
        let copy = (parent[key] as? NSDictionary).map { NSMutableDictionary(dictionary: $0) } ?? NSMutableDictionary()
        parent[key] = copy
        return copy
    }

    private static func explicitNumber(_ v: Any?) -> NSNumber? {
        guard let n = v as? NSNumber, !isBool(n), n.doubleValue.isFinite else { return nil }
        return n
    }

    static func parseNumber(_ text: String) -> NSNumber? {
        let s = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !s.isEmpty else { return nil }
        if let i = Int(s) { return NSNumber(value: i) }
        guard let d = Double(s), d.isFinite else { return nil }
        return NSNumber(value: d)
    }

    static func formatNumber(_ number: NSNumber) -> String {
        guard !isBool(number), number.doubleValue.isFinite else { return "" }
        let v = number.doubleValue
        if v.rounded() == v, abs(v) <= Double(Int.max) { return String(Int(v)) }
        return String(v)
    }

    static func clampCacheFetch(_ number: NSNumber) -> (value: NSNumber, clamped: Bool) {
        guard !isBool(number), number.doubleValue.isFinite else {
            return (NSNumber(value: defaultCacheFetchSeconds), false)
        }
        if number.doubleValue < Double(minimumCacheFetchSeconds) {
            return (NSNumber(value: minimumCacheFetchSeconds), true)
        }
        return (number, false)
    }

    private static func isBool(_ n: NSNumber) -> Bool { CFGetTypeID(n) == CFBooleanGetTypeID() }
    private static func readBool(_ v: Any?, default def: Bool) -> Bool { (v as? NSNumber)?.boolValue ?? def }
    private static func readNumber(_ v: Any?, default def: Int) -> NSNumber {
        guard let n = v as? NSNumber, !isBool(n) else { return NSNumber(value: def) }
        return n
    }

    struct SourcePlaces: Equatable {
        var menu: Bool
        var detail: Bool
    }

    enum ClaudeMode: String, Equatable {
        case statusline

        static func parse(_ raw: Any?) -> ClaudeMode {
            return .statusline
        }
    }

    struct RefreshPreset: RawRepresentable, Equatable, Hashable, ExpressibleByStringLiteral, CaseIterable {
        var rawValue: String
        static let auto = RefreshPreset(rawValue: "auto")
        static let eco = RefreshPreset(rawValue: "eco")
        static let manual = RefreshPreset(rawValue: "manual")
        static var allCases: [RefreshPreset] { [.auto, .eco, .manual] }

        init(rawValue: String) {
            let v = rawValue.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
            if v == "eco" || v == "manual" { self.rawValue = v }
            else { self.rawValue = "auto" }
        }

        init(stringLiteral value: String) { self.init(rawValue: value) }

        static func parse(_ raw: Any?) -> RefreshPreset {
            if let s = raw as? String { return RefreshPreset(rawValue: s) }
            return .auto
        }
    }

    struct Form {
        var places: [SettingsFormLayout.SourceID: SourcePlaces]
        var keychainService: String
        var claudeKeychainService: String
        var claudeMode: ClaudeMode = .statusline
        var commandcodeKeychainService: String
        var lowBalanceThreshold: NSNumber
        var showBars: Bool
        var barWidth: NSNumber
        var cacheFetch: NSNumber
        var cacheFetchClamped: Bool = false
        var warn: NSNumber
        var danger: NSNumber
        var autoUpdate: Bool
        var notificationsEnabled: Bool
        var sourceOrder: [SettingsFormLayout.SourceID]
        var refreshPreset: RefreshPreset = .auto
        var notificationsDeplete: Bool = true
        var notificationsDepleteLeadMinutes: Int = 30
        var notificationsResetRecovery: Bool = true
        var notificationsAuthExpired: Bool = true

        func places(for source: SettingsFormLayout.SourceID) -> SourcePlaces {
            places[source] ?? SourcePlaces(menu: Self.defaultOn(source), detail: Self.defaultOn(source))
        }

        private static func defaultOn(_ s: SettingsFormLayout.SourceID) -> Bool {
            s != .agy && s != .commandcode
        }

        // 兼容属性访问器（供自测与调用方直接读写）
        var cursorMenu: Bool { get { places(for: .cursor).menu } set { setPlace(.cursor, menu: newValue) } }
        var cursorDetail: Bool { get { places(for: .cursor).detail } set { setPlace(.cursor, detail: newValue) } }
        var codexMenu: Bool { get { places(for: .codex).menu } set { setPlace(.codex, menu: newValue) } }
        var codexDetail: Bool { get { places(for: .codex).detail } set { setPlace(.codex, detail: newValue) } }
        var deepseekMenu: Bool { get { places(for: .deepseek).menu } set { setPlace(.deepseek, menu: newValue) } }
        var deepseekDetail: Bool { get { places(for: .deepseek).detail } set { setPlace(.deepseek, detail: newValue) } }
        var claudeMenu: Bool { get { places(for: .claude).menu } set { setPlace(.claude, menu: newValue) } }
        var claudeDetail: Bool { get { places(for: .claude).detail } set { setPlace(.claude, detail: newValue) } }
        var agyMenu: Bool { get { places(for: .agy).menu } set { setPlace(.agy, menu: newValue) } }
        var agyDetail: Bool { get { places(for: .agy).detail } set { setPlace(.agy, detail: newValue) } }
        var commandcodeMenu: Bool { get { places(for: .commandcode).menu } set { setPlace(.commandcode, menu: newValue) } }
        var commandcodeDetail: Bool { get { places(for: .commandcode).detail } set { setPlace(.commandcode, detail: newValue) } }

        private mutating func setPlace(_ s: SettingsFormLayout.SourceID, menu: Bool? = nil, detail: Bool? = nil) {
            var p = places(for: s)
            if let menu { p.menu = menu }
            if let detail { p.detail = detail }
            places[s] = p
        }

        static func read(from root: NSDictionary) -> Form {
            var map: [SettingsFormLayout.SourceID: SourcePlaces] = [:]
            for s in SettingsFormLayout.SourceID.allCases {
                let sec = root[s.rawValue] as? NSDictionary
                let fb = ConfigStore.readBool(sec?["enabled"], default: defaultOn(s))
                let menu = sec?["menu"] == nil ? fb : ConfigStore.readBool(sec?["menu"], default: fb)
                let detail = sec?["detail"] == nil ? fb : ConfigStore.readBool(sec?["detail"], default: fb)
                map[s] = SourcePlaces(menu: menu, detail: detail)
            }
            let ds = root["deepseek"] as? NSDictionary
            let cl = root["claude"] as? NSDictionary
            let cc = root["commandcode"] as? NSDictionary
            let display = root["display"] as? NSDictionary
            let cache = display?["cacheSeconds"] as? NSDictionary
            let thresholds = root["thresholds"] as? NSDictionary
            let notifications = root["notifications"] as? NSDictionary
            let clamped = ConfigStore.clampCacheFetch(ConfigStore.readNumber(cache?["fetch"], default: defaultCacheFetchSeconds))
            return Form(
                places: map,
                keychainService: (ds?["keychainService"] as? String) ?? "deepseek-api-key",
                claudeKeychainService: (cl?["keychainService"] as? String) ?? "claude-session-key",
                claudeMode: ClaudeMode.parse(cl?["mode"]),
                commandcodeKeychainService: (cc?["keychainService"] as? String) ?? "commandcode-api-key",
                lowBalanceThreshold: ConfigStore.readNumber(ds?["lowBalanceThreshold"], default: 20),
                showBars: ConfigStore.readBool(display?["showBars"], default: true),
                barWidth: ConfigStore.readNumber(display?["barWidth"], default: 8),
                cacheFetch: clamped.value,
                cacheFetchClamped: clamped.clamped,
                warn: ConfigStore.readNumber(thresholds?["warn"], default: 50),
                danger: ConfigStore.readNumber(thresholds?["danger"], default: 80),
                autoUpdate: ConfigStore.readBool((root["update"] as? NSDictionary)?["auto"], default: false),
                notificationsEnabled: ConfigStore.readBool(notifications?["enabled"], default: true),
                sourceOrder: SettingsFormLayout.normalizeSourceOrder((display?["sourceOrder"] as? [Any])?.compactMap { $0 as? String }),
                refreshPreset: ConfigStore.RefreshPreset.parse((root["refreshPreset"] as? String) ?? (display?["refreshPreset"] as? String)),
                notificationsDeplete: ConfigStore.readBool(notifications?["deplete"], default: true),
                notificationsDepleteLeadMinutes: ConfigStore.normalizeDepleteLeadMinutes(notifications?["depleteLeadMinutes"]),
                notificationsResetRecovery: ConfigStore.readBool(notifications?["resetRecovery"], default: true),
                notificationsAuthExpired: ConfigStore.readBool(notifications?["authExpired"], default: true),
        )
        }
	
        func write(into root: NSMutableDictionary) {
            for s in SettingsFormLayout.SourceID.allCases {
                let sec = ConfigStore.child(s.rawValue, in: root)
                let p = places(for: s)
                sec["menu"] = p.menu
                sec["detail"] = p.detail
                sec["enabled"] = p.menu || p.detail
            }
            let ds = ConfigStore.child("deepseek", in: root)
            ds["keychainService"] = keychainService
            ds["lowBalanceThreshold"] = lowBalanceThreshold
            let cl = ConfigStore.child("claude", in: root)
            cl["keychainService"] = claudeKeychainService
            if claudeMode == .statusline || cl["mode"] != nil {
                cl["mode"] = claudeMode.rawValue
            }
            ConfigStore.child("commandcode", in: root)["keychainService"] = commandcodeKeychainService
            let display = ConfigStore.child("display", in: root)
            display["showBars"] = showBars
            display["barWidth"] = barWidth
            display["sourceOrder"] = SettingsFormLayout.normalizeSourceOrder(sourceOrder.map(\.rawValue)).map(\.rawValue)
            let rootPreset = ConfigStore.RefreshPreset.parse(
                (root["refreshPreset"] as? String) ?? ((root["display"] as? NSDictionary)?["refreshPreset"] as? String))
            let presetChanged = rootPreset != refreshPreset
            let displayExisted = display["cacheSeconds"] != nil
            let existingCache = display["cacheSeconds"] as? NSDictionary
            let hadFetch = existingCache?["fetch"] != nil
            let clamped = ConfigStore.clampCacheFetch(cacheFetch).value
            let originalFetch = ConfigStore.explicitNumber(existingCache?["fetch"]).map {
                ConfigStore.clampCacheFetch($0).value.doubleValue
            }
            let fetchEdited = originalFetch.map { $0 != clamped.doubleValue }
                ?? (clamped.doubleValue != Double(ConfigStore.defaultCacheFetchSeconds))
            // 用户主动切换三档时清掉旧的单源/全局自定义秒数，让新档位生效；
            // 未切换三档的普通保存继续保留存量自定义值。
            if presetChanged {
                let cache = ConfigStore.child("cacheSeconds", in: display)
                let keys = ["fetch", "groups", "sources", "perSource", "fetchBySource", "effective",
                            "_fetchExplicit", "_legacyFetch"]
                    + SettingsFormLayout.SourceID.allCases.map(\.rawValue)
                for key in keys {
                    cache.removeObject(forKey: key)
                }
                if fetchEdited { cache["fetch"] = clamped }
            } else if hadFetch || clamped.doubleValue != Double(ConfigStore.defaultCacheFetchSeconds) {
                let cache = ConfigStore.child("cacheSeconds", in: display)
                cache["fetch"] = clamped
            } else if displayExisted, existingCache != nil {
                // 保留用户原有 cacheSeconds 里的其它字段，不额外写入 fetch。
            }
            let thresholds = ConfigStore.child("thresholds", in: root)
            thresholds["warn"] = warn
            thresholds["danger"] = danger
            ConfigStore.child("update", in: root)["auto"] = autoUpdate
            let notifications = ConfigStore.child("notifications", in: root)
            notifications["enabled"] = notificationsEnabled
            notifications["deplete"] = notificationsDeplete
            notifications["depleteLeadMinutes"] = notificationsDepleteLeadMinutes
            notifications["resetRecovery"] = notificationsResetRecovery
            notifications["authExpired"] = notificationsAuthExpired
            root["refreshPreset"] = refreshPreset.rawValue
        }
    }
}
