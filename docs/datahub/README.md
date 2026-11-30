# DataHub 统一多数据源模块

`src.datahub` 是独立的数据访问层。策略、回测和 Streamlit 业务代码只依赖
`MarketDataService`，不直接导入 `tushare`、`xtquant` 或
`bigqmt_signal_trader`。

## 最小用法

```python
from src.datahub import DataRequest, create_service

service = create_service()
try:
    bars = service.get_daily(
        DataRequest(
            symbols=("000001.SZ", "600000.SH"),
            start="2024-01-01",
            end="2024-12-31",
            frequency="1d",
            adjust="qfq",
        ),
        persist=True,
    )
finally:
    service.close()
```

返回 DataFrame 的行情字段固定为：

`symbol, datetime, open, high, low, close, volume, amount, pre_close,
adj_factor, source, frequency, adjust`。

标准 Tick 另含 `last`、`bid`、`ask`、`bid_volume`、`ask_volume`。
盘口数组取第一档，缺失盘口保留空值，`close` 仍可由 XtQuant 的 `lastPrice` 填充。
`DataHubClient.market_bars(period="tick")` 保留同步脚本使用的列名及空 OHLC 口径。
行情同步按 `DataFrame.attrs["source"]` 写入实际响应的 Provider，备用源同样保留自身标识。
调用方若传入不含来源属性的旧格式行情，同步记录为 `unknown`。

`datetime` 带 `Asia/Shanghai` 时区，默认语义是 K 线开始时间；结果的
`DataFrame.attrs["timestamp_semantics"]` 会显式记录这个语义，
`DataFrame.attrs["data_version"]` 是由请求口径、数据源和数据内容计算的版本指纹。
标准行情及兼容 OHLCV 也通过 `DataFrame.attrs` 保留 `source`、`frequency` 和 `adjust`。
无时区的 datetime 和 `YYYYMMDDhhmmss` 字符串按上海本地时间解析；Unix epoch
按 UTC 解析后转换到上海时间。时间语义应针对具体数据源和桥接环境核验。

项目中的回测、同步和研究脚本使用的便捷入口是 `src.utils.datahub_client.DataHubClient`。
它只负责把旧脚本的 `history_ohlcv`、`market_bars` 和专用研究查询转换为
`MarketDataService` 请求；ETF/指数/资金流/热榜等扩展接口也通过 `DataKind` 路由，
不会在业务层调用 `pro.api()` 或导入第三方 SDK。

创建客户端或服务的调用方负责在操作结束时调用 `close()`。行情服务按 Repository、Provider
的顺序尝试释放全部不同的实例，之后报告首个关闭错误。
Provider 工厂和客户端在组装失败时释放已创建的资源，并保留原始构造异常。
调用方传给 `create_service()` 的 Repository 仅在服务成功返回后由服务负责释放。

微盘择时和自由现金流研究 CLI 在入口创建并关闭 `DataHubClient`。日频并发任务共用该实例，
线程池退出后才关闭客户端，查询、写入或任务执行失败时也按此顺序清理。接收现成客户端的查询函数只借用它。

自由现金流示例在官方成分缓存缺失时短期开启客户端，查询结束后关闭并发布缓存。QMT 教程
关闭自己的 DataHub 包装客户端，历史行情函数传入的客户端由调用方关闭。DuckDB/KDB-X
同步任务持有一个客户端供标的发现、合约查询和批量行情读取共用。

同花顺账本的 `fetch_live_accounts()` 管理每次查询的 HTTP 客户端、传输和 MCP 会话。
HTTPX 超时和 MCP 请求超时统一以 `TimeoutError` 报告，包括只含超时的嵌套异常组。
其他协议错误、混合失败和外部取消保持原有异常语义。页面在超时后继续展示已保存的快照。

只读取本地 Repository 时使用 `create_repository_service(repository)`，不要在业务入口拼装
空 `DataRouter`。该工厂不读取 YAML、不创建 Provider，也不调用远程路由；在调用时接管
Repository，组装失败也关闭它。成功后由调用方关闭返回的服务，例如：

