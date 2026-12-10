#!/usr/bin/env bash
# Deploy the latest main, or roll back to the previous build.
#
#   ./update.sh             pull main, back up, build, restart, smoke-test
#   ./update.sh --rollback  return to the images that were running before
#
# Every build is tagged with its commit, and the previous tag is remembered in
# .previous-tag, so a rollback is a restart on images already on disk - no
# rebuild, no network.
set -euo pipefail
cd "$(dirname "$0")"

current_tag() { cat .current-tag 2>/dev/null || echo latest; }

smoke_test() {
  # shellcheck disable=SC1091
  local api_domain
  api_domain=$(grep -E '^API_DOMAIN=' .env | cut -d= -f2-)
  for _ in $(seq 1 30); do
    if curl -fsS --max-time 5 "https://$api_domain/readyz" >/dev/null 2>&1; then
      echo "==> https://$api_domain/readyz is ready"
      return 0
    fi
    sleep 2
  done
  echo "==> https://$api_domain/readyz did not become ready" >&2
  docker compose logs --tail 40 api >&2 || true
  return 1
}

if [[ ${1:-} == "--rollback" ]]; then
  previous=$(cat .previous-tag 2>/dev/null || true)
  [[ -n $previous ]] || { echo "No previous build recorded." >&2; exit 1; }
  echo "==> Rolling back to $previous"
  IMAGE_TAG=$previous docker compose up -d --no-build api web
  echo "$(current_tag)" >.previous-tag
  echo "$previous" >.current-tag
  smoke_test
  exit $?
fi

echo "==> Fetching main"
git -C .. fetch --quiet origin main
git -C .. checkout --quiet --detach origin/main
tag=$(git -C .. rev-parse --short HEAD)

if [[ $tag == "$(current_tag)" ]]; then
  echo "==> Already running $tag"
  exit 0
fi

echo "==> Backing up the database first"
./backup.sh

echo "==> Building $tag"
IMAGE_TAG=$tag docker compose build

echo "==> Restarting on $tag"
# A restart ends any review streaming right now; it is recorded as
# interrupted and can be run again from the history list.
IMAGE_TAG=$tag docker compose up -d api web
current_tag >.previous-tag
echo "$tag" >.current-tag

if ! smoke_test; then
  echo "==> The new build is not healthy. Roll back with: ./update.sh --rollback" >&2
  exit 1
fi
echo "==> Deployed $tag. Now check sign-in, a review and history in a browser."
