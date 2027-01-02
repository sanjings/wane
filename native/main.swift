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
/// 刷新与验证统一外层预算：覆盖 agy 内层能力探测 5 秒 + 查询 30 秒及余量。
private let refreshVerifyBudget: TimeInterval = 45

// MARK: - 常驻 Python Worker 客户端（消灭每 60s 的进程启停与脚本重解析开销）

/// 可中断、带超时且抗 SIGPIPE 的常驻 NDJSON Worker 客户端。
/// 锁分离设计：requestLock 串行化请求帧；stateLock 仅做微秒级状态切换，
/// shutdown() 通过 self-pipe + terminate() 在 <1ms 内打断阻塞读，绝不等待慢请求。
private final class ReportWorker {
    private let script: String
    private let requestLock = NSLock()
    private let stateLock = NSLock()
    private var processID: pid_t = 0
    private var inFD: Int32 = -1
    private var outFD: Int32 = -1
    private var buffer = Data()
    private var terminated = false
    private var cleanupStarted = false
    private var cleanupDone = false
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
    private var lastRequestSent = false

    /// 发送一行 JSON 并等待单行响应；超时或 shutdown() 时立即返回 nil。
    func request(_ jsonLine: Data, timeout: TimeInterval = 45) -> Data? {
        requestLock.lock()
        defer { requestLock.unlock() }
        lastTimedOut = false
        lastRequestSent = false
        return performLocked(jsonLine, timeout: timeout)
    }

    var didTimeOut: Bool {
        requestLock.lock()
        defer { requestLock.unlock() }
        return lastTimedOut
    }

    /// 上一次请求帧是否已经写出（写出后遇到 EOF/坏包/超时都不得重发）。
    var didSendLastRequest: Bool {
        requestLock.lock()
        defer { requestLock.unlock() }
        return lastRequestSent
    }

    /// 非阻塞抢锁版本：若主刷新正在占用 worker，立即返回 nil 由调用方回退，避免队头阻塞。
    func tryRequest(_ jsonLine: Data, timeout: TimeInterval = 8) -> Data? {
        guard requestLock.try() else { return nil }
        defer { requestLock.unlock() }
        lastTimedOut = false
        lastRequestSent = false
        return performLocked(jsonLine, timeout: timeout)
    }

    /// 非阻塞请求并明确区分“worker 正忙”，供设置验证优先走常驻 worker 上下文。
    func tryRequestUnlessBusy(_ jsonLine: Data, timeout: TimeInterval = 8) -> (data: Data?, busy: Bool) {
        guard requestLock.try() else { return (nil, true) }
        defer { requestLock.unlock() }
        lastTimedOut = false
        lastRequestSent = false
        return (performLocked(jsonLine, timeout: timeout), false)
    }

    /// 通过 self-pipe 唤醒阻塞读，并在 requestLock 路径下同步完成进程组回收。
    func shutdown() {
        stateLock.lock()
        terminated = true
        let wfd = cancelWriteFD
        stateLock.unlock()
        if wfd >= 0 {
            var byte: UInt8 = 1
            _ = Darwin.write(wfd, &byte, 1)
        }
        requestLock.lock()
        stopIOLocked()
        requestLock.unlock()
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
        guard ensureRunningLocked() else { return nil }
        stateLock.lock()
        let inDescriptor = inFD
        let outDescriptor = outFD
        stateLock.unlock()
        guard inDescriptor >= 0, outDescriptor >= 0 else { return nil }
        lastRequestSent = true
        guard writeAll(fd: inDescriptor, data: frame) else {
            stopIOLocked()
            return nil
        }
        switch readLineLocked(fd: outDescriptor, deadline: deadline) {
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
        let running = (processID > 0 && !terminated)
        stateLock.unlock()
        if running && inFD >= 0 && outFD >= 0 {
            // 非阻塞回收检测：避免僵尸进程被 kill(pid,0) 误判为存活。
            var status: Int32 = 0
            let r = waitpid(processID, &status, WNOHANG)
            if r == 0 {
                return true
            }
            // 已退出或已回收：走清理后重建。
            stopIOLocked()
        }
        if inFD >= 0 || outFD >= 0 || processID > 0 {
            stopIOLocked()
        }
        guard !isTerminated else { return false }

        guard let inPipe = makePipe(), let outPipe = makePipe() else { return false }

        var actions: posix_spawn_file_actions_t?
        var attr: posix_spawnattr_t?
        guard posix_spawn_file_actions_init(&actions) == 0,
              posix_spawnattr_init(&attr) == 0 else {
            Darwin.close(inPipe.read); Darwin.close(inPipe.write)
            Darwin.close(outPipe.read); Darwin.close(outPipe.write)
            return false
        }
        defer {
            posix_spawn_file_actions_destroy(&actions)
            posix_spawnattr_destroy(&attr)
        }

        posix_spawnattr_setflags(&attr, Int16(POSIX_SPAWN_SETPGROUP))
        posix_spawnattr_setpgroup(&attr, 0)

        posix_spawn_file_actions_adddup2(&actions, inPipe.read, STDIN_FILENO)
        posix_spawn_file_actions_addclose(&actions, inPipe.read)
        posix_spawn_file_actions_addclose(&actions, inPipe.write)
        posix_spawn_file_actions_adddup2(&actions, outPipe.write, STDOUT_FILENO)
        posix_spawn_file_actions_addclose(&actions, outPipe.read)
        posix_spawn_file_actions_addclose(&actions, outPipe.write)
        posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0)

        let argvStrings = [script, "--worker"]
        var cargs: [UnsafeMutablePointer<CChar>?] = argvStrings.map { strdup($0) } + [nil]
        defer { for ptr in cargs { free(ptr) } }

        var pid: pid_t = 0
        let spawnResult = posix_spawn(&pid, script, &actions, &attr, &cargs, environ)

        Darwin.close(inPipe.read)
        Darwin.close(outPipe.write)

        guard spawnResult == 0 else {
            Darwin.close(inPipe.write)
            Darwin.close(outPipe.read)
            return false
        }

        stateLock.lock()
        if terminated {
            stateLock.unlock()
            Darwin.kill(-pid, SIGKILL)
            var status: Int32 = 0
            _ = waitpid(pid, &status, 0)
            Darwin.close(inPipe.write)
            Darwin.close(outPipe.read)
            return false
        }
        processID = pid
        inFD = inPipe.write
        outFD = outPipe.read
        cleanupStarted = false
        cleanupDone = false
        stateLock.unlock()

        buffer.removeAll(keepingCapacity: true)
        return true
    }

