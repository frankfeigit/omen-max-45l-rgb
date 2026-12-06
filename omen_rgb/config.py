"""Persistent configuration and color helpers for OMEN MAX 45L RGB."""

from __future__ import annotations

import copy
import json
import os
import pathlib
from typing import Any

NAMED_COLORS: dict[str, str] = {
    "omen": "E41E26",
    "red": "FF0000",
    "orange": "FF5500",
    "amber": "FFAA00",
    "yellow": "FFE600",
    "green": "00E640",
    "emerald": "00D084",
    "cyan": "00E5FF",
    "blue": "0066FF",
    "indigo": "4B00FF",
    "purple": "A020F0",
    "magenta": "FF00CC",
    "pink": "FF4DA6",
    "white": "FFFFFF",
    "warmwhite": "FFE4B5",
    "off": "000000",
    "black": "000000",
}

FAN_MODES = ("static", "breathing", "spectrum", "rainbow", "autonomous", "off")

DEFAULT_CONFIG: dict[str, Any] = {
    "fans": {
        "mode": "static",
        "sync_zones": True,
        "color": "E41E26",
        "brightness": 75,
        "speed": 50,
        "zone_colors": {str(i): "E41E26" for i in range(1, 7)},
        "zone_labels": {
            "1": "Zone 1 (Interface 1)",
            "2": "Zone 2 (Interface 2)",
            "3": "Zone 3 (Interface 3)",
            "4": "Zone 4 (Interface 4)",
            "5": "Zone 5 (Interface 5)",
            "6": "Zone 6 (Interface 6)",
        },
    },
    "ram": {
        "mode": "static",
        "color": "E41E26",
        "brightness": 75,
        "speed": 50,
        "direction_up": True,
    },
}


def config_path() -> pathlib.Path:
    xdg = os.environ.get("XDG_CONFIG_HOME")
    base = pathlib.Path(xdg) if xdg else pathlib.Path.home() / ".config"
    return base / "omen-max-45l-rgb" / "config.json"


def parse_color(value: str) -> tuple[int, int, int]:
    """Parse hex color ('FF6600', '#FF6600') or named preset into (R, G, B)."""
    cleaned = value.strip().lower()
    if cleaned in NAMED_COLORS:
        cleaned = NAMED_COLORS[cleaned]
    if cleaned.startswith("#"):
        cleaned = cleaned[1:]
    if len(cleaned) != 6:
        raise ValueError(
            f"Invalid color {value!r}: expected 6-digit hex (RRGGBB) or preset "
            f"({', '.join(sorted(NAMED_COLORS))})"
        )
    try:
        packed = int(cleaned, 16)
    except ValueError as exc:
        raise ValueError(f"Invalid hex color {value!r}") from exc
    return ((packed >> 16) & 0xFF, (packed >> 8) & 0xFF, packed & 0xFF)


def format_hex(rgb: tuple[int, int, int]) -> str:
    return f"{rgb[0]:02X}{rgb[1]:02X}{rgb[2]:02X}"


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, val in override.items():
        if isinstance(val, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], val)
        else:
            merged[key] = val
    return merged


def load_config(path: pathlib.Path | None = None) -> dict[str, Any]:
    target = path or config_path()
    if not target.exists():
        return copy.deepcopy(DEFAULT_CONFIG)
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return _deep_merge(DEFAULT_CONFIG, raw)
    except (OSError, json.JSONDecodeError):
        pass
    return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg: dict[str, Any], path: pathlib.Path | None = None) -> pathlib.Path:
    target = path or config_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")
    tmp.replace(target)
    return target
