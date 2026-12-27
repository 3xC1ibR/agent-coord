import errno
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))
from agent_coord.store import CoordinationError, CoordinationStore
from agent_coord import workspace_files as files
from agent_coord.workspace_files import workspace_files, MAX_PREVIEW_BYTES
from agent_coord.ui import make_ui_server


class WorkspaceFilesTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "folder").mkdir()
        (self.root / "z.txt").write_text("hello")
        (self.root / ".hidden").write_text("hidden")

    def call(self, operation, **values):
        return workspace_files(operation, {"root": str(self.root), **values})

    def test_lazy_listing_hidden_and_bounds(self):
        (self.root / "folder" / "child.txt").write_text("nested")
        listing = self.call("list")
        self.assertEqual([e["path"] for e in listing["entries"]], ["folder", "z.txt"])
        self.assertEqual(self.call("list", path="folder")["entries"][0]["path"], "folder/child.txt")
        self.assertEqual(len(self.call("list", hidden=True)["entries"]), 3)
        with patch("agent_coord.workspace_files.MAX_ENTRIES", 1):
            self.assertTrue(self.call("list")["truncated"])

    def test_preview_binary_large_utf8_and_special_files(self):
        self.assertEqual(self.call("preview", path="z.txt")["text"], "hello")
        (self.root / "binary").write_bytes(b"\x00\xff")
        self.assertTrue(self.call("preview", path="binary")["binary"])
        (self.root / "large").write_bytes(b"a" * (MAX_PREVIEW_BYTES - 1) + "€".encode())
        result = self.call("preview", path="large")
        self.assertTrue(result["truncated"])
        self.assertFalse(result["binary"])
        self.assertEqual(len(result["text"]), MAX_PREVIEW_BYTES - 1)
        if hasattr(os, "mkfifo"):
            os.mkfifo(self.root / "fifo")
            with self.assertRaises(CoordinationError):
                self.call("preview", path="fifo")

    def test_root_and_traversal_boundaries(self):
        for path in ["../outside", "/etc/passwd", "folder/../../outside", "bad\0path", "..\\outside"]:
            with self.subTest(path=path), self.assertRaises(CoordinationError):
                self.call("preview", path=path)
        for values in [{"root": "relative"}, {"root": None}, {"hidden": "yes"}, {"extra": True}]:
            with self.assertRaises(CoordinationError):
                self.call("list", **values)
        with self.assertRaises(CoordinationError):
            workspace_files("list", {"root": str(self.root)}, str(self.root / "folder"))
        self.assertEqual(self.call("list", path="folder")["entries"], [])

    def test_symlinks_do_not_escape_root_or_expand_recursively(self):
        (self.root / "link").symlink_to(self.root.parent, target_is_directory=True)
        entry = next(e for e in self.call("list")["entries"] if e["name"] == "link")
        self.assertTrue(entry["symlink"])
        self.assertFalse(entry["directory"])
        with self.assertRaises(CoordinationError):
            self.call("list", path="link")
        (self.root / "loop").symlink_to("loop")
        with self.assertRaises(CoordinationError):
            self.call("preview", path="loop")

    def test_a_file_named_by_its_full_path_may_be_a_link(self):
        project = self.root / "folder" / "project"
        project.mkdir()
        target = self.root / "shared.md"
        target.write_text("Shared rules")
        (project / "CLAUDE.md").symlink_to(target)

        def preview(workspace=None, **values):
            return workspace_files("preview", {"root": str(project), "path": "CLAUDE.md", **values}, workspace)

        self.assertEqual(preview(follow_link=True)["text"], "Shared rules")
        self.assertEqual(preview(str(self.root), follow_link=True)["text"], "Shared rules")
        for values in ({}, {"follow_link": False}):
            with self.assertRaisesRegex(CoordinationError, "outside this folder"):
                preview(**values)
        # A server limited to a workspace does not read beyond it through a link.
        with self.assertRaisesRegex(CoordinationError, "outside this workspace"):
            preview(str(project), follow_link=True)
        with self.assertRaises(CoordinationError):
            preview(follow_link="yes")
        with self.assertRaises(CoordinationError):
            workspace_files("list", {"root": str(project), "follow_link": True})
        # The remaining rules apply to the file the link names.
        target.write_bytes(b"\xff\x00")
        self.assertTrue(preview(follow_link=True)["binary"])
        target.unlink()
        target.mkdir()
        with self.assertRaisesRegex(CoordinationError, "Only regular files|Cannot access"):
            preview(follow_link=True)
        target.rmdir()
        with self.assertRaisesRegex(CoordinationError, "Cannot access"):
            preview(follow_link=True)

    def without_ripgrep(self):
        """Search through the fallback walk, as on a host with no ripgrep."""
        self.addCleanup(files.ripgrep_path, refresh=True)
        patcher = patch.object(files, "_ripgrep_candidates", return_value=iter(()))
        patcher.start(); self.addCleanup(patcher.stop)
        files.ripgrep_path(refresh=True); files.clear_inventories()

    def paths(self, query, **values):
        return [entry["path"] for entry in self.call("search", query=query, **values)["entries"]]

    def test_search_of_a_missing_or_partly_typed_folder_is_empty_and_not_an_error(self):
        expected = {"entries": [], "truncated": False, "unavailable": True}
        for root in (str(self.root / ".worktrees" / "removed"), str(self.root)[:-3], str(self.root / "z.txt"),
                     "~/proj", "relative", ""):
            with self.subTest(root=root):
                self.assertEqual(workspace_files("search", {"root": root, "query": "z"}, str(self.root)), expected)
        # Listing and preview are deliberate requests and still report the missing folder.
        with self.assertRaises(CoordinationError):
            workspace_files("list", {"root": str(self.root / "removed")})
        for values in ({"root": None}, {"root": str(self.root), "query": "q" * 257}, {"root": str(self.root), "query": 3}):
            with self.subTest(values=values), self.assertRaises(CoordinationError):
                workspace_files("search", values)
        with self.assertRaisesRegex(CoordinationError, "^Choose a folder within this workspace"):
            workspace_files("search", {"root": str(self.root)}, str(self.root / "folder"))

    def test_search_skips_an_unreadable_subdirectory(self):
        (self.root / "folder" / "report.txt").write_text("readable")
        locked = self.root / "locked"
        locked.mkdir(); (locked / "report-secret.txt").write_text("unreadable")
        locked.chmod(0); self.addCleanup(locked.chmod, 0o700)
        for fallback in (False, True):
            with self.subTest(fallback=fallback):
                if fallback:
                    self.without_ripgrep()
                elif files.ripgrep_path(refresh=True) is None:
                    continue
                files.clear_inventories()
                self.assertEqual(self.paths("report"), ["folder/report.txt"])

    def test_fallback_walk_prunes_heavy_subtrees_at_any_depth_and_honors_its_bounds(self):
        for folder in ("3rd-party", "out", ".venv", "node_modules", ".archive", ".dormant", "folder/node_modules",
                       "folder/build", "source"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
            (self.root / folder / "target.md").write_text("content")
        self.without_ripgrep()
        self.assertEqual(self.paths("target"), ["source/target.md"])
        files.clear_inventories()
        with patch.object(files, "FALLBACK_NAMES", 1):
            self.assertTrue(self.call("search", query="")["truncated"])
        files.clear_inventories()
        with patch.object(files, "FALLBACK_SECONDS", -1):
            self.assertEqual(self.call("search", query="target"), {"entries": [], "truncated": True})

    def test_ripgrep_prunes_heavy_subtrees_at_any_depth(self):
        if files.ripgrep_path(refresh=True) is None:
            self.skipTest("ripgrep is not installed")
        for folder in ("3rd-party", "out", "node_modules", "folder/node_modules", "folder/vendor", "source"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
            (self.root / folder / "target.md").write_text("content")
        files.clear_inventories()
        self.assertEqual(self.paths("target"), ["source/target.md"])

    def test_ripgrep_is_found_outside_the_search_path(self):
        bundled = self.root / "bundled" / "rg"
        bundled.parent.mkdir()
        bundled.write_text("#!/bin/sh\nif [ \"$1\" = --version ]; then echo 'ripgrep 14.1.0'; else echo z.txt; fi\n")
        bundled.chmod(0o755)
        impostor = self.root / "bundled" / "other"
        impostor.write_text("#!/bin/sh\necho 'another tool 1.0'\n"); impostor.chmod(0o755)
        self.addCleanup(files.ripgrep_path, refresh=True)
        with patch.object(files, "_ripgrep_candidates",
                          return_value=iter([str(self.root / "absent"), str(impostor), str(bundled)])), \
                patch.dict(os.environ, {"PATH": "/nonexistent"}):
            self.assertEqual(files.ripgrep_path(refresh=True), str(bundled))
            files.clear_inventories()
            self.assertEqual(self.paths("z"), ["z.txt"])
        with patch.object(files, "_ripgrep_candidates", return_value=iter(())), \
                patch.object(files.shutil, "which", return_value=None):
            self.assertIsNone(files.ripgrep_path(refresh=True))
        # Installed and client-bundled locations are both candidates.
        with patch.object(files.shutil, "which", return_value=None):
            candidates = list(files._ripgrep_candidates())
        self.assertIn("/opt/homebrew/bin/rg", candidates)

    def test_one_inventory_serves_a_typing_burst_and_validation_is_bounded(self):
        for index in range(200):
            (self.root / "folder" / f"note-{index:03}.md").write_text("content")
        files.clear_inventories()
        checked = []
        is_file = Path.is_file
        def counted(path, *args, **kwargs):
            checked.append(path)
            return is_file(path, *args, **kwargs)
        with patch.object(files, "_ripgrep_inventory", wraps=files._ripgrep_inventory) as listed, \
                patch.object(files, "_walk_inventory", wraps=files._walk_inventory) as walked, \
                patch.object(Path, "is_file", counted):
            for query in ("n", "no", "not", "note", "note-1"):
                result = self.call("search", query=query)
                self.assertEqual(len(result["entries"]), files.SEARCH_RESULTS)
                self.assertTrue(result["truncated"])
            self.assertEqual(listed.call_count, 1)
            self.assertLessEqual(walked.call_count, 1)
            self.assertEqual(len(checked), 5 * files.SEARCH_RESULTS)
            # A miss inside the burst is answered from the same inventory.
            self.assertEqual(self.paths("created-later"), [])
            self.assertEqual(listed.call_count, 1)
            # A miss on an older inventory lists once more, to find a file created since.
            (self.root / "created-later.md").write_text("new")
            with patch.object(files, "INVENTORY_REFRESH_SECONDS", 0):
                self.assertEqual(self.paths("created-later"), ["created-later.md"])
            self.assertEqual(listed.call_count, 2)
            with patch.object(files, "INVENTORY_SECONDS", 0):
                self.assertEqual(self.paths("created-later"), ["created-later.md"])
            self.assertEqual(listed.call_count, 3)

    def test_inventories_are_bounded_by_root_count(self):
        files.clear_inventories()
        for index in range(files.INVENTORY_ROOTS + 2):
            folder = self.root / f"root-{index}"
            folder.mkdir(); (folder / "a.txt").write_text("a")
            workspace_files("search", {"root": str(folder), "query": "a"})
        self.assertEqual(len(files._inventories), files.INVENTORY_ROOTS)
        self.assertNotIn(str(self.root / "root-0"), files._inventories)

    def test_http_search_of_a_missing_folder_records_no_alert(self):
        store = CoordinationStore(self.root / "state.sqlite3")
        server = make_ui_server(store, port=0, cwd=str(self.root))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with urllib.request.urlopen(url + "/api/browser/config") as response:
                headers = {"Content-Type": "application/json", "X-Agent-Coord-Token": json.load(response)["token"]}
            for path, body in (("files/search", {"root": str(self.root / "removed"), "query": "a"}),
                               ("session-defaults", {"client": "kimi", "cwd": str(self.root / "removed"), "model": None})):
                request = urllib.request.Request(url + "/api/browser/" + path, data=json.dumps(body).encode(), headers=headers)
                with urllib.request.urlopen(request) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.load(response)["unavailable"])
        finally:
            server.shutdown(); server.server_close(); worker.join()
        with store.reading(), store._connection() as db:
            table = db.execute("SELECT 1 FROM sqlite_master WHERE name='ui_error_alerts'").fetchone()
            count = db.execute("SELECT count(*) FROM ui_error_alerts").fetchone()[0] if table else 0
        self.assertEqual(count, 0)

    def test_http_requires_existing_csrf_boundary_and_respects_server_workspace(self):
        server = make_ui_server(CoordinationStore(self.root / "state.sqlite3"), port=0, cwd=str(self.root / "folder"))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}"
            with urllib.request.urlopen(url + "/api/browser/config") as response:
                token = json.load(response)["token"]
            def request(root, headers):
                return urllib.request.urlopen(urllib.request.Request(url + "/api/browser/files/list",
                    data=json.dumps({"root": str(root)}).encode(),
                    headers={"Content-Type": "application/json", **headers}))
            with self.assertRaises(urllib.error.HTTPError) as exc:
                request(self.root / "folder", {})
            self.assertEqual(exc.exception.code, 403); exc.exception.close()
            headers = {"X-Agent-Coord-Token": token}
            with request(self.root / "folder", headers) as response:
                self.assertEqual(json.load(response)["entries"], [])
            with self.assertRaises(urllib.error.HTTPError) as exc:
                request(self.root, headers)
            self.assertEqual(exc.exception.code, 400); exc.exception.close()
            with self.assertRaises(urllib.error.HTTPError) as exc:
                request(self.root / "folder", {**headers, "Origin": "https://untrusted.example"})
            self.assertEqual(exc.exception.code, 403); exc.exception.close()
        finally:
            server.shutdown(); server.server_close(); worker.join()

    def test_http_listing_records_unavailable_folders_as_validation(self):
        store = CoordinationStore(self.root / "state.sqlite3")
        server = make_ui_server(store, port=0, cwd=str(self.root))
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/api/browser/"
            with urllib.request.urlopen(url + "config") as response:
                headers = {"Content-Type": "application/json", "X-Agent-Coord-Token": json.load(response)["token"]}

            def list_failure(root, path=""):
                request = urllib.request.Request(url + "files/list", headers=headers,
                                                 data=json.dumps({"root": str(root), "path": path}).encode())
                with self.assertRaises(urllib.error.HTTPError) as failure:
                    urllib.request.urlopen(request)
                with failure.exception as response:
                    self.assertEqual(response.status, 400)
                    return json.load(response)

            for root, path in ((self.root / "removed", ""), (self.root, "folder/removed"),
                               (self.root, "z.txt"), (self.root / "z.txt", "")):
                with self.subTest(root=root, path=path):
                    self.assertEqual(list_failure(root, path)["code"], "folder_unavailable")
            with patch.object(files.os, "scandir", side_effect=PermissionError(errno.EACCES, "Denied")):
                self.assertEqual(list_failure(self.root, "folder")["code"], "folder_unavailable")
            with patch.object(files.os, "scandir", side_effect=OSError(errno.EIO, "I/O failure")):
                self.assertEqual(list_failure(self.root), {"error": "Could not read this folder. Try Refresh."})
        finally:
            server.shutdown(); server.server_close(); worker.join()

        with store.reading(), store._connection() as db:
            alerts = db.execute("""
                SELECT severity, error_class, sum(occurrence_count) FROM ui_error_alerts
                WHERE route = '/api/browser/files/list' AND http_method = 'POST' AND http_status = 400
                GROUP BY severity, error_class ORDER BY severity
            """).fetchall()
        self.assertEqual([tuple(alert) for alert in alerts], [
            ("defect", "CoordinationError", 1), ("validation", "FolderUnavailableError", 5),
        ])


if __name__ == "__main__":
    unittest.main()
