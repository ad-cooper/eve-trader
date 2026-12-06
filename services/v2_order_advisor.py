import os
import time
from concurrent.futures import ThreadPoolExecutor

from services.accounting import (
    calc_line_financials,
    calc_max_profitable_buy,
    calc_net_proceeds,
    calc_projected_margin,
    calc_unit_cost,
    round_down_eve,
    round_up_eve,
    eve_tick
)
from services.desk import Desk
from services.desk_config import LiveOrderPricing
from services.esi import (
    fetch_character_assets,
    fetch_character_orders,
    fetch_station_books_top,
    get_14d_average_volume,
    load_cached_assets
)
from services.exclusions import load_active_blacklist
from services.market import (
    get_cost_basis_map,
    get_hold_desk_params,
    update_ledger_market_prices
)
from services.sde import (
    resolve_type_ids
)
from services.storage import (
    load_all_desk_ledgers,
    load_cached_orders,
    load_market_prices_cache
)
from constants import (
    ORDERS_CACHE_FILE
)


def _get_hangar_buy_cancel_reasons(
    buy_tids: list[int],
    rows_by_tid: dict[int, dict],
    market_prices: dict,
    buys_cache: dict | None = None,
) -> dict[int, str]:
    """
    Flags active BUY orders for cancellation when we already hold loose hangar stock of that
    item that is either time-stopped or underwater (net proceeds < unit cost) at live ask.
    """
    if not buy_tids:
        return {}
    assets = load_cached_assets(max_age_seconds=600) or fetch_character_assets() or []
    hangar_qtys: dict[int, int] = {}
    for a in assets:
        tid = a.get("type_id")
        if tid in buy_tids:
            hangar_qtys[int(tid)] = hangar_qtys.get(int(tid), 0) + int(a.get("quantity") or 1)

    reasons: dict[int, str] = {}
    buys_lookup = buys_cache or {}

    # 1. Order-slot worthiness: cancel residual partial-fill stubs below 85% of desk min_line_cap (e.g. <85M Tactical/EG, <127.5M Hold)
    for tid in buy_tids:
        row = rows_by_tid.get(tid) or {}
        b_info = buys_lookup.get(str(tid)) or {}
        desk_type = str(row.get("desk_type") or "evergreen").lower()
        cfg = Desk.get_desk_profile(desk_type)
        my_price = float(b_info.get("price") or row.get("my_price") or 0.0)
        vol_rem = int(b_info.get("volume_remain") or row.get("my_qty") or 0)
        vol_tot = int(b_info.get("volume_total") or vol_rem)
        rem_escrow = float(b_info.get("escrow") or row.get("escrow") or (my_price * vol_rem))
        is_partial = (vol_tot > vol_rem > 0) or (hangar_qtys.get(tid, 0) > 0 and vol_rem > 0)

        if is_partial and 0 < rem_escrow < (cfg.min_line_cap * 0.85):
            reasons[tid] = f"PARTIAL STUB ({rem_escrow / 1e6:.1f}M LEFT - CANCEL)"
        elif 0 < rem_escrow < (cfg.min_line_cap * 0.50):
            reasons[tid] = f"SMALL ORDER ({rem_escrow / 1e6:.1f}M - CANCEL)"

    overlapping_tids = [tid for tid, q in hangar_qtys.items() if q > 0 and tid not in reasons]
    if not overlapping_tids:
        return reasons

    name_map = resolve_type_ids(overlapping_tids)
    history_map = {
        tid: {
            "desk": str(rows_by_tid[tid].get("desk_type") or "EVERGREEN").upper(),
            "target_sell": float(rows_by_tid[tid].get("target_sell") or 0.0),
        }
        for tid in overlapping_tids
        if tid in rows_by_tid
    }
    cost_map = get_cost_basis_map(overlapping_tids, history_map)
    hold_map = get_hold_desk_params(overlapping_tids, name_map, history_map)

    for tid in overlapping_tids:
        row = rows_by_tid.get(tid) or {}
        desk_type = str(row.get("desk_type") or "evergreen").lower()
        cfg = Desk.get_desk_profile(desk_type)
        p_info = market_prices.get(str(tid)) or {}
        live_ask = float(p_info.get("lowest_ask") or 0.0)
        target_sell = float(row.get("target_sell") or 0.0)

        h_meta = hold_map.get(tid) or {}
        days_held = int(h_meta.get("days_held") or 0)
        is_expired = bool(h_meta.get("is_expired")) or (days_held >= cfg.max_hold_days and days_held > 0)

        unit_cost = float((cost_map.get(tid) or {}).get("unit_cost") or 0.0)
        eff_cost = calc_unit_cost(unit_cost) if unit_cost > 0 else 0.0
        net_exit = calc_net_proceeds(live_ask) if live_ask > 0 else 0.0
        is_underwater = bool(eff_cost > 0 and live_ask > 0 and net_exit < eff_cost)

        if desk_type in ("tactical", "hold") and live_ask > 0 and target_sell > 0 and live_ask >= target_sell:
            reasons[tid] = "TARGET MET ON FILL (CANCEL REMAINDER)"
        elif is_expired and (live_ask <= 0 or target_sell <= 0 or live_ask < target_sell):
            reasons[tid] = f"HANGAR TIME STOP ({days_held}d - CANCEL)"
        elif is_underwater:
            loss_pct = ((net_exit - eff_cost) / eff_cost) * 100.0
            reasons[tid] = f"HANGAR AT LOSS ({loss_pct:.1f}% - CANCEL)"
    return reasons

