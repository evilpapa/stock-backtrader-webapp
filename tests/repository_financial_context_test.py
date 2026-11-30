import json
from contextlib import closing
from dataclasses import replace

import pandas as pd
import pytest

from src.datahub.bootstrap import create_repository_service
from src.datahub.duckdb_frames import read_frame, write_frame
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


def _frame(value):
    return pd.DataFrame({
        "symbol": ["000001.SZ"],
        "end_date": ["2023-12-31"],
        "ann_date": ["2024-03-30"],
        "report_type": ["1"],
        "revenue": [value],
    })


def _save(repository, request, frame, *, source="mock"):
    before = frame.copy(deep=True)
    repository.save(DataResult(frame, source, DataKind.FINANCIAL), request)
    pd.testing.assert_frame_equal(frame, before)


def _write_legacy(repository, frame):
    request = _request(table="income", report_type="1")
    if isinstance(repository, DuckDBRepository):
        path = repository.root / "financial" / "mock" / "symbol=000001_SZ" / "data.duckdb"
        write_frame(path, frame, metadata={"source": "mock", "request": request.cache_key("mock")})
        return
    for position, row in enumerate(frame.to_dict(orient="records")):
        repository.connection.execute(
            "INSERT INTO data_records VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (f"legacy-{position}", "financial", "mock", row["symbol"], row["end_date"], "legacy-version",
             json.dumps(row), request.cache_key("mock"), 0),
        )
    repository.connection.commit()


@pytest.mark.parametrize("left,right", [
    ({"table": "income", "report_type": "1"}, {"table": "cashflow", "report_type": "1"}),
    ({"table": "Income", "report_type": "report_time"}, {"table": "Income", "report_type": "announce_time"}),
    ({"table": "income", "report_type": "1"}, {"table": "income", "report_type": "2"}),
    ({"table": "income"}, {"table": "income", "report_type": "1"}),
    ({}, {"table": "income"}),
    ({"table": "Income"}, {"table": "income"}),
])
@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("labeled", [False, True])
def test_financial_request_variants_survive_colliding_writes(repository, left, right, reverse_order, labeled):
    records = [(_request(**left), 1), (_request(**right), 2)]
    for request, value in reversed(records) if reverse_order else records:
        frame = _frame(value)
        if labeled:
            frame["table"] = request.table or "income"
        else:
            frame = frame.drop(columns="report_type")
        frame.attrs["data_version"] = f"version-{value}"
        _save(repository, request, frame)

    for request, value in records:
        result = repository.query(DataKind.FINANCIAL, request, source="mock")
        assert result is not None
        assert result.data["revenue"].tolist() == [value]
        assert result.metadata["data_version"] == f"version-{value}"
        assert not any(str(column).startswith("__") for column in result.data)
        if labeled:
            assert result.data["report_type"].tolist() == ["1"]
        else:
            assert result.data.columns.tolist() == ["symbol", "end_date", "ann_date", "revenue"]


def test_same_request_preserves_distinct_public_financial_row_identities(repository):
    frame = pd.concat([_frame(1), _frame(2), _frame(3)], ignore_index=True)
    frame["table"] = ["income", "income", "cashflow"]
    frame["report_type"] = ["1", "2", "1"]
    request = _request()
    _save(repository, request, frame)
    _save(repository, request, frame)

    result = repository.query(DataKind.FINANCIAL, request)

    assert result is not None
    assert sorted(result.data["revenue"]) == [1, 2, 3]


def test_financial_service_persists_identical_payloads_in_distinct_contexts(repository):
    provider = MockProvider("mock", {DataKind.FINANCIAL: _frame(1)})
    service = MarketDataService(
        DataRouter({"mock": provider}, {DataKind.FINANCIAL: {"providers": ("mock",)}}),
        repository=repository,
    )
    requests = [_request(table="income"), _request(table="cashflow")]
    versions = [service.get_financial(request, persist=True).attrs["data_version"] for request in requests]

    assert versions[0] != versions[1]
    for request, version in zip(requests, versions, strict=True):
        cached = service.get_cached(DataKind.FINANCIAL, request)
        assert cached is not None
        assert cached["revenue"].tolist() == [1]
        assert cached.attrs["data_version"] == version
        assert cached.attrs["data_kind"] == DataKind.FINANCIAL.value


def test_financial_context_reuses_wide_history_with_symbol_date_and_cutoff_subsets(repository):
    request = DataRequest(
        symbols=("000001.SZ", "000002.SZ"), table="income", report_type="1",
        start="2023-01-01", end="2023-12-31",
    )
    frame = pd.concat([_frame(value) for value in (1, 2, 3, 4)], ignore_index=True)
    frame["end_date"] = ["2023-09-30", "2023-12-31", "2023-12-31", "2023-12-31"]
    frame.loc[2, "symbol"] = "000002.SZ"
    frame.loc[3, "ann_date"] = "2024-04-02"
    _save(repository, request, frame)
    _save(repository, replace(request, table="cashflow"), frame.assign(revenue=99))
    narrower = replace(
        request, symbols=("000001.SZ",), start="2023-12-01", as_of="2024-04-01", fields=("revenue",),
    )

    result = repository.query(DataKind.FINANCIAL, narrower)

    assert result is not None
    assert result.data["revenue"].tolist() == [2]
    assert repository.query(DataKind.FINANCIAL, replace(narrower, table="balancesheet")) is None
    assert repository.query(DataKind.FINANCIAL, replace(narrower, report_type="2")) is None
    assert repository.query(DataKind.FINANCIAL, replace(narrower, table=None, report_type=None)) is None


