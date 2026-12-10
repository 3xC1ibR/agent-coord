import AppKit
import WebKit

// A disposable native WebKit host for one page check. It opens no RF database
// and starts no provider. The page posts {kind: "result", passed, ...} or
// {kind: "failure", message} to the pageCheck handler; script errors and CSP
// violations fail the check. Arguments: <url> [screenshot.png]
final class WebKitPageCheck: NSObject, NSApplicationDelegate, WKScriptMessageHandler {
    private var webView: WKWebView!
    private var window: NSWindow!
    private var finished = false
    private var violations: [Any] = []
    private let startedAt = Date()

    func applicationDidFinishLaunching(_ notification: Notification) {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = .nonPersistent()
        configuration.userContentController.add(self, name: "pageCheck")
        configuration.userContentController.addUserScript(WKUserScript(source: """
        document.addEventListener('securitypolicyviolation', event => {
          window.webkit.messageHandlers.pageCheck.postMessage({kind: 'csp', directive: event.violatedDirective, blocked: event.blockedURI});
        });
        window.addEventListener('error', event => {
          window.webkit.messageHandlers.pageCheck.postMessage({kind: 'failure', message: 'Script error: ' + event.message});
        });
        """, injectionTime: .atDocumentStart, forMainFrameOnly: true))
        webView = WKWebView(frame: NSRect(x: 0, y: 0, width: 900, height: 1100), configuration: configuration)
        window = NSWindow(contentRect: webView.frame, styleMask: [.titled, .closable], backing: .buffered, defer: false)
        window.title = "Ribbon Field native page check"
        window.contentView = webView
        window.orderFront(nil)
        webView.load(URLRequest(url: URL(string: CommandLine.arguments[1])!))
        DispatchQueue.main.asyncAfter(deadline: .now() + 25) {
            self.finish(["error": "The page did not report a result in WKWebView."])
        }
    }

    func userContentController(_ userContentController: WKUserContentController, didReceive message: WKScriptMessage) {
        guard let body = message.body as? [String: Any], let kind = body["kind"] as? String else { return }
        if kind == "csp" { violations.append(body) }
        if kind == "failure" { finish(["error": body["message"] as? String ?? "The page check failed."]) }
        if kind == "result" {
            var report = body.filter { $0.key != "kind" }
            if body["passed"] as? Bool != true { report["error"] = body["error"] ?? "The page check did not pass." }
            finish(report)
        }
    }

    private func finish(_ result: [String: Any]) {
        guard !finished else { return }
        finished = true
        var report = result
        if !violations.isEmpty, report["error"] == nil { report["error"] = "The page violated its content security policy." }
        report["csp_violations"] = violations
        report["duration_ms"] = Date().timeIntervalSince(startedAt) * 1000
        let passed = report["error"] == nil
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]),
           let text = String(data: data, encoding: .utf8) { print(text) }
        fflush(stdout)
        guard CommandLine.arguments.count > 2 else { exit(passed ? 0 : 1) }
        webView.takeSnapshot(with: nil) { image, _ in
            if let tiff = image?.tiffRepresentation, let bitmap = NSBitmapImageRep(data: tiff),
               let png = bitmap.representation(using: .png, properties: [:]) {
                try? png.write(to: URL(fileURLWithPath: CommandLine.arguments[2]))
            }
            exit(passed ? 0 : 1)
        }
    }
}

let application = NSApplication.shared
let check = WebKitPageCheck()
application.delegate = check
application.setActivationPolicy(.accessory)
application.run()
