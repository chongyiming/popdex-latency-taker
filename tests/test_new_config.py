"""new-config: an old config file gets the new rule and keeps the user's own values."""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path

import yaml

from popdex_taker.__main__ import main
from popdex_taker.config import Config, ConfigError, load_config
from popdex_taker.tools.new_config import EXAMPLE, fill_in, own_values

ACCOUNT, MAIN = "0x" + "ab" * 20, "0x" + "12" * 20
OLD = f"""# an old file, as copied from the example of 2026-12-22
use_uvloop: true
endpoints:
  binance_ws: wss://somewhere.else/stream
  use_system_proxy: false
symbol_map: {{}}
record:
  symbols: [BTCUSDT, ETHUSDT, SOLUSDT]   # record a few more
  data_dir: data2
strategy:
  symbols: [BTCUSDT, ETHUSDT, SOLUSDT, XRPUSDT, HYPEUSDT, ZECUSDT]
  threshold_bp: 10            # 0.10%
  max_resends: 1
exits:
  exit_mode: taker
  hold_ms: 2000
risk:
  order_notional_usd: 20     # my size
  max_pos_notional_usd: null
  daily_loss_limit_usd: 2
  max_entries_per_min: 30
  leverage: 3
fees:
  taker_bp: 3.0
live:
  enabled: true
  telegram: nope
account:
  network: mainnet
  address: "{ACCOUNT}"
  main_address: '{MAIN}'
"""


class NewConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "local_mainnet.yaml"
        self.path.write_text(OLD, encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def command(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = main(["--config", str(self.path), *argv])
        return code, out.getvalue()

    def test_keeps_the_users_values_and_takes_the_new_rule(self):
        code, text = self.command("report")
        self.assertEqual(code, 2)
        self.assertIn(f"--config {self.path} new-config", text)  # says what to do

        code, text = self.command("new-config")
        self.assertEqual(code, 0, text)
        cfg, new = load_config(self.path), Config()
        self.assertEqual((cfg.account.network, cfg.account.address, cfg.account.main_address), ("mainnet", ACCOUNT, MAIN))
        self.assertEqual((cfg.risk.order_notional_usd, cfg.risk.daily_loss_limit_usd, cfg.risk.leverage), (20.0, 2.0, 3))
        self.assertEqual((cfg.fees.taker_bp, cfg.live.enabled, cfg.record.data_dir), (3.0, True, "data2"))
        self.assertEqual(cfg.record.symbols, ["BTCUSDT", "ETHUSDT", "SOLUSDT"])
        self.assertEqual((cfg.strategy, cfg.exits), (new.strategy, new.exits))
        self.assertEqual(cfg.risk.max_entries_per_min, new.risk.max_entries_per_min)
        self.assertEqual(cfg.endpoints.binance_ws, new.endpoints.binance_ws)

        body = self.path.read_text(encoding="utf-8")
        self.assertIn("  order_notional_usd: 20     # 每笔金额", body)  # the example's comments are there
        self.assertIn("  symbols: [BTCUSDT, ETHUSDT, SOLUSDT]   # ", body)
        self.assertIn("  network: mainnet ", body)
        self.assertIn(f'  address: "{ACCOUNT}"', body)  # without the quotes it would be a number
        self.assertEqual(self.path.with_name("local_mainnet.old.yaml").read_text(encoding="utf-8"), OLD)
        self.assertEqual(len(list(Path(self.tmp.name).iterdir())), 2)  # no draft left behind
        self.assertIn(ACCOUNT, text)
        self.assertIn("每笔 20 USDT；每个币最多 40；合计最多 60；杠杆 3；每日亏损上限 2 USDT", text)
        self.assertIn("live.telegram", text)  # not in the new format

        self.assertEqual(self.command("new-config")[0], 0)  # again: nothing to do
        self.assertEqual(self.path.read_text(encoding="utf-8"), body)

    def test_a_bad_value_changes_nothing(self):
        bad = OLD.replace(ACCOUNT, "0x123")
        self.path.write_text(bad, encoding="utf-8")
        code, text = self.command("new-config")
        self.assertEqual(code, 2)
        self.assertIn("account.address", text)
        self.assertEqual(self.path.read_text(encoding="utf-8"), bad)
        self.assertEqual(len(list(Path(self.tmp.name).iterdir())), 1)

    def test_only_a_file_of_your_own(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(main(["--config", str(EXAMPLE), "new-config"]), 2)
            self.assertEqual(main(["--config", str(self.path) + ".nope", "new-config"]), 2)

    def test_every_key_of_the_example_can_be_filled_in(self):
        text = EXAMPLE.read_text(encoding="utf-8")
        data = yaml.safe_load(text)
        same, missing = fill_in(text, own_values(data))
        self.assertEqual((yaml.safe_load(same), missing), (data, []))
        with self.assertRaises(ConfigError):
            load_config(self.path)


if __name__ == "__main__":
    unittest.main()
