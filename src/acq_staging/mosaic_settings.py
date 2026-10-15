"""Remember accepted Start Mosaic settings across application sessions.

Settings are stored per profile name, so switching between the simulation and a hardware
profile restores each one's own last mosaic. The file is a convenience cache: a missing or
unreadable file only means the editor opens with profile defaults.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from acq_staging.configuration import _atomic_save
from acq_staging.errors import ConfigurationError
from acq_staging.models import MosaicOrientation, MosaicSequenceSpec, MosaicTilingSpec

MOSAIC_SETTINGS_SCHEMA_VERSION = 1
# Machine-local runtime state, kept out of version control like logs/.
DEFAULT_MOSAIC_SETTINGS_PATH = (
    Path(__file__).resolve().parents[2] / "cache" / "mosaic_settings.json"
)

_TILING_FIELDS = (
    "step_x_mm", "step_y_mm", "tiles_x", "tiles_y", "begin_x_mm", "begin_y_mm",
    "end_x_mm", "end_y_mm", "z_mm", "rotation_deg",
)


def mosaic_spec_to_dict(spec: MosaicSequenceSpec) -> dict[str, Any]:
    """Convert the editor's settings to JSON; orientation comes from the profile."""
    return {
        "tiling_one": {name: getattr(spec.tiling_one, name) for name in _TILING_FIELDS},
        "tiling_two": {name: getattr(spec.tiling_two, name) for name in _TILING_FIELDS},
        "safe_transition_z_mm": spec.safe_transition_z_mm,
        "resume_tiling": spec.resume_tiling,
        "resume_tile": spec.resume_tile,
        "run_tiling_two": spec.run_tiling_two,
    }


def mosaic_spec_from_dict(raw: Any, orientation: MosaicOrientation) -> MosaicSequenceSpec:
    """Rebuild and validate remembered settings under the active profile's orientation."""
    try:
        tilings = [
            MosaicTilingSpec(
                **{name: raw[key][name] for name in _TILING_FIELDS},
                orientation=orientation,
            )
            for key in ("tiling_one", "tiling_two")
        ]
        return MosaicSequenceSpec(
            tilings[0],
            tilings[1],
            float(raw["safe_transition_z_mm"]),
            resume_tiling=int(raw["resume_tiling"]),
            resume_tile=int(raw["resume_tile"]),
            run_tiling_two=bool(raw["run_tiling_two"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ConfigurationError(f"remembered mosaic settings are invalid: {exc}") from exc


def _read_profiles(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigurationError(f"{path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("schema_version") != MOSAIC_SETTINGS_SCHEMA_VERSION:
        raise ConfigurationError(f"{path}: unsupported mosaic settings file")
    profiles = raw.get("profiles")
    if not isinstance(profiles, dict):
        raise ConfigurationError(f"{path}: expected a profiles object")
    return profiles


def load_mosaic_settings(
    path: str | Path, profile_name: str, orientation: MosaicOrientation
) -> MosaicSequenceSpec | None:
    """Return the remembered settings for one profile, or None when none are stored."""
    stored = _read_profiles(Path(path)).get(profile_name)
    return None if stored is None else mosaic_spec_from_dict(stored, orientation)


def save_mosaic_settings(path: str | Path, profile_name: str, spec: MosaicSequenceSpec) -> None:
    """Atomically store one profile's settings, keeping other profiles' entries."""
    try:
        profiles = _read_profiles(Path(path))
    except ConfigurationError:
        # An unreadable cache is replaced rather than blocking the new settings.
        profiles = {}
    profiles[profile_name] = mosaic_spec_to_dict(spec)
    _atomic_save(
        {"schema_version": MOSAIC_SETTINGS_SCHEMA_VERSION, "profiles": profiles}, path
    )
