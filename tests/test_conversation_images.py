from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/agent-coord/scripts"))

from agent_coord.codex_app_server import BrowserSessions
from agent_coord.conversation_images import (
    externalize_detail,
    externalize_event,
    externalize_thread,
    find_image,
    image_digest,
    image_path,
    resolve_image,
)
from agent_coord.store import CoordinationStore
from agent_coord.ui import make_ui_server
from test_codex_app_server import FakeCodex

PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII=")


def data_url(data=PNG, mime="image/png"):
    return f"data:{mime};base64," + base64.b64encode(data).decode()


def turn(turn_id="turn-1", *parts, extra_items=()):
    return {"id": turn_id, "status": "completed", "items": [
        {"id": "user-1", "type": "userMessage", "content": [{"type": "text", "text": "Look"}, *parts]},
        *extra_items,
    ]}


class ExternalizationTests(unittest.TestCase):
    def test_image_data_urls_become_digest_addresses_without_changing_the_source(self):
        large = PNG + b"x" * 300_000
        source = {"id": "thread/1", "turns": [turn("turn 1", {"type": "image", "url": data_url(large)})]}
        original = json.dumps(source)
        view = externalize_thread(source, "thread/1")
        self.assertEqual(json.dumps(source), original)
        part = view["turns"][0]["items"][0]["content"][1]
        digest = image_digest(data_url(large))
        self.assertEqual(part["url"], image_path("thread/1", "turn 1", digest))
        self.assertEqual(part["url"], f"/api/browser/conversations/thread%2F1/turns/turn%201/images/{digest}")
        self.assertEqual((part["mediaType"], part["byteLength"]), ("image/png", len(large)))
        self.assertLess(len(json.dumps(view)), 1000)
        self.assertEqual(view["turns"][0]["items"][0]["content"][0], {"type": "text", "text": "Look"})

    def test_unchanged_payloads_keep_their_identity(self):
        source = {"turns": [turn("turn-1")]}
        self.assertIs(externalize_thread(source, "thread"), source)
        detail = {"thread": source, "running": False}
        self.assertIs(externalize_detail(detail, "thread"), detail)
        self.assertIs(externalize_detail({"error": "x"}, "thread")["error"], "x")

    def test_malformed_unsupported_abridged_and_unidentified_images_stay_inline(self):
        inline = [
            {"type": "image", "url": "data:image/svg+xml;base64,PHN2Zy8+"},
            {"type": "image", "url": "data:image/png,raw"},
            {"type": "image", "url": "data:image/png;base64,"},
            {"type": "image", "url": "https://example.com/a.png"},
            {"type": "localImage", "path": "/private/a.png"},
        ]
        source = {"turns": [turn("turn-1", *inline)]}
        self.assertIs(externalize_thread(source, "thread"), source)
        abridged = {"turns": [{"id": "turn-1", "items": [
            {"type": "mcpToolCall", "abridged": True, "content": [{"type": "image", "url": data_url()}]}]}]}
        self.assertIs(externalize_thread(abridged, "thread"), abridged)
        unidentified = {"turns": [{"items": [{"type": "userMessage", "content": [{"type": "image", "url": data_url()}]}]}]}
        self.assertIs(externalize_thread(unidentified, "thread"), unidentified)

    def test_stream_events_address_item_and_turn_images(self):
        item = {"id": "user-1", "type": "userMessage", "content": [{"type": "image", "url": data_url()}]}
        event = {"seq": 4, "method": "item/started", "params": {"threadId": "thread", "turnId": "turn-1", "item": item}}
        changed = externalize_event(event)
        self.assertEqual(changed["params"]["item"]["content"][0]["url"],
                         image_path("thread", "turn-1", image_digest(data_url())))
        self.assertEqual(event["params"]["item"]["content"][0]["url"], data_url())
        completed = {"method": "turn/completed", "params": {"threadId": "thread", "turn": turn("turn-2", {"type": "image", "url": data_url()})}}
        self.assertTrue(externalize_event(completed)["params"]["turn"]["items"][0]["content"][1]["url"].startswith("/api/"))
        quiet = {"method": "browser/changed", "params": {"threadId": "thread"}}
        self.assertIs(externalize_event(quiet), quiet)

    def test_resolution_reads_the_saved_turn_then_the_running_conversation(self):
        saved = turn("turn-1", {"type": "image", "url": data_url()})
        digest = image_digest(data_url())
        self.assertEqual(find_image(saved, digest), ("image/png", PNG))
        self.assertIsNone(find_image(saved, "0" * 64))
        self.assertIsNone(find_image(saved, "not-a-digest"))
        self.assertEqual(resolve_image("thread", "turn-1", digest, lambda *_: saved), ("image/png", PNG))
        running = {"thread": {"turns": [turn("turn-2", {"type": "image", "url": data_url(PNG, "image/png")})]}}
        reads = []
        self.assertEqual(resolve_image("thread", "turn-2", digest, lambda *_: None,
                                       lambda thread: reads.append(thread) or running), ("image/png", PNG))
        self.assertEqual(reads, ["thread"])
        self.assertIsNone(resolve_image("thread", "turn-2", "../../etc", lambda *_: saved, lambda _: running))
        # A provider-backed history is consulted only after the earlier sources miss.
        self.assertEqual(resolve_image("thread", "turn-2", digest, lambda *_: None, lambda _: None,
                                       lambda _: running), ("image/png", PNG))

    def test_unpadded_data_urls_that_browsers_decode_are_served(self):
        unpadded = data_url().rstrip("=")
        self.assertNotEqual(unpadded, data_url())
        source = turn("turn-1", {"type": "image", "url": unpadded})
        part = externalize_thread({"turns": [source]}, "thread")["turns"][0]["items"][0]["content"][1]
        self.assertEqual(part["byteLength"], len(PNG))
        self.assertEqual(find_image(source, image_digest(unpadded)), ("image/png", PNG))


class ConversationImageHTTPTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)
        self.url = "http://127.0.0.1:" + str(self.server.server_address[1])
        self.thread_id = self.sessions.create({})["session"]["thread_id"]

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)
        self.sessions.close()

    def request(self, path, headers=None, references=True):
        headers = {**({"X-Agent-Coord-Image-References": "1"} if references else {}), **(headers or {})}
        request = urllib.request.Request(self.url + path, headers=headers)
        try:
            response = urllib.request.urlopen(request, timeout=5)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.status, response.read(), response.headers

    def test_open_transfers_addresses_and_the_image_route_serves_exact_bytes(self):
        photographs = [PNG + bytes([index]) * 2_000_000 for index in range(3)]
        self.sessions.send(self.thread_id, {"message": "Compare", "images": [
            {"name": f"photo-{index}.png", "url": data_url(data)} for index, data in enumerate(photographs)]})
        for view in ("recent", "complete"):
            with self.subTest(view=view):
                status, body, _ = self.request(f"/api/browser/conversations/{self.thread_id}/open?view={view}")
                self.assertEqual(status, 200)
                # Three 2 MB photographs once made every open a multi-megabyte transfer.
                self.assertLess(len(body), 64 * 1024)
                self.assertNotIn(b"data:image", body)
        detail = json.loads(self.request(f"/api/browser/conversations/{self.thread_id}/open?view=recent")[1])
        parts = [part for item in detail["thread"]["turns"][-1]["items"] if item["type"] == "userMessage"
                 for part in item["content"] if part["type"] == "image"]
        self.assertEqual(len(parts), 3)
        for part, data in zip(parts, photographs):
            status, body, headers = self.request(part["url"])
            self.assertEqual((status, body, headers["Content-Type"]), (200, data, "image/png"))
            self.assertEqual(headers["Cache-Control"], "private, max-age=31536000, immutable")
            self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
            self.assertEqual(part["byteLength"], len(data))
            status, body, _ = self.request(part["url"], {"If-None-Match": headers["ETag"]})
            self.assertEqual((status, body), (304, b""))
        status, body, _ = self.request(f"/api/browser/sessions/{self.thread_id}")
        self.assertEqual(status, 200)
        self.assertNotIn(b"data:image", body)
        turn_id = detail["thread"]["turns"][-1]["id"]
        status, body, _ = self.request(f"/api/browser/sessions/{self.thread_id}/turns/{turn_id}/full")
        self.assertEqual(status, 200)
        self.assertNotIn(b"data:image", body)
        # Earlier clients render only inline data URLs and do not request references.
        status, legacy, legacy_headers = self.request(f"/api/browser/conversations/{self.thread_id}/open?view=recent", references=False)
        self.assertEqual(status, 200)
        self.assertEqual(legacy.count(b"data:image/png;base64,"), 3)
        self.assertNotEqual(legacy_headers["ETag"], self.request(f"/api/browser/conversations/{self.thread_id}/open?view=recent")[2]["ETag"])
        self.assertIn(b"data:image", self.request(f"/api/browser/sessions/{self.thread_id}/turns/{turn_id}/full", references=False)[1])
        # The lossless history still holds every image exactly as sent.
        history = self.sessions._history(self.thread_id)
        saved = [part["url"] for item in history["turns"][-1]["items"] if item["type"] == "userMessage"
                 for part in item["content"] if part["type"] == "image"]
        self.assertEqual(saved, [data_url(data) for data in photographs])

    def test_unknown_or_malformed_image_addresses_are_not_found(self):
        self.sessions.send(self.thread_id, {"images": [{"name": "a.png", "url": data_url()}]})
        turn_id = self.sessions._history(self.thread_id)["turns"][-1]["id"]
        base = f"/api/browser/conversations/{self.thread_id}"
        for path in (f"{base}/turns/{turn_id}/images/{'0' * 64}", f"{base}/turns/{turn_id}/images/short",
                     f"{base}/turns/missing/images/{image_digest(data_url())}",
                     f"{base}/turns/{turn_id}/images/{image_digest(data_url())}/extra"):
            with self.subTest(path=path):
                self.assertEqual(self.request(path)[0], 404)
        # An unknown thread is rejected like every other conversation route.
        self.assertEqual(self.request(f"/api/browser/conversations/missing/turns/{turn_id}/images/{image_digest(data_url())}")[0], 400)
        address = f"{base}/turns/{turn_id}/images/{image_digest(data_url())}"
        self.assertEqual(self.request(address)[1], PNG)
        tag = self.request(address)[2]["ETag"]
        # A validator never vouches for an image the conversation does not hold.
        missing = f'"{"0" * 64}"'
        self.assertEqual(self.request(f"{base}/turns/{turn_id}/images/{'0' * 64}", {"If-None-Match": missing})[0], 404)
        for header in (tag, "W/" + tag, '"other", ' + tag, "*"):
            with self.subTest(header=header):
                status, body, headers = self.request(address, {"If-None-Match": header})
                self.assertEqual((status, body, headers.get("Content-Length")), (304, b"", None))
        # Images are never gzip encoded, so a gzip-form validator names nothing here.
        self.assertEqual(self.request(address, {"If-None-Match": tag[:-1] + '-gzip"'})[0], 200)
        self.assertEqual(self.request(address)[2]["Cache-Control"], "private, max-age=31536000, immutable")

    def test_event_stream_addresses_images_only_for_clients_that_request_references(self):
        self.sessions.send(self.thread_id, {"images": [{"name": "a.png", "url": data_url(PNG + b"y" * 4096)}]})

        def first_batch(query):
            with urllib.request.urlopen(self.url + "/api/browser/events?after=0" + query, timeout=5) as response:
                while True:
                    line = response.readline()
                    if line.startswith(b"data: "):
                        return line
        self.assertIn(b"data:image/png;base64,", first_batch(""))
        batch = first_batch("&images=references")
        self.assertNotIn(b"data:image", batch)
        self.assertIn(b"/images/", batch)


