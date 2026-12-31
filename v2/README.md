# Cola 2.0 开发预览

多账号 MCP 与 RC2 独立验收 · 入口为我的账号 → 我的 Agent。

仅面向本机。新版代码、依赖、卷、Cookie 和构建产物均独立。默认情况下，目录外的管理密码、站点和下载器配置不会导入。默认提供两组本地片库，操作可持久化，下载使用本机模拟账本。第十阶段增加了可选的站点和 qBittorrent 接入。请勿与旧版共用下载器、数据卷或任务目录。请使用开发专用密码。

历史追更、监听、未决回执与增量回退

历史补证与增量接管演练 · 接管与回退演练 · 显式离线工具 cola2.handover 依赖同版本旧应用源码，共享写入锁上线前不得启用生产接管。

第十阶段范围与验收 · 接入配置与限制

整季选集、追更、换源及保种保护。外部站点默认禁用合集及换源。升级前先停止新版并备份新版数据目录。004 迁移保留个人记录与共享占位，清空短期搜索和核验票据。已有自动订阅不自动获得换源权限。

站点、下载器与目录配置 · 管理员打开 /admin/connections。NAS 浏览使用可选的 compose.browse.yaml。升级前备份完整新版卷，保留 connections.key。

异常做种管理与证据导入 · 管理员打开 /admin/seed-issues，只读快照由 COLA2_SEED_AUDIT_FILE 指定。

站方保种同步 · 可选 COLA2_SEED_SYNC_FILE 接入四站个人记录与 Tracker，只读，默认关闭。

统一站点登录态与八站验证 · 共享模式需要新版接收器和私有 Unix 套接字。

八站保种查询 · 迁移缺口复核。RetroToon 仅查询待处理 H&R。

## 本机启动

使用默认样本体验时，在启动服务的终端先执行 `unset COLA2_CONNECTORS_FILE`。升级第九阶段体验库前请停掉新版并备份整个 `v2/.runtime`。升级会使临时核验失效，原体验订阅暂停，需要移除后重新核验并订阅。

在仓库根目录执行。要求 macOS 或 Linux、Node 22、Python 3.12 或 3.13，Python 链接的 SQLite 至少为 3.51.3。当前使用本地文件锁和 WAL，存储目录应放在本机磁盘。

```sh
cd v2
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
npm --prefix web ci --ignore-scripts
npm --prefix web run build
.venv/bin/python -m uvicorn cola2.api:app --host 127.0.0.1 --port 18779 --workers 1 --no-access-log --no-proxy-headers
```

