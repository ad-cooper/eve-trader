import dataclasses
import pandas as pd

from services import v2_order_advisor as advisor
from services.desk import Desk
from services.desk_config import DESK_PROFILES
from services.v3_engine import (
    _v3_price_candidate,
    _v3_select_candidates,
    _v3_size_line_with_reason,
)


def _make_v3_row(
    type_id: int,
    name: str,
    price_30d_m: float = 100.0,
    price_180d_m: float = 130.0,
    price_7d_m: float | None = None,
    daily_vol: float = 30.0,
    dump_freq: float = 45.0,
    spread_pct: float = 14.0,
    category: str = "Module",
    group: str = "Propulsion Module",
    history_days: int = 120,
    supply_class: str = "MANUFACTURED",
) -> dict:
    p7 = price_7d_m if price_7d_m is not None else (price_30d_m * 0.98)
    return {
        "type_id": type_id,
        "item_name": name,
        "group_name": group,
        "category_name": category,
        "supply_class": supply_class,
        "supply_elasticity": 0.6,
        "total_history_days": history_days,
        "active_days_30d": 28,
        "price_m_180d": price_180d_m,
        "price_m_30d": price_30d_m,
        "price_m_7d": p7,
        "min_low_m_14d": price_30d_m * 0.90,
        "p20_low_m_30d": price_30d_m * 0.92,
        "daily_vol_30d": daily_vol,
        "daily_vol_7d": daily_vol * 0.95,
        "bid_share_30d": 0.55,
        "dump_freq_pct": dump_freq,
        "avg_spread_30d": spread_pct,
        "hl_spread_7d_pct": max(3.0, spread_pct * 0.85),
        "spread_shift_7_30": 1.0,
        "price_cv_14d": 0.05,
        "price_cv_30d": 0.07,
        "reversals_30d": 5,
        "daily_turnover_m": daily_vol * price_30d_m,
    }


def test_v3_selection_pricing_and_sizing_on_eligible_universe(monkeypatch):
    df = pd.DataFrame([
        _make_v3_row(401, "Held Underwater Item", price_30d_m=100.0, price_180d_m=135.0, spread_pct=15.0),
        _make_v3_row(402, "Already Claimed Item", price_30d_m=100.0, price_180d_m=135.0, spread_pct=15.0),
    ])
    eligible = df[df["type_id"] != 402].copy()
    assert list(eligible["type_id"]) == [401]

    desk = Desk(desk_type="hold")
    cands = _v3_select_candidates(eligible, desk, scale_factor=1.0)
    assert not cands.empty

    row = cands.iloc[0]
    pricing = _v3_price_candidate(row, desk, lowest_ask=120_000_000.0)
    assert pricing is not None

    # Default hold margin floor rejects tight synthetic spreads
    sizing_blocked, reason_blocked = _v3_size_line_with_reason(
        row, pricing, desk, remaining_budget=2_000_000_000.0
    )
    assert sizing_blocked is None
    assert reason_blocked == "margin"

    # Lowering min_margin for this fixture verifies the sizing/budget path itself
    relaxed_profiles = dict(DESK_PROFILES)
    relaxed_profiles["hold"] = dataclasses.replace(relaxed_profiles["hold"], min_margin=1.0)
    monkeypatch.setattr("services.v3_engine.Desk.get_desk_profile", lambda desk_type: relaxed_profiles[desk_type])

    sizing, reason = _v3_size_line_with_reason(row, pricing, desk, remaining_budget=2_000_000_000.0)
    assert reason is None
    assert sizing is not None
    assert sizing["qty"] >= 1

