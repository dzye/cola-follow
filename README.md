# 可乐追剧 · Cola Follow

[**Docker Hub · mikey9302/cola-follow**](https://hub.docker.com/r/mikey9302/cola-follow) · [镜像版本](https://hub.docker.com/r/mikey9302/cola-follow/tags) · [下载 Compose 配置](https://raw.githubusercontent.com/dzye/cola-follow/main/compose.hub.yaml) · [反馈问题](https://github.com/dzye/cola-follow/issues)

在 NAS 上按季订阅 COLAPT 的电视剧和番剧。选好起始集、清晰度和保存目录后，可乐追剧会定期检查更新，把符合条件的新集交给你已有的 qBittorrent 下载。

例如，一部剧已更新到第 12 集，你可以只等第 13 集，也可以从第 8 集开始补。手机和电脑都能查看下载进度、速度和异常提示。换盘时，可以先预览本季的任务，再让 qBittorrent 把文件移到新目录。

[安装](#安装) · [首次设置](#首次设置) · [升级与备份](#升级与备份) · [按集清理](#按集自动清理) · [浏览 NAS](#可选--在目录树中选择-nas-文件夹) · [整季迁移](#迁移已订阅的一季) · [MCP 接入](docs/MCP接入与开发说明.md) · [常见问题](#常见问题)

## 安装

### 从 Docker Hub 安装

安装前，请确认以下三项已就绪。

- 一台能运行 Docker Compose 的 NAS 或 Linux 主机。镜像支持 `linux/amd64` 和 `linux/arm64`。
- 一个具有 `read` 和 `download` 权限的 COLAPT API Key。
- 已启用 WebUI 的 qBittorrent。请确认可乐追剧容器能够访问 WebUI，且 qBittorrent 对下载目录有写权限。

[compose.hub.yaml](compose.hub.yaml) 使用 [Docker Hub 上的发布镜像](https://hub.docker.com/r/mikey9302/cola-follow)，当前固定为 `mikey9302/cola-follow:1.6.1`。无需安装 Python 或克隆仓库。已安装的用户请直接看[升级与备份](#升级与备份)。

**飞牛 NAS 图形界面**

1. [下载 compose.hub.yaml](https://raw.githubusercontent.com/dzye/cola-follow/main/compose.hub.yaml)，保存到 NAS 上的新项目目录。
2. 在「Docker → Compose」创建项目，选择该目录和 `compose.hub.yaml`，启动项目。
3. 打开 `cola-follow` 的容器日志，查找「首次管理密码」，然后按[首次设置](#首次设置)登录。

**命令行**

首次安装时，在 NAS 的空目录中执行以下命令。已下载配置文件时跳过第一行。

~~~sh
curl -fsSLO https://raw.githubusercontent.com/dzye/cola-follow/main/compose.hub.yaml
docker compose -f compose.hub.yaml pull
docker compose -f compose.hub.yaml up -d
docker logs cola-follow
~~~

| 默认映射 | 用途 |
| --- | --- |
| `8787:8787` | 网页管理。使用浏览器访问 NAS 的局域网地址。 |
| `8788:8788` | 可选的 [MCP 服务](docs/MCP接入与开发说明.md)。不用 Agent 时可移除这行映射。 |
| `cola-follow-data` → `/data` | 保存订阅、下载记录和连接设置。视频由 qBittorrent 写入它的下载目录。 |

只在可信局域网内开放这两个端口。需要远程访问时，请使用 VPN 或 HTTPS 反向代理。

## 首次设置

### 连接 COLAPT 和 qBittorrent

打开 `http://NAS局域网IP:8787`，将地址中的 `NAS局域网IP` 替换为实际 IP。用容器日志中的初始管理密码登录，在「连接设置 → 管理密码」设置自己的密码，至少 12 个字符。

在「连接设置」中填写以下内容，点击「验证连接并保存」。

| 设置项 | 怎么填 |
| --- | --- |
| COLAPT API Key | 在 COLAPT 账号设置中创建，勾选 `read` 和 `download`。 |
| qBittorrent WebUI | 输入容器能访问的地址、用户名和密码。独立容器可用 NAS 的局域网 IP 和映射端口，例如 `http://NAS局域网IP:8085`。 |
| 默认保存目录 | 填写 **qBittorrent 看到的绝对路径**。如果它把 NAS 的 `/volume1/影音` 挂载为 `/downloads`，这里可填 `/downloads/电视剧`。 |
| 检查间隔 | 默认 15 分钟，可设为 1 至 1440 分钟。 |

验证通过表示可以读取站点并登录下载器。首次下载时，还要确认密钥有下载权限、qBittorrent 能写入目标目录。

### 添加第一条订阅

1. 打开「追剧台 → 添加订阅」，搜索剧名，选择作品并核对季号。
2. 选择清晰度和追更起点，检查「本次订阅的最终目录」。默认会在父目录下追加剧名，你也可以手动修改。
3. 检查「本季每集保留时间」。**网页预选保留 30 天**，长期做种或收藏请选「不自动删除」。
4. 点击「确认订阅」。若选择了保留天数，请核对删除提醒，再点「开启并订阅」。实际删除还需要[配置清理目录](docs/按集清理.md)。
5. 在「我的订阅」查看起始集和检查状态，或点击「立即检查」。任务提交后，在「下载记录」查看 qBittorrent 返回的进度。

假设订阅时本季已更新到第 12 集。

| 从哪里开始 | 首次检查及后续行为 |
| --- | --- |
| 只追后续更新（默认） | 等待第 13 集发布，从第 13 集起追更。 |
| 从最新一集开始 | 尝试下载第 12 集，之后继续追更，跳过第 1 至 11 集。 |
| 从指定集开始 | 填入 `8` 时，尝试补齐第 8 至 12 集，之后继续追更。 |

前两种方式以订阅时能识别的本季最高集号为准。尚未开播时从第 1 集开始等。首次完整检查后起点固定，后续检查不会跳过正在等待的起始集。旧订阅沿用原起点和下载记录。

## 升级与备份

1. 在原项目中确认 `/data` 对应的卷或宿主机目录，先备份，再核对 qBittorrent 中正在换源或迁移的任务。
2. 从 [Docker Hub 标签列表](https://hub.docker.com/r/mikey9302/cola-follow/tags) 选择版本，更新原 Compose 文件中的 `image`。保留原数据卷、端口、环境变量和目录挂载。
3. 在原项目拉取镜像并重建容器。即便使用 `latest`，只拉取镜像也不会替换正在运行的容器。
4. 登录后核对订阅、下载目录和清理规则。已有订阅沿用原规则，暂停追更后已启用的清理计划仍会执行。

仅使用基础配置时，在原项目目录执行以下命令。

~~~sh
docker compose -f compose.hub.yaml pull
docker compose -f compose.hub.yaml up -d
~~~

如果已启用目录浏览或清理，两条命令都需要在 `pull` 或 `up` 前加上原有的 `-f compose.folders.yaml` 或 `-f compose.cleanup.yaml`，同时启用时保留两项。**不要删除原数据卷，也不要让两个实例同时使用同一份数据。**

## 选源与下载

### 清晰度与去重

清晰度可以多选。程序从站点报告有做种的起始集版本中选择最高档，并锁定整季清晰度。未勾选时，起始集可用任意档位。后续集只有其他清晰度时，会提示并等待锁定档。

- 做种数相近时优先同一发布组。做种数为零或未知的版本会等待后续检查。站点报告的做种数无法保证实际连接和速度。
- 合集同时包含旧集和新集时，会跳过合集，等待单集版本。无法识别季集信息的版本也会跳过。
- 同一作品分散在多个条目时，只有标题、导演及至少两位演员吻合，且明确标记相同季号的条目才会作为关联候选。
- 移除后重新订阅同一季，已提交记录仍用于去重。未提交的旧任务按新画质和目录重新选源。上次提交结果不明时，会保留该集占位并提示核对原下载器。检查订阅或迁移期间请勿切换下载器地址或账号。

### 目录与文件名

在「参数设置」中可以保存多个常用下载目录。每季的最终目录在首次提交任务时由 qBittorrent 创建。qBittorrent 5 及以上版本会按任务关闭额外的顶层子目录。使用 4.6 等旧版时，如需同样的效果，可关闭全局「创建子文件夹」选项，这会影响其他任务。

视频与集数能一一对应时，可乐追剧会通过 qBittorrent 将文件整理为 `剧名 - S02E03.mkv`，保留原扩展名和种子哈希。存在外置字幕、文件归属不明确或多个任务共用文件时会保留原名，并在下载记录中说明。

### 下载停滞或速度过低

「下载记录」通常约每 12 秒更新一次下载器状态。已提交的任务仍需等待 qBittorrent 下载完成。请保留可乐追剧自动添加的任务标签，缺少归属标记的旧任务会跳过自动换源和改名。

| 单集状态 | 尝试换源的条件 |
| --- | --- |
| 停滞且无做种 | 至少 30 分钟没有活动，qBittorrent 报告停滞且无做种，并找到有做种的同清晰度单集。 |
| 持续低速 | 进度低于 50%，至少 30 分钟的平均速度低于 32 KiB/s，当前速度低于 64 KiB/s，未设置全局或任务下载限速。候选须为同清晰度、至少 3 人做种且做种数不低于当前的两倍。 |

两种情况合计每集最多换源两次，间隔至少 6 小时，跳过已尝试的版本。已完成、手动停止、排队、合集、文件共用或其他任务已包含同一集时，不会自动替换。

确认候选后，程序先停止原任务并保留文件，再移除原任务，添加并核对新任务后启动。中断后会继续处理。原来的未完成文件会保留为 `.cola-incomplete-...` 隐藏文件，不会自动删除。新种子无法直接沿用旧种子的下载进度。

## 按集自动清理

在「我的订阅 → 管理」中为每季设置保留时间。网页新订阅预选 30 天，MCP 新订阅默认关闭清理。每集从下载完成时单独计时，历史下载默认保留。

**暂停追更后，已启用的清理仍会执行。** 选择「不自动删除」可停止尚未发出的清理。只配置目录浏览时不会删除文件。启用清理后，可乐追剧通过只读挂载核对文件，再由 qBittorrent 删除符合条件的任务和文件。删除无法撤销。

配置方法、历史单集纳入规则和保护条件见[按集清理与 NAS 空间核验](docs/按集清理.md)。

## 可选 · 在目录树中选择 NAS 文件夹

1.4.0 起支持目录浏览。未配置目录浏览时，仍可手填路径或选择已保存的目录。

**先选浏览范围。** 想在「电影」「电视剧」「番剧」之间切换，就只读挂载这几个文件夹共同的父目录。如果只挂载「电视剧」，就只能看到它和它的子目录。不要挂载整个磁盘。每台 NAS 独立配置以下两个路径，它们必须指向同一文件夹。

| Compose 变量 | 填写内容 | qBittorrent 直接使用 NAS 路径 | qBittorrent 有独立挂载 |
| --- | --- | --- | --- |
| `COLA_BROWSE_NAS_ROOT` | NAS 上已存在的父目录 | `/volume1/影音` | `/volume1/影音` |
| `COLA_BROWSE_QB_ROOT` | qBittorrent 看到的同一父目录 | `/volume1/影音` | `/downloads` |

**飞牛 Docker 界面**　在原项目里保留 `/data` 数据卷和已有清理映射。把表中第一行的 NAS 目录以只读方式挂载到 Cola 容器的 `/browse`。添加容器环境变量 `COLA_BROWSE_ROOT=/browse`，将 `COLA_BROWSE_QB_ROOT` 设为第二行的实际路径。保存并重建 Cola 容器。

**Docker Compose**　将 [compose.hub.yaml](compose.hub.yaml)、[compose.folders.yaml](compose.folders.yaml) 和 [.env.example](.env.example) 放在同一目录。首次配置时将模板复制为 `.env`，按上表填入两项浏览变量。已有 `.env` 时只补充所需变量，保留其他设置。只使用目录浏览时运行以下命令。

~~~sh
docker compose -f compose.hub.yaml -f compose.folders.yaml config
docker compose -f compose.hub.yaml -f compose.folders.yaml up -d
~~~

如果同时使用按集清理，请保留 [compose.cleanup.yaml](compose.cleanup.yaml) 和[清理目录变量](docs/按集清理.md)，用同一条命令加载两份额外配置。

~~~sh
docker compose -f compose.hub.yaml -f compose.cleanup.yaml -f compose.folders.yaml config
docker compose -f compose.hub.yaml -f compose.cleanup.yaml -f compose.folders.yaml up -d
~~~

**选择浏览起点（1.5.0 起）**　在「参数设置 → NAS 浏览起点 → 更改起点」中选择常用文件夹，点击「设为起点」。该设置保存在 Cola 数据卷中，电脑和手机共用。各个「浏览 NAS」入口都会从这里打开。点击「上一级」可以临时返回父目录，最远到 Docker 授权的顶层。要恢复默认，在「更改起点」中选最上方的目录即可。起点失效时也可以这样重选。

在默认保存目录、目录预设、添加订阅或迁移目录时点击「浏览 NAS」。以表格最后一列为例，选择「电视剧」下的「国产剧」后，页面会填入 `/downloads/电视剧/国产剧`。添加订阅时默认再追加剧名，若已选中剧名文件夹，可取消勾选「在所选目录下追加剧名文件夹」。

目录树只显示授权目录及其子目录，跳过普通文件、点号开头的隐藏目录和符号链接。浏览接口只列目录，不打开媒体文件。Docker 的只读挂载限制写入，文件内容能否读取仍取决于 NAS 权限。若只想共享目录结构，可在 NAS 上为 Cola 容器用户（UID/GID `1000:1000`）仅授予列出和进入目录的权限，不授予读取文件内容的权限。

更改浏览范围和起点不会修改默认下载路径、已有订阅或清理范围。例如只为「电视剧」配置清理，选到「电影」的文件就不会自动清理。手填路径仍可使用，实际下载由 qBittorrent 执行，需确认它对目标目录有写权限。

## 迁移已订阅的一季

1. 在「追剧台 → 我的订阅」找到对应季，点「迁移目录」。选预设或浏览 NAS 时，默认在新父目录下保留原文件夹名。也可以直接填写 qBittorrent 容器内的最终绝对路径。
2. 选择迁移后的清理方式，点「预览迁移」，核对新旧路径、任务数和原计划到期情况。请先确认 qBittorrent 能写入目标盘、空间足够、目录没有同名文件。Cola 会检查任务间的文件冲突，并利用 qBittorrent 5 的目录接口和已配置的只读挂载检查可见的同名文件。旧版 qB 没有目录接口，未映射的目录、隐藏文件等可能无法核对。建议使用新的专属空目录。
3. 点「确认迁移」后可关闭页面。Cola 按本次订阅的全部记录逐个调用 qBittorrent 的 [设置保存位置](https://github.com/qbittorrent/qBittorrent/wiki/WebUI-API-%28qBittorrent-5.0%29#set-torrent-location)，保留原任务、文件名和种子哈希。跨盘搬运时做种可能短暂中断。使用独立临时目录的未完成任务仍可在原临时目录下载，完成后由 qB 归档到新位置。
4. 全部任务通过路径、文件清单和状态核验后，订阅、历史记录和待提交任务一起切换到新目录。追更起点、已覆盖集数、暂停状态和默认目录不变。重试时会继续核对迁移前的下载进度和做种状态。迁移前仍在做种的任务若已停止，请先在 qB 恢复做种。迁出清理授权范围后无法核验的文件会保留。

已启用自动清理的订阅有三种选择，迁移成功后生效。

| 选择 | 历史剧集与后续下载 |
| --- | --- |
| 重新计算保留期（默认） | 已纳入清理的历史任务至少再保留原规则的天数，已有更长延期和永久保留继续有效。后续新集从下载完成起算。 |
| 关闭本季自动清理 | 历史和后续下载都保留。要长期做种建议选此项。 |
| 沿用原到期日 | 仍按原下载完成时间和保留规则计算。已到期的任务及文件可能在迁移后立即被删除。 |

预览列出原计划中已到期、未来 7 天内到期及待核验的数量。实际清理仍需重新核验新位置、归属、内容和保护条件。重试沿用上次确认的选项，要更改请重新预览。

只移动该订阅提交给 qB 的任务，包括合集中由该种子管理的文件。原本就存在的外部任务、已经清理的记录、之前移除的订阅和其他散落文件不会被搬走。任务丢失、换源未结束、开启自动管理或发现冲突时，请先按提示处理。迁移期间请勿手动移动文件或修改下载任务。

**中断恢复**　该订阅的追更、自动换源和清理会暂缓。若服务重启或部分任务失败，先到 qB 查看实际位置及状态，再点「重试迁移」，已到位的任务会跳过。也可重新预览并改选目录，或选择原目录迁回。若下载器已无法恢复，点「结束迁移」会暂停该订阅、关闭自动清理并保留原订阅目录。已确认移动的记录保留新位置，未确认的以 qB 实际位置为准。已交给 qB 的移动不会撤回。核实后再恢复追更，如需清理历史文件请重新预览并纳入。

## 数据与网络

- 默认数据卷 `cola-follow-data` 包含 SQLite 数据库 `/data/cola.sqlite3`、管理密码文件和连接凭据。请限制卷及备份的访问权限，分享日志前遮盖密码和密钥。
- 在「连接设置 → Agent 接入」为每个 Agent 创建独立令牌。默认地址是 `http://NAS局域网IP:8788/mcp`。令牌只显示一次，具体配置见 [MCP 接入与开发说明](docs/MCP接入与开发说明.md)。
- 登录默认在空闲 12 小时或累计 24 小时后失效，也可以选择「记住我 7 天」。数据卷只保存会话令牌的摘要。修改管理密码后，其他登录会话会退出。
- 站点搜索和种子文件读取遇到短暂网络中断时，每次最多尝试三次。仍失败的任务会按检查间隔重试。前两轮显示「等待重试」，连续三轮失败显示「检查异常」，恢复后自动清除。证书或账号权限问题需要手动处理。
- 每轮检查中，每个订阅最多跳过两个暂时无法获取种子的任务。申请下载链接或向 qBittorrent 提交任务的 POST 请求不会在同次操作内自动重发。提交结果不确定时，下次检查会先核对下载器，避免重复提交。

## 常见问题

### 找不到初始密码，如何登录？

默认安装首次生成管理密码时，容器日志会显示「首次管理密码」。重建容器后继续使用原数据卷中的密码。首次登录前，如果错过了日志，可在有权限的终端运行 `docker exec cola-follow cat /data/admin-password`。

首次登录成功后，程序会将密码改存为哈希，无法从文件还原。若使用了 `ADMIN_PASSWORD` 环境变量，请直接修改该变量并重建容器。

<details>
<summary>忘记密码时，重置默认数据卷中的管理密码</summary>

仅当未设置 `ADMIN_PASSWORD` 且确实需要重置时，在 NAS 上执行以下命令。这会注销原会话，保留订阅和连接设置。

~~~sh
docker exec cola-follow rm /data/admin-password
docker restart cola-follow
docker logs --since 1m cola-follow
~~~

使用日志中最新的初始管理密码登录，再到「连接设置」修改密码。

</details>

### 为什么容器提示无法打开数据库？

出现 `sqlite3.OperationalError: unable to open database file` 时，先检查 `/data`。默认的 [compose.hub.yaml](compose.hub.yaml) 使用 Docker 管理的命名卷，无需再添加本地目录。如果手动绑定 NAS 文件夹，确认容器用户 `1000:1000` 能进入并读写该目录。Docker 的「读写」挂载选项不会修改 NAS 文件权限。

### 能登录网页，但没有下载任务？

1. 在「连接设置」核对 WebUI 地址和端口。两个独立容器之间请使用可达的 NAS 地址或容器服务名。`127.0.0.1` 指向可乐追剧容器自身。
2. 检查 API Key 的 `download` 权限，并确认下载目录在 qBittorrent 内可写。
3. 查看「我的订阅」中的起始集和清晰度。默认只追订阅之后的新集，没有符合清晰度且有做种的版本时会继续等待。

### 下载的源码里为什么没有镜像文件？

GitHub 源码包不包含 `images/*.tar`。普通安装请用 [Docker Hub 镜像](https://hub.docker.com/r/mikey9302/cola-follow) 和 [compose.hub.yaml](compose.hub.yaml)。根目录的 `compose.yaml` 用于本地构建。

<details>
<summary>已有旧版离线安装包时的操作方法</summary>

只适用于包含预构建镜像和配套配置的完整安装包，实际功能取决于包内版本。

- 在飞牛 Docker 中，按 NAS 架构导入包内的 `images/cola-follow-linux-amd64.tar`（x86_64）或 `images/cola-follow-linux-arm64.tar`（aarch64）。再使用**同一安装包**中的 `compose.yaml` 创建并启动项目。
- 通过 SSH 安装时，在解压目录中运行包内的 `./install.sh`，由脚本选择架构、导入镜像并启动项目。

</details>

## 开发

### 使用发布镜像运行单元测试

在仓库根目录执行。镜像提供 Python 和依赖，测试读取当前工作区的代码。测试容器不联网，也不挂载现有的订阅数据卷。

~~~sh
docker pull mikey9302/cola-follow:1.6.1
docker run --rm --network none --pull=never \
  -v "$PWD/app:/opt/cola/app:ro" -v "$PWD/tests:/opt/cola/tests:ro" \
  mikey9302/cola-follow:1.6.1 python -m unittest discover -s tests -q
~~~

### 在本机运行

需要 Python 和 [requirements.txt](requirements.txt) 中锁定的依赖。若包源缺少指定版本，可直接用上面的发布镜像运行测试。以下命令只监听本机，将开发数据保存在已被 Git 忽略的 `data/` 目录中。

~~~sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r requirements.txt
BIND=127.0.0.1 MCP_BIND=127.0.0.1 DATA_DIR="$PWD/data" python -m app.server
~~~

打开 `http://127.0.0.1:8787`，首次密码见终端输出。停止服务后，可在同一环境运行单元测试。

~~~sh
python -m unittest discover -s tests -q
~~~

### 构建开发镜像

在仓库根目录运行以下命令。

~~~sh
docker build -t cola-follow:mcp-dev .
~~~

[compose.yaml](compose.yaml) 默认与发布版共用容器名、端口和数据卷。测试时请使用独立环境，避免接入现有订阅。构建需要联网安装依赖。Web Awesome 组件及主题由应用本地提供，管理界面无需访问 CDN，设计约定见 [DESIGN.md](DESIGN.md)。

## 版本记录

| 版本 | 主要变化 |
| --- | --- |
| 1.6.1 | 增加迁移后的清理选项，重试时核对做种状态，修复自动换源和重新订阅时的任务归属问题。 |
| 1.6.0 | 支持预览本季的任务，再由 qBittorrent 迁移到新目录。 |
| 1.5.0 | 支持设置电脑和手机共用的 NAS 浏览起点。 |
| 1.4.0 | 增加按集清理、NAS 目录浏览、从最新一集追更、自动换源和视频重命名。 |
| 1.3.0 | 增加下载进度、速度和异常提示，改进手机布局和自动刷新。 |
| 1.2.1 | 改进短暂网络故障时的重试与状态提示。 |
| 1.2.0 | 支持通过 MCP 搜索和管理订阅，1.1.0 及更早的镜像不含 MCP。 |
| 1.0.2 | 连接 COLAPT 和 qBittorrent WebUI 时忽略容器继承的 HTTP 代理设置。 |
