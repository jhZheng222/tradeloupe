# Deployment baseline

> ⚠️ **历史文件，已不适用于当前版本。** 当前系统只在本机 `127.0.0.1` 运行，不需要 Docker、不需要服务器部署、也不需要公网，另见 [README](../README.md)。
> 本文保留作工程参考（freqtrade 时代的原始基线），照着它做不会得到现在的 TradeLoupe。

## Target

- Linux host with Docker Engine and the Docker Compose plugin.
- A fixed public egress IP that can reach Binance `exchangeInfo` market metadata.
- Application directory: `/opt/q-trader` owned by a dedicated service account.
- FreqUI is published only on `127.0.0.1:8080`.

Do not choose a server region from which Binance returns HTTP 451. Validate the
actual path from the target host before copying API credentials to it.

## First deployment

```bash
cp .env.example .env
chmod 600 .env
# Replace API password/JWT values and optionally configure Feishu.
./scripts/preflight.sh
docker compose pull
make list-strategies
make download
make backtest
docker compose up -d
./scripts/health.sh
```

Use an SSH tunnel to access FreqUI:

```bash
ssh -L 8080:127.0.0.1:8080 user@server
```

Then open `http://127.0.0.1:8080` locally. Do not publish port 8080 on the
server firewall or change the Compose mapping to `0.0.0.0`.

## Feishu

Use a Feishu enterprise self-built app, not a group custom bot. The gateway
uses the official `lark-oapi` SDK to receive events over a long-lived WebSocket
connection, so no public callback URL is required. Replies and Freqtrade alerts
are sent through the app bot OpenAPI.

Enable the bot capability and grant only these permissions:

- `im:message.p2p_msg:readonly`: read direct messages sent to the bot;
- `im:message.group_at_msg:readonly`: receive group messages that @mention the bot;
- `im:message:send_as_bot`: send and reply as the app bot.

Do not grant `im:message.group_msg`, which reads every user message in a group.
The gateway also does not need contacts, documents, approvals, user-ID fields,
or user-identity message permissions.

Under **Events and Callbacks**, select **Receive events using long connection**
and subscribe to **Receive messages v2.0** (`im.message.receive_v1`). Create and
publish an app version, then add the bot to the notification group.

Configure `.env` after obtaining the IDs from a received event or Feishu's API
debugger:

```dotenv
COMPOSE_PROFILES=feishu
FEISHU_ENABLED=true
FEISHU_APP_ID=cli_xxx
FEISHU_APP_SECRET=your-app-secret
FEISHU_ALLOWED_CHAT_IDS=oc_xxx
FEISHU_ALLOWED_OPEN_IDS=
FEISHU_BIND_TOKEN=
FEISHU_NOTIFY_CHAT_ID=oc_xxx
```

At least one `FEISHU_ALLOWED_CHAT_IDS` or `FEISHU_ALLOWED_OPEN_IDS` value is
required. Multiple IDs are comma-separated. `FEISHU_NOTIFY_CHAT_ID` is the
group that receives Freqtrade status and fill alerts. Never commit the App
Secret; `.env` must remain mode `0600`.

If the IDs are not yet known, use the one-time binding mode. Generate a random
token, keep notifications disabled, and start only the gateway profile:

```bash
openssl rand -hex 24
# Set COMPOSE_PROFILES=feishu, FEISHU_BIND_TOKEN=<result>,
# FEISHU_ENABLED=false, and leave both allowlists empty.
make up
```

Send `/绑定 <result>` to the bot in a direct message, or @mention the bot with
that command in the target group. The bot replies with the matching `chat_id`
and `open_id`. Stop the stack, write the chosen IDs to the allowlist, set
`FEISHU_BIND_TOKEN=` immediately, then enable notifications. Preflight rejects
an active bind token together with an allowlist and rejects notifications while
binding mode is active.

Available commands are `/状态`, `/持仓`, `/收益`, `/余额`, `/健康`, and `/帮助`.
They call only Freqtrade read endpoints. The gateway deliberately has no order,
force-entry, start/stop, configuration, or strategy mutation commands.

Build and inspect the gateway before the first start:

```bash
make build-feishu
docker compose --profile feishu run --rm feishu-gateway \
  python -m compileall -q /app/qtrader_feishu
make up
make health
make feishu-logs
```

## Secrets and live trading

Dry-run does not need Binance credentials. Do not enable live trading by only
changing `dry_run` to `false`. A live rollout additionally requires:

- a dedicated Binance subaccount where available;
- read and spot-trade permissions only, never withdrawal permission;
- API-key IP restriction to the server egress IP;
- a new live-trading SQLite database;
- explicit review of stake, pairlist, stoploss, and exchange order behavior;
- completion of all gates in `docs/RESEARCH_GATES.md`.

## Backup and update

Run `make backup` before every configuration or image update. The backup uses
SQLite's online backup command and also copies strategy/configuration state.
Store an encrypted copy outside the server.

Updates must pin a specific image version. Never deploy the `latest`, `stable`,
or `develop` moving tags directly to production.
