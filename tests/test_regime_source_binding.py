from copy import deepcopy
import pytest

from ati_shared_sdk.common.strategy_semantics.regime_runtime import EXAMPLE_DATA_CONFIG, RegimeRuntimeError
from ati_shared_sdk.common.strategy_semantics.regime_source_binding import resolve_regime_data_input, validate_regime_data_input
from ati_shared_sdk.common.strategy_semantics.regime_market_data import REGIME_SOURCE_SCHEMA_VERSION

RECIPE = {"binding":"source_manifest.v1","snapshotMode":"retrospective","session":"RTH"}
CONFIG = {**EXAMPLE_DATA_CONFIG,"session":"RTH","snapshotMode":"retrospective","dataVersion":"frozen-v1"}


def frame():
    return [{"regimeSource":{"schemaVersion":REGIME_SOURCE_SCHEMA_VERSION,"dataConfig":deepcopy(CONFIG)}} for _ in range(3)]


def test_recipe_resolves_only_same_frozen_input_and_never_rewrites_pinned_config():
    rows = frame()
    assert validate_regime_data_input(RECIPE) == RECIPE
    assert resolve_regime_data_input(RECIPE, rows) == CONFIG
    pinned = {**CONFIG,"dataVersion":"a-different-explicit-snapshot"}
    assert resolve_regime_data_input(pinned, rows) == pinned
    assert rows == frame()


@pytest.mark.parametrize("mutation", [{"binding":"latest"},{"snapshotMode":"point_in_time"},{"session":"ETH"},{"session":[]},{"unknown":1}])
def test_invalid_binding_recipe_rejected(mutation):
    with pytest.raises(RegimeRuntimeError) as exc:
        validate_regime_data_input({**RECIPE,**mutation})
    assert exc.value.code == "source_binding_invalid"


@pytest.mark.parametrize("rows", [[],[{}],[{"regimeSource":{"schemaVersion":"future-v2","dataConfig":CONFIG}}]])
def test_unavailable_source_binding_is_not_fixture_or_latest_fallback(rows):
    with pytest.raises(RegimeRuntimeError) as exc:
        resolve_regime_data_input(RECIPE, rows)
    assert exc.value.code == "source_binding_unavailable"


def test_mixed_frame_versions_and_wrong_session_rejected():
    rows = frame()
    rows[1]["regimeSource"]["dataConfig"]["dataVersion"] = "different"
    with pytest.raises(RegimeRuntimeError) as exc:
        resolve_regime_data_input(RECIPE, rows)
    assert exc.value.code == "source_binding_mismatch"
    rows = frame()
    rows[0]["regimeSource"]["dataConfig"]["session"] = "ETH"
    with pytest.raises(RegimeRuntimeError):
        resolve_regime_data_input(RECIPE, rows)
