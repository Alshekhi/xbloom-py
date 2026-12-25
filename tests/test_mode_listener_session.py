"""Commands over a held session, and a session that notices it lost its link.

The machine takes one connection at a time. A host holding a session that
opens a second link for a one-off command tears the session down — so the
command has to travel over the session instead, and still be confirmed: a pour
the machine refused must not read as sent. And a session whose link is gone
must end itself rather than look alive until its idle timer runs out.
"""
from __future__ import annotations

import asyncio
import struct
from unittest.mock import patch

import pytest

from xbloom import ble, mode_listener


def _reply(code: int, error: int | None = None) -> bytes:
    """The machine's answer to `code`: a plain echo, or a refusal carrying
    `error` in payload bytes 12-14."""
    payload = b"" if error is None else bytes(12) + error.to_bytes(3, "big") + b"\x01"
    return (
        bytes([0x58, 0x02, 0x07]) + struct.pack("<H", code)
        + struct.pack("<I", 12 + len(payload)) + b"\xc1" + payload + b"\x00\x00"
    )


class FakeLink:
    """A bleak client: records writes, answers the ones it is told to."""

    def __init__(self):
        self.is_connected = True
        self.writes: list[int] = []
        # code -> error (None = accept); the machine answers the handshake
        self.answers: dict[int, int | None] = {ble.CMD_HANDSHAKE: None}
        self.ignored = 0           # how many handshakes go unanswered first
        self.callback = None
        self.fail_writes = False

    async def start_notify(self, _uuid, callback):
        self.callback = callback

    async def write_gatt_char(self, _uuid, frame, response=False):
        if self.fail_writes:
            raise RuntimeError("Service Discovery has not been performed yet")
        code = ble.frame_command_code(frame)
        self.writes.append(code)
        if code == ble.CMD_HANDSHAKE and self.ignored:
            self.ignored -= 1
            return
        if code in self.answers:
            asyncio.get_running_loop().call_soon(
                self.callback, None, _reply(code, self.answers[code]),
            )


def _client_class(link: FakeLink):
    class _Client(ble.XBloomBleClient):
        async def __aenter__(self):
            self._client = link
            self._loop = asyncio.get_running_loop()
            return self

        async def __aexit__(self, *_exc):
            return False

    return _Client


async def _held_session(link: FakeLink, phases: list):
    async def _device():
        return object()

    async def _ignore(_event):
        return None

    listener = mode_listener.XBloomModeListener(
        ble_device_resolver=_device,
        mode_name="connect",
        notification_filter=lambda _decoded: None,
        on_event=_ignore,
        on_lifecycle=lambda phase, data: phases.append((phase, data)),
    )
    await listener.start()
    for _ in range(200):
        if any(p == "ready" for p, _ in phases):
            return listener
        await asyncio.sleep(0.01)
    raise AssertionError(f"session never became ready: {phases}")


def _run(test):
    async def go():
        link, phases = FakeLink(), []
        with patch.object(ble, "XBloomBleClient", _client_class(link)), \
             patch.object(mode_listener, "HOLD_TICK_S", 0.01), \
             patch.object(mode_listener, "INITIAL_STATE_TIMEOUT_SEC", 0.05):
            listener = await _held_session(link, phases)
            try:
                await test(listener, link, phases)
            finally:
                await listener.stop()
    asyncio.run(go())


def test_a_command_over_the_session_waits_for_its_answer():
    async def test(listener, link, _phases):
        link.answers[4506] = None
        frame = ble.build_brewer_standalone_frame(3.0, 30.0, 93.0, 0, 2)
        assert await listener.send_confirmed("brew_standalone", frame) is True
    _run(test)


def test_a_refusal_over_the_session_is_raised():
    async def test(listener, link, _phases):
        link.answers[4506] = 0x000040   # water shortage
        frame = ble.build_brewer_standalone_frame(3.0, 30.0, 93.0, 0, 2)
        with pytest.raises(ble.CommandRefused) as err:
            await listener.send_confirmed("brew_standalone", frame)
        assert err.value.reason == "no_water"
    _run(test)


