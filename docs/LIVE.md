# 实盘准备（M3）：代理密钥、授权、下单检查、一键平仓

这一步做好了"下单"这一层：编码、签名、发送、读回执和账户推送，加上几个由你运行的工具。
策略本身（合理价、信号、自动开平仓、风控、live 模式）是 M4，还没有写。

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
| ioc-fill | 高于卖一价 0.2% 的 IOC 买单，最小数量 | 应该成交，有仓位 |
| close | 只减仓的 IOC 卖单 | 仓位回到 0 |
| kill | 再开一次仓，然后撤单 + 平仓 | 多久回到没有仓位 |

每笔都是最小数量（BTC 约 0.0002，约 20 美元）。中途任何一步失败，它会停下；如果当时有仓位，会自动平掉。
把终端输出整段贴给我。报告文件在 `reports/check_<时间>.json`。

测试网 BTC 盘口如果是空的，会显示"没有买一或卖一价"，换品种：`check --symbol ETHUSDT`。

## 8. 换主网

1. 在 PopDEX 网页给要交易的账户小额充值（用子账户就再做一次第 4 步的转账，去掉 `--network testnet`）。
2. AWS：`config/local.yaml` 里 `network: testnet` 改成 `network: mainnet`，地址按主网的填。
3. AWS：`agent new` 生成主网代理（另一把密钥 `agent_mainnet.key`）。
4. Mac：第 5 步的命令去掉 `--network testnet`。
5. AWS：`agent status`，然后 `check`，把输出贴给我。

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
