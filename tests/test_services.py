from collections.abc import Callable, Sequence
from dataclasses import replace
from threading import Event, Thread

import pytest
from zone_helpers import DEFAULT_ZONES_DICT, permissive_zones

from acq_staging.adapters.simulated import SimulatedMotionAxis
from acq_staging.adapters.wrapped_rotation import WrappedRotationAxis
from acq_staging.configuration import (
    AppConfig,
    MosaicConfig,
    default_simulation_config,
    safety_zones_from_dict,
)
from acq_staging.errors import MotionSafetyError
from acq_staging.factory import build_simulation_axes
from acq_staging.models import (
    HOME_ORDER,
    AxisName,
    LimitsConfig,
    MosaicOrientation,
    MosaicProgress,
    MosaicSequenceSpec,
    MosaicTilePhase,
    MosaicTilingSpec,
)
from acq_staging.services import MotionService


def make_service() -> MotionService:
    config = default_simulation_config()
    return MotionService(config, build_simulation_axes(config), safety_zones=permissive_zones())


def make_sequence(
    *,
    first_stop_x: float = 2.0,
    second_stop_x: float = 12.0,
    resume_tiling: int = 1,
    resume_tile: int = 1,
    run_tiling_two: bool = True,
) -> MosaicSequenceSpec:
    first = MosaicTilingSpec.from_endpoints(
        1.0, 1.0, 0.0, 0.0, first_stop_x, 1.0, 5.0, 0.0
    )
    second = MosaicTilingSpec.from_endpoints(
        1.0, 1.0, 10.0, 10.0, second_stop_x, 11.0, 6.0, 45.0
    )
    return MosaicSequenceSpec(
        first,
        second,
        20.0,
        resume_tiling,
        resume_tile,
        run_tiling_two,
    )


def ready_service(config: AppConfig | None = None) -> MotionService:
    actual = config if config is not None else default_simulation_config()
    service = MotionService(actual, build_simulation_axes(actual), safety_zones=permissive_zones())
    service.connect_all()
    service.home_all()
    return service


def test_home_all_and_pose_order() -> None:
    service = make_service()
    service.connect_all()
    progress: list[AxisName] = []
    assert service.home_all(progress.append) == list(HOME_ORDER)
    assert progress == list(HOME_ORDER)
    for axis, destination in zip(HOME_ORDER, (1.0, 2.0, 3.0, 4.0), strict=True):
        service.move_absolute(axis, destination)
    assert service.pose.as_vector() == (1.0, 2.0, 3.0, 4.0)


def test_service_delegates_unbounded_physical_move_to_adapter() -> None:
    config = default_simulation_config()
    # This fake accepts a broad range internally but exposes no application software limit.
    component = replace(
        config.components[AxisName.X],
        limits=LimitsConfig(-1_000.0, 1_000.0),
    )

    class VendorLimitedFakeAxis(SimulatedMotionAxis):
        def get_limits(self) -> LimitsConfig | None:
            return None

    axis = VendorLimitedFakeAxis(AxisName.X, component)
    axes = {**build_simulation_axes(config), AxisName.X: axis}
    # The safety-zone check needs every axis position, so all four are connected.
    service = MotionService(config, axes, safety_zones=permissive_zones())
    service.connect_all()
    service.home(AxisName.X)

    service.move_relative(AxisName.X, 1_400.0)

    assert axis.get_position() == 400.0


def test_home_all_stops_on_failure() -> None:
    service = make_service()
    service.connect_all()
    y_axis = service.axes[AxisName.Y]
    assert isinstance(y_axis, SimulatedMotionAxis)
    y_axis.inject_failure("home failed")
    with pytest.raises(Exception, match="home failed"):
        service.home_all()
    assert service.axes[AxisName.X].status().homed
    assert not service.axes[AxisName.Z].status().homed


def test_motion_test_returns_to_controller_home_position() -> None:
    service = make_service()
    service.connect_all()
    service.home(AxisName.X)
    start, target = service.motion_test(AxisName.X)
    assert target != start
    assert service.axes[AxisName.X].get_position() == start


