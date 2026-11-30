import math
import pandas as pd

from services.accounting import (
    calc_net_proceeds,
    calc_projected_margin,
    calc_unit_cost,
)
from services.desk import (
    Desk,
    IncumbentState,
)
from services.desk_config import BUDGET_FILL_STOP_RATIO


def _print_desk_ledger(
    desk_name: str,
    ledger_rows: list[dict],
    deployed_cap: float,
    budget: float,
) -> None:
    print(f"\n--- {desk_name.upper()} LEDGER ({len(ledger_rows)} items | {deployed_cap/1e9:.2f}B / {budget/1e9:.2f}B ISK) ---")
    if not ledger_rows:
        print("  (no items allocated)")
        return

    header = (
        f"{'TypeID':>8}  {'Item Name':<32}  {'Qty':>7}  "
        f"{'Buy':>12}  {'Sell':>12}  {'Margin%':>7}  "
        f"{'Dump%':>6}  {'Capital(M)':>11}  {'Profit(M)':>10}  {'Supply'}"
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
            f"{item['net_margin']:>6.2f}%  {item['dump_freq']:>5.1f}%  "
            f"{item['capital']/1e6:>10.2f}M  {item['profit']/1e6:>9.2f}M  "
            f"{item['supply_class']}"
        )


def _v3_base_compute_candidate_pricing(
    row: pd.Series,
    desk: Desk,
    p_info: dict,
) -> dict | None:
    """
    Computes target_buy, target_sell, unit economics, and net_margin for a single candidate.
    Returns None if the candidate fails live-book or desk pricing guards.
    """
    desk_type = desk.desk_type
    pcfg = Desk.get_desk_profile(desk_type).pricing
    is_sticky = False  # for now we are just skipping this whole logic around sticky
    incumbents = IncumbentState(
        active_buys=[],
        active_sells=[],
        asset_qtys={},
        significant_assets=[],
        desk_sticky_ids=[],
    )  # Skipping incumbent state logic for now in v3
    tid = int(row["type_id"])
    has_buy = tid in incumbents.active_buys
    has_sell = tid in incumbents.active_sells
    held_qty = int(incumbents.asset_qtys.get(tid, 0))

    vwap_30d = row["price_m_30d"] * 1e6
    vwap_180d = row["price_m_180d"] * 1e6
    vwap_7d = row["price_m_7d"] * 1e6
    p20_low_30d = (row.get("p20_low_m_30d") or row["price_m_30d"] * pcfg.fallback_low_ratio) * 1e6
    dump_freq = float(row["dump_freq_pct"])

    live_ask = p_info.get("lowest_ask")
    live_top_buy = p_info.get("top_buy")

    if not has_buy and not has_sell and held_qty == 0 and p_info and (not live_ask or live_ask <= 0):
        return None

    p_current = live_ask if (live_ask and live_ask > 0) else (vwap_7d if vwap_7d > 0 else vwap_30d)
    drift = abs(p_current - vwap_30d) / vwap_30d if vwap_30d > 0 else 0.0
    stability_score = max(
        pcfg.stability_min,
        min(
            pcfg.stability_max,
            1.0 - (pcfg.stability_drift_weight * drift) - (pcfg.stability_dump_weight * (dump_freq / 100.0)),
        ),
    )

    if has_buy:
        competitive_bid = float(incumbents.active_buys[tid]["price"])
    elif live_top_buy and live_top_buy > 0:
        competitive_bid = live_top_buy + pcfg.tick_increment
    else:
        competitive_bid = min(p20_low_30d, p_current * pcfg.fallback_bid_ratio)

    if desk_type == "hold":
        if (
            not is_sticky
            and live_ask
            and pcfg.max_live_ask_vwap180_ratio is not None
            and live_ask >= (vwap_180d * pcfg.max_live_ask_vwap180_ratio)
        ):
            return None
        t_sell = min(vwap_180d * pcfg.sell_vwap180_mult, vwap_30d * pcfg.sell_vwap30_mult)
        t_buy = competitive_bid
        if not has_buy and live_ask and live_ask > 0:
            t_buy = min(t_buy, live_ask * pcfg.buy_cap_ratio)

    elif desk_type == "tactical":
        stabilized_ask = p_current * (
            pcfg.stabilized_ask_base_weight + pcfg.stabilized_ask_score_weight * stability_score
        )
        baseline_sell = vwap_30d * pcfg.sell_vwap30_mult
        if live_ask and float(live_ask) > 0:
            baseline_sell = min(baseline_sell, float(live_ask) * pcfg.sell_ask_cap_mult)
        t_sell = (pcfg.sell_stabilized_weight * stabilized_ask) + (pcfg.sell_baseline_weight * baseline_sell)
        t_buy = competitive_bid
        if not has_buy and live_ask and live_ask > 0:
            t_buy = min(t_buy, live_ask * pcfg.buy_cap_ratio)

    else:  # evergreen
        stabilized_ask = p_current * (
            pcfg.stabilized_ask_base_weight + pcfg.stabilized_ask_score_weight * stability_score
        )
        baseline_sell = vwap_30d * pcfg.sell_vwap30_mult
        if live_ask and float(live_ask) > 0:
            baseline_sell = min(baseline_sell, float(live_ask) * pcfg.sell_ask_cap_mult)
        blended_sell = (pcfg.sell_stabilized_weight * stabilized_ask) + (pcfg.sell_baseline_weight * baseline_sell)
        t_sell = min(blended_sell, vwap_30d * pcfg.sell_vwap30_cap_mult)
        t_buy = competitive_bid
        if not has_buy:
            ceil_guard = (live_ask * pcfg.buy_cap_ratio) if live_ask else (t_sell * pcfg.buy_cap_ratio)
            t_buy = min(t_buy, ceil_guard)

    if has_sell and float(incumbents.active_sells[tid].get("price", 0.0)) > 0:
        t_sell = max(t_sell, float(incumbents.active_sells[tid]["price"]))
    cost_unit = calc_unit_cost(t_buy)
    proceeds_unit = calc_net_proceeds(t_sell)
    net_profit_unit = proceeds_unit - cost_unit
    net_margin = calc_projected_margin(t_buy, t_sell)
    live_exec_sell = min(t_sell, float(live_ask)) if (desk_type != "hold" and live_ask and float(live_ask) > 0) else t_sell
    live_exec_margin = calc_projected_margin(t_buy, live_exec_sell)

    return {
        "target_buy": t_buy,
        "target_sell": t_sell,
        "cost_unit": cost_unit,
        "net_profit_unit": net_profit_unit,
        "net_margin": net_margin,
        "live_exec_margin": live_exec_margin,
        "dump_freq": dump_freq,
    }


