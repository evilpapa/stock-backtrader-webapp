"""Regression checks for the frozen milestone-1 release boundary."""

import hashlib

import pytest

from scripts import attack_husky_milestone_1 as release


def test_replay_rejects_ledger_drift(tmp_path, monkeypatch):
    ledger = tmp_path / "base_nav.csv"
    ledger.write_text("nav\n1000000\n")
    expected = hashlib.sha256(release.checksums(tmp_path).encode()).hexdigest()
    monkeypatch.setattr(release, "REFERENCE", expected)
    release.check_reference(tmp_path)
    ledger.write_text("nav\n1000001\n")
    with pytest.raises(ValueError, match="frozen R23"):
        release.check_reference(tmp_path)


def test_repeat_publication_preserves_existing_release(tmp_path, monkeypatch):
    def build(folder):
        (folder / "comparison.csv").write_text("annual\n0.87\n")
        (folder / "sha256.txt").write_text(release.checksums(folder))

    dest = tmp_path / release.VERSION
    monkeypatch.setattr(release, "CACHE", tmp_path)
    monkeypatch.setattr(release, "DEST", dest)
    monkeypatch.setattr(release, "build", build)
    release.main()
    release.main()
    comparison = dest / "comparison.csv"
    comparison.write_text("edited")
    with pytest.raises(ValueError, match="Existing release differs"):
        release.main()
    assert comparison.read_text() == "edited"
    assert list(tmp_path.iterdir()) == [dest]
