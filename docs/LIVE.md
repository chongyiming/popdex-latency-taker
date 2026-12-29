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
4. 钱包报错、签不了的话，按「备用：普通交易」（2026-12-25 遇到过 OKX 钱包报 "Unable to submit your transaction"）。钱包会先问要不要添加并切换到 PopDEX 网络（chain id 2184，免手续费），同意后弹出一笔普通交易。收款地址是 PopDEX 的系统合约（转账是 `0x…1003`，授权是 `0x…1008`），金额显示 0，这是对的，确认就行。两个按钮只会成功一次，不会重复转。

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

完整规则、为什么这样定、能赚多少，都写在 [RULES.md](RULES.md)。简单说：

- 一直记着 PopDEX 平时的买一价、卖一价和币安差多少（最近 60 秒的中位数）。
- 币安一动，PopDEX 上还有旧价（比平时的中间价好 10 bp 以上，平时价差宽的币要更多），就发限价 IOC 吃掉；旧价还在就接着发。
- PopDEX 的价格回到平时的位置，马上平掉。最多拿 10 秒；亏 25 bp 也平。

启动时先发一笔空交易，试每张单要写的 gas 价格链收不收（原因见 RULES.md 第 6 节）。然后收 30 秒行情算平时的价格，之后才会下单。价格没准备好、行情断了、刚重连、仓位对不清的时候都不开仓。

**2026-12-24 之前复制的配置文件要先换成新格式**，不然程序会拒绝启动。账户、每单金额、亏损上限、实盘开关都会照搬，旧文件另存一份（`local.yaml` 换成你要换的那个文件）：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local.yaml new-config
```

### 风控（第 4 节）

| 情况 | 程序做什么 |
|---|---|
| 每笔 / 每个品种 / 合计 | 不超过 `order_notional_usd` / `max_pos_notional_usd` / `max_gross_notional_usd`（后两个不填就是每笔的 2 倍 / 3 倍）；在途的单子按全部成交算 |
| 今天亏损（USDT 权益 − 当天第一次启动时的 USDT 权益）到 `daily_loss_limit_usd` | 撤单、全平、停止，写 `state/HALT`，要你手动删掉才能再启动。当天转钱进出过，要先重记起点（9.6） |
| 某品种最近 30 笔开仓的 5 秒结果（扣两次手续费）平均是负的 | 关掉这个品种（重启才恢复） |
| 60 秒内被拒超过 10 次 | 停止 |
| 写入额度低于 2000，或用完 | 只平仓不开仓 |
| 收到 429 | 按 Retry-After 等待，期间什么都不发 |
| 收到 403 | 停止 |
| 推送和自己记的仓位对不上、订单 3 秒没结果、收到不是自己下的单 | 这个品种不开仓，用 REST 仓位为准；10 秒还不清楚就 closeAllPositions |
| 平仓单一直不成交，仓位拿到 20 秒 | closeAllPositions |
| 每分钟开仓 | 最多 120 笔 |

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

**回测（可选）。** 用 M1 录下的 24 小时主网数据，按我们真实的下单速度回放策略（就是 live 用的那套代码）。只读：不用密钥，不发交易。不要和 live 同时跑：它很吃 CPU 和内存，会拖慢 live（2026-12-21 测试网 live 时同时跑了回测，币安延迟中位 41 ms；12-22 换 c7i.large、不跑回测，降到 15 ms）。要几分钟（9500 万行币安报价），所以放后台：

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
- **「乐观」高得多，不能当成真的成交率。** 2026-12-24 拿 0x1986 的真实订单核对：落块前旧价还在的 468 笔，真成交的只有 15 笔（约 3%）。主要因为同一个区块里撤单排在吃单前面，做市商赶上同一个区块撤单，谁也吃不到。
- 所以回测只能用来比较不同门槛（`--margins 6,10,15`）、看平仓规则对不对，看不出能不能成交。
- 没算进去的：markout 保护、每日亏损上限，以及我们自己下单对别人的影响。

你决定上主网以后：

1. 先按第 8 步换主网（主网代理、授权、`check`）。
2. 配置里填**你决定的**每日亏损上限和每笔金额（阶段 A 每笔不超过 200 美元）。
3. 启动（去掉 `--network testnet` 和 `--duration`）：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker live --live
```

阶段 A 至少要 100 笔开仓，再看成交率、扣费后每笔收益和 5 秒结果。每天跑 `report` 把结果给我。

### 9.3 主网小额试一天（旧规则，已经跑完）

这一节是旧规则的记录。**现在按 9.4 做。**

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

