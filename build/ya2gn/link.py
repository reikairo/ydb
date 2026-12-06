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
"""

import os
import sys

FLAG = "--ya-link-order="


def main():
    args = sys.argv[1:]
    order_files = [a[len(FLAG):] for a in args if a.startswith(FLAG)]
    args = [a for a in args if not a.startswith(FLAG)]
    if order_files:
        with open(order_files[-1]) as f:
            pos = {}
            for i, line in enumerate(f):
                pos.setdefault(line.strip(), i)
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
    os.execvp(args[0], args)


if __name__ == "__main__":
    main()
