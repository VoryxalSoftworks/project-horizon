import pytest

from horizon.core.errors import HorizonError
from horizon.modules.inventory import api
from horizon.modules.inventory.domain.segmentation import DEFAULT_SERVICE_LEVELS, SEGMENTS


def test_module_errors_are_horizon_errors() -> None:
    assert issubclass(api.InventoryError, HorizonError)
    assert api.InventoryError.code == "inventory_error"


def test_the_defaults_are_the_documented_ones() -> None:
    settings = api.SegmentationSettings()
    assert (settings.a_share, settings.b_share, settings.x_limit, settings.y_limit) == (0.8, 0.95, 0.5, 1.0)
    assert settings.service_levels["AX"] == 0.98 and settings.service_levels["CZ"] == 0.85
    assert set(settings.service_levels) == set(SEGMENTS) and len(SEGMENTS) == 9


def test_default_levels_never_rise_with_less_value_or_less_forecastability() -> None:
    level = DEFAULT_SERVICE_LEVELS
    assert all(level[a + x] >= level[b + x] for x in "XYZ" for a, b in ("AB", "BC"))
    assert all(level[a + x] >= level[a + y] for a in "ABC" for x, y in ("XY", "YZ"))


@pytest.mark.parametrize(
    "wrong",
    [
        {"a_share": 0.95},  # not below b_share
        {"a_share": 0.0},
        {"b_share": 1.0},
        {"x_limit": 1.0},  # not below y_limit
        {"x_limit": 0.0},
        {"y_limit": float("inf")},
        {"service_levels": {"AX": 0.98}},
        {"service_levels": {**DEFAULT_SERVICE_LEVELS, "CZ": 1.0}},
        {"service_levels": {**DEFAULT_SERVICE_LEVELS, "DX": 0.9}},
    ],
)
def test_settings_that_do_not_make_nine_segments_are_refused(wrong: dict[str, object]) -> None:
    with pytest.raises(api.InvalidSegmentationSettings):
        api.SegmentationSettings(**wrong)  # type: ignore[arg-type]
