"""Offline production rehearsal invariants. All bridge responses are synthetic."""
import json
from types import SimpleNamespace
import tomllib

import pytest
from pydantic import ValidationError

from deploy.trading.docker import drill_observer, trial_control as ctl
from scripts import trading_trial as trial
from src.datahub.exceptions import DataValidationError, ProviderPermissionError
from src.datahub.providers import qmt_bridge as bridge
from src.datahub.providers.qmt_fixture import FixtureWire


@pytest.fixture
def config():
    return trial.Trial.model_validate(tomllib.loads((trial.TRADING / 'live-trial.toml').read_text()))


def test_two_shadow_plans_without_live_bindings(config, monkeypatch):
    monkeypatch.setattr(bridge, '_connect', lambda _: pytest.fail('network'))
    report = trial.run(config)
    assert report['source'] == 'synthetic' and not report['authorized_for_trading']
    assert not report['dispatch'] and not report['cancel'] and not report['scheduled']
    assert report['live_capital'] is None and set(report['modes'].values()) == {'shadow'}
    assert {k: r['plans'] for k, r in report['plans'].items()} == {'small': 14, 'husky': 5}
    assert report['bridge']['fixture_methods'] == ['ping', 'query_stock_asset', 'query_stock_positions',
                                                    'query_stock_orders']


@pytest.mark.parametrize('feature', ['small', 'husky'])
def test_selection_does_not_run_other_strategies_or_bridge(config, monkeypatch, feature):
    monkeypatch.setattr(trial, 'bridge_check', lambda *_: pytest.fail('unexpected probe'))
    report = trial.run(config, [feature])
    assert list(report['plans']) == [feature]
    assert sorted(report['modes'].values()) == ['disabled', 'shadow']


def test_disabled_and_unknown_choices(config, monkeypatch):
    monkeypatch.setattr(bridge, '_connect', lambda _: pytest.fail('network'))
    empty = trial.Trial.model_validate({**config.model_dump(), **dict.fromkeys(trial.FEATURES, False)})
    assert not trial.run(empty)['plans']
    with pytest.raises(ValueError):
        trial.run(empty, ['small'])
    with pytest.raises(ValueError):
        trial.run(config, ['snapshot'])
    with pytest.raises(ValidationError):
        trial.Trial.model_validate({**config.model_dump(), 'enable_orders': True})
    with pytest.raises(ValidationError):
        trial.Trial.model_validate({**config.model_dump(), 'identity': 'true'})
    assert trial.run(config, ['identity'])['bridge']['fixture_methods'] == ['ping']


def profile(**overrides):
    data = dict(environment='live', account_alias='production-main', channel='live-vk',
                qmt_host='192.168.0.200', valkey_port=6380, valkey_db=5,
                account_id='synthetic', username='only-fixture', password='nonsecret')
    return bridge.BridgeProfile.model_validate({**data, **overrides})


@pytest.mark.parametrize('change', [dict(environment='sim'), dict(qmt_host='192.168.0.100'),
                                    dict(channel='sim-vk'), dict(valkey_port=6379), dict(valkey_db=0)])
def test_refuse_shared_or_misbound_routes_before_io(monkeypatch, change):
    monkeypatch.setattr(bridge, '_connect', lambda _: pytest.fail('network'))
    with pytest.raises(ProviderPermissionError):
        bridge.production_probe(profile(**change))


@pytest.mark.parametrize('failure', ['write', 'matcher', 'wrong_id', 'no_identity', 'bad_cash'])
def test_bridge_mismatch_no_fallback(monkeypatch, failure):
    class BadWire(FixtureWire):
        def get(self, key):
            value = json.loads(super().get(key))
            if failure == 'write':
                value['data']['allow_order_methods'] = True
            elif failure == 'matcher':
                value['data']['sim_enabled'] = True
            elif failure == 'wrong_id':
                value['account_id'] = 'wrong'
            elif failure == 'no_identity':
                value.pop('bridge_identity')
            elif value['method'] == 'query_stock_asset':
                value['data']['cash'] = float('nan')
            return json.dumps(value)
    wire = BadWire()
    monkeypatch.setattr(bridge, '_connect', lambda _: wire)
    with pytest.raises((ProviderPermissionError, DataValidationError)):
        bridge.production_probe(profile(), snapshot=True)
    if failure != 'bad_cash':
        assert wire.calls == ['ping']


def test_readonly_requires_separate_confirmation_and_private_file(tmp_path, monkeypatch, config):
    p = tmp_path / 'profile.toml'
    fields = dict(**profile().model_dump(), account_id='synthetic', username='only-fixture', password='nonsecret')
    p.write_text(''.join(f'{k}={json.dumps(v)}\n' for k, v in fields.items()))
    p.chmod(0o644)
    wire = FixtureWire()
    monkeypatch.setattr(bridge, '_connect', lambda _: wire)
    opts = dict(private=p, confirm='production-main')
    with pytest.raises(ValueError):
        trial.run(config, ['identity'], **opts)
    p.chmod(0o600)
    with pytest.raises(ValueError):
        trial.run(config, ['identity'], private=p)
    with pytest.raises(ValueError):
        trial.run(config, ['identity', 'small'], **opts)
    assert wire.calls == []
    report = trial.run(config, ['identity', 'snapshot'], **opts)
    assert report['source'] == 'readonly' and not report['plans']
    assert 'nonsecret' not in str(report) and 'only-fixture' not in str(report)
    assert wire.calls == ['ping', 'query_stock_asset', 'query_stock_positions', 'query_stock_orders']


def test_saved_switches_and_failure_are_atomic(tmp_path, monkeypatch):
    monkeypatch.setattr(ctl, 'BASE', tmp_path)
    monkeypatch.setattr(ctl, 'trial', lambda options: list(options))
    assert ctl.handle('save', ['small'])['saved'] == ['small']
    assert ctl.handle('run', None)['result'] == ['small']
    with pytest.raises(ValueError):
        ctl.handle('run', ['husky'])
    with pytest.raises(ValueError):
        ctl.handle('save', ['snapshot'])
    monkeypatch.setattr(ctl, 'trial', lambda _: (_ for _ in ()).throw(RuntimeError('unavailable')))
    with pytest.raises(RuntimeError):
        ctl.handle('save', ['husky'])
    assert ctl.handle('status', None)['saved'] == ['small']
    ctl.handle('off', None)
    assert ctl.handle('run', None)['result'] is None
    with pytest.raises(ValueError):
        ctl.handle('run', ['small'])


def test_checklist_cancel_and_selection(monkeypatch):
    for code, response, expected in [(0, 'identity\nsmall\n', ['identity', 'small']), (1, '', None), (0, '', [])]:
        monkeypatch.setattr(ctl.subprocess, 'run', lambda *_a, **_kw: SimpleNamespace(
            returncode=code, stdout=response, check_returncode=lambda: None))
        assert ctl.choose([]) == expected


@pytest.mark.parametrize('host', ['mac', 'local'])
def test_windows_observer_binds_lan(monkeypatch, host):
    def connect(address, *, timeout, source_address):
        assert address == (drill_observer.HOSTS[host], 19443)
        assert timeout == 4 and source_address == ('192.168.0.100', 0)
        raise TimeoutError
    monkeypatch.setattr(drill_observer.socket, 'create_connection', connect)
    with pytest.raises(TimeoutError):
        drill_observer.fetch(None, None, host)
