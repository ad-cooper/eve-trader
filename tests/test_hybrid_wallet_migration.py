import json
import pytest

import constants
from services import accounting, esi, storage, v2_order_advisor
from workflows import dashboard


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_load_merged_orders_keeps_collisions_and_dedupes_order_ids(tmp_path, monkeypatch):
    char_file = tmp_path / "character_orders.json"
    corp_file = tmp_path / "corp_orders.json"

    _write_json(
        char_file,
        {
            "buys": {
                "34": [
                    {"order_id": 101, "price": 5.0, "volume_remain": 100, "escrow": 500.0},
                ]
            },
            "sells": {
                "35": [
                    {"order_id": 201, "price": 12.0, "volume_remain": 50, "issued": "2026-12-01T00:00:00Z"},
                ]
            },
            "count": 2,
            "total_escrow": 500.0,
        },
    )
    _write_json(
        corp_file,
        {
            "buys": {
                "34": [
                    {"order_id": 101, "price": 5.0, "volume_remain": 100, "escrow": 500.0},  # duplicate
                    {"order_id": 102, "price": 5.5, "volume_remain": 200, "escrow": 1100.0},
                ]
            },
            "sells": {
                "35": [
                    {"order_id": 202, "price": 11.5, "volume_remain": 25, "issued": "2026-12-05T00:00:00Z"},
                ]
            },
            "count": 3,
            "total_escrow": 1600.0,
        },
    )

    monkeypatch.setattr(storage, "ORDERS_CACHE_FILE", str(char_file))
    monkeypatch.setattr(storage, "CORP_ORDERS_CACHE_FILE", str(corp_file))

    merged = storage.load_merged_orders(mode="hybrid")

    assert len(merged["buys"]["34"]) == 2
    assert {o["wallet_source"] for o in merged["buys"]["34"]} == {"personal", "corp"}
    assert merged["total_escrow"] == pytest.approx(1600.0)
    assert merged["count"] == 4


def test_fetch_corp_orders_filters_division_and_groups_lists(tmp_path, monkeypatch):
    cache_file = tmp_path / "corp_orders.json"
    monkeypatch.setattr(esi, "CORP_ORDERS_CACHE_FILE", str(cache_file))
    monkeypatch.setattr(esi, "_MEM_CORP_ORDERS_CACHE", {"corp_id": None, "division": None, "timestamp": 0.0, "orders": None})
    monkeypatch.setattr(esi, "get_character_corporation_id", lambda character_id=None: 98000001)
    monkeypatch.setattr(esi, "get_valid_access_token", lambda character_name=None: "fake-token")

    raw_orders = [
        {
            "order_id": 1,
            "type_id": 587,
            "price": 100.0,
            "volume_remain": 2,
            "escrow": 200.0,
            "is_buy_order": True,
            "wallet_division": 1,
            "issued": "2026-12-10T00:00:00Z",
        },
        {
            "order_id": 2,
            "type_id": 587,
            "price": 99.0,
            "volume_remain": 1,
            "escrow": 99.0,
            "is_buy_order": True,
            "wallet_division": 2,  # different division -> filtered out
            "issued": "2026-12-10T00:00:00Z",
        },
    ]
    monkeypatch.setattr(esi, "_esi_request_json", lambda *args, **kwargs: raw_orders)

    res = esi.fetch_corp_orders(division=1, force_refresh=True)

    assert res["count"] == 1
    assert len(res["buys"]["587"]) == 1
    assert res["buys"]["587"][0]["wallet_source"] == "corp"
    assert res["buys"]["587"][0]["division"] == 1


