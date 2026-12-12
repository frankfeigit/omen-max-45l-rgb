"""Command-line interface for OMEN MAX 45L RGB Controller."""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
from typing import Sequence

from . import __version__
from .config import (
    FAN_MODES,
    NAMED_COLORS,
    config_path,
    format_hex,
    load_config,
    parse_color,
    save_config,
)
from .effects import (
    FanEffectRunner,
    apply_all_once,
    identify_fan_zone,
    probe_hardware,
)
from .kingston_fury_ram import RAM_MODES


def _print_probe(data: dict) -> None:
    print("=== HP OMEN MAX 45L RGB Hardware Probe ===\n")

    fans = data["fans"]
    print("[1] Fans & Case Lighting (Nuvoton 0416:5020 USB HID LampArray)")
    if fans["available"] and fans["device"]:
        dev = fans["device"]
        print(
            f"  Status   : READY (Bus {dev['bus']:03d} Addr {dev['address']:03d}, "
            f"{dev['manufacturer']} {dev['product']}, Serial {dev['serial']})"
        )
        print("  Zones    :")
        for z in dev["zones"]:
            print(
                f"    - Interface {z['interface']}: {z['lamp_count']} LEDs, "
                f"kind={z['kind']}, base_report_id=0x{z['base_report_id']:02x}, "
                f"min_interval={z['min_update_interval_us']} us"
            )
    else:
        print(f"  Status   : UNAVAILABLE ({fans['error']})")

    print()
    ram = data["ram"]
    diag = ram["smbus_diagnostics"]
    print("[2] Memory Modules (Kingston FURY DDR5 RGB via AMD FCH SMBus)")
    print(
        f"  Kernel   : acpi_enforce_resources=lax={'YES' if diag['acpi_enforce_resources_lax'] else 'NO'}, "
        f"i2c_piix4={'loaded' if diag['i2c_piix4_loaded'] else 'not loaded'}, "
        f"i2c_dev={'loaded' if diag['i2c_dev_loaded'] else 'not loaded'}"
    )
    if ram["available"] and ram["device"]:
        dev = ram["device"]
        print(f"  Status   : READY ({dev['bus']} - {dev['adapter']})")
        print("  DIMMs    :")
        for d in dev["dimms"]:
            print(
                f"    - Slot {d['slot']} ({d['address']}): {d['model_name']} "
                f"(model={d['model_code']}, {d['leds']} LEDs)"
            )
    else:
        print(f"  Status   : UNAVAILABLE ({ram['error']})")
        if diag.get("hint") and diag["hint"] != ram["error"]:
            print(f"  Hint     : {diag['hint']}")


def _cmd_probe(args: argparse.Namespace) -> int:
    data = probe_hardware()
    if args.json:
        print(json.dumps(data, indent=2))
    else:
        _print_probe(data)
    return 0 if (data["fans"]["available"] or data["ram"]["available"]) else 1


def _cmd_set(args: argparse.Namespace) -> int:
    rgb = parse_color(args.color)
    hex_str = format_hex(rgb)
    cfg = load_config()
    target = args.target.lower()

    if target in ("all", "fans"):
        cfg["fans"]["mode"] = args.mode or "static"
        cfg["fans"]["sync_zones"] = True
        cfg["fans"]["color"] = hex_str
        for i in range(1, 7):
            cfg["fans"]["zone_colors"][str(i)] = hex_str
        if args.brightness is not None:
            cfg["fans"]["brightness"] = max(0, min(100, args.brightness))
        if args.speed is not None:
            cfg["fans"]["speed"] = max(0, min(100, args.speed))
    elif target.startswith("zone"):
        zone_num = target[4:]
        if zone_num not in ("1", "2", "3", "4", "5", "6"):
            print(f"Error: invalid zone {target!r} (expected zone1..zone6)", file=sys.stderr)
            return 2
        cfg["fans"]["mode"] = "static"
        cfg["fans"]["sync_zones"] = False
        cfg["fans"]["zone_colors"][zone_num] = hex_str
        if args.brightness is not None:
            cfg["fans"]["brightness"] = max(0, min(100, args.brightness))

    if target in ("all", "ram"):
        ram_mode = args.ram_mode or args.mode or "static"
        if ram_mode == "breathing":
            ram_mode = "breath"
        if ram_mode not in RAM_MODES:
            ram_mode = "static"
        cfg["ram"]["mode"] = ram_mode
        cfg["ram"]["color"] = hex_str
        if args.brightness is not None:
            cfg["ram"]["brightness"] = max(0, min(100, args.brightness))
        if args.speed is not None:
            cfg["ram"]["speed"] = max(0, min(100, args.speed))

    if not args.no_save:
        save_config(cfg)

    status = apply_all_once(cfg, target=target)
    return _report_apply_status(status)