**结果（2026-12-23 到 24，约 21 小时）：停。** 开仓 324 笔（另有补发 4 笔），一笔都没成交，所以也没有手续费。这 328 笔里有 172 笔已经落在发出后的第一个区块，照样没成交。

原因是用公开数据查的：
- 实盘期间，在 ZEC、HYPE、ETH 上查了 15 次符合条件的大跳：15 次旧报价都在币安跳动后的第一个区块就没了（各币中位数 31 到 95 毫秒）。14 次全是做市商自己撤的，1 次被别人吃掉了一部分。同一个区块里撤单总排在吃单前面，所以那 14 次机器再快也吃不到。（这 15 次里没有 BTC，不能代表全部，见下面的补充。）
- 12-24 录了约 15 分钟盘口：43 次小跳动（2 bp 以上）里，39 次旧报价在第一个区块就没了，其余 4 次在第二个区块；有人吃到的只有 5 次。
- 上面估的成交率（7% 到 26%）高了。回测录的是周末，当时旧报价留得更久。原因没查清：可能是周末做市商慢一些，也可能是它们后来变快了。

**补充（2026-12-24，和当初研究的吃单账户比）：BTC、ETH 上有过机会，多半是我们的下单方式够不着。** 用公开订单和区块查的，时间和实盘一样：
- 0x054f 吃到过便宜 5 bp 以上的旧报价，按币和区块算 22 次。比如 12-24 01:05:54 UTC，ETH 约 85 万美元的旧报价在三个区块内几乎被吃光。
- 速度差不多：它从签名到落块中位 111 毫秒，我们在 c7i.large 上是 106 毫秒。行情急的时候，它也要在币安成交后约 50 毫秒才签名。
- 差别在下单方式：它的限价贴着合理价，行情每走一步就再发一单，这 22 个区块里每个中位 8 单，最多 23 单。我们的限价要比合理价便宜 10 bp，一次只发 1 单，等新区块出来才补 1 单。22 次里有 11 次，它自己前面的单也是限价太紧没成交，后面补的才成交。
- 0x1986 的限价和我们差不多紧（中位便宜 15 bp）。它同一段时间在 BTC、ETH 上开仓至少 493 单，也是 0 成交。
- 币种多不是原因。一个子账户只做一个币，好处只是每个子账户各有一份下单额度，现在用不到。
- 改成跟着补单，赚头也很小：它的成交 95% 只便宜不到 3 bp，不够我们来回 6 bp 的手续费。提前 57 毫秒能看到、便宜 5 bp 以上的有 17 次（BTC 10，ETH 7）。就算全吃到，扣手续费后一天也只赚约 0.1 USDT（每单 20）或 1.2 USDT（每单 200），平仓价差和机器费还没扣。它自己那天在 BTC 上亏约 850 美元，ETH 赚约 480 美元。
- 还没核对我们自己的日志：那几次有没有发单、限价差多少、落在第几块，还是被我们自己的过滤规则挡掉了。

**换回 t3.micro、只跑周末呢（2026-12-24 查）：也不值得。**
- 费用：t3.micro 一天约 0.33 美元，c7i.large 约 2.7 美元。所以费用不是问题，问题是成交不了。
- 速度：原来估 t3.micro 慢约 20 毫秒，实盘没看出来。2026-12-24 在 t3.micro 上跑了约 26 分钟，开仓 14 笔，0 成交：发出到落块中位 77 毫秒（c7i.large 106），8 笔落在第一个区块（57%，c7i.large 52%），收到币安到发出只慢 0.4 毫秒。样本很小。
- 上周末（12-19 到 20）随机抽了 48 次大跳（6 个币，币安现货成交对照做市商的公开订单）：旧报价 42 次在第一个区块就没了，6 次在第二个区块，没有更久的。按我们的速度，两台机器基本都抢不到。
- 机会也更少：最大的吃单账户上周末每小时成交约 11 笔开仓，实盘那天约 31 笔。

### 9.4 新规则再试（2026-12-24 起）

新规则模仿 0x1986：几秒内进出的延迟套利，见 [RULES.md](RULES.md)。每单还是你原来的 20 USDT，亏损上限还是 2 USDT。

**1. Mac：用 GitHub Desktop 提交并推送这次的改动。**

**2. AWS：进 tmux。** 有旧的窗口就回到旧的，没有就新开一个。如果里面还在跑旧程序，按 Ctrl-C，等它撤单全平、自己退出：

```bash
tmux new -A -s live-mainnet
```

