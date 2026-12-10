#!/usr/bin/env python3
"""Rebuild public.kline_daily from Tushare into a shadow table, then replace."""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import pathlib
import tempfile
import time
from typing import Iterable

try:
    import pandas as pd
    import tushare as ts
except ImportError as exc:  # pragma: no cover
    raise SystemExit("tushare and pandas are required. Install collector/requirements.txt") from exc

from db import (
    PgConfig,
    add_pg_args,
    exec_psql_file,
    finish_job,
    psql_execute,
    psql_query,
    require_password,
    start_job,
)
from reconcile_daily import FIELDNAMES, build_tushare_daily_row, resolve_tushare_token
from sync_daily_basic import fetch_trade_dates_from_tushare


STAGE_TABLE = "public.kline_daily_tushare_rebuild_stage"
DEFAULT_DATE_FROM = dt.date(2021, 1, 1)
CHINA_TZ = dt.timezone(dt.timedelta(hours=8))


def parse_tushare_trade_date(value: object) -> dt.date:
    return dt.datetime.strptime(str(value).strip(), "%Y%m%d").date()


def today_china() -> dt.date:
    return dt.datetime.now(CHINA_TZ).date()


def fetch_index_ids(config: PgConfig) -> list[str]:
    rows = psql_query(
        config,
        """
        SELECT instrument_id
        FROM public.instruments
        WHERE type = 'index'
          AND COALESCE(status, 'active') = 'active'
        ORDER BY instrument_id;
        """,
    )
    return [row["instrument_id"] for row in rows if row.get("instrument_id")]


