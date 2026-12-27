// wane — macOS 菜单栏原生组件（通过常驻 ReportWorker 与 lib/report.py 通信，断线自动回退一次性脚本）。

import Cocoa
import Darwin
import Network

// MARK: - 脚本定位与常量

private func locateScriptPath() -> String {
    if let execURL = Bundle.main.executableURL {
        var dir = execURL
        for _ in 0..<8 {
            dir.deleteLastPathComponent()
            let candidate = dir.appendingPathComponent("quota.1m.sh").path
            if FileManager.default.fileExists(atPath: candidate) { return candidate }
        }
    }
    if let env = ProcessInfo.processInfo.environment["WANE_HOME"] {
        let candidate = (env as NSString).appendingPathComponent("quota.1m.sh")
        if FileManager.default.fileExists(atPath: candidate) { return candidate }
    }
    return "quota.1m.sh"
}

private let scriptPath = locateScriptPath()
private let refreshSeconds: TimeInterval = 60
private let releaseCheckInterval: TimeInterval = 6 * 60 * 60

// MARK: - 常驻 Python Worker 客户端（消灭每 60s 的进程启停与脚本重解析开销）

/// 可中断、带超时且抗 SIGPIPE 的常驻 NDJSON Worker 客户端。
/// 锁分离设计：requestLock 串行化请求帧；stateLock 仅做微秒级状态切换，
/// shutdown() 通过 self-pipe + terminate() 在 <1ms 内打断阻塞读，绝不等待慢请求。
private final class ReportWorker {
    private let script: String
    private let requestLock = NSLock()
    private let stateLock = NSLock()
    private var process: Process?
    private var inPipe: Pipe?
    private var outPipe: Pipe?
    private var buffer = Data()
    private var terminated = false
    private var cancelReadFD: Int32 = -1
    private var cancelWriteFD: Int32 = -1

    init(scriptPath: String) {
        self.script = scriptPath
        ProcessRunner.ensureSigpipeIgnored()
        var fds: [Int32] = [-1, -1]
        if Darwin.pipe(&fds) == 0 {
            cancelReadFD = fds[0]
            cancelWriteFD = fds[1]
            _ = fcntl(cancelReadFD, F_SETFL, O_NONBLOCK)
            _ = fcntl(cancelWriteFD, F_SETFL, O_NONBLOCK)
        }
    }

    deinit {
        shutdown()
        if cancelReadFD >= 0 { Darwin.close(cancelReadFD) }
        if cancelWriteFD >= 0 { Darwin.close(cancelWriteFD) }
    }

    private var lastTimedOut = false

    /// 发送一行 JSON 并等待单行响应；超时或 shutdown() 时立即返回 nil。
    func request(_ jsonLine: Data, timeout: TimeInterval = 45) -> Data? {
        requestLock.lock()
        defer { requestLock.unlock() }
        lastTimedOut = false
        return performLocked(jsonLine, timeout: timeout)
    }

    var didTimeOut: Bool {
        requestLock.lock()
        defer { requestLock.unlock() }
        return lastTimedOut
    }

    /// 非阻塞抢锁版本：若主刷新正在占用 worker，立即返回 nil 由调用方回退，避免队头阻塞。
    func tryRequest(_ jsonLine: Data, timeout: TimeInterval = 8) -> Data? {
        guard requestLock.try() else { return nil }
        defer { requestLock.unlock() }
        return performLocked(jsonLine, timeout: timeout)
    }

    /// 立即中断正在进行的读写并终止子进程，不等待 requestLock。
    func shutdown() {
        stateLock.lock()
        terminated = true
        let proc = process
        process = nil
        let wfd = cancelWriteFD
        stateLock.unlock()
        if wfd >= 0 {
            var byte: UInt8 = 1
            _ = Darwin.write(wfd, &byte, 1)
        }
        if let proc, proc.isRunning { proc.terminate() }
    }

    var isTerminated: Bool {
        stateLock.lock()
        defer { stateLock.unlock() }
        return terminated
    }

    private func performLocked(_ jsonLine: Data, timeout: TimeInterval) -> Data? {
        let deadline = Date().addingTimeInterval(timeout)
        var frame = jsonLine
        if frame.last != 0x0A { frame.append(0x0A) }

        guard !isTerminated else { return nil }
        guard ensureRunningLocked(), let inH = inPipe?.fileHandleForWriting, let outH = outPipe?.fileHandleForReading else {
            return nil
        }
        guard writeAll(fd: inH.fileDescriptor, data: frame) else {
            stopIOLocked()
            return nil
        }
        switch readLineLocked(fd: outH.fileDescriptor, deadline: deadline) {
        case .line(let data):
            return data
        case .eof:
            stopIOLocked()
            return nil
        case .timeout:
            lastTimedOut = true
            stopIOLocked()
            return nil
        case .cancelled:
            stopIOLocked()
            return nil
        }
    }

    private func ensureRunningLocked() -> Bool {
        stateLock.lock()
        let running = (process?.isRunning == true) && !terminated
        stateLock.unlock()
        if running && inPipe != nil && outPipe != nil { return true }

        stopIOLocked()
        guard !isTerminated else { return false }

        let p = Process()
        p.executableURL = URL(fileURLWithPath: script)
        p.arguments = ["--worker"]
        let newIn = Pipe(), newOut = Pipe()
        p.standardInput = newIn
        p.standardOutput = newOut
        p.standardError = FileHandle.nullDevice
        do { try p.run() } catch { return false }

        stateLock.lock()
        if terminated {
            stateLock.unlock()
            if p.isRunning { p.terminate() }
            return false
        }
        process = p
        stateLock.unlock()

        inPipe = newIn
        outPipe = newOut
        buffer.removeAll(keepingCapacity: true)
        return true
    }

    private enum ReadOutcome { case line(Data), eof, timeout, cancelled }

    private func readLineLocked(fd: Int32, deadline: Date) -> ReadOutcome {
        var chunk = [UInt8](repeating: 0, count: 8192)
        while true {
            if let nl = buffer.firstIndex(of: 0x0A) {
                let line = Data(buffer[..<nl])
                buffer.removeSubrange(...nl)
                return .line(line)
            }
            if isTerminated { return .cancelled }
            let remaining = deadline.timeIntervalSinceNow
            if remaining <= 0 { return .timeout }
            let waitMs = Int32(min(max(1, ceil(remaining * 1000)), Double(Int32.max)))

            var fds: [pollfd] = [pollfd(fd: fd, events: Int16(POLLIN), revents: 0)]
            if cancelReadFD >= 0 {
                fds.append(pollfd(fd: cancelReadFD, events: Int16(POLLIN), revents: 0))
            }
            let ready = fds.withUnsafeMutableBufferPointer { buf in
                Darwin.poll(buf.baseAddress, nfds_t(buf.count), waitMs)
            }
            if ready < 0 {
                if errno == EINTR { continue }
                return .eof
            }
            if ready == 0 { return .timeout }
            if fds.count > 1 && (fds[1].revents & Int16(POLLIN)) != 0 { return .cancelled }
            if isTerminated { return .cancelled }

            let n = Darwin.read(fd, &chunk, chunk.count)
            if n > 0 {
                buffer.append(contentsOf: chunk[..<n])
            } else if n == 0 {
                return .eof
            } else if errno == EINTR {
                continue
            } else {
                return .eof
            }
        }
    }

