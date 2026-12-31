#!/usr/bin/env python3
"""
Point-in-Time Walk-Forward Replay & Missed-Winner / Loss Auditor (v3)
====================================================================
1. Steps through historical dates in DuckDB (`forge_market_history`) with
   strict zero-lookahead point-in-time slicing (`date <= as_of_date`).
2. Runs the `v3` multi-desk waterfall (including swing/spread stability,
   `bid_share_30d`, and `v3` pricing/sizing) and simulates day-by-day fills
   and exits.
3. Surfaces both the biggest losing trades and the highest-profit missed
   opportunities, pinpointing the `v3` rule that blocked each missed winner.
4. Optionally runs a per-desk parameter optimization loop anchored on the
   current `DESK_PROFILES` values, with holdout validation and JSON/config export.
"""

from __future__ import annotations

import argparse
import copy
import dataclasses
import datetime
import itertools
import json
import os
import sqlite3
import sys

import duckdb
import pandas as pd

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from constants import (
    DESK_ORDER,
    DUCKDB_PATH,
    SQLITE_PATH,
)
from services.accounting import (
    calc_net_proceeds,
    calc_projected_margin,
    calc_unit_cost,
)
from services.desk import Desk
from services.desk_config import (
    BUDGET_FILL_STOP_RATIO,
    DESK_PROFILES,
    DeskProfile,
    UNIVERSE_QUERY_CONFIG,
    _replace_desk_paths_in_source,
)
from services.strategy_versions import enrich_universe_fundamentals
from services.v3_engine import (
    _v3_price_candidate,
    _v3_select_candidates,
    _v3_size_line_with_reason,
    detect_volume_spike_7d,
    passes_desk_basic_checks,
    passes_desk_flow_pressure,
    passes_desk_liquidity_history,
    passes_desk_price_trend,
    passes_desk_range_position,
    passes_desk_recent_flow,
    passes_desk_swing_and_spread,
    passes_tactical_loss_guard,
)

Snapshot = tuple[str, pd.DataFrame, dict[int, list[dict]]]

def apply_param_overrides(base_cfg: DeskProfile, params: dict[str, object]) -> DeskProfile:
    """Single source of truth for top-level, pricing.*, selection.*, and v3.* overrides."""
    cfg = base_cfg
    for path, val in params.items():
        parts = path.split(".")
        if len(parts) == 1:
            cfg = dataclasses.replace(cfg, **{parts[0]: val})
        elif parts[0] == "pricing" and cfg.pricing is not None:
            cfg = dataclasses.replace(cfg, pricing=dataclasses.replace(cfg.pricing, **{parts[1]: val}))
        elif parts[0] == "selection" and cfg.selection is not None:
            cfg = dataclasses.replace(cfg, selection=dataclasses.replace(cfg.selection, **{parts[1]: val}))
        elif parts[0] == "v3" and hasattr(cfg, "v3") and cfg.v3 is not None:
            cfg = dataclasses.replace(cfg, v3=dataclasses.replace(cfg.v3, **{parts[1]: val}))
    return cfg


def build_v3_param_grid(
    desk: str,
    base_profiles: dict[str, DeskProfile] = DESK_PROFILES,
) -> dict[str, list]:
    """Isolates v3.* knobs for a Stage-1 entry/risk pass before exit tuning."""
    full = build_desk_param_grid(desk, base_profiles)
    return {k: v for k, v in full.items() if k.startswith("v3.")}


def attach_weekly_cycle_columns(df_trades: pd.DataFrame) -> pd.DataFrame:
    """Adds point-in-time entry weekday, implied exit weekday, and weekend-span flags."""
    if df_trades is None or df_trades.empty:
        return pd.DataFrame()
    df = df_trades.copy()
    entry_dt = pd.to_datetime(df["as_of_date"], errors="coerce")
    fill_day = pd.to_numeric(df.get("fill_day"), errors="coerce")
    exit_day = pd.to_numeric(df.get("exit_day"), errors="coerce")

    df["entry_dow"] = entry_dt.dt.day_name().str[:3]
    df["entry_dow_num"] = entry_dt.dt.dayofweek
    df["days_held"] = exit_day - fill_day
    exit_dt = entry_dt + pd.to_timedelta(exit_day.fillna(0), unit="D")
    df["exit_dow"] = exit_dt.where(exit_day.notna()).dt.day_name().str[:3]
    df["spans_weekend"] = (
        (entry_dt.dt.dayofweek + exit_day.fillna(0)) >= 5
    ).where(exit_day.notna(), False)
    return df

def build_cohort_forensics(
    df_trades: pd.DataFrame,
    blockers: list[dict],
    missed: list[dict],
    *,
    run_label: str = "",
) -> dict[str, pd.DataFrame]:
    """Builds comparable cohort, status, repeat-item, and gate-blocker tables."""
    empty_cols_cohort = [
        "run_label", "desk_type", "supply_class", "orders", "filled", "fill_rate_pct",
        "deployed_M", "realized_M", "mtm_M", "open_mtm_M", "time_stop_M",
        "targets", "tps", "stops", "open_mtm_n", "stop_rate_pct", "realized_roi_pct",
    ]
    if df_trades is None or df_trades.empty:
        return {
            "cohorts": pd.DataFrame(columns=empty_cols_cohort),
            "cohort_status": pd.DataFrame(),
            "repeat_items": pd.DataFrame(),
            "blockers": pd.DataFrame(columns=["run_label", "desk", "blocker", "count"]),
            "missed_blockers": pd.DataFrame(columns=["run_label", "desk", "supply_class", "blocker", "count", "missed_realized_M"]),
        }

    df = df_trades.copy()
    df["filled_qty"] = pd.to_numeric(df.get("filled_qty", 0), errors="coerce").fillna(0)
    df["deployed_capital"] = pd.to_numeric(df.get("deployed_capital", 0), errors="coerce").fillna(0.0)
    df["realized_pnl"] = pd.to_numeric(df.get("realized_pnl", 0), errors="coerce").fillna(0.0)
    df["mtm_pnl"] = pd.to_numeric(df.get("mtm_pnl", 0), errors="coerce").fillna(0.0)

    cohort_rows: list[dict] = []
    for (desk, supply), grp in df.groupby(["desk_type", "supply_class"], dropna=False):
        filled = grp[grp["filled_qty"] > 0]
        n_orders = len(grp)
        n_filled = len(filled)
        deployed = float(filled["deployed_capital"].sum())
        realized = float(filled["realized_pnl"].sum())
        mtm = float(filled["mtm_pnl"].sum())
        open_mtm_pnl = float(filled.loc[filled["status"] == "OPEN_MTM", "mtm_pnl"].sum())
        time_stop_pnl = float(filled.loc[filled["status"] == "TIME_STOP", "realized_pnl"].sum())
        stops = int((filled["status"] == "TIME_STOP").sum())
        cohort_rows.append({
            "run_label": run_label,
            "desk_type": str(desk),
            "supply_class": str(supply),
            "orders": n_orders,
            "filled": n_filled,
            "fill_rate_pct": round((n_filled / n_orders * 100.0) if n_orders else 0.0, 1),
            "deployed_M": round(deployed / 1e6, 2),
            "realized_M": round(realized / 1e6, 2),
            "mtm_M": round(mtm / 1e6, 2),
            "open_mtm_M": round(open_mtm_pnl / 1e6, 2),
            "time_stop_M": round(time_stop_pnl / 1e6, 2),
            "targets": int((filled["status"] == "TARGET_HIT").sum()),
            "tps": int((filled["status"] == "TAKE_PROFIT").sum()),
            "stops": stops,
            "open_mtm_n": int((filled["status"] == "OPEN_MTM").sum()),
            "stop_rate_pct": round((stops / n_filled * 100.0) if n_filled else 0.0, 1),
            "realized_roi_pct": round((realized / deployed * 100.0) if deployed > 0 else 0.0, 2),
        })

    cohorts_df = pd.DataFrame(cohort_rows).sort_values(["desk_type", "deployed_M"], ascending=[True, False])

    filled_all = df[df["filled_qty"] > 0]
    if not filled_all.empty:
        cohort_status_df = (
            filled_all.groupby(["desk_type", "supply_class", "status"], dropna=False)
            .agg(
                n=("type_id", "count"),
                deployed_M=("deployed_capital", lambda s: round(float(s.sum()) / 1e6, 2)),
                realized_M=("realized_pnl", lambda s: round(float(s.sum()) / 1e6, 2)),
                mtm_M=("mtm_pnl", lambda s: round(float(s.sum()) / 1e6, 2)),
            )
            .reset_index()
        )
        cohort_status_df.insert(0, "run_label", run_label)

        rep = (
            filled_all.groupby(["desk_type", "supply_class", "type_id", "name"], dropna=False)
            .agg(
                fills=("status", "count"),
                stops=("status", lambda s: int((s == "TIME_STOP").sum())),
                open_mtm=("status", lambda s: int((s == "OPEN_MTM").sum())),
                realized_M=("realized_pnl", lambda s: round(float(s.sum()) / 1e6, 2)),
                mtm_M=("mtm_pnl", lambda s: round(float(s.sum()) / 1e6, 2)),
            )
            .reset_index()
        )
        repeat_df = rep[rep["fills"] >= 2].sort_values(["mtm_M", "stops"], ascending=[True, False])
        repeat_df.insert(0, "run_label", run_label)
    else:
        cohort_status_df = pd.DataFrame()
        repeat_df = pd.DataFrame()

    if blockers:
        blk_df = (
            pd.DataFrame(blockers)
            .groupby(["desk", "blocker"], dropna=False)
            .size()
            .reset_index(name="count")
            .sort_values(["desk", "count"], ascending=[True, False])
        )
        blk_df.insert(0, "run_label", run_label)
    else:
        blk_df = pd.DataFrame(columns=["run_label", "desk", "blocker", "count"])

    if missed:
        m_df = pd.DataFrame(missed)
        m_df["realized_pnl"] = pd.to_numeric(m_df.get("realized_pnl", 0), errors="coerce").fillna(0.0)
        missed_blk_df = (
            m_df.groupby(["desk", "supply_class", "blocker"], dropna=False)
            .agg(
                count=("type_id", "count"),
                missed_realized_M=("realized_pnl", lambda s: round(float(s.sum()) / 1e6, 2)),
            )
            .reset_index()
            .sort_values("missed_realized_M", ascending=False)
        )
        missed_blk_df.insert(0, "run_label", run_label)
    else:
        missed_blk_df = pd.DataFrame(columns=["run_label", "desk", "supply_class", "blocker", "count", "missed_realized_M"])

    return {
        "cohorts": cohorts_df,
        "cohort_status": cohort_status_df,
        "repeat_items": repeat_df,
        "blockers": blk_df,
        "missed_blockers": missed_blk_df,
    }