def write_csv(rows: list[dict[str, str | bool | None]], path: pathlib.Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(rows)


def create_stage_table(config: PgConfig) -> None:
    psql_execute(
        config,
        f"""
        DROP TABLE IF EXISTS {STAGE_TABLE};

        CREATE UNLOGGED TABLE {STAGE_TABLE} (
            instrument_id varchar(30) NOT NULL,
            trade_date date NOT NULL,
            open numeric(12,4),
            high numeric(12,4),
            low numeric(12,4),
            close numeric(12,4),
            volume bigint,
            amount numeric(16,2),
            pct_change numeric(8,4),
            amplitude numeric(8,4),
            change numeric(12,4),
            turnover numeric(8,4),
            created_at timestamptz DEFAULT now(),
            source varchar(20) NOT NULL,
            is_final boolean NOT NULL DEFAULT true,
            version integer NOT NULL DEFAULT 1,
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT kline_daily_tushare_rebuild_stage_pkey PRIMARY KEY (instrument_id, trade_date)
        );

        CREATE INDEX idx_kline_daily_tushare_rebuild_stage_date
            ON {STAGE_TABLE} (trade_date DESC, instrument_id);
        """,
    )


def build_stage_upsert_sql(csv_path: pathlib.Path) -> str:
    escaped_csv = str(csv_path).replace("'", "''")
    return f"""
BEGIN;

CREATE TEMP TABLE tmp_kline_daily_tushare_rebuild (
    instrument_id varchar(30),
    trade_date date,
    open numeric(12,4),
    high numeric(12,4),
    low numeric(12,4),
    close numeric(12,4),
    volume bigint,
    amount numeric(16,2),
    pct_change numeric(8,4),
    amplitude numeric(8,4),
    change numeric(12,4),
    turnover numeric(8,4),
    source varchar(20),
    is_final boolean,
    version integer,
    updated_at timestamptz
) ON COMMIT DROP;

\\copy tmp_kline_daily_tushare_rebuild FROM '{escaped_csv}' WITH (FORMAT csv, HEADER true)

INSERT INTO {STAGE_TABLE} (
    instrument_id,
    trade_date,
    open,
    high,
    low,
    close,
    volume,
    amount,
    pct_change,
    amplitude,
    change,
    turnover,
    source,
    is_final,
    version,
    updated_at
)
SELECT
    instrument_id,
    trade_date,
    open,
    high,
    low,
    close,
    volume,
    amount,
    pct_change,
    amplitude,
    change,
    turnover,
    source,
    is_final,
    version,
    updated_at
FROM tmp_kline_daily_tushare_rebuild
ON CONFLICT (instrument_id, trade_date) DO UPDATE SET
    open = EXCLUDED.open,
    high = EXCLUDED.high,
    low = EXCLUDED.low,
    close = EXCLUDED.close,
    volume = EXCLUDED.volume,
    amount = EXCLUDED.amount,
    pct_change = EXCLUDED.pct_change,
    amplitude = EXCLUDED.amplitude,
    change = EXCLUDED.change,
    turnover = EXCLUDED.turnover,
    source = EXCLUDED.source,
    is_final = EXCLUDED.is_final,
    version = EXCLUDED.version,
    updated_at = EXCLUDED.updated_at;

COMMIT;
"""


def stage_rows(config: PgConfig, rows: list[dict[str, str | bool | None]]) -> None:
    if not rows:
        return
    with tempfile.TemporaryDirectory(prefix="stockx_kline_daily_tushare_") as tmp_dir:
        tmp_path = pathlib.Path(tmp_dir)
        csv_path = tmp_path / "kline_daily_tushare.csv"
        sql_path = tmp_path / "kline_daily_tushare_upsert.sql"
        write_csv(rows, csv_path)
        sql_path.write_text(build_stage_upsert_sql(csv_path), encoding="utf-8")
        exec_psql_file(config, sql_path)


def normalize_stock_rows(frame: pd.DataFrame, trade_date: dt.date) -> list[dict[str, str | bool | None]]:
    rows: list[dict[str, str | bool | None]] = []
    for raw_row in frame.to_dict(orient="records"):
        rows.append(build_tushare_daily_row(raw_row, trade_date, source="tushare"))
    return rows


def normalize_index_rows(frame: pd.DataFrame) -> list[dict[str, str | bool | None]]:
    rows: list[dict[str, str | bool | None]] = []
    for raw_row in frame.to_dict(orient="records"):
        trade_date = parse_tushare_trade_date(raw_row["trade_date"])
        rows.append(build_tushare_daily_row(raw_row, trade_date, source="tushare_index_daily"))
    return rows


def stage_stock_daily(
    config: PgConfig,
    pro: object,
    trade_dates: Iterable[dt.date],
    sleep_seconds: float,
) -> tuple[int, int]:
    total_rows = 0
    empty_dates = 0
    trade_dates_list = list(trade_dates)
    for index, trade_date in enumerate(trade_dates_list, start=1):
        frame = pro.daily(trade_date=trade_date.strftime("%Y%m%d"))
        if frame.empty:
            empty_dates += 1
            print(
                "rebuild_kline_daily_tushare stock skipped",
                f"trade_date={trade_date.isoformat()}",
                "rows=0",
                f"progress={index}/{len(trade_dates_list)}",
            )
        else:
            rows = normalize_stock_rows(frame, trade_date)
            stage_rows(config, rows)
            total_rows += len(rows)
            print(
                "rebuild_kline_daily_tushare stock staged",
                f"trade_date={trade_date.isoformat()}",
                f"rows={len(rows)}",
                f"progress={index}/{len(trade_dates_list)}",
            )
        if sleep_seconds > 0 and index < len(trade_dates_list):
            time.sleep(sleep_seconds)
    return total_rows, empty_dates


def stage_index_daily(
    config: PgConfig,
    pro: object,
    index_ids: list[str],
    date_from: dt.date,
    date_to: dt.date,
    sleep_seconds: float,
) -> int:
    total_rows = 0
    for index, instrument_id in enumerate(index_ids, start=1):
        frame = pro.index_daily(
            ts_code=instrument_id,
            start_date=date_from.strftime("%Y%m%d"),
            end_date=date_to.strftime("%Y%m%d"),
        )
        if not frame.empty:
            rows = normalize_index_rows(frame)
            stage_rows(config, rows)
            total_rows += len(rows)
        print(
            "rebuild_kline_daily_tushare index staged",
            f"instrument_id={instrument_id}",
            f"rows={0 if frame.empty else len(frame)}",
            f"progress={index}/{len(index_ids)}",
        )
        if sleep_seconds > 0 and index < len(index_ids):
            time.sleep(sleep_seconds)
    return total_rows


def fetch_stage_summary(config: PgConfig) -> dict[str, str]:
    rows = psql_query(
        config,
        f"""
        SELECT
            min(trade_date) AS min_trade_date,
            max(trade_date) AS max_trade_date,
            count(*) AS row_count,
            count(DISTINCT trade_date) AS trade_date_count,
            count(*) FILTER (WHERE volume IS NULL) AS null_volume_count,
            count(*) FILTER (WHERE source = 'tushare') AS stock_row_count,
            count(*) FILTER (WHERE source = 'tushare_index_daily') AS index_row_count
        FROM {STAGE_TABLE};
        """,
    )
    if not rows:
        raise RuntimeError("Unable to summarize staging table")
    return rows[0]


def validate_stage(config: PgConfig, date_from: dt.date, trade_dates: list[dt.date]) -> dict[str, str]:
    summary = fetch_stage_summary(config)
    row_count = int(summary["row_count"])
    stock_row_count = int(summary["stock_row_count"])
    null_volume_count = int(summary["null_volume_count"])
    trade_date_count = int(summary["trade_date_count"])

    if row_count == 0:
        raise RuntimeError("Staging table is empty; refusing to replace public.kline_daily")
    min_trade_date = dt.date.fromisoformat(summary["min_trade_date"])
    if stock_row_count == 0:
        raise RuntimeError("Staging table has no stock daily rows; refusing to replace public.kline_daily")
    if null_volume_count:
        raise RuntimeError(f"Staging table has {null_volume_count} rows with NULL volume")
    if min_trade_date < date_from:
        raise RuntimeError(f"Staging min trade_date {min_trade_date.isoformat()} is before {date_from.isoformat()}")
    if trade_date_count < max(len(trade_dates) - 3, 1):
        raise RuntimeError(
            f"Staging has only {trade_date_count} trade dates for {len(trade_dates)} expected open dates"
        )
    return summary


def replace_kline_daily(
    config: PgConfig,
    date_from: dt.date,
    date_to: dt.date,
    prune_derived_range: bool,
) -> None:
    derived_range_sql = ""
    if prune_derived_range:
        derived_range_sql = f"""
        DELETE FROM public.kline_daily_qfq
        WHERE trade_date BETWEEN '{date_from.isoformat()}'::date AND '{date_to.isoformat()}'::date;

        DELETE FROM public.daily_indicator
        WHERE trade_date BETWEEN '{date_from.isoformat()}'::date AND '{date_to.isoformat()}'::date;
        """

    psql_execute(
        config,
        f"""
        BEGIN;

        LOCK TABLE public.kline_daily IN ACCESS EXCLUSIVE MODE;

        DELETE FROM public.kline_daily
        WHERE trade_date < '{date_from.isoformat()}'::date
           OR trade_date BETWEEN '{date_from.isoformat()}'::date AND '{date_to.isoformat()}'::date;

        INSERT INTO public.kline_daily (
            instrument_id,
            trade_date,
            open,
            high,
            low,
            close,
            volume,
            amount,
            pct_change,
            amplitude,
            change,
            turnover,
            source,
            is_final,
            version,
            updated_at
        )
        SELECT
            instrument_id,
            trade_date,
            open,
            high,
            low,
            close,
            volume,
            amount,
            pct_change,
            amplitude,
            change,
            turnover,
            source,
            is_final,
            version,
            updated_at
        FROM {STAGE_TABLE}
        WHERE trade_date BETWEEN '{date_from.isoformat()}'::date AND '{date_to.isoformat()}'::date;

        DELETE FROM public.kline_daily_qfq
        WHERE trade_date < '{date_from.isoformat()}'::date;

        DELETE FROM public.daily_indicator
        WHERE trade_date < '{date_from.isoformat()}'::date;

        {derived_range_sql}

        COMMIT;
        """,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Rebuild public.kline_daily from Tushare daily APIs")
    add_pg_args(parser)
    parser.add_argument("--date-from", default=DEFAULT_DATE_FROM.isoformat(), help="YYYY-MM-DD")
    parser.add_argument("--date-to", default=None, help="YYYY-MM-DD; defaults to today in Asia/Shanghai")
    parser.add_argument("--tushare-token", default="")
    parser.add_argument("--sleep-seconds", type=float, default=0.12)
    parser.add_argument(
        "--stage-only",
        action="store_true",
        help="Load and validate the shadow table without replacing",
    )
    parser.add_argument("--no-indices", action="store_true", help="Skip Tushare index_daily rows")
    parser.add_argument("--prune-derived-range", action="store_true", help="Delete overlapping qfq/indicator rows")
    args = parser.parse_args()

    config = PgConfig.from_args(args)
    require_password(config)
    token = resolve_tushare_token(args.tushare_token)
    date_from = dt.date.fromisoformat(args.date_from)
    date_to = dt.date.fromisoformat(args.date_to) if args.date_to else today_china()
    if date_to < date_from:
        raise SystemExit("--date-to must be on or after --date-from")

    trade_dates = fetch_trade_dates_from_tushare(date_from, date_to, token)
    if not trade_dates:
        raise RuntimeError(f"Tushare trade_cal returned no open dates from {date_from} to {date_to}")

    job_run_id = start_job(
        config,
        job_name="rebuild_kline_daily_tushare",
        job_type="collector",
        run_date=date_to,
    )
    try:
        ts.set_token(token)
        pro = ts.pro_api()
        create_stage_table(config)
        stock_rows, empty_dates = stage_stock_daily(config, pro, trade_dates, args.sleep_seconds)
        index_rows = 0
        if not args.no_indices:
            index_rows = stage_index_daily(
                config,
                pro,
                fetch_index_ids(config),
                date_from,
                date_to,
                args.sleep_seconds,
            )
        summary = validate_stage(config, date_from, trade_dates)
        if not args.stage_only:
            replace_kline_daily(config, date_from, date_to, prune_derived_range=args.prune_derived_range)
        status = "success" if empty_dates == 0 else "partial"
        finish_job(
            config,
            job_run_id=job_run_id,
            status=status,
            processed_count=int(summary["row_count"]),
            error_message=None if empty_dates == 0 else f"empty_stock_dates={empty_dates}",
        )
        print(
            "rebuild_kline_daily_tushare completed",
            f"date_from={date_from.isoformat()}",
            f"date_to={date_to.isoformat()}",
            f"stage_only={args.stage_only}",
            f"stock_rows={stock_rows}",
            f"index_rows={index_rows}",
            f"stage_rows={summary['row_count']}",
            f"empty_stock_dates={empty_dates}",
        )
        return 0 if empty_dates == 0 else 1
    except Exception as exc:  # pragma: no cover
        finish_job(config, job_run_id, status="error", processed_count=0, error_message=str(exc))
        raise


if __name__ == "__main__":
    raise SystemExit(main())
