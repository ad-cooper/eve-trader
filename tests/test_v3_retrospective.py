import copy
import datetime
import duckdb
import pandas as pd
import scripts.v3_retrospective as retro
from services.desk_config import DESK_PROFILES


def test_causal_trade_trajectory_prevents_prefill_spike_and_handles_timestop():
    bars = [
        {"lowest": 105.0, "highest": 135.0, "average": 115.0, "volume": 20},
        {"lowest": 102.0, "highest": 110.0, "average": 106.0, "volume": 20},
        {"lowest": 98.0, "highest": 104.0, "average": 101.0, "volume": 20},
        {"lowest": 103.0, "highest": 116.0, "average": 110.0, "volume": 20},
    ]
    res = retro.simulate_trade_trajectory(
        bars, qty=4, target_buy=100.0, target_sell=115.0, max_hold_days=10
    )
    assert res["status"] == "TARGET_HIT"
    assert res["fill_day"] == 3
    assert res["exit_day"] == 4
    assert res["filled_qty"] == 4
    assert res["realized_pnl"] > 0

    down_bars = [
        {"lowest": 95.0, "highest": 99.0, "average": 97.0, "volume": 50},
        {"lowest": 90.0, "highest": 94.0, "average": 92.0, "volume": 50},
        {"lowest": 88.0, "highest": 91.0, "average": 89.0, "volume": 50},
        {"lowest": 85.0, "highest": 88.0, "average": 86.0, "volume": 50},
    ]
    open_res = retro.simulate_trade_trajectory(
        down_bars, qty=5, target_buy=100.0, target_sell=115.0, max_hold_days=3
    )
    assert open_res["status"] == "OPEN_MTM"
    assert open_res["sold_qty"] == 0
    assert open_res["realized_pnl"] == 0.0
    assert open_res["mtm_pnl"] < 0

    ts_res = retro.simulate_trade_trajectory(
        down_bars, qty=5, target_buy=100.0, target_sell=115.0, max_hold_days=3,
        keep_listed_until_sold=False,
    )
    assert ts_res["status"] == "TIME_STOP"
    assert ts_res["exit_day"] == 4
    assert ts_res["realized_pnl"] < 0


def test_end_to_end_v3_replay_and_missed_winner_audit(tmp_path, monkeypatch):
    db_path = tmp_path / "replay_v3_test.duckdb"
    con = duckdb.connect(str(db_path))
    con.execute("""
        CREATE TABLE forge_market_history (
            date DATE,
            type_id INTEGER,
            average DOUBLE,
            highest DOUBLE,
            lowest DOUBLE,
            order_count INTEGER,
            volume BIGINT
        );
    """)

    rows = []
    start = datetime.date(2026, 9, 1)
    for d in range(75):
        cur_date = start + datetime.timedelta(days=d)
        p901 = 225_000_000.0 if d < 40 else (165_000_000.0 if d <= 60 else 215_000_000.0)
        rows.append((cur_date, 901, p901, p901 * 1.10, p901 * 0.90, 20, 25))

        if d < 30:
            p902 = 230_000_000.0
        elif d <= 60:
            p902 = 192_000_000.0
        elif d <= 62:
            p902 = 184_000_000.0
        else:
            p902 = 240_000_000.0
        rows.append((cur_date, 902, p902, p902 * 1.12, p902 * 0.88, 18, 50))

    con.executemany("INSERT INTO forge_market_history VALUES (?, ?, ?, ?, ?, ?, ?)", rows)

    sde_meta = pd.DataFrame([
        {
            "type_id": 901,
            "item_name": "Pith X-Type EM Shield Hardener",
            "group_name": "Shield Hardener",
            "category_name": "Module",
        },
        {
            "type_id": 902,
            "item_name": "Gist X-Type Large Shield Booster",
            "group_name": "Shield Booster",
            "category_name": "Module",
        },
    ])

    report = retro.run_walkforward_replay_v3(
        con=con,
        sde_meta_df=sde_meta,
        days_back=20,
        step_days=5,
        horizon_days=12,
        budget=10.0e9,
        sqlite_path="",
        duckdb_path=str(db_path),
        debug_desks=False,
    )
    con.close()

    df_trades = report["trades"]
    assert not df_trades.empty
    assert {"desk_type", "type_id", "supply_class", "realized_pnl"}.issubset(df_trades.columns)
    assert set(df_trades["supply_class"]).issubset({"FARMED_RNG", "LP_FACTION", "MANUFACTURED"})
    assert "snapshots" in report and len(report["snapshots"]) >= 1

    assert isinstance(report["missed"], list)
    for m in report["missed"]:
        assert {"type_id", "desk", "realized_pnl", "blocker"}.issubset(m.keys())
        assert m["realized_pnl"] >= 15_000_000.0
        assert isinstance(m["blocker"], str) and len(m["blocker"]) > 0


