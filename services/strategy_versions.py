from __future__ import annotations
import os
import sqlite3
import pandas as pd
from services.accounting import (
    eve_tick,
)

# ==============================================================================
# Fundamental Microstructure Metrics (SDE Supply Elasticity + Book Depth)
# ==============================================================================

def compute_book_depth_stats(
    sell_orders: list[tuple[float, int]],
    daily_vol_30d: float = 10.0,
    band_pct: float = 0.025,
    clearing_vol_fraction: float = 0.40,
) -> dict:
    """
    Computes depth-aware ask statistics from sorted Jita 4-4 sell orders [(price, volume_remain), ...].
    Distinguishes 1-2 unit tourist lowballs from genuine supply saturation walls.
    """
    clean_asks = sorted(
        [(float(p), int(v)) for p, v in sell_orders if float(p) > 0 and int(v) > 0],
        key=lambda x: x[0],
    )
    if not clean_asks:
        return {
            "lowest_ask": 0.0,
            "front_queue_qty": 0,
            "ask_days_of_supply": 0.0,
            "effective_clearing_ask": 0.0,
            "is_thin_lowball": False,
        }

    raw_lowest = clean_asks[0][0]
    band_ceiling = raw_lowest * (1.0 + band_pct)
    front_queue_qty = sum(v for p, v in clean_asks if p <= band_ceiling)

    eff_daily_vol = max(float(daily_vol_30d or 0.0), 0.25)
    ask_days_of_supply = round(front_queue_qty / eff_daily_vol, 3)

    target_depth_qty = max(2.0, eff_daily_vol * clearing_vol_fraction)
    cum_qty = 0
    effective_clearing_ask = clean_asks[-1][0]
    for p, v in clean_asks:
        cum_qty += v
        if cum_qty >= target_depth_qty:
            effective_clearing_ask = p
            break

    spread_gap_pct = (
        ((effective_clearing_ask - raw_lowest) / effective_clearing_ask)
        if effective_clearing_ask > 0
        else 0.0
    )
    is_thin_lowball = bool(ask_days_of_supply < 0.35 and spread_gap_pct >= 0.03)

    return {
        "lowest_ask": round(raw_lowest, 2),
        "front_queue_qty": int(front_queue_qty),
        "ask_days_of_supply": ask_days_of_supply,
        "effective_clearing_ask": round(effective_clearing_ask, 2),
        "is_thin_lowball": is_thin_lowball,
    }


