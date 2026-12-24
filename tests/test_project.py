import ast
import json
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "user_data" / "config.json"
ANALYSIS_CONFIG_PATH = ROOT / "user_data" / "config-analysis.json"
STRATEGY_PATH = ROOT / "user_data" / "strategies" / "QTraderBaseline.py"
COMPOSE_PATH = ROOT / "docker-compose.yml"
PREFLIGHT_PATH = ROOT / "scripts" / "preflight.sh"
DOCKERIGNORE_PATH = ROOT / ".dockerignore"
GATEWAY_ROOT = ROOT / "services" / "feishu_gateway"
sys.path.insert(0, str(GATEWAY_ROOT))

from qtrader_feishu.core import (  # noqa: E402
    CommandService,
    ConfigurationError,
    GatewayConfig,
    MessageDeduplicator,
    extract_notification,
    parse_command,
    valid_bind_command,
)


class ProjectConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))

    def test_dry_run_spot_is_the_only_enabled_mode(self):
        self.assertIs(self.config["dry_run"], True)
        self.assertEqual(self.config["trading_mode"], "spot")
        self.assertEqual(self.config["margin_mode"], "")

    def test_binance_has_no_credentials_in_git(self):
        exchange = self.config["exchange"]
        self.assertEqual(exchange["name"], "binance")
        self.assertEqual(exchange["key"], "")
        self.assertEqual(exchange["secret"], "")

    def test_initial_pairlist_is_explicit(self):
        self.assertEqual(
            self.config["exchange"]["pair_whitelist"],
            ["DOGE/USDT", "PEPE/USDT"],
        )
        self.assertEqual(self.config["pairlists"], [{"method": "StaticPairList"}])

    def test_bias_analysis_uses_market_compatible_pricing_override(self):
        analysis = json.loads(ANALYSIS_CONFIG_PATH.read_text(encoding="utf-8"))
        self.assertEqual(analysis["entry_pricing"]["price_side"], "other")
        self.assertEqual(analysis["exit_pricing"]["price_side"], "other")

    def test_feishu_payload_targets_internal_gateway_and_is_disabled(self):
        webhook = self.config["webhook"]
        self.assertIs(webhook["enabled"], False)
        self.assertEqual(webhook["url"], "http://feishu-gateway:8090/freqtrade")
        self.assertEqual(webhook["format"], "json")
        for event in ("status", "entry_fill", "exit_fill"):
            self.assertEqual(webhook[event]["msg_type"], "text")
            self.assertIn("text", webhook[event]["content"])
            self.assertIn("[q-trader]", webhook[event]["content"]["text"])

    def test_api_is_only_published_on_loopback(self):
        compose = COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertIn('"127.0.0.1:8080:8080"', compose)
        self.assertNotIn('"8080:8080"', compose)
        self.assertNotIn('"0.0.0.0:8080:8080"', compose)

    def test_freqtrade_image_uses_an_exact_release(self):
        compose = COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertIn("freqtradeorg/freqtrade:2026.6", compose)
        self.assertNotIn("freqtradeorg/freqtrade:stable", compose)
        self.assertNotIn("freqtradeorg/freqtrade:develop", compose)

    def test_preflight_checks_binance_market_metadata(self):
        preflight = PREFLIGHT_PATH.read_text(encoding="utf-8")
        self.assertIn("/api/v3/exchangeInfo?symbol=DOGEUSDT", preflight)
        self.assertNotIn("/api/v3/ping", preflight)

    def test_preflight_rejects_broad_env_permissions(self):
        preflight = PREFLIGHT_PATH.read_text(encoding="utf-8")
        self.assertIn("find .env -prune -perm -077 -print", preflight)
        self.assertIn("chmod 600 .env", preflight)

    def test_feishu_gateway_is_profiled_and_not_published(self):
        compose = COMPOSE_PATH.read_text(encoding="utf-8")
        self.assertIn('profiles: ["feishu"]', compose)
        self.assertIn("http://feishu-gateway:8090/freqtrade", compose)
        self.assertNotIn('"8090:8090"', compose)
        self.assertIn("no-new-privileges:true", compose)

    def test_preflight_requires_feishu_allowlist(self):
        preflight = PREFLIGHT_PATH.read_text(encoding="utf-8")
        self.assertIn("FEISHU_ALLOWED_CHAT_IDS", preflight)
        self.assertIn("FEISHU_ALLOWED_OPEN_IDS", preflight)
        self.assertIn("FEISHU_NOTIFY_CHAT_ID", preflight)

    def test_docker_build_context_excludes_runtime_secrets(self):
        dockerignore = DOCKERIGNORE_PATH.read_text(encoding="utf-8").splitlines()
        self.assertIn(".env", dockerignore)
        self.assertIn("backups/", dockerignore)
        self.assertIn("user_data/*.sqlite*", dockerignore)


class BaselineStrategyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse(STRATEGY_PATH.read_text(encoding="utf-8"))
        cls.strategy = next(
            node
            for node in cls.tree.body
            if isinstance(node, ast.ClassDef) and node.name == "QTraderBaseline"
        )
        cls.assignments = {
            target.id: ast.literal_eval(node.value)
            for node in cls.strategy.body
            if isinstance(node, ast.Assign)
            for target in node.targets
            if isinstance(target, ast.Name)
        }

    def test_strategy_is_spot_only(self):
        self.assertIs(self.assignments["can_short"], False)

    def test_strategy_uses_one_hour_candles(self):
        self.assertEqual(self.assignments["timeframe"], "1h")

    def test_baseline_stoploss_is_capped(self):
        self.assertGreaterEqual(self.assignments["stoploss"], -0.05)


class FeishuGatewayTests(unittest.TestCase):
    def setUp(self):
        self.valid_env = {
            "FEISHU_APP_ID": "cli_test",
            "FEISHU_APP_SECRET": "secret",
            "FEISHU_ALLOWED_CHAT_IDS": "oc_allowed",
            "FEISHU_ALLOWED_OPEN_IDS": "",
            "FEISHU_NOTIFY_CHAT_ID": "oc_notify",
            "FREQTRADE_API_USERNAME": "qtrader",
            "FREQTRADE_API_PASSWORD": "password",
        }

    def test_gateway_configuration_fails_closed_without_allowlist(self):
        env = dict(self.valid_env)
        env["FEISHU_ALLOWED_CHAT_IDS"] = ""
        with self.assertRaises(ConfigurationError):
            GatewayConfig.from_env(env)

    def test_gateway_supports_one_time_binding_without_allowlist(self):
        env = dict(self.valid_env)
        env["FEISHU_ALLOWED_CHAT_IDS"] = ""
        env["FEISHU_BIND_TOKEN"] = "a" * 32
        config = GatewayConfig.from_env(env)
        self.assertTrue(config.binding_mode)
        self.assertTrue(
            valid_bind_command(
                json.dumps({"text": "/绑定 " + "a" * 32}, ensure_ascii=False),
                "a" * 32,
            )
        )

    def test_gateway_rejects_bind_token_after_allowlisting(self):
        env = dict(self.valid_env)
        env["FEISHU_BIND_TOKEN"] = "a" * 32
        with self.assertRaises(ConfigurationError):
            GatewayConfig.from_env(env)

    def test_gateway_authorizes_chat_or_user(self):
        config = GatewayConfig.from_env(self.valid_env)
        self.assertTrue(config.is_authorized("oc_allowed", ""))
        self.assertFalse(config.is_authorized("oc_other", "ou_other"))

    def test_command_parser_handles_group_mention_and_chinese(self):
        content = json.dumps({"text": "@_user_1 /状态"}, ensure_ascii=False)
        self.assertEqual(parse_command(content, ["@_user_1"]), "status")
        self.assertEqual(parse_command(json.dumps({"text": "/profit"})), "profit")
        self.assertIsNone(parse_command(json.dumps({"text": "/start"})))

    def test_message_deduplicator_rejects_retries(self):
        deduplicator = MessageDeduplicator(capacity=2)
        self.assertFalse(deduplicator.seen("m1"))
        self.assertTrue(deduplicator.seen("m1"))
        self.assertFalse(deduplicator.seen("m2"))
        self.assertFalse(deduplicator.seen("m3"))
        self.assertFalse(deduplicator.seen("m1"))

    def test_notification_extracts_freqtrade_nested_text(self):
        payload = {"msg_type": "text", "content": {"text": "[q-trader] fill"}}
        self.assertEqual(extract_notification(payload), "[q-trader] fill")

    def test_status_command_formats_read_only_api_data(self):
        class FakeApi:
            responses = {
                "show_config": {
                    "bot_name": "q-trader-binance-dryrun",
                    "state": "running",
                    "runmode": "dry_run",
                    "trading_mode": "spot",
                    "exchange": "binance",
                    "strategy": "QTraderBaseline",
                    "timeframe": "1h",
                },
                "status": [{"trade_id": 1}],
            }

            def get(self, endpoint):
                return self.responses[endpoint]

        result = CommandService(FakeApi()).execute("status")
        self.assertIn("dry_run / spot", result)
        self.assertIn("当前持仓: 1", result)


if __name__ == "__main__":
    unittest.main()
