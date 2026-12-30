// 通用防死锁子进程执行器 + GitHub Release 版本检查与安装包准备。

import Darwin
import Foundation

enum ProcessRunner {
    private static let sigpipeOnce: Void = { signal(SIGPIPE, SIG_IGN) }()

    static func ensureSigpipeIgnored() { _ = sigpipeOnce }

    struct Output {
        let status: Int32
        let data: Data
    }

    /// 在独立进程组（pgid == pid）里启动的子进程句柄。
    /// 超时、取消、父进程正常退出后都按进程组清理，子孙进程不会残留。
    final class Handle {
        let pid: pid_t
        private let captureStderr: Bool
        private let outHandle: FileHandle
        private let errHandle: FileHandle?
        private let group = DispatchGroup()
        private let dataLock = NSLock()
        private var outData = Data()
        private var errData = Data()
        private let stateLock = NSLock()
        private var cancelled = false
        private var didReap = false
        private var waitStatus: Int32 = 0
        private var handlesClosed = false
        private let cleanupLock = NSLock()
        private var cleanupStarted = false
        private var cleanupDone = false

        fileprivate init(pid: pid_t, outFD: Int32, errFD: Int32?, captureStderr: Bool) {
            self.pid = pid
            self.captureStderr = captureStderr
            self.outHandle = FileHandle(fileDescriptor: outFD, closeOnDealloc: false)
            self.errHandle = errFD.map { FileHandle(fileDescriptor: $0, closeOnDealloc: false) }
            startReaders()
        }

        deinit {
            closeHandles()
        }

        private func startReaders() {
            let outH = outHandle
            group.enter()
            DispatchQueue.global(qos: .utility).async { [weak self] in
                let data = outH.readDataToEndOfFile()
                if let self {
                    self.dataLock.lock()
                    self.outData = data
                    self.dataLock.unlock()
                }
                self?.group.leave()
            }
            if let errH = errHandle {
                group.enter()
                DispatchQueue.global(qos: .utility).async { [weak self] in
                    let data = errH.readDataToEndOfFile()
                    if let self {
                        self.dataLock.lock()
                        self.errData = data
                        self.dataLock.unlock()
                    }
                    self?.group.leave()
                }
            }
        }

        private var isCancelled: Bool {
            stateLock.lock()
            defer { stateLock.unlock() }
            return cancelled
        }

        /// 普通撤权只后台清理，不阻塞调用线程（日常锁屏/离线路径保持异步）。
        func cancel() {
            stateLock.lock()
            cancelled = true
            stateLock.unlock()
            startCleanupIfNeeded()
        }

        /// 先异步启动清理，再只等到单调截止时间；不会在调用线程同步跑清理或阻塞 waitpid。
        @discardableResult
        func cancelAndWait(timeout: TimeInterval = 3.0) -> Bool {
            cancel()
            return waitForCleanup(until: ProcessRunner.monotonicDeadline(after: timeout))
        }

        @discardableResult
        func cancelAndWait(until deadline: TimeInterval) -> Bool {
            cancel()
            return waitForCleanup(until: deadline)
        }

        private func startCleanupIfNeeded() {
            cleanupLock.lock()
            if cleanupStarted {
                cleanupLock.unlock()
                return
            }
            cleanupStarted = true
            cleanupLock.unlock()
            DispatchQueue.global(qos: .utility).async { [self] in
                terminateGroupWithGrace()
                cleanupLock.lock()
                cleanupDone = true
                cleanupLock.unlock()
            }
        }

        @discardableResult
        func waitForCleanup(until deadline: TimeInterval) -> Bool {
            while true {
                if cleanupFinished { return true }
                let remaining = deadline - ProcessRunner.monotonicNow()
                if remaining <= 0 { return false }
                Thread.sleep(forTimeInterval: min(0.005, remaining))
            }
        }

        @discardableResult
        func waitForCleanup(timeout: TimeInterval = 3.0) -> Bool {
            waitForCleanup(until: ProcessRunner.monotonicDeadline(after: timeout))
        }

