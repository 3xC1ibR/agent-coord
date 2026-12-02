import SwiftUI
import WebKit

@MainActor
final class ConnectionModel: NSObject, ObservableObject, WKNavigationDelegate, WKUIDelegate {
    @Published private(set) var server: ServerAddress?
    @Published private(set) var webView: WKWebView?
    @Published private(set) var webThemeColor: UIColor?
    @Published var showingConnection = false
    @Published var message: String?
    @Published var busy = false
    @Published var needsReload = false
    @Published var externalURL: URL?
    @Published var incomingInvitation: PairingInvitation?
    let notifications = PushNotifications.shared
    private var notificationDestination: NotificationDestination?
    private let defaults: UserDefaults
    private let store = WKWebsiteDataStore.default()
    private let addressKey = "agentcoord.serverOrigin"
    private let clearingKey = "agentcoord.disconnectPending"
    private var themeObservation: NSKeyValueObservation?
    private var hasPage = false
    private var terminated = false
    private var recoveringProcessTermination = false
    private var checking = false
    private var started = false

    init(defaults: UserDefaults = .standard) {
        self.defaults = defaults
        super.init()
        notifications.onOpen = { [weak self] destination in
            guard let self, self.server == destination.server else { return }
            self.notificationDestination = destination
            Task { await self.openPendingNotification() }
        }
    }

    private static let connectionSettingsPath = "/__native__/connection"

    static let userScriptSource = """
    (() => {
      const OriginalEventSource = window.EventSource;
      if (OriginalEventSource) window.EventSource = class extends OriginalEventSource {
        constructor(url, options) {
          super(url, options);
          const address = new URL(url, location.href);
          if (address.origin === location.origin && address.pathname === '/api/browser/events')
            window.agentCoordNativeEvents = this;
        }
      };
      const draftPrefix = 'agent-coord.draft:';
      const editedThreads = new Set();
      const draftThreadId = () => {
        const raw = location.hash.replace(/^#/, '');
        if (raw) {
          try { return decodeURIComponent(raw); } catch { return raw; }
        }
        return (typeof state !== 'undefined' && typeof state?.selected === 'string' && state.selected) ? state.selected : '';
      };
      const restoreDraftBackup = () => {
        const id = draftThreadId();
        if (!id || editedThreads.has(id)) return false;
        let saved = null;
        try { saved = localStorage.getItem(draftPrefix + id); } catch { return false; }
        if (!saved) return false;
        if (typeof state !== 'undefined' && typeof state?.drafts?.get === 'function' && typeof state?.drafts?.set === 'function' && !state.drafts.get(id)) {
          state.drafts.set(id, saved);
        }
        const field = document.getElementById('message');
        if (field && !field.value) {
          field.value = saved;
          field.dispatchEvent(new Event('input', {bubbles: true}));
          return true;
        }
        return false;
      };
      window.agentCoordRestoreDraftBackup = restoreDraftBackup;
      document.addEventListener('input', event => {
        if (event.target?.id !== 'message') return;
        const id = draftThreadId();
        if (!id) return;
        if (event.isTrusted) editedThreads.add(id);
        try {
          const value = event.target.value || '';
          if (value) localStorage.setItem(draftPrefix + id, value);
          else localStorage.removeItem(draftPrefix + id);
        } catch {}
      }, true);
      document.addEventListener('submit', event => {
        if (event.target?.id !== 'composer') return;
        const id = draftThreadId();
        if (!id) return;
        setTimeout(() => {
          const field = document.getElementById('message');
          if (field && !field.value) {
            try { localStorage.removeItem(draftPrefix + id); } catch {}
          }
        }, 0);
      }, true);
      const scheduleRestoreCheck = () => {
        restoreDraftBackup();
        let attempts = 0;
        const timer = setInterval(() => {
          attempts += 1;
          if (restoreDraftBackup() || attempts >= 20) clearInterval(timer);
        }, 100);
      };
      window.addEventListener('hashchange', () => { restoreDraftBackup(); });
      const installConnectionLink = (container, closeMenu) => {
        if (!container) return;
        const link = document.createElement('a');
        link.href = '\(connectionSettingsPath)';
        link.className = 'native-connection-link';
        link.textContent = 'Connection settings';
        link.setAttribute('aria-haspopup', 'dialog');
        link.addEventListener('click', event => {
          if (event.isTrusted) closeMenu?.();
          else event.preventDefault();
        });
        container.prepend(link);
        return link;
      };
      const install = () => {
        if (!document.head || document.getElementById('native-notification-style')) return;
        const style = document.createElement('style'); style.id = 'native-notification-style';
        style.textContent = `
          #notifications, #notifications + button, #notifications ~ small { display:none !important; }
          .native-connection-link {
            display: flex; align-items: center; min-height: var(--hit-target, 44px);
            padding: 0 var(--space-2, 8px); border-radius: var(--radius-sm, 6px);
            color: var(--ink); font-size: var(--text-sm); text-decoration: none;
          }
          .native-connection-link:hover, .native-connection-link:focus-visible { background: var(--tint); }
          #mobile-sheet-actions > .native-connection-link { padding-inline: var(--space-3, 12px); font-size: var(--text-base); }
          .native-connection-sidebar { color: var(--sb-ink); }
          .native-connection-sidebar:hover, .native-connection-sidebar:focus-visible { background: var(--sb-hover); }
          @media (max-width: 720px) { .native-connection-sidebar.wide-layout { display: none; } }
        `;
        document.head.appendChild(style);
      };
      install();
      document.addEventListener('DOMContentLoaded', () => {
        install();
        const overviewLink = installConnectionLink(document.getElementById('view-menu-panel'), () => {
          document.getElementById('view-menu').open = false;
        });
        const threadLink = installConnectionLink(document.getElementById('mobile-sheet-actions'), () => {
          document.getElementById('mobile-thread-sheet').close();
        });
        const sidebarLink = installConnectionLink(document.getElementById('sidebar'));
        if (sidebarLink) {
          sidebarLink.classList.add('native-connection-sidebar');
          if (overviewLink && threadLink) sidebarLink.classList.add('wide-layout');
          document.querySelector('.sidebar-footer')?.before(sidebarLink);
        }
        scheduleRestoreCheck();
      }, {once:true});
    })();
    """

