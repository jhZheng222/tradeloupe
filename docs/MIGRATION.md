# Legacy migration boundary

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

