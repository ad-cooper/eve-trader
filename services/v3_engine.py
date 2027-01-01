from __future__ import annotations

import datetime
import math
from typing import TYPE_CHECKING, Any

import duckdb
import pandas as pd

from services.accounting import (
    calc_net_proceeds,
    calc_projected_margin,
    calc_unit_cost,
)
from services.analytics_db import query_analytics_df
from services.desk import Desk
from services.desk_config import (
    BUDGET_FILL_STOP_RATIO,
    UNIVERSE_QUERY_CONFIG,
)
from services.esi import inspect_ledger_books
from services.market_universe import (
    build_market_universe_query,
)

if TYPE_CHECKING:
    from services.desk_config import DeskProfile

def _v3_cfg(desk_type: str):
    return Desk.get_desk_profile(desk_type).v3


def _v3_risk_scaled_qty(row: pd.Series, base_qty: int, desk_type: str) -> int:
    if base_qty <= 1:
        return base_qty
    v3 = _v3_cfg(desk_type)
    cv_14d = float(row.get("price_cv_14d") or 0.0)
    vol_7d = float(row.get("daily_vol_7d") or 0.0)
    vol_30d = float(row.get("daily_vol_30d") or 0.0)

    scale = 1.0
    if cv_14d > v3.risk_cv_14d_threshold:
        scale *= max(
            v3.risk_cv_min_scale,
            1.0 - (cv_14d - v3.risk_cv_14d_threshold) * v3.risk_cv_14d_slope,
        )
    if vol_30d > 0.0 and vol_7d > 0.0 and (vol_7d / vol_30d) < v3.risk_vol_ratio_floor:
        scale *= v3.risk_vol_drop_scale
    if desk_type == "evergreen" and cv_14d > v3.evergreen_cv_14d_threshold:
        scale *= v3.evergreen_cv_drop_scale

    return max(1, int(math.floor(base_qty * scale)))


def passes_tactical_loss_guard(row: pd.Series) -> bool:
    v3 = _v3_cfg("tactical")
    vwap_7d = float(row.get("price_m_7d") or 0.0)
    vwap_30d = float(row.get("price_m_30d") or 0.0)
    price_cv_14d = float(row.get("price_cv_14d") or 0.0)
    spread_shift = float(row.get("spread_shift_7_30") or 1.0)

    if vwap_7d > 0.0 and vwap_30d > 0.0 and (vwap_7d / vwap_30d) < v3.loss_guard_crash_ratio_7_30:
        return False
    return price_cv_14d <= v3.loss_guard_max_cv_14d and spread_shift <= v3.loss_guard_max_spread_shift


def passes_desk_swing_and_spread(row: pd.Series, desk_type: str) -> bool:
    v3 = _v3_cfg(desk_type)
    spread_7d = float(row.get("hl_spread_7d_pct") or 0.0)
    spread_shift = float(row.get("spread_shift_7_30") or 1.0)
    cv_14d = float(row.get("price_cv_14d") or 0.0)
    cv_30d = float(row.get("price_cv_30d") or 0.0)
    reversals_30d = int(row.get("reversals_30d") or 0)

    if spread_7d < v3.swing_min_spread_7d_pct:
        return False
    if spread_shift < v3.swing_min_spread_shift or spread_shift > v3.swing_max_spread_shift:
        return False
    if v3.swing_max_cv_14d is not None and cv_14d > v3.swing_max_cv_14d:
        return False
    if v3.swing_max_cv_30d is not None and cv_30d > v3.swing_max_cv_30d:
        return False
    return reversals_30d >= v3.swing_min_reversals_30d


def resolve_tempered_target_sell(
    vwap_30d: float,
    vwap_7d: float,
    lowest_ask: float | None = None,
    faded_7d_ratio: float | None = None,
    max_ask_overshoot: float | None = None,
    blend_weight_7d: float | None = None,
    desk_type: str = "tactical",
) -> float:
    v3 = _v3_cfg(desk_type)
    faded_ratio = v3.tempered_faded_7d_ratio if faded_7d_ratio is None else faded_7d_ratio
    ask_overshoot = v3.tempered_max_ask_overshoot if max_ask_overshoot is None else max_ask_overshoot
    w_7d = v3.tempered_7d_blend_weight if blend_weight_7d is None else blend_weight_7d
    w_7d = max(0.0, min(1.0, float(w_7d)))

    sell = float(vwap_30d or 0.0)
    recent_7d = float(vwap_7d or 0.0)
    ask = float(lowest_ask or 0.0)

    if sell > 0 and recent_7d > 0 and recent_7d <= sell * faded_ratio:
        sell = (w_7d * recent_7d) + ((1.0 - w_7d) * sell)
    elif sell <= 0 and recent_7d > 0:
        sell = recent_7d

    if sell > 0 and ask > 0 and sell > ask * ask_overshoot:
        sell = ask * ask_overshoot

    return sell


