"""What the reasons in the log are called in the reports."""

EXIT_NAMES = {"fair": "回到平时的价", "time": "到时间", "stop": "止损", "entry": "反向开仓抵掉",
              "close_all": "closeAll 全平", "outside": "不是本程序的单", "end_of_data": "数据结束"}
SKIP_NAMES = {"lag": "币安报价来得太慢", "crossed": "盘口交叉", "thin": "旧价位不到最小金额", "size": "到了仓位上限",
              "leaving": "正在按市价平仓", "entry_rate": "每分钟开仓单太多", "disabled": "这个币被关掉了",
              "stopping": "正在停止", "feeds": "断线或刚重连", "warmup": "刚重连", "binance_down": "币安断线",
              "popdex_down": "PopDEX 断线", "binance_silent": "币安没消息", "popdex_silent": "PopDEX 没消息",
              "starting": "刚启动", "not_subscribed": "行情还没订阅好", "quota_low": "写入额度低", "sends_paused": "被限流，暂停发送",
              "ip_weight": "IP 权重快用完"}
