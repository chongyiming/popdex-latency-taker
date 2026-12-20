# AWS 东京部署说明（M1：测速 + 录数据）

M1 只读行情：机器上不放任何密钥，也不发交易。下面每一步都由你自己操作。

## 0. 把代码放上 GitHub（只做一次，在你的 Mac 上）

1. 打开 GitHub Desktop → File → Add Local Repository → Choose… 选 `popdex-latency-taker` 文件夹 → Add Repository。
2. 点 **Publish repository**。名字保持 `popdex-latency-taker`，**勾选 Keep this code private**（不要公开，里面有策略设计）→ Publish Repository。
3. 生成一个只读 token，AWS 机器下载代码时用。仓库是私有的，没有它下载不了。
   GitHub 网站 → 右上角头像 → Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token：
   - Token name：随便填，例如 `aws-clone`
   - Expiration：30 天
   - Repository access：Only select repositories → 选 `popdex-latency-taker`
   - Permissions → Repository permissions → Contents：**Read-only**
   - 生成后复制下来（以 `github_pat_` 开头）。它只能读这一个仓库，不能改。不要发给我，也不要写进任何文件。

## 1. 开三台测速机器

- 区域：ap-northeast-1（东京）。
- 可用区要按 **可用区 ID** 选：`apne1-az1`、`apne1-az2`、`apne1-az4`，每个开一台。可用区名字（1a、1c、1d）在不同 AWS 账户里对应的机房不一样，ID 才是固定的。创建实例时，选子网的地方会显示可用区 ID。
- 机型：c7i.large。系统：Amazon Linux 2023（Ubuntu 24.04 也可以）。
- 硬盘：50 GB gp3（最后留下的那台要用来录数据）。
- 安全组：入站只开 SSH，来源选"我的 IP"。
- 机器按小时收费，不用的马上终止。

## 2. 每台机器：下载代码、安装（约 3 分钟）

SSH 登录后，下面三条命令**一条一条粘贴运行**。第 2 条会停下来问用户名和 token，如果三条一起粘贴，后面的命令会被当成用户名读走。

1. 装 git（Ubuntu 自带，跳过这条）：

```bash
sudo dnf install -y git
```

2. 下载代码。Username 填你的 GitHub 用户名；Password 粘贴第 0 步的 token（屏幕上不显示，粘贴后直接回车）：

```bash
git clone https://github.com/<你的GitHub用户名>/popdex-latency-taker.git
```

3. 安装：装好 Python 和时间同步（chrony），建虚拟环境，最后跑单元测试，看到 `OK` 就成功了：

```bash
cd ~/popdex-latency-taker && bash deploy/setup_ec2.sh
```

最后会显示时钟状态：`System time` 应该在 0.001 秒以内。延迟是用"本机收到时间 − 交易所时间"算的，所以时钟要准。

## 3. 测速（三台同一时间跑，10 分钟）

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker probe --duration 600
```

- 跑完会在屏幕上打印一份报告。**把三台的报告整段复制，贴给我就行**，里面没有敏感信息。完整的 JSON 存在 `reports/` 里，需要时再拿。
- 每台机器的 REST/RPC 用量约每分钟 125 权重（上限 1,200）。留意报告里"IP 权重用量"这一行：在家里测时，这个数远高于 125，说明有别人和我们共用计数。如果在 AWS 上也远高于 125，一定要告诉我，下单前必须先弄清楚。
- 报告最后一行"比较可用区看这个"：币安延迟 + PopDEX RPC 单程延迟，越小越好。

我看完报告后告诉你留哪台，另外两台终止掉。

## 4. 在留下的那台连续录 24 小时

```bash
cd ~/popdex-latency-taker && bash deploy/start_recorder.sh
```

- 它会把录制装成系统服务：你退出登录也继续录，断线会自动重连，程序停了会自动重启，机器重启后也会自动开始。
- 看日志（每分钟一行统计，Ctrl-C 只是不看了，不会停止录制）：`journalctl -u popdex-record -f`
- 数据量：本机试跑约 48 MB/小时，一天约 1.2 GB，行情忙的时候可能多 2–3 倍。50 GB 硬盘够录一个月左右。

满 24 小时后运行（数据多，可能要几分钟）：

```bash
cd ~/popdex-latency-taker && .venv/bin/python -m popdex_taker summary
```

把屏幕输出整段贴给我。它会列出每小时的数据量、断线次数和时长、各个品种多久没有消息。PopDEX 盘口只在变化时推送，单个品种几秒没推送是正常的；要看的是"整条连接"那一行和币安的缺口。

不想录了：`sudo systemctl disable --now popdex-record`

## 5. 以后更新代码（例如 M2 写好之后）

1. 在 Mac 上：GitHub Desktop 左边会列出改动的文件。左下角 Summary 写一句说明 → **Commit to main** → 上方 **Push origin**。
2. 在 AWS 机器上：

```bash
cd ~/popdex-latency-taker && git pull
```

`git pull` 同样会问用户名和 token。如果录制服务在跑，更新后再运行一次 `bash deploy/start_recorder.sh`，让它用上新代码。

## 6. 以后的里程碑要你自己做的事（现在不用做）

- M3：步骤见 [LIVE.md](LIVE.md)：在 AWS 生成代理密钥，在你自己的电脑上授权（只授权交易用的账户，设到期时间），领测试币，运行下单检查。
- M4：主网小额 live 由你自己启动。
- 主钱包私钥永远不放到服务器上，也不放进 GitHub。
