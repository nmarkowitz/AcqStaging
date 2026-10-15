import copy
from pathlib import Path
from typing import Any

import pytest
from zone_helpers import DEFAULT_ZONES_DICT

from acq_staging.configuration import (
    DEFAULT_SAFETY_ZONES_PATH,
    DEFAULT_STAGE_PRESETS_PATH,
    default_simulation_config,
    load_safety_zones,
    load_stage_presets,
    safety_zones_from_dict,
    save_safety_zones,
)
from acq_staging.errors import ConfigurationError, MotionSafetyError
from acq_staging.factory import build_simulation_axes
from acq_staging.models import (
    HOME_ORDER,
    AxisName,
    MosaicSequenceSpec,
    MosaicTilingSpec,
    StagePreset,
)
from acq_staging.safety_zones import SafetyZoneConfig
from acq_staging.services import MotionService

X, Y, Z, R = AxisName.X, AxisName.Y, AxisName.Z, AxisName.ROTATION


def zones_data() -> dict[str, Any]:
    return copy.deepcopy(DEFAULT_ZONES_DICT)


def zones() -> SafetyZoneConfig:
    return safety_zones_from_dict(zones_data())


def pose(x: float = 100.0, y: float = 100.0, z: float = 10.0, r: float = 0.0) -> dict[
    AxisName, float
]:
    return {X: x, Y: y, Z: z, R: r}


def ready_service(safety: SafetyZoneConfig | None = None) -> MotionService:
    config = default_simulation_config()
    service = MotionService(
        config, build_simulation_axes(config), safety_zones=safety or zones()
    )
    service.connect_all()
    service.home_all()
    return service


def positions(service: MotionService) -> tuple[float, ...]:
    return tuple(service.axes[axis].get_position() for axis in HOME_ORDER)


# --- configuration file ---------------------------------------------------------------


def test_default_file_loads_and_round_trips(tmp_path: Path) -> None:
    loaded = load_safety_zones(DEFAULT_SAFETY_ZONES_PATH)
    path = tmp_path / "zones.json"
    save_safety_zones(loaded, path)
    assert load_safety_zones(path) == loaded


def test_default_file_keeps_stage_presets_legal() -> None:
    presets = load_stage_presets(DEFAULT_STAGE_PRESETS_PATH)
    loaded = load_safety_zones(DEFAULT_SAFETY_ZONES_PATH)
    home = dict(loaded.home_positions)
    imaging = presets.moves(StagePreset.IMAGING)
    assert loaded.pose_violations(home) == []
    assert loaded.sequence_violation(home, imaging) is None
    imaging_pose = {**home, **dict(imaging)}
    assert loaded.sequence_violation(imaging_pose, presets.moves(StagePreset.SLICING)) is None


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (lambda d: d.update(schema_version=2), "schema_version"),
        (lambda d: d.update(x_range_mm=[10.0, 5.0]), "x_range_mm"),
        (lambda d: d.update(z_min_mm=-1.0), "z_min_mm: must lie within 0-300"),
        (lambda d: d.pop("z_min_mm"), "missing 'z_min_mm'"),
        (lambda d: d.pop("z_safe_rotation_mm"), "missing 'z_safe_rotation_mm'"),
        (lambda d: d.update(z_safe_rotation_mm=-1.0), "z_safe_rotation_mm"),
        (lambda d: d.update(z_safe_rotation_mm=301.0), "z_safe_rotation_mm"),
        (lambda d: d["z_limit_by_rotation"][1].update(max_z_mm=0.0), "above z_min_mm"),
        (lambda d: d["z_limit_by_rotation"][1].update(max_z_mm=301.0), "at most 300"),
        (lambda d: d["low_y_zone"].update(y_below_mm=500.0), "y1 < y2 < y3"),
        (lambda d: d["low_y_zone"].update(z_below_mm=0.0), "z1 < z2"),
        (lambda d: d.update(rotation_range_deg=[5.0, 30.0]), "include 0"),
        (lambda d: d["z_limit_by_rotation"].pop(0), "cover"),
        (lambda d: d["z_limit_by_rotation"].reverse(), "strictly increase"),
        (lambda d: d["home_positions"].pop("z"), "home_positions"),
        (lambda d: d.update(y_range_mm=[0.0, True]), "expected a number"),
        (lambda d: d.update(x_range_mm=[0.0]), "minimum, maximum"),
        (lambda d: d.pop("low_y_zone"), "missing"),
    ],
)
def test_invalid_files_are_rejected(change: Any, message: str) -> None:
    data = zones_data()
    change(data)
    with pytest.raises(ConfigurationError, match=message):
        safety_zones_from_dict(data)


