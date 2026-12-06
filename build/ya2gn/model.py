"""The model of a module for one platform, built from the calls the
evaluator gives (evaluate.Evaluated): what the BUILD.gn generator needs.

    sources     SRCS (GLOBAL marks the next file) and the automatic outputs of
                the module's commands (.CMD with ${output:X} and no noauto,
                as JOIN_SRCS); each found among the outputs, in the module
                directory, the SRCDIR directories or from the root
    peerdirs    PEERDIR calls and PEERDIR += in conf bodies; the keywords
                (ADDINCL, GLOBAL) are taken apart
    addincl     ADDINCL calls and assignments: GLOBAL / ONE_LEVEL / FOR lang
                apply to the next directory
    flags       the final values of USER_CFLAGS, USER_CXXFLAGS,
                USER_CONLYFLAGS, their _GLOBAL parts, LDFLAGS...
    commands    the .CMD properties of the macros called, with their outputs
"""

import os
import re
from dataclasses import dataclass, field

import macros

FLAG_VARS = (
    "USER_CFLAGS", "USER_CFLAGS_GLOBAL",
    "USER_CXXFLAGS", "USER_CXXFLAGS_GLOBAL",
    "USER_CONLYFLAGS", "USER_CONLYFLAGS_GLOBAL",
    "LDFLAGS", "LDFLAGS_GLOBAL",
    "OBJADDE", "OBJADDE_GLOBAL",
    "EXTRALIBS",
)

# variables of the module the generator reads
MODEL_VARS = (
    "NOUTIL", "NO_RUNTIME", "USE_ARCADIA_LIBM", "NO_COMPILER_WARNINGS", "NO_WSHADOW",
    "ALLOCATOR", "MODULE_TAG", "PEERDIR_TAGS", "MODULE_PREFIX", "MODULE_SUFFIX",
    "NO_PLATFORM", "NOPLATFORM", "PROVIDES", "MODULE_TYPE", "MODULE_LANG",
    "USE_UTIL", "_USE_LINKER", "NO_OPTIMIZE",
)

SOURCE_EXTS = {
    "c", "cc", "cpp", "cxx", "C", "m", "mm", "S", "s", "asm", "masm", "yasm",
    "auxcpp", "rl6", "rl", "rl5", "y", "ypp", "l", "lex", "lpp", "proto", "ev", "fbs",
    "fbs64", "gperf", "pyx", "swg", "rodata", "sc", "cfgproto", "in", "xsyn", "h", "hh",
    "hpp", "inc", "ipp", "def", "ld", "supp", "sbom", "pysrc", "cu", "lua",
}


@dataclass
class Source:
    path: str            # relative to the root; a generated file: $(BUILD_ROOT)/...
    is_global: bool = False
    generated: bool = False
    flags: list = field(default_factory=list)   # SRC(file flags...)
    origin: str = ""      # a copy (COPY_FILE AUTO): the file copied, from the root


@dataclass
class Command:
    macro: str           # the macro whose .CMD it is
    cmd: str             # as written
    frame: dict          # the bound parameters
    outputs: list        # [str] relative to the module directory or the root
    auto_outputs: list   # the outputs that become sources of the module


@dataclass
class Module:
    path: str            # the directory, relative to the root
    platform: str
    module: str          # LIBRARY, PROGRAM, CPP_PROTO...
    multimodule: str
    name: str            # REALPRJNAME
    node_type: str       # Library, Program, Bundle... (.NODE_TYPE)
    sources: list = field(default_factory=list)
    peerdirs: list = field(default_factory=list)
    addincl: list = field(default_factory=list)    # [(dir, 'local'|'global'|'one_level', lang)]
    srcdirs: list = field(default_factory=list)
    flags: dict = field(default_factory=dict)
    vars: dict = field(default_factory=dict)
    commands: list = field(default_factory=list)
    recurse: list = field(default_factory=list)
    props: dict = field(default_factory=dict)
    unresolved: list = field(default_factory=list)  # sources found nowhere
    leaves: dict = field(default_factory=dict)      # other leaf calls -> count


# macros whose call copies a file; with AUTO the copy is a source
COPY_MACROS = ("COPY_FILE", "COPY_FILE_WITH_CONTEXT")