    private func writeAll(fd: Int32, data: Data) -> Bool {
        data.withUnsafeBytes { raw in
            guard let base = raw.baseAddress else { return true }
            var written = 0
            while written < raw.count {
                if isTerminated { return false }
                let n = Darwin.write(fd, base.advanced(by: written), raw.count - written)
                if n > 0 {
                    written += n
                } else if n < 0 && errno == EINTR {
                    continue
                } else {
                    return false
                }
            }
            return true
        }
    }

    private func stopIOLocked() {
        if let inH = inPipe?.fileHandleForWriting { try? inH.close() }
        if let outH = outPipe?.fileHandleForReading { try? outH.close() }
        inPipe = nil
        outPipe = nil
        buffer.removeAll(keepingCapacity: false)
        stateLock.lock()
        let proc = process
        process = nil
        stateLock.unlock()
        if let proc, proc.isRunning { proc.terminate() }
    }
}

// MARK: - Payload 数据结构

private struct ColumnPayload: Decodable { let label: String; let value: String }

private struct SegmentEntry: Decodable {
    let text: String; let color: String?; let tone: String?; let emphasis: String?; let tabular: Bool?
}

private struct MenuEntry: Decodable {
    let kind: String; let title: String?; let color: String?; let mono: Bool?; let size: Int?
    let href: String?; let action: String?; let service: String?; let source: String?; let refresh: Bool?
    let tabs: [Double]?; let tabsRight: [Double]?; let segments: [SegmentEntry]?
    let tone: String?; let style: String?; let progress: Double?; let meter: Double?
}

private struct CredentialEntry: Decodable { let status: String; let service: String }

private struct Payload: Decodable {
    let codexStatus: String?
    let stale: Bool
    let columns: [ColumnPayload]
    let menu: [MenuEntry]
    let alerts: [QuotaAlert]
    let notificationsEnabled: Bool
    let credentials: [String: CredentialEntry]?

    private enum CodingKeys: String, CodingKey {
        case codexStatus, stale, columns, menu, alerts, notificationsEnabled, credentials
    }

    init(from decoder: Decoder) throws {
        let c = try decoder.container(keyedBy: CodingKeys.self)
        codexStatus = try? c.decode(String.self, forKey: .codexStatus)
        stale = try c.decode(Bool.self, forKey: .stale)
        columns = try c.decode([ColumnPayload].self, forKey: .columns)
        menu = try c.decode([MenuEntry].self, forKey: .menu)
        alerts = (try? c.decode([QuotaAlert].self, forKey: .alerts)) ?? []
        notificationsEnabled = (try? c.decode(Bool.self, forKey: .notificationsEnabled)) ?? true
        credentials = try? c.decodeIfPresent([String: CredentialEntry].self, forKey: .credentials)
    }
}

// MARK: - 颜色、字体与菜单行自绘视图

private var isDarkAppearance: Bool {
    NSApp.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
}

private func parseHex(_ hex: String?) -> NSColor? {
    guard let hex, hex.hasPrefix("#"), hex.count == 7 else { return nil }
    var v: UInt64 = 0
    guard Scanner(string: String(hex.dropFirst())).scanHexInt64(&v) else { return nil }
    return NSColor(srgbRed: CGFloat((v >> 16) & 0xFF) / 255, green: CGFloat((v >> 8) & 0xFF) / 255, blue: CGFloat(v & 0xFF) / 255, alpha: 1)
}

private func menuNSColor(_ rgb: MenuRGB) -> NSColor {
    NSColor(srgbRed: CGFloat(rgb.red), green: CGFloat(rgb.green), blue: CGFloat(rgb.blue), alpha: 1)
}

private func menuColor(tone: String?, hex: String?) -> NSColor? {
    if let tone, let rgb = MenuDetailLayout.textColor(tone: tone, dark: isDarkAppearance) { return menuNSColor(rgb) }
    guard let parsed = parseHex(hex) else { return nil }
    return isDarkAppearance ? (parsed.blended(withFraction: 0.32, of: .white) ?? parsed) : parsed
}

private func menuFont(entry: MenuEntry, segment: SegmentEntry?) -> NSFont {
    let pts = CGFloat(entry.size ?? (entry.style == "note" ? 12 : 13))
    let semibold = (segment?.emphasis.map { $0 == "semibold" }) ?? (segment == nil && entry.style == "title")
    let weight: NSFont.Weight = semibold ? .semibold : .regular
    if entry.mono == true { return .monospacedSystemFont(ofSize: pts, weight: weight) }
    if segment?.tabular == true { return .monospacedDigitSystemFont(ofSize: pts, weight: weight) }
    return .systemFont(ofSize: pts, weight: weight)
}

private func meterTone(of entry: MenuEntry) -> String {
    let valid: Set<String> = ["ok", "warn", "danger"]
    if let t = entry.segments?.reversed().compactMap(\.tone).first(where: { valid.contains($0) }) { return t }
    if let t = entry.tone, valid.contains(t) { return t }
    return "ok"
}

private enum MenuRowMetrics {
    static let leadingInset: CGFloat = 16.5
    static let trailingInset: CGFloat = 31.5
    static let verticalPadding: CGFloat = 6

    static func frame(for content: NSAttributedString, minimumTextWidth: CGFloat) -> NSRect {
        let size = content.size()
        return NSRect(x: 0, y: 0, width: max(ceil(size.width), minimumTextWidth) + leadingInset + trailingInset, height: ceil(size.height) + verticalPadding)
    }

    static func draw(_ content: NSAttributedString, in bounds: NSRect) {
        let size = content.size()
        content.draw(at: NSPoint(x: leadingInset, y: (bounds.height - size.height) / 2))
    }
}

private final class MenuInfoRowView: NSView {
    private let content: NSAttributedString
    private let meter: (fraction: CGFloat, width: CGFloat, origin: CGFloat, fill: NSColor, track: NSColor)?

