#!/usr/bin/env bash

release_manifest_action() {
  local release_state="$1"
  local manifest_present="$2"
  local current_artifacts_present="$3"

  case "$release_state:$manifest_present:$current_artifacts_present" in
    published:true:true | published:true:false | draft:true:true | draft:true:false)
      printf '%s\n' remote-manifest
      ;;
    draft:false:true | draft:false:false | remote:false:true | remote:false:false)
      printf '%s\n' recover-manifest
      ;;
    none:false:true)
      printf '%s\n' current-manifest
      ;;
    none:false:false)
      echo "new Release state requires current-run payload and manifest artifacts" >&2
      return 1
      ;;
    published:false:true | published:false:false)
      echo "published Release is missing its authoritative manifest" >&2
      return 1
      ;;
    *)
      echo "inconsistent Release/manifest state: $release_state/$manifest_present" >&2
      return 1
      ;;
  esac
}

select_consistent_manifest_candidate() {
  local candidates="$1"
  local unique_candidates

  [[ -s "$candidates" ]] || {
    echo "no valid manifest artifact can recover the existing remote publishing state" >&2
    return 1
  }
  awk -F '\t' '
    NF != 4 || $1 == "" || $2 == "" || $3 == "" || $4 == "" { exit 1 }
  ' "$candidates" || {
    echo "manifest candidate set is malformed" >&2
    return 1
  }
  unique_candidates="$(
    cut -f1,2 "$candidates" |
      LC_ALL=C sort -u |
      wc -l |
      tr -d ' '
  )"
  [[ "$unique_candidates" -eq 1 ]] || {
    echo "conflicting manifest artifacts prevent unique recovery" >&2
    return 1
  }
  awk -F '\t' 'NR == 1 { print $4; exit }' "$candidates"
}

draft_assets_follow_manifest() {
  local release_json="$1"

  jq -e '
    [.assets[] | select(.name == "release-manifest.json")] as $manifests |
    if ($manifests | length) == 0 then
      true
    elif ($manifests | length) == 1 then
      ($manifests[0].created_at | fromdateiso8601) as $manifest_created_at |
      all(
        .assets[];
        .name == "release-manifest.json" or
        ((.created_at | fromdateiso8601) >= $manifest_created_at)
      )
    else
      false
    end
  ' <<<"$release_json" >/dev/null
}

# A publisher retry must still verify the exact build that produced the files.
validate_release_producer() {
  local manifest="$1" artifact="$2" kind="$3" run_id attempt endpoint run jobs
  run_id="$(jq -er '.producer.run_id' "$manifest")" || return 1
  attempt="$(jq -er '.producer.run_attempt' "$manifest")" || return 1
  [[ "$run_id" =~ ^[1-9][0-9]*$ && "$attempt" =~ ^[1-9][0-9]*$ ]] || return 1
  endpoint="repos/$GITHUB_REPOSITORY/actions/runs/$run_id/attempts/$attempt"
  run="$(gh api "$endpoint")" || return 1
  jobs="$(gh api "$endpoint/jobs?per_page=100")" || return 1
  jq -en --arg repo "$GITHUB_REPOSITORY" --arg kind "$kind" \
    --slurpfile manifest "$manifest" --argjson run "$run" --argjson jobs "$jobs" \
    --argjson artifact "$artifact" '
      $manifest[0] as $m | $m.producer as $p |
      (if $p.event == "workflow_dispatch" then "main" else $m.tag end) as $branch |
      $m.repository == $repo and $run.repository.full_name == $repo and
      $run.head_repository.full_name == $repo and $run.repository.id > 0 and
      $run.head_repository.id == $run.repository.id and
      $run.path == ".github/workflows/release.yml" and $p.workflow == $run.path and
      $run.id == $p.run_id and $run.run_attempt == $p.run_attempt and
      $run.event == $p.event and $run.head_branch == $branch and
      $run.head_sha == $p.workflow_commit and
      $jobs.total_count == ($jobs.jobs | length) and
      ([$jobs.jobs[] | select(.name == "build")] |
        length == 1 and .[0].status == "completed" and .[0].conclusion == "success" and
        .[0].run_id == $run.id and .[0].run_attempt == $run.run_attempt and
        .[0].head_sha == $run.head_sha) and
      ($artifact.workflow_run as $origin |
        $artifact.expired == false and $origin.id == $run.id and
        $origin.repository_id == $run.repository.id and
        $origin.head_repository_id == $run.repository.id and
        $origin.head_sha == $run.head_sha and $origin.head_branch == $branch and
        $artifact.name == ("release-" + $kind + "-" + $m.tag + "-" +
          ($run.id | tostring) + "-" + ($run.run_attempt | tostring)) and
        ($kind == "manifest" or ($kind == "payload" and
          $artifact.id == $m.payload_artifact.id and
          $artifact.name == $m.payload_artifact.name and
          $artifact.digest == $m.payload_artifact.digest)))
    ' >/dev/null
}
