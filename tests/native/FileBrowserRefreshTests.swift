import AppKit

@MainActor private final class ListingProvider: WorkspaceFileProvider {
    var listings: [String: [WorkspaceFile]] = [:]
    var unavailable: Set<String> = []
    var transientFailure = false
    var requests: [String] = []
    var previews: [String] = []

    func list(root: String, path: String, hidden: Bool) async throws -> WorkspaceListing {
        let key = path.isEmpty ? root : root + "/" + path
        requests.append(key)
        if unavailable.contains(key) { throw WorkspaceFileError.folderUnavailable("The folder is unavailable.") }
        if transientFailure && path.isEmpty { throw URLError(.networkConnectionLost) }
        return WorkspaceListing(entries: listings[key, default: []], truncated: false)
    }

    func preview(root: String, path: String) async throws -> WorkspacePreview {
        previews.append(path)
        return WorkspacePreview(text: "Text", truncated: false, size: 4, binary: false)
    }

    func localURL(root: String, path: String) -> URL? { nil }
}

@main @MainActor struct FileBrowserRefreshTests {
    private static func file(_ path: String, directory: Bool = true) -> WorkspaceFile {
        WorkspaceFile(name: (path as NSString).lastPathComponent, path: path, directory: directory, symlink: false)
    }

    private static func waitUntil(_ condition: () -> Bool) async {
        // The provider completes on the main actor without blocking. Wait for its
        // scheduled task to run, with a process timeout in the Python harness.
        while !condition() { await Task.yield() }
    }

    private static func button(in view: NSView, matching predicate: (NSButton) -> Bool) -> NSButton? {
        if let button = view as? NSButton, predicate(button) { return button }
        for subview in view.subviews {
            if let match = button(in: subview, matching: predicate) { return match }
        }
        return nil
    }

    static func main() async {
        _ = NSApplication.shared
        let browser = FileBrowserController()
        let view = browser.view
        let outline = browser.outline
        let provider = ListingProvider()
        let root = "/workspace"
        let child = root + "/child"
        let nested = child + "/nested"
        let sibling = root + "/sibling"
        provider.listings = [
            root: [file("child"), file("sibling")],
            child: [file("child/nested")],
            nested: [file("child/nested/note.txt", directory: false)],
        ]
        browser.connect(provider)
        browser.setConversationRoot(root)
        await waitUntil { outline.numberOfRows == 2 }
        let childItem = outline.item(atRow: 0)!
        let siblingItem = outline.item(atRow: 1)!
        outline.expandItem(childItem)
        outline.expandItem(siblingItem)
        await waitUntil { outline.numberOfRows == 3 && provider.requests.contains(sibling) }
        outline.expandItem(outline.item(atRow: 1)!)
        await waitUntil { outline.numberOfRows == 4 }
        outline.selectRowIndexes(IndexSet(integer: 2), byExtendingSelection: false)
        await waitUntil { provider.previews.count == 1 }

        provider.requests = []
        provider.unavailable = [root]
        for _ in 0..<4 { await browser.refreshContents(automatic: true) }
        precondition(provider.requests == [root], "An unavailable root must stop all automatic listings")
        precondition(provider.previews.count == 1, "An unavailable root must stop automatic previews")
        provider.unavailable = []
        let refresh = button(in: view) { $0.action == #selector(FileBrowserController.refreshFiles) }!
        refresh.performClick(nil)
        await waitUntil { provider.previews.count == 2 }
        provider.requests = []
        await browser.refreshContents(automatic: true)
        precondition(Set(provider.requests) == [root, child, nested, sibling], "Refresh must restore automatic listings")

        provider.requests = []
        provider.unavailable = [child]
        await browser.refreshContents(automatic: true)
        precondition(provider.requests.filter { $0 == child }.count == 1, "The missing child must be detected")
        provider.requests = []
        let previewCount = provider.previews.count
        for _ in 0..<4 { await browser.refreshContents(automatic: true) }
        precondition(provider.requests == [root, sibling, root, sibling, root, sibling, root, sibling],
                     "A failed branch must not block healthy siblings or poll its descendants")
        precondition(provider.previews.count == previewCount, "A failed branch must stop automatic previews beneath it")
        provider.unavailable = []
        refresh.performClick(nil)
        await waitUntil { provider.previews.count == previewCount + 1 }
        provider.requests = []
        await browser.refreshContents(automatic: true)
        precondition(Set(provider.requests) == [root, child, nested, sibling], "Refresh must recover a failed child")

        let hidden = button(in: view) { $0.title == "Hidden files" }!
        let follow = button(in: view) { $0.title == "Follow conversation" }!
        for control in [hidden, follow, follow] {
            provider.unavailable = [root]
            await browser.refreshContents(automatic: true)
            provider.unavailable = []
            provider.requests = []
            control.performClick(nil)
            await waitUntil { provider.requests.contains(root) }
            await browser.refreshContents(automatic: true)
            precondition(provider.requests.filter { $0 == root }.count == 2, "A toggle must recover a failed root")
        }

        provider.unavailable = [root]
        await browser.refreshContents(automatic: true)
        let replacement = "/replacement"
        provider.requests = []
        browser.setRoot(replacement)
        await waitUntil { provider.requests == [replacement] }
        provider.transientFailure = true
        for _ in 0..<2 { await browser.refreshContents(automatic: true) }
        precondition(provider.requests == [replacement, replacement, replacement],
                     "Changing roots must resume polling, including retrying transient failures")
    }
}
