import json
from contextlib import closing
from dataclasses import replace

import pandas as pd
import pytest

from src.datahub.duckdb_frames import read_frame, write_frame
from src.datahub.exceptions import StorageError
from src.datahub.mock import MockProvider
from src.datahub.models import DataKind, DataRequest, DataResult
from src.datahub.router import DataRouter
from src.datahub.service import MarketDataService
from src.datahub.storage import DuckDBRepository, SQLiteRepository


@pytest.fixture(params=["duckdb", "sqlite"])
def repository(request, tmp_path):
    factory = DuckDBRepository if request.param == "duckdb" else SQLiteRepository
    with closing(factory(tmp_path / request.param)) as resource:
        yield resource


def _request(**overrides):
    return DataRequest(symbols=("000001.SZ",), **overrides)


def _save(repository, request, value, kind=DataKind.DAILY, *, labeled=True):
    frame = pd.DataFrame({
        "symbol": ["000001.SZ"],
        "datetime": ["2024-01-02 09:35:00"],
        "close": [value],
    })
    if labeled:
        frame = frame.assign(frequency=request.frequency, adjust=request.adjust.value)
    frame.attrs["data_version"] = f"version-{value}"
    repository.save(DataResult(frame, "mock", kind), request)
    return frame


@pytest.mark.parametrize("labeled", [False, True])
@pytest.mark.parametrize("reverse_order", [False, True])
def test_adjustment_variants_survive_colliding_writes(repository, labeled, reverse_order):
    requests = [_request(adjust=adjust) for adjust in ("none", "qfq", "hfq")]
    records = list(zip(requests, [10, 20, 30], strict=True))
    for request, value in reversed(records) if reverse_order else records:
        _save(repository, request, value, labeled=labeled)

    for request, value in records:
        result = repository.query(DataKind.DAILY, request, source="mock")
        assert result is not None
        assert result.data["close"].tolist() == [value]
        assert result.metadata["data_version"] == f"version-{value}"
        assert not any(str(column).startswith("__") for column in result.data)
        if not labeled:
            assert result.data.columns.tolist() == ["symbol", "datetime", "close"]


@pytest.mark.parametrize("kind", [DataKind.MINUTE, DataKind.TICK, DataKind.REALTIME, DataKind.LEVEL2])
def test_frequency_variants_survive_colliding_writes(repository, kind):
    for frequency, value in [("1m", 10), ("5m", 20)]:
        _save(repository, _request(frequency=frequency), value, kind)

    for frequency, value in [("1m", 10), ("5m", 20)]:
        result = repository.query(kind, _request(frequency=frequency), source="mock")
        assert result is not None
        assert result.data["close"].tolist() == [value]


def test_request_context_filtering_preserves_wider_range_and_subset_reads(repository):
    request = DataRequest(
        symbols=("000001.SZ", "000002.SZ"), start="2024-01-01", end="2024-01-31",
        frequency="1m", adjust="qfq",
    )
    frame = pd.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ", "000002.SZ"],
        "datetime": ["2024-01-02", "2024-01-03", "2024-01-03"],
        "close": [10, 11, 12],
    })
    repository.save(DataResult(frame, "mock", DataKind.MINUTE), request)
    narrower = replace(request, symbols=("000001.SZ",), start="2024-01-03", end="2024-01-03")

    result = repository.query(DataKind.MINUTE, narrower, source="mock")

    assert result is not None
    assert result.data["close"].tolist() == [11]
    assert repository.query(DataKind.MINUTE, replace(narrower, frequency="5m"), source="mock") is None
    assert repository.query(DataKind.MINUTE, replace(narrower, adjust="none"), source="mock") is None


@pytest.mark.parametrize("field,value", [("frequency", "5m"), ("adjust", "qfq")])
def test_conflicting_bar_labels_fail_before_writing(repository, field, value):
    request = _request(frequency="1m")
    frame = _save(repository, request, 10, DataKind.MINUTE)
    conflicting = frame.assign(**{field: value})

    with pytest.raises(StorageError, match=field):
        repository.save(DataResult(conflicting, "mock", DataKind.MINUTE), request)

    result = repository.query(DataKind.MINUTE, request, source="mock")
    assert result is not None
    assert result.data["close"].tolist() == [10]


def test_raw_index_history_keeps_its_existing_contract(repository):
    request = _request(start="2024-01-01", end="2024-01-31")
    frame = pd.DataFrame({"ts_code": ["000001.SZ"], "trade_date": ["2024-01-02"], "close": [10]})
    repository.save(DataResult(frame, "mock", DataKind.INDEX_DAILY), request)

    result = repository.query(
        DataKind.INDEX_DAILY, replace(request, symbols=(), end="2024-01-03"), source="mock",
    )

    assert result is not None
    pd.testing.assert_frame_equal(result.data, frame, check_dtype=False, check_flags=False)


def _write_legacy(repository, frame):
    if isinstance(repository, DuckDBRepository):
        path = repository.root / "daily/mock/symbol=000001_SZ/data.duckdb"
        write_frame(path, frame.assign(__data_version="legacy"), metadata={"request": _request().cache_key("mock")})
    else:
        for position, row in enumerate(frame.to_dict(orient="records")):
            repository.connection.execute(
                "INSERT INTO data_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    str(position), "daily", "mock", "000001.SZ", row["datetime"], "legacy",
                    json.dumps(row), _request().cache_key("mock"), 0,
                ),
            )
        repository.connection.commit()