def resolve_target_prices(item: dict, desk_type: str, live_ask: float, live_top_buy: float, sells: dict) -> tuple:
    """Determines target buy, target sell, and recommended quantity per desk strategy."""
    csv_buy = float(item.get("target_buy", 0.0))
    csv_sell = float(item.get("target_sell", 0.0))
    tid = str(item.get("type_id", ""))
    qty = int(item.get("qty", 1))

    profile = Desk.get_desk_profile(desk_type)
    lcfg = getattr(profile, "live_pricing", None) or LiveOrderPricing()
    tick = lcfg.tick_increment

    if desk_type == "evergreen":
        if live_ask and live_ask > 0:
            spot_sell = live_ask - tick
            blended_sell = (
                (lcfg.spot_sell_weight * spot_sell) + (lcfg.csv_sell_weight * csv_sell)
                if (csv_sell > 0 and spot_sell < csv_sell)
                else spot_sell
            )
            t_sell = (
                min(blended_sell, csv_sell * lcfg.csv_sell_cap_mult)
                if (csv_sell > 0 and lcfg.csv_sell_cap_mult is not None)
                else spot_sell
            )
        else:
            t_sell = csv_sell
        max_buy = calc_max_profitable_buy(t_sell, min_margin_pct=profile.live_min_margin)
        t_buy = min(live_top_buy + tick, max_buy) if (live_top_buy and live_top_buy > 0) else min(csv_buy, max_buy)
        if lcfg.buy_ceil_ratio is not None:
            ceil_guard = (live_ask * lcfg.buy_ceil_ratio) if live_ask else (t_sell * lcfg.buy_ceil_ratio)
            t_buy = min(t_buy, ceil_guard)

    elif desk_type == "tactical":
        t_sell = (
            (lcfg.spot_sell_weight * (live_ask - tick)) + (lcfg.csv_sell_weight * csv_sell)
            if (live_ask and live_ask > 0)
            else csv_sell
        )
        max_buy = calc_max_profitable_buy(t_sell, min_margin_pct=profile.live_min_margin)
        t_buy = min(live_top_buy + tick, max_buy) if (live_top_buy and live_top_buy > 0) else min(csv_buy, max_buy)
        if lcfg.buy_ceil_ratio is not None:
            ceil_guard = (live_ask * lcfg.buy_ceil_ratio) if live_ask else (t_sell * lcfg.buy_ceil_ratio)
            t_buy = min(t_buy, ceil_guard)

    else:  # hold
        t_sell = (live_ask - tick) if (tid in sells and live_ask and live_ask > csv_sell) else csv_sell
        t_buy = csv_buy
        if live_top_buy and live_top_buy > 0:
            t_buy = min(live_top_buy + tick, t_buy)
        if live_ask and live_ask > 0 and lcfg.buy_ceil_ratio is not None:
            t_buy = min(t_buy, live_ask * lcfg.buy_ceil_ratio)
        cost_unit = calc_unit_cost(t_buy)
        if tid in sells:
            qty = int(item.get("qty", 1))
        else:
            qty = max(1, int(round(profile.max_line_cap / cost_unit))) if cost_unit > 0 else 1

    return round(t_buy, 2), round(t_sell, 2), qty


