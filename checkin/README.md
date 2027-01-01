# Cola 签到

[Chrome 扩展源码](chrome/)和飞牛接收器随 Cola 主仓库一起发布。扩展版本见 [manifest.json](chrome/manifest.json)。请按下方步骤生成本机专用扩展，配对目录包含密钥，请勿上传、分享或打包进 Docker 镜像。

## 飞牛独立签到

0.3.x 起由 NAS 调度。本机扩展只负责设置计划、同步登录会话和显示记录，不再打开站点或执行领取。Mac 关机时，飞牛可在会话有效期内继续运行。站点可能要求重新登录或拒绝跨设备使用会话。

1. 在已配对的 Chrome 打开「多站选源 → 站点管理 → 自动签到」或「扩展程序 → Cola 签到」。0.3.3 版从完整八站计划升级时保留旧设置，新增三站默认关闭。先升级飞牛接收器与管理端，再重新加载 Chrome 扩展，允许新增的三站权限。核对勾选和时间，点击「保存到飞牛并同步」。新安装默认全关。
2. 飞牛每 30 秒检查到期站点，按北京时间先后执行。当日已有记录或已开始执行的任务不会因重启重放。COLAPT 另有周锁。LunaCD 打开免费入口前记录尝试，提交表单前再写一次性记录。回执不明时不重试、不补签。
3. 「同步登录状态」只同步已启用站点的会话。「刷新记录」不触发站点访问。首次保存后，Chrome 运行期间每 6 小时同步一次。已同步只表示飞牛接收了会话，是否有效以 NAS 实际检查为准。站点登录过期时，请在原浏览器重新登录并同步。
4. 关闭站点并保存会停止该站定时并移除 NAS 上的该站会话。仅关闭 Chrome 不会停用飞牛定时。切换站点账号前先停用该站，不要同时使用旧版扩展。

扩展声明 cookies、storage 和 alarms 权限。只有固定站点和配对 NAS 在授权范围内。会话通过配对密钥加密传输，并使用 NAS 本机生成的独立密钥加密写入 SQLite。登录会话可代表你访问站点，请将 /report 和备份视作敏感数据，限制完整目录的访问权限。禁用或退出浏览器不会撤销已同步的登录会话。

0.3.4 版为 CarPT 和 BTSCHOOL 加入未标 Secure 的 Cookie 匹配权限，也覆盖 BTSCHOOL 主域的 Cookie。扩展仍只按两个站点各自的 HTTPS 首页筛选登录会话，并加密同步到配对的飞牛。更新后请在 Chrome 重新加载扩展，再点击「同步登录状态」。

