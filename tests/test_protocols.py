"""Unit tests for Nuvoton LampArray, Kingston FURY DDR5 SMBus, config, and CLI."""

from __future__ import annotations

import errno
import os
import pathlib
import struct
import tempfile
import unittest
from unittest import mock

from omen_rgb.cli import build_parser
from omen_rgb.config import format_hex, load_config, parse_color, save_config
from omen_rgb.kingston_fury_ram import (
    BEGIN_TRANSFER,
    END_TRANSFER,
    FURY_LEDS_PER_DIMM_DDR5,
    KingstonFuryRamController,
    REG_APPLY,
    REG_BRIGHTNESS,
    REG_LED_BASE_RED,
    REG_MODE,
    REG_MODE_BASE_BLUE,
    REG_MODE_BASE_GREEN,
    REG_MODE_BASE_RED,
    REG_MODEL,
    REG_NUM_COLORS,
    REG_NUM_SLOTS,
    is_motherboard_smbus_name,
    probe_fury_dimms_on_backend,
)
from omen_rgb.nuvoton_lamparray import (
    LampArrayError,
    build_array_control_report,
    build_multi_update_reports,
    build_range_update_report,
    detect_lamparray_base_report_id,
    parse_array_attributes,
    validate_topology_from_interfaces,
)


def _synthetic_lamparray_descriptor(base_id: int) -> bytes:
    """Build a minimal valid HID LampArray descriptor matching the 6 feature report lengths."""
    # Starts with UsagePage(0x59) Usage(0x01) Collection(Application)
    out = bytearray(b"\x05\x59\x09\x01\xa1\x01")
    # Payload byte lengths (excluding 1-byte report ID): 22, 2, 28, 50, 9, 1
    payload_sizes = (22, 2, 28, 50, 9, 1)
    for offset, payload_bytes in enumerate(payload_sizes):
        rid = base_id + offset
        out += bytes((0x85, rid))  # Report ID
        out += bytes((0x75, 8))  # Report Size (8 bits)
        out += bytes((0x95, payload_bytes))  # Report Count
        out += bytes((0xB1, 0x02))  # Feature (Data, Var, Abs)
    out += b"\xc0"  # End Collection
    return bytes(out)


class TestNuvotonLampArrayProtocol(unittest.TestCase):
    def test_detect_base_report_id(self):
        desc = _synthetic_lamparray_descriptor(base_id=7)
        self.assertEqual(detect_lamparray_base_report_id(desc), 7)

    def test_reject_non_lamparray_descriptor(self):
        with self.assertRaises(LampArrayError):
            detect_lamparray_base_report_id(b"\x05\x01\x09\x06\xa1\x01\xc0")

    def test_array_control_report_exact_bytes(self):
        # Confirmed against OMEN Nuvoton 0416:5020: base=7 -> autonomous off is 0c00
        self.assertEqual(build_array_control_report(7, False), bytes.fromhex("0c00"))
        self.assertEqual(build_array_control_report(7, True), bytes.fromhex("0c01"))

    def test_range_update_report_exact_bytes(self):
        # Confirmed against OMEN Nuvoton 0416:5020: base=7, 144 lamps, FF0000 @ intensity 64
        pkt = build_range_update_report(7, 0, 143, 0xFF, 0x00, 0x00, 0x40, complete=True)
        self.assertEqual(pkt, bytes.fromhex("0b0100008f00ff000040"))
        self.assertEqual(len(pkt), 10)

    def test_multi_update_chunking_and_complete_flag(self):
        lamps = [(i, i * 10 % 256, 50, 200, 128) for i in range(10)]
        pkts = build_multi_update_reports(7, lamps)
        self.assertEqual(len(pkts), 2)
        self.assertEqual(len(pkts[0]), 51)
        self.assertEqual(len(pkts[1]), 51)
        # First packet: report_id=10 (0x0A), count=8, flags=0 (NOT complete)
        self.assertEqual(pkts[0][0], 10)
        self.assertEqual(pkts[0][1], 8)
        self.assertEqual(pkts[0][2], 0)
        # Second packet: report_id=10 (0x0A), count=2, flags=1 (LampUpdateComplete)
        self.assertEqual(pkts[1][0], 10)
        self.assertEqual(pkts[1][1], 2)
        self.assertEqual(pkts[1][2], 1)

    def test_parse_array_attributes(self):
        raw = struct.pack("<BHIIIII", 7, 144, 2592000, 10000, 0, 7, 20000)
        parsed = parse_array_attributes(raw, 7)
        self.assertEqual(parsed["lamp_count"], 144)
        self.assertEqual(parsed["lamp_array_kind"], 7)
        self.assertEqual(parsed["min_update_interval_us"], 20000)

    def test_topology_validation_accepts_omen_rejects_monitor(self):
        good = [
            {
                "number": 0,
                "class": 3,
                "subclass": 0,
                "protocol": 0,
                "endpoints": [
                    {"address": 0x81, "attributes": 0x03, "max_packet_size": 64},
                    {"address": 0x02, "attributes": 0x03, "max_packet_size": 64},
                ],
                "report_descriptor_length": 337,
            }
        ] + [
            {
                "number": i,
                "class": 3,
                "subclass": 0,
                "protocol": 0,
                "endpoints": [],
                "report_descriptor_length": 327,
            }
            for i in range(1, 7)
        ]
        self.assertEqual(validate_topology_from_interfaces(good), [])
        self.assertTrue(len(validate_topology_from_interfaces(good[:2])) > 0)


