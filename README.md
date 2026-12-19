# PopDEX 延迟吃单程序

按 [PROMPT.md](PROMPT.md) 开发。现在完成的是 **M1：测速 + 录数据**。这一步只读行情，不需要密钥，也不会下单。

## 安装

需要 Python 3.11 或更新（服务器上建议用 3.12）。

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
python -m unittest discover -s tests -t .
```

## 四个命令

```bash
python -m popdex_taker symbols                 # 列出 PopDEX 品种参数（tick、lot、最小数量）
python -m popdex_taker probe --duration 600    # 测延迟，报告存到 reports/
python -m popdex_taker record                  # 一直录数据，Ctrl-C 或 SIGTERM 停止
python -m popdex_taker summary --date 2026-12-20   # 检查录下的数据：缺口、断线、速率
```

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
  tools/latency_probe.py   测速
  tools/record_summary.py  检查录下的数据
  tools/netinfo.py     握手、HTTP 往返、时钟、EC2 可用区
config/example.yaml    全部参数（PROMPT.md 第 10 节）
deploy/                AWS 一键安装（setup_ec2.sh）、启动录制服务（start_recorder.sh）、systemd 服务文件
docs/                  部署说明、文档核对
tests/                 单元测试（包括用本机假服务器跑的端到端测试）
```

和 PROMPT.md 第 9 节的建议结构相比：代码放在 `popdex_taker/` 包里而不是 `src/`，工具做成子命令（`python -m popdex_taker probe`），这样导入更简单。策略、风控、下单模块在 M2、M3 加入。

## 安全

- M1 不需要密钥，不发交易。
- 以后的密钥只从环境变量或权限 600 的本地文件读取，不打印、不写日志、不进 git（`.gitignore` 已排除）。
- 只访问官方接口：`api.popdex.xyz`、`ws.popdex.xyz`、币安 `fstream.binance.com` 和 `fapi.binance.com`。遇到 403 或 Cloudflare 人机验证就停下，不重试、不绕过；遇到 429 按 Retry-After 等待。
