from contextlib import closing
from dataclasses import replace
from datetime import date
from unittest.mock import Mock

import pandas as pd
import pytest

from src.datahub.bootstrap import create_repository_service
from src.datahub.models import DataKind, DataRequest, DataResult
from src.datahub.normalizer import Normalizer
from src.datahub.storage import DuckDBRepository, SQLiteRepository


@pytest.fixture(params=["duckdb", "sqlite"])
def repository(request, tmp_path):
    factory = DuckDBRepository if request.param == "duckdb" else SQLiteRepository
    with closing(factory(tmp_path / request.param)) as resource:
        yield resource


def _request(**overrides):
    return DataRequest(symbols=("000001.SZ",), table="income", **overrides)


def _save(repository, frame, *, source="mock", version="financial-version"):
    frame.attrs["data_version"] = version
    repository.save(DataResult(frame, source, DataKind.FINANCIAL), _request())


def _financial_frame(announcements):
    return pd.DataFrame({
        "symbol": ["000001.SZ"] * len(announcements),
        "end_date": ["2023-12-31"] * len(announcements),
        "ann_date": announcements,
        "report_type": ["1"] * len(announcements),
        "revenue": list(range(1, len(announcements) + 1)),
    })


@pytest.mark.parametrize("normalized", [False, True])
@pytest.mark.parametrize("as_of", ["2024-04-01", date(2024, 4, 1), pd.Timestamp("2024-03-31 16:00:00Z")])
def test_financial_cache_excludes_future_and_keeps_inclusive_cutoff(repository, normalized, as_of):
    frame = _financial_frame(["2024-03-30", "2024-04-01", "2024-04-02"])
    if normalized:
        frame = Normalizer().normalize(DataResult(frame, "mock", DataKind.FINANCIAL), _request()).data
    _save(repository, frame)
    before = frame.copy(deep=True)

    result = repository.query(DataKind.FINANCIAL, _request(as_of=as_of), source="mock")

    assert result is not None
    assert result.data["revenue"].tolist() == [1, 2]
    assert result.metadata["data_version"] == "financial-version"
    assert not any(str(column).startswith("__") for column in result.data)
    pd.testing.assert_frame_equal(frame, before)
    unrestricted = repository.query(DataKind.FINANCIAL, _request(), source="mock")
    assert unrestricted is not None
    assert unrestricted.data["revenue"].tolist() == [1, 2, 3]


@pytest.mark.parametrize("announcements", [
    ["20240330", "2024-04-02"],
    [20240330, 20240402],
    ["2024-03-30T00:00:00+08:00", "2024-04-02T00:00:00Z"],
    ["2024-03-30", "2024-04-02T00:00:00Z"],
])
def test_financial_cache_accepts_saved_date_representations(repository, announcements):
    _save(repository, _financial_frame(announcements))

    result = repository.query(DataKind.FINANCIAL, _request(as_of="2024-04-01"))

    assert result is not None
    assert result.data["revenue"].tolist() == [1]


@pytest.mark.parametrize("missing_column", [False, True])
def test_unknown_announcement_dates_keep_existing_normalizer_policy(repository, missing_column):
    frame = _financial_frame([None, "2024-04-02"])
    if missing_column:
        frame = frame.iloc[:1].drop(columns="ann_date")
    _save(repository, frame)

    result = repository.query(DataKind.FINANCIAL, _request(as_of="2024-04-01"))

    assert result is not None
    assert result.data["revenue"].tolist() == [1]
    assert ("ann_date" in result.data) == (not missing_column)


def test_financial_cutoff_does_not_redefine_actual_announcement_policy(repository):
    frame = _financial_frame(["2024-03-30", "2024-04-02"])
    frame["f_ann_date"] = ["2024-05-01", "2024-03-01"]
    _save(repository, frame)

    result = repository.query(DataKind.FINANCIAL, _request(as_of="2024-04-01"))

    assert result is not None
    assert result.data["revenue"].tolist() == [1]