    init(content: NSAttributedString, minimumTextWidth: CGFloat = 0,
         meter: (fraction: CGFloat, width: CGFloat, origin: CGFloat, fill: NSColor, track: NSColor)? = nil) {
        self.content = content
        self.meter = meter
        super.init(frame: .zero)
        let minW = meter.map { $0.origin + $0.width } ?? minimumTextWidth
        frame = MenuRowMetrics.frame(for: content, minimumTextWidth: minW)
    }

    @available(*, unavailable)
    required init?(coder: NSCoder) { fatalError() }

    override var isFlipped: Bool { true }
    override func mouseUp(with event: NSEvent) { enclosingMenuItem?.menu?.cancelTracking() }

    override func draw(_ dirtyRect: NSRect) {
        MenuRowMetrics.draw(content, in: bounds)
        guard let m = meter else { return }
        let barH = CGFloat(MenuDetailLayout.barHeight)
        let trackRect = NSRect(x: MenuRowMetrics.leadingInset + m.origin, y: (bounds.height - barH) / 2, width: m.width, height: barH)
        m.track.setFill()
        NSBezierPath(roundedRect: trackRect, xRadius: barH / 2, yRadius: barH / 2).fill()
        let fillW = CGFloat(MenuDetailLayout.fillWidth(meterWidth: Double(m.width), fraction: Double(m.fraction)))
        if fillW > 0 {
            m.fill.setFill()
            NSBezierPath(roundedRect: NSRect(x: trackRect.minX, y: trackRect.minY, width: min(m.width, fillW), height: barH), xRadius: barH / 2, yRadius: barH / 2).fill()
        }
    }
}

// MARK: - 应用主体

private struct SessionGate {
    var onConsole = false
    var locked = false
    var asleep = false
    var online = true
    var allowed: Bool { onConsole && !locked && !asleep && online }

    mutating func observe(_ session: [String: Any]?) {
        onConsole = (session?[kCGSessionOnConsoleKey as String] as? Bool) == true
        // Unlocked console sessions normally omit the screen-lock key.
        locked = (session?["CGSSessionScreenIsLocked"] as? Bool) ?? false
    }
}

final class QuotaBarApp: NSObject, NSApplicationDelegate {
    private var statusItem: NSStatusItem!
    private let barView = QuotaBarView()
    private let worker = ReportWorker(scriptPath: scriptPath)
    private var timer: Timer?
    private var releaseTimer: Timer?
    private var payload: Payload?
    private var isFetching = false
    private let fetchProcessLock = NSLock()
    private var activeFetchProcess: Process?
    private var isTerminating = false
    private var gate = SessionGate()
    private let pathMonitor = NWPathMonitor()
    private let pathMonitorQueue = DispatchQueue(label: "dev.sanjings.wane.network")
    private var permit: URL?
    private var pendingRefresh = false
    private var pendingCheck = false
    private var updateNotice: ReleaseNotice?
    private var isCheckingRelease = false
    private var isInstallingUpdate = false
    private var releaseCompletions: [(ReleaseCheckOutcome) -> Void] = []
    private weak var tokenField: NSSecureTextField?
    private var autoStartController: AutoStartController?

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem.button {
            barView.frame = button.bounds
            button.addSubview(barView)
            barView.onClick = { [weak self] in self?.handleClick() }
        }
        setContent(.placeholder("额度 --"))
        QuotaNotifier.install()

        timer = Timer(timeInterval: refreshSeconds, repeats: true) { [weak self] _ in self?.refresh() }
        RunLoop.main.add(timer!, forMode: .common)

        checkForRelease()
        releaseTimer = Timer(timeInterval: releaseCheckInterval, repeats: true) { [weak self] _ in self?.checkForRelease() }
        RunLoop.main.add(releaseTimer!, forMode: .common)

