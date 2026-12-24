PYTHON ?= python3
CONTEXT_WORKERS ?= 6

.PHONY: check compose-config pull build-feishu list-strategies download download-context backtest lookahead recursive up down logs feishu-logs health backup

check:
	$(PYTHON) -m unittest discover -s tests -v
	$(PYTHON) -m compileall -q user_data/strategies tests scripts
	docker compose --env-file .env.example config --quiet
	docker compose --env-file .env.example --profile feishu config --quiet

compose-config:
	docker compose --env-file .env.example config

pull:
	docker compose pull

build-feishu:
	docker compose --profile feishu build feishu-gateway

list-strategies:
	docker compose run --rm freqtrade list-strategies \
		--config /freqtrade/user_data/config.json

download:
	docker compose run --rm freqtrade download-data \
		--config /freqtrade/user_data/config.json \
		--exchange binance \
		--pairs DOGE/USDT PEPE/USDT BTC/USDT ETH/USDT \
		--timeframes 1h 1d \
		--days 1096

download-context:
	docker compose run --rm --no-deps \
		-v "$(CURDIR)/scripts:/scripts:ro" \
		--entrypoint python freqtrade -u \
		/scripts/download_market_context.py \
		--output-dir /freqtrade/user_data/data/market_context \
		--workers $(CONTEXT_WORKERS)

backtest:
	docker compose run --rm freqtrade backtesting \
		--config /freqtrade/user_data/config.json \
		--strategy QTraderBaseline \
		--timeframe 1h \
		--export trades

lookahead:
	docker compose run --rm freqtrade lookahead-analysis \
		--config /freqtrade/user_data/config.json \
		--config /freqtrade/user_data/config-analysis.json \
		--strategy QTraderBaseline \
		--timeframe 1h \
		--timerange 20231112- \
		--minimum-trade-amount 100 \
		--targeted-trade-amount 300

recursive:
	docker compose run --rm freqtrade recursive-analysis \
		--config /freqtrade/user_data/config.json \
		--strategy QTraderBaseline \
		--timeframe 1h \
		--timerange 20231112- \
		--startup-candle 100 200 500

up:
	./scripts/preflight.sh
	docker compose up -d

down:
	docker compose down

logs:
	docker compose logs -f --tail=200 freqtrade

feishu-logs:
	docker compose --profile feishu logs -f --tail=200 feishu-gateway

health:
	./scripts/health.sh

backup:
	./scripts/backup.sh