def test_identify_requires_connection_and_does_not_move() -> None:
    service = make_service()
    with pytest.raises(MotionSafetyError, match="connected"):
        service.identify(AxisName.X)
    service.connect(AxisName.X)
    start = service.axes[AxisName.X].get_position()
    service.identify(AxisName.X)
    assert service.axes[AxisName.X].get_position() == start


def test_sequence_plans_two_independent_serpentine_xy_tilings() -> None:
    service = ready_service()
    first, second = service.plan_mosaic_sequence(make_sequence())

    assert [(tile.x_mm, tile.y_mm) for tile in first] == [
        (0.0, 0.0),
        (1.0, 0.0),
        (2.0, 0.0),
        (2.0, 1.0),
        (1.0, 1.0),
        (0.0, 1.0),
    ]
    assert all(tile.z_mm == 5.0 and tile.theta_deg == 0.0 for tile in first)
    assert all(tile.z_mm == 6.0 and tile.theta_deg == 45.0 for tile in second)


def test_tiling_starts_top_left_with_negative_controller_y_direction() -> None:
    service = ready_service()
    orientation = MosaicOrientation(AxisName.X, 1, AxisName.Y, -1)
    spec = MosaicTilingSpec.from_endpoints(
        1.0, 1.0, 0.0, 0.0, 2.0, 1.0, 5.0, 0.0, orientation
    )

    tiles = service.plan_mosaic_tiling(spec, 0)

    assert [(tile.x_mm, tile.y_mm) for tile in tiles] == [
        (0.0, 1.0),
        (1.0, 1.0),
        (2.0, 1.0),
        (2.0, 0.0),
        (1.0, 0.0),
        (0.0, 0.0),
    ]
    # Indices are viewer (x column, y row from top): bottom-left, up, then right.
    assert [(tile.x_index, tile.y_index) for tile in tiles] == [
        (0, 2),
        (0, 1),
        (0, 0),
        (1, 0),
        (1, 1),
        (1, 2),
    ]


def test_tiling_preserves_serpentine_order_when_controller_axes_are_swapped() -> None:
    service = ready_service()
    orientation = MosaicOrientation(AxisName.Y, 1, AxisName.X, -1)
    spec = MosaicTilingSpec.from_endpoints(
        1.0, 1.0, 0.0, 10.0, 1.0, 12.0, 5.0, 0.0, orientation
    )

    tiles = service.plan_mosaic_tiling(spec, 0)

    assert [(tile.x_mm, tile.y_mm) for tile in tiles] == [
        (1.0, 10.0),
        (1.0, 11.0),
        (1.0, 12.0),
        (0.0, 12.0),
        (0.0, 11.0),
        (0.0, 10.0),
    ]


def test_sequence_runs_first_then_safe_rotation_transition_then_second() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    events: list[tuple[str, dict[str, object]]] = []
    progress: list[MosaicProgress] = []

    service.run_mosaic_sequence(
        make_sequence(), progress.append, lambda event, data: events.append((event, data))
    )

    names = [event for event, _details in events]
    first_complete = names.index("TILING_COMPLETE")
    second_start = names.index("TILING_START", first_complete + 1)
    assert first_complete < second_start
    second_moves = [
        details
        for event, details in events[second_start:]
        if event == "MOVEMENT_START"
    ]
    assert [
        (item["axis"], item["absolute_destination"])
        for item in second_moves[:5]
    ] == [
        ("z", 20.0),
        ("x", 1.0),
        ("y", 0.5),
        ("rotation", 45.0),
        ("z", 6.0),
    ]
    assert service.pose.as_vector() == (10.0, 11.0, 6.0, 45.0)
    assert progress[-1].tiling_number == 2
    assert progress[-1].phase is MosaicTilePhase.COMPLETE


READY_MOVES = (
    (AxisName.Z, 3.0), (AxisName.ROTATION, 0.0), (AxisName.Y, 8.0), (AxisName.X, 7.0),
)


