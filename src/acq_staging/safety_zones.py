"""Vendor-neutral safe-motion envelope checked before every commanded move.

The allowed region is an L shape in Y-Z plus X and rotation ranges, in controller-home
millimetres and degrees, where a smaller Z is the safer direction:

- X in [x1, x2], Y in [y1, y3], Z >= z1, rotation in its configured range;
- below Y = y2 (the low-Y arm), Z must be strictly below z2 and rotation must be 0;
- at or above y2, Z must not exceed the rotation-dependent limit interpolated linearly
  from the ``z_limit_by_rotation`` lookup table, which is the only upper Z bound there;
- any rotation move requires Z <= ``z_safe_rotation_mm`` for its whole duration.

Rotation angles are one turn (360 deg is 0 deg): every angle is wrapped into [-180, 180)
before it is checked, and a rotation path is the wrapped difference, which never crosses
+/-180 deg (the path ``WrappedRotationAxis`` commands).

Every motion command moves one axis in a straight line, so a move is checked exactly by
evaluating its endpoints plus the breakpoints of the rules along the moving axis.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import pairwise

from acq_staging.errors import ConfigurationError
from acq_staging.models import HOME_ORDER, AxisName, wrap_deg

SAFETY_ZONES_SCHEMA_VERSION = 1
# User-defined linear ranges must stay inside the physical 0-300 mm travel of the stages.
LINEAR_TRAVEL_MM = (0.0, 300.0)

# A pose in controller-home coordinates keyed by axis; all four axes are required.
PoseMap = Mapping[AxisName, float]


@dataclass(frozen=True, slots=True)
class ZLimitPoint:
    """One lookup-table row: the highest safe Z at one rotation angle."""

    rotation_deg: float
    max_z_mm: float


@dataclass(frozen=True, slots=True)
class SafetyZoneConfig:
    """Validated safe-motion envelope loaded from ``safety_zones.json``."""

    schema_version: int
    x_range_mm: tuple[float, float]
    y_range_mm: tuple[float, float]
    z_min_mm: float
    z_safe_rotation_mm: float
    rotation_range_deg: tuple[float, float]
    low_y_below_mm: float
    low_y_z_below_mm: float
    rotation_tolerance_deg: float
    z_limit_by_rotation: tuple[ZLimitPoint, ...]
    home_positions: Mapping[AxisName, float]

    def validate(self) -> None:
        """Raise ConfigurationError unless the envelope is complete and self-consistent."""
        if self.schema_version != SAFETY_ZONES_SCHEMA_VERSION:
            raise ConfigurationError(
                f"schema_version: expected {SAFETY_ZONES_SCHEMA_VERSION}, "
                f"got {self.schema_version}"
            )
        numbers = [
            *self.x_range_mm, *self.y_range_mm, self.z_min_mm, self.z_safe_rotation_mm,
            *self.rotation_range_deg,
            self.low_y_below_mm, self.low_y_z_below_mm, self.rotation_tolerance_deg,
            *(value for point in self.z_limit_by_rotation
              for value in (point.rotation_deg, point.max_z_mm)),
            *self.home_positions.values(),
        ]
        if any(not math.isfinite(value) for value in numbers):
            raise ConfigurationError("safety zones: every value must be finite")
        for name, (low, high) in (
            ("x_range_mm", self.x_range_mm),
            ("y_range_mm", self.y_range_mm),
            ("rotation_range_deg", self.rotation_range_deg),
        ):
            if low >= high:
                raise ConfigurationError(f"{name}: minimum must be less than maximum")
            if name != "rotation_range_deg" and (
                low < LINEAR_TRAVEL_MM[0] or high > LINEAR_TRAVEL_MM[1]
            ):
                raise ConfigurationError(
                    f"{name}: must lie within {LINEAR_TRAVEL_MM[0]:g}-{LINEAR_TRAVEL_MM[1]:g} mm"
                )
        y1, y3 = self.y_range_mm
        if not y1 < self.low_y_below_mm < y3:
            raise ConfigurationError("low_y_zone.y_below_mm: requires y1 < y2 < y3")
        z1 = self.z_min_mm
        if not LINEAR_TRAVEL_MM[0] <= z1 <= LINEAR_TRAVEL_MM[1]:
            raise ConfigurationError(
                f"z_min_mm: must lie within {LINEAR_TRAVEL_MM[0]:g}-{LINEAR_TRAVEL_MM[1]:g} mm"
            )
        if not z1 <= self.z_safe_rotation_mm <= LINEAR_TRAVEL_MM[1]:
            raise ConfigurationError("z_safe_rotation_mm: requires z1 <= value <= 300")
        if not z1 < self.low_y_z_below_mm <= LINEAR_TRAVEL_MM[1]:
            raise ConfigurationError("low_y_zone.z_below_mm: requires z1 < z2 <= 300")
        if self.rotation_tolerance_deg < 0:
            raise ConfigurationError("low_y_zone.rotation_tolerance_deg: must not be negative")
        # Angles are wrapped into [-180, 180), so the range and table use that span too.
        angle_values = (
            *self.rotation_range_deg,
            *(point.rotation_deg for point in self.z_limit_by_rotation),
            self.home_positions.get(AxisName.ROTATION, 0.0),
        )
        if any(not -180.0 <= value <= 180.0 for value in angle_values):
            raise ConfigurationError(
                "rotation angles must lie within [-180, 180] deg (360 deg is 0 deg, "
                "355 deg is -5 deg); use [-180, 180] for a full turn"
            )
        if not self.rotation_range_deg[0] <= 0.0 <= self.rotation_range_deg[1]:
            raise ConfigurationError("rotation_range_deg: must include 0 for the low-Y arm")
        points = self.z_limit_by_rotation
        if len(points) < 2:
            raise ConfigurationError("z_limit_by_rotation: requires at least two rows")
        angles = [point.rotation_deg for point in points]
        if any(later <= earlier for earlier, later in pairwise(angles)):
            raise ConfigurationError("z_limit_by_rotation: rotation_deg must strictly increase")
        if angles[0] > self.rotation_range_deg[0] or angles[-1] < self.rotation_range_deg[1]:
            raise ConfigurationError(
                "z_limit_by_rotation: must cover the whole rotation_range_deg"
            )
        if any(not z1 < point.max_z_mm <= LINEAR_TRAVEL_MM[1] for point in points):
            raise ConfigurationError(
                f"z_limit_by_rotation: max_z_mm must be above z_min_mm and at most "
                f"{LINEAR_TRAVEL_MM[1]:g} mm"
            )
        if set(self.home_positions) != set(HOME_ORDER):
            raise ConfigurationError("home_positions: x, y, z, and rotation are all required")

    def max_z(self, rotation_deg: float) -> float:
        """Return the highest safe Z at one rotation by linear table interpolation."""
        rotation_deg = self._angle_in_table(rotation_deg)
        points = self.z_limit_by_rotation
        if not points[0].rotation_deg <= rotation_deg <= points[-1].rotation_deg:
            raise ConfigurationError(
                f"rotation {rotation_deg:g} deg is outside the z_limit_by_rotation table"
            )
        for left, right in pairwise(points):
            if rotation_deg <= right.rotation_deg:
                fraction = (rotation_deg - left.rotation_deg) / (
                    right.rotation_deg - left.rotation_deg
                )
                return left.max_z_mm + fraction * (right.max_z_mm - left.max_z_mm)
        return points[-1].max_z_mm

    def pose_violations(self, pose: PoseMap) -> list[str]:
        """Return readable reasons the pose is unsafe; empty when it is allowed."""
        x, y, z, theta = (pose[axis] for axis in HOME_ORDER)
        theta = self._angle_in_table(theta)
        reasons = [
            f"{name}={value:g} is outside [{low:g}, {high:g}]"
            for name, value, (low, high) in (
                ("X", x, self.x_range_mm),
                ("Y", y, self.y_range_mm),
                ("rotation", theta, self.rotation_range_deg),
            )
            if not low <= value <= high
        ]
        # The upper Z bound comes from the low-Y arm or the rotation lookup table below.
        if z < self.z_min_mm:
            reasons.append(f"Z={z:g} is below the minimum {self.z_min_mm:g}")
        if y < self.low_y_below_mm:
            reasons.extend(self._low_y_violations(z, theta))
        elif self.rotation_range_deg[0] <= theta <= self.rotation_range_deg[1]:
            reasons.extend(self._z_limit_violations(z, theta))
        return reasons

    def move_violations(self, start: PoseMap, axis: AxisName, destination: float) -> list[str]:
        """Return reasons a single-axis straight move from ``start`` is unsafe.

        A rotation is checked along the wrapped path, which never crosses +/-180 deg.
        """
        start = {**start, AxisName.ROTATION: wrap_deg(start[AxisName.ROTATION])}
        if axis is AxisName.ROTATION:
            destination = wrap_deg(destination)
        end = {**start, axis: destination}
        reasons = self.pose_violations(start) + self.pose_violations(end)
        low, high = sorted((start[axis], destination))
        z, theta = start[AxisName.Z], start[AxisName.ROTATION]
        if axis is AxisName.Y:
            # A Y move spans both regimes when it crosses y2; each must hold at fixed Z/rotation.
            if low < self.low_y_below_mm:
                reasons.extend(self._low_y_violations(z, theta))
            if high >= self.low_y_below_mm:
                reasons.extend(self._z_limit_violations(z, theta))
        elif axis is AxisName.ROTATION and start[axis] != destination:
            # Z is fixed while rotating, so the start Z must already be at or below the
            # rotation-safe height.
            if z > self.z_safe_rotation_mm:
                reasons.append(
                    f"rotation requires Z <= {self.z_safe_rotation_mm:g} first (Z={z:g})"
                )
            # The interpolated limit is lowest at a table node, so check nodes inside the move.
            in_table_region = start[AxisName.Y] >= self.low_y_below_mm
            for point in self.z_limit_by_rotation if in_table_region else ():
                if low < point.rotation_deg < high and z > point.max_z_mm:
                    reasons.append(
                        f"rotating through {point.rotation_deg:g} deg requires "
                        f"Z <= {point.max_z_mm:g} (Z={z:g})"
                    )
        # X and Z moves need only endpoints: the box is convex and the Z rules are monotone.
        return list(dict.fromkeys(reasons))

    def sequence_violation(
        self,
        start: PoseMap,
        moves: Sequence[tuple[AxisName, float]],
        label: str = "move",
    ) -> str | None:
        """Return the first unsafe step of an ordered move list, or None when all are safe."""
        pose = dict(start)
        for number, (axis, destination) in enumerate(moves, start=1):
            reasons = self.move_violations(pose, axis, destination)
            if reasons:
                step = f"{label} {number}" if len(moves) > 1 else label
                return (
                    f"{step} ({axis.value} {pose[axis]:g} -> {destination:g}) leaves the "
                    f"safe zone: {'; '.join(reasons)}"
                )
            pose[axis] = wrap_deg(destination) if axis is AxisName.ROTATION else destination
        return None

    def _angle_in_table(self, angle: float) -> float:
        """Wrap an angle, keeping +180 when the configuration itself uses +180."""
        wrapped = wrap_deg(angle)
        if wrapped == -180.0 and self.rotation_range_deg[0] > -180.0:
            return 180.0
        return wrapped

    def _low_y_violations(self, z: float, theta: float) -> list[str]:
        reasons = []
        if not z < self.low_y_z_below_mm:
            reasons.append(
                f"Y < {self.low_y_below_mm:g} requires Z < {self.low_y_z_below_mm:g} (Z={z:g})"
            )
        if abs(wrap_deg(theta)) > self.rotation_tolerance_deg:
            reasons.append(
                f"Y < {self.low_y_below_mm:g} requires rotation 0 (rotation={theta:g})"
            )
        return reasons

    def _z_limit_violations(self, z: float, theta: float) -> list[str]:
        limit = self.max_z(theta)
        if z > limit:
            return [f"rotation {theta:g} deg requires Z <= {limit:.4g} (Z={z:g})"]
        return []

    def to_dict(self) -> dict[str, object]:
        """Convert the envelope to its JSON layout."""
        return {
            "schema_version": self.schema_version,
            "x_range_mm": list(self.x_range_mm),
            "y_range_mm": list(self.y_range_mm),
            "z_min_mm": self.z_min_mm,
            "z_safe_rotation_mm": self.z_safe_rotation_mm,
            "rotation_range_deg": list(self.rotation_range_deg),
            "low_y_zone": {
                "y_below_mm": self.low_y_below_mm,
                "z_below_mm": self.low_y_z_below_mm,
                "rotation_tolerance_deg": self.rotation_tolerance_deg,
            },
            "z_limit_by_rotation": [
                {"rotation_deg": point.rotation_deg, "max_z_mm": point.max_z_mm}
                for point in self.z_limit_by_rotation
            ],
            "home_positions": {
                axis.value: self.home_positions[axis] for axis in HOME_ORDER
            },
        }
