"""Nuvoton 0416:5020 USB HID LampArray driver for HP OMEN desktops.

Supports HP OMEN MAX 45L (GT23-0xxx) and OMEN 35L (GT16) internal Nuvoton
"LED Lighting" controller (VID 0x0416, PID 0x5020).

Safety invariants:
  - Strictly validates USB identity (Manufacturer="Nuvoton", Product="LED Lighting")
    and exact 7-interface HID topology to avoid false matches (e.g. ViewSonic XG270QG).
  - Never detaches usbhid from Interface 0 and never writes to Interface 0's
    interrupt OUT endpoint or vendor/firmware reports.
  - Only claims unbound feature-only HID LampArray interfaces (1 through 6)
    and only issues standard USB HID Lighting & Illumination (Usage Page 0x59)
    Feature GET_REPORT / SET_REPORT control transfers.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import dataclasses
import struct
import time
from typing import Iterable, Sequence

VENDOR_ID = 0x0416
PRODUCT_ID = 0x5020
EXPECTED_MANUFACTURER = "Nuvoton"
EXPECTED_PRODUCT = "LED Lighting"
LAMPARRAY_INTERFACES = (1, 2, 3, 4, 5, 6)

# USB / HID constants
LIBUSB_ENDPOINT_IN = 0x80
LIBUSB_ENDPOINT_OUT = 0x00
LIBUSB_REQUEST_TYPE_STANDARD = 0x00 << 5
LIBUSB_REQUEST_TYPE_CLASS = 0x01 << 5
LIBUSB_RECIPIENT_INTERFACE = 0x01
LIBUSB_TRANSFER_TYPE_INTERRUPT = 0x03

LIBUSB_REQUEST_GET_DESCRIPTOR = 0x06
HID_DT_REPORT = 0x22
HID_REQUEST_GET_REPORT = 0x01
HID_REQUEST_SET_REPORT = 0x09
HID_REPORT_TYPE_FEATURE = 0x03

# Standard LampArray flags
LAMP_UPDATE_FLAG_NONE = 0x00
LAMP_UPDATE_FLAG_COMPLETE = 0x01
MULTI_UPDATE_MAX_LAMPS = 8

# LampArrayKind values from HID Usage Table 0x59
LAMP_ARRAY_KINDS = {
    1: "Keyboard",
    2: "Mouse",
    3: "GameController",
    4: "Peripheral",
    5: "Scene",
    6: "Notification",
    7: "Chassis",
    8: "Wearable",
    9: "Furniture",
    10: "Art",
}


class LampArrayError(RuntimeError):
    """Base error for Nuvoton LampArray operations."""


class PermissionDeniedError(LampArrayError):
    """Raised when USB access is denied (udev rule missing or root needed)."""


class DeviceNotFoundError(LampArrayError):
    """Raised when the validated Nuvoton 0416:5020 controller is not found."""


# --- ctypes libusb-1.0 bindings ---

class _libusb_context(ctypes.Structure):
    pass


class _libusb_device(ctypes.Structure):
    pass


class _libusb_device_handle(ctypes.Structure):
    pass


class _libusb_device_descriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bcdUSB", ctypes.c_uint16),
        ("bDeviceClass", ctypes.c_uint8),
        ("bDeviceSubClass", ctypes.c_uint8),
        ("bDeviceProtocol", ctypes.c_uint8),
        ("bMaxPacketSize0", ctypes.c_uint8),
        ("idVendor", ctypes.c_uint16),
        ("idProduct", ctypes.c_uint16),
        ("bcdDevice", ctypes.c_uint16),
        ("iManufacturer", ctypes.c_uint8),
        ("iProduct", ctypes.c_uint8),
        ("iSerialNumber", ctypes.c_uint8),
        ("bNumConfigurations", ctypes.c_uint8),
    ]


class _libusb_endpoint_descriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bEndpointAddress", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("wMaxPacketSize", ctypes.c_uint16),
        ("bInterval", ctypes.c_uint8),
        ("bRefresh", ctypes.c_uint8),
        ("bSynchAddress", ctypes.c_uint8),
        ("extra", ctypes.POINTER(ctypes.c_ubyte)),
        ("extra_length", ctypes.c_int),
    ]


class _libusb_interface_descriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("bInterfaceNumber", ctypes.c_uint8),
        ("bAlternateSetting", ctypes.c_uint8),
        ("bNumEndpoints", ctypes.c_uint8),
        ("bInterfaceClass", ctypes.c_uint8),
        ("bInterfaceSubClass", ctypes.c_uint8),
        ("bInterfaceProtocol", ctypes.c_uint8),
        ("iInterface", ctypes.c_uint8),
        ("endpoint", ctypes.POINTER(_libusb_endpoint_descriptor)),
        ("extra", ctypes.POINTER(ctypes.c_ubyte)),
        ("extra_length", ctypes.c_int),
    ]


class _libusb_interface(ctypes.Structure):
    _fields_ = [
        ("altsetting", ctypes.POINTER(_libusb_interface_descriptor)),
        ("num_altsetting", ctypes.c_int),
    ]


class _libusb_config_descriptor(ctypes.Structure):
    _fields_ = [
        ("bLength", ctypes.c_uint8),
        ("bDescriptorType", ctypes.c_uint8),
        ("wTotalLength", ctypes.c_uint16),
        ("bNumInterfaces", ctypes.c_uint8),
        ("bConfigurationValue", ctypes.c_uint8),
        ("iConfiguration", ctypes.c_uint8),
        ("bmAttributes", ctypes.c_uint8),
        ("MaxPower", ctypes.c_uint8),
        ("interface", ctypes.POINTER(_libusb_interface)),
        ("extra", ctypes.POINTER(ctypes.c_ubyte)),
        ("extra_length", ctypes.c_int),
    ]


_ContextPtr = ctypes.POINTER(_libusb_context)
_DevicePtr = ctypes.POINTER(_libusb_device)
_HandlePtr = ctypes.POINTER(_libusb_device_handle)

LIBUSB_ERROR_ACCESS = -3


def _load_libusb() -> ctypes.CDLL:
    path = ctypes.util.find_library("usb-1.0")
    if not path:
        for fallback in (
            "libusb-1.0.so.0",
            "/usr/lib/x86_64-linux-gnu/libusb-1.0.so.0",
            "/lib/x86_64-linux-gnu/libusb-1.0.so.0",
        ):
            try:
                lib = ctypes.CDLL(fallback)
                break
            except OSError:
                continue
        else:
            raise LampArrayError(
                "libusb-1.0 runtime library not found. Install libusb-1.0-0."
            )
    else:
        lib = ctypes.CDLL(path)

    lib.libusb_init.argtypes = [ctypes.POINTER(_ContextPtr)]
    lib.libusb_init.restype = ctypes.c_int
    lib.libusb_exit.argtypes = [_ContextPtr]
    lib.libusb_get_device_list.argtypes = [
        _ContextPtr,
        ctypes.POINTER(ctypes.POINTER(_DevicePtr)),
    ]
    lib.libusb_get_device_list.restype = ctypes.c_ssize_t
    lib.libusb_free_device_list.argtypes = [
        ctypes.POINTER(_DevicePtr),
        ctypes.c_int,
    ]
    lib.libusb_get_device_descriptor.argtypes = [
        _DevicePtr,
        ctypes.POINTER(_libusb_device_descriptor),
    ]
    lib.libusb_get_device_descriptor.restype = ctypes.c_int
    lib.libusb_get_bus_number.argtypes = [_DevicePtr]
    lib.libusb_get_bus_number.restype = ctypes.c_uint8
    lib.libusb_get_device_address.argtypes = [_DevicePtr]
    lib.libusb_get_device_address.restype = ctypes.c_uint8
    lib.libusb_open.argtypes = [_DevicePtr, ctypes.POINTER(_HandlePtr)]
    lib.libusb_open.restype = ctypes.c_int
    lib.libusb_close.argtypes = [_HandlePtr]
    lib.libusb_get_string_descriptor_ascii.argtypes = [
        _HandlePtr,
        ctypes.c_uint8,
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.c_int,
    ]
    lib.libusb_get_string_descriptor_ascii.restype = ctypes.c_int
    lib.libusb_get_active_config_descriptor.argtypes = [
        _DevicePtr,
        ctypes.POINTER(ctypes.POINTER(_libusb_config_descriptor)),
    ]
    lib.libusb_get_active_config_descriptor.restype = ctypes.c_int
    lib.libusb_free_config_descriptor.argtypes = [
        ctypes.POINTER(_libusb_config_descriptor)
    ]
    lib.libusb_claim_interface.argtypes = [_HandlePtr, ctypes.c_int]
    lib.libusb_claim_interface.restype = ctypes.c_int
    lib.libusb_release_interface.argtypes = [_HandlePtr, ctypes.c_int]
    lib.libusb_release_interface.restype = ctypes.c_int
    lib.libusb_control_transfer.argtypes = [
        _HandlePtr,
        ctypes.c_uint8,
        ctypes.c_uint8,
        ctypes.c_uint16,
        ctypes.c_uint16,
        ctypes.POINTER(ctypes.c_ubyte),
        ctypes.c_uint16,
        ctypes.c_uint,
    ]
    lib.libusb_control_transfer.restype = ctypes.c_int
    lib.libusb_error_name.argtypes = [ctypes.c_int]
    lib.libusb_error_name.restype = ctypes.c_char_p
    return lib


# --- Pure-Python HID Report Descriptor Parser & Packet Builders ---

@dataclasses.dataclass(frozen=True)
class HidItem:
    item_type: int
    tag: int
    value: int
    raw: bytes


@dataclasses.dataclass(frozen=True)
class LampArrayZoneInfo:
    interface: int
    base_report_id: int
    lamp_count: int
    bounding_box_width_um: int
    bounding_box_height_um: int
    bounding_box_depth_um: int
    lamp_array_kind: int
    min_update_interval_us: int

    @property
    def kind_name(self) -> str:
        return LAMP_ARRAY_KINDS.get(self.lamp_array_kind, f"Unknown({self.lamp_array_kind})")

    @property
    def min_update_interval_s(self) -> float:
        return max(self.min_update_interval_us / 1_000_000.0, 0.005)


def hid_report_descriptor_length(extra: bytes) -> int | None:
    """Extract wDescriptorLength for the Report descriptor from HID class descriptor."""
    offset = 0
    while offset + 2 <= len(extra):
        length = extra[offset]
        if length < 2 or offset + length > len(extra):
            break
        desc = extra[offset : offset + length]
        if desc[1] == 0x21 and length >= 9:
            num_descs = desc[5]
            entry = 6
            for _ in range(num_descs):
                if entry + 3 > len(desc):
                    break
                if desc[entry] == HID_DT_REPORT:
                    return int.from_bytes(desc[entry + 1 : entry + 3], "little")
                entry += 3
        offset += length
    return None


def parse_hid_items(descriptor: bytes) -> Iterable[HidItem]:
    """Parse HID report descriptor into short/long items."""
    offset = 0
    while offset < len(descriptor):
        prefix = descriptor[offset]
        if prefix == 0xFE:
            if offset + 3 > len(descriptor):
                raise ValueError("truncated HID long item")
            size = descriptor[offset + 1]
            if offset + 3 + size > len(descriptor):
                raise ValueError("truncated HID long item payload")
            raw = descriptor[offset : offset + 3 + size]
            yield HidItem(3, descriptor[offset + 2], 0, raw)
            offset += len(raw)
            continue
        size_code = prefix & 0x03
        size = 4 if size_code == 3 else size_code
        if offset + 1 + size > len(descriptor):
            raise ValueError("truncated HID short item")
        raw = descriptor[offset : offset + 1 + size]
        value = int.from_bytes(raw[1:], "little", signed=False) if size else 0
        yield HidItem((prefix >> 2) & 0x03, (prefix >> 4) & 0x0F, value, raw)
        offset += len(raw)


def feature_report_lengths(descriptor: bytes) -> dict[int, int]:
    """Compute byte lengths (including report ID byte) for all HID Feature reports."""
    report_id = 0
    report_size = 0
    report_count = 0
    stack: list[tuple[int, int, int]] = []
    bits: dict[int, int] = {}
    for item in parse_hid_items(descriptor):
        if item.item_type == 1:  # Global
            if item.tag == 7:
                report_size = item.value
            elif item.tag == 8:
                report_id = item.value
            elif item.tag == 9:
                report_count = item.value
            elif item.tag == 10:
                stack.append((report_id, report_size, report_count))
            elif item.tag == 11 and stack:
                report_id, report_size, report_count = stack.pop()
        elif item.item_type == 0 and item.tag == 11:  # Main: Feature
            bits[report_id] = bits.get(report_id, 0) + report_size * report_count
    return {
        rid: (bit_count + 7) // 8 + (1 if rid else 0)
        for rid, bit_count in bits.items()
    }


def detect_lamparray_base_report_id(descriptor: bytes) -> int:
    """Validate a HID LampArray report descriptor and return its base report ID.

    A standard Microsoft HID LampArray descriptor starts with:
      05 59  Usage Page (Lighting and Illumination)
      09 01  Usage (LampArray)
      A1 01  Collection (Application)
    and defines 6 consecutive Feature reports with exact lengths:
      base + 0 : 23 bytes (LampArrayAttributesReport)
      base + 1 :  3 bytes (LampAttributesRequestReport)
      base + 2 : 29 bytes (LampAttributesResponseReport)
      base + 3 : 51 bytes (LampMultiUpdateReport)
      base + 4 : 10 bytes (LampRangeUpdateReport)
      base + 5 :  2 bytes (LampArrayControlReport)
    """
    if not descriptor.startswith(b"\x05\x59\x09\x01\xa1\x01"):
        raise LampArrayError(
            "HID descriptor does not begin with UsagePage(0x59)/LampArray/Application"
        )
    lengths = feature_report_lengths(descriptor)
    if len(lengths) != 6:
        raise LampArrayError(
            f"Expected 6 LampArray feature reports, found {lengths}"
        )
    base_id = min(lengths)
    expected = {
        base_id: 23,
        base_id + 1: 3,
        base_id + 2: 29,
        base_id + 3: 51,
        base_id + 4: 10,
        base_id + 5: 2,
    }
    if lengths != expected:
        raise LampArrayError(
            f"Unexpected LampArray feature report lengths: {lengths} != {expected}"
        )
    return base_id


def parse_array_attributes(report: bytes, report_id: int) -> dict[str, int]:
    """Decode a 23-byte LampArrayAttributesReport."""
    if len(report) != 23 or report[0] != report_id:
        raise LampArrayError(
            f"Invalid LampArrayAttributesReport (expected id={report_id}, len=23, "
            f"got id={report[0] if report else None}, len={len(report)})"
        )
    fields = struct.unpack_from("<HIIIII", report, 1)
    return {
        "lamp_count": fields[0],
        "bounding_box_width_um": fields[1],
        "bounding_box_height_um": fields[2],
        "bounding_box_depth_um": fields[3],
        "lamp_array_kind": fields[4],
        "min_update_interval_us": fields[5],
    }


def build_array_control_report(base_report_id: int, autonomous_mode: bool) -> bytes:
    """Build 2-byte LampArrayControlReport (base + 5)."""
    return bytes((base_report_id + 5, 1 if autonomous_mode else 0))


def build_range_update_report(
    base_report_id: int,
    start_lamp: int,
    end_lamp: int,
    red: int,
    green: int,
    blue: int,
    intensity: int,
    complete: bool = True,
) -> bytes:
    """Build 10-byte LampRangeUpdateReport (base + 4)."""
    if not (0 <= start_lamp <= end_lamp <= 0xFFFF):
        raise ValueError(f"Invalid lamp range: {start_lamp}..{end_lamp}")
    for ch in (red, green, blue, intensity):
        if not (0 <= ch <= 255):
            raise ValueError(f"RGBI channel out of 0..255 range: {ch}")
    flags = LAMP_UPDATE_FLAG_COMPLETE if complete else LAMP_UPDATE_FLAG_NONE
    return struct.pack(
        "<BBHHBBBB",
        base_report_id + 4,
        flags,
        start_lamp,
        end_lamp,
        red,
        green,
        blue,
        intensity,
    )


def build_multi_update_reports(
    base_report_id: int,
    lamp_colors: Sequence[tuple[int, int, int, int, int]],
) -> list[bytes]:
    """Build one or more 51-byte LampMultiUpdateReport packets (base + 3).

    Each item in lamp_colors is (lamp_id, r, g, b, intensity).
    Automatically chunks into groups of up to 8 lamps and sets
    LampUpdateComplete (0x01) on the final packet only.
    """
    if not lamp_colors:
        return []
    reports: list[bytes] = []
    total = len(lamp_colors)
    for offset in range(0, total, MULTI_UPDATE_MAX_LAMPS):
        chunk = lamp_colors[offset : offset + MULTI_UPDATE_MAX_LAMPS]
        is_last = (offset + MULTI_UPDATE_MAX_LAMPS) >= total
        count = len(chunk)
        flags = LAMP_UPDATE_FLAG_COMPLETE if is_last else LAMP_UPDATE_FLAG_NONE

        ids = [0] * MULTI_UPDATE_MAX_LAMPS
        rgba_bytes = bytearray(MULTI_UPDATE_MAX_LAMPS * 4)
        for idx, (lamp_id, r, g, b, intensity) in enumerate(chunk):
            if not (0 <= lamp_id <= 0xFFFF):
                raise ValueError(f"Invalid lamp_id: {lamp_id}")
            for ch in (r, g, b, intensity):
                if not (0 <= ch <= 255):
                    raise ValueError(f"RGBI channel out of range: {ch}")
            ids[idx] = lamp_id
            base = idx * 4
            rgba_bytes[base] = r
            rgba_bytes[base + 1] = g
            rgba_bytes[base + 2] = b
            rgba_bytes[base + 3] = intensity

        pkt = struct.pack(
            "<BBB8H",
            base_report_id + 3,
            count,
            flags,
            *ids,
        ) + bytes(rgba_bytes)
        assert len(pkt) == 51
        reports.append(pkt)
    return reports


def validate_topology_from_interfaces(
    interfaces: Sequence[dict],
) -> list[str]:
    """Validate the 7-interface topology of the Nuvoton 0416:5020 OMEN controller."""
    errors: list[str] = []
    if len(interfaces) != 7:
        return [f"Expected 7 HID interfaces, found {len(interfaces)}"]
    for number, info in enumerate(interfaces):
        if info["number"] != number:
            errors.append(f"Interface slot {number} reports number {info['number']}")
        if (info["class"], info["subclass"], info["protocol"]) != (3, 0, 0):
            errors.append(
                f"Interface {number} class/subclass/protocol is "
                f"{info['class']}/{info['subclass']}/{info['protocol']}, expected 3/0/0"
            )
        endpoints = info["endpoints"]
        if number == 0:
            ep_set = {
                (ep["address"], ep["max_packet_size"])
                for ep in endpoints
                if (ep["attributes"] & 0x03) == LIBUSB_TRANSFER_TYPE_INTERRUPT
            }
            if len(endpoints) != 2 or ep_set != {(0x81, 64), (0x02, 64)}:
                errors.append(f"Interface 0 unexpected endpoints: {endpoints!r}")
        else:
            if endpoints:
                errors.append(
                    f"Interface {number} expected 0 endpoints, found {endpoints!r}"
                )
            if info["report_descriptor_length"] != 327:
                errors.append(
                    f"Interface {number} report descriptor length is "
                    f"{info['report_descriptor_length']}, expected 327"
                )
    return errors


# --- Hardware Controller Class ---

class NuvotonLampArrayController:
    """Context-managed controller for HP OMEN Nuvoton 0416:5020 LED Lighting."""

    def __init__(self) -> None:
        self._lib = _load_libusb()
        self._ctx = _ContextPtr()
        self._handle: _HandlePtr | None = None
        self._claimed: set[int] = set()
        self.bus: int = 0
        self.address: int = 0
        self.manufacturer: str = ""
        self.product: str = ""
        self.serial: str = ""
        self.zones: dict[int, LampArrayZoneInfo] = {}
        self._autonomous_disabled: set[int] = set()
        self._last_update_ts: dict[int, float] = {}

    def _check(self, code: int, op: str) -> int:
        if code < 0:
            raw = self._lib.libusb_error_name(code)
            name = raw.decode("ascii", "replace") if raw else f"error {code}"
            if code == LIBUSB_ERROR_ACCESS:
                raise PermissionDeniedError(
                    f"{op}: {name} (install udev rule 99-omen-max-45l-rgb.rules or run with sudo)"
                )
            raise LampArrayError(f"{op}: {name} ({code})")
        return code

    def _get_string(self, handle: _HandlePtr, index: int) -> str:
        if not index:
            return ""
        buf = (ctypes.c_ubyte * 256)()
        rc = self._lib.libusb_get_string_descriptor_ascii(handle, index, buf, len(buf))
        self._check(rc, f"read string descriptor {index}")
        return bytes(buf[:rc]).decode("utf-8", "replace")

    def _control_in(
        self,
        req_type: int,
        request: int,
        value: int,
        index: int,
        length: int,
        op: str,
    ) -> bytes:
        assert self._handle is not None
        buf = (ctypes.c_ubyte * length)()
        rc = self._lib.libusb_control_transfer(
            self._handle,
            req_type | LIBUSB_ENDPOINT_IN,
            request,
            value,
            index,
            buf,
            length,
            2000,
        )
        self._check(rc, op)
        return bytes(buf[:rc])

    def _set_feature_report(self, interface: int, report_id: int, report: bytes) -> None:
        assert self._handle is not None
        if interface not in LAMPARRAY_INTERFACES:
            raise ValueError(f"Refusing to write outside LampArray interfaces 1-6: {interface}")
        if not report or report[0] != report_id:
            raise ValueError("Feature report must begin with report_id")
        buf = (ctypes.c_ubyte * len(report)).from_buffer_copy(report)
        rc = self._lib.libusb_control_transfer(
            self._handle,
            LIBUSB_ENDPOINT_OUT | LIBUSB_REQUEST_TYPE_CLASS | LIBUSB_RECIPIENT_INTERFACE,
            HID_REQUEST_SET_REPORT,
            (HID_REPORT_TYPE_FEATURE << 8) | report_id,
            interface,
            buf,
            len(report),
            2000,
        )
        self._check(rc, f"SET_REPORT(feature {report_id}) on interface {interface}")
        if rc != len(report):
            raise LampArrayError(
                f"Short SET_REPORT on interface {interface}: {rc}/{len(report)} bytes"
            )

    def _get_feature_report(self, interface: int, report_id: int, length: int) -> bytes:
        return self._control_in(
            LIBUSB_REQUEST_TYPE_CLASS | LIBUSB_RECIPIENT_INTERFACE,
            HID_REQUEST_GET_REPORT,
            (HID_REPORT_TYPE_FEATURE << 8) | report_id,
            interface,
            length,
            f"GET_REPORT(feature {report_id}) on interface {interface}",
        )

    def _get_report_descriptor(self, interface: int, length: int) -> bytes:
        return self._control_in(
            LIBUSB_REQUEST_TYPE_STANDARD | LIBUSB_RECIPIENT_INTERFACE,
            LIBUSB_REQUEST_GET_DESCRIPTOR,
            HID_DT_REPORT << 8,
            interface,
            length,
            f"GET_DESCRIPTOR(report) on interface {interface}",
        )

    def open(self) -> None:
        """Locate, strictly validate, open, and query the Nuvoton 0416:5020 controller."""
        self._check(self._lib.libusb_init(ctypes.byref(self._ctx)), "libusb_init")
        dev_list = ctypes.POINTER(_DevicePtr)()
        count = self._lib.libusb_get_device_list(self._ctx, ctypes.byref(dev_list))
        if count < 0:
            self._lib.libusb_exit(self._ctx)
            self._ctx = _ContextPtr()
            self._check(int(count), "libusb_get_device_list")

        found_error: Exception | None = None
        try:
            for idx in range(count):
                dev = dev_list[idx]
                desc = _libusb_device_descriptor()
                if self._lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) < 0:
                    continue
                if desc.idVendor != VENDOR_ID or desc.idProduct != PRODUCT_ID:
                    continue

                # Validate USB interface topology before opening/claiming
                cfg_ptr = ctypes.POINTER(_libusb_config_descriptor)()
                if (
                    self._lib.libusb_get_active_config_descriptor(
                        dev, ctypes.byref(cfg_ptr)
                    )
                    < 0
                ):
                    continue
                try:
                    cfg = cfg_ptr.contents
                    ifaces_info = []
                    for i in range(cfg.bNumInterfaces):
                        iface = cfg.interface[i]
                        if iface.num_altsetting < 1:
                            continue
                        alt = iface.altsetting[0]
                        eps = []
                        for ep_i in range(alt.bNumEndpoints):
                            ep = alt.endpoint[ep_i]
                            eps.append(
                                {
                                    "address": ep.bEndpointAddress,
                                    "attributes": ep.bmAttributes,
                                    "max_packet_size": ep.wMaxPacketSize,
                                    "interval": ep.bInterval,
                                }
                            )
                        extra = (
                            ctypes.string_at(alt.extra, alt.extra_length)
                            if alt.extra and alt.extra_length > 0
                            else b""
                        )
                        ifaces_info.append(
                            {
                                "number": alt.bInterfaceNumber,
                                "class": alt.bInterfaceClass,
                                "subclass": alt.bInterfaceSubClass,
                                "protocol": alt.bInterfaceProtocol,
                                "endpoints": eps,
                                "report_descriptor_length": hid_report_descriptor_length(
                                    extra
                                ),
                            }
                        )
                finally:
                    self._lib.libusb_free_config_descriptor(cfg_ptr)

                topo_errors = validate_topology_from_interfaces(ifaces_info)
                if topo_errors:
                    found_error = LampArrayError(
                        f"Skipping 0416:5020 device with non-OMEN topology: {'; '.join(topo_errors)}"
                    )
                    continue

                handle = _HandlePtr()
                rc = self._lib.libusb_open(dev, ctypes.byref(handle))
                if rc < 0:
                    try:
                        self._check(rc, "libusb_open(0416:5020)")
                    except Exception as exc:
                        found_error = exc
                        continue

                try:
                    mfr = self._get_string(handle, desc.iManufacturer)
                    prod = self._get_string(handle, desc.iProduct)
                    serial = self._get_string(handle, desc.iSerialNumber)
                    if mfr != EXPECTED_MANUFACTURER or prod != EXPECTED_PRODUCT:
                        self._lib.libusb_close(handle)
                        found_error = LampArrayError(
                            f"Skipping 0416:5020 with strings Mfr={mfr!r}, Product={prod!r}"
                        )
                        continue

                    self._handle = handle
                    self.bus = int(self._lib.libusb_get_bus_number(dev))
                    self.address = int(self._lib.libusb_get_device_address(dev))
                    self.manufacturer = mfr
                    self.product = prod
                    self.serial = serial

                    # Claim only unbound LampArray interfaces 1-6 and discover attributes
                    for iface_num in LAMPARRAY_INTERFACES:
                        self._check(
                            self._lib.libusb_claim_interface(self._handle, iface_num),
                            f"libusb_claim_interface({iface_num})",
                        )
                        self._claimed.add(iface_num)
                        rdesc = self._get_report_descriptor(iface_num, 327)
                        base_id = detect_lamparray_base_report_id(rdesc)
                        attrs_raw = self._get_feature_report(iface_num, base_id, 23)
                        attrs = parse_array_attributes(attrs_raw, base_id)
                        self.zones[iface_num] = LampArrayZoneInfo(
                            interface=iface_num,
                            base_report_id=base_id,
                            lamp_count=attrs["lamp_count"],
                            bounding_box_width_um=attrs["bounding_box_width_um"],
                            bounding_box_height_um=attrs["bounding_box_height_um"],
                            bounding_box_depth_um=attrs["bounding_box_depth_um"],
                            lamp_array_kind=attrs["lamp_array_kind"],
                            min_update_interval_us=attrs["min_update_interval_us"],
                        )
                    return
                except Exception:
                    self.close()
                    raise

            # If we exited the loop without returning
            self._lib.libusb_exit(self._ctx)
            self._ctx = _ContextPtr()
            if found_error is not None:
                raise found_error
            raise DeviceNotFoundError(
                "HP OMEN Nuvoton LED Lighting controller (0416:5020) not found."
            )
        finally:
            self._lib.libusb_free_device_list(dev_list, 1)

    def close(self) -> None:
        if self._handle is not None:
            for iface_num in sorted(self._claimed):
                try:
                    self._lib.libusb_release_interface(self._handle, iface_num)
                except Exception:
                    pass
            self._claimed.clear()
            self._lib.libusb_close(self._handle)
            self._handle = None
        if self._ctx:
            self._lib.libusb_exit(self._ctx)
            self._ctx = _ContextPtr()
        self._autonomous_disabled.clear()

    def __enter__(self) -> "NuvotonLampArrayController":
        self.open()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def _respect_interval(self, interface: int) -> None:
        zone = self.zones[interface]
        last = self._last_update_ts.get(interface)
        if last is not None:
            remaining = zone.min_update_interval_s - (time.monotonic() - last)
            if remaining > 0:
                time.sleep(remaining)

    def set_autonomous_mode(self, interface: int, enabled: bool) -> None:
        """Toggle firmware AutonomousMode on a LampArray interface (1..6)."""
        zone = self.zones[interface]
        report = build_array_control_report(zone.base_report_id, enabled)
        self._set_feature_report(interface, report[0], report)
        self._last_update_ts[interface] = time.monotonic()
        if enabled:
            self._autonomous_disabled.discard(interface)
        else:
            self._autonomous_disabled.add(interface)

    def ensure_host_control(self, interface: int) -> None:
        """Disable AutonomousMode on interface if not already disabled in this session."""
        if interface not in self._autonomous_disabled:
            self.set_autonomous_mode(interface, False)

    def set_zone_solid(
        self,
        interface: int,
        red: int,
        green: int,
        blue: int,
        brightness_pct: int = 100,
    ) -> None:
        """Set all LEDs on a LampArray interface (1..6) to a solid color."""
        zone = self.zones[interface]
        intensity = max(0, min(255, round(brightness_pct * 255 / 100)))
        self.ensure_host_control(interface)
        self._respect_interval(interface)
        report = build_range_update_report(
            zone.base_report_id,
            0,
            zone.lamp_count - 1,
            red,
            green,
            blue,
            intensity,
            complete=True,
        )
        self._set_feature_report(interface, report[0], report)
        self._last_update_ts[interface] = time.monotonic()

    def set_zone_leds(
        self,
        interface: int,
        colors: Sequence[tuple[int, int, int]],
        brightness_pct: int = 100,
    ) -> None:
        """Set per-LED RGB colors on a LampArray interface using LampMultiUpdateReport."""
        zone = self.zones[interface]
        intensity = max(0, min(255, round(brightness_pct * 255 / 100)))
        count = min(len(colors), zone.lamp_count)
        if count <= 0:
            return
        self.ensure_host_control(interface)
        self._respect_interval(interface)
        entries = [
            (idx, colors[idx][0], colors[idx][1], colors[idx][2], intensity)
            for idx in range(count)
        ]
        packets = build_multi_update_reports(zone.base_report_id, entries)
        for pkt in packets:
            self._set_feature_report(interface, pkt[0], pkt)
        self._last_update_ts[interface] = time.monotonic()

    def set_all_solid(
        self,
        red: int,
        green: int,
        blue: int,
        brightness_pct: int = 100,
        interfaces: Sequence[int] | None = None,
    ) -> None:
        """Set solid color across selected interfaces (defaults to all 1..6)."""
        targets = tuple(interfaces) if interfaces is not None else LAMPARRAY_INTERFACES
        for iface in targets:
            if iface in self.zones:
                self.set_zone_solid(iface, red, green, blue, brightness_pct)

    def set_all_off(self, interfaces: Sequence[int] | None = None) -> None:
        self.set_all_solid(0, 0, 0, 0, interfaces=interfaces)

    def restore_all_autonomous(self, interfaces: Sequence[int] | None = None) -> None:
        targets = tuple(interfaces) if interfaces is not None else LAMPARRAY_INTERFACES
        for iface in targets:
            if iface in self.zones:
                self.set_autonomous_mode(iface, True)

    def probe_summary(self) -> dict:
        return {
            "bus": self.bus,
            "address": self.address,
            "vid": f"{VENDOR_ID:04x}",
            "pid": f"{PRODUCT_ID:04x}",
            "manufacturer": self.manufacturer,
            "product": self.product,
            "serial": self.serial,
            "zones": [
                {
                    "interface": z.interface,
                    "base_report_id": z.base_report_id,
                    "lamp_count": z.lamp_count,
                    "kind": z.kind_name,
                    "min_update_interval_us": z.min_update_interval_us,
                }
                for z in self.zones.values()
            ],
        }