def test_financial_context_selects_provenance_only_after_matching(repository):
    _save(repository, _request(table="cashflow"), _frame(1), source="aaa")
    frame = _frame(2)
    frame.attrs["data_version"] = "visible-version"
    _save(repository, _request(table="income"), frame, source="zzz")

    result = repository.query(DataKind.FINANCIAL, _request(table="income"))

    assert result is not None
    assert result.data["revenue"].tolist() == [2]
    assert result.source == "zzz"
    assert result.metadata["data_version"] == "visible-version"


def test_context_filter_precedes_parsing_other_financial_dates(repository):
    request = _request(table="income")
    _save(repository, request, _frame(1))
    _save(repository, replace(request, table="cashflow"), _frame(2).assign(
        end_date="not-a-date", ann_date="2024-03-30T00:00:00Z",
    ))

    result = repository.query(
        DataKind.FINANCIAL, replace(request, start="2023-12-01", end="2023-12-31", as_of="2024-04-01"),
    )

    assert result is not None
    assert result.data["revenue"].tolist() == [1]


def test_other_financial_context_cannot_change_result_columns_or_dtypes(repository):
    request = _request(table="income")
    frame = _frame(123)
    _save(repository, request, frame)
    initial = repository.query(DataKind.FINANCIAL, request)
    assert initial is not None

    _save(repository, replace(request, table="cashflow"), _frame("other").assign(net_cash=30))
    current = repository.query(DataKind.FINANCIAL, request)

    assert current is not None
    pd.testing.assert_frame_equal(current.data, initial.data)


@pytest.mark.parametrize("labeled", [False, True])
def test_legacy_financial_rows_without_request_context_are_not_inferred(repository, labeled):
    frame = _frame(1)
    if labeled:
        frame["table"] = "income"
    _write_legacy(repository, frame)

    for request in (_request(), _request(table="income"), _request(table="income", report_type="1")):
        assert repository.query(DataKind.FINANCIAL, request) is None

    if isinstance(repository, DuckDBRepository):
        stored = read_frame(repository.root / "financial" / "mock" / "symbol=000001_SZ" / "data.duckdb")
        pd.testing.assert_frame_equal(stored, frame)
    else:
        assert repository.connection.execute("SELECT count(*) FROM data_records").fetchone()[0] == 1


def test_new_financial_context_does_not_inherit_legacy_partition_request_hash(repository):
    legacy = _frame(1).assign(table="income")
    _write_legacy(repository, legacy)
    request = _request(table="cashflow", report_type="2")
    _save(repository, request, _frame(2))

    result = repository.query(DataKind.FINANCIAL, request)

    assert result is not None
    assert result.data["revenue"].tolist() == [2]
    assert repository.query(DataKind.FINANCIAL, _request(table="income", report_type="1")) is None
    assert repository.query(DataKind.FINANCIAL, _request()) is None
    if isinstance(repository, DuckDBRepository):
        stored = read_frame(repository.root / "financial" / "mock" / "symbol=000001_SZ" / "data.duckdb")
        pd.testing.assert_frame_equal(stored, legacy)
    else:
        payload, = repository.connection.execute(
            "SELECT payload FROM data_records WHERE data_kind = ?", (DataKind.FINANCIAL.value,),
        ).fetchone()
        assert json.loads(payload) == legacy.to_dict(orient="records")[0]


def test_financial_context_survives_reopening_and_repository_service_roundtrip(repository):
    request = _request(table="Income", report_type="announce_time")
    _save(repository, request, _frame(1))
    _save(repository, replace(request, report_type="report_time"), _frame(2))
    path = repository.root if isinstance(repository, DuckDBRepository) else repository.path
    with closing(create_repository_service(type(repository)(path))) as service:
        result = service.get_cached(DataKind.FINANCIAL, request, source="mock")
        assert result is not None
        assert result["revenue"].tolist() == [1]
        service.repository.save(DataResult(result, "mock", DataKind.FINANCIAL), request)
        again = service.get_cached(DataKind.FINANCIAL, request, source="mock")
        assert again is not None
        assert again["revenue"].tolist() == [1]


def test_financial_context_does_not_restrict_raw_extensions(repository):
    frame = _frame(1)
    repository.save(DataResult(frame, "mock", DataKind.INDEX_DAILY), _request(table="income", report_type="1"))

    result = repository.query(DataKind.INDEX_DAILY, _request(table="cashflow", report_type="2"))

    assert result is not None
    assert result.data["revenue"].tolist() == [1]