    func start() async {
        guard !started else { return }
        started = true
        busy = true
        if defaults.bool(forKey: clearingKey) || defaults.string(forKey: addressKey) == nil {
            await clearWebsiteData()
            defaults.removeObject(forKey: clearingKey)
        }
        if let saved = defaults.string(forKey: addressKey), let address = try? ServerAddress(saved) {
            server = address
            createWebView()
            await restorePairingCookieIfNeeded(for: address)
            loadHome()
            await notifications.connect(server: address, store: store)
        } else {
            defaults.removeObject(forKey: addressKey)
            await clearWebsiteData()
            showingConnection = true
        }
        busy = false
    }

    func pair(text: String, name: String) async {
        guard !busy else { return }
        busy = true
        message = nil
        defer { busy = false }
        let restoreNotifications = notifications.requested
        do {
            let invitation = try incomingInvitation ?? PairingInvitation(text)
            incomingInvitation = nil
            if let server, server != invitation.server { throw ConnectionError.differentServer }
            let deviceName = name.trimmingCharacters(in: .whitespacesAndNewlines)
            guard (1...80).contains(deviceName.count) else {
                message = "Give this device a name of 1–80 characters."
                return
            }
            if restoreNotifications { await notifications.disable() }
            let cookie = try await PairingClient().redeem(invitation, name: deviceName)
            PairingCookieKeychain.save(cookie, for: invitation.server)
            // Start WebKit before installing its cookie; an unused store can defer this callback.
            if webView == nil { createWebView() }
            await store.httpCookieStore.setCookie(cookie)
            server = invitation.server
            defaults.set(invitation.server.url.absoluteString, forKey: addressKey)
            showingConnection = false
            // Re-pairing the same origin preserves a loaded conversation and its draft.
            if webView == nil { createWebView() }
            if !hasPage || terminated { loadHome() } else { await checkConnection() }
            await notifications.connect(server: invitation.server, store: store)
        } catch let error as ConnectionError {
            message = error.localizedDescription
        } catch {
            // URLSession errors can contain request details: never display or log raw errors.
            message = "Could not reach your Mac. Check Tailscale, remote access, and the Mac’s connection, then use a fresh pairing link."
        }
        if restoreNotifications { await notifications.restorePreference() }
    }