**3. AWS：在这个窗口里运行。** 一次做完：更新代码、把旧日志移到 `logs/old`、把配置换成新格式、开 live（24 小时后自己停）：

```bash
cd ~/popdex-latency-taker && git pull && mkdir -p logs/old && mv -n logs/live_*.jsonl logs/old/ ; .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml new-config && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

核对显示的内容：网络 mainnet、每笔 20、每日亏损上限 2、7 个币。没问题就输入子账户地址，之后开始真实下单。离开 tmux：Ctrl-B，放开，再按 D。

- 显示 `invalid choice: 'new-config'`：第 1 步还没推送成功，这时不会开 live。
- 旧配置存成 `config/local_mainnet.old.yaml`。
- 不用再跑 `check`：下单的那部分代码没改。

**4. 跑完看日报，整段贴给我：**

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml report --days 2
```

**事先定好的标准**

「一轮」是一次开仓加平仓。「机会」是同一个币同一边连着发的单，算一次。日报第一行就有这两个数。

| 跑到什么情况 | 怎么办 |
|---|---|
| 到了每日亏损上限 | 停 |
| 300 次机会，一笔都没成交 | 停：说明我们抢不过别人，再跑也一样 |
| 做完 30 轮，扣费后是亏的 | 停 |
| 做完 30 轮，扣费后是赚的 | 可以谈加大每单 |
| 都还没到 | 接着跑，最多一周，或者写入额度用到 2,000 为止 |

- 300 次机会的理由：就算成交率只有 1%，300 次里一笔都没有的可能也只有约 5%。
- 30 轮还是有不少运气成分，只够决定要不要往下试。
- 每单 20 USDT 时，就算 0x1986 的每一笔都被我们抢到，一天也只有约 1.4 USDT（一般的一天约 0.55）。t3.micro 一天约 0.33 美元。所以这一步是看能不能成交、每轮赚不赚，不是为了赚钱。
- 主网代理 2026-12-29 15:40 UTC 到期。要跑过那天，先在 Mac 上延长，见「代理快到期」。

**结果（2026-12-24 16:50 到 12-25 21:07，UTC+8，约 28 小时）：** 做完 30 轮，18 赚 12 亏，扣手续费后 +0.161 USDT。按上面的标准，可以谈加大每单。
- 开仓 1,760 单，成交 42 单。30 轮里 23 轮在 WLD；BTC、ETH 没成交过。
- 同一段时间的机器费约 0.38 美元，连机器费一起算还是小亏。

### 9.5 加钱，每单改成 100（2026-12-25 起）

子账户从约 40 加到约 210 USDT，每单从 20 改成 100。每个币最多 200、合计最多 300，会自动跟着变；3 倍杠杆最多占用约 100 USDT 保证金。每日亏损上限没有动，还是 2 USDT：9.4 的 30 轮就算全部放大 5 倍，一天里最深也只亏约 1.1 USDT。

**顺序不能换：先停程序，再转钱，最后启动。** 每日亏损是「现在的权益减当天开始时的权益」，转进来的钱会被当成赚的。不重记当天的起点，要亏掉约 172 USDT 才会停。

**1. AWS：停程序。** 回到窗口按 Ctrl-C，等它撤单全平、自己退出：

```bash
tmux new -A -s live-mainnet
```

**2. Mac：转 170 USDT 进子账户，在钱包里签名。** 主账户不够就先在 PopDEX 网页充值。签名报错就按「备用：普通交易」，见第 5 步。最后会显示子账户的权益，应该是 210 左右：

```bash
.venv/bin/python -m popdex_taker --network mainnet wallet to-subaccount --sub 0x子账户地址 --amount 170
```

**3. AWS：在第 1 步的窗口里运行。** 一次做完：每单改成 100、每单 20 的日志移到 `logs/at20`、当天的起点移到 `state/old`（启动时重记）、开 live：

