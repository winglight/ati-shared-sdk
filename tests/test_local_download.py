from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
import asyncio
import json
import sys
from unittest.mock import Mock
import pytest
import pyarrow as pa
import pyarrow.parquet as pq
from ati_shared_sdk.common.market_data import local_download as cli
from ati_shared_sdk.common.market_data.local_files import local_bar_coverage, write_native_bars

T = datetime(2025, 1, 2, 15, tzinfo=UTC)
SOURCE = {"provider": "fixture", "symbol": "SPY", "timeframe": "1m"}
def bar(t=T, close=3):
    return {"timestamp": t, "open": 2, "high": 5, "low": 1, "close": close, "volume": 8}
def args(tmp_path, *extra):
    return cli.parser().parse_args(["--provider", "alpaca", "--symbols", "SPY", "--timeframes", "1m", "--start", T.isoformat(), "--end", (T+timedelta(days=2)).isoformat(), "--output-dir", str(tmp_path), *extra])

def test_native_roundtrip_and_dedup(tmp_path):
    from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider
    write_native_bars(tmp_path, "SPY", "1m", [bar(), bar(T+timedelta(minutes=1))], SOURCE)
    write_native_bars(tmp_path, "SPY", "bar_1m", [bar(close=4)], SOURCE)
    result=asyncio.run(HistoricalDataProvider(tmp_path).fetch_bars("SPY", "bar_1m", start=T, end=T+timedelta(minutes=2)))
    assert len(result)==2 and result[0]["close"]==4
    coverage=local_bar_coverage(tmp_path)
    assert coverage[0]["row_count"]==2 and coverage[0]["start"]==T.isoformat()
    assert coverage[0]["coverage"]=="observed_bounds"

@pytest.mark.parametrize("symbol",["../bad", "a/b", "/tmp/x", ".", "a\\b", "a\n"])
def test_symbol_paths_rejected(tmp_path,symbol):
    with pytest.raises(ValueError):write_native_bars(tmp_path,symbol,"1m",[bar()],SOURCE)

def test_unknown_and_different_source_preserves_existing(tmp_path):
    write_native_bars(tmp_path,"SPY","1m",[bar()],SOURCE)
    file=next(tmp_path.rglob("*.parquet"));before=file.read_bytes()
    with pytest.raises(ValueError,match="mismatch"):
        write_native_bars(tmp_path,"SPY","1m",[bar(close=4)],{"provider":"other"})
    (file.parent/".ati-source.json").unlink()
    with pytest.raises(ValueError,match="unknown"):
        write_native_bars(tmp_path,"SPY","1m",[bar(close=4)],SOURCE)
    assert file.read_bytes()==before

def test_corrupt_existing_never_overwrites(tmp_path):
    write_native_bars(tmp_path,"SPY","1m",[bar()],SOURCE)
    file=next(tmp_path.rglob("*.parquet"));file.write_bytes(b"corrupt")
    with pytest.raises(Exception):write_native_bars(tmp_path,"SPY","1m",[bar(close=4)],SOURCE)
    assert file.read_bytes()==b"corrupt"
    assert local_bar_coverage(tmp_path)[0]["status"]=="unreadable"

def test_atomic_replace_failure_keeps_prior_file(tmp_path,monkeypatch):
    import ati_shared_sdk.common.market_data.local_files as files
    write_native_bars(tmp_path,"SPY","1m",[bar()],SOURCE)
    file=next(tmp_path.rglob("*.parquet"));before=file.read_bytes()
    monkeypatch.setattr(files.os,"replace",Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError):write_native_bars(tmp_path,"SPY","1m",[bar(close=4)],SOURCE)
    assert file.read_bytes()==before and not list(file.parent.glob(".ati-download-*"))

def test_symlink_not_read_or_written(tmp_path):
    outside=tmp_path/"outside";outside.mkdir();root=tmp_path/"data";root.mkdir()
    (root/"bar_1m").symlink_to(outside,target_is_directory=True)
    assert local_bar_coverage(root)==[]
    with pytest.raises(ValueError):write_native_bars(root,"SPY","1m",[bar()],SOURCE)
    assert list(outside.iterdir())==[]

def test_bounds_not_filename_and_weekends_preserved(tmp_path):
    saturday=datetime(2025,1,4,15,tzinfo=UTC)
    write_native_bars(tmp_path,"SPY","1m",[bar(saturday)],SOURCE)
    row=local_bar_coverage(tmp_path)[0]
    assert row["start"]==row["end"]==saturday.isoformat()

@pytest.mark.parametrize("value",[float("nan"),float("inf"),-1])
def test_invalid_volume(tmp_path,value):
    row=bar();row["volume"]=value
    with pytest.raises(ValueError):write_native_bars(tmp_path,"SPY","1m",[row],SOURCE)

