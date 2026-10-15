import pytest


@pytest.fixture(autouse=True)
def _isolated_mosaic_settings(tmp_path_factory: pytest.TempPathFactory,
                              monkeypatch: pytest.MonkeyPatch) -> None:
    # Keep GUI tests from reading or writing the real remembered mosaic settings.
    path = tmp_path_factory.mktemp("mosaic_cache") / "mosaic_settings.json"
    monkeypatch.setattr("acq_staging.gui.main_window.DEFAULT_MOSAIC_SETTINGS_PATH", path)