def _cmd_mode(args: argparse.Namespace) -> int:
    cfg = load_config()
    target = args.target.lower()
    mode = args.mode.lower()
    hex_str = format_hex(parse_color(args.color)) if args.color else None

    if target in ("all", "fans"):
        fan_mode = "breathing" if mode == "breath" else mode
        if fan_mode not in FAN_MODES:
            if target == "fans":
                print(
                    f"Error: unsupported fan mode {mode!r}. Choices: {', '.join(FAN_MODES)}",
                    file=sys.stderr,
                )
                return 2
        else:
            cfg["fans"]["mode"] = fan_mode
        if hex_str:
            cfg["fans"]["color"] = hex_str
        if args.brightness is not None:
            cfg["fans"]["brightness"] = max(0, min(100, args.brightness))
        if args.speed is not None:
            cfg["fans"]["speed"] = max(0, min(100, args.speed))

    if target in ("all", "ram"):
        ram_mode = "breath" if mode == "breathing" else mode
        if ram_mode not in RAM_MODES:
            if target == "ram":
                print(
                    f"Error: unsupported RAM mode {mode!r}. Choices: {', '.join(sorted(RAM_MODES))}",
                    file=sys.stderr,
                )
                return 2
        else:
            cfg["ram"]["mode"] = ram_mode
        if hex_str:
            cfg["ram"]["color"] = hex_str
        if args.brightness is not None:
            cfg["ram"]["brightness"] = max(0, min(100, args.brightness))
        if args.speed is not None:
            cfg["ram"]["speed"] = max(0, min(100, args.speed))

    if not args.no_save:
        save_config(cfg)

    status = apply_all_once(cfg, target=target)
    rc = _report_apply_status(status)
    if target in ("all", "fans") and cfg["fans"]["mode"] in FanEffectRunner.ANIMATED_MODES:
        print(
            f"Note: Fan mode '{cfg['fans']['mode']}' is a live animation. "
            "Run `omen-rgb daemon` (or use the GUI / systemd service) to keep it animating."
        )
    return rc


def _cmd_off(args: argparse.Namespace) -> int:
    cfg = load_config()
    target = args.target.lower()
    if target in ("all", "fans"):
        cfg["fans"]["mode"] = "off"
    elif target.startswith("zone"):
        zone_num = target[4:]
        if zone_num not in ("1", "2", "3", "4", "5", "6"):
            print(f"Error: invalid zone {target!r}", file=sys.stderr)
            return 2
        cfg["fans"]["sync_zones"] = False
        cfg["fans"]["zone_colors"][zone_num] = "000000"
    if target in ("all", "ram"):
        cfg["ram"]["mode"] = "off"
    if not args.no_save:
        save_config(cfg)
    return _report_apply_status(apply_all_once(cfg, target=target))


def _cmd_autonomous(args: argparse.Namespace) -> int:
    cfg = load_config()
    cfg["fans"]["mode"] = "autonomous"
    if not args.no_save:
        save_config(cfg)
    return _report_apply_status(apply_all_once(cfg, target="fans"))


def _cmd_identify(args: argparse.Namespace) -> int:
    print(f"Flashing LampArray Interface {args.zone} bright white for {args.duration:.1f}s...")
    identify_fan_zone(args.zone, duration_s=args.duration)
    cfg = load_config()
    apply_all_once(cfg, target="fans")
    print("Restored previous fan lighting.")
    return 0


def _cmd_apply(args: argparse.Namespace) -> int:
    cfg = load_config()
    return _report_apply_status(apply_all_once(cfg, target=args.target))


def _cmd_status(_args: argparse.Namespace) -> int:
    cfg = load_config()
    print(f"Config file: {config_path()}")
    print(json.dumps(cfg, indent=2))
    return 0


def _cmd_daemon(_args: argparse.Namespace) -> int:
    stop = False
    reload_flag = False

    def _on_stop(_signum, _frame):
        nonlocal stop
        stop = True

    def _on_reload(_signum, _frame):
        nonlocal reload_flag
        reload_flag = True

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)
    signal.signal(signal.SIGHUP, _on_reload)

    runner = FanEffectRunner(on_error=lambda e: print(f"[daemon] fan effect error: {e}", file=sys.stderr))

    def _apply_current() -> tuple[dict, dict[str, str]]:
        cfg = load_config()
        status = apply_all_once(cfg, target="all")
        for k, v in status.items():
            print(f"[daemon] apply {k}: {v}", flush=True)
        if cfg["fans"].get("mode") in FanEffectRunner.ANIMATED_MODES and status.get("fans") == "ok":
            runner.start(cfg)
        else:
            runner.stop()
        return cfg, status

    cfg, status = _apply_current()
    if any(v != "ok" for v in status.values()):
        # Let systemd Restart=on-failure retry if USB/SMBus isn't ready yet at boot
        return 1
    if cfg["fans"].get("mode") not in FanEffectRunner.ANIMATED_MODES:
        # Static / hardware modes persist until reboot/sleep; exit cleanly if one-shot
        return 0

    try:
        while not stop:
            if reload_flag:
                reload_flag = False
                cfg, _status = _apply_current()
                if cfg["fans"].get("mode") not in FanEffectRunner.ANIMATED_MODES:
                    break
            time.sleep(0.25)
    finally:
        runner.stop()
    return 0