def test_an_unanswered_command_is_not_re_sent_while_awake():
    # A re-send could repeat a pour the machine did start.
    async def test(listener, link, _phases):
        frame = ble.build_brewer_standalone_frame(3.0, 30.0, 93.0, 0, 2)
        with patch.object(ble, "ECHO_TIMEOUT_S", 0.02):
            assert await listener.send_confirmed("brew_standalone", frame) is False
        assert link.writes.count(4506) == 1
    _run(test)


async def _ended_with(phases, reason):
    for _ in range(200):
        if ("failed", {"reason": reason}) in phases:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"session did not end with {reason}: {phases}")


def test_a_session_whose_link_drops_ends_itself():
    async def test(listener, link, phases):
        link.is_connected = False
        await _ended_with(phases, "connection_lost")
        assert not listener.is_running
    _run(test)


def test_a_session_that_can_no_longer_write_ends_itself():
    # The link can still claim to be connected after another connection has
    # taken the machine; the first failed write is what shows it.
    async def test(listener, link, phases):
        link.fail_writes = True
        assert await listener.send_live(ble._build_frame(ble.CMD_TARE)) is False
        await _ended_with(phases, "connection_lost")
    _run(test)



# A session's link can stay up while nothing comes over it. While a brew runs
# the machine sends its water total about every 200 ms, so the host asks the
# session to treat a long silence as a lost link for as long as it needs that.

def test_a_session_watching_for_silence_ends_when_the_link_goes_quiet():
    async def test(listener, link, phases):
        listener.watch_for_silence(0.05)
        await _ended_with(phases, "connection_lost")
        assert not listener.is_running
    _run(test)


def test_a_quiet_session_not_watching_for_silence_stays_up():
    async def test(listener, link, phases):
        await asyncio.sleep(0.15)
        assert listener.is_running
        assert not any(p == "failed" for p, _ in phases)
    _run(test)


def test_a_session_that_keeps_talking_stays_up_while_watched():
    async def test(listener, link, phases):
        listener.watch_for_silence(0.05)
        for _ in range(15):
            link.callback(None, bytes.fromhex("5802074b9e10000000c100000000fd32"))
            await asyncio.sleep(0.01)
        assert listener.is_running
        listener.watch_for_silence(None)
        await asyncio.sleep(0.1)
        assert listener.is_running
    _run(test)

_RECIPE = {
    "name": "Test Recipe", "dose_g": 15, "grinder_size": 55, "rpm": 100, "cup_type": 3,
    "water_ratio": 16, "pours": [
        {"volume_ml": 90, "temperature_c": 93, "pattern": 2, "flow_rate": 3.0, "pause_s": 30},
        {"volume_ml": 150, "temperature_c": 93, "pattern": 3, "flow_rate": 3.0, "pause_s": 0},
    ],
}
_BREW_STEPS = [8102, 8104, 8001, 8002]


def test_a_brew_over_the_session_sends_every_step_but_the_handshake():
    # The session sent the handshake when it connected; sending it again costs
    # a round trip before the first real step.
    async def test(listener, link, _phases):
        for code in _BREW_STEPS:
            link.answers[code] = None
        before = link.writes.count(ble.CMD_HANDSHAKE)
        await listener.send_brew(_RECIPE)
        assert [c for c in link.writes if c in _BREW_STEPS] == _BREW_STEPS
        assert link.writes.count(ble.CMD_HANDSHAKE) == before
    _run(test)


def test_a_refused_step_stops_the_brew_before_execute():
    async def test(listener, link, _phases):
        link.answers.update({8102: None, 8104: None, 8001: 0x000040})
        with pytest.raises(ble.CommandRefused):
            await listener.send_brew(_RECIPE)
        assert 8002 not in link.writes
    _run(test)


def test_an_unanswered_step_stops_the_brew_before_execute():
    async def test(listener, link, _phases):
        link.answers.update({8102: None, 8104: None})
        with patch.object(ble, "BREW_STEP_TIMEOUT_S", 0.02):
            with pytest.raises(ble.CommandUnanswered):
                await listener.send_brew(_RECIPE)
        assert 8002 not in link.writes
    _run(test)


