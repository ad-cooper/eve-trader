import os
import json
import pandas as pd

from constants import (
    CORP_ORDERS_CACHE_FILE,
    LEDGER_DIR,
    MARKET_CACHE_FILE,
    ORDERS_CACHE_FILE,
    WALLET_MODE
)

def read_json(path: str, default=None):
    """Safely reads a JSON file, returning `default` if missing or malformed."""
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)

def write_json(path: str, data, indent: int | None = 2) -> bool:
    """Writes JSON to `path`, creating parent directories if needed."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=indent)
    return True

def read_csv_records(path: str) -> list[dict]:
    """Safely reads a CSV file as a list of row dicts, returning [] if missing or empty."""
    if not os.path.exists(path):
        return []
    return pd.read_csv(path).to_dict(orient="records")

def load_market_prices_cache() -> dict:
    """Safely loads the cached live market prices JSON."""
    return read_json(MARKET_CACHE_FILE, default={})

def load_sniper_deals() -> list:
    data = read_json("ledgers/sniper_deals.json", default=[])
    return data if isinstance(data, list) else data.get("deals", [])


def load_desk_csv(filename: str) -> list[dict]:
    return read_csv_records(os.path.join(LEDGER_DIR, filename))

def load_all_desk_ledgers() -> dict[str, list[dict]]:
    return {
        "evergreen": load_desk_csv("evergreen_ledger.csv"),
        "tactical": load_desk_csv("tactical_ledger.csv"),
        "hold": load_desk_csv("hold_ledger.csv"),
    }

def load_cached_orders() -> dict:
    return read_json(ORDERS_CACHE_FILE, default={"buys": {}, "sells": {}, "count": 0, "total_escrow": 0.0})

def get_desk_claimed_type_ids(include_active_orders: bool = True) -> set[int]:
    """Returns all type_ids currently managed by Jita desks (CSVs + active Jita orders)."""
    tids: set[int] = set()
    for fname in ("evergreen_ledger.csv", "tactical_ledger.csv", "hold_ledger.csv"):
        for row in load_desk_csv(fname):
            if row.get("type_id"):
                try:
                    tids.add(int(row["type_id"]))
                except (ValueError, TypeError):
                    pass
    if include_active_orders:
        orders = load_cached_orders() or {}
        for bucket in ("buys", "sells"):
            for k in (orders.get(bucket) or {}).keys():
                if str(k).isdigit():
                    tids.add(int(k))
    return tids

def load_cached_corp_orders() -> dict:
    return read_json(
        CORP_ORDERS_CACHE_FILE,
        default={"buys": {}, "sells": {}, "count": 0, "total_escrow": 0.0},
    )

def load_merged_orders(mode: str = WALLET_MODE) -> dict:
    char_orders = load_cached_orders() if mode in ("personal", "hybrid") else {}
    corp_orders = load_cached_corp_orders() if mode in ("corp", "hybrid") else {}

    merged = {"buys": {}, "sells": {}, "count": 0, "total_escrow": 0.0}
    seen_order_ids = set()

    for source_label, payload in (("personal", char_orders), ("corp", corp_orders)):
        if not isinstance(payload, dict):
            continue
        for side in ("buys", "sells"):
            side_map = payload.get(side) or {}
            for tid_str, entry in side_map.items():
                entries = entry if isinstance(entry, list) else [entry]
                for o in entries:
                    oid = o.get("order_id")
                    if oid is not None and oid in seen_order_ids:
                        continue
                    if oid is not None:
                        seen_order_ids.add(oid)
                    tagged = dict(o)
                    tagged.setdefault("wallet_source", source_label)
                    merged[side].setdefault(str(tid_str), []).append(tagged)
                    merged["count"] += 1
                    if side == "buys":
                        merged["total_escrow"] += float(tagged.get("escrow") or 0.0)

    return merged