#!/usr/bin/env bash
# Scheduled refresh for the Payment Request - SC Inventory - International app.
#
# Friday 08:05 and Monday 12:05 AWST - after the team updates ETAs in Cin7; SC
# then updates the app by Monday 13:00 for the Tuesday pay run (Phoenix, 2 Nov
# 2026; was Mon + Wed 13:00).
# (Each run reads the forwarder ETAs from the Order Department's Cin7 notes
#  itself - it no longer waits for the Shipment Schedule's Mon + Thu 14:00 re-read.)
# Prod runs UTC and AWST = UTC+8, so 08:05 AWST Fri = 00:05 UTC Fri and
# 12:05 AWST Mon = 04:05 UTC Mon. Five past, not on the hour: po-gateway calls
# Cin7 every 15 min, and on 13 Nov 2026 the 08:00 run was refused (HTTP 429):
#   5 0 * * 5  /srv/team/sc/payment-request/refresh-payment.sh
#   5 4 * * 1  /srv/team/sc/payment-request/refresh-payment.sh
#
# POs come through po-gateway, which serves Retail Pro's purchase orders from a copy
# it pulls every 4 hours. Before reading, ask it for Retail Pro's latest
# (run-sync.sh rp-now): on 14 Dec 2026 the 12:05 refresh got the ~09:30 copy and
# showed 7 Dec forwarder ETAs on three POs Elrina had updated at 09:50-10:44
# (Idelyn). If that pull fails, the refresh carries on with the copy there is.
#
# Payment terms are re-read from master-data on the Monday run (weekly).
# Verifies the payload actually moved rather than trusting the exit code.
set -uo pipefail
cd "$(dirname "$0")" || exit 1

LOG=refresh.log
C=payment-request-app-1
say(){ echo "[$(date -u +%FT%TZ)] $*" >> "$LOG"; }

say "=== scheduled refresh start ==="
BEFORE=$(stat -c %Y Outputs/report_payload.json 2>/dev/null || echo 0)

# People's edits are the one thing Cin7 cannot rebuild: snapshot the ledger first
# (SQLite online backup, safe while the app is writing), keep 60 copies.
mkdir -p backup
docker exec "$C" python -c "import sqlite3; s=sqlite3.connect('/app/Outputs/ledger.db'); d=sqlite3.connect('/app/Outputs/ledger.backup.tmp'); s.backup(d); d.close(); s.close()"   && mv -f Outputs/ledger.backup.tmp "backup/ledger_$(TZ=Australia/Perth date +%Y-%m-%d_%H%M).db"   && say "ok: ledger backup" || say "WARNING: ledger backup failed"
ls -1t backup/ledger_*.db 2>/dev/null | tail -n +61 | xargs -r rm -f

GATEWAY_SYNC=${GATEWAY_SYNC:-/srv/team/sc/po-gateway/run-sync.sh}
if [ -x "$GATEWAY_SYNC" ]; then
  if "$GATEWAY_SYNC" rp-now; then say "ok: Retail Pro pulled now (po-gateway rp-now)"
  else say "WARNING: po-gateway rp-now failed - reading the gateway's last Retail Pro copy"; fi
else
  say "WARNING: $GATEWAY_SYNC not found - reading the gateway's last Retail Pro copy"
fi

TERMS=""
[ "$(TZ=Australia/Perth date +%u)" = "1" ] && TERMS="--refresh-terms"

for step in "update_cache.py $TERMS" "build_report.py"; do
  # shellcheck disable=SC2086
  if ! docker exec "$C" python /app/Outputs/$step >> "$LOG" 2>&1; then
    say "FAILED: $step"
    exit 1
  fi
  say "ok: $step"
done

AFTER=$(stat -c %Y Outputs/report_payload.json 2>/dev/null || echo 0)
if [ "$AFTER" -le "$BEFORE" ]; then
  say "WARNING: report_payload.json did not change - treating as a failed run"
  exit 1
fi
# Keep 12 weeks of dated workbooks.
find Outputs -maxdepth 1 -name 'Payment Request - SC Inventory - International *.xlsx' -mtime +84 -delete
say "=== refresh complete, payload rebuilt ==="