def test_plan_no_network_no_files(tmp_path,monkeypatch):
    monkeypatch.setattr(cli,"alpaca_rows",Mock(side_effect=AssertionError("network")))
    assert cli.run(args(tmp_path),output=lambda _:None)==0
    assert list(tmp_path.iterdir())==[]

def test_alpaca_pagination_range_and_key_headers(monkeypatch):
    monkeypatch.setenv("APCA_API_KEY_ID","secret-id");monkeypatch.setenv("APCA_API_SECRET_KEY","secret-key")
    def response(t,token):return SimpleNamespace(status_code=200,json=lambda:{"bars":{"SPY":[{"t":t.isoformat(),"o":2,"h":5,"l":1,"c":3,"v":8}]},"next_page_token":token})
    client=Mock();client.get.side_effect=[response(T,"page2"),response(T+timedelta(minutes=1),None)]
    rows=cli.alpaca_rows("SPY","1m",T,T+timedelta(minutes=1),"iex",client=client)
    assert len(rows)==1 and len(client.get.call_args_list)==2
    assert client.get.call_args_list[1].kwargs["params"]["page_token"]=="page2"
    assert "secret" not in client.get.call_args_list[0].args[0]

def test_databento_declined_or_overquote_never_download(tmp_path,monkeypatch):
    monkeypatch.setenv("DATABENTO_API_KEY","secret")
    fake=Mock();fake.metadata.get_cost.return_value=4
    monkeypatch.setitem(sys.modules,"databento",SimpleNamespace(Historical=lambda:fake))
    a=args(tmp_path,"--execute","--provider","databento","--dataset","GLBX.MDP3","--max-cost","1","--confirm-cost")
    with pytest.raises(ValueError,match="exceeds"):cli.run(a,output=lambda _:None)
    fake.timeseries.get_range.assert_not_called()
    a.max_cost=5;a.confirm_cost=False
    monkeypatch.setattr(sys.stdin,"isatty",lambda:False)
    with pytest.raises(ValueError,match="not_confirmed"):cli.run(a,output=lambda _:None)
    fake.timeseries.get_range.assert_not_called()

def test_pair_failure_does_not_stop_others_or_leak_provider_secret(tmp_path,monkeypatch):
    outputs=[]
    def fetch(symbol,*a):
        if symbol=="BAD":raise RuntimeError("Authorization: secret")
        return [bar()]
    monkeypatch.setattr(cli,"alpaca_rows",fetch)
    a=args(tmp_path,"--execute","--symbols","BAD,SPY")
    assert cli.run(a,output=outputs.append)==1
    assert "secret" not in "".join(outputs) and local_bar_coverage(tmp_path)[0]["symbol"]=="SPY"

def test_ib_explicit_contract_readonly_no_account_fetch(tmp_path,monkeypatch):
    from unittest.mock import AsyncMock
    import ib_async
    f=tmp_path/"contracts.json";f.write_text(json.dumps({"SPY":{"conId":123,"exchange":"SMART"}}))
    ib=Mock();ib.client.connectAsync=AsyncMock();ib.qualifyContractsAsync=AsyncMock(side_effect=lambda c:[c]);ib.reqHistoricalDataAsync=AsyncMock(return_value=[SimpleNamespace(date=T,open=2,high=5,low=1,close=3,volume=8)])
    monkeypatch.setattr(ib_async,"IB",lambda:ib)
    a=args(tmp_path,"--ib-contracts",str(f))
    rows,source=asyncio.run(cli.ib_rows("SPY","1m",T,T+timedelta(hours=1),a))
    assert len(rows)==1 and source["conId"]==123
    assert ib.client.connectAsync.call_args.kwargs["clientId"]==83
    ib.connectAsync.assert_not_called();ib.reqPositions.assert_not_called()
    ib.placeOrder.assert_not_called();ib.reqOpenOrders.assert_not_called();ib.disconnect.assert_called_once()

