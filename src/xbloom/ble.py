"""BLE protocol implementation for the xBloom Studio coffee machine.

Builds and sends the EasyMode (Auto Mode A) brew command sequence over BLE.
Protocol details were determined by observing the machine's own BLE traffic.

Usage (from an async context):
    client = XBloomBleClient(bluetooth_name="XBLOOM ABC123")
    async with client:
        await client.brew(recipe, the_code, the_max, the_min)

Public API:
    XBloomBleClient(bluetooth_name, *, timeout=10.0)
    async brew(recipe, the_code_hex, the_max, the_min)
    async disconnect()

Events fired on FFE3:
    RD_ENJOY (40512) — brew complete; caller should listen via on_enjoy callback.
"""
from __future__ import annotations

import logging
import math
import struct
from typing import Callable, Awaitable

from . import spec

log = logging.getLogger("xbloom.ble")

# ---------------------------------------------------------------------------
# BLE characteristic UUIDs / handles (from the device's GATT table)
# ---------------------------------------------------------------------------
FFE1_UUID    = "0000ffe1-0000-1000-8000-00805f9b34fb"   # TXD  — phone → machine (write)
FFE2_UUID    = "0000ffe2-0000-1000-8000-00805f9b34fb"   # RXD  — machine → phone (notify, silent)

# The command codes written to FFE1 are defined canonically below as CMD_*
# (CMD_HANDSHAKE 8100, CMD_BYPASS_DOSE 8102, CMD_SET_CUP 8104, CMD_RECIPE_GRIND
# 8001, CMD_EXECUTE 8002); the FFE3 notification codes as NOTIFY_* (40502 …).

# NOTE: the machine-activity (cmd 8023) state codes live in ble_entities.py as
# ACTIVITY_BREWING/BREW_DONE (34/36) — the only place they're used.
# Confirmed live on 2026-07-12: 1=home/idle, 3=brewer, 65=auto, 4/5=scale settle,
# 29=session start, 30/34/35/16/36=brew-phase transitions. No "7" observed.


# ---------------------------------------------------------------------------
# CRC16-Kermit (confirmed against all 5 captured BLE frames)
# Polynomial: 0x8408 (reflected 0x1021), init=0x0000
# ---------------------------------------------------------------------------
def _crc16(data: bytes) -> int:
    crc = 0
    for b in data:
        crc ^= b
        for _ in range(8):
            crc = (crc >> 1) ^ 0x8408 if crc & 1 else crc >> 1
    return crc


# ---------------------------------------------------------------------------
# Frame builder
# Format: 58 01 01 [code 2B LE] [total_len 4B LE] 01 [data N×4B LE] [CRC16 2B LE]
# total_len = 12 + len(data_bytes)   (min frame = 12 bytes with zero data ints)
# data may be N integers (each 4B LE) OR raw bytes (for the recipe blob).
# ---------------------------------------------------------------------------
def _build_frame(
    code: int,
    data_ints: list[int] | None = None,
    raw_bytes: bytes | None = None,
    *,
    frame_type: int = 1,
) -> bytes:
    """Build a complete BLE command frame for FFE1.

    Args:
        code: Command code (e.g. CMD_HANDSHAKE = 8100).
        data_ints: Optional list of integers; each encoded as 4-byte little-endian.
        raw_bytes: Optional raw byte payload (used for CMD_RECIPE_GRIND / theCode
                   and Type-2 packets like mode switch / slot write).
                   Mutually exclusive with data_ints.
        frame_type: 1 (default) for Type-1 packets — `58 01 01 …` header. Most
                    commands. 2 for Type-2 packets — `58 01 02 …` header. Used
                    for mode switch (cmd 11511) and slot writer (cmd 11510).

    Returns:
        Complete frame bytes including CRC16.
    """
    if raw_bytes is not None:
        data_body = raw_bytes
    elif data_ints:
        data_body = b"".join(struct.pack("<I", i & 0xFFFFFFFF) for i in data_ints)
    else:
        data_body = b""

    total_len = 12 + len(data_body)
    header = (
        bytes([0x58, 0x01, frame_type & 0xFF])
        + struct.pack("<H", code)
        + struct.pack("<I", total_len)
        + bytes([0x01])
    )
    payload = header + data_body
    crc = _crc16(payload)
    return payload + struct.pack("<H", crc)


# ---------------------------------------------------------------------------
# Constants in command 8100 (handshake/MTU). Originally we thought these
# were a derived "grind step" — they are not. The official Android app sends
# the literal pair [185, 1] on every brew regardless of grinder settings.
# ---------------------------------------------------------------------------
HANDSHAKE_DATA = [185, 1]


# ---------------------------------------------------------------------------
# Local recipe encoder — produces the BLE recipe blob (theCode equivalent)
# WITHOUT calling the cloud tuGetRecipeCode endpoint.
#
# The trailing 2 bytes are not a CRC: they are [grinder_size, ratio × 10]
# metadata.
# ---------------------------------------------------------------------------

# Pattern code: xBloom API `pattern` integer -> BLE wire byte. The mapping and
# its confirmation (app UI + live voice-box announcements) live in spec.py.
_API_PATTERN_TO_BLE = spec.PATTERN_API_TO_BYTE


def _vibration_code(before: bool, after: bool) -> int:
    """Encode the per-pour vibration flags into one byte.
    Bit 0 = vibrate before pour, bit 1 = vibrate after pour."""
    return (1 if before else 0) | (2 if after else 0)


def _f32(value: float) -> float:
    """Round a Python (float64) value to IEEE-754 single precision.

    The machine's firmware does its recipe-consistency arithmetic in float32,
    so we must emulate that exact precision to predict what it will accept.
    """
    return struct.unpack("<f", struct.pack("<f", float(value)))[0]


def _gate_consistent_volumes(
    src_vols: list[float], dose_i: int
) -> tuple[list[int], int]:
    """Quantise pour volumes so the recipe blob PASSES the firmware's gate.

    The machine only commits a recipe — including its grind-size target — when
    the blob is internally consistent in the firmware's own float32 math
    (recipe handler ~fw:2195-2214):

        trunc( (ratio_byte / 10) * dose ) == Σ(wire pour volumes)

    If it fails, the machine keeps its PREVIOUS grind target and brews the new
    pours at the STALE grind size (the grind-size bug). The cloud/app always
    send self-consistent blobs; so must we.

    Returns ``(integer wire volumes, ratio_byte)``. With dose/volumes unknown
    it falls back to plain rounding and a 0 ratio byte.
    """
    total_water = sum(src_vols)
    if dose_i <= 0 or total_water <= 0 or not src_vols:
        return [int(round(v)) for v in src_vols], 0

    # 1) Pick a ratio byte whose float32 product is an UNAMBIGUOUS integer
    #    (floor == round-half-up → identical whether the firmware truncates or
    #    rounds), and take that integer as the target wire-volume total. Search
    #    outward from the ideal ratio×10 so the water shift stays sub-ml.
    r0 = int(round((total_water / dose_i) * 10))
    chosen_r, target_total = None, None
    for r in (r0, r0 + 1, r0 - 1, r0 + 2, r0 - 2):
        if r <= 0 or r > 0xFF:
            continue
        prod = _f32(_f32(_f32(r) / _f32(10.0)) * _f32(dose_i))
        if int(prod) == int(prod + 0.5):          # floor == round-half-up
            chosen_r, target_total = r, int(prod)
            break
    if target_total is None:                       # fall back to firmware trunc
        chosen_r = max(1, min(0xFF, r0))
        target_total = int(_f32(_f32(_f32(chosen_r) / _f32(10.0)) * _f32(dose_i)))

    # 2) Apportion that integer total across the pours by largest remainder,
    #    so each pour keeps its share (brew shape) and the wire volumes sum to
    #    EXACTLY the gate's target.
    ideal = [v * target_total / total_water for v in src_vols]
    int_vols = [int(x) for x in ideal]             # floor (all non-negative)
    deficit = target_total - sum(int_vols)
    if deficit > 0:
        order = sorted(
            range(len(ideal)), key=lambda i: ideal[i] - int_vols[i], reverse=True
        )
        for i in order[:deficit]:
            int_vols[i] += 1
    return int_vols, chosen_r & 0xFF


# A ratio byte is tenths, so one byte carries at most 25.5 x the dose.
_MAX_WIRE_RATIO = 0xFF / 10
# The highest dose `tea_wire_dose` tries.
_MAX_WIRE_DOSE = 0xFF


def _pour_volumes(pours: list[dict]) -> list[float]:
    return [max(0.0, float(p.get("volume_ml", 0) or 0)) for p in pours]


def tea_wire_dose(volumes: list[float], dose_g: float) -> int | None:
    """Smallest whole dose >= `dose_g` that sends all of a tea's water.

    A tea's water is set per pour, not by dose x ratio, so the gate in
    `_gate_consistent_volumes` would scale it down to the dose. The grinder
    is off for a tea, so the dose only feeds the ratio byte and can be raised
    until the gate keeps the whole total, shared out over the pours as for a
    coffee. None if no dose up to 255 does.
    """
    total = round(sum(volumes))
    start = max(1, math.ceil(dose_g), math.ceil(total / _MAX_WIRE_RATIO))
    for candidate in range(start, _MAX_WIRE_DOSE + 1):
        if sum(_gate_consistent_volumes(volumes, candidate)[0]) == total:
            return candidate
    return None


def recipe_as_sent(recipe: dict) -> dict | None:
    """The recipe as the machine must get it, or None for a tea whose water
    no dose can carry.

    A tea pours with the grinder off and a dose raised to keep its water
    (see `tea_wire_dose`). Other recipes are returned as they are.
    """
    if recipe.get("cup_type") != spec.TEA_CUP_API:
        return recipe
    volumes = _pour_volumes(recipe.get("pours") or [])
    dose = tea_wire_dose(volumes, float(recipe.get("dose_g") or 0))
    if dose is None:
        return None
    return {
        **recipe,
        "grinder_size_enabled": 2,
        "grinder_size": 0,
        "rpm": 0,
        "dose_g": dose,
    }


def _sendable(recipe: dict) -> dict:
    sent = recipe_as_sent(recipe)
    if sent is None:
        total = round(sum(_pour_volumes(recipe.get("pours") or [])))
        raise ValueError(f"no dose sends a tea's {total} ml; change its water")
    return sent