class _MockSmbus:
    """In-memory mock SMBus backend simulating two Kingston FURY Beast DDR5 DIMMs."""

    def __init__(self, dimm_addrs=(0x61, 0x63), model_code=0x10):
        self.dimm_addrs = set(dimm_addrs)
        self.model_code = model_code
        self.writes: list[tuple[int, int, int]] = []
        self.in_tx: dict[int, bool] = {}

    @property
    def bus_path(self) -> str:
        return "/dev/i2c-mock"

    @property
    def adapter_name(self) -> str:
        return "SMBus PIIX4 adapter port 0 at 0b00"

    def write_byte_data(self, addr: int, reg: int, value: int) -> None:
        if addr not in self.dimm_addrs:
            raise OSError(errno.ENXIO, "No such device or address")
        self.writes.append((addr, reg, value))
        if reg == REG_APPLY and value == BEGIN_TRANSFER:
            self.in_tx[addr] = True
        elif reg == REG_APPLY and value == END_TRANSFER:
            self.in_tx[addr] = False

    def read_word_data(self, addr: int, reg: int) -> int:
        if addr not in self.dimm_addrs:
            raise OSError(errno.ENXIO, "No such device or address")
        sig = {1: ord("F"), 2: ord("U"), 3: ord("R"), 4: ord("Y"), REG_MODEL: self.model_code}
        if reg in sig:
            return (sig[reg] << 8) | 0x00
        return 0x0000

    def close(self) -> None:
        pass


