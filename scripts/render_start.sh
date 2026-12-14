#!/usr/bin/env bash
# Start command for the Render FREE demo trial (see docs/DEPLOYMENT.md, section 8).
# The free filesystem is ephemeral, so on every cold start this builds a separate DEMO database from the labelled
# synthetic sample in data/sample (never real data), then runs gunicorn with ONE worker (rate limits and the model are per process).
#
# SAFETY: every location this script uses is FIXED under /tmp/horoof. HOROOF_* variables that could point at other data
# (HOROOF_DB, HOROOF_INSTANCE_DIR, HOROOF_ARTIFACT_DIR, HOROOF_DATA_DIR, ...) are discarded, not honoured, so a shell that
# points at a real database can never make this script open, migrate or overwrite it.
set -euo pipefail
cd "$(dirname "$0")/.."

DEMO_ROOT=/tmp/horoof

# 1) Keep only the settings the Render service legitimately provides; drop every other HOROOF_* variable.
ALLOWED=" HOROOF_SECRET_KEY HOROOF_HTTPS HOROOF_HSTS_SECONDS HOROOF_TRUSTED_PROXIES HOROOF_COVER_MODE HOROOF_PUBLIC_URL "
for name in $(compgen -e | grep '^HOROOF_' || true); do
  case "$ALLOWED" in *" $name "*) ;; *) unset "$name" ;; esac
done

# 2) Fixed demo locations.
export HOROOF_DATA_MODE=demo
export HOROOF_INSTANCE_DIR="$DEMO_ROOT/instance"
export HOROOF_DB="$DEMO_ROOT/instance/horoof_demo.db"
export HOROOF_ARTIFACT_DIR="$DEMO_ROOT/artifacts"
export HOROOF_LOG_DIR="$DEMO_ROOT/logs"
export HOROOF_COVER_DIR="$DEMO_ROOT/covers"
export HOROOF_COVER_MANIFEST="$DEMO_ROOT/instance/cover_manifest.json"

# 3) Refuse symlinked or otherwise redirected locations (a link under /tmp/horoof could lead to real data).
if [ -L "$DEMO_ROOT" ]; then echo "refused: $DEMO_ROOT is a symbolic link" >&2; exit 1; fi
mkdir -p "$HOROOF_INSTANCE_DIR" "$HOROOF_ARTIFACT_DIR" "$HOROOF_LOG_DIR" "$HOROOF_COVER_DIR"
for p in "$DEMO_ROOT" "$HOROOF_INSTANCE_DIR" "$HOROOF_ARTIFACT_DIR" "$HOROOF_LOG_DIR" "$HOROOF_COVER_DIR" \
         "$HOROOF_DB" "$HOROOF_DB-wal" "$HOROOF_DB-shm" "$HOROOF_COVER_MANIFEST"; do
  if [ -L "$p" ] || [ "$(realpath -m "$p")" != "$p" ]; then
    echo "refused: $p is redirected (symbolic link); the demo may only use real paths under $DEMO_ROOT" >&2; exit 1
  fi
done

if [ ! -s "$HOROOF_DB" ]; then
  python manage.py setup
fi
exec gunicorn --workers 1 --threads 4 --timeout 120 --bind "0.0.0.0:${PORT:-10000}" "horoof:create_app()"