def test_a_prepared_recipe_starts_with_execute_alone():
    # The app sends the recipe on its first tap and only execute on the
    # second, so starting is one round trip.
    async def test(listener, link, _phases):
        for code in _BREW_STEPS:
            link.answers[code] = None
        await listener.send_prepare(_RECIPE)
        assert [c for c in link.writes if c in _BREW_STEPS] == [8102, 8104, 8001]
        await listener.send_start()
        assert [c for c in link.writes if c in _BREW_STEPS] == _BREW_STEPS
    _run(test)


def test_quitting_a_prepared_recipe_is_its_own_command():
    assert ble.frame_command_code(ble.packet_quit_recipe()) == ble.CMD_QUIT_RECIPE == 8017



class SlowLink(FakeLink):
    """Answers after a delay, as the machine does over a slow adapter."""

    delay = 0.05

    async def write_gatt_char(self, _uuid, frame, response=False):
        code = ble.frame_command_code(frame)
        self.writes.append(code)
        if code in self.answers:
            asyncio.get_running_loop().call_later(
                self.delay, self.callback, None, _reply(code, self.answers[code]),
            )


def _run_slow(test):
    async def go():
        link, phases = SlowLink(), []
        with patch.object(ble, "XBloomBleClient", _client_class(link)), \
             patch.object(mode_listener, "HOLD_TICK_S", 0.01), \
             patch.object(mode_listener, "INITIAL_STATE_TIMEOUT_SEC", 0.05):
            listener = await _held_session(link, phases)
            try:
                await test(listener, link, phases)
            finally:
                await listener.stop()
    asyncio.run(go())


def test_a_slow_answer_within_the_wait_is_not_re_sent():
    # Answers slower than the app's 1.5 s, still inside a brew step's wait:
    # one send each. Every re-send is answered too, and the extra answers
    # queue ahead of the next step's.
    async def test(listener, link, _phases):
        for code in _BREW_STEPS:
            link.answers[code] = None
        with patch.object(ble, "ECHO_TIMEOUT_S", 0.02), patch.object(ble, "BREW_STEP_TIMEOUT_S", 0.2):
            await listener.send_prepare(_RECIPE)
        assert [c for c in link.writes if c in _BREW_STEPS] == [8102, 8104, 8001]
    _run_slow(test)


def test_an_unanswered_step_is_sent_twice_at_most():
    async def test(listener, link, _phases):
        with patch.object(ble, "BREW_STEP_TIMEOUT_S", 0.02):
            with pytest.raises(ble.CommandUnanswered):
                await listener.send_prepare(_RECIPE)
        assert link.writes.count(8102) == 2
    _run_slow(test)


# The machine takes no command and sends nothing until it has taken the
# handshake, and one sent as the link opens can go unanswered. A session that
# called itself ready then stayed silent for as long as it was held.

def _run_opening(link: FakeLink, test, raw=None, timeout=0.03):
    async def _device():
        return object()

    async def _ignore(_event):
        return None

    async def go():
        phases: list = []
        with patch.object(ble, "XBloomBleClient", _client_class(link)), \
             patch.object(mode_listener, "HOLD_TICK_S", 0.01), \
             patch.object(mode_listener, "HANDSHAKE_TIMEOUT_S", timeout):
            listener = mode_listener.XBloomModeListener(
                ble_device_resolver=_device, mode_name="connect",
                notification_filter=lambda _decoded: None, on_event=_ignore,
                on_lifecycle=lambda phase, data: phases.append((phase, data)),
                on_raw=raw,
            )
            await listener.start()
            try:
                await test(listener, phases)
            finally:
                await listener.stop()
    asyncio.run(go())


async def _until(phases, phase):
    for _ in range(100):
        if any(p == phase for p, _ in phases):
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"no {phase}: {phases}")


def test_an_unanswered_handshake_is_sent_again_before_the_session_is_ready():
    link = FakeLink()
    link.ignored = 2

    async def test(listener, phases):
        await _until(phases, "ready")
        assert link.writes == [ble.CMD_HANDSHAKE] * 3
    _run_opening(link, test)


def test_a_session_the_machine_never_answers_fails_instead_of_being_ready():
    link = FakeLink()
    link.ignored = 100

    async def test(listener, phases):
        await _until(phases, "failed")
        await asyncio.sleep(0.02)
        assert phases == [("failed", {"reason": "connection_lost"})]
        assert link.writes == [ble.CMD_HANDSHAKE] * mode_listener.HANDSHAKE_ATTEMPTS
        assert not listener.is_running
    _run_opening(link, test)


