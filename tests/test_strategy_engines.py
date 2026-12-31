import pandas as pd

from services.desk import Desk
from services.market import evaluate_deal_opportunity
from services.v3_engine import (
    _v3_price_candidate,
    _v3_select_candidates,
    _v3_size_line_with_reason,
    passes_tactical_loss_guard,
)
from workflows.imports import (
    bundle_courier_contracts as suggest_courier_bundles,
    calc_hisec_optimal_split,
    calc_hisec_single_contract,
)
from workflows.sell_advisor import (
    _resolve_collision_strategy,
    _resolve_unlisted_strategy,
)


def _make_v3_universe_df() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "type_id": 101,
            "item_name": "Gila",
            "group_name": "Cruiser",
            "category_name": "Ship",
            "supply_class": "MANUFACTURED",
            "supply_elasticity": 0.6,
            "total_history_days": 120,
            "active_days_30d": 28,
            "price_m_180d": 260.0,
            "price_m_30d": 250.0,
            "price_m_7d": 248.0,
            "min_low_m_14d": 222.0,
            "p20_low_m_30d": 225.0,
            "daily_vol_30d": 40.0,
            "daily_vol_7d": 38.0,
            "bid_share_30d": 0.55,
            "dump_freq_pct": 55.0,
            "avg_spread_30d": 14.0,
            "hl_spread_7d_pct": 12.0,
            "spread_shift_7_30": 1.0,
            "price_cv_14d": 0.05,
            "price_cv_30d": 0.07,
            "reversals_30d": 6,
            "daily_turnover_m": 10_000.0,
        },
    ])


def test_v3_selection_pricing_and_sizing():
    df = _make_v3_universe_df()
    assert list(df["type_id"]) == [101]

    desk = Desk(desk_type="tactical")
    candidates = _v3_select_candidates(df, desk, scale_factor=1.0)
    assert len(candidates) == 1

    row = candidates.iloc[0]
    assert passes_tactical_loss_guard(row) is True

    pricing = _v3_price_candidate(row, desk, lowest_ask=265_000_000.0)
    assert pricing is not None
    assert pricing["target_buy"] > 0
    assert pricing["target_sell"] > pricing["target_buy"]
    assert pricing["net_margin"] > 0

    sizing, reason = _v3_size_line_with_reason(row, pricing, desk, remaining_budget=5_000_000_000.0)
    assert reason is None
    assert sizing is not None
    assert sizing["qty"] >= 1
    assert sizing["capital"] <= 5_000_000_000.0


def test_v3_tactical_loss_guard_rejects_falling_knife():
    row = pd.Series({
        "price_m_7d": 170.0,
        "price_m_30d": 200.0,  # 0.85 < 0.88 guard
        "price_cv_14d": 0.05,
        "spread_shift_7_30": 1.0,
    })
    assert passes_tactical_loss_guard(row) is False


def test_advisor_collision_and_exit_strategies():
    # Tactical <20% active ratio -> CANCEL & MERGE
    action, act_type, rec_sell, col = _resolve_collision_strategy(
        desk="TACTICAL",
        qty=9,
        unit_cost=100_000_000.0,
        lowest_ask=120_000_000.0,
        active_orders=[{"price": 125_000_000.0, "volume_remain": 1}],
        hold_meta={},
    )
    assert action == "CANCEL & MERGE"
    assert col["action"] == "CANCEL_MERGE"
    assert rec_sell == 119_900_000.0

    # Tactical >=20% active ratio with compressed margin (<7.5%) -> MODIFY & HOLD
    action2, act_type2, _, col2 = _resolve_collision_strategy(
        desk="TACTICAL",
        qty=2,
        unit_cost=100_000_000.0,
        lowest_ask=110_000_000.0,
        active_orders=[{"price": 125_000_000.0, "volume_remain": 3}],
        hold_meta={},
    )
    assert action2 == "MODIFY & HOLD"
    assert col2["action"] == "MODIFY_HOLD"

    # Tactical >=20% active ratio clearing full target margin (>=7.5%) -> CANCEL & MERGE
    action3, act_type3, rec_sell3, col3 = _resolve_collision_strategy(
        desk="TACTICAL",
        qty=2,
        unit_cost=100_000_000.0,
        lowest_ask=120_000_000.0,
        active_orders=[{"price": 125_000_000.0, "volume_remain": 3}],
        hold_meta={},
    )
    assert action3 == "CANCEL & MERGE"
    assert col3["action"] == "CANCEL_MERGE"
    assert rec_sell3 == 119_900_000.0

    # Hold desk expired -> TIME STOP
    u_act, u_type, _ = _resolve_unlisted_strategy(
        desk="HOLD",
        unit_cost=100_000_000.0,
        lowest_ask=108_000_000.0,
        target_sell=135_000_000.0,
        hold_meta={"days_held": 22, "is_expired": True},
    )
    assert u_type == "time_stop"
    assert "TIME STOP" in u_act


