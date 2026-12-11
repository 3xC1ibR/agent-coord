"""Bounded reads of native Kimi configuration on all supported Python versions."""
from __future__ import annotations

from pathlib import Path
import os
try:
    import tomllib
except ImportError:  # Python 3.10
    from . import _tomli as tomllib

from .store import CoordinationError

MAX_CONFIG_BYTES = 1024 * 1024


def kimi_home():
    return Path(os.environ.get("KIMI_CODE_HOME") or Path.home() / ".kimi-code").expanduser().resolve()


def read_config(path):
    try:
        with path.open("rb") as source:
            data = source.read(MAX_CONFIG_BYTES + 1)
    except FileNotFoundError:
        return "", {}
    if len(data) > MAX_CONFIG_BYTES:
        raise CoordinationError("Kimi configuration exceeds the supported size.")
    try:
        text = data.decode("utf-8")
        return text, tomllib.loads(text)
    except (UnicodeError, ValueError):
        raise CoordinationError("Kimi configuration contains invalid TOML.") from None


def revision(path):
    try:
        stat = path.stat()
        return str(path.resolve()), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except OSError:
        return str(path), None


def model_catalog(config):
    models = config.get("models", {})
    if not isinstance(models, dict) or len(models) > 512:
        raise CoordinationError("Kimi model catalog is invalid or exceeds the supported size.")
    selection = config.get("thinking")
    selected = selection.get("effort") if isinstance(selection, dict) else None
    result = []
    for alias, model in models.items():
        if not isinstance(model, dict):
            raise CoordinationError("Kimi model entry is invalid.")
        capabilities = model.get("capabilities", [])
        if not isinstance(capabilities, list):
            raise CoordinationError("Kimi model capabilities are invalid.")
        name = str(model.get("model") or alias).lower()
        thinking = ("thinking" in capabilities or "always_thinking" in capabilities or
                    "thinking" in name or "reason" in name or name in {"kimi-code", "kimi-for-coding"})
        efforts = (model.get("support_efforts") or ["on"]) if thinking else []
        if not isinstance(efforts, list) or not all(isinstance(e, str) for e in efforts):
            raise CoordinationError("Kimi model reasoning efforts are invalid.")
        default = model.get("default_effort")
        if default not in efforts:
            default = efforts[len(efforts) // 2] if efforts else None
        if efforts and "always_thinking" not in capabilities and "off" not in efforts:
            efforts = ["off", *efforts]
        result.append({"id": alias, "model": alias, "displayName": model.get("display_name") or alias,
                       "description": "", "isDefault": alias == config.get("default_model"),
                       "defaultReasoningEffort": default,
                       "selectedReasoningEffort": selected if selected in efforts else None,
                       "supportedReasoningEfforts": [{"reasoningEffort": e, "description": e} for e in efforts]})
    return result
