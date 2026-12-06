#!/usr/bin/env python3
"""Runs the command of a ya.make macro for the GN build, as ya runs it (the
command lines model.render_argv makes, the tools and include lists filled
in by gen.py).

Usage: run_cmd.py --source-root DIR --build-root DIR [--root NAME=PATH]... SPEC

SPEC is JSON: {"outputs": [path], "cmds": [{"args": [str], "cwd": str or
null, "stdout": str or null, "env": {str: str}}]}. In every string
$(SOURCE_ROOT), $(BUILD_ROOT) and $(NAME) of --root are replaced;
$(PYTHON3_ROOT)/bin/python3 is this python. The commands run one after the
other in the build root unless cwd says otherwise; the directories of the
outputs are made first.
"""

import argparse
import json
import os
import subprocess
import sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--build-root", required=True)
    ap.add_argument("--root", action="append", default=[])
    ap.add_argument("spec")
    a = ap.parse_args()
    roots = {
        "$(PYTHON3_ROOT)/bin/python3": sys.executable,
        "$(SOURCE_ROOT)": os.path.abspath(a.source_root).rstrip("/"),
        "$(BUILD_ROOT)": os.path.abspath(a.build_root).rstrip("/"),
    }
    for r in a.root:
        name, _, path = r.partition("=")
        roots["$(%s)" % name] = path.rstrip("/")

    def sub(s):
        for k, v in roots.items():
            s = s.replace(k, v)
        return s

    spec = json.loads(a.spec)
    for o in spec.get("outputs", []):
        os.makedirs(os.path.dirname(sub(o)), exist_ok=True)
    for c in spec["cmds"]:
        args = [sub(x) for x in c["args"]]
        cwd = sub(c["cwd"]) if c.get("cwd") else roots["$(BUILD_ROOT)"]
        env = dict(os.environ)
        env["ARCADIA_ROOT_DISTBUILD"] = roots["$(SOURCE_ROOT)"]
        env.update({k: sub(v) for k, v in c.get("env", {}).items()})
        stdout = None
        if c.get("stdout"):
            path = sub(c["stdout"])
            os.makedirs(os.path.dirname(path), exist_ok=True)
            stdout = open(path, "wb")
        try:
            rc = subprocess.call(args, cwd=cwd, env=env, stdout=stdout)
        finally:
            if stdout is not None:
                stdout.close()
        if rc != 0:
            sys.stderr.write("run_cmd.py: exit code %d: %s\n" % (rc, " ".join(args)))
            return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
