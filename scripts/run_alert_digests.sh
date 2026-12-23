#!/usr/bin/env bash
# Run Label Clerk change-alert digests on a schedule. Safe by default: DRY RUN unless ALERTS_LIVE=1 is set explicitly.
#   scripts/run_alert_digests.sh            daily every day, plus weekly on Mondays (UTC)
#   scripts/run_alert_digests.sh daily      daily only
#   scripts/run_alert_digests.sh weekly     weekly only
# Also downgrades expired complimentary Pro trials (run_digests calls keys.expire_trials first).
# Scheduling (NOT set up; needs Caden's OK to deploy): a Fly scheduled machine running this script, e.g.
#   fly machine run <image> --schedule daily --restart no --app labelclerk -- scripts/run_alert_digests.sh
# or an external daily trigger. Until ALERT_EMAIL_TRANSPORT is switched from dry_run and RESEND_API_KEY is set, nothing is emailed.
set -euo pipefail
cd "$(dirname "$0")/.."
WHAT="${1:-auto}"
DRY=(--dry-run)
[ "${ALERTS_LIVE:-0}" = 1 ] && DRY=()
run() { python3 run_pipeline.py alerts --cadence "$1" "${DRY[@]}"; }
case "$WHAT" in
  daily) run daily ;;
  weekly) run weekly ;;
  auto)
    run daily
    if [ "$(date -u +%u)" = 1 ]; then run weekly; fi
    ;;
  *) echo "usage: $0 [auto|daily|weekly]" >&2; exit 2 ;;
esac