```python
from contextlib import closing
from src.datahub import DataKind, DataRequest, create_repository_service
from src.datahub.local_minute_repository import LocalMinuteRepository

with closing(create_repository_service(LocalMinuteRepository("data/tick_1m_parquet"))) as service:
    bars = service.get_cached(
        DataKind.MINUTE,
        DataRequest(symbols=("000001.SZ",), start="2026-03-31", end="2026-03-31", frequency="1m", adjust="none"),
    )
```

同一任务使用多个服务时，组装阶段通过 `close_on_error()` 释放已取得的服务；运行结束通过
`close_resources()` 按原顺序尝试全部不同服务，首项关闭失败不会跳过其他资源。

例如行业轮动所需的指数日线查询为：

```python
from src.utils.datahub_client import DataHubClient

client = DataHubClient()
index_daily = client.query(
    "index_daily",
    ts_code="000300.SH",
    start_date="20240101",
    end_date="20241231",
)
```

## 路由与切换

默认 Provider 顺序统一定义在 `DataRouter.DEFAULT_POLICIES`：日线优先 Tushare，分钟/Tick/实时
优先 XtQuant；主源不可用或超时才按顺序尝试备用源。`src/datahub/config/datahub.yaml` 通过
`inherit_default_routes: true` 继承该默认路由，并仅声明生产覆盖（如 `sector_member` 仅走
`xtquant`、`sector_list`/`instrument` 关闭重试与全局 `retry.count`）。专用配置文件（如
`src/datahub/config/trading.yaml`）未开启继承时只加载其显式声明的路由。权限错误、参数错误
和数据质量错误不会被静默切换。每次尝试都记录在 `DataRouter.traces`，并包含 request_id、
provider、duration、record_count、status 和 error。

长时研究任务可以使用 `src.datahub.retry.retry_provider_query` 在路由返回
`ProviderUnavailable` 或 `DataSourceTimeout` 时等待后重发当前查询。等待间隔由任务传入。
查询耗尽重试时传播最后一次异常，权限、参数和数据校验错误立即传播。

Token 通过环境变量设置：

```bash
export TUSHARE_TOKEN=...
export QMT_PATH=/path/to/userdata_mini
```

指数择时和双轮行业 ETF 的研究入口按显式参数、`TUSHARE_TOKEN`、指定 `.env` 文件的顺序取值。
入口将凭证传给本次创建的 Provider，不写入进程环境。通用 `create_service()` 支持
`tushare_token=` 覆盖当前服务的凭证，仍从原来的配置读取 Provider 启停、路由和缓存。
`DataHubClient` 提供显式 Token 或超时时仍使用这套配置。`qmt` 模式将已列入对应路由的
XtQuant 提到首位，继续采用该路由的备用源和重试规则。

XtQuant Adapter 依次尝试 `bigqmt_signal_trader.xtquant_compat.xtdata` 和官方
`xtquant.xtdata`。桥接服务、MiniQmt、市场权限必须由部署环境提供；没有这些环境时，
Mock Provider 和 Tushare/SQLite 离线测试仍可运行。

`DataKind.SECTOR_LIST` 按 XtQuant 路由返回排序后的 `sector` 列。桥接端支持
`allow_fallback` 时由 Adapter 传入，官方 SDK 使用无参数签名。`DataHubClient.sector_list()`
在 QMT 模式下使用该查询，Tushare 同步入口继续列出已有的四个合成分组。

## 实时订阅

```python
from src.datahub import RealtimeDataService
from src.datahub.factory import ProviderFactory

provider = ProviderFactory.create("xtquant")
realtime = RealtimeDataService(provider)
sub_id = realtime.subscribe_quote(["000001.SZ", "600000.SH"], on_quote)

# 不再需要时
realtime.unsubscribe(sub_id)
realtime.close()
```

