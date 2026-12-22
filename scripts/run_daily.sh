#!/usr/bin/env bash
# Runs the funding-news check and writes output/daily_record_<date>.html and .csv.
#
# Cron, 8:00 AM India time on weekdays (crontab -e):
#   CRON_TZ=Asia/Kolkata
#   0 8 * * 1-5 /full/path/to/lead-dashboard/scripts/run_daily.sh
# If your cron ignores CRON_TZ, use UTC instead (8:00 IST = 2:30 UTC):
#   30 2 * * 1-5 /full/path/to/lead-dashboard/scripts/run_daily.sh
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p logs
if [ -f .venv/bin/activate ]; then . .venv/bin/activate; fi
{
  echo "=== $(TZ=Asia/Kolkata date '+%Y-%m-%d %H:%M IST')"
  python -m scraper.run "$@"
} >> logs/daily.log 2>&1