```bash
cd ~/popdex-latency-taker && sed -i 's/^  order_notional_usd: *[0-9.]*/  order_notional_usd: 100/' config/local_mainnet.yaml && mkdir -p logs/at20 state/old && mv -n logs/live_*.jsonl logs/at20/ ; mv state/day_mainnet_*.json state/old/ ; .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

- 输入地址前核对：每笔 100、每个品种最多 200、合计最多 300、杠杆 3。
- 启动后核对：「今天开始时 USDT 权益」和「现在」都是 210 左右。前一个还是 40 的话，马上按 Ctrl-C：这时亏损上限不起作用。

**标准：** 从换成 100 开始重新数 30 轮。扣掉手续费和机器费后是亏的，就停；是赚的，就接着跑。到了每日亏损上限也停。

### 9.6 每单 500，每个币 1500，合计 2000（2026-12-27 起）

子账户约 810 USDT。3 倍杠杆，合计 2000 最多占用约 667 保证金。同一个币同时最多 3 单。（12-29 起改小了，见 9.12。）

**转钱进出子账户之后，当天的起点一定要重记。** 599 USDT 是 12-27 11:39 转进来的，在当天起点（210.66）之后。不重记的话，这笔钱会被当成赚的，要亏掉约 601 才会停。

**1. AWS：停程序。** 在窗口里按 Ctrl-C，等它全平、自己退出：

```bash
tmux new -A -s live-mainnet
```

**2. AWS：改这四个数字，并把今天的起点移走（启动时重记）。** 只跑这一次，平时重启不要跑，不然当天的亏损会清零：

```bash
cd ~/popdex-latency-taker && sed -E -i 's/^(  order_notional_usd:)[^#]*/\1 500 /; s/^(  max_pos_notional_usd:)[^#]*/\1 1500 /; s/^(  max_gross_notional_usd:)[^#]*/\1 2000 /; s/^(  leverage:)[^#]*/\1 3 /' config/local_mainnet.yaml && mkdir -p state/old && mv state/day_mainnet_$(date -u +%F).json state/old/ ; grep -E '^  (order_notional|max_pos|max_gross|leverage|daily_loss)' config/local_mainnet.yaml | cut -d'#' -f1
```

**3. AWS：启动。**

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

- 输入地址前核对：每笔 500、每个品种最多 1500、合计最多 2000、杠杆 3。
- 启动后核对：「今天开始时 USDT 权益」和「现在」都是 809 左右。前一个还是 210 的话，马上按 Ctrl-C。

**每日亏损上限要和每单的大小配着看。** 12-24 以来最差的一轮亏了 55 bp：每单 500 是 2.7 USDT，三单都成交是 8.2。要改的话，停着的时候跑这条，把 6 换成你要的数：

```bash
cd ~/popdex-latency-taker && sed -E -i 's/^(  daily_loss_limit_usd:)[^#]*/\1 6 /' config/local_mainnet.yaml && grep '^  daily_loss' config/local_mainnet.yaml
```

### 9.7 加到 31 个币，减少程序卡顿（2026-12-27 起）

币怎么挑的、哪些没放进来，见 [RULES.md](RULES.md) 第 5 节。金额不用动：每单 500、每个币 1500、合计 2000，杠杆 3。

**1. Mac：用 GitHub Desktop 提交并推送。**

**2. AWS：停程序。** 在窗口里按 Ctrl-C，等它全平、自己退出：

```bash
tmux new -A -s live-mainnet
```

**3. AWS：更新代码、换成 31 个币、启动。** 配置里原来写着 7 个币的那一行会变成注释，没写就用程序自带的 31 个：

```bash
cd ~/popdex-latency-taker && git pull && sed -i '/^strategy:/,/^exits:/ s/^  symbols:.*/  # symbols: 没写，用程序自带的 31 个币/' config/local_mainnet.yaml && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

- 看到「品种 31 个」再输入地址。没看到就按 Ctrl-C：说明第 1 步还没推送成功。
- 第一次启动要把 24 个币的杠杆从 20 改成 3，一个一个改，约半分钟。以后就没有这一步了。
- 第一行状态（启动后约一分钟）应该显示「准备好的币 31/31」。少几个的话会写出是哪几个。
- 停止的时候先平手上有仓位的币，再清其余的，全部做完要几秒。

**4. AWS：看一下旧的录制服务有没有自己又跑起来。** 它设了开机自启，换机器重启之后可能又在跑，会抢 CPU：

```bash
systemctl is-active popdex-record
```

显示 `active` 就关掉：

```bash
sudo systemctl disable --now popdex-record
```

**以后想增减币：** 在配置的 `strategy:` 下面写一行 `  symbols: [BTCUSDT, ETHUSDT, …]`（前面两个空格），就只做写出来的这些。

**要知道的：**

- 合计 2000、每单 500，所以全部币加起来同时最多 4 单。几个币一起动的时候，后来的会因为「到了仓位上限」不发。12-28 改成分着用（9.9），12-29 又拿掉，改成每个币最多只放一单的钱（9.12）。
- 写入额度用得更快，但成交会补回来。看状态行里的「写入额度」，剩 2,000 时停止开仓。

### 9.8 忙的时候不再停开仓（2026-12-28 起）

