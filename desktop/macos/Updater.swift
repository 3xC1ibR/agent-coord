import Cocoa
#if canImport(Sparkle)
import Sparkle
#endif

enum RibbonUpdatePrompt {
    /// How the running backend treats active work during its own replacement.
    enum Continuity {
        case restartsWork
        case uninterrupted

        var disclosure: String {
            switch self {
            case .restartsWork:
                return "Installing restarts running agents and tools. Eligible conversations continue automatically; approvals and uncertain actions wait for your review."
            case .uninterrupted:
                return "Running conversations and tools continue uninterrupted across the update. Approvals and uncertain actions wait for your review."
            }
        }
    }

    static func alert(version: String?, restartingAgents: Bool, continuity: Continuity = .restartsWork) -> NSAlert {
        let alert = NSAlert()
        alert.messageText = "A new version of Ribbon Field is available"
        let release = version.map { value -> String in
            let parts = value.split(separator: "+", maxSplits: 1)
            let display = parts.count == 2 ? "\(parts[0]) (build \(parts[1]))" : value
            return "Version \(display) is ready to install."
        } ?? "An update is ready to install."
        alert.informativeText = release + "\n\n" + (restartingAgents
            ? continuity.disclosure
            : "Install the update and relaunch Ribbon Field when it is ready.")
        alert.addButton(withTitle: "Install")
        alert.addButton(withTitle: "Skip for Now").keyEquivalent = "\u{1b}"
        return alert
    }
}

#if canImport(Sparkle)
final class RibbonUpdateUserDriver: SPUStandardUserDriver {
    var presentUpdate: (NSAlert) -> NSApplication.ModalResponse = { $0.runModal() }
    override func showUpdateFound(with appcastItem: SUAppcastItem, state: SPUUserUpdateState,
                                  reply: @escaping (SPUUserUpdateChoice) -> Void) {
        guard !appcastItem.isInformationOnlyUpdate else {
            super.showUpdateFound(with: appcastItem, state: state, reply: reply)
            return
        }
        // Close the manual-check progress window before presenting our alert;
        // the standard driver still owns all download and installation UI.
        super.dismissUpdateInstallation()
        let version = appcastItem.displayVersionString == appcastItem.versionString
            ? appcastItem.displayVersionString : appcastItem.displayVersionString + "+" + appcastItem.versionString
        let alert = RibbonUpdatePrompt.alert(version: version, restartingAgents: false)
        reply(presentUpdate(alert) == .alertFirstButtonReturn ? .install : .dismiss)
    }
}
#endif

/// Discovery checks trust and static compatibility only. Live decisions belong
/// to installation: compatible desktop replacement may leave a busy runtime alive.
final class RibbonUpdateGate {
    typealias Preflight = ([String: Any], @escaping (Error?) -> Void) -> Void
    private let compatibility: ([String: Any]) throws -> Void
    private let preflight: Preflight
    private let decisionTimeout: TimeInterval
    private struct StagedItem: Equatable {
        let metadata: String?
        let authenticated: Bool
        let architecture: String?
    }
    private var stagedItem: StagedItem?
    private var generation = 0
    private var stagingError: Error?
    private(set) var pending: [String: Any]?

    init(compatibility: @escaping ([String: Any]) throws -> Void = { _ in },
         decisionTimeout: TimeInterval = 15, preflight: @escaping Preflight) {
        self.compatibility = compatibility
        self.preflight = preflight
        self.decisionTimeout = decisionTimeout
    }

