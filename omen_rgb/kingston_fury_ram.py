"""Kingston FURY DDR5 RGB RAM SMBus/I2C driver for Linux.

Protocol derived from OpenRGB's KingstonFuryDRAMController (GPL-2.0-or-later)
and verified for Kingston FURY Beast / Renegade DDR5 modules shipped in
HP OMEN MAX 45L (GT23-0xxx) desktops.

Safety invariants:
  - ONLY accesses motherboard SMBus adapters (AMD FCH PIIX4 / Intel I801).
    Never scans GPU (NVIDIA / AMDGPU) I2C/DDC buses.
  - Uses I2C_SLAVE (never I2C_SLAVE_FORCE), respecting kernel driver locks.
  - Never writes to SPD EEPROM addresses (0x50-0x57).
  - Probes only DDR5 RGB addresses (0x60-0x67) and verifies the exact 4-byte
    ASCII "FURY" signature (registers 0x01-0x04) and known DDR5 model code
    (register 0x06) before issuing any lighting commands.
  - Uses mandatory 10 ms inter-command delays and 0x08=0x53 / 0x08=0x44
    transaction framing.
"""

from __future__ import annotations

import ctypes
import dataclasses
import errno
import fcntl
import os
import pathlib
import time
from typing import Protocol, Sequence

# Linux i2c-dev ioctl constants
I2C_SLAVE = 0x0703
I2C_SMBUS = 0x0720
I2C_SMBUS_READ = 1
I2C_SMBUS_WRITE = 0
I2C_SMBUS_BYTE_DATA = 2
I2C_SMBUS_WORD_DATA = 3

# Kingston FURY DDR5 constants
FURY_BASE_ADDR_DDR5 = 0x60
FURY_LEDS_PER_DIMM_DDR5 = 12
FURY_DELAY_S = 0.010  # 10 ms mandatory delay

FURY_MODELS_DDR5 = {
    0x10: "Kingston FURY Beast DDR5 RGB",
    0x11: "Kingston FURY Renegade DDR5 RGB",
    0x12: "Kingston FURY Beast White DDR5 RGB",
    0x13: "HP OEM Kingston FURY Beast DDR5 RGB",
    0x15: "Kingston FURY Beast (v2) DDR5 RGB",
}

# Registers
REG_MODEL = 0x06
REG_APPLY = 0x08
REG_MODE = 0x09
REG_INDEX = 0x0B
REG_DIRECTION = 0x0C
REG_DELAY = 0x0D
REG_SPEED = 0x0E
REG_DYNAMIC_HOLD_A = 0x12
REG_DYNAMIC_HOLD_B = 0x13
REG_DYNAMIC_FADE_A = 0x14
REG_DYNAMIC_FADE_B = 0x15
REG_BREATH_MIN_TO_MID = 0x16
REG_BREATH_MID_TO_MAX = 0x17
REG_BREATH_MAX_TO_MID = 0x18
REG_BREATH_MID_TO_MIN = 0x19
REG_BREATH_MIN_HOLD = 0x1A
REG_BREATH_MAX_BRIGHTNESS = 0x1B
REG_BREATH_MID_BRIGHTNESS = 0x1C
REG_BREATH_MIN_BRIGHTNESS = 0x1D
REG_BRIGHTNESS = 0x20
REG_BG_RED = 0x23
REG_BG_GREEN = 0x24
REG_BG_BLUE = 0x25
REG_LENGTH = 0x26
REG_NUM_SLOTS = 0x27
REG_NUM_COLORS = 0x30
REG_MODE_BASE_RED = 0x31
REG_MODE_BASE_GREEN = 0x32
REG_MODE_BASE_BLUE = 0x33
REG_LED_BASE_RED = 0x50
REG_LED_BASE_GREEN = 0x51
REG_LED_BASE_BLUE = 0x52

BEGIN_TRANSFER = 0x53
END_TRANSFER = 0x44

DIR_BOTTOM_TO_TOP = 0x01
DIR_TOP_TO_BOTTOM = 0x02

