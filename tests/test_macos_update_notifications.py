from __future__ import annotations

from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from swift_compilation import run_swift_compiler

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(sys.platform == "darwin" and shutil.which("xcrun"), "requires native AppKit")
class UpdateNotificationTests(unittest.TestCase):
    def test_install_deferral_deduplication_and_changed_targets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.swift"
            main.write_text(r'''import Cocoa
let application = NSApplication.shared
application.setActivationPolicy(.prohibited)
var identifier: String? = "first"
var supported = true
var inProgress = false
var choice = NSApplication.ModalResponse.alertSecondButtonReturn
var alerts = 0, installs = 0
var replaceDuringPrompt = false
let updater = RibbonUpdater(presentUpdate: { alert in
    alerts += 1
    let expectedButtons = supported ? ["Install", "Skip for Now"] : ["Update and Continue", "Cancel"]
    precondition(alert.buttons.map { $0.title } == expectedButtons)
    precondition(alert.informativeText.contains("0.1.5 (build 41)"))
    precondition(alert.buttons[1].keyEquivalent == "\u{1b}")
    if replaceDuringPrompt { identifier = "replacement" }
    return choice
}, preflight: { _, reply in reply(nil) })
updater.backendUpdateIdentifier = { identifier }
updater.backendUpdateVersion = { "0.1.5+41" }
updater.backendUpdateAvailable = { identifier != nil }
updater.backendUpdateRequiresConfirmation = { supported }
updater.backendUpdateInProgress = { inProgress }
updater.applyBackendUpdate = { reply in installs += 1; inProgress = true; reply(nil) }
updater.start()
updater.notifyBackendUpdate()
precondition(alerts == 1 && installs == 0)
for _ in 0..<5 { updater.notifyBackendUpdate() }
precondition(alerts == 1 && installs == 0, "Repeated polls reopened a skipped update")
let menu = updater.makeMenuItem()
precondition(updater.validateMenuItem(menu), "Skip removed the manual update action")
choice = .alertFirstButtonReturn
_ = updater.perform(menu.action, with: nil)
precondition(alerts == 2 && installs == 1)
identifier = "second"
updater.notifyBackendUpdate()
precondition(alerts == 2, "A second dialog appeared while updating")
inProgress = false
supported = false
updater.notifyBackendUpdate()
precondition(alerts == 2, "An older runtime offered a deferral it cannot enforce")
supported = true
replaceDuringPrompt = true
updater.notifyBackendUpdate()
precondition(alerts == 3 && installs == 1, "Install accepted a target that changed while the dialog was open")
replaceDuringPrompt = false
updater.notifyBackendUpdate()
precondition(alerts == 4 && installs == 2, "A newer available target was not offered")
// Manual restart remains available on old runtimes without claiming Skip works.
inProgress = false
supported = false
identifier = "legacy"
choice = .alertSecondButtonReturn
_ = updater.perform(menu.action, with: nil)
precondition(alerts == 5 && installs == 2)
''')
            binary = root / "update-notification-test"
            result = run_swift_compiler(
                ["xcrun", "swiftc", "-swift-version", "5", str(ROOT / "desktop/macos/Updater.swift"), str(main), "-o", str(binary)],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=15)
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_reconcile_drains_main_queue_during_modal_and_dismisses_externally_committed_updates(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            main = root / "main.swift"
            main.write_text(r'''import Cocoa
let application = NSApplication.shared
application.setActivationPolicy(.prohibited)
var identifier: String? = "candidate-a"
var inProgress = false
var modalSpinning = false
var mainQueueDrainedDuringModal = false
var presentedAlerts = 0
var dismissedAlerts = 0
var installs = 0

var updater: RibbonUpdater!
updater = RibbonUpdater(
    presentUpdate: { _ in
        presentedAlerts += 1
        modalSpinning = true
        // Queue a DispatchQueue.main work item while the modal loop is active.
        // Calling presentUpdate inside _dispatch_main_queue_drain would deadlock this block.
        DispatchQueue.main.async {
            mainQueueDrainedDuringModal = true
        }
        // Each wait ends on its event. The limit only bounds a wait whose event never arrives:
        // on a loaded host a single run loop pass has stalled for more than three seconds.
        let limit = Date().addingTimeInterval(30.0)
        while !mainQueueDrainedDuringModal && Date() < limit {
            RunLoop.main.run(mode: .modalPanel, before: Date().addingTimeInterval(0.005))
        }
        precondition(mainQueueDrainedDuringModal, "DispatchQueue.main did not drain while backend update modal was active")
        // Simulate Backend's .common-mode health poll observing an external commit while inactive.
        // It is scheduled after the queued item has run: a pass services one source, so after a
        // stall the outcome must not depend on which of the two that pass happens to service.
        let healthPoll = Timer(timeInterval: 0.02, repeats: false) { _ in
            identifier = nil
            updater.reconcileBackendUpdate(appActive: false)
        }
        RunLoop.main.add(healthPoll, forMode: .common)
        while modalSpinning && Date() < limit {
            RunLoop.main.run(mode: .modalPanel, before: Date().addingTimeInterval(0.005))
        }
        precondition(!modalSpinning, "Stale backend update modal was not dismissed when pending cleared")
        return .alertSecondButtonReturn
    },
    dismissUpdate: { _ in
        dismissedAlerts += 1
        modalSpinning = false
    },
    preflight: { _, reply in reply(nil) }
)
updater.backendUpdateIdentifier = { identifier }
updater.backendUpdateVersion = { "0.1.92+146" }
updater.backendUpdateAvailable = { identifier != nil }
updater.backendUpdateRequiresConfirmation = { true }
updater.backendUpdateInProgress = { inProgress }
updater.applyBackendUpdate = { reply in installs += 1; inProgress = true; reply(nil) }
updater.start()

var finished = false
DispatchQueue.main.async {
    updater.reconcileBackendUpdate(appActive: true)
}
let overallDeadline = Date().addingTimeInterval(60.0)
while !finished && Date() < overallDeadline {
    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
    if presentedAlerts == 1 && dismissedAlerts == 1 && !modalSpinning {
        finished = true
    }
}
precondition(finished, "Scheduled backend update modal did not complete reconciliation cycle")
precondition(mainQueueDrainedDuringModal, "DispatchQueue.main did not drain while backend update modal was active")
precondition(installs == 0, "Externally cleared update unexpectedly invoked applyBackendUpdate")

// Also verify a scheduled offer is cancelled before presentation if pending clears first.
identifier = "candidate-b"
var cancellationReconciled = false
DispatchQueue.main.async {
    updater.reconcileBackendUpdate(appActive: true)
    identifier = nil
    updater.reconcileBackendUpdate(appActive: false)
    cancellationReconciled = true
}
let cancellationLimit = Date().addingTimeInterval(30.0)
while !cancellationReconciled && Date() < cancellationLimit {
    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
}
precondition(cancellationReconciled, "Scheduled backend update offer was not reconciled")
// The offer was scheduled without delay, so it would be presented in the next passes if it
// were still pending. Passes are counted because a stalled pass consumes a fixed time window.
for _ in 0..<15 {
    RunLoop.main.run(mode: .default, before: Date().addingTimeInterval(0.01))
}
precondition(presentedAlerts == 1, "Cancelled pending update still presented a modal prompt")
''')
            binary = root / "reconcile-modal-test"
            result = run_swift_compiler(
                ["xcrun", "swiftc", "-swift-version", "5", str(ROOT / "desktop/macos/Updater.swift"), str(main), "-o", str(binary)],
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            result = subprocess.run([str(binary)], capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(sys.platform == "darwin" and os.environ.get("RIBBON_SPARKLE_TEST_CACHE"),
                     "set RIBBON_SPARKLE_TEST_CACHE for signed feed acceptance")
class PublishedUpdateNotificationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import json
        from unittest.mock import patch
        from test_macos_updater import RealSparkleTests
        # Framework extraction replaces its destination; keep this acceptance
        # fixture independent of any other test process using the shared cache.
        cache = tempfile.TemporaryDirectory(prefix="ribbon-notification-framework-")
        cls.addClassCleanup(cache.cleanup)
        specification = json.loads((ROOT / "desktop/macos/sparkle-runtime.json").read_text())
        shutil.copyfile(Path(os.environ["RIBBON_SPARKLE_TEST_CACHE"]) / specification["filename"],
                        Path(cache.name) / specification["filename"])
        with patch.dict(os.environ, RIBBON_SPARKLE_TEST_CACHE=cache.name):
            RealSparkleTests.setUpClass.__func__(cls)
        main = cls.root / "main.swift"
        main.write_text(r'''import Cocoa
import Sparkle
let application = NSApplication.shared
application.setActivationPolicy(.prohibited)
var prompts = 0, cycles = 0
let ribbon = RibbonUpdater { _, _ in fatalError("Deferring discovery must not request installation") }
let driver = RibbonUpdateUserDriver(hostBundle: Bundle.main, delegate: nil)
driver.presentUpdate = { alert in
    prompts += 1
    precondition(alert.buttons.map { $0.title } == ["Install", "Skip for Now"])
    return .alertSecondButtonReturn
}
var updater: SPUUpdater!
func finish(_ event: String) {
    let data = try! JSONSerialization.data(withJSONObject: ["event": event, "prompts": prompts, "cycles": cycles])
    print(String(data: data, encoding: .utf8)!)
    fflush(stdout)
    exit(0)
}
final class Completion: NSObject, SPUUpdaterDelegate {
    func updater(_ updater: SPUUpdater, shouldProceedWithUpdate item: SUAppcastItem, updateCheck: SPUUpdateCheck) throws {
        try ribbon.updater(updater, shouldProceedWithUpdate: item, updateCheck: updateCheck)
    }
    func updater(_ updater: SPUUpdater, didFinishUpdateCycleFor updateCheck: SPUUpdateCheck, error: Error?) {
        guard error == nil else { finish("error"); return }
        cycles += 1
        if cycles == 2 {
            precondition(prompts == 2, "Skip permanently suppressed the available release")
            finish("temporarily-dismissed")
        } else {
            DispatchQueue.main.async { updater.checkForUpdatesInBackground() }
        }
    }
}
let completion = Completion()
precondition(RibbonUpdater.acceptsConfiguration(Bundle.main.infoDictionary!))
updater = SPUUpdater(hostBundle: Bundle.main, applicationBundle: Bundle.main, userDriver: driver, delegate: completion)
try! updater.start()
updater.checkForUpdates()
DispatchQueue.main.asyncAfter(deadline: .now() + 25) { finish("timeout") }
application.run()
''')
        binary = cls.root / "notification-driver"
        result = run_swift_compiler([
            "xcrun", "swiftc", "-swift-version", "5", "-D", "RIBBON_UPDATER_TESTING",
            "-F", str(cls.dist), "-framework", "Sparkle",
            "-Xlinker", "-rpath", "-Xlinker", "@executable_path/../Frameworks",
            str(ROOT / "desktop/macos/Updater.swift"), str(main), "-o", str(binary),
        ])
        if result.returncode:
            raise AssertionError(result.stderr)
        cls.binaries[True] = binary

    def test_skip_for_now_allows_the_same_signed_release_to_be_offered_again(self):
        from test_macos_updater import RealSparkleTests
        result = RealSparkleTests.run_case(self, mode="notification")
        self.assertEqual(result["event"], "temporarily-dismissed", result)
        self.assertEqual(result["prompts"], 2)
