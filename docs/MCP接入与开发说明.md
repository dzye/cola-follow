# 可乐追剧 MCP：实现和接入说明

本文的部署示例使用 Docker Hub 的 `mikey9302/cola-follow:1.10.0`。1.4.0 新增了含当前集的 `latest` 模式。使用前请查看 `create_subscription` 的 `mode` 参数是否列出 `latest`，1.3.0 只支持 `future` 和 `from`。1.2.0 起支持 MCP。旧的 `dist/` 安装包以及 1.1.0 和更早的镜像不包含 MCP。发布镜像不会自动更新 NAS 上正在运行的容器。

## 第一步：理解各部分

```text
你与 Agent 对话
      ↓  Agent 根据工具说明选择操作
Cola 的 MCP 接口（8788 端口，需要 Agent 令牌）
      ↓  调用 Cola 原有的搜索和订阅逻辑
COLAPT → Cola 定时检查 → qBittorrent
```

- **MCP 服务**定义工具、参数和返回结果，处理 Agent 的网络请求。
- **Skill**是对话流程说明，告诉 Hermes 在创建订阅前如何询问和确认。Skill 不代替 MCP 服务。
- **Agent 令牌**只用于访问 Cola 的 MCP 接口。COLAPT API Key 和 qBittorrent 密码仍保存在 Cola 的数据卷中。

## 第二步：准备支持 MCP 的镜像

在飞牛 Docker 的镜像仓库下载 `mikey9302/cola-follow:1.10.0`，或使用本仓库的 `compose.hub.yaml`。镜像支持 `linux/amd64` 和 `linux/arm64`。网页端口为 8787，MCP 端口为 8788。

升级已有容器前，先确认并备份现有的数据卷或绑定目录。若原容器使用 `cola-follow-data` 卷，请继续映射该卷到 `/data`。最好编辑原有的 Compose 项目，把镜像改为 `mikey9302/cola-follow:1.10.0`，增加 `8788:8788` 映射，再拉取并重新创建该容器。不要删除数据卷，也不要同时运行两个使用相同数据的 Cola 容器。若原来映射的是其他卷或本地目录，必须保留原来的映射，不要直接换成示例卷名。

源码的 `Dockerfile` 在构建时安装 `requirements.txt` 中固定版本的 MCP SDK 及其依赖，镜像运行时无需下载这些依赖。开发用的 `compose.yaml` 使用本地镜像 `cola-follow:mcp-dev`，映射网页 8787 和 MCP 8788。

在有网络的构建环境中、项目根目录运行：

```sh
docker build -t cola-follow:mcp-dev .
```

上述构建命令用于本地开发；通过 Docker Hub 拉取时会自动选择 NAS 对应架构。旧离线安装包不会随着 Docker Hub 发布而自动更新。

## 第三步：在 Cola 创建 Agent 令牌

新镜像启动后，登录 Cola，打开 **连接设置 → Agent 接入**：

1. 输入名称，例如 `Hermes`，点击“创建令牌”。
2. 复制显示的令牌。它只显示一次，关闭后不能恢复，可以重新创建。
3. 页面展示 MCP 地址，通常是 `http://NAS局域网IP:8788/mcp`。如果 Docker 的宿主机端口不是 8788，改用实际映射的端口。若通过反向代理打开网页，页面给出的地址只是按当前主机名和默认端口推算，需按代理配置调整。
4. 如不再使用该 Agent，可在这里撤销令牌；后续请求会被拒绝。页面还显示最近 50 条工具调用记录。

默认未创建令牌时，MCP 请求无法通过认证。不要将 8788 明文 HTTP 端口直接暴露到公网；HTTP 会在网络中明文传输令牌。同一可信局域网之外使用 HTTPS 反向代理或 VPN。MCP 接口只接受服务器端客户端请求，带浏览器 `Origin` 的请求会被拒绝。

## 第四步：配置 Hermes

以下路径是 Hermes 默认配置目录；容器安装或多配置实例可能有不同的持久化路径。确认 `~/.hermes` 在 Hermes 所在环境中，并且配置文件会持久化。

在 Hermes 的 `~/.hermes/.env` 中加入一行，等号后填入上一步复制的实际令牌：

```dotenv
COLA_MCP_TOKEN=这里填写一次性显示的令牌
```

将下面的 `cola` 条目合并到已有的 `~/.hermes/config.yaml` 的 `mcp_servers` 下；不要覆盖已有服务。将地址换成 **Hermes 所在环境能访问的** NAS 局域网地址；如果 Hermes 在另一个容器内，`127.0.0.1` 指的是 Hermes 自己，而不是 Cola。

```yaml
mcp_servers:
  cola:
    url: "http://NAS局域网IP:8788/mcp"
    headers:
      Authorization: "Bearer ${COLA_MCP_TOKEN}"
    trust: untrusted
```

保存后重启 Hermes，或在支持该命令的 Hermes 会话中执行 `/reload mcp`。可在 Hermes 环境里运行 `hermes mcp test cola` 检查连接和工具列表。Hermes 版本、安装方式和配置位置可能不同；请以该实例的实际配置为准。

