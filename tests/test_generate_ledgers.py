import importlib.util
import pandas as pd
import sqlite3
from pathlib import Path
from services.desk import Desk
from services.strategy_versions import enrich_universe_fundamentals
from services.sde import (
    get_latest_ledger_targets,
    open_analytics_connection,
)
from services.v3_engine import _v3_select_candidates
from services.analytics_db import publish_readonly_snapshot, record_ledger_history_snapshot

def test_resolve_dynamic_budget_explicit_auto_and_fallback(monkeypatch):
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "generate_ledgers.py"
    spec = importlib.util.spec_from_file_location("generate_ledgers", script_path)
    gl_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gl_mod)

    # 1. Explicit number (< 1000 -> billions, >= 1000 -> raw ISK)
    assert gl_mod.resolve_dynamic_budget("75.0") == 75.0e9
    assert gl_mod.resolve_dynamic_budget("25000000000") == 25_000_000_000.0

    # 2. 'auto' uses resolved equity when above 1B ISK
    monkeypatch.setattr(gl_mod, "resolve_character_equity", lambda **kw: (30e9, 15e9, 45e9))
    assert gl_mod.resolve_dynamic_budget("auto") == 45e9

    # 3. Invalid capital falls back to 'auto' resolution
    assert gl_mod.resolve_dynamic_budget("not-a-number") == 45e9

    # 4. Low/zero equity falls back to DEFAULT_FALLBACK_BUDGET
    monkeypatch.setattr(gl_mod, "resolve_character_equity", lambda **kw: (0.0, 0.0, 500e6))
    assert gl_mod.resolve_dynamic_budget("auto") == gl_mod.DEFAULT_FALLBACK_BUDGET

def _sample_universe() -> pd.DataFrame:
    return pd.DataFrame([
        {
            "type_id": 801,
            "item_name": "Caracal",
            "group_name": "Cruiser",
            "category_name": "Ship",
            "total_history_days": 180,
            "price_m_180d": 12.0,
            "price_m_30d": 11.8,
            "price_m_7d": 11.7,
            "p20_low_m_30d": 10.8,
            "daily_vol_30d": 120.0,
            "dump_freq_pct": 18.0,
            "avg_spread_30d": 14.0,
            "daily_turnover_m": 1416.0,
        },
        {
            "type_id": 802,
            "item_name": "Imperial Navy Energized Adaptive Nano Membrane",
            "group_name": "Armor Coating",
            "category_name": "Module",
            "total_history_days": 180,
            "price_m_180d": 85.0,
            "price_m_30d": 82.0,
            "price_m_7d": 80.0,
            "p20_low_m_30d": 72.0,
            "daily_vol_30d": 35.0,
            "dump_freq_pct": 55.0,
            "avg_spread_30d": 18.5,
            "daily_turnover_m": 2870.0,
        },
        {
            "type_id": 803,
            "item_name": "Pith X-Type EM Shield Hardener",
            "group_name": "Shield Hardener",
            "category_name": "Module",
            "total_history_days": 180,
            "price_m_180d": 220.0,
            "price_m_30d": 165.0,
            "price_m_7d": 160.0,
            "p20_low_m_30d": 150.0,
            "daily_vol_30d": 12.0,
            "dump_freq_pct": 40.0,
            "avg_spread_30d": 19.0,
            "daily_turnover_m": 1980.0,
        },
    ])

def test_sde_supply_elasticity_classification(tmp_path):
    sde_path = tmp_path / "sde.db"
    con = sqlite3.connect(str(sde_path))
    con.executescript("""
        CREATE TABLE industryActivityProducts (typeID INTEGER, activityID INTEGER, productTypeID INTEGER, quantity INTEGER);
        CREATE TABLE invMetaTypes (typeID INTEGER, parentTypeID INTEGER, metaGroupID INTEGER);
        INSERT INTO industryActivityProducts VALUES (9001, 1, 801, 1);
        INSERT INTO invMetaTypes VALUES (802, 801, 4), (803, 801, 5);
    """)
    con.commit()
    con.close()

    enriched = enrich_universe_fundamentals(_sample_universe(), sqlite_path=str(sde_path))
    by_id = enriched.set_index("type_id").to_dict(orient="index")

    assert by_id[801]["supply_class"] == "MANUFACTURED"
    assert by_id[801]["natural_cycle_days"] == 3.0
    assert by_id[802]["supply_class"] == "LP_FACTION"
    assert by_id[802]["natural_cycle_days"] == 8.0
    assert by_id[803]["supply_class"] == "FARMED_RNG"
    assert by_id[803]["natural_cycle_days"] == 21.0

def test_v3_rejects_ultra_low_volume_high_price_traps():
    df = pd.DataFrame([
        {
            "type_id": 99901,
            "item_name": "Neophite",
            "group_name": "Commodities",
            "category_name": "Commodity",
            "supply_class": "UNKNOWN",
            "total_history_days": 180,
            "active_days_30d": 7,
            "price_m_180d": 450.0,
            "price_m_30d": 420.0,
            "price_m_7d": 410.0,
            "p20_low_m_30d": 268.8,
            "daily_vol_30d": 0.35,
            "dump_freq_pct": 57.0,
            "avg_spread_30d": 48.0,
            "daily_turnover_m": 147.0,
        },
        {
            "type_id": 99902,
            "item_name": "Imperial Navy Large Armor Repairer",
            "group_name": "Armor Repair Unit",
            "category_name": "Module",
            "supply_class": "LP_FACTION",
            "total_history_days": 180,
            "active_days_30d": 30,
            "price_m_180d": 265.0,
            "price_m_30d": 260.0,
            "price_m_7d": 258.0,
            "p20_low_m_30d": 227.5,
            "daily_vol_30d": 14.0,
            "dump_freq_pct": 42.0,
            "avg_spread_30d": 16.5,
            "daily_turnover_m": 3640.0,
            "daily_vol_30d": 14.0,
            "daily_vol_7d": 14.0,
            "bid_share_30d": 0.45,
            "hl_spread_7d_pct": 14.0,
            "spread_shift_7_30": 1.0,
            "price_cv_14d": 0.05,
            "price_cv_30d": 0.06,
            "reversals_30d": 5,
        },
    ])
    cands = _v3_select_candidates(df, Desk(desk_type="tactical"))
    picked_ids = set(cands["type_id"].astype(int))
    assert 99901 not in picked_ids
    assert 99902 in picked_ids

def test_ledger_history_snapshot_persists_to_analytics_db():
    test_tid = 999999002
    df = pd.DataFrame([
        {
            "type_id": test_tid,
            "name": "Test Snapshot Item",
            "qty": 2,
            "dump_freq": 0.0,
            "spike_ratio": 1.0,
            "target_buy": 1_000_000.0,
            "target_sell": 1_250_000.0,
            "net_margin": 18.5,
            "capital": 2_000_000.0,
            "profit": 370_000.0,
            "supply_class": "TEST",
        }
    ])

    try:
        record_ledger_history_snapshot(df, desk_type="hold")
        publish_readonly_snapshot()
        latest = get_latest_ledger_targets([test_tid])
        assert test_tid in latest
        assert latest[test_tid]["desk"] == "HOLD"
        assert latest[test_tid]["target_sell"] == 1_250_000.0
    finally:
        with open_analytics_connection(read_only=False, attach_sde=False) as con:
            con.execute("DELETE FROM ledger_history WHERE type_id = ?", [test_tid])