"""Tests for the BLE send-and-confirm (ACK-gating) layer in xbloom/ble.py.

Mirrors the official app's AppBleManager: every command written to FFE1 is
echoed back on FFE2, and the next frame is sent only once that echo arrives
(re-sending on timeout). Confirmed from live brew captures — see
discovery/analysis/ACK_GATING_EVIDENCE.md.

These use a fake BleakClient (no hardware, no bleak import needed — ble.py
imports bleak lazily) that records writes and simulates the machine echoing
selected command codes back through the client's own notification handler.
"""
from __future__ import annotations

import asyncio
import struct
from unittest.mock import patch

import pytest

from xbloom import ble


def _echo_frame(code: int) -> bytes:
    """A minimal, well-formed 58 02 notification echoing `code`."""
    return (
        bytes([0x58, 0x02, 0x07])
        + struct.pack("<H", code)
        + bytes([0, 0, 0, 0, 0xC1])   # len(4) + status(0xC1)
        + bytes([0, 0])               # crc (not validated by the parser)
    )


def _refusal_frame(code: int, error: int) -> bytes:
    """A refusal reply as the machine sends it: the command's own code, with a
    16-byte payload whose bytes 12-14 carry the error code (byte 15 is the
    screen state). Shaped on a real busy refusal of a re-sent 8002."""
    payload = bytes(12) + error.to_bytes(3, "big") + bytes([0x1E])
    return (
        bytes([0x58, 0x02, 0x07])
        + struct.pack("<H", code)
        + struct.pack("<I", 10 + len(payload) + 2)
        + bytes([0xC1]) + payload + bytes([0, 0])
    )


class FakeClient:
    """Records FFE1 writes; echoes chosen codes back via the notify callback.

    `echo_codes=None` echoes every command; a set echoes only those codes;
    an empty set echoes nothing (dead-stream / sleeping machine). `refuse`
    maps a command code to the error code its reply carries instead.
    """

    def __init__(self, echo_codes=None, notify_fails=False, refuse=None):
        self.is_connected = True
        self.echo_codes = echo_codes
        self.refuse = refuse or {}
        self.notify_fails = notify_fails
        self.notify_cb = None
        self.loop = None
        self.events: list[tuple[str, int]] = []   # ("W", code) / ("E", code)

    async def start_notify(self, uuid, cb):
        if self.notify_fails:
            raise RuntimeError("org.bluez.Error.NotPermitted: Notify acquired")
        self.notify_cb = cb

    async def write_gatt_char(self, uuid, frame, response=False):
        code = ble.frame_command_code(frame)
        self.events.append(("W", code))
        if self.notify_cb is not None and (
            self.echo_codes is None or code in self.echo_codes
        ):
            self.loop.call_soon(self._deliver, code)

    def _deliver(self, code: int):
        self.events.append(("E", code))
        if self.notify_cb is not None:
            if code in self.refuse:
                self.notify_cb(None, _refusal_frame(code, self.refuse[code]))
            else:
                self.notify_cb(None, _echo_frame(code))

    @property
    def writes(self):
        return [c for kind, c in self.events if kind == "W"]


def _mk_client(fake: FakeClient) -> ble.XBloomBleClient:
    c = ble.XBloomBleClient("XBLOOM TEST")
    c._client = fake
    c._loop = asyncio.get_event_loop()
    fake.loop = c._loop
    return c


_RECIPE = {
    "name": "unit-test",
    "dose_g": 18,
    "grinder_size": 65,
    "grinder_size_enabled": 1,
    "rpm": 60,
    "cup_type": 3,
    "pours": [
        {"volume_ml": 60, "temperature_c": 93, "pattern": 1,
         "flow_rate": 3.0, "pause_s": 0, "agitate_before": 2, "agitate_after": 2},
    ],
}


# --------------------------------------------------------------------------- #
# frame_command_code                                                          #
# --------------------------------------------------------------------------- #
def test_frame_command_code_reads_le_code():
    frame = ble._build_frame(ble.CMD_EXECUTE)          # 8002
    assert ble.frame_command_code(frame) == 8002
    recipe = ble._build_frame(ble.CMD_RECIPE_GRIND, raw_bytes=b"\x01\x02")
    assert ble.frame_command_code(recipe) == 8001