def test_all_future_financial_rows_are_a_cache_miss(repository):
    _save(repository, _financial_frame(["2024-04-02"]))

    assert repository.query(DataKind.FINANCIAL, _request(as_of="2024-04-01")) is None


@pytest.mark.parametrize("normalized", [False, True])
def test_financial_cutoff_preserves_intraday_instants_and_timezone_equivalence(repository, normalized):
    frame = _financial_frame(["2024-03-31T16:00:00Z", "2024-03-31T16:00:01Z"])
    if normalized:
        frame = Normalizer().normalize(DataResult(frame, "mock", DataKind.FINANCIAL), _request()).data
    _save(repository, frame)

    result = repository.query(DataKind.FINANCIAL, _request(as_of="2024-04-01T00:00:00+08:00"))

    assert result is not None
    assert result.data["revenue"].tolist() == [1]


@pytest.mark.parametrize("announcements", [
    ["20240330", None, "2024-04-02"],
    ["2024-03-30T00:00:00+08:00", "invalid", "2024-04-02T00:00:00Z"],
    ["2024-03-30", None, "2024-04-02T00:00:00Z"],
])
def test_normalized_and_cached_financial_queries_share_visibility_policy(repository, announcements):
    frame = _financial_frame(announcements)
    request = _request(as_of="2024-04-01")
    expected = Normalizer().normalize(DataResult(frame, "mock", DataKind.FINANCIAL), request).data
    _save(repository, frame)

    result = repository.query(DataKind.FINANCIAL, request)

    assert result is not None
    assert sorted(result.data["revenue"]) == sorted(expected["revenue"]) == [1, 2]


def test_financial_cutoff_selects_provenance_after_filtering(repository):
    _save(repository, _financial_frame(["2024-04-02"]), source="future", version="future-version")
    _save(repository, _financial_frame(["2024-03-30"]).assign(revenue=2), source="visible", version="visible-version")

    result = repository.query(DataKind.FINANCIAL, _request(as_of="2024-04-01"))

    assert result is not None
    assert result.source == "visible"
    assert result.metadata["data_version"] == "visible-version"
    assert result.data["revenue"].tolist() == [2]


def test_financial_cutoff_combines_with_report_date_and_symbol_subsets(repository):
    frame = _financial_frame(["2024-03-30", "2024-04-02", "2024-03-30", "2024-03-30"])
    frame["end_date"] = ["2023-12-31", "2023-12-31", "2023-09-30", "2023-12-31"]
    frame.loc[3, "symbol"] = "000002.SZ"
    _save(repository, frame)

    result = repository.query(
        DataKind.FINANCIAL,
        _request(start="2023-12-01", end="2023-12-31", as_of="2024-04-01"),
    )

    assert result is not None
    assert result.data["revenue"].tolist() == [1]


def test_repository_service_applies_financial_cutoff_without_renormalizing(repository):
    frame = Normalizer().normalize(
        DataResult(_financial_frame(["2024-03-30", "2024-04-02"]), "mock", DataKind.FINANCIAL),
        _request(),
    ).data
    _save(repository, frame)
    service = create_repository_service(repository)
    service.normalizer = Mock()
    service.normalizer.normalize.side_effect = AssertionError("cached frames must not be renormalized")

    result = service.get_cached(DataKind.FINANCIAL, _request(as_of="2024-04-01"))

    assert result is not None
    assert result["revenue"].tolist() == [1]
    assert result.attrs["data_version"] == "financial-version"
    assert result.attrs["source"] == "mock"
    service.normalizer.normalize.assert_not_called()


def test_nonfinancial_extensions_ignore_financial_cutoff(repository):
    frame = pd.DataFrame({"symbol": ["000001.SZ"], "ann_date": ["2024-04-02"], "close": [10]})
    repository.save(DataResult(frame, "mock", DataKind.INDEX_DAILY), _request())

    result = repository.query(DataKind.INDEX_DAILY, replace(_request(), as_of="2024-04-01"))

    assert result is not None
    assert result.data["close"].tolist() == [10]
