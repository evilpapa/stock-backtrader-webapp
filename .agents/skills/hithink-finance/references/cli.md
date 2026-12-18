# hithink-finance CLI 简介与首次接入

官方 CLI 适合终端、Agent 命令执行、批量落盘和本地 DuckDB 工作流，包内自带一个 `hithink-finance-cli` Skill。本页覆盖安装前准备、首次接入和绑定当前 Agent；业务由该 Skill 的意图路由与命令 references 指导执行。

## 1. 环境与版本

```bash
node --version
npm --version
```

需要 Node.js `^22.13.0 || >=24.0.0`，推荐 Node 24。先检查 PATH 中是否已有 `hithink-finance`；已安装时读取实际版本，复用现有安装和当前有效凭据。

OAuth 首次接入支持 CLI 0.2.0 及以上版本；下述单 Skill 布局与绑定流程从 0.2.9 起适用。以 registry 和安装副本的实际版本为准。

## 2. 安装并确认命令可用

用户已选择 CLI 后执行：

```bash
npm install -g @hithink-tech/hithink-finance-cli
hithink-finance --version
```

安装成功后核对可执行命令、版本和运行时。`EACCES`、PATH、registry 或 `E404` 问题按原始错误定位；不要用目录存在、源码安装或打包成功代替正式包安装验证。旧版本需要升级时，先确认 registry 中有目标版本，再按用户授权更新。

<a id="cli-first-login"></a>
## 3. 首次登录：默认推荐 OAuth

先读取本地状态：

```bash
hithink-finance auth status --format json
```

- 已连接时退出 0，stdout 返回 `ok=true` 和 `data.connected=true`，沿用 `data.active_method`。
- 未连接时退出 3，stdout 仍返回 `ok=true` 和 `data.connected=false`；这是需要登录的状态。
- 读取或存储失败时，从 stderr 的 `ok=false` 信封读取 `error.code` 与指引。状态检查不联网、不刷新或写入凭据。

CLI 默认推荐 OAuth。首次登录或当前 OAuth 失效时使用：

```bash
hithink-finance auth login --method oauth
```

在用户可见的浏览器中完成授权。Agent 或宿主负责打开链接时使用：

```bash
hithink-finance auth login --method oauth --background --no-browser
```

该命令在后台回调任务就绪后输出授权 URL；由用户或宿主打开一次，再轮询 `auth status` 等待完成。授权 URL 只用于本次登录，不保存到日志、文档或 Git。

用户明确选择 API Key 时，先复用环境变量或用户级凭据文件；人工终端使用 `auth login --method api-key` 隐藏输入，Agent 通过执行器的标准输入传入 Key。创建与持久配置见 [API Key 指引](api-key-onboarding.md)，通过 stdin 登录：

```bash
hithink-finance auth login --method api-key --api-key-stdin
```

CLI 使用同一系统用户、同一服务环境下的共享认证文件。成功登录会保存并启用新凭据；后续调用复用当前有效凭据。

## 4. Skills 同步与宿主发现

全局 npm 安装默认把一个 `hithink-finance-cli` Skill 链接到用户的以下位置：

| 入口 | Skills 根目录 |
| --- | --- |
| 通用目录 | `~/.agents/skills/` |
| WorkBuddy | `~/.workbuddy/skills/` |

领域路由放在该 Skill 的主文件，详细命令按需读取 references。其他 Agent 不会因被检测到而自动获得专用目录；用户或执行安装的 Agent 可以显式绑定。绑定会持久保存，CLI 升级继续更新。

### Agent 自主安装后的操作

Agent 为用户安装 CLI 后，应继续使用 CLI 将 Skill 同步到自己的实际发现目录，并检查结果。使用通用目录的宿主选择 `universal`；使用专用目录的宿主选择实际客户端标识，例如：

```bash
hithink-finance skills sync --agent universal --format json
hithink-finance skills sync --agent claude-code --format json
hithink-finance skills sync --agent dsh --format json
```

这些示例按当前宿主选择一条执行。自定义目录使用：

```bash
hithink-finance skills sync --agent <实际Agent标识> --directory <absolute-path> --format json
hithink-finance skills status --format json
```

`--directory` 必须是当前宿主实际读取的绝对路径，并且只配合一个具体 Agent。支持标识可从 `skills sync --help` 获取。DSH 默认使用 `$DSH_HOME/skills`，缺省为 `~/.dsh/skills`。显式绑定会追加并保留已有授权目标，后续升级只更新默认位置和已绑定目标。

核对 `strategy`、`content` 和当前实际目录对应的 `targets`。`ready` 表示文件、内容和链接验证通过；客户端可能仍需刷新或新建会话。宿主不能确定发现目录时，报告尚未完成绑定验证，不把 npm 安装成功当作接入成功。

### 修复、迁移和移除

npm 使用 `--ignore-scripts` 时，在安装后运行：

```bash
hithink-finance skills sync --repair --format json
```

首次从旧版多 Skill 升级时，CLI 清理可验证归属的旧托管内容，建立两个默认入口，并提示重新绑定其他 Agent。用户修改过的副本和未知同名目录保留并报告冲突，处理后再次同步完成剩余迁移。该迁移只执行一次。

```bash
hithink-finance skills remove --agent workbuddy --format json
hithink-finance skills remove --format json
```

单目标移除会保存排除状态；全部移除会禁用自动安装。升级保留这些选择，用户显式同步时才重新启用。新安装采用目录链接：Windows 为 junction，其他平台为 symlink。冲突、权限或发现问题按 `skills status` 处理，保留用户自建内容。

宿主暂时无法刷新时，可从 `canonical/hithink-finance-cli/SKILL.md` 读取主入口，按其中路由读取目标 reference。

## 5. 首次接入验证

```bash
hithink-finance doctor --format json
hithink-finance auth status --format json
hithink-finance symbol search --q 600519 --limit 1 --format json
```

`doctor` 和本地登录状态检查完成后，再用一个有界真实请求验证当前凭据。只有业务命令退出码 0、信封 `ok=true` 且返回真实结果，才说明远端访问已验证；本地状态、帮助或文件出现不能代替业务验收。

报告实际安装版本、认证方式、当前 Agent 的 Skill 文件状态和有界请求结果。后续业务读取 `hithink-finance-cli` 主入口，常见问题直接进入命令文档，领域说明按需读取。通用执行前提集中在主入口；单条与对应批量能力合页并优先推荐批量，命令页提供具体结果契约入口。
