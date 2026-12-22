#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/../.."
python -B -X utf8 - <<'PY'
import sys
from unittest.mock import patch
sys.path.insert(0, "tools")
import sub2api_upgrade as u

old, new = "1"*40, "2"*40
report = ".github/upgrades/1.0.2.md"
original = {u.BASELINE: "0"*40, u.LEDGER: "3"*40, u.EXCEPTIONS: "4"*40}
ledger = "header\n" + "".join(f"{p}\tA\tkeep\tA\tfixed-path\t@absent\t{x}\t-\t-\tcheck\treason\n"
                               for p, x in original.items())
info = {"version":"v1.0.2", "old":"v1.0.1", "B":old, "U":new, "M":"5"*40}
result = {"C":"6"*40, "candidate_control":[], "B_U":{}, "overlap":[], "shadow":{},
          "U_C":dict.fromkeys(original, "A"),
          "database":{"state":"review_required", "fingerprint":"7"*64, "official":["A\tx.sql"], "custom":[]}}
with patch.object(u, "content", side_effect=lambda ref, path: ledger if path == u.LEDGER else "x\t"+old+"\ta\tb\tc\td"), \
     patch.object(u, "db_manifest", return_value=["M\tx\ta\tb\tgo-sql\te\tc\td"]), \
     patch.object(u, "tree", side_effect=lambda repo, ref: {} if ref == new else original):
    files = u.generate(info, result)
    if files != u.generate(info, result):
        raise SystemExit("non-deterministic drafts")
    for path in (report, u.BASELINE, u.EXCEPTIONS):
        blob = u.git(u.ROOT, "hash-object", "--stdin", data=files[path].encode()).decode().strip()
        if blob not in files[u.LEDGER]:
            raise SystemExit("incorrect generated Blob")
    if "@self" not in files[u.LEDGER] or "x.sql" not in files[report] or new not in files[u.EXCEPTIONS]:
        raise SystemExit("incomplete draft")
    result["candidate_control"] = ["deploy/tests/unsafe.sh"]
    try:
        u.generate(info, result)
    except ValueError:
        pass
    else:
        raise SystemExit("accepted changed control plane")
print("Upgrade generation checks passed")
PY