def test_each_tiling_starts_from_the_ready_for_imaging_pose() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    events: list[tuple[str, dict[str, object]]] = []
    service.run_mosaic_sequence(
        make_sequence(), None, lambda event, data: events.append((event, data)), READY_MOVES
    )
    for tiling in (1, 2):
        start = events.index(("READY_POSITION_START", {"tiling": tiling}))
        end = events.index(("READY_POSITION_COMPLETE", {"tiling": tiling}))
        # Every ready move is audited (moved or reused) in Z, rotation, Y, X order before
        # the tiling's own transition begins.
        visited = [
            (details["axis"], details.get("absolute_destination", details.get("absolute_position")))
            for event, details in events[start:end]
            if event in ("MOVEMENT_START", "POSITION_REUSED")
        ]
        assert visited == [(axis.value, value) for axis, value in READY_MOVES]
        assert events[end + 1] == ("TRANSITION_START", {"tiling": tiling})


def test_mosaic_plan_includes_ready_moves_in_the_safety_check() -> None:
    service = ready_service()
    service.safety_zones = safety_zones_from_dict(DEFAULT_ZONES_DICT)
    spec = make_sequence(run_tiling_two=False)
    # Z=30 while Y is still 0 lies in the low-Y arm (Z must stay below 20), so planning
    # refuses before any motion.
    unsafe = ((AxisName.Z, 30.0), (AxisName.ROTATION, 0.0), (AxisName.Y, 8.0), (AxisName.X, 7.0))
    before = service.pose.as_vector()
    with pytest.raises(MotionSafetyError, match="mosaic step"):
        service.run_mosaic_sequence(spec, ready_moves=unsafe)
    assert service.pose.as_vector() == before


@pytest.mark.parametrize("resume_tiling", [1, 2])
@pytest.mark.parametrize("reject_center", [False, True])
def test_rotation_waits_for_previous_tiling_center(
    resume_tiling: int, reject_center: bool,
) -> None:
    # Distinct tiling centers expose accidental use of the next tiling's geometry.
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    spec = make_sequence(resume_tiling=resume_tiling)
    rotation_started = False

    def record_event(event: str, details: dict[str, object]) -> None:
        nonlocal rotation_started
        # A failed centering step must prevent rotation and the second acquisition.
        if event != "MOVEMENT_START":
            return
        if details["stage"] == "rotation_center" and reject_center:
            raise RuntimeError("centering failed")
        if details["stage"] == "rotation_target":
            assert service.pose.as_vector()[:3] == (1.0, 0.5, 20.0)
            rotation_started = True

    # Exercise both normal traversal and direct resume through the same transition.
    if reject_center:
        with pytest.raises(RuntimeError, match="centering failed"):
            service.run_mosaic_sequence(spec, on_event=record_event)
        assert not rotation_started
        assert service.pose.theta_deg == 0.0
    else:
        service.run_mosaic_sequence(spec, on_event=record_event)
        assert rotation_started


def test_sequence_skips_disabled_second_tiling_entirely() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    events: list[tuple[str, dict[str, object]]] = []
    progress: list[MosaicProgress] = []
    spec = make_sequence(
        first_stop_x=0.0,
        second_stop_x=400.0,
        run_tiling_two=False,
    )

    planned = service.run_mosaic_sequence(
        spec,
        progress.append,
        lambda event, data: events.append((event, data)),
    )

    assert len(planned) == 1
    assert {item.tiling_number for item in progress} == {1}
    starts = [details["tiling"] for event, details in events if event == "TILING_START"]
    assert starts == [1]
    settings = service.mosaic_audit_settings(spec)
    audited_tilings = settings["tilings"]
    assert isinstance(audited_tilings, list)
    assert len(audited_tilings) == 1
    first_audit = audited_tilings[0]
    assert isinstance(first_audit, dict)
    # Viewer frame: two stage rows of one tile each are two columns of one row.
    assert first_audit["logical_tiles_horizontal"] == 2
    assert first_audit["logical_tiles_vertical"] == 1
    assert first_audit["grid_type"] == "snake-by-columns"
    assert first_audit["grid_order"] == "up-right"
    assert first_audit["orientation"] == {
        "right_axis": "x",
        "right_sign": 1,
        "down_axis": "y",
        "down_sign": 1,
    }
    assert progress[-1].overall_total == spec.tiling_one.total_tiles
    assert service.pose.as_vector() == (0.0, 1.0, 5.0, 0.0)
    assert all(event != "FULL_RUN_START" for event, _details in events)


