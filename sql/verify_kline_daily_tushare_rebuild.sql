SELECT
    min(trade_date) AS min_trade_date,
    max(trade_date) AS max_trade_date,
    count(*) AS row_count,
    count(*) FILTER (WHERE trade_date < DATE '2021-01-01') AS rows_before_2021,
    count(*) FILTER (WHERE source NOT IN ('tushare', 'tushare_index_daily')) AS non_tushare_rows,
    count(*) FILTER (WHERE volume IS NULL) AS null_volume_rows
FROM public.kline_daily;

SELECT
    trade_date,
    source,
    count(*) AS row_count,
    percentile_cont(0.5) WITHIN GROUP (ORDER BY volume) AS median_volume_lots
FROM public.kline_daily
WHERE trade_date BETWEEN DATE '2026-02-20' AND DATE '2026-03-10'
GROUP BY trade_date, source
ORDER BY trade_date, source;

SELECT
    i.type,
    kd.source,
    count(*) AS row_count,
    min(kd.trade_date) AS min_trade_date,
    max(kd.trade_date) AS max_trade_date
FROM public.kline_daily kd
LEFT JOIN public.instruments i
    ON i.instrument_id = kd.instrument_id
GROUP BY i.type, kd.source
ORDER BY i.type, kd.source;
