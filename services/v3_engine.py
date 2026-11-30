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

DESK_HORIZON_DAYS: dict[str, float] = {
    "evergreen": 2.0,
    "tactical": 4.0,
    "hold": 7.0,
}

# Baseline first-pass capture share of daily_vol_30d before order-book fine-tuning
DESK_BASE_CAPTURE: dict[str, float] = {
    "evergreen": 0.25,
    "tactical": 0.30,
    "hold": 0.35,
}

# Minimum net capturable units/day needed to justify an order on each desk speed
DESK_MIN_DAILY_CAPTURE: dict[str, float] = {
    "evergreen": 0.40,
    "tactical": 0.25,
    "hold": 0.15,
}


def _v3_horizon_economics(
    row: pd.Series,
    pricing: dict,
    desk_type: str,
) -> tuple[float, float, float, float]:
    """
    Projects horizon-adjusted sell price, unit cost, net profit per unit,
    and net margin (%) over the desk's hold horizon using 7d/30d drift
    and accounting helpers.
    """
    horizon_days = DESK_HORIZON_DAYS.get(desk_type, 3.0)
    target_buy = float(pricing.get("target_buy") or 0.0)
    base_sell = float(pricing.get("target_sell") or 0.0)
    if target_buy <= 0 or base_sell <= 0:
        return 0.0, 0.0, 0.0, 0.0

    p7 = float(row.get("price_m_7d") or 0.0)
    p30 = float(row.get("price_m_30d") or 0.0)
    daily_drift = 0.0
    if p7 > 0 and p30 > 0:
        daily_drift = max(-0.025, min(0.025, ((p7 - p30) / p30) / 7.0))

    # Dampen multi-day drift slightly so long horizons don't over-extrapolate
    damped_drift = daily_drift * (0.85 ** max(0.0, horizon_days - 1.0))
    projected_sell = base_sell * ((1.0 + damped_drift) ** horizon_days)

    cost_unit = calc_unit_cost(target_buy)
    proceeds_unit = calc_net_proceeds(projected_sell)
    net_profit_unit = proceeds_unit - cost_unit
    net_margin_pct = calc_projected_margin(target_buy, projected_sell)
    return projected_sell, cost_unit, net_profit_unit, net_margin_pct


def _v3_fundamental_capture_rate(
    row: pd.Series,
    desk_type: str,
) -> float:
    """
    Computes first-pass daily fill-capture share from desk speed,
    7d/30d price drift, low-vs-high price range position, and supply_class.
    """
    base_cap = DESK_BASE_CAPTURE.get(desk_type, 0.25)

    # 1. Drift adjustment: softening/falling prices sweep resting bids more easily;
    # rising prices without bumping slow down resting-buy fills on fast desks.
    p7 = float(row.get("price_m_7d") or 0.0)
    p30 = float(row.get("price_m_30d") or 0.0)
    drift_mult = 1.0
    if p7 > 0 and p30 > 0:
        drift_pct = (p7 - p30) / p30
        drift_sens = 1.10 if desk_type == "evergreen" else (0.80 if desk_type == "tactical" else 0.50)
        drift_mult = max(0.70, min(1.25, 1.0 - (drift_sens * drift_pct)))

    # 2. Range position: where 30d price sits between low and high
    # (lower end = more sell-side / dip action; upper end = more buy-lifting)
    low_p = float(row.get("p20_low_m_30d") or 0.0)
    high_p = float(row.get("price_m_180d") or 0.0)
    range_mult = 1.0
    if low_p > 0 and high_p > low_p and p30 > 0:
        pos = max(0.0, min(1.0, (p30 - low_p) / (high_p - low_p)))
        range_mult = 1.15 - (0.30 * pos)  # 1.15 near low -> 0.85 near high

    # 3. Supply class nuance (manufactured items often see more buy-lifting)
    supply_class = str(row.get("supply_class") or "")
    supply_mult = 0.90 if supply_class == "MANUFACTURED" else 1.05

    rate = base_cap * drift_mult * range_mult * supply_mult
    return max(0.05, min(0.85, rate))


