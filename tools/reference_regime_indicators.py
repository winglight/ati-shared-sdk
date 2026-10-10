"""Independent exact-rational / 70-digit Decimal market-state reference.
No production SDK imports. The intentionally direct batch implementation is a
small-fixture oracle, not a streaming implementation or performance benchmark.
Run: python tools/reference_regime_indicators.py
"""
from decimal import Decimal, localcontext
from fractions import Fraction
from pathlib import Path
import hashlib
import json

def _fraction(value):
    return value if isinstance(value, Fraction) else Fraction(value)

def _reference_vr(returns, q):
    r = list(map(_fraction, returns))
    n = len(r)
    average = sum(r) / n
    denominator = sum(((value - average) ** 2 for value in r)) / n
    sums = [sum(r[end - q:end]) for end in range(q, n + 1)]
    sum_mean = sum(sums) / len(sums)
    numerator = sum(((value - sum_mean) ** 2 for value in sums)) / len(sums)
    return numerator / (q * denominator)

def _reference_acf(returns, lag):
    r = list(map(_fraction, returns))
    mean = sum(r) / len(r)
    return sum(((r[i] - mean) * (r[i - lag] - mean) for i in range(lag, len(r)))) / sum(((v - mean) ** 2 for v in r))

def _reference_dfa_squared(returns, scales):
    r = list(map(_fraction, returns))
    mean = sum(r) / len(r)
    profile = [sum(r[:j]) - j * mean for j in range(1, len(r) + 1)]
    results = []
    for s in scales:
        m = len(r) // s
        segment_errors = []
        for direction in ('forward', 'reverse'):
            for v in range(m):
                start = v * s if direction == 'forward' else len(r) - (v + 1) * s
                y = profile[start:start + s]
                x = list(map(Fraction, range(1, s + 1)))
                sx, sy = (sum(x), sum(y))
                sxx, sxy = (sum((a * a for a in x)), sum((a * b for a, b in zip(x, y))))
                b = (s * sxy - sx * sy) / (s * sxx - sx * sx)
                a = (sy - b * sx) / s
                segment_errors.append(sum(((yi - a - b * xi) ** 2 for xi, yi in zip(x, y))) / s)
        results.append(sum(segment_errors) / len(segment_errors))
    return results

def _reference_fit(scales, fluctuation_squared):
    with localcontext() as context:
        context.prec = 70
        x = [Decimal(s).ln() for s in scales]
        y = [(Decimal(v.numerator) / Decimal(v.denominator)).ln() / 2 for v in fluctuation_squared]
        mean_x, mean_y = (sum(x) / len(x), sum(y) / len(y))
        beta = sum(((a - mean_x) * (b - mean_y) for a, b in zip(x, y))) / sum(((a - mean_x) ** 2 for a in x))
        sst = sum(((b - mean_y) ** 2 for b in y))
        sse = sum(((b - mean_y - beta * (a - mean_x)) ** 2 for a, b in zip(x, y)))
        return (float(beta), None if not sst else float(1 - sse / sst))

def main():
    fixture = json.loads((Path(__file__).parents[1] / "tests/fixtures/regime_golden_v1.json").read_text())
    canonical = json.dumps(fixture, sort_keys=True, separators=(",", ":"))
    vr, acf, dfa = fixture["vr"], fixture["acf"], fixture["dfa"]
    squared = _reference_dfa_squared(dfa["returns"], dfa["scales"])
    slope, r2 = _reference_fit(dfa["scales"], squared)
    with localcontext() as ctx:
        ctx.prec = 70
        prices = fixture["prices"]["prices"]
        returns = [None] + [float(Decimal(p).ln()-Decimal(prev).ln()) for prev,p in zip(prices,prices[1:])]
    result = {
        "referenceVersion": "fraction_decimal70_v1", "contractVersion": "regime_indicators.v1",
        "fixtureSha256": hashlib.sha256(canonical.encode()).hexdigest(),
        "vr": {"value": float(_reference_vr(vr["returns"],vr["q"])), "status": "valid", "reason": None, "validN": vr["n"], "aggregateN": vr["n"]-vr["q"]+1, "definitionVersion": "variance_ratio_population_v1"},
        "acf": {"lag1": float(_reference_acf(acf["returns"],1)), "lag2": float(_reference_acf(acf["returns"],2)), "status": "valid", "validN": acf["n"], "definitionVersion": "autocorrelation_common_mean_v1"},
        "dfa": {"value": slope, "rSquared": r2, "status": "valid", "reason": None, "validN":len(dfa["returns"]), "definitionVersion": "hurst_dfa1_returns_v1", "scales":[{"scale":s,"fSquaredFraction":str(v),"segmentCount":2*(len(dfa["returns"])//s)} for s,v in zip(dfa["scales"],squared)]},
        "logReturns": returns,
    }
    print(json.dumps(result,sort_keys=True,indent=2,allow_nan=False))

if __name__ == "__main__":
    main()
