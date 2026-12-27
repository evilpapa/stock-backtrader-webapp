# D06 Debian 13 双架构与 Mac 原生验证

2026-12-23 在 Linux x86_64 主机上执行，2026-12-24 复跑并加入 Mac M3 Max 原生 ARM64 对照。实验覆盖关键依赖、模型推理和模拟批量委托，后续已在 Mac 上完成 [Kiri 双策略与常驻服务演练](kiri_drill.md)。下文早期 0.3.2 环境和清理记录仅对应首轮实验。详见[实施计划 D06](live_sim_plan.md)及[模拟演练记录](simulation_acceptance.md)。

## 执行方法

在项目根目录运行以下命令。需要本机 Docker、Bash、Git、GNU coreutils、tar、curl、dpkg-deb、Python 3 和 uv。本次使用 uv 0.14.0，两个本地依赖仓库位于项目同级。首次运行需下载镜像、Debian 软件包及 Python 包，临时目录建议至少预留 5 GB，另需 Docker 和 uv 缓存空间。

```bash
bash deploy/trading/docker/verify.sh
```

需要留存回放时，指定尚不存在的目录，例如 `D06_OUTPUT="$PWD/d06-run" bash deploy/trading/docker/verify.sh`。比较通过后创建目录，导出含模型与输入的 amd64.json 以及仿真 arm64.json，已有目录拒绝覆盖。

- [verify.sh](../../deploy/trading/docker/verify.sh) 固定两个 Debian 镜像的分架构摘要，以及 libgomp1 和 QEMU 软件包的 SHA-256。已有下载可放入独立目录，分别命名为 amd64.deb、arm64.deb 和 qemu.deb，设置 D06_DEBS 指向该目录。同样执行哈希校验。
- 宿主机用 uv 从当前锁文件导出非开发依赖，按目标架构安装到临时目录。两个本地库从固定提交的 Git 归档构建纯 Python wheel。应用仅复制回放所需源码，输出当前 HEAD 及这批文件的合并哈希，便于核对未提交的变动。
- 两个容器均禁用网络，根文件系统和挂载只读，模拟 SQLite 账本写到容器的临时文件系统。没有挂载本机配置、密钥、行情目录或账本。ARM64 通过显式调用 QEMU 用户态解释器运行，无需特权容器或修改宿主机 binfmt。
- [replay.py](../../deploy/trading/docker/replay.py) 在 x86_64 生成固定随机种子的合成训练样本、12 个候选标的和模拟报价。ARM64 直接读取同一个已训练的 LightGBM 模型和同一组输入。两端各按得分选前 5，计算权重，按百股取整，使用 09:24 的模拟时间调用 ExecutionEngine.submit_order_batch，再由 PaperBroker 和临时账本确认成交。无行情、QMT、Valkey 服务或账户访问。
- [compare.py](../../deploy/trading/docker/compare.py) 要求架构、Debian 和 Python 符合预期，关键包版本一致。得分及权重逐项绝对误差上限为 1e-10，完整排序、第 5 和第 6 名、所有委托字段必须完全一致。任一步失败返回非零。该容差仅适用于本组合成样本。

## 2026-12-24 Mac 原生对照

Mac M3 Max 具备 64 GiB 内存，使用已有 Kiri 0.3.2 的 Linux ARM64 引擎，容器可见 2 vCPU 和约 7.8 GiB 内存。仅传输依赖、回放源码、示例清单与合成输入。容器运行时禁网、根文件系统只读、临时文件写入 tmpfs。原生 PyKX 沿用无许可证模式，未启用仿真专用的 PyArrow 选项。