def _v3_size_line_with_reason(
    row: pd.Series,
    pricing: dict,
    desk: Desk,
    passes_desk: bool,
    remaining_budget: float,
) -> tuple[dict | None, str | None]:
    """
    First-pass fundamental sizing:
    1) Checks horizon-adjusted net profit & margin.
    2) Estimates capturable daily volume * desk horizon window.
    3) Applies line caps and remaining budget.
    """
    desk_type = desk.desk_type
    desk_params = Desk.get_desk_profile(desk_type)
    horizon_days = DESK_HORIZON_DAYS.get(desk_type, 3.0)
    min_daily_capture = DESK_MIN_DAILY_CAPTURE.get(desk_type, 0.25)

    projected_sell, cost_unit, net_profit_unit, net_margin_pct = _v3_horizon_economics(
        row, pricing, desk_type
    )
    if cost_unit <= 0 or remaining_budget <= 0:
        return None, "budget"

    live_exec_margin = float(pricing.get("live_exec_margin", net_margin_pct))
    effective_margin = min(net_margin_pct, live_exec_margin)
    if net_profit_unit <= 0 or effective_margin < float(desk_params.min_margin):
        return None, "margin"

    max_line_cap = float(desk_params.max_line_cap)
    min_line_cap = float(desk_params.min_line_cap)
    if cost_unit > max_line_cap:
        return None, "unit_cap"

    daily_vol = float(row.get("daily_vol_30d") or 0.0)
    if daily_vol <= 0 or math.isnan(daily_vol):
        return None, "flow"

    capture_rate = _v3_fundamental_capture_rate(row, desk_type)
    capturable_daily = daily_vol * capture_rate
    if capturable_daily < min_daily_capture:
        return None, "flow"

    qty = int(capturable_daily * horizon_days)
    max_cap_qty = int(max_line_cap / cost_unit)
    qty = min(qty, max_cap_qty)
    if qty < 1:
        return None, "flow"

    capital_line = cost_unit * qty
    if capital_line < min_line_cap:
        return None, "min_cap"

    if capital_line > remaining_budget:
        qty = int(remaining_budget / cost_unit)
        capital_line = cost_unit * qty
        if qty < 1 or capital_line < min_line_cap:
            return None, "budget"

    live_min_margin = float(
        desk_params.live_min_margin
        if desk_params.live_min_margin is not None
        else desk_params.min_margin
    )
    allow_new_buy = passes_desk and (live_exec_margin >= live_min_margin)

    return {
        "qty": qty,
        "target_sell": projected_sell,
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
    skipped_flow = 0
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

        sizing, skip_reason = _v3_size_line_with_reason(
            row, pricing, desk, passes_desk, remaining_budget
        )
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

        allocated_cap += sizing["capital"]
        new_claimed_ids.append(tid)
        final_sell = float(sizing.get("target_sell") or pricing["target_sell"])
        ledger_rows.append({
            "type_id": tid,
            "name": row["item_name"],
            "qty": sizing["qty"],
            "dump_freq": round(pricing["dump_freq"], 1),
            "target_buy": round(pricing["target_buy"], 2),
            "target_sell": round(final_sell, 2),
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
        f"allocated={allocated_cap/1e9:.2f}B / target={budget/1e9:.2f}B "
        f"(skip price={skipped_price}, margin={skipped_margin}, "
        f"unit_cap={skipped_unit_cap}, flow={skipped_flow}, "
        f"min_cap={skipped_min_cap}, budget={skipped_budget})"
    )
    # TODO - desk.persist_ledger(ledger_rows)
    return allocated_cap, new_claimed_ids


def _v3_generate_desk_ledger(
    df: pd.DataFrame,
    budget: float,
    market_telemetry: dict,
    claimed_ids: set,
    scale_factor: float,
    desk: Desk,
) -> tuple[list[int], float]:
    candidates = _v3_select_candidates(df, desk, scale_factor)
    if claimed_ids and "type_id" in candidates.columns:
        candidates = candidates[~candidates["type_id"].astype(int).isin(claimed_ids)]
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
    """
    claimed_ids: set[int] = set()
    outcomes: dict[str, tuple[list[int], float]] = {}
    carryover = 0.0
    scale_factor = max(1.0, min(2.5, total_budget / 50.0e9))
    base_summary = " | ".join(
        f"{d.capitalize()} {(total_budget * Desk(desk_type=d).ratio)/1e9:.2f}B"
        for d in target_desks
    )
    print(f"\n=== Running Dynamic Multi-Desk Waterfall ({total_budget/1e9:.2f}B ISK Portfolio) ===")
    print(f"[*] Base Allocation Targets: {base_summary}")

    for d in target_desks:
        desk = Desk(desk_type=d)
        target_budget = (total_budget * desk.ratio) + carryover
        ids, deployed_cap = _v3_generate_desk_ledger(
            df_enriched,
            target_budget,
            market_telemetry,
            claimed_ids,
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