def test_legacy_normalized_rows_are_filtered_without_relabeling(repository):
    frame = pd.DataFrame({
        "symbol": ["000001.SZ", "000001.SZ"],
        "datetime": ["2024-01-02", "2024-01-03"],
        "close": [10, 20],
        "frequency": ["1d", "1d"],
        "adjust": ["none", "qfq"],
    })
    _write_legacy(repository, frame)

    for adjust, value in [("none", 10), ("qfq", 20)]:
        result = repository.query(DataKind.DAILY, _request(adjust=adjust), source="mock")
        assert result is not None
        assert result.data["close"].tolist() == [value]


def test_legacy_unknown_context_is_a_miss_and_remains_untouched(repository):
    frame = pd.DataFrame({"symbol": ["000001.SZ"], "datetime": ["2024-01-02"], "close": [10]})
    _write_legacy(repository, frame)

    for adjust in ("none", "qfq"):
        assert repository.query(DataKind.DAILY, _request(adjust=adjust), source="mock") is None

    if isinstance(repository, DuckDBRepository):
        stored = read_frame(repository.root / "daily/mock/symbol=000001_SZ/data.duckdb")
        assert stored["close"].tolist() == [10]
        assert "frequency" not in stored
    else:
        assert repository.connection.execute("SELECT count(*) FROM data_records").fetchone()[0] == 1


@pytest.mark.parametrize("labeled", [False, True])
def test_identical_saves_are_idempotent_and_do_not_mutate_inputs(repository, labeled):
    request = _request()
    original = _save(repository, request, 10, labeled=labeled)
    before = original.copy()
    repository.save(DataResult(original, "mock", DataKind.DAILY), request)

    result = repository.query(DataKind.DAILY, request, source="mock")

    assert result is not None
    assert result.data["close"].tolist() == [10]
    pd.testing.assert_frame_equal(original, before)


def test_facade_cache_reads_keep_units_and_selected_provenance(repository):
    raw = pd.DataFrame({
        "ts_code": ["000001.SZ"], "trade_date": ["20240102"],
        "open": [10], "high": [11], "low": [9], "close": [10], "vol": [3], "amount": [6],
    })
    provider = MockProvider("tushare", {DataKind.DAILY: raw})
    service = MarketDataService(
        DataRouter({"tushare": provider}, {DataKind.DAILY: {"providers": ("tushare",)}}),
        repository=repository,
    )
    first = service.get_daily(_request(adjust="none"), persist=True)
    provider.frames[DataKind.DAILY] = raw.assign(close=11)
    second = service.get_daily(_request(adjust="qfq"), persist=True)

    for adjust, expected in [("none", first), ("qfq", second)]:
        cached = service.get_cached(DataKind.DAILY, _request(adjust=adjust), source="tushare")
        assert cached is not None
        pd.testing.assert_frame_equal(
            cached.assign(datetime=cached["datetime"].map(str)),
            expected.assign(datetime=expected["datetime"].map(str)),
            check_dtype=False,
        )
        assert cached["volume"].tolist() == [300]
        assert cached.attrs["data_version"] == expected.attrs["data_version"]
    assert len(provider.calls) == 2


@pytest.mark.parametrize("reverse_order", [False, True])
def test_mixed_schemas_preserve_bare_round_trips(repository, reverse_order):
    records = [(_request(adjust="none"), 10, True), (_request(adjust="qfq"), 20, False)]
    for request, value, labeled in reversed(records) if reverse_order else records:
        _save(repository, request, value, labeled=labeled)

    for request, value, labeled in records:
        result = repository.query(DataKind.DAILY, request, source="mock")
        assert result is not None
        assert result.data["close"].tolist() == [value]
        assert ("frequency" in result.data) is labeled
        assert ("adjust" in result.data) is labeled
        repository.save(result, request)
        repeated = repository.query(DataKind.DAILY, request, source="mock")
        assert repeated is not None
        assert repeated.data["close"].tolist() == [value]


def test_same_context_mixed_schemas_return_complete_public_labels(repository):
    request = _request()
    first = _save(repository, request, 10)
    later = first.drop(columns=["frequency", "adjust"]).assign(datetime="2024-01-03")
    repository.save(DataResult(later, "mock", DataKind.DAILY), request)

    result = repository.query(DataKind.DAILY, request, source="mock")

    assert result is not None
    assert len(result.data) == 2
    assert result.data["frequency"].tolist() == ["1d", "1d"]
    assert result.data["adjust"].tolist() == ["none", "none"]
    repository.save(result, request)


@pytest.mark.parametrize("reverse_order", [False, True])
def test_other_context_timestamp_formats_do_not_affect_date_filter(repository, reverse_order):
    records = [
        (_request(adjust="none"), "2024-01-02 09:35:00", 10),
        (_request(adjust="qfq"), "2024-01-02", 20),
    ]
    for request, timestamp, value in reversed(records) if reverse_order else records:
        frame = pd.DataFrame({
            "symbol": ["000001.SZ"], "datetime": [timestamp], "close": [value],
        })
        repository.save(DataResult(frame, "mock", DataKind.DAILY), request)

    for request, timestamp, value in records:
        result = repository.query(
            DataKind.DAILY, replace(request, start="2024-01-01", end="2024-01-03"), source="mock",
        )
        assert result is not None
        assert result.data["close"].tolist() == [value]