如果使用 uv 创建的环境，安装依赖可用 `uv pip sync requirements-dev.txt`。本次工作区已装好 v2 依赖并完成构建，直接在 v2 下执行最后一行即可。启动后访问 [本地预览](http://127.0.0.1:18779/)。首次设置从 `v2/.runtime/setup-code` 读取本机凭据，提交成功后该文件被移除。按 Ctrl+C 停止。下次仍使用同一目录。前端修改后需要重新构建，服务通过同源静态目录提供页面。

1. 建立首位管理员后登录，从首页「系统管理」或账号菜单进入「用户管理」。新建普通成员后，凭据只在该次响应中展示，有效期 30 分钟。
2. 另开一个独立浏览器上下文，用登录页「激活账号或重置密码」激活成员。
3. 一个账号在「找资源」搜索“远岸”，选择仅补第 8 集。另一个账号从第 8 集订阅。两边各有一条个人记录，管理员在「任务中心 → 系统任务」只看到一项共享交付。
4. 服务异常先看 [健康检查](http://127.0.0.1:18779/healthz)。WRITER_BUSY 表示已有持锁者。INVALID_VOLUME 或 UNKNOWN_DATABASE 时检查目录归属，不要清库或改挂旧卷。SQLITE_VERSION 时更换 Python 运行库。诊断模式关闭业务 API。

管理员可从「系统管理 → 站点管理」添加模板或自定义站点。把备用片库的优先级改为 5，在「找资源」同时选择两个本地来源，搜索“远岸”即可比较排序。前往「我的订阅」调整起点、来源和执行方式，手动检查后在「任务中心」查看本人结果。删除订阅保留下载记录，不会停止共享任务。

## Docker

只在 v2 下构建。`docker compose config --quiet` 可校验项目配置。默认 Dockerfile 用 Node 阶段构建前端。镜像源不可用时，先在本机完成上面的前端构建，再执行以下命令。

```sh
docker compose build --build-arg UI_SOURCE=prebuilt preview
docker compose up -d --no-build preview
docker compose exec preview cat /service/.runtime/setup-code
```

项目名为 `cola2-sandbox`，仅发布回环端口 18779，使用独立命名卷。请勿与本机版同时占用该端口。`docker compose down` 停止预览并保留卷。无须修改上级目录的 Compose 或挂载现有 NAS 数据。

## 测试

```sh
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/ruff check cola2 tests
npm --prefix web run build
```

浏览器测试需 Playwright 与 Chromium，可使用独立 Python 环境。先构建 web，确保 18779 空闲。在 v2 下执行下列命令。测试自动创建空目录，一次运行一个目录。使用非默认浏览器安装位置时设置 CHROMIUM_BIN。

```sh
export PYTHONPATH="$PWD"
export COLA_TEST_DIR="$(mktemp -d)"
.venv/bin/python tests/browser.py serve &
preview_pid=$!
trap 'kill "$preview_pid" 2>/dev/null || true' EXIT
for attempt in $(seq 1 30); do
  curl -fsS http://127.0.0.1:18779/healthz && break
  sleep 1
done
python3 tests/browser.py
```

使用单独终端运行，结束时关闭该测试终端。测试截图与合成库在 COLA_TEST_DIR，勿公开其中的数据库。实际验收使用管理子进程生命周期的测试工具，结束后已停止服务。

## 目录

- `cola2/api.py` 组装服务、请求防护、错误响应和前端路由。`db.py` 负责独占启动、版本检查和 SQL 迁移。
- `cola2/identity.py` 管理账号、授权与审计。`delivery.py` 负责候选核验、个人记录、共享占位、发送与回执核对。
- `sites.py` 管理站点授权，`catalog.py` 处理搜索与核验，`connectors.py` 绑定独立凭据，`subscriptions.py` 管理追更。协议解析与下载器客户端位于 `cola2/legacy/`，运行时不导入旧工程。
- `packs.py` 核对真实文件索引、优先级、命名与分集进度。`switching.py` 处理停滞采样、换源与中断保护。`protection.py` 处理每站共用的做种下限、库存核对与个人锁定。
- `web/src/sera` 为官方组件源码、[来源摘要](web/src/sera/sources.json)及 [MIT 许可](web/src/sera/LICENSE)。登录沿用第八阶段适配结论，改为用户名、中文校验及显隐文案，通用字段复用 Login 的输入样式。搜索使用受控值与显式提交。筛选复用 ComboBox，导航与菜单使用 Navbar、Dock、Dropdown。无第二套 UI 库。
- 第九阶段范围与验收

## 第十阶段 · 任务中心与签到

本轮说明与验收 · [接收器可选入口](receiver.py)

新版数据库启动时执行 005 迁移。升级前停止新版并备份独立数据目录。默认不接入签到接收器。个人任务位于 `/tasks/me`，管理员可进入 `/tasks/system?view=plans`。未接入时仍可使用追更和交付。外部下载器启用后，后台会只读核对既有交付。

签到接入使用独立接收器镜像、同一套 Chrome 配对和一个专用 Unix 套接字。新版 Web 容器只挂载通信目录，不挂载接收器的登录态、密钥、状态库或旧版数据目录。只在计划切换的接收器上使用可选入口，不要和现有接收器并行调度。详细隔离要求和复现命令见本轮说明。

## 第十阶段 · 监听、补种与清理

入口、配置与验证 · [维护业务用例](tests/test_maintenance.py)

新版启动自动升级到 006。升级前先停止新版并备份独立数据目录。不会读取旧版任务。个人从「我的订阅 → 资源监听」和「下载记录 → 文件清理」进入，管理员从「系统管理 → 自动补种」进入。个人执行记录和系统记录分别归入任务中心。默认监听仅搜索，自动补种与清理均关闭。对接外部下载器之前请先核对站点义务、独立目录和挂载标记。只有测试隔离卷可用于上述合成联调，勿将原媒体目录挂给测试实例。

## 第十阶段 · 影视资料、媒体刮削、字幕和通知

配置、入口与验收证据 · [回归用例](tests/test_media.py) · [浏览器验收](tests/media_browser.py)

升级前备份并停止 v2 实例，按上文更新依赖和前端构建。007 迁移仅在 v2 专用卷执行。默认不配置外部服务或媒体卷，不会继承旧版的定时任务、凭据或推送目标。仅使用内置样本时，另请清空当前启动终端的 COLA2_SUBTITLE_MEDIA_ROOT、COLA2_SUBTITLE_QB_ROOT 和 COLA2_FNOS_API。字幕检查需 FFmpeg / ffprobe，压缩包需 libarchive，硬字幕抽样需 Tesseract 及简繁体中文语言包。v2 Dockerfile 已包含这些运行依赖。

## 第十阶段 · 下载后自动入库

配置、业务规则和验收 · [隔离回归](tests/test_pipeline.py)

008 仅升级新版数据卷。管理员在「媒体刮削 → 自动入库」启用，默认关闭。需要独立的下载映射、媒体卷、media.import_folder、TMDB 和字幕源配置，以及开启自动索引的独立飞牛影视库。个人在「消息通知」订阅「飞牛入库完成」。新版自身负责调度，无需测试脚本。每个选中的视频复制一份到媒体库，下载源保留做种。

`media.import_publish` 默认为 `directory`，整目录发布。若 SMB 只允许单个文件改名且媒体库忽略 `.part`，可用 `video_last` 先写附件、最后发布视频。切换前暂停计划，重载配置后重新确认。详见原生自动入库真实联调。

从 v2 目录可运行 `python -m unittest discover -s tests -p test_pipeline.py`。将环境变量 COLA_TEST_NORMAL_INTERVALS 设为 1，可在模拟外部服务的条件下等待真实下载状态轮询、稳定期和通知工作线程。

## 009 · 个人下载记录与共享保护

在「下载记录」选择「仅删除我的记录」并确认。保留订阅、做种、文件、去重占位和共享保护。即使所有人移除个人记录也不会自动释放空间。升级前停掉新版并备份完整新版卷，原有记录默认可见。

共享资源退订与个人记录删除包含独立 qBittorrent 复验步骤。测试支持 `--isolated --maintenance shared-single` 和 `shared-pack`。可用 `COLA2_LAB_BASE` 指定已包含当前依赖的本机 `cola2-local` 镜像。

## 管理员共享资源回收

右上角账号菜单 → 系统管理 → 共享资源回收。仅处理新版托管、全部个人记录已隐藏且相关订阅均已移除的整份下载任务。管理员安全检查后五分钟内可以确认，待核对的请求不会自动重发。沿用现有挂载与保种授权，不自动开启清理。复验用例为 `reclaim-single` 和 `reclaim-pack`。

操作、保护条件和隔离验收

## 010 · 旧数据库副本与历史任务认领

离线操作和核对范围 · [隔离回归](tests/test_migrate.py)

使用 `python -m cola2.migrate` 显式采集快照、预览和确认。仅面向独立私有新目录。迁入记录的实例处于 rehearsal 模式，只允许登录和只读核对，不加载外部连接或启动执行器。正常新装不会自动发现或迁移旧库。