def calc_capturable_qty(row: pd.Series, desk_type: str) -> int:
    v3 = _v3_cfg(desk_type)
    daily_vol_30d = float(row.get("daily_vol_30d") or 0.0)
    daily_vol_7d = float(row.get("daily_vol_7d") or 0.0)
    bid_share = float(row.get("bid_share_30d") or 0.5)

    side_factor = max(
        v3.capturable_side_min,
        min(v3.capturable_side_max, v3.capturable_side_offset + bid_share),
    )
    effective_vol = daily_vol_30d
    if desk_type in {"tactical", "evergreen"} and not math.isnan(daily_vol_7d) and daily_vol_7d > 0.0:
        effective_vol = min(daily_vol_30d, max(daily_vol_7d, daily_vol_30d * v3.capturable_7d_floor_ratio))

    return max(1, int(math.floor(effective_vol * v3.capturable_vol_factor * side_factor)))


def detect_volume_spike_7d(
    row: pd.Series,
    spike_threshold: float | None = None,
    desk_type: str = "tactical",
) -> tuple[float, bool]:
    threshold = _v3_cfg(desk_type).spike_ratio_threshold if spike_threshold is None else spike_threshold
    vol_7d = float(row.get("daily_vol_7d") or 0.0)
    vol_30d = float(row.get("daily_vol_30d") or 0.0)
    if math.isnan(vol_7d) or math.isnan(vol_30d) or vol_30d <= 0.0:
        return 1.0, False
    spike_ratio = vol_7d / vol_30d
    return round(spike_ratio, 3), spike_ratio >= threshold


def detect_volume_drop_7d(
    row: pd.Series,
    drop_threshold: float | None = None,
    desk_type: str = "tactical",
) -> tuple[float, bool]:
    threshold = _v3_cfg(desk_type).volume_drop_threshold if drop_threshold is None else drop_threshold
    spike_ratio, _ = detect_volume_spike_7d(row, desk_type=desk_type)
    vol_30d = float(row.get("daily_vol_30d") or 0.0)
    if math.isnan(vol_30d) or vol_30d <= 0.0:
        return spike_ratio, False
    return spike_ratio, spike_ratio <= threshold


def is_volume_driven_low(
    row: pd.Series,
    spike_threshold: float | None = None,
    max_price_ratio_7_30: float | None = None,
    desk_type: str = "tactical",
) -> bool:
    v3 = _v3_cfg(desk_type)
    price_cap = (
        v3.volume_low_max_price_ratio_7_30
        if max_price_ratio_7_30 is None
        else max_price_ratio_7_30
    )
    _, is_spike = detect_volume_spike_7d(
        row,
        spike_threshold=spike_threshold,
        desk_type=desk_type,
    )
    if not is_spike:
        return False
    return price_ratio_7d_vs_30d(row) <= price_cap


def has_min_active_days(row: pd.Series, min_days: int) -> bool:
    return float(row.get("active_days_30d") or 0) >= min_days


def has_min_spread_vol(row: pd.Series, min_score: float) -> bool:
    spread_pct = float(row.get("avg_spread_30d") or 0)
    daily_vol = float(row.get("daily_vol_30d") or 0)
    if spread_pct <= 0 or daily_vol <= 0:
        return False
    return (spread_pct * daily_vol) >= min_score


def passes_desk_basic_checks(row: pd.Series, desk_type: str) -> bool:
    v3 = _v3_cfg(desk_type)
    if not has_min_active_days(row, v3.min_active_days_30d):
        return False
    if v3.min_spread_vol_score > 0:
        return has_min_spread_vol(row, v3.min_spread_vol_score)
    return float(row.get("daily_vol_30d") or 0) > 0


def price_ratio_7d_vs_30d(row: pd.Series) -> float:
    p_30d = float(row.get("price_m_30d") or 0)
    p_7d = float(row.get("price_m_7d") or 0)
    if p_30d <= 0 or p_7d <= 0:
        return 1.0
    return p_7d / p_30d


def price_ratio_30d_vs_180d(row: pd.Series) -> float:
    p_180d = float(row.get("price_m_180d") or 0)
    p_30d = float(row.get("price_m_30d") or 0)
    if p_180d <= 0 or p_30d <= 0:
        return 1.0
    return p_30d / p_180d


def passes_desk_price_trend(row: pd.Series, desk_type: str) -> bool:
    v3 = _v3_cfg(desk_type)
    r_7_30 = price_ratio_7d_vs_30d(row)
    r_30_180 = price_ratio_30d_vs_180d(row)
    if r_7_30 < v3.price_ratio_7_30_min:
        return False
    if v3.price_ratio_7_30_max is not None and r_7_30 > v3.price_ratio_7_30_max:
        return False
    if v3.price_ratio_30_180_max is not None and r_30_180 > v3.price_ratio_30_180_max:
        return False
    return True


def dip_room_above_p20(row: pd.Series) -> float:
    p_30d = float(row.get("price_m_30d") or 0)
    p20 = float(row.get("p20_low_m_30d") or 0)
    if p_30d <= 0 or p20 <= 0:
        return 0.0
    return (p_30d - p20) / p20


def passes_desk_range_position(row: pd.Series, desk_type: str) -> bool:
    return dip_room_above_p20(row) <= _v3_cfg(desk_type).max_dip_room_p20