服务按 `(data_kind, symbol)` 共享底层订阅，并按登记时的类型和证券分发回调。
同一证券的 quote 与 tick 观察者分别接收各自的流。事件的 `data_kind` 继续表示从行情载荷
识别出的类型。断线后调用 `reconnect()` 根据仍有效的逻辑订阅重建底层连接。
旧连接上的延迟消息会被丢弃。服务在同一次状态更新中移除登记并摘除已无引用的连接，
之后只取消摘下的句柄。取消前已经选中的回调可以继续执行。
并发 `subscribe_quote()` 和 `subscribe_tick()` 会等待各自共享的底层连接开启，开启失败由等待的调用方收到。
已进入 Provider 回调的观察者可以重入订阅。在 SDK 返回前共享尚未就绪的连接时，新登记暂时生效，
所依赖证券的当前连接开启失败时撤销该登记并释放剩余无引用的连接。
重建过程如果失败，可以在连接恢复后再次调用 `reconnect()`。取消逻辑订阅后，其底层回调在
XtQuant Adapter 内停用。SDK 报告取消失败的句柄会保留，以供 Provider 关闭时重试。
桥接 SDK 的取消返回值不能确认服务端释放，远端状态需要通过桥接服务核对。

`close()` 开始时停止接受新登记并清空现有登记。Provider 等已经开始的开启和取消操作退出后再关闭，
因此能重试晚到句柄的取消。普通调用等到 Provider 关闭完成。观察者重入 `close()` 时先返回，
清理由最后退出的操作或独立关闭线程完成，允许 SDK 等待当前回调退出。

观察者回调的普通 `Exception` 在服务分发边界记录错误和 traceback，日志包含逻辑订阅 ID、
登记的数据类型和证券；同一连接的其他有效观察者及后续消息继续接收，不自动取消或重试
失败的观察者。`KeyboardInterrupt`、`SystemExit`、`GeneratorExit` 等进程控制异常继续传播。
在观察者之外调用 Provider 订阅、取消、重连，以及服务事件规范化的错误仍沿原契约报告。
观察者内部调用 `unsubscribe/reconnect/close` 所产生的普通异常也属于回调边界，会被记录和
隔离；已经完成的登记、取消或连接替换不回滚。
回调继续在 Provider 触发的线程同步执行。观察者重入发起的延迟关闭失败也会记录日志。

## 存储和复现

- `SQLiteRepository`：默认无额外驱动，保存 payload、source、version、request_key，适合测试和轻量研究。
- `DuckDBRepository`：按 `data_kind/provider/symbol` 分区，以 `data.duckdb` 保存行和版本。
- `MemoryCache`：历史请求缓存 Key 包含数据类型、symbol、时间范围、周期、复权和 Provider 口径；实时数据可设置短 TTL。
- 扩展接口 `DataHubClient.query(..., use_cache=False)` 跳过服务内存缓存的读写，仍通过既有路由获取并标准化数据。双轮行业 ETF 加载器对近期数据和指定刷新请求使用此选项。
- ETF 回测的 `cache` 模式只查询同步库中的 `dividend_type=none` 日线。同库的其他复权行不参与回测。

标准行情类型由 `src.datahub.models.BAR_DATA_KINDS` 定义，Normalizer 与通用
SQLite/DuckDB Repository 共用该集合。两种 Repository 保存这些类型时，以请求的
`frequency` 与 `adjust` 为权威口径；已有公开口径列必须与请求一致，否则抛出
`StorageError`，不写入任何记录。裸帧缺少的口径列保存为内部字段，查询时移除，
不向调用方增加公开列。DuckDB 的行情去重键包含这两个口径，防止同证券同时间
的不同周期或复权行相互覆盖。读取只返回口径精确相符的行，无匹配时返回 `None`。
SQLite 的来源与版本取自筛选后的结果，不能沿用筛选前第一条记录。
先筛选口径再裁剪日期，避免其他口径的时间格式影响当前查询。混合保存裸帧和
带口径列的帧时，仅由其他口径引入的全空公开列不返回；同口径存在公开列时，
缺值由该行已保存的请求口径补齐，保证查询结果可再次保存。

