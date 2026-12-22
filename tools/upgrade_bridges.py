"""Observe exact historical thin bridge deltas. Never grants a budget."""
from __future__ import annotations

import argparse
import hashlib
import re
from pathlib import Path

from upgrade_git_index import blobs, git, tree
from validate_custom_thin_bridges import (
    CONTROL_FLOW_RE, containing_function, delegate_view_call_surface, function_blocks, load_contract,
)

ROOT = Path(__file__).resolve().parents[1]
HEADER = "vendor\tcustom\tpath\tkind\tadditions\tdeletions\tvendor_blob\tcustom_blob\tpatch\towners\tcalls\tcontrol_flow"
REGISTER = ROOT / ".github/custom-thin-bridge-reuse.tsv"


def digest(data):
    return hashlib.sha256(data.encode()).hexdigest()


def signature(patch, before, after):
    # Keep bytes, order, context and function headers. Discard hunk offsets only.
    hunks = patch[patch.index("@@ "):]
    normalized = re.sub(r"^@@ -\d+(,\d+)? \+\d+(,\d+)? @@", r"@@ -\1 +\2 @@", hunks, flags=re.M)
    blocks = [function_blocks(code) for code in (before, after)]
    owners, flow = [], []
    pos = [0, 0]
    for line in hunks.splitlines():
        if line.startswith("@@ "):
            m = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)", line)
            pos = list(map(int, m.groups()))
        elif line.startswith(("-", "+")):
            side = int(line[0] == "+")
            owner = containing_function(blocks[side], pos[side])
            owners.append(line[0] + (owner.name if owner else "<unresolved>"))
            if CONTROL_FLOW_RE.search(line[1:]):
                flow.append(line)
            pos[side] += 1
        elif line.startswith(" "):
            pos = [n + 1 for n in pos]
    a, b = map(delegate_view_call_surface, (before, after))
    calls = repr([sorted((b - a).items()), sorted((a - b).items())])
    return [digest(normalized), digest("\n".join(owners)), digest(calls), digest("\n".join(flow))]


def snapshot(vendor, custom, budget_base):
    for ref in (vendor, custom, budget_base):
        if not re.fullmatch("[0-9a-f]{40}", ref):
            raise ValueError("expected immutable object id")
    left, right = tree(ROOT, vendor), tree(ROOT, custom)
    for row in load_contract(ROOT / ".github/custom-thin-bridge-contract.tsv"):
        budget = next(((a, d) for ref, a, d in row.budget_overrides if ref == budget_base), None)
        if not budget or budget == (row.additions, row.deletions):
            continue
        path = row.path
        if path not in right:
            continue
        diff = git(ROOT, "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--no-color",
                   "--unified=3", vendor, custom, "--", path).decode()
        if "@@ " not in diff:
            continue
        lines = diff[diff.index("@@ "):].splitlines()
        counts = tuple(sum(line.startswith(sign) for line in lines) for sign in "+-")
        if counts != budget:
            continue
        pair = blobs(ROOT, [right[path]] + ([left[path]] if path in left else []))
        source = left.get(path, "@absent")
        hashes = signature(diff, pair.get(source, b"").decode(), pair[right[path]].decode())
        yield [vendor, custom, path, row.kind, *map(str, budget), source, right[path], *hashes]


def observe(base, main, target, candidate):
    header, *lines = REGISTER.read_text(encoding="utf8").splitlines()
    if header != HEADER:
        raise ValueError("invalid bridge observation header")
    # Match the reviewed main's exact blobs too, even after intervening control PRs.
    anchored = {}
    for line in lines:
        row = line.split("\t")
        if len(row) != 12:
            raise ValueError("invalid bridge observation")
        vendor, custom, path = row[:3]
        if vendor != base:
            continue
        if path in anchored or not re.fullmatch("[0-9a-f]{40}", custom):
            raise ValueError("ambiguous bridge source")
        if (tree(ROOT, vendor).get(path, "@absent") == row[6] and tree(ROOT, custom).get(path) == row[7]
                and tree(ROOT, main).get(path) == row[7]):
            git(ROOT, "merge-base", "--is-ancestor", custom, main)
            anchored[path] = row
    results = {path: "review" for path in anchored}
    for row in snapshot(target, candidate, base):
        path = row[2]
        old = anchored.get(path)
        if old and old[2:6] == row[2:6] and old[8:] == row[8:]:
            results[path] = "identical_blobs" if old[6:8] == row[6:8] else "matching_delta_review"
        else:
            results[path] = "review"
    return results


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("base")
    parser.add_argument("main")
    parser.add_argument("--target")
    parser.add_argument("--candidate")
    args = parser.parse_args()
    if args.target and args.candidate:
        for path, decision in observe(args.base, args.main, args.target, args.candidate).items():
            print("observation", decision, path)
    else:
        print(HEADER)
        for fields in snapshot(args.base, args.main, args.base):
            print("\t".join(fields))