    func validate(metadata: String?, authenticated: Bool, architecture: String?) throws -> [String: Any] {
        guard authenticated, architecture == Self.architecture,
              let data = metadata?.data(using: .utf8),
              let target = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let version = target["runtime_version"] as? String, !version.isEmpty else {
            throw Self.failure("This update has no verified runtime compatibility information.", permanent: true)
        }
        for key in ["runtime_protocol", "ui_protocol_min", "ui_protocol_max", "runtime_schema_min", "runtime_schema_max"] {
            guard let value = target[key] as? NSNumber,
                  CFGetTypeID(value) != CFBooleanGetTypeID(),
                  let integer = target[key] as? Int, integer > 0 else {
                throw Self.failure("This update has invalid runtime compatibility information.", permanent: true)
            }
        }
        guard let uiMin = target["ui_protocol_min"] as? Int,
              let uiMax = target["ui_protocol_max"] as? Int,
              let schemaMin = target["runtime_schema_min"] as? Int,
              let schemaMax = target["runtime_schema_max"] as? Int,
              uiMin <= uiMax, schemaMin <= schemaMax else {
            throw Self.failure("This update has invalid runtime compatibility ranges.", permanent: true)
        }
        try compatibility(target)
        return target
    }

    /// Even an invalid armed installer must block quit until Sparkle aborts it.
    func stage(metadata: String?, authenticated: Bool, architecture: String?) {
        let item = StagedItem(metadata: metadata, authenticated: authenticated, architecture: architecture)
        guard item != stagedItem else { return }
        clear()
        stagedItem = item
        do { pending = try validate(metadata: metadata, authenticated: authenticated, architecture: architecture) }
        catch { stagingError = error }
    }

    func clear() {
        generation += 1
        stagedItem = nil
        pending = nil
        stagingError = nil
    }

    /// Main-queue, exactly-once completion. Never cache an approval between quits
    /// or accept a response to a superseded target/decision. A stalled endpoint
    /// fails closed without blocking the main thread or holding logout forever.
    func recheck(completion: @escaping (Error?) -> Void) {
        generation += 1
        let requestGeneration = generation
        let target = pending
        let invalid = stagingError
        var finished = false
        let finish: (Error?) -> Void = { error in
            DispatchQueue.main.async {
                guard !finished else { return }
                finished = true
                guard self.generation == requestGeneration else {
                    completion(Self.failure("The update changed while its compatibility was being checked. Please try again."))
                    return
                }
                completion(error)
            }
        }
        DispatchQueue.main.async {
            if let invalid = invalid { finish(invalid); return }
            guard let target = target else { finish(nil); return }
            guard self.generation == requestGeneration else { finish(nil); return }
            self.preflight(target, finish)
        }
        DispatchQueue.main.asyncAfter(deadline: .now() + decisionTimeout) {
            finish(Self.failure("The runtime did not respond. The update will wait until its compatibility can be verified."))
        }
    }

    static var architecture: String {
        #if arch(arm64)
        return "arm64"
        #else
        return "x86_64"
        #endif
    }

    static func failure(_ message: String, permanent: Bool = false) -> NSError {
        NSError(domain: "com.agentcoord.desktop.updates", code: permanent ? 2 : 1,
                userInfo: [NSLocalizedDescriptionKey: permanent ? "Update unavailable" : "Update postponed",
                           NSLocalizedRecoverySuggestionErrorKey: message])
    }
}

final class RibbonUpdater: NSObject, NSMenuItemValidation {
    private let gate: RibbonUpdateGate
    var backendUpdateAvailable: (() -> Bool)?
    var backendUpdateInProgress: (() -> Bool)?
    var backendUpdateIdentifier: (() -> String?)?
    var backendUpdateVersion: (() -> String?)?
    var backendUpdateRequiresConfirmation: (() -> Bool)?
    var backendUpdateContinuity: (() -> RibbonUpdatePrompt.Continuity)?
    var applyBackendUpdate: ((@escaping (Error?) -> Void) -> Void)?
    var cancelBackendAuthorization: (() -> Void)?
    var backendUpdateNotice: String?
    private var deferredInstall: (() -> Void)?
    private var started = false
    private var checking = false
    private var resumeRequested = false
    private var resumeUserInitiated = false
    private var decision = 0
    private var notifiedBackendUpdates = Set<String>()
    private var presentingBackendUpdate = false
    private var activeBackendAlert: NSAlert?
    private var activeBackendIdentifier: String?
    private var scheduledBackendOffer: Timer?
    private let presentUpdate: (NSAlert) -> NSApplication.ModalResponse
    private let dismissUpdate: (NSAlert) -> Void
    private(set) var lastDeferral: Error?
    #if canImport(Sparkle)
    private var sparkleUpdater: SPUUpdater?
    private var sparkleUserDriver: RibbonUpdateUserDriver?
    #endif
    #if RIBBON_UPDATER_TESTING
    // Only isolated harness builds expose observation. No alternate trust path.
    var decisionObserver: ((Bool) -> Void)?
    #endif