        fileprivate var cleanupFinished: Bool {
            cleanupLock.lock()
            defer { cleanupLock.unlock() }
            return cleanupDone
        }

        private func reapStatus() -> Int32? {
            stateLock.lock()
            defer { stateLock.unlock() }
            if didReap { return waitStatus }
            var status: Int32 = 0
            let result = waitpid(pid, &status, WNOHANG)
            if result == pid {
                didReap = true
                let low = status & 0x7f
                if low == 0 {
                    waitStatus = (status >> 8) & 0xff
                } else if low != 0x7f {
                    waitStatus = 128 + low
                } else {
                    waitStatus = -1
                }
                return waitStatus
            }
            if result < 0 && errno == ECHILD {
                didReap = true
                waitStatus = -1
                return waitStatus
            }
            return nil
        }

        private func closeHandles() {
            stateLock.lock()
            if handlesClosed {
                stateLock.unlock()
                return
            }
            handlesClosed = true
            stateLock.unlock()
            try? outHandle.close()
            try? errHandle?.close()
        }

        private func outputData() -> Data {
            dataLock.lock()
            defer { dataLock.unlock() }
            return captureStderr ? errData : outData
        }

        /// 等待退出；返回 nil 表示启动失败、超时或已被取消。
        func wait(timeout: TimeInterval? = nil, cancelled: (() -> Bool)? = nil) -> Output? {
            let deadline = timeout.map { ProcessRunner.monotonicDeadline(after: $0) }
            while true {
                if isCancelled || (cancelled?() == true) {
                    cancel()
                    waitForCleanup()
                    _ = group.wait(timeout: .now() + 1.0)
                    closeHandles()
                    return nil
                }
                if let status = reapStatus() {
                    finishGroup()
                    _ = group.wait(timeout: .now() + 1.0)
                    closeHandles()
                    if isCancelled { return nil }
                    return Output(status: status, data: outputData())
                }
                if let deadline, ProcessRunner.monotonicNow() >= deadline {
                    terminateGroupWithGrace()
                    _ = group.wait(timeout: .now() + 1.0)
                    closeHandles()
                    return nil
                }
                Thread.sleep(forTimeInterval: 0.01)
            }
        }

        private func finishGroup() {
            if ProcessRunner.groupAlive(pid) {
                terminateGroupWithGrace()
            }
        }

        /// 先给内层清理留足时间，再强杀残留组并回收僵尸，避免外层过早 SIGKILL 导致子孙逃逸。
        private func terminateGroupWithGrace() {
            guard ProcessRunner.groupAlive(pid) else { return }
            ProcessRunner.signalGroup(pid, SIGTERM)
            let deadline = ProcessRunner.monotonicDeadline(after: ProcessRunner.groupTermGrace)
            while ProcessRunner.monotonicNow() < deadline {
                _ = reapStatus()
                if !ProcessRunner.groupAlive(pid) { return }
                let remaining = deadline - ProcessRunner.monotonicNow()
                if remaining <= 0 { break }
                Thread.sleep(forTimeInterval: min(0.01, remaining))
            }
            ProcessRunner.signalGroup(pid, SIGKILL)
            reapAfterSignal()
        }

        /// 信号清理后回收子进程僵尸，保证 PID 不再占用。
        private func reapAfterSignal() {
            let deadline = ProcessRunner.monotonicDeadline(after: 1.0)
            while ProcessRunner.monotonicNow() < deadline {
                if reapStatus() != nil { return }
                let remaining = deadline - ProcessRunner.monotonicNow()
                if remaining <= 0 { break }
                Thread.sleep(forTimeInterval: min(0.01, remaining))
            }
            _ = Darwin.kill(pid, SIGKILL)
            var status: Int32 = 0
            _ = waitpid(pid, &status, 0)
            stateLock.lock()
            if !didReap {
                didReap = true
                waitStatus = 137
            }
            stateLock.unlock()
        }
    }

    /// 单调时钟（秒），供共享退出截止时间使用，不受系统墙钟跳变影响。
    static func monotonicNow() -> TimeInterval {
        TimeInterval(DispatchTime.now().uptimeNanoseconds) / 1_000_000_000.0
    }

