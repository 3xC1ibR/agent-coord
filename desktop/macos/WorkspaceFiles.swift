import Foundation

enum WorkspaceFileLink {
    static func resolve(path: String, workspace: String) throws -> URL {
        func failure(_ message: String) -> NSError {
            NSError(domain: "WorkspaceFiles", code: 1, userInfo: [NSLocalizedDescriptionKey: message])
        }
        guard workspace.hasPrefix("/"), !path.isEmpty,
              !path.contains("\0"), !workspace.contains("\0") else {
            throw failure("Open a conversation with a local working folder to open file links.")
        }
        let root = URL(fileURLWithPath: workspace, isDirectory: true).standardizedFileURL.resolvingSymlinksInPath()
        let file = (path.hasPrefix("/") ? URL(fileURLWithPath: path) : root.appendingPathComponent(path))
            .standardizedFileURL.resolvingSymlinksInPath()
        // A clicked chat link may reference an artifact in another folder.
        // The workspace anchors relative paths; it does not limit native opens.
        guard (try? file.resourceValues(forKeys: [.isRegularFileKey]).isRegularFile) == true else {
            throw failure("The file is missing or is not a regular file: \(file.lastPathComponent)")
        }
        return file
    }
}

struct WorkspaceFile: Decodable {
    let name: String
    let path: String
    let directory: Bool
    let symlink: Bool
}

struct WorkspaceListing: Decodable {
    let entries: [WorkspaceFile]
    let truncated: Bool
}

struct WorkspacePreview: Decodable {
    let text: String
    let truncated: Bool
    let size: Int
    let binary: Bool
}

enum WorkspaceFileError: LocalizedError {
    case folderUnavailable(String)

    var errorDescription: String? {
        switch self {
        case .folderUnavailable(let message): return message
        }
    }
}

// UI identities are workspace-relative paths, never client filesystem URLs.
// A remote provider implements this same contract and leaves localURL nil.
@MainActor protocol WorkspaceFileProvider: AnyObject {
    func list(root: String, path: String, hidden: Bool) async throws -> WorkspaceListing
    func preview(root: String, path: String) async throws -> WorkspacePreview
    func localURL(root: String, path: String) -> URL?
}

@MainActor final class BackendWorkspaceFiles: WorkspaceFileProvider {
    let baseURL: URL
    let local: Bool
    private var token: String?
    init(baseURL: URL, local: Bool) { self.baseURL = baseURL; self.local = local }

    private func request<T: Decodable>(_ operation: String, body: [String: Any]) async throws -> T {
        if token == nil {
            let (data, response) = try await URLSession.shared.data(from: baseURL.appendingPathComponent("api/browser/config"))
            guard (response as? HTTPURLResponse)?.statusCode == 200,
                  let config = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  let value = config["token"] as? String else { throw failure("Reconnect to the workspace.") }
            token = value
        }
        var request = URLRequest(url: baseURL.appendingPathComponent("api/browser/files/" + operation))
        request.httpMethod = "POST"
        request.timeoutInterval = 15
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        request.setValue(token, forHTTPHeaderField: "X-Agent-Coord-Token")
        request.httpBody = try JSONSerialization.data(withJSONObject: body)
        let (data, response) = try await URLSession.shared.data(for: request)
        let status = (response as? HTTPURLResponse)?.statusCode
        guard status == 200 else {
            if status == 403 { token = nil }
            let payload = try? JSONDecoder().decode(FailureResponse.self, from: data)
            let message = payload?.error ?? "Could not read the workspace. Try Refresh."
            if operation == "list", status == 400, let payload = payload, payload.folderUnavailable {
                throw WorkspaceFileError.folderUnavailable(message)
            }
            throw failure(message)
        }
        return try JSONDecoder().decode(T.self, from: data)
    }
    private struct FailureResponse: Decodable {
        let error: String
        let code: String?

        var folderUnavailable: Bool {
            if let code = code { return code == "folder_unavailable" }
            // A new desktop interface can run against an older backend pending activation.
            return error == "Cannot access this file or folder. It may have moved or require permission."
                || error == "Choose a folder to browse."
        }
    }
    private func failure(_ text: String) -> NSError {
        NSError(domain: "WorkspaceFiles", code: 1, userInfo: [NSLocalizedDescriptionKey: text])
    }
    func list(root: String, path: String, hidden: Bool) async throws -> WorkspaceListing {
        try await request("list", body: ["root": root, "path": path, "hidden": hidden])
    }
    func preview(root: String, path: String) async throws -> WorkspacePreview {
        try await request("preview", body: ["root": root, "path": path])
    }
    func localURL(root: String, path: String) -> URL? {
        local ? URL(fileURLWithPath: root, isDirectory: true).appendingPathComponent(path) : nil
    }
}
