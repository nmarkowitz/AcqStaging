"""Vendor-neutral motion orchestration."""

from __future__ import annotations

import functools
import threading
import time
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import replace
from datetime import UTC, datetime
from typing import Concatenate, Protocol

from acq_staging.adapters.base import MotionAxis
from acq_staging.adapters.digital import DigitalIODevice
from acq_staging.configuration import AppConfig, DummyAcquirerConfig
from acq_staging.errors import AdapterError, MotionSafetyError
from acq_staging.models import (
    HOME_ORDER,
    AxisName,
    ComponentStatus,
    DiagnosticResult,
    DigitalDirection,
    DigitalStatus,
    LimitsConfig,
    MosaicProgress,
    MosaicSequenceSpec,
    MosaicTile,
    MosaicTilePhase,
    MosaicTilingSpec,
    Pose,
    StagePreset,
    angle_distance_deg,
    wrap_deg,
)
from acq_staging.safety_zones import SafetyZoneConfig


class TileAcquisitionHandshake(Protocol):
    """Optional tile-level acquisition handshake used by mosaic orchestration."""

    @property
    def enabled(self) -> bool: ...

    def begin(self) -> None: ...

    def acquire_tile(
        self,
        tile_number: int,
        stop_event: threading.Event,
        mosaic_deadline: float | None,
        on_event: Callable[[str, dict[str, object]], None] | None,
    ) -> None: ...

    def abort(self) -> None: ...

    def finish(self) -> None: ...


SLICING_LOCKOUT_MESSAGE = (
    "Prepare for Slicing was run; stage and rotation motion, homing, and mosaics are "
    "disabled until Prepare for Imaging is pressed"
)


ONE_COMPONENT_MESSAGE = "only one component may move at a time"
# One lock for the whole process, shared by every MotionService (a profile change builds a
# new service): only one motion command, on one component, may run at any moment.
# Re-entrant so a preset, Home All, or mosaic can issue its own sequential steps.
_MOTION_LOCK = threading.RLock()


def _exclusive_motion[**P, R](
    method: Callable[Concatenate[MotionService, P], R],
) -> Callable[Concatenate[MotionService, P], R]:
    """Run a motion command only while no other command runs and no component moves."""

    @functools.wraps(method)
    def wrapper(self: MotionService, /, *args: P.args, **kwargs: P.kwargs) -> R:
        # Refuse rather than queue, so a second command never starts after a delay.
        if not _MOTION_LOCK.acquire(blocking=False):
            raise MotionSafetyError(
                f"another motion command is running; {ONE_COMPONENT_MESSAGE}"
            )
        try:
            self._require_all_components_idle()
            return method(self, *args, **kwargs)
        finally:
            _MOTION_LOCK.release()

    return wrapper


