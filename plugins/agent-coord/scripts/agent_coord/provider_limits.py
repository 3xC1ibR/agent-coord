"""Read account quotas without starting model turns or retaining credentials.

Quota snapshots are account-wide and deliberately separate from thread_usage.
Private endpoint shapes were researched with Headroom (see docs/provider-usage.md).
Only normalized display fields leave this module; provider errors and tokens do not.
"""
from __future__ import annotations

import copy
import hashlib
import http.client
import json
import math
import os
import re
import selectors
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

from .antigravity_setup import provider_directory, resolve_runtime as antigravity_runtime
from .kimi_config import kimi_home, read_config, revision
from .kimi_setup import resolve_runtime as kimi_runtime
from .muse_setup import resolve_runtime as muse_runtime
from .store import CoordinationError

PROVIDERS = {"codex": "Codex", "claude": "Claude", "antigravity": "Antigravity",
             "kimi": "Kimi", "muse": "Muse"}
REFRESH_SECONDS = 120
MAX_BYTES = 2 * 1024 * 1024


class QuotaError(Exception):
    def __init__(self, message, *, state="error", retry_after=60):
        super().__init__(message)
        self.state, self.retry_after = state, retry_after


def _number(value, maximum=None):
    if type(value) not in (float, int) or not math.isfinite(value) or value < 0:
        return None
    return value if maximum is None or value <= maximum else None


def _text(value, fallback=""):
    return value[:160] if isinstance(value, str) and value.strip() else fallback


def _timestamp(value):
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            return parsed.timestamp() if parsed.tzinfo else None
        except (ValueError, OverflowError):
            return None
    return _number(value, 253402300799)


def _window(key, label, used, resets):
    return {"id": key, "label": label, "used_percent": _number(used),
            "resets_at": _timestamp(resets)}


def _duration(minutes, fallback):
    minutes = _number(minutes)
    if not minutes:
        return fallback
    if minutes == 10080:
        return "Weekly"
    if minutes % 1440 == 0:
        return f"{minutes / 1440:g}-day"
    if minutes % 60 == 0:
        return f"{minutes / 60:g}-hour"
    return f"{minutes:g}-minute"


def codex_windows(payload):
    if not isinstance(payload, dict):
        raise QuotaError("Codex returned an unrecognized quota response.")
    buckets = payload.get("rateLimitsByLimitId")
    if not isinstance(buckets, dict) or not buckets:
        single = payload.get("rateLimits")
        buckets = {"codex": single} if isinstance(single, dict) else {}
    windows = []
    for key, bucket in list(buckets.items())[:30]:
        if not isinstance(bucket, dict):
            continue
        name = _text(bucket.get("limitName"), _text(key, "Codex"))
        for kind in ("primary", "secondary"):
            value = bucket.get(kind)
            if isinstance(value, dict):
                label = _duration(value.get("windowDurationMins"), kind.title())
                if len(buckets) > 1 or key != "codex":
                    label = f"{name} · {label}"
                windows.append(_window(f"{key}:{kind}", label,
                                       value.get("usedPercent"), value.get("resetsAt")))
    return windows


def claude_windows(payload):
    if not isinstance(payload, dict):
        raise QuotaError("Claude returned an unrecognized quota response.")
    windows = []
    for key, label in (("five_hour", "5-hour"), ("seven_day", "Weekly")):
        value = payload.get(key)
        if isinstance(value, dict):
            windows.append(_window(key, label, value.get("utilization"), value.get("resets_at")))
    # Structured scoped limits include provider-supplied model names. Do not
    # infer models from experimental bucket keys or duplicate legacy buckets.
    scoped = payload.get("limits")
    if isinstance(scoped, list):
        for item in scoped[:30]:
            if not isinstance(item, dict) or item.get("kind") != "weekly_scoped":
                continue
            scope = item.get("scope")
            model = scope.get("model") if isinstance(scope, dict) else None
            name = _text(model.get("display_name")) if isinstance(model, dict) else ""
            if name:
                windows.append(_window("weekly:" + name, f"{name} · Weekly",
                                       item.get("percent"), item.get("resets_at")))
    if not any(w["id"].startswith("weekly:") for w in windows):
        for key, name in (("seven_day_sonnet", "Sonnet"), ("seven_day_opus", "Opus")):
            item = payload.get(key)
            if isinstance(item, dict):
                windows.append(_window(key, f"{name} · Weekly", item.get("utilization"), item.get("resets_at")))
    return windows


ANTIGRAVITY_LABELS = {"gemini-5h": "Gemini · 5-hour", "gemini-weekly": "Gemini · Weekly",
                      "3p-5h": "Claude and GPT · 5-hour", "3p-weekly": "Claude and GPT · Weekly"}
AGY_ACCOUNT = "agy sign-in"


def _valid_credit_balance(value):
    return type(value) is int and 0 <= value <= 2**53 - 1