def annotate_desk_items(items: list, desk_type: str, market_prices: dict, buys: dict, sells: dict) -> list:
    profile = Desk.get_desk_profile(desk_type)
    lcfg = getattr(profile, "live_pricing", None) or LiveOrderPricing()

    for item in items:
        item["desk_type"] = desk_type
        tid = str(item.get("type_id", ""))
        p_info = market_prices.get(tid) or {}
        live_ask = p_info.get("lowest_ask")
        live_top_buy = p_info.get("top_buy")
        item["live_ask"] = live_ask
        item["ask_polled"] = tid in market_prices

        orig_csv_sell = float(item.get("target_sell", 0.0))
        t_buy, t_sell, qty = resolve_target_prices(item, desk_type, live_ask, live_top_buy, sells)
        item["target_buy"] = t_buy
        item["target_sell"] = t_sell
        item["qty"] = qty

        # Centralized accounting math
        financials = calc_line_financials(t_buy, t_sell, qty)
        item.update(financials)

        if live_ask and t_sell > 0:
            item["proximity_pct"] = round((live_ask / t_sell) * 100.0, 1)
            item["diff_pct"] = round(((live_ask - t_sell) / t_sell) * 100.0, 1)
        else:
            item["proximity_pct"] = None
            item["diff_pct"] = 0.0

        if tid in buys:
            b = buys[tid]
            item["char_status"] = "BUY_ACTIVE"
            item["my_price"] = b["price"]
            item["my_qty"] = b["volume_remain"]
            item["escrow"] = float(b.get("escrow", item.get("capital", 0.0)))
            item["price_synced"] = abs(b["price"] - t_buy) / t_buy < lcfg.price_sync_tolerance if t_buy > 0 else True
            dump_f = float(item.get("dump_freq", 0.0))
            code, label = v2_evaluate_order_action(
                desk_type,
                b["price"],
                live_top_buy or 0.0,
                t_sell,
                dump_f,
                item.get("proximity_pct"),
                orig_csv_sell,
                live_ask,
                ask_days_of_supply=p_info.get("ask_days_of_supply"),
                supply_class=str(item.get("supply_class") or "MANUFACTURED"),
            )
            item["action_code"] = code
            item["action_text"] = label
        elif tid in sells:
            s = sells[tid]
            item["char_status"] = "SELL_ACTIVE"
            item["my_price"] = s["price"]
            item["my_qty"] = s["volume_remain"]
            item["price_synced"] = True
            item["action_code"] = "SELL_ACTIVE"
            item["action_text"] = "SELL LISTED"
        else:
            item["char_status"] = "UNPLACED"
            item["escrow"] = 0.0
            item["my_price"] = None
            item["my_qty"] = 0
            item["price_synced"] = False
            if desk_type == "hold":
                prox = item.get("proximity_pct")
                margin = item.get("net_margin", 0.0)
                cost_unit = item["cost_unit"]
                profit_unit = item["profit_unit"]

                if (
                    prox is not None
                    and lcfg.hold_prime_prox_min <= prox <= lcfg.hold_prime_prox_max
                    and margin >= lcfg.hold_prime_min_margin
                ):
                    vol = get_14d_average_volume(int(tid)) if tid.isdigit() else -1.0
                    item["avg_daily_vol"] = vol

                    base_qty = max(1, int(round(profile.max_line_cap / cost_unit))) if cost_unit > 0 else 1
                    if vol > 0:
                        vol_cap = max(1, int(round(vol * profile.vol_pct)))
                        final_qty = min(base_qty, vol_cap)
                    else:
                        final_qty = min(base_qty, max(1, int(item.get("qty", 1))))

                    item["qty"] = final_qty
                    item["capital"] = round(cost_unit * final_qty, 2)
                    item["profit"] = round(profit_unit * final_qty, 2)

                    if (
                        0 <= vol < lcfg.hold_low_vol_threshold
                        and final_qty <= 1
                        and item["capital"] < lcfg.hold_low_vol_max_capital
                    ):
                        item["action_code"] = "PATIENT"
                        item["action_text"] = "LOW VELOCITY"
                    else:
                        item["action_code"] = "PRIME_DIP"
                        item["action_text"] = "PRIME DIP"

                elif prox is not None and prox < lcfg.hold_prime_prox_min:
                    item["action_code"] = "PATIENT"
                    item["action_text"] = "DEEP CRASH"
                elif prox is not None and prox > lcfg.hold_prime_prox_max:
                    item["action_code"] = "PATIENT"
                    item["action_text"] = "NEAR PEAK"
                else:
                    item["action_code"] = "UNPLACED"
                    item["action_text"] = "NEW ORDER"
            else:
                desk_cfg = Desk.get_desk_profile(desk_type)
                raw_allow = item.get("allow_new_buy", True)
                allow_new_buy = str(raw_allow).strip().lower() not in ("false", "0", "no")
                eff_live_sell = min(t_sell, float(live_ask)) if (live_ask and float(live_ask) > 0) else t_sell
                eff_live_margin = calc_projected_margin(t_buy, eff_live_sell) if t_buy > 0 else 0.0
                if not allow_new_buy or eff_live_margin < profile.live_min_margin:
                    item["action_code"] = "PATIENT"
                    item["action_text"] = f"DO NOT BUY ({eff_live_margin:.1f}% LIVE)"
                else:
                    item["action_code"] = "UNPLACED"
                    item["action_text"] = "READY TO PLACE"
    if desk_type == "hold":
        active_items = [it for it in items if it.get("char_status") != "UNPLACED"]
        unplaced_prime = [
            it for it in items
            if it.get("char_status") == "UNPLACED" and it.get("action_code") == "PRIME_DIP"
        ]
        unplaced_prime.sort(key=lambda x: -x.get("profit", 0.0))
        return active_items + unplaced_prime[: lcfg.hold_prime_dip_limit]

    return items