def test_frame_command_code_rejects_garbage():
    assert ble.frame_command_code(b"") is None
    assert ble.frame_command_code(b"\x00\x01\x02\x03\x04") is None


# --------------------------------------------------------------------------- #
# write_confirmed                                                             #
# --------------------------------------------------------------------------- #
def test_write_confirmed_returns_true_on_echo():
    async def go():
        fake = FakeClient()          # echoes everything
        c = _mk_client(fake)
        c._notify_active = True
        fake.notify_cb = c._on_notify
        frame = ble._build_frame(ble.CMD_TARE)   # 8500
        ok = await c.write_confirmed("tare", frame, timeout=0.5)
        assert ok is True
        assert fake.writes == [8500]             # one write, no retry
    asyncio.run(go())


def test_write_confirmed_retries_then_gives_up_without_echo():
    async def go():
        fake = FakeClient(echo_codes=set())   # echo nothing
        c = _mk_client(fake)
        c._notify_active = True
        fake.notify_cb = c._on_notify
        frame = ble._build_frame(ble.CMD_TARE)
        ok = await c.write_confirmed("tare", frame, timeout=0.02, max_attempts=3)
        assert ok is False
        assert fake.writes == [8500, 8500, 8500]   # 3 sends (initial + 2 retries)
    asyncio.run(go())


def test_write_confirmed_app_exact_no_retry_when_awake():
    async def go():
        fake = FakeClient(echo_codes=set())   # echo nothing
        c = _mk_client(fake)
        c._notify_active = True
        c._sleeping = False                    # awake
        fake.notify_cb = c._on_notify
        frame = ble._build_frame(ble.CMD_TARE)
        ok = await c.write_confirmed(
            "tare", frame, timeout=0.02, max_attempts=3,
            retry_only_when_sleeping=True,
        )
        assert ok is False
        assert fake.writes == [8500]           # app-exact: one send, no retry
    asyncio.run(go())


def test_write_confirmed_app_exact_retries_when_sleeping():
    async def go():
        fake = FakeClient(echo_codes=set())
        c = _mk_client(fake)
        c._notify_active = True
        c._sleeping = True                     # sleeping → retries allowed
        fake.notify_cb = c._on_notify
        frame = ble._build_frame(ble.CMD_TARE)
        ok = await c.write_confirmed(
            "tare", frame, timeout=0.02, max_attempts=3,
            retry_only_when_sleeping=True,
        )
        assert ok is False
        assert fake.writes == [8500, 8500, 8500]
    asyncio.run(go())


def test_write_confirmed_stops_retrying_once_echo_arrives():
    async def go():
        # Echo only the second attempt: withhold on write #1, deliver on #2.
        fake = FakeClient(echo_codes=set())
        c = _mk_client(fake)
        c._notify_active = True
        fake.notify_cb = c._on_notify
        state = {"n": 0}
        orig = fake.write_gatt_char

        async def counting_write(uuid, frame, response=False):
            state["n"] += 1
            await orig(uuid, frame, response=response)
            if state["n"] == 2:      # let the 2nd attempt's echo through
                fake.loop.call_soon(fake._deliver, ble.frame_command_code(frame))
        fake.write_gatt_char = counting_write

        frame = ble._build_frame(ble.CMD_TARE)
        ok = await c.write_confirmed("tare", frame, timeout=0.05, max_attempts=3)
        assert ok is True
        assert fake.writes == [8500, 8500]   # stopped after the confirmed 2nd
    asyncio.run(go())


# --------------------------------------------------------------------------- #
# send_command (the one-shot convenience path all services use)               #
# --------------------------------------------------------------------------- #
def test_send_command_subscribes_and_confirms_echo():
    async def go():
        fake = FakeClient()               # echoes everything
        c = _mk_client(fake)
        # send_command must subscribe to FFE2 itself (notify_cb starts None).
        assert fake.notify_cb is None
        ok = await c.send_command("tare", ble._build_frame(ble.CMD_TARE))
        assert ok is True
        assert fake.notify_cb is not None   # it subscribed
        assert fake.writes == [8500]        # default max_attempts=1, one write
    asyncio.run(go())