# Hardware modes (upper byte disambiguates variants sharing a register byte)
RAM_MODES: dict[str, int] = {
    "static": 0x00,
    "off": 0x00,
    "rainbow": 0x001,
    "spectrum": 0x101,
    "breath": 0x03,
    "dynamic": 0x04,
    "slide": 0x005,
    "wind": 0x305,
    "comet": 0x006,
    "rain": 0x106,
    "firework": 0x206,
    "flame": 0x09,
    "twilight": 0x0A,
    "fury": 0x0B,
    "direct": 0x10,
    "prism": 0x11,
}

DEFAULT_MULTI_COLORS: list[tuple[int, int, int]] = [
    (0xFF, 0x00, 0x00),
    (0x00, 0xFF, 0x00),
    (0xFF, 0x64, 0x00),
    (0x00, 0x00, 0xFF),
    (0xEF, 0xEF, 0x00),
    (0x80, 0x00, 0x80),
]


class RamRgbError(RuntimeError):
    """Base error for Kingston FURY RAM RGB operations."""


class SmbusUnavailableError(RamRgbError):
    """Raised when the motherboard SMBus adapter is not exposed in Linux."""


class SmbusPermissionError(RamRgbError):
    """Raised when the user lacks read/write access to /dev/i2c-*."""


class _i2c_smbus_data(ctypes.Union):
    _fields_ = [
        ("byte", ctypes.c_uint8),
        ("word", ctypes.c_uint16),
        ("block", ctypes.c_uint8 * 34),
    ]


class _i2c_smbus_ioctl_data(ctypes.Structure):
    _fields_ = [
        ("read_write", ctypes.c_uint8),
        ("command", ctypes.c_uint8),
        ("size", ctypes.c_uint32),
        ("data", ctypes.POINTER(_i2c_smbus_data)),
    ]


class SmbusBackend(Protocol):
    """Abstract SMBus backend (allows hardware Linux i2c-dev or mock in tests)."""

    @property
    def bus_path(self) -> str: ...

    @property
    def adapter_name(self) -> str: ...

    def write_byte_data(self, addr: int, reg: int, value: int) -> None: ...

    def read_word_data(self, addr: int, reg: int) -> int: ...

    def close(self) -> None: ...


class LinuxI2cSmbus:
    """Pure-Python Linux /dev/i2c-N SMBus client using ioctl(I2C_SMBUS)."""

    def __init__(self, bus_num: int, adapter_name: str) -> None:
        self._bus_path = f"/dev/i2c-{bus_num}"
        self._adapter_name = adapter_name
        try:
            self._fd = os.open(self._bus_path, os.O_RDWR)
        except PermissionError as exc:
            raise SmbusPermissionError(
                f"Permission denied opening {self._bus_path}. "
                "Install udev rule 99-omen-max-45l-rgb.rules or run with sudo."
            ) from exc
        except OSError as exc:
            raise RamRgbError(f"Failed to open {self._bus_path}: {exc}") from exc
        self._current_addr: int | None = None

    @property
    def bus_path(self) -> str:
        return self._bus_path

    @property
    def adapter_name(self) -> str:
        return self._adapter_name

    def _select_slave(self, addr: int) -> None:
        if self._current_addr != addr:
            fcntl.ioctl(self._fd, I2C_SLAVE, addr)
            self._current_addr = addr

    def write_byte_data(self, addr: int, reg: int, value: int) -> None:
        self._select_slave(addr)
        data = _i2c_smbus_data()
        data.byte = value & 0xFF
        args = _i2c_smbus_ioctl_data(
            read_write=I2C_SMBUS_WRITE,
            command=reg & 0xFF,
            size=I2C_SMBUS_BYTE_DATA,
            data=ctypes.pointer(data),
        )
        fcntl.ioctl(self._fd, I2C_SMBUS, args)

    def read_word_data(self, addr: int, reg: int) -> int:
        self._select_slave(addr)
        data = _i2c_smbus_data()
        args = _i2c_smbus_ioctl_data(
            read_write=I2C_SMBUS_READ,
            command=reg & 0xFF,
            size=I2C_SMBUS_WORD_DATA,
            data=ctypes.pointer(data),
        )
        fcntl.ioctl(self._fd, I2C_SMBUS, args)
        return int(data.word)

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