旧归档中明确保存了 `frequency` 和 `adjust` 的行情仍可按原列读取；缺少任一
口径的旧行不命中，不根据默认值、文件名或分区最后一次请求哈希推测口径，
查询也不改写这些旧行。已经被旧版去重覆盖的数据无法从剩余文件中恢复。
目录布局与 SQLite 表结构保持原样，未执行真实缓存重建。日期范围和证券子集
仍可从较宽历史中裁剪，不能用完整请求哈希相等替代这一查询契约。
`INDEX_DAILY` 等原始扩展表维持原有读取方式，不按标准行情类型推断字段。
通用 Repository 的财务读取与 Normalizer 共用 `filter_financial_as_of()`：
设置 `as_of` 时剔除已知 `ann_date` 晚于截止时点的记录，等于截止时点的记录可见，
筛选后再取得来源和版本；全部被筛除时返回 `None`。该筛选不改变原始日期列表示，
也不重新运行标准化、单位换算或去重。DuckDB 裸帧的来源读取自分区元数据，
旧分区没有来源元数据时沿用行内 `source` 或 `storage` 回退。
两个通用 Repository 按请求原始 `table` 和 `report_type` 隔离财务记录，保留大小写，
且 `None` 是独立口径。DuckDB 使用单独的 `financial-context=<SHA-256>` 根级目录，
SQLite 在内部 `data_kind` 列和行指纹使用相同身份。公开数据类型仍为 `financial`。
同口径可继续按证券、日期范围和 `as_of` 裁剪。旧通用财务记录保留在原位置，
普通财务缓存查询视为未命中，可重新取数填充对应口径。修订版本和严格 PIT 政策仍待明确。
SQLite 继续按行内容保留版本，同时间点的修订值或裸帧/带标签表示可能同时返回，
尚未定义最新逻辑行情去重政策；本批不改变该既有版本契约。

策略生成的分区和产物使用 `.duckdb` 文件，数据表为 `data`，附带信息存于 `artifact_metadata`。
仓库内若只有同名旧 Parquet，首次访问会原子生成 DuckDB，并保留旧文件与原始 SHA-256。
仓库外的旧数据源和指向外部的软链接继续按原格式读取，包括 `/data3/stock_data/` 下的分钟行情和竞价快照。

Tushare 的日线/复权行情单位按官方接口口径配置为 `vol=手 -> volume=股`
（乘以 100）、`amount=千元 -> amount=人民币元`（乘以 1000）。XtQuant 的单位
保持本地终端原生值，并在 YAML 显式配置为 1；如果券商桥接改变单位，只修改
`units.xtquant`，不要在业务层换算。

当前桥接实测股票 1 分钟线的 `volume` 为手、`amount` 为元，配置
`units.xtquant_minute` 将成交量乘 100 转为股；该设置只作用于分钟线，
其他终端需对照成交额核实并在 YAML 覆盖。更新单位配置后需重启服务以清空进程内缓存。

Tushare 股票历史分钟 `stk_mins` 的 `vol` 和 `amount` 分别为股和元，不沿用
日线的单位换算；`trade_time` 映射为 K 线结束时间。日期参数按时分秒传入，
只给结束日期时包含当日。接口只提供未复权行情，单次返回达到 8000 行时需要
缩短区间重新请求，以免截断；分钟接口的权限和频率限制独立于日线。

财务请求设置 `as_of` 后，Normalizer 与两个通用 Repository 都按同一规则过滤
已知公告日晚于该时间点的数据。无时区时间按上海本地时间解释，有时区时间按
实际时点比较，截止边界精确到请求给出的时间，不隐式扩展到当日末尾。
未提供 `as_of` 时不截断；缺失、不可解析或整列缺少的公告日沿用既有未知日期政策。
`f_ann_date` 不参与该规则，因此这仍不是严格 PIT、财报修订追溯或未知日期安全保证。
更严格的研究需要调用方显式核对实际公告日及版本：

```python
service.get_financial(DataRequest(
    symbols=("000001.SZ",), table="income", as_of="2024-04-01"
))
```

### 全市场按报告期批量财务

不传 `symbols`、在 `options` 中给出 `period` 时，Tushare Adapter 改走
`{table}_vip`（income/cashflow/balancesheet 等）并在 Adapter 内按 3000 行分页；
同时丢弃 `833243!1.BJ` 之类无法映射的脏代码，并把更正记录（`update_flag=1`）排在
原始记录之后，使 Normalizer 去重保留更正口径：

```python
from src.utils.datahub_client import DataHubClient

client = DataHubClient()
cashflow = client.financial_period("cashflow", "20231231", fields=["ts_code", "ann_date", "f_ann_date", "end_date", "n_cashflow_act"])
```