def test_send_command_default_no_retry_when_awake():
    # App-exact default (retry_only_when_sleeping=True): awake + no echo → the
    # command is not re-sent, even for max_attempts=3. This is what keeps a
    # not-echo-verified motion command from double-actuating.
    async def go():
        fake = FakeClient(echo_codes=set())   # never echoes
        c = _mk_client(fake)
        c._sleeping = False                   # awake
        with patch.object(ble, "ECHO_TIMEOUT_S", 0.02):
            ok = await c.send_command("tare", ble._build_frame(ble.CMD_TARE))
        assert ok is False
        assert fake.writes == [8500]          # exactly one write — no re-send
    asyncio.run(go())


def test_send_command_default_retries_when_sleeping():
    # App-exact default: sleeping + no echo → re-send up to max_attempts (3).
    async def go():
        fake = FakeClient(echo_codes=set())
        c = _mk_client(fake)
        c._sleeping = True                    # sleeping → retries allowed
        with patch.object(ble, "ECHO_TIMEOUT_S", 0.02):
            ok = await c.send_command("tare", ble._build_frame(ble.CMD_TARE))
        assert ok is False
        assert fake.writes == [8500, 8500, 8500]
    asyncio.run(go())


def test_send_command_degrades_when_notify_unavailable():
    async def go():
        fake = FakeClient(notify_fails=True)  # BlueZ refuses the subscription
        c = _mk_client(fake)
        real_sleep = asyncio.sleep
        with patch("asyncio.sleep", lambda _s: real_sleep(0)):
            ok = await c.send_command("tare", ble._build_frame(ble.CMD_TARE))
        assert ok is False
        assert c._notify_active is False
        assert fake.writes == [8500]          # written fire-and-forget, degraded
    asyncio.run(go())


# --------------------------------------------------------------------------- #
# read_status_snapshot (on-demand status reply capture)                       #
# --------------------------------------------------------------------------- #
def _machine_info_frame() -> bytes:
    """A minimal RD_MachineInfo (40521) notification with a 63-byte payload."""
    payload = bytearray(63)
    payload[0:13] = b"FAKESERIAL000"
    payload[19:29] = b"V12.0D.500"
    payload[33] = 1          # water enough
    payload[37] = 85         # grind raw -> 55
    payload[39] = 220        # voltage
    payload[36] = 1          # water source = tap
    return (
        bytes([0x58, 0x02, 0x07]) + struct.pack("<H", 40521)
        + struct.pack("<I", len(payload)) + bytes([0xC1]) + bytes(payload)
        + bytes([0, 0])
    )


def test_read_status_snapshot_returns_status_reply():
    async def go():
        fake = FakeClient()
        c = _mk_client(fake)
        fake.notify_cb = c._on_notify
        # When the handshake is written, deliver the status reply.
        orig = fake.write_gatt_char

        async def write_then_status_reply(uuid, frame, response=False):
            await orig(uuid, frame, response=response)
            if ble.frame_command_code(frame) == ble.CMD_HANDSHAKE:
                fake.loop.call_soon(lambda: fake.notify_cb(None, _machine_info_frame()))
        fake.write_gatt_char = write_then_status_reply

        snap = await c.read_status_snapshot(timeout=1.0)
        assert snap is not None
        assert snap["cmd"] == 40521
        assert snap["water_enough"] == 1
        assert snap["grind_size_current"] == 55
        assert snap["water_source"] == "tap"
    asyncio.run(go())


