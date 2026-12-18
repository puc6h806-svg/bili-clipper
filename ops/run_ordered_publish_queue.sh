#!/usr/bin/env bash
set -uo pipefail

SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_ROOT="$(cd -P "$SCRIPT_DIR/.." && pwd)"
ROOT="${BILI_CLIPPER_ROOT:-$DEFAULT_ROOT}"

if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

JOBS="$ROOT/jobs"
QUEUE_FILE="${1:-$JOBS/publish_queue.txt}"
LOG="$JOBS/ordered_publish_queue.log"

log() {
  mkdir -p "$JOBS"
  echo "[$(date -Is)] $*" | tee -a "$LOG"
}

declare -A ATTEMPTED=()

while true; do
  NEXT_JID=""
  if [ -f "$QUEUE_FILE" ]; then
    while IFS= read -r raw || [ -n "$raw" ]; do
      line="$(printf '%s' "$raw" | tr -d '\r' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//')"
      [ -z "$line" ] && continue
      case "$line" in \#*) continue ;; esac
      JDIR="$JOBS/$line"
      if grep -q "SITE_PUBLISH_DONE $line" "$JDIR/publish.log" 2>/dev/null; then
        continue
      fi
      if [ -n "${ATTEMPTED[$line]:-}" ]; then
        continue
      fi
      NEXT_JID="$line"
      break
    done < "$QUEUE_FILE"
  fi

  if [ -z "$NEXT_JID" ]; then
    log "ALL_ORDERED_PUBLISH_FINISHED"
    break
  fi

  JDIR="$JOBS/$NEXT_JID"
  log "START ordered publish: $NEXT_JID"
  if bash "$SCRIPT_DIR/publish_queued_job.sh" "$NEXT_JID" >>"$JDIR/publish_nohup.log" 2>&1; then
    ATTEMPTED["$NEXT_JID"]=1
  else
    log "WARN publish exited non-zero: $NEXT_JID (continue next)"
    ATTEMPTED["$NEXT_JID"]=1
  fi
  log "END ordered publish: $NEXT_JID"
done
