#!/usr/bin/env bash
# Menjalankan web (gunicorn) DAN cron pembersihan (supercronic) dalam satu container.
# Jika salah satu berhenti, container ikut berhenti sehingga `restart: unless-stopped` memulihkannya.
set -euo pipefail

APP_DIR="${CLIPPER_APP_DIR:-/app}"
HOST="${CLIPPER_HOST:-0.0.0.0}"
PORT="${CLIPPER_PORT:-5000}"
CRON_EXPR="${CLIPPER_CLEANUP_CRON:-*/15 * * * *}"   # sintaks cron standar (5 kolom)
BACKUP_EXPR="${CLIPPER_BACKUP_CRON-30 3 * * *}"       # kosongkan (CLIPPER_BACKUP_CRON="") untuk mematikan
BACKUP_KEEP="${CLIPPER_BACKUP_KEEP:-7}"
CRONTAB="${TMPDIR:-/tmp}/clipper.crontab"

cd "$APP_DIR"

# jadwal pembersihan hasil render tamu/akun yang kedaluwarsa (lihat CLIPPER_RETENTION_*)
printf '%s cd %s && python manage.py cleanup --quiet\n' "$CRON_EXPR" "$APP_DIR" > "$CRONTAB"
if [ -n "$BACKUP_EXPR" ]; then
  printf '%s cd %s && python manage.py backup --keep %s\n' "$BACKUP_EXPR" "$APP_DIR" "$BACKUP_KEEP" >> "$CRONTAB"
fi
supercronic -test "$CRONTAB"        # gagal cepat bila ekspresi cron salah

python manage.py init-db            # buat/migrasi database SQLite sebelum melayani permintaan

supercronic "$CRONTAB" &
CRON_PID=$!
gunicorn --worker-class gthread --workers 1 --threads 16 --timeout 120 \
         --bind "${HOST}:${PORT}" --access-logfile - app:app &
APP_PID=$!

shutdown() { kill -TERM "$CRON_PID" "$APP_PID" 2>/dev/null || true; }
trap shutdown TERM INT

set +e
wait -n "$CRON_PID" "$APP_PID"
STATUS=$?
shutdown
wait
exit "$STATUS"