def test_read_status_snapshot_resends_the_nudge_a_sleeping_machine_missed():
    # A machine asleep can miss the first frame. The nudge was a single plain
    # write, so a refresh reached a dozing machine and heard nothing at all.
    async def go():
        fake = FakeClient()
        c = _mk_client(fake)
        fake.notify_cb = c._on_notify
        handshakes = []
        orig = fake.write_gatt_char

        async def missed_once(uuid, frame, response=False):
            if ble.frame_command_code(frame) == ble.CMD_HANDSHAKE:
                handshakes.append(frame)
                if len(handshakes) == 1:
                    return            # asleep: the first one is lost
                await orig(uuid, frame, response=response)
                fake.loop.call_soon(lambda: fake.notify_cb(None, _machine_info_frame()))
                return
            await orig(uuid, frame, response=response)
        fake.write_gatt_char = missed_once

        with patch.object(ble, "ECHO_TIMEOUT_S", 0.05):
            snap = await c.read_status_snapshot(timeout=1.0)
        assert len(handshakes) == 2
        assert snap is not None and snap["cmd"] == 40521
    asyncio.run(go())


def test_read_status_snapshot_times_out_without_status_reply():
    async def go():
        fake = FakeClient(echo_codes=set())   # never delivers anything
        c = _mk_client(fake)
        fake.notify_cb = c._on_notify
        with patch.object(ble, "ECHO_TIMEOUT_S", 0.02):
            snap = await c.read_status_snapshot(timeout=0.1)
        assert snap is None
    asyncio.run(go())


# --------------------------------------------------------------------------- #
# brew() end-to-end ordering                                                  #
# --------------------------------------------------------------------------- #
def test_brew_gates_execute_on_recipe_echo():
    async def go():
        fake = FakeClient()   # echoes every command
        c = _mk_client(fake)
        with patch.object(ble, "SETTLE_AFTER_ECHO_S", 0):
            await c.brew(_RECIPE)
        # Full ordered command sequence, each echo-gated. App-faithful: no 11511
        # mode switch and no injected 8006 — grind rides in the 8001 blob, and
        # 8002 is sent only after the machine echoes (accepts) 8001.
        assert fake.writes == [8100, 8102, 8104, 8001, 8002]
        # The critical invariant: EXECUTE (8002) is written only AFTER the
        # recipe (8001) echo has been received.
        seq = fake.events
        e8001 = seq.index(("E", 8001))
        w8002 = seq.index(("W", 8002))
        assert e8001 < w8002, f"8002 written before 8001 echo: {seq}"
    asyncio.run(go())


def test_brew_stops_when_a_step_is_never_answered():
    # A step with no reply may or may not have been taken; executing on top of
    # it is how a recipe that never committed was ground at a stale size.
    async def go():
        fake = FakeClient(echo_codes={8100, 8102, 8104})   # 8001 never answered
        c = _mk_client(fake)
        with patch.object(ble, "SETTLE_AFTER_ECHO_S", 0), \
             patch.object(ble, "ECHO_TIMEOUT_S", 0.01):
            with pytest.raises(ble.CommandUnanswered) as err:
                await c.brew(_RECIPE)
        assert err.value.step == "recipe"
        assert err.value.reason == "no_reply"
        assert 8002 not in fake.writes
    asyncio.run(go())


def test_brew_refuses_to_start_when_replies_cannot_be_read():
    async def go():
        fake = FakeClient(notify_fails=True)   # BlueZ refuses the subscription
        c = _mk_client(fake)
        with pytest.raises(ble.CommandUnanswered):
            await c.brew(_RECIPE)
        assert fake.writes == []
    asyncio.run(go())


def test_brew_stops_on_a_refused_recipe():
    async def go():
        fake = FakeClient(refuse={8001: 0x400000})   # the consistency gate
        c = _mk_client(fake)
        with patch.object(ble, "SETTLE_AFTER_ECHO_S", 0):
            with pytest.raises(ble.CommandRefused) as err:
                await c.brew(_RECIPE)
        assert err.value.step == "recipe"
        assert err.value.reason == "recipe_rejected"
        assert fake.writes == [8100, 8102, 8104, 8001]   # refused: not re-sent
    asyncio.run(go())


