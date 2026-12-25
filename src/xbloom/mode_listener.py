"""Long-lived BLE listener for the live/streaming session (Method 2).

Unlike the connect-on-demand snapshot path (Method 1 —
``XBloomBleClient.read_status_snapshot``), this holds a ``BleakClient``
open for as long as the caller keeps the listener started. Auto-disconnects
after ``idle_timeout_s`` of silence on relevant notifications so the iOS
app can reclaim BLE.

This module is **host-agnostic** — it has no framework dependency.
All host coupling is injected by the caller:

    on_lifecycle(phase, payload) — sync callback for lifecycle transitions.
        phase ∈ {"connecting", "ready", "failed", "auto_stopped"}:
            "connecting"   {}                    — only on slow connect (>1s)
            "ready"        {"summary": {...}}     — connected, and the machine
                                                    answered the handshake; subclass
                                                    populates summary via
                                                    ``_read_initial_state()``
            "failed"       {"reason": <str>}      — reason ∈ {machine_not_found,
                                                    machine_busy, connection_lost}
            "auto_stopped" {"reason": "idle_timeout"} — idle timeout fired
        Host layers typically bridge these onto their own event bus.

    task_factory(coro, name) -> Task — optional. Spawns the long-lived run
        loop. Pass the host's long-lived background-task spawner if it has
        one (empirically the only kind that reliably delivers bleak
        notifications); when omitted, falls back to ``loop.create_task``.

Subclasses customise behaviour via three hooks:
    notification_filter — decide if a decoded notify is "interesting"
                          (returns event payload dict, or None to ignore)
    on_event            — async callback fired for each kept event
    _read_initial_state — async, returns summary dict for the "ready" phase
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable, Coroutine

from .ble import (
    CMD_EXECUTE, FFE1_UUID, FFE2_UUID, SETTLE_AFTER_ECHO_S,
    CommandRefused, CommandUnanswered, NotTheMachine, _build_frame, build_brew_frames,
    NOTIFY_MACHINE_INFO, NotificationAssembler, decode_notification, packet_handshake,
)

_LOGGER = logging.getLogger("xbloom.mode_listener")

# Tunables
IDLE_TIMEOUT_SEC = 300              # default: auto-stop after 5 min silence
                                    # (callers may override)
SLOW_CONNECT_THRESHOLD_SEC = 1.0    # only announce "connecting…" beyond this
INITIAL_STATE_TIMEOUT_SEC = 3.0     # how long to wait for RD_MachineInfo
HANDSHAKE_TIMEOUT_S = 3.0           # wait for its answer before sending it again,
                                    # as long as a brew step's: slow adapters
                                    # have taken more than 1.5 s
HANDSHAKE_ATTEMPTS = 3              # unanswered this often, the link is no use
HOLD_TICK_S = 1.0                   # how often the held session checks its link

NotificationFilter = Callable[[dict], "dict | None"]
LifecycleCallback = Callable[[str, dict], None]
TaskFactory = Callable[[Coroutine[Any, Any, None], str], "asyncio.Task"]


class XBloomModeListener:
    """Hold a BLE link, route filtered notifications to an async callback.

    Args:
        ble_device_resolver: async callable returning a BLEDevice (or None).
                             Called fresh on each ``start()`` so adapter routing
                             stays correct when devices rediscover.
        mode_name: short tag used in lifecycle phase routing ("connect", …).
        notification_filter: see module docstring.
        on_event: async callback invoked once per kept notification.
        on_lifecycle: sync callback for lifecycle transitions (see module
                      docstring). Called on the event loop thread.
        task_factory: optional spawner for the long-lived run loop; defaults
                      to ``loop.create_task``.
        idle_timeout_s: seconds of notification silence before auto-stopping.
    """

    def __init__(
        self,
        ble_device_resolver: Callable[[], Awaitable["object | None"]],
        mode_name: str,
        notification_filter: NotificationFilter,
        on_event: Callable[[dict], Awaitable[None]],
        on_lifecycle: LifecycleCallback,
        task_factory: TaskFactory | None = None,
        idle_timeout_s: float = IDLE_TIMEOUT_SEC,
        on_raw: Callable[[dict], None] | None = None,
        on_wrong_device: Callable[[str], None] | None = None,
    ) -> None:
        self._resolve_device = ble_device_resolver
        # Answered by the next status reply (read_status_snapshot).
        self._status_future = None
        self.mode_name = mode_name
        self._filter = notification_filter
        self._on_event = on_event
        self._on_lifecycle = on_lifecycle
        self._task_factory = task_factory
        self._idle_timeout_s = idle_timeout_s
        # Optional sync hook fired for EVERY decoded notification (before the
        # filter), so the caller can keep its status sensors/settings in
        # sync with the machine's frames during a held session — not just the
        # filtered knob/weight events. Scheduled on the loop (bleak calls us on a
        # worker thread). Injected → this module stays host-agnostic.
        self._on_raw = on_raw
        # Told the address when a connect lands on a device that is not the
        # machine (see XBloomBleClient).
        self._on_wrong_device = on_wrong_device

        self._loop: asyncio.AbstractEventLoop | None = None
        self._client = None       # bleak.BleakClient | None
        # Joins a frame the machine splits across two notifications.
        self._frames = NotificationAssembler()
        self._ble = None          # the XBloomBleClient holding the session
        # Why the link was found gone, once it was — the hold loop ends the
        # session on it rather than waiting out the idle timer.
        self._link_lost: str | None = None
        # Connected, but the machine has not answered the handshake.
        self._opening = False
        self._failed = False      # said so already: a session fails once
        self._task: asyncio.Task | None = None
        self._stop_evt = asyncio.Event()
        self._last_activity: float = 0.0
        # Seconds of silence after which the hold loop takes the link as lost,
        # or None while nobody asked (see watch_for_silence).
        self._silent_link_s: float | None = None
        # When the last notification of any kind arrived (time.monotonic).
        self._last_frame_at: float = 0.0

    # ---- Public API ---------------------------------------------------- #
    @property
    def is_running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> None:
        if self.is_running:
            return
        self._stop_evt.clear()
        self._link_lost = None
        self._failed = False
        # Capture the running loop here (start() runs on the host loop). The
        # bleak notification callback fires from a worker thread and needs
        # this reference to hand coroutines back to the loop.
        self._loop = asyncio.get_running_loop()
        coro = self._run()
        name = f"xbloom_{self.mode_name}_mode_listener"
        # Callers should inject a BACKGROUND task helper: ordinary task
        # spawns empirically failed to deliver bleak notifications, while
        # background-task helpers have lifecycle semantics designed for
        # long-lived monitors. Fall back to a plain loop task when no factory
        # is supplied (pure/testing use).
        if self._task_factory is not None:
            self._task = self._task_factory(coro, name)
        else:
            self._task = self._loop.create_task(coro)

    def watch_for_silence(self, seconds: float | None) -> None:
        """End the session when no notification arrives for `seconds`; None stops watching.

        A link can stay up while nothing comes over it. A host that knows the
        machine is meant to be talking — during a brew it sends its water total
        about every 200 ms — asks for this while it needs it. An idle session
        is not watched: whether a sleeping machine keeps sending is not known.
        """
        self._last_frame_at = time.monotonic()
        self._silent_link_s = seconds

    async def stop(self) -> None:
        self._stop_evt.set()
        task = self._task
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=5.0)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                task.cancel()
        await self._safe_disconnect()
        self._task = None

    async def send_live(self, frame: bytes) -> bool:
        """Write a command frame over the *held* session, fire-and-forget.

        For live knob-setting (e.g. dragging a grind-size slider) the official
        app writes without ACK-gating — gating would make the control lag — so
        we match that: a single unconfirmed write to FFE1 over the connection
        the session already holds. Returns False if no session is active (the
        caller then treats the value as a plain setpoint).
        """
        client = self._client
        if client is None:
            return False
        try:
            await client.write_gatt_char(FFE1_UUID, frame, response=False)
            return True
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("[%s mode] send_live failed: %s", self.mode_name, err)
            self._link_lost = str(err)
            return False

    async def send_confirmed(self, name: str, frame: bytes) -> bool:
        """Write a command over the *held* session and wait for its answer.

        For a discrete action — a pour, a grind — rather than a knob being
        dragged. The machine takes one connection at a time, so a host holding
        a session must send such commands over it: opening a second link for
        them tears the session down. Confirmation is the same as a one-shot
        command's: True when accepted, False when no answer came, and
        :class:`~xbloom.ble.CommandRefused` when the machine refused it. The
        command is re-sent only while the machine is asleep, never while it is
        awake — a re-send could repeat a pour it did start.
        """
        ble = self._ble
        if ble is None:
            raise RuntimeError(f"[{self.mode_name} mode] no session holds the link")
        try:
            return await ble.write_confirmed(name, frame, retry_only_when_sleeping=True)
        except CommandRefused:
            raise
        except Exception as err:  # noqa: BLE001
            self._link_lost = str(err)
            raise

    async def read_status_snapshot(self, timeout: float = 4.0) -> dict | None:
        """Send the handshake over the *held* session and return its status reply.

        The status reply (40521) comes once per handshake, so a session sees
        the machine's readings as they were when it connected. A handshake
        sent again brings fresh ones without a second link. None when no reply
        came in time.
        """
        import asyncio


        loop = self._loop
        if self._ble is None or loop is None or self._opening:
            # Still opening, its own handshake brings the reply, and a second
            # one would take the answer that one is waiting for.
            raise RuntimeError(f"[{self.mode_name} mode] no session holds the link")
        pending = self._status_future
        if pending is not None and not pending.done():
            # A read already asked: its reply answers this one too.
            try:
                return await asyncio.wait_for(asyncio.shield(pending), timeout)
            except asyncio.TimeoutError:
                return None
        future = self._status_future = loop.create_future()
        try:
            await self.send_confirmed("handshake", packet_handshake())
            return await asyncio.wait_for(asyncio.shield(future), timeout)
        except asyncio.TimeoutError:
            return None
        finally:
            if self._status_future is future:
                self._status_future = None

    def _resolve_status(self, decoded: dict) -> None:
        future = self._status_future
        if future is not None and not future.done():
            future.set_result(decoded)

    async def send_brew(self, recipe: dict) -> None:
        """Send a recipe brew over the *held* session.

        The same sequence as :meth:`XBloomBleClient.brew`, minus the handshake,
        which the session already sent when it connected: bypass+dose, set-cup,
        recipe, execute, each only once the machine accepted the last. Closing
        the session to brew on a link of its own cost a disconnect, a connect
        and a handshake before the first step.

        Raises :class:`~xbloom.ble.CommandRefused` when the machine refuses a
        step and :class:`~xbloom.ble.CommandUnanswered` when one gets no reply;
        either way execute is never sent. Returns once execute is accepted.
        """
        await self.send_prepare(recipe)
        await self.send_start()

    async def send_prepare(self, recipe: dict) -> None:
        """Send a recipe without starting it: bypass+dose, set-cup, recipe.

        The official app does this on its first tap and sends execute alone on
        the second, once the cup is placed, so the start is one round trip.
        A recipe sent over one already prepared replaces it, as in the app.
        """
        frames = build_brew_frames(recipe)[1:4]
        for name, frame in zip(("bypass+dose", "set_cup", "recipe"), frames):
            await self._confirmed_step(name, frame)
        _LOGGER.info(
            "[%s mode] recipe '%s' prepared over the held session",
            self.mode_name, recipe.get("name"),
        )

    async def send_start(self) -> None:
        """Start the recipe the machine was last sent (execute)."""
        await self._confirmed_step("execute", _build_frame(CMD_EXECUTE))
        _LOGGER.info("[%s mode] brew started over the held session", self.mode_name)

    async def _confirmed_step(self, name: str, frame: bytes) -> None:
        ble = self._ble
        if ble is None:
            raise RuntimeError(f"[{self.mode_name} mode] no session holds the link")
        from . import ble as _ble

        try:
            accepted = await ble.write_confirmed(
                name, frame,
                timeout=_ble.BREW_STEP_TIMEOUT_S, max_attempts=_ble.BREW_STEP_ATTEMPTS,
            )
        except CommandRefused:
            raise
        except Exception as err:  # noqa: BLE001
            self._link_lost = str(err)
            raise
        if not accepted:
            raise CommandUnanswered(name)
        await asyncio.sleep(SETTLE_AFTER_ECHO_S)

    # ---- Subclass hooks ------------------------------------------------ #
    async def _read_initial_state(self) -> dict:
        """Override to populate the ``summary`` field of the "ready" phase.

        Default: empty dict (Scale Mode has no summary — the next stable
        weight will fire on its own).
        """
        return {}

    # ---- Internals ----------------------------------------------------- #
    async def _run(self) -> None:
        """All BLE work happens inside a single ``async with XBloomBleClient``
        — the pattern that empirically receives notifications. Splitting
        connect and wait into separate methods (with manual __aenter__)
        silently broke notification delivery, so we keep them in the same
        coroutine scope.
        """
        from .ble import XBloomBleClient

        # Resolve device first (no BLE traffic yet).
        device = await self._resolve_device()
        if device is None:
            self._fail("machine_not_found")
            _LOGGER.warning("[%s mode] machine not found", self.mode_name)
            return

        # Slow-connect detection: schedule a "connecting…" announcement
        # if connect takes >1s, cancel if it finishes faster.
        assert self._loop is not None
        slow_handle = self._loop.call_later(
            SLOW_CONNECT_THRESHOLD_SEC,
            lambda: self._on_lifecycle("connecting", {}),
        )

        try:
            ble = XBloomBleClient(device, on_wrong_device=self._on_wrong_device)
            async with ble:
                slow_handle.cancel()
                self._client = ble._client  # noqa: SLF001
                self._ble = ble
                self._opening = True

                # Local sync callback — proven-working pattern. Holds
                # reference via closure.
                listener = self
                def _raw_callback(_char, data):  # noqa: ANN001
                    listener._on_notify(_char, data)
                self._raw_callback = _raw_callback

                try:
                    # A new subscription starts on a fresh frame.
                    self._frames.reset()
                    await self._client.start_notify(FFE2_UUID, _raw_callback)
                    _LOGGER.debug(
                        "[%s mode] start_notify FFE2 ok", self.mode_name,
                    )
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "[%s mode] start_notify failed: %s",
                        self.mode_name, err,
                    )
                    self._fail("connection_lost")
                    return

                # Yield to the loop a few times so bleak's notification
                # reader task can fully initialize before we send the
                # handshake. Without this gap the reader misses the
                # first response burst (theory).
                for _ in range(5):
                    await asyncio.sleep(0)
                await asyncio.sleep(0.2)

                if not await self._handshake(ble):
                    if not self._stop_evt.is_set():
                        self._fail("connection_lost")
                    return
                self._opening = False

                # Initial-state summary (subclass hook).
                try:
                    summary = await asyncio.wait_for(
                        self._read_initial_state(),
                        timeout=INITIAL_STATE_TIMEOUT_SEC,
                    )
                except Exception:  # noqa: BLE001
                    summary = {}

                self._on_lifecycle("ready", {"summary": summary})
                _LOGGER.info(
                    "[%s mode] ready (summary=%s)",
                    self.mode_name, summary,
                )
                self._last_activity = time.monotonic()
                self._last_frame_at = self._last_activity

                # Hold the connection — sleep in a tight loop so
                # notifications keep flowing. Auto-stop after the
                # configured idle window (D-33).
                while not self._stop_evt.is_set():
                    await asyncio.sleep(HOLD_TICK_S)
                    if self._link_lost is None and not getattr(
                        self._client, "is_connected", True,
                    ):
                        self._link_lost = "disconnected"
                    silent_s = self._silent_link_s
                    if (self._link_lost is None and silent_s is not None
                            and time.monotonic() - self._last_frame_at > silent_s):
                        self._link_lost = f"no frame for {int(silent_s)}s"
                    if self._link_lost is not None:
                        # Another connection took the machine, or it went out
                        # of range. Looking alive until the idle timer would
                        # leave the host showing a screen nobody is on.
                        _LOGGER.warning(
                            "[%s mode] link lost (%s) — ending the session",
                            self.mode_name, self._link_lost,
                        )
                        self._fail("connection_lost")
                        break
                    idle = time.monotonic() - self._last_activity
                    if idle > self._idle_timeout_s:
                        _LOGGER.info(
                            "[%s mode] idle %ds — auto-stopping listener",
                            self.mode_name, int(idle),
                        )
                        self._on_lifecycle(
                            "auto_stopped", {"reason": "idle_timeout"},
                        )
                        break
        except Exception as err:  # noqa: BLE001
            slow_handle.cancel()
            reason = self._classify_connect_error(err)
            _LOGGER.warning(
                "[%s mode] run failed: %s (%s)",
                self.mode_name, err, reason,
            )
            # Stopped on purpose, a link that will not close is not a failure.
            if not self._stop_evt.is_set():
                self._fail(reason)
        finally:
            self._client = None
            self._ble = None
            self._opening = False

    def _fail(self, reason: str) -> None:
        """Say the session failed, once: closing a bad link can fail too."""
        if not self._failed:
            self._failed = True
            self._on_lifecycle("failed", {"reason": reason})

    async def _handshake(self, ble) -> bool:
        """Send the handshake until the machine answers it.

        It sends nothing and takes no command before that, and a handshake
        sent as the link opens can go unanswered. False when it never answered,
        the link failed, or the session was stopped meanwhile.
        """
        # One send at a time, so a stop or a dropped link is noticed between
        # them; a late answer to one counts for the next.
        for _ in range(HANDSHAKE_ATTEMPTS):
            try:
                answered = await ble.write_confirmed(
                    "handshake", packet_handshake(),
                    timeout=HANDSHAKE_TIMEOUT_S, max_attempts=1,
                )
            except CommandRefused:
                answered = True   # an answer all the same: the machine is there
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("[%s mode] handshake failed: %s", self.mode_name, err)
                return False
            if answered:
                await asyncio.sleep(SETTLE_AFTER_ECHO_S)
            if self._stop_evt.is_set():
                return False
            if answered:
                return True
            if not getattr(self._client, "is_connected", True):
                break
        _LOGGER.warning(
            "[%s mode] the machine did not answer the handshake", self.mode_name)
        return False

    # _connect_and_subscribe is GONE — all BLE work happens inline
    # inside _run's `async with XBloomBleClient` block (see above).

    def _on_notify(self, _char, data: bytes) -> None:
        self._last_frame_at = time.monotonic()
        # One notification can carry several frames; each is handled in order.
        for frame in self._frames.feed(bytes(data)):
            self._on_frame(frame)

    def _on_frame(self, frame: bytes) -> None:
        ble = self._ble
        if ble is not None:
            # Lets send_confirmed hear the answer to what it wrote.
            ble.note_reply(frame)
        try:
            decoded = decode_notification(frame)
        except Exception:  # noqa: BLE001
            return
        if decoded is None:
            return
        cmd = decoded.get("cmd")
        if (cmd == NOTIFY_MACHINE_INFO and self._status_future is not None
                and self._loop is not None):
            # Answers read_status_snapshot; bleak calls this from its thread.
            self._loop.call_soon_threadsafe(self._resolve_status, decoded)
        if cmd not in (20501, 40523):
            _LOGGER.debug(
                "[%s mode] notify cmd=%s decoded=%s",
                self.mode_name, cmd, decoded,
            )
        # Forward every raw decode to the host (before the filter) so status
        # sensors / settings stay in sync with the machine during the session.
        # Runs on the loop — bleak invoked us from a worker thread.
        if self._on_raw is not None and self._loop is not None:
            try:
                self._loop.call_soon_threadsafe(self._on_raw, decoded)
            except Exception:  # noqa: BLE001
                _LOGGER.exception("[%s mode] on_raw failed", self.mode_name)
        event = self._filter(decoded)
        if event is None:
            return
        # Don't log the scale weight and water volume streams as "knob change"
        # — that floods the log. Only log events outside those streams.
        if cmd not in (20501, 40523):
            _LOGGER.info(
                "[%s mode] event cmd=%s → %s",
                self.mode_name, cmd, event,
            )
        self._last_activity = time.monotonic()
        # bleak invokes us from a worker thread, so hand the coroutine to the
        # captured event loop. Dispatch exactly once — a prior duplicate call
        # here fired every event twice.
        loop = self._loop
        if loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(self._on_event(event), loop)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("[%s mode] on_event failed", self.mode_name)

    async def _safe_disconnect(self) -> None:
        """No-op — the `async with` in _run handles disconnect for us.
        Kept for backward compatibility with stop()."""
        return

    @staticmethod
    def _classify_connect_error(err: Exception) -> str:
        """Map raw BLE exception text to a simplified user-facing reason."""
        if isinstance(err, NotTheMachine):
            return "machine_not_found"
        msg = str(err).lower()
        if "not found" in msg or "no devices" in msg or "not discovered" in msg:
            return "machine_not_found"
        if (
            "permitted" in msg or "busy" in msg or "in use" in msg
            or "already" in msg
        ):
            return "machine_busy"
        return "connection_lost"