    static func monotonicDeadline(after timeout: TimeInterval) -> TimeInterval {
        monotonicNow() + max(0, timeout)
    }

    /// 等待一组已撤销句柄的清理完成；所有句柄共享同一单调截止时间，不逐句柄累加预算。
    @discardableResult
    static func waitForCleanup(of handles: [Handle], until deadline: TimeInterval) -> Bool {
        guard !handles.isEmpty else { return true }
        while true {
            if handles.allSatisfy({ $0.cleanupFinished }) { return true }
            let remaining = deadline - monotonicNow()
            if remaining <= 0 { return false }
            Thread.sleep(forTimeInterval: min(0.005, remaining))
        }
    }

    private static func groupAlive(_ pgid: pid_t) -> Bool {
        if Darwin.kill(-pgid, 0) == 0 { return true }
        return errno != ESRCH
    }

    /// 只按进程组发信号；子进程由 posix_spawn 的 POSIX_SPAWN_SETPGROUP 建立独立组。
    static func signalGroup(_ pgid: pid_t, _ sig: Int32) {
        _ = Darwin.kill(-pgid, sig)
    }

    /// 同步回收整个进程组：先 SIGTERM，按截止时间确认退出，否则 SIGKILL 并回收。
    static func terminateGroupWithGrace(_ pgid: pid_t, grace: TimeInterval = 0.2) {
        guard pgid > 0 else { return }
        var status: Int32 = 0
        if waitpid(pgid, &status, WNOHANG) == pgid { return }
        if errno == ECHILD { return }
        if !groupAlive(pgid) { return }
        signalGroup(pgid, SIGTERM)
        let deadline = monotonicDeadline(after: grace)
        while monotonicNow() < deadline {
            let r = waitpid(pgid, &status, WNOHANG)
            if r == pgid || r < 0 { return }
            if !groupAlive(pgid) { return }
            let remaining = deadline - monotonicNow()
            if remaining <= 0 { break }
            Thread.sleep(forTimeInterval: min(0.01, remaining))
        }
        signalGroup(pgid, SIGKILL)
        let reapDeadline = monotonicDeadline(after: 1.0)
        while monotonicNow() < reapDeadline {
            let r = waitpid(pgid, &status, WNOHANG)
            if r == pgid || r < 0 { return }
            let remaining = reapDeadline - monotonicNow()
            if remaining <= 0 { break }
            Thread.sleep(forTimeInterval: min(0.01, remaining))
        }
        _ = Darwin.kill(pgid, SIGKILL)
        _ = waitpid(pgid, &status, 0)
    }

    /// 覆盖内层信号处理 + 进程组清理 0.1+0.2 秒预算，避免外层抢先用 SIGKILL 中断内层回收。
    static let groupTermGrace: TimeInterval = 0.5

    private struct PipePair {
        let read: Int32
        let write: Int32
    }

    private static func makePipe() -> PipePair? {
        var fds: [Int32] = [-1, -1]
        guard pipe(&fds) == 0 else { return nil }
        _ = fcntl(fds[0], F_SETFD, FD_CLOEXEC)
        _ = fcntl(fds[1], F_SETFD, FD_CLOEXEC)
        return PipePair(read: fds[0], write: fds[1])
    }

