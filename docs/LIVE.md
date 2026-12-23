# 实盘：代理密钥、授权、下单检查、一键平仓（M3），live 模式（M4）

第 1–8 步（M3）是"下单"这一层：编码、签名、发送、读回执和账户推送，加上几个由你运行的工具。
第 9 步（M4）是策略本身：合理价、信号、自动开平仓、风控，也就是 `live` 命令。

**所有会发交易的命令都由你自己运行。** 先在测试网走一遍，再换主网。

## 安全规则（先读）

- 代理密钥（交易用）只在 AWS 上生成和保存：文件 `~/.popdex-taker/agent_<网络>.key`，权限 600。程序不会显示私钥，也不会写进日志或 git。
- 主钱包私钥不放 AWS、不放 GitHub。主钱包只在**你自己电脑**的浏览器钱包里签名（第 5 步）。
- 代理只能下单、撤单、改杠杆和持仓模式；**不能转账、不能提现**。
- 授权有到期时间，默认 30 天。
- 资金隔离：代理只授权给一个账户，二选一：
  - **子账户**：在主钱包下新建子账户，转一小笔 USDT 进去，代理只授权给这个子账户。主账户的钱代理碰不到。
  - **单独钱包**：在钱包插件里新建一个地址，只充小额，代理授权给它。

## 1. AWS：更新代码

先在 Mac 上用 GitHub Desktop commit 和 push，然后：

```bash
cd ~/popdex-latency-taker && git pull && .venv/bin/pip install -r requirements.txt
```

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m unittest discover -s tests -t .
```

最后一行应该是 `OK`。

## 2. AWS：建自己的配置，生成代理密钥

```bash
cd ~/popdex-latency-taker && cp -n config/example.yaml config/local.yaml && nano config/local.yaml
```

把文件最后 `account:` 下面的 `network: mainnet` 改成 `network: testnet`。Ctrl-O 回车保存，Ctrl-X 退出。
`config/local.yaml` 不会进 git。

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker agent new
```

它会显示代理地址（0x 开头）。把地址复制下来，第 5 步要用。私钥不会显示。

## 3. Mac：准备环境（只做一次）

在终端进入 Mac 上的项目文件夹（GitHub Desktop 里 Repository → Show in Finder 能找到），然后：

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
```

## 4. 准备账户里的钱

- 测试网：用装了钱包插件的浏览器打开 https://testnet-app.popdex.xyz/ ，连接钱包，按网页提示完成开户（接受条款、创建 Agent），再用网页里的水龙头领测试 USDT（每次 1,000）。
- 主网：在 PopDEX 网页小额充值。
- PopDEX 账户要等第一笔入金到账才会建立，在那之前发的任何交易都会被拒（`Core account not found`）。`wallet` 命令会在签名前先检查，没有账户就直接告诉你。

用子账户的话，在 Mac 上再做两步（每步都要在钱包里签一次名）：

```bash
.venv/bin/python -m popdex_taker --network testnet wallet create-subaccount
```

终端最后会显示新子账户地址。然后转钱进去（金额按你自己定）：

```bash
.venv/bin/python -m popdex_taker --network testnet wallet to-subaccount --sub 0x子账户地址 --amount 100
```

## 5. Mac：授权代理

用子账户：

```bash
.venv/bin/python -m popdex_taker --network testnet wallet approve-agent --agent 0x代理地址 --account 0x子账户地址
```

用单独钱包：去掉 `--account …`。

命令会在浏览器打开一个本机页面（只有这台电脑能打开，链接里带一次性密码）：

1. 按「① 连接钱包」，选持有这个账户的钱包地址。
2. 看清楚页面上的内容：授权哪个地址、替哪个账户下单、什么时候到期。
3. 按「③ 签名并发送」，在钱包里确认。钱包显示的是 "PopDEX User Transaction" 签名请求，**不需要切换网络**。

页面和终端都会显示结果，有 ✅ 就是成功。不想做了就关掉页面，什么都不会发生。

## 6. AWS：填账户地址，检查授权

```bash
cd ~/popdex-latency-taker && nano config/local.yaml
```

改 `account:` 部分（地址要加引号）：

```yaml
account:
  network: testnet
  address: "0x子账户地址"        # 用单独钱包就填那个钱包的地址
  main_address: "0x主钱包地址"   # 用单独钱包就保持 null