def _inject_orphaned_buys(eg: list, tac: list, hld: list, buys: dict, market_prices: dict):
    """Surfaces active buy orders whose items rotated out of all CSV ledgers so they can be cancelled."""
    known_tids = {str(r.get("type_id", "")) for r in (eg + tac + hld)}
    orphan_tids = [int(tid) for tid in buys.keys() if str(tid) not in known_tids and str(tid).isdigit()]
    if not orphan_tids:
        return

    global _ORPHAN_NAME_CACHE
    if "_ORPHAN_NAME_CACHE" not in globals():
        _ORPHAN_NAME_CACHE = {}

    from services.sde import get_latest_ledger_targets, resolve_type_ids
    desk_lookup = {}
    for tid_h, meta in get_latest_ledger_targets(orphan_tids).items():
        desk_lookup[tid_h] = (meta["desk"].lower(), meta["target_sell"])
        if meta["name"] and not meta["name"].startswith("Type "):
            _ORPHAN_NAME_CACHE[tid_h] = meta["name"]

    missing = [t for t in orphan_tids if t not in _ORPHAN_NAME_CACHE]
    if missing:
        for k, v in resolve_type_ids(missing).items():
            if v and not str(v).startswith("Type "):
                _ORPHAN_NAME_CACHE[int(k)] = str(v)

    missing = [t for t in orphan_tids if t not in _ORPHAN_NAME_CACHE]
    if missing:
        from services.esi import fetch_universe_names
        _ORPHAN_NAME_CACHE.update(fetch_universe_names(missing))

    name_map = _ORPHAN_NAME_CACHE

    buckets = {"evergreen": eg, "tactical": tac, "hold": hld}
    for tid_int in orphan_tids:
        tid_str = str(tid_int)
        b = buys[tid_str]
        desk_key, last_sell = desk_lookup.get(tid_int, ("evergreen", 0.0))
        target_list = buckets.get(desk_key, eg)
        p_info = market_prices.get(tid_str) or {}
        live_ask = p_info.get("lowest_ask")
        my_p = float(b.get("price", 0.0))
        qty = int(b.get("volume_remain", 1))
        escrow = float(b.get("escrow", my_p * qty))
        if live_ask and live_ask > 0:
            spot_s = float(live_ask) * (0.985 if desk_key == "evergreen" else 1.0)
            eff_sell = ((0.55 * spot_s) + (0.45 * last_sell)) if (last_sell > 0 and spot_s < last_sell) else spot_s
        else:
            eff_sell = last_sell
        fin = calc_line_financials(my_p, eff_sell, qty) if eff_sell > 0 else {
            "cost_unit": round(calc_unit_cost(my_p), 2),
            "net_proceeds_unit": 0.0,
            "profit_unit": 0.0,
            "capital": round(escrow, 2),
            "profit": 0.0,
            "net_margin": 0.0
        }
        prox_pct = round((float(live_ask) / last_sell) * 100.0, 1) if (live_ask and last_sell > 0) else None
        diff_pct = round(((float(live_ask) - last_sell) / last_sell) * 100.0, 1) if (live_ask and last_sell > 0) else 0.0
        bl_items, _, _ = load_active_blacklist()
        item_name = name_map.get(tid_int, f"Type {tid_int}")
        cancel_floor = Desk.get_desk_profile(desk_key).cancel_floor
        is_seasonal = any(k in item_name.lower() for k in ("tetrimon", "chemal tech", "keypass", "cipher", "shortcut", "gauntlet"))
        if is_seasonal:
            continue
        should_cancel = (item_name in bl_items) or eff_sell <= 0 or fin["net_margin"] < cancel_floor

        row = {
            "type_id": tid_int,
            "name": item_name,
            "qty": qty,
            "dump_freq": 0.0,
            "target_buy": round(my_p, 2),
            "target_sell": round(eff_sell, 2),
            "live_ask": p_info.get("lowest_ask"),
            "ask_polled": tid_str in market_prices,
            "proximity_pct": prox_pct,
            "diff_pct": diff_pct,
            "char_status": "BUY_ACTIVE",
            "my_price": my_p,
            "my_qty": qty,
            "escrow": round(escrow, 2),
            "price_synced": True,
            "action_code": "CANCEL_DROPPED" if should_cancel else "PATIENT",
            "action_text": "DROPPED & LOW MARGIN (CANCEL)" if should_cancel else f"ROTATED OUT (HOLD +{fin['net_margin']:.1f}%)"
        }
        row.update(fin)
        target_list.insert(0, row)


