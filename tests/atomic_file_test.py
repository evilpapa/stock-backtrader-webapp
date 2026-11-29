import pytest

from src.atomic_file import atomic_file


def test_output_replaces_the_destination_only_after_success(tmp_path):
    path = tmp_path / "output" / "daily.csv"
    with atomic_file(path) as staged:
        staged.write_bytes(b"first")
        assert not path.exists()

    with pytest.raises(RuntimeError), atomic_file(path) as staged:
        staged.write_bytes(b"incomplete")
        raise RuntimeError("writer failed")
    assert path.read_bytes() == b"first"

    with atomic_file(path) as staged:
        staged.write_bytes(b"second")
        assert path.read_bytes() == b"first"
    assert path.read_bytes() == b"second"
    assert list(path.parent.iterdir()) == [path]


def test_first_publisher_wins_when_replacement_is_disabled(tmp_path):
    path = tmp_path / "daily.duckdb"
    with atomic_file(path, replace=False) as later_writer:
        later_writer.write_bytes(b"later")
        with atomic_file(path, replace=False) as first_writer:
            first_writer.write_bytes(b"first")
    assert path.read_bytes() == b"first"
    assert list(tmp_path.iterdir()) == [path]