def passes_desk_flow_pressure(row: pd.Series, desk_type: str) -> bool:
    v3 = _v3_cfg(desk_type)
    dump_freq = float(row.get("dump_freq_pct") or 0)
    bid_share = float(row.get("bid_share_30d") or 0)
    if bid_share < v3.min_flow_bid_share_30d:
        return False
    if v3.min_flow_dump_freq_pct is not None and dump_freq < v3.min_flow_dump_freq_pct:
        return False
    if v3.max_flow_dump_freq_pct is not None and dump_freq > v3.max_flow_dump_freq_pct:
        return False
    return True


def passes_desk_liquidity_history(row: pd.Series, desk_type: str) -> bool:
    v3 = _v3_cfg(desk_type)
    turnover_m = float(row.get("daily_turnover_m") or 0)
    history_days = float(row.get("total_history_days") or 0)
    return turnover_m >= v3.min_liquidity_turnover_m and history_days >= v3.min_liquidity_history_days


def passes_desk_recent_flow(
    row: pd.Series,
    desk_type: str,
    min_ratio: float | None = None,
) -> bool:
    threshold = _v3_cfg(desk_type).recent_flow_min_ratio if min_ratio is None else min_ratio
    _, is_fading = detect_volume_drop_7d(
        row,
        drop_threshold=threshold,
        desk_type=desk_type,
    )
    return not is_fading if desk_type == "tactical" else True


def _passes_all_desk_fundamental_checks(row: pd.Series, desk_type: str) -> bool:
    return (
        passes_desk_basic_checks(row, desk_type)
        and passes_desk_swing_and_spread(row, desk_type)
        and passes_desk_liquidity_history(row, desk_type)
        and passes_desk_price_trend(row, desk_type)
        and passes_desk_range_position(row, desk_type)
        and passes_desk_flow_pressure(row, desk_type)
        and passes_desk_recent_flow(row, desk_type)
        and (desk_type != "hold" or str(row.get("supply_class") or "").upper() == "FARMED_RNG")
        and (desk_type != "tactical" or passes_tactical_loss_guard(row))
    )


def _print_esi_book_audit(
    desk_name: str,
    ledger_rows: list[dict],
    daily_vol_map: dict[int, float] | None = None,
) -> None:
    if not ledger_rows:
        return
    summaries = inspect_ledger_books(ledger_rows, daily_vol_map=daily_vol_map)
    print(f"\n  [ESI Book Audit - {desk_name.upper()}]")
    for s in summaries:
        spread_str = f"{s['live_spread_pct']:.1f}%" if s["live_spread_pct"] is not None else "n/a"
        lowball_tag = " [THIN LOWBALL]" if s["thin_lowball"] else ""
        print(
            f"    {s['type_id']:>7}  {str(s['name'])[:26]:<26}  "
            f"TopBuy={s['top_buy']:>12,.2f}  LowestAsk={s['lowest_ask']:>12,.2f}  "
            f"Spread={spread_str:>6}  AskDays={s['ask_days']:>5.2f}d{lowball_tag}"
        )


def _print_desk_ledger(
    desk_name: str,
    ledger_rows: list[dict],
    deployed_cap: float,
    budget: float,
    *,
    check_esi_books: bool = False,
    daily_vol_map: dict[int, float] | None = None,
) -> None:
    print(
        f"\n--- {desk_name.upper()} LEDGER "
        f"({len(ledger_rows)} items | {deployed_cap / 1e9:.2f}B / {budget / 1e9:.2f}B ISK) ---"
    )
    if not ledger_rows:
        print("  (no items allocated)")
        return

    header = (
        f"{'TypeID':>8}  {'Item Name':<32}  {'Qty':>7}  "
        f"{'Buy':>12}  {'Sell':>12}  {'Margin%':>7}  "
        f"{'Spike':>6}  {'Capital(M)':>11}  {'Profit(M)':>10}  {'Supply'}"
    )
    print(header)
    print("-" * len(header))
    for item in ledger_rows:
        name = str(item["name"])
        if len(name) > 32:
            name = name[:29] + "..."
        print(
            f"{item['type_id']:>8}  {name:<32}  {item['qty']:>7}  "
            f"{item['target_buy']:>12,.2f}  {item['target_sell']:>12,.2f}  "
            f"{item['net_margin']:>6.2f}%  {item['spike_ratio']:>5.2f}x  "
            f"{item['capital'] / 1e6:>10.2f}M  {item['profit'] / 1e6:>9.2f}M  "
            f"{item['supply_class']}"
        )

    if check_esi_books:
        _print_esi_book_audit(desk_name, ledger_rows, daily_vol_map=daily_vol_map)


