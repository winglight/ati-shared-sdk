"""Verify the native request defaults and emitted reports against frozen Studio models."""

import argparse
from datetime import UTC, datetime
import json
from pathlib import Path

from compare import first_diff
from studio import create_request
from strategy_studio_service.backtest_schemas import StudioBacktestReportResponse
from strategy_studio_service.simulation_schemas import StudioSimulationReportResponse


def check(contracts, backtest, simulation):
    for mode, path, schema in (
        ("backtest", backtest, StudioBacktestReportResponse),
        ("simulation", simulation, StudioSimulationReportResponse),
    ):
        request = create_request(mode, "request-contract-check", datetime(2000, 1, 1, tzinfo=UTC),
                                 datetime(2000, 1, 2, tzinfo=UTC)).model_dump(by_alias=True, mode="json")
        for key in ("workflowId", "startTime", "endTime"):
            del request[key]
        frozen = json.loads((contracts / f"{mode}-request.json").read_text())
        if diff := first_diff(request, frozen):
            raise ValueError(f"{mode} request defaults differ: {diff}")
        raw = (path / "studio-report.json").read_bytes()
        validated = schema.model_validate_json(raw).model_dump(by_alias=True, mode="json")
        if diff := first_diff(json.loads(raw), validated):
            raise ValueError(f"{mode} Studio schema changes the report: {diff}")
        print(json.dumps({"mode": mode, "requestDefaultsMatch": True, "studioModelRoundTrip": True}))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("contracts", "backtest", "simulation"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    check(args.contracts, args.backtest, args.simulation)


if __name__ == "__main__":
    main()