def export_cohort_forensics(
    report: dict,
    base_out_path: str,
    *,
    run_label: str = "",
) -> dict[str, str]:
    """Writes cohort CSVs + a combined JSON artifact keyed by run_label."""
    tables = build_cohort_forensics(
        report.get("trades", pd.DataFrame()),
        report.get("blockers", []),
        report.get("missed", []),
        run_label=run_label,
    )
    root = os.path.splitext(base_out_path)[0]
    out_dir = os.path.dirname(root) or "."
    os.makedirs(out_dir, exist_ok=True)

    paths: dict[str, str] = {}
    for name, tbl in tables.items():
        csv_path = f"{root}_cohort_{name}.csv"
        tbl.to_csv(csv_path, index=False)
        paths[name] = csv_path

    json_path = f"{root}_cohorts.json"
    payload = {
        "run_label": run_label,
        "eval_dates": report.get("eval_dates", []),
        "tables": {name: tbl.to_dict(orient="records") for name, tbl in tables.items()},
    }
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)
    paths["json"] = json_path
    return paths

def _resolve_profiles(overrides: dict[str, DeskProfile] | None = None) -> dict[str, DeskProfile]:
    profiles = copy.deepcopy(DESK_PROFILES)
    if overrides:
        for desk, cfg in overrides.items():
            profiles[desk] = cfg
    return profiles


def score_desk_trades(df_desk_trades: pd.DataFrame, *, use_mtm: bool = False) -> dict:
    if df_desk_trades.empty:
        return {
            "orders": 0,
            "filled": 0,
            "fill_rate": 0.0,
            "deployed": 0.0,
            "realized_pnl": 0.0,
            "mtm_pnl": 0.0,
            "roi_pct": 0.0,
            "stop_rate": 0.0,
            "score": float("-inf"),
        }

    filled = df_desk_trades[df_desk_trades["filled_qty"] > 0]
    n_orders = len(df_desk_trades)
    n_filled = len(filled)
    deployed = float(filled["deployed_capital"].sum()) if n_filled else 0.0
    realized = float(filled["realized_pnl"].sum()) if n_filled else 0.0
    mtm = float(filled["mtm_pnl"].sum()) if n_filled else 0.0
    stops = int((filled["status"] == "TIME_STOP").sum()) if n_filled else 0

    pnl_metric = mtm if use_mtm else realized
    roi_pct = (pnl_metric / deployed * 100.0) if deployed > 0 else 0.0
    stop_rate = (stops / n_filled * 100.0) if n_filled else 0.0
    fill_rate = (n_filled / n_orders * 100.0) if n_orders else 0.0

    score = (pnl_metric / 1e9) + (roi_pct * 0.15) - (stop_rate * 0.05) + (min(fill_rate, 60.0) * 0.01)

    return {
        "orders": n_orders,
        "filled": n_filled,
        "fill_rate": round(fill_rate, 1),
        "deployed": round(deployed, 2),
        "realized_pnl": round(realized, 2),
        "mtm_pnl": round(mtm, 2),
        "roi_pct": round(roi_pct, 2),
        "stop_rate": round(stop_rate, 1),
        "score": round(score, 4),
    }


def build_desk_param_grid(
    desk: str,
    base_profiles: dict[str, DeskProfile] = DESK_PROFILES,
) -> dict[str, list]:
    """Builds a bounded search grid anchored on the desk's current profile & v3 values."""
    cfg = base_profiles[desk]
    p = cfg.pricing
    v3 = cfg.v3

    def _around_float(val: float, mults: tuple[float, ...], low: float, high: float) -> list[float]:
        vals = {round(max(low, min(high, float(val) * m)), 4) for m in (1.0, *mults)}
        return sorted(vals)

    def _around_int(val: int, deltas: tuple[int, ...], low: int) -> list[int]:
        vals = {max(low, int(val) + d) for d in (0, *deltas)}
        return sorted(vals)

    if desk == "hold":
        grid: dict[str, list] = {
            "min_margin": _around_float(cfg.min_margin, (0.8, 1.2), 5.0, 50.0),
            "max_vwap_ratio_180d": _around_float(cfg.max_vwap_ratio_180d or 0.90, (0.95, 1.05), 0.70, 1.05),
            "take_profit_days": _around_int(cfg.take_profit_days, (-1, 2), 0),
            "take_profit_roi": _around_float(cfg.take_profit_roi, (0.75, 1.5), 1.0, 30.0),
            "v3.hold_buy_p20_ratio": _around_float(v3.hold_buy_p20_ratio, (0.95, 1.04), 0.80, 1.02),
            "v3.margin_gate_factor": _around_float(v3.margin_gate_factor, (0.92, 1.05), 0.75, 1.05),
        }
        if p and p.sell_vwap180_mult is not None:
            grid["pricing.sell_vwap180_mult"] = _around_float(p.sell_vwap180_mult, (0.96, 1.04), 0.80, 1.15)
        return grid

    if desk == "tactical":
        grid = {
            "min_spread_pct": _around_float(cfg.min_spread_pct, (0.8, 1.2), 3.0, 35.0),
            "min_dump_freq_pct": _around_float(cfg.min_dump_freq_pct, (0.8, 1.3), 0.0, 70.0),
            "take_profit_days": _around_int(cfg.take_profit_days, (-1, 1), 0),
            "take_profit_roi": _around_float(cfg.take_profit_roi, (0.8, 1.3), 1.0, 20.0),
            "v3.p20_min_ratio": _around_float(v3.p20_min_ratio, (0.95, 1.05), 0.70, 0.95),
            "v3.buy_discount_ratio": _around_float(v3.buy_discount_ratio, (0.95, 1.04), 0.75, 0.96),
            "v3.loss_guard_crash_ratio_7_30": _around_float(v3.loss_guard_crash_ratio_7_30, (0.95, 1.04), 0.75, 0.96),
        }
        if p and p.sell_vwap30_mult is not None:
            grid["pricing.sell_vwap30_mult"] = _around_float(p.sell_vwap30_mult, (0.985, 1.025), 0.98, 1.20)
        return grid

    grid = {
        "min_spread_pct": _around_float(cfg.min_spread_pct, (0.8, 1.2), 3.0, 35.0),
        "min_turnover_m": _around_float(cfg.min_turnover_m, (0.7, 1.4), 5.0, 250.0),
        "max_hold_days": _around_int(cfg.max_hold_days, (-1, 2), 1),
        "v3.evergreen_faded_7d_ratio": _around_float(v3.evergreen_faded_7d_ratio, (0.92, 1.08), 0.65, 0.95),
        "v3.evergreen_cv_14d_threshold": _around_float(v3.evergreen_cv_14d_threshold, (0.8, 1.25), 0.08, 0.35),
    }
    if p and p.sell_vwap30_mult is not None:
        grid["pricing.sell_vwap30_mult"] = _around_float(p.sell_vwap30_mult, (0.99, 1.015), 0.99, 1.15)
    return grid

def summarize_replay_statuses(trades: list[dict]) -> dict[str, float | int]:
    """Splits replay P&L into closed trades, TIME_STOP exits, and late-window OPEN_MTM positions."""
    closed_trades = [t for t in trades if t.get("status") != "OPEN_MTM"]
    open_trades = [t for t in trades if t.get("status") == "OPEN_MTM"]
    time_stops = [t for t in trades if t.get("status") == "TIME_STOP"]

    closed_realized_pnl = sum(float(t.get("realized_pnl") or 0.0) for t in closed_trades)
    time_stop_pnl = sum(float(t.get("realized_pnl") or 0.0) for t in time_stops)
    open_mtm_pnl = sum(float(t.get("mtm_pnl") or 0.0) for t in open_trades)

    return {
        "closed_count": len(closed_trades),
        "closed_realized_pnl": closed_realized_pnl,
        "time_stop_count": len(time_stops),
        "time_stop_pnl": time_stop_pnl,
        "open_mtm_count": len(open_trades),
        "open_mtm_pnl": open_mtm_pnl,
    }


