"""A connect that lands on a device without the machine's service says so.

A Bluetooth proxy can attach the machine's advertised name to a neighbouring
device's address. A host that saved that address then connects to the
neighbour: the link comes up, but the machine's characteristics are not there.
The client refuses that link as not the machine, and tells its owner the
address, so the owner can stop using it.
"""
from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import AsyncMock, MagicMock

import pytest

from xbloom import ble, mode_listener


def _connect_with(characteristic, on_wrong_device=None):
    device = MagicMock(address="AA:BB:CC:DD:EE:FF")
    device.name = "XBLOOM TEST"
    link = MagicMock(is_connected=True)
    link.services.get_characteristic.return_value = characteristic
    link.disconnect = AsyncMock()

    async def establish_connection(**_kw):
        return link

    fake = types.ModuleType("bleak_retry_connector")
    fake.establish_connection = establish_connection
    bleak = types.ModuleType("bleak")
    bleak.BleakClient = MagicMock
    saved = {name: sys.modules.get(name) for name in ("bleak_retry_connector", "bleak")}
    sys.modules["bleak_retry_connector"] = fake
    sys.modules["bleak"] = bleak

    async def go():
        client = ble.XBloomBleClient(device, on_wrong_device=on_wrong_device)
        try:
            await client._connect()
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        return client

    return link, go


def test_a_device_without_the_machine_s_service_is_refused():
    told = []
    link, go = _connect_with(None, on_wrong_device=told.append)
    with pytest.raises(ble.NotTheMachine) as err:
        asyncio.run(go())
    assert err.value.address == "AA:BB:CC:DD:EE:FF"
    assert told == ["AA:BB:CC:DD:EE:FF"]
    link.disconnect.assert_awaited()


def test_the_machine_is_connected_to_as_before():
    told = []
    _link, go = _connect_with(MagicMock(name="FFE2"), on_wrong_device=told.append)
    client = asyncio.run(go())
    assert client.is_connected
    assert told == []


def test_a_session_on_the_wrong_device_reports_the_machine_not_found():
    err = ble.NotTheMachine("AA:BB:CC:DD:EE:FF")
    assert mode_listener.XBloomModeListener._classify_connect_error(err) == "machine_not_found"
