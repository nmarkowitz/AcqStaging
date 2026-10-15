"""Safety-zone fixtures shared by service tests."""

from acq_staging.models import HOME_ORDER
from acq_staging.safety_zones import SAFETY_ZONES_SCHEMA_VERSION, SafetyZoneConfig, ZLimitPoint

WIDE = 1_000_000.0

# A valid envelope used by the geometry tests (independent of configs/safety_zones.json).
DEFAULT_ZONES_DICT: dict[str, object] = {
    "schema_version": 1,
    "x_range_mm": [0.0, 300.0],
    "y_range_mm": [0.0, 300.0],
    "z_min_mm": 0.0,
    "z_safe_rotation_mm": 60.0,
    "rotation_range_deg": [-30.0, 30.0],
    "low_y_zone": {"y_below_mm": 40.0, "z_below_mm": 20.0, "rotation_tolerance_deg": 0.05},
    "z_limit_by_rotation": [
        {"rotation_deg": -30.0, "max_z_mm": 60.0},
        {"rotation_deg": 0.0, "max_z_mm": 100.0},
        {"rotation_deg": 30.0, "max_z_mm": 60.0},
    ],
    "home_positions": {"x": 0.0, "y": 0.0, "z": 0.0, "rotation": 0.0},
}


def permissive_zones() -> SafetyZoneConfig:
    """Envelope that allows every simulated pose, for tests about other behavior.

    Built directly (not validated) so its ranges can exceed the 0-300 mm file limit and its
    low-Y arm lies below all reachable positions.
    """
    return SafetyZoneConfig(
        schema_version=SAFETY_ZONES_SCHEMA_VERSION,
        x_range_mm=(-WIDE, WIDE),
        y_range_mm=(-WIDE, WIDE),
        z_min_mm=-WIDE,
        z_safe_rotation_mm=WIDE,
        rotation_range_deg=(-WIDE, WIDE),
        low_y_below_mm=-WIDE / 2,
        low_y_z_below_mm=0.0,
        rotation_tolerance_deg=0.05,
        z_limit_by_rotation=(ZLimitPoint(-WIDE, WIDE), ZLimitPoint(WIDE, WIDE)),
        home_positions=dict.fromkeys(HOME_ORDER, 0.0),
    )
