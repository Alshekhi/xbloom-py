"""A held session reads the machine's status on demand.

The status reply (40521) comes once per handshake (8100), so a session holding
the link sees its readings only as they were when it connected. Sending the
handshake again over the session brings a fresh reply, without a second link
that would tear the session down.
"""
from __future__ import annotations

import asyncio
import struct

from xbloom import ble
from xbloom.mode_listener import XBloomModeListener


def _status_reply() -> bytes:
    """A minimal 40521 frame: invented serial, model and version."""
    payload = bytearray(45)
    payload[0:13] = b"ABC12345XYZ99"
    payload[13:19] = b"J15Pro"
    payload[19:29] = b"V12.0D.500"
    header = (b"\x58\x02\x07" + struct.pack("<H", ble.NOTIFY_MACHINE_INFO)
              + struct.pack("<I", len(payload)) + b"\x00")
    return header + bytes(payload) + b"\x00\x00"


async def _nothing(*_a, **_kw):
    return None


class _Link:
    def __init__(self, listener, answer: bool):
        self.listener = listener
        self.answer = answer
        self.sent: list[str] = []

    def note_reply(self, frame):
        return None

    async def write_confirmed(self, name, frame, **_kw):
        self.sent.append(name)
        assert frame == ble.packet_handshake()
        if self.answer:
            self.listener._on_frame(_status_reply())
        return True


def _listener(answer: bool) -> tuple[XBloomModeListener, _Link]:
    listener = XBloomModeListener(
        ble_device_resolver=None, mode_name="connect",
        notification_filter=lambda decoded: None, on_event=_nothing,
        on_lifecycle=lambda phase, payload: None,
    )
    listener._loop = asyncio.get_running_loop()
    link = _Link(listener, answer)
    listener._ble = link
    return listener, link


def test_the_handshake_over_the_session_returns_the_status_reply():
    async def go():
        listener, link = _listener(answer=True)
        status = await listener.read_status_snapshot(timeout=1.0)
        assert link.sent == ["handshake"]
        assert status["cmd"] == ble.NOTIFY_MACHINE_INFO
    asyncio.run(go())


def test_no_reply_is_none():
    async def go():
        listener, _ = _listener(answer=False)
        assert await listener.read_status_snapshot(timeout=0.05) is None
    asyncio.run(go())


def test_the_handshake_packet_is_the_one_the_client_sends():
    assert ble.packet_handshake() == ble._build_frame(ble.CMD_HANDSHAKE, list(ble.HANDSHAKE_DATA))


def test_two_reads_at_once_share_one_reply():
    async def go():
        listener, link = _listener(answer=False)
        first = asyncio.ensure_future(listener.read_status_snapshot(timeout=1.0))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(listener.read_status_snapshot(timeout=1.0))
        await asyncio.sleep(0)
        listener._on_frame(_status_reply())
        a, b = await asyncio.gather(first, second)
        assert a["cmd"] == b["cmd"] == ble.NOTIFY_MACHINE_INFO
        assert link.sent == ["handshake"]
    asyncio.run(go())
