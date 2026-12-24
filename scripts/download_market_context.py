#!/usr/bin/env python3
"""Download public derivatives and on-chain context for q-trader research."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple
from xml.etree import ElementTree


UTC = dt.timezone.utc
START_DATE = dt.date(2023, 11, 12)
BINANCE_FAPI = "https://fapi.binance.com"
BINANCE_ARCHIVE_API = "https://s3-ap-northeast-1.amazonaws.com/data.binance.vision/"
BINANCE_ARCHIVE_DOWNLOAD = "https://data.binance.vision/"
COINMETRICS_API = "https://community-api.coinmetrics.io/v4/timeseries/asset-metrics"
S3_NS = {"s3": "http://s3.amazonaws.com/doc/2006-03-01/"}
FUTURES_SYMBOLS = ("DOGEUSDT", "BTCUSDT", "ETHUSDT", "1000PEPEUSDT")
ACTIVITY_ASSETS = ("doge", "btc", "eth")
EXCHANGE_FLOW_ASSETS = ("btc", "eth")
OI_FIELDS = (
    "create_time",
    "symbol",
    "sum_open_interest",
    "sum_open_interest_value",
    "count_toptrader_long_short_ratio",
    "sum_toptrader_long_short_ratio",
    "count_long_short_ratio",
    "sum_taker_long_short_vol_ratio",
)


def request_bytes(url: str, params: Optional[Dict[str, str]] = None) -> bytes:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "q-trader-research/1.0", "Accept": "*/*"},
    )
    last_error = None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            last_error = error
            if error.code not in (429, 500, 502, 503, 504):
                raise
            retry_after = error.headers.get("Retry-After")
            delay = min(float(retry_after), 30) if retry_after else min(2**attempt, 16)
        except (urllib.error.URLError, TimeoutError) as error:
            last_error = error
            delay = min(2**attempt, 16)
        time.sleep(delay)
    raise RuntimeError(f"Request failed after retries: {url}") from last_error


def request_json(url: str, params: Dict[str, str]) -> object:
    return json.loads(request_bytes(url, params))


def chunk_date_range(
    start: dt.date, end: dt.date, chunk_days: int = 90
) -> List[Tuple[dt.date, dt.date]]:
    if chunk_days < 1:
        raise ValueError("chunk_days must be positive")
    chunks = []
    cursor = start
    while cursor <= end:
        chunk_end = min(end, cursor + dt.timedelta(days=chunk_days - 1))
        chunks.append((cursor, chunk_end))
        cursor = chunk_end + dt.timedelta(days=1)
    return chunks


def metric_date_from_key(key: str) -> Optional[dt.date]:
    match = re.search(r"-(\d{4}-\d{2}-\d{2})\.zip$", key)
    if not match:
        return None
    return dt.date.fromisoformat(match.group(1))


def calculate_exchange_netflow(inflow: Optional[str], outflow: Optional[str]) -> str:
    if inflow in (None, "") or outflow in (None, ""):
        return ""
    try:
        return str(Decimal(inflow) - Decimal(outflow))
    except InvalidOperation:
        return ""


def date_range(start: dt.date, end: dt.date) -> Iterable[dt.date]:
    cursor = start
    while cursor <= end:
        yield cursor
        cursor += dt.timedelta(days=1)


def utc_day_end_ms(day: dt.date) -> int:
    next_midnight = dt.datetime.combine(day + dt.timedelta(days=1), dt.time(), UTC)
    return int(next_midnight.timestamp() * 1000) - 1


def write_gzip_csv(path: Path, fields: Sequence[str], rows: Iterable[Dict[str, str]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    try:
        with gzip.open(temporary, "wt", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction="ignore")
            writer.writeheader()
            writer.writerows(rows)
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def download_funding(symbol: str, start_ms: int, end_ms: int, output_dir: Path) -> int:
    cursor = start_ms
    records = {}
    while cursor <= end_ms:
        rows = request_json(
            f"{BINANCE_FAPI}/fapi/v1/fundingRate",
            {
                "symbol": symbol,
                "startTime": str(cursor),
                "endTime": str(end_ms),
                "limit": "1000",
            },
        )
        if not isinstance(rows, list):
            raise RuntimeError(f"Unexpected funding response for {symbol}")
        if not rows:
            break
        for row in rows:
            timestamp = int(row["fundingTime"])
            if start_ms <= timestamp <= end_ms:
                records[timestamp] = {
                    "symbol": symbol,
                    "funding_time_ms": str(timestamp),
                    "funding_rate": row["fundingRate"],
                    "mark_price": row.get("markPrice", ""),
                }
        last_timestamp = int(rows[-1]["fundingTime"])
        if last_timestamp < cursor:
            raise RuntimeError(f"Funding pagination stalled for {symbol}")
        cursor = last_timestamp + 1
        if len(rows) < 1000:
            break

    path = output_dir / f"funding_rates_{symbol}.csv.gz"
    write_gzip_csv(
        path,
        ("symbol", "funding_time_ms", "funding_rate", "mark_price"),
        (records[key] for key in sorted(records)),
    )
    return len(records)


def list_oi_archives(symbol: str, start: dt.date, end: dt.date) -> List[Tuple[dt.date, str]]:
    prefix = f"data/futures/um/daily/metrics/{symbol}/"
    marker = None
    archives = []
    while True:
        params = {"prefix": prefix, "max-keys": "1000"}
        if marker:
            params["marker"] = marker
        root = ElementTree.fromstring(request_bytes(BINANCE_ARCHIVE_API, params))
        keys = [
            element.findtext("s3:Key", namespaces=S3_NS)
            for element in root.findall("s3:Contents", S3_NS)
        ]
        for key in keys:
            if not key:
                continue
            archive_date = metric_date_from_key(key)
            if archive_date and start <= archive_date <= end:
                archives.append((archive_date, key))
        if root.findtext("s3:IsTruncated", namespaces=S3_NS) != "true" or not keys:
            break
        marker = keys[-1]

    archives.sort()
    if not archives:
        raise RuntimeError(f"{symbol} has no OI archive in the requested period")
    latest_archive_date = archives[-1][0]
    present = {archive_date for archive_date, _ in archives}
    missing = sorted(set(date_range(start, latest_archive_date)) - present)
    if missing:
        sample = ", ".join(day.isoformat() for day in missing[:5])
        raise RuntimeError(f"{symbol} OI archive is missing {len(missing)} days: {sample}")
    return archives


def align_oi_archives(
    archive_sets: Dict[str, List[Tuple[dt.date, str]]], start: dt.date
) -> Tuple[dt.date, Dict[str, List[Tuple[dt.date, str]]]]:
    if not archive_sets or any(not archives for archives in archive_sets.values()):
        raise RuntimeError("OI archive discovery returned an empty symbol set")
    common_end = min(archives[-1][0] for archives in archive_sets.values())
    aligned = {}
    expected_days = (common_end - start).days + 1
    for symbol, archives in archive_sets.items():
        selected = [(day, key) for day, key in archives if day <= common_end]
        if len(selected) != expected_days or selected[0][0] != start:
            raise RuntimeError(f"{symbol} OI archive does not cover {start} through {common_end}")
        aligned[symbol] = selected
    return common_end, aligned


def normalize_metric_rows(rows, expected_symbol: str, expected_day: dt.date, source: str):
    for row in rows:
        if row["symbol"] != expected_symbol:
            raise RuntimeError(f"Unexpected symbol in {source}: {row['symbol']}")
        timestamp = dt.datetime.strptime(row["create_time"], "%Y-%m-%d %H:%M:%S")
        if timestamp.date() != expected_day:
            raise RuntimeError(f"Unexpected timestamp in {source}: {row['create_time']}")
    rows.sort(key=lambda row: row["create_time"])
    if any(rows[index]["create_time"] == rows[index - 1]["create_time"] for index in range(1, len(rows))):
        raise RuntimeError(f"Duplicate OI timestamp in {source}")
    return rows


def parse_metric_archive(payload: bytes, key: str, expected_symbol: str, expected_day: dt.date):
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        csv_files = [name for name in archive.namelist() if name.endswith(".csv")]
        if len(csv_files) != 1:
            raise RuntimeError(f"Unexpected CSV entries in {key}")
        with archive.open(csv_files[0]) as raw:
            stream = io.TextIOWrapper(raw, encoding="utf-8", newline="")
            reader = csv.DictReader(stream)
            if tuple(reader.fieldnames or ()) != OI_FIELDS:
                raise RuntimeError(f"Unexpected OI schema in {key}")
            rows = list(reader)
    return normalize_metric_rows(rows, expected_symbol, expected_day, key)


def read_metric_archive(key: str, expected_symbol: str, expected_day: dt.date):
    payload = request_bytes(BINANCE_ARCHIVE_DOWNLOAD + key)
    return parse_metric_archive(payload, key, expected_symbol, expected_day)


def is_regular_five_minute_day(rows) -> bool:
    if len(rows) != 288:
        return False
    timestamps = [dt.datetime.strptime(row["create_time"], "%Y-%m-%d %H:%M:%S") for row in rows]
    return (
        timestamps[0].time() == dt.time()
        and timestamps[-1].time() == dt.time(23, 55)
        and all(
            (timestamps[index] - timestamps[index - 1]).total_seconds() == 300
            for index in range(1, len(timestamps))
        )
    )


def download_open_interest(
    symbol: str,
    start: dt.date,
    end: dt.date,
    output_dir: Path,
    workers: int,
    archives: Optional[List[Tuple[dt.date, str]]] = None,
) -> Dict[str, int]:
    archives = archives or list_oi_archives(symbol, start, end)
    path = output_dir / f"open_interest_5m_{symbol}.csv.gz"
    temporary = path.with_suffix(path.suffix + ".tmp")
    row_count = 0
    non_288_row_days = []
    non_5m_interval_days = []
    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            payloads = pool.map(
                lambda item: request_bytes(BINANCE_ARCHIVE_DOWNLOAD + item[1]),
                archives,
            )
            with gzip.open(temporary, "wt", newline="", encoding="utf-8") as stream:
                writer = csv.DictWriter(stream, fieldnames=OI_FIELDS)
                writer.writeheader()
                previous_time = None
                for index, ((archive_date, key), payload) in enumerate(zip(archives, payloads), 1):
                    rows = parse_metric_archive(payload, key, symbol, archive_date)
                    for row in rows:
                        timestamp = dt.datetime.strptime(row["create_time"], "%Y-%m-%d %H:%M:%S")
                        if previous_time is not None and timestamp <= previous_time:
                            raise RuntimeError(f"Duplicate or unordered OI timestamp in {key}")
                        previous_time = timestamp
                        writer.writerow(row)
                    daily_count = len(rows)
                    row_count += daily_count
                    if daily_count != 288:
                        non_288_row_days.append(archive_date.isoformat())
                    if not is_regular_five_minute_day(rows):
                        non_5m_interval_days.append(archive_date.isoformat())
                    if index % 100 == 0 or index == len(archives):
                        print(f"  {symbol}: processed {index}/{len(archives)} OI daily files")
        temporary.replace(path)
    except Exception:
        temporary.unlink(missing_ok=True)
        raise
    return {
        "daily_files": len(archives),
        "rows": row_count,
        "non_288_row_days": len(non_288_row_days),
        "non_288_row_dates": non_288_row_days,
        "non_5m_interval_days": len(non_5m_interval_days),
        "non_5m_interval_dates": non_5m_interval_days,
    }


def fetch_coinmetrics_chunk(
    asset: str, metrics: str, start: dt.date, end: dt.date
) -> List[Dict[str, str]]:
    params = {
        "assets": asset,
        "metrics": metrics,
        "frequency": "1d",
        "start_time": start.isoformat(),
        "end_time": end.isoformat(),
        "limit_per_asset": "1000",
    }
    rows = []
    while True:
        response = request_json(COINMETRICS_API, params)
        if not isinstance(response, dict):
            raise RuntimeError(f"Unexpected Coin Metrics response for {asset}")
        if "error" in response:
            raise RuntimeError(f"Coin Metrics error for {asset}: {response['error']}")
        rows.extend(response.get("data", []))
        token = response.get("next_page_token")
        if not token:
            break
        params["next_page_token"] = token
    return rows


def download_coinmetrics(
    asset: str, metrics: str, start: dt.date, end: dt.date, output_dir: Path, dataset: str
) -> Dict[str, object]:
    rows = []
    for chunk_start, chunk_end in chunk_date_range(start, end, 90):
        rows.extend(fetch_coinmetrics_chunk(asset, metrics, chunk_start, chunk_end))
    rows.sort(key=lambda row: row["time"])
    unique_times = {row["time"] for row in rows}
    expected_days = (end - start).days + 1
    if len(unique_times) != len(rows):
        raise RuntimeError(f"Duplicate Coin Metrics timestamps for {asset}/{dataset}")
    if len(unique_times) != expected_days:
        raise RuntimeError(
            f"Coin Metrics coverage for {asset}/{dataset}: {len(unique_times)}/{expected_days} days"
        )

    fields = list(rows[0].keys()) if rows else ["asset", "time"]
    if dataset == "exchange_flows":
        fields.append("exchange_netflow_native")
        for row in rows:
            row["exchange_netflow_native"] = calculate_exchange_netflow(
                row.get("FlowInExNtv"), row.get("FlowOutExNtv")
            )
    path = output_dir / f"{dataset}_{asset}.csv.gz"
    write_gzip_csv(path, fields, rows)
    return {"path": path.name, "rows": len(rows), "first": rows[0]["time"], "last": rows[-1]["time"]}


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=Path("user_data/data/market_context"))
    parser.add_argument("--start-date", type=dt.date.fromisoformat, default=START_DATE)
    parser.add_argument("--workers", type=int, default=6)
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.workers < 1 or args.workers > 12:
        raise SystemExit("--workers must be between 1 and 12")
    requested_end_date = dt.datetime.now(UTC).date() - dt.timedelta(days=1)
    if args.start_date > requested_end_date:
        raise SystemExit("--start-date must not be after yesterday UTC")

    print("Discovering Binance open-interest archive coverage...")
    discovered_archives = {
        symbol: list_oi_archives(symbol, args.start_date, requested_end_date)
        for symbol in FUTURES_SYMBOLS
    }
    end_date, aligned_archives = align_oi_archives(discovered_archives, args.start_date)
    archive_lag_days = (requested_end_date - end_date).days
    if archive_lag_days > 2:
        raise RuntimeError(
            f"Latest common OI archive is {archive_lag_days} days behind requested end "
            f"{requested_end_date}: {end_date}"
        )
    if archive_lag_days:
        print(
            f"  Using common complete-through date {end_date}; "
            f"requested end {requested_end_date} is not yet published"
        )

    output_dir = args.output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    start_ms = int(dt.datetime.combine(args.start_date, dt.time(), UTC).timestamp() * 1000)
    # Keep every dataset aligned to complete UTC days; do not include today's
    # partial funding observations in a manifest ending at yesterday.
    end_ms = utc_day_end_ms(end_date)

    summary = {
        "generated_at_utc": dt.datetime.now(UTC).isoformat(),
        "period": {"start": args.start_date.isoformat(), "end": end_date.isoformat()},
        "requested_end_date": requested_end_date.isoformat(),
        "data_sources": {
            "binance_funding_rates": {
                "url": f"{BINANCE_FAPI}/fapi/v1/fundingRate",
                "frequency": "exchange event schedule, usually every 8 hours",
            },
            "binance_open_interest": {
                "url": BINANCE_ARCHIVE_DOWNLOAD,
                "archive_prefix": "data/futures/um/daily/metrics/",
                "frequency": "5 minutes",
            },
            "coin_metrics_community": {
                "url": COINMETRICS_API,
                "frequency": "daily",
            },
        },
        "funding_rates": {},
        "open_interest_5m": {},
        "onchain_activity": {},
        "exchange_flows": {},
    }

    print("Downloading Binance perpetual funding rates (public endpoint)...")
    for symbol in FUTURES_SYMBOLS:
        count = download_funding(symbol, start_ms, end_ms, output_dir)
        summary["funding_rates"][symbol] = {"rows": count, "file": f"funding_rates_{symbol}.csv.gz"}
        print(f"  {symbol}: {count} funding records")

    print("Downloading Binance five-minute open-interest archives...")
    for symbol in FUTURES_SYMBOLS:
        result = download_open_interest(
            symbol,
            args.start_date,
            end_date,
            output_dir,
            args.workers,
            archives=aligned_archives[symbol],
        )
        result["file"] = f"open_interest_5m_{symbol}.csv.gz"
        summary["open_interest_5m"][symbol] = result
        print(f"  {symbol}: {result['rows']} rows across {result['daily_files']} days")

    print("Downloading Coin Metrics public on-chain activity metrics...")
    for asset in ACTIVITY_ASSETS:
        result = download_coinmetrics(
            asset,
            "AdrActCnt,TxCnt",
            args.start_date,
            end_date,
            output_dir,
            "onchain_activity",
        )
        summary["onchain_activity"][asset] = result
        print(f"  {asset}: {result['rows']} daily rows")

    print("Downloading public exchange-flow metrics for BTC and ETH...")
    for asset in EXCHANGE_FLOW_ASSETS:
        result = download_coinmetrics(
            asset,
            "FlowInExNtv,FlowOutExNtv,SplyExNtv",
            args.start_date,
            end_date,
            output_dir,
            "exchange_flows",
        )
        summary["exchange_flows"][asset] = result
        print(f"  {asset}: {result['rows']} daily rows")

    summary["coverage_notes"] = [
        "Binance derivatives symbols are DOGEUSDT, BTCUSDT, ETHUSDT, and 1000PEPEUSDT.",
        "1000PEPEUSDT is the perpetual contract denomination for the PEPE spot token.",
        "Open interest archive records are five-minute observations; non-288-row and non-5m days are listed in the manifest.",
        "OI rows are sorted by create_time because Binance daily ZIP row order can be unsorted.",
        "Coin Metrics AdrActCnt counts active addresses, not distinct users.",
        "Public Coin Metrics exchange-flow metrics do not support DOGE; PEPE token exchange flows are not included.",
        "No account credentials or API keys are used by this downloader.",
    ]
    manifest = output_dir / "market_context_manifest.json"
    temporary = manifest.with_suffix(manifest.suffix + ".tmp")
    temporary.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    temporary.replace(manifest)
    print(f"Wrote manifest: {manifest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