2026-12-27 21:33（UTC+8）很多币一起急跌。程序 16 秒里发了 69 笔开仓单，接着 58 秒一笔都没发，日报里多了「IP 权重快用完 26」。

- PopDEX 每个 IP 60 秒最多给 1,200 点请求额度。我们用到 900 就先不开仓，剩下的留给平仓。
- 发一单只占 1 点。但发完还会查回执，一次 2 点，最多查 4 次，主要是为了写日志。额度多半是这样用掉的（从代码和公开订单推断的，没有对过 AWS 的日志）。
- 现在用到 300 点，就不再为了写日志去查。只有一直没收到最终推送的单还会查，因为要靠它才知道这一单其实没下成。
- 日报多了一行「60 秒里用掉的请求额度」，写着最多用到多少、那 60 秒里发了几单。如果还是接近 900，说明原因不只是查回执。
- 结果：12-28 早上的日志里，60 秒最多用了 358 点，没有再因为额度停开仓。

更新：Mac 用 GitHub Desktop 提交并推送；AWS 等程序跑完（或按 Ctrl-C 停掉），再更新、启动：

```bash
cd ~/popdex-latency-taker && git pull && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

### 9.9 急行情时多发几单（2026-12-28 起）

很多币一起急动的时候，0x1986 有 152 次机会，我们只跟上 32 次；平时能跟上八成。AWS 日志里有两个原因，差不多各占一半：

- **额度满了（86 次）。** 每单 500、合计 2000，同时只能有 4 单在路上。急行情时一单从决定到落块中位 146 毫秒，平时 79；这 4 单没回来，新的就发不出去。
- **报价晚到（75 次）。** 币安的报价平时晚 3 毫秒，急行情时多半晚 80 到 110，最多 371；超过 100 就不开仓。晚在币安或网络，不是程序：那几秒程序最多只卡 2 毫秒，之前用 c7i.large、只做 6 个币时也一样晚，所以换机器没用。

改了两处：

- **额度分着用。**（12-29 已拿掉，见 9.12。）每单随剩下的额度变小：500、375、281、211……，小于 50 就不发。同时最多 9 单，以前是 4 单。每单、每个币、合计三个上限都不变。代价是同一个币连发时，后面几单比以前小。
- **报价晚到的上限从 100 放宽到 150 毫秒。**（结果不好，12-29 起收紧到 20，见 9.11。）05:22 和 07:08 那两次急行情，最晚的报价是 106 和 104 毫秒。风险是报价越旧，越可能追到已经反转的价格。

粗算同样那几次急行情，只看额度的话，能跟上的机会从三分之一变成六成。能不能成交、赚不赚，要实跑才知道。

**1. Mac：用 GitHub Desktop 提交并推送。**

**2. AWS：停程序。** 在窗口里按 Ctrl-C，等它全平、自己退出：

```bash
tmux new -A -s live-mainnet
```

**3. AWS：更新代码，把报价晚到的上限改成 150。** 配置文件里写着旧的 100，光更新代码不会变：

```bash
cd ~/popdex-latency-taker && git pull && sed -E -i 's/^(  max_feed_lag_ms:)[^#]*/\1 150 /' config/local_mainnet.yaml && grep '^  max_feed_lag' config/local_mainnet.yaml
```

看到 `max_feed_lag_ms: 150` 就对了。（12-29 起用 20，见 9.11。）

**4. 可选：每分钟最多开仓单从 120 放宽到 300。** 只做 7 个币（9.10）的话单数少很多，多半用不着。做 31 个币时，单子变小、变多以后，行情急的时候一分钟会超过 120 单（12-28 15:09 那一分钟发了 138 单），超过就先停一会儿（日报里写「每分钟开仓单太多」）。请求额度够用：一单只占 1 点，300 单加上平时的开销，离 900 还远。

```bash
cd ~/popdex-latency-taker && sed -E -i 's/^(  max_entries_per_min:)[^#]*/\1 300 /' config/local_mainnet.yaml && grep '^  max_entries' config/local_mainnet.yaml
```

**5. AWS：启动。**

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

输入地址前，看一下有没有「额度用掉得越多，下一单越小：500、375、281、211……」。没有就按 Ctrl-C：说明第 1 步还没推送成功。（12-29 起这一行换成「每单一样大」，见 9.12。）

以后看日报：「到了仓位上限」和「币安报价来得太慢」应该明显变少。

**结果（12-28 11:06 到 12-29 11:25，公开订单加 AWS 日志）：**

- 急行情时跟上的机会从 21% 变成 42%（只有 5 次急行情，57 个机会）；平时还是约八成。排队没变：两边都发单的 524 次里，0x1986 先到 505 次（96%）。
- 每发 100 单，因为额度满了没发的从 26 次降到 12 次，因为报价晚到没发的从 4 次降到 2 次。12-28 17:13 之后只做 7 个币，所以不全是这次改动的功劳。
- 每单 500 以后（12-27 15:00 到 12-29 11:25）62 轮，−4.53 USDT；之前每单 20 和 100 的 50 轮是 +0.72。
- 亏的钱集中在 9 轮：那一刻两边一共吃到 1,000 USD 以上，说明挂单量很大，价格多半不会马上回来。这 9 轮 −8.36，其余 53 轮 +3.83。只有 9 轮，还不算定论。
- 粗算：同样这 62 轮，如果每轮最多吃到 100 USD，合计约 +0.14，也就是差不多打平，还没扣机器费。

### 9.10 在 7 个币和 31 个币之间换

2026-12-28 17:11 改成最早的 7 个（BTC、ETH、ENA、WLD、OP、VVV、TAO），12-29 又改回 31 个。只改 AWS 上的配置，不用更新代码。每单、每个币、合计、门槛都不变。

**1. AWS：停程序。** 在窗口里按 Ctrl-C，等到显示「✅ 已撤单全平」：

```bash
tmux new -A -s live-mainnet
```

从 31 个换成 7 个时，一定要等这一行：换完以后，程序不检查另外 24 个币，也不会去平它们。没看到的话，先把所有币清掉：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml kill --all
```

