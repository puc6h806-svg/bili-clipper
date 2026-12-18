#!/usr/bin/env bash
set -uo pipefail

JOB_ID="${1:?usage: publish_queued_job.sh <job_id>}"
SCRIPT_DIR="$(cd -P "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEFAULT_ROOT="$(cd -P "$SCRIPT_DIR/.." && pwd)"
ROOT="${BILI_CLIPPER_ROOT:-$DEFAULT_ROOT}"

if [ -f "$ROOT/.env" ]; then
  set -a
  # shellcheck disable=SC1091
  . "$ROOT/.env"
  set +a
fi

JOBS_DIR="$ROOT/jobs"
JOB_DIR="$JOBS_DIR/$JOB_ID"
LOG="$JOB_DIR/publish.log"

PY="${BILI_CLIPPER_PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x "$ROOT/.venv/bin/python" ]; then
    PY="$ROOT/.venv/bin/python"
  else
    PY="$(command -v python3)"
  fi
fi

CLI="${BILI_CLI_BIN:-$ROOT/bin/bili-clipper}"
RCLONE="${RCLONE_BIN:-$(command -v rclone || true)}"
if [ -z "$RCLONE" ] && [ -x "$ROOT/bin/rclone" ]; then
  RCLONE="$ROOT/bin/rclone"
fi
if [ -z "$RCLONE" ]; then
  echo "ERROR: 未找到 rclone，请安装至 PATH 或在 .env 中配置 RCLONE_BIN。" >&2
  exit 1
fi

RCLONE_CFG="${RCLONE_CONFIG:-$ROOT/.secrets/rclone.conf}"
RCLONE_REMOTE="${RCLONE_REMOTE:-gdrive}"
DEST_ROOT="${GDRIVE_DEST_ROOT:-bili-clipper}"
DEST_ROOT="${DEST_ROOT#/}"
DEST_ROOT="${DEST_ROOT%/}"
REMOTE_JOB_DIR="${RCLONE_REMOTE}:${DEST_ROOT:+$DEST_ROOT/}${JOB_ID}"

ROOT_FOLDER_ID="${GDRIVE_ROOT_FOLDER_ID:-}"
ROOT_ID_FLAGS=()
if [ -n "$ROOT_FOLDER_ID" ]; then
  ROOT_ID_FLAGS=(--drive-root-folder-id "$ROOT_FOLDER_ID")
fi

SYNC_URL="${PORTAL_SYNC_URL:-}"
HEALTH_URL="${PORTAL_HEALTH_URL:-}"
SYNC_TOKEN="${PORTAL_SYNC_TOKEN:-}"

CHUNK_SIZE="${RCLONE_CHUNK_SIZE:-64M}"
BWLIMIT="${RCLONE_BWLIMIT:-100M}"
FILELIST="/tmp/rclone_files_${JOB_ID}.txt"
LOCKFILE="/tmp/bili_clipper_publish.lock"

log() {
  printf '[%s] %s\n' "$(date '+%Y-%m-%d %H:%M:%S')" "$*" | tee -a "$LOG"
}

if [ ! -d "$JOB_DIR" ]; then
  echo "ERROR: 任务目录不存在：$JOB_DIR" >&2
  exit 2
fi

log "=== QUEUED PUBLISH WAIT LOCK: $JOB_ID ==="
exec 9>"$LOCKFILE"
flock -x 9

log "=== QUEUED PUBLISH START (chunk=$CHUNK_SIZE, low-level-retries=120): $JOB_ID ==="

UPLOAD_COMMON_ARGS=(--scope timeline --remote "$RCLONE_REMOTE" --dest-root "$DEST_ROOT" --config "$RCLONE_CFG" --transfers 1)
SHARE_COMMON_ARGS=(--remote "$RCLONE_REMOTE" --dest-root "$DEST_ROOT" --config "$RCLONE_CFG")
PUBLISH_COMMON_ARGS=(--remote "$RCLONE_REMOTE" --dest-root "$DEST_ROOT" --config "$RCLONE_CFG")
if [ -n "$ROOT_FOLDER_ID" ]; then
  UPLOAD_COMMON_ARGS+=(--root-folder-id "$ROOT_FOLDER_ID")
  SHARE_COMMON_ARGS+=(--root-folder-id "$ROOT_FOLDER_ID")
  PUBLISH_COMMON_ARGS+=(--root-folder-id "$ROOT_FOLDER_ID")