```

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker agent status
```

最后一行是「结论：可以交易」就对了。

## 7. AWS：下单检查

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker check
```

它会先检查代理和账户（没有仓位、没有挂单），显示每笔下单的数量，等你输入 `yes` 才开始。然后按顺序：

| 步骤 | 做什么 | 看什么 |
|---|---|---|
| settings | 设单向持仓、杠杆 = `risk.leverage`（默认 3） | 改完再读一次确认 |
| noop | 发一笔空交易 | 发送用时、上链用时、写入额度有没有减少 |
| ioc-miss | 低于买一价 2% 的 IOC 买单 | 应该一点不成交、直接结束 |
| ioc-fill | 高于卖一价 0.2% 的 IOC 买单，最小数量再多一小份 | 应该成交，有仓位 |
| close | 只减仓的 IOC 卖单 | 只剩那一小份（故意留给下一步） |
| dust | 平掉剩下的一小份。它不到最小下单金额（10 USDT），和「只成交一小部分」时剩下的仓位一样 | 按 live 的顺序试：先只减仓全部卖出，不行就 closeAll。平掉就通过；都不行就补买到够大再一起卖掉，并算失败 |
| kill | 再开一次仓，然后撤单 + 平仓 | 多久回到没有仓位 |

每笔都是最小数量（十几美元）。中途任何一步失败，它会停下；如果当时有仓位，会自动平掉。

`dust` 这一步的由来：2026-12-23 在主网试过，只减仓卖出 4.70 USDT 的 BTC 被拒（13005，低于最小金额）。所以不到 10 USDT 的仓位不能靠普通平仓单，要确认 closeAll 平得掉。

把终端输出整段贴给我。报告文件在 `reports/check_<时间>.json`。

测试网 BTC 盘口如果是空的，会显示"没有买一或卖一价"，换品种：`check --symbol ETHUSDT`。

## 8. 换主网

1. 在 PopDEX 网页给要交易的账户小额充值（用子账户就再做一次第 4 步的转账，去掉 `--network testnet`）。
2. AWS：`config/local.yaml` 里 `network: testnet` 改成 `network: mainnet`，地址按主网的填。
3. AWS：`agent new` 生成主网代理（另一把密钥 `agent_mainnet.key`）。
4. Mac：第 5 步的命令去掉 `--network testnet`。
5. AWS：`agent status`，然后 `check`，把输出贴给我。

## 9. live（M4）：先测试网，再主网

### 它做什么

每次币安报价变化时：用"PopDEX 价格 ÷ 币安价格"过去 120 秒的中位数，算出 PopDEX 现在"应该"在哪里。
PopDEX 的卖一价比应该的低 10 bp 以上（或买一价高 10 bp 以上），而且第 3.4 节的检查都通过，就发一笔 IOC 限价单吃掉这些旧报价。
成交后最多拿 2 秒（价格追上、反向信号、止损会更早平），用只减仓的 IOC 平掉；平不掉就重试，5 次或 15 秒还不行就 closeAllPositions。剩下的仓位不到 10 USDT 时，PopDEX 会拒绝平仓单，所以只试一次就 closeAllPositions。

启动后先收 30 秒行情算比例，之后才会下单。比例没准备好、行情断了、刚重连、对账不清楚的时候都不开仓。

### 风控（第 4 节）

| 情况 | 程序做什么 |
|---|---|
| 每笔 / 每个品种 / 合计 | 不超过 `order_notional_usd` / 2 倍 / 3 倍；在途的单子按全部成交算 |
| 今天亏损（USDT 权益 − 当天第一次启动时的 USDT 权益）到 `daily_loss_limit_usd` | 撤单、全平、停止，写 `state/HALT`，要你手动删掉才能再启动 |
| 某品种最近 30 笔开仓的 5 秒结果（扣两次手续费）平均是负的 | 关掉这个品种（重启才恢复） |
| 60 秒内被拒超过 10 次 | 停止 |
| 写入额度低于 2000，或用完 | 只平仓不开仓 |
| 收到 429 | 按 Retry-After 等待，期间什么都不发 |
| 收到 403 | 停止 |
| 推送和自己记的仓位对不上、订单 3 秒没结果、收到不是自己下的单 | 这个品种不开仓，用 REST 仓位为准；10 秒还不清楚就 closeAllPositions |
| 每分钟开仓 | 最多 30 笔 |

停止（Ctrl-C、`kill -TERM`、`--duration` 到时间、风控停止）时：不再开仓，撤掉所有挂单、平掉所有仓位（cancelAllOrders + closeAllPositions），用 REST 确认清空，没清空再来（最多 3 轮），然后退出。

### 9.1 测试网 live

测试网账户要有保证金：默认每笔 200 美元、合计最多 600 美元，杠杆 3 倍要约 200 美元保证金。测试币不够就把每笔改小（下面用 50）。

1. AWS：更新代码，改配置（`live.enabled` 只能由你打开）：

```bash
cd ~/popdex-latency-taker && git pull
```

```bash
sed -i 's/^  enabled: false/  enabled: true/; s/^  daily_loss_limit_usd: null/  daily_loss_limit_usd: 20/; s/^  order_notional_usd: 200 /  order_notional_usd: 50 /' config/local.yaml
```

```bash
grep -n "enabled:\|daily_loss_limit_usd:\|order_notional_usd:\|network:" config/local.yaml
```

应该看到 `enabled: true`、`daily_loss_limit_usd: 20`、`order_notional_usd: 50`、`network: testnet`。

2. AWS：在 tmux 里启动（断开 SSH 也会继续跑），先跑 30 分钟，到时间自己停。没装 tmux 的话先装：

```bash
command -v tmux >/dev/null || sudo dnf install -y tmux || sudo apt-get install -y tmux
```

```bash
tmux new -s live
```

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --network testnet live --live --duration 1800
```

