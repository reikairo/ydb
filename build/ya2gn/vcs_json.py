#!/usr/bin/env python3
"""Writes the vcs.json build/scripts/vcs_info.py reads ($(VCS)/vcs.json of
ya: the VCS data of the build). ya makes it itself; here it comes from git.

Usage: vcs_json.py ROOT OUTPUT      (writes OUTPUT)
       vcs_json.py --inputs ROOT    (prints the git files that change when
                                     HEAD moves, for the action's inputs)

The fields are those of vcs_info.get_default_json; a tree without git gets
the defaults (vcs_info.py gives the same without the file). The commit is
ARCADIA_SOURCE_HG_HASH: GetProgramCommitId of svn_interface.c returns it
when ARCADIA_SOURCE_REVISION is not positive.
"""

import json
import os
import subprocess
import sys


def git(root, *args):
    try:
        return subprocess.check_output(["git", "-C", root] + list(args), stderr=subprocess.DEVNULL,
                                       text=True).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def inputs(root):
    gitdir = git(root, "rev-parse", "--absolute-git-dir")
    if not gitdir:
        return []
    out = []
    for rel in ("HEAD", "logs/HEAD"):
        p = os.path.join(gitdir, rel)
        if os.path.exists(p):
            out.append(p)
    return out


def data(root):
    commit = git(root, "rev-parse", "HEAD")
    if not commit:
        return None
    branch = git(root, "rev-parse", "--abbrev-ref", "HEAD") or "unknown-vcs-branch"
    author = git(root, "log", "-1", "--format=%an") or "<UNKNOWN>"
    summary = git(root, "log", "-1", "--format=%s") or ""
    stamp = int(git(root, "log", "-1", "--format=%ct") or 0)
    dirty = bool(git(root, "status", "--porcelain", "--untracked-files=no"))
    info = "Git info:\n    Branch: %s\n    Commit: %s\n    Author: %s\n    Summary: %s\n" % (
        branch, commit, author, summary)
    return {
        "ARCADIA_SOURCE_HG_HASH": commit,
        "ARCADIA_SOURCE_LAST_AUTHOR": author,
        "ARCADIA_SOURCE_LAST_CHANGE": -1,
        "ARCADIA_SOURCE_PATH": "/",
        "ARCADIA_SOURCE_REVISION": -1,
        "ARCADIA_SOURCE_URL": "",
        "BRANCH": branch,
        "BUILD_DATE": "",
        "BUILD_TIMESTAMP": stamp,
        "BUILD_HOST": "localhost",
        "BUILD_USER": "nobody",
        "CUSTOM_VERSION": "",
        "RELEASE_VERSION": "",
        "PROGRAM_VERSION": info + "\n",
        "SCM_DATA": info,
        "VCS": "git",
        "DIRTY": "dirty" if dirty else "",
        "ARCADIA_PATCH_NUMBER": 0,
        "ARCADIA_TAG": "",
    }


def main():
    if sys.argv[1] == "--inputs":
        print("\n".join(inputs(sys.argv[2])))
        return
    root, out = sys.argv[1], sys.argv[2]
    got = data(root)
    text = json.dumps(got, indent=4, sort_keys=True) if got else "{}"
    with open(out, "w", encoding="utf-8") as f:
        f.write(text + "\n")


if __name__ == "__main__":
    main()
