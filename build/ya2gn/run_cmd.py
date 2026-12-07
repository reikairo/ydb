#!/usr/bin/env python3
"""Runs the command of a ya.make macro for the GN build, as ya runs it (the
command lines model.render_argv makes, the tools and include lists filled
in by gen.py).

Usage: run_cmd.py --source-root DIR --build-root DIR [--root NAME=PATH]...
                  [--cc-flags FLAGS] SPEC

SPEC is JSON: {"outputs": [path], "cmds": [{"args": [str], "cwd": str or
null, "stdout": str or null, "env": {str: str}}]}. In every string
$(SOURCE_ROOT), $(BUILD_ROOT) and $(NAME) of --root are replaced;
$(PYTHON3_ROOT)/bin/python3 is this python. The commands run one after the
other in the build root unless cwd says otherwise; the directories of the
outputs are made first. A command running clang or clang++ (the
C_COMPILER/CXX_COMPILER of the conf) runs the one in $(CLANG_ROOT)/bin; the
clang of $(CLANG_ROOT) gets --cc-flags (the sysroot of the GN toolchain)
after it, also when a wrapper runs it (LLVM_BC: clang_wrapper.py).
$(CLANG_ROOT)/bin comes first in the PATH of the commands.
"""

import argparse
import json
import os
import shlex
import subprocess
import sys


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source-root", required=True)
    ap.add_argument("--build-root", required=True)
    ap.add_argument("--root", action="append", default=[])
    ap.add_argument("--cc-flags", default="")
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
        if c["args"] and c["args"][0] in ("clang", "clang++"):
            c["args"][0] = "$(CLANG_ROOT)/bin/" + c["args"][0]
        args = []
        for i, x in enumerate(c["args"]):
            args.append(sub(x))
            # not after an option (objcopy.py --compiler CLANG: the value of
            # the option, the script takes no compiler flags)
            if x in ("$(CLANG_ROOT)/bin/clang", "$(CLANG_ROOT)/bin/clang++") and \
                    not (i > 0 and c["args"][i - 1].startswith("-")):
                args.extend(shlex.split(a.cc_flags))
        cwd = sub(c["cwd"]) if c.get("cwd") else roots["$(BUILD_ROOT)"]
        env = dict(os.environ)
        env["ARCADIA_ROOT_DISTBUILD"] = roots["$(SOURCE_ROOT)"]
        # the bare clang++ a script runs itself (build_info_gen.py: the
        # compiler of the __args file, `clang++ --version`) is that clang too
        if "$(CLANG_ROOT)" in roots:
            env["PATH"] = roots["$(CLANG_ROOT)"] + "/bin" + os.pathsep + env.get("PATH", "")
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
