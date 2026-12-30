"""Build the deterministic shadow-only Windows autonomous node release on Linux."""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[3]
MODULES = {
    'src': (
        '__init__ atomic_file backtest_ohlcv broker_contracts constants execution_targets '
        'monitor_summary strategy_catalog strategy_evaluation'
    ),
    'src/datahub': (
        '__init__ auction_tick_repository bootstrap config duckdb_frames exceptions '
        'factory intraday_windows mock models normalizer provider realtime '
        'resource_lifecycle retry router service storage ticker'
    ),
    'src/datahub/providers': (
        '__init__ local_cache tushare xtquant'
    ),
    'src/risk': (
        '__init__ config manager mixin report'
    ),
    'src/strategy': (
        '__init__ _analyzer _base _equal_weight _just_buy_hold _performance _weights '
        'cycle_agnostic cycle_agnostic_core etf_momentum free_cash_flow '
        'leading_rotation ma macross micro_cap_timing_plus mysterious_spiral '
        'rotation_base sector_rotation small_cap turtle_trading'
    ),
    'src/strategy/sector_rotation_dual': (
        '__init__ allocation data dtw factors metrics strategy tushare_loader'
    ),
    'src/trading': (
        '__init__ allocation deployment execution market models nav ownership paper '
        'portfolio risk strategies'
    ),
    'src/utils': (
        '__init__ attack_husky_live auction_whole_quote backtest_common commission '
        'datahub_client datahub_universe free_cash_flow_data industry_history logs '
        'micro_cap_data processing schemas small_cap_backtest small_cap_fundamentals '
        'small_cap_live small_cap_panel'
    ),
    'scripts': (
        '__init__ attack_husky_execution attack_husky_milestone_1 attack_husky_milestone_2 '
        'attack_husky_panel prepare_attack_husky'
    ),
    'scripts/attack_husky': (
        '__init__ r01_research r02_volume r02_volume_audit r02_volume_data r02_volume_model '
        'r03_consensus r04_repair r04_repair_bars r05_sell r07_repair_review r07_ten '
        'r08_retention r10_budget r11_retention_review r12_path r13_defense r16_path_review '
        'r17_exit r19_deep r21_combine r22_audit r23_batch r23_batch_report r23_batch_review '
        'r26_intraday r29_repair r30_review r32_price r33_expand r33_universe r34_clock '
        'r34_route r35_history r35_review r35_seat r36_jump r36_quote r37_capacity r37_margin '
        'r38_clock r38_replay r40_risk r42_repair r43_value r44_exit r44_models r45_budget'
    ),
    'deploy/trading/windows': (
        'autonomous local_quotes node_inputs node_session node_watch shadow_worker shm_local '
        'node_sync rolling seed_rolling preparation annual_models auction_cache daily_source '
        'auction_probe shm_evidence'
    ),
}
DATA_FILES = ('deploy/trading/windows/sessions.json',)


def pack(path: Path) -> str:
    paths = [f'{folder}/{module}.py' for folder, names in MODULES.items() for module in names.split()]
    paths.extend(DATA_FILES)
    with zipfile.ZipFile(path, 'x') as archive:
        for name in sorted(paths):
            data = (ROOT / name).read_bytes().replace(b'\r\n', b'\n')
            if name == 'src/utils/small_cap_live.py':
                data, count = re.subn(rb'(?m)^DEFAULT_SIM_ACCOUNT_ID = "[0-9]+"$',
                                      b'DEFAULT_SIM_ACCOUNT_ID = "synthetic"', data)
                if count != 1:
                    raise ValueError('unrecognized account default')
            archive.writestr(zipfile.ZipInfo(name), data, compress_type=zipfile.ZIP_DEFLATED)
    return hashlib.sha256(path.read_bytes()).hexdigest()


if __name__ == '__main__':
    print(pack(Path(sys.argv[1])))