它会显示账户、每笔金额、亏损上限，然后要你输入交易账户地址确认（子账户 `0x511a…`）。
离开 tmux 但让它继续跑：先按 Ctrl-B，放开，再按 D。回来看：`tmux attach -t live`。提前停：在 tmux 里按 Ctrl-C。

3. 跑完后看日报，把**启动到停止的终端输出**和**日报**整段贴给我：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker report
```

测试网的流动性和别的参与者都和主网不一样，这一步只看程序对不对（下单、成交、平仓、对账、停止），不看赚不赚钱。

### 9.2 主网（阶段 A）

**先做回测检查。** 用 M1 录下的 24 小时主网数据，按我们真实的下单速度回放策略（同一套信号、过滤、平仓代码）。只读：不用密钥，不发交易。不要和 live 同时跑：它很吃 CPU 和内存，会拖慢 live（2026-12-21 测试网 live 时同时跑了回测，币安延迟中位 41 ms；12-22 换 c7i.large、不跑回测，降到 15 ms）。要几分钟（9500 万行币安报价），所以放后台：

```bash
cd ~/popdex-latency-taker && git pull && mkdir -p reports && nohup nice -n 19 .venv/bin/python -m popdex_taker --network mainnet backtest --out reports/backtest.json > reports/backtest.txt 2>&1 &
```

`--network mainnet` 只是因为录的是主网数据（万一 `data/meta` 里没有品种规则，就从主网读）。每回放完 1 小时的数据写一行进度。看进度和结果：

```bash
cat ~/popdex-latency-taker/reports/backtest.txt
```

怎么看：

- **晚 k 个区块**：单子落在发出时看到的最新区块之后第 k 个区块。测试网实测约 2 个，所以主要看「晚 2 个区块」。
- **乐观**：那个区块开始时旧价格还在就算成交。**保守**：那个区块结束后旧价格还在才算成交（平仓按那个区块前后较差的盘口）。真实结果在两者之间。
- 主要看「门槛 10 bp、晚 2 个区块、保守」：下单够多、扣费后每笔为正、合计为正，才值得上主网。
- 没算进去的：markout 保护、每分钟开仓上限、每日亏损上限，以及我们自己下单对别人的影响。

回测没问题、测试网结果没问题、你决定上主网以后：

1. 先按第 8 步换主网（主网代理、授权、`check`）。
2. 配置里填**你决定的**每日亏损上限和每笔金额（阶段 A 每笔不超过 200 美元）。
3. 启动（去掉 `--network testnet` 和 `--duration`）：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker live --live
```