def first_v3_blocker(row: pd.Series, desk_name: str, cfg, scfg) -> str:
    """Returns the first v3 selection or sizing gate that rejects `row` on `desk_name`."""
    s_class = str(row.get("supply_class") or "UNKNOWN")
    turnover_m = float(row.get("daily_turnover_m") or 0.0)
    dump_freq = float(row.get("dump_freq_pct") or 0.0)
    p_30d = float(row.get("price_m_30d") or 0.0)
    p_180d = float(row.get("price_m_180d") or 0.0)
    price_val = float(row.get(cfg.price_col) or 0.0)

    if not (cfg.min_price_m <= price_val <= cfg.max_price_m):
        return "price_range"

    if desk_name == "evergreen":
        arch_ok = (s_class == "MANUFACTURED") or (turnover_m >= scfg.turnover_archetype_floor_m)
    elif desk_name == "tactical":
        arch_ok = (s_class in ("LP_FACTION", "FARMED_RNG")) or (dump_freq >= scfg.non_archetype_min_dump_freq_pct)
    else:
        ratio_cap = cfg.max_vwap_ratio_180d if cfg.max_vwap_ratio_180d is not None else 0.90
        inelastic_hold = (p_30d <= (p_180d * ratio_cap)) and (s_class in ("FARMED_RNG", "LP_FACTION"))
        deep_mfg_hold = (
            p_30d <= (p_180d * min(scfg.hold_deep_mfg_ratio_cap, ratio_cap - scfg.hold_deep_mfg_ratio_offset))
        ) and (s_class == "MANUFACTURED")
        arch_ok = inelastic_hold or deep_mfg_hold

    if not arch_ok:
        return "archetype"
    if not passes_desk_basic_checks(row, desk_name):
        return "basic"
    if not passes_desk_price_trend(row, desk_name):
        return "trend"
    if not passes_desk_range_position(row, desk_name):
        return "range"
    if not passes_desk_flow_pressure(row, desk_name):
        return "flow_pressure"
    if not passes_desk_liquidity_history(row, desk_name):
        return "liquidity_history"
    if not passes_desk_recent_flow(row, desk_name):
        return "recent_flow"
    if not passes_desk_swing_and_spread(row, desk_name):
        return "swing_and_spread"
    if desk_name == "tactical" and not passes_tactical_loss_guard(row):
        return "tactical_loss_guard"

    return "passed_filters"


def load_sde_item_metadata(sqlite_path: str = SQLITE_PATH) -> pd.DataFrame:
    """Loads published marketable item metadata from SDE SQLite once for fast point-in-time joins."""
    if not sqlite_path or not os.path.exists(sqlite_path):
        return pd.DataFrame(columns=["type_id", "item_name", "group_name", "category_name"])

    con = sqlite3.connect(sqlite_path)
    query = """
    SELECT
        t.typeID AS type_id,
        t.typeName AS item_name,
        g.groupName AS group_name,
        c.categoryName AS category_name
    FROM invTypes t
    JOIN invGroups g ON t.groupID = g.groupID
    JOIN invCategories c ON g.categoryID = c.categoryID
    WHERE t.published = 1
      AND t.marketGroupID IS NOT NULL
      AND COALESCE(t.marketGroupID, 0) NOT IN (2487, 1661)
      AND LOWER(COALESCE(t.description, '')) NOT LIKE '%cease to function%'
      AND LOWER(COALESCE(t.description, '')) NOT LIKE '%will expire%'
      AND LOWER(COALESCE(t.description, '')) NOT LIKE '%expired%';
    """
    df_meta = pd.read_sql_query(query, con)
    con.close()
    return df_meta


def build_v3_point_in_time_universe(
    con: duckdb.DuckDBPyConnection,
    as_of_date: datetime.date | str,
    sde_meta_df: pd.DataFrame,
    qcfg=UNIVERSE_QUERY_CONFIG,
) -> pd.DataFrame:
    """Computes `v3` base metrics plus swing/spread stability metrics strictly on or before `as_of_date`."""
    date_str = str(as_of_date)[:10]
    lookback_days = max(int(qcfg.history_lookback_days), 60)

    bid_share_expr = (
        f"CASE WHEN h.highest > h.lowest "
        f"THEN LEAST({qcfg.bid_share_max}, GREATEST({qcfg.bid_share_min}, "
        f"(h.highest - LEAST(GREATEST(h.average, h.lowest), h.highest)) / (h.highest - h.lowest))) "
        f"ELSE {qcfg.bid_share_fallback} END"
    )
    dump_cond_expr = (
        f"(h.average - h.lowest) / NULLIF(h.average, 0) >= {qcfg.dump_drop_threshold} "
        f"AND ("
        f"CASE WHEN h.highest > h.lowest "
        f"THEN (h.highest - LEAST(GREATEST(h.average, h.lowest), h.highest)) / (h.highest - h.lowest) "
        f"ELSE {qcfg.bid_share_fallback} END"
        f") >= {qcfg.dump_min_bid_share}"
    )

    query = f"""
    WITH ref AS (
        SELECT CAST('{date_str}' AS DATE) AS cutoff
    ),
    metrics_180d AS (
        SELECT
            h.type_id,
            COUNT(*) AS total_history_days,
            MAX(h.average) AS high_180d,
            SUM(h.average * h.volume) / NULLIF(SUM(h.volume), 0) AS vwap_180d
        FROM forge_market_history h, ref
        WHERE h.date > ref.cutoff - INTERVAL {int(qcfg.history_lookback_days)} DAY
          AND h.date <= ref.cutoff
          AND h.volume > 0
        GROUP BY h.type_id
    ),
    metrics_30d AS (
        SELECT
            h.type_id,
            COUNT(*) AS active_days_30d,
            AVG(h.volume) AS daily_vol_30d,
            SUM(h.average * h.volume) / NULLIF(SUM(h.volume), 0) AS vwap_30d,
            AVG((h.highest - h.lowest) / NULLIF(h.average, 0)) * 100.0 AS avg_spread_30d,
            SUM(h.volume * ({bid_share_expr})) / NULLIF(SUM(h.volume), 0) AS bid_share_30d,
            (COUNT(CASE WHEN {dump_cond_expr} THEN 1 END) * 100.0 / COUNT(*)) AS dump_freq_pct
        FROM forge_market_history h, ref
        WHERE h.date > ref.cutoff - INTERVAL {int(qcfg.medium_lookback_days)} DAY
          AND h.date <= ref.cutoff
          AND h.volume > 0
        GROUP BY h.type_id
    ),
    metrics_7d AS (
        SELECT
            h.type_id,
            AVG(h.volume) AS daily_vol_7d,
            SUM(h.average * h.volume) / NULLIF(SUM(h.volume), 0) AS vwap_7d,
            MIN(h.lowest) AS min_low_7d
        FROM forge_market_history h, ref
        WHERE h.date > ref.cutoff - INTERVAL {int(qcfg.short_lookback_days)} DAY
          AND h.date <= ref.cutoff
          AND h.volume > 0
        GROUP BY h.type_id
    ),
    metrics_floors AS (
        SELECT
            h.type_id,
            QUANTILE_CONT(CASE WHEN h.date > ref.cutoff - INTERVAL {int(qcfg.floor_lookback_days)} DAY THEN h.lowest END, {qcfg.min_low_quantile}) AS min_low_14d,
            QUANTILE_CONT(h.lowest, {qcfg.p20_low_quantile}) AS p20_low_30d
        FROM forge_market_history h, ref
        WHERE h.date > ref.cutoff - INTERVAL {int(qcfg.medium_lookback_days)} DAY
          AND h.date <= ref.cutoff
          AND h.volume > 0
        GROUP BY h.type_id
    ),
    daily_series AS (
        SELECT
            h.type_id,
            h.date,
            r.cutoff AS max_dt,
            h.average,
            (h.highest - h.lowest) / NULLIF(h.average, 0) AS daily_spread,
            h.average - LAG(h.average) OVER (
                PARTITION BY h.type_id ORDER BY h.date
            ) AS d_avg
        FROM forge_market_history h
        CROSS JOIN ref r
        WHERE h.volume > 0
          AND h.average > 0
          AND h.date > r.cutoff - INTERVAL {lookback_days} DAY
          AND h.date <= r.cutoff
    ),
    daily_flips AS (
        SELECT
            *,
            CASE
                WHEN d_avg > 0 AND LAG(d_avg) OVER (PARTITION BY type_id ORDER BY date) < 0 THEN 1
                WHEN d_avg < 0 AND LAG(d_avg) OVER (PARTITION BY type_id ORDER BY date) > 0 THEN 1
                ELSE 0
            END AS reversal_flag
        FROM daily_series
    ),
    swing_metrics AS (
        SELECT
            type_id,
            AVG(daily_spread) FILTER (
                WHERE date > max_dt - INTERVAL {int(qcfg.short_lookback_days)} DAY
            ) * 100.0 AS hl_spread_7d_pct,
            AVG(daily_spread) FILTER (
                WHERE date > max_dt - INTERVAL {int(qcfg.medium_lookback_days)} DAY
            ) * 100.0 AS hl_spread_30d_pct,
            STDDEV_SAMP(daily_spread) FILTER (
                WHERE date > max_dt - INTERVAL {int(qcfg.medium_lookback_days)} DAY
            ) * 100.0 AS hl_spread_std_30d_pct,
            AVG(daily_spread) FILTER (
                WHERE date > max_dt - INTERVAL {int(qcfg.short_lookback_days)} DAY
            ) / NULLIF(
                AVG(daily_spread) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.medium_lookback_days)} DAY
                ),
                0
            ) AS spread_shift_7_30,
            (
                AVG(daily_spread) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.short_lookback_days)} DAY
                )
                - AVG(daily_spread) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.short_lookback_days) * 2} DAY
                      AND date <= max_dt - INTERVAL {int(qcfg.short_lookback_days)} DAY
                )
            ) * 100.0 AS spread_delta_wow_pct,
            (
                STDDEV_SAMP(average) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.floor_lookback_days)} DAY
                )
            ) / NULLIF(
                AVG(average) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.floor_lookback_days)} DAY
                ),
                0
            ) AS price_cv_14d,
            (
                STDDEV_SAMP(average) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.medium_lookback_days)} DAY
                )
            ) / NULLIF(
                AVG(average) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.medium_lookback_days)} DAY
                ),
                0
            ) AS price_cv_30d,
            COALESCE(
                SUM(reversal_flag) FILTER (
                    WHERE date > max_dt - INTERVAL {int(qcfg.medium_lookback_days)} DAY
                ),
                0
            ) AS reversals_30d
        FROM daily_flips
        GROUP BY type_id
    )
    SELECT
        m.type_id,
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
        (m.daily_vol_30d * (m.vwap_30d / 1e6)) AS daily_turnover_m,
        COALESCE(s.hl_spread_7d_pct, 0.0) AS hl_spread_7d_pct,
        COALESCE(s.hl_spread_30d_pct, 0.0) AS hl_spread_30d_pct,
        COALESCE(s.hl_spread_std_30d_pct, 0.0) AS hl_spread_std_30d_pct,
        COALESCE(s.spread_shift_7_30, 1.0) AS spread_shift_7_30,
        COALESCE(s.spread_delta_wow_pct, 0.0) AS spread_delta_wow_pct,
        COALESCE(s.price_cv_14d, 0.0) AS price_cv_14d,
        COALESCE(s.price_cv_30d, 0.0) AS price_cv_30d,
        COALESCE(s.reversals_30d, 0) AS reversals_30d
    FROM metrics_30d m
    JOIN metrics_7d w ON m.type_id = w.type_id
    JOIN metrics_floors f ON m.type_id = f.type_id
    JOIN metrics_180d l ON m.type_id = l.type_id
    LEFT JOIN swing_metrics s ON m.type_id = s.type_id;
    """
    df_metrics = con.execute(query).df()
    if df_metrics.empty or sde_meta_df.empty:
        return pd.DataFrame()
    merged = df_metrics.merge(sde_meta_df, on="type_id", how="inner")
    merged["reversals_30d"] = merged["reversals_30d"].astype("int64")
    return merged