批量结果不做 `as_of` 过滤，回测方需自行按 `f_ann_date` 做 point-in-time 截断
（参考 `src/strategy/free_cash_flow.py`）。

## 测试

```bash
uv run python -m pytest -q tests/datahub_test.py
```

该测试文件只使用 Fake Pro、Fake XtData、Mock Provider 和临时 SQLite，不要求真实
账号。真实 Tushare/QMT 集成测试应另行放到 `tests/integration/`，并通过 CI 标记或
环境变量显式启用。

## 本地集合竞价快照 Repository

`src.datahub.auction_tick_repository.AuctionTickRepository` 默认只读
`/data3/stock_data/stk_open_auction/YYYYMM/YYYYMMDD.csv`，
通过 `DataRequest`（单日、`frequency="tick"`、`adjust="none"`）和
`DataKind.TICK` 查询。默认来源为 `auction_tick_csv`，返回的元信息包含源路径、
CSV SHA-256 和按解析规则生成的 `data_version`。证券代码、盘口字段和原始单位沿用供应商口径。
该仓库不注册默认路由。仓库内整理后的竞价归档通过 `storage="duckdb"` 读取，并保留原归档来源和分区版本。
外部 Parquet 归档可显式指定 `storage="parquet"` 读取。

读取竞价分区时仅折叠**所有字段完全相同**的重复行，避免将同一快照重复计作
两次有效观察；同一证券、日期、时间戳有不同字段值则报错。结果记录
`duplicates_removed` 和 `duplicate_policy=dedup_exact_rows_v1`；实际发生去重时，
`data_version` 额外包含清洗规则版本。


## 本地研究日数据缓存

`ResearchDailyRepository` 读取 Tushare 研究 DuckDB 缓存，支持证券基础信息、
单日全市场日线及历史 ST 数据。通过配置了该仓库的 `MarketDataService.get_cached()`
查询，缓存不存在返回 `None`，未配置仓库时报错。日文件必须非空且交易日期一致；
按证券过滤后为空是合法结果。返回数据的 `attrs` 含来源、文件 SHA-256 版本、
频率及复权口径。此接口直接读取仓库结果，不经过 Normalizer 自动转换为标准 bar；
字段和单位保持原缓存口径，调用方须确认其 schema。该仓库不注册默认路由。

`MinuteBatchRepository` 为 XtQuant 和 Tushare 分钟研究提供按完整请求精确匹配的 DuckDB 批次缓存，
通过构造参数 `source` 显式绑定来源（默认 XtQuant）。
`MarketDataService.get_cached(DataKind.MINUTE, request, source=...)` 按相同证券顺序、
时间范围和选项读取。每个批次的请求、数据版本、行数和数据使用同一个数据库原子发布，读取时校验请求键及行数。
空批次也是一次观测结果，不表示证券停牌或数据永久不可用；重新拉取时使用构建脚本的
`--refresh`。更改批量、证券顺序、日期或选项会生成不同缓存键。

XtQuant 历史行情读取会在 `get_market_data_ex` 显式支持 `subscribe` 参数时传入
`subscribe=False`，避免桥接版本在批量读取时积累常驻订阅。未提供此参数的官方 SDK
保持原有调用签名。历史数据不存在时仍会返回空结果，关闭订阅不会自动下载数据。

`DataHubClient.market_bars(download_missing=True)` 跳过服务内存缓存，先检查 XtQuant
读取结果，只下载未返回记录的证券，然后重新读取这些证券。直接调用
`MarketDataService.get(..., use_cache=False)` 时可通过 `options["download_missing"]` 选择同一行为。
该模式检查证券是否有记录。交易日缺口仍由收盘后归档流程校验。

本地历史分钟 Parquet 可通过 `LocalMinuteRepository` 的只读 DataHub 请求访问：
支持按日和证券过滤逐年/逐日文件，记录源文件 SHA-256，并显式标注分钟末、
未复权和单位均为待进一步确认的假设。不得将该来源自动混同于 QMT 或 Tushare。
详细目录、验证和局限见 `docs/intraday_factors/README.md`。

## 交易执行补充（2026-11-16）