    init(compatibility: @escaping ([String: Any]) throws -> Void = { _ in },
         presentUpdate: @escaping (NSAlert) -> NSApplication.ModalResponse = { $0.runModal() },
         dismissUpdate: @escaping (NSAlert) -> Void = { alert in
             if NSApp.modalWindow === alert.window {
                 NSApp.stopModal(withCode: .alertSecondButtonReturn)
             }
             alert.window.orderOut(nil)
         },
         preflight: @escaping RibbonUpdateGate.Preflight) {
        gate = RibbonUpdateGate(compatibility: compatibility, preflight: preflight)
        self.presentUpdate = presentUpdate
        self.dismissUpdate = dismissUpdate
        super.init()
    }

    func start() {
        guard !started else { return }
        started = true
        #if canImport(Sparkle)
        guard Self.acceptsConfiguration(Bundle.main.infoDictionary ?? [:]) else { return }
        let driver = RibbonUpdateUserDriver(hostBundle: Bundle.main, delegate: nil)
        let updater = SPUUpdater(hostBundle: Bundle.main, applicationBundle: Bundle.main, userDriver: driver, delegate: self)
        sparkleUserDriver = driver
        sparkleUpdater = updater
        do { try updater.start() }
        catch { NSApp.presentError(error) }
        #endif
    }

    static func acceptsConfiguration(_ info: [String: Any]) -> Bool {
        guard let feed = info["SUFeedURL"] as? String,
              let url = URL(string: feed), acceptsFeedURL(url),
              let key = info["SUPublicEDKey"] as? String, Data(base64Encoded: key)?.count == 32,
              info["SURequireSignedFeed"] as? Bool == true,
              info["SUVerifyUpdateBeforeExtraction"] as? Bool == true,
              info["SUSignedFeedFailureExpirationInterval"] as? Int == 0 else { return false }
        return true
    }

    private static func acceptsFeedURL(_ url: URL) -> Bool {
        guard url.host != nil, url.user == nil, url.password == nil, url.fragment == nil else { return false }
        #if RIBBON_UPDATER_TESTING
        // build.py never defines this; production always requires HTTPS.
        if url.scheme == "http", ["127.0.0.1", "localhost", "[::1]"].contains(url.host!) { return true }
        #endif
        return url.scheme == "https"
    }