if __name__ == "__main__":
    unittest.main()


class RemoteConversationImageTests(unittest.TestCase):
    """A paired remote device negotiates references, the JSON coding and image reuse."""

    def setUp(self):
        import http.client
        from agent_coord.remote_access import RemoteAccess
        from test_remote_access import FakeTailscale
        self.http = http.client
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.store = CoordinationStore(self.root / "state.sqlite3")
        self.sessions = BrowserSessions(self.store, str(self.root), rpc_factory=FakeCodex)
        self.remote = RemoteAccess(self.root / "state.sqlite3", tailscale=FakeTailscale())
        self.server = make_ui_server(self.store, port=0, cwd=str(self.root), browser_sessions=self.sessions,
                                     remote_access=self.remote)
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.addCleanup(self.stop_server)
        self.remote.enable()
        link = self.remote.pairing()["url"]
        status, headers, _ = self.request("POST", "/api/remote/pair", {"token": link.split("#pair=")[1], "name": "iPhone"},
                                          {"Origin": "https://mac.test.ts.net"}, cookie=False)
        self.assertEqual(status, 200)
        self.cookie = headers["Set-Cookie"].split(";")[0]
        self.thread_id = self.sessions.create({})["session"]["thread_id"]

    def stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.worker.join(2)
        self.sessions.close()

    def request(self, method, path, body=None, headers=None, cookie=True):
        connection = self.http.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=5)
        merged = {"Host": "mac.test.ts.net", **({"Cookie": self.cookie} if cookie else {}), **(headers or {})}
        if body is not None:
            merged["Content-Type"] = "application/json"
        try:
            connection.request(method, path, json.dumps(body) if body is not None else None, merged)
            response = connection.getresponse()
            return response.status, dict(response.getheaders()), response.read()
        finally:
            connection.close()

    def test_remote_open_selects_one_coding_and_images_revalidate_on_reuse(self):
        import gzip
        self.sessions.send(self.thread_id, {"message": "Compare " + "words " * 4000,
                                            "images": [{"name": "a.png", "url": data_url(PNG + b"z" * 500_000)}]})
        path = f"/api/browser/conversations/{self.thread_id}/open?view=recent"
        references = {"X-Agent-Coord-Image-References": "1"}
        # The provider settles the new turn asynchronously; compare one stable representation.
        previous = None
        for _ in range(100):
            current = self.request("GET", path, headers=references)[1]["ETag"]
            if current == previous:
                break
            previous = current
            threading.Event().wait(0.05)
        status, gzip_headers, body = self.request("GET", path, headers={**references, "Accept-Encoding": "gzip"})
        self.assertEqual((status, gzip_headers["Content-Encoding"], gzip_headers["Vary"]), (200, "gzip", "Accept-Encoding"))
        self.assertTrue(gzip_headers["ETag"].endswith('-gzip"'))
        detail = json.loads(gzip.decompress(body))
        self.assertNotIn("data:image", json.dumps(detail))
        status, identity_headers, _ = self.request("GET", path, headers=references)
        self.assertEqual(status, 200)
        self.assertNotIn("Content-Encoding", identity_headers)
        self.assertEqual(gzip_headers["ETag"], identity_headers["ETag"][:-1] + '-gzip"')
        # Each request is compared only with the validator of the coding it would receive.
        status, headers, _ = self.request("GET", path, headers={**references, "Accept-Encoding": "gzip",
                                                                "If-None-Match": gzip_headers["ETag"]})
        self.assertEqual((status, headers["ETag"], headers.get("Content-Length"), headers["Vary"]),
                         (304, gzip_headers["ETag"], None, "Accept-Encoding"))
        self.assertEqual(self.request("GET", path, headers={**references, "If-None-Match": gzip_headers["ETag"]})[0], 200)
        self.assertEqual(self.request("GET", path, headers={**references, "Accept-Encoding": "gzip",
                                                            "If-None-Match": identity_headers["ETag"]})[0], 200)
        status, headers, _ = self.request("GET", path, headers={**references, "Accept-Encoding": "gzip", "If-None-Match": "*"})
        self.assertEqual((status, headers["ETag"]), (304, gzip_headers["ETag"]))
        image = next(part for item in detail["thread"]["turns"][-1]["items"] if item["type"] == "userMessage"
                     for part in item["content"] if part["type"] == "image")
        status, headers, data = self.request("GET", image["url"])
        self.assertEqual((status, data, headers["Cache-Control"]), (200, PNG + b"z" * 500_000, "private, no-cache"))
        self.assertEqual(self.request("GET", image["url"], headers={"If-None-Match": headers["ETag"]})[0], 304)
        # Revoking the pairing ends access even to an image the device already holds.
        self.assertEqual(self.request("GET", image["url"], headers={"If-None-Match": headers["ETag"]}, cookie=False)[0], 401)


class ProviderBackedHistoryTests(unittest.TestCase):
    def test_a_history_without_a_local_transcript_keeps_inline_images(self):
        from agent_coord import ui
        handler = object.__new__(type("Probe", (), {}))
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        store = CoordinationStore(Path(temporary.name) / "state.sqlite3")
        sessions = BrowserSessions(store, temporary.name, rpc_factory=FakeCodex)
        self.addCleanup(sessions.close)
        server = make_ui_server(store, port=0, cwd=temporary.name, browser_sessions=sessions)
        self.addCleanup(server.server_close)
        payload = {"thread": {"turns": [turn("turn-1", {"type": "image", "url": data_url()})]}}
        request = server.RequestHandlerClass.__new__(server.RequestHandlerClass)
        request.headers = {"X-Agent-Coord-Image-References": "1"}
        with store.reading():
            self.assertIs(request._conversation_images(payload, "provider-only-thread"), payload)
