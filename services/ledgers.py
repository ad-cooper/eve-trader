import math
import pandas as pd

from services.accounting import (
    calc_net_proceeds,
    calc_projected_margin,
    calc_unit_cost,
)
from services.desk import Desk
from services.desk_config import DESK_PROFILES, DeskProfile

def _resolve_desk_context(
    desk: Desk | str | None = None,
    desk_type: str | None = None,
    profile: DeskProfile | None = None,
    cfg: DeskProfile | None = None,
) -> tuple[str, DeskProfile]:
    if isinstance(desk, Desk):
        resolved_profile = cfg or profile or desk.profile
        resolved_type = desk.desk_type or (desk_type or "evergreen")
        return str(resolved_type).strip().lower(), resolved_profile

    raw_type = desk if isinstance(desk, str) else desk_type
    resolved_type = str(raw_type or "evergreen").strip().lower()
    resolved_profile = cfg or profile or Desk.get_desk_profile(resolved_type)
    return resolved_type, resolved_profile

def compute_candidate_pricing(
    row: pd.Series,
    desk_or_type: Desk | str,
    p_info: dict,
) -> dict | None:
    """
    Computes target_buy, target_sell, unit economics, and net_margin for a single candidate.
    Returns None if the candidate fails live-book or desk pricing guards.
    """
    desk_type, profile = _resolve_desk_context(desk=desk_or_type)
    pcfg = getattr(profile, "pricing", None) or DESK_PROFILES["evergreen"].pricing

    vwap_30d = row["price_m_30d"] * 1e6
    vwap_180d = row["price_m_180d"] * 1e6
    vwap_7d = row["price_m_7d"] * 1e6
    p20_low_30d = (row.get("p20_low_m_30d") or row["price_m_30d"] * pcfg.fallback_low_ratio) * 1e6
    dump_freq = float(row["dump_freq_pct"])

    live_ask = p_info.get("lowest_ask")
    live_top_buy = p_info.get("top_buy")

    if p_info and (not live_ask or live_ask <= 0):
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

    if live_top_buy and live_top_buy > 0:
        competitive_bid = live_top_buy + pcfg.tick_increment
    else:
        competitive_bid = min(p20_low_30d, p_current * pcfg.fallback_bid_ratio)

    if desk_type == "hold":
        if (
            live_ask
            and pcfg.max_live_ask_vwap180_ratio is not None
            and live_ask >= (vwap_180d * pcfg.max_live_ask_vwap180_ratio)
        ):
            return None
        t_sell = min(vwap_180d * pcfg.sell_vwap180_mult, vwap_30d * pcfg.sell_vwap30_mult)
        t_buy = competitive_bid
        if live_ask and live_ask > 0:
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
        if live_ask and live_ask > 0:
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

