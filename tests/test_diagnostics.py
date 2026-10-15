from pathlib import Path

import pytest

from acq_staging.diagnostics.cli import ACKNOWLEDGEMENT, main
from acq_staging.errors import MotionSafetyError


def test_simulation_diagnostic_does_not_move(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--component", "x"]) == 0
    output = capsys.readouterr().out
    assert '"homed": false' in output
    assert '"position": 0.0' in output


def test_motion_requires_exact_acknowledgement() -> None:
    with pytest.raises(SystemExit):
        main(["--component", "x", "--home"])


def test_single_component_home_is_refused_by_safety_zones() -> None:
    # The CLI connects one component, so the other positions are unknown and the
    # safety-zone check refuses homing before anything moves.
    with pytest.raises(MotionSafetyError, match="position unknown"):
        main(
            [
                "--component",
                "x",
                "--home",
                "--motion-test",
                "--acknowledge",
                ACKNOWLEDGEMENT,
            ]
        )


def test_invalid_safety_zones_still_allow_read_only_diagnostic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "missing.json"
    assert main(["--component", "x", "--safety-zones", str(missing)]) == 0
    assert "safety zones not loaded" in capsys.readouterr().out