    func disconnect() async {
        guard !busy else { return }
        busy = true
        // Durable marker makes an interrupted deletion resume at next launch.
        defaults.set(true, forKey: clearingKey)
        defaults.removeObject(forKey: addressKey)
        PairingCookieKeychain.clear()
        let removedNotifications = await notifications.disconnect()
        notificationDestination = nil
        webView?.stopLoading()
        webView?.navigationDelegate = nil
        webView?.uiDelegate = nil
        themeObservation = nil
        webThemeColor = nil
        webView = nil
        server = nil
        incomingInvitation = nil
        externalURL = nil
        hasPage = false
        terminated = false
        recoveringProcessTermination = false
        needsReload = false
        await clearWebsiteData()
        defaults.removeObject(forKey: clearingKey)
        message = removedNotifications ? nil : "Disconnected. Your Mac could not confirm notification removal; revoke this device in Remote access on your Mac."
        showingConnection = true
        busy = false
    }

    private func restorePairingCookieIfNeeded(for address: ServerAddress) async {
        let now = Date()
        let cookies = await store.httpCookieStore.allCookies()
        if let active = cookies.first(where: {
            $0.name == "__Host-agent-coord-device" && $0.isSecure && $0.isHTTPOnly &&
            $0.path == "/" && $0.domain == address.url.host &&
            ($0.expiresDate ?? .distantPast) > now
        }) {
            if PairingCookieKeychain.load(for: address, now: now) == nil {
                PairingCookieKeychain.save(active, for: address)
            }
            return
        }
        if let rehydrated = PairingCookieKeychain.load(for: address, now: now) {
            await store.httpCookieStore.setCookie(rehydrated)
        }
    }

    private func clearWebsiteData() async {
        // This app has one connection; erase Keychain cookie, WebKit cookies, caches, local storage and service workers.
        PairingCookieKeychain.clear()
        await store.removeData(ofTypes: WKWebsiteDataStore.allWebsiteDataTypes(), modifiedSince: .distantPast)
        for cookie in await store.httpCookieStore.allCookies() {
            await store.httpCookieStore.deleteCookie(cookie)
        }
    }

    private func createWebView() {
        let configuration = WKWebViewConfiguration()
        configuration.websiteDataStore = store
        configuration.preferences.javaScriptCanOpenWindowsAutomatically = false
        // No script message bridge exposes native privileges to server content.
        configuration.userContentController.addUserScript(
            WKUserScript(source: Self.userScriptSource, injectionTime: .atDocumentStart, forMainFrameOnly: true)
        )
        let view = WKWebView(frame: .zero, configuration: configuration)
        view.navigationDelegate = self
        view.uiDelegate = self
        view.allowsBackForwardNavigationGestures = true
        view.isOpaque = false
        view.backgroundColor = .systemBackground
        webView = view
        themeObservation = view.observe(\.themeColor, options: [.new]) { [weak self] view, _ in
            Task { @MainActor in
                guard let self, self.webView === view else { return }
                self.webThemeColor = view.themeColor
            }
        }
    }

    private func loadHome() {
        guard let server else { return }
        message = nil
        terminated = false
        recoveringProcessTermination = false
        needsReload = false
        hasPage = false
        webView?.load(URLRequest(url: server.url))
    }

    private func requireReload() {
        needsReload = true
        message = "Your connection is restored, but this page needs to reload before you continue. Copy any unsent text first."
    }

    func reloadPage() {
        needsReload = false
        message = nil
        hasPage = false
        terminated = false
        recoveringProcessTermination = false
        webView?.reload() // Keeps the current thread URL; explicitly confirmed by the user.
    }

