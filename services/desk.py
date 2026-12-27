from dataclasses import dataclass, field
import os
import pandas as pd

import constants
from services.analytics_db import record_ledger_history_snapshot
from services.desk_config import DESK_PROFILES, DeskProfile
from services.storage import read_json

@dataclass
class Desk:
    desk_type: str
    profile: DeskProfile = field(init=False)
    _positions_cache: tuple[dict, dict, dict, dict] | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        self.desk_type = str(self.desk_type or "evergreen").strip().lower()
        self.profile = self.get_desk_profile(self.desk_type)

    @staticmethod
    def get_desk_profile(desk_type: str | None) -> DeskProfile:
        """Case-insensitive lookup for a DeskProfile, defaulting to 'evergreen'."""
        key = str(desk_type or "evergreen").strip().lower()
        return DESK_PROFILES.get(key, DESK_PROFILES["evergreen"])

    @property
    def ratio(self) -> float:
        return self.profile.ratio

    @property
    def ledger_dir(self) -> str:
        return constants.OUTPUT_DIR

    @property
    def ledger_path(self) -> str:
        return os.path.join(self.ledger_dir, f"{self.desk_type}_ledger.csv")

    @property
    def ledger_path(self) -> str:
        return os.path.join(self.ledger_dir, f"{self.desk_type}_ledger.csv")

    def max_line_cap(self, scale_factor: float = 1.0) -> float:
        return self.profile.max_line_cap * scale_factor

    def claimed_ids_from_csv(self) -> set[int]:
        if not os.path.exists(self.ledger_path):
            return set()
        df = pd.read_csv(self.ledger_path)
        return set(df["type_id"].dropna().astype(int).tolist())

    def existing_state(self) -> tuple[list[int], float]:
        if not os.path.exists(self.ledger_path):
            return [], 0.0
        df_existing = pd.read_csv(self.ledger_path)
        if df_existing.empty or "type_id" not in df_existing.columns:
            return [], 0.0
        ids = df_existing["type_id"].dropna().astype(int).tolist()
        cap = float(df_existing["capital"].fillna(0.0).sum()) if "capital" in df_existing.columns else 0.0
        return ids, cap

    def load_positions(self, refresh: bool = False) -> tuple[dict, dict, dict, dict]:
        if self._positions_cache is not None and not refresh:
            return self._positions_cache

        odata = read_json("ledgers/character_orders.json") or {}
        buys = {int(k): v for k, v in (odata.get("buys") or {}).items() if str(k).isdigit()}
        sells = {int(k): v for k, v in (odata.get("sells") or {}).items() if str(k).isdigit()}

        assets: dict[int, int] = {}
        adata = read_json("ledgers/character_assets.json")
        if isinstance(adata, list):
            for row in adata:
                tid = row.get("type_id")
                if tid is not None:
                    assets[int(tid)] = assets.get(int(tid), 0) + int(row.get("quantity", 1))

        prior_desks: dict[int, str] = {}
        for dname in DESK_PROFILES:
            prior_path = os.path.join(self.ledger_dir, f"{dname}_ledger.csv")
            if os.path.exists(prior_path):
                pdf = pd.read_csv(prior_path)
                for tid in pdf["type_id"].dropna().astype(int).tolist():
                    prior_desks[int(tid)] = dname

        self._positions_cache = (buys, sells, assets, prior_desks)
        return self._positions_cache

    def persist_ledger(
        self,
        ledger_rows: list[dict],
        allocated_cap: float,
        budget: float,
        snapshot_time=None,
    ) -> None:
        os.makedirs(self.ledger_dir, exist_ok=True)
        df_ledger = pd.DataFrame(ledger_rows)
        df_ledger.to_csv(self.ledger_path, index=False)
        print(
            f"[+] Saved {len(ledger_rows)} lines to {self.ledger_path} "
            f"(Allocated: {allocated_cap/1e9:.2f}B / {budget/1e9:.2f}B)"
        )
        if df_ledger.empty:
            return
        try:
            record_ledger_history_snapshot(
                df_ledger=df_ledger,
                desk_type=self.desk_type,
                snapshot_time=snapshot_time,
            )
        except Exception as e:
            print(f"[!] Failed to log history to DuckDB: {e}")