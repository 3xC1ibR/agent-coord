"""Address attached conversation images instead of embedding them in reads.

Lossless transcripts keep each attached image as a base64 data URL inside its
turn. Embedding those URLs in every conversation read made one conversation
with three photographs a 12 MB response, which a slow link could not finish
before the client's read deadline. Browser-bound reads therefore replace each
well-formed image data URL with a same-origin address of that image within its
turn. The address names the image by the SHA-256 digest of its data URL, so a
response can be cached indefinitely and a changed turn can never serve stale
bytes. The image route decodes the image from the same lossless turn on
demand; no second copy of any image is stored.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import re
from typing import Any, Callable
from urllib.parse import quote

ROUTE_PREFIX = "/api/browser/conversations/"
DIGEST_CHARACTERS = 64
IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})
_HEADER = re.compile(r"data:(image/(?:png|jpeg|webp|gif));base64")
_DIGEST = re.compile(r"[0-9a-f]{64}")


def image_digest(url: str) -> str:
    return hashlib.sha256(url.encode("utf-8", "surrogatepass")).hexdigest()


def image_path(thread_id: str, turn_id: str, digest: str) -> str:
    return f"{ROUTE_PREFIX}{quote(thread_id, safe='')}/turns/{quote(turn_id, safe='')}/images/{digest}"


def _media_type(url: Any) -> str | None:
    """Return the media type of a well-formed image data URL header, else None."""
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return None
    header, separator, encoded = url.partition(",")
    match = _HEADER.fullmatch(header)
    if not separator or not encoded or match is None:
        return None
    return match.group(1)


def _decoded_length(url: str) -> int:
    encoded = url.partition(",")[2].rstrip("=")
    return len(encoded) * 3 // 4


def _reference(part: Any, thread_id: str, turn_id: str) -> dict | None:
    if not isinstance(part, dict) or part.get("type") != "image":
        return None
    url = part.get("url")
    media_type = _media_type(url)
    if media_type is None:
        return None
    return {
        **part,
        "url": image_path(thread_id, turn_id, image_digest(url)),
        "mediaType": media_type,
        "byteLength": _decoded_length(url),
    }


def externalize_item(item: Any, thread_id: str, turn_id: Any) -> Any:
    """Return the item with addressed images; the argument is never changed.

    Abridged items keep their shortened values: a truncated data URL names no
    complete image, and the full turn remains available on demand.
    """
    if not isinstance(item, dict) or not isinstance(turn_id, str) or not turn_id or item.get("abridged"):
        return item
    content = item.get("content")
    if not isinstance(content, list):
        return item
    replaced = None
    for index, part in enumerate(content):
        reference = _reference(part, thread_id, turn_id)
        if reference is not None:
            if replaced is None:
                replaced = list(content)
            replaced[index] = reference
    return item if replaced is None else {**item, "content": replaced}


def externalize_turn(turn: Any, thread_id: str) -> Any:
    if not isinstance(turn, dict) or not isinstance(turn.get("items"), list):
        return turn
    turn_id = turn.get("id")
    items = turn["items"]
    replaced = [externalize_item(item, thread_id, turn_id) for item in items]
    if all(new is old for new, old in zip(replaced, items)):
        return turn
    return {**turn, "items": replaced}


def externalize_thread(thread: Any, thread_id: str) -> Any:
    """Return a thread payload whose turns address their images by route."""
    if not isinstance(thread, dict) or not isinstance(thread.get("turns"), list):
        return thread
    turns = thread["turns"]
    replaced = [externalize_turn(turn, thread_id) for turn in turns]
    if all(new is old for new, old in zip(replaced, turns)):
        return thread
    return {**thread, "turns": replaced}


def externalize_detail(detail: Any, thread_id: str) -> Any:
    """Return a conversation read whose thread addresses its images by route."""
    if not isinstance(detail, dict) or "thread" not in detail:
        return detail
    thread = externalize_thread(detail["thread"], thread_id)
    return detail if thread is detail["thread"] else {**detail, "thread": thread}


def externalize_event(event: Any) -> Any:
    """Return a stream event whose item or turn addresses its images by route."""
    if not isinstance(event, dict) or not isinstance(event.get("params"), dict):
        return event
    params = event["params"]
    thread_id = params.get("threadId")
    if not isinstance(thread_id, str) or not thread_id:
        return event
    changed = dict(params)
    turn = params.get("turn")
    if isinstance(turn, dict):
        changed["turn"] = externalize_turn(turn, thread_id)
    item = params.get("item")
    if isinstance(item, dict):
        turn_id = params.get("turnId") or (turn.get("id") if isinstance(turn, dict) else None)
        changed["item"] = externalize_item(item, thread_id, turn_id)
    if all(changed.get(key) is params.get(key) for key in ("turn", "item")):
        return event
    return {**event, "params": changed}


def valid_digest(digest: str) -> bool:
    return bool(_DIGEST.fullmatch(digest))


def find_image(turn: Any, digest: str) -> tuple[str, bytes] | None:
    """Return ``(media_type, data)`` for the turn's image with this digest."""
    if not isinstance(turn, dict) or not valid_digest(digest):
        return None
    for item in turn.get("items") or []:
        if not isinstance(item, dict) or not isinstance(item.get("content"), list):
            continue
        for part in item["content"]:
            if not isinstance(part, dict) or part.get("type") != "image":
                continue
            url = part.get("url")
            media_type = _media_type(url)
            if media_type is None or image_digest(url) != digest:
                continue
            encoded = url.partition(",")[2]
            try:
                # Browsers decode data URLs whose optional padding was omitted.
                return media_type, base64.b64decode(encoded + "=" * (-len(encoded) % 4), validate=True)
            except (ValueError, binascii.Error):
                return None
    return None


def resolve_image(
    thread_id: str,
    turn_id: str,
    digest: str,
    read_turn: Callable[[str, str], Any],
    *read_conversations: Callable[[str], Any],
) -> tuple[str, bytes] | None:
    """Locate an addressed image in its saved turn, else in a conversation read.

    A finalized turn is read by byte offset from the lossless transcript. A
    turn still running may exist only in the provider's live state, and some
    histories only in the provider-backed session read; each fallback read is
    tried in order only when the preceding sources lack the image.
    """
    if not valid_digest(digest):
        return None
    found = find_image(read_turn(thread_id, turn_id), digest)
    for read_conversation in read_conversations:
        if found is not None:
            break
        detail = read_conversation(thread_id)
        turns = ((detail or {}).get("thread") or {}).get("turns") or []
        turn = next((turn for turn in reversed(turns) if isinstance(turn, dict) and turn.get("id") == turn_id), None)
        found = find_image(turn, digest)
    return found