# calls the model reads or that do not matter for the build graph
_HANDLED = {
    "SRCS", "PEERDIR", "ADDINCL", "SRCDIR", "RECURSE", "RECURSE_FOR_TESTS",
    "RECURSE_ROOT_RELATIVE", "SET", "SET_APPEND", "SET_APPEND_WITH_GLOBAL", "DEFAULT",
    "ENABLE", "DISABLE", "END", "INCLUDE", "INCLUDE_ONCE", "MESSAGE", "LICENSE",
    "VERSION", "ADD_YTEST", "ADD_CHECK", "CHECK_CONTRIB_CREDITS", "POPULATE_CPP_COVERAGE_FLAGS",
    "_REGISTER_NO_CHECK_IMPORTS", "_PEERDIR_POLICY", "EXCLUDE_TAGS", "INCLUDE_TAGS",
    "ONLY_TAGS", "SUBSCRIBER", "OWNER",
}


def _root_rel(path, root, moddir):
    """A path argument relative to the root, or None for a build-root path;
    a relative one is relative to the module directory."""
    root = root.rstrip("/")
    if path.startswith("$(BUILD_ROOT)/") or path.startswith("${ARCADIA_BUILD_ROOT}/"):
        return None
    if path.startswith(root + "/"):
        return os.path.normpath(path[len(root) + 1:])
    if path.startswith("/"):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(moddir, path)) if moddir else os.path.normpath(path)


_REF_RE = re.compile(r"\$\{([^{}]*(?:\{[^{}]*\}[^{}]*)*):([A-Za-z_][A-Za-z0-9_]*)\}")


def command_outputs(cmd, frame):
    """([output], [automatic output]) of a .CMD: the references
    ${...output...:NAME} to the bound parameters; noauto ones are not
    automatic (they do not become sources)."""
    outs, auto = [], []
    for m in _REF_RE.finditer(cmd):
        mods_text, name = m.group(1), m.group(2)
        mods = [x.strip() for x in mods_text.split(";")]
        if "output" not in [x.partition("=")[0] for x in mods]:
            continue
        words = frame.get(name) if frame else None
        if not words:
            continue
        got = macros._apply([x for x in mods if x.partition("=")[0] in
                             ("pre", "suf", "nopath", "noext")], list(words))
        outs.extend(got)
        if "noauto" not in mods and "hide" not in mods:
            auto.extend(got)
    return outs, auto


