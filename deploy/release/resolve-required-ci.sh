#!/usr/bin/env bash
# Sourced by the trusted waiter and Release preflight. Never filter by success
# before choosing the newest eligible run, including its exact attempt.
find_latest_ci() {
  local commit="$1"
  gh run list \
    --repo "$GITHUB_REPOSITORY" \
    --workflow backend-ci.yml \
    --commit "$commit" \
    --limit 50 \
    --json databaseId,status,conclusion,headSha,headBranch,event,createdAt,attempt \
    --jq '
      map(select(
        (.event == "push" or .event == "workflow_dispatch") and
        .headBranch == "main" and
        .headSha == "'"$commit"'"
      )) |
      sort_by(.createdAt, .databaseId) |
      if length == 0 then
        ""
      else
        last |
        [.databaseId, .status, (.conclusion // "pending"), .headSha, .headBranch, .event, .attempt] |
        @tsv
      end
    '
}

verify_ci_boundaries() {
  local run_id="$1" attempt="$2"
  local boundary_state boundary_status boundary_conclusion
  boundary_state="$(
    gh run view "$run_id" --attempt "$attempt" \
      --repo "$GITHUB_REPOSITORY" \
      --json jobs \
      --jq '.jobs | map(select(.name == "boundaries")) | if length == 1 then [.[0].status, .[0].conclusion] | @tsv else "" end'
  )"
  IFS=$'\t' read -r boundary_status boundary_conclusion <<<"$boundary_state"
  [[ "$boundary_status" == "completed" && "$boundary_conclusion" == "success" ]] ||
    fail "CI run $run_id lacks the successful boundaries job"
}

require_successful_ci() {
  local commit="$1"
  local label="$2"
  local run_state run_id status conclusion head_sha head_branch event_type attempt
  local full_validation_state full_validation_status full_validation_conclusion
  [[ "$GITHUB_REPOSITORY" == o87110/sub2api-custom-public && "$commit" =~ ^[0-9a-f]{40}$ ]] ||
    fail "invalid CI repository or target"
  run_state="$(find_latest_ci "$commit")"
  [[ -n "$run_state" ]] ||
    fail "no accepted main CI exists for $label"
  IFS=$'\t' read -r \
    run_id status conclusion head_sha head_branch event_type attempt <<<"$run_state"
  [[ "$attempt" =~ ^[1-9][0-9]*$ && "$run_id" =~ ^[1-9][0-9]*$ &&
     "$status" == "completed" &&
     "$conclusion" == "success" &&
     "$head_sha" == "$commit" &&
     "$head_branch" == "main" &&
     ( "$event_type" == "push" || "$event_type" == "workflow_dispatch" ) ]] ||
    fail "latest accepted CI run ${run_id:-missing} is ${status:-missing}/${conclusion:-missing} for ${head_branch:-missing}@${head_sha:-missing}; expected success for $label"
  verify_ci_boundaries "$run_id" "$attempt"
  full_validation_state="$(
    gh run view "$run_id" --attempt "$attempt" \
      --repo "$GITHUB_REPOSITORY" \
      --json jobs \
      --jq '.jobs | map(select(.name == "Full validation")) | if length == 1 then [.[0].status, (.[0].conclusion // "pending")] | @tsv else "" end'
  )"
  [[ -n "$full_validation_state" ]] || fail "CI run $run_id lacks the Full validation job"
  IFS=$'\t' read -r full_validation_status full_validation_conclusion <<<"$full_validation_state"
  [[ "$full_validation_status" == "completed" && "$full_validation_conclusion" == "success" ]] ||
    fail "CI run $run_id Full validation is ${full_validation_status}/${full_validation_conclusion}"
  [[ "$run_state" == "$(find_latest_ci "$commit")" ]] ||
    fail "CI run or attempt changed during verification"
  printf '%s\n' "$run_id"
}
