#!/usr/bin/env bash
set -euo pipefail

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

usage() {
  cat >&2 <<'EOF'
usage: wait-for-required-ci.sh \
  --repo <owner/repository> \
  --workflow <workflow-file> \
  --sha <40-character-commit> \
  [--wait]
EOF
  exit 2
}

repository=""
workflow=""
target_sha=""
wait_for_completion=false
while [[ $# -gt 0 ]]; do
  case "$1" in
    --repo) repository="${2:-}"; shift 2 ;;
    --workflow) workflow="${2:-}"; shift 2 ;;
    --sha) target_sha="${2:-}"; shift 2 ;;
    --wait) wait_for_completion=true; shift ;;
    *) usage ;;
  esac
done

[[ "$repository" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || usage
[[ "$workflow" =~ ^[A-Za-z0-9_.-]+\.ya?ml$ ]] || usage
[[ "$target_sha" =~ ^[0-9a-f]{40}$ ]] || usage
command -v gh >/dev/null 2>&1 || fail "GitHub CLI is unavailable"

max_attempts="${PUBLISH_CI_MAX_ATTEMPTS:-80}"
poll_seconds="${PUBLISH_CI_POLL_SECONDS:-15}"
[[ "$max_attempts" =~ ^[1-9][0-9]*$ && "$max_attempts" -le 240 ]] ||
  fail "PUBLISH_CI_MAX_ATTEMPTS must be between 1 and 240"
[[ "$poll_seconds" =~ ^[0-9]+$ && "$poll_seconds" -le 60 ]] ||
  fail "PUBLISH_CI_POLL_SECONDS must be between 0 and 60"

[[ "$repository" == "o87110/sub2api-custom-public" && "$workflow" == backend-ci.yml ]] || usage
GITHUB_REPOSITORY="$repository"
# shellcheck source=deploy/release/resolve-required-ci.sh
source "$(dirname "${BASH_SOURCE[0]}")/resolve-required-ci.sh"

for ((attempt = 1; attempt <= max_attempts; attempt++)); do
  run_state="$(find_latest_ci "$target_sha")"
  if [[ -n "$run_state" ]]; then
    IFS=$'\t' read -r \
      run_id status conclusion head_sha head_branch event_type run_attempt \
      <<<"$run_state"
    [[ "$run_id" =~ ^[0-9]+$ ]] ||
      fail "required workflow returned an invalid run ID"
    [[ "$head_sha" == "$target_sha" && "$head_branch" == "main" ]] ||
      fail "required workflow resolved an unexpected revision"

    if [[ "$status" == "completed" ]]; then
      [[ "$conclusion" == "success" ]] ||
        fail "required workflow ${workflow} (${event_type}) completed as ${conclusion}"
      require_successful_ci "$target_sha" "target commit $target_sha"
      exit 0
    fi

    if [[ "$wait_for_completion" != "true" ]]; then
      fail "required workflow ${workflow} (${event_type}) is ${status}/${conclusion}"
    fi
    echo \
      "Waiting for ${workflow} run ${run_id} at ${target_sha} (${status}/${conclusion}), attempt ${attempt}/${max_attempts}." \
      >&2
  else
    if [[ "$wait_for_completion" != "true" ]]; then
      fail "required workflow ${workflow} has no accepted run for ${target_sha}"
    fi
    echo \
      "Waiting for ${workflow} at ${target_sha}, attempt ${attempt}/${max_attempts}." \
      >&2
  fi

  [[ "$attempt" -lt "$max_attempts" ]] ||
    fail "timed out waiting for ${workflow} success at ${target_sha}"
  sleep "$poll_seconds"
done

fail "unreachable CI wait state"