def record_antigravity_credits(store, stream):
    """Import a user-exported agy /credits result without retaining its envelope."""
    from .provider_transport import atomic_record

    raw = stream.read(MAX_BYTES + 1)
    try:
        payload = json.loads(raw) if len(raw) <= MAX_BYTES else None
        if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
            raise ValueError
        command = payload["command"]
        balance = command["data"]["remaining_credits"]
        if command["name"] != "credits" or not _valid_credit_balance(balance):
            raise ValueError
    except (KeyError, TypeError, ValueError, RecursionError):
        raise CoordinationError("Expected the successful JSON output of agy /credits with a remaining credit balance.") from None
    reading = {"remaining": balance, "recorded_at": time.time()}
    directory = provider_directory(store)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    atomic_record(directory / "credit-balance.json", reading)
    return reading


def _recorded_antigravity_credits(store):
    path = provider_directory(store) / "credit-balance.json"
    try:
        with path.open("rb") as stream:
            raw = stream.read(1025)
        if len(raw) > 1024:
            return None
        reading = json.loads(raw)
        balance = reading["remaining"]
        recorded = _number(reading["recorded_at"], 253402300799)
        if _valid_credit_balance(balance) and recorded is not None:
            return {"remaining": balance, "recorded_at": recorded}
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        pass
    return None


def _first(mapping, *keys):
    return next((mapping[key] for key in keys if key in mapping), None)


# After a mid-window refill the provider briefly reports slightly more than a
# full allowance (1.0045195 was observed). Up to this bound that means full.
ANTIGRAVITY_FULL_TOLERANCE = 1.05
FRACTION_FAILURE_INTERVAL = 3600
FRACTION_FAILURE_BYTES = 256 * 1024


def _antigravity_remaining(fraction):
    """Return (remaining fraction, rejection reason); exactly one is None."""
    if fraction is None:
        return 0, None
    if type(fraction) not in (float, int) or not math.isfinite(fraction):
        return None, "non_numeric"
    if fraction < 0:
        return None, "negative"
    if fraction > ANTIGRAVITY_FULL_TOLERANCE:
        return None, "above_range"
    return min(fraction, 1), None


class RejectedFractionLog:
    """Durable, bounded record of quota fractions the parser refused.

    A refused fraction is displayed as unknown usage, which callers read as no
    capacity, so it must be diagnosable afterwards. Rows hold a time, a bucket
    and a reason: never the value, the payload or an account. The file sits
    beside the coordination database and keeps one rotated predecessor.
    """
    def __init__(self, database_path, *, clock=time.time):
        self.path = Path(database_path).with_suffix(".provider-limits-failures.jsonl")
        self.clock, self.lock, self.recorded = clock, threading.Lock(), {}

    def record(self, bucket, reason):
        # Bucket identifiers are provider-supplied text; log only known ones.
        bucket = bucket if bucket in ANTIGRAVITY_LABELS else "sha256:" + hashlib.sha256(
            str(bucket).encode()).hexdigest()[:12]
        now = self.clock()
        with self.lock:
            previous = self.recorded.get((bucket, reason))
            if previous is not None and 0 <= now - previous < FRACTION_FAILURE_INTERVAL:
                return
            if len(self.recorded) >= 256:
                self.recorded.clear()
            self.recorded[(bucket, reason)] = now
            row = {"at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
                   "surface": "provider-limits", "operation": "antigravity_windows",
                   "provider": "antigravity", "bucket": bucket, "reason": reason}
            try:
                if self.path.exists() and self.path.stat().st_size >= FRACTION_FAILURE_BYTES:
                    os.replace(self.path, self.path.with_name(self.path.name + ".1"))
                with self.path.open("a", encoding="utf-8") as stream:
                    stream.write(json.dumps(row, separators=(",", ":")) + "\n")
            except OSError:
                pass  # Diagnostics never block a quota reading.


def antigravity_windows(payload, rejected=None):
    """Normalize quota groups from `agy usage --json` or retrieveUserQuotaSummary.

    `agy usage --json` nests groups in command.data and uses snake_case keys;
    the REST response uses camelCase. Both omit a zero remaining fraction
    (proto3/omitempty), so a listed bucket without one is fully used.

    A fraction just above 1 is a full allowance. Any other fraction outside
    0..1 is unknown usage and is reported to `rejected(bucket, reason)`. A
    bucket the provider marks disabled does not currently apply: it carries
    `disabled: True` and no usage, whatever fraction accompanies it.
    """
    if not isinstance(payload, dict):
        raise QuotaError("Antigravity returned an unrecognized quota response.")
    command = payload.get("command")
    data = command.get("data") if isinstance(command, dict) else None
    response = payload.get("response")
    groups = next((value.get("groups") for value in (data, payload, response)
                   if isinstance(value, dict) and isinstance(value.get("groups"), list)), None)
    if not isinstance(groups, list):
        raise QuotaError("Antigravity returned an unrecognized quota response.")
    windows, seen = [], set()
    for group in groups[:30]:
        if not isinstance(group, dict) or not isinstance(group.get("buckets"), list):
            continue
        pool = _text(_first(group, "displayName", "name"))
        for bucket in group["buckets"][:30]:
            if not isinstance(bucket, dict):
                continue
            key = _text(_first(bucket, "bucketId", "id"))
            if not key or key in seen:
                continue
            seen.add(key)
            disabled = bucket.get("disabled") is True
            remaining = None
            if not disabled:
                remaining, reason = _antigravity_remaining(_first(bucket, "remainingFraction", "remaining_fraction"))
                if reason and rejected is not None:
                    rejected(key, reason)
            label = ANTIGRAVITY_LABELS.get(key)
            if label is None:
                window = {"5h": "5-hour", "weekly": "Weekly"}.get(_text(bucket.get("window")), "")
                label = f"{pool} · {window}" if pool and window else _text(_first(bucket, "displayName", "name"), key)
            windows.append(_window(key, label, None if remaining is None else round((1 - remaining) * 100, 4),
                                   _first(bucket, "resetTime", "reset_time")))
            if disabled:
                windows[-1]["disabled"] = True
    return windows


