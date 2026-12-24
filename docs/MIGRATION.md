# Legacy migration boundary

> ⚠️ **历史文件，已不适用于当前版本。** 当前系统只在本机 `127.0.0.1` 运行，不需要 Docker、不需要服务器部署、也不需要公网，另见 [README](../README.md)。
> 本文保留作工程参考（freqtrade 时代的原始基线），照着它做不会得到现在的 TradeLoupe。

Source repository: `/Users/zhengxiaoyu/quant-trading-system`

## Preserve

- Original SQLite databases, reports, and logs as read-only evidence.
- Strategy ideas: EMA+RSI, Livermore, MACD, Bollinger, and multi-strategy logic.
- Historical Binance candles after timestamp, gaps, duplicates, and symbol
  conventions are independently validated.
- Feishu message wording and operational lessons.

## Do not migrate into production

- The custom exchange execution clients and WebSocket lifecycle code.
- Existing CLI/start-stop wrappers and placeholder commands.
- Old trade rows into Freqtrade's live database.
- Existing 20x-30x leverage and full-position defaults.
- Backtest profit claims that do not reproduce with fees, funding, slippage,
  and out-of-sample periods.

The first migrated strategy is an intentionally simple EMA/RSI baseline. Its
job is to validate the new pipeline, not to claim alpha. Livermore is the next
candidate only after the baseline produces trustworthy backtest and dry-run
artifacts.

