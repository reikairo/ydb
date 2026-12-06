#!/usr/bin/env python3
"""Makes the archive of a GN static library, as ya's link_lib.py does.

Usage: ar.py OUTPUT [--full-format=FMT] [--ya-ar-plugin=PLUGIN]... -- COMMAND...

Removes OUTPUT, runs COMMAND (the archiver: a thin archive, rcsT), then each
PLUGIN of the
module's AR_PLUGIN (contrib/libs/openssl/ar.pyplugin renames the symbols of
the archive to v1_...). A plugin gets the arguments link_lib.py gives it:
the archive, "--" and the archiver (it finds llvm-nm and llvm-objcopy next
to it). With a plugin the archive is a full one (rcs, --format=FMT): the
plugin rewrites the members.
"""

import os
import subprocess
import sys

FLAG = "--ya-ar-plugin="


def main():
    out = sys.argv[1]
    sep = sys.argv.index("--")
    plugins = [a[len(FLAG):] for a in sys.argv[2:sep] if a.startswith(FLAG)]
    full = [a.split("=", 1)[1] for a in sys.argv[2:sep] if a.startswith("--full-format=")]
    cmd = sys.argv[sep + 1:]
    if plugins:
        # a full archive (the plugin rewrites its members), not a thin one
        cmd = ["rcs" if a == "rcsT" else a for a in cmd]
        if full:
            cmd = ["--format=" + full[-1] if a == "--format=gnu" else a for a in cmd]
    if os.path.exists(out):
        os.remove(out)
    subprocess.check_call(cmd)
    for p in plugins:
        subprocess.check_call([sys.executable, p, out, "--", cmd[0]])


if __name__ == "__main__":
    main()
