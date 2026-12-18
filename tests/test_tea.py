"""Tea (cup_type 4): water through the tea insert, grinder off.

A tea's water is set per pour, so the coffee rules (ratio, total = dose x
ratio, grind, rpm) do not apply, and the blob must carry its volumes
unchanged even though the firmware gate ties them to the dose.
"""
from __future__ import annotations

import copy
import struct

import pytest

from xbloom import ble
from xbloom import recipe_validate as rv
from xbloom import spec

TEA = {
    "name": "Sencha", "dose_g": 3.0, "cup_type": 4, "pour_count": 3,
    "bypass_water_enabled": 2,
    "pours": [
        {"volume_ml": 100, "temperature_c": 80, "pattern": 1, "flow_rate": 3.0,
         "pause_s": 90, "agitate_before": 2, "agitate_after": 2},
        {"volume_ml": 100, "temperature_c": 80, "pattern": 1, "flow_rate": 3.0,
         "pause_s": 60, "agitate_before": 2, "agitate_after": 2},
        {"volume_ml": 50, "temperature_c": 85, "pattern": 1, "flow_rate": 3.0,
         "pause_s": 0, "agitate_before": 2, "agitate_after": 2},
    ],
}


def mut(**over):
    r = copy.deepcopy(TEA)
    r.update(over)
    return r


def with_pour(idx, **over):
    r = copy.deepcopy(TEA)
    r["pours"][idx].update(over)
    return r


def _unencodable_tea():
    pour = {"temperature_c": 80, "pattern": 1, "flow_rate": 3.0, "pause_s": 0}
    vols = [240, 240, 239, 138]
    return mut(pour_count=4, pours=[{**pour, "volume_ml": v} for v in vols])


@pytest.mark.parametrize(
    "recipe, expect_keys",
    [
        (TEA, set()),
        (with_pour(0, pause_s=120), set()),
        (with_pour(0, pause_s=121), {"pours.0.pause_s"}),
        (with_pour(0, pause_s=60.5), {"pours.0.pause_s"}),
        (with_pour(1, volume_ml=0), {"pours.1.volume_ml"}),
        (with_pour(1, volume_ml=100.5), {"pours.1.volume_ml"}),
        (with_pour(1, volume_ml=241), {"pours.1.volume_ml"}),
        (with_pour(1, volume_ml="100"), {"pours.1.volume_ml"}),
        (with_pour(2, temperature_c=30), {"pours.2.temperature_c"}),
        (mut(dose_g=6.0), {"dose_g"}),
        (mut(pour_count=2), {"pour_count"}),
        (mut(name=""), {"name"}),
        (_unencodable_tea(), {"pours"}),
    ],
    ids=[
        "valid tea without ratio, grind or rpm",
        "a 120 s steep is allowed",
        "a 121 s steep is refused",
        "a steep of part seconds is refused",
        "an empty pour is refused",
        "part ml is refused",
        "a pour above 240 ml is refused",
        "a volume that is not a number is refused",
        "a temperature the machine cannot set is refused",
        "a dose above the tea window is refused",
        "a pour count that does not match the pours is refused",
        "a tea needs a name",
        "a tea whose water cannot be sent is refused",
    ],
)
def test_validate_tea(recipe, expect_keys):
    assert set(rv.validate_recipe(recipe)) == expect_keys


def test_a_tea_whose_water_cannot_be_sent_says_so():
    assert rv.validate_recipe(_unencodable_tea()) == {
        "pours": "tea_water_not_encodable"
    }


def test_sending_a_tea_whose_water_cannot_be_sent_raises():
    with pytest.raises(ValueError):
        ble.build_brew_frames(_unencodable_tea())
    with pytest.raises(ValueError):
        ble.packet_slot_write(0, _unencodable_tea())