阶段 A 至少要 100 笔开仓，再看成交率、扣费后每笔收益和 5 秒结果。每天跑 `report` 把结果给我。

### 9.3 主网小额试一天

**目的：** 量主网的真实成交率。空交易测落块没过线（2026-12-22：k=1 占 13%，k≥3 占 24%），但回测的「乐观」和「保守」差很多，要真下单才知道更接近哪个。每单这么小，本身赚不了几个钱。

**设置：** 6 个币（和回测一样）；每单 20 USDT（主网最小 10，20 才能保证数量取整后不低于最小值）；合计最多 60 USDT；杠杆 3 倍；每日亏损上限 2 USDT。亏损按 UTC 天算，24 小时会跨两个 UTC 天，所以整段最多亏约 4 USDT。金额和上限由你定，要改就改第 2 步命令里的 20 和 2。

机器用 c7i.large，跑的时候不要同时跑回测、landing 或测试网 live。主网准备（子账户、代理、`config/local_mainnet.yaml`）见「落块测试」一节，做过就不用再做。

**1. Mac：子账户里放约 40 USDT**（保证金最多占 20）。主账户不够就先在 PopDEX 网页充值。跑的时候不要再转进转出，会算错当天盈亏。

```bash
.venv/bin/python -m popdex_taker --network mainnet wallet to-subaccount --sub 0x子账户地址 --amount 40
```

**2. AWS：改主网配置。** 这一步会打开实盘开关：

```bash
cd ~/popdex-latency-taker && git pull && sed -i 's/^  enabled: false/  enabled: true/; s/^  order_notional_usd: *[0-9.]*/  order_notional_usd: 20/; s/^  daily_loss_limit_usd: *[a-z0-9.]*/  daily_loss_limit_usd: 2/; s/^  symbols: \[BTCUSDT, ETHUSDT\]/  symbols: [BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT, HYPEUSDT, ZECUSDT]/' config/local_mainnet.yaml
```

```bash
grep -n "network:\|enabled:\|order_notional_usd:\|daily_loss_limit_usd:\|  symbols:\|leverage:\|  address:" config/local_mainnet.yaml
```

应该看到 `network: mainnet`、`enabled: true`、`order_notional_usd: 20`、`daily_loss_limit_usd: 2`、`leverage: 3`、两行 6 个币的 `symbols` 和主网子账户地址。

**3. AWS：下单检查。** 几笔最小的真实订单，手续费和价差一共几分钱。看清楚写的是 MAINNET 再输入 yes：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml check
```

最后要看到「全部通过」，`dust` 那行要写「live 能处理」，才开 live。`dust` 失败就先别开，把输出贴给我：只成交一小部分时，live 会平不掉剩下的仓位，然后自己停掉。

**4. AWS：开 live，24 小时后自己停。**

```bash
tmux new -s live-mainnet
```

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

核对显示的账户、每笔 20、亏损上限 2，再输入子账户地址确认。离开 tmux：Ctrl-B，放开，再按 D。回来看：`tmux attach -t live-mainnet`。

提前停：在 tmux 里按 Ctrl-C，它会先撤单全平。程序没了但还有仓位的话：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml kill
```