def test_cross_desk_exclusivity_in_v3_candidate_selection():
    eg_cfg = Desk.get_desk_profile("evergreen")
    tac_cfg = Desk.get_desk_profile("tactical")
    eg_spread = max(14.5, eg_cfg.min_spread_pct + 0.5)
    eg_dump = max(0.0, tac_cfg.min_dump_freq_pct - 5.0)

    df = pd.DataFrame([
        _make_v3_row(
            501,
            "Dual Qualifying Ship",
            price_30d_m=150.0,
            price_180d_m=210.0,
            daily_vol=50.0,
            dump_freq=60.0,
            spread_pct=18.0,
            category="Ship",
            supply_class="FARMED_RNG",
        ),
        _make_v3_row(
            502,
            "Evergreen Workhorse",
            price_30d_m=50.0,
            price_180d_m=52.0,
            daily_vol=120.0,
            dump_freq=eg_dump,
            spread_pct=eg_spread,
            supply_class="MANUFACTURED",
        ),
    ])

    claimed: set[int] = set()
    by_desk: dict[str, set[int]] = {}
    for desk_name in ("hold", "tactical", "evergreen"):
        desk = Desk(desk_type=desk_name)
        cands = _v3_select_candidates(df, desk, scale_factor=1.0)
        ids = [int(t) for t in cands["type_id"].tolist() if int(t) not in claimed] if not cands.empty else []
        by_desk[desk_name] = set(ids)
        claimed.update(ids)

    assert by_desk["hold"].isdisjoint(by_desk["tactical"])
    assert by_desk["hold"].isdisjoint(by_desk["evergreen"])
    assert by_desk["tactical"].isdisjoint(by_desk["evergreen"])


def test_orphaned_active_buy_orders_are_surfaced_on_original_desk(monkeypatch):
    monkeypatch.setattr(
        advisor,
        "get_latest_ledger_targets",
        lambda tids: {
            999: {
                "name": "Orphaned Tactical Module",
                "desk": "TACTICAL",
                "target_buy": 80_000_000.0,
                "target_sell": 95_000_000.0,
            }
        },
    )
    monkeypatch.setattr(advisor, "resolve_type_ids", lambda tids: {999: "Orphaned Tactical Module"})

    eg, tac, hld = [], [], []
    buys = {"999": {"price": 80_000_000.0, "volume_remain": 3, "escrow": 240_000_000.0}}
    market_prices = {"999": {"lowest_ask": 94_000_000.0, "top_buy": 80_000_000.0}}

    advisor._inject_orphaned_buys(eg, tac, hld, buys, market_prices)

    assert len(eg) == 0 and len(hld) == 0
    assert len(tac) == 1
    assert tac[0]["type_id"] == 999
    assert tac[0]["char_status"] == "BUY_ACTIVE"
    assert tac[0]["action_code"] == "PATIENT"
    assert "ROTATED OUT" in tac[0]["action_text"]


def test_hold_desk_curation_caps_unplaced_prime_dips_without_hiding_active_orders(monkeypatch):
    monkeypatch.setattr(advisor, "get_14d_average_volume", lambda tid: 20.0)

    raw_items = [
        {
            "type_id": 600,
            "name": "Active Hold Order",
            "qty": 2,
            "dump_freq": 20.0,
            "target_buy": 100e6,
            "target_sell": 140e6,
        },
    ]
    market_prices = {"600": {"lowest_ask": 115e6, "top_buy": 100e6}}
    buys = {"600": [{"price": 100e6, "volume_remain": 2, "escrow": 200e6, "wallet_source": "personal"}]}

    for idx in range(1, 13):
        tid = 600 + idx
        raw_items.append({
            "type_id": tid,
            "name": f"Prime Dip Candidate {idx}",
            "qty": 5,
            "dump_freq": 25.0,
            "target_buy": 100e6,
            "target_sell": 140e6,
        })
        market_prices[str(tid)] = {"lowest_ask": 110e6, "top_buy": 95e6}

    annotated = advisor.annotate_desk_items(raw_items, "hold", market_prices, buys, sells={})
    active = [r for r in annotated if r["char_status"] == "BUY_ACTIVE"]
    unplaced = [r for r in annotated if r["char_status"] == "UNPLACED"]

    assert len(active) == 1 and active[0]["type_id"] == 600
    assert len(unplaced) == 8
    assert all(r["action_code"] == "PRIME_DIP" for r in unplaced)