"""Recognize plain-text provider diagnostics returned in place of an answer.

Providers report an exhausted quota, a rejected credential or an unavailable
service as ordinary assistant text followed by a normal end of turn. A turn
whose only answer is such a diagnostic performed no work and must be recorded
as failed. Recognition is deliberately narrow: the diagnostic must begin the
answer, be short, and be followed only by remedial guidance.
"""
import re


_NOTICES = {
    "ProviderQuotaExceeded": (
        "individual quota reached", "quota reached", "usage limit reached", "quota exceeded",
        "rate limit reached", "rate limit exceeded", "too many requests",
        "you've hit your limit", "you have hit your limit",
        "you've hit your usage limit", "you have hit your usage limit",
        "you've reached your usage limit", "you have reached your usage limit",
        "credit balance is too low", "resource has been exhausted",
    ),
    "ProviderAuthenticationError": (
        "authentication required", "authentication failed", "invalid api key",
        "unauthorized", "not logged in",
    ),
    "ProviderUnavailable": (
        "service unavailable", "the service is temporarily unavailable",
        "server is overloaded", "the model is overloaded", "overloaded",
    ),
}
# Complete banners, compared whole. Their words are ordinary enough that an
# agent could open a reply with them, so nothing may precede or follow.
_WHOLE_NOTICES = {
    # Antigravity: plan quota used and AI credits cannot cover the request.
    "⚠ your ai credits balance is too low to continue.": "ProviderQuotaExceeded",
}
# Error types of a structured API error printed in place of an answer.
_STRUCTURED = {
    "rate_limit_error": "ProviderQuotaExceeded", "insufficient_quota": "ProviderQuotaExceeded",
    "resource_exhausted": "ProviderQuotaExceeded", "authentication_error": "ProviderAuthenticationError",
    "permission_error": "ProviderAuthenticationError", "overloaded_error": "ProviderUnavailable",
}
_STRUCTURED_TYPE = re.compile(r'"(?:type|status|code)"\s*:\s*"(' + "|".join(_STRUCTURED) + r')"', re.I)
_PREFIX = re.compile(r"^(?:⚠[️]?\s*)?(?:(?:api )?error:\s*)?(?:\d{3}\s+)?", re.I)
_SEPARATORS = ".:!·•—–-,;| \n"
_DETAILS = re.compile(
    r"^(?:please\b|resets?\b|your limit\b|you have reached\b|try again\b|"
    r"retry\b|log in\b|sign in\b|contact\b|check\b|http\b|upgrade\b|wait\b|"
    r"run /login\b|visit\b|purchase\b|add credits\b|\{)", re.I)
# A diagnostic is a banner. A longer answer that opens with the same words
# is the agent's own prose.
NOTICE_LIMIT = 600
# How a turn ended when its only answer was a diagnostic.
NOTICE_TERMINATION = {"origin": "provider", "reason": "error_notice", "execution": "unknown"}


def _content(text):
    return _PREFIX.sub("", text.strip()).casefold()


def _banner(text):
    return " ".join(text.replace("\ufe0f", "").split()).casefold()


def notice_prefix(text):
    """Whether streamed text might still turn out to be a provider notice."""
    banner = _banner(text)
    if any(notice.startswith(banner) for notice in _WHOLE_NOTICES):
        return True
    content = _content(text)
    if len(content) > NOTICE_LIMIT:
        return False
    return content.startswith("{") or any(
        stem.startswith(content) or content.startswith(stem)
        for stems in _NOTICES.values() for stem in stems)


def provider_notice(text):
    """Return the diagnostic category of ``text``, or None for an answer."""
    if not isinstance(text, str):
        return None
    if kind := _WHOLE_NOTICES.get(_banner(text)):
        return kind
    content = _content(text)
    if not content or len(content) > NOTICE_LIMIT:
        return None
    if content.startswith("{"):
        structured = _STRUCTURED_TYPE.search(content)
        return _STRUCTURED[structured.group(1).casefold()] if structured else None
    for kind, stems in _NOTICES.items():
        for stem in stems:
            if not content.startswith(stem):
                continue
            suffix = content[len(stem):]
            if suffix and suffix[0] not in _SEPARATORS:
                continue
            detail = suffix.lstrip(_SEPARATORS)
            if not detail or _DETAILS.match(detail):
                return kind
    return None


def turn_notice(items):
    """Consider only the answer after the latest input or tool execution."""
    answers = []
    for item in items:
        if item.get("type") == "userMessage" or item.get("type") in {
            "mcpToolCall", "toolCall", "commandExecution", "dynamicToolCall",
            "fileChange", "webSearch", "collabAgentToolCall",
        }:
            answers.clear()
        elif item.get("type") == "agentMessage" and item.get("phase") != "commentary":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                answers.append(text.strip())
    return answers[0] if len(answers) == 1 and provider_notice(answers[0]) else None