各站均由 NAS 通过 HTTPS 请求固定站点的接口或解析 HTML。运行期间无需 Chrome、Chromium 或 Playwright。站点要求登录、弹出额外验证或结构改变时停止，不回退到浏览器。LunaCD 在本机 NAS 用 Pillow 读取固定尺寸图片并比对字形，无法确定时跳过。识别模板来源为 [libgd 的 Giant 位图字体](https://github.com/libgd/libgd/blob/master/src/gdfontg.c)，原字体署名保留在 recognize.py。

### 使用独立接收器镜像

主程序与签到接收器分别升级。`mikey9302/cola-follow:checkin-0.3.4` 包含十一站签到及每日访问支持，无需安装浏览器或复制 Python 源码。首次配对按下方步骤 1 生成公钥。将 `client.pub` 放在当前目录的 `code/`，预先建立仅 UID 1000 可读写的 `state/`，启动后继续步骤 4 和 5。

```sh
docker run -d --name cola-checkin-bridge --restart always \
  -p 39877:8799 \
  --mount type=bind,src="$PWD/code/client.pub",dst=/probe/client.pub,readonly \
  --mount type=bind,src="$PWD/state",dst=/report \
  mikey9302/cola-follow:checkin-0.3.4
```

端口仅供受信局域网访问。升级前先停止旧接收器并备份，沿用原配对公钥、状态目录和端口，避免两个实例同时调度。源码构建在仓库根目录执行 `docker build -f checkin/Dockerfile .`。

### Cola 2.0 的本地核验接口

默认命令用于独立签到。如需任务中心或动画订阅的站内核验，按以下方式调整上方同一个接收器的启动命令。

- 为接收器创建 UID 1000 专用的通信目录，权限设为 0700。接收器挂载到 `/control`，另加 `-e CHECKIN_DATA=/report -e COLA2_ATTENDANCE_SOCKET=/control/attendance.sock`，在镜像名后指定 `python /opt/cola/receiver.py`。
- Web 服务以相同 UID 只读挂载这个通信目录，设置相同的 `COLA2_ATTENDANCE_SOCKET`。不要把接收器状态库、配对文件或会话密钥挂进 Web 容器。
- 使用过旧版源码挂载的部署需要核对挂载项，避免旧文件遮盖镜像内置代码。保留状态目录和原配对公钥。

### 配对和部署

打包时使用仓库内的 Web Awesome 静态文件，不需要 CDN。管理台入口默认匹配接收器同主机的 HTTP 8787 端口，可在 build 命令末尾追加该主机的管理台地址。本机打包使用 Node.js 22。飞牛使用 Python 3.11 或以上版本，安装 `cryptography` 和 `Pillow`。部署一台浏览器时，按以下顺序配对。

1. 在 Mac 的仓库根目录运行 `node checkin/package.cjs init data/paired-checkin`。已配对时不要重复初始化。
2. 在飞牛建立独立的代码目录和数据目录。在代码目录建立 `checkin/`，复制同名源码目录中的 `__init__.py`、`bridge.py`、`bridge_server.py`、`nas.py`、`admin.py`、`direct.py`、`http_api.py`、`http_retro.py`、`recognize.py`、`core.py`、`nexus.py`、`retrotoon.py` 并保留 `chrome/stations.json` 的相对路径，将 Mac 生成的 `data/paired-checkin/client.pub` 放在代码目录根部。不要复制桌面私钥、扩展配对目录或个人浏览器目录。
3. 在内网容器中把代码目录只读挂到 `/probe`、专用数据目录挂到 `/report`，设置 `PYTHONPATH=/probe`。使用可写专用目录的非特权用户执行 `python3 -m checkin.bridge_server`，将容器 TCP 8799 映射至内网端口。不要转发到公网。服务无需挂载 Cola、Docker 或下载器的目录。
4. 经可信的 NAS 管理通道核实数据目录中唯一的 `peer-` 文件名，将去掉前缀的十六进制公钥保存至本机 `data/paired-checkin/server.pub`。只在首次配对时交换公钥。请求与响应分别使用配对密钥加密并核验，请保持两端系统时钟同步。
5. 用下列命令打包，替换为你的内网地址。在 Chrome 扩展管理页加载生成的 `Cola-Checkin` 目录。该目录包含配对凭据，不要分享或提交。更新扩展代码时只重新打包并在扩展页重新加载。

```sh
node checkin/package.cjs build data/paired-checkin "$(cat data/paired-checkin/server.pub)" http://192.168.1.20:39877
node checkin/status.cjs
```

停用时先关闭站点并保存，核实计划已关闭，再停用扩展和接收容器。解除配对时替换受信客户端公钥，重启接收器，保留签到数据库以维持已有防重记录。

## 支持范围

| 站点 | 可执行动作 | 如何核实 |
| --- | --- | --- |
| COLAPT | 每日登录奖励和每周签到分别加锁，分别请求 | 核对当天登录日期和奖励。周签核对周起点、领取时间、金额和余额增量，跨日不重复计入 |
| RetroToon | 从首页每日礼物提示进入签到页，只允许每日奖励卡片里的免费领取表单 | 核对本次奖励回执、刷新后的日历已领状态和积分余额。首页没有提示时只从 Attendance 入口查看日历 |
| BitPorn | 只领取明确的免费固定 BON，抽奖或其他奖励跳过 | 核对当日记录、金额、连续天数加一和 BON 余额增量 |
| BTSCHOOL | 已登录首页存在唯一的同站 `index.php?action=addbonus` 入口时，每日最多请求一次 | 只按明确的当日签到回执记录魔力。无入口和回执时不推断已签 |
| CarPT | 首页显示「签到得魔力」时访问一次 `attendance.php` | 首页显示「签到已得」及金额，已签到不再提交 |
| C411 | 仅访问 `/user/profile`，不使用搜索密钥 | 登录跳转视为失效。若返回通用页面框架，须额外核对匿名访问受限。只记访问，不激活奖励或计算 Zen |
| DigitalCore | 请求用户状态接口 | 仅当 claimedToday 为真时记录七天周期中的天数，不推断积分金额 |
| 烧包、NovaHD、LunaCD、LemonHD | 仅在首页明确显示待签时访问一次签到链接 | 刷新首页后显示已签和奖励金额 |

在飞牛接收器容器里执行 `python3 -m checkin.admin audit` 可核对登录和奖励状态，仅更新检查结果。不会提交领取，也不会访问直接签到的 NexusPHP 入口。站点可能对访问本身发放登录奖励。

## 使用独立 Chromium 测试（仅供开发）

这是另一种单次验证入口。需要在临时浏览器里登录，程序只在同一次运行中通过内存恢复会话，退出后不保留登录文件。这个入口使用独立的防重文件，不读取上面的飞牛配对记录。同一账号不要同时运行两种入口。

在仓库根目录使用 Python 3.11 或以上版本和独立虚拟环境。交互运行需要图形桌面。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install playwright==1.56.0
.venv/bin/python -m playwright install chromium
.venv/bin/python -m checkin.probe colapt ptsbao novahd retrotoon bitporn digitalcore lunacd lemonhd
```

默认只读取页面。登录或访问本身可能触发站点发放每日奖励。登录后请回到相应首页，COLAPT 需回到核子可乐页面。若本轮只想尝试领取 COLAPT 周签，可以运行以下命令。

```sh
.venv/bin/python -m checkin.probe colapt --claim colapt
```

只有明确列入 `--claim` 的站点才会尝试领取。每个站点需单独指定。浏览器重启前后状态必须一致，遇到验证码、登录失效或页面含义不明时跳过。程序不尝试补签、抽奖、购买或兑换。

提交前在 `data/checkin-trial/` 独占创建对应的 `.attempt` 文件。超时只会重新读取站点状态，不会重发。记录不会自动过期。只有核对上一轮站点流水并确认已进入新周期后，才应使用 `--attempts` 指定新的运行目录。

## 离线测试

```sh
python3 -B -m unittest discover -s checkin/tests -q
node --test checkin/tests/test*.cjs
CHECKIN_BROWSER=/usr/bin/chromium .venv/bin/python -m checkin.tests.browser_fixture
CHECKIN_BROWSER=/usr/bin/chromium .venv/bin/python -m checkin.tests.extension_fixture
CHECKIN_BROWSER=/usr/bin/chromium .venv/bin/python -m checkin.tests.extension_e2e
```

浏览器用例使用合成页面，实站到账需单独核实。端到端用例使用支持加载解压扩展的 Chromium、Node.js 和安装了 `cryptography`、Playwright 的 Python，每次生成临时配对并启动仅监听回环地址的测试服务。
