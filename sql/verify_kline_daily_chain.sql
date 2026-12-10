-- 盘后日线链路校验：各层覆盖、前复权派生字段自洽、日期缺口候选
-- 适用：补缺日重跑后、每日盘后巡检
-- 用法：psql -h 127.0.0.1 -p 5432 -U wt -d stock_realtime -f sql/verify_kline_daily_chain.sql

-- 1. 最近 15 个交易日各层覆盖
--    stocks / indices 来自 kline_daily；其余为各派生表当日行数
WITH recent AS (
    SELECT DISTINCT trade_date
    FROM public.kline_daily
    ORDER BY trade_date DESC
    LIMIT 15
)
SELECT
    r.trade_date,
    count(*) FILTER (WHERE kd.source = 'tushare') AS stocks,
    count(*) FILTER (WHERE kd.source = 'tushare_index_daily') AS indices,
    (SELECT count(*) FROM public.daily_basic b WHERE b.trade_date = r.trade_date) AS daily_basic,
    (SELECT count(*) FROM public.daily_adj_factor a WHERE a.trade_date = r.trade_date) AS adj_factor,
    (SELECT count(*) FROM public.kline_daily_qfq q WHERE q.trade_date = r.trade_date) AS qfq,
    (SELECT count(*) FROM public.daily_indicator i WHERE i.trade_date = r.trade_date) AS indicator
FROM recent r
LEFT JOIN public.kline_daily kd
    ON kd.trade_date = r.trade_date
GROUP BY r.trade_date
ORDER BY r.trade_date;

-- 2. kline_daily_qfq 派生字段自洽
--    change / pct_change / amplitude 必须基于“前一条 qfq 记录”的收盘价重新推导。
--    补缺日后若只补了缺失日、没有重算下一交易日，这里会出现 bad_* > 0。
WITH qfq_window AS (
    SELECT
        instrument_id,
        trade_date,
        high,
        low,
        close,
        change,
        pct_change,
        amplitude,
        lag(close) OVER (PARTITION BY instrument_id ORDER BY trade_date) AS prev_close
    FROM public.kline_daily_qfq
    WHERE trade_date >= CURRENT_DATE - INTERVAL '30 days'
)
SELECT
    trade_date,
    count(*) FILTER (
        WHERE prev_close IS NOT NULL
          AND abs(change - (close - prev_close)) > 0.02
    ) AS bad_change,
    count(*) FILTER (
        WHERE prev_close IS NOT NULL
          AND prev_close <> 0
          AND abs(pct_change - round((close - prev_close) / prev_close * 100, 2)) > 0.02
    ) AS bad_pct_change,
    count(*) FILTER (
        WHERE prev_close IS NOT NULL
          AND prev_close <> 0
          AND abs(amplitude - round((high - low) / prev_close * 100, 2)) > 0.02
    ) AS bad_amplitude
FROM qfq_window
GROUP BY trade_date
ORDER BY trade_date DESC;

-- 3. 派生字段异常样例（正常情况下应无返回行）
WITH qfq_window AS (
    SELECT
        instrument_id,
        trade_date,
        high,
        low,
        close,
        change,
        pct_change,
        amplitude,
        lag(close) OVER (PARTITION BY instrument_id ORDER BY trade_date) AS prev_close
    FROM public.kline_daily_qfq
    WHERE trade_date >= CURRENT_DATE - INTERVAL '30 days'
)
SELECT
    instrument_id,
    trade_date,
    prev_close,
    close,
    change AS stored_change,
    close - prev_close AS expected_change,
    pct_change AS stored_pct_change,
    round((close - prev_close) / prev_close * 100, 2) AS expected_pct_change
FROM qfq_window
WHERE prev_close IS NOT NULL
  AND prev_close <> 0
  AND (
      abs(change - (close - prev_close)) > 0.02
      OR abs(pct_change - round((close - prev_close) / prev_close * 100, 2)) > 0.02
      OR abs(amplitude - round((high - low) / prev_close * 100, 2)) > 0.02
  )
ORDER BY trade_date DESC, instrument_id
LIMIT 20;

-- 4. qfq 涨跌幅与原始日线比对
--    Tushare 原始 pct_chg 已按除权调整，因此 qfq 涨跌幅应与原始日线涨跌幅一致（含除权除息日）。
--    少量差异属正常：复权价按 2 位小数取整后，低价股的涨跌幅会有零点几个百分点的偏差；
--    成片差异（整日数十/数百行）通常说明：
--    - 补缺日后 qfq 未重算下一交易日；
--    - Tushare 修订了历史复权因子，而 daily_adj_factor 只同步了当日，因子序列出现台阶。
WITH daily AS (
    SELECT
        k.instrument_id,
        k.trade_date,
        k.pct_change AS raw_pct_change
    FROM public.kline_daily k
    WHERE k.trade_date >= CURRENT_DATE - INTERVAL '30 days'
)
SELECT
    d.trade_date,
    count(*) FILTER (
        WHERE abs(q.pct_change - d.raw_pct_change) > 0.5
    ) AS qfq_vs_raw_pct_diff,
    count(*) AS rows
FROM daily d
JOIN public.kline_daily_qfq q
  ON q.instrument_id = d.instrument_id
 AND q.trade_date = d.trade_date
GROUP BY d.trade_date
ORDER BY d.trade_date DESC;

-- 5. 最近 30 天工作日缺口候选
--    注意：法定节假日也会出现在此列表，需结合 Tushare trade_cal 人工确认。
WITH candidate_days AS (
    SELECT d::date AS trade_date
    FROM generate_series(
        CURRENT_DATE - INTERVAL '30 days',
        CURRENT_DATE,
        INTERVAL '1 day'
    ) AS d
    WHERE extract(isodow FROM d) BETWEEN 1 AND 5
)
SELECT c.trade_date
FROM candidate_days c
WHERE NOT EXISTS (
    SELECT 1
    FROM public.kline_daily k
    WHERE k.trade_date = c.trade_date
)
ORDER BY c.trade_date;

-- 6. daily_indicator 与当前 qfq 滚动 MA 一致性（近 30 天）
--    指标按“当前复权基准”计算；若 qfq 全量重建后未重算 indicator，或补数后 MA 窗口缺根，
--    这里会出现 bad_ma5 / bad_ma20 > 0。阈值 0.02 覆盖 2 位小数取整误差。
WITH qfq_ma AS (
    SELECT
        instrument_id,
        trade_date,
        avg(close) OVER (
            PARTITION BY instrument_id
            ORDER BY trade_date
            ROWS BETWEEN 4 PRECEDING AND CURRENT ROW
        ) AS ma5,
        avg(close) OVER (
            PARTITION BY instrument_id
            ORDER BY trade_date
            ROWS BETWEEN 19 PRECEDING AND CURRENT ROW
        ) AS ma20
    FROM public.kline_daily_qfq
)
SELECT
    q.trade_date,
    count(*) FILTER (WHERE abs(q.ma5 - i.ma5) > 0.02) AS bad_ma5,
    count(*) FILTER (WHERE abs(q.ma20 - i.ma20) > 0.02) AS bad_ma20,
    count(*) AS rows
FROM qfq_ma q
JOIN public.daily_indicator i
  ON i.instrument_id = q.instrument_id
 AND i.trade_date = q.trade_date
 AND i.price_basis = 'qfq_close'
WHERE q.trade_date >= CURRENT_DATE - INTERVAL '30 days'
GROUP BY q.trade_date
ORDER BY q.trade_date DESC;
