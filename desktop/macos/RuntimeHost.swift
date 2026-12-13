import Foundation
import Darwin

struct BackendConfiguration: Decodable {
    let python: String
    let database: String?
    let path: String?
    let runtime_protocol: Int
    let runtime_schema_min: Int
    let runtime_schema_max: Int

    func pythonURL(resources: URL) -> URL {
        python.hasPrefix("/") ? URL(fileURLWithPath: python) : resources.appendingPathComponent(python)
    }
    var databasePath: String {
        if let database = database { return database }
        let environment = ProcessInfo.processInfo.environment
        if let configured = environment["AGENT_COORD_DB"], !configured.isEmpty {
            return (configured as NSString).expandingTildeInPath
        }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return ((environment["XDG_STATE_HOME"] ?? home + "/.local/state") as NSString).expandingTildeInPath + "/agent-coord/state.sqlite3"
    }
    var toolPath: String {
        if let path = path { return path }
        let home = FileManager.default.homeDirectoryForCurrentUser.path
        return ([home + "/.local/bin", home + "/.npm-global/bin", "/opt/homebrew/bin", "/usr/local/bin",
                 ProcessInfo.processInfo.environment["PATH"] ?? "", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
            .filter { !$0.isEmpty }.joined(separator: ":")
    }
}

/// A discovered process identity is observational. All controls go through the
/// authenticated runtime helper; the desktop never signals this PID.
struct RuntimeProcess {
    let processIdentifier: Int32
    var isRunning: Bool { kill(processIdentifier, 0) == 0 }
}

final class Backend {
    var process: RuntimeProcess?
    var ready: ((URL) -> Void)?
    var exited: ((String) -> Void)?
    var updateStatus: ((String, Bool) -> Void)?
    var updateAvailable: (() -> Void)?
    private(set) var pendingUpdate: String?
    private(set) var pendingUpdateVersion: String?
    private(set) var pendingUpdateRequiresConfirmation = false
    private(set) var supportsRuntimeUpdates = false
    private(set) var supportsUninterruptedUpdates = false
    private(set) var continuesInterruptedProviders = false
    var updateInProgress: Bool { expectedUpdate != nil }
    private var expectedUpdate: (id: String, payload: String)?
    private var reportedUpdate: String?
    private var lastStatusFailure: String?
    private(set) var logURL: URL
    private var resources: URL?
    private var configuration: BackendConfiguration?
    private var database: String?
    private var python: URL?
    private var helperResources: URL?
    private var edgeOrigin: URL?
    private var lastWebURL: URL?
    private var cachedPayloadKey: String?
    private var cachedPayloadConfig: BackendConfiguration?
    private var cachedPendingPath: String?
    private var cachedPendingVersion: String?
    private var timer: Timer?
    private var polling = false
    private var starting = false
    private var stopping = false
    private var stoppedInstance: String?
    private var instance: String?
    private var failures = 0
    private let worker = DispatchQueue(label: "com.agentcoord.desktop.runtime")
    private lazy var healthSession: URLSession = {
        let config = URLSessionConfiguration.ephemeral
        config.timeoutIntervalForRequest = 1.5
        config.timeoutIntervalForResource = 2.0
        config.waitsForConnectivity = false
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        return URLSession(configuration: config)
    }()

    init(directory: URL) { logURL = directory.appendingPathComponent("backend.log") }

    static func failure(_ message: String) -> NSError {
        NSError(domain: "com.agentcoord.desktop.runtime", code: 1,
                userInfo: [NSLocalizedDescriptionKey: message])
    }

    func validateCompatibility(_ target: [String: Any]) throws {
        guard let config = configuration,
              target["runtime_protocol"] as? Int == config.runtime_protocol,
              let minimum = target["ui_protocol_min"] as? Int,
              let maximum = target["ui_protocol_max"] as? Int,
              minimum <= config.runtime_protocol, maximum >= config.runtime_protocol,
              let schemaMin = target["runtime_schema_min"] as? Int,
              let schemaMax = target["runtime_schema_max"] as? Int,
              schemaMin <= config.runtime_schema_min, schemaMax >= config.runtime_schema_max else {
            throw Self.failure("The update cannot attach to this runtime protocol or database schema.")
        }
    }

    private func command(_ arguments: [String], input: [String: Any]? = nil) throws -> [String: Any] {
        guard let defaultPython = python, let retained = helperResources,
              let config = configuration, let database = database else {
            throw Self.failure("The runtime has not been configured.")
        }
        let resources = arguments.contains("--runtime-bootstrap") ? (self.resources ?? retained) : retained
        let executable = arguments.contains("--runtime-bootstrap")
            ? try JSONDecoder().decode(BackendConfiguration.self,
                from: Data(contentsOf: resources.appendingPathComponent("backend.json"))).pythonURL(resources: resources)
            : defaultPython
        let child = Process(), output = Pipe(), errors = Pipe(), stdin = Pipe()
        child.executableURL = executable
        child.arguments = ["-B", "-u", resources.appendingPathComponent("backend.py").path, "--db", database] + arguments
        var environment = ProcessInfo.processInfo.environment
        for key in Array(environment.keys) where key.hasPrefix("AGENT_COORD_") || key.hasPrefix("RIBBON_RUNTIME_") || key.hasPrefix("ZELLIJ") || key == "CODEX_THREAD_ID" {
            environment.removeValue(forKey: key)
        }
        environment.removeValue(forKey: "PYTHONHOME")
        let username = NSUserName().trimmingCharacters(in: .whitespacesAndNewlines)
        if !username.isEmpty {
            let nonRoot = getuid() != 0
            for key in ["USER", "LOGNAME"] {
                let current = (environment[key] ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
                if current.isEmpty || (nonRoot && current == "root") {
                    environment[key] = username
                }
            }
        }
        environment["PATH"] = config.toolPath
        environment["PYTHONPATH"] = resources.appendingPathComponent("backend").path
        environment["PYTHONNOUSERSITE"] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        child.environment = environment
        child.currentDirectoryURL = FileManager.default.homeDirectoryForCurrentUser
        child.standardInput = stdin
        child.standardOutput = output
        child.standardError = errors
        try child.run()
        let timeout: TimeInterval = arguments.contains("--runtime-bootstrap") || arguments.contains("activate-update") ? 90 : (arguments.contains("stop") ? 35 : 10)
        let stateLock = NSLock()
        var finished = false
        var expired = false
        let deadline = DispatchWorkItem {
            stateLock.lock()
            if finished { stateLock.unlock(); return }
            expired = true
            stateLock.unlock()
            if child.isRunning { child.terminate() }
            DispatchQueue.global().asyncAfter(deadline: .now() + 1) {
                if child.isRunning { kill(child.processIdentifier, SIGKILL) }
            }
        }
        DispatchQueue.global().asyncAfter(deadline: .now() + timeout, execute: deadline)
        if let input = input { stdin.fileHandleForWriting.write(try JSONSerialization.data(withJSONObject: input)) }
        try? stdin.fileHandleForWriting.close()
        let data = output.fileHandleForReading.readDataToEndOfFile()
        let error = errors.fileHandleForReading.readDataToEndOfFile()
        child.waitUntilExit()
        stateLock.lock()
        finished = true
        let timedOut = expired
        stateLock.unlock()
        deadline.cancel()
        try? output.fileHandleForReading.close()
        try? errors.fileHandleForReading.close()
        if timedOut { throw Self.failure("The runtime helper did not respond before its deadline. Try again shortly.") }
        guard child.terminationStatus == 0,
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw Self.failure(String(data: error, encoding: .utf8) ?? "The runtime did not respond.")
        }
        return object
    }

    private func resolvePayloadMetadata(for status: [String: Any]) throws -> (BackendConfiguration?, String?) {
        var resolvedConfig: BackendConfiguration?
        if let instance = status["instance"] as? String, let payload = status["payload"] as? String {
            let key = instance + ":" + payload
            if key == cachedPayloadKey, let cached = cachedPayloadConfig {
                resolvedConfig = cached
            } else {
                let retained = URL(fileURLWithPath: payload)
                let decoded = try JSONDecoder().decode(
                    BackendConfiguration.self,
                    from: Data(contentsOf: retained.appendingPathComponent("backend.json")))
                cachedPayloadKey = key
                cachedPayloadConfig = decoded
                resolvedConfig = decoded
            }
        }
        let pending = status["pending"] as? String
        if pending != cachedPendingPath {
            cachedPendingPath = pending
            cachedPendingVersion = pending.flatMap { path in
                guard let data = try? Data(contentsOf: URL(fileURLWithPath: path).appendingPathComponent("backend.json")),
                      let metadata = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
                return metadata["runtime_version"] as? String
            }
        }
        return (resolvedConfig, cachedPendingVersion)
    }

    func start(resources: URL, configuration: BackendConfiguration, database: String?) throws {
        guard !starting, process == nil else { return }
        self.resources = resources
        self.configuration = configuration
        self.database = database ?? configuration.databasePath
        let canonicalDB = URL(fileURLWithPath: self.database!).resolvingSymlinksInPath()
        logURL = canonicalDB.deletingLastPathComponent().appendingPathComponent("." + canonicalDB.lastPathComponent + ".runtime/runtime.log")
        helperResources = resources
        python = configuration.pythonURL(resources: resources)
        starting = true
        stopping = false
        stoppedInstance = nil
        worker.async {
            do {
                let status = try self.command(["--runtime-bootstrap", "--resources", resources.path, "--runtime-confirm-updates"])
                let (decodedConfig, pendingVersion) = try self.resolvePayloadMetadata(for: status)
                DispatchQueue.main.async {
                    self.starting = false
                    do { try self.accept(status, preloadedConfig: decodedConfig, preloadedPendingVersion: pendingVersion) }
                    catch { self.exited?(error.localizedDescription); return }
                    self.timer?.invalidate()
                    let pollTimer = Timer(timeInterval: 2, repeats: true) { [weak self] _ in self?.poll() }
                    RunLoop.main.add(pollTimer, forMode: .common)
                    self.timer = pollTimer
                }
            } catch { DispatchQueue.main.async { self.starting = false; self.exited?(error.localizedDescription) } }
        }
    }

    private func accept(_ status: [String: Any], preloadedConfig: BackendConfiguration? = nil,
                        preloadedPendingVersion: String? = nil) throws {
        var completedUpdate = false
        var terminalUpdate: (key: String, message: String, failed: Bool)?
        if let update = status["update"] as? [String: Any],
           update["superseded_by"] == nil,
           let identity = update["id"] as? String, let phase = update["phase"] as? String {
            if status["status"] as? String == "preparing" {
                if let target = update["target"] as? String { expectedUpdate = (identity, target) }
                updateStatus?(update["notice"] as? String ?? "Updating backend…", false)
                return
            }
            // The supervisor records the commit before the candidate serves. While the edge
            // still reports the cutover, its payload is the previous backend's, so the update
            // is in progress and cannot yet be compared with its target.
            let activating = phase == "committed" && status["status"] as? String == "updating"
            if !["committed", "rolled-back", "failed"].contains(phase) || activating {
                if let target = update["target"] as? String { expectedUpdate = (identity, target) }
                if let notice = update["notice"] as? String { updateStatus?(notice, false) }
                else { updateStatus?("Updating backend…", false) }
                if status["status"] as? String != "serving" { return }
            } else if reportedUpdate != identity + phase {
                let matches = phase == "committed" && status["status"] as? String == "serving"
                    && update["cancelled"] as? Bool != true
                    && status["payload"] as? String == update["target"] as? String
                if let expected = expectedUpdate, expected.id != identity || (matches && expected.payload != status["payload"] as? String) {
                    throw Self.failure("The active backend does not match the requested update.")
                }
                if phase == "committed" && status["payload"] as? String != update["target"] as? String {
                    throw Self.failure("The active backend does not match the committed update.")
                }
                completedUpdate = expectedUpdate != nil
                let review = update["requires_review"] as? Bool == true
                let message = matches
                    ? (review ? "Backend updated. Work remains paused; inspect native tools before resuming." : "Backend updated. Eligible conversations are continuing.")
                    : (update["error"] as? String ?? "The backend update did not apply.")
                terminalUpdate = (identity + phase, message, !matches || review)
            }
        }
        if status["status"] as? String == "preparing" || status["status"] as? String == "updating" { return }
        let rawPID = (status["pid"] as? Int32) ?? (status["pid"] as? Int).flatMap(Int32.init(exactly:))
        guard let value = status["url"] as? String, let url = URL(string: value),
              url.scheme == "http", url.host == "127.0.0.1", url.port != nil,
              url.user == nil, url.password == nil, url.path == "/",
              let pid = rawPID, let instance = status["instance"] as? String,
              let payload = status["payload"] as? String else { throw Self.failure("Invalid runtime handshake.") }
        let retained = URL(fileURLWithPath: payload)
        let config: BackendConfiguration
        if let preloadedConfig = preloadedConfig {
            config = preloadedConfig
        } else {
            config = try JSONDecoder().decode(
                BackendConfiguration.self,
                from: Data(contentsOf: retained.appendingPathComponent("backend.json")))
        }
        let pending = status["pending"] as? String
        if let preloadedPendingVersion = preloadedPendingVersion {
            pendingUpdateVersion = preloadedPendingVersion
        } else if pending != pendingUpdate {
            pendingUpdateVersion = pending.flatMap { path in
                guard let data = try? Data(contentsOf: URL(fileURLWithPath: path).appendingPathComponent("backend.json")),
                      let metadata = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
                return metadata["runtime_version"] as? String
            }
        }
        let destination = edgeOrigin ?? url
        if edgeOrigin == nil { edgeOrigin = url }
        let changed = lastWebURL != destination
        pendingUpdate = pending
        supportsRuntimeUpdates = (status["runtime_updates"] as? Int ?? 0) >= 1
        supportsUninterruptedUpdates = (status["uninterrupted_updates"] as? Int ?? 0) >= 1
        continuesInterruptedProviders = (status["interrupted_provider_continuation"] as? Int ?? 0) >= 1
        pendingUpdateRequiresConfirmation = (status["runtime_update_prompts"] as? Int ?? 0) >= 1
            && status["pending_confirmation"] as? Bool == true
        self.instance = instance
        process = RuntimeProcess(processIdentifier: pid)
        failures = 0
        lastStatusFailure = nil
        helperResources = retained
        python = config.pythonURL(resources: retained)
        if let database = database {
            let db = URL(fileURLWithPath: database).resolvingSymlinksInPath()
            logURL = db.deletingLastPathComponent().appendingPathComponent("." + db.lastPathComponent + ".runtime/runtime.log")
        }
        if let terminal = terminalUpdate {
            reportedUpdate = terminal.key
            expectedUpdate = nil
            if completedUpdate { updateStatus?(terminal.message, terminal.failed) }
        }
        if changed { lastWebURL = destination; ready?(destination) }
        updateAvailable?()
    }

    private func poll() {
        guard !polling, !stopping, let origin = edgeOrigin else { return }
        polling = true
        let healthURL = origin.appendingPathComponent("_runtime/health")
        let task = healthSession.dataTask(with: healthURL) { [weak self] data, response, error in
            guard let self = self else { return }
            self.worker.async {
                guard error == nil,
                      let http = response as? HTTPURLResponse, http.statusCode == 200,
                      let data = data,
                      let status = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else {
                    let message = error?.localizedDescription ?? "The local runtime health endpoint is unavailable."
                    DispatchQueue.main.async {
                        self.polling = false
                        self.failures += 1
                        if self.failures == 15 {
                            self.process = nil
                            self.lastWebURL = nil
                            self.exited?(message)
                        }
                    }
                    return
                }
                do {
                    let (decodedConfig, pendingVersion) = try self.resolvePayloadMetadata(for: status)
                    DispatchQueue.main.async {
                        self.polling = false
                        do {
                            try self.accept(status, preloadedConfig: decodedConfig, preloadedPendingVersion: pendingVersion)
                        } catch {
                            if self.lastStatusFailure != error.localizedDescription {
                                self.lastStatusFailure = error.localizedDescription
                                self.updateStatus?(error.localizedDescription, true)
                            }
                        }
                    }
                } catch {
                    DispatchQueue.main.async {
                        self.polling = false
                        if self.lastStatusFailure != error.localizedDescription {
                            self.lastStatusFailure = error.localizedDescription
                            self.updateStatus?(error.localizedDescription, true)
                        }
                    }
                }
            }
        }
        task.resume()
    }

    func preflight(_ target: [String: Any], completion: @escaping (Error?) -> Void) {
        do { try validateCompatibility(target) } catch { completion(error); return }
        worker.async {
            do {
                var input: [String: Any] = ["target": target, "authorize_restart": true]
                if let proof = self.stoppedInstance { input["stopped_instance"] = proof }
                _ = try self.command(["--runtime-command", "decision"], input: input)
                DispatchQueue.main.async { completion(nil) }
            } catch { DispatchQueue.main.async { completion(error) } }
        }
    }

    func applyUpdate(completion: @escaping (Error?) -> Void) {
        guard supportsRuntimeUpdates, let payload = pendingUpdate else {
            completion(Self.failure("No supported backend update is staged.")); return
        }
        if expectedUpdate != nil { completion(Self.failure("The requested backend update is still being observed.")); return }
        let request = UUID().uuidString
        expectedUpdate = (request, payload)
        worker.async {
            do {
                let result = try self.command(["--runtime-command", "activate-update"],
                    input: ["request_id": request, "payload": payload])
                guard let update = result["update"] as? [String: Any], update["id"] as? String == request else {
                    throw Self.failure("The runtime did not confirm the update request.")
                }
                DispatchQueue.main.async {
                    self.pendingUpdate = nil
                    self.updateStatus?("Updating backend…", false)
                    completion(nil)
                }
            } catch { DispatchQueue.main.async { self.expectedUpdate = nil; completion(error) } }
        }
    }

    func cancelUpdateAuthorization() {
        worker.async { _ = try? self.command(["--runtime-command", "cancel-update-authorization"]) }
    }

    func stop(completion: @escaping (Error?) -> Void) {
        stopping = true
        timer?.invalidate()
        timer = nil
        worker.async {
            do {
                let status = try self.command(["--runtime-command", "stop"])
                guard status["status"] as? String == "stopped" else { throw Self.failure("Runtime exit was not confirmed.") }
                DispatchQueue.main.async {
                    self.stoppedInstance = status["instance"] as? String
                    self.process = nil
                    self.edgeOrigin = nil
                    self.lastWebURL = nil
                    completion(nil)
                }
            } catch { DispatchQueue.main.async {
                self.stopping = false
                let pollTimer = Timer(timeInterval: 2, repeats: true) { [weak self] _ in self?.poll() }
                RunLoop.main.add(pollTimer, forMode: .common)
                self.timer = pollTimer
                completion(error)
            } }
        }
    }

    func detach() {
        timer?.invalidate()
        timer = nil
        healthSession.invalidateAndCancel()
    }
}