        DistributedNotificationCenter.default().addObserver(self, selector: #selector(screenLocked), name: NSNotification.Name("com.apple.screenIsLocked"), object: nil)
        DistributedNotificationCenter.default().addObserver(self, selector: #selector(screenUnlocked), name: NSNotification.Name("com.apple.screenIsUnlocked"), object: nil)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(systemWillSleep), name: NSWorkspace.willSleepNotification, object: nil)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(systemDidWake), name: NSWorkspace.didWakeNotification, object: nil)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(sessionResigned), name: NSWorkspace.sessionDidResignActiveNotification, object: nil)
        NSWorkspace.shared.notificationCenter.addObserver(self, selector: #selector(sessionActive), name: NSWorkspace.sessionDidBecomeActiveNotification, object: nil)

        gate.online = false
        loadCachedPayload { [weak self] in
            guard let self else { return }
            self.startNetworkMonitoring()
            self.checkSession()
        }
        DistributedNotificationCenter.default().addObserver(
            self, selector: #selector(appearanceChanged),
            name: NSNotification.Name("AppleInterfaceThemeChangedNotification"), object: nil)

        DispatchQueue.main.async { [weak self] in
            _ = self?.autoStartControllerForUI().runLaunchCheck()
        }
    }

    private func autoStartControllerForUI() -> AutoStartController {
        if let existing = autoStartController { return existing }
        let ctrl = AutoStartController(service: AutoStartServiceFactory.make(), store: AutoStartStore())
        autoStartController = ctrl
        return ctrl
    }

    @objc private func appearanceChanged() {
        if let payload { apply(payload) }
    }

    private func revoke() {
        if let permit { try? FileManager.default.removeItem(at: permit) }
        permit = nil
    }

    private func startNetworkMonitoring() {
        pathMonitor.pathUpdateHandler = { [weak self] path in
            let online = path.status == .satisfied
            DispatchQueue.main.async {
                guard let self else { return }
                guard self.gate.online != online else { return }
                self.gate.online = online
                if online { self.checkSession() } else { self.revoke() }
            }
        }
        pathMonitor.start(queue: pathMonitorQueue)
    }

    private func checkSession() {
        gate.observe(CGSessionCopyCurrentDictionary() as? [String: Any])
        if gate.allowed { refresh() } else { revoke() }
    }

    /// 启动/打开菜单时先展示有效的同身份本地缓存，不等待任何网络刷新。
    private func runCachedScript() -> Payload? {
        let cmd = Data(#"{"cmd":"cached"}"#.utf8)
        if let data = worker.request(cmd, timeout: 8),
           let decoded = try? JSONDecoder().decode(Payload.self, from: data) {
            return decoded
        }
        if worker.isTerminated || worker.didTimeOut { return nil }
        guard let out = ProcessRunner.run(executable: scriptPath, arguments: ["--json", "--cached"], timeout: 8),
              out.status == 0 else { return nil }
        return try? JSONDecoder().decode(Payload.self, from: out.data)
    }

    private func loadCachedPayload(completion: (() -> Void)? = nil) {
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self else { return }
            let cached = self.runCachedScript()
            DispatchQueue.main.async {
                if let cached {
                    self.payload = cached
                    self.apply(cached)
                }
                completion?()
            }
        }
    }

    private func cachedPayloadForMenu() -> Payload? {
        let cmd = Data(#"{"cmd":"cached"}"#.utf8)
        guard let data = worker.tryRequest(cmd, timeout: 5),
              let decoded = try? JSONDecoder().decode(Payload.self, from: data) else { return nil }
        return decoded
    }

    @objc private func screenLocked() { gate.locked = true; revoke() }
    @objc private func screenUnlocked() { checkSession() }
    @objc private func systemWillSleep() { gate.asleep = true; revoke() }
    @objc private func systemDidWake() {
        gate.asleep = false
        if !gate.locked { checkSession() }
    }
    @objc private func sessionResigned() { gate.onConsole = false; revoke() }
    @objc private func sessionActive() { checkSession() }

    // MARK: 数据刷新

    @objc func refresh() { refresh(manual: false) }
    @objc private func manualRefresh() { refresh(manual: true) }

    private func refresh(manual: Bool, recover: Bool = false) {
        guard gate.allowed else { SettingsWindowController.updateCodex(payload?.codexStatus); return }
        guard !isFetching else {
            pendingRefresh = true
            pendingCheck = pendingCheck || recover
            return
        }
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        permit = FileManager.default.createFile(atPath: url.path, contents: nil) ? url : nil
        let path = permit?.path ?? ""
        isFetching = true
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self else { return }
            let result = self.runScript(manual: manual, path: path, recover: recover)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.revoke()
                self.isFetching = false
                if !self.pendingCheck { SettingsWindowController.updateCodex(result?.codexStatus ?? self.payload?.codexStatus) }
                defer {
                    if self.pendingRefresh {
                        let check = self.pendingCheck
                        self.pendingRefresh = false
                        self.pendingCheck = false
                        self.refresh(manual: false, recover: check)
                    }
                }
                if let result {
                    self.payload = result
                    self.apply(result)
                } else {
                    self.setContent(.error("额度 !"))
                }
            }
        }
    }

    private func runScript(manual: Bool, path: String, recover: Bool) -> Payload? {
        guard let cmd = try? JSONSerialization.data(withJSONObject: [
            "cmd": "refresh", "manual": manual, "codexPermit": path, "recoverCodex": recover
        ]) else { return nil }
        if let data = worker.request(cmd, timeout: 45),
           let decoded = try? JSONDecoder().decode(Payload.self, from: data) {
            return decoded
        }
        if worker.isTerminated || worker.didTimeOut { return nil }
        let process = Process()
        process.executableURL = URL(fileURLWithPath: scriptPath)
        var args = ["--json"]
        if manual { args.append("--manual") }
        if !path.isEmpty { args.append(contentsOf: ["--permit", path]) }
        process.arguments = args
        process.standardInput = FileHandle.nullDevice
        let out = Pipe()
        process.standardOutput = out
        process.standardError = FileHandle.nullDevice

        fetchProcessLock.lock()
        if isTerminating {
            fetchProcessLock.unlock()
            return nil
        }
        do { try process.run() } catch {
            fetchProcessLock.unlock()
            return nil
        }
        activeFetchProcess = process
        fetchProcessLock.unlock()
        defer {
            fetchProcessLock.lock()
            if activeFetchProcess === process { activeFetchProcess = nil }
            fetchProcessLock.unlock()
        }
        let data = out.fileHandleForReading.readDataToEndOfFile()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { return nil }
        return try? JSONDecoder().decode(Payload.self, from: data)
    }

    func applicationWillTerminate(_ notification: Notification) {
        revoke()
        pathMonitor.cancel()
        fetchProcessLock.lock()
        isTerminating = true
        let proc = activeFetchProcess
        activeFetchProcess = nil
        fetchProcessLock.unlock()
        worker.shutdown()
        if let proc, proc.isRunning { proc.terminate() }
    }

    // MARK: 版本检查与更新

    private func checkForRelease(completion: ((ReleaseCheckOutcome) -> Void)? = nil) {
        if let completion { releaseCompletions.append(completion) }
        guard !isCheckingRelease else { return }
        guard let current = ReleaseCheck.currentMarketingVersion() else {
            finishReleaseCheck(.failed)
            return
        }
        isCheckingRelease = true
        let script = scriptPath
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let outcome = ReleaseCheck.run(scriptPath: script, current: current)
            DispatchQueue.main.async { self?.finishReleaseCheck(outcome) }
        }
    }

    private func finishReleaseCheck(_ outcome: ReleaseCheckOutcome) {
        isCheckingRelease = false
        switch outcome {
        case .update(let notice): updateNotice = notice
        case .upToDate: updateNotice = nil
        case .failed: break
        }
        let waiting = releaseCompletions
        releaseCompletions = []
        waiting.forEach { $0(outcome) }
    }

    private func autoUpdateEnabled() -> Bool {
        guard let path = ConfigStore.configPath(besideScript: scriptPath),
              let root = try? ConfigStore.load(from: path) else { return false }
        return ConfigStore.Form.read(from: root).autoUpdate
    }

