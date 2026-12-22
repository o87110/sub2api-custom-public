"""Sub2API upgrade preparation. No PR, approval, tag or release writes."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from upgrade_git_index import changes, git, tree

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "o87110/sub2api-custom-public"
UPSTREAM = "Wei-Shaw/sub2api"
BASELINE = ".github/custom-upstream-baseline.env"
LEDGER = ".github/custom-upstream-delta.tsv"
EXCEPTIONS = ".github/custom-database-exceptions.tsv"
SHADOW = ".github/upstream-shadowed-sources.tsv"
VERSION = "backend/cmd/server/VERSION"
CONTROL = (".github/workflows/", ".github/CODEOWNERS", ".github/custom-", ".github/ci-impact",
           ".github/upstream-shadowed-", "tools/", "deploy/upstream/", "deploy/tests/",
           "deploy/release/", "backend/cmd/custom-database-boundary/", "backend/internal/custom/databaseboundary/")
TOOLCHAIN = ("backend/go.mod", "backend/go.sum", "go.work", "go.work.sum", "frontend/package.json",
             "frontend/pnpm-lock.yaml", ".goreleaser.yaml", "Makefile", "backend/Makefile", "Dockerfile",
             "Dockerfile.goreleaser", ".github/actions/", ".github/custom-tool-versions.env")


def tooling(path):
    return path in TOOLCHAIN or path.startswith((".github/actions/", ".goreleaser", "Dockerfile"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def version(tag):
    require(re.fullmatch(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)", tag), "invalid version")
    return tuple(map(int, tag[1:].split(".")))


def out(*args):
    return git(ROOT, *args).decode().strip()


def resolve(ref, kind="commit"):
    return out("rev-parse", "--verify", "--end-of-options", ref + "^{" + kind + "}")


def content(ref, name):
    return git(ROOT, "show", f"{ref}:{name}").decode()


def baseline(main):
    match = re.fullmatch(r"CUSTOM_UPSTREAM_BASE_REF=vendor-([0-9.]+)\^\{commit\}\n"
                         r"CUSTOM_UPSTREAM_BASE_COMMIT=([0-9a-f]{40})\n?", content(main, BASELINE))
    require(match, "invalid trusted baseline")
    old, base = match.groups()
    version("v" + old)
    require(out("cat-file", "-t", "refs/tags/vendor-" + old) == "tag" and
            resolve("refs/tags/vendor-" + old) == base, "vendor ref mismatch")
    return "v" + old, base


def gh(*args):
    return subprocess.check_output(["gh", *args], cwd=ROOT, timeout=90, encoding="utf8").strip()


def shadowed(paths, mapping):
    result = {}
    for row in mapping.splitlines():
        if not row or row.startswith("#"):
            continue
        sources, targets = row.split("\t")[:2]
        for source in sources.split("|"):
            if source == "@removed":
                continue
            stem, dot, ext = source.rpartition(".")
            for path in paths:
                if path == source or (dot and path.startswith(stem + "_") and path.endswith("." + ext)
                                      and path.count("/") == source.count("/")):
                    result.setdefault(path, set()).update(targets.split("|"))
    return {p: sorted(t) for p, t in sorted(result.items())}


def db_manifest(base, target):
    with tempfile.TemporaryDirectory() as tmp:
        manifest = Path(tmp) / "database.tsv"
        subprocess.run(["go", "run", "./cmd/custom-database-boundary", "--mode", "report",
                        "--repo", str(ROOT), "--base", base, "--target", target,
                        "--manifest", str(manifest)], cwd=ROOT / "backend", check=True,
                       stdout=subprocess.PIPE)
        return manifest.read_text(encoding="utf8").splitlines()


def database(base, official, main, candidate):
    before = db_manifest(base, official)
    after = db_manifest(main, candidate) if candidate else []
    combined = sorted(f"{side}\t{line}\n" for side, rows in (("official", before), ("custom", after))
                      for line in rows)
    rebound = bool(candidate and tree(ROOT, main).get(EXCEPTIONS) != tree(ROOT, candidate).get(EXCEPTIONS))
    if rebound:
        combined.append("exceptions\t" + tree(ROOT, candidate)[EXCEPTIONS] + "\n")
    return {"official": before, "custom": after, "pending_candidate": not candidate,
            "exceptions_changed": rebound, "semantic_changes": bool(before or after),
            "state": "review_required" if combined else ("unchanged" if candidate else "pending_candidate"),
            "fingerprint": hashlib.sha256("".join(combined).encode()).hexdigest() if candidate else None}


def analyze(base, official, main, candidate=None):
    upstream, custom = changes(ROOT, base, official), changes(ROOT, base, main)
    result = {"B": base, "U": official, "M": main, "C": candidate, "B_U": upstream, "B_M": custom,
              "overlap": sorted(upstream.keys() & custom.keys()),
              "shadow": shadowed(upstream, content(main, SHADOW)),
              "control": sorted(p for p in upstream if p.startswith(CONTROL)),
              "toolchain": sorted(p for p in upstream if tooling(p)),
              "commits": int(out("rev-list", "--count", base + ".." + official))}
    if candidate:
        result.update(M_C=changes(ROOT, main, candidate), U_C=changes(ROOT, official, candidate))
        result["candidate_control"] = sorted(p for p in result["M_C"]
                                             if p.startswith(CONTROL) and p not in (BASELINE, LEDGER, EXCEPTIONS))
        result["official_exact"] = sorted(upstream.keys() - result["U_C"].keys())
    result["database"] = database(base, official, main, candidate)
    return result


def upstream_identity(tag, fetch):
    ref = "refs/tags/" + tag
    remote = {r: oid for oid, r in (x.split() for x in out("ls-remote", "upstream", ref, ref + "^{}").splitlines())}
    oid = remote[ref]
    api_oid = gh("api", f"repos/{UPSTREAM}/git/ref/tags/{tag}", "--jq", ".object.sha")
    require(api_oid == oid, "official GitHub and Git tag objects disagree")
    sha = remote.get(ref + "^{}", oid)
    local = "refs/upstream-tags/" + tag
    existing = out("for-each-ref", "--format=%(objectname)", local)
    require(not existing or existing == oid, "official tag moved")
    if fetch:
        git(ROOT, "fetch", "--no-tags", "--no-write-fetch-head", "--filter=blob:none", "upstream", ref + ":" + local)
        require(out("rev-parse", local) == oid and resolve(local) == sha, "changed tag during fetch")
    return oid, sha


def preflight(tag, fetch=False):
    for name, repo in (("origin", ORIGIN), ("upstream", UPSTREAM)):
        require(out("remote", "get-url", name).removesuffix(".git") in
                (f"https://github.com/{repo}", f"git@github.com:{repo}"), "unexpected " + name)
    if fetch:
        git(ROOT, "fetch", "--no-tags", "--no-write-fetch-head", "origin", "refs/heads/main:refs/remotes/origin/main")
    main = resolve("refs/remotes/origin/main")
    require(out("ls-remote", "origin", "refs/heads/main").split()[0] == main, "refresh origin/main")
    old, base = baseline(main)
    tags = gh("api", "--paginate", f"repos/{UPSTREAM}/releases?per_page=100", "--jq",
              '.[] | select(.draft == false and .prerelease == false) | .tag_name').splitlines()
    tags = sorted({v for v in tags if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", v)}, key=version)
    tag = tag or gh("api", f"repos/{UPSTREAM}/releases/latest", "--jq", ".tag_name")
    require(tag in tags and version(tag) >= version(old), "not a stable non-downgrade release")
    sequence = [v for v in tags if version(old) < version(v) <= version(tag)]
    vendor = "refs/tags/vendor-" + old[1:]
    require(out("ls-remote", "origin", vendor).split()[0] == out("rev-parse", vendor), "remote vendor tag moved")
    old_identity = upstream_identity(old, False)
    require(old_identity[1] == base, "official baseline moved")
    identities = {v: upstream_identity(v, fetch) for v in sequence} or {old: old_identity}
    oid, sha = identities[tag]
    if tag != old:
        target_vendor = "refs/tags/vendor-" + tag[1:]
        require(not out("ls-remote", "origin", target_vendor) and not out("for-each-ref", target_vendor),
                "target vendor already exists, inspect finalization")
    head = resolve("HEAD")
    controls = {p: b for p, b in tree(ROOT, main).items() if p.startswith(CONTROL)}
    return {"version": tag, "official_oid": oid, "U": sha, "old": old, "B": base,
            "M": main, "head": head, "sequence": identities, "up_to_date": tag == old,
            "policy": hashlib.sha256(json.dumps(controls, sort_keys=True).encode()).hexdigest(),
            "dirty": bool(out("status", "--porcelain")), "branch": out("branch", "--show-current")}


def ensure_history(info, fetch):
    previous = info["B"]
    require(out("merge-base", previous, info["M"]) == previous, "vendor not in trusted main")
    for tag, (_, target) in info["sequence"].items():
        require(out("merge-base", previous, target) == previous, "unrelated or divergent history, manual port required")
        if fetch:
            # Ask the upstream promisor for missing objects in batches, never repoint origin.
            paths = changes(ROOT, previous, target)
            ids = sorted({entries[p] for ref in (previous, target) for entries in [tree(ROOT, ref)]
                          for p in (*paths, VERSION) if p in entries})
            missing = [line.split()[0] for line in git(ROOT, "--no-lazy-fetch", "cat-file", "--batch-check",
                       data="".join(x + "\n" for x in ids).encode()).decode().splitlines() if line.endswith(" missing")]
            if missing:
                git(ROOT, "fetch", "--no-write-fetch-head", "--no-tags", "--stdin", "upstream",
                    data="".join(x + "\n" for x in missing).encode())
                check = git(ROOT, "--no-lazy-fetch", "cat-file", "--batch-check",
                            data="".join(x + "\n" for x in missing).encode()).decode().splitlines()
                require(len(check) == len(missing) and all(" blob " in line for line in check),
                        "incomplete batch fetch")
        require(content(target, VERSION).strip() == tag[1:], "official VERSION mismatch")
        previous = target


def cumulative(info):
    tags = list(info["sequence"])
    old = version(info["old"])
    if len(tags) == 1:
        tag = tags[0]
        new = version(tag)
        if new[:2] == old[:2] and new[2] != old[2] + 1:
            return [tag + ": missing intermediate release"]
        return []
    reasons = []
    previous = info["B"]
    for i, tag in enumerate(tags, 1):
        target = info["sequence"][tag][1]
        if version(tag) != (*old[:2], old[2] + i):
            reasons.append(tag + ": non-contiguous patch")
        # Evaluate every intermediate delta, including changes later reverted.
        paths = changes(ROOT, previous, target)
        if any(p.startswith(CONTROL) or tooling(p) for p in paths):
            reasons.append(tag + ": control/toolchain")
        if db_manifest(previous, target):
            reasons.append(tag + ": database review")
        previous = target
    return reasons


def check_range(old, target, releases):
    """Trusted gate input is the full official release list and isolated tag refs."""
    require(version(old) < version(target), "not a forward release")
    tags = sorted({tag for tag in releases if re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag)
                   and version(old) < version(tag) <= version(target)}, key=version)
    require(tags and tags[-1] == target, "missing official stable release")
    refs = {tag: (out("rev-parse", "refs/upstream-tags/" + tag), resolve("refs/upstream-tags/" + tag))
            for tag in tags}
    info = {"old": old, "B": resolve("refs/upstream-tags/" + old), "sequence": refs}
    previous = info["B"]
    for tag, (_, sha) in refs.items():
        git(ROOT, "merge-base", "--is-ancestor", previous, sha)
        require(content(sha, VERSION).strip() == tag[1:], "official VERSION mismatch")
        previous = sha
    reasons = cumulative(info)
    require(not reasons, "split cumulative upgrade: " + ", ".join(reasons))


def rebind(text, old, new, manifest):
    rows = [line.split("\t") for line in text.splitlines() if line and not line.startswith("#")]
    expected = {}
    for line in manifest:
        _, path, left, right, _, _, semantics, digest = line.split("\t")
        require(path not in expected, "duplicate database change")
        expected[path] = [left, right, semantics, digest]
    output = ["# Mechanical baseline rebind only. No new exceptions or approval.",
              "# path\tbaseline commit\tbaseline blob\ttarget blob\ttarget SQL semantic SHA-256\tper-file change SHA-256"]
    for path, commit, *fields in rows:
        require(commit == old and fields == expected.pop(path, None), "database exception requires review: " + path)
        output.append("\t".join([path, new, *fields]))
    require(not expected, "unregistered database changes: " + str(sorted(expected)))
    return "\n".join(output) + "\n"


def render_ledger(text, before, after, status, report):
    header, *lines = text.splitlines()
    rows = {}
    for line in lines:
        fields = line.split("\t")
        path = fields[0]
        require(len(fields) == 11 and path not in rows, "malformed or duplicate ledger row")
        rows[path] = fields
    require(report not in rows and report not in before, "report already registered")
    rows[report] = [report, "A", "keep", "A", "custom-docs-ops", "@absent", "", "-", "-",
                    "upgrade-review+database-review+candidate-tree-test", "官方升级审查记录"]
    require(not status.keys() - rows.keys(), "unclassified deltas: " + str(sorted(status.keys() - rows.keys())))
    result = [header]
    for path, fields in sorted(rows.items()):
        if fields[2] == "restore":
            require(path not in status and path in before and before[path] == after.get(path), "restore drift: " + path)
        else:
            require(fields[2] == "keep" and fields[3] == status.get(path), "classification review: " + path)
        fields[5] = before.get(path, "@absent")
        fields[6] = "@self" if path == LEDGER else after.get(path, "@absent")
        result.append("\t".join(fields))
    return "\n".join(result) + "\n"


def generate(info, result):
    tag, base, main, official = (info[k] for k in ("version", "B", "M", "U"))
    candidate = result["C"]
    require(candidate and not result["candidate_control"], "missing candidate or control plane change")
    db = result["database"]
    report = f".github/upgrades/{tag[1:]}.md"
    body = [f"# 官方升级 {tag}", "", f"- Base: `vendor-{info['old'][1:]}`", f"- Target: `{tag}`",
            f"- Custom base commit: `{main}`", f"- Official target commit: `{official}`",
            f"- Upgrade branch: `upgrade/{tag}`", "", "## 数据库审核", "",
            "数据库例外重绑须人工审核。取用后重新分析最终候选并以远端门禁指纹为准。",
            *[f"- {side} {line.split(chr(9))[1]}" for side in ("official", "custom") for line in db[side]],
            "", "## 升级影响", "", f"官方变化 {len(result['B_U'])} 项，重叠 {len(result['overlap'])} 项。",
            *["- " + path for path in result["overlap"]], "", "## 影子来源与语义移植", "",
            *[f"- {p} → {', '.join(t)}" for p, t in result["shadow"].items()], "",
            "## 验证与恢复", "", "待补充语义审核、定向回归、数据库副本验证、备份与回退结论。"]
    files = {BASELINE: f"CUSTOM_UPSTREAM_BASE_REF=vendor-{tag[1:]}^{{commit}}\nCUSTOM_UPSTREAM_BASE_COMMIT={official}\n",
             report: "\n".join(body) + "\n",
             EXCEPTIONS: rebind(content(main, EXCEPTIONS), base, official, db_manifest(official, candidate))}
    after = tree(ROOT, candidate).copy()
    status = result["U_C"].copy()
    # Keep the reviewed report verbatim when refreshing the ledger after manual edits.
    if report in after:
        existing = content(candidate, report)
        identity = [line for line in existing.splitlines() if re.match(
            r"^- (Base|Target|Custom base commit|Official target commit|Upgrade branch): ", line)]
        require(len(identity) == 5 and sorted(identity) == sorted(body[2:7]), "review report identity mismatch")
        files[report] = existing
    for path, text in files.items():
        after[path] = git(ROOT, "hash-object", "--stdin", data=text.encode()).decode().strip()
        status[path] = "A" if path not in tree(ROOT, official) else "M"
    files[LEDGER] = render_ledger(content(main, LEDGER), tree(ROOT, official), after, status, report)
    return files


def private_dir(tag):
    version(tag)
    root = Path(out("rev-parse", "--absolute-git-dir")).resolve()
    private = Path(out("rev-parse", "--git-path", "sub2api-upgrade")) / tag
    require(private.resolve().is_relative_to(root), "unsafe state path")
    return private


def write_private(root, name, data):
    dest = root / name
    require(dest.resolve().is_relative_to(root.resolve()), "unsafe output")
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as tmp:
        tmp.write(data.encode())
    os.replace(tmp.name, dest)


def worktree():
    require(not out("ls-files", "-u"), "pending_candidate: unresolved conflicts")
    return subprocess.check_output([bash(), "deploy/tests/custom-candidate-tree.sh", "--worktree"],
                                   cwd=ROOT, encoding="utf8").strip()


def bash():
    return "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else "bash"


def verify(info, candidate):
    require(content(candidate, BASELINE) == f"CUSTOM_UPSTREAM_BASE_REF=vendor-{info['version'][1:]}^{{commit}}\n"
            f"CUSTOM_UPSTREAM_BASE_COMMIT={info['U']}\n", "candidate baseline mismatch")
    # A future Vendor tag may not exist yet. Use an isolated local Git directory
    # borrowing objects, never create or move a ref in the real repository.
    with tempfile.TemporaryDirectory() as d:
        env = dict(os.environ, GIT_DIR=d, GIT_WORK_TREE=str(ROOT),
                   GIT_ALTERNATE_OBJECT_DIRECTORIES=str(Path(out("rev-parse", "--git-path", "objects")).resolve()),
                   CUSTOM_THIN_BRIDGE_CUSTOM_BASELINE=info["M"],
                   CUSTOM_THIN_BRIDGE_EXPECTED_TREE=resolve(info["M"], "tree"))
        subprocess.run(["git", "init", "--quiet", "--bare", d], check=True)
        subprocess.run(["git", "update-ref", "refs/tags/vendor-" + info["version"][1:], info["U"], ""],
                       env=env, check=True)
        for test in ("custom-upstream-delta-test.sh", "custom-database-boundary-test.sh"):
            extra = ["--mode", "final"] if "database" in test else []
            subprocess.run([bash(), "deploy/tests/" + test, *extra, "--candidate-tree", candidate],
                           env=env, check=True)
    subprocess.run([bash(), "deploy/tests/upstream-shadow-map-test.sh"], check=True,
                   env=dict(os.environ, UPSTREAM_SHADOW_BASE_REF=info["B"], UPSTREAM_SHADOW_NEXT_REF=info["U"]))
    git(ROOT, "diff", "--check", info["M"], candidate)


def checkpoint_valid(saved, current):
    keys = ("B", "U", "M", "official_oid", "policy", "head", "branch", "sequence", "C")
    return all(k in saved and saved[k] == current.get(k) for k in keys)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["inspect", "prepare", "analyze", "generate", "verify", "status", "resume", "accept", "check-range"])
    parser.add_argument("--tag")
    parser.add_argument("--old")
    parser.add_argument("--release")
    parser.add_argument("--sha")
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--candidate", help="full candidate tree/commit SHA (analysis only)")
    args = parser.parse_args(argv)
    os.chdir(ROOT)
    start = time.monotonic()
    if args.action == "check-range":
        require(args.old and args.tag, "expected official range")
        check_range(args.old, args.tag, sys.stdin.read().splitlines())
        return
    if args.action == "accept":
        require(args.release and args.sha and re.fullmatch("[0-9a-f]{40}", args.sha), "provide --release and --sha")
        require(re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+-custom\.[0-9]+", args.release), "invalid custom release")
        require(baseline(args.sha)[0] == args.release.split("-")[0], "release vendor mismatch")
        live_main = gh("api", f"repos/{ORIGIN}/git/ref/heads/main", "--jq", ".object.sha")
        require(resolve("refs/remotes/origin/main") == live_main, "refresh origin/main")
        git(ROOT, "merge-base", "--is-ancestor", args.sha, live_main)
        subprocess.run([bash(), "deploy/release/verify-published-release.sh", args.release, args.sha], check=True)
        return
    require(not args.candidate or args.action == "analyze", "--candidate is only supported for analysis")
    if args.tag:
        version(args.tag)
    info = preflight(args.tag, args.action == "prepare")
    tag = info["version"]
    if info["up_to_date"]:
        require(args.action in ("inspect", "prepare", "status"), "target already in main, use accept for release checks")
    if args.action == "inspect" or info["up_to_date"]:
        info["tools"] = {cmd: shutil.which(cmd) for cmd in ("go", "gh", "pnpm", "jq", "oras", "docker")}
        print(json.dumps(info, indent=2))
        return
    directory = private_dir(tag)
    if args.action in ("prepare", "analyze", "generate", "verify", "resume"):
        controls = changes(ROOT, info["M"], info["head"])
        require(not any(p.startswith(CONTROL) and p not in (BASELINE, EXCEPTIONS, LEDGER)
                        for p in controls), "upgrade tooling must already be on trusted main")
    record = directory / "state.json"
    if args.action in ("prepare", "resume", "status", "verify", "generate"):
        # Checkpoint identity is a worktree tree, not just a dirty flag.
        require(not out("ls-files", "-u"), "pending_candidate: resolve conflicts first")
        info["C"] = worktree() if info["dirty"] else resolve("HEAD", "tree")
    if "C" in info and args.action != "status":
        controls = changes(ROOT, info["M"], info["C"])
        require(not any(p.startswith(CONTROL) and p not in (BASELINE, EXCEPTIONS, LEDGER)
                        for p in controls), "working tree control plane differs from trusted main")
    if args.action in ("status", "resume"):
        saved = json.loads(record.read_text(encoding="utf8")) if record.exists() else {}
        valid = checkpoint_valid(saved, json.loads(json.dumps(info)))
        print(json.dumps({"matching_checkpoint": valid, "last": saved.get("phase"), "run_id": saved.get("run_id"),
                          "next": "analyze" if valid else "prepare", "approval": False}))
        if args.action == "status":
            return
        require(valid, "inputs changed, refresh before resuming")
        # A prepare checkpoint may be on main, before a candidate exists.
        if any(out("merge-base", info[key], info["head"]) != info[key] for key in ("U", "M")):
            info.pop("C", None)
        args.action = "analyze"
    ensure_history(info, args.action == "prepare")
    info["split_reasons"] = cumulative(info)
    if args.action != "prepare":
        if args.candidate:
            require(args.action == "analyze" and re.fullmatch("[0-9a-f]{40}", args.candidate), "invalid candidate")
            info["C"] = resolve(args.candidate, "tree")
        elif args.action == "analyze":
            if all(out("merge-base", info[key], info["head"]) == info[key] for key in ("U", "M")):
                if info["dirty"] and not out("ls-files", "-u"):
                    info["C"] = worktree()
                elif not info["dirty"]:
                    info["C"] = resolve("HEAD", "tree")
        if args.action in ("verify", "generate"):
            require(not info["split_reasons"], "split version range before generating or verifying")
            require(info["branch"] == "upgrade/" + tag, "unexpected upgrade branch")
            for parent in (info["U"], info["M"]):
                git(ROOT, "merge-base", "--is-ancestor", parent, info["head"])
        try:
            result = analyze(info["B"], info["U"], info["M"], info.get("C"))
        except (OSError, ValueError, subprocess.CalledProcessError):
            print("analysis_failed: incomplete evidence, publication blocked", file=sys.stderr)
            raise
        if args.action == "analyze":
            if result["C"]:
                from upgrade_bridges import observe
                result["bridge_observations"] = observe(info["B"], info["M"], info["U"], result["C"])
            print(json.dumps({**info, **result}, ensure_ascii=False, indent=2))
            return
        if args.action == "generate":
            files = generate(info, result)
            for path, data in files.items():
                write_private(directory, "drafts/" + info["C"] + "/" + path, data)
        if args.action == "verify":
            require(not result["candidate_control"], "control plane changed")
            verify(info, info["C"])
        info["database"] = result["database"]
    if record.exists() and args.run_id is None:
        previous = json.loads(record.read_text(encoding="utf8"))
        if checkpoint_valid(previous, json.loads(json.dumps(info))):
            args.run_id = previous.get("run_id")
    info.update(phase=args.action, elapsed_seconds=round(time.monotonic() - start, 3), run_id=args.run_id)
    write_private(directory, "state.json", json.dumps(info, indent=2))
    print(json.dumps(info, indent=2))


if __name__ == "__main__":
    main()