    /// 启动子进程并建立新进程组；stdout/stderr 异步排空，stdin 写完即关。
    static func launch(
        executable: String,
        arguments: [String],
        stdin: Data? = nil,
        captureStderr: Bool = false
    ) -> Handle? {
        ensureSigpipeIgnored()
        let outPipe = makePipe()
        guard let outPipe else { return nil }
        let errPipe = captureStderr ? makePipe() : nil
        if captureStderr && errPipe == nil {
            close(outPipe.read)
            close(outPipe.write)
            return nil
        }
        let inPipe = stdin != nil ? makePipe() : nil
        if stdin != nil && inPipe == nil {
            close(outPipe.read)
            close(outPipe.write)
            if let errPipe { close(errPipe.read); close(errPipe.write) }
            return nil
        }

        var actions: posix_spawn_file_actions_t?
        var attr: posix_spawnattr_t?
        guard posix_spawn_file_actions_init(&actions) == 0,
              posix_spawnattr_init(&attr) == 0 else { return nil }
        defer {
            posix_spawn_file_actions_destroy(&actions)
            posix_spawnattr_destroy(&attr)
        }

        posix_spawnattr_setflags(&attr, Int16(POSIX_SPAWN_SETPGROUP))
        posix_spawnattr_setpgroup(&attr, 0)

        if let inPipe {
            posix_spawn_file_actions_adddup2(&actions, inPipe.read, STDIN_FILENO)
            posix_spawn_file_actions_addclose(&actions, inPipe.read)
            posix_spawn_file_actions_addclose(&actions, inPipe.write)
        } else {
            posix_spawn_file_actions_addopen(&actions, STDIN_FILENO, "/dev/null", O_RDONLY, 0)
        }
        posix_spawn_file_actions_adddup2(&actions, outPipe.write, STDOUT_FILENO)
        posix_spawn_file_actions_addclose(&actions, outPipe.read)
        posix_spawn_file_actions_addclose(&actions, outPipe.write)
        if let errPipe {
            posix_spawn_file_actions_adddup2(&actions, errPipe.write, STDERR_FILENO)
            posix_spawn_file_actions_addclose(&actions, errPipe.read)
            posix_spawn_file_actions_addclose(&actions, errPipe.write)
        } else {
            posix_spawn_file_actions_addopen(&actions, STDERR_FILENO, "/dev/null", O_WRONLY, 0)
        }

        let argvStrings = [executable] + arguments
        var cargs: [UnsafeMutablePointer<CChar>?] = argvStrings.map { strdup($0) } + [nil]
        defer { for ptr in cargs { free(ptr) } }

        var pid: pid_t = 0
        let spawnResult = posix_spawn(&pid, executable, &actions, &attr, &cargs, environ)

        // 父进程只保留自己需要的管道端。
        close(outPipe.write)
        if let errPipe { close(errPipe.write) }
        if let inPipe { close(inPipe.read) }

        guard spawnResult == 0 else {
            close(outPipe.read)
            if let errPipe { close(errPipe.read) }
            if let inPipe { close(inPipe.write) }
            return nil
        }

        if let stdin, let inPipe {
            stdin.withUnsafeBytes { raw in
                guard let base = raw.baseAddress else { return }
                var written = 0
                while written < raw.count {
                    let n = Darwin.write(inPipe.write, base.advanced(by: written), raw.count - written)
                    if n > 0 {
                        written += n
                    } else if n < 0 && errno == EINTR {
                        continue
                    } else {
                        break
                    }
                }
            }
            close(inPipe.write)
        }

        return Handle(pid: pid, outFD: outPipe.read, errFD: errPipe?.read, captureStderr: captureStderr)
    }

    /// 异步并发排空 stdout/stderr，超时/取消时清理整个进程组。
    static func run(
        executable: String,
        arguments: [String],
        stdin: Data? = nil,
        timeout: TimeInterval,
        captureStderr: Bool = false,
        cancelled: (() -> Bool)? = nil
    ) -> Output? {
        guard let handle = launch(executable: executable, arguments: arguments,
                                  stdin: stdin, captureStderr: captureStderr) else { return nil }
        return handle.wait(timeout: timeout, cancelled: cancelled)
    }
}

struct ReleaseNotice: Equatable {
    let tag: String
    let url: URL
    let zip: URL?
    let sha256: URL?
}

enum ReleaseCheckOutcome: Equatable {
    case update(ReleaseNotice)
    case upToDate
    case failed
}

enum StageResult: Equatable {
    case ready(URL)
    case failed(String)
}

enum ReleaseCheck {
    private static let checkTimeout: TimeInterval = 12
    private static let stageTimeout: TimeInterval = 90

    static func currentMarketingVersion() -> String? {
        guard let v = Bundle.main.object(forInfoDictionaryKey: "CFBundleShortVersionString") as? String else { return nil }
        let s = v.trimmingCharacters(in: .whitespacesAndNewlines)
        return s.isEmpty ? nil : s
    }

