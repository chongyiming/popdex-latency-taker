# PopDEX 延迟吃单程序

按 [PROMPT.md](PROMPT.md) 开发。已完成：**M1 测速 + 录数据**（只读）、**M3 下单模块和工具**（代理密钥、授权、下单检查、一键平仓；2026-12-20 测试网 `check` 全部通过，结果见 [docs/DOC_CHECK.md](docs/DOC_CHECK.md) 第 5 节）、
**M4 策略和 live 模式**（测试网和主网小额都跑过；步骤和结果见 [docs/LIVE.md](docs/LIVE.md) 第 9 步）。
按你的决定跳过了 M2（只看信号不下单的 shadow）。

**策略在 2026-12-24 换过一次**：现在模仿 PopDEX 账户 0x1986，几秒内进出的延迟套利，规则写在 [docs/RULES.md](docs/RULES.md)。以前复制的配置要先用 `new-config` 换成新格式。2026-12-24 起在主网小额跑，2026-12-27 起做 31 个币（步骤见 [docs/LIVE.md](docs/LIVE.md) 9.7；想在 7 个和 31 个之间换，见 9.10）。

## 安装

需要 Python 3.11 或更新（服务器上建议用 3.12）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -t .
```

## 只读命令

```bash
python -m popdex_taker symbols                 # 列出 PopDEX 品种参数（tick、lot、最小数量）
python -m popdex_taker probe --duration 600    # 测延迟，报告存到 reports/
python -m popdex_taker record                  # 一直录数据，Ctrl-C 或 SIGTERM 停止
python -m popdex_taker summary --date 2026-12-20   # 检查录下的数据：缺口、断线、速率
python -m popdex_taker backtest                # 用录下的主网数据回测，按真实下单速度（docs/LIVE.md 9.2）
```

## 交易相关命令（步骤见 [docs/LIVE.md](docs/LIVE.md)）

```bash
# 把以前复制的旧配置换成新格式（账户、金额、亏损上限照搬，旧文件另存；不联网）
python -m popdex_taker --config config/local_mainnet.yaml new-config
# 在服务器上（用代理密钥）
python -m popdex_taker agent new | show | status | revoke-self
python -m popdex_taker check [--symbol BTCUSDT]    # 最小数量真实下单，检查各环节并计时
python -m popdex_taker send-speed [--repeat 3]     # 发空交易（noop），测闲多久以后第一笔会变慢
python -m popdex_taker kill [--all]                # 撤掉所有挂单、平掉所有仓位
python -m popdex_taker live --live [--duration S]  # 实盘（只由你启动；配置里还要 live.enabled: true）
python -m popdex_taker report [--date YYYY-MM-DD] [--days N]  # live 日报（--days 2：两天合在一起）
# 在你自己的电脑上（浏览器钱包签名）
python -m popdex_taker wallet approve-agent | revoke-agent | extend-agent | create-subaccount | to-subaccount | from-subaccount
```

命令前加 `--network testnet` 就用测试网；也可以在配置的 `account.network` 里写。

- 默认读 `config/local.yaml`，没有就读 `config/example.yaml`。要改参数，复制一份 `config/local.yaml` 再改；也可以用 `--config` 指定。
- AWS 东京的部署步骤见 [docs/SETUP.md](docs/SETUP.md)：代码放在私有 GitHub 仓库，机器上 `git clone` 后运行 `bash deploy/setup_ec2.sh` 就装好了。
- 开工前的文档核对结果见 [docs/DOC_CHECK.md](docs/DOC_CHECK.md)。

## 录下的数据

按 UTC 小时切分的 gzip 文件：`data/<日期>/<数据流>_<日期>T<小时>.jsonl.gz`。每个文件第一行是说明（字段名），之后每行一条数据。时间单位：`recv_us` 是本机收到时间（微秒），交易所时间都是毫秒。

| 数据流 | 每行字段 |
|---|---|
| `bn_bbo` | 收到时间、品种、买一价、买一量、卖一价、卖一量、T（撮合时间）、E（事件时间）、u（更新编号） |
| `pd_books1`、`pd_books5` | 收到时间、品种、区块号、data.ts（撮合引擎时间）、ts（推送时间）、买盘 `[[价, 量], …]`、卖盘 |
| `pd_trade` | 收到时间、品种、区块号、推送时间、成交编号、价格、数量、方向（吃单方）、成交时间 |
| `events` | 连接、断开、错误等事件，每行一个 JSON 对象 |

另外，每次启动录制会把当时的品种参数存到 `data/meta/symbols_<时间>.json`，回测时用当天的 tick 和 lot。

价格和数量保留交易所给的字符串，不转浮点数。

## 代码结构

```
popdex_taker/
  config.py            配置（YAML → 带检查的数据类，拼错的键会报错）
  feeds/               行情：币安 bookTicker、PopDEX 盘口和成交、自动重连
  storage.py           按小时切分的 gzip 文件
  feed_stats.py        延迟、缺口、每区块推送次数等统计（测速和数据检查共用）
  modes/record.py      录数据
  modes/backtest.py    回测：录下的数据 + 策略本身的代码，单子晚 k 个区块落地
  tools/latency_probe.py   测速
  tools/record_summary.py  检查录下的数据
  tools/netinfo.py     握手、HTTP 往返、时钟、EC2 可用区
  chain/encode.py      订单参数、合约调用编码、回执事件解码（对过 PopDEX 文档的样例）
  chain/signer.py      代理密钥、交易签名（EIP-155）、主钱包签名（EIP-712，0x7f 交易）
  chain/client.py      REST 和 RPC：读限频头，429 停下等待，403 停止
  chain/orders.py      下单、撤单、平仓、kill、对账
  tools/trading.py     agent、kill 命令
  tools/order_check.py check 命令
  tools/send_speed.py  send-speed 命令（闲置后第一笔发送测速）
  tools/landing.py     landing 命令（不下单：出信号时发空交易，看落在第几块，主网也能测）
  tools/wallet.py      wallet 命令（本机签名页面）
  tools/new_config.py  new-config 命令（旧配置换成新格式）
  strategy/signal.py   报价、盘口，什么价开仓、什么价平仓
  strategy/fair.py     平时的买一价和卖一价：60 秒比例中位数（不含最新样本）
  strategy/market.py   每个币最新的报价、盘口和平时的价（live、landing、回测共用）
  strategy/position.py 订单、每一轮开平仓、每个币的状态
  strategy/engine.py   策略引擎：开仓、补单、平仓、对账、1/5/30 秒结果（不碰网络，测试用假时钟）
  strategy/names.py    日志里各种原因的中文名
  risk.py              额度、日亏损、被拒次数、写入额度、429 暂停
  journal.py           live 日志（每天一个 JSONL）
  loop_lag.py          程序卡顿：每 10 毫秒看一次表，记下晚了多久（分清是我们慢还是币安慢）
  modes/live.py        live 命令：启动检查、行情和推送、发单、对账、停止时撤单全平
  tools/report.py      report 命令（日报：盈亏、币安延迟、程序卡顿、开仓落在第几块和 k）