_DESK_ANNOTATION_CACHE = None
_DESK_CACHE_TIME = 0.0

def _invalidate_desk_annotation_cache() -> None:
    """Clears the short-lived in-memory desk annotation cache."""
    global _DESK_ANNOTATION_CACHE, _DESK_CACHE_TIME
    _DESK_ANNOTATION_CACHE = None
    _DESK_CACHE_TIME = 0.0

def get_annotated_desks(
    orders: dict | None = None,
    market_prices: dict | None = None,
):
    global _DESK_ANNOTATION_CACHE, _DESK_CACHE_TIME
    now = time.time()
    if _DESK_ANNOTATION_CACHE is not None and (now - _DESK_CACHE_TIME) < 5.0:
        return _DESK_ANNOTATION_CACHE

    ledgers = load_all_desk_ledgers()
    my_orders = orders if orders is not None else (load_cached_orders() or {})
    prices = market_prices if market_prices is not None else (load_market_prices_cache() or {})

    buys = my_orders.get("buys", {})
    sells = my_orders.get("sells", {})

    eg = annotate_desk_items(ledgers.get("evergreen", []), "evergreen", prices, buys, sells)
    tac = annotate_desk_items(ledgers.get("tactical", []), "tactical", prices, buys, sells)
    hld = annotate_desk_items(ledgers.get("hold", []), "hold", prices, buys, sells)
    _inject_orphaned_buys(eg, tac, hld, buys, prices)

    _DESK_ANNOTATION_CACHE = (eg, tac, hld)
    _DESK_CACHE_TIME = now
    return _DESK_ANNOTATION_CACHE

