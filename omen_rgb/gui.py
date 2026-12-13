"""Native Ubuntu GNOME (GTK4 + Libadwaita) GUI for OMEN MAX 45L RGB Control."""

from __future__ import annotations

import json
import os
import threading
from typing import Any

from .config import FAN_MODES, format_hex, load_config, parse_color, save_config
from .effects import (
    FanEffectRunner,
    apply_all_once,
    identify_fan_zone,
    probe_hardware,
)
from .kingston_fury_ram import RAM_MODES

PRESET_SWATCHES: list[tuple[str, str]] = [
    ("OMEN Red", "E41E26"),
    ("Cyan", "00E5FF"),
    ("Blue", "0066FF"),
    ("Purple", "A020F0"),
    ("Emerald", "00D084"),
    ("Amber", "FFAA00"),
    ("Warm White", "FFE4B5"),
    ("White", "FFFFFF"),
]

FAN_MODE_LABELS: list[tuple[str, str]] = [
    ("static", "Static Solid Color"),
    ("breathing", "Breathing (Animated)"),
    ("spectrum", "Spectrum Cycle (Animated)"),
    ("rainbow", "Rainbow Wave (Per-LED Animated)"),
    ("autonomous", "Hardware Autonomous Default"),
    ("off", "Off"),
]

RAM_MODE_LABELS: list[tuple[str, str]] = [
    ("static", "Static Solid Color"),
    ("rainbow", "Rainbow"),
    ("spectrum", "Spectrum"),
    ("breath", "Breathing"),
    ("dynamic", "Dynamic Multi-Color"),
    ("flame", "Flame"),
    ("twilight", "Twilight"),
    ("prism", "Prism"),
    ("comet", "Comet"),
    ("rain", "Rain"),
    ("firework", "Firework"),
    ("slide", "Slide"),
    ("wind", "Wind"),
    ("fury", "Fury"),
    ("off", "Off"),
]


def _configure_cpu_rendering() -> None:
    """Force GTK4 to use CPU Cairo software rendering instead of Vulkan/OpenGL.

    Prevents the settings window from creating a Vulkan C+G context on the
    NVIDIA GPU (which would consume VRAM and show up as a python3 compute app
    in nvidia-smi, blocking exclusive-mode CUDA training/preflight checks).
    """
    os.environ.setdefault("GSK_RENDERER", "cairo")
    os.environ.setdefault("GDK_DISABLE", "vulkan,gl")


def _import_gtk():
    _configure_cpu_rendering()
    import gi

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    from gi.repository import Adw, Gdk, GLib, Gtk

    return Gtk, Adw, Gdk, GLib


def _hex_to_rgba(Gdk, hex_color: str):
    r, g, b = parse_color(hex_color)
    rgba = Gdk.RGBA()
    rgba.red = r / 255.0
    rgba.green = g / 255.0
    rgba.blue = b / 255.0
    rgba.alpha = 1.0
    return rgba


def _rgba_to_hex(rgba) -> str:
    r = max(0, min(255, round(rgba.red * 255)))
    g = max(0, min(255, round(rgba.green * 255)))
    b = max(0, min(255, round(rgba.blue * 255)))
    return format_hex((r, g, b))


