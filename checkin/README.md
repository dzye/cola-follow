# Cola 签到

[Chrome 扩展源码](chrome/)和飞牛接收器随 Cola 主仓库一起发布。扩展版本见 [manifest.json](chrome/manifest.json)。请按下方步骤生成本机专用扩展，配对目录包含密钥，请勿上传、分享或打包进 Docker 镜像。

## 每站独立设置

在已配对的 Chrome 中点击「扩展程序 → Cola 签到」打开自动签到页。管理台升级后，也可以在「多站选源 → 站点管理 → 自动签到」打开同一页面。第一次打开不会领取，八站默认全部关闭。勾选需要的站点，按北京时间设置各自的时分并保存。计划只存于当前 Chrome 配置文件，和站点的搜索、RSS 开关相互独立。新增站点需另行适配领取条件及权限。

- **仅核对八站**逐站查看登录态和当期记录，不提交领取请求，不访问 NexusPHP 签到页，不上报飞牛。打开首页本身可能触发站方每日登录奖励。
- **立即签到已开启站点**只对已保存开启的站点执行，忽略设定时刻，仍需先核对领取状态和防重记录。登录失效或遇到验证时，请在同一 Chrome 中自行处理，再用这个按钮检查。
- **定时执行**开启任一站后，Chrome 每分钟检查到期项，逐站在临时后台标签页执行。请勿切换到这些标签页。浏览器退出、电脑休眠时无法运行。当天恢复后会检查已过时间的站点，不补签过去的日期。保存已过时刻的计划可能当日触发。关闭全部开关会移除定时器。
- **防重**每次先确认站点当前可领，提交前保存本期锁。周签按北京时间周一换周，其他站按北京时间换日。页面已领、状态冲突、需验证、无响应或结果不明时不重复提交。同站切换账号仍共用防重记录。不要同时运行多份配置或清除扩展存储。
- **配对**定时和手动签到要求能连接飞牛。新版接收器支持八站。旧版六站接收器继续为原六站核准和持久化防重记录，烧包和 NovaHD 的防重和结果只保存在配对 Chrome 内。升级接收器时保留原数据目录和密钥。页面显示最近一次检查时间，历史记录不代表今天已签。

扩展只声明八个站点、已配对的内网主机及 `scripting`、`storage`、`alarms` 权限。管理台只能通过用户点击打开扩展页面，不能更改计划或触发领取。站点密码、Cookie、网页和验证字段值都留在浏览器。接收器仅核对固定的站点名、状态和数字证据。在仓库根目录运行 `node checkin/status.cjs` 可查看飞牛收到的记录。

### 配对和部署

打包时使用仓库内的 Web Awesome 静态文件，不需要 CDN。管理台入口默认匹配接收器同主机的 HTTP 8787 端口，可在 build 命令末尾追加该主机的管理台地址。使用 Node.js 22、Python 3.11 或以上版本和 Python 的 `cryptography` 库。部署一台浏览器时，按以下顺序配对。

1. 在 Mac 的仓库根目录运行 `node checkin/package.cjs init data/paired-checkin`。已配对时不要重复初始化。
2. 在飞牛建立独立的代码目录和数据目录。只复制 `checkin/__init__.py`、`checkin/bridge.py` 和 `checkin/bridge_server.py` 到代码目录的 `checkin/`，将 Mac 生成的 `data/paired-checkin/client.pub` 放在代码目录根部。不要复制私钥、扩展目录或站点数据。
3. 在内网容器中把代码目录只读挂到 `/probe`、专用数据目录挂到 `/report`，设置 `PYTHONPATH=/probe`。使用可写专用目录的非特权用户执行 `python3 -m checkin.bridge_server`，将容器 TCP 8799 映射至内网端口。不要转发到公网。服务无需挂载 Cola、Docker 或下载器的目录。
4. 经可信的 NAS 管理通道核实数据目录中唯一的 `peer-` 文件名，将去掉前缀的十六进制公钥保存至本机 `data/paired-checkin/server.pub`。只在首次配对时交换公钥。请求与响应分别使用配对密钥加密并核验，请保持两端系统时钟同步。
5. 用下列命令打包，替换为你的内网地址。在 Chrome 扩展管理页加载生成的 `Cola-Checkin` 目录。该目录包含配对凭据，不要分享或提交。更新扩展代码时只重新打包并在扩展页重新加载。

```sh
node checkin/package.cjs build data/paired-checkin "$(cat data/paired-checkin/server.pub)" http://192.168.1.20:39877
node checkin/status.cjs
```

停用时关闭或移除 Chrome 扩展并停止独立的接收容器。解除配对时替换受信客户端公钥，重启接收器，保留签到数据库以维持已有防重记录。

## 支持范围

| 站点 | 可执行动作 | 如何核实 |
| --- | --- | --- |
| COLAPT | 记录每日登录状态，领取可用的每周奖励 | 每周状态变为已领，有一条时间和金额匹配的新流水，余额可读时还要核对增量 |
| RetroToon | 从首页每日礼物提示进入签到页，只允许每日奖励卡片里的免费领取表单 | 核对本次奖励回执、刷新后的日历已领状态和积分余额。首页没有提示时只从 Attendance 入口查看日历 |
| BitPorn | 只点连续签到卡片中的免费 BON 按钮 | 按钮禁用并显示今日已领金额、天数加一、余额增加对应金额 |
| DigitalCore | 访问首页并读取连续登录天数 | 仅记录天数，不据此判断积分到账 |
| 烧包、NovaHD、LunaCD、LemonHD | 仅在首页明确显示待签时访问一次签到链接 | 刷新首页后显示已签和奖励金额 |

## 使用独立 Chromium 测试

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