def v2_evaluate_order_action(
    desk_type: str,
    my_price: float,
    top_buy: float,
    t_sell: float,
    dump_freq: float,
    proximity_pct: float = None,
    csv_sell: float = 0.0,
    live_ask: float = None,
    ask_days_of_supply: float | None = None,
    supply_class: str = "MANUFACTURED",
) -> tuple[str, str]:
    """
    Evaluates whether an active order is winning, viable to bump, or needs cancellation,
    enforcing live_ask underwater protection even when ask supply is thin.
    """
    cfg = Desk.get_desk_profile(desk_type)
    min_margin = cfg.live_min_margin
    cancel_floor = cfg.cancel_floor

    is_thin_inelastic = (
        ask_days_of_supply is not None
        and ask_days_of_supply < 0.40
        and supply_class in ("LP_FACTION", "FARMED_RNG")
    )
    if live_ask and float(live_ask) > 0:
        live_margin = calc_projected_margin(my_price, float(live_ask))
        if live_margin < 0.0:
            return "CANCEL_OVERPRICED", f"UNDERWATER VS LIVE ASK ({live_margin:.1f}% - CANCEL)"
        if not is_thin_inelastic or live_margin < cancel_floor:
            effective_sell = min(t_sell, float(live_ask))
        else:
            effective_sell = t_sell
    else:
        effective_sell = t_sell

    max_buy = calc_max_profitable_buy(effective_sell, min_margin)
    max_hold_buy = calc_max_profitable_buy(effective_sell, cancel_floor)
    cur_margin = calc_projected_margin(my_price, effective_sell)

    if max_hold_buy > 0 and my_price > (max_hold_buy * 1.005):
        return "CANCEL_OVERPRICED", f"OVERBID ({cur_margin:.1f}% LIVE MARGIN - CANCEL)"

    if desk_type == "hold" and proximity_pct is not None and proximity_pct > 92.0 and cur_margin < min_margin:
        return "CANCEL_RECOVERED", f"DIP RECOVERED ({cur_margin:.1f}% MARGIN - CANCEL)"

    if not top_buy or top_buy <= 0:
        return "PATIENT", "AWAITING QUOTE"

    if my_price >= (top_buy - 0.01):
        return "TOP_BOOK", "TOP BID (WINNING)"

    next_bid = top_buy + 0.01
    proj_margin = calc_projected_margin(next_bid, effective_sell)
    outbid_pct = ((top_buy - my_price) / my_price * 100.0) if my_price > 0 else 100.0

    if desk_type == "hold":
        in_active_dip = proximity_pct is not None and proximity_pct <= 82.0
        if in_active_dip and outbid_pct >= 1.5 and top_buy <= max_buy and proj_margin >= min_margin:
            return "BUMP_VIABLE", f"BUMP DIP (+{proj_margin:.1f}%)"
        return "PATIENT", "HOLD FIRM (WAIT DUMP)"

    min_outbid_pct = 1.0 if desk_type == "tactical" else 0.5
    if outbid_pct >= min_outbid_pct and top_buy <= max_buy and proj_margin >= min_margin:
        return "BUMP_VIABLE", f"BUMP VIABLE (+{proj_margin:.1f}%)"
    if desk_type in ("evergreen", "tactical"):
        my_margin = calc_projected_margin(my_price, effective_sell)
        if my_margin < cancel_floor:
            return "CANCEL_OVERPRICED", f"COMPRESSED ({my_margin:.1f}% MARGIN - CANCEL)"
        return "PATIENT", f"OUTBID (HOLD +{my_margin:.1f}%)"

    return "CANCEL_CEILING", "CEILING REACHED (CANCEL)"

def _evaluate_sell_order_action(
    item: dict,
    desk_type: str,
    sell_order: dict,
    live_ask: float | None,
    bl_items: set[str],
    real_unit_cost: float = 0.0,
) -> tuple[str, dict | None]:
    """
    Evaluates an active sell order on a ledger item to determine if it should be
    undercut (bumped down), cancelled (blacklisted), or held firm against real cost basis.
    """
    my_price = float(sell_order.get("price") or 0.0)
    qty = int(sell_order.get("volume_remain") or item.get("my_qty") or item.get("qty") or 1)
    if my_price <= 0 or qty <= 0:
        return "NONE", None

    name = str(item.get("name") or "")
    tid = int(item.get("type_id") or 0)
    desk_upper = desk_type.upper()
    ref_cost = real_unit_cost if real_unit_cost > 0 else float(item.get("target_buy") or 0.0)
    target_sell = float(item.get("target_sell") or 0.0)
    cfg = Desk.get_desk_profile(desk_type)

    if name in bl_items:
        return "CANCEL", {
            "side": "SELL",
            "type_id": tid,
            "name": name,
            "desk": desk_upper,
            "qty": qty,
            "current_price": round(my_price, 2),
            "market_price": round(float(live_ask), 2) if live_ask else None,
            "margin_pct": round(calc_projected_margin(ref_cost, my_price), 1) if ref_cost > 0 else 0.0,
            "escrow_freed": 0.0,
            "order_value": round(my_price * qty, 2),
            "action_code": "CANCEL_BLACKLIST",
            "reason": "BLACKLISTED ITEM (CANCEL)",
        }

    if not live_ask or live_ask <= 0.01:
        return "NONE", None

    tick = eve_tick(float(live_ask))
    if my_price <= (float(live_ask) + tick):
        return "NONE", None

    next_ask = round_down_eve(float(live_ask) - tick)
    if next_ask <= 0 or next_ask >= my_price:
        return "NONE", None

    min_floor = cfg.take_profit_roi if desk_type == "evergreen" else cfg.sticky_margin_floor
    new_margin = calc_projected_margin(ref_cost, next_ask) if ref_cost > 0 else min_floor
    price_ok = (new_margin >= min_floor) if ref_cost > 0 else (next_ask >= target_sell)

    if not price_ok:
        return "NONE", None

    fin = calc_line_financials(ref_cost, next_ask, qty=qty) if ref_cost > 0 else {"profit": 0.0}
    return "BUMP", {
        "side": "SELL",
        "type_id": tid,
        "name": name,
        "desk": desk_upper,
        "qty": qty,
        "unit_cost": round(ref_cost, 2),
        "current_price": round(my_price, 2),
        "market_price": round(float(live_ask), 2),
        "recommended_price": round(next_ask, 2),
        "price_delta": round(next_ask - my_price, 2),
        "escrow_delta": 0.0,
        "new_margin_pct": round(new_margin, 1),
        "expected_profit": fin["profit"],
        "action_code": "BUMP_SELL",
        "reason": f"UNDERCUT SELL (+{new_margin:.1f}%)" if ref_cost > 0 else "UNDERCUT TO TOP ASK",
    }