    func makeMenuItem() -> NSMenuItem {
        let item = NSMenuItem(title: "Check for Updates…", action: #selector(checkForUpdates(_:)), keyEquivalent: "")
        item.target = self
        return item
    }

    func validateMenuItem(_ menuItem: NSMenuItem) -> Bool {
        if backendUpdateInProgress?() == true {
            menuItem.title = "Updating Backend…"
            menuItem.toolTip = "Waiting for verified activation."
            return false
        }
        if deferredInstall == nil && backendUpdateAvailable?() == true {
            menuItem.title = "Apply Backend Update…"
            menuItem.toolTip = "Restart the backend and continue eligible conversations. Running tools may be interrupted."
            return !checking
        }
        menuItem.title = deferredInstall == nil ? "Check for Updates…" : "Install Update and Relaunch…"
        menuItem.toolTip = lastDeferral.map { ($0 as NSError).localizedRecoverySuggestion ?? $0.localizedDescription } ?? backendUpdateNotice
        #if canImport(Sparkle)
        return !checking && (deferredInstall != nil || sparkleUpdater?.canCheckForUpdates == true)
        #else
        menuItem.toolTip = "Updates are not configured for this development build."
        return false
        #endif
    }

    @objc private func checkForUpdates(_ sender: Any?) {
        if deferredInstall == nil && backendUpdateAvailable?() == true {
            offerBackendUpdate()
            return
        }
        if deferredInstall != nil {
            resumeDeferredInstall(userInitiated: true)
            return
        }
        #if canImport(Sparkle)
        sparkleUpdater?.checkForUpdates()
        #endif
    }

    func notifyBackendUpdate() {
        reconcileActiveBackendAlert()
        guard started, deferredInstall == nil, backendUpdateAvailable?() == true,
              backendUpdateRequiresConfirmation?() == true,
              backendUpdateInProgress?() != true,
              let identifier = backendUpdateIdentifier?(),
              !notifiedBackendUpdates.contains(identifier) else { return }
        offerBackendUpdate()
    }

    /// Reconcile staged backend prompt state from main-queue health polls without
    /// entering NSAlert.runModal inside _dispatch_main_queue_drain.
    func reconcileBackendUpdate(appActive: Bool) {
        reconcileActiveBackendAlert()
        guard appActive, started, deferredInstall == nil,
              !checking, !presentingBackendUpdate, scheduledBackendOffer == nil,
              backendUpdateAvailable?() == true,
              backendUpdateRequiresConfirmation?() == true,
              backendUpdateInProgress?() != true,
              let identifier = backendUpdateIdentifier?(),
              !notifiedBackendUpdates.contains(identifier) else { return }
        let timer = Timer(timeInterval: 0, repeats: false) { [weak self] _ in
            guard let self = self else { return }
            self.scheduledBackendOffer = nil
            self.reconcileActiveBackendAlert()
            guard self.started, self.deferredInstall == nil,
                  self.backendUpdateAvailable?() == true,
                  self.backendUpdateRequiresConfirmation?() == true,
                  self.backendUpdateInProgress?() != true,
                  let pendingIdentifier = self.backendUpdateIdentifier?(),
                  !self.notifiedBackendUpdates.contains(pendingIdentifier) else { return }
            self.offerBackendUpdate()
        }
        scheduledBackendOffer = timer
        RunLoop.main.add(timer, forMode: .default)
    }

    private func reconcileActiveBackendAlert() {
        let currentPending = (deferredInstall == nil && backendUpdateAvailable?() == true && backendUpdateInProgress?() != true)
            ? backendUpdateIdentifier?() : nil
        if let scheduled = scheduledBackendOffer, currentPending == nil {
            scheduled.invalidate()
            scheduledBackendOffer = nil
        }
        if let alert = activeBackendAlert, currentPending == nil || currentPending != activeBackendIdentifier {
            activeBackendAlert = nil
            activeBackendIdentifier = nil
            dismissUpdate(alert)
        }
    }

    private func offerBackendUpdate() {
        scheduledBackendOffer?.invalidate()
        scheduledBackendOffer = nil
        guard !checking, !presentingBackendUpdate, NSApp.modalWindow == nil,
              backendUpdateInProgress?() != true, let apply = applyBackendUpdate else { return }
        let identifier = backendUpdateIdentifier?()
        if let identifier = identifier { notifiedBackendUpdates.insert(identifier) }
        presentingBackendUpdate = true
        let alert = RibbonUpdatePrompt.alert(version: backendUpdateVersion?(), restartingAgents: true,
                                             continuity: backendUpdateContinuity?() ?? .restartsWork)
        if backendUpdateRequiresConfirmation?() != true {
            // Older runtimes may still activate passively at idle. Preserve
            // their manual-restart choices instead of promising a deferral.
            alert.messageText = "Apply backend update?"
            alert.buttons[0].title = "Update and Continue"
            alert.buttons[1].title = "Cancel"
        }
        activeBackendAlert = alert
        activeBackendIdentifier = identifier
        let response = presentUpdate(alert)
        if activeBackendAlert === alert {
            activeBackendAlert = nil
            activeBackendIdentifier = nil
        }
        presentingBackendUpdate = false
        guard response == .alertFirstButtonReturn, backendUpdateAvailable?() == true,
              backendUpdateIdentifier?() == identifier, backendUpdateInProgress?() != true else { return }
        checking = true
        apply { error in
            self.checking = false
            if let error = error { NSApp.presentError(error) }
        }
    }

    private func resumeDeferredInstall(userInitiated: Bool) {
        guard deferredInstall != nil else { return }
        if checking {
            resumeRequested = true
            resumeUserInitiated = resumeUserInitiated || userInitiated
            return
        }
        checking = true
        canTerminateForUpdate { allowed in
            self.checking = false
            if self.resumeRequested {
                let requestedByUser = userInitiated || self.resumeUserInitiated
                self.resumeRequested = false
                self.resumeUserInitiated = false
                self.resumeDeferredInstall(userInitiated: requestedByUser)
                return
            }
            if allowed, let resume = self.deferredInstall {
                self.deferredInstall = nil
                resume()
            } else if userInitiated, let error = self.lastDeferral {
                NSApp.presentError(error)
            }
        }
    }

    /// AppDelegate returns terminateLater and replies with this fresh result for
    /// every termination, including Sparkle, ordinary Quit, and Stop and Quit.
    /// Stop and Quit's preflight must use backend-held authenticated exit proof.
    /// Automatic paths record the reason without a modal alert during logout.
    func canTerminateForUpdate(completion: @escaping (Bool) -> Void) {
        decision += 1
        let request = decision
        gate.recheck { error in
            if self.decision == request { self.lastDeferral = error }
            let allowed = error == nil
            #if RIBBON_UPDATER_TESTING
            self.decisionObserver?(allowed)
            #endif
            completion(allowed)
        }
    }
}

#if canImport(Sparkle)
extension RibbonUpdater: SPUUpdaterDelegate {
    private func stage(_ item: SUAppcastItem) {
        gate.stage(metadata: item.propertiesDictionary["ribbonRuntime"] as? String,
                   authenticated: item.signingValidationStatus == .succeeded,
                   architecture: item.propertiesDictionary["ribbonArchitecture"] as? String)
    }

