"""Tests for the one-off brew scaler (xbloom/brew_scale.py)."""
from __future__ import annotations


from xbloom import brew_scale
from xbloom import ble
from xbloom import recipe_build
from xbloom.recipe_validate import validate_recipe

# "Sweetness Recipe" 872025 shape (dose 20, ratio 15, 300 ml over 5 pours).
_RECIPE = {
    "name": "Sweetness",
    "dose_g": 20.0,
    "water_ratio": 15.0,
    "grinder_size": 50,
    "grinder_size_enabled": 1,
    "rpm": 100,
    "cup_type": 3,
    "pours": [
        {"volume_ml": 30, "temperature_c": 92, "pattern": 3, "flow_rate": 3.2,
         "pause_s": 20, "agitate_before": 2, "agitate_after": 2},
        {"volume_ml": 90, "temperature_c": 92, "pattern": 2, "flow_rate": 3.2,
         "pause_s": 20, "agitate_before": 2, "agitate_after": 2},
        {"volume_ml": 60, "temperature_c": 92, "pattern": 2, "flow_rate": 3.2,
         "pause_s": 20, "agitate_before": 2, "agitate_after": 2},
        {"volume_ml": 60, "temperature_c": 92, "pattern": 2, "flow_rate": 3.2,
         "pause_s": 20, "agitate_before": 2, "agitate_after": 2},
        {"volume_ml": 60, "temperature_c": 85, "pattern": 1, "flow_rate": 3.5,
         "pause_s": 5, "agitate_before": 2, "agitate_after": 2},
    ],
}


def _vols(r):
    return [p["volume_ml"] for p in r["pours"]]


def test_dose_only_scales_pours_proportionally():
    # Same ratio (15), dose 20 → 30 g ⟹ ×1.5.
    out = brew_scale.scale_recipe(_RECIPE, dose_g=30, ratio=15.0)
    assert _vols(out) == [45.0, 135.0, 90.0, 90.0, 90.0]
    assert sum(_vols(out)) == 450.0            # 30 × 15
    assert out["dose_g"] == 30.0 and out["water_ratio"] == 15.0


def test_identity_when_unchanged():
    out = brew_scale.scale_recipe(_RECIPE, dose_g=20, ratio=15.0)
    assert _vols(out) == [30.0, 90.0, 60.0, 60.0, 60.0]


def test_ratio_change_scales_water_only():
    # Dose fixed (20), ratio 15 → 18 ⟹ ×1.2 water.
    out = brew_scale.scale_recipe(_RECIPE, dose_g=20, ratio=18.0)
    assert sum(_vols(out)) == 360.0            # 20 × 18
    assert out["water_ratio"] == 18.0


def test_original_not_mutated():
    before = _vols(_RECIPE)
    brew_scale.scale_recipe(_RECIPE, dose_g=40, ratio=20.0, grind_size=70)
    assert _vols(_RECIPE) == before            # source untouched
    assert _RECIPE["grinder_size"] == 50


def test_grind_override():
    out = brew_scale.scale_recipe(_RECIPE, dose_g=20, ratio=15.0, grind_size=65)
    assert out["grinder_size"] == 65


def test_scaled_recipe_still_encodes_a_valid_blob():
    # A scaled recipe must still produce a well-formed blob (ratio×10 tail).
    out = brew_scale.scale_recipe(_RECIPE, dose_g=25, ratio=16.0, grind_size=55)
    blob = ble.encode_recipe_blob(
        out["pours"], grinder_size=55, dose_g=25.0, rpm=100,
    )
    assert blob[-1] == 160          # ratio 16.0 × 10
    assert blob[-2] == 55           # grind


# ── a one-off temperature: the first pour lands on it, the rest keep their offset ──
import pytest

from xbloom import spec

RT, BP = spec.ROOM_TEMP_C, spec.BOILING_POINT_C


def _temps_recipe(*temps):
    return {"pours": [{"volume_ml": 50.0, "temperature_c": t} for t in temps]}


def _temps(recipe):
    return [p["temperature_c"] for p in recipe["pours"]]


def test_the_first_pour_lands_on_the_temperature_and_the_rest_keep_their_offset():
    shifted = brew_scale.with_first_pour_temperature(_temps_recipe(93.0, 93.0, 85.0), 90.0)
    assert _temps(shifted) == [90.0, 90.0, 82.0]


def test_a_moved_pour_stays_within_the_brewers_degrees():
    assert _temps(brew_scale.with_first_pour_temperature(_temps_recipe(93.0, 41.0), 90.0)) == [90.0, 40.0]
    assert _temps(brew_scale.with_first_pour_temperature(_temps_recipe(80.0, 94.0), 95.0)) == [95.0, 95.0]


def test_rt_and_bp_are_settings_not_degrees():
    shift = brew_scale.with_first_pour_temperature
    assert _temps(shift(_temps_recipe(93.0, 85.0), BP)) == [BP, BP]
    assert _temps(shift(_temps_recipe(93.0, 85.0), RT)) == [RT, RT]
    assert _temps(shift(_temps_recipe(BP, 85.0), 90.0)) == [90.0, 85.0]
    assert _temps(shift(_temps_recipe(RT, 85.0, 96.0), 90.0)) == [90.0, 85.0, 96.0]
    assert _temps(shift(_temps_recipe(BP, BP, 85.0), 90.0)) == [90.0, 90.0, 85.0]
    assert _temps(shift(_temps_recipe(93.0, BP, RT), 90.0)) == [90.0, BP, RT]


def test_a_recipe_without_pours_is_left_alone():
    recipe = {"name": "Empty"}
    assert brew_scale.with_first_pour_temperature(recipe, 90.0) is recipe


def test_the_temperature_shift_leaves_the_original_recipe_alone():
    recipe = _temps_recipe(93.0, 85.0)
    brew_scale.with_first_pour_temperature(recipe, 90.0)
    assert _temps(recipe) == [93.0, 85.0]


@pytest.mark.parametrize("value", [19, 21, 39, 96, 97, 99, 90.5, 95.5, float("nan"), float("inf"), True])
def test_a_temperature_the_brewer_has_no_setting_for_is_refused(value):
    with pytest.raises(ValueError):
        brew_scale.with_first_pour_temperature(_temps_recipe(93.0), value)


@pytest.mark.parametrize("value, settable", [
    (20, True), (20.0, True), (98, True), (40, True), (95.0, True), (90, True),
    (19, False), (21, False), (39, False), (96, False), (97, False), (99, False),
    (90.5, False), (float("nan"), False), (float("inf"), False), (True, False), ("90", False), (None, False),
])
def test_which_temperatures_the_brewer_can_be_set_to(value, settable):
    assert spec.brew_temp_is_settable(value) is settable


def test_a_scaled_copy_of_a_built_recipe_is_consistent_and_valid():
    built = recipe_build.build(
        {"name": "Test", "cup_type": "Other", "dose_g": 18, "ratio": 16, "grind_size": 50}).recipe
    out = brew_scale.scale_recipe(built, dose_g=20, ratio=15.0, grind_size=55)
    assert (out["ratio"], out["grind_size"], out["grinder_size"]) == ("1:15", 55, 55)
    assert validate_recipe(out) == {}
    # A recipe read from the cloud has neither name, and gains none.
    assert not {"ratio", "grind_size"} & brew_scale.scale_recipe(_RECIPE, dose_g=20, ratio=15.0, grind_size=55).keys()