class MotionService:
    """Coordinate controller-home motion and preflighted mosaic sequences.

    Every command that can move hardware (home, Home All, absolute/relative moves, motion
    test, presets, mosaics) holds one process-wide lock for its whole duration and starts
    only when every connected component reports that it is not moving.
    """

    def __init__(
        self,
        config: AppConfig,
        axes: dict[AxisName, MotionAxis],
        acquisition_handshake: TileAcquisitionHandshake | None = None,
        *,
        safety_zones: SafetyZoneConfig | None,
    ) -> None:
        self.config = config
        self.axes = axes
        self.acquisition_handshake = acquisition_handshake
        # None means safety_zones.json failed to load: every move and home is refused.
        self.safety_zones = safety_zones
        self._pose = Pose.empty()
        self._mosaic_stop = threading.Event()
        self._mosaic_pause = threading.Event()
        self._mosaic_lock = threading.Lock()
        self._mosaic_deadline: float | None = None
        # The running mosaic's safety-checked move list and the index of its next move;
        # None outside a mosaic or once the run diverges from it.
        self._preflighted_moves: list[tuple[AxisName, float]] | None = None
        self._preflighted_next = 0
        # Set when Prepare for Slicing begins moving; only a completed imaging preset clears it.
        # While set, every motion command is refused except the running preset's own steps.
        self._slicing_lockout = False
        # Thread whose preset steps may move during the lockout (the imaging preset, or the
        # slicing preset that set it); other threads' jogs stay refused meanwhile.
        self._preset_thread: int | None = None

    @property
    def mosaic_locked_for_slicing(self) -> bool:
        """Return whether a slicing preset blocks mosaics until imaging is prepared."""
        return self._slicing_lockout

    def restore_slicing_lockout(self, locked: bool) -> None:
        """Carry the physical slicing state into a service built for a new profile."""
        self._slicing_lockout = locked

    def _require_motion_allowed(self, action: str) -> None:
        """Refuse motion after Prepare for Slicing until Prepare for Imaging completes."""
        if self._slicing_lockout and self._preset_thread != threading.get_ident():
            raise MotionSafetyError(f"{action} refused: {SLICING_LOCKOUT_MESSAGE}")

    @property
    def pose(self) -> Pose:
        """Return the latest controller-home pose."""
        return self._pose

    def component_status(self, axis: AxisName) -> ComponentStatus:
        """Return adapter status in controller-home coordinates."""
        return self._axis(axis).status()

    def axis_limits(self, axis: AxisName) -> LimitsConfig | None:
        """Return configured simulation limits or no application limit for hardware."""
        return self._axis(axis).get_limits()

    def connect(self, axis: AxisName) -> None:
        self._axis(axis).connect()
        self.refresh_position(axis)

    def disconnect(self, axis: AxisName) -> None:
        self._axis(axis).disconnect()
        self._set_pose_value(axis, None)

    def connect_all(self) -> None:
        """Connect all enabled components without causing motion."""
        # Roll back earlier connections if a later component cannot connect.
        connected: list[AxisName] = []
        try:
            for axis in HOME_ORDER:
                if self.config.components[axis].enabled:
                    self.connect(axis)
                    connected.append(axis)
        except Exception:
            for axis in reversed(connected):
                self.disconnect(axis)
            raise

    def disconnect_all(self) -> None:
        """Disconnect all components in reverse acquisition order."""
        for axis in reversed(HOME_ORDER):
            if axis in self.axes:
                self.disconnect(axis)

    @_exclusive_motion
    def home(self, axis: AxisName) -> None:
        self._require_motion_allowed(f"homing {axis.value}")
        # Homing travels in a straight line to the configured home position; check that path.
        self._require_safe(
            [(axis, self._zones().home_positions[axis])], f"homing {axis.value}"
        )
        self._axis(axis).home()
        self.refresh_position(axis)

    @_exclusive_motion
    def home_all(
        self,
        on_progress: Callable[[AxisName], None] | None = None,
    ) -> list[AxisName]:
        """Home all components in required X, Y, Z, Rotation order."""
        self._require_motion_allowed("Home All")
        # Preflight the complete set so homing never begins with a missing component.
        for axis in HOME_ORDER:
            if not self.config.components[axis].enabled:
                raise MotionSafetyError(f"{axis.value}: disabled; Home All requires every axis")
            if not self._axis(axis).status().connected:
                raise MotionSafetyError(f"{axis.value}: not connected")
        # Check the whole X, Y, Z, Rotation homing path before any axis moves. The locked
        # order is kept; an unsafe step must be resolved by moving or homing axes manually.
        homes = self._zones().home_positions
        try:
            self._require_safe([(axis, homes[axis]) for axis in HOME_ORDER], "Home All step")
        except MotionSafetyError as exc:
            raise MotionSafetyError(
                f"{exc}. Move the axes to a pose from which homing is safe, or home axes "
                "individually, before Home All"
            ) from exc
        completed: list[AxisName] = []
        for axis in HOME_ORDER:
            if on_progress is not None:
                on_progress(axis)
            self.home(axis)
            completed.append(axis)
        return completed

    @_exclusive_motion
    def move_absolute(self, axis: AxisName, destination: float) -> None:
        """Move one homed axis to a controller-home destination."""
        # Jogs, absolute moves, preset steps and mosaic steps all pass through here.
        self._require_motion_allowed(f"{axis.value} move")
        adapter = self._axis(axis)
        limits = adapter.get_limits()
        # Simulations enforce their synthetic range while hardware delegates to its vendor.
        if limits is not None and not limits.contains(destination):
            raise MotionSafetyError(f"{axis.value}: destination outside simulation limits")
        if axis is AxisName.ROTATION:
            # 360 deg is 0 deg; the wrapped target is turned to without crossing +/-180 deg.
            destination = wrap_deg(destination)
        # Every commanded move (jog, preset step, mosaic step) passes the safe-zone check.
        self._require_safe([(axis, destination)], f"{axis.value} move")
        adapter.move_absolute(destination)
        self.refresh_position(axis)

    @_exclusive_motion
    def move_relative(self, axis: AxisName, displacement: float) -> None:
        current = self._axis(axis).get_position()
        # A rotation jog turns exactly as requested, so it must not cross +/-180 deg.
        if axis is AxisName.ROTATION and not -180.0 <= current + displacement < 180.0:
            raise MotionSafetyError(
                f"rotation: jogging {displacement:g} deg from {current:g} deg would cross "
                "+/-180 deg; rotation moves stay within [-180, 180)"
            )
        self.move_absolute(axis, current + displacement)

    def stop(self, axis: AxisName) -> None:
        self._axis(axis).stop()

    def identify(self, axis: AxisName) -> None:
        """Request visual identification from one connected component."""
        adapter = self._axis(axis)
        if not adapter.status().connected:
            raise MotionSafetyError(f"{axis.value}: must be connected before identification")
        adapter.identify()

    def refresh_position(self, axis: AxisName) -> float:
        position = self._axis(axis).get_position()
        self._set_pose_value(axis, position)
        return position

    def refresh_pose(self) -> Pose:
        """Refresh every connected component without commanding motion."""
        for axis in HOME_ORDER:
            if axis in self.axes and self.axes[axis].status().connected:
                self.refresh_position(axis)
        return self._pose

    def diagnose(self, axis: AxisName) -> DiagnosticResult:
        adapter = self._axis(axis)
        return DiagnosticResult(
            adapter.identity(),
            adapter.status(),
            "Connection, identity, status, and position read",
        )

    @_exclusive_motion
    def motion_test(self, axis: AxisName) -> tuple[float, float]:
        """Perform a configured small move and return to the observed start."""
        self._require_motion_allowed(f"{axis.value} motion test")
        adapter = self._axis(axis)
        status = adapter.status()
        if not status.connected or not status.homed:
            raise MotionSafetyError(f"{axis.value}: motion test requires a connected, homed axis")
        start = adapter.get_position()
        config = self.config.components[axis]
        distance = config.motion.test_distance
        # Prefer positive travel, falling back to negative travel near the upper limit.
        candidates = (start + distance, start - distance)
        limits = adapter.get_limits()
        # The return leg retraces the same straight segment, so one zone check covers both.
        zones = self._zones()
        pose = self._known_pose()
        target = next(
            (
                value
                for value in candidates
                if (limits is None or limits.contains(value))
                # A rotation test turns directly, so it must not cross +/-180 deg.
                and (axis is not AxisName.ROTATION or -180.0 <= value < 180.0)
                and not zones.move_violations(pose, axis, value)
            ),
            None,
        )
        if target is None:
            raise MotionSafetyError(
                f"{axis.value}: no direction for the motion test stays inside the limits "
                "and safety zones"
            )
        # Always request return-to-start even if destination verification fails.
        try:
            adapter.move_absolute(target)
            if self._position_error(axis, adapter.get_position(), target) > (
                config.motion.position_tolerance
            ):
                raise AdapterError(f"{axis.value}: test destination was not reached")
        finally:
            adapter.move_absolute(start)
            self.refresh_position(axis)
        if self._position_error(axis, adapter.get_position(), start) > (
            config.motion.position_tolerance
        ):
            raise AdapterError(f"{axis.value}: failed to return to test start")
        return start, target

    @_exclusive_motion
    def move_to_preset(
        self,
        moves: Sequence[tuple[AxisName, float]],
        on_progress: Callable[[AxisName], None] | None = None,
        preset: StagePreset | None = None,
    ) -> list[AxisName]:
        """Move axes one at a time, in the given order, to preset destinations."""
        # Presets and mosaics share one run lock so two sequences never interleave.
        if not self._mosaic_lock.acquire(blocking=False):
            raise MotionSafetyError("another automated sequence is already running")
        try:
            # After Prepare for Slicing only Prepare for Imaging may move the stages.
            if preset is not StagePreset.IMAGING:
                self._require_motion_allowed(
                    f"Prepare for {preset.value.capitalize()}" if preset else "preset"
                )
            # Preflight every participating axis before the first motion command.
            for axis, destination in moves:
                if not self.config.components[axis].enabled:
                    raise MotionSafetyError(f"{axis.value}: disabled; preset requires it")
                status = self._axis(axis).status()
                if not status.connected:
                    raise MotionSafetyError(f"{axis.value}: not connected")
                if not status.homed:
                    raise MotionSafetyError(f"{axis.value}: must be homed before a preset move")
                limits = self.axis_limits(axis)
                if limits is not None and not limits.contains(destination):
                    raise MotionSafetyError(
                        f"{axis.value}: preset destination {destination} is outside "
                        "simulation limits"
                    )
            # The whole ordered preset path must stay inside the safety zones.
            self._require_safe(moves, "preset step")
            if preset is StagePreset.SLICING:
                # Any slicing motion, even a partial one, invalidates the imaging layout.
                self._slicing_lockout = True
            completed: list[AxisName] = []
            # This preset's own steps pass the slicing lockout; other threads' moves do not.
            self._preset_thread = threading.get_ident()
            try:
                for axis, destination in moves:
                    if on_progress is not None:
                        on_progress(axis)
                    self.move_absolute(axis, destination)
                    # A stopped or short move ends the sequence instead of continuing blindly.
                    tolerance = self.config.components[axis].motion.position_tolerance
                    reached = self.refresh_position(axis)
                    if self._position_error(axis, reached, destination) > tolerance:
                        raise AdapterError(f"{axis.value}: preset destination was not reached")
                    completed.append(axis)
            except Exception:
                for axis, _destination in moves:
                    with suppress(Exception):
                        self.stop(axis)
                raise
            finally:
                self._preset_thread = None
            if preset is StagePreset.IMAGING:
                self._slicing_lockout = False
            return completed
        finally:
            self._mosaic_lock.release()

    def mosaic_readiness(self) -> tuple[tuple[AxisName, ...], tuple[AxisName, ...]]:
        """Return disconnected and unhomed axes required by the full sequence."""
        disconnected: list[AxisName] = []
        unhomed: list[AxisName] = []
        for axis in HOME_ORDER:
            status = self._axis(axis).status()
            if not status.connected:
                disconnected.append(axis)
            elif not status.homed:
                unhomed.append(axis)
            else:
                self.refresh_position(axis)
        return tuple(disconnected), tuple(unhomed)

    def default_mosaic_sequence_spec(self) -> MosaicSequenceSpec:
        """Build a one-tile-per-plane sequence from the observed pose."""
        values = self.pose.as_vector()
        if any(value is None for value in values):
            raise MotionSafetyError("all axis positions must be known before mosaic setup")
        x_value, y_value, z_value, theta_value = values
        assert x_value is not None and y_value is not None
        assert z_value is not None and theta_value is not None
        x_mm, y_mm, z_mm, theta_deg = x_value, y_value, z_value, theta_value
        config = self.config.mosaic
        first = MosaicTilingSpec.from_endpoints(
            config.step_x_mm,
            config.step_y_mm,
            x_mm,
            y_mm,
            x_mm,
            y_mm,
            z_mm,
            0.0,
            config.orientation,
        )
        second = MosaicTilingSpec.from_endpoints(
            config.step_x_mm,
            config.step_y_mm,
            x_mm,
            y_mm,
            x_mm,
            y_mm,
            z_mm,
            theta_deg,
            config.orientation,
        )
        return MosaicSequenceSpec(first, second, z_mm)

    def plan_mosaic_tiling(
        self,
        spec: MosaicTilingSpec,
        tiling_index: int,
    ) -> list[MosaicTile]:
        """Plan one fixed-Z, fixed-rotation serpentine XY tiling."""
        tiles: list[MosaicTile] = []
        for row in range(spec.tiles_vertical):
            columns = range(spec.tiles_horizontal)
            if row % 2:
                columns = range(spec.tiles_horizontal - 1, -1, -1)
            for column in columns:
                # Logical row and column preserve top-left serpentine order for every mounting.
                x_mm, y_mm = spec.controller_position(column, row)
                # Indices are recorded in the viewer frame shared with stitching.
                x_index, y_index = spec.grid_index(len(tiles) + 1)
                tiles.append(
                    MosaicTile(
                        x_mm,
                        y_mm,
                        spec.z_mm,
                        spec.rotation_deg,
                        x_index,
                        y_index,
                        tiling_index,
                    )
                )
        return tiles

    def plan_mosaic_sequence(
        self,
        spec: MosaicSequenceSpec,
        ready_moves: Sequence[tuple[AxisName, float]] = (),
        imaging_moves: Sequence[tuple[AxisName, float]] = (),
    ) -> tuple[list[MosaicTile], ...]:
        """Preflight every transition and tile before the first motion command.

        ``ready_moves`` are ordered absolute moves to the ready-for-imaging pose that run
        before each tiling starts. ``imaging_moves`` are the Prepare for Imaging preset
        moves run after tiling 2, once Z is at the safe transition height.
        """
        planned, _moves = self._preflight_mosaic_sequence(spec, ready_moves, imaging_moves)
        return planned

    def _preflight_mosaic_sequence(
        self,
        spec: MosaicSequenceSpec,
        ready_moves: Sequence[tuple[AxisName, float]] = (),
        imaging_moves: Sequence[tuple[AxisName, float]] = (),
    ) -> tuple[tuple[list[MosaicTile], ...], list[tuple[AxisName, float]]]:
        """Return the planned tiles and the ordered moves that passed the safety check."""
        # A full run never bypasses connection or homing for any participating axis.
        disconnected, unhomed = self.mosaic_readiness()
        if disconnected:
            names = ", ".join(axis.value for axis in disconnected)
            raise MotionSafetyError(f"mosaic requires connected axes: {names}")
        if unhomed:
            names = ", ".join(axis.value for axis in unhomed)
            raise MotionSafetyError(f"mosaic requires homed axes: {names}")

        # Simulations preflight configured ranges; hardware delegates all limits to vendors.
        z_limits = self.axis_limits(AxisName.Z)
        rotation_limits = self.axis_limits(AxisName.ROTATION)
        if z_limits is not None and not z_limits.contains(spec.safe_transition_z_mm):
            raise MotionSafetyError("safe transition Z is outside simulation limits")
        for number, tiling in enumerate(spec.tilings, start=1):
            if z_limits is not None and not z_limits.contains(tiling.z_mm):
                raise MotionSafetyError(f"tiling {number} Z is outside simulation limits")
            if rotation_limits is not None and not rotation_limits.contains(
                tiling.rotation_deg
            ):
                raise MotionSafetyError(
                    f"tiling {number} rotation is outside simulation limits"
                )

        # Disabled tilings are omitted before any geometry or motion is considered.
        planned = tuple(
            self.plan_mosaic_tiling(tiling, tiling_index)
            for tiling_index, tiling in enumerate(spec.tilings)
        )
        # Checking all XY destinations up front prevents partial acquisition on bad geometry.
        for number, tiles in enumerate(planned, start=1):
            for tile in tiles:
                for axis, destination in ((AxisName.X, tile.x_mm), (AxisName.Y, tile.y_mm)):
                    limits = self.axis_limits(axis)
                    if limits is not None and not limits.contains(destination):
                        raise MotionSafetyError(
                            f"tiling {number} tile ({tile.x_index}, {tile.y_index}) places "
                            f"{axis.value}={destination} outside simulation limits"
                        )
        # Replay the exact run order from the current pose so no transition or tile can
        # enter an exclusion zone; the run is refused before the handshake or any motion.
        for axis, destination in ready_moves:
            limits = self.axis_limits(axis)
            if limits is not None and not limits.contains(destination):
                raise MotionSafetyError(
                    f"ready-for-imaging {axis.value}={destination} is outside simulation limits"
                )
        for axis, destination in imaging_moves:
            limits = self.axis_limits(axis)
            if limits is not None and not limits.contains(destination):
                raise MotionSafetyError(
                    f"prepare-for-imaging {axis.value}={destination} is outside "
                    "simulation limits"
                )
        moves = self._planned_sequence_moves(spec, planned, ready_moves, imaging_moves)
        self._require_safe(moves, "mosaic step")
        return planned, moves

    def _planned_sequence_moves(
        self,
        spec: MosaicSequenceSpec,
        planned: tuple[list[MosaicTile], ...],
        ready_moves: Sequence[tuple[AxisName, float]] = (),
        imaging_moves: Sequence[tuple[AxisName, float]] = (),
    ) -> list[tuple[AxisName, float]]:
        """Return the ordered moves run_mosaic_sequence will command, from the resume point.

        Keep in step with ``_move_to_ready``, ``_transition_to_tiling``, ``_run_tiling``
        and ``_return_to_imaging``; if they diverge, the live check in ``move_absolute``
        still refuses an unsafe step.
        """
        tolerance = self.config.components[AxisName.ROTATION].motion.position_tolerance
        rotation = self._known_pose()[AxisName.ROTATION]
        moves: list[tuple[AxisName, float]] = []
        for tiling_index in range(spec.resume_tiling - 1, len(spec.tilings)):
            tiling = spec.tilings[tiling_index]
            moves.extend(ready_moves)
            for axis, destination in ready_moves:
                if axis is AxisName.ROTATION:
                    rotation = destination
            if angle_distance_deg(rotation, tiling.rotation_deg) > tolerance:
                moves.append((AxisName.Z, spec.safe_transition_z_mm))
                if tiling_index > 0:
                    previous = spec.tilings[tiling_index - 1]
                    moves.append((AxisName.X, previous.begin_x_mm))
                    moves.append((AxisName.Y, previous.begin_y_mm))
                moves.append((AxisName.ROTATION, tiling.rotation_deg))
                rotation = tiling.rotation_deg
            moves.append((AxisName.Z, tiling.z_mm))
            start_tile = spec.resume_tile if tiling_index + 1 == spec.resume_tiling else 1
            for tile in planned[tiling_index][start_tile - 1 :]:
                moves.append((AxisName.Y, tile.y_mm))
                moves.append((AxisName.X, tile.x_mm))
        if spec.run_tiling_two and imaging_moves:
            moves.append((AxisName.Z, spec.safe_transition_z_mm))
            moves.extend(imaging_moves)
        return moves

    @_exclusive_motion
    def run_mosaic_sequence(
        self,
        spec: MosaicSequenceSpec,
        on_progress: Callable[[MosaicProgress], None] | None = None,
        on_event: Callable[[str, dict[str, object]], None] | None = None,
        ready_moves: Sequence[tuple[AxisName, float]] = (),
        imaging_moves: Sequence[tuple[AxisName, float]] = (),
    ) -> tuple[list[MosaicTile], ...]:
        """Run enabled preflighted tilings sequentially under one timeout and handshake.

        Before each tiling the head first visits the ready-for-imaging pose through the
        ordered ``ready_moves``. After tiling 2 completes, Z moves to the safe transition
        height and the Prepare for Imaging preset (``imaging_moves``) runs.
        """
        if self._slicing_lockout:
            raise MotionSafetyError(SLICING_LOCKOUT_MESSAGE)
        if not self._mosaic_lock.acquire(blocking=False):
            raise MotionSafetyError("a mosaic sequence is already running")
        self._mosaic_stop.clear()
        self._mosaic_pause.clear()
        self._mosaic_deadline = time.monotonic() + self.config.mosaic.operation_timeout_s
        handshake_started = False
        active_tiling: int | None = None
        try:
            planned, moves = self._preflight_mosaic_sequence(spec, ready_moves, imaging_moves)
            # The whole path is checked above, so its moves skip the per-move check.
            self._preflighted_moves = moves
            self._preflighted_next = 0
            handshake = self.acquisition_handshake
            if handshake is not None and handshake.enabled:
                # DAQ ownership is acquired once and retained across all enabled tilings.
                handshake.begin()
                handshake_started = True

            # Resume skips all earlier work while retaining absolute traversal numbering.
            for tiling_index in range(spec.resume_tiling - 1, len(spec.tilings)):
                tiling_number = tiling_index + 1
                active_tiling = tiling_number
                tiling = spec.tilings[tiling_index]
                tiles = planned[tiling_index]
                start_tile = spec.resume_tile if tiling_number == spec.resume_tiling else 1
                if on_event is not None:
                    on_event(
                        "TILING_START",
                        {
                            "tiling": tiling_number,
                            "start_tile": start_tile,
                            "total_tiles": len(tiles),
                            "absolute_z_mm": tiling.z_mm,
                            "absolute_rotation_deg": tiling.rotation_deg,
                        },
                    )
                self._move_to_ready(tiling_number, ready_moves, on_event)
                self._transition_to_tiling(
                    tiling_number, tiling, spec.safe_transition_z_mm, on_event,
                    spec.tilings[tiling_index - 1] if tiling_index > 0 else None,
                )
                self._run_tiling(
                    tiling_number,
                    tiles,
                    start_tile,
                    spec.total_tiles,
                    handshake if handshake_started else None,
                    on_progress,
                    on_event,
                )
                if on_event is not None:
                    on_event("TILING_COMPLETE", {"tiling": tiling_number})
                active_tiling = None
            if spec.run_tiling_two:
                self._return_to_imaging(spec.safe_transition_z_mm, imaging_moves, on_event)
            if on_event is not None:
                on_event("FULL_RUN_COMPLETE", {"total_tiles": spec.total_tiles})
            return planned
        except Exception as exc:
            # Failure prevents the next tiling and requests a safe stop from every axis.
            if on_event is not None:
                with suppress(Exception):
                    if active_tiling is not None:
                        on_event(
                            "TILING_FAILED",
                            {"tiling": active_tiling, "error": str(exc)},
                        )
                    on_event("FULL_RUN_FAILED", {"error": str(exc)})
            self._mosaic_stop.set()
            for axis in HOME_ORDER:
                with suppress(Exception):
                    self.stop(axis)
            raise
        finally:
            # DAQ ownership and the run lock are released on every terminal path.
            if handshake_started and self.acquisition_handshake is not None:
                self.acquisition_handshake.finish()
            self._mosaic_deadline = None
            self._preflighted_moves = None
            self._mosaic_pause.clear()
            self._mosaic_lock.release()

    def pause_mosaic(self) -> None:
        """Request a pause at the next safe mosaic orchestration boundary."""
        if not self._mosaic_lock.locked():
            raise MotionSafetyError("no mosaic sequence is running")
        self._mosaic_pause.set()

    def continue_mosaic(self) -> None:
        """Release a paused mosaic so worker-thread orchestration can continue."""
        if not self._mosaic_lock.locked():
            raise MotionSafetyError("no mosaic sequence is running")
        self._mosaic_pause.clear()

    def cancel_mosaic(self) -> None:
        """Cancel the full sequence and request a stop from all four axes."""
        # Release the pause gate so cancellation is observed without waiting for Continue.
        self._mosaic_stop.set()
        self._mosaic_pause.clear()
        if self.acquisition_handshake is not None:
            with suppress(Exception):
                self.acquisition_handshake.abort()
        for axis in HOME_ORDER:
            with suppress(Exception):
                self.stop(axis)

    def _move_to_ready(
        self,
        tiling_number: int,
        ready_moves: Sequence[tuple[AxisName, float]],
        on_event: Callable[[str, dict[str, object]], None] | None,
    ) -> None:
        """Visit the ready-for-imaging pose, one axis at a time, before a tiling."""
        if not ready_moves:
            return
        if on_event is not None:
            on_event("READY_POSITION_START", {"tiling": tiling_number})
        for axis, destination in ready_moves:
            self._move_sequence_axis(
                axis, destination, tiling_number, None, "ready_for_imaging", on_event
            )
        if on_event is not None:
            on_event("READY_POSITION_COMPLETE", {"tiling": tiling_number})

    def _return_to_imaging(
        self,
        safe_z_mm: float,
        imaging_moves: Sequence[tuple[AxisName, float]],
        on_event: Callable[[str, dict[str, object]], None] | None,
    ) -> None:
        """After tiling 2, reach safe Z, then run the Prepare for Imaging preset moves."""
        if not imaging_moves:
            return
        if on_event is not None:
            on_event("RETURN_TO_IMAGING_START", {"tiling": 2})
        # Tiling 2 ends tilted at its imaging Z; rotation is safe only from the safe height.
        self._move_sequence_axis(
            AxisName.Z, safe_z_mm, 2, None, "safe_rotation_z", on_event
        )
        for axis, destination in imaging_moves:
            self._move_sequence_axis(
                axis, destination, 2, None, "prepare_for_imaging", on_event
            )
        if on_event is not None:
            on_event("RETURN_TO_IMAGING_COMPLETE", {"tiling": 2})

    def _transition_to_tiling(
        self,
        tiling_number: int,
        tiling: MosaicTilingSpec,
        safe_z_mm: float,
        on_event: Callable[[str, dict[str, object]], None] | None,
        previous_tiling: MosaicTilingSpec | None = None,
    ) -> None:
        """Reach safe Z and the previous tiling center before changing rotation."""
        self._require_mosaic_running()
        if on_event is not None:
            on_event("TRANSITION_START", {"tiling": tiling_number})
        rotation = self._axis(AxisName.ROTATION).get_position()
        tolerance = self.config.components[AxisName.ROTATION].motion.position_tolerance
        if angle_distance_deg(rotation, tiling.rotation_deg) > tolerance:
            # Rotation is allowed only after Z reaches the explicitly reviewed safe height.
            self._move_sequence_axis(
                AxisName.Z, safe_z_mm, tiling_number, None, "safe_rotation_z", on_event
            )
            # The midpoint stays inside the previously preflighted XY bounds, even on resume.
            if previous_tiling is not None:
                for axis, begin, end in (
                    (AxisName.X, previous_tiling.begin_x_mm, previous_tiling.end_x_mm),
                    (AxisName.Y, previous_tiling.begin_y_mm, previous_tiling.end_y_mm),
                ):
                    # self._move_sequence_axis(
                    #     axis, begin / 2.0 + end / 2.0, tiling_number, None,
                    #     "rotation_center", on_event,
                    # )
                    self._move_sequence_axis(
                        axis, begin, tiling_number, None,
                        "rotation_center", on_event,
                    )
            self._move_sequence_axis(
                AxisName.ROTATION,
                tiling.rotation_deg,
                tiling_number,
                None,
                "rotation_target",
                on_event,
            )
        self._move_sequence_axis(
            AxisName.Z, tiling.z_mm, tiling_number, None, "tiling_z", on_event
        )
        if on_event is not None:
            on_event("TRANSITION_COMPLETE", {"tiling": tiling_number})

    def _run_tiling(
        self,
        tiling_number: int,
        tiles: list[MosaicTile],
        start_tile: int,
        overall_total: int,
        handshake: TileAcquisitionHandshake | None,
        on_progress: Callable[[MosaicProgress], None] | None,
        on_event: Callable[[str, dict[str, object]], None] | None,
    ) -> None:
        """Execute one XY tiling while Z and rotation remain fixed."""
        overall_offset = 0 if tiling_number == 1 else overall_total - len(tiles)
        for number, tile in enumerate(tiles[start_tile - 1 :], start=start_tile):
            self._require_mosaic_running()
            overall_number = overall_offset + number
            details: dict[str, object] = {
                "tiling": tiling_number,
                "tile": number,
                "total_tiles": len(tiles),
                "overall_tile": overall_number,
                "overall_total": overall_total,
                "x_index": tile.x_index,
                "y_index": tile.y_index,
                "absolute_x_mm": tile.x_mm,
                "absolute_y_mm": tile.y_mm,
                "absolute_z_mm": tile.z_mm,
                "absolute_rotation_deg": tile.theta_deg,
            }
            if on_event is not None:
                on_event("TILE_START", details)
            self._emit_progress(
                on_progress, tiling_number, number, len(tiles), overall_number, overall_total, tile,
                MosaicTilePhase.CURRENT,
            )
            # Per-tile movement is XY-only because transition established fixed Z and rotation.
            self._move_sequence_axis(
                AxisName.Y, tile.y_mm, tiling_number, number, "tile", on_event
            )
            self._move_sequence_axis(
                AxisName.X, tile.x_mm, tiling_number, number, "tile", on_event
            )
            if on_event is not None:
                on_event(
                    "SETTLING_START",
                    {"tiling": tiling_number, "tile": number,
                     "duration_s": self.config.mosaic.settling_time_s},
                )
            self._interruptible_wait(self.config.mosaic.settling_time_s)
            if on_event is not None:
                on_event("SETTLING_COMPLETE", {"tiling": tiling_number, "tile": number})
            if handshake is not None:
                self._emit_progress(
                    on_progress, tiling_number, number, len(tiles), overall_number,
                    overall_total, tile, MosaicTilePhase.ACQUIRING,
                )
                handshake.acquire_tile(
                    overall_number, self._mosaic_stop, self._mosaic_deadline, on_event
                )
            else:
                if on_event is not None:
                    on_event(
                        "DWELL_START",
                        {"tiling": tiling_number, "tile": number,
                         "duration_s": self.config.mosaic.dwell_time_s},
                    )
                self._interruptible_wait(self.config.mosaic.dwell_time_s)
                if on_event is not None:
                    on_event("DWELL_COMPLETE", {"tiling": tiling_number, "tile": number})
            self._emit_progress(
                on_progress, tiling_number, number, len(tiles), overall_number, overall_total, tile,
                MosaicTilePhase.COMPLETE,
            )
            if on_event is not None:
                on_event("TILE_COMPLETE", details)

    @staticmethod
    def _emit_progress(
        callback: Callable[[MosaicProgress], None] | None,
        tiling_number: int,
        number: int,
        total: int,
        overall_number: int,
        overall_total: int,
        tile: MosaicTile,
        phase: MosaicTilePhase,
    ) -> None:
        """Publish one immutable progress record when a GUI callback is present."""
        if callback is not None:
            callback(
                MosaicProgress(
                    tiling_number,
                    number,
                    total,
                    overall_number,
                    overall_total,
                    tile,
                    phase,
                )
            )

    def _move_sequence_axis(
        self,
        axis: AxisName,
        destination: float,
        tiling_number: int,
        tile_number: int | None,
        stage: str,
        on_event: Callable[[str, dict[str, object]], None] | None,
    ) -> None:
        """Move one required axis and synchronously audit start and observed completion."""
        self._require_mosaic_running()
        preflighted = self._take_preflighted_move(axis, destination)
        status = self._axis(axis).status()
        if not status.connected or not status.homed:
            raise MotionSafetyError(f"{axis.value}: disconnected or unhomed during mosaic")
        current = self._axis(axis).get_position()
        units = "deg" if axis is AxisName.ROTATION else "mm"
        details: dict[str, object] = {
            "tiling": tiling_number,
            "tile": tile_number,
            "stage": stage,
            "axis": axis.value,
            "units": units,
        }
        tolerance = self.config.components[axis].motion.position_tolerance
        if self._position_error(axis, current, destination) <= tolerance:
            if on_event is not None:
                on_event("POSITION_REUSED", {**details, "absolute_position": current})
            return
        if on_event is not None:
            on_event(
                "MOVEMENT_START",
                {
                    **details,
                    "absolute_start": current,
                    "absolute_destination": destination,
                },
            )
        if preflighted:
            self._move_preflighted(axis, destination)
        else:
            self.move_absolute(axis, destination)
        observed = self.refresh_position(axis)
        if on_event is not None:
            on_event(
                "MOVEMENT_COMPLETE",
                {
                    **details,
                    "absolute_destination": destination,
                    "absolute_observed": observed,
                },
            )

    def _take_preflighted_move(self, axis: AxisName, destination: float) -> bool:
        """Consume the next preflighted move; True when this move is that move.

        A move that differs from the checked plan ends the shortcut, so it and every
        later move of the run pass the full live safety check instead.
        """
        moves = self._preflighted_moves
        if moves is None:
            return False
        index = self._preflighted_next
        if index < len(moves):
            planned_axis, planned_destination = moves[index]
            if planned_axis is axis and (
                self._position_error(axis, planned_destination, destination) <= 1e-9
            ):
                self._preflighted_next = index + 1
                return True
        self._preflighted_moves = None
        return False

    def _move_preflighted(self, axis: AxisName, destination: float) -> None:
        """Command a mosaic move whose path already passed the safety and limit checks.

        The run holds the motion lock and commands one axis at a time, so the per-move
        idle check and safety-zone check of ``move_absolute`` are skipped.
        """
        self._require_motion_allowed(f"{axis.value} move")
        if axis is AxisName.ROTATION:
            destination = wrap_deg(destination)
        self._axis(axis).move_absolute(destination)

    def mosaic_audit_settings(
        self,
        spec: MosaicSequenceSpec,
        ready_moves: Sequence[tuple[AxisName, float]] = (),
        imaging_moves: Sequence[tuple[AxisName, float]] = (),
    ) -> dict[str, object]:
        """Build the complete settings preamble for a mosaic audit log."""
        # Every per-run destination is an absolute controller-home coordinate.
        tilings = [
            {
                "tiling": number,
                "absolute_beginning": {
                    "x_mm": tiling.begin_x_mm,
                    "y_mm": tiling.begin_y_mm,
                },
                "absolute_ending": {
                    "x_mm": tiling.end_x_mm,
                    "y_mm": tiling.end_y_mm,
                },
                "step_x_mm": tiling.step_x_mm,
                "step_y_mm": tiling.step_y_mm,
                "tiles_x": tiling.tiles_x,
                "tiles_y": tiling.tiles_y,
                # Viewer frame: horizontal = grid_size_x, vertical = grid_size_y.
                "logical_tiles_horizontal": tiling.grid_columns,
                "logical_tiles_vertical": tiling.grid_rows,
                "grid_type": "snake-by-columns",
                "grid_order": "up-right",
                "orientation": {
                    "right_axis": tiling.orientation.right_axis.value,
                    "right_sign": tiling.orientation.right_sign,
                    "down_axis": tiling.orientation.down_axis.value,
                    "down_sign": tiling.orientation.down_sign,
                },
                "absolute_z_mm": tiling.z_mm,
                "absolute_rotation_deg": tiling.rotation_deg,
            }
            for number, tiling in enumerate(spec.tilings, start=1)
        ]

        # Record configured motion rates for all axes with explicit linear/rotary units.
        components = {}
        for axis in HOME_ORDER:
            component = self.config.components[axis]
            linear = axis is not AxisName.ROTATION
            components[axis.value] = {
                "adapter": component.adapter.value,
                "enabled": component.enabled,
                "velocity": component.motion.velocity,
                "velocity_units": "mm/s" if linear else "deg/s",
                "acceleration": component.motion.acceleration,
                "acceleration_units": "mm/s^2" if linear else "deg/s^2",
            }

        # Preserve profile defaults separately from the effective per-run tiling geometry.
        configured_mosaic = self.config.mosaic
        configured_orientation = configured_mosaic.orientation
        handshake = self.config.acquisition_handshake
        return {
            "profile_name": self.config.profile_name,
            "coordinate_reference": "absolute_controller_home",
            "configured_mosaic_defaults": {
                "step_x_mm": configured_mosaic.step_x_mm,
                "step_y_mm": configured_mosaic.step_y_mm,
                "settling_time_s": configured_mosaic.settling_time_s,
                "dwell_time_s": configured_mosaic.dwell_time_s,
                "operation_timeout_s": configured_mosaic.operation_timeout_s,
                "orientation": {
                    "right_axis": configured_orientation.right_axis.value,
                    "right_sign": configured_orientation.right_sign,
                    "down_axis": configured_orientation.down_axis.value,
                    "down_sign": configured_orientation.down_sign,
                },
            },
            "safe_transition_absolute_z_mm": spec.safe_transition_z_mm,
            "ready_for_imaging_moves": [
                {"axis": axis.value, "absolute_destination": destination}
                for axis, destination in ready_moves
            ],
            # Run after tiling 2, once Z is at the safe transition height.
            "prepare_for_imaging_moves_after_tiling_two": [
                {"axis": axis.value, "absolute_destination": destination}
                for axis, destination in (imaging_moves if spec.run_tiling_two else ())
            ],
            "resume_tiling": spec.resume_tiling,
            "resume_tile": spec.resume_tile,
            "run_tiling_two": spec.run_tiling_two,
            "total_tiles": spec.total_tiles,
            "settling_time_s": configured_mosaic.settling_time_s,
            "dwell_time_s": configured_mosaic.dwell_time_s,
            "operation_timeout_s": configured_mosaic.operation_timeout_s,
            "components": components,
            "acquisition_handshake": {
                "enabled": handshake.enabled,
                "ready_output_line": handshake.ready_output_line,
                "complete_input_line": handshake.complete_input_line,
                "acquisition_timeout_s": handshake.acquisition_timeout_s,
                "reset_timeout_s": handshake.reset_timeout_s,
                "polling_interval_ms": handshake.polling_interval_ms,
            },
            "tilings": tilings,
        }

    def _interruptible_wait(self, duration_s: float) -> None:
        """Wait while remaining responsive to pause, cancellation, and the deadline."""
        self._require_mosaic_running()
        wait_end = time.monotonic() + duration_s
        if self._mosaic_deadline is not None:
            wait_end = min(wait_end, self._mosaic_deadline)
        while (remaining := wait_end - time.monotonic()) > 0:
            # Poll briefly so Pause can freeze settling or dwell without consuming it.
            if self._mosaic_stop.wait(min(remaining, 0.05)):
                raise AdapterError("mosaic cancelled")
            paused_s = self._wait_if_mosaic_paused()
            wait_end += paused_s
        self._require_mosaic_running()

    def _require_mosaic_running(self) -> None:
        """Block at a pause boundary, then enforce cancellation and timeout."""
        if self._mosaic_stop.is_set():
            raise AdapterError("mosaic cancelled")
        self._wait_if_mosaic_paused()
        if self._mosaic_stop.is_set():
            raise AdapterError("mosaic cancelled")
        if self._mosaic_deadline is not None and time.monotonic() >= self._mosaic_deadline:
            raise AdapterError("mosaic operation timed out")

    def _wait_if_mosaic_paused(self) -> float:
        """Wait on the worker thread and exclude acknowledged pause time from timeout."""
        if not self._mosaic_pause.is_set():
            return 0.0

        # A short cancellation-aware poll keeps Cancel responsive while paused.
        paused_at = time.monotonic()
        while self._mosaic_pause.is_set():
            if self._mosaic_stop.wait(0.05):
                raise AdapterError("mosaic cancelled")
        paused_s = time.monotonic() - paused_at

        # Extend the whole-run deadline only after orchestration reaches the pause gate.
        if self._mosaic_deadline is not None:
            self._mosaic_deadline += paused_s
        return paused_s

    def _axis(self, axis: AxisName) -> MotionAxis:
        try:
            return self.axes[axis]
        except KeyError as exc:
            raise AdapterError(f"{axis.value}: no adapter configured") from exc

    def _require_all_components_idle(self) -> None:
        """Refuse motion while any connected component is moving or its state is unknown."""
        for axis in HOME_ORDER:
            adapter = self.axes.get(axis)
            if adapter is None:
                continue
            status = adapter.status()
            if not status.connected:
                continue
            # Adapters report no position when the controller could not be read.
            if status.position is None:
                raise MotionSafetyError(
                    f"{axis.value}: motion state could not be read; {ONE_COMPONENT_MESSAGE}"
                )
            if status.busy:
                raise MotionSafetyError(f"{axis.value} is still moving; {ONE_COMPONENT_MESSAGE}")

    @staticmethod
    def _position_error(axis: AxisName, actual: float, expected: float) -> float:
        """Distance between positions; rotation compares angles (360 deg is 0 deg)."""
        if axis is AxisName.ROTATION:
            return angle_distance_deg(actual, expected)
        return abs(actual - expected)

    def _zones(self) -> SafetyZoneConfig:
        """Return the loaded envelope; without one, every motion command is refused."""
        if self.safety_zones is None:
            raise MotionSafetyError(
                "safety zones are not loaded; motion is disabled until safety_zones.json "
                "loads without errors"
            )
        return self.safety_zones

    def _known_pose(self) -> dict[AxisName, float]:
        """Read fresh positions from all four axes; unknown positions fail closed."""
        pose: dict[AxisName, float] = {}
        for axis in HOME_ORDER:
            adapter = self.axes.get(axis)
            if (
                not self.config.components[axis].enabled
                or adapter is None
                or not adapter.status().connected
            ):
                raise MotionSafetyError(
                    f"{axis.value}: position unknown (disabled or disconnected); the safety "
                    "zone check needs X, Y, Z, and rotation positions"
                )
            pose[axis] = adapter.get_position()
        return pose

    def _require_safe(
        self,
        moves: Sequence[tuple[AxisName, float]],
        label: str = "move",
        start: dict[AxisName, float] | None = None,
    ) -> None:
        """Refuse an ordered move list if any straight segment leaves the safe zone."""
        zones = self._zones()
        violation = zones.sequence_violation(
            start if start is not None else self._known_pose(), moves, label
        )
        if violation is not None:
            raise MotionSafetyError(violation)

    def _set_pose_value(self, axis: AxisName, value: float | None) -> None:
        # Replace the immutable pose field matching fixed [x, y, z, theta] order.
        now = datetime.now(UTC)
        match axis:
            case AxisName.X:
                self._pose = replace(self._pose, x_mm=value, timestamp=now)
            case AxisName.Y:
                self._pose = replace(self._pose, y_mm=value, timestamp=now)
            case AxisName.Z:
                self._pose = replace(self._pose, z_mm=value, timestamp=now)
            case AxisName.ROTATION:
                self._pose = replace(self._pose, theta_deg=value, timestamp=now)