def launch_gui() -> int:
    Gtk, Adw, Gdk, GLib = _import_gtk()

    css = """
    .swatch-btn {
        min-width: 34px;
        min-height: 34px;
        border-radius: 17px;
        padding: 0;
        border: 2px solid alpha(@window_fg_color, 0.25);
    }
    .swatch-btn:hover {
        border-color: @window_fg_color;
    }
    .status-ok {
        color: #2ec27e;
        font-weight: 700;
    }
    .status-warn {
        color: #e5a50a;
        font-weight: 700;
    }
    .status-err {
        color: #e01b24;
        font-weight: 700;
    }
    .mono-box {
        font-family: monospace;
        font-size: 12px;
    }
    """
    for idx, (_label, hex_col) in enumerate(PRESET_SWATCHES):
        css += f".swatch-{idx} {{ background: #{hex_col}; }}\n"

    class OmenRgbWindow(Adw.ApplicationWindow):
        def __init__(self, app):
            super().__init__(application=app, title="OMEN MAX 45L RGB Control")
            self.set_default_size(760, 680)
            self.cfg: dict[str, Any] = load_config()
            self.probe_data: dict[str, Any] | None = None
            self.fan_runner = FanEffectRunner(
                on_error=lambda err: GLib.idle_add(self._show_toast, f"Fan animation error: {err}")
            )
            self._busy = False

            # Apply custom CSS
            provider = Gtk.CssProvider()
            provider.load_from_string(css)
            Gtk.StyleContext.add_provider_for_display(
                Gdk.Display.get_default(),
                provider,
                Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION,
            )

            self.toast_overlay = Adw.ToastOverlay()
            toolbar_view = Adw.ToolbarView()
            self.toast_overlay.set_child(toolbar_view)
            self.set_content(self.toast_overlay)

            # Header bar with view switcher
            header = Adw.HeaderBar()
            self.stack = Adw.ViewStack()
            switcher = Adw.ViewSwitcher()
            switcher.set_stack(self.stack)
            switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
            header.set_title_widget(switcher)

            refresh_btn = Gtk.Button.new_from_icon_name("view-refresh-symbolic")
            refresh_btn.set_tooltip_text("Re-probe hardware")
            refresh_btn.connect("clicked", lambda *_: self._refresh_probe())
            header.pack_end(refresh_btn)

            toolbar_view.add_top_bar(header)
            toolbar_view.set_content(self.stack)

            self._build_quick_page()
            self._build_fans_page()
            self._build_ram_page()
            self._build_hardware_page()

            self.connect("close-request", self._on_close)
            self._refresh_probe()

        def _on_close(self, *_args):
            self.fan_runner.stop()
            return False

        def _show_toast(self, message: str) -> bool:
            toast = Adw.Toast.new(message)
            toast.set_timeout(3)
            self.toast_overlay.add_toast(toast)
            return False

        def _run_async(self, fn, on_done=None):
            def _worker():
                try:
                    res = fn()
                    if on_done:
                        GLib.idle_add(on_done, res, None)
                except Exception as exc:
                    if on_done:
                        GLib.idle_add(on_done, None, str(exc))
                    else:
                        GLib.idle_add(self._show_toast, f"Error: {exc}")

            threading.Thread(target=_worker, daemon=True).start()

        # --- Tab 1: Unified Quick Control ---
        def _build_quick_page(self):
            page = Adw.PreferencesPage()

            status_group = Adw.PreferencesGroup(
                title="Hardware Status",
                description="HP OMEN MAX 45L (GT23-0xxx) RGB Subsystems",
            )
            self.quick_fans_row = Adw.ActionRow(
                title="Fans & Case Lighting",
                subtitle="Nuvoton 0416:5020 USB LampArray — probing…",
            )
            self.quick_fans_badge = Gtk.Label(label="Checking…")
            self.quick_fans_row.add_suffix(self.quick_fans_badge)
            status_group.add(self.quick_fans_row)

            self.quick_ram_row = Adw.ActionRow(
                title="Memory Modules (DDR5 RAM)",
                subtitle="Kingston FURY SMBus — probing…",
            )
            self.quick_ram_badge = Gtk.Label(label="Checking…")
            self.quick_ram_row.add_suffix(self.quick_ram_badge)
            status_group.add(self.quick_ram_row)
            page.add(status_group)

            ctrl_group = Adw.PreferencesGroup(
                title="Unified Color & Brightness",
                description="Apply one synchronized color to both Fans and RAM",
            )

            # Swatches row
            swatch_row = Adw.ActionRow(title="Quick Presets")
            swatch_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            swatch_box.set_valign(Gtk.Align.CENTER)
            for idx, (name, hex_col) in enumerate(PRESET_SWATCHES):
                btn = Gtk.Button()
                btn.set_tooltip_text(f"{name} (#{hex_col})")
                btn.add_css_class("swatch-btn")
                btn.add_css_class(f"swatch-{idx}")
                btn.connect("clicked", lambda _b, c=hex_col: self._on_quick_swatch(c))
                swatch_box.append(btn)
            swatch_row.add_suffix(swatch_box)
            ctrl_group.add(swatch_row)

            # Custom color picker
            color_row = Adw.ActionRow(title="Custom Color")
            self.quick_color_btn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
            self.quick_color_btn.set_rgba(_hex_to_rgba(Gdk, self.cfg["fans"]["color"]))
            self.quick_color_btn.set_valign(Gtk.Align.CENTER)
            color_row.add_suffix(self.quick_color_btn)
            ctrl_group.add(color_row)

            # Master brightness
            bright_row = Adw.ActionRow(title="Master Brightness (%)")
            self.quick_brightness = Gtk.Scale.new_with_range(
                Gtk.Orientation.HORIZONTAL, 0, 100, 1
            )
            self.quick_brightness.set_value(self.cfg["fans"]["brightness"])
            self.quick_brightness.set_size_request(240, -1)
            self.quick_brightness.set_draw_value(True)
            self.quick_brightness.set_digits(0)
            bright_row.add_suffix(self.quick_brightness)
            ctrl_group.add(bright_row)

            # Action buttons
            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            btn_box.set_margin_top(12)
            btn_box.set_halign(Gtk.Align.CENTER)

            apply_all_btn = Gtk.Button(label="Apply to Fans & RAM")
            apply_all_btn.add_css_class("suggested-action")
            apply_all_btn.add_css_class("pill")
            apply_all_btn.connect("clicked", self._on_quick_apply_all)
            btn_box.append(apply_all_btn)

            off_btn = Gtk.Button(label="Turn All Off")
            off_btn.add_css_class("destructive-action")
            off_btn.add_css_class("pill")
            off_btn.connect("clicked", self._on_quick_all_off)
            btn_box.append(off_btn)

            auto_btn = Gtk.Button(label="Restore Fan Default")
            auto_btn.add_css_class("pill")
            auto_btn.connect("clicked", self._on_restore_autonomous)
            btn_box.append(auto_btn)

            ctrl_group.add(btn_box)
            page.add(ctrl_group)

            self.stack.add_titled_with_icon(
                page, "quick", "Quick Sync", "weather-clear-symbolic"
            )

        def _on_quick_swatch(self, hex_col: str):
            self.quick_color_btn.set_rgba(_hex_to_rgba(Gdk, hex_col))
            self._on_quick_apply_all()

        def _on_quick_apply_all(self, *_args):
            hex_col = _rgba_to_hex(self.quick_color_btn.get_rgba())
            brightness = int(round(self.quick_brightness.get_value()))
            self.fan_runner.stop()
            self.cfg["fans"]["mode"] = "static"
            self.cfg["fans"]["sync_zones"] = True
            self.cfg["fans"]["color"] = hex_col
            self.cfg["fans"]["brightness"] = brightness
            for i in range(1, 7):
                self.cfg["fans"]["zone_colors"][str(i)] = hex_col
            self.cfg["ram"]["mode"] = "static"
            self.cfg["ram"]["color"] = hex_col
            self.cfg["ram"]["brightness"] = brightness
            save_config(self.cfg)
            self._sync_widgets_from_cfg()

            def _do():
                return apply_all_once(self.cfg, target="all")

            def _done(status, err):
                if err:
                    self._show_toast(f"Failed: {err}")
                    return
                parts = [f"{k}: {'OK' if v == 'ok' else v}" for k, v in status.items()]
                self._show_toast(" | ".join(parts))

            self._run_async(_do, _done)

        def _on_quick_all_off(self, *_args):
            self.fan_runner.stop()
            self.cfg["fans"]["mode"] = "off"
            self.cfg["ram"]["mode"] = "off"
            save_config(self.cfg)
            self._sync_widgets_from_cfg()

            def _do():
                return apply_all_once(self.cfg, target="all")

            def _done(status, err):
                if err:
                    self._show_toast(f"Failed: {err}")
                else:
                    self._show_toast("Turned RGB LEDs off")

            self._run_async(_do, _done)

        def _on_restore_autonomous(self, *_args):
            self.fan_runner.stop()
            self.cfg["fans"]["mode"] = "autonomous"
            save_config(self.cfg)
            self._sync_widgets_from_cfg()

            def _do():
                return apply_all_once(self.cfg, target="fans")

            def _done(status, err):
                if err or status.get("fans") != "ok":
                    self._show_toast(f"Fan restore failed: {err or status.get('fans')}")
                else:
                    self._show_toast("Restored hardware autonomous fan lighting")

            self._run_async(_do, _done)

        # --- Tab 2: Fans & Case (6 LampArray Zones) ---
        def _build_fans_page(self):
            page = Adw.PreferencesPage()

            mode_group = Adw.PreferencesGroup(
                title="Fans & Case Controller (Nuvoton 0416:5020)",
                description="Controls all 6 HID LampArray interfaces safely without detaching usbhid",
            )

            self.fan_mode_row = Adw.ComboRow(title="Lighting Mode")
            mode_strings = Gtk.StringList.new([label for _k, label in FAN_MODE_LABELS])
            self.fan_mode_row.set_model(mode_strings)
            cur_idx = next(
                (i for i, (k, _l) in enumerate(FAN_MODE_LABELS) if k == self.cfg["fans"]["mode"]),
                0,
            )
            self.fan_mode_row.set_selected(cur_idx)
            mode_group.add(self.fan_mode_row)

            self.fan_sync_row = Adw.SwitchRow(
                title="Sync All 6 Zones",
                subtitle="Disable to set individual colors per LampArray interface",
            )
            self.fan_sync_row.set_active(bool(self.cfg["fans"]["sync_zones"]))
            mode_group.add(self.fan_sync_row)

            fan_color_row = Adw.ActionRow(title="Unified Fan Color")
            self.fan_color_btn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
            self.fan_color_btn.set_rgba(_hex_to_rgba(Gdk, self.cfg["fans"]["color"]))
            self.fan_color_btn.set_valign(Gtk.Align.CENTER)
            fan_color_row.add_suffix(self.fan_color_btn)
            mode_group.add(fan_color_row)

            fb_row = Adw.ActionRow(title="Brightness (%)")
            self.fan_brightness = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            self.fan_brightness.set_value(self.cfg["fans"]["brightness"])
            self.fan_brightness.set_size_request(220, -1)
            self.fan_brightness.set_draw_value(True)
            self.fan_brightness.set_digits(0)
            fb_row.add_suffix(self.fan_brightness)
            mode_group.add(fb_row)

            fs_row = Adw.ActionRow(title="Animation Speed (%)")
            self.fan_speed = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 1, 100, 1)
            self.fan_speed.set_value(self.cfg["fans"]["speed"])
            self.fan_speed.set_size_request(220, -1)
            self.fan_speed.set_draw_value(True)
            self.fan_speed.set_digits(0)
            fs_row.add_suffix(self.fan_speed)
            mode_group.add(fs_row)

            apply_fans_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            apply_fans_box.set_margin_top(10)
            apply_fans_box.set_halign(Gtk.Align.CENTER)
            apply_fans_btn = Gtk.Button(label="Apply Fan Lighting")
            apply_fans_btn.add_css_class("suggested-action")
            apply_fans_btn.add_css_class("pill")
            apply_fans_btn.connect("clicked", self._on_apply_fans)
            apply_fans_box.append(apply_fans_btn)
            mode_group.add(apply_fans_box)
            page.add(mode_group)

            # Individual Zones Group
            zones_group = Adw.PreferencesGroup(
                title="Individual LampArray Zones (Interfaces 1–6)",
                description="Use Identify to briefly flash one interface white so you can map physical fans",
            )
            self.zone_rows: dict[int, Adw.ActionRow] = {}
            self.zone_color_btns: dict[int, Gtk.ColorDialogButton] = {}
            for iface in range(1, 7):
                label = self.cfg["fans"]["zone_labels"].get(str(iface), f"Zone {iface}")
                row = Adw.ActionRow(title=label, subtitle="Probing LED count…")
                cbtn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
                cbtn.set_rgba(
                    _hex_to_rgba(Gdk, self.cfg["fans"]["zone_colors"].get(str(iface), "E41E26"))
                )
                cbtn.set_valign(Gtk.Align.CENTER)
                id_btn = Gtk.Button(label="Identify")
                id_btn.set_valign(Gtk.Align.CENTER)
                id_btn.connect("clicked", lambda _b, n=iface: self._on_identify_zone(n))
                row.add_suffix(cbtn)
                row.add_suffix(id_btn)
                zones_group.add(row)
                self.zone_rows[iface] = row
                self.zone_color_btns[iface] = cbtn
            page.add(zones_group)

            self.stack.add_titled_with_icon(
                page, "fans", "Fans & Case", "preferences-system-symbolic"
            )

        def _on_apply_fans(self, *_args):
            mode_key = FAN_MODE_LABELS[self.fan_mode_row.get_selected()][0]
            self.cfg["fans"]["mode"] = mode_key
            self.cfg["fans"]["sync_zones"] = bool(self.fan_sync_row.get_active())
            self.cfg["fans"]["color"] = _rgba_to_hex(self.fan_color_btn.get_rgba())
            self.cfg["fans"]["brightness"] = int(round(self.fan_brightness.get_value()))
            self.cfg["fans"]["speed"] = int(round(self.fan_speed.get_value()))
            for iface in range(1, 7):
                self.cfg["fans"]["zone_colors"][str(iface)] = _rgba_to_hex(
                    self.zone_color_btns[iface].get_rgba()
                )
            save_config(self.cfg)
            self.fan_runner.stop()

            if mode_key in FanEffectRunner.ANIMATED_MODES:
                self.fan_runner.start(self.cfg)
                self._show_toast(f"Started fan '{mode_key}' animation")
                return

            def _do():
                return apply_all_once(self.cfg, target="fans")

            def _done(status, err):
                if err or status.get("fans") != "ok":
                    self._show_toast(f"Fans error: {err or status.get('fans')}")
                else:
                    self._show_toast(f"Applied fan mode: {mode_key}")

            self._run_async(_do, _done)

        def _on_identify_zone(self, iface: int):
            self.fan_runner.stop()
            self._show_toast(f"Flashing Interface {iface} white…")

            def _do():
                identify_fan_zone(iface, duration_s=1.8)
                apply_all_once(self.cfg, target="fans")

            def _done(_res, err):
                if err:
                    self._show_toast(f"Identify error: {err}")
                else:
                    self._show_toast(f"Finished identifying Interface {iface}")

            self._run_async(_do, _done)

        # --- Tab 3: Memory (Kingston FURY DDR5 RAM) ---
        def _build_ram_page(self):
            page = Adw.PreferencesPage()

            self.ram_info_group = Adw.PreferencesGroup(
                title="Kingston FURY DDR5 RGB Memory",
                description="Hardware effects run directly on the RAM microcontrollers via AMD FCH SMBus",
            )
            self.ram_status_row = Adw.ActionRow(
                title="SMBus / DIMM Status", subtitle="Probing…"
            )
            self.ram_info_group.add(self.ram_status_row)
            page.add(self.ram_info_group)

            ctrl_group = Adw.PreferencesGroup(title="RAM Lighting Settings")

            self.ram_mode_row = Adw.ComboRow(title="Hardware Effect Mode")
            self.ram_mode_row.set_model(
                Gtk.StringList.new([label for _k, label in RAM_MODE_LABELS])
            )
            ram_idx = next(
                (i for i, (k, _l) in enumerate(RAM_MODE_LABELS) if k == self.cfg["ram"]["mode"]),
                0,
            )
            self.ram_mode_row.set_selected(ram_idx)
            ctrl_group.add(self.ram_mode_row)

            ram_color_row = Adw.ActionRow(title="Primary Color")
            self.ram_color_btn = Gtk.ColorDialogButton(dialog=Gtk.ColorDialog())
            self.ram_color_btn.set_rgba(_hex_to_rgba(Gdk, self.cfg["ram"]["color"]))
            self.ram_color_btn.set_valign(Gtk.Align.CENTER)
            ram_color_row.add_suffix(self.ram_color_btn)
            ctrl_group.add(ram_color_row)

            rb_row = Adw.ActionRow(title="Brightness (%)")
            self.ram_brightness = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            self.ram_brightness.set_value(self.cfg["ram"]["brightness"])
            self.ram_brightness.set_size_request(220, -1)
            self.ram_brightness.set_draw_value(True)
            self.ram_brightness.set_digits(0)
            rb_row.add_suffix(self.ram_brightness)
            ctrl_group.add(rb_row)

            rs_row = Adw.ActionRow(title="Effect Speed (%)")
            self.ram_speed = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 100, 1)
            self.ram_speed.set_value(self.cfg["ram"]["speed"])
            self.ram_speed.set_size_request(220, -1)
            self.ram_speed.set_draw_value(True)
            self.ram_speed.set_digits(0)
            rs_row.add_suffix(self.ram_speed)
            ctrl_group.add(rs_row)

            self.ram_dir_row = Adw.SwitchRow(
                title="Direction: Bottom to Top",
                subtitle="Turn off for Top to Bottom direction on animated RAM modes",
            )
            self.ram_dir_row.set_active(bool(self.cfg["ram"]["direction_up"]))
            ctrl_group.add(self.ram_dir_row)

            btn_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            btn_box.set_margin_top(10)
            btn_box.set_halign(Gtk.Align.CENTER)
            apply_ram_btn = Gtk.Button(label="Apply RAM Lighting")
            apply_ram_btn.add_css_class("suggested-action")
            apply_ram_btn.add_css_class("pill")
            apply_ram_btn.connect("clicked", self._on_apply_ram)
            btn_box.append(apply_ram_btn)
            ctrl_group.add(btn_box)

            page.add(ctrl_group)
            self.stack.add_titled_with_icon(
                page, "ram", "Memory (RAM)", "drive-harddisk-solidstate-symbolic"
            )

        def _on_apply_ram(self, *_args):
            mode_key = RAM_MODE_LABELS[self.ram_mode_row.get_selected()][0]
            self.cfg["ram"]["mode"] = mode_key
            self.cfg["ram"]["color"] = _rgba_to_hex(self.ram_color_btn.get_rgba())
            self.cfg["ram"]["brightness"] = int(round(self.ram_brightness.get_value()))
            self.cfg["ram"]["speed"] = int(round(self.ram_speed.get_value()))
            self.cfg["ram"]["direction_up"] = bool(self.ram_dir_row.get_active())
            save_config(self.cfg)

            def _do():
                return apply_all_once(self.cfg, target="ram")

            def _done(status, err):
                if err or status.get("ram") != "ok":
                    self._show_toast(f"RAM error: {err or status.get('ram')}")
                else:
                    self._show_toast(f"Applied RAM mode: {mode_key}")

            self._run_async(_do, _done)

        # --- Tab 4: Hardware Diagnostics ---
        def _build_hardware_page(self):
            box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
            box.set_margin_top(16)
            box.set_margin_bottom(16)
            box.set_margin_start(16)
            box.set_margin_end(16)

            scrolled = Gtk.ScrolledWindow()
            scrolled.set_vexpand(True)
            self.hw_text = Gtk.TextView()
            self.hw_text.set_editable(False)
            self.hw_text.set_monospace(True)
            self.hw_text.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
            self.hw_text.add_css_class("mono-box")
            scrolled.set_child(self.hw_text)
            box.append(scrolled)

            self.stack.add_titled_with_icon(
                box, "hardware", "Diagnostics", "utilities-system-monitor-symbolic"
            )

        def _sync_widgets_from_cfg(self):
            self.fan_color_btn.set_rgba(_hex_to_rgba(Gdk, self.cfg["fans"]["color"]))
            self.fan_brightness.set_value(self.cfg["fans"]["brightness"])
            self.fan_sync_row.set_active(bool(self.cfg["fans"]["sync_zones"]))
            for i in range(1, 7):
                self.zone_color_btns[i].set_rgba(
                    _hex_to_rgba(Gdk, self.cfg["fans"]["zone_colors"].get(str(i), "E41E26"))
                )
            f_idx = next(
                (i for i, (k, _l) in enumerate(FAN_MODE_LABELS) if k == self.cfg["fans"]["mode"]),
                0,
            )
            self.fan_mode_row.set_selected(f_idx)
            self.ram_color_btn.set_rgba(_hex_to_rgba(Gdk, self.cfg["ram"]["color"]))
            self.ram_brightness.set_value(self.cfg["ram"]["brightness"])
            r_idx = next(
                (i for i, (k, _l) in enumerate(RAM_MODE_LABELS) if k == self.cfg["ram"]["mode"]),
                0,
            )
            self.ram_mode_row.set_selected(r_idx)

        def _refresh_probe(self):
            def _done(data, err):
                if err:
                    self._show_toast(f"Probe failed: {err}")
                    return
                self.probe_data = data
                self._update_probe_ui(data)

            self._run_async(probe_hardware, _done)

        def _set_badge(self, label: Gtk.Label, text: str, style: str):
            for cls in ("status-ok", "status-warn", "status-err"):
                label.remove_css_class(cls)
            label.set_text(text)
            label.add_css_class(style)

        def _update_probe_ui(self, data: dict[str, Any]):
            fans = data["fans"]
            if fans["available"] and fans["device"]:
                dev = fans["device"]
                total_leds = sum(z["lamp_count"] for z in dev["zones"])
                self.quick_fans_row.set_subtitle(
                    f"Nuvoton 0416:5020 · {len(dev['zones'])} LampArray zones ({total_leds} total LEDs)"
                )
                self._set_badge(self.quick_fans_badge, "READY", "status-ok")
                for z in dev["zones"]:
                    iface = z["interface"]
                    if iface in self.zone_rows:
                        self.zone_rows[iface].set_subtitle(
                            f"Interface {iface} · {z['lamp_count']} LEDs · Report 0x{z['base_report_id']:02x}"
                        )
            else:
                self.quick_fans_row.set_subtitle(fans["error"] or "Not detected")
                self._set_badge(self.quick_fans_badge, "SETUP NEEDED", "status-warn")

            ram = data["ram"]
            if ram["available"] and ram["device"]:
                dev = ram["device"]
                dimms = dev["dimms"]
                names = sorted({d["model_name"] for d in dimms})
                summary = f"{len(dimms)} DIMM(s) on {dev['bus']} — {', '.join(names)}"
                self.quick_ram_row.set_subtitle(summary)
                self.ram_status_row.set_subtitle(summary)
                self._set_badge(self.quick_ram_badge, "READY", "status-ok")
            else:
                msg = ram["error"] or "SMBus unavailable"
                self.quick_ram_row.set_subtitle(msg)
                self.ram_status_row.set_subtitle(msg)
                self._set_badge(self.quick_ram_badge, "SMBUS LOCKED", "status-warn")

            buf = self.hw_text.get_buffer()
            buf.set_text(json.dumps(data, indent=2))

    class OmenRgbApp(Adw.Application):
        def __init__(self):
            super().__init__(application_id="io.github.omen_max_45l_rgb")

        def do_activate(self):
            win = self.props.active_window
            if not win:
                win = OmenRgbWindow(self)
            win.present()

    app = OmenRgbApp()
    return int(app.run([]))