    private func addReleaseNotice(to menu: NSMenu) {
        guard let notice = updateNotice else { return }
        let item: NSMenuItem
        if isInstallingUpdate {
            item = NSMenuItem(title: "正在准备更新…", action: nil, keyEquivalent: "")
            item.isEnabled = false
        } else if autoUpdateEnabled(), notice.zip != nil, notice.sha256 != nil {
            item = NSMenuItem(title: "发现新版本 \(notice.tag) · 立即更新", action: #selector(installUpdate), keyEquivalent: "")
            item.target = self
        } else {
            item = NSMenuItem(title: "发现新版本 \(notice.tag) · 打开 Release", action: #selector(openLink(_:)), keyEquivalent: "")
            item.target = self
            item.representedObject = notice.url
        }
        menu.insertItem(item, at: 0)
        if menu.items.count > 1 && !menu.items[1].isSeparatorItem { menu.insertItem(.separator(), at: 1) }
    }

    @objc private func installUpdate() {
        guard !isInstallingUpdate, let notice = updateNotice, let zip = notice.zip, let sha = notice.sha256 else { return }
        let installDir = Bundle.main.bundleURL.deletingLastPathComponent()
        guard FileManager.default.fileExists(atPath: installDir.appendingPathComponent("quota.1m.sh").path) else {
            let alert = NSAlert()
            alert.alertStyle = .warning
            alert.messageText = "无法自动安装"
            alert.informativeText = "这一份不是 Release 解压目录（Wane.app 与 quota.1m.sh 不在同一层）。没有替换任何文件。"
            alert.addButton(withTitle: "打开 Release")
            alert.addButton(withTitle: "取消")
            NSApp.activate(ignoringOtherApps: true)
            if alert.runModal() == .alertFirstButtonReturn { NSWorkspace.shared.open(notice.url) }
            return
        }
        setInstallingUpdate(true)
        let script = scriptPath
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let staged = ReleaseCheck.stage(scriptPath: script, zip: zip, sha: sha)
            DispatchQueue.main.async {
                guard let self else { return }
                switch staged {
                case .failed(let message):
                    self.setInstallingUpdate(false)
                    self.showMessage("更新失败", message + "\n额度显示不受影响。", style: .warning)
                case .ready(let root):
                    self.confirmInstall(notice, staged: root, install: installDir)
                }
            }
        }
    }

    private func setInstallingUpdate(_ installing: Bool) {
        isInstallingUpdate = installing
        SettingsWindowController.updateInstallingState(installing)
    }

    private func confirmInstall(_ notice: ReleaseNotice, staged: URL, install: URL) {
        let alert = NSAlert()
        alert.messageText = "安装 \(notice.tag)？"
        alert.informativeText = "校验已通过。继续会退出当前程序，替换这一份安装目录里的程序文件，然后打开新版本。config.json 和 cache 会保留。"
        alert.addButton(withTitle: "立即安装")
        alert.addButton(withTitle: "取消")
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else {
            setInstallingUpdate(false)
            discardStage(staged)
            return
        }
        let args = ["--apply-update", install.path, staged.path, "--wait-pid", String(ProcessInfo.processInfo.processIdentifier), "--relaunch"]
        guard let out = ProcessRunner.run(executable: scriptPath, arguments: args, timeout: 15), out.status == 0 else {
            setInstallingUpdate(false)
            discardStage(staged)
            showMessage("无法开始安装", "没有退出，也没有改动当前安装。\n额度显示不受影响。", style: .warning)
            return
        }
        // 成功开始替换后保持更新中状态直到进程退出，避免重复退出或重入安装。
        NSApp.terminate(nil)
    }

    private func discardStage(_ root: URL) {
        let parent = root.deletingLastPathComponent()
        if parent.lastPathComponent.hasPrefix("quota-staged-") { try? FileManager.default.removeItem(at: parent) }
    }

    // MARK: 设置与下拉菜单

    private func usagePanelOrder() -> [SettingsFormLayout.SourceID] {
        guard let path = ConfigStore.configPath(besideScript: scriptPath),
              let root = try? ConfigStore.load(from: path) else {
            return SettingsFormLayout.usagePanelOrder(SettingsFormLayout.defaultSourceOrder)
        }
        return SettingsFormLayout.usagePanelOrder(ConfigStore.Form.read(from: root).sourceOrder)
    }

    private func addSettingsItem(to menu: NSMenu) {
        if menu.items.isEmpty || !menu.items.last!.isSeparatorItem { menu.addItem(.separator()) }
        let usage = NSMenuItem(title: "用量面板", action: nil, keyEquivalent: "")
        let pages = NSMenu()
        pages.autoenablesItems = false
        let links: [SettingsFormLayout.SourceID: (String, String)] = [
            .codex: ("ChatGPT", "https://chatgpt.com/settings/usage"),
            .claude: ("Claude", "https://claude.ai/settings/usage"),
            .cursor: ("Cursor", "https://cursor.com/dashboard?tab=spending"),
            .deepseek: ("DeepSeek", "https://platform.deepseek.com/usage"),
        ]
        for source in usagePanelOrder() {
            guard let (title, href) = links[source] else { continue }
            let item = NSMenuItem(title: title, action: #selector(openLink(_:)), keyEquivalent: "")
            item.target = self; item.representedObject = URL(string: href)
            pages.addItem(item)
        }
        pages.addItem(.separator())
        let topUp = NSMenuItem(title: "DeepSeek 充值 ↗", action: #selector(openLink(_:)), keyEquivalent: "")
        topUp.target = self; topUp.representedObject = URL(string: "https://platform.deepseek.com/top_up")
        pages.addItem(topUp)
        usage.submenu = pages
        usage.image = NSImage(systemSymbolName: "chart.bar", accessibilityDescription: "用量面板")
        menu.addItem(usage)

        let settings = NSMenuItem(title: "设置 Settings", action: #selector(openSettings), keyEquivalent: "")
        settings.image = NSImage(systemSymbolName: "gearshape", accessibilityDescription: "设置")
        settings.target = self
        menu.addItem(settings)
    }

    @objc private func openSettings() { showSettings(focus: nil) }
    @objc private func openSettingsFromMenu(_ sender: NSMenuItem) {
        showSettings(focus: (sender.representedObject as? String).flatMap(OnboardingGuide.Source.init(rawValue:)))
    }

    private func showSettings(focus: OnboardingGuide.Source?) {
        guard let path = ConfigStore.configPath(besideScript: scriptPath) else {
            showMessage("找不到配置", "没有定位到取数脚本所在目录，无法读写 config.json。", style: .warning)
            return
        }
        DispatchQueue.main.async { [weak self] in
            SettingsWindowController.show(
                configPath: path,
                initialGuideSource: focus,
                onSaved: { [weak self] in QuotaNotifier.allowPromptAgain(); self?.refresh() },
                onCheckUpdate: { [weak self] done in
                    self?.checkForRelease { done(Self.releaseStatus($0)) }
                },
                credentialStatus: { [weak self] kind, svc in self?.credentialStatus(for: kind, service: svc) ?? .missing },
                onConfigureCredential: { [weak self] kind, svc, done in
                    guard let self else { done(false); return }
                    done(self.configureCredential(Self.spec(for: kind), service: svc))
                },
                codexStatus: self?.payload?.codexStatus,
                recheck: { [weak self] in self?.refresh(manual: false, recover: true) },
                environmentStatus: { [weak self] source in
                    switch source {
                    case .codex: return self?.payload?.codexStatus == "正常" ? .configured : .missing
                    case .agy: return OnboardingGuide.Environment.configured(source) ? .configured : .missing
                    default: return .missing
                    }
                },
                onQuit: { NSApp.terminate(nil) },
                isInstallingUpdate: { [weak self] in self?.isInstallingUpdate ?? false },
                autoStartPresentation: { [weak self] in self?.autoStartControllerForUI().currentPresentation() ?? .statusOnly(.notFound) },
                onAutoStartChange: { [weak self] on in self?.autoStartControllerForUI().setEnabled(on).presentation ?? .statusOnly(.notFound) })
        }
    }

    private func apply(_ payload: Payload) {
        setContent(.columns(payload.columns.map { QuotaColumn(label: $0.label, value: $0.value) }))
        QuotaNotifier.deliver(
            alerts: payload.alerts,
            enabled: payload.notificationsEnabled,
            scriptPath: scriptPath,
            planner: { [weak self] data in self?.worker.tryRequest(data, timeout: 8) })
    }

    private func setContent(_ content: QuotaBarContent) {
        barView.content = content
        statusItem.length = barView.intrinsicContentSize.width
        barView.syncFrameToWindow()
    }

    @objc private func handleClick() {
        if let cached = cachedPayloadForMenu() {
            payload = cached
            apply(cached)
        }
        guard let payload else { refresh(); return }
        let menu = Self.buildMenu(payload, target: self)
        addReleaseNotice(to: menu)
        addSettingsItem(to: menu)
        statusItem.menu = menu
        if gate.allowed { refresh() }
        statusItem.button?.performClick(nil)
        statusItem.menu = nil
    }

    private static func buildMenu(_ payload: Payload, target: QuotaBarApp) -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        let defaultColor = NSColor(white: isDarkAppearance ? 0.96 : 0.04, alpha: 1)

        for entry in payload.menu {
            if entry.kind == "sep" { menu.addItem(.separator()); continue }
            let item = NSMenuItem()
            let actionable = entry.href != nil || entry.refresh == true || entry.action != nil
            var pStyle: NSMutableParagraphStyle?
            if entry.tabs != nil || entry.tabsRight != nil {
                let s = NSMutableParagraphStyle()
                s.tabStops = (entry.tabs ?? []).map { NSTextTab(textAlignment: .left, location: CGFloat($0)) }
                    + (entry.tabsRight ?? []).map { NSTextTab(textAlignment: .right, location: CGFloat($0)) }
                pStyle = s
            }
            let text = NSMutableAttributedString()
            let pieces: [(String, SegmentEntry?, String?, String?)] = entry.segments?.map { ($0.text, $0, $0.tone, $0.color) }
                ?? entry.title.map { [($0, nil, entry.tone, entry.color)] } ?? []
            for (str, seg, tone, hex) in pieces {
                var attrs: [NSAttributedString.Key: Any] = [.font: menuFont(entry: entry, segment: seg)]
                if let pStyle { attrs[.paragraphStyle] = pStyle }
                if let painted = menuColor(tone: tone, hex: hex) {
                    attrs[.foregroundColor] = painted
                } else if !actionable {
                    attrs[.foregroundColor] = defaultColor
                }
                text.append(NSAttributedString(string: str, attributes: attrs))
            }

            let meterWidth = entry.meter ?? MenuDetailLayout.defaultMeterPoints
            let meterOrigin = MenuDetailLayout.meterOrigin(percentRight: entry.tabsRight?.max())
            item.attributedTitle = text
            if !actionable && entry.kind != "sub" {
                let meterSpec = MenuDetailLayout.showsMeter(progress: entry.progress, meter: meterWidth, actionable: actionable)
                    ? (fraction: CGFloat(MenuDetailLayout.fraction(entry.progress ?? 0)),
                       width: CGFloat(meterWidth), origin: CGFloat(meterOrigin),
                       fill: menuNSColor(MenuDetailLayout.meterFill(tone: meterTone(of: entry), dark: isDarkAppearance)),
                       track: menuNSColor(MenuDetailLayout.trackColor(dark: isDarkAppearance)))
                    : nil
                item.view = MenuInfoRowView(content: text, minimumTextWidth: CGFloat(entry.tabsRight?.max() ?? 0), meter: meterSpec)
            }

            if let href = entry.href, let url = URL(string: href) {
                item.target = target; item.action = #selector(openLink(_:)); item.representedObject = url
            } else if entry.refresh == true {
                item.target = target; item.action = #selector(manualRefresh)
            } else if let action = entry.action {
                item.target = target
                switch action {
                case "configure-cursor-token": item.action = #selector(configureCursorToken)
                case "configure-deepseek-key": item.action = #selector(configureDeepSeekKey(_:)); item.representedObject = entry.service
                case "configure-claude-key": item.action = #selector(configureClaudeKey(_:)); item.representedObject = entry.service
                case "open-settings": item.action = #selector(openSettingsFromMenu(_:)); item.representedObject = entry.source
                default: break
                }
            }
            item.isEnabled = item.action != nil
            if entry.kind == "sub" { item.indentationLevel = 1 }
            menu.addItem(item)
        }
        return menu
    }

    private static func releaseStatus(_ outcome: ReleaseCheckOutcome) -> String {
        switch outcome {
        case .update(let n): return "发现新版本 \(n.tag)。"
        case .upToDate: return "已是最新的正式版。"
        case .failed: return "这次没有检查到。额度显示不受影响。"
        }
    }

    @objc private func openLink(_ sender: NSMenuItem) {
        if let url = sender.representedObject as? URL { NSWorkspace.shared.open(url) }
    }

    // MARK: 凭据配置

    private struct VerifyResult: Decodable { let ok: Bool; let error: String?; let summary: String? }
    private struct CredentialSpec {
        let kind: SettingsFormLayout.CredentialKind
        let title: String; let hint: String; let placeholder: String
        let service: String; let verifyFlag: String; let noun: String
    }

    private static func spec(for kind: SettingsFormLayout.CredentialKind) -> CredentialSpec {
        switch kind {
        case .cursor:
            return CredentialSpec(
                kind: .cursor, title: "配置 Cursor token",
                hint: "① 在 Cursor 里按 ⌘⇧P 打开命令面板，输入 Toggle Developer Tools，回车\n② 切到 Network 面板，过滤框输入 cursor.sh\n③ 触发一次请求：点右上角齿轮打开 Cursor Settings，直到出现 api2.cursor.sh\n④ 点开它 → Headers → Request Headers → 复制 authorization: Bearer eyJ... 整行粘贴到下面\n\ntoken 等同登录凭证，只保存在本机 Keychain，约 2 个月后需更新。",
                placeholder: "eyJ...（纯 token 或整行 authorization 都可以）",
                service: kind.defaultService, verifyFlag: "--verify-cursor-token", noun: "token")
        case .deepseek:
            return CredentialSpec(
                kind: .deepseek, title: "配置 DeepSeek 密钥",
                hint: "在 https://platform.deepseek.com/api_keys 创建一个 API Key（以 sk- 开头），粘贴到下面。\n建议用专用 Key，便于将来单独撤销。密钥不会过期。",
                placeholder: "sk-...",
                service: kind.defaultService, verifyFlag: "--verify-deepseek-key", noun: "密钥")
        case .claude:
            return CredentialSpec(
                kind: .claude, title: "配置 Claude 密钥",
                hint: "这是 claude.ai 的 sessionKey，不是 API Key。\n① 浏览器打开 https://claude.ai/settings/usage 并登录\n② 开发者工具 → Application → Cookies → https://claude.ai\n③ 复制 sessionKey 的值（以 sk-ant-sid 开头，粘贴 sessionKey=... 整段也可以）\n\n只写本机 Keychain；退出 claude.ai 或过期后需重新配置。",
                placeholder: "sk-ant-sid...",
                service: kind.defaultService, verifyFlag: "--verify-claude-key", noun: "密钥")
        case .commandcode:
            return CredentialSpec(
                kind: .commandcode, title: "配置 Command Code 密钥",
                hint: "① 浏览器打开 https://commandcode.ai 并登录\n② 进入 Studio → API Keys 创建 API Key\n③ 复制 API Key 粘贴到下面\n\n密钥只写入本机 Keychain，不保存明文，也不读取命令行登录文件。",
                placeholder: "API Key",
                service: kind.defaultService, verifyFlag: "--verify-commandcode-key", noun: "密钥")
        }
    }

    @objc private func configureCursorToken() { _ = configureCredential(Self.spec(for: .cursor), service: Self.spec(for: .cursor).service) }
    @objc private func configureDeepSeekKey(_ sender: NSMenuItem) {
        let s = Self.spec(for: .deepseek)
        _ = configureCredential(s, service: (sender.representedObject as? String) ?? s.service)
    }
    @objc private func configureClaudeKey(_ sender: NSMenuItem) {
        let s = Self.spec(for: .claude)
        _ = configureCredential(s, service: (sender.representedObject as? String) ?? s.service)
    }

    private func credentialStatus(for kind: SettingsFormLayout.CredentialKind, service: String) -> SettingsFormLayout.CredentialStatus {
        if let entry = payload?.credentials?[kind.rawValue], entry.service == service,
           let parsed = SettingsFormLayout.CredentialStatus(wireValue: entry.status) {
            return parsed
        }
        return ProcessRunner.run(executable: "/usr/bin/security", arguments: ["find-generic-password", "-s", service], timeout: 5)?.status == 0
            ? .configured : .missing
    }

    @discardableResult
    private func configureCredential(_ spec: CredentialSpec, service: String) -> Bool {
        let alert = NSAlert()
        alert.messageText = spec.title
        alert.informativeText = spec.hint
        alert.addButton(withTitle: "保存")
        alert.addButton(withTitle: "取消")
        let container = NSView(frame: NSRect(x: 0, y: 0, width: 420, height: 56))
        let field = NSSecureTextField(frame: NSRect(x: 0, y: 28, width: 420, height: 24))
        field.placeholderString = spec.placeholder
        container.addSubview(field)
        tokenField = field
        let pasteBtn = NSButton(title: "从剪贴板填入", target: self, action: #selector(fillTokenFromClipboard))
        pasteBtn.bezelStyle = .rounded
        pasteBtn.frame = NSRect(x: 0, y: 0, width: 130, height: 24)
        container.addSubview(pasteBtn)
        alert.accessoryView = container
        NSApp.activate(ignoringOtherApps: true)
        guard alert.runModal() == .alertFirstButtonReturn else { return false }

        let secret = Self.normalizeToken(field.stringValue)
        guard !secret.isEmpty else {
            showMessage("没有输入内容", "请粘贴\(spec.noun)后重试。", style: .warning)
            return false
        }
        guard let result = verify(secret, spec: spec) else {
            showMessage("\(spec.noun)校验失败", "脚本返回了无法解析的结果", style: .warning)
            return false
        }
        guard result.ok else {
            showMessage("\(spec.noun)校验失败", result.error ?? "未知错误", style: .warning)
            return false
        }
        if let writeErr = writeToKeychain(secret, service: service) {
            showMessage("写入 Keychain 失败", writeErr, style: .critical)
            return false
        }
        if spec.kind == .commandcode { enableCommandCodeDetail() }
        showMessage("配置成功", result.summary ?? "已保存。")
        refresh(manual: true)
        return true
    }

    private func enableCommandCodeDetail() {
        guard let path = ConfigStore.configPath(besideScript: scriptPath) else { return }
        do {
            let root = try ConfigStore.load(from: path)
            let sec = ConfigStore.child("commandcode", in: root)
            let menuOn = (sec["menu"] as? NSNumber)?.boolValue ?? false
            sec["menu"] = NSNumber(value: menuOn)
            sec["detail"] = NSNumber(value: true)
            sec["enabled"] = NSNumber(value: true)
            try ConfigStore.save(root, to: path)
        } catch {}
    }

    @objc private func fillTokenFromClipboard() {
        if let text = NSPasteboard.general.string(forType: .string) { tokenField?.stringValue = text }
    }

    /// 设置页交互式校验独立于后台刷新 worker，避免与 30s 慢刷新争用同一串行通道冻住 UI。
    private func verify(_ secret: String, spec: CredentialSpec) -> VerifyResult? {
        guard let out = ProcessRunner.run(executable: scriptPath, arguments: [spec.verifyFlag], stdin: Data(secret.utf8), timeout: 20) else {
            return nil
        }
        return try? JSONDecoder().decode(VerifyResult.self, from: out.data)
    }

    /// 与 Python normalize_token / normalize_claude_session 严格一致（修复 CE2：去引号 & 反向匹配 sessionKey=）。
    private static func normalizeToken(_ raw: String) -> String {
        func stripQuotes(_ s: String) -> String {
            var t = s.trimmingCharacters(in: .whitespacesAndNewlines)
            while t.count >= 2, let f = t.first, (f == "\"" || f == "'") && t.last == f {
                t = String(t.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            return t.trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
        }
        var text = stripQuotes(raw)
        if let range = text.range(of: "sessionkey=", options: [.caseInsensitive, .backwards]) {
            text = String(text[range.upperBound...])
            if let semi = text.firstIndex(of: ";") { text = String(text[..<semi]) }
            return stripQuotes(text).components(separatedBy: .whitespacesAndNewlines).first ?? ""
        }
        if let range = text.range(of: "bearer ", options: [.caseInsensitive, .backwards]) {
            text = String(text[range.upperBound...])
        }
        return stripQuotes(text).components(separatedBy: .whitespacesAndNewlines).first ?? ""
    }

    /// 写 Keychain 走独立短生命周期子进程，避免与后台刷新 worker 互相阻塞。
    private func writeToKeychain(_ secret: String, service: String) -> String? {
        guard let out = ProcessRunner.run(executable: scriptPath, arguments: ["--store-keychain", service], stdin: Data(secret.utf8), timeout: 15, captureStderr: true) else {
            return "无法执行取数脚本"
        }
        guard out.status != 0 else { return nil }
        let msg = String(data: out.data, encoding: .utf8)?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return msg.isEmpty ? "写入 Keychain 失败（退出码 \(out.status)）" : msg
    }

    private func showMessage(_ title: String, _ body: String, style: NSAlert.Style = .informational) {
        let alert = NSAlert()
        alert.alertStyle = style
        alert.messageText = title
        alert.informativeText = body
        alert.addButton(withTitle: "好")
        NSApp.activate(ignoringOtherApps: true)
        alert.runModal()
    }
}

#if PREVIEW
extension QuotaBarApp {
    static func previewMenu(payloadJSON: String, target: QuotaBarApp) -> NSMenu? {
        guard let data = payloadJSON.data(using: .utf8),
              let payload = try? JSONDecoder().decode(Payload.self, from: data) else { return nil }
        return buildMenu(payload, target: target)
    }
}
#endif

// MARK: - 入口

#if PREVIEW
PreviewMain.run()
#elseif WORKER_SELFTEST
// 离屏自测 ReportWorker：中断退出、读超时、SIGPIPE 防崩溃、tryRequest 非阻塞。
signal(SIGPIPE, SIG_IGN)
do {
    let base = ProcessInfo.processInfo.environment["TMPDIR"] ?? "/tmp"
    let dir = URL(fileURLWithPath: base).appendingPathComponent("wane-worker-test-\(UUID().uuidString)")
    try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
    defer { try? FileManager.default.removeItem(at: dir) }

    func writeScript(_ name: String, _ body: String) throws -> String {
        let p = dir.appendingPathComponent(name)
        try Data(body.utf8).write(to: p)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: p.path)
        return p.path
    }

    var gate = SessionGate()
    gate.observe(nil)
    precondition(!gate.allowed)
    // Independent fixture from CGSession.h, not the SDK symbol's spelling.
    let unlocked = ["kCGSSessionOnConsoleKey": true]
    gate.observe(unlocked)
    precondition(gate.allowed)
    gate.observe(["kCGSSessionOnConsoleKey": false])
    precondition(!gate.allowed)
    gate.observe(["kCGSSessionOnConsoleKey": true, "CGSSessionScreenIsLocked": true])
    precondition(!gate.allowed)
    gate.asleep = true
    gate.asleep = false
    precondition(!gate.allowed)
    gate.observe(unlocked)
    precondition(gate.allowed)
    gate.asleep = true
    precondition(!gate.allowed)
    gate.asleep = false
    gate.online = false
    precondition(!gate.allowed)
    gate.online = true
    precondition(gate.allowed)
    precondition(MenuDetailLayout.meterOrigin(percentRight: nil) + MenuDetailLayout.defaultMeterPoints
        + MenuRowMetrics.leadingInset + MenuRowMetrics.trailingInset == 340)

    let eofLog = dir.appendingPathComponent("eof-calls.log").path
    let eofScript = try writeScript("eof.sh", """
    #!/bin/sh
    read line
    echo "$line" >> "\(eofLog)"
    exit 1
    """)
    let eofWorker = ReportWorker(scriptPath: eofScript)
    let request = Data(#"{"cmd":"refresh","codexPermit":"test","recoverCodex":true}"#.utf8)
    let eofResponse = eofWorker.request(request, timeout: 3)
    precondition(eofResponse == nil, "EOF must not resend")
    let eofCalls = ((try? String(contentsOfFile: eofLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").count
    precondition(eofCalls == 1, "EOF resent request: \(eofCalls)")
    eofWorker.shutdown()

    // 1. 31s 慢请求期间 shutdown() 必须 <1s 打断阻塞读；同时 tryRequest 非阻塞立即返回 nil。
    let slow = try writeScript("slow.sh", "#!/bin/sh\nread line\n/bin/sleep 31\necho '{\"ok\":true}'\n")
    let w1 = ReportWorker(scriptPath: slow)
    let sem = DispatchSemaphore(value: 0)
    var reqElapsed: TimeInterval = 99
    var reqResult: Data? = Data([1])
    let start1 = Date()
    DispatchQueue.global().async {
        reqResult = w1.request(Data("{\"cmd\":\"ping\"}".utf8), timeout: 45)
        reqElapsed = Date().timeIntervalSince(start1)
        sem.signal()
    }
    Thread.sleep(forTimeInterval: 0.15)
    let tryStart = Date()
    let tryRes = w1.tryRequest(Data("{\"cmd\":\"ping\"}".utf8), timeout: 5)
    let tryElapsed = Date().timeIntervalSince(tryStart)
    precondition(tryRes == nil && tryElapsed < 0.1, "tryRequest blocked: \(tryElapsed)s")

    let shutStart = Date()
    w1.shutdown()
    let shutElapsed = Date().timeIntervalSince(shutStart)
    _ = sem.wait(timeout: .now() + 3)
    precondition(shutElapsed < 0.2, "shutdown blocked: \(shutElapsed)s")
    precondition(reqResult == nil && reqElapsed < 1.5, "slow request not interrupted: \(reqElapsed)s")

    // 2. 读超时必须在指定 timeout 附近返回 nil（不无限阻塞）。
    let w2 = ReportWorker(scriptPath: slow)
    let t2 = Date()
    let r2 = w2.request(Data("{\"cmd\":\"ping\"}".utf8), timeout: 0.35)
    let e2 = Date().timeIntervalSince(t2)
    precondition(r2 == nil && w2.didTimeOut && e2 >= 0.3 && e2 < 1.5, "timeout broken: \(e2)s")
    w2.shutdown()

    // 3. 异常断管（SIGPIPE）不得杀掉宿主进程，且可优雅返回 nil。
    let crash = try writeScript("crash.sh", "#!/bin/sh\nexit 1\n")
    let w3 = ReportWorker(scriptPath: crash)
    let r3 = w3.request(Data(repeating: 0x41, count: 1024), timeout: 2)
    precondition(r3 == nil, "crashing worker should return nil without SIGPIPE death")
    w3.shutdown()

    print(String(format: "worker self-test ok (shutdown=%.3fs, interrupt=%.3fs, try=%.4fs, timeout=%.3fs)", shutElapsed, reqElapsed, tryElapsed, e2))
} catch {
    fputs("worker self-test failed: \(error)\n", stderr)
    exit(1)
}
#else
// 忽略 SIGPIPE：子进程异常退出导致写管道返回 EPIPE 时由调用方处理，绝不杀掉整个菜单栏应用。
signal(SIGPIPE, SIG_IGN)
let application = NSApplication.shared
let appDelegate = QuotaBarApp()
application.delegate = appDelegate
application.setActivationPolicy(.accessory)
application.run()
#endif