- 三个仓库基线、uv.lock 和关键包版本沿用下表。应用另含工作区改动，补齐 allocation、ownership 和 risk 三个导入模块。按 verify.sh 的文件集合核对，Mac 和本机回放源码摘要均为 `750f20c68b6d9fe85f90a0b4c385a7a85a752c6f60c5cb4e71a906ed37c6eace`。Mac 额外复制的 compare.py 不参加此摘要。
- Mac 按标签拉取的仓库摘要为 `df5f432e…`，脚本固定 ARM64 平台清单为 `94f81d83…`。两边实际检查到的 ARM64 镜像 ID 相同，均为 `sha256:cdb18f199a08339bec8793e16f9c38251d7b91fd1dcf76461279f78aaf069cad`。
- [输入和 x86 输出](examples/d18/amd64.json)包含固定种子 42 训练的模型、12 组特征和价格。以 2026-11-16 09:24 为模拟时刻。逐轮与 x86 比较，7 轮的得分和权重最大绝对差均为 0，排序、临界标的及 5 笔委托字段完全一致，均模拟成交。复验命令见 [D18](simulation_acceptance.md#复验与版本)。

| 环境 | 预测至生成委托，毫秒 | 批量提交，毫秒 |
| --- | ---: | ---: |
| x86 原生，单轮 | 0.194 | 1.026 |
| [ARM64 仿真](examples/d18/qemu.json)，单轮 | 20.871 | 36.584 |
| [Mac ARM64 原生](examples/d18/mac-1.json)，7 轮最小 / 中位 / 最大 | 0.210 / 0.229 / 0.584 | 0.759 / 0.803 / 0.845 |

Python 容器通过 Debian 13、ARM64、Python 3.12.16 检查，缺少 systemd，D05 退出码 1。另建的临时 Debian 13 系统容器观测到 PID 1 是 systemd、状态 running、失败单元 0，却没有 Python 3.12。两次检查不能合并算通过。该系统容器还可读写宿主 /Users，不满足独立生产环境隔离要求。后续进入容器超时，未验证服务自启或重启后的文件持久性。

### 故障处置与补验

系统容器无法进入后，另一个普通容器也无响应。核对 Kiri 只有本次两个临时任务且无数据卷，停止、删除与内置引擎重启未成功。请求 Kiri 应用退出并重新打开后，引擎恢复，普通容器再次运行成功。未重启 Mac。演练结束时再次确认容器和受管机器列表为空，清理两处 Mac 临时工作目录。未确定引擎卡住的根因。

在普通 ARM64 容器中单独挂载测试和所需源码，执行 `python -m pytest -p no:cacheprovider -q tests/{trading_deployment,trading_account_execution,trading_watch}_test.py` 对应的三个文件。首次 23 个通知测试因临时文件系统不允许执行假通知器失败。仅在一次性测试容器使用 `--tmpfs /tmp:exec,nosuid,nodev` 复验，96 项通过，3 条第三方警告。25 项部署测试包含模拟 09:24:59 生成委托、预留后到达 09:25:00 时拒绝，柜台收到 0 笔，资金释放。另有 42 项账户执行和 29 项独立告警测试。测试使用合成输入，没有连接交易终端。

## 2026-12-23 本机验证记录

| 项目 | 本次环境 |
| --- | --- |
| 系统与解释器 | 两端 Debian 13.8、CPython 3.12.16，ARM64 使用 QEMU 10.0.13 |
| 应用 | HEAD `be63940bab03040463f6b1e8dec1e5ce0cbd7742` 加当前工作区的回放源码，合并哈希 `61d48e7ece6af0beeecc67e4ef346b5ebc4c6a3eb8ee74faea8a18cd50477b4e` |
| uv.lock | `e1060d2a815a32549cdfd4b18543937aca719db0afe08c65faddda05aeb8a4b0`，每个平台安装 215 个外部依赖 |
| bigqmt-adapter | 0.8.1，`4bcf894a5a408a3b5d7e39380940d9d24ec78206` |
| qmt-parser | 0.2.1，`1db0508d84024f7235f8f60188299b8370827d77` |
| 关键库 | LightGBM 4.6.0、NumPy 2.4.6、Pandas 2.3.3、DuckDB 2.0.1、PyArrow 24.0.0、PyKX 4.1.0、Valkey 客户端 6.2.0 |

两端得分和目标权重的最大绝对差均为 0，完整排序一致。临界入选标的为 `000007.SZ`，首个未入选标的为 `000009.SZ`。5 笔模拟买单的全部字段相同，均经 PaperBroker 成交。按得分从高到低，委托股数为 36,700、3,000、2,400、4,400、1,800。

| 容器 | 预测、排序至生成委托 | 批量提交 | D05 平台检查未通过项 |
| --- | ---: | ---: | --- |
| x86_64 原生 | 0.16 ms | 0.54 ms | ARM64、systemd |
| ARM64 用户态仿真 | 24.81 ms | 20.63 ms | systemd |

单次计时从模型加载后开始，到本地模拟委托提交完成为止。成交核对、数据准备、导入、桥接及网络往返不计入。仿真耗时不能预测 M3 Max 的性能。D05 使用实际的 `platform_checks()`，容器缺少 systemd，仍应保留完整主机预检。

## 限制与实机复验

2026-12-24 追加的 Kiri 0.3.4 验证覆盖九个关键依赖、私有 Valkey、双策略合成模型决策、迟到拒单及容器重启。见[原始版本与检查结果](examples/d18/kiri/deps.json)。以下保留正式环境的条件。

- Python slim 镜像缺少 libgomp，脚本单独挂载 Debian 的 libgomp1。锁定的 peewee 3.17.3 需要从源码构建，本次使用纯 Python wheel。两端只验证关键模块的导入和本次执行路径，未逐个运行所有扩展。
- PyKX 以无许可证模式加载。ARM64 用户态仿真中，PyKX 默认的 PyArrow 子进程探测因无 binfmt 返回 `Exec format error`。脚本在成功导入 PyArrow 后，仅在仿真进程内启用 `PYKX_LOAD_PYARROW_UNSAFE=true`，原生虚拟机需按默认方式重新验证。未验证授权功能或 KDB 服务。
- 如选用独立 Debian 13 ARM64 虚拟机，须锁定三个仓库的正式提交，独立安装 Python 3.12，执行 `uv sync --locked --python 3.12` 和[完整预检](live_sim_plan.md)。复验系统库、Valkey 服务、桥接兼容性、systemd 自启与恢复、时钟和网络、合盖休眠、断电及 FileVault 解锁。
- 用两套拟上线策略、冻结模型和同一套模拟行情复测选股、边界和委托。采集原生环境多轮竞价端到端耗时，含数据准备及模拟桥接往返，单独验证超时拒单。Kiri 路线须另验等效调度与无人值守恢复。上述正式条件未通过前保持停发。
