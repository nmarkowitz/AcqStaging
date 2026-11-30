"""Rotation angles are one turn: 360 deg is 0 deg and 355 deg is -5 deg."""

from __future__ import annotations

import copy
from itertools import pairwise

import pytest
from zone_helpers import DEFAULT_ZONES_DICT, permissive_zones

from acq_staging.adapters.simulated import SimulatedMotionAxis
from acq_staging.adapters.wrapped_rotation import WrappedRotationAxis
from acq_staging.configuration import default_simulation_config, safety_zones_from_dict
from acq_staging.errors import ConfigurationError, MotionSafetyError
from acq_staging.factory import build_simulation_axes
from acq_staging.models import (
    AxisName,
    MosaicSequenceSpec,
    MosaicTilingSpec,
    angle_distance_deg,
    rotation_path_deg,
    wrap_deg,
)
from acq_staging.services import MotionService

X, Y, Z, R = AxisName.X, AxisName.Y, AxisName.Z, AxisName.ROTATION


def ready_service() -> MotionService:
    config = default_simulation_config()
    service = MotionService(
        config, build_simulation_axes(config), safety_zones=permissive_zones()
    )
    service.connect_all()
    service.home_all()
    return service


def recorded_targets(service: MotionService) -> list[float]:
    """Record the absolute targets the wrapper sends to the underlying stage."""
    wrapper = service.axes[R]
    assert isinstance(wrapper, WrappedRotationAxis)
    inner = wrapper.inner
    assert isinstance(inner, SimulatedMotionAxis)
    targets: list[float] = []
    original = inner.move_absolute

    def move_absolute(destination: float) -> None:
        targets.append(destination)
        original(destination)

    inner.move_absolute = move_absolute  # type: ignore[method-assign]
    return targets


def test_angle_helpers_treat_one_turn_as_the_same_angle() -> None:
    assert wrap_deg(360.0) == 0.0
    assert wrap_deg(355.0) == -5.0
    assert wrap_deg(-185.0) == 175.0
    assert wrap_deg(180.0) == -180.0
    assert rotation_path_deg(-5.0, 355.0) == 0.0
    # The path is the wrapped difference, so it never crosses +/-180 deg.
    assert rotation_path_deg(170.0, -170.0) == -340.0
    assert angle_distance_deg(359.98, 0.0) == pytest.approx(0.02)


def test_absolute_rotation_targets_are_wrapped() -> None:
    service = ready_service()
    targets = recorded_targets(service)

    # The controller receives [0, 360) targets; short turns are one segment each.
    service.move_absolute(R, 355.0)
    assert service.pose.theta_deg == pytest.approx(-5.0)
    service.move_absolute(R, 360.0)
    assert service.pose.theta_deg == pytest.approx(0.0)
    assert targets == [pytest.approx(355.0), pytest.approx(0.0)]
    # Reaching an equivalent angle commands no move.
    service.move_absolute(R, -360.0)
    assert len(targets) == 2


def test_rotation_never_crosses_180_degrees() -> None:
    service = ready_service()
    targets = recorded_targets(service)
    service.move_absolute(R, 170.0)
    assert targets == [pytest.approx(170.0)]

    # The -340 deg turn back through 0 deg is split into two -170 deg segments, each
    # shorter than half a turn, so the controller's shortest way never crosses 180 deg.
    service.move_absolute(R, 190.0)
    assert service.pose.theta_deg == pytest.approx(-170.0)
    assert targets[1:] == [pytest.approx(0.0), pytest.approx(190.0)]
    # A jog that would cross +/-180 deg is refused before any motion.
    with pytest.raises(MotionSafetyError, match="cross"):
        service.move_relative(R, -15.0)
    assert len(targets) == 3
    service.move_relative(R, 5.0)
    assert service.pose.theta_deg == pytest.approx(-165.0)


def test_status_and_position_report_wrapped_angles() -> None:
    service = ready_service()
    service.move_absolute(R, 355.0)
    assert service.component_status(R).position == pytest.approx(-5.0)
    assert service.refresh_position(R) == pytest.approx(-5.0)


def test_safety_zones_treat_355_as_minus_5() -> None:
    envelope = safety_zones_from_dict(DEFAULT_ZONES_DICT)  # rotation range [-30, 30]
    pose = {X: 100.0, Y: 100.0, Z: 30.0, R: 355.0}
    assert envelope.pose_violations(pose) == []
    assert envelope.pose_violations({**pose, R: 300.0})  # -60 deg is outside the range
    # Turning from 340 (-20) to 20 passes 0 deg, where the table allows at most 100 mm.
    assert envelope.move_violations({**pose, Z: 55.0}, R, 20.0) == []
    assert envelope.move_violations({**pose, R: 340.0, Z: 55.0}, R, 380.0) == []


def test_safety_zone_file_rejects_angles_beyond_half_a_turn() -> None:
    data = copy.deepcopy(DEFAULT_ZONES_DICT)
    data["rotation_range_deg"] = [-5.0, 360.0]
    with pytest.raises(ConfigurationError, match=r"\[-180, 180\]"):
        safety_zones_from_dict(data)


def test_mosaic_rotation_targets_are_wrapped() -> None:
    first = MosaicTilingSpec.from_endpoints(1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 5.0, 360.0)
    second = MosaicTilingSpec.from_endpoints(1.0, 1.0, 0.0, 0.0, 1.0, 1.0, 5.0, 355.0)
    # Tiling 1 must be at 0 deg; 360 deg is accepted as the same angle.
    spec = MosaicSequenceSpec(first, second, 20.0)
    assert spec.tiling_one.rotation_deg == 0.0
    assert spec.tiling_two.rotation_deg == -5.0


def test_every_segment_is_shorter_than_half_a_turn() -> None:
    service = ready_service()
    targets = recorded_targets(service)
    service.move_absolute(R, -179.0)
    service.move_absolute(R, 179.0)
    angles = [0.0, *targets]
    for before, after in pairwise(angles):
        assert angle_distance_deg(before, after) < 180.0
    assert service.pose.theta_deg == pytest.approx(179.0)