def _build_buy_cancel_payload(
    row: dict,
    tid: int,
    desk_upper: str,
    my_price: float,
    qty: int,
    target_sell: float,
    escrow: float,
    top_buy: float,
    live_ask: float,
    action_code: str,
    reason: str,
) -> dict:
    cur_margin = round(calc_projected_margin(my_price, target_sell), 1) if target_sell > 0 else 0.0
    fin = calc_line_financials(my_price, target_sell, qty=qty) if target_sell > 0 else {"profit": 0.0}
    market_price = (
        round(float(top_buy), 2)
        if top_buy > 0
        else (round(float(live_ask), 2) if live_ask > 0 else None)
    )
    return {
        "side": "BUY",
        "type_id": tid,
        "name": row.get("name"),
        "desk": desk_upper,
        "qty": qty,
        "current_price": round(my_price, 2),
        "market_price": market_price,
        "target_sell": round(target_sell, 2) if target_sell > 0 else None,
        "expected_profit": fin["profit"],
        "margin_pct": cur_margin,
        "escrow_freed": round(escrow, 2),
        "order_value": round(escrow, 2),
        "action_code": action_code,
        "reason": reason,
    }


def _build_buy_bump_payload(
    row: dict,
    tid: int,
    desk_upper: str,
    my_price: float,
    qty: int,
    target_sell: float,
    top_buy: float,
    action_code: str,
) -> dict:
    rec_buy = round_up_eve(float(top_buy) + eve_tick(float(top_buy)))
    price_delta = round(rec_buy - my_price, 2)
    escrow_delta = round(max(0.0, price_delta) * qty, 2)
    new_margin = round(calc_projected_margin(rec_buy, target_sell), 1) if target_sell > 0 else 0.0
    fin = calc_line_financials(rec_buy, target_sell, qty=qty) if target_sell > 0 else {"profit": 0.0}
    return {
        "side": "BUY",
        "type_id": tid,
        "name": row.get("name"),
        "desk": desk_upper,
        "qty": qty,
        "current_price": round(my_price, 2),
        "market_price": round(float(top_buy), 2),
        "recommended_price": round(rec_buy, 2),
        "price_delta": price_delta,
        "escrow_delta": escrow_delta,
        "new_margin_pct": new_margin,
        "expected_profit": fin["profit"],
        "action_code": action_code,
        "reason": row.get("action_text") or f"BUMP VIABLE (+{new_margin:.1f}%)",
    }


def _select_desk_rows(desk: str, eg: list, tac: list, hld: list) -> list:
    desk_map = {
        "evergreen": eg,
        "tactical": tac,
        "hold": hld,
        "all": eg + tac + hld,
    }
    return desk_map.get((desk or "all").lower(), eg + tac + hld)


