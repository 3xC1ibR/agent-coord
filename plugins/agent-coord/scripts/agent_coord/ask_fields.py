"""Normalize ask form schemas and validate exact, typed user responses."""
from __future__ import annotations

from datetime import date, time
import math
from typing import Any

from .store import CoordinationError

FIELD_TYPES = ("text", "textarea", "number", "rating", "boolean", "select", "time", "date")
MAX_FIELDS = 64


def _number(value, label):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise CoordinationError(f"{label} must be a number.")
    try:
        number = float(value)
    except (ValueError, OverflowError) as error:
        raise CoordinationError(f"{label} must be a number.") from error
    if not math.isfinite(number):
        raise CoordinationError(f"{label} must be a finite number.")
    return int(number) if number.is_integer() else number


def validate_values(fields, values, *, require=True):
    """Omitted optional fields stay omitted; explicit null stays null. Defaults are UI suggestions."""
    if not isinstance(values, dict) or any(not isinstance(key, str) for key in values):
        raise CoordinationError("Values must be an object keyed by field ID.")
    if fields is None:
        raise CoordinationError("This ask has no structured fields.")
    unknown = set(values) - {field["id"] for field in fields}
    if unknown:
        raise CoordinationError("Unknown field: " + ", ".join(sorted(unknown)) + ".")
    result = {}
    for field in fields:
        key, label, kind = field["id"], field["label"], field["type"]
        value = values.get(key)
        if value is None or isinstance(value, str) and not value.strip():
            if require and field["required"]:
                raise CoordinationError(f"{label} is required.")
            if key in values:
                result[key] = None
            continue
        if kind in ("number", "rating"):
            value = _number(value, label)
            if field["min"] is not None and value < field["min"]:
                raise CoordinationError(f"{label} must be at least {field['min']}.")
            if field["max"] is not None and value > field["max"]:
                raise CoordinationError(f"{label} must be at most {field['max']}.")
        elif kind == "boolean":
            if isinstance(value, str) and value.lower() in ("true", "false", "yes", "no"):
                value = value.lower() in ("true", "yes")
            if not isinstance(value, bool):
                raise CoordinationError(f"{label} must be a boolean.")
        elif kind == "select":
            choices = [option["value"] for option in field["options"] or []]
            matches = [choice for choice in choices if type(value) is type(choice) and value == choice]
            if not matches:
                raise CoordinationError(f"{label} must be one of the offered options.")
        else:
            if not isinstance(value, str):
                raise CoordinationError(f"{label} must be text.")
            if kind in ("time", "date"):
                try:
                    (time if kind == "time" else date).fromisoformat(value)
                except ValueError as error:
                    raise CoordinationError(f"{label} must be a valid {kind}.") from error
        result[key] = value
    return result


def normalize_fields(value: Any):
    if value is None:
        return None
    if isinstance(value, dict):
        if "fields" not in value:
            raise CoordinationError("A data schema must contain fields.")
        value = value["fields"]
    if not isinstance(value, list) or len(value) > MAX_FIELDS:
        raise CoordinationError(f"Fields must be a list of at most {MAX_FIELDS} definitions.")
    result, identifiers = [], set()
    for item in value:
        if not isinstance(item, dict):
            raise CoordinationError("Each field must be an object.")
        key = item.get("id", item.get("key"))
        if not isinstance(key, str) or not key.strip() or key in identifiers:
            raise CoordinationError("Each field needs a unique, non-empty string id.")
        identifiers.add(key)
        kind = item.get("type", "text")
        kind = "boolean" if kind == "bool" else kind
        if kind not in FIELD_TYPES:
            raise CoordinationError("Field type must be one of: " + ", ".join(FIELD_TYPES) + ".")
        label = item.get("label") or item.get("name") or key
        name = item.get("name") or label
        if not isinstance(label, str) or not isinstance(name, str):
            raise CoordinationError("Field label and name must be text.")
        required = item.get("required", False)
        if not isinstance(required, bool):
            raise CoordinationError(f"{label}: required must be a boolean.")
        field = dict(id=key, label=label, name=name, type=kind, required=required)
        for prop in ("min", "max", "step"):
            number = item.get(prop)
            if number is not None:
                if isinstance(number, bool) or not isinstance(number, (int, float)):
                    raise CoordinationError(f"{label}: {prop} must be a number or null.")
                number = _number(number, f"{label}: {prop}")
            field[prop] = number
        if field["min"] is not None and field["max"] is not None and field["min"] > field["max"]:
            raise CoordinationError(f"{label}: min must not exceed max.")
        if field["step"] is not None and field["step"] <= 0:
            raise CoordinationError(f"{label}: step must be positive.")
        for prop, alias in (("unit", "unit"), ("help_text", "description")):
            text = item.get(prop, item.get(alias))
            if text is not None and not isinstance(text, str):
                raise CoordinationError(f"{label}: {prop} must be text or null.")
            field[prop] = text
        options = item.get("options")
        if options is not None:
            if kind != "select" or not isinstance(options, list):
                raise CoordinationError(f"{label}: options must be a list for a select field.")
            normalized = []
            for option in options:
                if isinstance(option, str):
                    option = {"value": option, "label": option}
                if (not isinstance(option, dict) or "value" not in option
                        or not isinstance(option.get("label"), str)
                        or not isinstance(option["value"], (str, bool, int, float))
                        or isinstance(option["value"], float) and not math.isfinite(option["value"])):
                    raise CoordinationError(f"{label}: each option needs a scalar value and text label.")
                if any(type(previous["value"]) is type(option["value"]) and previous["value"] == option["value"] for previous in normalized):
                    raise CoordinationError(f"{label}: duplicate option value.")
                normalized.append({"value": option["value"], "label": option["label"]})
            options = normalized
        field["options"] = options
        default = item.get("default")
        field["default"] = validate_values([field], {key: default}, require=False)[key]
        result.append(field)
    return result


def values_summary(fields, values):
    parts = []
    for field in fields:
        value = values.get(field["id"])
        if value is None:
            continue
        kind, unit = field["type"], field.get("unit")
        if kind == "boolean":
            shown = "Yes" if value else "No"
        elif kind == "select":
            shown = next((option["label"] for option in field["options"] or [] if type(option["value"]) is type(value) and option["value"] == value), str(value))
        else:
            shown = str(value)
            if unit:
                shown += unit if unit == "%" else " " + unit
            elif kind == "rating" and field.get("max") is not None:
                shown += "/" + str(field["max"])
        parts.append(f"{field['label']}: {shown}")
    return "; ".join(parts) or "Submitted with no values."