    private func makePipe() -> (read: Int32, write: Int32)? {
        var fds: [Int32] = [-1, -1]
        guard pipe(&fds) == 0 else { return nil }
        _ = fcntl(fds[0], F_SETFD, FD_CLOEXEC)
        _ = fcntl(fds[1], F_SETFD, FD_CLOEXEC)
        return (fds[0], fds[1])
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
        stateLock.lock()
        if cleanupDone {
            stateLock.unlock()
            return
        }
        if cleanupStarted {
            stateLock.unlock()
            return
        }
        cleanupStarted = true
        let inDescriptor = inFD
        inFD = -1
        let outDescriptor = outFD
        outFD = -1
        let pid = processID
        processID = 0
        stateLock.unlock()

        if inDescriptor >= 0 { Darwin.close(inDescriptor) }
        if outDescriptor >= 0 { Darwin.close(outDescriptor) }
        buffer.removeAll(keepingCapacity: false)
        if pid > 0 {
            ProcessRunner.terminateGroupWithGrace(pid, grace: 0.1)
        }

        stateLock.lock()
        cleanupDone = true
        stateLock.unlock()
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
    let footerRole: String?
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
    let notifyWindows: [NotifyWindow]
    let notifyResetRecovery: Bool
    let manualCooldownUntil: Double
    let activeUpdatedAt: Double?
    let claudeUpdatedAt: Double?
    let refreshPreset: String
    let hasActiveSources: Bool

    private enum CodingKeys: String, CodingKey {
        case codexStatus, stale, columns, menu, alerts, notificationsEnabled, credentials
        case notifyWindows, notifyResetRecovery, manualCooldownUntil, activeUpdatedAt, claudeUpdatedAt
        case refreshPreset, hasActiveSources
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
        notifyWindows = (try? c.decode([NotifyWindow].self, forKey: .notifyWindows)) ?? []
        notifyResetRecovery = (try? c.decode(Bool.self, forKey: .notifyResetRecovery)) ?? true
        manualCooldownUntil = (try? c.decode(Double.self, forKey: .manualCooldownUntil)) ?? 0
        activeUpdatedAt = try? c.decodeIfPresent(Double.self, forKey: .activeUpdatedAt)
        claudeUpdatedAt = try? c.decodeIfPresent(Double.self, forKey: .claudeUpdatedAt)
        refreshPreset = (try? c.decode(String.self, forKey: .refreshPreset)) ?? "auto"
        hasActiveSources = (try? c.decode(Bool.self, forKey: .hasActiveSources)) ?? false
    }
}

private enum MenuCacheResult {
    case loaded(Payload)
    case busy
    case failed
}

private func cachedPayloadForMenuBackground(worker: ReportWorker, scriptPath: String,
                                            allowSingleShotWhenBusy: Bool = true) -> MenuCacheResult {
    let cmd = Data(#"{"cmd":"cached"}"#.utf8)
    let outcome = worker.tryRequestUnlessBusy(cmd, timeout: 2)
    if outcome.busy {
        if !allowSingleShotWhenBusy { return .busy }
    } else if let data = outcome.data,
              let decoded = try? JSONDecoder().decode(Payload.self, from: data) {
        return .loaded(decoded)
    }
    guard let out = ProcessRunner.run(executable: scriptPath, arguments: ["--json", "--cached"], timeout: 5),
          out.status == 0,
          let decoded = try? JSONDecoder().decode(Payload.self, from: out.data) else {
        return .failed
    }
    return .loaded(decoded)
}

private func loadCachedPayloadForMenu(worker: ReportWorker, scriptPath: String,
                                      allowSingleShotWhenBusy: Bool = true,
                                      completionQueue: DispatchQueue = .main,
                                      completion: @escaping (MenuCacheResult) -> Void) {
    DispatchQueue.global(qos: .utility).async {
        let cached = cachedPayloadForMenuBackground(worker: worker, scriptPath: scriptPath,
                                                    allowSingleShotWhenBusy: allowSingleShotWhenBusy)
        completionQueue.async { completion(cached) }
    }
}

private struct PendingRefreshState {
    private(set) var pending = false
    private(set) var manual = false
    private(set) var check = false

    mutating func request(manual: Bool, recover: Bool) {
        pending = true
        self.manual = self.manual || manual
        check = check || recover
    }

    mutating func take() -> (manual: Bool, recover: Bool)? {
        guard pending else { return nil }
        let next = (manual, check)
        pending = false
        manual = false
        check = false
        return next
    }
}

private final class RefreshRunner {
    private let worker: ReportWorker
    private let script: String
    private let requestTimeout: TimeInterval
    private let cacheTimeout: TimeInterval
    private let fetchProcessLock = NSLock()
    private var activeFetchProcess: ProcessRunner.Handle?
    private var isTerminating = false

    init(worker: ReportWorker, scriptPath: String, requestTimeout: TimeInterval = refreshVerifyBudget, cacheTimeout: TimeInterval = 8) {
        self.worker = worker
        self.script = scriptPath
        self.requestTimeout = requestTimeout
        self.cacheTimeout = cacheTimeout
    }

    var isIdle: Bool {
        fetchProcessLock.lock()
        defer { fetchProcessLock.unlock() }
        return activeFetchProcess == nil
    }

    func run(manual: Bool, path: String, recover: Bool) -> Payload? {
        guard let cmd = try? JSONSerialization.data(withJSONObject: [
            "cmd": "refresh", "manual": manual, "codexPermit": path, "recoverCodex": recover
        ]) else { return nil }
        let response = worker.request(cmd, timeout: requestTimeout)
        if let data = response, let decoded = try? JSONDecoder().decode(Payload.self, from: data) {
            return decoded
        }
        if worker.isTerminated { return nil }
        if worker.didSendLastRequest || worker.didTimeOut {
            // 请求已经写出：EOF、坏包、超时或快源失败后的慢源挂起都只读缓存，绝不重发刷新。
            return cachedOnly()
        }
        return runSingleShot(manual: manual, path: path)
    }

    private func cachedOnly() -> Payload? {
        if worker.isTerminated { return nil }
        if !worker.didTimeOut {
            let cmd = Data(#"{"cmd":"cached"}"#.utf8)
            if let data = worker.request(cmd, timeout: cacheTimeout),
               let decoded = try? JSONDecoder().decode(Payload.self, from: data) {
                return decoded
            }
        }
        guard let out = ProcessRunner.run(executable: script, arguments: ["--json", "--cached"], timeout: cacheTimeout),
              out.status == 0 else { return nil }
        return try? JSONDecoder().decode(Payload.self, from: out.data)
    }

    private func runSingleShot(manual: Bool, path: String) -> Payload? {
        if !path.isEmpty, !FileManager.default.fileExists(atPath: path) { return nil }
        var args = ["--json"]
        if manual { args.append("--manual") }
        if !path.isEmpty { args.append(contentsOf: ["--permit", path]) }

        fetchProcessLock.lock()
        if isTerminating {
            fetchProcessLock.unlock()
            return nil
        }
        guard let handle = ProcessRunner.launch(executable: script, arguments: args) else {
            fetchProcessLock.unlock()
            return nil
        }
        activeFetchProcess = handle
        fetchProcessLock.unlock()
        defer {
            fetchProcessLock.lock()
            if activeFetchProcess === handle { activeFetchProcess = nil }
            fetchProcessLock.unlock()
        }
        guard let output = handle.wait(timeout: requestTimeout) else { return nil }
        fetchProcessLock.lock()
        let terminatedDuringRun = isTerminating
        fetchProcessLock.unlock()
        guard !terminatedDuringRun, output.status == 0 else { return nil }
        return try? JSONDecoder().decode(Payload.self, from: output.data)
    }

    /// 普通路径与退出路径统一先异步撤销；返回活动句柄，由退出路径按共享截止时间等待清理。
    @discardableResult
    func terminate() -> ProcessRunner.Handle? {
        fetchProcessLock.lock()
        isTerminating = true
        let proc = activeFetchProcess
        activeFetchProcess = nil
        fetchProcessLock.unlock()
        proc?.cancel()
        return proc
    }
}

/// 两类验证（凭据校验与 Antigravity 真实校验）共用的许可与进程组生命周期。
private final class VerificationSession {
    let permitURL: URL
    private let lock = NSLock()
    private var handle: ProcessRunner.Handle?
    private var cancelled = false
    private var finished = false

    init() throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        guard FileManager.default.createFile(atPath: url.path, contents: nil) else {
            throw CocoaError(.fileWriteUnknown)
        }
        permitURL = url
    }

    deinit {
        try? FileManager.default.removeItem(at: permitURL)
    }

    var isCancelled: Bool {
        lock.lock()
        defer { lock.unlock() }
        return cancelled
    }

    /// 后台进程启动后登记；若撤销已发生则立即回收该进程组。
    func register(_ handle: ProcessRunner.Handle) -> Bool {
        lock.lock()
        if cancelled || finished {
            lock.unlock()
            return false
        }
        self.handle = handle
        lock.unlock()
        return true
    }

    /// 登记后台验证进程；注册失败（已撤销/已结束）时撤销并等待回收整个进程组。
    func adopt(_ handle: ProcessRunner.Handle) -> Bool {
        if register(handle) { return true }
        handle.cancel()
        _ = handle.wait(timeout: 2)
        return false
    }

    /// 锁屏/睡眠/离线/退出时统一撤销：先删除许可，再异步启动整个子进程组清理。
    func cancel() {
        lock.lock()
        cancelled = true
        let active = handle
        lock.unlock()
        try? FileManager.default.removeItem(at: permitURL)
        active?.cancel()
    }

    func currentHandle() -> ProcessRunner.Handle? {
        lock.lock()
        defer { lock.unlock() }
        return handle
    }

    /// 退出清理：许可已由 revoke 撤销，按共享单调截止时间等待已取消的活动进程组回收。
    @discardableResult
    func waitForCleanup(until deadline: TimeInterval) -> Bool {
        guard let active = currentHandle() else { return true }
        active.cancel()
        return active.waitForCleanup(until: deadline)
    }

    /// 等待结束后清理许可文件，并返回是否在途中被撤销。
    func finish() -> Bool {
        lock.lock()
        finished = true
        let wasCancelled = cancelled
        lock.unlock()
        try? FileManager.default.removeItem(at: permitURL)
        return wasCancelled
    }
}

/// 主线程采纳结果前统一复查：finish 之后被撤销、恢复后再回调时也不写入结果。
private func verificationResultAllowed(_ session: VerificationSession, wasCancelled: Bool, gate: SessionGate) -> Bool {
    !wasCancelled && !session.isCancelled && gate.allowed
}

/// 只有从未把验证帧发给 worker 时才允许回退单次进程；已写出遇到 EOF/超时不得重发。
private func verificationFallbackAllowed(session: VerificationSession, worker: ReportWorker) -> Bool {
    !session.isCancelled && !worker.didSendLastRequest && !worker.isTerminated
}

// MARK: - 颜色、字体与菜单行自绘视图

private var isDarkAppearance: Bool {
    NSApp.effectiveAppearance.bestMatch(from: [.aqua, .darkAqua]) == .darkAqua
}

struct FooterSegment: Equatable {
    let text: String
    let tone: String?
}

struct FooterLine: Equatable {
    let segments: [FooterSegment]
    let actionable: Bool

    var text: String { segments.map(\.text).joined() }
}

enum FooterFormatter {
    static let leadingInset: Double = 16.5
    static let trailingInset: Double = 31.5
    static let panelWidth: Double = 340
    static let maxTextWidth: Double = panelWidth - leadingInset - trailingInset
    static let manualCooldownSeconds: Double = 10

    struct Input: Equatable {
        let hasActiveSources: Bool
        let activeUpdatedAt: Double?
        let claudeUpdatedAt: Double?
        let refreshPreset: String
        let isFetching: Bool
        let now: Double
        let manualCooldownUntil: Double
    }

    static func isCoolingDown(now: Double, manualCooldownUntil: Double) -> Bool {
        now < manualCooldownUntil
    }

    static func formattedTime(_ epoch: Double, now: Double) -> String {
        let date = Date(timeIntervalSince1970: epoch)
        let nowDate = Date(timeIntervalSince1970: now)
        let sameDay = Calendar.current.isDate(date, inSameDayAs: nowDate)
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.calendar = Calendar.current
        formatter.timeZone = TimeZone.current
        formatter.dateFormat = sameDay ? "HH:mm" : "MM/dd HH:mm"
        return formatter.string(from: date)
    }

    static func isSameDay(_ epoch: Double, now: Double) -> Bool {
        Calendar.current.isDate(Date(timeIntervalSince1970: epoch),
                                 inSameDayAs: Date(timeIntervalSince1970: now))
    }

    static func line(_ input: Input) -> FooterLine {
        let preset = input.refreshPreset.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let primary = input.hasActiveSources ? input.activeUpdatedAt : input.claudeUpdatedAt
        let claudeOnly = !input.hasActiveSources && input.claudeUpdatedAt != nil
        if input.isFetching {
            if let ts = primary, ts > 0 {
                let time = formattedTime(ts, now: input.now)
                let crossDay = !isSameDay(ts, now: input.now)
                let text: String
                if input.hasActiveSources {
                    if preset == "manual" {
                        text = crossDay
                            ? "仅手动 · \(time) · 正在刷新…"
                            : "仅手动 · 上次更新 \(time) · 正在刷新…"
                    } else {
                        text = "上次更新 \(time) · 正在刷新…"
                    }
                } else {
                    text = "Claude 同步于 \(time) · 正在刷新…"
                }
                return FooterLine(segments: [FooterSegment(text: text, tone: "secondary")], actionable: false)
            }
            let text = preset == "manual" ? "仅手动 · 正在刷新…" : "正在刷新…"
            return FooterLine(segments: [FooterSegment(text: text, tone: "secondary")], actionable: false)
        }
        if isCoolingDown(now: input.now, manualCooldownUntil: input.manualCooldownUntil) {
            let stamp = (primary ?? input.now)
            let time = formattedTime(stamp, now: input.now)
            return FooterLine(
                segments: [FooterSegment(text: "已是最新（\(time)） · 稍后再试", tone: "secondary")],
                actionable: false)
        }
        guard let ts = primary, ts > 0 else {
            return FooterLine(
                segments: [
                    FooterSegment(text: "暂无数据", tone: "secondary"),
                    FooterSegment(text: " · 手动刷新", tone: nil),
                ],
                actionable: true)
        }
        let time = formattedTime(ts, now: input.now)
        let crossDay = !isSameDay(ts, now: input.now)
        if input.hasActiveSources {
            let prefix: String
            if preset == "manual" {
                prefix = crossDay ? "仅手动 · \(time)" : "仅手动 · 上次更新 \(time)"
            } else {
                prefix = "上次更新 \(time)"
            }
            return FooterLine(
                segments: [
                    FooterSegment(text: prefix, tone: "secondary"),
                    FooterSegment(text: " · 手动刷新", tone: nil),
                ],
                actionable: true)
        }
        if claudeOnly {
            return FooterLine(
                segments: [
                    FooterSegment(text: "Claude 同步于 \(time)", tone: "secondary"),
                    FooterSegment(text: " · 重新读取", tone: nil),
                ],
                actionable: true)
        }
        return FooterLine(
            segments: [
                FooterSegment(text: "暂无数据", tone: "secondary"),
                FooterSegment(text: " · 手动刷新", tone: nil),
            ],
            actionable: true)
    }

    static func text(_ input: Input) -> String {
        line(input).text
    }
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
    private var statusItem: NSStatusItem?
    private let barView = QuotaBarView()
    private let worker = ReportWorker(scriptPath: scriptPath)
    private var timer: Timer?
    private var releaseTimer: Timer?
    private var payload: Payload?
    private var agyCheckResult: OnboardingGuide.AgyCheckResult?
    private var isFetching = false
    private var refreshIndicatorPending = false
    private var refreshIndicatorWorkItem: DispatchWorkItem?
    private var refreshIndicatorVisible = false
    private var refreshAttempt = 0
    private var manualCooldownUntil: TimeInterval = 0
    private var cooldownTimer: Timer?
    private lazy var refreshRunner = RefreshRunner(worker: worker, scriptPath: scriptPath)
    private var gate = SessionGate()
    private let pathMonitor = NWPathMonitor()
    private let pathMonitorQueue = DispatchQueue(label: "dev.sanjings.wane.network")
    private var networkMonitoringStarted = false
    private var permit: URL?
    private var verifySessions: [VerificationSession] = []
    private var pendingRefreshState = PendingRefreshState()
    private var isMenuOpening = false
    private var openMenu: NSMenu?
    private var updateNotice: ReleaseNotice?
    private var isCheckingRelease = false
    private var isInstallingUpdate = false
    private var releaseCompletions: [(ReleaseCheckOutcome) -> Void] = []
    private weak var tokenField: NSSecureTextField?
    private var autoStartController: AutoStartController?

    func applicationDidFinishLaunching(_ notification: Notification) {
        statusItem = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        if let button = statusItem?.button {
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

    private func revokeRefreshPermit() {
        if let permit { try? FileManager.default.removeItem(at: permit) }
        permit = nil
    }

    private func revoke() {
        if isFetching || refreshIndicatorPending || refreshIndicatorVisible {
            finishFetchingUI(rebuild: true)
        }
        revokeRefreshPermit()
        for session in verifySessions { session.cancel() }
    }

    private func startNetworkMonitoring() {
        networkMonitoringStarted = true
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

    /// 实时重读系统会话与网络状态，校准 gate.onConsole/locked/online，不直接刷新。
    private func refreshGateState() {
        gate.observe(CGSessionCopyCurrentDictionary() as? [String: Any])
        if networkMonitoringStarted {
            gate.online = (pathMonitor.currentPath.status == .satisfied)
        }
    }

    /// 启动/打开菜单时在后台读取按窗口与身份裁剪后的本地缓存，绝不阻塞主线程。
    private func applyCachedPayload(_ result: MenuCacheResult) {
        switch result {
        case .loaded(let cached):
            payload = cached
            apply(cached)
        case .busy:
            // 常驻 worker 正在执行本轮刷新，沿用当前内存展示，等本轮刷新返回后再更新已展开菜单。
            break
        case .failed:
            if payload != nil {
                // 缓存双失败时不保留旧 payload，避免复用旧数字或旧身份的值。
                payload = nil
                setContent(.error("额度 !"))
                rebuildOpenMenu()
            }
        }
    }

    private func loadCachedPayload(completion: (() -> Void)? = nil) {
        loadCachedPayloadForMenu(worker: worker, scriptPath: scriptPath,
                                 allowSingleShotWhenBusy: payload == nil,
                                 completionQueue: .main) { [weak self] result in
            guard let self else { return }
            self.applyCachedPayload(result)
            completion?()
        }
    }

    @objc private func screenLocked() { gate.locked = true; revoke() }
    @objc private func screenUnlocked() { checkSession() }
    @objc private func systemWillSleep() { gate.asleep = true; revoke() }
    @objc private func systemDidWake() {
        gate.asleep = false
        refreshGateState()
        if gate.allowed { refresh() }
    }
    @objc private func sessionResigned() { gate.onConsole = false; revoke() }
    @objc private func sessionActive() { checkSession() }

    // MARK: 数据刷新

    @objc func refresh() { refresh(manual: false) }
    private func manualCooldownBlocked(now: Double) -> Bool {
        if payload?.hasActiveSources == false { return false }
        return FooterFormatter.isCoolingDown(now: now, manualCooldownUntil: manualCooldownUntil)
    }

    @objc private func manualRefresh() {
        let now = Date().timeIntervalSince1970
        if manualCooldownBlocked(now: now) { return }
        refresh(manual: true)
    }

    private func cancelRefreshIndicatorWorkItem() {
        refreshIndicatorWorkItem?.cancel()
        refreshIndicatorWorkItem = nil
        refreshIndicatorPending = false
    }

    private func finishFetchingUI(rebuild: Bool) {
        isFetching = false
        cancelRefreshIndicatorWorkItem()
        refreshIndicatorVisible = false
        if rebuild { rebuildOpenMenu() }
    }

    private func beginRefreshIndicator(manual: Bool) {
        cancelRefreshIndicatorWorkItem()
        if manual {
            refreshIndicatorVisible = true
            rebuildOpenMenu()
            return
        }
        refreshIndicatorPending = true
        let attempt = refreshAttempt
        let work = DispatchWorkItem { [weak self] in
            guard let self, self.isFetching, self.refreshAttempt == attempt, self.refreshIndicatorPending else { return }
            self.refreshIndicatorPending = false
            self.refreshIndicatorWorkItem = nil
            self.refreshIndicatorVisible = true
            self.rebuildOpenMenu()
        }
        refreshIndicatorWorkItem = work
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.15, execute: work)
    }

    private func scheduleCooldownTimer() {
        cooldownTimer?.invalidate()
        cooldownTimer = nil
        let remaining = manualCooldownUntil - Date().timeIntervalSince1970
        guard remaining > 0 else { return }
        let timer = Timer(timeInterval: max(0.05, remaining + 0.05), repeats: false) { [weak self] _ in
            guard let self else { return }
            self.cooldownTimer = nil
            let until = max(self.manualCooldownUntil, self.payload?.manualCooldownUntil ?? 0)
            if Date().timeIntervalSince1970 < until {
                self.scheduleCooldownTimer()
                return
            }
            self.rebuildOpenMenu()
        }
        RunLoop.main.add(timer, forMode: .common)
        cooldownTimer = timer
    }

    private func adoptManualCooldown(_ until: Double) {
        let now = Date().timeIntervalSince1970
        if until > now && until > manualCooldownUntil {
            manualCooldownUntil = until
            scheduleCooldownTimer()
        }
    }

    fileprivate func footerLine(for payload: Payload) -> FooterLine {
        FooterFormatter.line(FooterFormatter.Input(
            hasActiveSources: payload.hasActiveSources,
            activeUpdatedAt: payload.activeUpdatedAt,
            claudeUpdatedAt: payload.claudeUpdatedAt,
            refreshPreset: payload.refreshPreset,
            isFetching: refreshIndicatorVisible,
            now: Date().timeIntervalSince1970,
            manualCooldownUntil: max(manualCooldownUntil, payload.manualCooldownUntil)))
    }

    private func refresh(manual: Bool, recover: Bool = false) {
        if manual {
            let now = Date().timeIntervalSince1970
            if manualCooldownBlocked(now: now) { return }
        }
        if !gate.allowed {
            if manual && gate.asleep { gate.asleep = false }
            refreshGateState()
        }
        guard gate.allowed else {
            SettingsWindowController.updateCodex(payload?.codexStatus)
            finishFetchingUI(rebuild: true)
            // 离线/暂停期间不发网络请求，但仍按当前时间与身份重新裁剪本地缓存，
            // 让菜单栏和已展开菜单按窗口到期隐藏旧值。
            loadCachedPayload()
            return
        }
        guard !isFetching else {
            pendingRefreshState.request(manual: manual, recover: recover)
            return
        }
        let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        permit = FileManager.default.createFile(atPath: url.path, contents: nil) ? url : nil
        let path = permit?.path ?? ""
        isFetching = true
        refreshAttempt += 1
        let attempt = refreshAttempt
        beginRefreshIndicator(manual: manual)
        let requestPermit = url
        DispatchQueue.global(qos: .utility).async { [weak self] in
            guard let self else { return }
            let result = self.refreshRunner.run(manual: manual, path: path, recover: recover)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                if self.refreshAttempt != attempt {
                    if self.permit != requestPermit {
                        try? FileManager.default.removeItem(at: requestPermit)
                    }
                    return
                }
                self.revokeRefreshPermit()
                self.isFetching = false
                self.cancelRefreshIndicatorWorkItem()
                self.refreshIndicatorVisible = false
                if !self.pendingRefreshState.check {
                    SettingsWindowController.updateCodex(result?.codexStatus ?? self.payload?.codexStatus)
                }
                if let result {
                    self.payload = result
                    self.apply(result)
                } else {
                    self.payload = nil
                    self.setContent(.error("额度 !"))
                }
                self.rebuildOpenMenu()
                if let next = self.pendingRefreshState.take() {
                    self.refresh(manual: next.manual, recover: next.recover)
                }
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) {
        // 先统一异步撤销全部句柄，再按同一个单调截止时间等待，不按句柄重复累加预算。
        let deadline = ProcessRunner.monotonicDeadline(after: 3.0)
        revoke()
        pathMonitor.cancel()
        let refreshHandle = refreshRunner.terminate()
        var handles: [ProcessRunner.Handle] = []
        if let refreshHandle { handles.append(refreshHandle) }
        for session in verifySessions {
            if let handle = session.currentHandle() { handles.append(handle) }
        }
        _ = ProcessRunner.waitForCleanup(of: handles, until: deadline)
        worker.shutdown()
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
        if !menu.items.isEmpty && !menu.items.last!.isSeparatorItem { menu.addItem(.separator()) }
        let usage = NSMenuItem(title: "用量面板", action: nil, keyEquivalent: "")
        let pages = NSMenu()
        pages.autoenablesItems = false
        let links: [SettingsFormLayout.SourceID: (String, String)] = [
            .codex: ("ChatGPT", "https://chatgpt.com/settings/usage"),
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
                    self.configureCredential(Self.spec(for: kind), service: svc, completion: done)
                },
                codexStatus: self?.payload?.codexStatus,
                recheck: { [weak self] in self?.refresh(manual: false, recover: true) },
                environmentStatus: { [weak self] source in
                    switch source {
                    case .codex: return self?.payload?.codexStatus == "正常" ? .configured : .missing
                    case .claude:
                        return (self?.claudeStatusLineStatus().enabled == true) ? .configured : .missing
                    case .agy:
                        return OnboardingGuide.agyEnvironmentStatus(
                            installed: OnboardingGuide.Environment.configured(source),
                            result: self?.agyCheckResult)
                    default: return .missing
                    }
                },
                onVerifyAgy: { [weak self] done in
                    guard let self else { done(.failed("")); return }
                    self.verifyAgy(completion: done)
                },
                claudeStatusLineStatus: { [weak self] in
                    self?.claudeStatusLineStatus() ?? SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: nil)
                },
                onToggleClaudeStatusLine: { [weak self] enable, done in
                    guard let self else {
                        done(SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: "当前不可用"))
                        return
                    }
                    self.toggleClaudeStatusLine(enable: enable, completion: done)
                },
                onDeleteClaudeKeychain: { [weak self] service, done in
                    guard let self else { done(false, "当前不可用"); return }
                    self.deleteKeychainSecret(service: service, completion: done)
                },
                onQuit: { NSApp.terminate(nil) },
                isInstallingUpdate: { [weak self] in self?.isInstallingUpdate ?? false },
                autoStartPresentation: { [weak self] in self?.autoStartControllerForUI().currentPresentation() ?? .statusOnly(.notFound) },
                onAutoStartChange: { [weak self] on in self?.autoStartControllerForUI().setEnabled(on).presentation ?? .statusOnly(.notFound) })
        }
    }

    private func apply(_ payload: Payload) {
        adoptManualCooldown(payload.manualCooldownUntil)
        setContent(.columns(payload.columns.map { QuotaColumn(label: $0.label, value: $0.value) }))
        QuotaNotifier.deliver(
            alerts: payload.alerts,
            enabled: payload.notificationsEnabled,
            scriptPath: scriptPath,
            windows: payload.notifyWindows,
            resetRecovery: payload.notifyResetRecovery,
            planner: { [weak self] data in self?.worker.tryRequest(data, timeout: 8) })
        rebuildOpenMenu()
    }

    private func configureMenu(_ menu: NSMenu, payload: Payload?) {
        menu.removeAllItems()
        menu.autoenablesItems = false
        if let payload {
            Self.populateMenu(menu, payload: payload, target: self)
        }
        addReleaseNotice(to: menu)
        addSettingsItem(to: menu)
    }

    /// 菜单已展开期间，刷新或离线窗口到期后同步更新其内容。
    private func rebuildOpenMenu() {
        guard let menu = openMenu else { return }
        configureMenu(menu, payload: payload)
        menu.update()
    }

    private func setContent(_ content: QuotaBarContent) {
        barView.content = content
        statusItem?.length = barView.intrinsicContentSize.width
        barView.syncFrameToWindow()
    }

    @objc private func handleClick() {
        guard !isMenuOpening else { return }
        isMenuOpening = true
        loadCachedPayloadForMenu(worker: worker, scriptPath: scriptPath,
                                 allowSingleShotWhenBusy: payload == nil,
                                 completionQueue: .main) { [weak self] result in
            guard let self else { return }
            self.applyCachedPayload(result)
            let menu = NSMenu()
            menu.autoenablesItems = false
            self.configureMenu(menu, payload: self.payload)
            self.statusItem?.menu = menu
            self.openMenu = menu
            if self.gate.asleep { self.gate.asleep = false }
            self.refreshGateState()
            if self.gate.allowed { self.refresh() }
            self.statusItem?.button?.performClick(nil)
            self.openMenu = nil
            self.statusItem?.menu = nil
            self.isMenuOpening = false
        }
    }

    private static func buildMenu(_ payload: Payload, target: QuotaBarApp) -> NSMenu {
        let menu = NSMenu()
        menu.autoenablesItems = false
        populateMenu(menu, payload: payload, target: target)
        return menu
    }

    private static func populateMenu(_ menu: NSMenu, payload: Payload, target: QuotaBarApp) {
        let defaultColor = NSColor(white: isDarkAppearance ? 0.96 : 0.04, alpha: 1)

        for entry in payload.menu {
            if entry.kind == "sep" { menu.addItem(.separator()); continue }
            let item = NSMenuItem()
            let footer = entry.footerRole == "refresh" ? target.footerLine(for: payload) : nil
            let actionable = footer?.actionable ?? (entry.href != nil || entry.refresh == true || entry.action != nil)
            var pStyle: NSMutableParagraphStyle?
            if entry.tabs != nil || entry.tabsRight != nil {
                let s = NSMutableParagraphStyle()
                s.tabStops = (entry.tabs ?? []).map { NSTextTab(textAlignment: .left, location: CGFloat($0)) }
                    + (entry.tabsRight ?? []).map { NSTextTab(textAlignment: .right, location: CGFloat($0)) }
                pStyle = s
            }
            let text = NSMutableAttributedString()
            let pieces: [(String, SegmentEntry?, String?, String?)]
            if let footer {
                pieces = footer.segments.map { ($0.text, nil, $0.tone, nil) }
            } else {
                pieces = entry.segments?.map { ($0.text, $0, $0.tone, $0.color) }
                    ?? entry.title.map { [($0, nil, entry.tone, entry.color)] } ?? []
            }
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
                if actionable {
                    item.target = target; item.action = #selector(manualRefresh)
                }
            } else if let action = entry.action {
                item.target = target
                switch action {
                case "configure-cursor-token": item.action = #selector(configureCursorToken)
                case "configure-deepseek-key": item.action = #selector(configureDeepSeekKey(_:)); item.representedObject = entry.service
                case "open-settings": item.action = #selector(openSettingsFromMenu(_:)); item.representedObject = entry.source
                default: break
                }
            }
            item.isEnabled = item.action != nil
            if entry.kind == "sub" { item.indentationLevel = 1 }
            menu.addItem(item)
        }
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
    private struct ClaudeStatusLineWire: Decodable {
        let ok: Bool?
        let enabled: Bool?
        let externalModified: Bool?
        let error: String?
    }

    private func decodeClaudeStatusLine(_ data: Data?) -> SettingsFormLayout.ClaudeStatusLineState {
        guard let data, let wire = try? JSONDecoder().decode(ClaudeStatusLineWire.self, from: data) else {
            return SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: "无法读取 statusLine 状态")
        }
        return SettingsFormLayout.ClaudeStatusLineState(
            enabled: wire.enabled ?? false,
            externalModified: wire.externalModified ?? false,
            error: wire.error)
    }

