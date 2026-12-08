"""Bounded provider retry observations, never provider text or request contents."""


def retry_diagnostic(params, *, provider, thread_id, turn_id, observed_at, previous=None):
    error = params.get("error")
    error = error if isinstance(error, dict) else {}
    # Classify locally; only fixed vocabulary crosses the diagnostic boundary.
    message = error.get("message")
    text = message[:4096].lower() if isinstance(message, str) else ""
    if "stream disconnected" in text or "decoding response body" in text:
        category, summary = "stream_disconnected", "The provider response stream disconnected."
    elif "timeout" in text or "timed out" in text:
        category, summary = "timeout", "The provider connection timed out."
    elif "connection" in text or "network" in text or "transport" in text:
        category, summary = "connection", "The provider connection was interrupted."
    elif "rate limit" in text:
        category, summary = "rate_limit", "The provider reported a rate limit."
    else:
        category, summary = "provider_error", "The provider reported a retryable error."
    record = {"provider": provider, "threadId": thread_id, "turnId": turn_id,
              "willRetry": True, "observedAt": observed_at, "category": category, "summary": summary,
              "noticeCount": min(1_000_000, (previous or {}).get("noticeCount", 0) + 1)}
    for source, target in (("retryAttempt", "attempt"), ("attempt", "attempt"), ("retryCount", "retryCount")):
        value = params.get(source, error.get(source))
        if type(value) is int and 0 <= value <= 1_000_000:
            record[target] = value
    return record


def finish_retry(record, status, observed_at):
    if not record or status == "completed":
        return None
    if record.get("willRetry") is False and record.get("terminalStatus") == status:
        return record
    return {**record, "willRetry": False, "terminalStatus": status, "terminalObservedAt": observed_at}