新增`DataKind.INSTRUMENT`及YAML的`instrument`路由，仅通过XtQuant Provider读取完整合约
资料，保留`UpStopPrice`、`DownStopPrice`、`PriceTick`等字段；不改动既有精简的
`stock_basic`字段集合。请求仍使用`DataRequest`，结果保留source、adjust、frequency与
data_version，数据类型参与缓存键。桥接0.3.78使用单参数`get_instrument_detail`。

`src/datahub/config/trading.yaml`提供独立执行行情配置：realtime/instrument/trade_calendar
仅使用XtQuant，关闭缓存与重试。交易SDK调用封装在`providers/qmt_trading.py`，
公共资金、持仓、订单与成交账本位于`src/trading`。详见[公共交易层](../trading/README.md)。
新增类型和Adapter通过`tests.trading_execution_test`的Fake SDK验证，不依赖真实账号。

## QMT 执行状态补充（2026-11-18）

XtQuant 实时报价除统一 OHLCV 列外，通过 `DataFrame.attrs["execution_state"]`
保留每证券的 `security_status`、`status_field`、`bid_prices`、`ask_prices`。
现金证券优先使用大 QMT `get_full_tick.openInt` 状态，回退 `stockStatus`；
大 QMT 内置手册注明后者已作废。状态13表示连续交易。该元数据随实时结果规范化保留，
执行专用 `src/datahub/config/trading.yaml` 关闭缓存，未改变历史行情列及价格/数量单位。
`live_quotes()` 优先使用当前盘口状态，避免静态 `IsTrading=false` 误阻止交易。
详情见[订单生命周期](../trading/order_lifecycle.md)。
## Big QMT 收盘分钟归档

`scripts.sync_qmt_minute` 通过 DataHub 的 XtQuant Adapter，以 `subscribe=False`、`fill_data=False` 读取 Big QMT 已缓存的沪深京 A 股当日不复权 `1m` 数据，再补下载缺失或未通过校验的股票。下载后读取超时时，下次运行会先检查已落入 QMT 缓存的数据。沪深京总板块与分市场板块必须一致。任务逐股检查当日交易时段、重复键、OHLC、成交量和成交额，并与 QMT 日线对账。只有日线确认零成交且带停牌标志的股票才可缺少分钟记录，名单写入 Parquet 元数据。

每次行情请求最多 16 只股票。QMT 返回内存分配错误时，脚本对读取请求继续拆分，单只股票仍失败时由定时任务重试。对至少 8 只股票的批次，整批零成交的旧断点需要重新核验。整批缺少有效成交日线时先补下载日线，仍无有效成交则标记该批校验失败，防止把 QMT 填充的占位行情当成停牌。

两套原始 QMT 成交量均按 YAML 配置从手转股。日线 OHLC 与有成交的分钟对账，归档保留原始零成交分钟。日线对账允许最多 100 股的成交量取整差，以及 300 元和当日成交额 0.05% 中较大的成交额误差。日分区路径为 `data/tick_1m_parquet/year=YYYY/month=MM/day=DD/YYYYMMDD.parquet`。先校验全部批次和 Parquet 回读，再原子发布。目标目录若已有其他来源的同名文件，先保留带内容摘要的 `.previous-*` 原文件。

用户级 systemd 定时器按北京时间每天 16:00 启动。休市日由 QMT 交易日历跳过，失败后 5 分钟重启，已通过校验的批次从本地状态库继续。待补交易日会保留，用户级 systemd 启动后会检查积压。桥接或校验故障写入 journal，图形会话可用时同一交易日首次失败会弹出通知。若积压日此前从未取得股票池，需由桥接提供该日的历史板块快照。

```bash
systemctl --user link "$PWD/scripts/systemd/qmt-minute-sync@.service" \
  "$PWD/scripts/systemd/qmt-minute-sync@.timer"
instance=$(systemd-escape --path "$PWD")
systemctl --user enable --now "qmt-minute-sync@$instance.timer"
journalctl --user -u "qmt-minute-sync@$instance.service" -f
```

手动指定交易日可运行 `.venv/bin/python -m scripts.sync_qmt_minute --date YYYY-MM-DD`。该命令执行单次尝试，默认分区与定时任务相同。