`trust: untrusted` 会要求 Hermes 在每次工具调用前弹出授权，包括只读搜索；可用性取决于 Hermes 的审批界面和配置。若信任自己部署的 Cola 并选择 `trust: full`，交互更少，但创建前的确认主要依赖 Agent 遵循工具说明和 Skill，Cola 无法证明对话里是否确实得到了用户同意。[Hermes 的信任配置说明](https://hermesagent.com/docs/reference/mcp-config-reference)对此有详细解释。

## 第五步：可选地安装对话 Skill

将项目中的 `skills/cola-follow/SKILL.md` 复制到 Hermes 实例的 `~/.hermes/skills/cola-follow/SKILL.md`，然后刷新 Skills 或开始新会话。1.2.0 及之后的镜像内也包含 `/opt/cola/skills/cola-follow/SKILL.md`，可用 Docker 文件复制功能取出。Skill 不包含令牌。对应路径在容器中的位置取决于 Hermes 的卷映射；不要把文件放到一个重建容器后会消失的位置。

可以先对 Hermes 说：“请使用 cola-follow 技能，搜索《某部剧》，让我选择一季后再订阅。” Hermes 应先搜索作品和目录，明确季号、起始方式、清晰度和父目录，复述后等待确认。

## 工具与实现对应关系

| 工具 | 作用 | 是否改变订阅 |
| --- | --- | --- |
| `search_series` | 搜索电视剧或番剧；作品 ID 等结果暂存 24 小时 | 否 |
| `list_directories` | 查询默认和预设父目录 | 否 |
| `list_subscriptions` | 查询现有订阅及其状态 | 否 |
| `create_subscription` | 创建指定季的订阅，并安排首次检查 | 是 |
| `pause_subscription` | 暂停现有订阅 | 是 |
| `resume_subscription` | 恢复现有订阅 | 是 |

从 1.6.1 起，`create_subscription` 不传 `cleanup_days` 或设为 0 时关闭自动清理。只有用户明确同意到期删除 qBittorrent 任务和 NAS 文件时，才传入 1 至 3650 的整数天数并设置 `confirm_cleanup=true`。已有订阅沿用原规则。`list_subscriptions` 的 `cleanup.days` 可核对保留天数。暂停追更不会停止清理。新合集逐集清理需[单独的可写挂载](按集清理.md#合集逐集删除)，首次删除会停止整个合集做种。

`create_subscription` 需要明确传入 `mode` 和 `start`。假设订阅时站内已发布至第 12 集，各选项的行为如下。

| 追更方式 | `mode` | `start` | 首次检查及后续行为 |
| --- | --- | --- | --- |
| 只追后续更新（不含当前集，网页默认） | `future` | `null` | 从第 13 集起追更 |
| 从最新一集开始（含当前集） | `latest` | `null` | 先尝试下载第 12 集，继续追更第 13 集及后续集数 |
| 从指定集开始（含已发布） | `from` | 1 至 9999 的整数 | 填 `8` 时从第 8 集补齐并继续追更 |

`list_subscriptions` 返回起始方式 `start_mode` 与实际起始集 `start_ep`。自动确定起点时，首次完整检查前 `start_ep` 可能为 `null`。旧订阅的 `start_mode` 为 `legacy`，保留原有起点，不能根据集号推断原先的选项。

订阅使用作品 ID 与季号去重。站点已标注季号时，提交的季号必须与站点一致。只能选择 Cola 已配置的父目录，Cola 根据剧名生成子目录；Agent 不能直接指定任意文件路径。清晰度为空数组表示不限，具体锁定行为与网页一致。查询结果过期时重新搜索。调用创建或恢复时如果超时，应先查询现有订阅，再考虑重试。

核心代码位于 `app/mcp_server.py`（协议、令牌认证和工具定义）、`app/agent.py`（Agent 业务适配）、`app/server.py`（网页 API 和共享订阅校验）、`app/state.py`（令牌摘要、搜索缓存和操作记录）。

## 常见问题

- **连接失败**：确认运行的是新镜像、8788 映射存在、Hermes 能访问所填地址，并查看两个容器的日志。
- **401**：核对令牌是否完整、环境变量是否被 Hermes 加载、令牌是否已撤销。不要把令牌粘贴到聊天记录或日志中。
- **403**：此 MCP 接口拒绝带 `Origin` 的浏览器请求；请用 Agent 的服务器端 MCP 客户端连接。
- **没有搜索结果或订阅失败**：先在 Cola 网页确认 COLAPT 与 qBittorrent 已配置，作品和季号正确。
- **已经创建但下载器没有任务**：先用 `list_subscriptions` 查看实际起始集和检查结果。`future` 会等待下一集，`latest` 会尝试下载订阅时的最新一集。还要检查是否有符合季集、清晰度和做种条件的版本。

参考：[MCP Streamable HTTP 规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports)、[Hermes MCP 配置](https://hermesagent.com/docs/user-guide/features/mcp)、[Hermes Skills 说明](https://hermesagent.com/docs/user-guide/features/skills)。
