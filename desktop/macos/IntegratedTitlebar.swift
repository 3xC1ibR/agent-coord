import AppKit

/// Workspace windows draw their project tabs in the title bar. The web page owns
/// the band's contents; this type places the native window controls inside it
/// and reports the width they occupy.
enum IntegratedTitlebar {
    /// Height of the shared title band, in points. The web header uses the same value.
    static let height: CGFloat = 40
    /// Distance from the top edge to the vertical center of the project tab labels.
    static let controlCenter: CGFloat = 24
    /// Space between the last window control and the first web control.
    static let controlSpacing: CGFloat = 14

    static let controlTypes: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]

    static func configure(_ window: NSWindow) {
        window.styleMask.insert(.fullSizeContentView)
        window.titlebarAppearsTransparent = true
        window.titleVisibility = .hidden
    }

    /// Include intermediate containers: AppKit can nest or reparent the zoom control.
    static func controlViews(_ window: NSWindow) -> [NSView] {
        guard let theme = window.contentView?.superview else { return [] }
        var views: [NSView] = []
        for type in controlTypes {
            var view: NSView? = window.standardWindowButton(type)
            while let current = view {
                if !views.contains(where: { $0 === current }) { views.append(current) }
                if current === theme { break }
                view = current.superview
            }
        }
        return views
    }

    /// Moves the window controls to the band center and returns the leading
    /// width they occupy, or nil when the controls are not shown in the window.
    @discardableResult static func align(_ window: NSWindow) -> CGFloat? {
        guard !window.styleMask.contains(.fullScreen), let theme = window.contentView?.superview else { return nil }
        let buttons = controlTypes.compactMap { window.standardWindowButton($0) }
        // Extend the titlebar views to the band height so the moved controls are not clipped.
        var chain: [NSView] = []
        for button in buttons {
            var ancestors: [NSView] = []
            var view = button.superview
            while let current = view, current !== theme { ancestors.append(current); view = current.superview }
            guard view === theme else { return nil }
            for ancestor in ancestors.reversed() where !chain.contains(where: { $0 === ancestor }) {
                chain.append(ancestor)
            }
        }
        for view in chain {
            guard let parent = view.superview else { continue }
            var frame = view.frame
            frame.size.height = height
            frame.origin.y = parent.isFlipped ? 0 : parent.bounds.height - height
            if view.frame != frame { view.frame = frame }
        }
        for button in buttons {
            guard let parent = button.superview else { continue }
            let center = parent.convert(NSPoint(x: 0, y: window.frame.height - controlCenter), from: nil).y
            let origin = NSPoint(x: button.frame.minX, y: (center - button.frame.height / 2).rounded())
            if button.frame.origin != origin { button.setFrameOrigin(origin) }
        }
        return buttons.map { $0.convert($0.bounds, to: nil).maxX }.max().map { ($0 + controlSpacing).rounded() }
    }

    /// The control centers measured from the window's top edge, for verification.
    static func controlCenters(_ window: NSWindow) -> [CGFloat] {
        controlTypes.compactMap { window.standardWindowButton($0) }.map {
            window.frame.height - $0.convert($0.bounds, to: nil).midY
        }
    }

    /// Applies the user's System Settings choice for double-clicking a title bar.
    static func performDoubleClick(_ window: NSWindow) {
        switch UserDefaults.standard.string(forKey: "AppleActionOnDoubleClick") {
        case "Minimize": window.performMiniaturize(nil)
        case "None": break
        default: window.performZoom(nil)
        }
    }
}

/// A native area of the title band that moves the window like a title bar.
final class TitlebarDragView: NSView {
    override var mouseDownCanMoveWindow: Bool { false }

    override func mouseDown(with event: NSEvent) {
        guard let window = window else { return }
        if event.clickCount == 2 { IntegratedTitlebar.performDoubleClick(window) }
        else { window.performDrag(with: event) }
    }
}
