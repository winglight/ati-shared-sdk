"""Verify production output against committed independent reference, print errors."""
import json
from pathlib import Path
import subprocess
import sys

from ati_shared_sdk.common.strategy_semantics.regime_indicators import (
    variance_ratio_population, autocorrelation_common_mean, hurst_dfa1_returns,
    stable_log_return,
)

root = Path(__file__).parents[1]
expected = json.loads(subprocess.check_output([sys.executable, str(root / "tools/reference_regime_indicators.py")]))
assert expected == json.loads((root / "tests/fixtures/regime_expected_v1.json").read_text())
fixture = json.loads((root / "tests/fixtures/regime_golden_v1.json").read_text())
vr = variance_ratio_population(fixture["vr"]["returns"], n=4, q=2)
acf1 = autocorrelation_common_mean(fixture["acf"]["returns"], n=4, lag=1)
acf2 = autocorrelation_common_mean(fixture["acf"]["returns"], n=4, lag=2)
dfa = hurst_dfa1_returns(fixture["dfa"]["returns"])
pairs = [("VR", vr["value"], expected["vr"]["value"]),
         ("ACF1", acf1["value"], expected["acf"]["lag1"]),
         ("ACF2", acf2["value"], expected["acf"]["lag2"]),
         ("DFA", dfa["value"], expected["dfa"]["value"]),
         ("DFA R2", dfa["rSquared"], expected["dfa"]["rSquared"])]
prices = fixture["prices"]["prices"]
pairs.extend((f"return{i+1}", stable_log_return(a,b)["value"], expected["logReturns"][i+1]) for i,(a,b) in enumerate(zip(prices, prices[1:])))
errors = []
for name, actual, reference in pairs:
    error = abs(actual-reference)
    assert error <= 1e-10 + 1e-8*abs(reference), (name,actual,reference)
    errors.append({"case":name,"actual":actual,"expected":reference,"absoluteError":error,"relativeError":error/abs(reference) if reference else None})
for actual in (vr, acf1, acf2, dfa):
    assert actual["status"] == "valid" and actual["reason"] is None
print(json.dumps({"referenceVersion":expected["referenceVersion"],"fixtureSha256":expected["fixtureSha256"],"maxAbsoluteError":max(x["absoluteError"] for x in errors),"maxRelativeError":max(x["relativeError"] or 0 for x in errors),"cases":errors},indent=2,allow_nan=False))
