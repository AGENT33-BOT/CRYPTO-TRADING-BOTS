#!/usr/bin/env python3
"""Run the BTC probability + edge engine and optionally route one ticket to executor.

This replaces the old profit_hunter-only BTC submitter. Safety notes:
- Scope remains KXBTCD-* only inside btc_probability_engine.py.
- No direct Kalshi orders are placed here.
- The guarded executor is called only when --execute is used, and live orders still
  require AUTO_TRADE_ENABLED=true and DRY_RUN=false in .env.
"""
import argparse
import json

import btc_probability_engine as engine


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--execute", action="store_true", help="Submit top approved BTC ticket through guarded executor; DRY_RUN still blocks live orders.")
    args = ap.parse_args()
    print(json.dumps(engine.run_scan(execute=args.execute), indent=2, default=str))


if __name__ == "__main__":
    main()