**5. 跑完看两天合在一起的日报，整段贴给我：**

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml report --days 2
```

**事先定好的标准**

| 一天的结果 | 怎么办 |
|---|---|
| 开仓不到 300 笔 | 数据不够，再跑一天 |
| 成交率 ≥ 15%，而且扣费后赚钱 | 明显好过保守估计，可以谈加大每单 |
| 成交率 < 15%，或者扣费后亏钱（包括到了亏损上限） | 停 |

参考（回测按主网空交易的 k 分布加权）：成交率乐观约 26%，保守约 7%，15% 在中间。各 k 的成交率（乐观 / 保守）：k=1 80% / 23%，k=2 22% / 6%，k=3 5% / 2%，拿来和日报里「各 k 的成交」比。按 12-22 的下单数（8 小时 272 笔），每单 20 USDT 一天约赚 0.4（保守）到 3（乐观）USDT。金额小，盈亏受运气影响大，所以主要看成交率。

### 后台运行的另一种方法：nohup

不用 tmux 的话，用 `--confirm-account` 代替手动输入（地址换成你的交易账户）：

```bash
cd ~/popdex-latency-taker && nohup .venv/bin/python -m popdex_taker live --live --confirm-account 0x你的交易账户 > logs/live_console.log 2>&1 &
```

停止：先找到进程号，再发 SIGTERM（它会撤单全平后退出）：

```bash
pgrep -af "popdex_taker.*live"
```

```bash
kill -TERM <进程号>
```

### 日志和 HALT

- `logs/live_YYYY-MM-DD.jsonl`（UTC 日期，每行的 `net` 标明是 testnet 还是 mainnet；`report` 只看配置里那个网络的）：每个信号、每笔订单、回执、每笔交易（扣费后盈亏、平仓原因）、1/5/30 秒结果、提醒、停止原因。用 `trade` 编号连起来；`report --out 文件.json` 会把每笔交易的这些合成一行。跨 UTC 零点的用 `report --days 2` 把两天合在一起看。
- 终端每 60 秒一行状态：行情、比例是否就绪、信号和开仓次数、仓位、今天盈亏、写入额度、这 60 秒里程序卡顿 10 毫秒以上的次数和最长一次。⚠️ 开头的是提醒（日亏损、品种被关、行情断线超过 10 秒、对账不一致、额度偏低）。Telegram 提醒还没做。
- `state/HALT`：每日亏损触发后写入。看完原因、确认没问题后删掉才能再启动：`rm state/HALT`。
- `state/day_<网络>_YYYY-MM-DD.json`：当天第一次启动时的 USDT 权益，测试网和主网分开存（重启不会把亏损清零）。
- 每日盈亏按 USDT 算，不用交易所的美元权益（`accountEquity`）：美元权益会跟着 USDT 自己的价格变，没成交也会涨跌。

### 发送测速：send-speed

8 小时测试网里，开仓单发送中位 176 毫秒，平仓单只要 47 毫秒。开仓前通常很久没发过交易，平仓是开仓几秒后发的。这个工具专门测"闲多久以后第一笔会变慢"：只发空交易（noop：不下单、不动仓位、不收手续费），大约 6 分钟，22 笔。

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --network testnet send-speed
```

输入 yes 开始（`--yes` 不问）。live 正在跑的时候不要同时跑它（两边会互相影响计时，也共用 IP 权重）。

先发一笔"开头第一笔"，然后下面 7 组轮流来，一共 3 轮：

| 组 | 发之前做什么 |
|---|---|
| 连发 | 上一笔回来后隔 0.2 秒就发 |
| 闲 1 / 3 / 10 / 30 秒，每秒读一次链 | 这段时间不发交易，每秒一次 `eth_blockNumber`（连接保持热） |
| 闲 30 秒，像 live 每 5 秒查账户 | 每 5 秒查一次仓位和权益（live 对账就是这样） |
| 闲 30 秒，完全不动 | 什么请求都不发 |

每笔记录：发送耗时（`eth_sendRawTransaction` 往返）、有没有新开连接、回执、上链时间（交易所在区块的出块时间 − 发出时间）和"第几块"（1 = 发出后的第一个块）。出块时间用回执之后的 `GET /api/v1/time`（权重 1）往回推算。