def compute_hold_dip_ranking(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    p30 = pd.to_numeric(out.get("price_m_30d"), errors="coerce")
    p180 = pd.to_numeric(out.get("price_m_180d"), errors="coerce").replace(0, float("nan"))
    p20 = pd.to_numeric(out.get("p20_low_m_30d"), errors="coerce")

    ratio_180 = (p30 / p180).replace([float("inf"), float("-inf")], float("nan"))
    discount_pct = (1.0 - ratio_180).clip(lower=-0.5, upper=0.9)

    if len(ratio_180.dropna()) >= 2:
        dip_pctile = 1.0 - ratio_180.rank(pct=True, method="average")
    else:
        dip_pctile = pd.Series(0.5, index=out.index)

    mean_r = ratio_180.mean()
    std_r = ratio_180.std(ddof=0)
    if pd.notna(std_r) and std_r > 1e-9:
        dip_z = ((mean_r - ratio_180) / std_r).clip(-3.0, 3.0)
    else:
        dip_z = pd.Series(0.0, index=out.index)

    floor_cushion = ((p30 - p20) / p30.replace(0, float("nan"))).fillna(0.0).clip(-0.5, 0.5)

    out["hold_dip_pctile"] = dip_pctile.fillna(0.5)
    out["hold_dip_z"] = dip_z.fillna(0.0)
    out["hold_dip_score"] = (
        (0.55 * out["hold_dip_pctile"])
        + (0.35 * ((out["hold_dip_z"] + 3.0) / 6.0))
        + (0.10 * (0.5 - floor_cushion).clip(0.0, 1.0))
        + (discount_pct.fillna(0.0).clip(0.0, 0.5) * 0.25)
    )
    return out


def _v3_score_candidates(
    candidates: pd.DataFrame,
    desk_type: str,
    cfg: Any,
    scfg: Any,
    swing_amp_30d: pd.Series,
    scale_factor: float,
) -> pd.DataFrame:
    scored = candidates.copy()
    max_cap_m = (cfg.max_line_cap * scale_factor) / 1e6
    deployable_m = (scored["daily_turnover_m"] * cfg.vol_pct).clip(upper=max_cap_m)
    net_spread = (scored["avg_spread_30d"] - scfg.edge_baseline_pct).clip(lower=0.0)
    cand_swing_edge = (swing_amp_30d.loc[scored.index] - scfg.edge_baseline_pct).clip(lower=0.0)
    effective_edge = net_spread.combine(cand_swing_edge, max).clip(upper=scfg.max_effective_edge_pct)
    spread_shift = scored.get("spread_shift_7_30", pd.Series(1.0, index=scored.index)).fillna(1.0).clip(0.5, 2.0)
    cv_30d = scored.get("price_cv_30d", pd.Series(0.0, index=scored.index)).fillna(0.0).clip(0.0, 1.0)
    reversals = scored.get("reversals_30d", pd.Series(0.0, index=scored.index)).fillna(0.0).clip(0.0, 20.0)

    if desk_type == "hold":
        raw_upside = (
            ((scored["price_m_180d"] * scfg.hold_target_vwap180_mult) - scored["price_m_30d"])
            / scored["price_m_30d"]
            * 100.0
        )
        inelastic_bonus = 1.0 + (1.0 - scored["supply_elasticity"])
        rebound_mult = 1.0 + (reversals * 0.03)
        base_upside = (
            raw_upside
            * inelastic_bonus
            * rebound_mult
            * (1.0 + scored["daily_turnover_m"].clip(lower=0.0).map(math.log1p))
        )
        ranked = compute_hold_dip_ranking(scored)
        dip_mult = (0.80 + 0.50 * ranked["hold_dip_score"]).clip(0.80, 1.30)
        scored["hold_dip_pctile"] = ranked["hold_dip_pctile"]
        scored["hold_dip_z"] = ranked["hold_dip_z"]
        scored["hold_dip_score"] = ranked["hold_dip_score"]
        scored["upside_pct"] = base_upside * dip_mult
    elif desk_type == "tactical":
        spread_mult = (0.85 + 0.15 * spread_shift).clip(0.75, 1.25)
        scored["swing_score"] = (
            scored["dump_freq_pct"]
            * effective_edge
            * spread_mult
            * (1.0 + (deployable_m.clip(lower=0.0) * (effective_edge / 100.0)).map(math.log1p))
        )
    else:
        elast_w = scfg.profit_velocity_elasticity_weight
        stability_mult = (1.10 - 0.5 * cv_30d).clip(0.75, 1.10)
        scored["profit_velocity"] = (
            deployable_m
            * net_spread
            * stability_mult
            * ((1.0 - elast_w) + elast_w * scored["supply_elasticity"])
        )

    return scored.sort_values(by=cfg.sort_col, ascending=False)


def _v3_select_candidates(
    df: pd.DataFrame,
    desk: Desk,
    scale_factor: float = 1.0,
) -> pd.DataFrame:
    desk_type = desk.desk_type
    cfg = Desk.get_desk_profile(desk_type)
    scfg = cfg.selection
    s_class = df["supply_class"]

    p20_safe = df["p20_low_m_30d"].fillna(df["price_m_30d"]).replace(0, float("nan"))
    swing_amp_30d = (((df["price_m_30d"] - p20_safe) / p20_safe) * 100.0).fillna(0.0)

    desk_mask = df[cfg.price_col].between(cfg.min_price_m, cfg.max_price_m)
    if cfg.excluded_categories and "category_name" in df.columns:
        desk_mask &= ~df["category_name"].isin(cfg.excluded_categories)

    if desk_type == "evergreen":
        desk_mask &= (
            (s_class == "MANUFACTURED")
            | (df["daily_turnover_m"] >= scfg.turnover_archetype_floor_m)
        )
    elif desk_type == "tactical":
        desk_mask &= (
            s_class.isin(["LP_FACTION", "FARMED_RNG"])
            | (df["dump_freq_pct"] >= scfg.non_archetype_min_dump_freq_pct)
        )
    else:
        ratio_cap = cfg.max_vwap_ratio_180d if cfg.max_vwap_ratio_180d is not None else 0.90
        inelastic_hold = (df["price_m_30d"] <= (df["price_m_180d"] * ratio_cap)) & s_class.isin(
            ["FARMED_RNG", "LP_FACTION"]
        )
        deep_mfg_hold = (
            df["price_m_30d"]
            <= (
                df["price_m_180d"]
                * min(scfg.hold_deep_mfg_ratio_cap, ratio_cap - scfg.hold_deep_mfg_ratio_offset)
            )
        ) & (s_class == "MANUFACTURED")
        desk_mask &= inelastic_hold | deep_mfg_hold

    base_pool = df[desk_mask]
    fundamental_mask = base_pool.apply(
        lambda row: _passes_all_desk_fundamental_checks(row, desk_type),
        axis=1,
    )

    candidates = base_pool[fundamental_mask].copy()
    candidates["passes_desk"] = True

    if candidates.empty:
        return candidates

    return _v3_score_candidates(
        candidates=candidates,
        desk_type=desk_type,
        cfg=cfg,
        scfg=scfg,
        swing_amp_30d=swing_amp_30d,
        scale_factor=scale_factor,
    )


def get_desk_candidate_counts(
    df_enriched: pd.DataFrame,
    target_desks: list[str] | None = None,
    scale_factor: float = 1.0,
) -> dict[str, int]:
    desks = target_desks or ["hold", "tactical", "evergreen"]
    counts: dict[str, int] = {}
    for desk_name in desks:
        desk = Desk(desk_type=desk_name)
        cands = _v3_select_candidates(df_enriched, desk, scale_factor=scale_factor)
        counts[desk_name] = len(cands)

    print("Candidate counts:", ", ".join(f"{k}={v}" for k, v in counts.items()))
    return counts


def _tactical_buy_floor(
    row: pd.Series,
    anchor_price: float,
    cfg: DeskProfile | None = None,
) -> float:
    profile = cfg or Desk.get_desk_profile("tactical")
    v3 = profile.v3
    min_low_14d = float(row.get("min_low_m_14d") or 0.0) * 1e6
    ratio_floor = anchor_price * float(v3.p20_min_ratio)
    if min_low_14d > 0.0:
        return max(min_low_14d, ratio_floor)
    return ratio_floor


def _v3_price_candidate(
    row: pd.Series,
    desk: Desk,
    lowest_ask: float | None = None,
    profile: DeskProfile | None = None,
) -> dict | None:
    cfg = profile or Desk.get_desk_profile(desk.desk_type)
    v3 = cfg.v3

    vwap_30d = float(row.get("price_m_30d") or 0.0) * 1e6
    vwap_7d = float(row.get("price_m_7d") or 0.0) * 1e6
    p20_low = float(row.get("p20_low_m_30d") or 0.0) * 1e6

    if vwap_30d <= 0 and vwap_7d <= 0:
        return None

    row_ask = lowest_ask
    if row_ask is None:
        raw_ask = row.get("lowest_ask")
        if raw_ask is not None and float(raw_ask) > 0:
            row_ask = float(raw_ask)

    if desk.desk_type == "tactical":
        base_7d = vwap_7d if vwap_7d > 0 else vwap_30d
        p20_floor = _tactical_buy_floor(row, base_7d, cfg=cfg)

        if is_volume_driven_low(row, desk_type="tactical") and vwap_7d > 0:
            target_sell = vwap_7d
            buy_cap = vwap_7d * float(v3.dump_buy_discount_ratio)
        else:
            target_sell = resolve_tempered_target_sell(
                vwap_30d=base_7d,
                vwap_7d=vwap_7d,
                lowest_ask=row_ask,
                desk_type="tactical",
            )
            buy_cap = base_7d * float(v3.buy_discount_ratio)

        if p20_low > 0.0 and p20_low >= p20_floor:
            target_buy = min(p20_low, buy_cap)
        else:
            target_buy = buy_cap

    elif desk.desk_type == "hold":
        anchor_buy = vwap_7d if vwap_7d > 0 else vwap_30d
        target_buy = (
            min(p20_low, anchor_buy * v3.hold_buy_p20_ratio)
            if p20_low > 0
            else (anchor_buy * v3.hold_buy_fallback_ratio)
        )
        target_sell = resolve_tempered_target_sell(
            vwap_30d=vwap_30d,
            vwap_7d=vwap_7d,
            lowest_ask=row_ask,
            desk_type="hold",
        )
    else:
        anchor_buy = vwap_7d if vwap_7d > 0 else vwap_30d
        target_buy = (
            min(p20_low, anchor_buy * v3.evergreen_buy_p20_ratio)
            if p20_low > 0
            else (anchor_buy * v3.evergreen_buy_fallback_ratio)
        )
        target_sell = resolve_tempered_target_sell(
            vwap_30d=vwap_30d,
            vwap_7d=vwap_7d,
            lowest_ask=row_ask,
            faded_7d_ratio=v3.evergreen_faded_7d_ratio,
            max_ask_overshoot=v3.evergreen_max_ask_overshoot,
            desk_type="evergreen",
        )

    if target_buy <= 0 or target_sell <= target_buy:
        return None
    if vwap_30d > 0 and vwap_7d > 0 and (vwap_7d / vwap_30d) > v3.spike_fade_ratio_7_30:
        target_buy *= v3.spike_fade_buy_mult
    cost_unit = calc_unit_cost(target_buy)
    proceeds_unit = calc_net_proceeds(target_sell)
    net_profit_unit = proceeds_unit - cost_unit
    net_margin = calc_projected_margin(target_buy, target_sell)

    return {
        "target_buy": target_buy,
        "target_sell": target_sell,
        "cost_unit": cost_unit,
        "net_profit_unit": net_profit_unit,
        "net_margin": net_margin,
    }


def _v3_size_line_with_reason(
    row: pd.Series,
    pricing: dict,
    desk: Desk,
    remaining_budget: float,
) -> tuple[dict | None, str | None]:
    cfg = Desk.get_desk_profile(desk.desk_type)
    cost_unit = pricing["cost_unit"]
    net_profit_unit = pricing["net_profit_unit"]
    net_margin = pricing["net_margin"]

    realized_profit_unit = net_profit_unit * cfg.v3.realized_profit_factor
    effective_margin_for_gate = net_margin * cfg.v3.margin_gate_factor

    if net_profit_unit <= 0 or effective_margin_for_gate < float(cfg.min_margin):
        return None, "margin"
    if cost_unit <= 0 or cost_unit > float(cfg.max_line_cap):
        return None, "unit_cap"

    capturable_qty = calc_capturable_qty(row, desk.desk_type)
    if capturable_qty <= 0:
        return None, "flow"

    max_cap_qty = max(1, int(float(cfg.max_line_cap) / cost_unit))
    qty = min(capturable_qty, max_cap_qty)
    qty = _v3_risk_scaled_qty(row, qty, desk.desk_type)

    capital_line = cost_unit * qty
    if capital_line < float(cfg.min_line_cap):
        return None, "min_cap"

    if capital_line > remaining_budget:
        qty = int(remaining_budget / cost_unit)
        capital_line = cost_unit * qty
        if qty < 1 or capital_line < float(cfg.min_line_cap):
            return None, "budget"

    return {
        "qty": qty,
        "capital": capital_line,
        "profit": realized_profit_unit * qty,
    }, None


def _v3_allocate_desk_rows(
    candidates: pd.DataFrame,
    desk: Desk,
    budget: float,
    *,
    check_esi_books: bool = False,
    as_of_date: datetime.date | str | None = None,
    persist_ledgers: bool = True,
    quiet: bool = False,
    return_ledgers: bool = False,
) -> tuple[float, list[int]] | tuple[float, list[int], list[dict]]:
    ledger_rows: list[dict] = []
    allocated_cap = 0.0
    new_claimed_ids: list[int] = []

    skipped_price = 0
    skipped_margin = 0
    skipped_unit_cap = 0
    skipped_flow = 0
    skipped_min_cap = 0
    skipped_budget = 0

    for _, row in candidates.iterrows():
        remaining_budget = budget - allocated_cap
        if remaining_budget <= 0:
            break

        tid = int(row["type_id"])
        pricing = _v3_price_candidate(row, desk)
        if pricing is None:
            skipped_price += 1
            continue

        sizing, skip_reason = _v3_size_line_with_reason(row, pricing, desk, remaining_budget)
        if sizing is None:
            if skip_reason == "margin":
                skipped_margin += 1
            elif skip_reason == "unit_cap":
                skipped_unit_cap += 1
            elif skip_reason == "flow":
                skipped_flow += 1
            elif skip_reason == "min_cap":
                skipped_min_cap += 1
            elif skip_reason == "budget":
                skipped_budget += 1
            continue

        spike_ratio, _ = detect_volume_spike_7d(row, desk_type=desk.desk_type)
        allocated_cap += sizing["capital"]
        new_claimed_ids.append(tid)
        entry = {
            "type_id": tid,
            "name": row["item_name"],
            "qty": sizing["qty"],
            "dump_freq": round(float(row.get("dump_freq_pct") or 0.0), 1),
            "spike_ratio": spike_ratio,
            "target_buy": round(pricing["target_buy"], 2),
            "target_sell": round(pricing["target_sell"], 2),
            "net_margin": round(pricing["net_margin"], 2),
            "capital": round(sizing["capital"], 2),
            "profit": round(sizing["profit"], 2),
            "supply_class": str(row.get("supply_class") or "UNKNOWN"),
        }
        if as_of_date is not None:
            entry["as_of_date"] = as_of_date
        ledger_rows.append(entry)

        if allocated_cap >= (budget * BUDGET_FILL_STOP_RATIO):
            break

    daily_vol_map = (
        dict(zip(candidates["type_id"].astype(int), candidates["daily_vol_30d"].fillna(10.0)))
        if check_esi_books and not candidates.empty and "daily_vol_30d" in candidates.columns
        else None
    )
    if not quiet:
        _print_desk_ledger(
            desk.desk_type,
            ledger_rows,
            allocated_cap,
            budget,
            check_esi_books=check_esi_books and as_of_date is None,
            daily_vol_map=daily_vol_map,
        )
        print(
            f"[{desk.desk_type}] candidates={len(candidates)} "
            f"allocated={allocated_cap / 1e9:.2f}B / target={budget / 1e9:.2f}B "
            f"(skip price={skipped_price}, margin={skipped_margin}, "
            f"unit_cap={skipped_unit_cap}, flow={skipped_flow}, "
            f"min_cap={skipped_min_cap}, budget={skipped_budget})"
        )
    if persist_ledgers:
        desk.persist_ledger(
            ledger_rows=ledger_rows,
            allocated_cap=allocated_cap,
            budget=budget,
            snapshot_time=as_of_date,
        )
    if return_ledgers:
        return allocated_cap, new_claimed_ids, ledger_rows
    return allocated_cap, new_claimed_ids


def _v3_generate_desk_ledger(
    df: pd.DataFrame,
    budget: float,
    claimed_ids: set[int],
    scale_factor: float,
    desk: Desk,
    *,
    check_esi_books: bool = False,
    as_of_date: datetime.date | str | None = None,
    persist_ledgers: bool = True,
    quiet: bool = False,
    return_ledgers: bool = False,
) -> tuple[list[int], float] | tuple[list[int], float, list[dict]]:
    candidates = _v3_select_candidates(df, desk, scale_factor)
    if claimed_ids and "type_id" in candidates.columns:
        candidates = candidates[~candidates["type_id"].astype(int).isin(claimed_ids)]
    allocated = _v3_allocate_desk_rows(
        candidates=candidates,
        desk=desk,
        budget=budget,
        check_esi_books=check_esi_books,
        as_of_date=as_of_date,
        persist_ledgers=persist_ledgers,
        quiet=quiet,
        return_ledgers=return_ledgers,
    )
    if return_ledgers:
        allocated_cap, new_claimed_ids, ledger_rows = allocated
        return new_claimed_ids, allocated_cap, ledger_rows
    allocated_cap, new_claimed_ids = allocated
    return new_claimed_ids, allocated_cap


def v3_run_pipeline(
    df_enriched: pd.DataFrame,
    total_budget: float,
    market_telemetry: dict | None,
    target_desks: list[str],
    *,
    check_esi_books: bool = False,
    as_of_date: datetime.date | str | None = None,
    persist_ledgers: bool = True,
    quiet: bool = False,
    return_ledgers: bool = False,
) -> dict[str, tuple[list[int], float]] | dict[str, tuple[list[int], float, list[dict]]]:
    """
    Executes the multi-desk waterfall in priority order (hold -> tactical -> evergreen).
    Defaults to live/latest mode (`as_of_date=None`); pass `as_of_date` for
    historical point-in-time runs without live ESI book checks.
    """
    _ = market_telemetry
    claimed_ids: set[int] = set()
    outcomes: dict[str, tuple[list[int], float]] = {}
    carryover = 0.0
    scale_factor = max(1.0, min(2.5, total_budget / 50.0e9))

    if not quiet:
        mode_label = f"as_of={as_of_date}" if as_of_date else "mode=LIVE"
        base_summary = " | ".join(
            f"{d.capitalize()} {(total_budget * Desk(desk_type=d).ratio) / 1e9:.2f}B"
            for d in target_desks
        )
        print(f"\n=== Running Dynamic Multi-Desk Waterfall ({total_budget / 1e9:.2f}B ISK | {mode_label}) ===")
        print(f"[*] Base Allocation Targets: {base_summary}")

    for d in target_desks:
        desk = Desk(desk_type=d)
        target_budget = (total_budget * desk.ratio) + carryover
        result = _v3_generate_desk_ledger(
            df_enriched,
            target_budget,
            claimed_ids,
            scale_factor,
            desk=desk,
            check_esi_books=check_esi_books and as_of_date is None,
            as_of_date=as_of_date,
            persist_ledgers=persist_ledgers,
            quiet=quiet,
            return_ledgers=return_ledgers,
        )
        if return_ledgers:
            ids, deployed_cap, ledger_rows = result
            outcomes[d] = (ids, deployed_cap, ledger_rows)
        else:
            ids, deployed_cap = result
            outcomes[d] = (ids, deployed_cap)
        claimed_ids.update(ids)
        carryover = max(0.0, target_budget - deployed_cap)

    if not quiet:
        total_deployed = sum(outcome[1] for outcome in outcomes.values())
        counts_summary = ", ".join(f"{len(outcomes[d][0])} {d.capitalize()}" for d in target_desks)
        print(f"\n=== Waterfall Complete: {counts_summary} ===")
        print(
            f"[+] Total Portfolio Deployed: {total_deployed / 1e9:.2f}B / {total_budget / 1e9:.2f}B ISK "
            f"({(total_deployed / total_budget) * 100:.1f}%)"
        )
    return outcomes


def build_swing_stability_query(
    qcfg: Any = UNIVERSE_QUERY_CONFIG,
    as_of_date: datetime.date | str | None = None,
) -> str:
    """
    Computes daily high-low spread consistency, recent spread shifts, and price
    swing/cyclicality metrics from `forge_market_history` up to `as_of_date`
    (or the latest available date when `as_of_date` is None).
    """
    lookback_days = max(int(qcfg.history_lookback_days), 60)
    ref_cte = (
        f"SELECT CAST('{as_of_date}' AS DATE) AS max_dt"
        if as_of_date
        else "SELECT MAX(date) AS max_dt FROM forge_market_history WHERE volume > 0"
    )
    return f"""
    WITH max_ref AS (
        {ref_cte}
    ),
    daily_series AS (
        SELECT
            h.type_id,
            h.date,
            r.max_dt,
            h.lowest,
            h.highest,
            h.average,
            h.volume,
            (h.highest - h.lowest) / NULLIF(h.average, 0) AS daily_spread,
            h.average - LAG(h.average) OVER (
                PARTITION BY h.type_id ORDER BY h.date
            ) AS d_avg
        FROM forge_market_history h
        CROSS JOIN max_ref r
        WHERE h.volume > 0
          AND h.average > 0
          AND h.date <= r.max_dt
          AND h.date >= r.max_dt - INTERVAL {lookback_days} DAY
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
    )
    SELECT
        type_id,
        AVG(daily_spread) FILTER (
            WHERE date >= max_dt - INTERVAL {qcfg.short_lookback_days} DAY
        ) * 100.0 AS hl_spread_7d_pct,
        AVG(daily_spread) FILTER (
            WHERE date >= max_dt - INTERVAL {qcfg.medium_lookback_days} DAY
        ) * 100.0 AS hl_spread_30d_pct,
        STDDEV_SAMP(daily_spread) FILTER (
            WHERE date >= max_dt - INTERVAL {qcfg.medium_lookback_days} DAY
        ) * 100.0 AS hl_spread_std_30d_pct,
        AVG(daily_spread) FILTER (
            WHERE date >= max_dt - INTERVAL {qcfg.short_lookback_days} DAY
        ) / NULLIF(
            AVG(daily_spread) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.medium_lookback_days} DAY
            ),
            0
        ) AS spread_shift_7_30,
        (
            AVG(daily_spread) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.short_lookback_days} DAY
            )
            - AVG(daily_spread) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.short_lookback_days * 2} DAY
                  AND date < max_dt - INTERVAL {qcfg.short_lookback_days} DAY
            )
        ) * 100.0 AS spread_delta_wow_pct,
        (
            STDDEV_SAMP(average) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.floor_lookback_days} DAY
            )
        ) / NULLIF(
            AVG(average) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.floor_lookback_days} DAY
            ),
            0
        ) AS price_cv_14d,
        (
            STDDEV_SAMP(average) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.medium_lookback_days} DAY
            )
        ) / NULLIF(
            AVG(average) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.medium_lookback_days} DAY
            ),
            0
        ) AS price_cv_30d,
        COALESCE(
            SUM(reversal_flag) FILTER (
                WHERE date >= max_dt - INTERVAL {qcfg.medium_lookback_days} DAY
            ),
            0
        ) AS reversals_30d
    FROM daily_flips
    GROUP BY type_id
    """


def _merge_universe_analytics(
    base_df: pd.DataFrame,
    swing_df: pd.DataFrame,
) -> pd.DataFrame:
    df = base_df.copy()
    if df.empty or swing_df is None or swing_df.empty:
        return df

    df["type_id"] = df["type_id"].astype("int64")
    right = swing_df.copy()
    right["type_id"] = right["type_id"].astype("int64")

    overlap = [c for c in right.columns if c in df.columns and c != "type_id"]
    if overlap:
        right = right.drop(columns=overlap)

    merged = df.merge(right, on="type_id", how="left")

    zero_cols = [
        "hl_spread_7d_pct",
        "hl_spread_30d_pct",
        "hl_spread_std_30d_pct",
        "spread_delta_wow_pct",
        "price_cv_14d",
        "price_cv_30d",
        "reversals_30d",
    ]
    for col in zero_cols:
        if col in merged.columns:
            merged[col] = merged[col].fillna(0.0)

    if "spread_shift_7_30" in merged.columns:
        merged["spread_shift_7_30"] = merged["spread_shift_7_30"].fillna(1.0)

    if "reversals_30d" in merged.columns:
        merged["reversals_30d"] = merged["reversals_30d"].astype("int64")

    return merged


def v3_load_market_universe(
    qcfg: Any = UNIVERSE_QUERY_CONFIG,
    *,
    as_of_date: datetime.date | str | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
    sde_meta_df: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Loads the candidate market universe DataFrame from analytics + SDE."""
    base_sql = build_market_universe_query(
        qcfg,
        as_of_date=as_of_date,
        include_sde=(sde_meta_df is None),
    )
    swing_sql = build_swing_stability_query(qcfg, as_of_date=as_of_date)

    if con is not None:
        base_df = con.execute(base_sql).df()
        swing_df = con.execute(swing_sql).df()
    else:
        base_df = query_analytics_df(base_sql, read_only=True, attach_sde=(sde_meta_df is None))
        swing_df = query_analytics_df(swing_sql, read_only=True, attach_sde=False)

    if sde_meta_df is not None:
        if base_df.empty or sde_meta_df.empty:
            return pd.DataFrame()
        base_df = base_df.merge(sde_meta_df, on="type_id", how="inner")

    return _merge_universe_analytics(base_df, swing_df)