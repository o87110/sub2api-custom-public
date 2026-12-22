#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
# Immutable Git objects only. No checkout, approval, dispatch, or publication.
python -B -X utf8 - <<'PY'
import sys
import time
sys.path.insert(0, "tools")
from sub2api_upgrade import analyze, baseline, generate, out, resolve, require, EXCEPTIONS, LEDGER
from upgrade_metrics import history

for row in history():
    start = time.monotonic()
    version = row["version"]
    merged = resolve(row["merge"])
    main = resolve(merged + "^1")
    old, base = baseline(main)
    official = resolve("refs/tags/vendor-" + version)
    require(baseline(merged) == ("v" + version, official), "historical baseline mismatch")
    require(out("merge-base", main, merged) == main, "bad main ancestry")
    require(out("merge-base", official, merged) == official, "bad vendor ancestry")
    result = analyze(base, official, main, resolve(merged, "tree"))
    print(version, len(result["B_U"]), len(result["overlap"]), len(result["shadow"]),
          result["database"]["state"], round(time.monotonic() - start, 2), "s", flush=True)
    if version == "0.2.31":
        conflict = analyze(base, official, main)
        require(conflict["database"]["state"] == "review_required" and
                conflict["database"]["pending_candidate"] and
                any("backend/migrations/253" in x for x in conflict["database"]["official"]),
                "missed migration during conflict")
    if version == "0.2.32":
        require((len(result["B_U"]), len(result["overlap"]), len(result["official_exact"]),
                 len(result["shadow"])) == (105, 18, 87, 15), "unexpected .32 categorization")
        db = result["database"]
        require(not db["semantic_changes"] and db["exceptions_changed"] and db["state"] == "review_required",
                ".32 has a mechanical rebind but no database semantic change")
        drafts = generate({"old": old, "version": "v" + version, **result}, result)
        require(len(drafts[LEDGER].splitlines()) == 705, "incorrect .32 ledger coverage")
        import subprocess, tempfile, os
        from pathlib import Path
        from sub2api_upgrade import content, bash, BASELINE
        with tempfile.TemporaryDirectory() as tmp:
            trusted = Path(tmp) / "baseline.env"
            trusted.write_bytes(content(main, BASELINE).encode())
            env = dict(os.environ, CUSTOM_UPSTREAM_BASELINE_FILE=str(trusted))
            command = [bash(), "deploy/tests/custom-database-boundary-test.sh", "--mode", "upgrade",
                       "--base-tree", base, "--official-tree", official, "--custom-tree", main,
                       "--candidate-tree", merged, "--official-tag", "v" + version, "--head-sha", resolve(merged + "^2")]
            output = subprocess.check_output(command + ["--report-only"], env=env, encoding="utf8")
            require("database_changed=true" in output and db["fingerprint"] in output, "gate fingerprint mismatch")
            require(subprocess.run(command, env=env, capture_output=True).returncode != 0,
                    "accepted an unapproved database exception rebind")
        report = ".github/upgrades/0.2.32.md"
        require(drafts[report] == content(merged, report), "manual report was lost")
        require(len([r for r in drafts[EXCEPTIONS].splitlines() if not r.startswith("#")]) == 95,
                "incorrect .32 database exceptions")
main = resolve(next(r["merge"] for r in history() if r["version"] == "0.2.30"))
result = analyze(baseline(main)[1], official, main, resolve(merged, "tree"))
require(result["commits"] == 136 and len(result["B_U"]) == 449, "cumulative range")
require(result["database"]["state"] == "review_required", "cumulative DB review")
print("Historical and cumulative replay passed")
PY