def _v3_price_candidate(
    row: pd.Series,
    desk: Desk,
    p_info: dict,
) -> dict | None:
    """
    V2 pricing uses `effective_clearing_ask` (ignoring thin <0.35d tourist lowballs)
    so transient lowball asks do not depress target exits or distort margins.
    """
    scfg = Desk.get_desk_profile(desk.desk_type).selection
    effective_p_info = dict(p_info or {})
    if effective_p_info.get("is_thin_lowball") and effective_p_info.get("effective_clearing_ask", 0.0) > 0:
        effective_p_info["lowest_ask"] = effective_p_info["effective_clearing_ask"]
    vwap_30d_isk = float(row.get("price_m_30d") or 0.0) * 1e6
    if vwap_30d_isk > 0 and effective_p_info.get("lowest_ask", 0.0) > (vwap_30d_isk * scfg.ask_cap_vwap30_mult):
        effective_p_info["lowest_ask"] = round(vwap_30d_isk * scfg.ask_cap_vwap30_mult, 2)
    return _v3_base_compute_candidate_pricing(row, desk, effective_p_info)

def _v3_size_line_with_reason(
    row: pd.Series,
    pricing: dict,
    desk: Desk,
    passes_desk: bool,
    remaining_budget: float,
) -> tuple[dict | None, str | None]:
    desk_params = Desk.get_desk_profile(desk.desk_type)
    profile = desk.profile
    desk_name = getattr(desk_params, "name", desk.desk_type)
    min_bid_share, max_bid_share = profile.bid_share_bounds

    cost_unit = pricing["cost_unit"]
    net_profit_unit = pricing["net_profit_unit"]
    net_margin = pricing["net_margin"]
    live_exec_margin = float(pricing.get("live_exec_margin", net_margin))
    live_min_margin = float(
        desk_params.live_min_margin
        if desk_params.live_min_margin is not None
        else desk_params.min_margin
    )

    if live_exec_margin < desk_params.min_margin:
        return None, "margin"

    max_line_cap = desk_params.max_line_cap
    min_line_cap = desk_params.min_line_cap
    vol_pct = desk_params.vol_pct

    if cost_unit > max_line_cap:
        return None, "unit_cap"

    raw_bid_share = row.get("bid_share_30d")
    if raw_bid_share is not None and not (isinstance(raw_bid_share, float) and math.isnan(raw_bid_share)):
        bid_share = max(min_bid_share, min(max_bid_share, float(raw_bid_share)))
    else:
        bid_share = 1.0

    effective_bid_vol = row["daily_vol_30d"] * (bid_share if desk_name != "hold" else 1.0)
    raw_qty = max(1, int(effective_bid_vol * vol_pct))
    cap_qty = max(1, int(max_line_cap / cost_unit)) if cost_unit > 0 else 1
    qty = min(raw_qty, cap_qty)

    capital_line = cost_unit * qty
    if capital_line < min_line_cap:
        return None, "min_cap"

    if capital_line > remaining_budget:
        qty = int(remaining_budget / cost_unit) if cost_unit > 0 else 0
        if qty < 1 or (cost_unit * qty) < min_line_cap:
            return None, "budget"
        capital_line = cost_unit * qty

    allow_new_buy = passes_desk and (live_exec_margin >= live_min_margin)
    return {
        "qty": qty,
        "allow_new_buy": allow_new_buy,
        "capital": capital_line,
        "profit": net_profit_unit * qty,
    }, None


