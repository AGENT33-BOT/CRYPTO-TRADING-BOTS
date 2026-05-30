#!/usr/bin/env bash
# Crypto trader tick — runs every 10min via cron, self-timed to avoid hangs
cd '/c/Users/digim/kalshi-autopilot' || exit 1

out=$(timeout 120 python build_and_run_btc_entries.py --execute 2>&1)
ec=$?

printf '%s\n' "$out" | python /c/Users/digim/AppData/Local/hermes/scripts/format_btc_cron.py

# Report timeout so the cron system knows
if [ "$ec" -eq 124 ]; then
  echo "[WARN] Engine timed out (120s) — partial output shown above"
  exit 0  # still exit 0 so cron doesn't mark it error
fi

exit 0
