# 可乐追剧 · 飞牛 NAS Docker 项目

搜索 COLAPT 的电视剧或番剧，选中一季后订阅新集，并通过 NAS 上现有的 qBittorrent 自动下载到该季指定目录。

1.3.0 新增下载进度、速度和异常提示，修复搜索结果重叠、长文件名溢出、组件图标缺失和自动刷新丢失焦点。桌面端保留双栏布局，手机端使用单栏和侧滑菜单。

1.2.1 改进了短暂网络故障时的重试与订阅状态提示。1.2.0 起支持局域网 Agent 使用 MCP 搜索和管理订阅，Agent 使用单独的访问令牌。旧版 `dist/` 安装包和 1.1.0 及更早的镜像不包含 MCP。实现原理和 Hermes 配置步骤见 [MCP 接入与开发说明](docs/MCP接入与开发说明.md)。

## 安装

### 从 Docker Hub 安装

本版镜像为 `mikey9302/cola-follow:1.3.0`，支持 `linux/amd64` 和 `linux/arm64`，Docker 会自动选择当前机器的架构。下载本仓库的 `compose.hub.yaml` 后，在文件所在目录执行：

~~~sh
docker compose -f compose.hub.yaml pull
docker compose -f compose.hub.yaml up -d
docker logs cola-follow
~~~

访问 `http://NAS局域网IP:8787`，首次管理密码在容器日志中。升级前确认并备份当前数据卷；若已有容器使用 `cola-follow-data` 数据卷，应继续使用同一个卷。更新时修改原有 Compose 项目的镜像版本并增加 `8788:8788` 映射，再拉取镜像并重新创建容器；不要删除数据卷，也不要同时运行两个使用相同数据的 Cola 容器。

### 旧版离线安装包

### 飞牛 Docker 图形界面

1. 在飞牛的 Docker 设置中查看系统架构。**x86_64** 选择 **amd64**，**aarch64** 选择 **arm64**。
2. 将项目压缩包解压到 NAS 上的项目目录。
3. 在 Docker 的本地镜像中导入 images/cola-follow-linux-你的架构.tar。
4. 在 Docker → Compose 中创建项目，选择项目目录和其中的 compose.yaml，然后启动项目。
5. 浏览器打开 http://NAS局域网IP:8787。
6. 首次管理密码写在 cola-follow 容器日志中。打开后即可连接 COLAPT 和 qBittorrent。

项目不需要额外安装 Python。预构建镜像附在压缩包内，NAS 可以离线导入后启动。
首次登录前若漏看了日志，可运行 `docker exec cola-follow cat /data/admin-password` 读取初始密码。首次登录成功后，程序会将它改存为密码哈希；之后可在“连接设置 → 管理密码”中设置自己的长密码。密码至少 12 个字符，建议使用容易记住的短句。登录默认在空闲 12 小时或累计 24 小时后失效；登录页可选“记住我 7 天”。会话在数据卷中只保存令牌摘要，改密码会注销其他会话。

设置自定义密码后，`/data/admin-password` 保存的是密码哈希，无法从文件中还原。如果忘记密码，在有 Docker 权限的终端删除该文件并重启容器：

~~~sh
docker exec cola-follow rm /data/admin-password
docker restart cola-follow
~~~

重启后容器会生成并在日志中显示新的初始密码；配置和订阅数据会保留。

### 通过飞牛 SSH

进入解压后的目录，确认架构后运行：

~~~sh
./install.sh
~~~

脚本会导入对应架构的本地镜像并启动 Compose 项目。当前安装包支持 x86_64/amd64 和 aarch64/arm64。

### 数据目录权限问题

如果容器日志出现 sqlite3.OperationalError: unable to open database file，通常是手动绑定到 /data 的 NAS 文件夹不允许容器用户写入。

推荐从 Docker → Compose 创建项目，并使用本项目的 compose.yaml。它会创建一个由 Docker 管理的数据卷 cola-follow-data，映射到容器 /data；不需要再通过容器创建向导添加本地路径。

如果要手动创建容器并绑定 NAS 文件夹，镜像进程使用 UID/GID 1000:1000，适合绑定到 /vol2/1000 下由该用户拥有的目录。Docker 界面中的“读写”只是挂载模式，不会自动修改 NAS 文件夹的所有者或 Unix 权限。

1.0.2 会忽略容器继承的 HTTP 代理设置，直接连接 COLAPT 和 qBittorrent WebUI，避免代理环境变量导致 TLS 握手失败。

## 首次设置

在 COLAPT 的账号设置中创建 API Key，并为它启用 **read**、**download** 两项权限。设置页的“验证连接并保存”会验证站点读取权限和 qBittorrent WebUI 连接。

qBittorrent 的 URL 填写 NAS 上追剧容器可访问的 WebUI 地址，例如 http://NAS局域网IP:8085。填写 WebUI 用户名和密码。下载路径必须是 qBittorrent 自己能写入的路径。比如，qBittorrent 的容器把 NAS 下载目录挂载到 /downloads，这里就填写 /downloads/电视剧/剧名。

