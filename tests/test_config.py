import tempfile
import unittest
from pathlib import Path

from popdex_taker.__main__ import _symbols
from popdex_taker.config import Config, ConfigError, apply_network, load_config

ROOT = Path(__file__).resolve().parents[1]


def write_yaml(text: str) -> Path:
    handle = tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8")
    handle.write(text)
    handle.close()
    return Path(handle.name)


class ConfigTest(unittest.TestCase):
    def test_example_config_loads_with_the_spec_defaults(self):
        cfg = load_config(ROOT / "config" / "example.yaml")
        self.assertEqual(cfg.endpoints.binance_ws, "wss://fstream.binance.com/public/stream")
        self.assertEqual(cfg.endpoints.popdex_chain_id, 2184)
        self.assertEqual(cfg.strategy.symbols[:2], ["BTCUSDT", "ETHUSDT"])
        self.assertEqual((len(cfg.strategy.symbols), len(set(cfg.strategy.symbols))), (31, 31))
        self.assertEqual((cfg.strategy.entry_margin_bp, cfg.strategy.ratio_window_s), (10.0, 60.0))
        self.assertEqual((cfg.exits.hold_max_ms, cfg.exits.stop_bp), (10_000, 25.0))
        self.assertFalse(cfg.live.enabled)
        # limits default to 2x and 3x the order size
        self.assertEqual(cfg.risk.pos_limit_usd, 400.0)
        self.assertEqual(cfg.risk.gross_limit_usd, 600.0)

    def test_example_matches_the_built_in_defaults(self):
        self.assertEqual(load_config(ROOT / "config" / "example.yaml"), Config())

    def test_no_file_gives_defaults(self):
        self.assertEqual(load_config(None), Config())

    def test_unknown_key_is_rejected(self):
        with self.assertRaisesRegex(ConfigError, "unknown key"):
            load_config(write_yaml("strategy:\n  entry_marign_bp: 12\n"))

    def test_wrong_type_is_rejected(self):
        with self.assertRaisesRegex(ConfigError, "strategy.entry_margin_bp"):
            load_config(write_yaml("strategy:\n  entry_margin_bp: ten\n"))
        with self.assertRaisesRegex(ConfigError, "live.enabled"):
            load_config(write_yaml("live:\n  enabled: 1\n"))

    def test_impossible_settings_are_rejected(self):
        for text, name in (("exits:\n  hold_max_ms: 0\n", "hold_max_ms"),
                           ("strategy:\n  resend_step_bp: 0\n", "resend_step_bp"),
                           ("strategy:\n  min_gain_bp: -1\n", "min_gain_bp"),
                           ("strategy:\n  max_orders_at_once: 0\n", "max_orders_at_once"),
                           ("strategy:\n  entry_margin_bp_by_symbol: {ETHUSDT: 0}\n", "entry margins"),
                           ("strategy:\n  ratio_window_s: 20\n", "ratio_min_samples")):
            with self.assertRaisesRegex(ConfigError, name):
                load_config(write_yaml(text))
        with self.assertRaisesRegex(ConfigError, "max_pos_notional_usd"):
            load_config(write_yaml("risk:\n  order_notional_usd: 500\n  max_pos_notional_usd: 100\n"))
        with self.assertRaisesRegex(ConfigError, "popdex_topics"):
            load_config(write_yaml("record:\n  popdex_topics: [books1, orderbook]\n"))

    def test_live_needs_a_daily_loss_limit(self):
        with self.assertRaisesRegex(ConfigError, "daily_loss_limit_usd"):
            load_config(write_yaml("live:\n  enabled: true\n"))
        cfg = load_config(write_yaml("live:\n  enabled: true\nrisk:\n  daily_loss_limit_usd: 50\n"))
        self.assertTrue(cfg.live.enabled)

    def test_per_symbol_margin_and_symbol_map(self):
        cfg = load_config(write_yaml(
            "strategy:\n  entry_margin_bp_by_symbol: {ETHUSDT: 12}\nsymbol_map: {NEWUSDT: NEW2USDT}\n"
        ))
        self.assertEqual(cfg.strategy.entry_margin_for("ETHUSDT"), 12.0)
        self.assertEqual(cfg.strategy.entry_margin_for("BTCUSDT"), 10.0)
        self.assertEqual(cfg.binance_symbol("NEWUSDT"), "NEW2USDT")
        self.assertEqual(cfg.binance_symbol("BTCUSDT"), "BTCUSDT")
        self.assertEqual(cfg.binance_symbol("kPEPEUSDT"), "1000PEPEUSDT")  # known without a setting

    def test_names_typed_on_the_command_line(self):
        self.assertEqual(_symbols("btcusdt, kPEPEUSDT,ETHUSDT"), ["BTCUSDT", "kPEPEUSDT", "ETHUSDT"])
        self.assertEqual(_symbols("kaitousdt"), ["KAITOUSDT"])
        self.assertIsNone(_symbols(None))

    def test_network_sets_every_popdex_address(self):
        cfg = load_config(write_yaml("account:\n  network: testnet\n  address: '0x" + "ab" * 20 + "'\n"))
        self.assertEqual(cfg.endpoints.popdex_rest, "https://testnet-api.popdex.xyz")
        self.assertEqual(cfg.endpoints.popdex_ws, "wss://testnet-ws.popdex.xyz/v1/ws/public")
        self.assertEqual(cfg.endpoints.popdex_rpc, "https://testnet-api.popdex.xyz/api/v1/web3/rpc")
        self.assertEqual(cfg.endpoints.popdex_chain_id, 34952)
        self.assertEqual(cfg.account.main, "0x" + "ab" * 20)
        self.assertTrue(str(cfg.account.key_path()).endswith("agent_testnet.key"))
        apply_network(cfg, "mainnet")
        self.assertEqual(cfg.endpoints.popdex_rpc, "https://api.popdex.xyz/api/v1/web3/rpc")
        self.assertEqual(cfg.endpoints.popdex_chain_id, 2184)
        self.assertTrue(str(cfg.account.key_path()).endswith("agent_mainnet.key"))

    def test_bad_account_values_are_rejected(self):
        for text in ("account:\n  network: devnet\n", "account:\n  address: '0x123'\n",
                     "account:\n  main_address: 'abc'\n"):
            with self.assertRaises(ConfigError):
                load_config(write_yaml(text))


if __name__ == "__main__":
    unittest.main()
