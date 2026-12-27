import pandas as pd

from services.analytics_db import query_analytics_df
from services.desk_config import UNIVERSE_QUERY_CONFIG, UniverseQueryConfig

def build_market_universe_query(qcfg: UniverseQueryConfig = UNIVERSE_QUERY_CONFIG) -> str:
    """Builds the SQL query used to compute rolling market metrics and join SDE metadata."""
    bid_share_expr = (
        f"CASE WHEN highest > lowest "
        f"THEN LEAST({qcfg.bid_share_max}, GREATEST({qcfg.bid_share_min}, "
        f"(highest - LEAST(GREATEST(average, lowest), highest)) / (highest - lowest))) "
        f"ELSE {qcfg.bid_share_fallback} END"
    )
    dump_cond_expr = (
        f"(average - lowest) / NULLIF(average, 0) >= {qcfg.dump_drop_threshold} "
        f"AND ("
        f"CASE WHEN highest > lowest "
        f"THEN (highest - LEAST(GREATEST(average, lowest), highest)) / (highest - lowest) "
        f"ELSE {qcfg.bid_share_fallback} END"
        f") >= {qcfg.dump_min_bid_share}"
    )

    return f"""
    WITH metrics_180d AS (
        SELECT
            type_id,
            COUNT(*) AS total_history_days,
            MAX(average) AS high_180d,
            SUM(average * volume) / NULLIF(SUM(volume), 0) AS vwap_180d
        FROM forge_market_history
        WHERE date >= (SELECT MAX(date) - INTERVAL {qcfg.history_lookback_days} DAY FROM forge_market_history) AND volume > 0
        GROUP BY type_id
    ),
    metrics_30d AS (
        SELECT
            COUNT(*) AS active_days_30d,
            type_id,
            AVG(volume) AS daily_vol_30d,
            SUM(average * volume) / NULLIF(SUM(volume), 0) AS vwap_30d,
            AVG((highest - lowest) / NULLIF(average, 0)) * 100.0 AS avg_spread_30d,
            SUM(volume * ({bid_share_expr})) / NULLIF(SUM(volume), 0) AS bid_share_30d,
            (COUNT(CASE WHEN {dump_cond_expr} THEN 1 END) * 100.0 / COUNT(*)) AS dump_freq_pct
        FROM forge_market_history
        WHERE date >= (SELECT MAX(date) - INTERVAL {qcfg.medium_lookback_days} DAY FROM forge_market_history) AND volume > 0
        GROUP BY type_id
    ),
    metrics_7d AS (
        SELECT
            type_id,
            AVG(volume) AS daily_vol_7d,
            SUM(average * volume) / NULLIF(SUM(volume), 0) AS vwap_7d,
            MIN(lowest) AS min_low_7d
        FROM forge_market_history
        WHERE date >= (SELECT MAX(date) - INTERVAL {qcfg.short_lookback_days} DAY FROM forge_market_history) AND volume > 0
        GROUP BY type_id
    ),
    metrics_floors AS (
        SELECT
            type_id,
            QUANTILE_CONT(CASE WHEN date >= (SELECT MAX(date) - INTERVAL {qcfg.floor_lookback_days} DAY FROM forge_market_history) THEN lowest END, {qcfg.min_low_quantile}) AS min_low_14d,
            QUANTILE_CONT(lowest, {qcfg.p20_low_quantile}) AS p20_low_30d
        FROM forge_market_history
        WHERE date >= (SELECT MAX(date) - INTERVAL {qcfg.medium_lookback_days} DAY FROM forge_market_history) AND volume > 0
        GROUP BY type_id
    )
    SELECT
        m.type_id,
        t.typeName AS item_name,
        g.groupName AS group_name,
        c.categoryName AS category_name,
        l.total_history_days,
        m.active_days_30d,
        l.vwap_180d / 1e6 AS price_m_180d,
        m.vwap_30d / 1e6 AS price_m_30d,
        w.vwap_7d / 1e6 AS price_m_7d,
        w.daily_vol_7d,
        f.min_low_14d / 1e6 AS min_low_m_14d,
        f.p20_low_30d / 1e6 AS p20_low_m_30d,
        m.daily_vol_30d,
        COALESCE(m.bid_share_30d, {qcfg.default_bid_share_30d}) AS bid_share_30d,
        m.dump_freq_pct,
        m.avg_spread_30d,
        (m.daily_vol_30d * (m.vwap_30d / 1e6)) AS daily_turnover_m
    FROM metrics_30d m
    JOIN metrics_7d w ON m.type_id = w.type_id
    JOIN metrics_floors f ON m.type_id = f.type_id
    JOIN metrics_180d l ON m.type_id = l.type_id
    JOIN sde.invTypes t ON m.type_id = t.typeID
    JOIN sde.invGroups g ON t.groupID = g.groupID
    JOIN sde.invCategories c ON g.categoryID = c.categoryID
    WHERE t.published = 1 AND t.marketGroupID IS NOT NULL
    """