def fetch_forward_bars_map(
    con: duckdb.DuckDBPyConnection,
    as_of_date: datetime.date | str,
    horizon_days: int,
    type_ids: list[int] | None = None,
) -> dict[int, list[dict]]:
    """Loads ordered daily OHLCV bars strictly after `as_of_date` up to `as_of_date + horizon_days`."""
    date_str = str(as_of_date)[:10]
    id_filter = ""
    if type_ids:
        clean_ids = ",".join(str(int(t)) for t in set(type_ids))
        id_filter = f"AND type_id IN ({clean_ids})"

    query = f"""
    SELECT
        type_id,
        date,
        average,
        highest,
        lowest,
        volume
    FROM forge_market_history
    WHERE date > CAST('{date_str}' AS DATE)
      AND date <= CAST('{date_str}' AS DATE) + INTERVAL {int(horizon_days)} DAY
      {id_filter}
    ORDER BY type_id ASC, date ASC;
    """
    df_bars = con.execute(query).df()
    bars_map: dict[int, list[dict]] = {}
    if df_bars.empty:
        return bars_map

    for tid, grp in df_bars.groupby("type_id", sort=False):
        bars_map[int(tid)] = grp[["date", "average", "highest", "lowest", "volume"]].to_dict(orient="records")
    return bars_map


