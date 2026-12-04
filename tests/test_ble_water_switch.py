"""The low-water switch report, RD_ErrorLackOfWater (40522).

The machine sends it on every change of its low-water switch, in both
directions, and once on connect. Its little-endian uint32 value is the switch:
1 while there is water, 0 once it runs low. Both fixtures are real
notifications from one recipe brew on V12.0D.500.
"""
from __future__ import annotations

import struct

import pytest

from xbloom import ble

WATER_OK = bytes.fromhex("5802074a9e10000000c101000000d77b")
WATER_LOW = bytes.fromhex("5802074a9e10000000c1000000006c67")


def _notification(code: int, payload: bytes) -> bytes:
    body = b"\x58\x02\x07" + struct.pack("<HI", code, 12 + len(payload)) + b"\xc1" + payload
    return body + struct.pack("<H", ble._crc16(body))


def test_water_ok_is_reported_as_enough_water():
    decoded = ble.decode_notification(WATER_OK)
    assert decoded["cmd"] == ble.NOTIFY_LACK_OF_WATER == 40522
    assert decoded["water_enough"] == 1


def test_water_low_is_reported_as_not_enough_water():
    decoded = ble.decode_notification(WATER_LOW)
    assert decoded["cmd"] == ble.NOTIFY_LACK_OF_WATER
    assert decoded["water_enough"] == 0


@pytest.mark.parametrize("payload", [b"", b"\x01", b"\x00\x00\x00", struct.pack("<I", 257)])
def test_incomplete_or_unknown_water_report_does_not_change_switch(payload):
    assert ble.decode_notification(_notification(40522, payload)) == {"cmd": 40522}


@pytest.mark.parametrize(
    ("values", "weight_unit", "temp_unit", "water_source"),
    [((0, 0, 0), "ml", "f", "tank"), ((1, 1, 1), "g", "c", "tap"), ((2, 1, 0), "oz", "c", "tank")],
)
def test_device_units_report_uses_same_setting_names_as_machine_info(values, weight_unit, temp_unit, water_source):
    frame = _notification(8015, struct.pack("<III", *values))
    assert ble.decode_notification(frame) == {
        "cmd": ble.NOTIFY_DEVICE_UNITS,
        "weight_unit": weight_unit,
        "temp_unit": temp_unit,
        "water_source": water_source,
    }


def test_device_units_report_keeps_known_values_and_omits_unknown_settings():
    frame = _notification(8015, struct.pack("<III", 0x101, 1, 0x100))
    assert ble.decode_notification(frame) == {"cmd": 8015, "temp_unit": "c"}


def test_truncated_device_units_report_does_not_infer_settings():
    frame = _notification(8015, struct.pack("<II", 1, 0))
    assert ble.decode_notification(frame) == {"cmd": 8015}
