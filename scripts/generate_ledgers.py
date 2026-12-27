#!/usr/bin/env python3
"""
EVE Online Multi-Desk Waterfall Allocator (Dynamic Equity & Cascading Slack)
=============================================================================
Order of Priority:
1. Hold Desk (24% base): Deep cyclical saturation dips (1-3 weeks).
2. Tactical Desk (16% base + Hold slack): High-dump exploration/loot capture (3-5 days).
3. Evergreen Desk (60% base + all remaining slack): Structural workhorses (24-48h).
"""

import argparse
import datetime
import os
import sys

import pandas as pd

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from constants import (
    DEFAULT_FALLBACK_BUDGET,
    DESK_ORDER,
    DUCKDB_PATH,
    SQLITE_PATH,
)
from services.desk_config import BUDGET_FILL_STOP_RATIO
from services.esi import resolve_character_equity
from services.accounting import load_recent_losing_typeids
from services.v3_engine import (
    v3_load_market_universe,
    v3_run_pipeline
)

def resolve_dynamic_budget(capital_arg: str) -> float:
    """
    Resolves total trading budget.
    - If explicit number (e.g. '75.0', '120'): converts billions to ISK (< 1000 treated as billions).
    - If 'auto' (or invalid/empty): resolves wallet + escrow via resolve_character_equity()
      above 1.0e9 ISK, falling back to DEFAULT_FALLBACK_BUDGET.
    """
    if capital_arg and capital_arg.strip().lower() != "auto":
        try:
            val = float(capital_arg)
            return val * 1e9 if val < 1000.0 else val
        except ValueError:
            print(f"[!] Invalid capital argument '{capital_arg}', falling back to auto resolution.")

    min_valid_equity = 1.0e9
    try:
        _, _, total_equity = resolve_character_equity(min_valid_equity=min_valid_equity)
        if float(total_equity or 0.0) > min_valid_equity:
            return float(total_equity)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        print(f"[!] Dynamic equity lookup failed: {exc}")

    print(f"[*] Using fallback budget: {DEFAULT_FALLBACK_BUDGET/1e9:.1f}B ISK")
    return DEFAULT_FALLBACK_BUDGET

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--esi", default=False, help="Enable live ESI book audit (true/false)")
    parser.add_argument("--desk", default="all", choices=["evergreen", "tactical", "hold", "all"])
    parser.add_argument("--capital", default="auto", help="Total portfolio capital in billions or 'auto' (e.g. 50.0, 89.5, 120.0, auto)")
    return parser.parse_args(argv)

def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    total_budget = resolve_dynamic_budget(args.capital)
    check_esi_books = args.esi
    df = v3_load_market_universe()
    market_telemetry = None
    df_enriched = enrich_universe(df, SQLITE_PATH, DUCKDB_PATH)
    target_desks = [d for d in DESK_ORDER if d == args.desk] if args.desk != "all" else list(DESK_ORDER)
    v3_run_pipeline(df_enriched, total_budget, market_telemetry, target_desks, check_esi_books=check_esi_books)

if __name__ == "__main__":
    main(sys.argv[1:])