"""Checks for the display description a module publishes on its ``ui`` route.

Standard library only, like the rest of the SDK, and shared with Core so that a
module author and the host cannot disagree. The field rules restate
``docs/ctam/schema/ui-description.schema.json``; the contract tests compare the
two. Rules that schema cannot express are implemented only here.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

UI_ROUTE_ID = "ui"
UI_SCHEMA_VERSION = 1
MAX_METRICS = 12
MAX_PATH_KEYS = 4
MAX_LAYERS = 8
MAX_THRESHOLDS = 256
MAX_DECIMALS = 3
TONES = (
    "severe", "tornado", "hail", "wind", "accent", "violet", "amber", "rose",
    "neutral", "lightning", "rain",
)
LAYER_KINDS = ("geojson", "grid")
RESAMPLING = ("nearest", "bilinear")
PATH_KEY_PATTERN = r"^[A-Za-z0-9_-]{1,64}\Z"
LAYER_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}\Z"
LAYER_ROUTE_PATTERN = r"^(?!ui\Z)[A-Za-z0-9][A-Za-z0-9_.-]{0,127}\Z"

# A check records problems as "<location> <rule>". The offending value is never
# included: these messages reach host logs, which must not carry payload data.
_Check = Callable[[Any, str, list[str]], None]


def text_pattern(limit: int, *, blank: bool = False) -> str:
    """Pattern for one line of plain text of at most ``limit`` characters."""
    if blank:
        return r"^[^\x00-\x1f\x7f]{0,%d}\Z" % limit
    return r"^(?=.*\S)[^\x00-\x1f\x7f]{1,%d}\Z" % limit


def _matches(pattern: str, rule: str) -> _Check:
    def check(value: Any, where: str, problems: list[str]) -> None:
        if not isinstance(value, str) or re.search(pattern, value) is None:
            problems.append(f"{where} must be {rule}")
    return check


def _text(limit: int) -> _Check:
    return _matches(text_pattern(limit), f"non-blank plain text of at most {limit} characters")


def _optional_text(limit: int) -> _Check:
    return _matches(text_pattern(limit, blank=True), f"plain text of at most {limit} characters")


def _one_of(choices: tuple[str, ...]) -> _Check:
    def check(value: Any, where: str, problems: list[str]) -> None:
        if not isinstance(value, str) or value not in choices:
            problems.append(f"{where} must be one of {', '.join(choices)}")
    return check


def _integer(low: int, high: int) -> _Check:
    def check(value: Any, where: str, problems: list[str]) -> None:
        if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
            problems.append(f"{where} must be an integer from {low} to {high}")
    return check


def _is_number(value: Any) -> bool:
    if isinstance(value, float):
        return math.isfinite(value)
    return isinstance(value, int) and not isinstance(value, bool)


def _number(value: Any, where: str, problems: list[str]) -> None:
    if not _is_number(value):
        problems.append(f"{where} must be a finite number")


def _boolean(value: Any, where: str, problems: list[str]) -> None:
    if not isinstance(value, bool):
        problems.append(f"{where} must be true or false")


def _list_of(item: _Check, low: int, high: int) -> _Check:
    def check(value: Any, where: str, problems: list[str]) -> None:
        if not isinstance(value, (list, tuple)):
            problems.append(f"{where} must be an array")
            return
        if not low <= len(value) <= high:
            problems.append(f"{where} must have {low} to {high} items")
            return
        for index, entry in enumerate(value):
            item(entry, f"{where}[{index}]", problems)
    return check


def _object(required: tuple[str, ...], fields: Mapping[str, _Check]) -> _Check:
    """Known fields are checked; unknown ones are ignored for later versions."""
    def check(value: Any, where: str, problems: list[str]) -> None:
        if not isinstance(value, Mapping):
            problems.append(f"{where} must be an object")
            return
        problems.extend(f"{where}.{key} is required" for key in required if key not in value)
        for key, field_check in fields.items():
            if key in value:
                field_check(value[key], f"{where}.{key}", problems)
    return check


def _range(value: Any, where: str, problems: list[str]) -> None:
    if (not isinstance(value, (list, tuple)) or len(value) != 2
            or not all(map(_is_number, value)) or not value[0] < value[1]):
        problems.append(f"{where} must be [low, high] with low below high")


_check_threshold = _object(("value", "rgb"), {
    "value": _number,
    "rgb": _list_of(_integer(0, 255), 3, 3),
    "alpha": _integer(0, 255),
})


def _thresholds(value: Any, where: str, problems: list[str]) -> None:
    before = len(problems)
    _list_of(_check_threshold, 2, MAX_THRESHOLDS)(value, where, problems)
    if len(problems) == before:
        values = [entry["value"] for entry in value]
        if any(high <= low for low, high in zip(values, values[1:])):
            problems.append(f"{where} values must rise")


_check_colormap_fields = _object((), {
    "ref": _text(128),
    "range": _range,
    "interpolate": _boolean,
    "thresholds": _thresholds,
})


def _colormap(value: Any, where: str, problems: list[str]) -> None:
    _check_colormap_fields(value, where, problems)
    if isinstance(value, Mapping) and "ref" not in value and "thresholds" not in value:
        problems.append(f"{where} must have ref or thresholds")


_check_metric = _object(("path", "label"), {
    "path": _list_of(
        _matches(PATH_KEY_PATTERN, "1 to 64 letters, digits, '_' or '-'"), 1, MAX_PATH_KEYS),
    "label": _text(48),
    "units": _optional_text(12),
    "decimals": _integer(0, MAX_DECIMALS),
    "range": _range,
    "tone": _one_of(TONES),
})

_check_layer_fields = _object(("id", "kind", "label"), {
    "id": _matches(LAYER_ID_PATTERN, "a layer id: 1 to 64 lowercase letters, digits, '_' or '-'"),
    "kind": _one_of(LAYER_KINDS),
    "label": _text(48),
    "description": _optional_text(120),
    "route": _matches(LAYER_ROUTE_PATTERN, "a public route id other than ui"),
    "tone": _one_of(TONES),
    "grid": _matches(LAYER_ID_PATTERN, "a grid id"),
    "units": _optional_text(12),
    "resampling": _one_of(RESAMPLING),
    "decimals": _integer(0, MAX_DECIMALS),
    "colormap": _colormap,
})

_REQUIRED_BY_KIND = {"geojson": ("route",), "grid": ("grid", "units")}


def _layer(value: Any, where: str, problems: list[str]) -> None:
    _check_layer_fields(value, where, problems)
    if isinstance(value, Mapping) and value.get("kind") in LAYER_KINDS:
        kind = value["kind"]
        problems.extend(
            f"{where}.{key} is required for {kind} layers"
            for key in _REQUIRED_BY_KIND[kind] if key not in value)


def _layers(value: Any, where: str, problems: list[str]) -> None:
    _list_of(_layer, 1, MAX_LAYERS)(value, where, problems)
    if not isinstance(value, (list, tuple)):
        return
    seen: set[str] = set()
    for index, layer in enumerate(value):
        layer_id = layer.get("id") if isinstance(layer, Mapping) else None
        if not isinstance(layer_id, str):
            continue
        if layer_id in seen:
            problems.append(f"{where}[{index}].id repeats an earlier layer id")
        seen.add(layer_id)


def _schema_version(value: Any, where: str, problems: list[str]) -> None:
    if not isinstance(value, int) or isinstance(value, bool) or value != UI_SCHEMA_VERSION:
        problems.append(f"{where} must be {UI_SCHEMA_VERSION}")


_check_description = _object(("schema", "title"), {
    "schema": _schema_version,
    "title": _text(24),
    "hint": _optional_text(120),
    "cell": _object(("metrics",), {"metrics": _list_of(_check_metric, 1, MAX_METRICS)}),
    "layers": _layers,
})


def ui_description_problems(description: Any) -> list[str]:
    """Every rule ``description`` breaks, or an empty list when it is valid."""
    problems: list[str] = []
    _check_description(description, UI_ROUTE_ID, problems)
    if isinstance(description, Mapping) and not {"cell", "layers"} & set(description):
        problems.append(f"{UI_ROUTE_ID} must have cell or layers")
    return problems