    func retry() async {
        if let server { await restorePairingCookieIfNeeded(for: server) }
        if terminated {
            terminated = false
            recoveringProcessTermination = true
            if webView?.url != nil { webView?.reload() } else { loadHome() }
        } else if !hasPage {
            loadHome()
        } else {
            await checkConnection()
        }
    }

    func foreground() async {
        guard !busy, let server else { return }
        await restorePairingCookieIfNeeded(for: server)
        await notifications.refresh()
        if terminated {
            terminated = false
            recoveringProcessTermination = true
            if webView?.url != nil { webView?.reload() } else { loadHome() }
            return
        }
        if !hasPage, webView?.isLoading == false { loadHome() }
        else if hasPage { await checkConnection() }
    }

    private func checkConnection() async {
        guard !checking, let webView, hasPage, !terminated else { return }
        checking = true
        defer { checking = false }
        if let server { await restorePairingCookieIfNeeded(for: server) }
        do {
            let value = try await webView.callAsyncJavaScript("""
                const controller = new AbortController();
                const timer = setTimeout(() => controller.abort(), 10000);
                try {
                  const r = await fetch('/api/browser/config', {cache:'no-store', signal:controller.signal});
                  if (!r.ok) return {status:r.status, reconnected:false};
                  const config = await r.json();
                  if (typeof state !== 'undefined' && state?.config && typeof config?.token === 'string') {
                    state.config.token = config.token;
                  }
                  const closed = window.agentCoordNativeEvents?.readyState === 2;
                  let reconnected = false;
                  if (typeof window.agentCoordReconnectEvents === 'function') {
                    window.agentCoordReconnectEvents(config, {closed});
                    reconnected = closed;
                  } else {
                    const event = new CustomEvent('agent-coord-native-reconnect', {cancelable: true, detail: config});
                    const handled = !window.dispatchEvent(event);
                    if (closed && !handled && typeof connect === 'function') {
                      try { window.agentCoordNativeEvents?.close(); } catch {}
                      if (typeof state !== 'undefined' && state?.config) {
                        if (typeof config?.eventCursor === 'number' && (state.config.eventCursor == null || config.eventCursor < state.config.eventCursor)) {
                          state.config.eventCursor = config.eventCursor;
                        }
                        if (typeof config?.completionCursor === 'number' && (state.config.completionCursor == null || config.completionCursor < state.config.completionCursor)) {
                          state.config.completionCursor = config.completionCursor;
                        }
                      }
                      connect();
                      reconnected = true;
                    } else if (closed && handled) {
                      reconnected = true;
                    }
                  }
                  return {status:r.status, reconnected};
                }
                finally { clearTimeout(timer); }
                """, arguments: [:], in: nil, contentWorld: .page)
            guard self.webView === webView, !terminated else { return }
            let result = value as? [String: Any]
            let status = result?["status"] as? Int ?? 0
            if status == 401 || status == 403 {
                message = "This device needs a fresh pairing link from your Mac. Your open page is kept while you reconnect."
                showingConnection = true
            } else if (200...299).contains(status) {
                needsReload = false
                message = nil
                await openPendingNotification()
            } else {
                message = "Your Mac is unavailable. Check Tailscale and remote access, then try again."
            }
        } catch {
            guard self.webView === webView, !terminated else { return }
            message = "Connection interrupted. Your open page is kept. Check Tailscale and your Mac, then try again."
        }
    }

    private func openPendingNotification() async {
        guard let destination = notificationDestination, destination.server == server,
              hasPage, !terminated, !needsReload, let webView else { return }
        do {
            if webView.url?.path == "/" {
                _ = try await webView.callAsyncJavaScript("window.location.hash = fragment;", arguments: ["fragment": destination.fragment], in: nil, contentWorld: .page)
            } else {
                var address = URLComponents(url: destination.server.url, resolvingAgainstBaseURL: false)!
                address.fragment = destination.fragment.isEmpty ? nil : destination.fragment
                webView.load(URLRequest(url: address.url!))
            }
            notificationDestination = nil
            showingConnection = false
        } catch { message = "Reconnect to your Mac to open this notification." }
    }

