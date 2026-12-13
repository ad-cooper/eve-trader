import pytest


def _install_common_mocks(monkeypatch, oa):
    import services.v2_order_advisor as v2_mod
    import services.storage as storage_mod
    import services.market as market_mod
    import services.sde as sde_mod
    import services.esi as esi_mod
    import services.exclusions as exclusions_mod

    eg_rows = [
        {
            "type_id": 1001,
            "name": "Viable Buy Bump Item",
            "desk_type": "evergreen",
            "char_status": "BUY_ACTIVE",
            "action_code": "BUMP_VIABLE",
            "action_text": "BUMP VIABLE (+8.2%)",
            "my_price": 90_000_000.0,
            "my_qty": 2,
            "escrow": 180_000_000.0,
            "target_buy": 91_000_000.0,
            "target_sell": 105_000_000.0,
        },
        {
            "type_id": 1002,
            "name": "Overpriced Buy Cancel Item",
            "desk_type": "evergreen",
            "char_status": "BUY_ACTIVE",
            "action_code": "CANCEL_OVERPRICED",
            "action_text": "OVERBID (0.4% MARGIN - CANCEL)",
            "my_price": 99_000_000.0,
            "my_qty": 3,
            "escrow": 297_000_000.0,
            "target_buy": 95_000_000.0,
            "target_sell": 105_000_000.0,
        },
        {
            "type_id": 1003,
            "name": "Undercut Sell Item",
            "desk_type": "evergreen",
            "char_status": "SELL_ACTIVE",
            "action_code": "SELL_ACTIVE",
            "my_price": 115_000_000.0,
            "my_qty": 4,
            "target_buy": 95_000_000.0,
            "target_sell": 115_000_000.0,
        },
    ]

    orders_data = {
        "buys": {
            "1001": {"price": 90_000_000.0, "volume_remain": 2, "volume_total": 2, "escrow": 180_000_000.0},
            "1002": {"price": 99_000_000.0, "volume_remain": 3, "volume_total": 3, "escrow": 297_000_000.0},
        },
        "sells": {
            "1003": {"price": 115_000_000.0, "volume_remain": 4, "volume_total": 4},
        },
    }

    prices_data = {
        "1001": {"top_buy": 91_000_000.0, "lowest_ask": 105_000_000.0},
        "1002": {"top_buy": 99_500_000.0, "lowest_ask": 105_000_000.0},
        "1003": {"top_buy": 95_000_000.0, "lowest_ask": 112_000_000.0},
    }

    cost_basis = {1003: {"unit_cost": 95_000_000.0, "source": "WALLET"}}
    empty_blacklist = (set(), set(), {})

    modules = (oa, v2_mod, storage_mod, market_mod, sde_mod, esi_mod, exclusions_mod)
    for mod in modules:
        monkeypatch.setattr(mod, "get_annotated_desks", lambda *args, **kwargs: (eg_rows, [], []), raising=False)
        monkeypatch.setattr(mod, "load_cached_orders", lambda: orders_data, raising=False)
        monkeypatch.setattr(mod, "load_market_prices_cache", lambda: prices_data, raising=False)
        monkeypatch.setattr(mod, "load_active_blacklist", lambda: empty_blacklist, raising=False)
        monkeypatch.setattr(mod, "load_cached_assets", lambda *args, **kwargs: [], raising=False)
        monkeypatch.setattr(mod, "resolve_type_ids", lambda tids: {int(t): f"Type {t}" for t in tids}, raising=False)
        monkeypatch.setattr(mod, "get_cost_basis_map", lambda tids, _: cost_basis, raising=False)
        monkeypatch.setattr(mod, "get_hold_desk_params", lambda tids, nm, hm: {}, raising=False)

@pytest.mark.skip(reason="Disabled after v2 migration")
@pytest.mark.parametrize("desk", ["all", "evergreen", "tactical", "hold"])
def test_get_order_actions_v1_and_v2_match_identically(monkeypatch, desk):
    import workflows.order_actions as oa

    _install_common_mocks(monkeypatch, oa)

    v1_res = oa.get_order_actions(desk=desk, refresh_live=False, version="v1")
    v2_res = oa.get_order_actions(desk=desk, refresh_live=False, version="v2")

    assert v2_res == v1_res