如果 qBittorrent 使用独立 Docker 容器，网络设置须允许 cola-follow 容器访问它的 WebUI。如果 qBittorrent 装在飞牛系统中，填写 NAS 的局域网 IP 和对应端口。

在“参数设置”中可以保存多个有名称的下载目录预设。新建订阅时选择一个父目录后，表单会自动追加所选作品名作为专属子目录，也可以直接编辑最终路径。预设路径要填写 qBittorrent 容器内可见的路径；同一订阅每集都会提交到这个最终目录。qBittorrent 5+ 使用“不创建内容子目录”，并通过文件重命名 API 把种子内部子目录中的文件移到剧名目录；整理后的文件名会加季集号和原目录信息以降低重名风险，整理失败会显示在下载记录中。应用不会重写原始种子元数据，因此不会改变种子 infohash。

创建订阅时还可选择季号、清晰度偏好，以及只追新集或从指定集补齐。清晰度可多选；系统按 2160p、1080p、1080i 等顺序选择起始集实际存在的最高档，并锁定整季清晰度。后续集若有其他可选清晰度、但没有锁定档，会在管理页弹出提示并保留醒目标记，继续等待锁定档，不自动切换。未勾选清晰度时接受任意档位，但仍按起始集锁定整季。默认“只追新集”会先读站内已发布且能识别季集的版本，从其最高集数之后开始。第一轮检查完成后会固定这个起点。

下载记录会显示 qBittorrent 返回的进度、速度和状态。下载器暂时无法连接时，页面会标明上次查询结果。

qBittorrent 5.0 及以上支持逐个任务指定“不创建内容子目录”，程序会使用该选项。4.6 等旧版 WebUI API 没有这个逐任务参数；如果希望任务不再额外创建顶层目录，需要在 qBittorrent 下载设置中关闭全局“创建子文件夹”选项，这会同时影响 qBittorrent 中其他任务。订阅时只保存最终目标路径；qBittorrent 在首个种子任务提交时创建实际目录，因此需要对所选父目录有写权限。

遇到合集同时包含旧集和新集时，会跳过合集，等待单集版本，避免让下载器重复写入已有集。无明确季集信息的版本也会略过。

## 数据与网络

- SQLite 数据库、管理密码和连接设置都保存在 Docker 命名卷 cola-follow-data 中。
- API Key 和 qBittorrent 凭据保存在此数据卷中。只授予 NAS 管理员访问该卷的权限。
- Web 管理端口是 8787。默认应在可信的家庭网络中访问。
- MCP 端口是 8788。需要在管理页为每个 Agent 创建独立令牌；HTTP 令牌会在网络中明文传输，仅在可信局域网使用，外网使用 HTTPS 反向代理或 VPN。
- 自动检查间隔可在设置页更改，范围为 1 至 1440 分钟。
- 站点搜索和种子文件读取遇到短暂网络中断时，会进行最多三次请求；仍失败时保留待处理任务，按检查间隔继续重试。前两轮显示“等待重试”，连续三轮失败会显示“检查异常”，恢复后自动清除。证书、账号权限等需要处理的错误仍会直接提示。
- 某一集暂时无法获取种子时，会保留任务并尝试其他集；为避免故障时过度请求，每个订阅在同一轮最多跳过两个暂时失败的任务。
- 向站点签发下载链接和向 qBittorrent 提交任务的 POST 不在单次请求内自动重发；提交结果不确定时，后续检查会先核对下载器，避免重复任务。
- 应用只负责发现新发布的种子并添加到 qBittorrent。实际的路径与文件由 qBittorrent 管理。
- 计划从外网访问时，使用 HTTPS 反向代理或 VPN；不要直接把 8787 的 HTTP 端口暴露到公网。

## 界面与组件

管理界面按项目根目录的 `DESIGN.md` 使用 Notion 风格参考。按钮、文本/数字输入、选择框、复选框和弹窗使用 Web Awesome 3.16.0；所需组件及主题样式已放在 `app/static/vendor/webawesome/` 并由应用本地提供，运行时不依赖 CDN，适合 NAS 离线部署。表单字段仍由标准 HTML `<form>` 组织，Web Awesome 表单组件负责可见控件及其交互。

## 目录

~~~text
compose.yaml
Dockerfile
install.sh
images/
  cola-follow-linux-amd64.tar
  cola-follow-linux-arm64.tar
~~~

## 开发

本地运行需要 Python 和项目依赖：

~~~sh
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
DATA_DIR=/tmp/cola-follow-data
export DATA_DIR
python -m app.server
~~~

容器构建命令：

~~~sh
docker build -t cola-follow:mcp-dev .
~~~

源码的 `compose.yaml` 使用这个开发镜像，并开放 8787（网页）和 8788（MCP）。新镜像构建时需要下载依赖，运行时不需要再下载。
