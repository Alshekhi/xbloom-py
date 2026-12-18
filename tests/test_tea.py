"""Tea (cup_type 4): water through the tea insert, grinder off.

A tea's water is set per pour, so the coffee rules (ratio, total = dose x
ratio, grind, rpm) do not apply, and the blob must carry all of its water
even though the firmware gate ties it to the dose.
"""

import copy

import pytest

from test_recipe_blob_gate import _gate_holds
from xbloom import ble
from xbloom import recipe_build
from xbloom import recipe_validate as rv

_POUR = {"temperature_c": 80, "pattern": 1, "flow_rate": 3.0}
TEA = {
    "name": "Sencha", "dose_g": 3.0, "cup_type": 4, "pour_count": 3,
    "pours": [
        {**_POUR, "volume_ml": 100, "pause_s": 90},
        {**_POUR, "volume_ml": 100, "pause_s": 60},
        {**_POUR, "volume_ml": 50, "pause_s": 0},
    ],
}
UNENCODABLE = TEA | {"pour_count": 4, "pours": [
    {**_POUR, "volume_ml": v, "pause_s": 0} for v in (240, 240, 239, 138)
]}
TOO_LONG = TEA | {"pour_count": 5, "pours": [{**_POUR, "volume_ml": 40, "pause_s": 110}] * 5}


def with_pour(idx, **over):
    r = copy.deepcopy(TEA)
    r["pours"][idx].update(over)
    return r


@pytest.mark.parametrize(
    "recipe, expect",
    [
        (TEA, {}),
        (with_pour(0, pause_s=120), {}),
        (with_pour(0, pause_s=121), {"pours.0.pause_s": "pause_out_of_range"}),
        (with_pour(0, pause_s=60.5), {"pours.0.pause_s": "pause_out_of_range"}),
        (with_pour(1, volume_ml=0), {"pours.1.volume_ml": "volume_out_of_range"}),
        (with_pour(1, volume_ml=-50), {"pours.1.volume_ml": "volume_out_of_range"}),
        (with_pour(1, volume_ml=100.5), {}),
        (with_pour(1, volume_ml=241), {"pours.1.volume_ml": "volume_out_of_range"}),
        (with_pour(1, volume_ml="100"), {"pours.1.volume_ml": "volume_out_of_range"}),
        (with_pour(2, temperature_c=30), {"pours.2.temperature_c": "temp_out_of_range"}),
        (TEA | {"dose_g": 6.0}, {"dose_g": "dose_out_of_range_for_cup"}),
        (TEA | {"pour_count": 2}, {"pour_count": "pour_count_mismatch"}),
        (TEA | {"name": ""}, {"name": "name_required"}),
        (TEA | {"pour_count": 1, "pours": ["x"]}, {"pours.0": "pour_invalid"}),
        (UNENCODABLE, {"pours": "tea_water_not_encodable"}),
        (TOO_LONG, {"pours": "tea_brew_too_long"}),
    ],
)
def test_validate_tea(recipe, expect):
    assert rv.validate_recipe(recipe) == expect


def test_sending_a_tea_whose_water_cannot_be_sent_raises():
    with pytest.raises(ValueError):
        ble.build_brew_frames(UNENCODABLE)
    with pytest.raises(ValueError):
        ble.packet_slot_write(0, UNENCODABLE)


@pytest.mark.parametrize(
    "volumes, dose",
    [([100, 100, 50], 3.0), ([60], 1.0), ([240] * 9, 5.0), ([37, 113, 71], 2.5),
     ([170], 5.0)],
)
def test_tea_wire_dose_keeps_every_pour(volumes, dose):
    wire = ble.tea_wire_dose(volumes, dose)
    assert wire is not None and wire >= dose
    int_vols, ratio_byte = ble._gate_consistent_volumes(
        [float(v) for v in volumes], wire
    )
    assert int_vols == volumes
    assert _gate_holds(ratio_byte, wire, sum(volumes))


def test_a_tea_is_sent_with_the_grinder_off_and_its_own_water():
    leftover = TEA | {"grinder_size": 50, "grinder_size_enabled": 1, "rpm": 100}
    before = copy.deepcopy(leftover)
    blob = ble.encode_recipe_blob(TEA["pours"], dose_g=10)
    frames = ble.build_brew_frames(leftover)
    assert frames[1] == ble._build_frame(ble.CMD_BYPASS_DOSE, [0, 0, 10])
    assert frames[3] == ble._build_frame(ble.CMD_RECIPE_NO_GRIND, raw_bytes=blob)
    assert [blob[1 + 8 * k] for k in range(3)] == [100, 100, 50]
    assert ble.packet_slot_write(0, leftover) == ble._build_frame(
        ble.CMD_SLOT_RECIPE_SEND, raw_bytes=bytes([0, ble.slot_flags(True, False)]) + blob,
        frame_type=2,
    )
    assert leftover == before


def test_a_tea_with_part_ml_pours_sends_all_its_water():
    tea = TEA | {"pour_count": 2, "pours": [
        {**_POUR, "volume_ml": 22.5, "pause_s": 0}, {**_POUR, "volume_ml": 22.5, "pause_s": 0},
    ]}
    sent = ble.recipe_as_sent(tea)
    assert rv.validate_recipe(tea) == {}
    int_vols, ratio_byte = ble._gate_consistent_volumes([22.5, 22.5], sent["dose_g"])
    assert sum(int_vols) == 45
    assert _gate_holds(ratio_byte, sent["dose_g"], 45)


@pytest.mark.parametrize("extra", [{}, {"ratio": "1:34"}])
def test_a_tea_is_stored_with_its_ratio_as_given_and_the_grinder_off(extra):
    out = rv.normalize_recipe(TEA | {"water_ratio": 250.0, "grinder_size_enabled": 1, **extra})
    assert out.get("ratio") == extra.get("ratio")
    assert (out["grinder_size_enabled"], out["bypass_water_enabled"]) == (2, 2)


def test_build_makes_a_tea_by_the_tea_rules():
    res = recipe_build.build({
        "name": "Sencha", "cup_type": "Tea", "dose_g": 2.5, "ratio": "1:20",
        "pours": [{"volume_ml": 100.5, "temperature_c": 80, "pause_s": 120},
                  {"volume_ml": 70, "temperature_c": 80}],
    })
    assert res.ok, res.errors
    assert [(p["volume_ml"], p["pause_s"]) for p in res.recipe["pours"]] == [(100.5, 120), (70, 0)]
    assert "ratio" not in res.recipe
    assert (res.recipe["grinder_size_enabled"], res.recipe["water_ratio"]) == (2, 170.5)


def test_a_coffee_is_sent_as_it_is():
    coffee = TEA | {"cup_type": 1, "dose_g": 15.0, "grinder_size_enabled": 1}
    assert ble.recipe_as_sent(coffee) is coffee
