"""Unified hardware probing, apply helpers, and software fan effect runner."""

from __future__ import annotations

import colorsys
import math
import threading
import time
from typing import Any, Callable

from .config import parse_color
from .kingston_fury_ram import (
    RamRgbError,
    diagnose_smbus,
    open_kingston_fury_ram,
)
from .nuvoton_lamparray import (
    LAMPARRAY_INTERFACES,
    LampArrayError,
    NuvotonLampArrayController,
)


def probe_hardware() -> dict[str, Any]:
    """Read-only hardware discovery for both Fans (USB) and RAM (SMBus)."""
    result: dict[str, Any] = {
        "fans": {"available": False, "error": None, "device": None},
        "ram": {
            "available": False,
            "error": None,
            "smbus_diagnostics": diagnose_smbus(),
            "device": None,
        },
    }

    try:
        with NuvotonLampArrayController() as fans:
            result["fans"]["available"] = True
            result["fans"]["device"] = fans.probe_summary()
    except LampArrayError as exc:
        result["fans"]["error"] = str(exc)
    except Exception as exc:
        result["fans"]["error"] = f"Unexpected USB error: {exc}"

    try:
        with open_kingston_fury_ram() as ram:
            result["ram"]["available"] = True
            result["ram"]["device"] = ram.probe_summary()
    except RamRgbError as exc:
        result["ram"]["error"] = str(exc)
    except Exception as exc:
        result["ram"]["error"] = f"Unexpected SMBus error: {exc}"

    return result


def apply_fans_once(cfg: dict[str, Any], interfaces: tuple[int, ...] | None = None) -> None:
    """Apply a one-shot fan configuration (static, off, autonomous, or initial frame)."""
    fans_cfg = cfg["fans"]
    mode = fans_cfg.get("mode", "static").lower()
    brightness = int(fans_cfg.get("brightness", 75))
    sync_zones = bool(fans_cfg.get("sync_zones", True))
    targets = interfaces if interfaces is not None else LAMPARRAY_INTERFACES

    with NuvotonLampArrayController() as ctrl:
        if mode == "autonomous":
            ctrl.restore_all_autonomous(interfaces=targets)
            return
        if mode == "off" or brightness <= 0:
            ctrl.set_all_off(interfaces=targets)
            return
        if sync_zones:
            r, g, b = parse_color(fans_cfg.get("color", "E41E26"))
            ctrl.set_all_solid(r, g, b, brightness, interfaces=targets)
        else:
            zone_colors = fans_cfg.get("zone_colors", {})
            for iface in targets:
                if iface in ctrl.zones:
                    hex_col = zone_colors.get(str(iface), fans_cfg.get("color", "E41E26"))
                    r, g, b = parse_color(hex_col)
                    ctrl.set_zone_solid(iface, r, g, b, brightness)


def apply_ram_once(cfg: dict[str, Any]) -> None:
    """Apply Kingston FURY DDR5 RAM hardware mode configuration."""
    ram_cfg = cfg["ram"]
    mode = ram_cfg.get("mode", "static").lower()
    rgb = parse_color(ram_cfg.get("color", "E41E26"))
    brightness = int(ram_cfg.get("brightness", 75))
    speed = int(ram_cfg.get("speed", 50))
    direction_up = bool(ram_cfg.get("direction_up", True))

    with open_kingston_fury_ram() as ram:
        ram.apply_mode(
            mode=mode,
            color=rgb,
            brightness_pct=brightness,
            speed_pct=speed,
            direction_up=direction_up,
        )


def apply_all_once(cfg: dict[str, Any], target: str = "all") -> dict[str, str]:
    """Apply configuration to requested target ('all', 'fans', 'ram', or 'zone1'..'zone6').

    Returns a status dict mapping subsystem -> 'ok' or error string.
    """
    status: dict[str, str] = {}
    t = target.lower().strip()

    do_fans = t in ("all", "fans") or t.startswith("zone")
    do_ram = t in ("all", "ram")

    if do_fans:
        interfaces = None
        if t.startswith("zone"):
            try:
                num = int(t[4:])
                if num not in LAMPARRAY_INTERFACES:
                    raise ValueError
                interfaces = (num,)
            except ValueError as exc:
                raise ValueError(f"Invalid zone target {target!r}; use zone1..zone6") from exc
        try:
            apply_fans_once(cfg, interfaces=interfaces)
            status["fans"] = "ok"
        except Exception as exc:
            status["fans"] = f"error: {exc}"

    if do_ram:
        try:
            apply_ram_once(cfg)
            status["ram"] = "ok"
        except Exception as exc:
            status["ram"] = f"error: {exc}"

    return status


