#!/usr/bin/env bash
set -euo pipefail
# Never forward arbitrary options or use the publisher's write path.
[[ $# == 2 && "$1" =~ ^v[0-9]+\.[0-9]+\.[0-9]+-custom\.[0-9]+$ && "$2" =~ ^[0-9a-f]{40}$ ]] ||
  { echo "usage: $0 TAG EXPECTED_MAIN_SHA" >&2; exit 2; }
oid="$(git rev-parse --verify "refs/tags/$1")"
/bin/bash "$(dirname "$0")/wait-for-required-ci.sh" --repo o87110/sub2api-custom-public \
  --workflow backend-ci.yml --sha "$2" >/dev/null
scan="$(gh run list --repo o87110/sub2api-custom-public --workflow security-scan.yml \
  --branch main --commit "$2" --limit 10 --json databaseId,event,status,conclusion \
  --jq '[.[] | select(.event == "push" or .event == "workflow_dispatch")] | first // "missing"')" || scan=unavailable
echo "Security Scan (independent): $scan"
GITHUB_REPOSITORY=o87110/sub2api-custom-public \
  /bin/bash "$(dirname "$0")/publish-release.sh" --verify-only --tag "$1" --tag-ref-oid "$oid" --commit "$2"