    func updater(_ updater: SPUUpdater, shouldProceedWithUpdate updateItem: SUAppcastItem,
                 updateCheck: SPUUpdateCheck) throws {
        // Sparkle rejects downgrades; this layer verifies signed target metadata.
        _ = try gate.validate(metadata: updateItem.propertiesDictionary["ribbonRuntime"] as? String,
                              authenticated: updateItem.signingValidationStatus == .succeeded,
                              architecture: updateItem.propertiesDictionary["ribbonArchitecture"] as? String)
    }

    func updater(_ updater: SPUUpdater, shouldPostponeRelaunchForUpdate item: SUAppcastItem,
                 untilInvokingBlock installHandler: @escaping () -> Void) -> Bool {
        stage(item)
        deferredInstall = installHandler
        resumeDeferredInstall(userInitiated: false)
        return true // Sparkle must wait for the asynchronous decision.
    }

    func updater(_ updater: SPUUpdater, willInstallUpdateOnQuit item: SUAppcastItem,
                 immediateInstallationBlock immediateInstallHandler: @escaping () -> Void) -> Bool {
        stage(item)
        deferredInstall = immediateInstallHandler
        // Retain the signed target for ordinary Quit. Do not activate an update
        // merely because a background download completed.
        return true
    }

    func updater(_ updater: SPUUpdater, willInstallUpdate item: SUAppcastItem) {
        stage(item)
        // This callback cannot veto installation. applicationShouldTerminate
        // always requests a fresh decision before Sparkle may replace the app.
    }

    func updater(_ updater: SPUUpdater, didAbortWithError error: Error) {
        cancelBackendAuthorization?()
        deferredInstall = nil
        resumeRequested = false
        resumeUserInitiated = false
        decision += 1
        lastDeferral = nil
        gate.clear()
    }
}
#endif