# --- geometry -------------------------------------------------------------------------


def test_max_z_interpolates_linearly_and_rejects_outside_table() -> None:
    envelope = zones()
    assert envelope.max_z(0.0) == 100.0
    assert envelope.max_z(15.0) == pytest.approx(80.0)
    assert envelope.max_z(-30.0) == 60.0
    with pytest.raises(ConfigurationError, match="outside"):
        envelope.max_z(31.0)


def test_low_y_arm_requires_z_strictly_below_z2_and_zero_rotation() -> None:
    envelope = zones()
    assert envelope.pose_violations(pose(y=39.9, z=19.9)) == []
    assert envelope.pose_violations(pose(y=39.9, z=20.0))  # strict "<"
    assert envelope.pose_violations(pose(y=39.9, z=5.0, r=0.04)) == []  # within tolerance
    assert any("rotation 0" in r for r in envelope.pose_violations(pose(y=10.0, r=5.0)))
    # At y2 the arm ends and the lookup-table limit applies instead.
    assert envelope.pose_violations(pose(y=40.0, z=90.0)) == []


def test_ranges_and_rotation_limit_are_enforced() -> None:
    envelope = zones()
    assert envelope.pose_violations(pose(x=301.0))
    assert envelope.pose_violations(pose(z=101.0))  # table limit at 0 deg is 100
    assert any("below the minimum" in r for r in envelope.pose_violations(pose(z=-1.0)))
    assert envelope.pose_violations(pose(r=31.0))
    assert envelope.pose_violations(pose(z=70.0, r=20.0)) == []  # limit 73.3 at 20 deg
    assert envelope.pose_violations(pose(z=74.0, r=20.0)) != []


def test_upper_z_bound_comes_only_from_the_lookup_table() -> None:
    data = zones_data()
    data["z_limit_by_rotation"][1]["max_z_mm"] = 250.0
    envelope = safety_zones_from_dict(data)
    assert envelope.pose_violations(pose(z=240.0)) == []
    assert envelope.pose_violations(pose(z=251.0)) != []


def test_y_move_into_the_arm_at_high_z_is_rejected() -> None:
    envelope = zones()
    assert envelope.move_violations(pose(y=100.0, z=50.0), Y, 10.0)
    assert envelope.move_violations(pose(y=100.0, z=10.0), Y, 10.0) == []


def test_rotation_move_checks_table_nodes_between_endpoints() -> None:
    data = zones_data()
    data["z_limit_by_rotation"] = [
        {"rotation_deg": -30.0, "max_z_mm": 100.0},
        {"rotation_deg": 0.0, "max_z_mm": 50.0},
        {"rotation_deg": 30.0, "max_z_mm": 100.0},
    ]
    envelope = safety_zones_from_dict(data)
    start = pose(z=80.0, r=-30.0)
    # Both endpoints allow Z=80, but rotating through 0 deg does not.
    assert envelope.pose_violations(start) == []
    assert envelope.pose_violations({**start, R: 30.0}) == []
    assert any("through 0" in r for r in envelope.move_violations(start, R, 30.0))


def test_rotation_requires_z_at_or_below_the_rotation_safe_height() -> None:
    envelope = zones()  # z_safe_rotation_mm = 60; the table allows Z up to 100 at 0 deg
    assert envelope.pose_violations(pose(z=80.0)) == []
    assert any(
        "rotation requires Z <= 60" in r for r in envelope.move_violations(pose(z=80.0), R, 5.0)
    )
    assert envelope.move_violations(pose(z=60.0), R, 5.0) == []
    # Non-rotation moves and zero-length rotations are not affected.
    assert envelope.move_violations(pose(z=80.0), X, 50.0) == []
    assert envelope.move_violations(pose(z=80.0), R, 0.0) == []


def test_service_refuses_rotation_above_the_rotation_safe_height() -> None:
    service = ready_service()
    service.move_absolute(Y, 50.0)
    service.move_absolute(Z, 70.0)
    with pytest.raises(MotionSafetyError, match="rotation requires Z <= 60"):
        service.move_absolute(R, 5.0)
    assert service.axes[R].get_position() == 0.0
    service.move_absolute(Z, 60.0)
    service.move_absolute(R, 5.0)
    assert service.axes[R].get_position() == 5.0