def test_advisor_handles_list_orders_and_tags_wallet_source(monkeypatch):
    import services.storage as storage_mod
    merged_orders = {
        "buys": {
            "587": [
                {"order_id": 10, "price": 90.0, "volume_remain": 5, "volume_total": 5, "escrow": 450.0, "wallet_source": "personal"},
                {"order_id": 11, "price": 95.0, "volume_remain": 5, "volume_total": 5, "escrow": 475.0, "wallet_source": "corp"},
            ]
        },
        "sells": {
            "99999": [
                {"order_id": 20, "price": 200.0, "volume_remain": 3, "issued": "2026-11-01T00:00:00Z", "wallet_source": "corp"},
            ]
        },
        "count": 3,
        "total_escrow": 925.0,
    }
    monkeypatch.setattr(v2_order_advisor, "load_merged_orders", lambda mode="hybrid": merged_orders)
    monkeypatch.setattr(storage_mod, "load_merged_orders", lambda mode="hybrid": merged_orders)
    monkeypatch.setattr(constants, "WALLET_MODE", "hybrid")
    monkeypatch.setattr(v2_order_advisor, "_invalidate_desk_annotation_cache", lambda: None)
    monkeypatch.setattr(v2_order_advisor, "get_annotated_desks", lambda orders, prices=None: (
            [
                {
                    "type_id": 587,
                    "order_id": 10,
                    "wallet_source": "personal",
                    "name": "Rifter",
                    "desk_type": "evergreen",
                    "char_status": "BUY_ACTIVE",
                    "action_code": "BUMP_VIABLE",
                    "action_text": "BUMP VIABLE",
                    "target_sell": 150.0,
                    "my_price": 90.0,
                    "my_qty": 5,
                    "qty": 5,
                    "escrow": 450.0,
                },
                {
                    "type_id": 587,
                    "order_id": 11,
                    "wallet_source": "corp",
                    "name": "Rifter",
                    "desk_type": "evergreen",
                    "char_status": "BUY_ACTIVE",
                    "action_code": "BUMP_VIABLE",
                    "action_text": "BUMP VIABLE",
                    "target_sell": 150.0,
                    "my_price": 95.0,
                    "my_qty": 5,
                    "qty": 5,
                    "escrow": 475.0,
                },
                {
                    "type_id": 99999,
                    "name": "Orphan Hull",
                    "desk_type": "evergreen",
                    "char_status": "SELL_ACTIVE",
                    "action_code": "SELL_ACTIVE",
                    "target_sell": 200.0,
                    "target_buy": 100.0,
                    "my_price": 200.0,
                    "my_qty": 3,
                    "qty": 3,
                    "is_orphan_sell": True,
                },
            ],
            [],
            [],
        ))
    monkeypatch.setattr(v2_order_advisor, "_get_hangar_buy_cancel_reasons", lambda *args, **kwargs: {})
    monkeypatch.setattr(v2_order_advisor, "get_cost_basis_map", lambda *args, **kwargs: {99999: {"unit_cost": 100.0}})
    monkeypatch.setattr(v2_order_advisor, "load_market_prices_cache", lambda: {
        "587": {"top_buy": 100.0, "lowest_ask": 150.0},
        "99999": {"top_buy": 120.0, "lowest_ask": 170.0},
    })

    import services.storage as storage_mod
    monkeypatch.setattr(storage_mod, "load_merged_orders", lambda mode="hybrid": merged_orders)

    actions = v2_order_advisor.v2_get_order_actions(desk="all", refresh_live=False)

    buy_sources = {b["order_id"]: b["wallet_source"] for b in actions["buy_bumps"]}
    assert buy_sources == {10: "personal", 11: "corp"}
    assert any(s["order_id"] == 20 and s["wallet_source"] == "corp" for s in actions["sell_bumps"])


def test_calculate_performance_merges_personal_and_corp_txs(tmp_path, monkeypatch):
    perf_file = tmp_path / "perf.json"
    monkeypatch.setattr(accounting, "PERF_CACHE_FILE", str(perf_file))
    monkeypatch.setattr(accounting, "resolve_type_ids", lambda tids: {587: "Rifter"})

    import services.esi as esi_mod
    monkeypatch.setattr(esi_mod, "fetch_active_wallet_transactions", lambda mode="hybrid": [
        {"date": "2026-12-10T10:00:00Z", "type_id": 587, "is_buy": True, "quantity": 2, "unit_price": 100.0, "wallet_source": "personal"},
        {"date": "2026-12-12T10:00:00Z", "type_id": 587, "is_buy": False, "quantity": 2, "unit_price": 150.0, "wallet_source": "corp"},
    ])

    perf = accounting.calculate_performance()
    assert perf is not None
    assert perf["kpis"]["trade_income_30d"] == pytest.approx(300.0)
    assert perf["kpis"]["trade_purchases_30d"] == pytest.approx(200.0)


def test_dashboard_state_uses_merged_orders_and_active_wallet(monkeypatch):
    monkeypatch.setattr(dashboard, "load_merged_orders", lambda mode="hybrid": {
        "buys": {},
        "sells": {},
        "count": 7,
        "total_escrow": 1.25e9,
    })
    monkeypatch.setattr(dashboard, "get_annotated_desks", lambda orders: ([], [], []))
    monkeypatch.setattr(dashboard, "load_sso_tokens", lambda: {"character_name": "Hippie Father", "character_id": 123})
    monkeypatch.setattr(dashboard, "fetch_active_wallet_balance", lambda mode="hybrid": 5.0e9)
    monkeypatch.setattr(dashboard, "v2_get_order_actions", lambda desk="all", refresh_live=False: {
        "bump_count": 1,
        "cancel_count": 0,
        "total_actions": 1,
    })
    monkeypatch.setattr(dashboard, "load_performance", lambda: {})
    monkeypatch.setattr(dashboard, "load_sniper_deals", lambda: [])
    monkeypatch.setattr(dashboard, "get_last_ledger_run_time", lambda: "never")
    monkeypatch.setattr(dashboard, "get_last_sniper_run_time", lambda: "never")

    state = dashboard.build_dashboard_state()
    assert state["character"]["orders_count"] == 7
    assert state["character"]["total_escrow"] == pytest.approx(1.25e9)
    assert state["metrics"]["liquid_reserve"] == pytest.approx(5.0e9)

