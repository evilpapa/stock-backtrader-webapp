#!/usr/bin/env bash
# Linux only. Stage public sources and a synthetic reference in a new directory.
set -euo pipefail
cd "$(dirname "$0")/../../.."
umask 077
out=${1:?new absolute path}
[[ $out = /* ]]
mkdir -- "$out"
mkdir "$out/app"
cp --parents \
    src/{__init__,atomic_file,backtest_ohlcv,broker_contracts,execution_targets,monitor_summary,strategy_catalog,strategy_evaluation}.py \
    src/datahub/{__init__,account_assets,auction_tick_repository,bootstrap,clock_sync,config,duckdb_frames,exceptions,factory,holding_risk,mock,models,normalizer,provider,realtime,resource_lifecycle,retry,router,service,storage,ticker}.py \
    src/datahub/providers/{__init__,local_cache,qmt_bridge,qmt_trading,tushare,xtquant}.py \
    src/trading/{__init__,allocation,deployment,execution,market,models,nav,operations,ownership,paper,portfolio,risk,strategies}.py \
    src/utils/{__init__,attack_husky_live,backtest_common,commission,datahub_client,datahub_universe,free_cash_flow_data,industry_history,logs,micro_cap_data,processing,schemas,small_cap_backtest,small_cap_fundamentals,small_cap_live,small_cap_panel}.py \
    src/risk/{__init__,config,manager,mixin,report}.py \
    src/strategy/{__init__,_analyzer,_base,_equal_weight,_just_buy_hold,_performance,_weights,cycle_agnostic,cycle_agnostic_core,etf_momentum,free_cash_flow,leading_rotation,ma,macross,micro_cap_timing_plus,mysterious_spiral,rotation_base,sector_rotation,small_cap,turtle_trading}.py \
    scripts/{__init__,trading_preflight,trading_watch}.py deploy/trading/instances.example.toml \
    deploy/trading/docker/{strategy_drill,synthetic_market,kiri_service,watch_loop,record_alert,bridge_drill}.py \
    deploy/trading/docker/kiri.sh "$out/app"
sed -i -E 's/^DEFAULT_SIM_ACCOUNT_ID = "[0-9]+"$/DEFAULT_SIM_ACCOUNT_ID = "synthetic"/' "$out/app/src/utils/small_cap_live.py"
grep -qx 'DEFAULT_SIM_ACCOUNT_ID = "synthetic"' "$out/app/src/utils/small_cap_live.py"
chmod 700 "$out/app/deploy/trading/docker/record_alert.py"
python="$PWD/.venv/bin/python"
(
    cd "$out/app"
    OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1 "$python" -E -B -c 'from deploy.trading.docker.kiri_service import Path, reference; reference(Path.cwd())'
    find . -type f -print0 | sort -z | xargs -0 sha256sum > ../files.sha256
    tar -czf ../app.tar.gz .
)
(cd "$out" && sha256sum app.tar.gz > app.sha256)