fi

if [ ! -f "$JOB_DIR/reports/delivery/upload_manifest.json" ]; then
  log "START optimized rclone pre-sync (chunk=$CHUNK_SIZE, low-level-retries=120, $JOB_ID)"
  "$PY" - "$ROOT/scripts" "$JOB_DIR" "$FILELIST" << 'PYEOF'
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from upload_gdrive import collect_upload_files
files, _ = collect_upload_files(Path(sys.argv[2]), scope="timeline")
Path(sys.argv[3]).write_text("\n".join(f["rel_path"] for f in files) + "\n", encoding="utf-8")
print(f"Prepared {len(files)} timeline files")
PYEOF

  "$RCLONE" --config "$RCLONE_CFG" "${ROOT_ID_FLAGS[@]}" mkdir "$REMOTE_JOB_DIR" >> "$LOG" 2>&1 || true

  nice -n 10 "$RCLONE" --config "$RCLONE_CFG" \
    "${ROOT_ID_FLAGS[@]}" \
    --transfers 1 --checkers 2 \
    --tpslimit 1 --tpslimit-burst 1 \
    --drive-pacer-min-sleep 1s \
    --retries 20 --low-level-retries 120 \
    --drive-chunk-size "$CHUNK_SIZE" \
    --timeout 45s --contimeout 15s --expect-continue-timeout 5s \
    --bwlimit "$BWLIMIT" \
    --stats 15s --stats-log-level NOTICE -vv \
    copy "$JOB_DIR" "$REMOTE_JOB_DIR" \
    --files-from "$FILELIST" >> "$LOG" 2>&1 || {
      log "FAIL optimized rclone copy ($JOB_ID)"
      rm -f "$FILELIST"
      exit 1
    }
  rm -f "$FILELIST"
  log "DONE optimized rclone copy ($JOB_ID), running bili-clipper upload to write manifest"
  nice -n 10 "$CLI" upload "$JOB_DIR" "${UPLOAD_COMMON_ARGS[@]}" >> "$LOG" 2>&1 || {
    log "FAIL bili-clipper upload manifest ($JOB_ID)"
    exit 1
  }
else
  log "UPLOAD already has manifest, running idempotent check/sync ($JOB_ID)"
  nice -n 10 "$CLI" upload "$JOB_DIR" "${UPLOAD_COMMON_ARGS[@]}" >> "$LOG" 2>&1 || {
    log "FAIL idempotent upload ($JOB_ID)"
    exit 1
  }
fi
log "DONE upload ($JOB_ID)"

log "START share-portal ($JOB_ID)"
nice -n 10 "$CLI" share-portal "$JOB_DIR" "${SHARE_COMMON_ARGS[@]}" >> "$LOG" 2>&1 || {
  log "FAIL share-portal ($JOB_ID)"
  exit 1
}
log "DONE share-portal ($JOB_ID)"

log "START site-portal build & publish ($JOB_ID)"
"$CLI" site-portal build >> "$LOG" 2>&1 || { log "FAIL site-portal build"; exit 1; }
if [ -n "$SYNC_URL" ]; then
  PUBLISH_COMMON_ARGS+=(--refresh-url "$SYNC_URL")
fi
nice -n 10 "$CLI" site-portal publish "${PUBLISH_COMMON_ARGS[@]}" >> "$LOG" 2>&1 || {
  log "FAIL site-portal publish"
  exit 1
}
log "DONE site-portal publish ($JOB_ID)"

if [ -n "$HEALTH_URL" ]; then
  if [ -n "$SYNC_TOKEN" ]; then
    curl -fsS -H "Authorization: Bearer $SYNC_TOKEN" "$HEALTH_URL" >> "$LOG" 2>&1 || true
  else
    curl -fsS "$HEALTH_URL" >> "$LOG" 2>&1 || true
  fi
  echo "" >> "$LOG"
fi
log "SITE_PUBLISH_DONE $JOB_ID"