    private func claudeStatusLineStatus() -> SettingsFormLayout.ClaudeStatusLineState {
        let out = ProcessRunner.run(executable: scriptPath, arguments: ["--claude-statusline", "status"], timeout: 5)
        guard let out else {
            return SettingsFormLayout.ClaudeStatusLineState(enabled: false, externalModified: false, error: nil)
        }
        return decodeClaudeStatusLine(out.data)
    }

    private func toggleClaudeStatusLine(enable: Bool, completion: @escaping (SettingsFormLayout.ClaudeStatusLineState) -> Void) {
        let script = scriptPath
        let action = enable ? "enable" : "disable"
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let out = ProcessRunner.run(executable: script, arguments: ["--claude-statusline", action], timeout: 10)
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                completion(self.decodeClaudeStatusLine(out?.data))
            }
        }
    }

    private func deleteKeychainSecret(service: String, completion: @escaping (Bool, String?) -> Void) {
        DispatchQueue.global(qos: .utility).async {
            let out = ProcessRunner.run(
                executable: "/usr/bin/security",
                arguments: ["delete-generic-password", "-s", service],
                timeout: 5)
            DispatchQueue.main.async {
                guard let out else {
                    completion(false, "移除旧密钥失败")
                    return
                }
                if out.status == 0 {
                    completion(true, nil)
                } else {
                    completion(false, "移除旧密钥失败")
                }
            }
        }
    }
    private struct CredentialSpec {
        let kind: SettingsFormLayout.CredentialKind
        let title: String; let hint: String; let placeholder: String
        let service: String; let verifyFlag: String; let noun: String
    }

    private static func spec(for kind: SettingsFormLayout.CredentialKind) -> CredentialSpec {
        switch kind {
        case .claude:
            // 旧 sessionKey 配置入口已下线；仅保留手动清理，不应再触发配置流程
            fatalError("legacy claude sessionKey config removed")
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
        case .commandcode:
            return CredentialSpec(
                kind: .commandcode, title: "配置 Command Code 密钥",
                hint: "① 浏览器打开 https://commandcode.ai 并登录\n② 进入 Studio → API Keys 创建 API Key\n③ 复制 API Key 粘贴到下面\n\n密钥只写入本机 Keychain，不保存明文，也不读取命令行登录文件。",
                placeholder: "API Key",
                service: kind.defaultService, verifyFlag: "--verify-commandcode-key", noun: "密钥")
        }
    }

    @objc private func configureCursorToken() {
        configureCredential(Self.spec(for: .cursor), service: Self.spec(for: .cursor).service) { _ in }
    }
    @objc private func configureDeepSeekKey(_ sender: NSMenuItem) {
        let s = Self.spec(for: .deepseek)
        configureCredential(s, service: (sender.representedObject as? String) ?? s.service) { _ in }
    }
    private func credentialStatus(for kind: SettingsFormLayout.CredentialKind, service: String) -> SettingsFormLayout.CredentialStatus {
        if let entry = payload?.credentials?[kind.rawValue], entry.service == service,
           let parsed = SettingsFormLayout.CredentialStatus(wireValue: entry.status) {
            return parsed
        }
        return ProcessRunner.run(executable: "/usr/bin/security", arguments: ["find-generic-password", "-s", service], timeout: 5)?.status == 0
            ? .configured : .missing
    }

    private func configureCredential(_ spec: CredentialSpec, service: String,
                                     completion: @escaping (Bool) -> Void) {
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
        guard alert.runModal() == .alertFirstButtonReturn else {
            completion(false)
            return
        }

        let secret = Self.normalizeToken(field.stringValue)
        guard !secret.isEmpty else {
            showMessage("没有输入内容", "请粘贴\(spec.noun)后重试。", style: .warning)
            completion(false)
            return
        }
        guard gate.allowed else {
            showMessage("\(spec.noun)校验失败", "已暂停：锁屏、睡眠或离线期间不验证", style: .warning)
            completion(false)
            return
        }
        let session: VerificationSession
        do {
            session = try VerificationSession()
        } catch {
            showMessage("\(spec.noun)校验失败", "无法创建验证许可", style: .warning)
            completion(false)
            return
        }
        verifySessions.append(session)
        let script = scriptPath
        let args = [spec.verifyFlag, "--permit", session.permitURL.path]
        let input = Data(secret.utf8)
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let handle: ProcessRunner.Handle? = session.isCancelled
                ? nil
                : ProcessRunner.launch(executable: script, arguments: args, stdin: input)
            var registered = false
            if let handle {
                registered = session.adopt(handle)
            }
            let output = registered
                ? handle?.wait(timeout: refreshVerifyBudget, cancelled: { session.isCancelled })
                : nil
            let wasCancelled = session.finish()
            var result: VerifyResult?
            if registered, !wasCancelled, let output, output.status == 0 {
                result = try? JSONDecoder().decode(VerifyResult.self, from: output.data)
            }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.verifySessions.removeAll { $0 === session }
                // 途中锁屏/睡眠/离线/退出，或 finish 后撤权又恢复再回调：丢弃迟到结果，不写入 Keychain。
                guard verificationResultAllowed(session, wasCancelled: wasCancelled, gate: self.gate) else {
                    completion(false)
                    return
                }
                guard let result else {
                    self.showMessage("\(spec.noun)校验失败", "脚本返回了无法解析的结果", style: .warning)
                    completion(false)
                    return
                }
                guard result.ok else {
                    self.showMessage("\(spec.noun)校验失败", result.error ?? "未知错误", style: .warning)
                    completion(false)
                    return
                }
                if let writeErr = self.writeToKeychain(secret, service: service) {
                    self.showMessage("写入 Keychain 失败", writeErr, style: .critical)
                    completion(false)
                    return
                }
                if spec.kind == .commandcode { self.enableCommandCodeDetail() }
                self.showMessage("配置成功", result.summary ?? "已保存。")
                completion(true)
                // 验证成功已写入同身份有效缓存，随后自动刷新只补到期项。
                self.refresh()
            }
        }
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

    /// Antigravity 的真实重新验证：必须实际跑通 usage 查询，仅发现本机装有 agy 不算成功。
    /// 优先走常驻 worker 同上下文验证，随后自动刷新复用本次结果；worker 不可用时再走单次进程。
    private func verifyAgy(completion: @escaping (OnboardingGuide.AgyCheckResult) -> Void) {
        guard gate.allowed else {
            completion(.paused("已暂停：锁屏、睡眠或离线期间不验证"))
            return
        }
        let session: VerificationSession
        do {
            session = try VerificationSession()
        } catch {
            completion(.failed("脚本返回了无法解析的结果"))
            return
        }
        guard let request = try? JSONSerialization.data(withJSONObject: [
            "cmd": "verify", "kind": "agy", "secret": "", "permit": session.permitURL.path
        ]) else {
            completion(.failed("脚本返回了无法解析的结果"))
            return
        }
        verifySessions.append(session)
        let worker = self.worker
        let script = scriptPath
        DispatchQueue.global(qos: .utility).async { [weak self] in
            let outcome = worker.tryRequestUnlessBusy(request, timeout: refreshVerifyBudget)
            var parsed: VerifyResult?
            var busy = false
            if outcome.busy {
                busy = true
            } else if let data = outcome.data {
                parsed = try? JSONDecoder().decode(VerifyResult.self, from: data)
            } else if verificationFallbackAllowed(session: session, worker: worker) {
                let handle: ProcessRunner.Handle? = session.isCancelled
                    ? nil
                    : ProcessRunner.launch(executable: script, arguments: ["--verify-agy", "--permit", session.permitURL.path])
                if let handle, session.adopt(handle) {
                    let output = handle.wait(timeout: refreshVerifyBudget, cancelled: { session.isCancelled })
                    if let output, output.status == 0 {
                        parsed = try? JSONDecoder().decode(VerifyResult.self, from: output.data)
                    }
                }
            }
            let wasCancelled = session.finish()
            var result: OnboardingGuide.AgyCheckResult = .failed("脚本返回了无法解析的结果")
            if wasCancelled {
                result = .paused("已暂停：锁屏、睡眠或离线期间不验证")
            } else if busy {
                result = OnboardingGuide.agyCheckResult(ok: false, error: "正在刷新，请稍后重试")
            } else if let parsed {
                result = OnboardingGuide.agyCheckResult(ok: parsed.ok, error: parsed.error)
            }
            DispatchQueue.main.async { [weak self] in
                guard let self else { return }
                self.verifySessions.removeAll { $0 === session }
                // 途中撤权、finish 后撤权恢复再回调：丢弃迟到结果，不更新验证状态。
                guard verificationResultAllowed(session, wasCancelled: wasCancelled, gate: self.gate) else {
                    completion(.paused("已暂停：锁屏、睡眠或离线期间不验证"))
                    return
                }
                switch result {
                case .success, .notLoggedIn, .notInstalled, .failed:
                    self.agyCheckResult = result
                case .paused, .rateLimited:
                    break
                }
                completion(result)
                if result.isSuccess { self.refresh() }
            }
        }
    }

    /// 与 Python normalize_token 严格一致。
    private static func normalizeToken(_ raw: String) -> String {
        func stripQuotes(_ s: String) -> String {
            var t = s.trimmingCharacters(in: .whitespacesAndNewlines)
            while t.count >= 2, let f = t.first, (f == "\"" || f == "'") && t.last == f {
                t = String(t.dropFirst().dropLast()).trimmingCharacters(in: .whitespacesAndNewlines)
            }
            return t.trimmingCharacters(in: CharacterSet(charactersIn: "\"'"))
        }
        var text = stripQuotes(raw)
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

#if WORKER_SELFTEST
struct WorkerSelfTestFailure: Error { let message: String }
func require(_ condition: Bool, _ message: String = "") throws {
    if !condition { throw WorkerSelfTestFailure(message: message) }
}
fileprivate extension QuotaBarApp {
    static func selfTestDecodePayload(_ json: String) -> Payload? {
        guard let data = json.data(using: .utf8) else { return nil }
        return try? JSONDecoder().decode(Payload.self, from: data)
    }

    func selfTestSetup() {
        // 测试环境不创建真实 NSStatusItem，避免在系统设置「菜单栏」里留下 worker-test 条目。
        _ = NSApplication.shared
    }

    var selfTestPayloadValue: Payload? { payload }
    var selfTestBarContent: QuotaBarContent { barView.content }

    func selfTestOpenMenu(with payload: Payload) -> NSMenu {
        self.payload = payload
        let menu = NSMenu()
        configureMenu(menu, payload: payload)
        statusItem?.menu = menu
        openMenu = menu
        return menu
    }

    func selfTestOpenMenuValue() -> NSMenu? { openMenu }
    func selfTestApplyCached(_ cached: Payload?) { applyCachedPayload(cached.map(MenuCacheResult.loaded) ?? .failed) }
    func selfTestApplyCachedResult(_ result: MenuCacheResult) { applyCachedPayload(result) }

    static func selfTestMenuTexts(_ menu: NSMenu) -> String {
        menu.items.map { item in
            let attributed = item.attributedTitle?.string ?? ""
            return attributed.isEmpty ? item.title : attributed
        }.joined(separator: "\n")
    }

    func selfTestShutdown() { worker.shutdown() }

    func selfTestRefreshGateState() { refreshGateState() }
    var selfTestGateAllowed: Bool { gate.allowed }
    var selfTestGateAsleep: Bool { get { gate.asleep } set { gate.asleep = newValue } }
    var selfTestIsFetching: Bool { isFetching }
    var selfTestRefreshIndicatorVisible: Bool { refreshIndicatorVisible }
    func selfTestForceGateAllowed() {
        gate.onConsole = true; gate.locked = false; gate.asleep = false; gate.online = true
    }
    func selfTestSetRefreshRunner(workerScript: String) {
        refreshRunner = RefreshRunner(
            worker: ReportWorker(scriptPath: workerScript), scriptPath: workerScript,
            requestTimeout: 1, cacheTimeout: 1)
    }
    func selfTestManualRefresh() { manualRefresh() }
    func selfTestSetRefreshIndicatorVisible(_ visible: Bool) {
        refreshIndicatorVisible = visible
        rebuildOpenMenu()
    }
    func selfTestSetManualCooldownUntil(_ until: TimeInterval) {
        manualCooldownUntil = until
        scheduleCooldownTimer()
        rebuildOpenMenu()
    }
    var selfTestManualCooldownUntilValue: TimeInterval { manualCooldownUntil }

    func selfTestStartExitCleanup(script: String, missingWorker: String, permitURL: URL, pidFile: String,
                                  extraVerify: [(String, String)] = []) {
        refreshRunner = RefreshRunner(worker: ReportWorker(scriptPath: missingWorker),
                                      scriptPath: script, requestTimeout: 1, cacheTimeout: 1)
        permit = permitURL
        let activeRunner = refreshRunner
        DispatchQueue.global().async {
            _ = activeRunner.run(manual: false, path: permitURL.path, recover: false)
        }
        for (verifyScript, verifyPidFile) in extraVerify {
            guard let handle = ProcessRunner.launch(executable: verifyScript, arguments: [verifyPidFile]),
                  let session = try? VerificationSession(), session.register(handle) else {
                fputs("exit cleanup verify fixture failed to launch\n", stderr); exit(1)
            }
            verifySessions.append(session)
        }
        let deadline = Date().addingTimeInterval(3)
        while Date() < deadline && !FileManager.default.fileExists(atPath: pidFile) {
            Thread.sleep(forTimeInterval: 0.01)
        }
        for (_, verifyPidFile) in extraVerify {
            let verifyDeadline = Date().addingTimeInterval(3)
            while Date() < verifyDeadline && !FileManager.default.fileExists(atPath: verifyPidFile) {
                Thread.sleep(forTimeInterval: 0.01)
            }
        }
    }
}
#endif

// MARK: - 入口

#if PREVIEW
PreviewMain.run()
#elseif WORKER_SELFTEST
// 离屏自测 ReportWorker：中断退出、读超时、SIGPIPE 防崩溃、tryRequest 非阻塞。
signal(SIGPIPE, SIG_IGN)
if ProcessInfo.processInfo.environment["WANE_EXIT_CLEANUP_HOST"] == "1" {
    let env = ProcessInfo.processInfo.environment
    let script = env["WANE_EXIT_CLEANUP_SCRIPT"] ?? ""
    let missingWorker = env["WANE_EXIT_CLEANUP_WORKER"] ?? ""
    let permit = env["WANE_EXIT_CLEANUP_PERMIT"] ?? ""
    let pidFile = env["WANE_EXIT_CLEANUP_PIDFILE"] ?? ""
    let extraScript = env["WANE_EXIT_CLEANUP_VERIFY_SCRIPT"] ?? ""
    let extraPids = [env["WANE_EXIT_CLEANUP_VERIFY_PID1"] ?? "", env["WANE_EXIT_CLEANUP_VERIFY_PID2"] ?? ""]
        .filter { !$0.isEmpty }
    var extraVerify: [(String, String)] = []
    if !extraScript.isEmpty {
        for extraPid in extraPids { extraVerify.append((extraScript, extraPid)) }
    }
    _ = NSApplication.shared
    let hostApp = QuotaBarApp()
    hostApp.selfTestStartExitCleanup(script: script, missingWorker: missingWorker,
                                     permitURL: URL(fileURLWithPath: permit), pidFile: pidFile,
                                     extraVerify: extraVerify)
    // 调用宿主真实退出入口：先统一异步撤销全部句柄，再按共享单调截止时间等待，随后进程真正退出。
    hostApp.applicationWillTerminate(Notification(name: NSApplication.willTerminateNotification))
    exit(0)
}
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
    try require(!gate.allowed)
    // Independent fixture from CGSession.h, not the SDK symbol's spelling.
    let unlocked = ["kCGSSessionOnConsoleKey": true]
    gate.observe(unlocked)
    try require(gate.allowed)
    gate.observe(["kCGSSessionOnConsoleKey": false])
    try require(!gate.allowed)
    gate.observe(["kCGSSessionOnConsoleKey": true, "CGSSessionScreenIsLocked": true])
    try require(!gate.allowed)
    gate.asleep = true
    gate.asleep = false
    try require(!gate.allowed)
    gate.observe(unlocked)
    try require(gate.allowed)
    gate.asleep = true
    try require(!gate.allowed)
    gate.asleep = false
    gate.online = false
    try require(!gate.allowed)
    gate.online = true
    try require(gate.allowed)
    try require(MenuDetailLayout.meterOrigin(percentRight: nil) + MenuDetailLayout.defaultMeterPoints
        + MenuRowMetrics.leadingInset + MenuRowMetrics.trailingInset == 340)

    // 18b. v0.5.3 底部刷新行 5 类单行态与 340pt / 31.5pt 宽度预算。
    func localEpoch(_ year: Int, _ month: Int, _ day: Int, _ hour: Int, _ minute: Int) -> Double {
        var components = DateComponents()
        components.year = year; components.month = month; components.day = day
        components.hour = hour; components.minute = minute
        components.timeZone = TimeZone.current
        return Calendar.current.date(from: components)?.timeIntervalSince1970 ?? 0
    }
    let todayNow = localEpoch(2027, 1, 2, 12, 0)
    let todayTime = localEpoch(2027, 1, 2, 9, 41)
    let yesterdayTime = localEpoch(2027, 1, 1, 23, 40)
    func footerInput(
        active: Double?, hasActive: Bool = true, claude: Double? = nil,
        preset: String = "auto", fetching: Bool = false, cooldown: Double = 0
    ) -> FooterFormatter.Input {
        FooterFormatter.Input(
            hasActiveSources: hasActive, activeUpdatedAt: active, claudeUpdatedAt: claude,
            refreshPreset: preset, isFetching: fetching, now: todayNow, manualCooldownUntil: cooldown)
    }
    let footerCases: [(String, FooterLine, String, Bool)] = [
        ("normal", FooterFormatter.line(footerInput(active: todayTime)),
         "上次更新 09:41 · 手动刷新", true),
        ("crossday", FooterFormatter.line(footerInput(active: yesterdayTime)),
         "上次更新 01/01 23:40 · 手动刷新", true),
        ("manual", FooterFormatter.line(footerInput(active: todayTime, preset: "manual")),
         "仅手动 · 上次更新 09:41 · 手动刷新", true),
        ("manual-crossday", FooterFormatter.line(footerInput(active: yesterdayTime, preset: "manual")),
         "仅手动 · 01/01 23:40 · 手动刷新", true),
        ("first-launch-refreshing", FooterFormatter.line(footerInput(active: nil, fetching: true)),
         "正在刷新…", false),
        ("manual-refreshing", FooterFormatter.line(footerInput(active: todayTime, preset: "manual", fetching: true)),
         "仅手动 · 上次更新 09:41 · 正在刷新…", false),
        ("cooldown", FooterFormatter.line(footerInput(active: todayTime, cooldown: todayNow + 5)),
         "已是最新（09:41） · 稍后再试", false),
        ("claude-only", FooterFormatter.line(footerInput(active: nil, hasActive: false, claude: todayTime)),
         "Claude 同步于 09:41 · 重新读取", true),
    ]
    let footerFont = NSFont.systemFont(ofSize: 13)
    for (name, line, expected, actionable) in footerCases {
        try require(line.text == expected, "footer \(name): \(line.text) != \(expected)")
        try require(line.actionable == actionable, "footer actionable wrong: \(name)")
        let textWidth = ceil((line.text as NSString).size(withAttributes: [.font: footerFont]).width)
        try require(textWidth <= FooterFormatter.maxTextWidth,
                     "footer \(name) enters 31.5pt right inset: \(textWidth)")
        try require(textWidth + FooterFormatter.leadingInset + FooterFormatter.trailingInset <= 340,
                     "footer \(name) wider than 340pt")
        try require(!line.text.contains("\n"), "footer \(name) is not single-line")
    }

    // 18c. 展开菜单页脚随刷新/冷却状态原地重建，且 10 秒冷却期手动刷新零 worker 调用。
    let footerTimestamp = Date().timeIntervalSince1970 - 60
    let footerJSON = """
    {"stale":false,"columns":[],"menu":[{"kind":"item","refresh":true,"footerRole":"refresh","segments":[{"text":"旧页脚"}]}],"alerts":[],"notificationsEnabled":false,"hasActiveSources":true,"activeUpdatedAt":\(footerTimestamp),"claudeUpdatedAt":null,"refreshPreset":"auto","manualCooldownUntil":0}
    """
    guard let footerPayload = QuotaBarApp.selfTestDecodePayload(footerJSON) else {
        throw WorkerSelfTestFailure(message: "footer payload decode failed")
    }
    let footerApp = QuotaBarApp()
    footerApp.selfTestSetup()
    let footerMenu = footerApp.selfTestOpenMenu(with: footerPayload)
    let normalFooter = QuotaBarApp.selfTestMenuTexts(footerMenu)
    try require(!normalFooter.contains("旧页脚") && normalFooter.contains(" · 手动刷新"),
                 "footer was not re-rendered: \(normalFooter)")
    let footerItem = footerMenu.items.first { item in
        (item.attributedTitle?.string ?? item.title).contains("手动刷新")
    }
    try require(footerItem?.isEnabled == true && footerItem?.action != nil, "normal footer should be actionable")
    footerApp.selfTestSetRefreshIndicatorVisible(true)
    let refreshingFooter = QuotaBarApp.selfTestMenuTexts(footerMenu)
    try require(refreshingFooter.contains("正在刷新…"), "open menu did not show refreshing state: \(refreshingFooter)")
    let refreshingItem = footerMenu.items.first { item in
        (item.attributedTitle?.string ?? item.title).contains("正在刷新…")
    }
    try require(refreshingItem?.isEnabled == false && refreshingItem?.action == nil,
                 "refreshing footer should be disabled")
    footerApp.selfTestSetRefreshIndicatorVisible(false)
    footerApp.selfTestSetManualCooldownUntil(Date().timeIntervalSince1970 + 5)
    let cooldownFooter = QuotaBarApp.selfTestMenuTexts(footerMenu)
    try require(cooldownFooter.contains("已是最新（") && cooldownFooter.contains(" · 稍后再试"),
                 "open menu did not show cooldown state: \(cooldownFooter)")
    let cooldownItem = footerMenu.items.first { item in
        (item.attributedTitle?.string ?? item.title).contains("稍后再试")
    }
    try require(cooldownItem?.isEnabled == false && cooldownItem?.action == nil,
                 "cooldown footer should be disabled")
    let cooldownLog = dir.appendingPathComponent("cooldown-worker.log").path
    let cooldownScript = try writeScript("cooldown-worker.sh", """
    #!/bin/sh
    read line
    echo "$line" >> "\(cooldownLog)"
    printf '%s\\n' '{"stale":false,"columns":[],"menu":[],"alerts":[],"notificationsEnabled":false}'
    """)
    footerApp.selfTestForceGateAllowed()
    footerApp.selfTestSetRefreshRunner(workerScript: cooldownScript)
    footerApp.selfTestManualRefresh()
    Thread.sleep(forTimeInterval: 0.2)
    try require(!footerApp.selfTestIsFetching && !footerApp.selfTestRefreshIndicatorVisible,
                 "cooldown manual refresh started fetching")
    try require(!FileManager.default.fileExists(atPath: cooldownLog),
                 "cooldown manual refresh touched worker (IPC/network)")
    footerApp.selfTestShutdown()

    // 18d. 仅 Claude「重新读取」不进入 10 秒冷却，也不受残留冷却拦截。
    let claudeNow = Date().timeIntervalSince1970
    let claudeJSON = """
    {"stale":false,"columns":[],"menu":[{"kind":"item","refresh":true,"footerRole":"refresh","segments":[{"text":"旧页脚"}]}],"alerts":[],"notificationsEnabled":false,"hasActiveSources":false,"activeUpdatedAt":null,"claudeUpdatedAt":\(Int(claudeNow - 60)),"refreshPreset":"auto","manualCooldownUntil":0}
    """
    guard let claudePayload = QuotaBarApp.selfTestDecodePayload(claudeJSON) else {
        throw WorkerSelfTestFailure(message: "claude-only payload decode failed")
    }
    let claudeApp = QuotaBarApp()
    claudeApp.selfTestSetup()
    let claudeMenu = claudeApp.selfTestOpenMenu(with: claudePayload)
    let claudeLog = dir.appendingPathComponent("claude-manual.log").path
    let claudeResultTs = Int(Date().timeIntervalSince1970)
    let claudeScript = try writeScript("claude-manual-worker.sh", """
    #!/bin/sh
    while read line; do
      echo "$line" >> "\(claudeLog)"
      case "$line" in
        *'"cmd":"refresh"'*) printf '%s\\n' '{"stale":false,"columns":[],"menu":[{"kind":"item","refresh":true,"footerRole":"refresh","segments":[{"text":"新页脚"}]}],"alerts":[],"notificationsEnabled":false,"hasActiveSources":false,"activeUpdatedAt":null,"claudeUpdatedAt":\(claudeResultTs),"refreshPreset":"auto","manualCooldownUntil":0}' ;;
        *) printf '%s\\n' '{"ok":true}' ;;
      esac
    done
    """)
    func claudeRefreshCount() -> Int {
        ((try? String(contentsOfFile: claudeLog, encoding: .utf8)) ?? "")
            .split(separator: "\n").filter { $0.contains("\"cmd\":\"refresh\"") }.count
    }
    func pumpClaudeRefresh() -> Bool {
        let deadline = Date().addingTimeInterval(2)
        while claudeApp.selfTestIsFetching && Date() < deadline {
            RunLoop.main.run(until: Date().addingTimeInterval(0.01))
        }
        return !claudeApp.selfTestIsFetching
    }
    claudeApp.selfTestForceGateAllowed()
    claudeApp.selfTestSetRefreshRunner(workerScript: claudeScript)
    claudeApp.selfTestManualRefresh()
    try require(pumpClaudeRefresh(), "claude-only manual refresh did not finish")
    try require(claudeRefreshCount() == 1, "claude-only manual refresh did not reach worker")
    try require(claudeApp.selfTestManualCooldownUntilValue <= Date().timeIntervalSince1970,
                 "claude-only manual refresh entered 10s cooldown")
    let claudeFooterText = QuotaBarApp.selfTestMenuTexts(claudeMenu)
    try require(claudeFooterText.contains("重新读取") && !claudeFooterText.contains("稍后再试"),
                 "claude-only refresh should keep 重新读取 footer: \(claudeFooterText)")
    let claudeFooterItem = claudeMenu.items.first { item in
        (item.attributedTitle?.string ?? item.title).contains("重新读取")
    }
    try require(claudeFooterItem?.isEnabled == true && claudeFooterItem?.action != nil,
                 "claude-only 重新读取 should stay actionable")
    claudeApp.selfTestManualRefresh()
    try require(pumpClaudeRefresh(), "second claude-only manual refresh did not finish")
    try require(claudeRefreshCount() == 2, "claude-only second click was blocked by cooldown")
    claudeApp.selfTestSetManualCooldownUntil(Date().timeIntervalSince1970 + 5)
    claudeApp.selfTestManualRefresh()
    try require(pumpClaudeRefresh(), "claude-only refresh under residual cooldown did not finish")
    try require(claudeRefreshCount() == 3, "claude-only should skip lingering cooldown block")
    claudeApp.selfTestShutdown()

    // 18e. 冷却到期后计时器自动恢复页脚可点。
    let cooldownRecoverApp = QuotaBarApp()
    cooldownRecoverApp.selfTestSetup()
    let recoverMenu = cooldownRecoverApp.selfTestOpenMenu(with: footerPayload)
    cooldownRecoverApp.selfTestSetManualCooldownUntil(Date().timeIntervalSince1970 + 0.2)
    let shortCooldownText = QuotaBarApp.selfTestMenuTexts(recoverMenu)
    try require(shortCooldownText.contains("稍后再试"),
                 "short cooldown state not rendered: \(shortCooldownText)")
    let recoverDeadline = Date().addingTimeInterval(1.5)
    while Date() < recoverDeadline {
        let text = QuotaBarApp.selfTestMenuTexts(recoverMenu)
        if !text.contains("稍后再试") && text.contains(" · 手动刷新") { break }
        RunLoop.main.run(until: Date().addingTimeInterval(0.02))
    }
    let recoveredText = QuotaBarApp.selfTestMenuTexts(recoverMenu)
    try require(!recoveredText.contains("稍后再试") && recoveredText.contains(" · 手动刷新"),
                 "cooldown timer did not auto recover footer: \(recoveredText)")
    let recoveredFooterItem = recoverMenu.items.first { item in
        (item.attributedTitle?.string ?? item.title).contains("手动刷新")
    }
    try require(recoveredFooterItem?.isEnabled == true && recoveredFooterItem?.action != nil,
                 "recovered footer should be actionable")
    cooldownRecoverApp.selfTestShutdown()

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
    try require(eofResponse == nil, "EOF must not resend")
    try require(eofWorker.didSendLastRequest, "EOF request should be marked sent")
    let eofCalls = ((try? String(contentsOfFile: eofLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").count
    try require(eofCalls == 1, "EOF resent request: \(eofCalls)")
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
    try require(tryRes == nil && tryElapsed < 0.1, "tryRequest blocked: \(tryElapsed)s")

    let shutStart = Date()
    w1.shutdown()
    let shutElapsed = Date().timeIntervalSince(shutStart)
    _ = sem.wait(timeout: .now() + 3)
    try require(shutElapsed < 0.2, "shutdown blocked: \(shutElapsed)s")
    try require(reqResult == nil && reqElapsed < 1.5, "slow request not interrupted: \(reqElapsed)s")

    // 2. 读超时必须在指定 timeout 附近返回 nil（不无限阻塞）。
    let w2 = ReportWorker(scriptPath: slow)
    let t2 = Date()
    let r2 = w2.request(Data("{\"cmd\":\"ping\"}".utf8), timeout: 0.35)
    let e2 = Date().timeIntervalSince(t2)
    try require(r2 == nil && w2.didTimeOut && e2 >= 0.3 && e2 < 1.5, "timeout broken: \(e2)s")
    w2.shutdown()

    // 3. 异常断管（SIGPIPE）不得杀掉宿主进程，且可优雅返回 nil。
    let crash = try writeScript("crash.sh", "#!/bin/sh\nexit 1\n")
    let w3 = ReportWorker(scriptPath: crash)
    let r3 = w3.request(Data(repeating: 0x41, count: 1024), timeout: 2)
    try require(r3 == nil, "crashing worker should return nil without SIGPIPE death")
    w3.shutdown()

    func waitUntilGone(_ pid: Int32, timeout: TimeInterval) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if kill(pid, 0) != 0 && errno == ESRCH { return true }
            Thread.sleep(forTimeInterval: 0.02)
        }
        return kill(pid, 0) != 0 && errno == ESRCH
    }

    func waitForFile(_ path: String, timeout: TimeInterval) -> Bool {
        let deadline = Date().addingTimeInterval(timeout)
        while Date() < deadline {
            if FileManager.default.fileExists(atPath: path) { return true }
            Thread.sleep(forTimeInterval: 0.02)
        }
        return FileManager.default.fileExists(atPath: path)
    }

    // 4. PendingRefreshState 忙时合并多次请求但保留手动意图，并且只补一次。
    var pending = PendingRefreshState()
    if pending.take() != nil { throw WorkerSelfTestFailure(message: "empty pending state should return nil") }
    pending.request(manual: false, recover: false)
    pending.request(manual: true, recover: false)
    pending.request(manual: true, recover: true)
    if let next = pending.take() {
        try require(next.manual && next.recover, "pending manual/recover intent lost")
    } else {
        throw WorkerSelfTestFailure(message: "pending refresh missing")
    }
    if pending.take() != nil { throw WorkerSelfTestFailure(message: "pending refresh must be consumed once") }

    // 5. 坏包后只读缓存，不重发 refresh 帧。
    let malformedLog = dir.appendingPathComponent("malformed.log").path
    let malformedScript = try writeScript("malformed.sh", """
    #!/bin/sh
    while read line; do
      echo "$line" >> "\(malformedLog)"
      case "$line" in
        *'"cmd":"cached"'*) printf '%s\\n' '{"stale":false,"columns":[{"label":"WorkerCached","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}' ;;
        *) printf '%s\\n' 'not-json' ;;
      esac
    done
    """)
    let malformedSingleLog = dir.appendingPathComponent("malformed-single.log").path
    let malformedSingle = try writeScript("malformed-single.sh", """
    #!/bin/sh
    echo "$*" >> "\(malformedSingleLog)"
    printf '%s\\n' '{"stale":false,"columns":[{"label":"SingleRefresh","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}'
    """)
    let malformedWorker = ReportWorker(scriptPath: malformedScript)
    let malformedRunner = RefreshRunner(worker: malformedWorker, scriptPath: malformedSingle,
                                        requestTimeout: 3, cacheTimeout: 2)
    let malformedResult = malformedRunner.run(manual: false, path: "", recover: false)
    try require(malformedResult?.columns.first?.label == "WorkerCached",
                 "bad packet should fall back to cached worker payload")
    let malformedLines = ((try? String(contentsOfFile: malformedLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").map(String.init)
    try require(malformedLines.filter { $0.contains("\"cmd\":\"refresh\"") }.count == 1,
                 "refresh frame resent after bad packet: \(malformedLines)")
    try require(malformedLines.filter { $0.contains("\"cmd\":\"cached\"") }.count == 1,
                 "cached frame missing: \(malformedLines)")
    malformedWorker.shutdown()

    // 6. EOF 后只读单次缓存，不重发 refresh。
    let eofRunnerLog = dir.appendingPathComponent("eof-runner.log").path
    let eofRunnerScript = try writeScript("eof-runner.sh", """
    #!/bin/sh
    read line
    echo "$line" >> "\(eofRunnerLog)"
    exit 1
    """)
    let eofSingleLog = dir.appendingPathComponent("eof-single.log").path
    let eofSingleScript = try writeScript("eof-single.sh", """
    #!/bin/sh
    echo "$*" >> "\(eofSingleLog)"
    case "$*" in
      *--cached*) printf '%s\\n' '{"stale":false,"columns":[{"label":"SingleCached","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}' ;;
      *) printf '%s\\n' '{"stale":false,"columns":[{"label":"SingleRefresh","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}' ;;
    esac
    """)
    let eofRunWorker = ReportWorker(scriptPath: eofRunnerScript)
    let eofRunner = RefreshRunner(worker: eofRunWorker, scriptPath: eofSingleScript,
                                  requestTimeout: 3, cacheTimeout: 2)
    let eofRunResult = eofRunner.run(manual: false, path: "", recover: false)
    try require(eofRunResult?.columns.first?.label == "SingleCached",
                 "EOF runner should return cached payload only")
    let eofRunnerLines = ((try? String(contentsOfFile: eofRunnerLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").map(String.init)
    try require(eofRunnerLines.filter { $0.contains("\"cmd\":\"refresh\"") }.count == 1,
                 "EOF resend refresh: \(eofRunnerLines)")
    let eofSingleArgs = ((try? String(contentsOfFile: eofSingleLog, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    try require(eofSingleArgs.contains("--cached") && !eofSingleArgs.contains("--manual"),
                 "EOF fallback did not request cache-only: \(eofSingleArgs)")
    eofRunWorker.shutdown()

    // 7. 快源 429 后慢源挂起超时：不重发 refresh，仅读缓存并清理 worker 进程。
    let hangLog = dir.appendingPathComponent("hang.log").path
    let hangFast = dir.appendingPathComponent("hang-429").path
    let hangPid = dir.appendingPathComponent("hang.pid").path
    let hangScript = try writeScript("hang.sh", """
    #!/bin/sh
    echo $$ > "\(hangPid)"
    read line
    echo "$line" >> "\(hangLog)"
    echo "429" > "\(hangFast)"
    exec /bin/sleep 2
    """)
    let hangSingle = try writeScript("hang-single.sh", """
    #!/bin/sh
    printf '%s\\n' '{"stale":false,"columns":[{"label":"CachedAfterTimeout","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}'
    """)
    let hangWorker = ReportWorker(scriptPath: hangScript)
    let hangRunner = RefreshRunner(worker: hangWorker, scriptPath: hangSingle,
                                   requestTimeout: 0.8, cacheTimeout: 2)
    let hangResult = hangRunner.run(manual: false, path: "", recover: false)
    try require(hangResult?.columns.first?.label == "CachedAfterTimeout")
    try require(FileManager.default.fileExists(atPath: hangFast))
    let hangLines = ((try? String(contentsOfFile: hangLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").count
    try require(hangLines == 1, "slow-source timeout resent refresh: \(hangLines)")
    try require(hangRunner.isIdle)
    if let pidText = try? String(contentsOfFile: hangPid, encoding: .utf8),
       let pid = Int32(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) {
        try require(waitUntilGone(pid, timeout: 2), "hung worker pid \(pid) survived cleanup")
    } else {
        throw WorkerSelfTestFailure(message: "hung worker pid file missing")
    }
    hangWorker.shutdown()

    // 8. runScript 完整回退路径：worker 无法启动时走单次脚本，并清理进程状态。
    let missingWorker = ReportWorker(scriptPath: dir.appendingPathComponent("missing-worker.sh").path)
    let fallbackLog = dir.appendingPathComponent("fallback.log").path
    let fallbackPid = dir.appendingPathComponent("fallback.pid").path
    let fallbackScript = try writeScript("fallback.sh", """
    #!/bin/sh
    echo $$ > "\(fallbackPid)"
    echo "$*" >> "\(fallbackLog)"
    printf '%s\\n' '{"stale":false,"columns":[{"label":"FallbackSingle","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}'
    """)
    let fallbackRunner = RefreshRunner(worker: missingWorker, scriptPath: fallbackScript,
                                       requestTimeout: 1, cacheTimeout: 1)
    let fallbackPermit = dir.appendingPathComponent("fallback.permit").path
    try require(FileManager.default.createFile(atPath: fallbackPermit, contents: nil))
    let fallbackResult = fallbackRunner.run(manual: true, path: fallbackPermit, recover: false)
    try require(fallbackResult?.columns.first?.label == "FallbackSingle")
    try require(fallbackRunner.isIdle, "fallback left active process state")
    let fallbackArgs = ((try? String(contentsOfFile: fallbackLog, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    try require(fallbackArgs.contains("--json") && fallbackArgs.contains("--manual")
                 && fallbackArgs.contains("--permit") && fallbackArgs.contains(fallbackPermit),
                 "single-shot fallback args wrong: \(fallbackArgs)")
    let missingPermitResult = fallbackRunner.run(manual: false, path: dir.appendingPathComponent("missing.permit").path, recover: false)
    try require(missingPermitResult == nil, "single-shot must recheck permit before spawning")
    let fallbackArgsAfter = ((try? String(contentsOfFile: fallbackLog, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)
    try require(fallbackArgsAfter == fallbackArgs, "missing permit still spawned single-shot")
    if let pidText = try? String(contentsOfFile: fallbackPid, encoding: .utf8),
       let pid = Int32(pidText.trimmingCharacters(in: .whitespacesAndNewlines)) {
        try require(waitUntilGone(pid, timeout: 1), "single-shot process \(pid) not cleaned up")
    }
    missingWorker.shutdown()

    // 9. 单次脚本运行中终止：不遗留进程和 active 状态。
    let stopPid = dir.appendingPathComponent("stop.pid").path
    let stopScript = try writeScript("stop.sh", """
    #!/bin/sh
    echo $$ > "\(stopPid)"
    exec /bin/sleep 5
    """)
    let stopWorker = ReportWorker(scriptPath: dir.appendingPathComponent("missing-stop-worker.sh").path)
    let stopRunner = RefreshRunner(worker: stopWorker, scriptPath: stopScript,
                                   requestTimeout: 1, cacheTimeout: 1)
    let stopSem = DispatchSemaphore(value: 0)
    var stopResult: Payload? = nil
    DispatchQueue.global().async {
        stopResult = stopRunner.run(manual: false, path: "", recover: false)
        stopSem.signal()
    }
    try require(waitForFile(stopPid, timeout: 2), "single-shot did not start")
    let stopPidValue = Int32(((try? String(contentsOfFile: stopPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    stopRunner.terminate()
    _ = stopSem.wait(timeout: .now() + 3)
    try require(stopResult == nil, "terminated single-shot should return nil")
    try require(stopRunner.isIdle, "terminated runner kept active process state")
    if stopPidValue > 0 {
        try require(waitUntilGone(stopPidValue, timeout: 2), "single-shot pid \(stopPidValue) survived terminate")
    }
    stopWorker.shutdown()

    // 10. 异步缓存读取不阻塞调用线程；无内存 payload 时 worker 忙可回退单次缓存，
    //     已有内存 payload 时（allowSingleShotWhenBusy=false）worker 锁忙不回退 --cached 且不覆写菜单栏，
    //     worker 未运行/不可用时仍回退单次缓存。
    let cacheSingleLog = dir.appendingPathComponent("cache-single.log").path
    let cacheScript = try writeScript("cache.sh", """
    #!/bin/sh
    if [ "$1" = "--worker" ]; then
      while read line; do
        case "$line" in
          *'"cmd":"slow"'*) exec /bin/sleep 1 ;;
          *'"cmd":"cached"'*) printf '%s\\n' '{"stale":false,"columns":[{"label":"WorkerCached","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}' ;;
        esac
      done
    else
      echo "$*" >> "\(cacheSingleLog)"
      printf '%s\\n' '{"stale":false,"columns":[{"label":"SingleCached","value":"1"}],"menu":[],"alerts":[],"notificationsEnabled":false}'
    fi
    """)
    let cacheWorker = ReportWorker(scriptPath: cacheScript)
    let busyDone = DispatchSemaphore(value: 0)
    DispatchQueue.global().async {
        _ = cacheWorker.request(Data(#"{"cmd":"slow"}"#.utf8), timeout: 5)
        busyDone.signal()
    }
    Thread.sleep(forTimeInterval: 0.15)
    let completionQueue = DispatchQueue(label: "wane.cache.selftest")

    // 10a. 已有内存 payload（allowSingleShotWhenBusy=false）：锁忙直接返回 .busy，不调用单次 --cached，不覆写菜单栏。
    let busySkipDone = DispatchSemaphore(value: 0)
    var busySkipResult: MenuCacheResult = .failed
    let busySkipStart = Date()
    loadCachedPayloadForMenu(worker: cacheWorker, scriptPath: cacheScript,
                             allowSingleShotWhenBusy: false,
                             completionQueue: completionQueue) { result in
        busySkipResult = result
        busySkipDone.signal()
    }
    try require(Date().timeIntervalSince(busySkipStart) < 0.1, "busy-skip cache load blocked caller")
    try require(busySkipDone.wait(timeout: .now() + 2) == .success, "busy-skip completion timed out")
    if case .busy = busySkipResult {
        // expected
    } else {
        throw WorkerSelfTestFailure(message: "busy worker with existing payload should return .busy, got \(busySkipResult)")
    }
    try require(!FileManager.default.fileExists(atPath: cacheSingleLog),
                 "busy worker with existing payload must not spawn single-shot --cached")
    let busyMenuApp = QuotaBarApp()
    busyMenuApp.selfTestSetup()
    let existingPayload = QuotaBarApp.selfTestDecodePayload(
        #"{"stale":false,"columns":[{"label":"ChatGPT","value":"10%/22%"},{"label":"Antigravity","value":"15%/35%"}],"menu":[{"kind":"item","title":"ChatGPT 10%/22%"}],"alerts":[],"notificationsEnabled":false}"#)!
    let busyOpenMenu = busyMenuApp.selfTestOpenMenu(with: existingPayload)
    busyMenuApp.selfTestApplyCachedResult(busySkipResult)
    try require(busyMenuApp.selfTestPayloadValue?.columns.first?.value == "10%/22%",
                 "busy result overwrote existing payload")
    try require(QuotaBarApp.selfTestMenuTexts(busyOpenMenu).contains("ChatGPT 10%/22%"),
                 "busy result overwrote existing open menu")
    busyMenuApp.selfTestShutdown()

    // 10b. 无内存 payload（allowSingleShotWhenBusy=true）：锁忙时回退单次 --cached。
    let cacheDone = DispatchSemaphore(value: 0)
    var cacheResult: MenuCacheResult = .failed
    let loadStart = Date()
    loadCachedPayloadForMenu(worker: cacheWorker, scriptPath: cacheScript,
                             allowSingleShotWhenBusy: true,
                             completionQueue: completionQueue) { result in
        cacheResult = result
        cacheDone.signal()
    }
    let callElapsed = Date().timeIntervalSince(loadStart)
    try require(callElapsed < 0.1, "cache load blocked caller: \(callElapsed)s")
    let waited = cacheDone.wait(timeout: .now() + 2)
    let cacheElapsed = Date().timeIntervalSince(loadStart)
    try require(waited == .success, "cache completion timed out")
    if case .loaded(let cachePayload) = cacheResult {
        try require(cachePayload.columns.first?.label == "SingleCached",
                     "busy worker menu cache without payload should fall back to cache-only single-shot")
    } else {
        throw WorkerSelfTestFailure(message: "expected .loaded(SingleCached) when payload is absent")
    }
    try require(cacheElapsed < 0.8, "busy menu cache waited for slow worker: \(cacheElapsed)s")
    cacheWorker.shutdown()
    _ = busyDone.wait(timeout: .now() + 3)

    // 10c. worker 未运行/不可用（非锁忙）即使 allowSingleShotWhenBusy=false 也正常回退单次 --cached。
    let deadMenuWorker = ReportWorker(scriptPath: dir.appendingPathComponent("missing-menu-worker.sh").path)
    let deadFallback = cachedPayloadForMenuBackground(worker: deadMenuWorker, scriptPath: cacheScript,
                                                      allowSingleShotWhenBusy: false)
    if case .loaded(let deadPayload) = deadFallback {
        try require(deadPayload.columns.first?.label == "SingleCached",
                     "unavailable worker should fall back to single-shot --cached")
    } else {
        throw WorkerSelfTestFailure(message: "expected .loaded(SingleCached) when worker is unavailable")
    }
    deadMenuWorker.shutdown()

    // 11. Swift 外层超时先触发：回收整个进程组（含忽略 SIGTERM 的子孙进程）。
    try require(refreshVerifyBudget >= 5 + 30 + 5, "verify outer budget must cover agy probe+usage")
    let groupChildPid = dir.appendingPathComponent("group-child.pid").path
    let groupScript = try writeScript("group-parent.sh", """
    #!/bin/sh
    /bin/sh -c 'echo $$ > "\(groupChildPid)"; trap "" TERM; while :; do /bin/sleep 1; done' &
    /bin/sleep 30
    """)
    let outerStart = Date()
    let outerResult = ProcessRunner.run(executable: groupScript, arguments: [], timeout: 0.8)
    let outerElapsed = Date().timeIntervalSince(outerStart)
    try require(outerResult == nil, "outer timeout should return nil")
    try require(outerElapsed < 2.5, "outer timeout took too long: \(outerElapsed)s")
    try require(waitForFile(groupChildPid, timeout: 1), "descendant pid file missing")
    let groupChildValue = Int32(((try? String(contentsOfFile: groupChildPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    try require(groupChildValue > 0)
    try require(waitUntilGone(groupChildValue, timeout: 2),
                 "descendant pid \(groupChildValue) survived outer timeout")

    // 12. 父进程先退出时，同组子孙进程也会被清理。
    let exitChildPid = dir.appendingPathComponent("exit-child.pid").path
    let exitGroupScript = try writeScript("group-exit-parent.sh", """
    #!/bin/sh
    /bin/sh -c 'echo $$ > "\(exitChildPid)"; trap "" TERM; while :; do /bin/sleep 1; done' &
    while [ ! -s "\(exitChildPid)" ]; do /bin/sleep 0.01; done
    echo parent-done
    exit 0
    """)
    let exitRun = ProcessRunner.run(executable: exitGroupScript, arguments: [], timeout: 5)
    try require(exitRun?.status == 0, "parent exit should preserve status")
    try require(String(data: exitRun?.data ?? Data(), encoding: .utf8)?.contains("parent-done") == true)
    let exitChildValue = Int32(((try? String(contentsOfFile: exitChildPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    try require(exitChildValue > 0)
    try require(waitUntilGone(exitChildValue, timeout: 2),
                 "descendant pid \(exitChildValue) survived parent exit")

    // 13. 验证取消（外部撤销许可）回收整个进程组，并丢弃迟到结果。
    let verifyChildPid = dir.appendingPathComponent("verify-child.pid").path
    let verifyScript = try writeScript("verify-group.sh", """
    #!/bin/sh
    /bin/sh -c 'echo $$ > "\(verifyChildPid)"; trap "" TERM; while :; do /bin/sleep 1; done' &
    /bin/sleep 30
    """)
    let session = try VerificationSession()
    try require(FileManager.default.fileExists(atPath: session.permitURL.path))
    guard let verifyHandle = ProcessRunner.launch(executable: verifyScript, arguments: []) else {
        throw WorkerSelfTestFailure(message: "verification handle launch failed")
    }
    try require(session.register(verifyHandle), "verification session rejected fresh handle")
    let verifySem = DispatchSemaphore(value: 0)
    var verifyOutput: ProcessRunner.Output? = nil
    DispatchQueue.global().async {
        verifyOutput = verifyHandle.wait(timeout: refreshVerifyBudget, cancelled: { session.isCancelled })
        verifySem.signal()
    }
    try require(waitForFile(verifyChildPid, timeout: 2), "verification child did not start")
    let verifyChildValue = Int32(((try? String(contentsOfFile: verifyChildPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    session.cancel()
    let verifyWasCancelled = session.finish()
    _ = verifySem.wait(timeout: .now() + 3)
    try require(verifyWasCancelled, "verification session did not mark cancellation")
    try require(verifyOutput == nil, "cancelled verification kept late output")
    try require(!FileManager.default.fileExists(atPath: session.permitURL.path),
                 "cancelled verification kept permit file")
    try require(waitUntilGone(verifyChildValue, timeout: 2),
                 "verification descendant pid \(verifyChildValue) survived cancel")

    // 13b. Swift Handle → Python 信号处理 + 线程池 → 独立进程组忽略 TERM 替身：
    // 取消等待后 400ms，子孙 PID 必须已不存在。
    let pyChildPid = dir.appendingPathComponent("py-cancel-child.pid").path
    let pyGroupScript = try writeScript("py-cancel-worker.py", #"""
    import os, signal, subprocess, sys, threading, time
    from concurrent.futures import ThreadPoolExecutor
    child_pid_path = sys.argv[1]
    stopping = False
    lock = threading.Lock()
    def handle(signum, frame):
        global stopping
        with lock:
            stopping = True
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, handle)
    signal.signal(signal.SIGINT, handle)
    def child_task():
        script = 'trap "" TERM; echo $$ > "%s"; while :; do /bin/sleep 1; done' % child_pid_path
        p = subprocess.Popen(["/bin/sh", "-c", script], start_new_session=True,
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            while p.poll() is None:
                with lock:
                    stop = stopping
                if stop:
                    break
                time.sleep(0.1)
        finally:
            try:
                os.killpg(p.pid, signal.SIGTERM)
            except OSError:
                pass
            deadline = time.monotonic() + 0.2
            while time.monotonic() < deadline:
                try:
                    os.killpg(p.pid, 0)
                    time.sleep(0.01)
                except OSError:
                    break
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                p.wait(timeout=1.0)
            except Exception:
                pass
    with ThreadPoolExecutor(max_workers=1) as pool:
        pool.submit(child_task)
        while True:
            with lock:
                if stopping:
                    break
            time.sleep(0.1)
    """#)
    guard let pyHandle = ProcessRunner.launch(executable: "/usr/bin/python3", arguments: [pyGroupScript, pyChildPid]) else {
        throw WorkerSelfTestFailure(message: "python cancel fixture failed to launch")
    }
    let pyWaitSem = DispatchSemaphore(value: 0)
    var pyWaitOutput: ProcessRunner.Output? = nil
    DispatchQueue.global().async {
        pyWaitOutput = pyHandle.wait(timeout: 10)
        pyWaitSem.signal()
    }
    try require(waitForFile(pyChildPid, timeout: 3), "python cancel fixture child did not start")
    let pyChildValue = Int32(((try? String(contentsOfFile: pyChildPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    try require(pyChildValue > 0, "python cancel fixture pid missing")
    let pyCancelStart = Date()
    pyHandle.cancel()
    let pyCancelElapsed = Date().timeIntervalSince(pyCancelStart)
    try require(pyCancelElapsed < 0.1, "normal cancel must stay async: \(pyCancelElapsed)s")
    try require(pyWaitSem.wait(timeout: .now() + 3) == .success, "cancelled python wait did not return")
    try require(pyWaitOutput == nil, "cancelled python wait kept output")
    Thread.sleep(forTimeInterval: 0.4)
    let pyChildAlive = !(kill(pyChildValue, 0) != 0 && errno == ESRCH)
    if pyChildAlive { _ = Darwin.kill(pyChildValue, SIGKILL) }
    try require(!pyChildAlive, "python descendant pid \(pyChildValue) survived cancel wait + 400ms")

    // 13c. 验证会话已撤销时注册失败仍执行 cancel+wait 回收整个进程组。
    let rejectPid = dir.appendingPathComponent("verify-reject.pid").path
    let rejectScript = try writeScript("verify-reject.sh", """
    #!/bin/sh
    echo $$ > "\(rejectPid)"
    exec /bin/sleep 30
    """)
    let rejectSession = try VerificationSession()
    guard let rejectHandle = ProcessRunner.launch(executable: rejectScript, arguments: []) else {
        throw WorkerSelfTestFailure(message: "reject fixture failed to launch")
    }
    try require(waitForFile(rejectPid, timeout: 2), "reject fixture did not start")
    let rejectPidValue = Int32(((try? String(contentsOfFile: rejectPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    try require(rejectPidValue > 0, "reject fixture pid missing")
    rejectSession.cancel()
    try require(!rejectSession.adopt(rejectHandle), "cancelled verification session adopted handle")
    try require(waitUntilGone(rejectPidValue, timeout: 2),
                 "rejected verification handle pid \(rejectPidValue) survived cancel+wait")

    // 13d. 故意超预算：清理在后台异步进行，cancelAndWait 只按单调截止时间有界返回。
    let overBudgetPid = dir.appendingPathComponent("over-budget.pid").path
    let overBudgetScript = try writeScript("over-budget.sh", """
    #!/bin/sh
    echo $$ > "\(overBudgetPid)"
    trap "" TERM
    while :; do /bin/sleep 1; done
    """)
    guard let overBudgetHandle = ProcessRunner.launch(executable: overBudgetScript, arguments: []) else {
        throw WorkerSelfTestFailure(message: "over-budget fixture failed to launch")
    }
    try require(waitForFile(overBudgetPid, timeout: 2), "over-budget fixture did not start")
    let overBudgetPidValue = Int32(((try? String(contentsOfFile: overBudgetPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    try require(overBudgetPidValue > 0, "over-budget fixture pid missing")
    let overBudgetStart = Date()
    let overBudgetDone = overBudgetHandle.cancelAndWait(timeout: 0.1)
    let overBudgetElapsed = Date().timeIntervalSince(overBudgetStart)
    try require(!overBudgetDone, "over-budget cleanup unexpectedly completed within 0.1s")
    try require(overBudgetElapsed < 0.3,
                 "cancelAndWait blocked caller past budget: \(overBudgetElapsed)s")
    try require(overBudgetHandle.waitForCleanup(timeout: 3), "over-budget cleanup did not finish")
    try require(waitUntilGone(overBudgetPidValue, timeout: 2),
                 "over-budget pid \(overBudgetPidValue) survived async cleanup")
    print(String(format: "exit-cleanup over-budget timeout=0.100s elapsed=%.3fs done_within_budget=NO final_gone=YES",
                 overBudgetElapsed))

    // 13e. 多句柄共享同一单调截止时间，不按句柄重复累加预算。
    let multiScript = try writeScript("multi-budget.sh", """
    #!/bin/sh
    echo $$ > "$1"
    trap "" TERM
    while :; do /bin/sleep 1; done
    """)
    var multiHandles: [ProcessRunner.Handle] = []
    var multiPids: [Int32] = []
    for idx in 0..<3 {
        let multiPidPath = dir.appendingPathComponent("multi-\(idx).pid").path
        guard let multiHandle = ProcessRunner.launch(executable: multiScript, arguments: [multiPidPath]) else {
            throw WorkerSelfTestFailure(message: "multi-handle fixture failed to launch")
        }
        try require(waitForFile(multiPidPath, timeout: 2), "multi-handle fixture did not start")
        let multiPid = Int32(((try? String(contentsOfFile: multiPidPath, encoding: .utf8)) ?? "")
            .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        try require(multiPid > 0, "multi-handle fixture pid missing")
        multiHandles.append(multiHandle)
        multiPids.append(multiPid)
    }
    let sharedDeadline = ProcessRunner.monotonicDeadline(after: 0.2)
    for handle in multiHandles { handle.cancel() }
    let multiStart = Date()
    let multiAllDone = ProcessRunner.waitForCleanup(of: multiHandles, until: sharedDeadline)
    let multiElapsed = Date().timeIntervalSince(multiStart)
    try require(!multiAllDone, "multi-handle cleanup unexpectedly completed within 0.2s")
    try require(multiElapsed < 0.45,
                 "multi-handle wait repeated per-handle budget: \(multiElapsed)s for \(multiHandles.count) handles")
    for handle in multiHandles {
        try require(handle.waitForCleanup(timeout: 3), "multi-handle async cleanup did not finish")
    }
    for multiPid in multiPids {
        try require(waitUntilGone(multiPid, timeout: 2),
                     "multi-handle pid \(multiPid) survived async cleanup")
    }
    print(String(format: "exit-cleanup multi-handle count=%d budget=0.200s elapsed=%.3fs shared_bounded=YES all_gone=YES",
                 multiHandles.count, multiElapsed))

    // 14. 单次刷新取消时清理父进程与忽略 SIGTERM 的子孙进程。
    let runnerParentPid = dir.appendingPathComponent("runner-parent.pid").path
    let runnerChildPid = dir.appendingPathComponent("runner-child.pid").path
    let runnerGroupScript = try writeScript("runner-group.sh", """
    #!/bin/sh
    echo $$ > "\(runnerParentPid)"
    /bin/sh -c 'echo $$ > "\(runnerChildPid)"; trap "" TERM; while :; do /bin/sleep 1; done' &
    wait
    """)
    let runnerGroupWorker = ReportWorker(scriptPath: dir.appendingPathComponent("missing-group-worker.sh").path)
    let runnerGroup = RefreshRunner(worker: runnerGroupWorker, scriptPath: runnerGroupScript,
                                    requestTimeout: 1, cacheTimeout: 1)
    let runnerSem = DispatchSemaphore(value: 0)
    var runnerGroupResult: Payload? = nil
    DispatchQueue.global().async {
        runnerGroupResult = runnerGroup.run(manual: false, path: "", recover: false)
        runnerSem.signal()
    }
    try require(waitForFile(runnerParentPid, timeout: 2), "runner group parent did not start")
    try require(waitForFile(runnerChildPid, timeout: 2), "runner group child did not start")
    let runnerParentValue = Int32(((try? String(contentsOfFile: runnerParentPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    let runnerChildValue = Int32(((try? String(contentsOfFile: runnerChildPid, encoding: .utf8)) ?? "")
        .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
    runnerGroup.terminate()
    _ = runnerSem.wait(timeout: .now() + 3)
    try require(runnerGroupResult == nil, "cancelled single-shot should return nil")
    try require(runnerGroup.isIdle, "cancelled single-shot kept active state")
    if runnerParentValue > 0 {
        try require(waitUntilGone(runnerParentValue, timeout: 2),
                     "single-shot parent pid \(runnerParentValue) survived terminate")
    }
    if runnerChildValue > 0 {
        try require(waitUntilGone(runnerChildValue, timeout: 2),
                     "single-shot descendant pid \(runnerChildValue) survived terminate")
    }
    runnerGroupWorker.shutdown()

    // 15. 离线/隐藏数字：缓存双失败不复用旧 payload；已展开菜单重建后保留设置入口。
    let oldMenuPayload = QuotaBarApp.selfTestDecodePayload(
        #"{"stale":false,"columns":[{"label":"DeepSeek","value":"¥88.60"},{"label":"Cursor","value":"12%"}],"menu":[{"kind":"item","title":"DeepSeek ¥88.60"},{"kind":"item","title":"Cursor 12%"}],"alerts":[],"notificationsEnabled":false}"#)!
    let prunedMenuPayload = QuotaBarApp.selfTestDecodePayload(
        #"{"stale":false,"columns":[{"label":"DeepSeek","value":"¥12.00"}],"menu":[{"kind":"item","title":"DeepSeek ¥12.00"}],"alerts":[],"notificationsEnabled":false}"#)!
    let menuApp = QuotaBarApp()
    menuApp.selfTestSetup()
    let openMenu = menuApp.selfTestOpenMenu(with: oldMenuPayload)
    let beforeMenuText = QuotaBarApp.selfTestMenuTexts(openMenu)
    try require(beforeMenuText.contains("Cursor 12%") && beforeMenuText.contains("设置 Settings"),
                 "initial open menu missing values or settings entry: \(beforeMenuText)")
    menuApp.selfTestApplyCached(prunedMenuPayload)
    let prunedMenuText = QuotaBarApp.selfTestMenuTexts(openMenu)
    try require(prunedMenuText.contains("DeepSeek ¥12.00"), "open menu not refreshed after window expiry")
    try require(!prunedMenuText.contains("Cursor 12%"), "expired value remained in open menu")
    try require(prunedMenuText.contains("设置 Settings"), "settings entry lost after window expiry")
    menuApp.selfTestApplyCached(nil)
    try require(menuApp.selfTestPayloadValue == nil, "cache dual failure reused old payload")
    if case .error = menuApp.selfTestBarContent {
        // expected hidden-number error state
    } else {
        throw WorkerSelfTestFailure(message: "cache dual failure did not hide numbers")
    }
    let hiddenMenu = menuApp.selfTestOpenMenuValue() ?? openMenu
    let hiddenMenuText = QuotaBarApp.selfTestMenuTexts(hiddenMenu)
    try require(hiddenMenuText.contains("设置 Settings"), "settings entry missing after hiding numbers")
    try require(!hiddenMenuText.contains("DeepSeek ¥12.00") && !hiddenMenuText.contains("Cursor 12%"),
                 "old values reused after cache dual failure: \(hiddenMenuText)")
    menuApp.selfTestShutdown()

    // 16. finish 后撤权、恢复、再回调时，迟到验证结果仍不得采纳。
    let lateSession = try VerificationSession()
    let lateWasCancelled = lateSession.finish()
    lateSession.cancel()
    var recoveredGate = SessionGate()
    recoveredGate.observe(["kCGSSessionOnConsoleKey": true])
    recoveredGate.online = true
    try require(!lateWasCancelled && recoveredGate.allowed)
    try require(!verificationResultAllowed(lateSession, wasCancelled: lateWasCancelled, gate: recoveredGate),
                 "finished-then-revoked verification result must not be adopted after recovery")

    // 17. 设置 agy 验证优先走常驻 worker；随后刷新复用同一 worker 进程上下文。
    let agyWorkerLog = dir.appendingPathComponent("agy-verify-worker.log").path
    let agyWorkerScript = try writeScript("agy-verify-worker.sh", """
    #!/bin/sh
    while read line; do
      echo "$$ $line" >> "\(agyWorkerLog)"
      case "$line" in
        *'"cmd":"verify"'*) printf '%s\\n' '{"ok":true,"summary":"Gemini 5h 25.0%"}' ;;
        *'"cmd":"refresh"'*) printf '%s\\n' '{"stale":false,"columns":[{"label":"Antigravity","value":"25%"}],"menu":[],"alerts":[],"notificationsEnabled":false}' ;;
        *) printf '%s\\n' '{"ok":false,"error":"unknown"}' ;;
      esac
    done
    """)
    let agyWorker = ReportWorker(scriptPath: agyWorkerScript)
    let agySession = try VerificationSession()
    let agyVerifyRequest = try JSONSerialization.data(withJSONObject: [
        "cmd": "verify", "kind": "agy", "secret": "", "permit": agySession.permitURL.path
    ])
    let agyVerifyOutcome = agyWorker.tryRequestUnlessBusy(agyVerifyRequest, timeout: 3)
    try require(!agyVerifyOutcome.busy && agyVerifyOutcome.data != nil,
                 "agy verify did not use resident worker")
    let agyRefreshRequest = Data(#"{"cmd":"refresh","manual":false,"codexPermit":"","recoverCodex":false}"#.utf8)
    let agyRefreshOutcome = agyWorker.tryRequestUnlessBusy(agyRefreshRequest, timeout: 3)
    try require(!agyRefreshOutcome.busy && agyRefreshOutcome.data != nil,
                 "agy refresh did not reuse resident worker")
    try require(!agySession.finish(), "fresh agy session should not be cancelled")
    let agyWorkerLines = ((try? String(contentsOfFile: agyWorkerLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").map(String.init)
    try require(agyWorkerLines.count == 2, "agy verify/refresh command count wrong: \(agyWorkerLines)")
    let agyVerifyFields = agyWorkerLines[0].split(separator: " ", maxSplits: 1).map(String.init)
    let agyRefreshFields = agyWorkerLines[1].split(separator: " ", maxSplits: 1).map(String.init)
    try require(agyVerifyFields.count == 2 && agyRefreshFields.count == 2
                 && agyVerifyFields[0] == agyRefreshFields[0],
                 "agy verify and refresh did not share resident worker context: \(agyWorkerLines)")
    let agyVerifyJSON = try JSONSerialization.jsonObject(with: Data(agyVerifyFields[1].utf8)) as? [String: Any]
    let agyRefreshJSON = try JSONSerialization.jsonObject(with: Data(agyRefreshFields[1].utf8)) as? [String: Any]
    try require(agyVerifyJSON?["cmd"] as? String == "verify"
                 && agyVerifyJSON?["kind"] as? String == "agy"
                 && agyVerifyJSON?["permit"] as? String == agySession.permitURL.path,
                 "agy verify request payload wrong: \(agyVerifyFields)")
    try require(agyRefreshJSON?["cmd"] as? String == "refresh",
                 "agy refresh request payload wrong: \(agyRefreshFields)")
    agyWorker.shutdown()

    // 17b. 已发送到 worker 的验证帧遇 EOF/退出时不得回退单次进程重发。
    let eofVerifyLog = dir.appendingPathComponent("verify-eof.log").path
    let eofVerifyScript = try writeScript("verify-eof.sh", """
    #!/bin/sh
    read line
    echo "$line" >> "\(eofVerifyLog)"
    exit 1
    """)
    let eofVerifyWorker = ReportWorker(scriptPath: eofVerifyScript)
    let eofVerifySession = try VerificationSession()
    let eofVerifyRequest = try JSONSerialization.data(withJSONObject: [
        "cmd": "verify", "kind": "agy", "secret": "", "permit": eofVerifySession.permitURL.path
    ])
    let eofVerifyOutcome = eofVerifyWorker.tryRequestUnlessBusy(eofVerifyRequest, timeout: 3)
    try require(!eofVerifyOutcome.busy && eofVerifyOutcome.data == nil, "EOF verify should return no data")
    try require(eofVerifyWorker.didSendLastRequest, "EOF verify request should be marked sent")
    try require(!verificationFallbackAllowed(session: eofVerifySession, worker: eofVerifyWorker),
                 "EOF-sent verify must not fall back to single-shot")
    let eofVerifyLines = ((try? String(contentsOfFile: eofVerifyLog, encoding: .utf8)) ?? "")
        .split(separator: "\n").count
    try require(eofVerifyLines == 1, "EOF verify resent: \(eofVerifyLines)")
    eofVerifyWorker.shutdown()

    // 17c. worker 未能启动（验证帧未写出）时才允许回退单次进程。
    let unsentWorker = ReportWorker(scriptPath: dir.appendingPathComponent("missing-verify-worker.sh").path)
    let unsentSession = try VerificationSession()
    let unsentOutcome = unsentWorker.tryRequestUnlessBusy(eofVerifyRequest, timeout: 1)
    try require(!unsentOutcome.busy && unsentOutcome.data == nil)
    try require(!unsentWorker.didSendLastRequest)
    try require(verificationFallbackAllowed(session: unsentSession, worker: unsentWorker),
                 "unsent verify should be allowed to fall back")
    unsentWorker.shutdown()

    // 18. 宿主真正退出前先统一异步撤销全部句柄并按共享单调截止时间等待；
    // 外部观察者带超时检查刷新父子 PID 与额外验证句柄均已回收。
    for hostRun in 1...2 {
        let runTag = "exit-host-\(hostRun)"
        let hostParentPid = dir.appendingPathComponent("\(runTag)-parent.pid").path
        let hostChildPid = dir.appendingPathComponent("\(runTag)-child.pid").path
        let hostScript = try writeScript("\(runTag)-group.sh", """
        #!/bin/sh
        echo $$ > "\(hostParentPid)"
        /bin/sh -c 'echo $$ > "\(hostChildPid)"; trap "" TERM; while :; do /bin/sleep 1; done' &
        wait
        """)
        let hostVerifyPid1 = dir.appendingPathComponent("\(runTag)-verify1.pid").path
        let hostVerifyPid2 = dir.appendingPathComponent("\(runTag)-verify2.pid").path
        let hostVerifyScript = try writeScript("\(runTag)-verify.sh", """
        #!/bin/sh
        echo $$ > "$1"
        trap "" TERM
        while :; do /bin/sleep 1; done
        """)
        let hostPermit = dir.appendingPathComponent("\(runTag).permit").path
        try require(FileManager.default.createFile(atPath: hostPermit, contents: nil))
        let hostProcess = Process()
        hostProcess.executableURL = URL(fileURLWithPath: ProcessInfo.processInfo.arguments[0]).standardizedFileURL
        var hostEnv = ProcessInfo.processInfo.environment
        hostEnv["WANE_EXIT_CLEANUP_HOST"] = "1"
        hostEnv["WANE_EXIT_CLEANUP_SCRIPT"] = hostScript
        hostEnv["WANE_EXIT_CLEANUP_WORKER"] = dir.appendingPathComponent("missing-exit-worker.sh").path
        hostEnv["WANE_EXIT_CLEANUP_PERMIT"] = hostPermit
        hostEnv["WANE_EXIT_CLEANUP_PIDFILE"] = hostParentPid
        hostEnv["WANE_EXIT_CLEANUP_VERIFY_SCRIPT"] = hostVerifyScript
        hostEnv["WANE_EXIT_CLEANUP_VERIFY_PID1"] = hostVerifyPid1
        hostEnv["WANE_EXIT_CLEANUP_VERIFY_PID2"] = hostVerifyPid2
        hostProcess.environment = hostEnv
        let hostExitSem = DispatchSemaphore(value: 0)
        hostProcess.terminationHandler = { _ in hostExitSem.signal() }
        let hostStart = Date()
        try hostProcess.run()
        let hostWait = hostExitSem.wait(timeout: .now() + 5.0)
        if hostWait != .success {
            hostProcess.terminationHandler = nil
            hostProcess.terminate()
            Thread.sleep(forTimeInterval: 0.2)
            if hostProcess.isRunning { _ = Darwin.kill(hostProcess.processIdentifier, SIGKILL) }
            throw WorkerSelfTestFailure(message: "\(runTag) host exit exceeded external observer timeout")
        }
        let hostElapsed = Date().timeIntervalSince(hostStart)
        try require(hostProcess.terminationStatus == 0,
                     "host exit status \(hostProcess.terminationStatus)")
        try require(!FileManager.default.fileExists(atPath: hostPermit),
                     "host exit kept refresh permit")
        func readPid(_ path: String) -> Int32 {
            Int32(((try? String(contentsOfFile: path, encoding: .utf8)) ?? "")
                .trimmingCharacters(in: .whitespacesAndNewlines)) ?? 0
        }
        let hostParentValue = readPid(hostParentPid)
        let hostChildValue = readPid(hostChildPid)
        let hostVerifyValue1 = readPid(hostVerifyPid1)
        let hostVerifyValue2 = readPid(hostVerifyPid2)
        try require(hostParentValue > 0, "\(runTag) parent pid missing")
        try require(hostChildValue > 0, "\(runTag) child pid missing")
        try require(hostVerifyValue1 > 0, "\(runTag) verify pid 1 missing")
        try require(hostVerifyValue2 > 0, "\(runTag) verify pid 2 missing")
        // 测试宿主此时已真正退出，由外部观察者带超时检查全部父子 PID。
        try require(waitUntilGone(hostParentValue, timeout: 2),
                     "\(runTag) parent pid \(hostParentValue) survived host exit")
        try require(waitUntilGone(hostChildValue, timeout: 2),
                     "\(runTag) child pid \(hostChildValue) survived host exit")
        try require(waitUntilGone(hostVerifyValue1, timeout: 2),
                     "\(runTag) verify pid \(hostVerifyValue1) survived host exit")
        try require(waitUntilGone(hostVerifyValue2, timeout: 2),
                     "\(runTag) verify pid \(hostVerifyValue2) survived host exit")
        print(String(format: "exit-cleanup host-run=%d host_exit=%.3fs parent_gone=YES child_gone=YES verify_gone=YES",
                     hostRun, hostElapsed))
    }

    print(String(format: "worker self-test ok (shutdown=%.3fs, interrupt=%.3fs, try=%.4fs, timeout=%.3fs, cache_load=%.3fs)",
                 shutElapsed, reqElapsed, tryElapsed, e2, cacheElapsed))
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
