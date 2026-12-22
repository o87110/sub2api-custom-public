#!/usr/bin/env bash
# Explicit local experiment on a trusted Linux checkout. No shared cache or uploads.
set -euo pipefail
cd "$(dirname "$0")/../.."
[[ "$(uname -s)" == Linux && -f backend/internal/web/dist/index.html ]] ||
  { echo "Requires Linux and a verified frontend build" >&2; exit 1; }
sha="$(git rev-parse HEAD)"
[[ "$sha" == "$(git rev-parse refs/remotes/origin/main)" && -z "$(git status --porcelain)" ]]
[[ "$(git remote get-url origin)" =~ ^(git@github.com:|https://github.com/)o87110/sub2api-custom-public(\.git)?$ ]]
[[ "$(git ls-remote origin refs/heads/main | cut -f1)" == "$sha" ]]
(cd backend && /bin/bash ../deploy/tests/verify-go-toolchain.sh)
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
date="$(git show -s --format=%cI HEAD)"
version="$(cat backend/cmd/server/VERSION)-custom.0"
flags="-s -w -X main.Version=$version -X main.Commit=$sha -X main.Date=$date -X main.BuildType=release"
printf 'round\tarch\tmode\tseconds\tsha256\n'
for round in 1 2 3 4 5; do
  for arch in amd64 arm64; do
    cache="$tmp/$round-$arch"
    for mode in cold warm; do
      start=$SECONDS
      GOCACHE="$cache" GOOS=linux GOARCH="$arch" CGO_ENABLED=0 \
        go build -C backend -mod=readonly -tags=embed -ldflags "$flags" -o "$tmp/$mode" ./cmd/server
      printf '%s\t%s\t%s\t%s\t%s\n' "$round" "$arch" "$mode" "$((SECONDS-start))" "$(sha256sum "$tmp/$mode" | cut -d' ' -f1)"
    done
    cmp "$tmp/cold" "$tmp/warm"
  done
done
git diff --exit-code -- backend/go.mod backend/go.sum
