"""A brew's wait for RD_ENJOY ends when its link drops.

The machine keeps brewing after the link goes, but nothing more can be heard
on that link, so waiting the whole window for ENJOY only delays the caller's
next step — reconnecting, or reporting that the end went unheard. The link
says when it drops: bleak calls the client's disconnect callback.
"""
from __future__ import annotations

import asyncio

from xbloom import ble


def _client_on_running_loop() -> ble.XBloomBleClient:
    c = ble.XBloomBleClient("XBLOOM TEST")
    c._loop = asyncio.get_running_loop()
    c._notify_active = True
    return c


def test_a_dropped_link_ends_the_wait_without_completion():
    async def go():
        c = _client_on_running_loop()
        waiting = asyncio.ensure_future(c.wait_for_completion(timeout=5.0))
        await asyncio.sleep(0)
        c._on_disconnected(None)
        assert await asyncio.wait_for(waiting, 1.0) is False
        assert c.link_lost
    asyncio.run(go())


def test_enjoy_before_the_drop_still_completes():
    async def go():
        c = _client_on_running_loop()
        c._on_notify(None, bytes.fromhex("580207409e0c000000c1f7f4"))
        c._on_disconnected(None)
        assert await c.wait_for_completion(timeout=1.0) is True
    asyncio.run(go())


def test_a_new_connection_starts_with_the_link_up():
    async def go():
        c = _client_on_running_loop()
        c._on_disconnected(None)
        c._reset_link_state()
        assert not c.link_lost
    asyncio.run(go())


def test_a_drop_during_the_connect_s_own_retries_is_not_this_connection_s():
    # bleak_retry_connector re-opens the link inside one connect; a drop it
    # recovers from must not read as the brew's link dropping later.
    import sys
    import types
    from unittest.mock import MagicMock

    async def go():
        async def establish_connection(*, disconnected_callback, **_kw):
            client = MagicMock()
            client.is_connected = True
            disconnected_callback(client)
            return client

        fake = types.ModuleType("bleak_retry_connector")
        fake.establish_connection = establish_connection
        bleak = types.ModuleType("bleak")
        bleak.BleakClient = MagicMock
        saved = {name: sys.modules.get(name) for name in ("bleak_retry_connector", "bleak")}
        sys.modules["bleak_retry_connector"] = fake
        sys.modules["bleak"] = bleak
        try:
            c = ble.XBloomBleClient(MagicMock(name="device"))
            await c._connect()
        finally:
            for name, module in saved.items():
                if module is None:
                    sys.modules.pop(name, None)
                else:
                    sys.modules[name] = module
        assert not c.link_lost
    asyncio.run(go())


def test_an_earlier_link_s_late_disconnect_is_ignored():
    from unittest.mock import MagicMock

    async def go():
        c = _client_on_running_loop()
        c._client = MagicMock(name="current")
        c._on_disconnected(MagicMock(name="earlier"))
        assert not c.link_lost
        c._on_disconnected(c._client)
        assert c.link_lost
    asyncio.run(go())


def test_two_status_reads_at_once_share_one_reply():
    from unittest.mock import AsyncMock, MagicMock

    async def go():
        c = _client_on_running_loop()
        c._client = MagicMock(is_connected=True)
        c._ensure_notify = AsyncMock(return_value=True)
        sent = []

        async def write_confirmed(name, frame, **_kw):
            sent.append(name)
            return True

        c.write_confirmed = write_confirmed
        first = asyncio.ensure_future(c.read_status_snapshot(timeout=1.0))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(c.read_status_snapshot(timeout=1.0))
        await asyncio.sleep(0)
        c._snapshot_future.set_result({"cmd": ble.NOTIFY_MACHINE_INFO})
        a, b = await asyncio.gather(first, second)
        assert a == b == {"cmd": ble.NOTIFY_MACHINE_INFO}
        assert sent == ["handshake"]
    asyncio.run(go())


# A link can stay up while nothing comes over it: the proxy between Home
# Assistant and the machine kept the connection after the frames stopped, and
# a brew waited its whole window in silence. The machine sends its water total
# about every 200 ms while a client holds it, so a long silence is a dead link.

_WATER_FRAME = bytes.fromhex("5802074b9e10000000c100000000fd32")


def test_a_silent_link_ends_the_wait_as_lost():
    from unittest.mock import AsyncMock, MagicMock, patch

    async def go():
        c = _client_on_running_loop()
        link = c._client = MagicMock(is_connected=True)
        link.disconnect = AsyncMock()
        c._reset_link_state()
        with patch.object(ble, "LINK_SILENT_S", 0.05), \
             patch.object(ble, "SILENCE_CHECK_S", 0.01):
            assert await asyncio.wait_for(c.wait_for_completion(timeout=5.0), 1.0) is False
        assert c.link_lost
        link.disconnect.assert_awaited()
    asyncio.run(go())


def test_a_link_that_keeps_talking_is_waited_on_in_full():
    from unittest.mock import patch

    async def go():
        c = _client_on_running_loop()
        c._reset_link_state()

        async def talk():
            while True:
                c._on_notify(None, _WATER_FRAME)
                await asyncio.sleep(0.01)

        talker = asyncio.ensure_future(talk())
        try:
            with patch.object(ble, "LINK_SILENT_S", 0.05), \
                 patch.object(ble, "SILENCE_CHECK_S", 0.01):
                assert await c.wait_for_completion(timeout=0.2) is False
        finally:
            talker.cancel()
        assert not c.link_lost
    asyncio.run(go())


def test_a_silent_link_that_will_not_close_is_let_go():
    from unittest.mock import MagicMock, patch

    async def go():
        c = _client_on_running_loop()
        link = c._client = MagicMock(is_connected=True)

        async def hang():
            await asyncio.sleep(10)

        link.disconnect = hang
        c._reset_link_state()
        with patch.object(ble, "LINK_SILENT_S", 0.05), \
             patch.object(ble, "SILENCE_CHECK_S", 0.01), \
             patch.object(ble, "SILENT_DISCONNECT_S", 0.05):
            assert await asyncio.wait_for(c.wait_for_completion(timeout=5.0), 1.0) is False
        assert c.link_lost
        assert c._client is None
    asyncio.run(go())


def test_a_client_connected_again_subscribes_again():
    client = ble.XBloomBleClient("XBLOOM TEST")
    client._notify_active = client._sleeping = True
    asyncio.run(client.disconnect())
    assert (client._notify_active, client._sleeping) == (False, False)