def _v3_allocate_desk_rows(
    candidates: pd.DataFrame,
    desk: Desk,
    budget: float,
    market_telemetry: dict,
) -> tuple[float, list[int]]:
    """Assembles ledger row dicts for ranked candidates up to the desk ISK budget."""
    ledger_rows: list[dict] = []
    allocated_cap = 0.0
    new_claimed_ids: list[int] = []

    skipped_price = 0
    skipped_margin = 0
    skipped_unit_cap = 0
    skipped_min_cap = 0
    skipped_budget = 0

    for _, row in candidates.iterrows():
        remaining_budget = budget - allocated_cap
        if remaining_budget <= 0:
            break
        tid = int(row["type_id"])
        passes_desk = bool(row.get("passes_desk", False))
        p_info = market_telemetry.get(str(tid)) or {}
        pricing = _v3_price_candidate(row, desk, p_info)
        if pricing is None:
            skipped_price += 1
            continue
        sizing, skip_reason = _v3_size_line_with_reason(row, pricing, desk, passes_desk, remaining_budget)
        if sizing is None:
            if skip_reason == "margin":
                skipped_margin += 1
            elif skip_reason == "unit_cap":
                skipped_unit_cap += 1
            elif skip_reason == "min_cap":
                skipped_min_cap += 1
            elif skip_reason == "budget":
                skipped_budget += 1
            continue
        if sizing is None:
            skipped_price += 1
            continue
        allocated_cap += sizing["capital"]
        new_claimed_ids.append(tid)
        ledger_rows.append({
            "type_id": tid,
            "name": row["item_name"],
            "qty": sizing["qty"],
            "dump_freq": round(pricing["dump_freq"], 1),
            "target_buy": round(pricing["target_buy"], 2),
            "target_sell": round(pricing["target_sell"], 2),
            "net_margin": round(pricing["net_margin"], 2),
            "capital": round(sizing["capital"], 2),
            "profit": round(sizing["profit"], 2),
            "allow_new_buy": bool(sizing.get("allow_new_buy", True)),
            "supply_class": str(row.get("supply_class") or "LEGACY_V1"),
        })

        if allocated_cap >= (budget * BUDGET_FILL_STOP_RATIO):
            break

    _print_desk_ledger(desk.desk_type, ledger_rows, allocated_cap, budget)
    print(
        f"[{desk.desk_type}] candidates={len(candidates)} "
        f"allocated={allocated_cap/1e9:.2f}B / target={budget/1e9:.2f}B"
        f"(skip price={skipped_price}, margin={skipped_margin}, "
        f"unit_cap={skipped_unit_cap}, min_cap={skipped_min_cap}, budget={skipped_budget})"
    )
    # TODO - desk.persist_ledger(ledger_rows)
    return allocated_cap, new_claimed_ids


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
    spread_or_swing = (df["avg_spread_30d"] >= cfg.min_spread_pct) | (
        (desk_type in ("tactical", "hold")) & (swing_amp_30d >= scfg.swing_amp_min_pct)
    )
    desk_mask = (
        df[cfg.price_col].between(cfg.min_price_m, cfg.max_price_m)
        & (df["daily_turnover_m"] >= cfg.min_turnover_m)
        & spread_or_swing
    )
    if cfg.min_history_days > 0:
        desk_mask &= df["total_history_days"] >= cfg.min_history_days
    active_days = (
        df["active_days_30d"].fillna(30)
        if "active_days_30d" in df.columns
        else pd.Series(30, index=df.index)
    )
    if desk_type == "evergreen":
        desk_mask &= (
            (df["daily_vol_30d"] >= cfg.min_daily_vol)
            & (active_days >= 20)
            & ((s_class == "MANUFACTURED") | (df["daily_turnover_m"] >= scfg.turnover_archetype_floor_m))
        )
    elif desk_type == "tactical":
        desk_mask &= (
            (df["daily_vol_30d"] >= scfg.tactical_min_daily_vol)
            & (active_days >= 15)
            & (df["dump_freq_pct"] >= max(scfg.min_dump_freq_floor_pct, cfg.min_dump_freq_pct - scfg.dump_freq_floor_offset_pct))
            & (s_class.isin(["LP_FACTION", "FARMED_RNG"]) | (df["dump_freq_pct"] >= scfg.non_archetype_min_dump_freq_pct))
        )
    else:  # hold
        ratio_cap = cfg.max_vwap_ratio_180d if cfg.max_vwap_ratio_180d is not None else 0.90
        inelastic_hold = (df["price_m_30d"] <= (df["price_m_180d"] * ratio_cap)) & s_class.isin(
            ["FARMED_RNG", "LP_FACTION"]
        )
        deep_mfg_hold = (
            df["price_m_30d"]
            <= (df["price_m_180d"] * min(scfg.hold_deep_mfg_ratio_cap, ratio_cap - scfg.hold_deep_mfg_ratio_offset))
        ) & (s_class == "MANUFACTURED")
        desk_mask &= (
            (df["daily_vol_30d"] >= scfg.hold_min_daily_vol)
            & (active_days >= scfg.hold_min_active_days)
            & (inelastic_hold | deep_mfg_hold)
        )
    candidates = df[desk_mask].copy()
    candidates["passes_desk"] = desk_mask.loc[candidates.index]
    max_cap_m = (cfg.max_line_cap * scale_factor) / 1e6
    deployable_m = (candidates["daily_turnover_m"] * cfg.vol_pct).clip(upper=max_cap_m)
    net_spread = (candidates["avg_spread_30d"] - scfg.edge_baseline_pct).clip(lower=0.0)
    cand_swing_edge = (swing_amp_30d.loc[candidates.index] - scfg.edge_baseline_pct).clip(lower=0.0)
    effective_edge = net_spread.combine(cand_swing_edge, max).clip(upper=scfg.max_effective_edge_pct)

    if desk_type == "hold":
        raw_upside = (
            ((candidates["price_m_180d"] * scfg.hold_target_vwap180_mult) - candidates["price_m_30d"])
            / candidates["price_m_30d"]
            * 100.0
        )
        inelastic_bonus = 1.0 + (1.0 - candidates["supply_elasticity"])
        candidates["upside_pct"] = (
            raw_upside
            * inelastic_bonus
            * (1.0 + candidates["daily_turnover_m"].clip(lower=0.0).map(math.log1p))
        )
    elif desk_type == "tactical":
        candidates["swing_score"] = (
            candidates["dump_freq_pct"]
            * effective_edge
            * (1.0 + (deployable_m.clip(lower=0.0) * (effective_edge / 100.0)).map(math.log1p))
        )
    else:
        elast_w = scfg.profit_velocity_elasticity_weight
        candidates["profit_velocity"] = (
            deployable_m * net_spread * ((1.0 - elast_w) + elast_w * candidates["supply_elasticity"])
        )
    candidates = candidates.sort_values(by=cfg.sort_col, ascending=False)
    return candidates