def test_brew_stops_when_the_machine_is_not_ready():
    # After a power cut the machine refuses the first command it is sent.
    async def go():
        fake = FakeClient(refuse={8102: 0x100000})
        c = _mk_client(fake)
        with patch.object(ble, "SETTLE_AFTER_ECHO_S", 0):
            with pytest.raises(ble.CommandRefused) as err:
                await c.brew(_RECIPE)
        assert (err.value.step, err.value.reason) == ("bypass+dose", "not_ready")
        assert 8001 not in fake.writes and 8002 not in fake.writes
    asyncio.run(go())


# --------------------------------------------------------------------------- #
# Refusals                                                                    #
# --------------------------------------------------------------------------- #
def test_a_plain_echo_is_an_acceptance():
    assert ble.reply_refusal(_echo_frame(8001)) is None


def test_a_real_busy_refusal_is_read():
    # Received after a re-sent 8002, while the first one's brew was running.
    frame = bytes.fromhex("580207421f1c000000c10000000000000000000000008000001e949a")
    assert ble.reply_refusal(frame) == "machine_busy"


def test_the_power_loss_gate_is_its_own_refusal():
    # The firmware gates every command but the handshake on two latches left by
    # an interrupted power cycle, and on the machine being back on its standby
    # screen (fw_decompiled.c:1675-1704). 0x100000 is that gate refusing.
    # Seen on the machine 2026-09-20: it answered 0x100000 to every command of
    # three brews and ground nothing.
    assert ble.reply_refusal(_refusal_frame(8001, 0x100000)) == "not_ready"
    # The gate's second latch, and NOT a busy code, though it was read as one.
    assert ble.reply_refusal(_refusal_frame(8102, 0x200000)) == "restore_incomplete"


def test_the_refusal_a_back_to_home_gets_off_the_home_screen_is_read():
    # Emitted by the 8022 handler (fw_decompiled.c:1860). Neither app lists it,
    # so an exact-value table read it as an acceptance.
    assert ble.reply_refusal(_refusal_frame(8022, 0x001000)) == "not_on_home_screen"


def test_two_conditions_at_once_are_still_read():
    # The firmware ORs conditions into one field, so an exact-value lookup
    # missed the pair entirely and called it an acceptance.
    assert ble.reply_refusal(_refusal_frame(8001, 0x400040)) == "no_water"


def test_only_a_refusal_that_means_the_machine_moved_on_counts_as_taken():
    # The exemption exists for a re-sent duplicate the machine is already
    # running. Reading the power-loss gate that way reported three brews as
    # started while the machine stood still. 0x200000 stays tolerated on a
    # re-send: a brew that was answered with it on 2026-09-20 went on to grind,
    # pour and finish, so its first copy had been taken.
    async def go():
        for error, expected in (
            (0x100000, "not_ready"),        # the gate: nothing was taken
            (0x800000, None),               # busy: the first copy is running
            (0x200000, None),               # the gate's second latch — see below
            # Read as busy, but only 0x800000 is confirmed to be. The rest are
            # inherited from an app that shows one string for all of them, and
            # one of them is the same gate refusing on another screen — so a
            # re-send answered with any of them is a refusal, not a duplicate.
            (0x020000, "machine_busy"),
            (0x000100, "machine_busy"),
        ):
            fake = FakeClient()
            c = _mk_client(fake)
            c._notify_active = True
            fake.notify_cb = c._on_notify
            sends = []

            async def answer(uuid, frame, response=False, _e=error):
                # Only ever the refusal: the fake's own echo would be an
                # acceptance, and the machine sent none of those here.
                sends.append(frame)
                if len(sends) == 1:
                    return                      # first send unanswered
                fake.loop.call_soon(lambda: fake.notify_cb(
                    None, _refusal_frame(ble.frame_command_code(frame), _e)))
            fake.write_gatt_char = answer

            with patch.object(ble, "ECHO_TIMEOUT_S", 0.05):
                if expected is None:
                    assert await c.write_confirmed("tare", ble._build_frame(ble.CMD_TARE)) is True
                else:
                    with pytest.raises(ble.CommandRefused) as err:
                        await c.write_confirmed("tare", ble._build_frame(ble.CMD_TARE))
                    assert err.value.reason == expected
    asyncio.run(go())