def test_deal_sniper_archetypes_and_cluster_guard():
    meta = {"type_id": 500, "name": "Dread Guristas Shield Booster", "median_30d": 300_000_000.0}

    arb = evaluate_deal_opportunity(meta, sells=[(200_000_000.0, 2), (295_000_000.0, 5)], top_buy=230_000_000.0)
    assert arb is not None and arb["deal_type"] == "INSTANT ARB"

    dump = evaluate_deal_opportunity(meta, sells=[(210_000_000.0, 1), (298_000_000.0, 4)], top_buy=180_000_000.0)
    assert dump is not None and dump["deal_type"] == "FIRESALE DUMP"

    stacked = evaluate_deal_opportunity(meta, sells=[(210_000_000.0, 4), (298_000_000.0, 4)], top_buy=180_000_000.0)
    assert stacked is None


def test_hisec_freight_splitting_and_jf_bundling():
    tier, reward = calc_hisec_single_contract(m3=10_000.0, collateral=1_400_000_000.0, warps=35)
    assert tier == "Small (DST)"
    assert reward == 52_500_000.0

    split = calc_hisec_optimal_split(total_m3=20_000.0, total_collateral=2_800_000_000.0, warps=35)
    assert split["contracts"] == 2
    assert split["total_reward"] == 105_000_000.0

    bundles = suggest_courier_bundles(
        dest_key="cj6mt",
        items=[{"type_id": 27, "name": "Rattlesnake", "qty": 10, "unit_m3": 50_000.0, "unit_price": 750_000_000.0}],
    )
    assert bundles["contract_count"] == 2
    assert all(b["total_m3"] <= 350_000.0 for b in bundles["bundles"])


def test_desk_profiles_fee_alignment_and_evergreen_floor():
    hold = Desk.get_desk_profile("hold")
    tac = Desk.get_desk_profile("tactical")
    eg = Desk.get_desk_profile("evergreen")

    assert tac.min_spread_pct >= 10.0
    assert eg.min_spread_pct >= 12.0
    assert hold.max_vwap_ratio_180d <= 0.94
    assert tac.take_profit_days == 2 and tac.take_profit_roi == 5.985

    act_hold, type_hold, price_hold = _resolve_unlisted_strategy(
        desk="EVERGREEN",
        unit_cost=100_000_000.0,
        lowest_ask=106_000_000.0,
        target_sell=110_000_000.0,
        hold_meta={"days_held": 1, "is_expired": False},
    )
    assert type_hold == "hold"
    assert "MARGIN FLOOR" in act_hold
    assert price_hold >= 110_000_000.0

    act_flip, type_flip, price_flip = _resolve_unlisted_strategy(
        desk="EVERGREEN",
        unit_cost=100_000_000.0,
        lowest_ask=112_000_000.0,
        target_sell=112_000_000.0,
        hold_meta={"days_held": 0, "is_expired": False},
    )
    assert type_flip == "flip"
    assert price_flip == 111_999_999.99


def test_desk_profiles_calibrated_bounds():
    hold = Desk.get_desk_profile("hold")
    tac = Desk.get_desk_profile("tactical")
    eg = Desk.get_desk_profile("evergreen")

    assert hold.min_margin >= 18.0
    assert hold.max_vwap_ratio_180d <= 0.90
    assert hold.vol_pct <= 0.06
    assert tac.vol_pct <= 0.15
    assert eg.min_margin >= 7.0


def test_evergreen_collision_joins_top_of_book_without_self_undercut():
    act, act_type, rec_sell, col = _resolve_collision_strategy(
        desk="EVERGREEN",
        qty=2,
        unit_cost=132_700_000.0,
        lowest_ask=142_600_000.0,
        active_orders=[{"price": 142_600_000.0, "volume_remain": 3}],
        hold_meta={},
    )
    assert act == "MATCH ACTIVE ASK"
    assert col["badge"] == "🟢 TOP OF BOOK"
    assert rec_sell == 142_600_000.0