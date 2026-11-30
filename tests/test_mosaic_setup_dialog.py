from dataclasses import replace

import pytest
from PyQt6.QtWidgets import QDoubleSpinBox
from pytestqt.qtbot import QtBot

from acq_staging.configuration import default_simulation_config
from acq_staging.gui.mosaic_setup_dialog import MosaicSetupDialog
from acq_staging.models import AxisName, LimitsConfig, MosaicOrientation, Pose


def test_setup_exposes_two_independent_xy_tilings_without_z_steps(qtbot: QtBot) -> None:
    config = default_simulation_config()
    dialog = MosaicSetupDialog(
        config.mosaic, config.components, Pose(1.0, 2.0, 3.0, 4.0)
    )
    qtbot.addWidget(dialog)

    assert len(dialog.fields) == 2
    assert dialog.fields[0]["rotation"].value() == 0.0
    assert not dialog.fields[0]["rotation"].isEnabled()
    assert dialog.fields[1]["rotation"].value() == 4.0
    assert dialog.findChild(QDoubleSpinBox, "mosaic_step_z_mm") is None


def test_setup_builds_independent_geometry_and_rounds_endpoints(qtbot: QtBot) -> None:
    config = default_simulation_config()
    dialog = MosaicSetupDialog(
        config.mosaic, config.components, Pose(0.0, 0.0, 5.0, 0.0)
    )
    qtbot.addWidget(dialog)
    first, second = dialog.fields
    first["step_x"].setValue(0.3)
    first["stop_x"].setValue(1.0)
    assert first["stop_x"].value() == 1.0

    # The preview may resolve live, but the typed field changes only after editing ends.
    first["stop_x"].editingFinished.emit()
    assert first["stop_x"].value() == pytest.approx(1.2)
    second["step_y"].setValue(2.0)
    second["stop_y"].setValue(4.0)
    second["z"].setValue(8.0)
    second["rotation"].setValue(45.0)
    dialog.safe_z_box.setValue(20.0)

    spec = dialog.build_spec()

    assert spec.tiling_one.end_x_mm == pytest.approx(1.2)
    assert spec.tiling_two.tile_counts == (1, 3)
    assert spec.tiling_two.z_mm == 8.0
    assert spec.tiling_two.rotation_deg == 45.0
    assert spec.safe_transition_z_mm == 20.0


def test_setup_freezes_profile_orientation_and_previews_top_left(qtbot: QtBot) -> None:
    config = default_simulation_config()
    orientation = MosaicOrientation(AxisName.X, 1, AxisName.Y, -1)
    mosaic = replace(config.mosaic, orientation=orientation)
    dialog = MosaicSetupDialog(
        mosaic, config.components, Pose(0.0, 0.0, 5.0, 0.0)
    )
    qtbot.addWidget(dialog)

    # Opposite corners are order-independent; the profile determines physical top-left.
    first = dialog.fields[0]
    first["step_x"].setValue(1.0)
    first["step_y"].setValue(1.0)
    first["stop_x"].setValue(2.0)
    first["stop_y"].setValue(1.0)
    spec = dialog.build_spec()

    assert spec.tiling_one.orientation == orientation
    assert spec.tiling_one.controller_position(0, 0) == (0.0, 1.0)
    assert "first tile (0.0, 1.0)" in dialog.summaries[0].text()
    # 3 stage columns x 2 stage rows show as 3 columns x 2 rows, as stitching sees them.
    assert "3 columns x 2 rows = 6 tiles" in dialog.summaries[0].text()


def test_resume_selector_uses_selected_tiling_tile_count(qtbot: QtBot) -> None:
    config = default_simulation_config()
    dialog = MosaicSetupDialog(
        config.mosaic, config.components, Pose(0.0, 0.0, 0.0, 0.0)
    )
    qtbot.addWidget(dialog)
    dialog.fields[1]["stop_x"].setValue(5.6)
    dialog.resume_tiling.setCurrentIndex(1)
    dialog.resume_tile.setValue(3)

    spec = dialog.build_spec()

    assert spec.resume_tiling == 2
    assert spec.resume_tile == 3
    assert dialog.resume_tile.maximum() == spec.tiling_two.total_tiles


def test_setup_checkbox_disables_and_omits_second_tiling(qtbot: QtBot) -> None:
    config = default_simulation_config()
    dialog = MosaicSetupDialog(
        config.mosaic,
        config.components,
        Pose(0.0, 0.0, 0.0, 0.0),
        {AxisName.X: LimitsConfig(0.0, 1.0)},
    )
    qtbot.addWidget(dialog)

    # Disabled Tiling 2 geometry cannot block or contribute to the selected run.
    dialog.fields[1]["step_x"].setValue(0.3)
    dialog.fields[1]["stop_x"].setValue(1.0)
    dialog.resume_tiling.setCurrentIndex(1)
    dialog.run_tiling_two.setChecked(False)
    spec = dialog.build_spec()

    assert not dialog.tiling_groups[1].isEnabled()
    assert not dialog.resume_tiling.isEnabled()
    assert dialog.resume_tiling.currentIndex() == 0
    assert not spec.run_tiling_two
    assert spec.tilings == (spec.tiling_one,)
    assert spec.total_tiles == spec.tiling_one.total_tiles


def test_setup_rejects_rounded_endpoint_beyond_live_limit(qtbot: QtBot) -> None:
    config = default_simulation_config()
    dialog = MosaicSetupDialog(
        config.mosaic,
        config.components,
        Pose(0.0, 0.0, 0.0, 0.0),
        {AxisName.X: LimitsConfig(0.0, 1.0)},
    )
    qtbot.addWidget(dialog)
    dialog.fields[0]["start_x"].setValue(0.8)
    dialog.fields[0]["stop_x"].setValue(1.0)
    dialog.fields[0]["step_x"].setValue(0.3)
    dialog.fields[0]["stop_x"].editingFinished.emit()

    # An outward endpoint beyond a simulation limit remains visible for correction.
    assert dialog.fields[0]["stop_x"].value() == 1.0
    assert "outside simulation limits" in dialog.sequence_summary.text()
    with pytest.raises(ValueError, match="outside simulation limits"):
        dialog.build_spec()


def test_physical_mosaic_editors_have_no_application_travel_bounds(
    qtbot: QtBot,
) -> None:
    config = default_simulation_config()
    components = {
        axis: replace(component, limits=None)
        for axis, component in config.components.items()
    }
    dialog = MosaicSetupDialog(
        config.mosaic,
        components,
        Pose(0.0, 0.0, 0.0, 0.0),
    )
    qtbot.addWidget(dialog)

    # Values beyond the former synthetic GUI range remain editable for vendor review.
    dialog.fields[0]["stop_x"].setValue(2_000_000.0)
    dialog.fields[1]["rotation"].setValue(355.0)
    spec = dialog.build_spec()

    assert dialog.fields[0]["stop_x"].value() == 2_000_000.0
    assert spec.tiling_one.end_x_mm >= 2_000_000.0
    # 355 deg is the same angle as -5 deg.
    assert spec.tiling_two.rotation_deg == -5.0