def test_mosaic_audit_settings_include_rates_timing_and_absolute_geometry() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.5, 2.5, 0.25, 0.75, 45.0),
    )
    service = ready_service(config)
    spec = make_sequence(run_tiling_two=False)

    settings = service.mosaic_audit_settings(spec)

    assert settings["coordinate_reference"] == "absolute_controller_home"
    assert settings["settling_time_s"] == 0.25
    assert settings["dwell_time_s"] == 0.75
    assert settings["operation_timeout_s"] == 45.0
    assert settings["run_tiling_two"] is False
    components = settings["components"]
    assert isinstance(components, dict)
    assert set(components) == {axis.value for axis in HOME_ORDER}
    x_settings = components["x"]
    rotation_settings = components["rotation"]
    assert isinstance(x_settings, dict)
    assert isinstance(rotation_settings, dict)
    assert x_settings["velocity_units"] == "mm/s"
    assert x_settings["acceleration_units"] == "mm/s^2"
    assert rotation_settings["velocity_units"] == "deg/s"
    assert rotation_settings["acceleration_units"] == "deg/s^2"
    tilings = settings["tilings"]
    assert isinstance(tilings, list)
    first = tilings[0]
    assert isinstance(first, dict)
    assert first["absolute_beginning"] == {"x_mm": 0.0, "y_mm": 0.0}
    assert first["absolute_ending"] == {"x_mm": 2.0, "y_mm": 1.0}
    assert first["absolute_z_mm"] == 5.0
    assert first["absolute_rotation_deg"] == 0.0


def test_sequence_resume_from_second_skips_first_tiling() -> None:
    service = ready_service()
    events: list[tuple[str, dict[str, object]]] = []
    progress: list[MosaicProgress] = []
    spec = make_sequence(resume_tiling=2, resume_tile=2)

    service.run_mosaic_sequence(
        spec, progress.append, lambda event, data: events.append((event, data))
    )

    assert {item.tiling_number for item in progress} == {2}
    assert progress[0].number == 2
    starts = [details["tiling"] for event, details in events if event == "TILING_START"]
    assert starts == [2]


def test_sequence_preflight_rejects_second_path_before_any_motion() -> None:
    service = ready_service()
    spec = make_sequence(second_stop_x=400.0)

    with pytest.raises(MotionSafetyError, match="outside simulation limits"):
        service.run_mosaic_sequence(spec)

    assert service.pose.as_vector() == (0.0, 0.0, 0.0, 0.0)


def test_first_tiling_failure_prevents_second_tiling() -> None:
    service = ready_service()
    x_axis = service.axes[AxisName.X]
    assert isinstance(x_axis, SimulatedMotionAxis)
    x_axis.inject_failure("simulated tiling failure")
    events: list[tuple[str, dict[str, object]]] = []

    with pytest.raises(Exception, match="simulated tiling failure"):
        service.run_mosaic_sequence(
            make_sequence(),
            on_event=lambda event, data: events.append((event, data)),
        )

    starts = [details["tiling"] for event, details in events if event == "TILING_START"]
    assert starts == [1]
    assert ("TILING_FAILED", {"tiling": 1, "error": "simulated tiling failure"}) in events
    assert events[-1][0] == "FULL_RUN_FAILED"


def test_sequence_requires_all_four_axes_connected_and_homed() -> None:
    service = make_service()
    # Homing needs every position for the safety-zone check, so rotation is connected but
    # left unhomed.
    service.connect_all()
    for axis in (AxisName.X, AxisName.Y, AxisName.Z):
        service.home(axis)

    with pytest.raises(MotionSafetyError, match="rotation"):
        service.run_mosaic_sequence(make_sequence())