def _v3_generate_desk_ledger(
    df: pd.DataFrame,
    budget: float,
    market_telemetry: dict,
    claimed_ids: set,
    scale_factor: float,
    desk: Desk,
) -> tuple[list[int], float]:
    candidates = _v3_select_candidates(df, desk, scale_factor)
    # TODO filter out exclusion lists
    # TODO filter out claimed_ids (or do it when we have all the desks formed and we can cherry pick which to remote it from?)
    allocated_cap, new_claimed_ids = _v3_allocate_desk_rows(
        candidates=candidates,
        desk=desk,
        budget=budget,
        market_telemetry=market_telemetry,
    )
    return new_claimed_ids, allocated_cap


def v3_run_pipeline(
    df_enriched: pd.DataFrame,
    total_budget: float,
    market_telemetry: dict,
    target_desks: list[str],
) -> dict[str, tuple[list[int], float]]:
    """
    Executes the multi-desk waterfall in priority order (hold -> tactical -> evergreen).
    Target desks are regenerated; upstream non-target desks supply their existing claimed IDs and slack.
    """
    claimed_ids: set[int] = set()
    outcomes: dict[str, tuple[list[int], float]] = {}
    carryover = 0.0
    scale_factor = max(1.0, min(2.5, total_budget / 50.0e9))
    base_summary = " | ".join(
        f"{d.capitalize()} {(total_budget * Desk(desk_type=d).ratio)/1e9:.2f}B"
        for d in target_desks
    )
    print(f"\n=== Running Dynamic Multi-Desk Waterfall] ({total_budget/1e9:.2f}B ISK Portfolio) ===")
    print(f"[*] Base Allocation Targets: {base_summary}")

    for d in target_desks:
        desk = Desk(desk_type=d)
        target_budget = (total_budget * desk.ratio) + carryover
        ids, deployed_cap = _v3_generate_desk_ledger(
            df_enriched,
            target_budget,
            market_telemetry,
            claimed_ids,  # Needed? We probably need to ensure an item only falls in one desk though
            scale_factor,
            desk=desk,
        )
        claimed_ids.update(ids)
        carryover = max(0.0, target_budget - deployed_cap)
        outcomes[d] = (ids, deployed_cap)
    total_deployed = sum(cap for _, cap in outcomes.values())

    counts_summary = ", ".join(f"{len(outcomes[d][0])} {d.capitalize()}" for d in target_desks)
    print(f"\n=== Waterfall Complete: {counts_summary} ===")
    print(f"[+] Total Portfolio Deployed: {total_deployed/1e9:.2f}B / {total_budget/1e9:.2f}B ISK ({(total_deployed/total_budget)*100:.1f}%)")
    return outcomes