收到 429 或 403、或者 IP 权重超过 900 就停下。整段输出贴给我；报告文件在 `reports/send_speed_<时间>.json`。

2026-12-22 测过：闲多久都不会变慢（每组中位 19–28 毫秒，全程只开了 1 个连接，22 笔里 15 笔落在发出后第 1 块）。

### 日报里的延迟怎么看

```
延迟：
  币安内部（E−T）…
  币安到我们（收到−E）…
  程序卡顿：信号时 …；整段 ≥10 ms … 次、≥50 ms … 次，最长 … ms
  收到币安到发出 …
  RPC 返回 …；第一个推送 …；最终推送 …
  开仓落块（1 = 发出后的第一个块）：成交的 {…}，没成交的 {…}；发出到落块 …
  晚几个区块 k（落块 − 发单时见到的最新块，就是回测里的 k）：{…}（区块间隔 … ms）
  各 k 的成交（成交/下单，含补发）：k=1 …，k=2 …
```

- **币安内部（E−T）**：币安自己从撮合到发出推送用了多久。
- **币安到我们（收到−E）**：从币安发出推送到我们程序读到。M1 在同一台机器上录的平时约 2 毫秒；2026-12-21 测试网开仓那一刻中位 41 毫秒。
- **程序卡顿**：程序每 10 毫秒看一次表，记下晚了多久才醒。机器 CPU 不够（比如 t3.micro）或者程序在忙别的，就会卡顿，卡顿时所有消息都得等。「信号时」是每个信号那一刻的卡顿。
  - 「币安到我们」大，「程序卡顿」也大：慢在我们这边（换机器、减轻程序的活）。
  - 「币安到我们」大，「程序卡顿」很小：慢在币安或网络，我们改不了。
- **开仓落块**：开仓单落在发出后第几个块。2026-12-21 测试网：成交的 4 笔里 3 笔落在第 1 块；没成交的 8 笔里 7 笔落在第 2 块或更晚。
- **k**：和回测的 k 算法一样。回测（6 个币、每单 200 USDT、约一天）：k=2 保守 +0.82 USDT，k=3 保守 −0.47 USDT。
- **各 k 的成交**：每个 k 发了几笔、成交几笔。和回测同一个 k 的成交率比，就知道现实更接近乐观还是保守（数字见 9.3）。
- 落块和 k 是用信号那一刻的盘口（区块号、出块时间、收到时间）加上区块间隔推算的。盘口比落块早 30 个块以上就算不准，日报会标出来。

### 换机器：t3.micro → c7i.large

t3.micro 是突发型机器，只保证一小部分 CPU，适合录数据，不适合跑 live。换机型不用重装：代码、配置、密钥都在硬盘上，原样保留。

1. live 先停掉（Ctrl-C，等它撤单全平退出）。
2. AWS 控制台 → EC2 → 实例 → 选中这台 → 实例状态（Instance state）→ 停止实例（Stop instance），等到「已停止」。
3. 操作（Actions）→ 实例设置（Instance settings）→ 更改实例类型（Change instance type）→ 选 `c7i.large` → 应用。
4. 实例状态 → 启动实例（Start instance）。
5. 公网 IP 会变（除非绑了弹性 IP）：在实例详情里看新的「公有 IPv4 地址」，用新地址 SSH 登录。
6. 登录后确认时钟同步了（「币安到我们」要用本机时钟算）：`System time` 那一行的数字应该小于 0.001 秒。

```bash
chronyc tracking | grep "System time"
```

7. M1 的录制服务设成了开机自启，重启后可能自己又跑起来，和 live 抢 CPU。看一下：

```bash
systemctl is-active popdex-record
```

显示 `active` 的话，测试期间先停掉（以后要录数据再 `sudo systemctl enable --now popdex-record`）：

```bash
sudo systemctl disable --now popdex-record
```

按小时收费，c7i.large 大约每小时 0.1 美元，不在免费套餐里。不用的时候按同样的步骤改回 `t3.micro`，或者直接停机。

### 落块测试：landing（不下单，主网也能测）

