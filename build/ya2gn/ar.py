#!/usr/bin/env python3
"""Makes the archive of a GN static library, as ya's link_lib.py does.

Usage: ar.py OUTPUT [--ya-ar-plugin=PLUGIN]... -- COMMAND...

Removes OUTPUT, runs COMMAND (the archiver), then each PLUGIN of the
module's AR_PLUGIN (contrib/libs/openssl/ar.pyplugin renames the symbols of
the archive to v1_...). A plugin gets the arguments link_lib.py gives it:
the archive, "--" and the archiver (it finds llvm-nm and llvm-objcopy next
to it).
"""

import os
import subprocess
import sys

FLAG = "--ya-ar-plugin="


def main():
    out = sys.argv[1]
    sep = sys.argv.index("--")
    plugins = [a[len(FLAG):] for a in sys.argv[2:sep] if a.startswith(FLAG)]
    cmd = sys.argv[sep + 1:]
    if os.path.exists(out):
        os.remove(out)
    subprocess.check_call(cmd)
    for p in plugins:
        subprocess.check_call([sys.executable, p, out, "--", cmd[0]])


if __name__ == "__main__":
    main()
