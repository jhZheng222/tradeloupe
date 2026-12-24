"""Conservative pipeline baseline for Binance spot dry-run.

This strategy exists to validate data, execution, persistence, and alerting.
It is not evidence of profitable alpha and must pass the research gates before
any live deployment.
"""

from pandas import DataFrame

import talib.abstract as ta
from freqtrade.strategy import IStrategy
from technical import qtpylib


class QTraderBaseline(IStrategy):
    INTERFACE_VERSION = 3

    can_short = False
    timeframe = "1h"
    startup_candle_count = 100
    process_only_new_candles = True

    minimal_roi = {
        "0": 0.04,
        "720": 0.02,
        "1440": 0.0,
    }
    stoploss = -0.05
    trailing_stop = False

    use_exit_signal = True
    exit_profit_only = False
    ignore_roi_if_entry_signal = False

    order_types = {
        "entry": "limit",
        "exit": "limit",
        "stoploss": "market",
        "stoploss_on_exchange": False,
    }
    order_time_in_force = {"entry": "GTC", "exit": "GTC"}

    @property
    def protections(self):
        return [
            {
                "method": "CooldownPeriod",
                "stop_duration_candles": 2,
            },
            {
                "method": "StoplossGuard",
                "lookback_period_candles": 72,
                "trade_limit": 2,
                "stop_duration_candles": 24,
                "only_per_pair": False,
            },
            {
                "method": "MaxDrawdown",
                "lookback_period_candles": 168,
                "trade_limit": 5,
                "stop_duration_candles": 48,
                "max_allowed_drawdown": 0.08,
            },
        ]

    plot_config = {
        "main_plot": {
            "ema_fast": {"color": "#2563eb"},
            "ema_slow": {"color": "#dc2626"},
        },
        "subplots": {
            "RSI": {"rsi": {"color": "#16a34a"}},
        },
    }

    def populate_indicators(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe["ema_fast"] = ta.EMA(dataframe, timeperiod=20)
        dataframe["ema_slow"] = ta.EMA(dataframe, timeperiod=50)
        dataframe["rsi"] = ta.RSI(dataframe, timeperiod=14)
        dataframe["volume_mean_20"] = dataframe["volume"].rolling(20).mean()
        return dataframe

    def populate_entry_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[
            (
                qtpylib.crossed_above(dataframe["ema_fast"], dataframe["ema_slow"])
                & (dataframe["close"] > dataframe["ema_slow"])
                & (dataframe["rsi"] >= 50)
                & (dataframe["rsi"] <= 68)
                & (dataframe["volume"] > 0)
                & (dataframe["volume"] >= dataframe["volume_mean_20"] * 0.8)
            ),
            ["enter_long", "enter_tag"],
        ] = (1, "ema20_50_rsi")
        return dataframe

    def populate_exit_trend(self, dataframe: DataFrame, metadata: dict) -> DataFrame:
        dataframe.loc[
            (
                qtpylib.crossed_below(dataframe["ema_fast"], dataframe["ema_slow"])
                | (dataframe["rsi"] > 75)
            )
            & (dataframe["volume"] > 0),
            ["exit_long", "exit_tag"],
        ] = (1, "trend_or_rsi_exit")
        return dataframe