测试网 12-22：开仓单在行情刚动时 RPC 中位 111 ms，k=2 约 60%、k=3 约 30%，按回测大约打平。这个工具在主网上量同样的事，但不下单：每次出信号（和 live 一样的信号和过滤），发一笔空交易（noop：不下单、不动仓位、不收手续费），看它落在第几块。

- 开头先发 1 笔空交易，检查代理和账户（不算进结果）；不通过就停下，不连行情。
- 每个品种每秒最多 1 笔，每分钟最多 20 笔，一共最多 500 笔（`--max-sends`）。
- 收到 429 或 403、空交易被拒、IP 权重超过 900，就停下。
- 每 10 分钟一行状态，停止时打印汇总。日志在 `logs/landing_<网络>_日期.jsonl`。中途看汇总用 `landing --report`：只读日志，不发交易。
- 空交易是最轻的交易：空交易都要 2–3 个块的话，下单只会更慢。

机器用 c7i.large 或 t3.micro 都行。汇总里有程序卡顿，卡顿多的话结果不准。

#### 1. 测试网对照（不用准备）

测试网的代理已经有了。这一步看空交易在行情刚动时是不是和 12-22 的开仓单一样慢：

```bash
tmux new -s land-testnet
```

```bash
cd ~/popdex-latency-taker && git pull && .venv/bin/python -m popdex_taker --network testnet landing --duration 28800
```

输入 yes 开始。离开 tmux 但让它继续跑：Ctrl-B，放开，再按 D。

#### 2. 主网准备（只做一次）

1. 浏览器：在 PopDEX 网页给主钱包的账户小额充值。账户要等第一笔入金到账才会建立。
2. Mac（项目文件夹）：建主网子账户。钱包里签一次名，终端最后会显示子账户地址：

```bash
.venv/bin/python -m popdex_taker --network mainnet wallet create-subaccount
```

子账户里先不用放钱，空交易不花钱。如果后面开头检查提示 `account not found`，再转一点进去：

```bash
.venv/bin/python -m popdex_taker --network mainnet wallet to-subaccount --sub 0x子账户地址 --amount 5
```

3. AWS：复制一份主网配置（`config/local*.yaml` 不进 git），改成主网，并关掉这份配置里的 live 开关（它只用来测落块）：

```bash
cd ~/popdex-latency-taker && cp config/local.yaml config/local_mainnet.yaml && sed -i 's/^  network: testnet/  network: mainnet/; s/^  enabled: true/  enabled: false/' config/local_mainnet.yaml && nano config/local_mainnet.yaml
```

在 nano 里把 `account:` 下面的 `address` 改成主网子账户地址（加引号）；`main_address` 是主钱包地址，和测试网一样。Ctrl-O 回车保存，Ctrl-X 退出。确认一下：

```bash
grep -n "network:\|enabled:\|address:" ~/popdex-latency-taker/config/local_mainnet.yaml
```

应该看到 `enabled: false`、`network: mainnet` 和主网子账户地址。

4. AWS：生成主网代理密钥（另一把，`agent_mainnet.key`），记下显示的代理地址：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml agent new
```

5. Mac：授权这个代理只替主网子账户发交易，7 天后到期。页面操作和第 5 步一样：

```bash
.venv/bin/python -m popdex_taker --network mainnet wallet approve-agent --agent 0x代理地址 --account 0x子账户地址 --days 7
```

6. AWS：检查，最后一行应该是「结论：可以交易」：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml agent status
```

#### 3. 主网跑 8 小时

