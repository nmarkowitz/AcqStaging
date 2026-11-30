"""Shared domain models."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from math import ceil, isclose, isfinite

from acq_staging.errors import ConfigurationError


@dataclass(frozen=True, slots=True)
class LimitsConfig:
    """Validated physical travel range reported by an adapter or simulator."""

    minimum: float
    maximum: float

    def validate(self, field: str) -> None:
        if self.minimum >= self.maximum:
            raise ConfigurationError(f"{field}: minimum must be less than maximum")

    def contains(self, value: float) -> bool:
        """Return whether a physical position lies inside this travel range."""
        return self.minimum <= value <= self.maximum

    @property
    def span(self) -> float:
        """Return the available physical travel."""
        return self.maximum - self.minimum


# Rotation targets may be entered in any representation within one turn either way.
ANY_ANGLE_LIMITS = LimitsConfig(-360.0, 360.0)


class AxisName(StrEnum):
    """Logical motion components in required home order."""

    X = "x"
    Y = "y"
    Z = "z"
    ROTATION = "rotation"


HOME_ORDER = (AxisName.X, AxisName.Y, AxisName.Z, AxisName.ROTATION)


# Rotation angles are one turn: 360 deg is 0 deg and 355 deg is -5 deg. The application
# works in wrapped angles in [-180, 180), and rotation paths never cross +/-180 deg.
def wrap_deg(angle: float) -> float:
    """Return the equivalent angle in [-180, 180)."""
    wrapped = (angle + 180.0) % 360.0 - 180.0
    # Floating-point remainders can land exactly on +180; keep the half-open interval.
    return -180.0 if wrapped >= 180.0 else wrapped


def rotation_path_deg(start: float, destination: float) -> float:
    """Return the signed turn from ``start`` to ``destination`` that avoids +/-180 deg."""
    return wrap_deg(destination) - wrap_deg(start)


def angle_distance_deg(first: float, second: float) -> float:
    """Return the smallest absolute difference between two angles."""
    return abs(wrap_deg(first - second))


class AdapterType(StrEnum):
    """Supported component adapter types."""

    SIMULATED = "simulated"
    ZABER_ASCII = "zaber_ascii"
    THORLABS_BSC101 = "thorlabs_bsc101"


class StagePreset(StrEnum):
    """Named whole-system positions reached by an ordered sequence of axis moves."""

    IMAGING = "imaging"
    SLICING = "slicing"


class DigitalDirection(StrEnum):
    """Supported digital I/O component directions."""

    INPUT = "digital_in"
    OUTPUT = "digital_out"


class DigitalAdapterType(StrEnum):
    """Supported digital I/O backends."""

    SIMULATED = "simulated"
    NIDAQMX = "nidaqmx"


@dataclass(frozen=True, slots=True)
class ComponentIdentity:
    """Identity reported for one component."""

    axis: AxisName
    adapter: AdapterType
    serial_number: str
    model: str


@dataclass(frozen=True, slots=True)
class ComponentStatus:
    """Observable component state."""

    connected: bool
    enabled: bool
    homed: bool
    busy: bool
    position: float | None
    error: str | None = None


@dataclass(frozen=True, slots=True)
class Pose:
    """Latest observed scan-head pose."""

    x_mm: float | None = None
    y_mm: float | None = None
    z_mm: float | None = None
    theta_deg: float | None = None
    timestamp: datetime | None = None

    def as_vector(self) -> tuple[float | None, float | None, float | None, float | None]:
        """Return the required [x, y, z, theta] ordering."""
        return (self.x_mm, self.y_mm, self.z_mm, self.theta_deg)

    @classmethod
    def empty(cls) -> Pose:
        """Create an unobserved pose."""
        return cls(timestamp=datetime.now(UTC))


@dataclass(frozen=True, slots=True)
class DiagnosticResult:
    """Result of a safe component diagnostic."""

    identity: ComponentIdentity
    status: ComponentStatus
    message: str


@dataclass(frozen=True, slots=True)
class MosaicTile:
    """One controller-home destination in a two-tiling mosaic sequence.

    ``x_index``/``y_index`` are the tile's 0-based column (from the left) and row (from
    the top) in the viewer frame described on ``MosaicTilingSpec.grid_columns``.
    """

    x_mm: float
    y_mm: float
    z_mm: float
    theta_deg: float
    x_index: int
    y_index: int
    tiling_index: int


@dataclass(frozen=True, slots=True)
class MosaicOrientation:
    """Map logical right/down directions onto signed controller X/Y axes."""

    right_axis: AxisName = AxisName.X
    right_sign: int = 1
    down_axis: AxisName = AxisName.Y
    down_sign: int = 1

    def __post_init__(self) -> None:
        # A planar orientation must assign X and Y exactly once without using rotation or Z.
        if {self.right_axis, self.down_axis} != {AxisName.X, AxisName.Y}:
            raise ValueError("mosaic orientation must assign controller X and Y exactly once")
        if self.right_sign not in (-1, 1) or self.down_sign not in (-1, 1):
            raise ValueError("mosaic orientation signs must be -1 or 1")

    def axis_index(self, axis: AxisName) -> int:
        """Return the controller-coordinate tuple index for X or Y."""
        if axis is AxisName.X:
            return 0
        if axis is AxisName.Y:
            return 1
        raise ValueError("mosaic orientation supports only X and Y")


@dataclass(frozen=True, slots=True)
class MosaicTilingSpec:
    """One endpoint-defined XY tiling at fixed Z and rotation positions."""

    step_x_mm: float
    step_y_mm: float
    tiles_x: int
    tiles_y: int
    begin_x_mm: float
    begin_y_mm: float
    end_x_mm: float
    end_y_mm: float
    z_mm: float
    rotation_deg: float
    orientation: MosaicOrientation = field(default_factory=MosaicOrientation)

    def __post_init__(self) -> None:
        # Reject non-finite destinations before any service can preflight motion.
        coordinates = (*self.beginning, *self.ending, self.z_mm, self.rotation_deg)
        if any(not isfinite(value) for value in coordinates):
            raise ValueError("mosaic positions must be finite")
        # Store the wrapped angle so 360 deg plans, logs, and compares as 0 deg.
        object.__setattr__(self, "rotation_deg", wrap_deg(self.rotation_deg))
        if any(not isfinite(step) or step <= 0 for step in self.steps):
            raise ValueError("mosaic X and Y step sizes must be finite and positive")
        if self.tiles_x <= 0 or self.tiles_y <= 0:
            raise ValueError("mosaic tile counts must be positive")
        expected = tuple(
            self._count_for_endpoints(axis, begin, end, step)
            for axis, begin, end, step in zip(
                "XY", self.beginning, self.ending, self.steps,
                strict=True,
            )
        )
        if expected != self.tile_counts:
            raise ValueError("XY tile counts do not match the configured step sizes")

    @classmethod
    def from_endpoints(
        cls,
        step_x_mm: float,
        step_y_mm: float,
        begin_x_mm: float,
        begin_y_mm: float,
        end_x_mm: float,
        end_y_mm: float,
        z_mm: float,
        rotation_deg: float,
        orientation: MosaicOrientation | None = None,
    ) -> MosaicTilingSpec:
        """Create XY geometry with outward endpoint rounding on each axis."""
        # Convert each inclusive span into a tile count without changing its step.
        steps = (step_x_mm, step_y_mm)
        beginning = (begin_x_mm, begin_y_mm)
        requested_ending = (end_x_mm, end_y_mm)
        counts = tuple(
            cls._count_for_endpoints(axis, begin, end, step)
            for axis, begin, end, step in zip(
                "XY", beginning, requested_ending, steps,
                strict=True,
            )
        )
        # Extend each non-divisible span to the next full step in its entered direction.
        ending = tuple(
            begin
            if count == 1
            else begin + (1.0 if requested >= begin else -1.0) * (count - 1) * step
            for begin, requested, count, step in zip(
                beginning,
                requested_ending,
                counts,
                steps,
                strict=True,
            )
        )
        return cls(
            steps[0],
            steps[1],
            counts[0],
            counts[1],
            beginning[0],
            beginning[1],
            ending[0],
            ending[1],
            z_mm,
            rotation_deg,
            MosaicOrientation() if orientation is None else orientation,
        )

    @property
    def steps(self) -> tuple[float, float]:
        """Return positive XY step magnitudes in millimetres."""
        return (self.step_x_mm, self.step_y_mm)

    @property
    def tile_counts(self) -> tuple[int, int]:
        """Return resolved inclusive XY position counts."""
        return (self.tiles_x, self.tiles_y)

    @property
    def beginning(self) -> tuple[float, float]:
        """Return the controller-home XY beginning."""
        return (self.begin_x_mm, self.begin_y_mm)

    @property
    def ending(self) -> tuple[float, float]:
        """Return the outward-rounded controller-home XY ending."""
        return (self.end_x_mm, self.end_y_mm)

    @property
    def total_tiles(self) -> int:
        """Return the number of tile destinations in this run."""
        return self.tiles_x * self.tiles_y

    @property
    def logical_tile_counts(self) -> tuple[int, int]:
        """Return physical screen columns and rows after applying profile orientation."""
        right_index = self.orientation.axis_index(self.orientation.right_axis)
        down_index = self.orientation.axis_index(self.orientation.down_axis)
        return (self.tile_counts[right_index], self.tile_counts[down_index])

    @property
    def tiles_horizontal(self) -> int:
        """Return the number of logical columns from physical left to right."""
        return self.logical_tile_counts[0]

    @property
    def tiles_vertical(self) -> int:
        """Return the number of logical rows from physical top to bottom."""
        return self.logical_tile_counts[1]

    # Viewer frame, shared with linc-convert/opticstream stitching: tile 1 is bottom-left
    # and tiles run up each column, then right (snake-by-columns, up-right). x is the
    # column (horizontal, opticstream grid_size_x) and y the row counted from the top
    # (vertical, grid_size_y). Each logical row of stage travel is one viewer column.
    @property
    def grid_columns(self) -> int:
        """Return viewer columns (horizontal count, opticstream grid_size_x)."""
        return self.tiles_vertical

    @property
    def grid_rows(self) -> int:
        """Return viewer rows (vertical count, opticstream grid_size_y)."""
        return self.tiles_horizontal

    def grid_index(self, number: int) -> tuple[int, int]:
        """Return the 0-based viewer (x column, y row from top) of a one-based tile."""
        if number < 1 or number > self.total_tiles:
            raise IndexError("mosaic traversal number is outside the resolved grid")
        column, offset = divmod(number - 1, self.grid_rows)
        from_bottom = offset if column % 2 == 0 else self.grid_rows - 1 - offset
        return column, self.grid_rows - 1 - from_bottom

    def grid_number(self, x_index: int, y_index: int) -> int:
        """Return the one-based traversal number of a 0-based viewer (x, y) tile."""
        if not (0 <= x_index < self.grid_columns and 0 <= y_index < self.grid_rows):
            raise IndexError("mosaic tile index is outside the resolved grid")
        from_bottom = self.grid_rows - 1 - y_index
        offset = from_bottom if x_index % 2 == 0 else self.grid_rows - 1 - from_bottom
        return x_index * self.grid_rows + offset + 1

    @property
    def extents_mm(self) -> tuple[float, float]:
        """Return signed XY travel from the beginning to the rounded ending."""
        return (self.end_x_mm - self.begin_x_mm, self.end_y_mm - self.begin_y_mm)

    def coordinate(self, axis_index: int, tile_index: int) -> float:
        """Resolve one controller-home coordinate from an XY grid index."""
        if tile_index < 0 or tile_index >= self.tile_counts[axis_index]:
            raise IndexError("mosaic tile index is outside the resolved grid")
        # Endpoint direction changes the increment sign while preserving its magnitude.
        begin = self.beginning[axis_index]
        end = self.ending[axis_index]
        if tile_index == self.tile_counts[axis_index] - 1:
            return end
        direction = 1.0 if end >= begin else -1.0
        return begin + tile_index * direction * self.steps[axis_index]

    def controller_position(self, column: int, row: int) -> tuple[float, float]:
        """Map one logical top-left grid index into controller-home XY coordinates."""
        if not 0 <= column < self.tiles_horizontal:
            raise IndexError("mosaic column is outside the resolved grid")
        if not 0 <= row < self.tiles_vertical:
            raise IndexError("mosaic row is outside the resolved grid")

        # Resolve logical right and down independently before returning fixed X/Y order.
        values: dict[AxisName, float] = {}
        for axis, tile_index, sign in (
            (self.orientation.right_axis, column, self.orientation.right_sign),
            (self.orientation.down_axis, row, self.orientation.down_sign),
        ):
            axis_index = self.orientation.axis_index(axis)
            low = min(self.beginning[axis_index], self.ending[axis_index])
            high = max(self.beginning[axis_index], self.ending[axis_index])
            count = self.tile_counts[axis_index]
            if tile_index == count - 1:
                values[axis] = high if sign > 0 else low
            else:
                start = low if sign > 0 else high
                values[axis] = start + tile_index * sign * self.steps[axis_index]
        return (values[AxisName.X], values[AxisName.Y])

    @staticmethod
    def _count_for_endpoints(axis: str, begin: float, end: float, step: float) -> int:
        if not isfinite(begin) or not isfinite(end):
            raise ValueError(f"{axis} endpoints must be finite")
        if not isfinite(step) or step <= 0:
            raise ValueError(f"{axis} step must be finite and positive")
        # A zero span represents one tile while retaining its configured step.
        span = abs(end - begin)
        if isclose(span, 0.0, rel_tol=0.0, abs_tol=1e-12):
            return 1

        # Round the requested span up so every interval keeps the exact configured step.
        intervals = span / step
        rounded_up = ceil(intervals - 1e-9)
        return rounded_up + 1


@dataclass(frozen=True, slots=True)
class MosaicSequenceSpec:
    """One required tiling and one optional tiling with a safe rotation-transition Z."""

    tiling_one: MosaicTilingSpec
    tiling_two: MosaicTilingSpec
    safe_transition_z_mm: float
    resume_tiling: int = 1
    resume_tile: int = 1
    run_tiling_two: bool = True

    def __post_init__(self) -> None:
        # The first acquisition orientation is a locked part of the run contract.
        if angle_distance_deg(self.tiling_one.rotation_deg, 0.0) > 1e-9:
            raise ValueError("tiling 1 rotation must be 0 degrees")
        if not isfinite(self.safe_transition_z_mm):
            raise ValueError("safe transition Z must be finite")
        # Resume can target only a tiling that is enabled for this run.
        if self.resume_tiling < 1 or self.resume_tiling > len(self.tilings):
            allowed = "1 or 2" if self.run_tiling_two else "1 when tiling 2 is disabled"
            raise ValueError(f"resume tiling must be {allowed}")
        active = self.tilings[self.resume_tiling - 1]
        if self.resume_tile < 1 or self.resume_tile > active.total_tiles:
            raise ValueError(
                f"resume tile must be between 1 and {active.total_tiles}"
            )

    @property
    def tilings(self) -> tuple[MosaicTilingSpec, ...]:
        """Return enabled tilings in their execution order."""
        if self.run_tiling_two:
            return (self.tiling_one, self.tiling_two)
        return (self.tiling_one,)

    @property
    def total_tiles(self) -> int:
        """Return the total destinations across enabled tilings."""
        return sum(tiling.total_tiles for tiling in self.tilings)


class MosaicTilePhase(StrEnum):
    """Lifecycle phase reported for a mosaic tile."""

    CURRENT = "current"
    ACQUIRING = "acquiring"
    COMPLETE = "complete"


@dataclass(frozen=True, slots=True)
class MosaicProgress:
    """Worker-safe progress event within a mosaic sequence."""

    tiling_number: int
    number: int
    total: int
    overall_number: int
    overall_total: int
    tile: MosaicTile
    phase: MosaicTilePhase


@dataclass(frozen=True, slots=True)
class DigitalStatus:
    """Observed digital pin states for one configured component."""

    connected: bool
    states: dict[int, bool | None]
    error: str | None = None


@dataclass(frozen=True, slots=True)
class DummyAcquirerStatus:
    """Thread-safe status snapshot for the standalone dummy acquirer."""

    listening: bool
    acquiring: bool
    requests_received: int
    acquisitions_completed: int
    error: str | None = None
