# 模拟程序发布与回退

[发布工具](../../scripts/trading_release.py)要求已登记 Small Cap V5 和 Husky M1 两个钱包并安装[授权](simulation_risk.md)。首次导入前停止在途阶段。建立 `publication/` 后，受发布校验的阶段必须使用选定程序及其专用 Python 环境。

## 发布内容

账户目录下的 `publication/current` 指向 `programs/<摘要>/`，`daily` 指向 `snapshots/<摘要>/`。制品存放于各自的 `bundle/`，程序目录另有 `.venv/`。从干净导出目录组包，排除链接、隐藏目录、缓存、账本和私有配置。接收端按可信渠道提供的 SHA-256 校验排序路径与内容，在同一文件系统暂存后发布。

### 程序包

- `project/` 包含运行源码、资源、`pyproject.toml` 和 `uv.lock`。同级 `bigqmt-adapter/`、`qmt-parser/python/` 与相对依赖声明及锁文件一致。
- `instances.toml` 必须匹配主机清单。实例 `release` 标识策略版本，程序 `build` 标识运行版本。调整策略参数或预算须重新核对绑定和授权。
- `models/` 按 [MODEL_SPECS](../../src/utils/attack_husky_live.py) 的缓存路径存放 17 个冻结模型，导入时逐一加载。**[发布校验器](../../src/trading/release.py)限定 `model_year=2026` 和 `variant=milestone-1`。**
- `release.json` 填写实际提交号、当前账本结构摘要和已安装授权版本。更新授权版本须同步更新程序清单。下方哈希仅演示格式。

```json
{
  "build": "runtime-20261223-01",
  "project_commit": "1111111111111111111111111111111111111111",
  "adapter_commit": "2222222222222222222222222222222222222222",
  "parser_commit": "3333333333333333333333333333333333333333",
  "ledger_schema": "221cfa1e496d40b74d6ee4c9e144b7d54fc18c69b88f3e7127f5cca282af4d35",
  "risk_version": 1,
  "model_year": 2026,
  "variant": "milestone-1"
}
```

### 每日快照

盘前按上一交易日收盘及以前的数据构建。接收端核对交易日、信号日、带时区的截止与可用时刻，拒绝未收盘数据、未来可用时间、缺项、摘要漂移和快照倒退。

1. 小市值使用 `targets_YYYYMMDD.csv`，只含指定策略、信号日和交易日。
2. Husky 使用同一交易日的 `premarket_YYYYMMDD.duckdb` 与配套 JSON。沿用上游共享候选池的策略标识和格式 22，核对生成时点、日期、记录数和模型数。交易仍由 milestone-1 实例执行。
3. `raw/daily/YYYYMMDD.duckdb` 至少覆盖信号日，同时应覆盖所有在持批次自建仓日起需要的交易日。分区内保留 ts_code、trade_date、close，交付方负责核对区间完整性。
4. `snapshot.json` 记录数据来源、版本、日期和带时区的时点。inputs_sha256 填写程序包 digest 输出中同名值，绑定部署清单和模型。示例值不可用于实际发布。

```json
{
  "source": "synthetic",
  "version": "sample-01",
  "trade_date": "2026-12-23",
  "signal_date": "2026-12-22",
  "cutoff": "2026-12-22T15:00:00+08:00",
  "available_at": "2026-12-23T08:00:00+08:00",
  "inputs_sha256": "0000000000000000000000000000000000000000000000000000000000000000"
}
```

## 切换步骤

工作日 08:20 至 16:20 前禁止切换，盘前发布须在保护窗口开始前完成。运行阶段持共享锁，切换持独占锁。分别用 `digest` 取得核准的程序摘要 `CODE` 和快照摘要 `DATA`，预留兼容旧程序摘要 `OLD`。

```bash
release=(.venv/bin/python -m scripts.trading_release)
"${release[@]}" digest /tmp/export/code
"${release[@]}" digest /tmp/export/data
root=/tmp/quant-drill
pub="$root/sim/paper-main/publication"
account=(--root "$root" --manifest "$HOME/.config/quant/instances.toml")
"${release[@]}" install programs /tmp/export/code "${account[@]}" --sha256 "${CODE:?}"
"${release[@]}" install snapshots /tmp/export/data "${account[@]}" --sha256 "${DATA:?}"
```

在独立的临时构建副本中运行锁定安装，避免构建缓存写进已校验程序。激活前核对目标机依赖、模型预测、运行权限及实例环境。下例中临时构建目录可在构建结束后清理。

```bash
work=$(mktemp -d)
cp -R "$pub/programs/$CODE/bundle/." "$work/"
envdir="$pub/programs/$CODE/.venv"
(cd "$work/project" && UV_PROJECT_ENVIRONMENT="$envdir" uv sync --locked --no-editable --no-dev --python 3.12)
(cd "$pub/programs/$CODE/bundle/project" && "$envdir/bin/python" -B -c 'import scripts.trading_schedule, scripts.attack_husky_daily, scripts.small_cap_v5_daily')
"${release[@]}" activate "${account[@]}" --sha256 "$CODE"
"${release[@]}" publish "${account[@]}" --sha256 "$DATA"
.venv/bin/python -m scripts.trading_schedule render --release-home "$pub" --output "$work/units"
```

程序和快照分别原子切换。启动时复查程序、解释器、清单和输入。快照异常会阻断新交易，清理仍受撤单授权约束，对账可继续，Husky 跳过批次整理。程序损坏时先恢复可校验版本。

## 程序回退

先[停发](simulation_risk.md#运行控制)，核对柜台与账本，确认在途阶段已退出。

```bash
"${release[@]}" rollback "${account[@]}" --sha256 "${OLD:?}"
```

回退校验本机历史程序与现有快照、环境、清单、账本结构、钱包及授权版本的兼容性。成功只切换 `current`，失败保留原指针。核对当日批次后按[恢复流程](simulation_risk.md#运行控制)解除限制。