def simulate_trade_trajectory(
    future_bars: list[dict],
    qty: int,
    target_buy: float,
    target_sell: float,
    max_hold_days: int,
    take_profit_days: int = 0,
    take_profit_roi: float = 2.0,
    buy_window_days: int | None = None,
    fill_participation: float = 0.25,
) -> dict:
    """Chronologically simulates a limit buy and exit trajectory over subsequent daily OHLCV bars."""
    if qty <= 0 or target_buy <= 0 or target_sell <= 0 or not future_bars:
        return {
            "status": "UNFILLED",
            "filled_qty": 0,
            "sold_qty": 0,
            "fill_day": None,
            "exit_day": None,
            "deployed_capital": 0.0,
            "realized_pnl": 0.0,
            "mtm_pnl": 0.0,
            "roi_pct": 0.0,
        }

    buy_cutoff = buy_window_days if buy_window_days is not None else max(2, min(7, max_hold_days // 2 or 2))
    unit_cost = calc_unit_cost(target_buy)

    filled_qty = 0
    sold_qty = 0
    first_fill_day: int | None = None
    last_exit_day: int | None = None
    total_net_proceeds = 0.0
    status = "UNFILLED"

    for day_idx, bar in enumerate(future_bars, start=1):
        low = float(bar.get("lowest") or 0.0)
        high = float(bar.get("highest") or 0.0)
        avg = float(bar.get("average") or 0.0)
        vol = int(bar.get("volume") or 0)

        if vol <= 0:
            continue

        newly_filled_today = 0
        if day_idx <= buy_cutoff and filled_qty < qty and low > 0 and low <= target_buy:
            part = fill_participation if low < target_buy else (fill_participation * 0.6)
            cap_today = max(1, int(vol * part))
            newly_filled_today = min(qty - filled_qty, cap_today)
            filled_qty += newly_filled_today
            if first_fill_day is None:
                first_fill_day = day_idx

        held_qty = filled_qty - sold_qty
        if held_qty <= 0 or first_fill_day is None:
            continue

        eligible_to_sell = held_qty if day_idx > first_fill_day else max(0, held_qty - newly_filled_today)
        days_held = day_idx - first_fill_day

        if eligible_to_sell > 0 and high >= target_sell:
            sell_cap = max(1, int(vol * fill_participation))
            sell_now = min(eligible_to_sell, sell_cap)
            sold_qty += sell_now
            total_net_proceeds += sell_now * calc_net_proceeds(target_sell)
            last_exit_day = day_idx
            if sold_qty >= qty and filled_qty >= qty:
                status = "TARGET_HIT"
                break
            if sold_qty == filled_qty and day_idx > buy_cutoff:
                status = "TARGET_HIT"
                break
            continue

        if eligible_to_sell > 0 and avg > 0:
            late_cycle_days = max(take_profit_days + 1, int(max_hold_days * 0.65))
            avg_net = calc_net_proceeds(avg)
            live_roi = ((avg_net - unit_cost) / unit_cost) * 100.0
            tp_triggered = (
                (take_profit_days > 0 and days_held >= take_profit_days and live_roi >= take_profit_roi)
                or (days_held >= late_cycle_days and live_roi >= 2.0)
            )
            if tp_triggered:
                sell_cap = max(1, int(vol * fill_participation))
                sell_now = min(eligible_to_sell, sell_cap)
                sold_qty += sell_now
                total_net_proceeds += sell_now * avg_net
                last_exit_day = day_idx
                if sold_qty == filled_qty and day_idx >= buy_cutoff:
                    status = "TAKE_PROFIT"
                    break
                continue

        if days_held >= max_hold_days and eligible_to_sell > 0:
            liq_price = avg if avg > 0 else (low if low > 0 else target_buy)
            sold_qty += eligible_to_sell
            total_net_proceeds += eligible_to_sell * calc_net_proceeds(liq_price)
            last_exit_day = day_idx
            status = "TIME_STOP"
            break

    if filled_qty == 0:
        return {
            "status": "UNFILLED",
            "filled_qty": 0,
            "sold_qty": 0,
            "fill_day": None,
            "exit_day": None,
            "deployed_capital": 0.0,
            "realized_pnl": 0.0,
            "mtm_pnl": 0.0,
            "roi_pct": 0.0,
        }

    deployed_capital = filled_qty * unit_cost
    unsold_qty = filled_qty - sold_qty
    last_avg = float(future_bars[-1].get("average") or target_buy)
    mtm_proceeds = unsold_qty * calc_net_proceeds(last_avg)

    if status == "UNFILLED":
        status = "OPEN_MTM" if unsold_qty > 0 else "TARGET_HIT"

    realized_pnl = (total_net_proceeds - (sold_qty * unit_cost)) if sold_qty > 0 else 0.0
    total_pnl = (total_net_proceeds + mtm_proceeds) - deployed_capital
    roi_pct = (total_pnl / deployed_capital) * 100.0 if deployed_capital > 0 else 0.0

    return {
        "status": status,
        "filled_qty": filled_qty,
        "sold_qty": sold_qty,
        "fill_day": first_fill_day,
        "exit_day": last_exit_day,
        "deployed_capital": round(deployed_capital, 2),
        "realized_pnl": round(realized_pnl, 2),
        "mtm_pnl": round(total_pnl, 2),
        "roi_pct": round(roi_pct, 2),
    }


def simulate_v3_on_enriched(
    df_enriched: pd.DataFrame,
    total_budget: float,
    *,
    as_of_date: str | None = None,
    debug_desks: bool = True,
    profile_overrides: dict[str, DeskProfile] | None = None,
) -> tuple[list[dict], list[dict]]:
    """Runs a clean-slate `v3` multi-desk waterfall in-memory without writing live ledgers."""
    desk_profiles = _resolve_profiles(profile_overrides)
    scale_factor = max(1.0, min(2.5, total_budget / 50.0e9))
    claimed_ids: set[int] = set()
    carried_slack = 0.0
    picks: list[dict] = []
    blocker_records: list[dict] = []

    import services.desk_config as desk_cfg_mod

    prev_profiles = desk_cfg_mod.DESK_PROFILES
    desk_cfg_mod.DESK_PROFILES = desk_profiles
    try:
        for desk_name in DESK_ORDER:
            cfg = desk_profiles[desk_name]
            scfg = cfg.selection
            target_budget = (total_budget * cfg.ratio) + carried_slack
            desk = Desk(desk_type=desk_name)

            s_class = df_enriched["supply_class"]
            price_ok = df_enriched[cfg.price_col].between(cfg.min_price_m, cfg.max_price_m)
            if cfg.excluded_categories and "category_name" in df_enriched.columns:
                price_ok &= ~df_enriched["category_name"].isin(cfg.excluded_categories)

            if desk_name == "evergreen":
                arch_ok = price_ok & (
                    (s_class == "MANUFACTURED")
                    | (df_enriched["daily_turnover_m"] >= scfg.turnover_archetype_floor_m)
                )
            elif desk_name == "tactical":
                arch_ok = price_ok & (
                    s_class.isin(["LP_FACTION", "FARMED_RNG"])
                    | (df_enriched["dump_freq_pct"] >= scfg.non_archetype_min_dump_freq_pct)
                )
            else:
                ratio_cap = cfg.max_vwap_ratio_180d if cfg.max_vwap_ratio_180d is not None else 0.90
                inelastic_hold = (df_enriched["price_m_30d"] <= (df_enriched["price_m_180d"] * ratio_cap)) & s_class.isin(
                    ["FARMED_RNG", "LP_FACTION"]
                )
                deep_mfg_hold = (
                    df_enriched["price_m_30d"]
                    <= (
                        df_enriched["price_m_180d"]
                        * min(scfg.hold_deep_mfg_ratio_cap, ratio_cap - scfg.hold_deep_mfg_ratio_offset)
                    )
                ) & (s_class == "MANUFACTURED")
                arch_ok = price_ok & (inelastic_hold | deep_mfg_hold)

            arch_df = df_enriched[arch_ok]
            if debug_desks and not arch_df.empty:
                n_basic = int(arch_df.apply(lambda r: passes_desk_basic_checks(r, desk_name), axis=1).sum())
                n_trend = int(arch_df.apply(lambda r: passes_desk_price_trend(r, desk_name), axis=1).sum())
                n_range = int(arch_df.apply(lambda r: passes_desk_range_position(r, desk_name), axis=1).sum())
                n_flow = int(arch_df.apply(lambda r: passes_desk_flow_pressure(r, desk_name), axis=1).sum())
                n_liq = int(arch_df.apply(lambda r: passes_desk_liquidity_history(r, desk_name), axis=1).sum())
                n_recent = int(arch_df.apply(lambda r: passes_desk_recent_flow(r, desk_name), axis=1).sum())
                n_swing = int(arch_df.apply(lambda r: passes_desk_swing_and_spread(r, desk_name), axis=1).sum())
            else:
                n_basic = n_trend = n_range = n_flow = n_liq = n_recent = n_swing = 0

            candidates = _v3_select_candidates(df_enriched, desk, scale_factor=scale_factor)
            if claimed_ids and "type_id" in candidates.columns:
                candidates = candidates[~candidates["type_id"].astype(int).isin(claimed_ids)]

            skips = {"price": 0, "margin": 0, "unit_cap": 0, "flow": 0, "min_cap": 0, "budget": 0}
            allocated_cap = 0.0
            picked_count = 0

            for _, row in candidates.iterrows():
                remaining_budget = target_budget - allocated_cap
                if remaining_budget <= 0:
                    break

                blocker = first_v3_blocker(row, desk_name, cfg, scfg)
                if blocker != "passed_filters":
                    blocker_records.append({
                        "as_of_date": as_of_date,
                        "desk": desk_name,
                        "type_id": int(row["type_id"]),
                        "name": row["item_name"],
                        "blocker": blocker,
                    })
                    continue

                tid = int(row["type_id"])
                pricing = _v3_price_candidate(row, desk)
                if pricing is None:
                    skips["price"] += 1
                    continue

                sizing, skip_reason = _v3_size_line_with_reason(row, pricing, desk, remaining_budget)
                if sizing is None or skip_reason is not None:
                    if skip_reason in skips:
                        skips[skip_reason] += 1
                    continue

                spike_ratio, _ = detect_volume_spike_7d(row)
                allocated_cap += sizing["capital"]
                claimed_ids.add(tid)
                picked_count += 1
                picks.append({
                    "desk_type": desk_name,
                    "type_id": tid,
                    "name": row["item_name"],
                    "supply_class": str(row.get("supply_class") or "UNKNOWN"),
                    "natural_cycle_days": float(row.get("natural_cycle_days") or cfg.max_hold_days),
                    "qty": int(sizing["qty"]),
                    "spike_ratio": spike_ratio,
                    "target_buy": round(float(pricing["target_buy"]), 2),
                    "target_sell": round(float(pricing["target_sell"]), 2),
                    "projected_margin": round(float(pricing["net_margin"]), 2),
                    "planned_capital": round(float(sizing["capital"]), 2),
                    "projected_profit": round(float(sizing["profit"]), 2),
                })
                if allocated_cap >= (target_budget * BUDGET_FILL_STOP_RATIO):
                    break

            if debug_desks:
                dt_label = f"[{as_of_date}] " if as_of_date else ""
                print(
                    f"  {dt_label}{desk_name:<9} arch={len(arch_df):>4} | "
                    f"basic={n_basic:>3} trend={n_trend:>3} rng={n_range:>3} "
                    f"flow={n_flow:>3} liq={n_liq:>3} rec={n_recent:>3} swing={n_swing:>3} | "
                    f"cands={len(candidates):>3} picked={picked_count:>2} "
                    f"skips={skips} cap={allocated_cap/1e9:.2f}/{target_budget/1e9:.2f}B"
                )

            carried_slack = max(0.0, target_budget - allocated_cap)
    finally:
        desk_cfg_mod.DESK_PROFILES = prev_profiles

    return picks, blocker_records


def diagnose_rejection_reason_v3(
    row: pd.Series,
    desk_name: str,
    picked_ids_by_desk: dict[str, set[int]],
) -> str:
    """Pinpoints the first `v3` rule that kept `row` out of `desk_name`."""
    tid = int(row["type_id"])
    for upstream in DESK_ORDER:
        if upstream == desk_name:
            break
        if tid in picked_ids_by_desk.get(upstream, set()):
            return f"CLAIMED_BY_{upstream.upper()}"

    if tid in picked_ids_by_desk.get(desk_name, set()):
        return "PICKED"

    cfg = Desk.get_desk_profile(desk_name)
    scfg = cfg.selection
    price_val = float(row.get(cfg.price_col) or 0.0)
    if not (cfg.min_price_m <= price_val <= cfg.max_price_m):
        return "PRICE_OUT_OF_RANGE"

    s_class = str(row.get("supply_class") or "UNKNOWN")
    turnover_m = float(row.get("daily_turnover_m") or 0.0)
    dump_freq = float(row.get("dump_freq_pct") or 0.0)
    p_30d = float(row.get("price_m_30d") or 0.0)
    p_180d = float(row.get("price_m_180d") or 0.0)

    if desk_name == "evergreen":
        if not (s_class == "MANUFACTURED" or turnover_m >= scfg.turnover_archetype_floor_m):
            return "V3_ARCHETYPE_FILTERED"
    elif desk_name == "tactical":
        if not (s_class in ("LP_FACTION", "FARMED_RNG") or dump_freq >= scfg.non_archetype_min_dump_freq_pct):
            return "V3_ARCHETYPE_FILTERED"
    else:
        if not s_class in ("FARMED_RNG"):
            return "HOLD_SUPPLY_NOT_FARMED_RNG"
        ratio_cap = cfg.max_vwap_ratio_180d if cfg.max_vwap_ratio_180d is not None else 0.90
        inelastic_hold = (p_30d <= (p_180d * ratio_cap))
        deep_mfg_hold = (
            p_30d <= (p_180d * min(scfg.hold_deep_mfg_ratio_cap, ratio_cap - scfg.hold_deep_mfg_ratio_offset))
        ) and (s_class == "MANUFACTURED")
        if not (inelastic_hold or deep_mfg_hold):
            return "V3_HOLD_DISCOUNT_OR_SUPPLY"

    if not passes_desk_basic_checks(row, desk_name):
        return "BASIC_ACTIVITY_OR_SPREAD_VOL"
    if not passes_desk_price_trend(row, desk_name):
        return "PRICE_TREND_FILTERED"
    if not passes_desk_range_position(row, desk_name):
        return "RANGE_POSITION_FILTERED"
    if not passes_desk_flow_pressure(row, desk_name):
        return "FLOW_PRESSURE_FILTERED"
    if not passes_desk_liquidity_history(row, desk_name):
        return "LIQUIDITY_OR_HISTORY_FILTERED"
    if not passes_desk_recent_flow(row, desk_name):
        return "RECENT_7D_FLOW_FADING"
    if not passes_desk_swing_and_spread(row, desk_name):
        return "SWING_OR_SPREAD_SHIFT_FILTERED"

    pricing = _v3_price_candidate(row, Desk(desk_type=desk_name))
    if pricing is None or float(pricing["net_margin"]) < float(cfg.min_margin):
        return "NET_MARGIN_BELOW_FLOOR"

    return "RANKED_BELOW_BUDGET_CUTOFF"


def audit_missed_winners_v3(
    df_pit_enriched: pd.DataFrame,
    bars_map: dict[int, list[dict]],
    as_of_date: str,
    picks: list[dict],
    min_profit_isk: float = 15_000_000.0,
) -> list[dict]:
    """Scans eligible point-in-time universe for profitable trajectories missed by `v3`."""

    picked_by_desk: dict[str, set[int]] = {d: set() for d in DESK_ORDER}
    picked_union: set[int] = set()
    for p in picks:
        picked_by_desk[p["desk_type"]].add(int(p["type_id"]))
        picked_union.add(int(p["type_id"]))

    missed_records: list[dict] = []
    scan_df = df_pit_enriched[df_pit_enriched["daily_turnover_m"] >= 10.0]

    for idx, row in scan_df.iterrows():
        tid = int(row["type_id"])
        if tid in picked_union:
            continue
        future_bars = bars_map.get(tid)
        if not future_bars:
            continue

        vwap_30d = float(row.get("price_m_30d") or 0.0) * 1e6
        vwap_180d = float(row.get("price_m_180d") or 0.0) * 1e6
        p20_low = float(row.get("p20_low_m_30d") or vwap_30d * 0.92) * 1e6
        if vwap_30d <= 0:
            continue

        if vwap_30d <= vwap_180d * 0.92 and int(row.get("total_history_days") or 0) >= 60:
            bench_desk = "hold"
            t_sell = min(vwap_180d * 0.96, vwap_30d * 1.22)
        elif float(row.get("dump_freq_pct") or 0.0) >= 30.0:
            bench_desk = "tactical"
            t_sell = vwap_30d * 1.07
        else:
            bench_desk = "evergreen"
            t_sell = vwap_30d * 1.055

        t_buy = min(p20_low, vwap_30d * 0.93)
        if calc_projected_margin(t_buy, t_sell) < 6.5:
            continue

        cfg = Desk.get_desk_profile(bench_desk)
        price_m = float(row.get(cfg.price_col) or 0.0)
        if not (cfg.min_price_m <= price_m <= cfg.max_price_m) or float(row.get("daily_vol_30d") or 0.0) < 2.0:
            continue
        unit_cost = calc_unit_cost(t_buy)
        if unit_cost <= 0 or unit_cost > cfg.max_line_cap:
            continue
        qty = min(
            max(1, int(float(row["daily_vol_30d"]) * cfg.vol_pct)),
            max(1, int(cfg.max_line_cap / unit_cost)),
        )
        if unit_cost * qty < cfg.min_line_cap:
            continue

        sim = simulate_trade_trajectory(
            future_bars=future_bars,
            qty=qty,
            target_buy=t_buy,
            target_sell=t_sell,
            max_hold_days=cfg.max_hold_days,
            take_profit_days=cfg.take_profit_days,
            take_profit_roi=cfg.take_profit_roi,
        )
        if sim["realized_pnl"] < min_profit_isk:
            continue

        blocker = diagnose_rejection_reason_v3(row, bench_desk, picked_by_desk)
        missed_records.append({
            "as_of_date": as_of_date,
            "desk": bench_desk.upper(),
            "type_id": tid,
            "name": row["item_name"],
            "supply_class": str(row.get("supply_class") or "UNKNOWN"),
            "qty": sim["filled_qty"],
            "buy_price": round(t_buy, 2),
            "sell_price": round(t_sell, 2),
            "deployed_capital": sim["deployed_capital"],
            "realized_pnl": sim["realized_pnl"],
            "mtm_pnl": sim["mtm_pnl"],
            "roi_pct": sim["roi_pct"],
            "blocker": blocker,
        })

    return missed_records


def prepare_replay_snapshots_v3(
    con: duckdb.DuckDBPyConnection,
    sde_meta_df: pd.DataFrame,
    days_back: int = 45,
    step_days: int = 5,
    horizon_days: int = 14,
    sqlite_path: str = SQLITE_PATH,
    duckdb_path: str = DUCKDB_PATH,
) -> list[Snapshot]:
    max_date_row = con.execute("SELECT MAX(date) FROM forge_market_history").fetchone()
    if not max_date_row or max_date_row[0] is None:
        raise RuntimeError("forge_market_history is empty; run scripts/sync_market_data.py first.")

    max_date = pd.to_datetime(max_date_row[0]).date()
    latest_eval_date = max_date - datetime.timedelta(days=horizon_days)
    earliest_eval_date = latest_eval_date - datetime.timedelta(days=max(0, days_back - horizon_days))

    eval_dates: list[datetime.date] = []
    cur = earliest_eval_date
    while cur <= latest_eval_date:
        eval_dates.append(cur)
        cur += datetime.timedelta(days=step_days)
    if not eval_dates:
        eval_dates = [latest_eval_date]

    snapshots: list[Snapshot] = []
    for dt in eval_dates:
        dt_str = str(dt)
        df_pit = build_v3_point_in_time_universe(con, dt_str, sde_meta_df)
        if df_pit.empty:
            continue
        bars_map = fetch_forward_bars_map(con, dt_str, horizon_days)
        df_enr = enrich_universe_fundamentals(df_pit, sqlite_path, duckdb_path)
        snapshots.append((dt_str, df_enr, bars_map))
    return snapshots


def evaluate_profiles_v3(
    snapshots: list[Snapshot],
    budget: float,
    profiles: dict[str, DeskProfile],
    *,
    debug_desks: bool = False,
    include_missed: bool = True,
) -> tuple[list[dict], list[dict], list[dict]]:
    trade_logs: list[dict] = []
    missed_all: list[dict] = []
    blockers_all: list[dict] = []

    for dt_str, df_enr, bars_map in snapshots:
        picks, blockers = simulate_v3_on_enriched(
            df_enr,
            total_budget=budget,
            as_of_date=dt_str,
            debug_desks=debug_desks,
            profile_overrides=profiles,
        )
        blockers_all.extend(blockers)

        for p in picks:
            cfg = profiles[p["desk_type"]]
            hold_days = int(round(p["natural_cycle_days"]))
            sim = simulate_trade_trajectory(
                future_bars=bars_map.get(p["type_id"], []),
                qty=p["qty"],
                target_buy=p["target_buy"],
                target_sell=p["target_sell"],
                max_hold_days=hold_days,
                take_profit_days=cfg.take_profit_days,
                take_profit_roi=cfg.take_profit_roi,
            )
            trade_logs.append({**p, "as_of_date": dt_str, **sim})

        if include_missed:
            missed_all.extend(
                audit_missed_winners_v3(
                    df_enr,
                    bars_map,
                    dt_str,
                    picks,
                )
            )

    return trade_logs, missed_all, blockers_all


def _iter_candidates(
    grid: dict[str, list],
    base_params: dict[str, object],
    max_trials: int,
    mode: str = "coord",
) -> list[dict[str, object]]:
    keys = list(grid.keys())
    if not keys or max_trials <= 0:
        return []

    if mode == "coord":
        trials: list[dict[str, object]] = []
        seen: set[tuple] = set()
        for k in keys:
            for v in grid[k]:
                cand = {**base_params, k: v}
                sig = tuple(sorted(cand.items()))
                if sig not in seen:
                    seen.add(sig)
                    trials.append(cand)
        return trials[:max_trials]

    combos = list(itertools.product(*(grid[k] for k in keys)))
    if len(combos) > max_trials:
        step = len(combos) / max_trials
        combos = [combos[int(i * step)] for i in range(max_trials)]
    return [dict(zip(keys, combo)) for combo in combos]


def optimize_desks_loop_v3(
    snapshots: list[Snapshot],
    budget: float,
    *,
    desks: list[str] | None = None,
    grids: dict[str, dict[str, list]] | None = None,
    max_trials_per_desk: int = 40,
    opt_mode: str = "coord",
    sequential_lock: bool = True,
    use_mtm: bool = False,
    force_desk: str = "",
    force_ratio: float = 1.0,
) -> dict[str, dict]:
    target_desks = desks or list(DESK_ORDER)
    active_profiles = _apply_forced_desk_ratio(copy.deepcopy(DESK_PROFILES), force_desk, force_ratio)
    results: dict[str, dict] = {}

    for desk in target_desks:
        grid = grids.get(desk, {}) if grids else build_desk_param_grid(desk, active_profiles)

        base_trades, _, _ = evaluate_profiles_v3(
            snapshots, budget, active_profiles,
            debug_desks=False, include_missed=False,
        )
        baseline_metrics = score_desk_trades(
            pd.DataFrame([t for t in base_trades if t["desk_type"] == desk]),
            use_mtm=use_mtm,
        )

        best_score = baseline_metrics["score"]
        best_params: dict[str, object] = {}
        best_profile = active_profiles[desk]
        best_metrics = baseline_metrics

        candidates = _iter_candidates(
            grid=grid,
            base_params=best_params,
            max_trials=max_trials_per_desk,
            mode=opt_mode,
        )

        for trial_params in candidates:
            trial_profiles = copy.deepcopy(active_profiles)
            trial_profiles[desk] = apply_param_overrides(trial_profiles[desk], trial_params)

            trial_trades, _, _ = evaluate_profiles_v3(
                snapshots, budget, trial_profiles,
                debug_desks=False, include_missed=False,
            )
            metrics = score_desk_trades(
                pd.DataFrame([t for t in trial_trades if t["desk_type"] == desk]),
                use_mtm=use_mtm,
            )

            if metrics["score"] > best_score:
                best_score = metrics["score"]
                best_params = dict(trial_params)
                best_profile = trial_profiles[desk]
                best_metrics = metrics

        if sequential_lock:
            active_profiles[desk] = best_profile

        results[desk] = {
            "baseline_metrics": baseline_metrics,
            "best_params": best_params,
            "metrics": best_metrics,
            "profile": best_profile,
        }

    return results


def run_walkforward_replay_v3(
    con: duckdb.DuckDBPyConnection,
    sde_meta_df: pd.DataFrame,
    days_back: int = 45,
    step_days: int = 5,
    horizon_days: int = 14,
    budget: float = 50.0e9,
    sqlite_path: str = SQLITE_PATH,
    duckdb_path: str = DUCKDB_PATH,
    debug_desks: bool = True,
    profile_overrides: dict[str, DeskProfile] | None = None,
) -> dict:
    snapshots = prepare_replay_snapshots_v3(
        con=con,
        sde_meta_df=sde_meta_df,
        days_back=days_back,
        step_days=step_days,
        horizon_days=horizon_days,
        sqlite_path=sqlite_path,
        duckdb_path=duckdb_path,
    )
    profiles = _resolve_profiles(profile_overrides)
    trade_logs, missed_all, blockers_all = evaluate_profiles_v3(
        snapshots, budget, profiles,
        debug_desks=debug_desks, include_missed=True,
    )

    return {
        "eval_dates": [dt for dt, _, _ in snapshots],
        "trades": pd.DataFrame(trade_logs),
        "missed": missed_all,
        "blockers": blockers_all,
        "snapshots": snapshots,
    }


def print_replay_report_v3(report: dict) -> None:
    eval_dates = report["eval_dates"]
    df_trades: pd.DataFrame = report["trades"]
    missed: list[dict] = report["missed"]

    print("\n" + "=" * 96)
    if not eval_dates:
        print("POINT-IN-TIME WALK-FORWARD REPLAY [V3] (0 Decision Dates)")
        print("=" * 96)
        return
    print(f"POINT-IN-TIME WALK-FORWARD REPLAY [V3] ({len(eval_dates)} Decision Dates: {eval_dates[0]} -> {eval_dates[-1]})")
    print("=" * 96)

    if df_trades.empty:
        print("[!] No simulated trades generated in replay window.")
        return

    header = (
        f"{'DESK':<10} | {'ORDERS':>6} | {'FILL %':>6} | {'HIT %':>6} | "
        f"{'TP %':>5} | {'STOP %':>6} | {'DEPLOYED':>10} | {'REALIZED PNL':>12} | {'REALIZED ROI':>12}"
    )
    print(header)
    print("-" * len(header))

    for desk in DESK_ORDER:
        sub = df_trades[df_trades["desk_type"] == desk]
        if sub.empty:
            continue
        n_orders = len(sub)
        filled = sub[sub["filled_qty"] > 0]
        fill_pct = (len(filled) / n_orders) * 100.0 if n_orders > 0 else 0.0
        hit_pct = (len(sub[sub["status"] == "TARGET_HIT"]) / max(1, len(filled))) * 100.0
        tp_pct = (len(sub[sub["status"] == "TAKE_PROFIT"]) / max(1, len(filled))) * 100.0
        stop_pct = (len(sub[sub["status"] == "TIME_STOP"]) / max(1, len(filled))) * 100.0
        deployed = float(filled["deployed_capital"].sum())
        realized = float(filled["realized_pnl"].sum())
        roi = (realized / deployed * 100.0) if deployed > 0 else 0.0
        print(
            f"{desk.upper():<10} | {n_orders:>6} | {fill_pct:>5.1f}% | {hit_pct:>5.1f}% | "
            f"{tp_pct:>4.1f}% | {stop_pct:>5.1f}% | {deployed/1e9:>8.2f}B | {realized/1e9:>+10.2f}B | {roi:>11.2f}%"
        )

    trades_list = df_trades.to_dict("records")
    stats = summarize_replay_statuses(trades_list)
    print(
        f"  CLOSED ({stats['closed_count']} trades): {stats['closed_realized_pnl'] / 1e9:+.2f}B realized "
        f"| TIME_STOP ({stats['time_stop_count']}): {stats['time_stop_pnl'] / 1e9:+.2f}B "
        f"| OPEN_MTM ({stats['open_mtm_count']}): {stats['open_mtm_pnl'] / 1e9:+.2f}B"
    )
    print("-" * len(header))

    filled_all = df_trades[df_trades["filled_qty"] > 0]
    deployed_all = float(filled_all["deployed_capital"].sum())
    realized_all = float(filled_all["realized_pnl"].sum())
    mtm_all = float(filled_all["mtm_pnl"].sum())
    roi_all = (realized_all / deployed_all * 100.0) if deployed_all > 0 else 0.0
    print(
        f"  TOTAL   : {len(filled_all):>4}/{len(df_trades):<4} filled | Deployed: {deployed_all/1e9:>7.2f}B | "
        f"Realized P&L: {realized_all/1e9:>+7.2f}B ({roi_all:>+6.2f}% ROI) | Total MTM P&L: {mtm_all/1e9:>+7.2f}B"
    )

    if not filled_all.empty:
        losers = filled_all.sort_values(by="mtm_pnl", ascending=True).head(15)
        print("\n=== TOP 15 BIGGEST LOSSES (BY TOTAL MTM P&L) ===")
        l_header = f"{'DATE':<10} | {'DESK':<9} | {'TYPEID':>7} | {'ITEM NAME':<30} | {'STATUS':<10} | {'REALIZED':>10} | {'MTM PNL':>10} | {'ROI':>7}"
        print(l_header)
        print("-" * len(l_header))
        for _, r in losers.iterrows():
            print(
                f"{str(r['as_of_date']):<10} | {str(r['desk_type']).upper():<9} | {int(r['type_id']):>7} | "
                f"{str(r['name'])[:30]:<30} | {str(r['status']):<10} | {float(r['realized_pnl'])/1e6:>+8.1f}M | "
                f"{float(r['mtm_pnl'])/1e6:>+8.1f}M | {float(r['roi_pct']):>+6.1f}%"
            )

    if not missed:
        print("\n[*] No major missed winners (>15M realized profit) found outside selected portfolios.")
        return

    print("\n" + "=" * 96)
    print("HINDSIGHT MISSED-WINNER RULE DIAGNOSTICS [V3]")
    print("=" * 96)

    blocker_stats: dict[str, list[float]] = {}
    for m in missed:
        blocker_stats.setdefault(m.get("blocker", "UNKNOWN"), []).append(m["realized_pnl"])

    for reason, pnls in sorted(blocker_stats.items(), key=lambda x: -sum(x[1]))[:6]:
        print(f"  - {reason:<34}: {len(pnls):>3} opportunities | {sum(pnls)/1e9:>+6.2f}B missed realized profit")

    print("\n=== TOP 15 MISSED PROFIT OPPORTUNITIES (CHRONOLOGICAL SIMULATION) ===")
    m_header = f"{'DATE':<10} | {'DESK':<9} | {'SUPPLY':<12} | {'ITEM NAME':<34} | {'PROFIT':>9} | {'ROI':>6} | {'V3 BLOCKER':<28}"
    print(m_header)
    print("-" * len(m_header))
    for m in sorted(missed, key=lambda x: -x["realized_pnl"])[:15]:
        print(
            f"{m['as_of_date']:<10} | {m['desk']:<9} | {m['supply_class']:<12} | {m['name'][:34]:<34} | "
            f"{m['realized_pnl']/1e6:>+7.1f}M | {m['roi_pct']:>5.1f}% | {m['blocker']:<28}"
        )



def _maybe_write_desk_config(results: dict[str, dict], config_path: str) -> None:
    with open(config_path, "r", encoding="utf-8") as f:
        src = f.read()
    updated = src
    for desk, res in results.items():
        paths = set(res["best_params"].keys())
        if paths:
            updated = _replace_desk_paths_in_source(updated, desk, res["profile"], paths)
    if updated != src:
        with open(config_path, "w", encoding="utf-8") as f:
            f.write(updated)
        print(f"[+] Updated {config_path} with optimized desk parameters.")

def _apply_forced_desk_ratio(
    profiles: dict[str, DeskProfile],
    force_desk: str,
    force_ratio: float,
) -> dict[str, DeskProfile]:
    if not force_desk:
        return profiles
    out = copy.deepcopy(profiles)
    ratio = max(0.0, min(1.0, float(force_ratio)))
    rem = max(0.0, 1.0 - ratio)
    others = [d for d in DESK_ORDER if d != force_desk]
    other_sum = sum(out[d].ratio for d in others) or 1.0
    for d in DESK_ORDER:
        if d == force_desk:
            out[d] = dataclasses.replace(out[d], ratio=ratio)
        else:
            out[d] = dataclasses.replace(out[d], ratio=rem * (out[d].ratio / other_sum))
    return out

def main() -> None:
    parser = argparse.ArgumentParser(description="Point-in-time walk-forward replay & per-desk optimizer (v3).")
    parser.add_argument("--days-back", type=int, default=45, help="Total historical lookback window in days (default: 45)")
    parser.add_argument("--step-days", type=int, default=5, help="Days between simulated decision dates (default: 5)")
    parser.add_argument("--horizon-days", type=int, default=14, help="Forward execution horizon per decision date (default: 14)")
    parser.add_argument("--budget", type=float, default=50.0, help="Simulated portfolio budget in billions ISK (default: 50.0)")
    parser.add_argument("--quiet-desks", action="store_true", help="Suppress per-desk gate debug lines during replay")
    parser.add_argument("--optimize", action="store_true", help="Run per-desk parameter optimization loop")
    parser.add_argument("--opt-trials", type=int, default=40, help="Max trials per desk (default: 40)")
    parser.add_argument("--holdout-snapshots", type=int, default=2, help="Trailing snapshots reserved for holdout validation")
    parser.add_argument("--opt-out", type=str, default="", help="Optional JSON output path for optimization summary")
    parser.add_argument("--write-config", action="store_true", help="Patch winning params into services/desk_config.py")
    parser.add_argument("--use-mtm", action="store_true", help="Score optimizer trials on MTM PnL instead of realized PnL")
    parser.add_argument("--run-label", type=str, default="", help="Label stamped into cohort exports for cross-run diffs")
    parser.add_argument("--no-cohort-report", action="store_true", help="Skip printing cohort forensics summary")
    parser.add_argument(
        "--force-desk",
        type=str,
        choices=["", *DESK_ORDER],
        default="",
        help="Diagnostic: force-size a single desk (e.g. hold) to probe coverage",
    )
    parser.add_argument(
        "--force-desk-ratio",
        type=float,
        default=1.0,
        help="Budget ratio assigned to --force-desk (default: 1.0)",
    )
    args = parser.parse_args()
    active_profiles = _apply_forced_desk_ratio(_resolve_profiles(), args.force_desk, args.force_desk_ratio)
    sde_meta_df = load_sde_item_metadata(SQLITE_PATH)
    con = duckdb.connect(DUCKDB_PATH, read_only=True)
    try:
        report = run_walkforward_replay_v3(
            con=con,
            sde_meta_df=sde_meta_df,
            days_back=args.days_back,
            step_days=args.step_days,
            horizon_days=args.horizon_days,
            budget=args.budget * 1e9,
            sqlite_path=SQLITE_PATH,
            duckdb_path=DUCKDB_PATH,
            debug_desks=not args.quiet_desks,
            profile_overrides=active_profiles,
        )
        print_replay_report_v3(report)
        trades_out = (
                (os.path.splitext(args.opt_out)[0] + "_trades.csv")
                if args.opt_out
                else "ledgers/ai_proposals/v3_replay_trades.csv"
            )
        os.makedirs(os.path.dirname(trades_out) or ".", exist_ok=True)
        report["trades"].to_csv(trades_out, index=False)
        print(f"[+] Wrote replay trade log to {trades_out}")
        run_label = args.run_label or (
            os.path.splitext(os.path.basename(args.opt_out))[0]
            if args.opt_out
            else f"{args.force_desk or 'base'}_{args.days_back}d"
        )
        cohort_paths = export_cohort_forensics(report, trades_out, run_label=run_label)
        print(f"[+] Wrote cohort bundle -> {cohort_paths['json']}")
        if not args.no_cohort_report:
            tables = build_cohort_forensics(report["trades"], report["blockers"], report["missed"], run_label=run_label)
            if not tables["cohorts"].empty:
                print("\n=== COHORT FORENSICS (DESK x SUPPLY_CLASS) ===")
                print(tables["cohorts"].to_string(index=False))
            if not tables["repeat_items"].empty:
                print("\n=== REPEAT ITEMS (FILLS >= 2, WORST MTM FIRST) ===")
                print(tables["repeat_items"].head(15).to_string(index=False))
        if args.optimize:
            snapshots = report["snapshots"]
            holdout_n = min(max(0, args.holdout_snapshots), max(0, len(snapshots) - 1))
            train_snaps = snapshots[:-holdout_n] if holdout_n > 0 else snapshots
            holdout_snaps = snapshots[-holdout_n:] if holdout_n > 0 else []

            opt_results = optimize_desks_loop_v3(
                snapshots=train_snaps,
                budget=args.budget * 1e9,
                max_trials_per_desk=args.opt_trials,
                sequential_lock=True,
                use_mtm=args.use_mtm,
                force_desk=args.force_desk,
                force_ratio=args.force_desk_ratio
            )

            opt_profiles = {d: res["profile"] for d, res in opt_results.items()}
            holdout_summary: dict[str, dict] = {}
            if holdout_snaps:
                h_trades, _, _ = evaluate_profiles_v3(
                    holdout_snaps, args.budget * 1e9, opt_profiles,
                    debug_desks=False, include_missed=False,
                )
                for desk in DESK_ORDER:
                    holdout_summary[desk] = score_desk_trades(
                        pd.DataFrame([t for t in h_trades if t["desk_type"] == desk]),
                        use_mtm=args.use_mtm,
                    )

            print("\n" + "=" * 96)
            print("PER-DESK OPTIMIZATION SUMMARY [V3]")
            print("=" * 96)
            serializable: dict[str, dict] = {}
            for desk, res in opt_results.items():
                print(
                    f"  {desk.upper():<9} | base_score={res['baseline_metrics']['score']:+.4f} "
                    f"-> best_score={res['metrics']['score']:+.4f} | params={res['best_params']}"
                )
                if desk in holdout_summary:
                    print(
                        f"             holdout: pnl={holdout_summary[desk]['realized_pnl']/1e9:+.2f}B "
                        f"roi={holdout_summary[desk]['roi_pct']:+.2f}% stop={holdout_summary[desk]['stop_rate']:.1f}%"
                    )
                serializable[desk] = {
                    "baseline_metrics": res["baseline_metrics"],
                    "best_params": res["best_params"],
                    "train_metrics": res["metrics"],
                    "holdout_metrics": holdout_summary.get(desk, {}),
                }

            if args.opt_out:
                out_dir = os.path.dirname(args.opt_out)
                if out_dir:
                    os.makedirs(out_dir, exist_ok=True)
                with open(args.opt_out, "w", encoding="utf-8") as f:
                    json.dump(serializable, f, indent=2)
                print(f"[+] Wrote optimization report to {args.opt_out}")

            if args.write_config:
                if args.force_desk:
                    print("[!] Skipping --write-config because --force-desk is active.")
                else:
                    safe_results: dict[str, dict] = {}
                    for desk, res in opt_results.items():
                        params = dict(res.get("best_params") or {})
                        if not params:
                            continue
                        v3_paths = [k for k in params if k.startswith("v3.")]
                        if v3_paths:
                            print(
                                f"[!] Skipping v3.* write-back for {desk}: {v3_paths} "
                                "(verify _replace_desk_paths_in_source supports v3.* first)."
                            )
                            params = {k: v for k, v in params.items() if not k.startswith("v3.")}
                        if not params:
                            continue
                        h = holdout_summary.get(desk) or {}
                        if h and (h.get("realized_pnl", 0.0) < 0 or h.get("stop_rate", 0.0) > 35.0):
                            print(
                                f"[!] Skipping --write-config for {desk}: holdout failed "
                                f"(pnl={h.get('realized_pnl', 0.0)/1e9:+.2f}B, stop={h.get('stop_rate', 0.0):.1f}%)."
                            )
                            continue
                        safe_results[desk] = {**res, "best_params": params}

                    if safe_results:
                        cfg_path = os.path.abspath(
                            os.path.join(os.path.dirname(__file__), "..", "services", "desk_config.py")
                        )
                        _maybe_write_desk_config(safe_results, cfg_path)
                    else:
                        print("[*] No eligible desk parameter overrides to write.")
    finally:
        con.close()


if __name__ == "__main__":
    main()