class DigitalIOService:
    """Coordinate digital input and output devices without vendor leakage."""

    def __init__(
        self,
        config: AppConfig | DummyAcquirerConfig,
        devices: dict[DigitalDirection, DigitalIODevice],
    ) -> None:
        self.config = config
        self.devices = devices
        self._event_callback: Callable[[str, dict[str, object]], None] | None = None
        self._handshake_active = False
        self._lock = threading.RLock()

    def set_event_callback(
        self,
        callback: Callable[[str, dict[str, object]], None] | None,
    ) -> None:
        """Attach an audit callback while a mosaic run is active."""
        self._event_callback = callback

    def connect(self, direction: DigitalDirection) -> None:
        # Confirm a new input task can read once or clean it up as a failed connection.
        device = self.devices[direction]
        device.connect()
        try:
            if direction is DigitalDirection.INPUT:
                device.read_states()
        except Exception:
            device.disconnect()
            raise

    def disconnect(self, direction: DigitalDirection) -> None:
        self.devices[direction].disconnect()

    def disconnect_all(self) -> None:
        for direction in reversed(tuple(DigitalDirection)):
            self.disconnect(direction)

    def status(self, direction: DigitalDirection) -> DigitalStatus:
        return self.devices[direction].status()

    def read_inputs(self) -> dict[int, bool | None]:
        return self.devices[DigitalDirection.INPUT].read_states()

    def write_outputs(self, states: dict[int, bool], source: str = "explicit") -> None:
        # Audit only successful writes so the log reflects actual completed DAQ calls.
        with self._lock:
            if self._handshake_active and source not in {"handshake", "cleanup"}:
                raise MotionSafetyError("digital outputs are reserved by an active handshake")
            self.devices[DigitalDirection.OUTPUT].write_states(states)
            if self._event_callback is not None:
                self._event_callback(
                    "DIGITAL_OUTPUT_WRITE",
                    {
                        "source": source,
                        "states": {str(line): state for line, state in states.items()},
                    },
                )

    def begin_handshake(
        self,
        input_line: int,
        output_line: int,
        *,
        input_idle_state: bool,
        output_idle_state: bool,
        initialize_output: bool = False,
    ) -> None:
        """Establish requested idle levels and reserve Digital Out for a handshake."""
        with self._lock:
            if self._handshake_active:
                raise MotionSafetyError("a DAQ handshake is already active")

            # Confirm the output task and selected handshake line exist before any write.
            output = self.status(DigitalDirection.OUTPUT)
            if not output.connected:
                raise MotionSafetyError("digital_out must be connected for acquisition")
            if output_line not in output.states:
                raise MotionSafetyError(
                    f"digital_out line{output_line} must be configured for acquisition"
                )

            if initialize_output:
                # Never invent levels for unrelated pins in a multi-line output task.
                if any(
                    state is None
                    for line, state in output.states.items()
                    if line != output_line
                ):
                    raise MotionSafetyError(
                        "all non-handshake digital outputs must be initialized before starting"
                    )
                states = {
                    line: output_idle_state if line == output_line else bool(state)
                    for line, state in output.states.items()
                }
                self.write_outputs(states, source="handshake")
            elif output.states.get(output_line) is not output_idle_state:
                output_level = "HIGH" if output_idle_state else "LOW"
                raise MotionSafetyError(
                    f"digital_out line{output_line} must be initialized {output_level} "
                    "before starting"
                )

            # Check the peer only after the local output has reached its idle level.
            inputs = self.read_inputs()
            if inputs.get(input_line) is not input_idle_state:
                input_level = "HIGH" if input_idle_state else "LOW"
                raise MotionSafetyError(
                    f"digital_in line{input_line} must be known and {input_level} "
                    "before starting"
                )
            self._handshake_active = True

    def end_handshake(self) -> None:
        """Release exclusive output ownership after the caller restores its idle level."""
        with self._lock:
            self._handshake_active = False

    def write_output_line(self, line: int, state: bool, source: str = "handshake") -> None:
        """Change one output line while preserving every other initialized state."""
        with self._lock:
            output = self.status(DigitalDirection.OUTPUT)
            if not output.connected:
                raise AdapterError("digital_out: not connected")
            if line not in output.states:
                raise AdapterError(f"digital_out: line{line} is not configured")
            if any(value is None for value in output.states.values()):
                raise MotionSafetyError(
                    "all configured digital outputs must be initialized before handshaking"
                )
            states = {pin: bool(value) for pin, value in output.states.items()}
            states[line] = state
            self.write_outputs(states, source=source)

    def refresh_connected_io(self) -> dict[int, bool | None] | None:
        """Poll inputs and reassert the last explicitly applied output levels."""
        # Unknown outputs have never been applied and must not be written automatically.
        inputs = None
        if self.status(DigitalDirection.INPUT).connected:
            inputs = self.read_inputs()
        output = self.status(DigitalDirection.OUTPUT)
        if (
            output.connected
            and not self._handshake_active
            and all(state is not None for state in output.states.values())
        ):
            states = {line: bool(state) for line, state in output.states.items()}
            self.write_outputs(states, source="continuous_reassertion")
        return inputs
