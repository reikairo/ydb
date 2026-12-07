#!/usr/bin/env python3
"""Runs the link command of a GN program with its archives in ya's order.

Usage: link.py COMMAND...   (the link command of the toolchain)

The order of the archives decides which member defines a symbol that two
archives have: the linker takes the member of the archive it meets first
(contrib/tools/bison/lib has its own locale_charset, the libiconv it peers
has one too: with bison/lib first both members are loaded and the link
fails with a duplicate symbol). ya puts every library after the libraries
it depends on (a post-order walk of the PEERDIRs); GN puts a library before
its dependencies. gen.py writes the order of ya for each program to a file
(one directory of a library per line) and passes it in the ldflags as
--ya-link-order=FILE; this script takes that argument out and sorts the
archives (the arguments ending in .a) by the position of their directory
(obj/<dir>/lib<name>.a) in the file. Archives of a directory the file does
not list keep their order, after the others. Other arguments stay where
they are: the archives fill the places the archives had.

Lines "plugin PATH" and "input PATH" of the file are the LD_PLUGIN scripts
of the modules the program links and their inputs (the .pyres packs of
PY_SRCS); they run before the linker as in link_exe.py (run_plugins).
"""

import json
import os
import shlex
import subprocess
import sys

FLAG = "--ya-link-order="
BUILD_ROOT = "$(BUILD_ROOT)/"
GEN = "gen/"   # root_gen_dir, relative to the out dir (the directory of the link)


def run_plugins(args, plugins, inputs):
    """Runs the LD_PLUGIN scripts as link_exe.py does: each gets the link
    command with its inputs between --start-plugin-inputs and
    --end-plugin-inputs and prints the command to run (JSON) or nothing;
    the inputs are left out of the final command."""
    rest = ["--start-plugin-inputs"] + inputs + ["--end-plugin-inputs"] + args[1:]
    for p in sorted(plugins):
        res = subprocess.check_output([sys.executable, p, args[0]] + rest).decode().strip()
        if res:
            rest = json.loads(res)[1:]
    ib, ie = rest.index("--start-plugin-inputs"), rest.index("--end-plugin-inputs")
    return [args[0]] + rest[:ib] + rest[ie + 1:]


def expand(args):
    """The arguments with each @FILE (the response file of the toolchain:
    objects and archives) replaced by the words of the file. The linker gets
    them as separate arguments: each is short, while the command ninja runs
    is one argument of sh -c (128 KiB on linux)."""
    out = []
    for a in args:
        if a.startswith("@") and os.path.isfile(a[1:]):
            with open(a[1:]) as f:
                out.extend(shlex.split(f.read()))
        else:
            out.append(a)
    return out


def main():
    args = expand(sys.argv[1:])
    order_files = [a[len(FLAG):] for a in args if a.startswith(FLAG)]
    args = [a for a in args if not a.startswith(FLAG)]
    if order_files:
        pos, plugins, inputs = {}, [], []
        with open(order_files[-1]) as f:
            for i, line in enumerate(f):
                line = line.strip()
                kind, _, path = line.partition(" ")
                path = GEN + path[len(BUILD_ROOT):] if path.startswith(BUILD_ROOT) else path
                if kind == "plugin":
                    plugins.append(path)
                elif kind == "input":
                    inputs.append(path)
                else:
                    pos.setdefault(line, i)
        places = [i for i, a in enumerate(args) if a.endswith(".a") and not a.startswith("-")]
        archives = [args[i] for i in places]

        def key(item):
            n, a = item
            d = os.path.dirname(a)
            d = d[len("obj/"):] if d.startswith("obj/") else d   # GN: relative to the out dir
            return (pos.get(d, len(pos)), n)
        ordered = [a for _, a in sorted(enumerate(archives), key=key)]
        for i, a in zip(places, ordered):
            args[i] = a
        if plugins:
            args = run_plugins(args, plugins, inputs)
    os.execvp(args[0], args)


if __name__ == "__main__":
    main()