def test_sequence_reports_first_unsafe_step() -> None:
    envelope = zones()
    moves = [(Y, 100.0), (Z, 50.0), (Y, 10.0), (X, 5.0)]
    violation = envelope.sequence_violation(pose(y=0.0, z=0.0), moves, "step")
    assert violation is not None and violation.startswith("step 3 (y 100 -> 10)")


# --- service enforcement (simulation only) --------------------------------------------


def test_unsafe_move_is_refused_without_motion() -> None:
    service = ready_service()
    before = positions(service)
    with pytest.raises(MotionSafetyError, match="requires Z < 20"):
        service.move_absolute(Z, 30.0)
    assert positions(service) == before


def test_move_back_into_the_arm_is_refused() -> None:
    service = ready_service()
    service.move_absolute(Y, 50.0)
    service.move_absolute(Z, 30.0)
    with pytest.raises(MotionSafetyError, match="safe zone"):
        service.move_relative(Y, -40.0)
    assert service.axes[Y].get_position() == 50.0


def test_rotation_in_the_arm_is_refused() -> None:
    service = ready_service()
    with pytest.raises(MotionSafetyError, match="rotation 0"):
        service.move_absolute(R, 10.0)
    service.move_absolute(Y, 50.0)
    service.move_absolute(R, 10.0)
    assert service.axes[R].get_position() == 10.0


def test_unknown_position_refuses_motion() -> None:
    service = ready_service()
    service.disconnect(R)
    with pytest.raises(MotionSafetyError, match="position unknown"):
        service.move_absolute(X, 5.0)


def test_missing_safety_zones_refuse_everything() -> None:
    config = default_simulation_config()
    service = MotionService(config, build_simulation_axes(config), safety_zones=None)
    service.connect_all()
    with pytest.raises(MotionSafetyError, match="not loaded"):
        service.home_all()
    with pytest.raises(MotionSafetyError, match="not loaded"):
        service.home(X)


def test_preset_is_refused_before_its_first_step() -> None:
    service = ready_service()
    before = positions(service)
    with pytest.raises(MotionSafetyError, match="preset step 1"):
        service.move_to_preset(((Z, 30.0), (Y, 50.0)))
    assert positions(service) == before
    service.move_to_preset(((Y, 50.0), (Z, 30.0)))
    assert positions(service)[1:3] == (50.0, 30.0)


def test_motion_test_picks_the_safe_direction() -> None:
    service = ready_service()
    distance = service.config.components[Z].motion.test_distance
    start = 20.0 - distance / 2
    service.move_absolute(Z, start)
    _start, target = service.motion_test(Z)
    assert target == pytest.approx(start - distance)
    assert service.axes[Z].get_position() == start


def tiling(begin_y: float, z: float, rotation: float = 0.0) -> MosaicTilingSpec:
    return MosaicTilingSpec.from_endpoints(1.0, 1.0, 100.0, begin_y, 101.0, begin_y + 1.0,
                                           z, rotation)


def test_mosaic_plan_refuses_a_tiling_in_the_arm_before_any_motion() -> None:
    service = ready_service()
    service.move_absolute(Y, 50.0)
    before = positions(service)
    spec = MosaicSequenceSpec(tiling(10.0, 30.0), tiling(60.0, 30.0, 10.0), 5.0,
                              run_tiling_two=False)
    with pytest.raises(MotionSafetyError, match="mosaic step"):
        service.run_mosaic_sequence(spec)
    assert positions(service) == before


def test_mosaic_plan_refuses_an_unsafe_rotation_transition() -> None:
    service = ready_service()
    service.move_absolute(Y, 50.0)
    # Tiling 2 rotates to 25 deg (limit 66.7) while Z stays at a too-high safe transition Z.
    spec = MosaicSequenceSpec(tiling(60.0, 30.0), tiling(60.0, 30.0, 25.0), 80.0)
    with pytest.raises(MotionSafetyError, match="requires Z <="):
        service.plan_mosaic_sequence(spec)
    safe = MosaicSequenceSpec(tiling(60.0, 30.0), tiling(60.0, 30.0, 25.0), 10.0)
    assert len(service.plan_mosaic_sequence(safe)) == 2


def test_home_all_is_refused_before_any_axis_homes() -> None:
    service = ready_service()
    service.move_absolute(X, 10.0)
    service.move_absolute(Y, 50.0)
    service.move_absolute(Z, 30.0)
    before = positions(service)
    with pytest.raises(MotionSafetyError, match="Home All step 2"):
        service.home_all()
    assert positions(service) == before
    with pytest.raises(MotionSafetyError, match="homing y"):
        service.home(Y)