MUSE_NO_USAGE = "No usage recorded in the current window yet; limits appear after the first Muse turn."


MUSE_NO_ALLOWANCE = "This Muse Code sign-in has no subscription allowance."
MUSE_RETENTION_VERSION = 1
MUSE_RETENTION_BYTES = 16 * 1024
MUSE_WINDOW_IDS = ("current", "weekly")


def _replace_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            json.dump(value, stream, sort_keys=True, allow_nan=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


class MuseWindowRecord:
    """Durable copy of the last Muse windows this Mac observed.

    Muse reports nothing between a window reset and the first turn of the new
    window, so a restarted runtime would otherwise know nothing until someone
    uses Muse. The record lives beside the coordination database, never in a
    repository. Reading it never raises: a missing record is empty, and an
    unreadable or malformed one is empty and counted in ``failures.json``.
    Only unexpired windows are ever returned.
    """
    def __init__(self, database_path):
        database = Path(database_path).expanduser()
        self.directory = database.with_name("." + database.name + ".provider-limits")
        self.path = self.directory / "muse_windows.json"
        self.failures = self.directory / "failures.json"

    def write(self, windows, observed_at):
        try:
            _replace_json(self.path, {"version": MUSE_RETENTION_VERSION, "observed_at": observed_at,
                                      "windows": windows})
        except (OSError, ValueError, TypeError):
            self._failure("write_failed", observed_at)

    def clear(self):
        try:
            self.path.unlink(missing_ok=True)
        except OSError:
            self._failure("clear_failed", time.time())

    def unexpired(self, now):
        """Return (windows, observed_at) for windows that still reset in the future."""
        try:
            with self.path.open("rb") as source:
                raw = source.read(MUSE_RETENTION_BYTES + 1)
        except FileNotFoundError:
            return [], None
        except OSError:
            self._failure("record_unreadable", now)
            return [], None
        try:
            if len(raw) > MUSE_RETENTION_BYTES:
                raise ValueError("oversized")
            record = json.loads(raw)
            if not isinstance(record, dict) or record.get("version") != MUSE_RETENTION_VERSION:
                raise ValueError("unrecognized")
            observed_at = _number(record.get("observed_at"))
            # A reading dated after this moment cannot be trusted to be this account's past.
            if not observed_at or observed_at > now + 60 or not isinstance(record.get("windows"), list):
                raise ValueError("unrecognized")
            windows, seen = [], set()
            for row in record["windows"]:
                if (not isinstance(row, dict) or row.get("id") not in MUSE_WINDOW_IDS or row["id"] in seen
                        or not isinstance(row.get("label"), str)
                        or (row.get("used_percent") is not None and _number(row["used_percent"]) is None)
                        or (row.get("resets_at") is not None and _number(row["resets_at"]) is None)):
                    raise ValueError("unrecognized")
                seen.add(row["id"])
                if row.get("resets_at") is not None and row["resets_at"] > now:
                    windows.append({"id": row["id"], "label": _text(row["label"], row["id"]),
                                    "used_percent": row.get("used_percent"), "resets_at": row["resets_at"]})
            return windows, observed_at
        except (ValueError, RecursionError):
            self._failure("record_invalid", now)
            return [], None

    def _failure(self, code, now):
        # Fixed codes only; one counted row per code bounds the ledger.
        try:
            try:
                with self.failures.open("rb") as source:
                    ledger = json.loads(source.read(MUSE_RETENTION_BYTES))
            except (OSError, ValueError, RecursionError):
                ledger = {}
            if not isinstance(ledger, dict):
                ledger = {}
            row = ledger.get(code) if isinstance(ledger.get(code), dict) else {}
            count = row.get("count") if type(row.get("count")) is int else 0
            ledger = {key: value for key, value in ledger.items()
                      if key in ("write_failed", "clear_failed", "record_unreadable", "record_invalid")}
            ledger[code] = {"operation": "muse_windows", "first": row.get("first") or now, "last": now,
                            "count": count + 1}
            _replace_json(self.failures, ledger)
        except (OSError, ValueError, TypeError):
            pass


def _milliseconds(value):
    number = _number(value)
    return None if number is None else number / 1000


def muse_windows(allowance):
    """Normalize a Muse SubscriptionUsage (MSP usage/read or `muse usage --json`).

    MSP uses camelCase with epoch-millisecond resets. Snake-case fields from the
    CLI's internal snapshot are accepted too; usedPercent may exceed 100.
    """
    if not isinstance(allowance, dict):
        raise QuotaError("Muse returned an unrecognized usage response.")
    windows = []
    for key, fallback in (("window", "Current"), ("weekly", "Weekly")):
        block = allowance.get(key)
        if not isinstance(block, dict):
            continue
        used = _first(block, "usedPercent", "used_percent")
        if "resetsAtMs" in block:
            resets = _milliseconds(block["resetsAtMs"])
        else:
            resets = _first(block, "resetsAt", "resets_at")
            if type(resets) in (int, float) and resets > 253402300799:
                resets = resets / 1000
        minutes = _first(block, "windowDurationMins", "window_duration_mins")
        # `muse usage --json` omits the duration; Muse calls this block "Current".
        label = (f"Current · {_duration(minutes, '')}" if _number(minutes) else fallback) if key == "window" else "Weekly"
        windows.append(_window("current" if key == "window" else "weekly", label, used, resets))
    if not windows:
        raise QuotaError("Muse returned an unrecognized usage response.")
    return windows


def kimi_windows(payload):
    usages = payload.get("usages") if isinstance(payload, dict) else None
    if not isinstance(usages, dict):
        raise QuotaError("Kimi returned an unrecognized quota response.")
    windows = []
    for key, identifier, label in (
        ("limit5h", "five_hour", "5 hours"), ("monthTotal", "monthly_total", "Monthly total"),
        ("limit7d", "seven_day", "Weekly"), ("monthCode", "monthly_code", "Monthly code contribution"),
    ):
        entry = usages.get(key)
        if not isinstance(entry, dict):
            continue
        ratio = _number(entry.get("usedRatio"))
        percent = _number(ratio * 100.0) if ratio is not None else None
        if percent is None:
            continue
        window = _window(identifier, label, percent, entry.get("resetAt"))
        if identifier == "monthly_code":
            window["breakdown_of"] = "monthly_total"
        windows.append(window)
    return windows


def _kimi_account_revision():
    home = kimi_home()
    config_path = home / "config.toml"
    config_revision = revision(config_path)
    _, config = read_config(config_path)
    models, providers = config.get("models") or {}, config.get("providers") or {}
    model = models.get(config.get("default_model"), {})
    key = model.get("provider")
    if key != "managed:kimi-code":
        if key is None:
            raise QuotaError("Open Kimi Code and sign in to read account limits.", state="sign_in_required")
        raise QuotaError("Account limits require a managed Kimi Code connection.", state="unsupported")
    provider = providers.get(key, {})
    base = str(provider.get("base_url", "")).rstrip("/")
    if base not in {"https://api.kimi.com/coding/v1", "https://api.kimi.ai/coding/v1"}:
        raise QuotaError("Account limits require the Kimi Code service address.", state="unsupported")
    auth = provider.get("oauth") or {}
    match = re.fullmatch(r"oauth/([a-zA-Z0-9_-]{1,128})", str(auth.get("key")))
    if auth.get("storage") != "file" or not match:
        raise QuotaError("Open Kimi Code and sign in to read account limits.", state="sign_in_required")
    path = home / "credentials" / (match[1] + ".json")
    if path.resolve() != path or not path.is_file():
        raise QuotaError("Open Kimi Code and sign in to read account limits.", state="sign_in_required")
    return config_revision, path, revision(path)


def _kimi_web_endpoint(stdout):
    # The CLI writes one readiness line with an ephemeral loopback bearer.
    # Read bounded chunks so a partial line cannot defeat the startup deadline.
    deadline = time.monotonic() + 8
    data = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(stdout, selectors.EVENT_READ)
        while len(data) < 4096 and selector.select(max(0, deadline - time.monotonic())):
            chunk = os.read(stdout.fileno(), 4096 - len(data))
            if not chunk:
                break
            data.extend(chunk)
            line, separator, _ = data.partition(b"\n")
            if separator:
                try:
                    ready = json.loads(line)
                except ValueError:
                    break
                if not isinstance(ready, dict):
                    break
                origin = ready.get("origin")
                token = ready.get("token")
                port = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", origin) if isinstance(origin, str) else None
                if (port and 0 < int(port[1]) <= 65535 and isinstance(token, str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", token)):
                    return int(port[1]), token
                break
    raise QuotaError("Kimi Code could not start its usage service. Check that Kimi Code CLI is up to date.")


def _kimi_web_read(port, token, resource):
    # Do not use a proxy or follow a redirect with the loopback bearer.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=9)
    try:
        connection.request("GET", "/api/v1/oauth/" + resource,
                           headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
        with connection.getresponse() as response:
            if response.status == 404:
                raise QuotaError("This Kimi Code CLI version does not expose account usage. Update Kimi Code CLI.",
                                 state="unavailable")
            if response.status != 200:
                raise QuotaError("Kimi Code could not return account usage.")
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized")
        envelope = json.loads(raw)
    except (OSError, ValueError, http.client.HTTPException):
        raise QuotaError("Could not read account usage from Kimi Code.") from None
    finally:
        connection.close()
    result = envelope.get("data") if isinstance(envelope, dict) else None
    if not isinstance(result, dict) or result.get("kind") not in ("ok", "error"):
        raise QuotaError("Kimi Code returned an unrecognized usage response.")
    if result["kind"] == "ok":
        return result
    status = result.get("status")
    if status == 401:
        raise QuotaError("Open Kimi Code and sign in to read account limits.", state="sign_in_required")
    if status in (403, 404):
        raise QuotaError("Kimi Code did not provide account limits for this account.", state="unavailable")
    if status == 429:
        raise QuotaError("Kimi Code asked us to wait before refreshing.", retry_after=120)
    raise QuotaError("Kimi Code could not return account usage. Try again shortly.")


def _run_json(command, *, env, timeout=25):
    """Run a provider CLI that prints one JSON object. Output never leaves this module."""
    with tempfile.TemporaryDirectory(prefix="ribbon-quota-") as scratch:
        # A signed-out CLI must never open a browser for a background refresh.
        for opener in ("open", "xdg-open"):
            stub = Path(scratch) / opener
            stub.write_text("#!/bin/sh\nexit 1\n")
            stub.chmod(0o700)
        env = {**env, "PATH": scratch + os.pathsep + env.get("PATH", os.defpath),
               "BROWSER": "/usr/bin/false", "NO_COLOR": "1"}
        try:
            completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout, check=False,
                                       stdin=subprocess.DEVNULL, cwd=scratch, env=env)
        except subprocess.TimeoutExpired:
            raise QuotaError("The provider took too long to report usage. Try again shortly.") from None
        except OSError:
            raise QuotaError("The provider command could not be started.", state="unavailable") from None
    output = (completed.stdout or "")[:MAX_BYTES]
    start = output.find("{")
    try:
        value = json.loads(output[start:]) if start >= 0 else None
    except ValueError:
        value = None
    return completed.returncode, value, ((completed.stderr or "") + output)[-4000:].lower()


def _signed_out(text):
    return any(marker in text for marker in ("not logged in", "not signed in", "muse login", "agy login",
                                             "please sign in", "please log in", "unauthenticated", "sign in to"))


def _cli_environment():
    removed = {"GEMINI_HOME", "BROWSER", "AGENT_COORD_SESSION_ID", "CODEX_THREAD_ID", "CLAUDECODE",
               "CLAUDE_CODE_ENTRYPOINT", "AGENT_COORD_DELEGATION_ID"}
    return {k: v for k, v in os.environ.items() if k.upper() not in removed and not k.startswith("ZELLIJ")}


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward provider credentials to another destination.


def _http_json(url, *, headers=None, body=None, token_request=False):
    request = urllib.request.Request(url, headers={"Accept": "application/json", **(headers or {})},
        data=json.dumps(body).encode() if body is not None else None)
    if body is not None:
        request.add_header("Content-Type", "application/json")
    try:
        with urllib.request.build_opener(_NoRedirect()).open(request, timeout=12) as response:
            raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except urllib.error.HTTPError as exc:
        code = exc.code
        retry = exc.headers.get("Retry-After", "") if exc.headers else ""
        exc.close()
        if code == 401 or (token_request and code == 400):
            raise QuotaError("Sign-in needs refreshing. Open the provider and sign in, then refresh usage.",
                             state="sign_in_required") from None
        if code == 403:
            raise QuotaError("This sign-in cannot read account limits.", state="unavailable") from None
        if code == 429:
            delay = min(3600, max(60, int(retry))) if retry.isdigit() else 120
            raise QuotaError("The provider asked us to wait before refreshing.", retry_after=delay) from None
        raise QuotaError("The provider could not return usage. Try again shortly.") from None
    except (OSError, ValueError, urllib.error.URLError):
        raise QuotaError("Could not reach the provider or read its usage response.") from None


def _read_json(path):
    try:
        with path.open("rb") as source:
            raw = source.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise ValueError("oversized")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("not an object")
        return value
    except (OSError, ValueError):
        raise QuotaError("Provider sign-in could not be read. Open the provider and sign in again.",
                         state="sign_in_required") from None


def _has_claude_oauth(data) -> bool:
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    return isinstance(oauth, dict) and isinstance(oauth.get("accessToken"), str) and bool(oauth["accessToken"])


def _query_claude_keychain(account: str | None = None) -> dict:
    command = ["security", "find-generic-password", "-s", "Claude Code-credentials"]
    if account:
        command += ["-a", account]
    command.append("-w")
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=8, check=False)
        parsed = json.loads(result.stdout) if result.returncode == 0 else {}
        return parsed if isinstance(parsed, dict) else {}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {}


def _claude_keychain_credential() -> dict:
    from .context import current_username

    candidates: list[str] = []
    pw_user = current_username()
    if pw_user:
        candidates.append(pw_user)
    env_user = (os.environ.get("USER") or "").strip()
    uid = os.getuid() if hasattr(os, "getuid") else 0
    if env_user and env_user != "unknown" and not (uid != 0 and env_user == "root") and env_user not in candidates:
        candidates.append(env_user)
    for account in candidates:
        data = _query_claude_keychain(account)
        if _has_claude_oauth(data):
            return data
    fallback = _query_claude_keychain()
    return fallback if _has_claude_oauth(fallback) else {}


def _claude_credential():
    # ClaudeConnection removes inherited API keys to use the user's CLI login.
    # Match that behavior, while preserving explicit alternate provider routing.
    if os.environ.get("ANTHROPIC_BASE_URL") or any(os.environ.get(key) == "1" for key in
            ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")):
        raise QuotaError("Subscription quotas are unavailable for the configured API connection.", state="unsupported")
    supplied = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")
    if supplied:
        return {"accessToken": supplied}
    config = Path(os.environ.get("CLAUDE_CONFIG_DIR", str(Path.home() / ".claude"))).expanduser()
    path = config / ".credentials.json"
    if path.is_file():
        data = _read_json(path)
    elif sys.platform == "darwin" and not os.environ.get("CLAUDE_CONFIG_DIR"):
        data = _claude_keychain_credential()
    else:
        data = {}
    if not _has_claude_oauth(data):
        raise QuotaError("Sign in to Claude Code on this Mac to see its limits.", state="sign_in_required")
    return data["claudeAiOauth"]


class ProviderLimits:
    """Per-runtime cache: no background polling, no credentials in stored snapshots.

    Independent provider locks coalesce concurrent tabs. Refresh has a minimum
    interval even for manual requests; failures retain the last good snapshot.
    """
    def __init__(self, sessions, *, clock=time.time, collectors=None):
        self.sessions, self.clock = sessions, clock
        self.lock = threading.RLock()
        self.locks = {key: threading.Lock() for key in PROVIDERS}
        self.identities = {}
        self.google_access = None
        database = getattr(getattr(sessions, "store", None), "database_path", None)
        self.rejected_fraction = (RejectedFractionLog(database, clock=clock).record
                                  if isinstance(database, (str, os.PathLike)) else None)
        self.cache = {key: {"provider": key, "name": name, "state": "not_loaded", "windows": [],
                           "plan": None, "account": None, "observed_at": None, "checked_at": None,
                           "next_refresh_at": 0, "message": "Refresh to load account limits."}
                      for key, name in PROVIDERS.items()}
        self.collectors = collectors if collectors is not None else {
            "codex": self._codex, "claude": self._claude, "antigravity": self._antigravity, "muse": self._muse,
            "kimi": self._kimi}
        # Last observed Muse windows. Muse reports nothing between a window
        # reset and its first turn; an unexpired weekly block is still true.
        # With a coordination database they also survive a runtime restart.
        database = getattr(getattr(sessions, "store", None), "database_path", None)
        self.muse_record = MuseWindowRecord(database) if isinstance(database, (str, os.PathLike)) else None
        self.native_kimi = collectors is None
        self.kimi_observation = None
        self.muse_observed = []
        for key in PROVIDERS.keys() - self.collectors.keys():
            self.cache[key].update(state="unsupported", message="Account limits are not available from this integration yet.")

    def snapshot(self):
        with self.lock:
            if self.kimi_observation and self.cache["kimi"]["observed_at"] is not None:
                config_revision, path, credential_revision = self.kimi_observation
                if revision(kimi_home() / "config.toml") != config_revision or revision(path) != credential_revision:
                    self.cache["kimi"].update(windows=[], observed_at=None, plan=None, account=None, next_refresh_at=0,
                        state="not_loaded", message="Refresh to load current Kimi account limits.")
                    self.kimi_observation = None
            rows = copy.deepcopy(list(self.cache.values()))
        now = self.clock()
        for row in rows:
            row["stale"] = bool(row["observed_at"] is not None and
                                (row["state"] != "ready" or now - row["observed_at"] >= REFRESH_SECONDS))
            if row["provider"] == "antigravity" and row["account"] == AGY_ACCOUNT:
                row["credits"] = _recorded_antigravity_credits(self.sessions.store)
        return {"providers": rows, "refresh_seconds": REFRESH_SECONDS}

    def _identity(self, provider, value):
        digest = hashlib.sha256(value.encode()).hexdigest()
        with self.lock:
            if self.identities.get(provider) != digest:
                self.cache[provider].update(windows=[], observed_at=None, plan=None, account=None)
                self.identities[provider] = digest
        return digest

    def refresh(self, provider):
        if not isinstance(provider, str) or provider not in PROVIDERS:
            raise CoordinationError("Unknown usage provider.")
        with self.locks[provider]:
            current = self.cache[provider]
            try:
                if provider == "kimi" and self.native_kimi:
                    observed = _kimi_account_revision()
                    previous = self.identities.get(provider)
                    identity = self._identity(provider, repr(observed))
                    if previous != identity:
                        with self.lock:
                            current["next_refresh_at"] = 0
                with self.lock:
                    if provider not in self.collectors or self.clock() < current["next_refresh_at"]:
                        return self.snapshot()
                result = self.collectors[provider]()
                if provider == "kimi" and self.native_kimi:
                    current_revision = _kimi_account_revision()
                    if current_revision != observed:
                        # Kimi may rotate its OAuth credential during collection.
                        # Read again against the new revision before publishing usage.
                        observed = current_revision
                        result = self.collectors[provider]()
                        if _kimi_account_revision() != observed:
                            raise QuotaError("Kimi sign-in changed during refresh. Refresh account limits again.",
                                             state="unavailable")
                        self._identity(provider, repr(observed))
                windows = result.get("windows", [])
                if not windows:
                    raise QuotaError("This account did not report any quota windows.", state="unavailable")
                now = self.clock()
                with self.lock:
                    current.update(state="ready", message="", observed_at=now,
                                   checked_at=now, next_refresh_at=now + REFRESH_SECONDS)
                    current.update(result)
                    if provider == "kimi" and self.native_kimi:
                        self.kimi_observation = observed
            except Exception as exc:
                # Native transports and credential helpers may include secrets
                # in errors. Only our fixed messages may reach the UI or logs.
                error = exc if isinstance(exc, QuotaError) else QuotaError("Could not read provider limits. Try again shortly.")
                now = self.clock()
                with self.lock:
                    if error.state in {"sign_in_required", "unsupported", "unavailable"}:
                        current.update(windows=[], observed_at=None, plan=None, account=None)
                    current.update(state=error.state, message=str(error), checked_at=now,
                                   next_refresh_at=now + error.retry_after)
        return self.snapshot()

    def _kimi(self):
        try:
            runtime = kimi_runtime()
        except CoordinationError:
            raise QuotaError("Install Kimi Code CLI to read account limits.", state="unavailable") from None
        with tempfile.TemporaryDirectory(prefix="ribbon-kimi-usage-") as scratch:
            command = [runtime, "web", "--json", "--no-open", "--host", "127.0.0.1", "--port", "0"]
            try:
                process = subprocess.Popen(command, cwd=scratch, env=_cli_environment(),
                                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            except OSError:
                raise QuotaError("Kimi Code CLI could not be started.") from None
            with process:
                try:
                    port, token = _kimi_web_endpoint(process.stdout)
                    usage = _kimi_web_read(port, token, "usage")
                    windows = kimi_windows(usage.get("quota"))
                    plan = None
                    if windows:
                        try:
                            profile = _kimi_web_read(port, token, "userinfo").get("userInfo")
                            if isinstance(profile, dict):
                                plan = _text(profile.get("userLevelName")) or None
                        except QuotaError:
                            pass
                    return {"windows": windows, "plan": plan, "account": None}
                finally:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()

    def _codex(self):
        account = self.sessions.rpc.request("account/read", {"refreshToken": False}).get("account")
        if not isinstance(account, dict):
            raise QuotaError("Sign in to Codex on this Mac to see its limits.", state="sign_in_required")
        self._identity("codex", json.dumps(account, sort_keys=True))
        if account.get("type") == "apiKey":
            raise QuotaError("Subscription quotas are unavailable for an API-key connection.", state="unsupported")
        data = self.sessions.rpc.request("account/rateLimits/read")
        return {"windows": codex_windows(data), "plan": _text(account.get("planType")) or None,
                "account": _text(account.get("email")) or None, "source": "Codex"}

    def _claude(self):
        oauth = _claude_credential()
        self._identity("claude", oauth.get("refreshToken") or oauth["accessToken"])
        expires = _number(oauth.get("expiresAt"))
        if expires and expires / 1000 <= self.clock():
            raise QuotaError("Open Claude Code to refresh its sign-in, then refresh usage.", state="sign_in_required")
        data = _http_json("https://api.anthropic.com/api/oauth/usage", headers={
            "Authorization": "Bearer " + oauth["accessToken"], "anthropic-beta": "oauth-2025-04-20"})
        return {"windows": claude_windows(data), "plan": _text(oauth.get("subscriptionType")) or None,
                "account": "Claude Code sign-in", "source": "Claude"}

    def _antigravity(self):
        """Read the account quotas from the agy CLI that runs Ribbon Field's sessions.

        For consumer (Google AI) accounts, retrieveUserQuotaSummary returns only
        the Claude and GPT pool; agy assembles the Gemini pools itself. agy acp
        uses the agy CLI login, so `agy usage --json` reports the same account.
        The standalone server has its own profile token and uses the endpoint.
        """
        store = getattr(self.sessions, "store", None)
        try:
            runtime = antigravity_runtime(store) if store is not None else None
        except Exception:
            runtime = None
        if runtime is not None and runtime.kind == "cli":
            return self._antigravity_cli(runtime.binary)
        return self._antigravity_endpoint()

    def _antigravity_cli(self, binary):
        code, payload, text = _run_json([str(binary), "usage", "--json"], env=_cli_environment())
        if isinstance(payload, dict) and payload.get("status") == "SUCCESS":
            return {"windows": antigravity_windows(payload, self.rejected_fraction), "account": AGY_ACCOUNT, "source": "Antigravity"}
        if _signed_out(text) or "authenticat" in text or "credential" in text:
            raise QuotaError("Sign in to agy on this Mac to see Antigravity limits.", state="sign_in_required")
        raise QuotaError("Antigravity could not report usage. Try again shortly.")

    def _muse(self):
        store = getattr(self.sessions, "store", None)
        try:
            binary = muse_runtime(store) if store is not None else muse_runtime(SimpleNamespace(
                database_path=Path.home() / ".local/state/agent-coord/.state.sqlite3"))
        except CoordinationError:
            raise QuotaError("Install Muse Code to see its limits.", state="unavailable") from None
        try:
            return self._muse_usage(binary)
        except QuotaError as error:
            if error.state in ("sign_in_required", "unsupported") or str(error) == MUSE_NO_ALLOWANCE:
                # The retained reading belongs to a sign-in that no longer applies.
                with self.lock:
                    self.muse_observed = []
                if self.muse_record:
                    self.muse_record.clear()
            raise

    def _muse_usage(self, binary):
        code, payload, text = _run_json([binary, "usage", "--json"],
                                        env={**_cli_environment(), "MUSE_NO_AUTO_UPDATE": "1"})
        if not isinstance(payload, dict):
            if _signed_out(text):
                raise QuotaError("Sign in to Muse Code on this Mac to see its limits.", state="sign_in_required")
            raise QuotaError("Muse could not report usage. Try again shortly.")
        allowance, reason = payload.get("allowance"), payload.get("reason")
        if isinstance(allowance, dict):
            windows = muse_windows(allowance)
            with self.lock:
                self.muse_observed = copy.deepcopy(windows)
            if self.muse_record:
                self.muse_record.write(windows, self.clock())
            return {"windows": windows, "plan": _text(allowance.get("tier")) or None,
                    "account": "Muse Code sign-in", "source": "Muse"}
        if reason == "server_sent_no_usage":
            now = self.clock()
            with self.lock:
                retained = [copy.deepcopy(w) for w in self.muse_observed
                            if isinstance(w.get("resets_at"), (int, float)) and w["resets_at"] > now]
            if not retained and self.muse_record:
                # Nothing in memory, as after a restart: use what this Mac last recorded.
                retained, _ = self.muse_record.unexpired(now)
                with self.lock:
                    self.muse_observed = copy.deepcopy(retained)
            if retained:
                return {"windows": retained, "account": "Muse Code sign-in", "source": "Muse",
                        "message": MUSE_NO_USAGE}
            raise QuotaError(MUSE_NO_USAGE, state="unavailable", retry_after=REFRESH_SECONDS)
        if reason == "api_key":
            raise QuotaError("Subscription quotas are unavailable for an API-key connection.", state="unsupported")
        if reason == "no_allowance":
            raise QuotaError(MUSE_NO_ALLOWANCE, state="unavailable")
        if _signed_out(text):
            raise QuotaError("Sign in to Muse Code on this Mac to see its limits.", state="sign_in_required")
        raise QuotaError("Muse could not report usage. Try again shortly.")

    def _antigravity_endpoint(self):
        path = provider_directory(self.sessions.store) / "profile/antigravity-acp/acp_token.json"
        if not path.is_file():
            raise QuotaError("Sign in to Antigravity in Ribbon Field to see its limits.", state="sign_in_required")
        credential = _read_json(path)
        if any(not isinstance(credential.get(k), str) or not credential[k] for k in
               ("client_id", "client_secret", "refresh_token")):
            raise QuotaError("Antigravity sign-in needs refreshing.", state="sign_in_required")
        identity = self._identity("antigravity", credential["refresh_token"])
        cached = self.google_access
        if not cached or cached[0] != identity or cached[2] <= self.clock() + 60:
            data = _http_json("https://oauth2.googleapis.com/token", token_request=True, body={
                **{key: credential[key] for key in ("client_id", "client_secret", "refresh_token")},
                "grant_type": "refresh_token"})
            access = data.get("access_token")
            if not isinstance(access, str) or not access:
                raise QuotaError("Antigravity could not refresh access to its limits.")
            self.google_access = (identity, access, self.clock() + (_number(data.get("expires_in"), 86400) or 300))
        access = self.google_access[1]
        headers = {"Authorization": "Bearer " + access, "User-Agent": "antigravity"}
        project = credential.get("project_id")
        try:
            if not isinstance(project, str) or not project:
                data = _http_json("https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
                    headers=headers, body={"metadata": {"ideType": "ANTIGRAVITY", "platform": "PLATFORM_UNSPECIFIED", "pluginType": "GEMINI"}})
                project = data.get("cloudaicompanionProject")
                if isinstance(project, dict):
                    project = project.get("id")
                if not isinstance(project, str) or not project:
                    raise QuotaError("Antigravity did not report an account quota project.", state="unavailable")
            data = _http_json("https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
                              headers=headers, body={"project": project})
        except QuotaError:
            self.google_access = None
            raise
        return {"windows": antigravity_windows(data, self.rejected_fraction), "account": "Ribbon Field sign-in", "source": "Antigravity"}
