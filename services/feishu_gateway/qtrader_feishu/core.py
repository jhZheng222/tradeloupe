from __future__ import annotations

import base64
import hmac
import json
import os
import threading
import urllib.error
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Iterable

HELP_TEXT = """[q-trader] 可用命令
/状态 - 机器人状态和持仓数量
/持仓 - 当前模拟持仓
/收益 - dry-run 收益摘要
/余额 - dry-run 余额
/健康 - 交易循环健康状态
/帮助 - 显示本列表

飞书只提供只读查询，不能下单、启停机器人或修改策略。"""

COMMAND_ALIASES = {
    "help": "help",
    "帮助": "help",
    "status": "status",
    "状态": "status",
    "positions": "positions",
    "持仓": "positions",
    "profit": "profit",
    "收益": "profit",
    "balance": "balance",
    "余额": "balance",
    "health": "health",
    "健康": "health",
}


class ConfigurationError(ValueError):
    pass


class FreqtradeApiError(RuntimeError):
    pass


def csv_set(value: str | None) -> frozenset[str]:
    return frozenset(item.strip() for item in (value or "").split(",") if item.strip())


def required_env(environ: dict[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value or value.startswith("replace-with"):
        raise ConfigurationError(f"{name} is required")
    return value


@dataclass(frozen=True)
class GatewayConfig:
    app_id: str
    app_secret: str
    allowed_chat_ids: frozenset[str]
    allowed_open_ids: frozenset[str]
    bind_token: str
    notify_chat_id: str
    freqtrade_url: str
    freqtrade_username: str
    freqtrade_password: str
    listen_port: int
    log_level: str

    @classmethod
    def from_env(cls, environ: dict[str, str] | None = None) -> "GatewayConfig":
        env = dict(os.environ if environ is None else environ)
        allowed_chat_ids = csv_set(env.get("FEISHU_ALLOWED_CHAT_IDS"))
        allowed_open_ids = csv_set(env.get("FEISHU_ALLOWED_OPEN_IDS"))
        bind_token = env.get("FEISHU_BIND_TOKEN", "").strip()
        has_allowlist = bool(allowed_chat_ids or allowed_open_ids)
        if not has_allowlist and (not bind_token or bind_token.startswith("replace-with")):
            raise ConfigurationError(
                "a Feishu allowlist or FEISHU_BIND_TOKEN is required"
            )
        if has_allowlist and bind_token:
            raise ConfigurationError("FEISHU_BIND_TOKEN must be cleared after binding")
        if bind_token and len(bind_token) < 24:
            raise ConfigurationError("FEISHU_BIND_TOKEN must be at least 24 characters")

        try:
            listen_port = int(env.get("FEISHU_GATEWAY_PORT", "8090"))
        except ValueError as exc:
            raise ConfigurationError("FEISHU_GATEWAY_PORT must be an integer") from exc
        if not 1 <= listen_port <= 65535:
            raise ConfigurationError("FEISHU_GATEWAY_PORT is out of range")

        log_level = env.get("FEISHU_LOG_LEVEL", "WARNING").strip().upper()
        if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ConfigurationError("FEISHU_LOG_LEVEL is invalid")

        return cls(
            app_id=required_env(env, "FEISHU_APP_ID"),
            app_secret=required_env(env, "FEISHU_APP_SECRET"),
            allowed_chat_ids=allowed_chat_ids,
            allowed_open_ids=allowed_open_ids,
            bind_token=bind_token,
            notify_chat_id=env.get("FEISHU_NOTIFY_CHAT_ID", "").strip(),
            freqtrade_url=env.get(
                "FREQTRADE_INTERNAL_URL", "http://freqtrade:8080/api/v1"
            ).rstrip("/"),
            freqtrade_username=required_env(env, "FREQTRADE_API_USERNAME"),
            freqtrade_password=required_env(env, "FREQTRADE_API_PASSWORD"),
            listen_port=listen_port,
            log_level=log_level,
        )

    def is_authorized(self, chat_id: str, open_id: str) -> bool:
        return chat_id in self.allowed_chat_ids or open_id in self.allowed_open_ids

    @property
    def binding_mode(self) -> bool:
        return bool(self.bind_token)


class MessageDeduplicator:
    def __init__(self, capacity: int = 2048):
        self._capacity = capacity
        self._message_ids: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()

    def seen(self, message_id: str) -> bool:
        if not message_id:
            return False
        with self._lock:
            if message_id in self._message_ids:
                self._message_ids.move_to_end(message_id)
                return True
            self._message_ids[message_id] = None
            while len(self._message_ids) > self._capacity:
                self._message_ids.popitem(last=False)
            return False


def extract_message_text(content: str, mention_keys: Iterable[str] = ()) -> str | None:
    try:
        payload = json.loads(content)
    except (TypeError, json.JSONDecodeError):
        return None
    text = payload.get("text") if isinstance(payload, dict) else None
    if not isinstance(text, str):
        return None
    for key in mention_keys:
        text = text.replace(key, " ")
    return " ".join(text.strip().split())


def parse_command(content: str, mention_keys: Iterable[str] = ()) -> str | None:
    text = extract_message_text(content, mention_keys)
    if text is None:
        return None
    normalized = text.casefold()
    if normalized.startswith("/"):
        normalized = normalized[1:]
    return COMMAND_ALIASES.get(normalized)


def valid_bind_command(
    content: str, expected_token: str, mention_keys: Iterable[str] = ()
) -> bool:
    text = extract_message_text(content, mention_keys)
    if not text:
        return False
    parts = text.split(" ", 1)
    if len(parts) != 2 or parts[0].casefold() not in {"/绑定", "/bind"}:
        return False
    return hmac.compare_digest(parts[1].strip(), expected_token)


class FreqtradeClient:
    def __init__(self, base_url: str, username: str, password: str, timeout: float = 5):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        credentials = base64.b64encode(f"{username}:{password}".encode()).decode()
        self.authorization = f"Basic {credentials}"

    def get(self, endpoint: str) -> Any:
        request = urllib.request.Request(
            f"{self.base_url}/{endpoint.lstrip('/')}",
            headers={"Authorization": self.authorization},
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.load(response)
        except (urllib.error.URLError, ValueError, json.JSONDecodeError) as exc:
            raise FreqtradeApiError(f"Freqtrade endpoint failed: {endpoint}") from exc


def _number(value: Any, digits: int = 4) -> str:
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "-"


def _percent_from_ratio(value: Any) -> str:
    try:
        return f"{float(value) * 100:.2f}%"
    except (TypeError, ValueError):
        return "-"


class CommandService:
    def __init__(self, api: FreqtradeClient):
        self.api = api

    def execute(self, command: str) -> str:
        handlers = {
            "help": lambda: HELP_TEXT,
            "status": self.status,
            "positions": self.positions,
            "profit": self.profit,
            "balance": self.balance,
            "health": self.health,
        }
        handler = handlers.get(command)
        return handler() if handler else HELP_TEXT

    def status(self) -> str:
        config = self.api.get("show_config")
        trades = self.api.get("status")
        exchange = config.get("exchange", "-")
        if isinstance(exchange, dict):
            exchange = exchange.get("name", "-")
        return "\n".join(
            [
                "[q-trader] 运行状态",
                f"机器人: {config.get('bot_name', '-')}",
                f"状态: {config.get('state', 'running')}",
                f"模式: {config.get('runmode', 'dry_run')} / {config.get('trading_mode', 'spot')}",
                f"交易所: {exchange}",
                f"策略: {config.get('strategy', '-')}",
                f"周期: {config.get('timeframe', '-')}",
                f"当前持仓: {len(trades) if isinstance(trades, list) else 0}",
            ]
        )

    def positions(self) -> str:
        trades = self.api.get("status")
        if not isinstance(trades, list) or not trades:
            return "[q-trader] 当前没有模拟持仓。"
        lines = [f"[q-trader] 当前模拟持仓 ({len(trades)})"]
        for trade in trades[:10]:
            direction = "空" if trade.get("is_short") else "多"
            lines.append(
                f"#{trade.get('trade_id', '-')} {trade.get('pair', '-')} {direction} | "
                f"开仓 {_number(trade.get('open_rate'))} | "
                f"现价 {_number(trade.get('current_rate'))} | "
                f"盈亏 {_percent_from_ratio(trade.get('profit_ratio'))}"
            )
        if len(trades) > 10:
            lines.append(f"其余 {len(trades) - 10} 笔请在 FreqUI 查看。")
        return "\n".join(lines)

    def profit(self) -> str:
        profit = self.api.get("profit")
        closed = profit.get("closed_trade_count", profit.get("trade_count", 0))
        return "\n".join(
            [
                "[q-trader] dry-run 收益",
                f"已平仓: {closed}",
                f"已实现: {_number(profit.get('profit_closed_coin'))} {profit.get('stake_currency', 'USDT')}",
                f"已实现收益率: {_percent_from_ratio(profit.get('profit_closed_ratio'))}",
                f"总收益: {_number(profit.get('profit_all_coin'))} {profit.get('stake_currency', 'USDT')}",
                f"总收益率: {_percent_from_ratio(profit.get('profit_all_ratio'))}",
                f"胜/负: {profit.get('winning_trades', 0)}/{profit.get('losing_trades', 0)}",
            ]
        )

    def balance(self) -> str:
        balance = self.api.get("balance")
        currencies = balance.get("currencies", []) if isinstance(balance, dict) else []
        visible = []
        for item in currencies:
            amount = item.get("balance", item.get("total", 0))
            try:
                if float(amount) > 0:
                    visible.append(item)
            except (TypeError, ValueError):
                continue
        lines = ["[q-trader] dry-run 余额"]
        for item in visible[:10]:
            amount = item.get("balance", item.get("total"))
            lines.append(f"{item.get('currency', '-')}: {_number(amount)}")
        if len(lines) == 1:
            lines.append("暂无可用余额数据。")
        return "\n".join(lines)

    def health(self) -> str:
        ping = self.api.get("ping")
        health = self.api.get("health")
        api_status = ping.get("status", "unknown") if isinstance(ping, dict) else "unknown"
        return "\n".join(
            [
                "[q-trader] 健康状态",
                f"API: {api_status}",
                f"最后循环: {health.get('last_process', '-')}",
                f"进程时间戳: {health.get('last_process_ts', '-')}",
            ]
        )


def extract_notification(payload: Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    content = payload.get("content")
    if isinstance(content, dict) and isinstance(content.get("text"), str):
        return content["text"].strip()
    if isinstance(payload.get("text"), str):
        return payload["text"].strip()
    return None