def test_sequence_timeout_stops_full_operation() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.1, 0.0, 0.01),
    )
    service = ready_service(config)
    one_tile = make_sequence(first_stop_x=0.0, second_stop_x=10.0)

    with pytest.raises(Exception, match="mosaic operation timed out"):
        service.run_mosaic_sequence(one_tile)


def test_pause_blocks_next_tile_until_continue() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    paused = Event()
    second_tile_started = Event()
    errors: list[Exception] = []
    spec = make_sequence(first_stop_x=1.0, run_tiling_two=False)

    def record_event(event: str, details: dict[str, object]) -> None:
        # Pause from the worker callback immediately after the first tile completes.
        if event == "TILE_COMPLETE" and details["tile"] == 1:
            service.pause_mosaic()
            paused.set()
        if event == "TILE_START" and details["tile"] == 2:
            second_tile_started.set()

    def run_sequence() -> None:
        # Capture worker-thread failures so the test can report them in the main thread.
        try:
            service.run_mosaic_sequence(spec, on_event=record_event)
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=run_sequence, daemon=True)
    worker.start()
    try:
        assert paused.wait(2.0)
        assert not second_tile_started.wait(0.1)

        # Continue releases the safe-boundary gate and permits the next tile to begin.
        service.continue_mosaic()
        worker.join(2.0)
    finally:
        # A failed assertion must not strand a paused background thread during pytest exit.
        if worker.is_alive():
            service.cancel_mosaic()
            worker.join(2.0)

    assert not worker.is_alive()
    assert errors == []
    assert second_tile_started.is_set()


def test_cancel_mosaic_requests_stop_from_rotation_too() -> None:
    service = ready_service()
    rotation = service.axes[AxisName.ROTATION]
    assert isinstance(rotation, WrappedRotationAxis)
    assert isinstance(rotation.inner, SimulatedMotionAxis)

    service.cancel_mosaic()

    assert rotation.status().busy is False


def test_cancel_releases_a_paused_mosaic_worker() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    paused = Event()
    errors: list[Exception] = []
    spec = make_sequence(first_stop_x=1.0, run_tiling_two=False)

    def pause_after_first_tile(event: str, details: dict[str, object]) -> None:
        # Pause at a deterministic tile boundary before cancellation is requested.
        if event == "TILE_COMPLETE" and details["tile"] == 1:
            service.pause_mosaic()
            paused.set()

    def run_sequence() -> None:
        # Preserve the terminal cancellation error for assertion in this thread.
        try:
            service.run_mosaic_sequence(spec, on_event=pause_after_first_tile)
        except Exception as exc:
            errors.append(exc)

    worker = Thread(target=run_sequence, daemon=True)
    worker.start()
    assert paused.wait(2.0)

    # Cancel clears the pause gate and wakes the worker without requiring Continue.
    service.cancel_mosaic()
    worker.join(2.0)

    assert not worker.is_alive()
    assert len(errors) == 1
    assert "cancelled" in str(errors[0])


def test_pause_and_continue_require_an_active_mosaic() -> None:
    service = ready_service()

    with pytest.raises(MotionSafetyError, match="no mosaic sequence"):
        service.pause_mosaic()
    with pytest.raises(MotionSafetyError, match="no mosaic sequence"):
        service.continue_mosaic()


def _block_axis_moves(service: MotionService, axis: AxisName) -> tuple[Event, Event]:
    """Make the next moves of one simulated axis wait until released."""
    adapter = service.axes[axis]
    original = adapter.move_absolute
    started, release = Event(), Event()

    def blocking_move(destination: float) -> None:
        started.set()
        assert release.wait(5.0)
        original(destination)

    adapter.move_absolute = blocking_move  # type: ignore[method-assign]
    return started, release