```bash
tmux new -s land-mainnet
```

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml landing --symbols BTCUSDT,ETHUSDT,SOLUSDT,XRPUSDT,HYPEUSDT,ZECUSDT --duration 28800
```

6 个品种就是回测用的那 6 个，信号多、样本多。可以和测试网那个同时跑，各开一个 tmux。

#### 4. 怎么看

主要看汇总里的「发出后第几块」和「k」，拿来和这些比：

| | 发出后第几块 | k |
|---|---|---|
| 测试网开仓单（12-22 live） | 第 1 块 5 笔，第 2 块 10 笔，第 3 块 3 笔 | k=2 11 笔，k=3 6 笔，k=4 2 笔 |
| 测试网空交易，平时（12-22 send-speed） | 22 笔里 15 笔第 1 块 | — |

事先定好的标准：

- **主网空交易 k=1 至少占 1/3，而且 k≥3 不超过 15%：** 主网比测试网快很多。按回测保守估计，一天至少约 +2 USDT（6 个币、每单 200 USDT），值得用最小金额实盘试。下单可能比空交易慢，要实测才知道。
- **主网空交易也以 k=2–3 为主：** 和测试网一样，停。
- **测试网空交易明显比 12-22 的开仓单快：** 说明慢的是下单本身，主网空交易的结果要打折看。

**结果（2026-12-22，各 8 小时）：** 没过线。主网 272 笔：k=1 占 13%，k≥3 占 24%。测试网 71 笔：k=1 没有，k≥3 占 56%，不比开仓单（42%）快，所以主网结果不用再打折。上面「一天至少约 +2 USDT」是按周末的下单数算的（回测录的是周六到周日）；周二每小时的下单数约是它的 3 倍，按这次的 k 分布，每单 200 USDT 保守约 +4、乐观约 +30 USDT/天（假设工作日每笔的收益和周末一样，这点没验证过）。你决定用最小金额实盘试一天，见 9.3。

「没发的原因」里的代号：

| 代号 | 意思 |
|---|---|
| small | 旧报价不到 300 USDT |
| busy | 这个品种 1 秒内刚发过 |
| lag / gap | 币安消息太慢 / 间隔太长 |
| warmup | 刚连上，还在预热 |
| per_minute / max_sends | 到了每分钟或总数上限 |
| stopping | 正在停止 |

测完不再用的话：在 Mac 上用 `wallet revoke-agent` 撤销主网代理（见「怀疑代理密钥泄露时怎么撤销」），或者等它 7 天后自己过期。充值的钱可以在 PopDEX 网页提回。

## 一键平仓：kill

撤掉所有挂单，按市价平掉所有仓位，然后用 REST 确认，没清空就再来一次（最多 3 轮）。

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker kill --all
```

不加 `--all` 只处理 `strategy.symbols` 里的品种。会要你输入 `yes`；紧急时加 `--yes` 不问。

## 怀疑代理密钥泄露时怎么撤销

代理不能转账、不能提现。泄露的风险是有人用它乱下单亏钱；用子账户的话，最多亏掉子账户里的钱。

1. **先停交易、平仓。** 如果 AWS 还在你手里：`kill --all --yes`。不确定的话，直接在 PopDEX 网页手动平仓。
2. **撤销授权**，任选一种（越快越好）：
   - Mac 上（不依赖 AWS，最可靠）：
     ```bash
     .venv/bin/python -m popdex_taker wallet revoke-agent --agent 0x代理地址
     ```
     主网就这样写；测试网在 `wallet` 前加 `--network testnet`。
   - AWS 上，让代理撤销自己（要输入 `REVOKE` 确认）：
     ```bash
     cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker agent revoke-self
     ```
3. **确认**：Mac 页面显示"✅ 已撤销"，或 AWS 上 `agent status` 显示"代理没有授权（或已撤销）"。
4. 如果怀疑整台 AWS 被入侵：在 AWS 控制台把这台机器 Stop，以后用新机器重新部署。
5. **撤销过的地址永远不要再授权**（PopDEX 文档：旧地址可能被重放以前签过的交易）。删掉旧密钥文件，生成新的，重新授权：
   ```bash
   rm ~/.popdex-taker/agent_mainnet.key && cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker agent new
   ```

## 代理快到期

`agent status` 会显示到期时间。到期前在 Mac 上延长：

```bash
.venv/bin/python -m popdex_taker wallet extend-agent --agent 0x代理地址 --days 30
```

## 子账户里的钱转回主账户

```bash
.venv/bin/python -m popdex_taker wallet from-subaccount --sub 0x子账户地址 --amount 100
```
