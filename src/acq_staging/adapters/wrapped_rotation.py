"""Rotation adapter wrapper that treats angles as one turn: 360 deg == 0 deg.

Every angle the application sees is wrapped into [-180, 180), so 355 deg reads as -5 deg.
Absolute moves turn along the wrapped difference and therefore never cross +/-180 deg;
the safety-zone check assumes exactly that path.

Turns are commanded with the vendor's absolute move (Kinesis ``MoveTo``), which honours
the configured velocity and acceleration. The HDR50 controller reports angles in
[0, 360) and takes the shortest way to a target (observed in the mosaic logs: 360 -> 0
finished instantly and 0 -> 337 turned 23 deg backwards). A segment shorter than half a
turn therefore goes the intended way, so longer turns are split into such segments.
The reached angle is verified after every segment.
"""

from __future__ import annotations

import math
from dataclasses import replace

from acq_staging.adapters.base import MotionAxis
from acq_staging.errors import AdapterError, MotionSafetyError
from acq_staging.models import (
    ANY_ANGLE_LIMITS,
    ComponentIdentity,
    ComponentStatus,
    LimitsConfig,
    angle_distance_deg,
    rotation_path_deg,
    wrap_deg,
)

# Longest single commanded segment; well below 180 deg so the shortest way is unambiguous.
MAX_SEGMENT_DEG = 170.0


class WrappedRotationAxis:
    """Present a rotation stage in wrapped degrees and turn in short absolute segments."""

    def __init__(self, inner: MotionAxis, position_tolerance: float) -> None:
        self.inner = inner
        self.position_tolerance = position_tolerance

    def connect(self) -> None:
        self.inner.connect()

    def disconnect(self) -> None:
        self.inner.disconnect()

    def identity(self) -> ComponentIdentity:
        return self.inner.identity()

    def identify(self) -> None:
        self.inner.identify()

    def status(self) -> ComponentStatus:
        status = self.inner.status()
        if status.position is None:
            return status
        return replace(status, position=wrap_deg(status.position))

    def home(self) -> None:
        self.inner.home()

    def stop(self) -> None:
        self.inner.stop()

    def move_absolute(self, destination: float) -> None:
        """Turn to an angle along the wrapped difference, never crossing +/-180 deg."""
        start = self.get_position()
        self._turn(start, rotation_path_deg(start, destination))

    def move_relative(self, displacement: float) -> None:
        """Turn by ``displacement``; refuse a turn whose path would cross +/-180 deg."""
        start = self.get_position()
        if not -180.0 <= start + displacement < 180.0:
            raise MotionSafetyError(
                f"rotation: turning {displacement:g} deg from {start:g} deg would cross "
                "+/-180 deg; rotation moves stay within [-180, 180)"
            )
        self._turn(start, displacement)

    def get_position(self) -> float:
        return wrap_deg(self.inner.get_position())

    def get_limits(self) -> LimitsConfig | None:
        """Accept any representation of an angle within one turn either way."""
        return ANY_ANGLE_LIMITS

    def _turn(self, start: float, displacement: float) -> None:
        if displacement == 0.0:
            return
        # Equal segments, each shorter than half a turn, so the controller's shortest way
        # is the intended direction; the controller receives targets in [0, 360).
        segments = math.ceil(abs(displacement) / MAX_SEGMENT_DEG)
        step = displacement / segments
        position = start
        for _ in range(segments):
            expected = wrap_deg(position + step)
            self.inner.move_absolute(expected % 360.0)
            reached = self.get_position()
            if angle_distance_deg(reached, expected) > self.position_tolerance:
                raise AdapterError(
                    f"rotation: expected {expected:.4f} deg, reached {reached:.4f} deg"
                )
            position = expected