def test_desk_param_grid_and_optimization_loop_respects_baseline(monkeypatch):
    base = copy.deepcopy(DESK_PROFILES)
    for desk in ("hold", "tactical", "evergreen"):
        grid = retro.build_desk_param_grid(desk, base)
        assert grid
        for path, vals in grid.items():
            parts = path.split(".")
            cur = base[desk] if len(parts) == 1 else getattr(base[desk], parts[0])
            expected = getattr(cur, parts[-1])
            if expected is not None:
                assert expected in vals

    updated = retro.apply_param_overrides(base["tactical"], {"min_margin": 11.5, "pricing.sell_vwap30_mult": 1.05})
    assert updated.min_margin == 11.5
    assert updated.pricing.sell_vwap30_mult == 1.05

    monkeypatch.setattr(
        retro,
        "evaluate_profiles_v3",
        lambda *args, **kwargs: (
            [
                {
                    "desk_type": "evergreen",
                    "filled_qty": 1,
                    "deployed_capital": 100e6,
                    "realized_pnl": 10e6,
                    "mtm_pnl": 10e6,
                    "status": "TARGET_HIT",
                }
            ],
            [],
        ),
    )

    opt = retro.optimize_desks_loop_v3(
        snapshots=[],
        budget=50e9,
        desks=["evergreen"],
        grids={"evergreen": {"min_margin": [6.5, 7.5]}},
        max_trials_per_desk=2,
    )
    assert opt["evergreen"]["best_params"] == {}
    assert opt["evergreen"]["metrics"]["score"] == opt["evergreen"]["baseline_metrics"]["score"]


def test_deduplicate_overlapping_trades_collapses_active_episodes():
    df = pd.DataFrame([
        # Episode 1 for 901: opens 2026-10-01, exits in 8 days (active through 2026-10-09)
        {
            "as_of_date": "2026-10-01",
            "desk_type": "tactical",
            "type_id": 901,
            "filled_qty": 2,
            "exit_day": 8,
            "natural_cycle_days": 10,
            "deployed_capital": 100e6,
            "realized_pnl": -10e6,
            "mtm_pnl": -10e6,
            "status": "TIME_STOP",
        },
        # Overlaps with Episode 1 (2026-10-06 <= 2026-10-09) -> dropped
        {
            "as_of_date": "2026-10-06",
            "desk_type": "tactical",
            "type_id": 901,
            "filled_qty": 2,
            "exit_day": 8,
            "natural_cycle_days": 10,
            "deployed_capital": 100e6,
            "realized_pnl": -10e6,
            "mtm_pnl": -10e6,
            "status": "TIME_STOP",
        },
        # Non-overlapping Episode 2 for 901 (2026-10-10 > 2026-10-09) -> kept
        {
            "as_of_date": "2026-10-10",
            "desk_type": "tactical",
            "type_id": 901,
            "filled_qty": 2,
            "exit_day": 4,
            "natural_cycle_days": 10,
            "deployed_capital": 100e6,
            "realized_pnl": 15e6,
            "mtm_pnl": 15e6,
            "status": "TARGET_HIT",
        },
        # Independent type_id 902 on overlapping date -> kept
        {
            "as_of_date": "2026-10-06",
            "desk_type": "evergreen",
            "type_id": 902,
            "filled_qty": 1,
            "exit_day": 3,
            "natural_cycle_days": 5,
            "deployed_capital": 50e6,
            "realized_pnl": 5e6,
            "mtm_pnl": 5e6,
            "status": "TARGET_HIT",
        },
    ])

    deduped = retro.deduplicate_overlapping_trades(df)
    assert len(deduped) == 3
    assert deduped[deduped["type_id"] == 901]["as_of_date"].tolist() == ["2026-10-01", "2026-10-10"]

    scored = retro.score_desk_trades(df[df["type_id"] == 901])
    assert scored["orders"] == 2
    assert scored["realized_pnl"] == 5e6