def test_sending_a_tea_leaves_the_recipe_alone():
    recipe = mut(grinder_size=50, grinder_size_enabled=1, rpm=100)
    before = copy.deepcopy(recipe)
    ble.build_brew_frames(recipe)
    ble.packet_slot_write(0, recipe)
    assert recipe == before


def test_coffee_still_keeps_the_59_s_pause():
    from test_validate_behaviour import VALID

    coffee = copy.deepcopy(VALID)
    coffee["pours"][0]["pause_s"] = 60
    assert set(rv.validate_recipe(coffee)) == {"pours.0.pause_s"}


def _f32(x: float) -> float:
    return struct.unpack("<f", struct.pack("<f", float(x)))[0]


def _gate_target(ratio_byte: int, dose_i: int) -> int:
    return int(_f32(_f32(_f32(ratio_byte) / _f32(10.0)) * _f32(dose_i)))


@pytest.mark.parametrize(
    "volumes, dose",
    [([100, 100, 50], 3.0), ([60], 1.0), ([240] * 9, 5.0), ([37, 113, 71], 2.5)],
)
def test_tea_wire_dose_keeps_every_pour(volumes, dose):
    wire = ble.tea_wire_dose(volumes, dose)
    assert wire is not None and wire >= dose
    int_vols, ratio_byte = ble._gate_consistent_volumes(
        [float(v) for v in volumes], wire
    )
    assert int_vols == volumes
    assert _gate_target(ratio_byte, wire) == sum(volumes)


def test_a_tea_brews_with_the_grinder_off_and_its_own_water():
    frames = ble.build_brew_frames(TEA)
    wire = ble.tea_wire_dose([100, 100, 50], 3.0)
    expected_blob = ble.encode_recipe_blob(
        TEA["pours"], grinder_size=0, dose_g=wire, rpm=0
    )
    assert frames[1] == ble._build_frame(ble.CMD_BYPASS_DOSE, [0, 0, wire])
    assert frames[3] == ble._build_frame(
        ble.CMD_RECIPE_NO_GRIND, raw_bytes=expected_blob
    )
    assert [expected_blob[1 + 8 * k] for k in range(3)] == [100, 100, 50]


def test_a_tea_ignores_grinder_settings_left_on_the_recipe():
    leftover = mut(grinder_size=50, grinder_size_enabled=1, rpm=100)
    assert ble.build_brew_frames(leftover) == ble.build_brew_frames(TEA)


def test_a_tea_slot_is_written_with_the_grinder_off():
    frame = ble.packet_slot_write(0, mut(grinder_size=50, grinder_size_enabled=1))
    assert frame == ble.packet_slot_write(0, TEA)
    wire = ble.tea_wire_dose([100, 100, 50], 3.0)
    blob = ble.encode_recipe_blob(TEA["pours"], grinder_size=0, dose_g=wire, rpm=0)
    payload = bytes([0, ble.slot_flags(True, False)]) + blob
    assert frame == ble._build_frame(
        ble.CMD_SLOT_RECIPE_SEND, raw_bytes=payload, frame_type=2
    )


def test_tea_constants_match_the_cup_table():
    assert spec.CUP_API_TO_LABEL[spec.TEA_CUP_API] == "Tea"
    assert spec.TEA_POUR_PAUSE_S.max <= 127


def test_a_5_g_tea_with_170_ml_pours_all_170_ml():
    tea = mut(dose_g=5.0, pour_count=1,
              pours=[{**TEA["pours"][0], "volume_ml": 170, "pause_s": 0}])
    assert rv.validate_recipe(tea) == {}
    blob = ble.build_brew_frames(tea)[3]
    wire = ble.tea_wire_dose([170], 5.0)
    assert blob == ble._build_frame(
        ble.CMD_RECIPE_NO_GRIND,
        raw_bytes=ble.encode_recipe_blob(
            tea["pours"], grinder_size=0, dose_g=wire, rpm=0
        ),
    )
    assert ble._gate_consistent_volumes([170.0], wire)[0] == [170]