**2. AWS：在同一个窗口里，跑下面其中一条。** 换好就启动，看到「品种 31 个」或「品种 7 个」再输入地址，数目不对就按 Ctrl-C。

31 个：

```bash
cd ~/popdex-latency-taker && sed -i '/^strategy:/,/^exits:/ s/^  symbols:.*/  # symbols: 没写，用程序自带的 31 个币/' config/local_mainnet.yaml && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

7 个：

```bash
cd ~/popdex-latency-taker && sed -E -i '/^strategy:/,/^exits:/ s/^  (# )?symbols:.*/  symbols: [BTCUSDT, ETHUSDT, ENAUSDT, WLDUSDT, OPUSDT, VVVUSDT, TAOUSDT]/' config/local_mainnet.yaml && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

### 9.11 币安报价晚到 20 毫秒以上就不下单（2026-12-29 起）

9.9 把上限从 100 放宽到 150 毫秒，结果不好，现在收紧到 20。平时只晚 3 毫秒左右，受影响的开仓单约占 7%。

AWS 日志，每单 500 以来（12-27 15:00 到 12-29 下午）71 轮，−4.92 USDT：

| 决定时币安报价晚了多久 | 开仓单 | 做完 | 赚 | 合计（USDT） |
|---|---|---|---|---|
| 20 毫秒以内 | 8,656 | 66 轮 | 36 轮 | −1.32 |
| 20 到 100 毫秒 | 548 | 3 轮 | 1 轮 | −1.83 |
| 100 毫秒以上（放宽后才有） | 72 | 2 轮 | 0 轮 | −1.77 |

- 报价晚到，下单就比别人晚。最后那 2 轮，0x1986 都比我们早到：HYPE（−1.53）早一个区块，BNB（−0.24）早三个区块。我们吃到的是它拿剩的。
- 一共只有 5 轮，不算定论。但收紧的代价小：这些单本来就很少成交，成交的又多半是亏的。
- 这是少亏，不是保证赚：就算这两天一直用 20，也还是 −1.32。
- 日报里「币安报价来得太慢」会变多，是正常的。

同一次检查里，另外两个想法没有用，没加：

- **旧价那里挂的量太大就不吃。** 决定时挂着 1,000 USD 以上的 24 轮 −2.22，以下的 47 轮 −2.70，看不出界线。亏最多的 ARB（−2.59），决定时只挂着 12 USD，落块时却吃到 1,001：多出来的是决定以后才挂上的，下单前看不到。
- **币安买卖价差太宽就不吃。** 刚好相反，价差最窄的那组亏得最多。

只改 AWS 上的配置，不用更新代码。先在窗口里按 Ctrl-C，等到「✅ 已撤单全平」，再在同一个窗口里运行：