def enrich_universe_fundamentals(
    df: pd.DataFrame,
    sqlite_path: str = "data/latest-sqlite.db",
    duckdb_path: str = "data/eve_analytics.duckdb",
) -> pd.DataFrame:
    """
    Attaches fundamental supply-elasticity features to the universe DataFrame:
      - supply_class: 'MANUFACTURED' (fast industrial restock), 'LP_FACTION' (lumpy LP conversion),
        or 'FARMED_RNG' (inelastic deadspace/abyssal/exploration drops)
      - natural_cycle_days: intrinsic restock half-life in days (3d / 8d / 21d)
      - supply_elasticity: normalized [0.25 .. 0.90] score measuring how fast supply responds to shortages
    """
    out = df.copy()
    if out.empty:
        out["supply_class"] = pd.Series(dtype="object")
        out["natural_cycle_days"] = pd.Series(dtype="float64")
        out["supply_elasticity"] = pd.Series(dtype="float64")
        return out

    mfg_ids: set[int] = set()
    meta_map: dict[int, int] = {}

    if sqlite_path and os.path.exists(sqlite_path):
        try:
            con = sqlite3.connect(sqlite_path)
            tables = {
                r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "industryActivityProducts" in tables:
                mfg_ids = {
                    int(r[0])
                    for r in con.execute(
                        "SELECT DISTINCT productTypeID FROM industryActivityProducts WHERE activityID IN (1, 11)"
                    ).fetchall()
                    if r[0] is not None
                }
            if "invMetaTypes" in tables:
                meta_map = {
                    int(r[0]): int(r[1])
                    for r in con.execute(
                        "SELECT typeID, metaGroupID FROM invMetaTypes WHERE metaGroupID IS NOT NULL"
                    ).fetchall()
                    if r[0] is not None
                }
            con.close()
        except Exception:
            pass

    supply_classes: list[str] = []
    cycle_days_list: list[float] = []
    elasticity_list: list[float] = []

    for _, row in out.iterrows():
        tid = int(row["type_id"])
        grp = str(row.get("group_name") or "").lower()
        cat = str(row.get("category_name") or "").lower()
        name = str(row.get("item_name") or "").lower()
        mg = meta_map.get(tid)

        is_farmed_rng = (
            mg in (3, 5, 6)
            or any(k in grp for k in ("mutaplasmid", "decryptor", "ancient", "sleeper", "talocan", "abyssal"))
            or any(
                k in name
                for k in (
                    "mutaplasmid",
                    "pith ",
                    "pithum ",
                    "gist ",
                    "gistum ",
                    "gisti ",
                    "core ",
                    "corelum ",
                    "coreli ",
                    "corpus ",
                    "corpum ",
                    "corpii ",
                    "centum ",
                    "centus ",
                    "centii ",
                )
            )
        )
        is_lp_faction = (
            mg == 4
            or ("implant" in cat)
            or any(k in grp for k in ("cyberimplant", "booster"))
            or any(
                k in name
                for k in (
                    "imperial navy",
                    "caldari navy",
                    "federation navy",
                    "republic fleet",
                    "dread guristas",
                    "true sansha",
                    "dark blood",
                    "shadow serpentis",
                    "domination",
                    "syndicate",
                    "sisters ",
                )
            )
        )

        if is_farmed_rng:
            s_class, c_days, elast = "FARMED_RNG", 21.0, 0.25
        elif is_lp_faction:
            s_class, c_days, elast = "LP_FACTION", 8.0, 0.55
        elif tid in mfg_ids or mg in (1, 2) or cat in ("ship", "module", "charge", "drone", "rig", "structure", "subsystem"):
            s_class, c_days, elast = "MANUFACTURED", 3.0, 0.90
        else:
            s_class, c_days, elast = "FARMED_RNG", 14.0, 0.30

        supply_classes.append(s_class)
        cycle_days_list.append(c_days)
        elasticity_list.append(elast)

    out["supply_class"] = supply_classes
    out["natural_cycle_days"] = cycle_days_list
    out["supply_elasticity"] = elasticity_list
    return out


def v2_evaluate_sell_collision(
    desk: str,
    qty: int,
    unit_cost: float,
    lowest_ask: float | None,
    active_orders: list[dict],
    hold_meta: dict,
    ask_days_of_supply: float | None = None,
    supply_class: str = "MANUFACTURED",
) -> tuple[str, str, float, dict]:
    """
    V2 sell-collision evaluation: refuses to undercut 1-2 unit tourist lowballs
    (<0.35 days of daily volume) when supply is inelastic (LP_FACTION / FARMED_RNG).
    """
    from workflows.sell_advisor import _resolve_collision_strategy

    min_active_price = min((o["price"] for o in active_orders), default=0.0)
    active_qty = sum(o["volume_remain"] for o in active_orders)
    is_undercut = bool(lowest_ask and lowest_ask < (min_active_price - eve_tick(lowest_ask)))

    from services.desk import Desk
    desk_cfg = Desk.get_desk_profile((desk or "tactical").lower())
    thin_hold_limit_days = min(3.0, desk_cfg.max_hold_days * 0.25)
    days_held = float((hold_meta or {}).get("days_held", 0.0))
    if (
        is_undercut
        and ask_days_of_supply is not None
        and ask_days_of_supply < 0.35
        and supply_class in ("LP_FACTION", "FARMED_RNG")
        and days_held <= thin_hold_limit_days
    ):
        return (
            "HOLD WALL (THIN LOWBALL)",
            "hold",
            round(min_active_price, 2),
            {
                "has_collision": True,
                "active_qty": active_qty,
                "active_price": min_active_price,
                "active_ratio": round((active_qty / max(1, active_qty + qty)) * 100.0, 1),
                "is_undercut": True,
                "action": "HOLD_HANGAR",
                "badge": f"🧱 THIN LOWBALL ({ask_days_of_supply:.2f}d)",
                "reason": f"Only {ask_days_of_supply:.2f}d of supply ahead at {lowest_ask:,.2f} on {supply_class}. Hold wall @ {min_active_price:,.2f}.",
            },
        )

    return _resolve_collision_strategy(desk, qty, unit_cost, lowest_ask, active_orders, hold_meta)