def test_audit_missing_buys_excludes_corp_active_buy_orders(monkeypatch):
    from workflows import buy_orders

    merged_orders = {
        "buys": {
            "53299": [
                {
                    "order_id": 7497817452,
                    "price": 289_700_000.0,
                    "volume_remain": 4,
                    "volume_total": 4,
                    "escrow": 1_158_800_000.0,
                    "wallet_source": "corp",
                    "division": 3,
                }
            ]
        },
        "sells": {},
        "count": 1,
        "total_escrow": 1_158_800_000.0,
    }
    market_prices = {
        "53299": {"top_buy": 289_700_000.0, "lowest_ask": 474_300_000.0},
        "587": {"top_buy": 140_000_000.0, "lowest_ask": 180_000_000.0},
    }

    captured = {}

    def fake_get_annotated_desks(orders, prices=None):
        captured["orders"] = orders
        captured["prices"] = prices
        tac = [
            {
                "type_id": 53299,
                "name": "Zirnitra Blueprint Data Vault",
                "desk_type": "tactical",
                "char_status": "BUY_ACTIVE",
                "qty": 4,
                "target_buy": 292_000_000.0,
                "target_sell": 408_700_000.0,
            },
            {
                "type_id": 587,
                "name": "Rifter",
                "desk_type": "tactical",
                "char_status": "UNPLACED",
                "qty": 5,
                "target_buy": 140_000_000.0,
                "target_sell": 180_000_000.0,
            },
        ]
        return [], tac, []

    monkeypatch.setattr(buy_orders, "WALLET_MODE", "hybrid")
    monkeypatch.setattr(buy_orders, "load_merged_orders", lambda mode="hybrid": merged_orders)
    monkeypatch.setattr(buy_orders, "load_market_prices_cache", lambda: market_prices)
    monkeypatch.setattr(buy_orders, "get_annotated_desks", fake_get_annotated_desks)
    monkeypatch.setattr(
        buy_orders,
        "fetch_station_book_top",
        lambda tid: (tid, 140_000_000.0, 180_000_000.0) if tid == 587 else (tid, 289_700_000.0, 474_300_000.0),
    )

    res = buy_orders.audit_missing_buys(desk="tactical")

    assert captured["orders"] == merged_orders
    assert captured["prices"] == market_prices
    assert [it["type_id"] for it in res["items"]] == [587]
    assert "Zirnitra Blueprint Data Vault" not in res["multibuy_text"]

def test_fifo_matches_across_personal_and_corp_buy_orders(tmp_path, monkeypatch):
    """
    Verifies FIFO consumes personal buys before later corp buys across chronological
    sells, and that remaining unconsumed FIFO cost basis reflects the corp lots.
    """
    from services import accounting, market

    perf_file = tmp_path / "perf.json"
    monkeypatch.setattr(accounting, "PERF_CACHE_FILE", str(perf_file))
    monkeypatch.setattr(accounting, "resolve_type_ids", lambda tids: {36912: "Antipharmakon Aeolis"})

    # Timeline for type_id 36912:
    # 1. Personal buy: 2 @ 20.0M (40.0M)
    # 2. Corp buy:     4 @  6.732M (26.928M)
    # 3. Sell:         3 @  8.5M  -> FIFO consumes all 2 personal @ 20.0M + 1 corp @ 6.732M
    # Remaining FIFO inventory: 3 corp units @ 6.732M each
    merged_txs = [
        {
            "date": "2026-12-20T10:00:00Z",
            "type_id": 36912,
            "is_buy": True,
            "quantity": 2,
            "unit_price": 20_000_000.0,
            "wallet_source": "personal",
        },
        {
            "date": "2026-12-23T19:23:00Z",
            "type_id": 36912,
            "is_buy": True,
            "quantity": 4,
            "unit_price": 6_732_000.0,
            "wallet_source": "corp",
        },
        {
            "date": "2026-12-24T08:00:00Z",
            "type_id": 36912,
            "is_buy": False,
            "quantity": 3,
            "unit_price": 8_500_000.0,
            "wallet_source": "personal",
        },
    ]

    import services.esi as esi_mod

    monkeypatch.setattr(esi_mod, "fetch_active_wallet_transactions", lambda mode="hybrid": merged_txs)
    perf = accounting.calculate_performance()
    assert perf is not None
    assert perf["kpis"]["trade_income_30d"] == pytest.approx(3 * 8_500_000.0)
    assert perf["kpis"]["trade_purchases_30d"] == pytest.approx(40_000_000.0 + 26_928_000.0)

    # Remaining FIFO buy-lot average in market.py should reflect only the 3 corp units left
    monkeypatch.setattr(market, "WALLET_MODE", "hybrid")
    monkeypatch.setattr(market, "fetch_active_wallet_transactions", lambda mode="hybrid": merged_txs)

    remaining = market._query_remaining_fifo_buys([36912])
    assert 36912 in remaining
    assert remaining[36912] == pytest.approx(6_732_000.0)

    cost_map = market.get_cost_basis_map([36912], {})
    assert cost_map[36912]["source"] == "FIFO_WALLET"
    assert cost_map[36912]["unit_cost"] == pytest.approx(6_732_000.0)

    