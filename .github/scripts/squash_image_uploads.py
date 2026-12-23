#!/usr/bin/env python3
"""Squash consecutive automated upload commits into one commit per day.

The rewrite is deterministic, preserves every original non-upload commit's
metadata/message/tree, keeps the final tree byte-identical, and only pushes with
an explicit force-with-lease against the exact commit it inspected.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys

HKT = dt.timezone(dt.timedelta(hours=8))
TZ_LABEL = "Asia/Hong_Kong (UTC+08:00)"
VERSION = "image-uploads-v1"
RAW_PATTERNS = (
    re.compile(r"^upload:\s+", re.I),
    re.compile(r"^add problem image\s+", re.I),
)
MARKER_RE = re.compile(r"(?m)^Auto-Squash:\s*" + re.escape(VERSION) + r"\s*$")
DATE_RE = re.compile(r"(?m)^Upload-Date:\s*(\d{4}-\d{2}-\d{2})\s*$")
COUNT_RE = re.compile(r"(?m)^Upload-Commits:\s*(\d+)\s*$")


def git(*args: str, input_bytes: bytes | None = None, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=check)


def read_commits() -> list[dict]:
    shas = git("rev-list", "--reverse", "--topo-order", "HEAD").stdout.decode().split()
    fmt = "%T%x00%P%x00%an%x00%ae%x00%aI%x00%cn%x00%ce%x00%cI%x00%B%x00%x00"
    commits = []
    for sha in shas:
        out = git("show", "-s", "--no-patch", "--format=" + fmt, sha).stdout
        p = out.split(b"\x00")
        if len(p) < 9:
            raise RuntimeError("cannot parse commit " + sha)
        def dec(i: int) -> str:
            return p[i].decode("utf-8", "replace")
        commits.append({
            "sha": sha, "tree": dec(0), "parents": dec(1).split(), "author_name": dec(2),
            "author_email": dec(3), "author_date": dec(4), "committer_name": dec(5),
            "committer_email": dec(6), "committer_date": dec(7), "message": p[8],
        })
    return commits


def classify(c: dict):
    text = c["message"].decode("utf-8", "replace")
    if MARKER_RE.search(text):
        d = DATE_RE.search(text); n = COUNT_RE.search(text)
        if not d or not n:
            raise RuntimeError("daily batch marker missing metadata: " + c["sha"])
        return {"kind": "marker", "date": d.group(1), "count": int(n.group(1))}
    first = text.splitlines()[0] if text.splitlines() else ""
    if any(r.search(first) for r in RAW_PATTERNS):
        stamp = dt.datetime.fromisoformat(c["committer_date"].replace("Z", "+00:00"))
        return {"kind": "raw", "date": stamp.astimezone(HKT).date().isoformat(), "count": 1}
    return None


def batch_message(date: str, count: int) -> bytes:
    return (
        f"chore(uploads): daily upload batch {date} ({count} uploads)\n\n"
        f"Automatically squashed {count} automated upload commits from {date} into one daily batch.\n"
        f"Grouping timezone: {TZ_LABEL}.\n\n"
        f"Upload-Date: {date}\nUpload-Commits: {count}\nAuto-Squash: {VERSION}\n"
    ).encode("utf-8")


def make_commit(tree: str, parents: list[str], meta: dict, message: bytes) -> str:
    args = ["commit-tree", tree]
    for p in parents:
        args += ["-p", p]
    env = os.environ.copy()
    env.update({
        "GIT_AUTHOR_NAME": meta["author_name"], "GIT_AUTHOR_EMAIL": meta["author_email"],
        "GIT_AUTHOR_DATE": meta["author_date"], "GIT_COMMITTER_NAME": meta["committer_name"],
        "GIT_COMMITTER_EMAIL": meta["committer_email"], "GIT_COMMITTER_DATE": meta["committer_date"],
    })
    r = subprocess.run(["git", *args], input=message, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
    if r.returncode:
        raise RuntimeError(r.stderr.decode("utf-8", "replace"))
    return r.stdout.decode().strip()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="create the rewritten commit graph locally")
    ap.add_argument("--push", action="store_true", help="with --apply, back up original main then force-with-lease push")
    ap.add_argument("--backup-branch", default="backup/pre-daily-upload-squash")
    args = ap.parse_args()
    if args.push and not args.apply:
        ap.error("--push requires --apply")

    old_head = git("rev-parse", "HEAD").stdout.decode().strip()
    old_tree = git("rev-parse", "HEAD^{tree}").stdout.decode().strip()
    commits = read_commits()
    info = [classify(c) for c in commits]

    # Dry-run plan first. A single raw upload or an existing daily marker is already fine.
    plan = []
    i = 0
    while i < len(commits):
        if not info[i]:
            i += 1
            continue
        date = info[i]["date"]
        j = i + 1
        total = info[i]["count"]
        while j < len(commits) and info[j] and info[j]["date"] == date:
            total += info[j]["count"]
            j += 1
        if j - i >= 2:
            plan.append({"index": i, "end": j, "date": date, "source_commits": j - i, "original_uploads": total})
        i = j

    raw_uploads = sum(1 for x in info if x and x["kind"] == "raw")
    summary = {
        "oldHead": old_head, "oldTree": old_tree, "commitsBefore": len(commits),
        "automatedUploadCommitsFound": raw_uploads, "dailyMarkersFound": sum(1 for x in info if x and x["kind"] == "marker"),
        "groupsToSquash": len(plan), "plan": plan, "changed": bool(plan), "newHead": old_head,
    }
    if plan:
        mapping = {}; rebuilt = []; new_head = old_head
        i = 0
        plan_by_start = {p["index"]: p for p in plan}
        while i < len(commits):
            c = commits[i]; inf = info[i]
            if i in plan_by_start:
                p = plan_by_start[i]; last = commits[p["end"] - 1]
                new_parents = [mapping[par] for par in c["parents"]]
                new_sha = make_commit(last["tree"], new_parents, last, batch_message(p["date"], p["original_uploads"]))
                for k in range(i, p["end"]):
                    mapping[commits[k]["sha"]] = new_sha
                new_head = new_sha; rebuilt.append((new_sha, "squash", p["original_uploads"], p["date"]))
                i = p["end"]; continue
            new_parents = [mapping.get(par, par) for par in c["parents"]]
            if new_parents == c["parents"]:
                new_sha = c["sha"]
            else:
                new_sha = make_commit(c["tree"], new_parents, c, c["message"])
            mapping[c["sha"]] = new_sha; new_head = new_sha
            rebuilt.append((new_sha, "same" if new_sha == c["sha"] else "rebased", 0, ""))
            i += 1
        new_tree = git("rev-parse", new_head + "^{tree}").stdout.decode().strip()
        if new_tree != old_tree:
            raise RuntimeError(f"tree mismatch after rewrite: {old_tree} != {new_tree}")
        new_count = int(git("rev-list", "--count", new_head).stdout.decode().strip())
        summary.update({"newHead": new_head, "newTree": new_tree, "commitsAfter": new_count,
                        "commitsRemoved": len(commits) - new_count, "treeIdentical": new_tree == old_tree})
        if args.apply:
            git("update-ref", "refs/heads/action-daily-upload-squash", new_head)
            print("Created rewritten graph: action-daily-upload-squash ->", new_head)
            if args.push:
                ref = "refs/heads/" + args.backup_branch
                exists = subprocess.run(["git", "ls-remote", "--exit-code", "--heads", "origin", args.backup_branch], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
                if not exists:
                    print("Creating backup branch", args.backup_branch, "->", old_head)
                    git("push", "origin", old_head + ":" + ref)
                push = git("push", "--force-with-lease=refs/heads/main:" + old_head, "origin", new_head + ":refs/heads/main", check=False)
                if push.returncode:
                    sys.stderr.write(push.stderr.decode("utf-8", "replace") + "\n")
                    raise SystemExit(push.returncode)
                print("Force-with-lease push succeeded:", old_head, "->", new_head)
        else:
            print("Dry run: commit graph written only to temporary objects; main was not changed.")
    else:
        summary.update({"newHead": old_head, "commitsAfter": len(commits), "commitsRemoved": 0, "treeIdentical": True})
        print("Nothing to squash: every automated upload commit is already alone on its day.")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    gh_summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if gh_summary:
        with open(gh_summary, "a", encoding="utf-8") as f:
            f.write("## Daily image-upload squash\n\n")
            f.write(f"- Result: **{'rewritten' if plan else 'already clean'}**\n")
            f.write(f"- Commits: **{summary['commitsBefore']} → {summary['commitsAfter']}** ({summary.get('commitsRemoved', 0)} removed)\n")
            f.write(f"- Automated upload commits before: **{raw_uploads}**; daily markers before: **{summary['dailyMarkersFound']}**\n")
            f.write(f"- Tree unchanged: **{summary.get('treeIdentical')}**\n")
            if plan:
                f.write(f"- HEAD: {old_head[:12]} → {summary['newHead'][:12]}\n\n")
                f.write("| HKT date | Upload commits merged |\n|---|---:|\n")
                for p in plan:
                    f.write(f"| {p['date']} | {p['original_uploads']} |\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
