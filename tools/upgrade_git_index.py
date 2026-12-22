"""Exact tree lookups for the upgrade tools. No checkout or persistent cache."""
from __future__ import annotations

import io
import subprocess
import sys
from functools import lru_cache
from pathlib import Path


def git(repo, *args, data=None):
    return subprocess.run(["git", "-C", str(repo), *args], input=data,
                          stdout=subprocess.PIPE, check=True).stdout


@lru_cache(maxsize=12)
def tree(repo, ref):
    result = {}
    for record in git(repo, "ls-tree", "-rtz", ref).split(b"\0"):
        if record:
            meta, name = record.split(b"\t", 1)
            result[name.decode("utf8", "surrogateescape")] = meta.split()[2].decode()
    return result


def blobs(repo, ids):
    ids = sorted(set(ids))
    stream = io.BytesIO(git(repo, "cat-file", "--batch",
                            data="".join(i + "\n" for i in ids).encode()))
    result = {}
    for oid in ids:
        actual, kind, size = stream.readline().split()
        if actual.decode() != oid or kind != b"blob":
            raise ValueError(f"unexpected object for {oid}")
        result[oid] = stream.read(int(size))
        if stream.read(1) != b"\n":
            raise ValueError(f"truncated blob {oid}")
    return result


def changes(repo, base, target):
    raw = git(repo, "diff", "--no-ext-diff", "--no-renames", "--name-status",
              "-z", base, target, "--").decode().split("\0")
    if raw.pop() or len(raw) % 2:
        raise ValueError("invalid diff")
    return dict(zip(raw[1::2], raw[::2]))


def join_rows(repo, base, target, rows, shadow_map):
    before, after = tree(repo, base), tree(repo, target)
    status = changes(repo, base, target)
    relations = {}
    for line in Path(shadow_map).read_text(encoding="utf8").splitlines():
        if line and not line.startswith("#"):
            sources, targets = line.split("\t")[:2]
            for source in sources.split("|"):
                relations.setdefault(source, []).append(("|" + sources + "|", "|" + targets + "|"))
    for line in Path(rows).read_text(encoding="utf8").splitlines():
        fields = line.split("\t")
        path = fields[0]
        if len(fields) != 11 or not all(fields):
            raise ValueError(f"invalid ledger record: {path}")
        source, target = fields[7:9]
        # Preserve contiguous pipe-delimited groups on the same mapping row.
        mapped = any(f"|{source}|" in left and f"|{target}|" in right
                     for left, right in relations.get(source.split("|")[0], []))
        yield "\t".join([line, before.get(path, "@absent"), after.get(path, "@absent"),
                         status.get(path, "-"), str(mapped)])


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf8", newline="\n")
    for row in join_rows(*sys.argv[1:]):
        print(row)