def test_ib_download_preserves_cross_midnight_bars_and_rerun_deduplicates(tmp_path, monkeypatch):
    from unittest.mock import AsyncMock
    from zoneinfo import ZoneInfo
    import ib_async
    from ati_shared_sdk.common.market_data.storage import HistoricalDataProvider

    ny = ZoneInfo("America/New_York")
    start = datetime(2026, 12, 6, 20, tzinfo=ny).astimezone(UTC)
    end = datetime(2026, 12, 7, 21, tzinfo=ny).astimezone(UTC)
    page_boundary = end - timedelta(days=1)
    actual_bars = [page_boundary, datetime(2026, 12, 7, 0, tzinfo=ny).astimezone(UTC),
                   datetime(2026, 12, 7, 3, 54, tzinfo=ny).astimezone(UTC),
                   datetime(2026, 12, 7, 4, tzinfo=ny).astimezone(UTC),
                   datetime(2026, 12, 7, 19, 59, tzinfo=ny).astimezone(UTC)]
    response = [SimpleNamespace(date=timestamp, open=2, high=5, low=1, close=3, volume=8)
                for timestamp in [start - timedelta(minutes=1), *actual_bars, end]]
    mapping = tmp_path / "contracts.json"
    mapping.write_text(json.dumps({"SPY": {"conId": 123, "exchange": "SMART"}}))
    ib = Mock()
    ib.client.connectAsync = AsyncMock()
    ib.qualifyContractsAsync = AsyncMock(side_effect=lambda contract: [contract])
    ib.reqHistoricalDataAsync = AsyncMock(return_value=response)
    monkeypatch.setattr(ib_async, "IB", lambda: ib)
    monkeypatch.setattr(cli.asyncio, "sleep", AsyncMock())
    params = args(tmp_path, "--provider", "ib", "--ib-contracts", str(mapping), "--execute",
                  "--start", start.isoformat(), "--end", end.isoformat())

    assert cli.run(params, output=lambda _: None) == 0
    assert cli.run(params, output=lambda _: None) == 0
    requests = [call.kwargs for call in ib.reqHistoricalDataAsync.await_args_list]
    assert [request["endDateTime"] for request in requests] == [end, page_boundary] * 2
    assert [request["durationStr"] for request in requests] == ["86400 S", "3600 S"] * 2
    assert all(request["useRTH"] is False and request["formatDate"] == 2 for request in requests)
    stored = asyncio.run(HistoricalDataProvider(tmp_path).fetch_bars("SPY", "1m", start=start, end=end))
    assert [row["timestamp"] for row in stored] == actual_bars


@pytest.mark.parametrize("fault,expected", [(TimeoutError(), "IB_historical_request_timeout"),
                                            (None, "IB_historical_request_error_162")])
def test_ib_incomplete_download_preserves_existing_data(tmp_path, monkeypatch, fault, expected):
    from unittest.mock import AsyncMock
    import ib_async
    from ib_async.wrapper import RequestError

    existing_source = {"provider": "ib", "symbol": "SPY", "timeframe": "1m", "conId": 123, "exchange": "SMART"}
    write_native_bars(tmp_path, "SPY", "1m", [bar()], existing_source)
    parquet = next(tmp_path.rglob("*.parquet"))
    original = parquet.read_bytes()
    mapping = tmp_path / "contracts.json"
    mapping.write_text(json.dumps({"SPY": {"conId": 123, "exchange": "SMART"}}))
    ib = Mock()
    ib.client.connectAsync = AsyncMock()
    ib.qualifyContractsAsync = AsyncMock(side_effect=lambda contract: [contract])
    ib.reqHistoricalDataAsync = AsyncMock(side_effect=fault if fault is not None else
        RequestError(1, 162, "No market data permissions"))
    monkeypatch.setattr(ib_async, "IB", lambda: ib)
    outputs = []
    params = args(tmp_path, "--provider", "ib", "--ib-contracts", str(mapping), "--execute")
    assert cli.run(params, output=outputs.append) == 1
    assert json.loads(outputs[-1])["code"] == expected
    assert parquet.read_bytes() == original
    ib.disconnect.assert_called_once()


def test_fixed_assets():
    from ati_shared_sdk.common.market_data.local_download_help import download_asset
    for filename in ["download_ib.py","download_alpaca.py","download_databento.py","README.zh.md","README.en.md"]:
        assert download_asset(filename)[0]
    with pytest.raises(KeyError):download_asset("../../.env")


def test_unreadable_partition_not_empty_success(tmp_path,monkeypatch):
    import ati_shared_sdk.common.market_data.local_files as files
    (tmp_path/'bar_1m'/'SPY').mkdir(parents=True)
    def denied_walk(path, **kwargs):
        kwargs['onerror'](PermissionError('fixture denied'))
        return iter(())
    monkeypatch.setattr(files.os,'walk',denied_walk)
    with pytest.raises(PermissionError):local_bar_coverage(tmp_path)


def test_ib_qualification_cannot_mutate_frozen_contract_identity(tmp_path):
    from unittest.mock import AsyncMock
    f=tmp_path/'contracts.json';f.write_text(json.dumps({'SPY':{'conId':123,'exchange':'SMART'}}))
    ib=Mock()
    async def mutate(contract):
        contract.conId=999
        return [contract]
    ib.qualifyContractsAsync=AsyncMock(side_effect=mutate)
    a=args(tmp_path,'--ib-contracts',str(f))
    with pytest.raises(ValueError,match='not_uniquely_qualified'):
        asyncio.run(cli.ib_rows('SPY','1m',T,T+timedelta(hours=1),a,ib=ib))
    ib.reqHistoricalDataAsync.assert_not_called()