config/example.yaml    全部参数
deploy/                AWS 一键安装（setup_ec2.sh）、启动录制服务（start_recorder.sh）、systemd 服务文件
docs/                  策略规则（RULES.md）、实盘步骤（LIVE.md）、部署说明、文档核对
tests/                 单元测试（包括用本机假服务器跑的端到端测试；tests/fake_popdex.py 和 fake_binance.py 是假的交易所）
```

和 PROMPT.md 第 9 节的建议结构相比：代码放在 `popdex_taker/` 包里而不是 `src/`，下单模块叫 `chain/`（不是 `exec/`），工具做成子命令（`python -m popdex_taker probe`），这样导入更简单。策略在 `strategy/`，风控在 `risk.py`。

## 安全

- 代理密钥只从权限 600 的本地文件读取（别人能读就拒绝），不打印、不写日志、不进 git（`.gitignore` 已排除）。
- 主钱包私钥不进程序：主钱包的操作在你自己电脑的浏览器钱包里签名。
- 所有订单都开自成交保护（stpMode = CancelTaker）。
- 只访问官方接口：`api.popdex.xyz`、`ws.popdex.xyz`、币安 `fstream.binance.com` 和 `fapi.binance.com`。遇到 403 或 Cloudflare 人机验证就停下，不重试、不绕过；遇到 429 按 Retry-After 等待。