def _cmd_gui(_args: argparse.Namespace) -> int:
    from .gui import launch_gui

    return launch_gui()


def _report_apply_status(status: dict[str, str]) -> int:
    ok_any = False
    for subsys, result in status.items():
        if result == "ok":
            ok_any = True
            print(f"  {subsys:5s}: OK")
        else:
            print(f"  {subsys:5s}: {result}", file=sys.stderr)
    return 0 if ok_any else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="omen-rgb",
        description=(
            "RGB LED controller for HP OMEN MAX 45L (GT23-0xxx) on Ubuntu Linux.\n"
            "Controls Fans/Case (Nuvoton 0416:5020 LampArray) and RAM (Kingston FURY DDR5 SMBus)."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    p_probe = sub.add_parser("probe", help="Read-only hardware discovery & diagnostics")
    p_probe.add_argument("--json", action="store_true", help="Output machine-readable JSON")
    p_probe.set_defaults(func=_cmd_probe)

    p_set = sub.add_parser(
        "set",
        help=f"Set RGB color (RRGGBB or preset: {', '.join(sorted(NAMED_COLORS)[:8])}, ...)",
    )
    p_set.add_argument("color", help="Hex color (e.g. FF0000) or preset name (e.g. omen, cyan, white)")
    p_set.add_argument(
        "--target",
        default="all",
        help="Target: all, fans, ram, or zone1..zone6 (default: all)",
    )
    p_set.add_argument("--brightness", "-b", type=int, help="Brightness 0-100")
    p_set.add_argument("--speed", "-s", type=int, help="Effect speed 0-100")
    p_set.add_argument("--mode", "-m", help="Lighting mode (e.g. static, breathing, rainbow, spectrum)")
    p_set.add_argument("--ram-mode", help="Override RAM hardware mode specifically")
    p_set.add_argument("--no-save", action="store_true", help="Do not persist to config.json")
    p_set.set_defaults(func=_cmd_set)

    p_mode = sub.add_parser("mode", help="Set lighting effect mode")
    p_mode.add_argument("mode", help="Mode name (fans: static/breathing/spectrum/rainbow/autonomous/off; ram: static/rainbow/spectrum/breath/dynamic/flame/twilight/prism/comet/rain/firework/off)")
    p_mode.add_argument("--target", default="all", help="Target: all, fans, ram (default: all)")
    p_mode.add_argument("--color", "-c", help="Optional hex color or preset")
    p_mode.add_argument("--brightness", "-b", type=int, help="Brightness 0-100")
    p_mode.add_argument("--speed", "-s", type=int, help="Speed 0-100")
    p_mode.add_argument("--no-save", action="store_true", help="Do not persist to config.json")
    p_mode.set_defaults(func=_cmd_mode)

    p_off = sub.add_parser("off", help="Turn RGB LEDs off")
    p_off.add_argument("--target", default="all", help="Target: all, fans, ram, zone1..zone6")
    p_off.add_argument("--no-save", action="store_true", help="Do not persist to config.json")
    p_off.set_defaults(func=_cmd_off)

    p_auto = sub.add_parser(
        "autonomous", help="Restore firmware autonomous mode on fan controller"
    )
    p_auto.add_argument("--no-save", action="store_true", help="Do not persist to config.json")
    p_auto.set_defaults(func=_cmd_autonomous)

    p_id = sub.add_parser(
        "identify", help="Flash one fan LampArray interface (1-6) white to identify it"
    )
    p_id.add_argument("zone", type=int, choices=range(1, 7), help="LampArray interface 1..6")
    p_id.add_argument("--duration", type=float, default=1.8, help="Flash duration in seconds")
    p_id.set_defaults(func=_cmd_identify)

    p_apply = sub.add_parser("apply", help="Apply saved configuration to hardware")
    p_apply.add_argument("--target", default="all", help="Target: all, fans, ram")
    p_apply.set_defaults(func=_cmd_apply)

    p_daemon = sub.add_parser(
        "daemon", help="Apply saved config and animate software fan effects if configured"
    )
    p_daemon.set_defaults(func=_cmd_daemon)

    p_status = sub.add_parser("status", help="Show saved lighting configuration")
    p_status.set_defaults(func=_cmd_status)

    p_gui = sub.add_parser("gui", help="Launch Ubuntu GTK4 desktop GUI")
    p_gui.set_defaults(func=_cmd_gui)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 0
    try:
        return int(args.func(args))
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