    func receive(_ url: URL) {
        do {
            let invitation = try PairingInvitation.fromDeepLink(url)
            if let server, server != invitation.server { throw ConnectionError.differentServer }
            incomingInvitation = invitation
            showingConnection = true
            message = nil
        } catch {
            message = "This link cannot open here. Paste a fresh HTTPS pairing link to connect; Mac-only links stay on your Mac."
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor action: WKNavigationAction,
                 decisionHandler: @escaping (WKNavigationActionPolicy) -> Void) {
        guard let server, let url = action.request.url else { decisionHandler(.cancel); return }
        if url == server.url.appendingPathComponent(String(Self.connectionSettingsPath.dropFirst())) {
            // A direct tap in the paired main document may present the sheet without visiting a server endpoint.
            decisionHandler(.cancel)
            if self.webView === webView, action.navigationType == .linkActivated,
               action.sourceFrame.isMainFrame, action.targetFrame?.isMainFrame == true,
               let source = action.sourceFrame.request.url, server.contains(source) {
                showingConnection = true
            }
            return
        }
        // Intercept automatic web UI 401 reloads so unsent drafts stay intact while re-checking or re-pairing.
        if action.navigationType == .reload && hasPage {
            decisionHandler(.cancel)
            Task {
                await restorePairingCookieIfNeeded(for: server)
                await checkConnection()
            }
            return
        }
        let decision = NavigationPolicy(server: server).decide(url,
            userActivated: action.navigationType == .linkActivated,
            mainFrame: action.targetFrame?.isMainFrame ?? true)
        switch decision {
        case .allow:
            if action.targetFrame == nil {
                decisionHandler(.cancel)
                webView.load(action.request)
            } else { decisionHandler(.allow) }
        case .external:
            externalURL = url
            decisionHandler(.cancel)
        case .block:
            if action.navigationType == .linkActivated { message = "This link cannot open inside Ribbon Field. Use your Mac for desktop links and files." }
            decisionHandler(.cancel)
        }
    }

    func webView(_ webView: WKWebView, decidePolicyFor response: WKNavigationResponse,
                 decisionHandler: @escaping (WKNavigationResponsePolicy) -> Void) {
        guard let server, let url = response.response.url, server.contains(url), response.canShowMIMEType else {
            decisionHandler(.cancel); return
        }
        if response.isForMainFrame, let http = response.response as? HTTPURLResponse, http.statusCode >= 400 {
            message = "The Mac could not open this page. Check remote access and try again."
            if http.statusCode == 401 || http.statusCode == 403 { showingConnection = true }
            decisionHandler(.cancel)
        } else { decisionHandler(.allow) }
    }

    func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
        guard self.webView === webView else { return }
        hasPage = true
        let restoreDrafts = recoveringProcessTermination
        recoveringProcessTermination = false
        Task {
            // The server returns its pairing HTML with 200 when a cookie expires at launch.
            let isPairPage = try? await webView.evaluateJavaScript("!!document.getElementById('pair-link-field')") as? Bool
            guard self.webView === webView, !terminated else { return }
            if isPairPage == true {
                hasPage = false
                showingConnection = true
                message = "Pair this device using a fresh link from your Mac."
            } else {
                if restoreDrafts {
                    _ = try? await webView.evaluateJavaScript("window.agentCoordRestoreDraftBackup?.() ?? false")
                }
                await checkConnection()
            }
        }
    }

    func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) { failed(error) }
    func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) { failed(error) }
    private func failed(_ error: Error) {
        guard (error as NSError).code != NSURLErrorCancelled else { return }
        message = "Could not load your Mac. Check that Tailscale is connected and Ribbon Field is running, then try again."
    }
    func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
        guard self.webView === webView else { return }
        hasPage = false
        terminated = false
        recoveringProcessTermination = true
        message = nil
        if webView.url != nil { webView.reload() }
        else { loadHome() }
    }
}