```bash
cd ~/popdex-latency-taker && sed -E -i 's/^(  max_feed_lag_ms:)[^#]*/\1 20 /' config/local_mainnet.yaml && grep '^  max_feed_lag_ms: 20 ' config/local_mainnet.yaml && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

第一行显示 `max_feed_lag_ms: 20` 就对了。什么都没显示、程序也没启动的话，说明配置里没有这一行。

### 9.12 每单 300，每个币最多 300，每单一样大（2026-12-29 起）

每单 100 太小，500 又试过不好。用真实的轮重算不同的大小（每单 500 那段时间，12-27 15:00 到 12-29 16:32，72 轮；每一单按新的上限截小，平仓价照实际的，扣 6 bp 手续费，没扣机器费）：

| 每单 / 每个币最多 | 全部 72 轮（USDT） | 去掉报价晚到的 3 轮 | 最亏的一轮 |
|---|---|---|---|
| 100 / 100 | +0.24 | +1.23 | −0.47 |
| 200 / 200 | +0.22 | +1.72 | −0.93 |
| **300 / 300** | **+0.18** | **+2.14** | **−1.39** |
| 500 / 500 | −0.40 | +2.21 | −2.04 |
| 300 / 600 | −1.00 | +1.39 | −1.50 |
| 500 / 1500（当时的设置，也是每单一样大） | −3.18 | −0.15 | −2.50 |

那 72 轮实际是 −4.65。报价晚到的 3 轮（VVV −2.04、HYPE −1.53、BNB −0.24），用现在的 20 毫秒不会做；但 20 毫秒就是看了这几轮才定的，所以这一列偏好看，别当成以后能赚的数。

- **300 是合适的上限。** 再加到 500，多赚的很少，坏的时候亏得更多。
- **每个币的上限要和每单一样大。** 让同一个币接着买第二单（300 / 600），两列都更差。
- **300 不会变成 100 的三倍。** 赚的 38 轮里，吃到的金额中位只有 80 USD：旧价那里多半就剩这么多。从 100 加到 300，开仓的总金额只变成约 1.9 倍。0x1986 自己在这 31 个币上的 648 轮（10 秒内平的）也一样，86% 不到 300 USD。
- 这是两天的数据，只说明 100 到 300 差不多，不说明一定赚。

**「越来越小」拿掉了。** 它是 12-28 加的，防止一个币连发几单把合计 2000 占满。现在一个币最多 300，合计够 6 个币同时各放一单，第 7 个用剩下的 200。0x1986 在 12-28 那 6 小时里，有 3 次同时动了 7 个币以上；碰到这种时候，后面的币要等前面的单有结果（约 0.1 秒）。

日报里「到了仓位上限」会变多，是正常的：同一个币一次只放一单。

**1. Mac：用 GitHub Desktop 提交并推送。**

**2. AWS：停程序。** 在窗口里按 Ctrl-C，等到显示「✅ 已撤单全平」：

```bash
tmux new -A -s live-mainnet
```

**3. AWS：在同一个窗口里，更新代码、改成 300、启动。** 想用 200 的话，把两个 300 都换成 200：

```bash
cd ~/popdex-latency-taker && git pull && sed -E -i 's/^(  order_notional_usd:)[^#]*/\1 300 /; s/^(  max_pos_notional_usd:)[^#]*/\1 300 /' config/local_mainnet.yaml && .venv/bin/python -m popdex_taker --config config/local_mainnet.yaml live --live --duration 86400
```

输入地址前核对这两行，不对就按 Ctrl-C：

- 「每笔 300 USD；每个品种最多 300；合计最多 2000；杠杆 3」
- 「每单一样大，额度快用完时才会小一点：300、300、300、300……」。如果显示的还是「下一单越小」，说明第 1 步还没推送成功。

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

- `logs/live_YYYY-MM-DD.jsonl`（UTC 日期，每行的 `net` 标明是 testnet 还是 mainnet；`report` 只看配置里那个网络的）：每笔开仓单和平仓单（发单时看到的价格、结果）、回执、每一轮（扣费后盈亏、平仓原因）、开仓后 1/5/30 秒的结果、有机会但没下单的原因、提醒、停止原因。用 `oid`（订单编号）连起来；`report --out 文件.json` 会把每笔开仓单的这些合成一行。跨 UTC 零点的用 `report --days 2` 把两天合在一起看。
- 终端每 60 秒一行状态：行情、几个币准备好了、开仓单和成交数、做完几轮、仓位、今天盈亏、写入额度、这 60 秒里程序卡顿 10 毫秒以上的次数和最长一次（怎么看见「日报里的延迟怎么看」）。⚠️ 开头的是提醒（日亏损、品种被关、行情断线超过 10 秒、对账不一致、额度偏低）。Telegram 提醒还没做。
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
  收到行情到发出 …
  RPC 返回 …；第一个推送 …；最终推送 …
  开仓落块（1 = 发出后的第一个块）：成交的 {…}，没成交的 {…}；发出到落块 …
  晚几个区块 k（落块 − 发单时见到的最新块，就是回测里的 k）：{…}（区块间隔 … ms）
  各 k 的成交（成交/开仓单）：k=1 …，k=2 …
```

