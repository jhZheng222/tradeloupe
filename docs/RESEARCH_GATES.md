# Research and release gates

> ⚠️ **历史文件，已不适用于当前版本。** 当前系统只在本机 `127.0.0.1` 运行，不需要 Docker、不需要服务器部署、也不需要公网，另见 [README](../README.md)。
> 本文保留作工程参考（freqtrade 时代的原始基线），照着它做不会得到现在的 TradeLoupe。

## Data gate

- Download fresh Binance candles through Freqtrade.
- Check missing timestamps, duplicate candles, time zone, delisted periods,
  and spot symbol naming.
- Keep training, validation, and final test periods separate.

For supplemental public market context, run `make download-context` and review
`user_data/data/market_context/market_context_manifest.json` before analysis.
The downloader aligns all series to complete UTC dates and records coverage in
the manifest. Check `non_288_row_dates` and `non_5m_interval_dates` under each
open-interest symbol before resampling or backtesting; exclude incomplete days
or mark them explicitly. Keep these observations separate from the spot candle
files:

- Binance funding rates are event observations, normally every eight hours.
- Binance USD-M open-interest archive metrics are sampled every five minutes.
  The files also contain Binance long/short ratio fields.
- Coin Metrics `AdrActCnt` (active addresses) and `TxCnt` are daily metrics for
  DOGE, BTC, and ETH. They are network-activity proxies, not user counts.
- Coin Metrics `FlowInExNtv` and `FlowOutExNtv` are daily native-unit exchange
  flows for BTC and ETH. `exchange_netflow_native` is inflow minus outflow, so
  positive values mean net inflow to exchanges. DOGE exchange flows and PEPE
  token-level activity/flows are unavailable in this public collection.
- `1000PEPEUSDT` is the PEPE perpetual contract; its derivatives data should
  not be treated as spot-token or on-chain PEPE measurements.

Use funding and five-minute open interest as derivatives context, and daily
on-chain series for multi-day or regime analysis. These mixed densities are
most defensible for four-hour to daily studies; an hourly strategy can use
completed daily values only after they become available. Do not forward-fill a
daily observation into earlier intraday candles or interpret correlation as a
causal trading edge. These data are research inputs only and do not enable
futures trading in the spot dry-run bot.

## Backtest gate

- Run lookahead and recursive-bias analysis.
- Include exchange fees and conservative slippage assumptions.
- Compare against buy-and-hold and a no-trade baseline.
- Require adequate trade count and stable results across multiple market
  regimes; a single profitable period is not sufficient.

The reproducible bias checks are `make lookahead` and `make recursive`.
`config-analysis.json` changes market-order pricing only for Freqtrade's
lookahead tool; it is never loaded by the running bot.

## Dry-run gate

- Run for at least four weeks or 100 closed trades, whichever is later.
- Reconcile signals, simulated fills, restarts, database persistence, and
  Feishu alerts.
- Record error rate, rejected/stale orders, drawdown, and backtest-to-dry-run
  deviation.

## Live gate

- Separate Binance subaccount and live database.
- Spot only for the first rollout; futures remain disabled.
- Risk per trade no greater than 0.5% of account equity.
- Daily loss at 2% pauses new entries and requires manual review.
- Start with an explicitly approved capital cap and scale only after a new
  review period.