@pytest.mark.parametrize(
    "second_command",
    [
        lambda service: service.move_absolute(AxisName.Y, 2.0),
        lambda service: service.move_relative(AxisName.Z, 1.0),
        lambda service: service.home(AxisName.ROTATION),
        lambda service: service.home_all(),
        lambda service: service.motion_test(AxisName.Y),
        lambda service: service.move_to_preset(((AxisName.Y, 2.0),)),
        lambda service: service.run_mosaic_sequence(make_sequence()),
    ],
)
def test_no_second_component_moves_while_one_is_moving(
    second_command: Callable[[MotionService], object],
) -> None:
    service = ready_service()
    started, release = _block_axis_moves(service, AxisName.X)
    errors: list[BaseException] = []

    def first_move() -> None:
        try:
            service.move_absolute(AxisName.X, 3.0)
        except BaseException as exc:  # pragma: no cover - surfaced by the assertion below
            errors.append(exc)

    worker = Thread(target=first_move)
    worker.start()
    try:
        assert started.wait(5.0)
        before = service.refresh_pose().as_vector()
        # Any command from another thread is refused before it commands motion.
        with pytest.raises(MotionSafetyError, match="only one component may move at a time"):
            second_command(service)
        assert service.refresh_pose().as_vector() == before
    finally:
        release.set()
        worker.join(5.0)
    assert not errors
    # Once the first move finishes, the next command runs normally.
    service.move_absolute(AxisName.Y, 2.0)
    assert service.pose.as_vector()[:2] == (3.0, 2.0)


def test_no_motion_starts_while_a_component_reports_moving() -> None:
    service = ready_service()
    wrapper = service.axes[AxisName.ROTATION]
    assert isinstance(wrapper, WrappedRotationAxis)
    rotation = wrapper.inner
    assert isinstance(rotation, SimulatedMotionAxis)
    # Motion started outside this command (e.g. still decelerating after a stop) blocks all.
    rotation._busy = True
    try:
        with pytest.raises(MotionSafetyError, match="rotation is still moving"):
            service.move_absolute(AxisName.X, 1.0)
    finally:
        rotation._busy = False
    service.move_absolute(AxisName.X, 1.0)


def test_mosaic_holds_motion_for_its_whole_run() -> None:
    config = replace(
        default_simulation_config(),
        mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0),
    )
    service = ready_service(config)
    started, release = _block_axis_moves(service, AxisName.X)
    worker = Thread(target=lambda: service.run_mosaic_sequence(make_sequence()))
    worker.start()
    try:
        assert started.wait(5.0)
        # A jog during the mosaic is refused even between the mosaic's own steps.
        with pytest.raises(MotionSafetyError, match="only one component may move at a time"):
            service.move_absolute(AxisName.Z, 1.0)
    finally:
        release.set()
        worker.join(10.0)
    assert not worker.is_alive()


def _record_safety_checks(service: MotionService) -> list[str]:
    """Record the label of every safety-zone check the service runs."""
    labels: list[str] = []
    original = service._require_safe

    def record(
        moves: object, label: str = "move", start: dict[AxisName, float] | None = None
    ) -> None:
        labels.append(label)
        original(moves, label, start)  # type: ignore[arg-type]

    service._require_safe = record  # type: ignore[method-assign]
    return labels


def _fast_mosaic_service() -> MotionService:
    return ready_service(
        replace(default_simulation_config(), mosaic=MosaicConfig(1.0, 1.0, 0.0, 0.0, 30.0))
    )


def test_mosaic_checks_its_whole_path_once_and_not_at_each_position() -> None:
    service = _fast_mosaic_service()
    labels = _record_safety_checks(service)
    service.run_mosaic_sequence(make_sequence())
    assert labels == ["mosaic step"]


