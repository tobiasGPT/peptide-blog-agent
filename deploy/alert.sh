#!/usr/bin/env bash
#
# Alert dispatcher for peptide-blog-agent observability.
#
# Invoked by the OnFailure= hook of BOTH the run unit and the watchdog unit, so
# it fires for two distinct failure classes:
#   * peptide-blog-agent.service          -> a scheduled run started and crashed
#   * peptide-blog-agent-watchdog.service -> the dead-man's-switch tripped
#                                            (no healthy run in ~4h)
#
# $1 = the failed unit name (passed as %i by the templated alert unit).
#
# Delivery: POST a plain-text body to $ALERT_WEBHOOK_URL. This works as-is with
# ntfy.sh (https://ntfy.sh/<your-topic>) and most text-accepting webhooks. If
# the var is unset, the alert still lands in the journal — alerting must degrade,
# never disappear.
#
# NOTE: no `set -e`. Alerting itself must never hard-fail (that would just create
# a second failure with nobody to tell).
set -uo pipefail

UNIT="${1:-peptide-blog-agent.service}"
HOST="$(hostname 2>/dev/null || echo unknown-host)"
WHEN="$(date -u +'%Y-%m-%dT%H:%M:%SZ')"

# Last few log lines from the failed unit for context (best-effort).
LOGS="$(journalctl -u "${UNIT}" -n 15 --no-pager -o cat 2>/dev/null || true)"

MSG="🚨 ${UNIT} failed on ${HOST} at ${WHEN}

${LOGS}"

# Always record it in the journal (survives even with no webhook configured).
echo "ALERT: ${UNIT} failed on ${HOST} at ${WHEN}"

if [[ -n "${ALERT_WEBHOOK_URL:-}" ]]; then
  if curl -fsS --max-time 15 \
        -H "Title: peptide-blog-agent: ${UNIT} failed" \
        -H "Priority: high" \
        -H "Tags: rotating_light" \
        -d "${MSG}" \
        "${ALERT_WEBHOOK_URL}" >/dev/null 2>&1; then
    echo "  alert POSTed to ALERT_WEBHOOK_URL"
  else
    echo "  alert webhook POST failed (non-fatal) — check ALERT_WEBHOOK_URL"
  fi
else
  echo "  ALERT_WEBHOOK_URL unset — alert is journal-only. Set it in .env for a push."
fi

exit 0