    static func run(scriptPath: String, current: String) -> ReleaseCheckOutcome {
        guard let out = ProcessRunner.run(executable: scriptPath, arguments: ["--check-release", current], timeout: checkTimeout),
              out.status == 0 else { return .failed }
        return parse(out.data)
    }

    static func stage(scriptPath: String, zip: URL, sha: URL) -> StageResult {
        guard let out = ProcessRunner.run(
            executable: scriptPath,
            arguments: ["--stage-release", zip.absoluteString, sha.absoluteString],
            timeout: stageTimeout
        ) else {
            return .failed("下载超时。没有改动当前安装。")
        }
        guard out.status == 0, let body = try? JSONDecoder().decode(StageBody.self, from: out.data) else {
            return .failed("更新准备失败。没有改动当前安装。")
        }
        if body.ok, let root = body.root, let staged = stagedRoot(root) { return .ready(staged) }
        let msg = body.error?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
        return .failed(msg.isEmpty ? "更新准备失败。没有改动当前安装。" : msg)
    }

    private struct Response: Decodable {
        let ok: Bool; let update: Bool?; let tag: String?; let url: String?; let zip: String?; let sha256: String?
    }
    private struct StageBody: Decodable { let ok: Bool; let root: String?; let error: String? }

    private static func parse(_ data: Data) -> ReleaseCheckOutcome {
        guard let body = try? JSONDecoder().decode(Response.self, from: data), body.ok, let update = body.update else {
            return .failed
        }
        guard update else { return .upToDate }
        guard let tag = body.tag, let urlStr = body.url, let url = releaseURL(urlStr) else { return .failed }
        let zip = body.zip.flatMap(assetURL), sha = body.sha256.flatMap(assetURL)
        let pair = zip != nil && sha != nil
        return .update(ReleaseNotice(tag: tag, url: url, zip: pair ? zip : nil, sha256: pair ? sha : nil))
    }

    private static func githubURL(_ string: String, prefix: String) -> (url: URL, rest: Substring)? {
        guard let c = URLComponents(string: string),
              c.scheme == "https", c.host == "github.com",
              c.user == nil, c.password == nil, c.port == nil, c.query == nil,
              c.path.hasPrefix(prefix), let url = c.url else { return nil }
        return (url, c.path.dropFirst(prefix.count))
    }

    private static func releaseURL(_ string: String) -> URL? {
        guard let (url, tag) = githubURL(string, prefix: "/sanjings/wane/releases/tag/"),
              !tag.isEmpty, !tag.contains("/"), !tag.contains("..") else { return nil }
        return url
    }

    private static func assetURL(_ string: String) -> URL? {
        guard let (url, rest) = githubURL(string, prefix: "/sanjings/wane/releases/download/") else { return nil }
        let pieces = rest.split(separator: "/", maxSplits: 1, omittingEmptySubsequences: false)
        guard pieces.count == 2 else { return nil }
        let tag = pieces[0], name = pieces[1]
        guard !tag.isEmpty, !tag.contains(".."), !name.contains(".."), !name.contains("/") else { return nil }
        guard name.hasPrefix("Wane-") && (name.hasSuffix("-macos.zip") || name.hasSuffix("-macos.zip.sha256")) else { return nil }
        return url
    }

    private static func stagedRoot(_ path: String) -> URL? {
        guard path.hasPrefix("/") else { return nil }
        let resolved = URL(fileURLWithPath: path, isDirectory: true).resolvingSymlinksInPath()
        let temp = URL(fileURLWithPath: NSTemporaryDirectory(), isDirectory: true).resolvingSymlinksInPath()
        let prefix = temp.path.hasSuffix("/") ? temp.path : temp.path + "/"
        guard resolved.path.hasPrefix(prefix),
              resolved.deletingLastPathComponent().lastPathComponent.hasPrefix("quota-staged-"),
              FileManager.default.fileExists(atPath: resolved.appendingPathComponent("Wane.app/Contents/MacOS/wane").path)
        else { return nil }
        return resolved
    }
}
