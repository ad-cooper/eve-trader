import sys
import subprocess
from datetime import datetime, timezone


def run_daily_ledger_rebuild() -> tuple[bool, str | None]:
    """
    Executes the manual/scripted ledger rebuild:
      1. Sync market history / Fuzzwork data into DuckDB
      2. Run the dynamic multi-desk waterfall (Hold -> Tactical -> Evergreen)
    """
    try:
        subprocess.run(["python3", "scripts/sync_market_data.py"], check=False)
        subprocess.run(
            ["python3", "scripts/generate_ledgers.py", "--desk", "all", "--capital", "auto"],
            check=True,
        )
        return True, datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except Exception as e:
        print(f"[!] Daily ledger rebuild failed: {e}")
        return False, None


if __name__ == "__main__":
    ok, ts = run_daily_ledger_rebuild()
    if ok:
        print(f"[+] Daily pipeline completed successfully at {ts}")
        sys.exit(0)
    sys.exit(1)