def test_mosaic_move_outside_the_checked_plan_is_checked_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = _fast_mosaic_service()
    planned_moves = service._planned_sequence_moves

    def plan_missing_first_move(
        *args: object, **kwargs: object
    ) -> list[tuple[AxisName, float]]:
        return planned_moves(*args, **kwargs)[1:]  # type: ignore[arg-type]

    monkeypatch.setattr(service, "_planned_sequence_moves", plan_missing_first_move)
    labels = _record_safety_checks(service)
    events: list[str] = []
    service.run_mosaic_sequence(make_sequence(), on_event=lambda name, _d: events.append(name))
    commanded = events.count("MOVEMENT_START")
    # The first move differs from the checked plan, so every commanded move is checked live.
    assert commanded > 0
    assert labels == ["mosaic step"] + [label for label in labels[1:] if label.endswith("move")]
    assert len(labels) == 1 + commanded


IMAGING_MOVES = (
    (AxisName.X, 7.0), (AxisName.Y, 8.0), (AxisName.ROTATION, 0.0), (AxisName.Z, 3.0),
)


def _return_to_imaging_moves(events: list[tuple[str, dict[str, object]]]) -> list[object]:
    start = events.index(("RETURN_TO_IMAGING_START", {"tiling": 2}))
    end = events.index(("RETURN_TO_IMAGING_COMPLETE", {"tiling": 2}))
    return [
        (details["stage"], details["axis"],
         details.get("absolute_destination", details.get("absolute_position")))
        for event, details in events[start:end]
        if event in ("MOVEMENT_START", "POSITION_REUSED")
    ]


def test_after_tiling_two_z_reaches_safe_height_then_prepare_for_imaging_runs() -> None:
    service = _fast_mosaic_service()
    events: list[tuple[str, dict[str, object]]] = []
    service.run_mosaic_sequence(
        make_sequence(), None, lambda event, data: events.append((event, data)),
        imaging_moves=IMAGING_MOVES,
    )
    # Z first reaches the mosaic's safe transition height, then the preset runs in order.
    assert _return_to_imaging_moves(events) == [("safe_rotation_z", "z", 20.0)] + [
        ("prepare_for_imaging", axis.value, value) for axis, value in IMAGING_MOVES
    ]
    names = [event for event, _details in events]
    assert names.index("RETURN_TO_IMAGING_COMPLETE") < names.index("FULL_RUN_COMPLETE")
    assert service.pose.as_vector() == (7.0, 8.0, 3.0, 0.0)


def test_return_to_imaging_is_part_of_the_preflighted_path() -> None:
    service = _fast_mosaic_service()
    checked: list[list[tuple[AxisName, float]]] = []
    original = service._require_safe

    def record(
        moves: Sequence[tuple[AxisName, float]], label: str = "move",
        start: dict[AxisName, float] | None = None,
    ) -> None:
        checked.append(list(moves))
        original(moves, label, start)

    service._require_safe = record  # type: ignore[method-assign]
    service.run_mosaic_sequence(make_sequence(), imaging_moves=IMAGING_MOVES)
    # One whole-path check covers the return, so no move is re-checked live.
    assert len(checked) == 1
    assert checked[0][-5:] == [(AxisName.Z, 20.0), *IMAGING_MOVES]


def test_unsafe_return_to_imaging_is_refused_before_any_motion() -> None:
    service = _fast_mosaic_service()
    before = service.pose.as_vector()
    with pytest.raises(MotionSafetyError, match=r"prepare-for-imaging x=400\.0"):
        service.run_mosaic_sequence(
            make_sequence(), imaging_moves=((AxisName.X, 400.0), *IMAGING_MOVES[1:])
        )
    assert service.pose.as_vector() == before


def test_single_tiling_run_does_not_return_to_imaging() -> None:
    service = _fast_mosaic_service()
    events: list[str] = []
    service.run_mosaic_sequence(
        make_sequence(run_tiling_two=False), on_event=lambda name, _d: events.append(name),
        imaging_moves=IMAGING_MOVES,
    )
    assert "RETURN_TO_IMAGING_START" not in events
    assert service.mosaic_audit_settings(
        make_sequence(run_tiling_two=False), imaging_moves=IMAGING_MOVES
    )["prepare_for_imaging_moves_after_tiling_two"] == []
