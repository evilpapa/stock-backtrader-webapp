"""Synthetic annual extension checks. No network or broker."""

import json
import shlex
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from deploy.trading.windows import build_inputs
from scripts import attack_husky_daily as daily
from scripts import attack_husky_m2_rollover as annual
from scripts import attack_husky_milestone_2 as m2
from scripts import attack_husky_rollover as base
from src.utils import attack_husky_live as live


@pytest.fixture
def bundles(tmp_path, monkeypatch):
    shared = tmp_path / live.MILESTONE_1_STRATEGY_ID
    root = tmp_path / live.MILESTONE_2_STRATEGY_ID
    monkeypatch.setattr(live, "PAPER_STATE_DIR", shared)
    monkeypatch.setattr(m2, "ROOT", root)
    dates = pd.date_range("2026-01-01", "2027-12-31")
    client = Mock()
    client.query.return_value = pd.DataFrame(
        {"trade_date": dates, "is_open": ((dates.weekday < 5) & (dates != "2027-01-01")).astype(int)}
    )

    def stats(name):
        return {
            "rows": 1,
            "last_signal": base.LAST_LABEL if name in ("sell10", "jump") else "2026-12-30",
            "last_label": base.LAST_LABEL,
        }

    def fake_build(directory, *_):
        for name, path in base.model_paths(directory).items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(name)
        info = {
            "version": base.VERSION,
            "year": base.YEAR,
            "preview": False,
            "first": base.FIRST_SESSION,
            "last": base.LAST_SESSION,
            "through": base.LAST_LABEL,
            "year_end": base.LAST_LABEL,
            "training": {k: stats(k) for k in base.FAMILIES},
            "seed": 42,
            "lightgbm": base.lgb.__version__,
            "models": {k: base.file_sha256(p) for k, p in base.model_paths(directory).items()},
        }
        (directory / "manifest.json").write_text(json.dumps(info))

    def fake_fit(directory, name, _):
        for key, path in annual.paths(directory).items():
            path.write_text(key)
        return stats(name)

    monkeypatch.setattr(base, "build", fake_build)
    base.train(shared, client, base.LAST_LABEL)
    monkeypatch.setattr(annual, "samples", lambda *_: [(k, None) for k in annual.FAMILIES])
    monkeypatch.setattr(annual, "fit", fake_fit)
    monkeypatch.setattr(
        base, "validate_models", lambda *_, files: {k: base.file_sha256(p) for k, p in files.items()}
    )
    monkeypatch.setattr(base.lgb, "Booster", lambda model_file: model_file)
    monkeypatch.setattr(live, "load_frozen_models", lambda **kwargs: {})
    # The 2026 archive is deliberately unavailable in this isolated filesystem.
    original = m2.load_models
    monkeypatch.setattr(m2, "load_models", lambda day, keys: {} if day == m2.START else original(day, keys))
    return client, root, shared


@pytest.mark.parametrize(
    ("unit", "variant"),
    [("attack-husky", "milestone-1"), ("attack-husky-m2", "milestone-2")],
)
def test_scheduled_auction_uses_retrained_models_in_2027(bundles, monkeypatch, unit, variant):
    client, root, shared = bundles
    annual.train(client)
    monkeypatch.setattr(daily, "PAPER_STATE_DIR", shared)
    # Parse the actual timer's command without running the service or opening a broker.
    service = Path(__file__).resolve().parents[1] / "deploy/systemd" / unit / f"{unit}-auction.service"
    command = next(line for line in service.read_text().splitlines() if line.startswith("ExecStart="))
    argv = shlex.split(command)
    args = daily.parse_args(argv[argv.index("scripts.attack_husky_daily") + 1:])
    assert args.command == "auction" and args.variant == variant
    assert args.max_buy_date == "2027-12-30"
    assert args.account == live.DEFAULT_SIM_ACCOUNT_ID
    args.state_dir = shared if variant == "milestone-1" else root
    assert args.strategy == args.state_dir.name
    for day in (base.FIRST_SESSION, args.max_buy_date):
        assert daily._milestone_buy_blocked_reason(args, day) is None
    for day in (base.LAST_LABEL, base.LAST_SESSION):
        assert daily._milestone_buy_blocked_reason(args, day)

    models = daily._load_daily_models(args, base.FIRST_SESSION, daily.ENTRY_MODEL_KEYS)
    models.update(daily._load_daily_models(args, base.FIRST_SESSION, ("sell10",)))
    expected = base.model_paths(shared / "models/2027")
    if variant == "milestone-2":
        expected.update(annual.paths(root / "models/2027"))
    assert models == {key: str(path) for key, path in expected.items()}


def test_year_uses_bound_pair_and_fails_closed_on_extension_loss(bundles):
    client, root, shared = bundles
    day = base.FIRST_SESSION
    with pytest.raises(FileNotFoundError):
        m2.load_models(day, ("volume",))
    directory = annual.train(client)
    assert annual.train(client) == directory
    models = m2.load_models(day, tuple(live.MODEL_SPECS))
    assert set(models) == set(live.MODEL_SPECS) | set(m2.EXTRA)
    assert models["value"] == str(directory / "value.txt")
    assert build_inputs._resolve_m2_models(day, state_dir=root, cache_dir=root) == {
        **base.model_paths(shared / "models/2027"),
        **annual.paths(directory),
    }
    with pytest.raises(ValueError, match="entry dates"):
        m2.load_models(base.LAST_SESSION, ("volume",))
    (directory / "value.txt").write_text("corrupt")
    with pytest.raises(ValueError, match="hash"):
        m2.load_models(day, ("volume",))
    assert m2.load_models(day, ("sell10",))["sell10"] == models["sell10"]


def test_reject_rebound_shared_manifest_and_preview(bundles):
    client, root, shared = bundles
    directory = annual.train(client)
    manifest = directory / "manifest.json"
    original = manifest.read_text()
    manifest.write_text(json.dumps({**json.loads(original), "preview": True}))
    with pytest.raises(ValueError, match="vintage"):
        annual.train(client)
    manifest.write_text(original)
    base_file = shared / "models/2027/manifest.json"
    base_file.write_text(base_file.read_text() + "\n")
    with pytest.raises(ValueError, match="shared model mismatch"):
        annual.annual_paths(root, shared, base.FIRST_SESSION)


def test_interrupted_training_leaves_no_release(bundles, monkeypatch):
    client, root, _ = bundles
    monkeypatch.setattr(annual, "fit", Mock(side_effect=RuntimeError("interrupted")))
    with pytest.raises(RuntimeError, match="interrupted"):
        annual.train(client)
    assert not list((root / "models").iterdir())


def test_overlap_validated_once_and_next_session_required():
    days = pd.to_datetime(["2026-11-27", "2026-11-30", "2026-12-01", "2026-12-02"])
    rows = pd.DataFrame({"date": days[:-1], "ts_code": "000001.SZ", "end_date": days[1:], "expected": 0.001})
    prior = rows.iloc[:1]
    assert annual.append_tail(prior, rows, days, "touch").equals(rows)
    with pytest.raises(AssertionError):
        annual.append_tail(prior, rows.assign(expected=0.1), days, "touch")
    with pytest.raises(ValueError, match="signal dates"):
        annual.append_tail(prior, rows.drop(1), days, "touch")
    broken = rows.copy()
    broken.loc[1, "end_date"] = days[3]
    with pytest.raises(ValueError, match="T\\+1"):
        annual.append_tail(prior, broken, days, "touch")
    with pytest.raises(ValueError, match="Duplicate"):
        annual.append_tail(prior, pd.concat([rows, rows.tail(1)]), days, "touch")
