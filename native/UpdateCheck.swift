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

    /// 异步并发排空 stdout/stderr，再用信号量做超时等待，彻底避免 >64KB 管道缓冲死锁（CE8）。
    static func run(
        executable: String,
        arguments: [String],
        stdin: Data? = nil,
        timeout: TimeInterval,
        captureStderr: Bool = false
    ) -> Output? {
        ensureSigpipeIgnored()
        let process = Process()
        process.executableURL = URL(fileURLWithPath: executable)
        process.arguments = arguments

        let inPipe = stdin != nil ? Pipe() : nil
        process.standardInput = inPipe ?? FileHandle.nullDevice
        let outPipe = Pipe()
        process.standardOutput = outPipe
        let errPipe = captureStderr ? Pipe() : nil
        process.standardError = errPipe ?? FileHandle.nullDevice

        let done = DispatchSemaphore(value: 0)
        process.terminationHandler = { _ in done.signal() }

        do { try process.run() } catch { return nil }

        if let stdin, let inPipe {
            try? inPipe.fileHandleForWriting.write(contentsOf: stdin)
            try? inPipe.fileHandleForWriting.close()
        }

        var outData = Data()
        var errData = Data()
        let group = DispatchGroup()
        group.enter()
        DispatchQueue.global(qos: .utility).async {
            outData = outPipe.fileHandleForReading.readDataToEndOfFile()
            group.leave()
        }
        if let errPipe {
            group.enter()
            DispatchQueue.global(qos: .utility).async {
                errData = errPipe.fileHandleForReading.readDataToEndOfFile()
                group.leave()
            }
        }

        if done.wait(timeout: .now() + timeout) == .timedOut {
            process.terminate()
            _ = done.wait(timeout: .now() + 2)
            _ = group.wait(timeout: .now() + 1)
            return nil
        }
        group.wait()
        return Output(status: process.terminationStatus, data: captureStderr ? errData : outData)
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
