#!/usr/bin/env bash
# Back up the CodeArmor database, and prove the backup restores.
#
#   ./backup.sh            dump to deploy/backups/, keep the newest 14
#   ./backup.sh --verify   also restore the new dump into a throwaway
#                          Postgres and check the tables and row counts
#
# A backup nobody has restored is a hope, not a backup. Run --verify at least
# once after setup and after any schema change; the nightly cron can skip it.
#
# Copy deploy/backups/ off this machine (Oracle Object Storage, or anywhere):
# a dump that lives only on the server dies with the server.
set -euo pipefail
cd "$(dirname "$0")"

KEEP=14
DIR=backups
STAMP=$(date -u +%Y%m%dT%H%M%SZ)
FILE="$DIR/codearmor-$STAMP.dump"

mkdir -p "$DIR"
chmod 700 "$DIR"

echo "==> Dumping to $FILE"
docker compose exec -T db pg_dump -U codearmor -d codearmor --format=custom --no-owner >"$FILE.partial"
mv "$FILE.partial" "$FILE"
chmod 600 "$FILE"
echo "    $(du -h "$FILE" | cut -f1)"

# Retention: newest $KEEP dumps.
ls -1t "$DIR"/codearmor-*.dump 2>/dev/null | tail -n +$((KEEP + 1)) | xargs -r rm -f

if [[ ${1:-} != "--verify" ]]; then
  exit 0
fi

echo "==> Restoring into a throwaway database to verify"
NAME="codearmor-restore-check-$$"
cleanup() { docker rm -f "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --name "$NAME" -e POSTGRES_PASSWORD=check -e POSTGRES_DB=restore \
  postgres:16.6-bookworm >/dev/null
for _ in $(seq 1 30); do
  docker exec "$NAME" pg_isready -U postgres -d restore >/dev/null 2>&1 && break
  sleep 1
done

docker exec -i "$NAME" pg_restore -U postgres -d restore --no-owner --exit-on-error <"$FILE"

count() {
  docker exec "$1" psql -U "$2" -d "$3" -tAc "SELECT count(*) FROM \"$4\"" | tr -d '[:space:]'
}

status=0
for table in user repository review reviewrun agentrun; do
  live=$(docker compose exec -T db psql -U codearmor -d codearmor -tAc "SELECT count(*) FROM \"$table\"" | tr -d '[:space:]')
  restored=$(count "$NAME" postgres restore "$table")
  # The live count can only have grown since the dump, never shrunk.
  if [[ -z $restored || $restored -gt $live ]]; then
    echo "    $table: restored=$restored live=$live  MISMATCH"
    status=1
  else
    echo "    $table: restored=$restored live=$live  ok"
  fi
done

if [[ $status -eq 0 ]]; then
  echo "==> Backup verified: $FILE restores cleanly"
else
  echo "==> Backup verification FAILED for $FILE" >&2
fi
exit $status