def test_codes_the_app_does_not_treat_as_refusals_are_acceptances():
    # AppBleManager.processErrorMsg ignores every value outside its list.
    assert ble.reply_refusal(_refusal_frame(8001, 0x000001)) is None
    assert ble.reply_refusal(_refusal_frame(8001, 0)) is None


def test_write_confirmed_raises_on_a_refusal_without_re_sending():
    async def go():
        fake = FakeClient(refuse={8500: 0x000800})
        c = _mk_client(fake)
        c._notify_active = True
        fake.notify_cb = c._on_notify
        with pytest.raises(ble.CommandRefused) as err:
            await c.write_confirmed("tare", ble._build_frame(ble.CMD_TARE), timeout=0.5)
        assert err.value.reason == "not_on_home_screen"
        assert fake.writes == [8500]
    asyncio.run(go())


def test_a_busy_refusal_of_a_re_send_means_an_earlier_send_was_taken():
    # The machine refuses a duplicate because it is already doing the first.
    # Every brew whose 8002 was re-sent shows one acceptance and one busy
    # refusal per duplicate.
    async def go():
        fake = FakeClient(echo_codes=set(), refuse={8002: 0x800000})
        c = _mk_client(fake)
        c._notify_active = True
        fake.notify_cb = c._on_notify
        state = {"n": 0}
        orig = fake.write_gatt_char

        async def refuse_the_re_send(uuid, frame, response=False):
            state["n"] += 1
            await orig(uuid, frame, response=response)
            if state["n"] == 2:
                fake.loop.call_soon(fake._deliver, ble.frame_command_code(frame))
        fake.write_gatt_char = refuse_the_re_send

        ok = await c.write_confirmed(
            "execute", ble._build_frame(ble.CMD_EXECUTE), timeout=0.05, max_attempts=3,
        )
        assert ok is True
        assert fake.writes == [8002, 8002]
    asyncio.run(go())


if __name__ == "__main__":
    import pytest
    raise SystemExit(pytest.main([__file__, "-v"]))


class _ErrorClient(FakeClient):
    """Answers the given command codes with an error notification instead."""

    def __init__(self, error, on):
        super().__init__()
        self.error, self.on = error, on

    def _deliver(self, code):
        super()._deliver(self.error if code in self.on else code)


def test_an_error_answer_refuses_the_awaited_command_without_a_re_send():
    async def go():
        client = _ErrorClient(52000, on={ble.CMD_BYPASS_DOSE})
        c = _mk_client(client)
        with patch.object(ble, "SETTLE_AFTER_ECHO_S", 0):
            with pytest.raises(ble.CommandRefused) as err:
                await c.brew(_RECIPE)
        assert (err.value.step, err.value.reason) == ("bypass+dose", "command_error")
        assert client.writes == [8100, 8102]
    asyncio.run(go())


@pytest.mark.parametrize("awaited, cmd, refused", [
    ([8102], 52000, True), ([8001], 52000, True),
    ([8102], 0xFFFE, False),          # a damaged frame, to be sent again
    ([8102], 50038, False),           # a calibration report
    ([3500], 52000, False),           # a grind start: its stop must follow
    ([8100], 52000, False), ([8002], 52000, False),
    ([8102, 40519], 52000, False),    # could be either's
    ([], 52000, False),
])
def test_which_awaited_command_an_error_answer_refuses(awaited, cmd, refused):
    async def go():
        c = _mk_client(FakeClient())
        c._echo_waiters = {code: ble._Reply() for code in awaited}
        c.note_reply(_echo_frame(cmd))
        await asyncio.sleep(0)
        assert [r.refusal for r in c._echo_waiters.values()] == (
            ["command_error"] if refused else [None] * len(awaited)
        )
    asyncio.run(go())


def test_a_step_answered_as_damaged_is_still_sent_again():
    async def go():
        fake = _ErrorClient(0xFFFE, on={8102})
        c = _mk_client(fake)
        await c._ensure_notify()
        assert not await c.write_confirmed(
            "bypass+dose", ble.build_brew_frames(_RECIPE)[1], timeout=0.01, max_attempts=2,
        )
        assert fake.writes == [8102, 8102]
    asyncio.run(go())