- **币安内部（E−T）**：币安自己从撮合到发出推送用了多久。
- **币安到我们（收到−E）**：从币安发出推送到我们程序读到。M1 在同一台机器上录的平时约 2 毫秒；2026-12-21 测试网开仓那一刻中位 41 毫秒。行情急的时候多半晚 80 到 110 毫秒，和机器、币种多少无关（见 9.9）。
- **程序卡顿**：程序每 10 毫秒看一次表（一分钟约 5,700 次），记下晚了多久才醒。卡顿时所有消息都得等。「信号时」是每个信号那一刻的卡顿，**主要看这个**；整段里 ≥10 ms 的次数多几次，没碰上信号就没有影响。
  - 2026-12-27 起会写明是哪一种。「程序在忙」：我们自己的代码占着。「机器没按时叫醒」：我们没事做，机器晚了才叫醒，t3.micro 这种和别人共用 CPU 的小机器比较多。
  - 同一个版本（12-24），c7i.large 跑 21 小时只有 1 次，t3.micro 跑 26 分钟就有 6 次。
  - 在 t3.micro 上，2026-12-26 18:36 左右突然变多：之前 21 个小时一共 47 次，最多的一小时 7 次；之后每小时 164 到 247 次，其中 ≥50 ms 的一共 113 次，最长 191 ms。那时程序没有重启，也没有更新；后来换版本、加到 31 个币，频率也没变。
  - 12-27 15:25 把实例停止再启动过一次（通常会换到另一台物理机），没有变少：之后四分钟 37 次，不算刚启动的第一分钟是三分钟 16 次。也不像 CPU 额度用完：T3 默认不限速，我们平均用约 5%，基准线是 10%。**为什么变多，还没查出来。**
  - 能确定的是，独占 CPU 的 c7i.large 上几乎没有。想彻底没有就得换它，一天约 2.7 美元；现在赚得还没这么多，不值得。
  - 对下单影响很小：12-26 08:00 到 12-27 15:00 有 1,572 个信号，那一刻平均卡 0.5 ms，最长 29 ms。
  - 币多不是原因：2026-12-27 在 Mac 上三份程序同时跑 10 分钟（真实行情，不下单）。7 个币 25 次，31 个币旧程序 27 次、新程序 21 次，多数发生在同一秒；新程序的 21 次全部是机器没按时叫醒。
  - 程序自己会造成的两种已经改掉。币安一下子涌来几百条报价：现在只看每个币最新的一条（一次来 1,000 条时，卡住的时间中位从 7 ms 降到 2 ms，发单早约 4 ms）。Python 清理内存：启动好之后不再翻看那些一直要用的旧东西（翻一遍从十几毫秒降到几毫秒）。
  - 「币安到我们」大，「程序卡顿」也大：慢在我们这边（换机器、减轻程序的活）。
  - 「币安到我们」大，「程序卡顿」很小：慢在币安或网络，我们改不了。2026-12-28 在 Mac 上把程序故意拖慢试过：只要是程序读不过来，那一刻的卡顿一定在 100 毫秒以上。
  - 监控几个币的影响（2026-12-24，用录下的行情在本机放慢重放）：t3.micro 正常时，6 个币比 2 个币慢不到 1 毫秒；CPU 只剩一半时，行情一动要多等约 10 到 30 毫秒。
- **开仓落块**：开仓单落在发出后第几个块。2026-12-21 测试网：成交的 4 笔里 3 笔落在第 1 块；没成交的 8 笔里 7 笔落在第 2 块或更晚。
- **收到行情到发出**：我们收到那条行情（币安或 PopDEX）到把单子发出去，程序自己用的时间。
- **k**：和回测的 k 算法一样。
- **各 k 的成交**：每个 k 发了几笔、成交几笔。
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

按小时收费，c7i.large 每小时约 0.11 美元（t3.micro 约 0.014），不在免费套餐里。不用的时候按同样的步骤改回 `t3.micro`，或者直接停机。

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
| thin | 旧报价不到最小下单金额（10 USDT） |
| lag | 币安报价来得太慢 |
| crossed | PopDEX 盘口的买一价高过卖一价 |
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