def test_a_late_answer_to_an_earlier_handshake_counts():
    class _Late(FakeLink):
        async def write_gatt_char(self, _uuid, frame, response=False):
            self.writes.append(ble.frame_command_code(frame))
            if len(self.writes) == 1:
                asyncio.get_running_loop().call_later(
                    0.07, self.callback, None, _reply(ble.CMD_HANDSHAKE))
    link = _Late()

    async def test(listener, phases):
        await _until(phases, "ready")
        assert len(link.writes) == 2
    _run_opening(link, test, timeout=0.05)


def test_a_handshake_that_cannot_be_written_fails_the_session_once():
    link = FakeLink()
    link.fail_writes = True

    async def test(listener, phases):
        await _until(phases, "failed")
        await asyncio.sleep(0.02)
        assert phases == [("failed", {"reason": "connection_lost"})]
    _run_opening(link, test)


def test_a_link_that_also_fails_to_close_is_one_failure():
    link = FakeLink()
    link.ignored = 100
    real = _client_class

    def _bad_close(link):
        class _Client(real(link)):
            async def __aexit__(self, *_exc):
                raise RuntimeError("disconnect failed")
        return _Client

    async def test(listener, phases):
        await _until(phases, "failed")
        await asyncio.sleep(0.02)
        assert phases == [("failed", {"reason": "connection_lost"})]
    with patch(f"{__name__}._client_class", _bad_close):
        _run_opening(link, test)


def test_a_stopped_session_that_will_not_close_is_no_failure():
    link = FakeLink()
    link.ignored = 100
    real = _client_class

    def _bad_close(link):
        class _Client(real(link)):
            async def __aexit__(self, *_exc):
                raise RuntimeError("disconnect failed")
        return _Client

    async def test(listener, phases):
        while not link.writes:
            await asyncio.sleep(0.001)
        await listener.stop()
        assert phases == []
    with patch(f"{__name__}._client_class", _bad_close):
        _run_opening(link, test)


def test_what_arrives_before_the_session_is_ready_reaches_the_host():
    link, heard = FakeLink(), []

    async def test(listener, phases):
        await _until(phases, "ready")
        assert ble.CMD_HANDSHAKE in heard   # the only frame came before it
    _run_opening(link, test, raw=lambda decoded: heard.append(decoded["cmd"]))


def test_a_status_read_while_opening_does_not_take_the_handshakes_answer():
    link = FakeLink()
    link.ignored = 1

    async def test(listener, phases):
        while not link.writes:
            await asyncio.sleep(0.001)
        with pytest.raises(RuntimeError):
            await listener.read_status_snapshot(timeout=0.01)
        await _until(phases, "ready")
        assert link.writes == [ble.CMD_HANDSHAKE] * 2
    _run_opening(link, test)


def test_a_stop_just_after_the_answer_is_not_ready():
    link = FakeLink()

    async def test(listener, phases):
        while not link.writes:
            await asyncio.sleep(0.001)
        await asyncio.sleep(0.02)   # answered, and settling
        await listener.stop()
        assert phases == []
    _run_opening(link, test)


def test_a_refused_handshake_is_an_answer():
    # A machine that refuses everything is there all the same.
    link = FakeLink()
    link.answers[ble.CMD_HANDSHAKE] = 0x000040

    async def test(listener, phases):
        await _until(phases, "ready")
        assert link.writes == [ble.CMD_HANDSHAKE]
    _run_opening(link, test)


def test_a_link_that_drops_during_the_handshake_fails_after_that_send():
    link = FakeLink()
    link.ignored = 100
    link.is_connected = False

    async def test(listener, phases):
        await _until(phases, "failed")
        assert len(link.writes) == 1
        assert not any(p == "ready" for p, _ in phases)
    _run_opening(link, test)


def test_a_session_stopped_during_the_handshake_says_nothing():
    link = FakeLink()
    link.ignored = 100

    async def test(listener, phases):
        while not link.writes:
            await asyncio.sleep(0.001)
        await listener.stop()
        assert not listener.is_running
        assert not any(p in ("ready", "failed") for p, _ in phases)
        assert len(link.writes) == 1
    _run_opening(link, test)