def is_motherboard_smbus_name(name: str) -> bool:
    """Return True ONLY for motherboard chipset SMBus adapters (never GPU I2C)."""
    lowered = name.lower()
    if any(gpu in lowered for gpu in ("nvidia", "amdgpu", "radeon", "nouveau", "intel drm", "aux")):
        return False
    return ("piix4" in lowered) or ("smbus i801" in lowered) or ("fch smbus" in lowered)


def find_motherboard_smbus_adapters() -> list[tuple[int, str]]:
    """Return list of (bus_number, adapter_name) for motherboard SMBus adapters."""
    adapters: list[tuple[int, str]] = []
    base = pathlib.Path("/sys/bus/i2c/devices")
    if not base.exists():
        return adapters
    for entry in sorted(base.glob("i2c-*")):
        name_file = entry / "name"
        if not name_file.exists():
            continue
        try:
            name = name_file.read_text(encoding="utf-8", errors="replace").strip()
            bus_num = int(entry.name.split("-", 1)[1])
        except (OSError, ValueError):
            continue
        if is_motherboard_smbus_name(name):
            adapters.append((bus_num, name))
    return adapters


def diagnose_smbus() -> dict:
    """Return read-only diagnostics explaining SMBus readiness on HP OMEN MAX 45L."""
    cmdline = ""
    try:
        cmdline = pathlib.Path("/proc/cmdline").read_text(encoding="utf-8").strip()
    except OSError:
        pass
    lax_enabled = "acpi_enforce_resources=lax" in cmdline
    adapters = find_motherboard_smbus_adapters()
    accessible = []
    permission_blocked = []
    for bus_num, name in adapters:
        dev_path = f"/dev/i2c-{bus_num}"
        if os.access(dev_path, os.R_OK | os.W_OK):
            accessible.append({"bus": bus_num, "path": dev_path, "name": name})
        else:
            permission_blocked.append({"bus": bus_num, "path": dev_path, "name": name})

    loaded_modules = set()
    try:
        for line in pathlib.Path("/proc/modules").read_text(encoding="utf-8").splitlines():
            loaded_modules.add(line.split()[0])
    except OSError:
        pass

    hint = None
    if not adapters:
        if not lax_enabled:
            hint = (
                "AMD FCH SMBus (1022:790b) is blocked by HP BIOS ACPI OpRegion "
                "(\\_SB.SBSN at 0x0B00-0x0B1F). Run `sudo ./install.sh --enable-ram-smbus` "
                "and reboot to add `acpi_enforce_resources=lax` and unlock RAM RGB control."
            )
        else:
            hint = (
                "`acpi_enforce_resources=lax` is set, but no PIIX4 SMBus adapter is bound. "
                "Try `sudo modprobe i2c-piix4 i2c-dev`."
            )
    elif permission_blocked and not accessible:
        hint = (
            "Motherboard SMBus adapter detected, but current user lacks /dev/i2c-* "
            "permissions. Run `sudo ./install.sh` to install udev rules."
        )

    i2c_dev_available = ("i2c_dev" in loaded_modules) or pathlib.Path("/sys/class/i2c-dev").exists()

    return {
        "acpi_enforce_resources_lax": lax_enabled,
        "i2c_piix4_loaded": "i2c_piix4" in loaded_modules,
        "i2c_dev_loaded": i2c_dev_available,
        "adapters": [{"bus": b, "path": f"/dev/i2c-{b}", "name": n} for b, n in adapters],
        "accessible_adapters": accessible,
        "permission_blocked_adapters": permission_blocked,
        "ready": bool(accessible),
        "hint": hint,
    }


@dataclasses.dataclass(frozen=True)
class DetectedFuryDimm:
    slot: int
    address: int
    model_code: int
    model_name: str