def identify_fan_zone(interface: int, duration_s: float = 1.8) -> None:
    """Briefly pulse a single LampArray interface bright white, dimming others."""
    if interface not in LAMPARRAY_INTERFACES:
        raise ValueError("Interface must be between 1 and 6")
    with NuvotonLampArrayController() as ctrl:
        for iface in LAMPARRAY_INTERFACES:
            if iface in ctrl.zones:
                if iface == interface:
                    ctrl.set_zone_solid(iface, 255, 255, 255, 100)
                else:
                    ctrl.set_zone_solid(iface, 15, 15, 35, 15)
        time.sleep(duration_s)


def _hsv_to_rgb255(h: float, s: float = 1.0, v: float = 1.0) -> tuple[int, int, int]:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    return (round(r * 255), round(g * 255), round(b * 255))


class FanEffectRunner:
    """Background thread running smooth software animations on Nuvoton LampArray."""

    ANIMATED_MODES = ("breathing", "spectrum", "rainbow")

    def __init__(self, on_error: Callable[[str], None] | None = None) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._on_error = on_error

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def start(self, cfg: dict[str, Any]) -> None:
        self.stop()
        mode = cfg["fans"].get("mode", "static").lower()
        if mode not in self.ANIMATED_MODES:
            return
        self._stop_event.clear()
        snapshot = {
            "mode": mode,
            "color": cfg["fans"].get("color", "E41E26"),
            "sync_zones": bool(cfg["fans"].get("sync_zones", True)),
            "zone_colors": dict(cfg["fans"].get("zone_colors", {})),
            "brightness": int(cfg["fans"].get("brightness", 75)),
            "speed": int(cfg["fans"].get("speed", 50)),
        }
        self._thread = threading.Thread(
            target=self._run_loop, args=(snapshot,), name="omen-fan-fx", daemon=True
        )
        self._thread.start()

    def _run_loop(self, cfg: dict[str, Any]) -> None:
        mode = cfg["mode"]
        max_brightness = max(1, min(100, cfg["brightness"]))
        speed = max(1, min(100, cfg["speed"]))
        # Cycle period: speed=1 -> 12s, speed=50 -> 4.5s, speed=100 -> 1.2s
        period_s = 12.0 - (speed - 1) * (10.8 / 99.0)
        sync_zones = cfg["sync_zones"]
        base_rgb = parse_color(cfg["color"])
        zone_rgbs = {
            i: parse_color(cfg["zone_colors"].get(str(i), cfg["color"]))
            for i in LAMPARRAY_INTERFACES
        }

        try:
            with NuvotonLampArrayController() as ctrl:
                start_t = time.monotonic()
                while not self._stop_event.is_set():
                    elapsed = time.monotonic() - start_t
                    phase = (elapsed / period_s) % 1.0

                    if mode == "breathing":
                        # Smooth raised cosine 0.08 .. 1.0
                        wave = 0.08 + 0.92 * (0.5 - 0.5 * math.cos(2.0 * math.pi * phase))
                        cur_b = max(1, round(max_brightness * wave))
                        if sync_zones:
                            ctrl.set_all_solid(*base_rgb, cur_b)
                        else:
                            for iface in ctrl.zones:
                                ctrl.set_zone_solid(iface, *zone_rgbs[iface], cur_b)
                        frame_sleep = 0.045

                    elif mode == "spectrum":
                        r, g, b = _hsv_to_rgb255(phase)
                        ctrl.set_all_solid(r, g, b, max_brightness)
                        frame_sleep = 0.050

                    elif mode == "rainbow":
                        # Per-LED moving rainbow across each LampArray zone
                        for iface, zone in ctrl.zones.items():
                            # Limit wave cycle to ~36 LEDs so patterns look crisp on both 54 & 144 LED zones
                            span = min(zone.lamp_count, 48)
                            leds = [
                                _hsv_to_rgb255((phase + (i % span) / span) % 1.0)
                                for i in range(zone.lamp_count)
                            ]
                            ctrl.set_zone_leds(iface, leds, max_brightness)
                        frame_sleep = 0.080
                    else:
                        break

                    self._stop_event.wait(frame_sleep)
        except Exception as exc:
            if self._on_error:
                self._on_error(str(exc))