def build(ev, root):
    """Module from an evaluate.Evaluated."""
    moddir = os.path.dirname(ev.path)
    node = (ev.props.get(".NODE_TYPE") or [""])[-1]
    m = Module(ev.path and moddir, ev.platform, ev.module, ev.multimodule,
               ev.vars.get("REALPRJNAME", ""), node, props=ev.props)
    srcs_args = []
    single = []     # _SRC(ext file flags...) of SRC(), SRC_C_AVX2()...
    copies = []     # COPY_FILE(...) arguments
    for c in ev.calls:
        name = c.name
        if name == ".CMD" and c.via:
            outs, auto = command_outputs(c.args[0], c.frame)
            if outs:
                m.commands.append(Command(c.via[-1], c.args[0], c.frame, outs, auto))
            continue
        if name.startswith("."):
            continue
        if name == "_SRC" and len(c.args) >= 2:
            if not (c.via and c.via[-1] == "SRCS"):
                single.append(c.args)
            continue
        if name in COPY_MACROS:
            copies.append(c.args)
            continue
        if c.expanded:
            continue
        if name == "SRCS" and not c.op:
            srcs_args.append(c.args)
        elif name == "PEERDIR":
            addincl_next = False
            for a in c.args:
                if a in ("ADDINCL", "GLOBAL"):
                    addincl_next = a == "ADDINCL"
                    continue
                if "$" in a:
                    continue
                if addincl_next:
                    m.addincl.append((a, "local", ""))
                    addincl_next = False
                if a not in m.peerdirs:
                    m.peerdirs.append(a)
        elif name == "ADDINCL":
            scope, lang = "local", ""
            args = list(c.args)
            i = 0
            while i < len(args):
                a = args[i]
                if a == "GLOBAL":
                    scope = "global"
                elif a == "ONE_LEVEL":
                    scope = "one_level"
                elif a == "FOR" and i + 1 < len(args):
                    lang = args[i + 1]
                    i += 1
                else:
                    if "$" not in a or a.startswith("$(BUILD_ROOT)"):
                        m.addincl.append((a, scope, lang))
                    scope, lang = "local", ""
                i += 1
        elif name == "SRCDIR":
            for a in c.args:
                rel = _root_rel(a, root, "")
                if rel is not None and rel not in m.srcdirs:
                    m.srcdirs.append(rel)
        elif name in ("RECURSE", "RECURSE_FOR_TESTS"):
            m.recurse.extend(os.path.normpath(os.path.join(moddir, a)) for a in c.args)
        elif name not in _HANDLED and not c.op:
            m.leaves[name] = m.leaves.get(name, 0) + 1
    outputs = {}
    for cmd in m.commands:
        for o in cmd.outputs:
            outputs[os.path.normpath(o)] = cmd
    for cmd in m.commands:
        for o in cmd.auto_outputs:
            ext = o.rsplit(".", 1)[-1] if "." in o else ""
            if ext in SOURCE_EXTS:
                m.sources.append(Source(_gen_path(o, moddir), False, True))
    for args in copies:
        # COPY_FILE(File Dest [AUTO] [TEXT] [OUTPUT_INCLUDES...] [INDUCED_DEPS...])
        words = [a for a in args if a not in ("TEXT",)]
        auto = "AUTO" in words
        pos = []
        skip = False
        for a in words:
            if a in ("OUTPUT_INCLUDES", "INDUCED_DEPS"):
                skip = True
                continue
            if a == "AUTO":
                skip = False
                continue
            if not skip:
                pos.append(a)
        if len(pos) >= 2 and auto:
            src, dst = pos[0], pos[1]
            ext = dst.rsplit(".", 1)[-1] if "." in dst else ""
            if ext in SOURCE_EXTS:
                origin = _find(src, root, moddir) or src
                m.sources.append(Source(_gen_path(dst, moddir), False, True, origin=origin))
    for args in single:
        src = _resolve(args[1], False, root, moddir, m.srcdirs, outputs, m)
        src.flags = list(args[2:])
        m.sources.append(src)
    for args in srcs_args:
        glob = False
        for a in args:
            if a == "GLOBAL":
                glob = True
                continue
            if "$" in a and not a.startswith("$(BUILD_ROOT)") and root not in a:
                glob = False
                continue
            m.sources.append(_resolve(a, glob, root, moddir, m.srcdirs, outputs, m))
            glob = False
    for v in FLAG_VARS:
        val = ev.vars.get(v)
        if val:
            m.flags[v] = val.split()
    for v in MODEL_VARS:
        if v in ev.vars:
            m.vars[v] = ev.vars[v]
    return m


def _find(path, root, moddir):
    """An existing file named by `path`: absolute under the root, else
    relative to the module directory, else to the root."""
    if path.startswith(root.rstrip("/") + "/"):
        return os.path.normpath(path[len(root.rstrip("/")) + 1:])
    for d in (moddir, ""):
        rel = os.path.normpath(os.path.join(d, path)) if d else os.path.normpath(path)
        if os.path.exists(os.path.join(root, rel)):
            return rel
    return None


def _gen_path(out, moddir):
    if out.startswith("$(BUILD_ROOT)/"):
        return out
    if out.startswith("${ARCADIA_BUILD_ROOT}/"):
        return "$(BUILD_ROOT)/" + out[len("${ARCADIA_BUILD_ROOT}/"):]
    return "$(BUILD_ROOT)/" + os.path.normpath(os.path.join(moddir, out))


def _resolve(arg, glob, root, moddir, srcdirs, outputs, m):
    if arg.startswith("$(BUILD_ROOT)/") or arg.startswith("${ARCADIA_BUILD_ROOT}/"):
        return Source(_gen_path(arg, moddir), glob, True)
    if os.path.normpath(arg) in outputs:
        return Source(_gen_path(arg, moddir), glob, True)
    if arg.startswith(root.rstrip("/") + "/") or arg.startswith("/"):
        rel = _root_rel(arg, root, moddir)
        if os.path.exists(os.path.join(root, rel)):
            return Source(rel, glob)
    else:
        # the module directory, the SRCDIRs, then the root (SRCS may name
        # a file by its path from the root)
        for d in [moddir] + srcdirs + [""]:
            rel = os.path.normpath(os.path.join(d, arg)) if d else os.path.normpath(arg)
            if os.path.exists(os.path.join(root, rel)):
                return Source(rel, glob)
    m.unresolved.append(arg)
    return Source(_root_rel(arg, root, moddir) or arg, glob)