class KingstonFuryRamController:
    """Controller for Kingston FURY DDR5 RGB DIMMs over SMBus."""

    def __init__(
        self,
        backend: SmbusBackend,
        dimms: Sequence[DetectedFuryDimm],
        delay_s: float = FURY_DELAY_S,
    ) -> None:
        self._bus = backend
        self.dimms = list(dimms)
        self._delay_s = delay_s
        self._reg_cache: list[dict[int, int]] = [{} for _ in self.dimms]

    @property
    def bus_path(self) -> str:
        return self._bus.bus_path

    @property
    def adapter_name(self) -> str:
        return self._bus.adapter_name

    @property
    def led_count(self) -> int:
        return len(self.dimms) * FURY_LEDS_PER_DIMM_DDR5

    def close(self) -> None:
        self._bus.close()

    def __enter__(self) -> "KingstonFuryRamController":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _sleep(self, mult: float = 1.0) -> None:
        if self._delay_s > 0:
            time.sleep(self._delay_s * mult)

    def _smbus_write(self, dimm_idx: int, reg: int, val: int) -> bool:
        addr = self.dimms[dimm_idx].address
        for attempt in range(1, 6):
            try:
                self._bus.write_byte_data(addr, reg, val & 0xFF)
                return True
            except OSError:
                self._sleep(3 * attempt)
        return False

    def _cached_write(self, dimm_idx: int, reg: int, val: int) -> bool:
        val &= 0xFF
        if self._reg_cache[dimm_idx].get(reg) == val:
            return False
        if self._smbus_write(dimm_idx, reg, val):
            self._reg_cache[dimm_idx][reg] = val
            return True
        return False

    def _send_begin(self) -> None:
        for idx in range(len(self.dimms)):
            self._smbus_write(idx, REG_APPLY, BEGIN_TRANSFER)
        self._sleep()

    def _send_apply(self) -> None:
        for idx in range(len(self.dimms)):
            self._smbus_write(idx, REG_APPLY, END_TRANSFER)
        self._sleep()

    def _send_preamble(self) -> None:
        self._send_begin()
        for idx in range(len(self.dimms)):
            self._smbus_write(idx, REG_INDEX, 0)
        self._sleep()
        self._send_apply()

    def _set_register_all(self, reg: int, val: int) -> None:
        wrote = False
        for idx in range(len(self.dimms)):
            if self._cached_write(idx, reg, val):
                wrote = True
        if wrote:
            self._sleep()

    def _set_register_per_dimm(self, reg: int, vals: Sequence[int]) -> None:
        wrote = False
        for idx, val in enumerate(vals):
            if self._cached_write(idx, reg, val):
                wrote = True
        if wrote:
            self._sleep()

    def _set_mode_colors(self, colors: Sequence[tuple[int, int, int]]) -> None:
        clamped = list(colors[:10])
        if not clamped:
            return
        self._set_register_all(REG_NUM_COLORS, len(clamped))
        for i, (r, g, b) in enumerate(clamped):
            self._set_register_all(REG_MODE_BASE_RED + i * 3, r)
            self._set_register_all(REG_MODE_BASE_GREEN + i * 3, g)
            self._set_register_all(REG_MODE_BASE_BLUE + i * 3, b)

    def invalidate_cache(self) -> None:
        for cache in self._reg_cache:
            cache.clear()

    def apply_mode(
        self,
        mode: str = "static",
        color: tuple[int, int, int] = (255, 0, 0),
        brightness_pct: int = 80,
        speed_pct: int = 50,
        direction_up: bool = True,
        colors: Sequence[tuple[int, int, int]] | None = None,
    ) -> None:
        """Apply a Kingston FURY DDR5 hardware lighting mode across all detected DIMMs."""
        mode_key = mode.lower().strip()
        if mode_key not in RAM_MODES:
            raise ValueError(
                f"Unsupported RAM mode {mode!r}. Choose from: {', '.join(sorted(RAM_MODES))}"
            )
        if mode_key == "off":
            brightness = 0
            rgb = (0, 0, 0)
            mode_val = RAM_MODES["static"]
        else:
            brightness = max(0, min(100, int(brightness_pct)))
            rgb = (
                max(0, min(255, int(color[0]))),
                max(0, min(255, int(color[1]))),
                max(0, min(255, int(color[2]))),
            )
            mode_val = RAM_MODES[mode_key]

        speed_clamped = max(0, min(100, int(speed_pct)))
        # OpenRGB Kingston FURY speed register is inverted (higher value = slower)
        inverted_speed_60 = round((100 - speed_clamped) * 60 / 100)
        direction_reg = DIR_BOTTOM_TO_TOP if direction_up else DIR_TOP_TO_BOTTOM

        self.invalidate_cache()
        self._send_preamble()
        self._send_begin()

        try:
            self._set_register_all(REG_MODE, mode_val & 0xFF)
            self._set_register_all(REG_NUM_SLOTS, min(len(self.dimms), 4))
            self._set_register_all(REG_BRIGHTNESS, brightness)

            if mode_key in ("static", "off"):
                self._set_mode_colors([rgb])

            elif mode_key == "rainbow":
                self._set_register_all(REG_DELAY, 0)
                self._set_register_all(REG_SPEED, inverted_speed_60)
                self._set_register_all(REG_DIRECTION, direction_reg)

            elif mode_key == "spectrum":
                self._set_register_all(REG_DELAY, 4)
                self._set_register_all(REG_SPEED, inverted_speed_60)
                self._set_register_all(REG_DIRECTION, direction_reg)

            elif mode_key == "breath":
                breath_colors = list(colors) if colors else [rgb]
                self._set_mode_colors(breath_colors)
                # Speed step in 10..60 (inverted)
                step = max(4, round((100 - speed_clamped) * 40 / 100) + 5)
                self._set_register_all(REG_SPEED, 0)
                self._set_register_all(REG_BREATH_MIN_TO_MID, step)
                self._set_register_all(REG_BREATH_MID_TO_MAX, step)
                self._set_register_all(REG_BREATH_MAX_TO_MID, step)
                self._set_register_all(REG_BREATH_MID_TO_MIN, step)
                self._set_register_all(REG_BREATH_MIN_HOLD, 10)
                self._set_register_all(REG_BREATH_MAX_BRIGHTNESS, brightness)
                self._set_register_all(REG_BREATH_MID_BRIGHTNESS, brightness // 2)
                self._set_register_all(REG_BREATH_MIN_BRIGHTNESS, 0)

            elif mode_key == "dynamic":
                dyn_colors = list(colors) if colors else [rgb, *DEFAULT_MULTI_COLORS[:4]]
                self._set_mode_colors(dyn_colors)
                hold = max(1, round((100 - speed_clamped) * 30 / 100) + 2)
                self._set_register_all(REG_SPEED, 0)
                self._set_register_all(REG_DYNAMIC_HOLD_A, hold)
                self._set_register_all(REG_DYNAMIC_HOLD_B, 1)
                self._set_register_all(REG_DYNAMIC_FADE_A, max(1, hold * 2))
                self._set_register_all(REG_DYNAMIC_FADE_B, 1)

            elif mode_key in ("flame", "twilight", "prism"):
                if mode_key == "prism":
                    self._set_register_all(REG_DELAY, 2)
                self._set_register_all(REG_SPEED, inverted_speed_60)
                self._set_register_all(REG_DIRECTION, direction_reg)

            elif mode_key in ("comet", "rain", "firework", "slide", "wind", "fury"):
                eff_colors = list(colors) if colors else [rgb]
                self._set_mode_colors(eff_colors)
                self._set_register_all(REG_BG_RED, 0)
                self._set_register_all(REG_BG_GREEN, 0)
                self._set_register_all(REG_BG_BLUE, 0)
                self._set_register_all(REG_DELAY, 0 if mode_key != "slide" else 3)
                self._set_register_all(REG_LENGTH, 7 if mode_key in ("comet", "firework") else 12)
                self._set_register_all(REG_SPEED, inverted_speed_60)
                self._set_register_all(REG_DIRECTION, direction_reg)

            elif mode_key == "direct":
                per_led = list(colors) if colors else [rgb] * self.led_count
                if len(per_led) < self.led_count:
                    per_led.extend([rgb] * (self.led_count - len(per_led)))
                for led_idx in range(FURY_LEDS_PER_DIMM_DDR5):
                    reds = [per_led[s * FURY_LEDS_PER_DIMM_DDR5 + led_idx][0] for s in range(len(self.dimms))]
                    greens = [per_led[s * FURY_LEDS_PER_DIMM_DDR5 + led_idx][1] for s in range(len(self.dimms))]
                    blues = [per_led[s * FURY_LEDS_PER_DIMM_DDR5 + led_idx][2] for s in range(len(self.dimms))]
                    self._set_register_per_dimm(REG_LED_BASE_RED + 3 * led_idx, reds)
                    self._set_register_per_dimm(REG_LED_BASE_BLUE + 3 * led_idx, blues)
                    self._set_register_per_dimm(REG_LED_BASE_GREEN + 3 * led_idx, greens)
        finally:
            self._send_apply()

    def probe_summary(self) -> dict:
        return {
            "bus": self.bus_path,
            "adapter": self.adapter_name,
            "dimms": [
                {
                    "slot": d.slot,
                    "address": f"0x{d.address:02x}",
                    "model_code": f"0x{d.model_code:02x}",
                    "model_name": d.model_name,
                    "leds": FURY_LEDS_PER_DIMM_DDR5,
                }
                for d in self.dimms
            ],
        }


def probe_fury_dimms_on_backend(
    backend: SmbusBackend, delay_s: float = FURY_DELAY_S
) -> list[DetectedFuryDimm]:
    """Safely probe addresses 0x60-0x67 on a verified motherboard SMBus backend."""
    detected: list[DetectedFuryDimm] = []
    expected_sig = b"FURY"

    for slot in range(8):
        addr = FURY_BASE_ADDR_DDR5 + slot
        try:
            backend.write_byte_data(addr, REG_APPLY, BEGIN_TRANSFER)
        except OSError as exc:
            # ENXIO / EREMOTEIO / EBUSY means no unclaimed device at this slot
            if exc.errno in (errno.ENXIO, errno.EREMOTEIO, errno.EBUSY, errno.EIO):
                continue
            continue

        if delay_s > 0:
            time.sleep(delay_s)

        sig_ok = True
        model_code = -1
        try:
            for i in range(1, 5):
                word = -1
                for _ in range(3):
                    try:
                        word = backend.read_word_data(addr, i)
                    except OSError:
                        word = -1
                    if delay_s > 0:
                        time.sleep(delay_s)
                    if 0 <= word < 0xFFFF:
                        break
                if word < 0 or word == 0xFFFF or ((word >> 8) & 0xFF) != expected_sig[i - 1]:
                    sig_ok = False
                    break

            if sig_ok:
                try:
                    word = backend.read_word_data(addr, REG_MODEL)
                    if delay_s > 0:
                        time.sleep(delay_s)
                    if 0 <= word < 0xFFFF:
                        model_code = (word >> 8) & 0xFF
                except OSError:
                    model_code = -1
        finally:
            try:
                backend.write_byte_data(addr, REG_APPLY, END_TRANSFER)
                if delay_s > 0:
                    time.sleep(delay_s)
            except OSError:
                pass

        if sig_ok and model_code in FURY_MODELS_DDR5:
            detected.append(
                DetectedFuryDimm(
                    slot=slot,
                    address=addr,
                    model_code=model_code,
                    model_name=FURY_MODELS_DDR5[model_code],
                )
            )

    return detected


def open_kingston_fury_ram() -> KingstonFuryRamController:
    """Discover and open Kingston FURY DDR5 RGB RAM on the motherboard SMBus."""
    diag = diagnose_smbus()
    if not diag["adapters"]:
        raise SmbusUnavailableError(diag["hint"] or "No motherboard SMBus adapter found.")
    if not diag["accessible_adapters"]:
        raise SmbusPermissionError(diag["hint"] or "No permission to access /dev/i2c-*.")

    for entry in diag["accessible_adapters"]:
        bus = LinuxI2cSmbus(entry["bus"], entry["name"])
        dimms = probe_fury_dimms_on_backend(bus)
        if dimms:
            return KingstonFuryRamController(bus, dimms)
        bus.close()

    raise RamRgbError(
        "Motherboard SMBus was scanned (0x60-0x67), but no Kingston FURY DDR5 RGB "
        "modules responded with a valid FURY signature."
    )