class TestKingstonFuryRamProtocol(unittest.TestCase):
    def test_adapter_name_safety_filter(self):
        self.assertTrue(is_motherboard_smbus_name("SMBus PIIX4 adapter port 0 at 0b00"))
        self.assertTrue(is_motherboard_smbus_name("SMBus I801 adapter at efa0"))
        self.assertFalse(is_motherboard_smbus_name("NVIDIA i2c adapter 2 at 1:00.0"))
        self.assertFalse(is_motherboard_smbus_name("AMDGPU DM i2c hw bus 0"))
        self.assertFalse(is_motherboard_smbus_name("AMDGPU DM aux hw bus 1"))

    def test_probe_and_static_mode_writes(self):
        mock = _MockSmbus(dimm_addrs=(0x61, 0x63))
        dimms = probe_fury_dimms_on_backend(mock, delay_s=0)
        self.assertEqual(len(dimms), 2)
        self.assertEqual([d.slot for d in dimms], [1, 3])
        self.assertEqual(dimms[0].model_code, 0x10)

        mock.writes.clear()
        ctrl = KingstonFuryRamController(mock, dimms, delay_s=0)
        ctrl.apply_mode(mode="static", color=(0x12, 0x34, 0x56), brightness_pct=75)

        # Verify preamble + main transaction bracketing
        apply_writes = [(a, v) for (a, r, v) in mock.writes if r == REG_APPLY]
        self.assertEqual(apply_writes[:2], [(0x61, BEGIN_TRANSFER), (0x63, BEGIN_TRANSFER)])
        self.assertEqual(apply_writes[-2:], [(0x61, END_TRANSFER), (0x63, END_TRANSFER)])

        # Verify expected static color & brightness registers were written to both DIMMs
        written_map = {(a, r): v for (a, r, v) in mock.writes}
        for addr in (0x61, 0x63):
            self.assertEqual(written_map[(addr, REG_MODE)], 0x00)
            self.assertEqual(written_map[(addr, REG_NUM_SLOTS)], 2)
            self.assertEqual(written_map[(addr, REG_BRIGHTNESS)], 75)
            self.assertEqual(written_map[(addr, REG_NUM_COLORS)], 1)
            self.assertEqual(written_map[(addr, REG_MODE_BASE_RED)], 0x12)
            self.assertEqual(written_map[(addr, REG_MODE_BASE_GREEN)], 0x34)
            self.assertEqual(written_map[(addr, REG_MODE_BASE_BLUE)], 0x56)

    def test_direct_mode_writes_12_leds_per_dimm(self):
        mock = _MockSmbus(dimm_addrs=(0x61,))
        dimms = probe_fury_dimms_on_backend(mock, delay_s=0)
        mock.writes.clear()
        ctrl = KingstonFuryRamController(mock, dimms, delay_s=0)
        per_led = [(i * 20, 10, 255 - i * 20) for i in range(FURY_LEDS_PER_DIMM_DDR5)]
        ctrl.apply_mode(mode="direct", colors=per_led, brightness_pct=100)
        written_map = {(a, r): v for (a, r, v) in mock.writes}
        self.assertEqual(written_map[(0x61, REG_MODE)], 0x10)
        self.assertEqual(written_map[(0x61, REG_LED_BASE_RED)], 0)
        self.assertEqual(written_map[(0x61, REG_LED_BASE_RED + 3 * 11)], 220)

    def test_probe_accepts_hp_oem_model_0x13(self):
        mock = _MockSmbus(dimm_addrs=(0x61, 0x63), model_code=0x13)
        dimms = probe_fury_dimms_on_backend(mock, delay_s=0)
        self.assertEqual(len(dimms), 2)
        self.assertEqual(dimms[0].model_code, 0x13)
        self.assertIn("HP OEM", dimms[0].model_name)


class TestConfigAndCli(unittest.TestCase):
    def test_color_parsing_and_formatting(self):
        self.assertEqual(parse_color("#00e5ff"), (0, 229, 255))
        self.assertEqual(parse_color("omen"), (0xE4, 0x1E, 0x26))
        self.assertEqual(format_hex((0xE4, 0x1E, 0x26)), "E41E26")
        with self.assertRaises(ValueError):
            parse_color("not-a-color")

    def test_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = pathlib.Path(tmp) / "config.json"
            cfg = load_config(cfg_file)
            cfg["fans"]["color"] = "00E5FF"
            cfg["ram"]["mode"] = "rainbow"
            save_config(cfg, cfg_file)
            loaded = load_config(cfg_file)
            self.assertEqual(loaded["fans"]["color"], "00E5FF")
            self.assertEqual(loaded["ram"]["mode"], "rainbow")

    def test_cli_parser(self):
        parser = build_parser()
        args = parser.parse_args(["set", "cyan", "--target", "fans", "--brightness", "65"])
        self.assertEqual(args.command, "set")
        self.assertEqual(args.color, "cyan")
        self.assertEqual(args.target, "fans")
        self.assertEqual(args.brightness, 65)

    def test_gui_defaults_to_cpu_cairo_rendering(self):
        from omen_rgb.gui import _configure_cpu_rendering

        with mock.patch.dict(os.environ, {}, clear=True):
            _configure_cpu_rendering()
            self.assertEqual(os.environ.get("GSK_RENDERER"), "cairo")
            self.assertEqual(os.environ.get("GDK_DISABLE"), "vulkan,gl")


if __name__ == "__main__":
    unittest.main()