def v2_get_order_actions(desk: str = "all", refresh_live: bool = False, version: str = "v1") -> dict:
    """
    Collects active SELL undercuts and BUY bid bumps separately from orders to cancel.
    """
    if refresh_live:
        orders = fetch_character_orders(force_refresh=True) or {}
        market_prices = update_ledger_market_prices()
        _invalidate_desk_annotation_cache()
    else:
        orders = load_cached_orders() or {}
        market_prices = load_market_prices_cache() or {}

    eg, tac, hld = get_annotated_desks(orders, market_prices)
    rows = _select_desk_rows(desk, eg, tac, hld)

    sells_cache = orders.get("sells") or {}

    bl_items, _, _ = load_active_blacklist()

    rows_by_tid = {int(r["type_id"]): r for r in rows if r.get("type_id")}
    active_buy_tids = [
        int(r["type_id"]) for r in rows if r.get("type_id") and r.get("char_status") == "BUY_ACTIVE"
    ]
    hangar_cancel_reasons = _get_hangar_buy_cancel_reasons(
        active_buy_tids, rows_by_tid, market_prices, buys_cache=orders.get("buys") or {}
    )

    sell_tids = [
        int(r["type_id"]) for r in rows if r.get("type_id") and r.get("char_status") == "SELL_ACTIVE"
    ]
    cost_basis_map = get_cost_basis_map(sell_tids, {}) if sell_tids else {}

    live_books: dict[int, tuple[float, float]] = {}
    if refresh_live:
        active_tids = [
            int(r["type_id"])
            for r in rows
            if r.get("type_id") and r.get("char_status") in ("BUY_ACTIVE", "SELL_ACTIVE")
        ]
        live_books = fetch_station_books_top(active_tids)

    sell_bumps: list[dict] = []
    buy_bumps: list[dict] = []
    cancels: list[dict] = []

    for r in rows:
        tid = int(r.get("type_id") or 0)
        if not tid:
            continue
        tid_str = str(tid)
        desk_type = str(r.get("desk_type") or "evergreen").lower()
        desk_upper = desk_type.upper()
        status = r.get("char_status")
        action_code = str(r.get("action_code") or "")
        p_info = market_prices.get(tid_str) or {}
        top_buy, live_ask = live_books.get(
            tid, (float(p_info.get("top_buy") or 0.0), float(p_info.get("lowest_ask") or 0.0))
        )

        if status == "BUY_ACTIVE":
            my_price = float(r.get("my_price") or 0.0)
            qty = int(r.get("my_qty") or r.get("qty") or 1)
            target_sell = float(r.get("target_sell") or 0.0)
            escrow = float(r.get("escrow") or (my_price * qty))

            hangar_reason = hangar_cancel_reasons.get(tid)
            if hangar_reason:
                cancels.append(
                    _build_buy_cancel_payload(
                        r, tid, desk_upper, my_price, qty, target_sell, escrow,
                        top_buy, live_ask, "CANCEL_HANGAR_LOSS", hangar_reason,
                    )
                )
            elif action_code == "BUMP_VIABLE" and top_buy > 0:
                buy_bumps.append(
                    _build_buy_bump_payload(
                        r, tid, desk_upper, my_price, qty, target_sell, top_buy, action_code,
                    )
                )
            elif action_code.startswith("CANCEL_"):
                cancels.append(
                    _build_buy_cancel_payload(
                        r, tid, desk_upper, my_price, qty, target_sell, escrow,
                        top_buy, live_ask, action_code, r.get("action_text") or "CANCEL ORDER",
                    )
                )

        elif status == "SELL_ACTIVE" and tid_str in sells_cache:
            real_cost = float((cost_basis_map.get(tid) or {}).get("unit_cost") or 0.0)
            kind, payload = _evaluate_sell_order_action(
                r, desk_type, sells_cache[tid_str], live_ask, bl_items, real_unit_cost=real_cost
            )
            if kind == "BUMP" and payload:
                sell_bumps.append(payload)
            elif kind == "CANCEL" and payload:
                cancels.append(payload)

    sell_bumps.sort(key=lambda x: (-x["expected_profit"], x["name"] or ""))
    buy_bumps.sort(key=lambda x: (-x["expected_profit"], x["name"] or ""))
    cancels.sort(key=lambda x: (-x["escrow_freed"], x["name"] or ""))

    all_bumps = sell_bumps + buy_bumps
    total_escrow_freed = round(sum(x["escrow_freed"] for x in cancels), 2)
    total_bump_escrow_delta = round(sum(x["escrow_delta"] for x in buy_bumps), 2)

    return {
        "total_actions": len(all_bumps) + len(cancels),
        "bump_count": len(all_bumps),
        "sell_bump_count": len(sell_bumps),
        "buy_bump_count": len(buy_bumps),
        "cancel_count": len(cancels),
        "total_escrow_freed": total_escrow_freed,
        "total_bump_escrow_delta": total_bump_escrow_delta,
        "net_isk_impact": round(total_escrow_freed - total_bump_escrow_delta, 2),
        "sell_bumps": sell_bumps,
        "buy_bumps": buy_bumps,
        "bumps": all_bumps,
        "cancels": cancels,
    }