def encode_recipe_blob(
    pours: list[dict],
    *,
    grinder_size: int = 0,
    dose_g: float = 0,
    rpm: int = 0,
) -> bytes:
    """Build the recipe blob the machine reads (the `theCode` payload).

    Args:
        pours: list of pour dicts using xBloom API field names:
                 volume_ml (float), temperature_c (float|int),
                 pause_s (int seconds AFTER this pour),
                 pattern (int 1-3 from API; 1=centered, 2=spiral, 3=circular),
                 flow_rate (float; e.g. 3.0, 3.5),
                 agitate_before (int; 1=ON, 2=OFF),
                 agitate_after  (int; 1=ON, 2=OFF).
        grinder_size: 0 = grinder OFF, 1-80 = grind size (firmware requires
                      size+30 < 111, i.e. size ≤ 80; clamped below).
        dose_g: coffee dose in grams — REQUIRED to compute the ratio tail byte.
        rpm: grinder RPM. Goes into byte[2] of the FIRST pour's timing block;
             other pours get 0.

    Returns:
        Raw bytes (length-prefixed payload + 2 trailing metadata bytes), ready
        to drop into a CMD_RECIPE_GRIND / CMD_RECIPE_NO_GRIND frame.
    """
    # Quantise the pour volumes so the finished blob passes the firmware's
    # float32 recipe-consistency gate (see _gate_consistent_volumes). The dose
    # here MUST match the value sent in the 8102 frame — build_brew_frames sends
    # int(round(dose_g)) — so we round identically. This replaces the old
    # per-pour int() truncation, which desynced Σ(volumes) from the ratio byte
    # and made the machine silently reject the recipe (keeping the stale grind).
    dose_i = int(round(float(dose_g))) if dose_g else 0
    src_vols = _pour_volumes(pours)
    int_vols, ratio_x10 = _gate_consistent_volumes(src_vols, dose_i)

    parts: list[int] = []
    for i, pour in enumerate(pours):
        volume = int_vols[i] if i < len(int_vols) else 0
        temp = int(pour.get("temperature_c", 93))
        api_pattern = int(pour.get("pattern", 1))
        pattern = _API_PATTERN_TO_BLE.get(api_pattern, 0)
        vib = _vibration_code(
            int(pour.get("agitate_before", 2)) == 1,
            int(pour.get("agitate_after", 2)) == 1,
        )
        flow_byte = int(round(float(pour.get("flow_rate", 3.0)) * 10)) & 0xFF
        post_wait = int(pour.get("pause_s", 0))

        # SubStep block: encode volume in ≤127 ml chunks (machine limit).
        if volume > 127:
            for _ in range(volume // 127):
                parts.extend([127, temp, pattern, vib])
            remainder = volume % 127
            if remainder:
                parts.extend([remainder, temp, pattern, vib])
        else:
            parts.extend([volume, temp, pattern, vib])

        # Timing block: [post_wait_neg, 0x00, rpm_or_0, flow_rate × 10]
        post_wait_neg = (-post_wait) & 0xFF
        rpm_byte = (int(rpm) & 0xFF) if i == 0 else 0
        parts.extend([post_wait_neg, 0, rpm_byte, flow_byte])

    data_bytes = bytes(parts)
    length_byte = len(data_bytes) & 0xFF
    # Trailing metadata: [grinder_size, ratio_byte]. The ratio byte is chosen by
    # _gate_consistent_volumes so that trunc((ratio_byte/10) * dose) == Σ(wire
    # volumes) in the firmware's float32 math — the condition the machine gates
    # the grind-size commit on. No 8006 pre-position frame is used (or wanted:
    # it corrupts machine state, fw:2637-2646); repositioning is EXECUTE's job
    # once the recipe commits.
    grinder_byte = min(int(grinder_size), 80) & 0xFF   # fw requires size ≤ 80
    return bytes([length_byte]) + data_bytes + bytes([grinder_byte, ratio_x10 & 0xFF])


# ---------------------------------------------------------------------------
# Additional commands beyond the EasyMode-only set above
# ---------------------------------------------------------------------------
CMD_BYPASS_DOSE     = 8102   # 0x1FA6 — bypass volume/temp + dose (3 ints)
CMD_SET_CUP         = 8104   # 0x1FA8 — cup weight range theMax/theMin (2 floats as int bits)
CMD_RECIPE_GRIND    = 8001   # 0x1F41 — recipe blob WHEN grinder is enabled
CMD_RECIPE_NO_GRIND = 8004   # 0x1F44 — recipe blob WHEN grinder is disabled
CMD_EXECUTE         = 8002   # 0x1F42 — start brew (no data)
CMD_HANDSHAKE       = 8100   # 0x1FA4 — initial handshake / MTU
CMD_BREWER_START    = 4506   # 0x119A — standalone brewer start


def cup_type_range(cup_type: int) -> tuple[float, float]:
    """Return (theMax, theMin) cup weight-range defaults for a cupType integer."""
    return spec.CUP_WEIGHT_RANGE.get(int(cup_type), spec.CUP_WEIGHT_RANGE_DEFAULT)


def _float_to_int_bits(f: float) -> int:
    """Reinterpret float bits as unsigned int (Java Float.floatToIntBits equivalent)."""
    return struct.unpack("<I", struct.pack("<f", float(f)))[0]


def build_brewer_standalone_frame(
    flow_rate_mls: float,
    volume_ml: float,
    temp_c: float,
    water_feed: int,   # 0=tank, 1=tap
    pattern_code: int, # 0=centered, 1=circular, 2=spiral
) -> bytes:
    """Build the BLE frame for a standalone brewer command (CMD_BREWER_START / 4506).

    Args:
        flow_rate_mls: Flow rate in ml/s (e.g. 3.0). Encoded as float bits of (value × 10).
        volume_ml: Target brew volume in ml (e.g. 250.0). Encoded as float bits of (value × 10).
        temp_c: Brew temperature in °C (e.g. 93.0). Encoded as float bits of (value × 10).
        water_feed: Water source — 0 = tank, 1 = tap.
        pattern_code: Pour pattern — 0 = centered, 1 = circular, 2 = spiral.

    Returns:
        Complete BLE frame bytes (header + payload + CRC16) for FFE1.

    Raises:
        ValueError: ``volume_ml`` is outside ``spec.FIELDS["brewer_volume_ml"]``.
            The pour ends when the flow meter reaches the target, so a target
            of zero gives it nothing to stop at.
    """
    volume_range = spec.FIELDS["brewer_volume_ml"]
    if not volume_range.min <= volume_ml <= volume_range.max:
        raise ValueError(
            f"brewer volume {volume_ml} ml is outside "
            f"{volume_range.min:g}-{volume_range.max:g} ml"
        )
    params = [
        _float_to_int_bits(flow_rate_mls * 10),
        _float_to_int_bits(volume_ml * 10),
        _float_to_int_bits(temp_c * 10),
        int(water_feed),
        int(pattern_code),
    ]
    return _build_frame(CMD_BREWER_START, params)


# ---------------------------------------------------------------------------
# Build the brew packet sequence ENTIRELY LOCALLY — no cloud call needed.
# Frame order matches the official Android app's HCI capture.
# ---------------------------------------------------------------------------
def build_brew_frames(recipe: dict) -> list[bytes]:
    """Return the ordered BLE frames to brew `recipe`. No cloud call needed.

    Required recipe keys (from xBloom API or share-link recipe):
        dose_g (float), grinder_size (float|int), rpm (int),
        cup_type (int 1-4), pours: [
            {volume_ml, temperature_c, pattern, flow_rate,
             pause_s, agitate_before, agitate_after}, ...
        ]

    A tea (cup_type 4) is sent with the grinder off and its dose raised so
    all of its water reaches the machine (see `recipe_as_sent`).

    Returns 6 frames in send order:
        1. Handshake (8100, [185, 1])
        2. Bypass + dose (8102, [0, 0, dose_g])
        3. Set cup range (8104, [theMax_bits, theMin_bits])
        4. Recipe blob (8001 if grinder enabled, 8004 if not)
        5. Execute brew (8002, no data)

    Raises:
        ValueError: a tea whose water no dose can carry.
    """
    recipe = _sendable(recipe)
    dose_g = int(round(float(recipe.get("dose_g", 0))))
    grinder_size = int(float(recipe.get("grinder_size", 0)))
    grinder_enabled = int(recipe.get("grinder_size_enabled", 1))
    rpm = int(recipe.get("rpm", 0))
    cup_type = int(recipe.get("cup_type", 3))  # default 3 = "other"
    pours = recipe.get("pours", []) or []

    # Frame 1: handshake — constant [185, 1] regardless of recipe.
    f_handshake = _build_frame(CMD_HANDSHAKE, list(HANDSHAKE_DATA))

    # Frame 2: bypass + dose. Bypass disabled (0,0); dose communicated to machine.
    f_bypass = _build_frame(CMD_BYPASS_DOSE, [0, 0, dose_g])

    # Frame 3: cup weight range — defaults per cup type.
    cup_max, cup_min = cup_type_range(cup_type)
    cup_max_bits = struct.unpack("<I", struct.pack("<f", float(cup_max)))[0]
    cup_min_bits = struct.unpack("<I", struct.pack("<f", float(cup_min)))[0]
    f_cup = _build_frame(CMD_SET_CUP, [cup_max_bits, cup_min_bits])

    # Frame 4: recipe blob — built locally.
    use_grinder = grinder_enabled == 1 and grinder_size > 0
    blob = encode_recipe_blob(
        pours,
        grinder_size=grinder_size if use_grinder else 0,
        dose_g=dose_g,
        rpm=rpm if use_grinder else 0,
    )
    cmd_recipe = CMD_RECIPE_GRIND if use_grinder else CMD_RECIPE_NO_GRIND
    f_recipe = _build_frame(cmd_recipe, raw_bytes=blob)

    # Frame 5: execute.
    f_execute = _build_frame(CMD_EXECUTE)

    log.debug(
        "Brew frames built for '%s': dose=%dg grinder=%s rpm=%d cup_type=%d "
        "blob=%dB cmd=%d",
        recipe.get("name"), dose_g,
        f"{grinder_size}" if use_grinder else "OFF",
        rpm, cup_type, len(blob), cmd_recipe,
    )
    return [f_handshake, f_bypass, f_cup, f_recipe, f_execute]


# ---------------------------------------------------------------------------
# Simple-command codes (Type-1 packets, no parameters)
# ---------------------------------------------------------------------------
CMD_TARE          = 8500   # 0x2134 — zero the scale
CMD_BACK_TO_HOME  = 8022   # 0x1F56 — home, but ONLY from home/standby: the fw
                           #   handler is state-gated and SILENTLY REJECTS 8022
                           #   from a live module screen (fw:1847-1867). To leave
                           #   a module, use the QUIT commands below.
CMD_QUIT_GRINDER  = 8012   # 0x1F4C — leave grinder screen → home (app back-press)
CMD_QUIT_BREWER   = 8013   # 0x1F4D — leave brewer screen → home
CMD_QUIT_SCALE    = 8014   # 0x1F4E — leave scale screen → home
CMD_QUIT_RECIPE   = 8017   # 0x1F51 — APP_RECIPE_START_QUIT, "exit recipe start
                           #   screen": what the Android app sends when its
                           #   place-your-cup dialog is dismissed after a recipe
                           #   was sent and before execute (RecipeDetailActivity,
                           #   BleCodeFactory.quitRecipeStart). The firmware
                           #   routes it to the same quit handler as 8012-8014
                           #   (fw:1769-1783); not yet seen on the machine.
# Full-process (recipe/auto) brew controls — confirmed from the Android app's
# AppJ15AutoManager (pause/restart/stop), which drives exactly the kind of brew
# start_brew runs. These are DISTINCT from the standalone-brewer controls
# (APP_BREWER_PAUSE 8019 / APP_BREWER_RESTART 8021 / APP_BREWER_STOP 4507),
# which apply to manual water pours, not a recipe. Pausing our recipe brew with
# 40518 but resuming/stopping with the standalone codes was a mismatch.
CMD_BREW_PAUSE    = 40518  # 0x9E46 — 全流程冲泡暂停 (full-process brew pause)
CMD_BREW_RESUME   = 40524  # 0x9E4C — 暂停之后开始 (resume after pause)
CMD_BREW_STOP     = 40519  # 0x9E47 — 全流程冲泡停止 (full-process brew stop)


def packet_handshake() -> bytes:
    """Build the handshake frame (cmd 8100). The machine answers every one with
    its status reply (40521), and starts sending notifications to this link."""
    return _build_frame(CMD_HANDSHAKE, list(HANDSHAKE_DATA))


def packet_tare() -> bytes:
    """Build the BLE frame that zeroes the scale (cmd 8500, no data)."""
    return _build_frame(CMD_TARE)


def packet_back_to_home() -> bytes:
    """Build the BLE frame that returns the machine UI to home (cmd 8022).

    NOTE: 8022 is only accepted from home/standby — the firmware rejects it from
    a live module screen. Use packet_quit_{grinder,brewer,scale}() to leave a
    module. Callers that don't know the current screen should prefer the quit
    matching sensor.xbloom_studio_current_module (see handle_back_to_home).
    """
    return _build_frame(CMD_BACK_TO_HOME)


def packet_quit_grinder() -> bytes:
    """Leave the grinder screen → home (cmd 8012, the app's grinder back-press).
    Unlike 8022 this IS accepted while on a module screen (fw:1769-1783)."""
    return _build_frame(CMD_QUIT_GRINDER)


def packet_quit_brewer() -> bytes:
    """Leave the brewer screen → home (cmd 8013, the app's brewer back-press)."""
    return _build_frame(CMD_QUIT_BREWER)


def packet_quit_scale() -> bytes:
    """Leave the scale screen → home (cmd 8014, the app's scale back-press)."""
    return _build_frame(CMD_QUIT_SCALE)


def packet_quit_recipe() -> bytes:
    """Drop a recipe that was sent but not started (cmd 8017), and go home."""
    return _build_frame(CMD_QUIT_RECIPE)


def packet_brew_pause() -> bytes:
    """Build the BLE frame that pauses an in-flight brew (cmd 40518)."""
    return _build_frame(CMD_BREW_PAUSE)


def packet_brew_resume() -> bytes:
    """Build the BLE frame that resumes a paused brew (cmd 8021)."""
    return _build_frame(CMD_BREW_RESUME)


# ---------------------------------------------------------------------------
# 08-02: Standalone grinder + mode / water source / unit commands
# ---------------------------------------------------------------------------
CMD_GRINDER_ENTER = 8006   # 0x1F46 — enter grinder UI with [size, speed]
CMD_GRINDER_START = 3500   # 0x0DAC — start grind  with [duration_ms, size, speed]
CMD_GRINDER_STOP  = 3505   # 0x0DB1 — stop grind (no data)

CMD_MODE_TYPE     = 11511  # 0x2CF7 — mode switch (Type-2 packet, 4-byte hex payload)
CMD_WATER_SOURCE  = 4508   # 0x119C — water source: 0=tank, 1=tap
CMD_UNIT_WEIGHT   = 8005   # 0x1F45 — display weight unit: 0=g, 1=oz, 2=ml
CMD_UNIT_TEMP     = 8010   # 0x1F4A — display temperature unit: 0=°C, 1=°F



def packets_grind(
    size: int, speed: int, duration_ms: int = spec.GRIND_START_DURATION_MS,
) -> tuple[bytes, bytes, bytes]:
    """Return the 3-frame standalone grinder sequence: (enter, start, stop).

    Matches the official app's GrinderActivity: enter (8006) with [size, speed],
    start (3500) with [duration_ms, size, speed], stop (3505). The CALLER
    controls actual grind length by sleeping between writing `start` and `stop`;
    the grinder otherwise runs until its single-dose chamber is empty.
    `duration_ms` is the app's fixed 1000 (spec.GRIND_START_DURATION_MS), not a
    computed value.

    Args:
        size: grind size (lower = finer) — see spec.field("grind_size")
        speed: grinder RPM — see spec.field("grinder_speed_rpm")
        duration_ms: grind-start param 0 (default = the app's constant)
    """
    enter = _build_frame(CMD_GRINDER_ENTER, [int(size), int(speed)])
    start = _build_frame(
        CMD_GRINDER_START, [int(duration_ms), int(size), int(speed)],
    )
    stop = _build_frame(CMD_GRINDER_STOP)
    return enter, start, stop


def packet_grinder_set(size: int, speed: int) -> bytes:
    """Frame that sets the grinder's digital size/speed values (cmd 8006).

    This is the "enter grind page" frame from `packets_grind`, on its own — the
    same one the app fires on every grind-page knob change. The grind knobs are
    infinite digital encoders (the value is a screen number, set now; the gear
    only moves at grind time), so this just updates those values — no motor
    movement, no grinding. Used for live slider → machine sync (no start/stop).
    """
    return _build_frame(CMD_GRINDER_ENTER, [int(size), int(speed)])


# ---------------------------------------------------------------------------
# Module-ENTER (navigation) commands — route the machine's screen to a module,
# exactly like tapping Grinder/Brewer/Scale on the app's home screen
# (HomeActivity operator1/2/3). These NAVIGATE only — none of them grind
# (3500), brew (4506) or heat; they're safe to send for routing.
#   Grinder → 8006 APP_GRINDER_IN "进入磨豆页面"  [size, speed]
#   Brewer  → 8007 RD_BREWER_IN   "进入浇水页面"  [pattern, floatBits(temp×10)]
#   Scale   → 8003                "电子秤功能进入指令" (no data)
# (The LIVE per-knob SETTERS on the brewer screen are different codes — 4510
# temp / 8016 pattern — handled by the separate drive path, not here.)
# ---------------------------------------------------------------------------
CMD_BREWER_ENTER = 8007   # 0x1F47 — enter brew page + [pattern, temp×10]
CMD_SCALE_ENTER  = 8003   # 0x1F43 — enter scale page (no data)


def packet_brewer_set(pattern_byte: int, temp_c: float) -> bytes:
    """Frame that ENTERS the brew page carrying an initial pour pattern +
    temperature (cmd 8007), matching the app's home-screen Brewer button and
    `doBrewer`:
        CodeModule(RD_BREWER_IN, patternMachine, floatToIntBits(temp × 10))

    This is the brewer NAVIGATION command (routes the machine to the brewer
    screen). `pattern_byte` is the machine's 0/1/2 code (spec.PATTERN_*_TO_BYTE);
    `temp_c` is the WIRE °C (RT=20 / BP=98 / literal — use
    spec.brew_temp_display_to_wire on a display value first), encoded as float
    bits of (°C × 10).
    """
    return _build_frame(
        CMD_BREWER_ENTER, [int(pattern_byte), _float_to_int_bits(temp_c * 10)],
    )


def packet_scale_enter() -> bytes:
    """Frame that routes the machine to the scale screen (cmd 8003, no data)."""
    return _build_frame(CMD_SCALE_ENTER)


# ---------------------------------------------------------------------------
# LIVE brewer-screen setters — the per-knob commands the app's BrewerActivity
# fires on a slider drag. Distinct from 8007 (enter brewer page): these set ONE
# value each, independently, and are what live sliders should drive.
#   Temp    → 4510 APP_BREWER_SET_TEMPERATURE  [int(round(°C × 10))]  (plain int!)
#   Pattern → 8016 APP_BREWER_SET_PATTERN      [patternByte]
# (Confirmed from BrewerActivity.checkAndSetTemperature / checkAndSetSpiral.)
# ---------------------------------------------------------------------------
CMD_BREWER_SET_TEMP    = 4510   # 0x119E — live temperature set (temp only)
CMD_BREWER_SET_PATTERN = 8016   # 0x1F50 — live pour-pattern set (pattern only)


def packet_brewer_temp(temp_c: float) -> bytes:
    """Live brewer temperature set (cmd 4510) — the brewer-screen temp slider.

    Temp-only; payload is a single PLAIN int = round(WIRE °C × 10) (NOT float
    bits, NOT bundled with pattern). ``temp_c`` is the WIRE value (RT=20 /
    BP=98 / literal — run spec.brew_temp_display_to_wire on a display value
    first).
    """
    return _build_frame(CMD_BREWER_SET_TEMP, [int(round(temp_c * 10))])


def packet_brewer_pattern(pattern_byte: int) -> bytes:
    """Live brewer pour-pattern set (cmd 8016), pattern-only. ``pattern_byte``
    is the machine's 0/1/2 code (spec.PATTERN_*_TO_BYTE)."""
    return _build_frame(CMD_BREWER_SET_PATTERN, [int(pattern_byte)])


def packet_mode(mode: str) -> bytes:
    """Build the mode-switch frame (Type-2 packet, cmd 11511).

    Args:
        mode: 'auto' (Easy mode) or 'pro' (Pro mode)
    """
    payload = spec.MODE_PAYLOADS.get(mode.lower(), spec.MODE_PAYLOADS["pro"])
    return _build_frame(
        CMD_MODE_TYPE, raw_bytes=bytes.fromhex(payload), frame_type=2,
    )


def packet_water_source(source: str) -> bytes:
    """Build the water-source frame (cmd 4508).

    Args:
        source: 'tank' (0) or 'tap' (1)
    """
    code = spec.WATER_SOURCE_CODES.get(source.lower(), spec.WATER_SOURCE_CODES["tap"])
    return _build_frame(CMD_WATER_SOURCE, [code])


def packet_temp_unit(unit: str) -> bytes:
    """Build the display-temperature-unit frame (cmd 8010).

    Args:
        unit: 'C' (0) or 'F' (1)
    """
    return _build_frame(CMD_UNIT_TEMP, [spec.TEMP_UNIT_CODES.get(unit.lower(), 1)])


def packet_weight_unit(unit: str) -> bytes:
    """Build the display-weight-unit frame (cmd 8005).

    Args:
        unit: 'g' (0), 'oz' (1), or 'ml' (2)
    """
    return _build_frame(CMD_UNIT_WEIGHT, [spec.WEIGHT_UNIT_CODES[unit.lower()]])


# ---------------------------------------------------------------------------
# 08-03: Easy Mode slot writer (Type-2 packet, cmd 11510)
#
# Writes a recipe to one of the three on-device slots A/B/C. After this, the
# user can trigger that brew from the machine's physical UI alone, with no
# host involved.
# ---------------------------------------------------------------------------
CMD_SLOT_RECIPE_SEND = 11510   # 0x2CF6 — write recipe to slot (Type-2)

SLOT_INDEX = {"A": 0, "B": 1, "C": 2}


def slot_flags(scale_on: bool, grinder_on: bool) -> int:
    """Encode the slot-write flag byte.

    Bit 4 (0x10) = scale ON.
    Lower nibble: 0x02 = grinder ON, 0x04 = grinder OFF.
    """
    flags = 0x10 if scale_on else 0x00
    flags |= 0x02 if grinder_on else 0x04
    return flags


def packet_slot_write(
    slot_index: int, recipe: dict, *, scale_on: bool = True,
) -> bytes:
    """Build a slot-write Type-2 frame (cmd 11510).

    Payload layout: ``[slot_index 1B][flags 1B][recipe_blob N B]`` where the
    recipe blob is the same bytes ``encode_recipe_blob`` produces for the
    in-flight brew flow. Slot writes don't trigger a brew — they install the
    recipe on the machine for the user to trigger from the physical UI later.
    A tea is written the way `build_brew_frames` sends it.

    Args:
        slot_index: 0=A, 1=B, 2=C
        recipe: parsed Recipe dict (same shape ``build_brew_frames`` consumes)
        scale_on: whether the slot should activate the scale at brew time

    Raises:
        ValueError: a tea whose water no dose can carry.
    """
    recipe = _sendable(recipe)
    grinder_size = int(float(recipe.get("grinder_size", 0)))
    grinder_enabled = int(recipe.get("grinder_size_enabled", 1)) == 1
    use_grinder = grinder_enabled and grinder_size > 0

    blob = encode_recipe_blob(
        recipe.get("pours", []) or [],
        grinder_size=grinder_size if use_grinder else 0,
        dose_g=float(recipe.get("dose_g", 0)),
        rpm=int(recipe.get("rpm", 0)) if use_grinder else 0,
    )
    flags = slot_flags(scale_on, use_grinder)
    payload = bytes([slot_index & 0xFF, flags & 0xFF]) + blob
    return _build_frame(CMD_SLOT_RECIPE_SEND, raw_bytes=payload, frame_type=2)


# ---------------------------------------------------------------------------
# Notification command codes we surface to callers via on_event (a subset of
# the codes the machine emits)
# ---------------------------------------------------------------------------
NOTIFY_MACHINE_ACTIVITY = 8023
NOTIFY_DEVICE_UNITS      = 8015
NOTIFY_WEIGHT_2         = 20501
NOTIFY_WEIGHT_ALT       = 10507
NOTIFY_WATER_VOLUME     = 40523
NOTIFY_BLOOM            = 40510
NOTIFY_ENJOY            = 40512
NOTIFY_MACHINE_INFO     = 40521  # RD_MachineInfo — status reply, sent once per handshake (8100)
# RD_ErrorLackOfWater: the low-water switch changed. Sent on every change, in
# both directions, and once on connect. Its little-endian uint32 value is the
# switch (1 water, 0 low), the same reading as the status reply's waterEnough. Seen live
# 2026-11-13 on V12.0D.500.
NOTIFY_LACK_OF_WATER    = 40522

_DEVICE_UNIT_FIELDS = (
    ("weight_unit", {code: name for name, code in spec.WEIGHT_UNIT_CODES.items()}),
    ("temp_unit", {code: name for name, code in spec.TEMP_UNIT_CODES.items()}),
    ("water_source", {code: name for name, code in spec.WATER_SOURCE_CODES.items()}),
)

# A recipe brew paused and resumed. Seen live 2026-09-28 on V12.0D.500: the
# echo of CMD_BREW_PAUSE (40518) was followed by 40515, and the echo of
# CMD_BREW_RESUME (40524) by 40516, both in the middle of a recipe brew. The
# app's code table names 40515 RD_TEA_RECIP_PAUSE, yet a coffee recipe sends
# it too. A pause made at the machine does not send them: see below.
NOTIFY_BREW_PAUSED      = 40515
NOTIFY_BREW_RESUMED     = 40516

# A recipe brew paused and resumed with the machine's own knob, and one left
# for the home screen. Seen live 2026-09-28/29 on V12.0D.500, on brews started
# at the machine after a recipe was sent over Bluetooth:
#   * a pause while grinding sent 9009 (RD_GRINDER_PAUSE), then 40507 (grinder
#     stopped) and activity 31 — so a 40507 straight after 9009 is a pause, not
#     the grind finishing, which sends 40507 then activity 16;
#   * a pause while pouring sent 9010 (RD_BREWER_PAUSE), then activity 31;
#   * resuming sent 9011 (the app names it RD_TEA_RECIP_RESTART), then the
#     phase's activity again (34 grinding);
#   * leaving a paused brew for the home screen sent 40513 (RD_ENJOY2) and
#     activity 1, twice, and a brew that finished normally sent 40511 and 40512
#     but no 40513 — so 40513 means the brew was abandoned, not finished.
NOTIFY_GRINDER_PAUSED   = 9009
NOTIFY_BREWER_PAUSED    = 9010
NOTIFY_MACHINE_RESUMED  = 9011
NOTIFY_BREW_ABANDONED   = 40513

# Decoded live during 08-05 capture sessions on firmware V12.0D.500.
# All four payloads are LE uint32 in the first 4 bytes.
NOTIFY_GRIND_SIZE       = 8105   # 0x1FA9 — grinder size knob change
NOTIFY_GRIND_SPEED      = 8106   # 0x1FAA — grinder RPM knob change
NOTIFY_BREW_PATTERN     = 8107   # 0x1FAB — pour pattern knob change
NOTIFY_BREW_TEMP        = 8108   # 0x1FAC — pour temperature knob change
NOTIFY_BREW_RATIO       = 8109   # 0x1FAD — brew ratio central knob (LE float, 15.0 = 1:15)

# Recipe-card scan. Payload is the ASCII pod id (e.g. "SAU012"). Confirmed on
# the xbloom-voice-box ESP firmware, which announces "recipe card scanned".
NOTIFY_PODS             = 40501  # recipe card / xPod scanned; payload = ASCII pod id

NOTIFY_TARE             = 9007   # scale tared via the tare button (no payload).
                                 # Confirmed live: one 9007 per press, each
                                 # followed by 8023 activity=4 → 5 (re-zero/settle).
                                 # Sibling cradle events: 9002 = cup on, 9008 = cup off.

# Machine sleep state — used by the send-and-confirm layer's retry decision,
# mirroring the app's AppDeviceManager.isSleeping() gate.
NOTIFY_SLEEPING         = 8009   # RD_MachineSleeping — machine dozed off
NOTIFY_AWAKE            = 8011   # RD_MachineNotSleeping — machine woke


# ---------------------------------------------------------------------------
# Send-and-confirm (ACK-gating) — mirrors the official app's AppBleManager.
#
# The machine echoes every command code it receives back on FFE2
# (`58 02 07 <same code> …`); the app pushes each sent code onto a `codeList`,
# starts a 1500 ms timer, and sends the next frame only once a notification
# echoing that code arrives — re-sending on timeout while the machine is
# sleeping (retryCount < 3). Earlier versions fired all frames
# fire-and-forget on fixed 0.5 s delays, so a slow-to-accept machine (e.g. just
# after a power-cycle) could receive EXECUTE (8002) before it had accepted the
# recipe (8001) → grind runs against an unset gear reference → wedge.
#
# Confirmed on real wire data from two live brew captures — each command echoed
# ~0.38-0.57 s after its write, next write firing 1-6 ms after the echo; 8002
# never precedes the 8001 echo.
# ---------------------------------------------------------------------------
ECHO_TIMEOUT_S      = 1.5    # app's DefaultTimeOut (1500 ms) per command
# A brew's steps wait longer, and re-send at most once. The app's 1.5 s assumes
# the machine answers within ~0.4 s, as it does to a phone; over a Linux host's
# adapter answers were measured at ~1.6 s (2026-09-28), so a 1.5 s wait re-sent
# every step up to three times, the machine answered every copy, and the extra
# answers queued ahead of the next step's — an 11 s preparation that one send
# per step does in about 5. 3 s is the app's own wait for the recipe (8001).
BREW_STEP_TIMEOUT_S = 3.0
BREW_STEP_ATTEMPTS  = 2
ECHO_MAX_ATTEMPTS   = 3      # app resends until retryCount reaches 3 (3 sends)
SETTLE_AFTER_ECHO_S = 0.1    # small margin after an echo before the next write
                             # (app fires within ~1-6 ms; we stay conservative)

# A link that stays up while nothing comes over it is as gone as one that
# dropped. While a client holds the machine it pushes its water total (40523)
# about every 200 ms, idle included; healthy brews have not gone 3 s without a
# frame. A link through a Bluetooth proxy has kept its connection for minutes
# after the frames stopped (2026-12-14), so a wait for a brew's end treats this
# much silence as the link lost.
LINK_SILENT_S = 15.0
# How often a wait looks at how long the link has been silent.
SILENCE_CHECK_S = 1.0
# The longest a silent link is given to close: a wedged proxy may never answer.
SILENT_DISCONNECT_S = 10.0


def frame_command_code(frame: bytes) -> int | None:
    """Return the command code (LE uint16) carried by a built FFE1 frame.

    Frame layout: ``58 <type> <subtype> <code_lo> <code_hi> …``. Returns None
    for anything that isn't a well-formed ``58…`` frame.
    """
    if len(frame) < 5 or frame[0] != 0x58:
        return None
    return frame[3] | (frame[4] << 8)


def reply_refusal(frame: bytes) -> str | None:
    """The refusal a command reply carries, or None when it is an acceptance.

    A refused command is answered with its own code, exactly like an accepted
    one, so the code alone proves nothing. A refusal has a 16-byte payload
    whose bytes 12-14 hold the error code — where the app reads it — and only
    the bits in ``spec.REFUSAL_BITS`` count.
    """
    code = refusal_code(frame)
    return spec.refusal_for(code) if code else None


def refusal_code(frame: bytes) -> int | None:
    """The raw error field a command reply carries, or None when it has none."""
    payload = frame[10:-2]
    if len(payload) < 16:
        return None
    return int.from_bytes(payload[12:15], "big") or None


class CommandRefused(Exception):
    """The machine answered a command with a refusal."""

    def __init__(self, step: str, reason: str) -> None:
        super().__init__(f"the machine refused '{step}': {reason}")
        self.step = step
        self.reason = reason


class NotTheMachine(RuntimeError):
    """The device connected to has none of the machine's characteristics.

    A Bluetooth proxy can attach the machine's advertised name to a
    neighbouring device's address; a link to that address comes up on the
    neighbour. ``address`` is the address that was connected to.
    """

    def __init__(self, address: str) -> None:
        super().__init__(f"{address} has no xBloom service — not the machine")
        self.address = address


class CommandUnanswered(Exception):
    """A brew step got no reply, so whether the machine took it is unknown."""

    reason = "no_reply"

    def __init__(self, step: str, detail: str = "no reply from the machine") -> None:
        super().__init__(f"'{step}': {detail}")
        self.step = step


class _Reply:
    """The first answer to a command: an acceptance, or the refusal it carried."""

    def __init__(self) -> None:
        import asyncio

        self.event = asyncio.Event()
        self.refusal: str | None = None
        # The raw code too: which refusals may be read as "the first send was
        # taken" is decided per code, since one reason covers several.
        self.refusal_code: int | None = None

    def answer(self, refusal: str | None, code: int | None = None) -> None:
        if not self.event.is_set():
            self.refusal = refusal
            self.refusal_code = code
            self.event.set()


# Pattern-byte mapping. The machine reports the pour pattern on cmd 8107 as a
# raw 0/1/2 code; the byte -> name order (centered/circular/spiral) lives in
# spec.py, confirmed live via the voice-box announcements.
PATTERN_NAMES = spec.PATTERN_BYTE_TO_NAME


def parse_ffe3_packet(data: bytes) -> dict | None:
    """Parse a raw 5802 notification frame.

    Returns dict with keys: code (int), data_bytes (bytes), data_float (float | None).
    Returns None if the packet is malformed or too short. Same format works for
    both FFE2 and FFE3 — they both emit `58 02 …` notifications.
    """
    if len(data) < 10:
        return None
    if data[0] != 0x58 or data[1] != 0x02:
        return None  # not a standard 5802 frame (an 11-byte 0x02 frame was seen at idle)

    code = struct.unpack_from("<H", data, 3)[0]
    # Frame: 58 02 07 [cmd 2] [len 4] [status 1] [payload N] [crc 2]
    # Payload starts at byte 10 (the status byte at index 9 is NOT data).
    # Our prior decoder sliced [9:-2] which included the status byte and made
    # every multi-byte field one byte too low — pour_index decoded as 193
    # (= status byte 0xC1) instead of the real 0/1/2.
    data_bytes = data[10:-2] if len(data) > 12 else b""

    data_float: float | None = None
    if len(data_bytes) >= 4:
        data_float = struct.unpack_from("<f", data_bytes, 0)[0]

    return {"code": code, "data_bytes": data_bytes, "data_float": data_float}


# No frame the machine sends comes near this; a length field beyond it is not a
# frame's length, and waiting for that many bytes would swallow the link.
MAX_FRAME_LEN = 1024


def _frame_length(data: bytes) -> int | None:
    """The total length a 5802 frame at the start of `data` declares, or None
    when `data` does not open on a frame whose length can be read."""
    if len(data) < 9 or data[0] != 0x58 or data[1] != 0x02:
        return None
    length = struct.unpack_from("<I", data, 5)[0]
    return length if 12 <= length <= MAX_FRAME_LEN else None


def _crc_ok(frame: bytes) -> bool:
    return len(frame) >= 12 and _crc16(frame[:-2]) == struct.unpack_from("<H", frame, len(frame) - 2)[0]


def _walk(data: bytes) -> tuple[list[bytes], bytes]:
    """The whole frames at the start of `data`, and whatever follows them."""
    frames: list[bytes] = []
    i = 0
    while i < len(data):
        length = _frame_length(data[i:])
        if length is None or length > len(data) - i:
            break
        frames.append(data[i:i + length])
        i += length
    return frames, data[i:]


def _first_whole_frame(data: bytes, start: int = 0) -> int | None:
    """Where the first complete frame whose checksum holds begins in `data`,
    from `start` on, or None."""
    i = data.find(b"\x58\x02", start)
    while i != -1:
        length = _frame_length(data[i:])
        if length is not None and length <= len(data) - i and _crc_ok(data[i:i + length]):
            return i
        i = data.find(b"\x58\x02", i + 1)
    return None


def _could_open_a_frame(data: bytes) -> bool:
    """`data` is the start of a frame the next notification may complete."""
    if data[:2] == b"\x58\x02"[:len(data[:2])] and len(data) < 9:
        return True
    length = _frame_length(data)
    return length is not None and length > len(data)


def split_notification(data: bytes) -> list[bytes]:
    """Split one FFE2 notification into the 5802 frames packed inside it.

    Under load the machine coalesces frames: one notification can carry a
    weight reading, a water reading, a command echo and a brew event back to
    back, and whatever sits behind the first frame is lost unless it is walked.
    Each frame declares its own total length at bytes 5-8 (LE uint32).

    A notification whose first frame cannot be walked by that length is
    returned whole, so it decodes exactly as a lone frame always has. A
    trailing frame cut short is dropped here; NotificationAssembler keeps it
    for the next notification, which is where the rest of it arrives.
    """
    frames, rest = _walk(data)
    if not frames:
        return [data]
    if rest:
        log.debug("dropping %d trailing bytes that are not a whole frame", len(rest))
    return frames


class NotificationAssembler:
    """Splits a link's notifications into frames, joining any split between two.

    The machine packs frames into notifications of a limited size and carries a
    frame that does not fit over into the next one. Seen live 2026-09-30 on
    V12.0D.500: a notification ended `58020715` and the next began
    `5010000000c10000000016b5` — together one weight frame whose checksum
    holds. Treating each notification alone dropped both halves; any frame can
    be split this way, ENJOY and faults included.

    One per link, fed every notification in order. The start of a frame left
    at the end of one is joined to the next, and kept only if the joined frame
    passes its checksum; otherwise it was not a split frame after all, and the
    next notification is read on its own.
    """

    def __init__(self) -> None:
        self._pending = b""

    def reset(self) -> None:
        """Forget a partial frame: the link it came over has gone."""
        self._pending = b""

    def feed(self, data: bytes) -> list[bytes]:
        frames: list[bytes] = []
        if self._pending:
            joined = self._pending + data
            length = _frame_length(joined)
            if (length is not None and length > len(joined)
                    and _first_whole_frame(data) is None):
                # Still not all of it: a frame longer than two notifications.
                # A whole frame arriving says otherwise: the rest of the
                # pending one was lost, and its length was read from bytes
                # that were never its own.
                self._pending = joined
                return []
            pending, self._pending = self._pending, b""
            if length is not None and length <= len(joined) and _crc_ok(joined[:length]):
                frames.append(joined[:length])
                data = joined[length:]
            else:
                # Not a split frame after all. Whole frames already held
                # behind it are kept: only the bytes before them are dropped.
                start = _first_whole_frame(joined, 1)
                dropped = pending if start is None else joined[:start]
                log.debug("dropping %d bytes of a frame never completed: %s",
                          len(dropped), dropped.hex())
                if start is not None:
                    data = joined[start:]
        if not data:
            return frames
        walked, rest = _walk(data)
        if not walked and not frames and not _could_open_a_frame(data):
            # Not a frame the length can walk: decoded whole, as a lone frame
            # always has been.
            return [data]
        frames.extend(walked)
        if rest:
            if _could_open_a_frame(rest):
                self._pending = rest
            else:
                log.debug("dropping %d trailing bytes that are not a frame: %s",
                          len(rest), rest.hex())
        return frames


def _ascii_field(payload: bytes, start: int, end: int) -> str | None:
    """Decode a fixed-width ASCII field from a payload, fail-safe.

    Returns the trimmed string, or None if the slice is short, empty, or not
    printable ASCII. Used for the serial/model/firmware strings the machine
    packs at the front of RD_MachineInfo — the offsets are inferred from the
    Android MachineInfoBleModel layout, not a raw capture, so anything that
    doesn't look like clean ASCII is discarded rather than shown as garbage.
    """
    if len(payload) < end:
        return None
    raw = payload[start:end].split(b"\x00", 1)[0]
    text = raw.decode("ascii", "ignore").strip()
    if not text or not all(32 <= ord(ch) < 127 for ch in text):
        return None
    return text


def decode_notification(data: bytes) -> dict | None:
    """Higher-level decode: returns a flat dict ready for entity consumption.

    Output schema: ``{"cmd": int, ...}`` plus optional, cmd-specific fields:
      * weight_g  (float)  — for weight/scale notifications
      * water_ml  (float)  — water the brew has poured so far, in ml
      * water_enough (int) — the low-water switch, 1 water / 0 low, from
                             RD_ErrorLackOfWater and RD_MachineInfo
      * weight_unit / temp_unit / water_source (str) — settings from the device
                             units notification and RD_MachineInfo
      * activity  (int)    — for machine-activity (cmd 8023)
      * pour_index (int)   — for RD_BLOOM
      * fw_version (str)   — installed firmware, from RD_MachineInfo
      * serial / model (str) — machine identity, from RD_MachineInfo
    Returns None for non-5802 frames.
    """
    pkt = parse_ffe3_packet(data)
    if pkt is None:
        return None
    cmd = pkt["code"]
    payload = pkt["data_bytes"]
    out: dict = {"cmd": cmd}

    if cmd in (NOTIFY_WEIGHT_2, NOTIFY_WEIGHT_ALT) and len(payload) >= 4:
        out["weight_g"] = round(struct.unpack_from("<f", payload, 0)[0], 2)
    elif cmd == NOTIFY_WATER_VOLUME and len(payload) >= 4:
        # The whole brew's poured water, sent as millilitres x 1000: a 500 ml
        # recipe ends at 500000.0 (seen live 2026-11-13 on V12.0D.500).
        out["water_ml"] = round(struct.unpack_from("<f", payload, 0)[0] / 1000, 1)
    elif cmd == NOTIFY_MACHINE_ACTIVITY and len(payload) >= 4:
        out["activity"] = struct.unpack_from("<I", payload, 0)[0]
    elif cmd == NOTIFY_LACK_OF_WATER and len(payload) >= 4:
        value = struct.unpack_from("<I", payload)[0]
        if value in (0, 1):
            out["water_enough"] = value
    elif cmd == NOTIFY_DEVICE_UNITS and len(payload) >= 12:
        values = struct.unpack_from("<III", payload)
        for value, (field, names) in zip(values, _DEVICE_UNIT_FIELDS):
            if value in names:
                out[field] = names[value]
    elif cmd == NOTIFY_BLOOM and len(payload) >= 4:
        out["pour_index"] = struct.unpack_from("<I", payload, 0)[0]
    # 08-05 — knob change notifications. All four are LE uint32.
    elif cmd == NOTIFY_GRIND_SIZE and len(payload) >= 4:
        out["grind_size"] = struct.unpack_from("<I", payload, 0)[0]
    elif cmd == NOTIFY_GRIND_SPEED and len(payload) >= 4:
        out["grind_speed"] = struct.unpack_from("<I", payload, 0)[0]
    elif cmd == NOTIFY_BREW_PATTERN and len(payload) >= 4:
        v = struct.unpack_from("<I", payload, 0)[0]
        out["pattern"] = v
        out["pattern_name"] = PATTERN_NAMES.get(v, f"pattern_{v}")
    elif cmd == NOTIFY_BREW_TEMP and len(payload) >= 4:
        out["temperature_c"] = struct.unpack_from("<I", payload, 0)[0]
    elif cmd == NOTIFY_BREW_RATIO and len(payload) >= 4:
        # Central knob — brew ratio as an LE IEEE-754 float (e.g. 15.0 = 1:15).
        out["brew_ratio"] = round(struct.unpack_from("<f", payload, 0)[0], 1)
    elif cmd == NOTIFY_PODS and len(payload) >= 1:
        # Recipe card scanned — payload is a null-padded ASCII pod id.
        out["pod_id"] = payload.split(b"\x00")[0].decode("ascii", "ignore").strip()
    elif cmd == NOTIFY_MACHINE_INFO and len(payload) >= 35:
        # Status reply, sent once per handshake. Byte offsets are the
        # AUTHORITATIVE map from the official app's MachineInfoBleModel parser
        # (hex-char offsets there, halved to bytes here) and the firmware
        # builder FUN_00022d48:
        #   0..12  serialNumber (ASCII)      29..32 areaAp (LE float, air pressure)
        #   13..18 model (ASCII)             33     waterEnough (0 low / 1 ok)
        #   19..28 theVersion (ASCII)        34     systemStatus
        #   35     userCount                 36     waterFeed (0 tank / 1 tap)
        #   37     grinder size (raw-30)     38     ledType
        #   39     voltage                   40     tempUnit (0 C / 1 F)
        #   41     weightUnit (0 g/1 oz/2 ml) 42    UI/activity state (fw +0x198)*
        #   51..54 modeType ("91327856"=EASY/auto, else PRO)
        #   55..58 pouringRadiusInit         59..62 vibrationInit
        # (*byte 42 is written by the firmware but NOT read by the app, which
        #  uses RD_MachineActivity 8023 instead — so we surface it as
        #  experimental ``ui_state`` to validate live before trusting it. NOTE:
        #  there is NO live water-temperature field here — only tempUnit, the
        #  °C/°F display toggle. The machine does not report water temp over BLE.)
        serial = _ascii_field(payload, 0, 13)
        if serial:
            out["serial"] = serial
        model = _ascii_field(payload, 13, 19)
        if model:
            out["model"] = model
        fw_version = _ascii_field(payload, 19, 29)
        # A version string must contain a digit — guards against a shifted or
        # zero-filled field decoding to something spurious.
        if fw_version and any(ch.isdigit() for ch in fw_version):
            out["fw_version"] = fw_version
        if len(payload) >= 33:
            out["area_ap"] = round(struct.unpack_from("<f", payload, 29)[0], 2)
        out["water_enough"] = payload[33]
        out["system_status"] = payload[34]
        if len(payload) >= 37:
            out["water_source"] = "tap" if payload[36] else "tank"
        if len(payload) >= 40:
            out["grind_size_current"] = max(payload[37] - 30, 1)
            out["voltage"] = payload[39]
        if len(payload) >= 42:
            # CONFIRMED wire codes (app): tempUnit 0=°F / 1=°C; weight ml=0/g=1/oz=2.
            # The spec's own codes (TEMP_UNIT_CODES), as weight_unit uses.
            out["temp_unit"] = "c" if payload[40] else "f"
            out["weight_unit"] = {0: "ml", 1: "g", 2: "oz"}.get(payload[41])
        if len(payload) >= 43:
            out["ui_state"] = payload[42]  # experimental — validate live
        if len(payload) >= 55:
            out["mode"] = (
                "auto" if payload[51:55].hex() == spec.MODE_PAYLOADS["auto"]
                else "pro"
            )

    return out


# ---------------------------------------------------------------------------
# BLE client
# ---------------------------------------------------------------------------
class XBloomBleClient:
    """Async BLE client for the xBloom Studio.

    Connects to the machine by BLE name, sends the EasyMode brew sequence,
    and notifies the caller when each pour starts and when the brew is done.

    Args:
        bluetooth_name: Advertised BLE name, e.g. "XBLOOM ABC123".
        timeout: BLE scan / connect timeout in seconds.
        on_pour: Optional async callback(pour_index: int) fired on each pour.
        on_enjoy: Optional async callback() fired when brew is fully complete.
    """

    def __init__(
        self,
        device_or_name,
        *,
        timeout: float = 15.0,
        on_event: Callable[[dict], Awaitable[None]] | None = None,
        on_wrong_device: Callable[[str], None] | None = None,
    ) -> None:
        """Connect-on-demand BLE client.

        Args:
            device_or_name: Either a bleak `BLEDevice` (preferred — get one
                from whatever BLE device registry your host provides) or a
                string BLE advertiser
                name (we'll fall back to a `BleakScanner.find_device_by_name`
                scan, which is less reliable when other Bluetooth consumers
                are active).
            timeout: BLE scan / connect timeout in seconds.
            on_event: Optional async callback invoked for every decoded
                notification arriving on FFE2. The argument is the dict
                returned by `decode_notification` — at minimum
                `{"cmd": int, ...}`. Callback runs on the asyncio event loop.
            on_wrong_device: Optional callback(address) when a connect lands
                on a device without the machine's characteristics, before
                :class:`NotTheMachine` is raised — so a host can stop using
                an address that turned out to be someone else's.
        """
        import asyncio

        # Detect whether we got a BLEDevice or a name string.
        if isinstance(device_or_name, str):
            self._name = device_or_name
            self._device = None
        else:
            self._device = device_or_name
            # A device found by address can come without its name yet.
            self._name = (
                getattr(device_or_name, "name", None)
                or getattr(device_or_name, "address", None)
                or "<BLEDevice>"
            )
        self._timeout = timeout
        self._on_event = on_event
        self._on_wrong_device = on_wrong_device
        self._client = None  # bleak.BleakClient set on connect
        self._enjoy = asyncio.Event()
        # Set when the link drops (bleak's disconnect callback): nothing more
        # can be heard on it, so a wait for ENJOY ends then.
        self._link_lost = asyncio.Event()
        # When the last notification arrived (time.monotonic), so a wait can
        # tell a link that went silent while still claiming to be up.
        self._last_frame_at = 0.0
        self._loop: asyncio.AbstractEventLoop | None = None

        # Send-and-confirm state. `_notify_active` is set True in brew() once
        # FFE2 start_notify succeeds; without it there is no echo stream and the
        # layer degrades to fixed delays. `_echo_waiters` maps an awaited command
        # code → the _Reply its first answer on FFE2 resolves. `_sleeping` tracks
        # RD_MachineSleeping/NotSleeping for the retry decision.
        self._notify_active = False
        self._echo_waiters: dict[int, _Reply] = {}
        # Joins a frame the machine splits across two notifications.
        self._frames = NotificationAssembler()
        self._sleeping = False
        # Resolved by _on_notify with the RD_MachineInfo status reply, so
        # read_status_snapshot() can await a fresh status frame.
        self._snapshot_future: "asyncio.Future | None" = None

    async def __aenter__(self) -> "XBloomBleClient":
        await self._connect()
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.disconnect()

    def _reset_link_state(self) -> None:
        """A new connection starts with its link up."""
        import time

        self._link_lost.clear()
        self._last_frame_at = time.monotonic()

    def _on_disconnected(self, client: object) -> None:
        """bleak's disconnect callback: the link is gone, by either side."""
        import asyncio

        if self._client is not None and client is not None and client is not self._client:
            return  # an earlier link's late word, not this one's

        log.debug("BLE link to %s dropped", self._name)
        loop = self._loop
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if loop is not None and running is not loop:
            loop.call_soon_threadsafe(self._link_lost.set)
        else:
            self._link_lost.set()

    @property
    def link_lost(self) -> bool:
        """True once the link this client opened has dropped."""
        return self._link_lost.is_set()

    async def _connect(self) -> None:
        import asyncio

        self._loop = asyncio.get_running_loop()

        # Resolve a BLEDevice if we only have a name. Prefer the device
        # passed in by the caller — it carries the right transport (local
        # adapter vs. proxy) info and avoids racing other BLE consumers.
        device = self._device
        if device is None:
            from bleak import BleakScanner
            log.debug("Scanning for BLE device '%s'", self._name)
            device = await BleakScanner.find_device_by_name(self._name, timeout=self._timeout)
            if device is None:
                raise RuntimeError(
                    f"xBloom machine '{self._name}' not found via BLE scan"
                )

        # Use bleak_retry_connector to clean up stale connections and retry
        # transparently — the bare BleakClient was getting "Notify acquired"
        # and connect timeouts when other components touched the same MAC.
        # use_services_cache=False forces a fresh GATT discovery every brew,
        # avoiding the failure mode where a "cached" connection succeeds in
        # 12ms but writes silently drop because the underlying transport is dead.
        try:
            from bleak_retry_connector import establish_connection
            self._client = await establish_connection(
                client_class=__import__("bleak").BleakClient,
                device=device,
                name=self._name,
                disconnected_callback=self._on_disconnected,
                max_attempts=3,
                use_services_cache=False,
            )
        except ImportError:
            # bleak_retry_connector may not be present; fall back to a plain
            # BleakClient so this module still works without it.
            from bleak import BleakClient
            self._client = BleakClient(device, disconnected_callback=self._on_disconnected)
            await self._client.connect()

        # Cleared only now: the connect's own retries can drop and re-open the
        # link, and that drop is not this connection's.
        self._reset_link_state()
        if not self._client.is_connected:
            raise RuntimeError(f"BLE connect to {self._name} returned but is_connected=False")
        if not self._has_machine_service():
            address = getattr(device, "address", None) or self._name
            log.warning("BLE device at %s is not the machine: no FFE2 characteristic", address)
            try:
                await self.disconnect()
            except Exception as err:  # noqa: BLE001 — refused either way
                log.debug("BLE disconnect from %s failed: %r", address, err)
                self._client = None
            if self._on_wrong_device is not None:
                self._on_wrong_device(address)
            raise NotTheMachine(address)
        log.debug("BLE connected to %s (verified)", self._name)

    def _has_machine_service(self) -> bool:
        """False only when the link's services are known and lack FFE2."""
        services = getattr(self._client, "services", None)
        if services is None:
            return True
        try:
            return services.get_characteristic(FFE2_UUID) is not None
        except Exception:  # noqa: BLE001 — services not discovered: nothing to judge
            return True

    async def disconnect(self) -> None:
        if self._client and self._client.is_connected:
            await self._client.disconnect()
            log.debug("BLE disconnected from %s", self._name)
        self._client = None

    @property
    def is_connected(self) -> bool:
        """True while the underlying BLE link is actually up. Bleak flips its
        own is_connected the moment the machine drops (power-off, out of
        range), so holders can poll this to detect link loss."""
        return bool(self._client is not None and self._client.is_connected)

    def _on_notify(self, _characteristic: object, data: bytes) -> None:
        """Synchronous BLE notification handler — dispatched by bleak.

        One notification can carry several frames; each is handled in order.
        """
        # Raw notification hex — lets us characterise reply/NACK layouts after
        # the fact (e.g. the status/error byte a rejected recipe carries).
        # Zero-risk: log only. bleak hands us a bytearray; hex() it verbatim.
        import time

        raw = bytes(data)
        self._last_frame_at = time.monotonic()
        log.debug("BLE raw notify frame: %s", raw.hex())
        for frame in self._frames.feed(raw):
            self._on_frame(frame)

    def note_reply(self, frame: bytes) -> None:
        """Let this client's reply tracking see one received frame.

        Called for every frame this client decodes itself, and by a holder that
        subscribed to FFE2 with its own callback (the mode listener), so that
        ``write_confirmed`` works over the connection it holds.
        """
        cmd = frame_command_code(frame)
        if cmd is None:
            return
        # Send-and-confirm: if this frame answers a command code we're waiting
        # on, release the waiter with whatever refusal it carries. bleak may
        # call us from a worker thread, so hop to the connect-time loop.
        waiter = self._echo_waiters.get(cmd)
        if waiter is not None and self._loop is not None:
            code = refusal_code(frame)
            self._loop.call_soon_threadsafe(
                waiter.answer, spec.refusal_for(code) if code else None, code,
            )

        # Track sleep state for the retry decision (mirrors AppDeviceManager).
        if cmd == NOTIFY_SLEEPING:
            self._sleeping = True
        elif cmd == NOTIFY_AWAKE:
            self._sleeping = False

    def _on_frame(self, frame: bytes) -> None:
        """Handle one 5802 frame from a notification."""
        decoded = decode_notification(frame)
        if decoded is None:
            return
        cmd = decoded["cmd"]
        log.debug("BLE notify cmd=%d (%s)", cmd, decoded)
        self.note_reply(frame)

        # Resolve a pending status-snapshot request with the status reply.
        if cmd == NOTIFY_MACHINE_INFO and self._loop is not None:
            fut = self._snapshot_future
            if fut is not None and not fut.done():
                self._loop.call_soon_threadsafe(fut.set_result, decoded)

        # Fire the user's callback (schedule onto the connect-time loop so
        # we work even if bleak invokes us from a different thread).
        if self._on_event and self._loop is not None:
            try:
                import asyncio
                asyncio.run_coroutine_threadsafe(self._on_event(decoded), self._loop)
            except Exception:  # noqa: BLE001
                log.exception("on_event callback failed for cmd=%s", cmd)

        # Mark brew completion so wait_for_completion() can return.
        if cmd == NOTIFY_ENJOY:
            log.info("xBloom brew complete (RD_ENJOY)")
            self._enjoy.set()

    async def write_confirmed(
        self,
        name: str,
        frame: bytes,
        *,
        timeout: float = ECHO_TIMEOUT_S,
        max_attempts: int = ECHO_MAX_ATTEMPTS,
        retry_only_when_sleeping: bool = False,
    ) -> bool:
        """Write one FFE1 frame and wait for the machine's echo on FFE2.

        Mirrors the app's AppBleManager: the machine answers the command with
        its own code (`58 02 07 <code> …`); we send, then await that answer for
        up to ``timeout`` seconds, re-sending on timeout up to ``max_attempts``
        total writes. Returns True if the command was accepted, False if no
        answer ever came — the caller decides what an unconfirmed command means.

        Raises :class:`CommandRefused` when the answer is a refusal (see
        :func:`reply_refusal`) — a refused command is not re-sent. The one
        exception is a refusal in ``spec.RESEND_MEANS_TAKEN`` answering a
        *re-send*: those mean the machine has moved on from the screen it takes
        commands on, so an earlier send was taken. Every brew whose 8002 was
        re-sent shows exactly one acceptance plus one such refusal per
        duplicate. The power-loss gate is not among them — it refuses
        everything and takes nothing, and counting it as acceptance reported
        three brews as started while the machine stood still.

        Requires ``self._notify_active`` — the caller must have subscribed to
        FFE2 and must degrade to a plain write + fixed delay when notifications
        aren't available (there is no echo stream to wait on).

        Retry policy — ``retry_only_when_sleeping``:
          * ``False`` (default, safer when unattended): re-send on any timeout
            up to ``max_attempts``. A retry only ever happens when *no* echo
            arrived — i.e. the machine did not process the command — so a resend
            is safe, and an unattended host has no human to press retry.
          * ``True`` (app-exact): re-send only while the machine is sleeping
            (``RD_MachineSleeping``), matching AppBleManager, which otherwise
            hard-fails with a "BLE ACK timeout" for the user to retry manually.
        Either way the sleep state is logged for context.
        """
        import asyncio

        if self._client is None:
            raise RuntimeError("write_confirmed called without a connection")

        code = frame_command_code(frame)
        if code is None:
            # Not a decodable command frame — just write it and move on.
            await self._client.write_gatt_char(FFE1_UUID, frame, response=False)
            return False

        reply = _Reply()
        # Register the waiter BEFORE writing so an answer can't race ahead of
        # us. It is kept across re-sends: a late answer to an earlier send is
        # still the machine's answer to this command.
        self._echo_waiters[code] = reply
        try:
            for attempt in range(1, max_attempts + 1):
                log.info(
                    "BLE write '%s' (%d bytes, attempt %d/%d): %s",
                    name, len(frame), attempt, max_attempts, frame.hex(),
                )
                await self._client.write_gatt_char(FFE1_UUID, frame, response=False)
                try:
                    await asyncio.wait_for(reply.event.wait(), timeout=timeout)
                    if reply.refusal is None:
                        log.debug("BLE '%s' (code %d) echo confirmed", name, code)
                        return True
                    if attempt > 1 and spec.taken_on_resend(reply.refusal_code):
                        log.info(
                            "BLE '%s' (code %d): re-send refused (%s) — an "
                            "earlier send was taken", name, code, reply.refusal,
                        )
                        return True
                    log.warning(
                        "BLE '%s' (code %d) refused by the machine: %s",
                        name, code, reply.refusal,
                    )
                    raise CommandRefused(name, reply.refusal)
                except asyncio.TimeoutError:
                    can_retry = attempt < max_attempts and (
                        self._sleeping or not retry_only_when_sleeping
                    )
                    if not can_retry:
                        break
                    log.warning(
                        "BLE '%s' (code %d): no echo in %.1fs — re-sending "
                        "(%d/%d, sleeping=%s)",
                        name, code, timeout, attempt + 1, max_attempts,
                        self._sleeping,
                    )
            log.warning(
                "BLE '%s' (code %d): no echo after %d attempt(s) (sleeping=%s)",
                name, code, attempt, self._sleeping,
            )
            return False
        finally:
            self._echo_waiters.pop(code, None)

    async def _ensure_notify(self) -> bool:
        """Best-effort FFE2 subscribe so command echoes can be observed.

        Idempotent — subscribes only once per connection. On the first
        successful subscribe it also runs the one-off settle (yield to the loop
        so bleak's notification reader spins up, then a short pause) so the
        reader doesn't miss the first echo burst. Returns ``_notify_active``.
        """
        import asyncio

        self._loop = asyncio.get_running_loop()
        if self._notify_active or self._client is None:
            return self._notify_active
        try:
            # A new subscription starts on a fresh frame.
            self._frames.reset()
            await self._client.start_notify(FFE2_UUID, self._on_notify)
            self._notify_active = True
            log.debug("FFE2 notifications enabled")
            # Let bleak's reader task initialize before the first write.
            for _ in range(5):
                await asyncio.sleep(0)
            await asyncio.sleep(0.3)
        except Exception as err:  # noqa: BLE001
            log.warning(
                "FFE2 start_notify failed (%s) — commands will use fixed-delay "
                "pacing (no echo confirmation this session)", err,
            )
        return self._notify_active

    async def send_command(
        self,
        name: str,
        frame: bytes,
        *,
        timeout: float = ECHO_TIMEOUT_S,
        max_attempts: int = 3,
        fallback_delay: float = 0.5,
        retry_only_when_sleeping: bool = True,
    ) -> bool:
        """Send one FFE1 command through the send-and-confirm layer.

        Subscribes to FFE2 (best-effort, idempotent) then echo-gates the write,
        degrading to a plain write + ``fallback_delay`` when the echo stream is
        unavailable. Use this for every one-shot command so nothing goes out
        fire-and-forget.

        Defaults mirror the official app's AppBleManager exactly:
        ``max_attempts=3`` with ``retry_only_when_sleeping=True`` — wait for the
        echo, and re-send only while the machine is *sleeping* (up to 3 sends),
        otherwise proceed. This is safe for EVERY command, including motion
        commands whose echo behavior isn't capture-verified: a retry fires only
        when the machine is asleep, which means it hasn't processed the command,
        so a resend can't double-actuate; and in the awake-but-no-echo case it
        simply proceeds (no blind re-send). Pass ``retry_only_when_sleeping=
        False`` to retry on any timeout — appropriate only for commands
        confirmed to echo (``brew()`` does this for its verified sequence).
        """
        import asyncio

        if self._client is None:
            raise RuntimeError("send_command called without a connection")
        await self._ensure_notify()
        if self._notify_active:
            return await self.write_confirmed(
                name, frame, timeout=timeout, max_attempts=max_attempts,
                retry_only_when_sleeping=retry_only_when_sleeping,
            )
        log.info(
            "BLE write '%s' (degraded, %d bytes): %s", name, len(frame), frame.hex(),
        )
        await self._client.write_gatt_char(FFE1_UUID, frame, response=False)
        await asyncio.sleep(fallback_delay)
        return False

    async def read_status_snapshot(self, timeout: float = 3.0) -> dict | None:
        """Wait for one RD_MachineInfo (40521) status reply and return its decode.

        The machine sends the status reply once in answer to each handshake
        (8100), and at no other time; we subscribe to FFE2, send a handshake,
        and await the reply. If ``on_event`` is wired (it is for every integration
        connection now), the same status reply is also dispatched to the entities
        during the wait — so this both *returns* the snapshot (for an awaitable
        refresh) and *refreshes* the sensors as a side effect.

        Returns the decoded dict, or None if no status reply arrived in time (e.g.
        FFE2 notify unavailable). Requires an open connection.
        """
        import asyncio

        if self._client is None or not self._client.is_connected:
            raise RuntimeError("read_status_snapshot called without a connection")
        self._loop = asyncio.get_running_loop()
        if not await self._ensure_notify():
            return None  # no echo/notify stream — can't observe the status reply
        pending = self._snapshot_future
        if pending is not None and not pending.done():
            # A read already asked: its reply answers this one too.
            try:
                return await asyncio.wait_for(asyncio.shield(pending), timeout=timeout)
            except asyncio.TimeoutError:
                return None
        future = self._snapshot_future = self._loop.create_future()
        try:
            # The handshake is what makes the machine send the status reply.
            # Confirmed and re-sent like any command: a machine asleep can miss
            # the first frame, and a single unconfirmed handshake then left the
            # refresh with nothing at all to read.
            try:
                await self.write_confirmed("handshake", packet_handshake())
            except Exception as err:  # noqa: BLE001
                log.debug("snapshot handshake nudge failed: %s", err)
            try:
                decoded = await asyncio.wait_for(asyncio.shield(future), timeout=timeout)
                log.info("BLE status snapshot: %s", decoded)
                return decoded
            except asyncio.TimeoutError:
                log.warning(
                    "BLE status snapshot: no status reply within %.1fs", timeout,
                )
                return None
        finally:
            if self._snapshot_future is future:
                self._snapshot_future = None

    async def brew(self, recipe: dict) -> None:
        """Send the brew sequence to FFE1 (handshake, bypass+dose, set-cup,
        recipe, execute), each step only once the machine accepted the last.

        Subscribes to FFE2 notifications first, so any decoded events arriving
        before the brew finishes are delivered to `on_event`. Returns once
        EXECUTE is accepted — call `wait_for_completion` to block until
        `RD_ENJOY` arrives.

        Raises :class:`CommandRefused` when the machine refuses a step, and
        :class:`CommandUnanswered` when a step gets no reply or replies cannot
        be read at all. Either way EXECUTE is never sent: executing on top of a
        recipe the machine did not take grinds at whatever size it last held.
        Raises :class:`ValueError` before sending anything for a tea whose
        water no dose can carry.
        """
        import asyncio

        if self._client is None or not self._client.is_connected:
            raise RuntimeError("Not connected — call connect() or use async context manager")

        self._enjoy.clear()
        self._loop = asyncio.get_running_loop()

        # All notifications (scale, water, machine info, brew progress events)
        # AND command replies arrive on FFE2. BlueZ can refuse the subscription
        # (`[org.bluez.Error.NotPermitted] Notify acquired` when another
        # Bluetooth consumer on the host holds the handle); with no replies to
        # read, no step can be confirmed, so the brew does not start.
        self._notify_active = False
        await self._ensure_notify()
        if not self._notify_active:
            raise CommandUnanswered(
                "subscribe", "the machine's replies cannot be read, so no step can be confirmed",
            )

        # App-faithful sequence (2026-07-22). The official app's recipe brew is
        # only: bypass+dose(8102) → set-cup(8104) → recipe(8001/8004) →
        # execute(8002). It does NOT switch mode (11511 only stores a mode flag
        # and never touches the grind path; grinding is selected by
        # 8001-vs-8004). The handshake 8100 is kept as the connection
        # kickstart; it is the first frame, and a just-woken machine often
        # needs it re-sent.
        #
        # Grind SIZE rides INSIDE the 8001 recipe blob — no separate 8006
        # (APP_GRINDER_IN). The 8002 EXECUTE handler positions the burrs to the
        # committed grind and grinds+brews autonomously. An injected 8006
        # writes the grind registers AND bumps the work-state out-of-band,
        # leaving the recipe commit inconsistent → the machine rejects with an
        # abnormal-gear error (seen live at both grind 1 and 50). The recipe's
        # size is applied only by 8001 committing, so 8002 goes out only once
        # 8001 is accepted — exactly like the app, which stops at the first
        # refused or unanswered step.
        frames = build_brew_frames(recipe)
        names = ("handshake", "bypass+dose", "set_cup", "recipe", "execute")
        for name, frame in zip(names, frames):
            if not await self.write_confirmed(
                name, frame, timeout=BREW_STEP_TIMEOUT_S, max_attempts=BREW_STEP_ATTEMPTS,
            ):
                raise CommandUnanswered(name)
            await asyncio.sleep(SETTLE_AFTER_ECHO_S)

        if not self._client.is_connected:
            raise RuntimeError(
                "BLE link dropped during brew-frame burst — frames may not "
                "have been transmitted"
            )
        log.info(
            "xBloom brew sequence sent for recipe '%s' (%d pours, link still up)",
            recipe.get("name"), recipe.get("pour_count", "?"),
        )

    async def wait_for_completion(self, timeout: float = 600.0) -> bool:
        """Block until `RD_ENJOY` arrives or `timeout` seconds elapse.

        Returns True if the brew completed (enjoy fired), False on timeout
        OR if notifications never started (we have no way to know when the
        brew actually ends, so we just hold the connection briefly to let
        the frames take effect, then return).
        """
        import asyncio

        if not getattr(self, "_notify_active", False):
            # Without notifications, we can't observe RD_ENJOY. Hold the link
            # for a short moment so the writes settle, then let the caller
            # disconnect. The machine continues the brew autonomously.
            await asyncio.sleep(2)
            return False

        import time

        if self._enjoy.is_set():
            return True
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        enjoy = asyncio.ensure_future(self._enjoy.wait())
        lost = asyncio.ensure_future(self._link_lost.wait())
        silent = False
        try:
            while True:
                left = deadline - loop.time()
                if left <= 0:
                    break
                done, _ = await asyncio.wait({enjoy, lost}, timeout=min(left, SILENCE_CHECK_S),
                                             return_when=asyncio.FIRST_COMPLETED)
                if done:
                    break
                quiet = time.monotonic() - self._last_frame_at
                if quiet > LINK_SILENT_S:
                    log.warning(
                        "no frame from %s for %ds — treating the link as lost",
                        self._name, int(quiet),
                    )
                    silent = True
                    self._link_lost.set()
                    break
        finally:
            for task in (enjoy, lost):
                if not task.done():
                    task.cancel()
        if self._enjoy.is_set():
            return True
        if silent:
            # Let go of the link: a proxy holding it keeps the machine from
            # being reached again on a new one.
            try:
                await asyncio.wait_for(self.disconnect(), SILENT_DISCONNECT_S)
            except Exception as err:  # noqa: BLE001 — the link is given up either way
                log.debug("BLE disconnect from a silent link failed: %r", err)
                self._client = None
            return False
        if self._link_lost.is_set():
            log.warning("BLE link dropped before the brew's end was heard")
            return False
        log.warning("brew did not complete within %ds — disconnecting anyway", timeout)
        return False
