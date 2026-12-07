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

import base64
import hashlib
import os
import re
from dataclasses import dataclass, field

import cmdeval
import macros
import toolchain

FLAG_VARS = (
    "USER_CFLAGS", "USER_CFLAGS_GLOBAL",
    "USER_CXXFLAGS", "USER_CXXFLAGS_GLOBAL",
    "USER_CONLYFLAGS", "USER_CONLYFLAGS_GLOBAL",
    "LDFLAGS", "LDFLAGS_GLOBAL",
    "OBJADDE", "OBJADDE_GLOBAL",
    "EXTRALIBS",
    # module variables the conf appends to (YQL_ABI_FLAGS goes to CXXFLAGS)
    "CFLAGS", "CXXFLAGS", "CONLYFLAGS",
)

# conf variables of the link line of a program, after LDFLAGS (_EXE_FLAGS)
LINK_VARS = ("C_SYSTEM_LIBRARIES_INTERCEPT", "C_SYSTEM_LIBRARIES")

# variables of the module the generator reads
MODEL_VARS = (
    "NOUTIL", "NO_RUNTIME", "USE_ARCADIA_LIBM", "NO_COMPILER_WARNINGS", "NO_WSHADOW",
    "ALLOCATOR", "MODULE_TAG", "PEERDIR_TAGS", "MODULE_PREFIX", "MODULE_SUFFIX",
    "NO_PLATFORM", "NOPLATFORM", "PROVIDES", "MODULE_TYPE", "MODULE_LANG",
    "USE_UTIL", "_USE_LINKER", "NO_OPTIMIZE", "_AR_PLUGIN",
)

# the outputs of commands that are compiled into the module
COMPILED = {"c", "cc", "cpp", "cxx", "C", "m", "mm", "S", "s", "asm"}
# the compilations with flags of their own (SRC_C_SSE41, SRC_C_AVX2 and the
# like): a command of the conf compiles the file, its .o is an object of the
# module. (SRC(file flags), macro _SRC, is a source with flags instead.)
OBJECT_MACROS = {"_SRC_CPP_CUSTOM_FLAGS", "_SRC_C_CUSTOM_FLAGS"}
# what the toolchain of GN compiles itself (gen.COMPILED): the .o of a _SRC
# command with such an input is that of SRC(file flags), which the module
# compiles as a source with flags
GN_COMPILED = {"c", "cc", "cpp", "cxx", "C", "m", "mm", "S", "s"}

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
    outputs: list        # [str] $(BUILD_ROOT)/...
    auto_outputs: list   # the outputs that become sources of the module
    words: list = field(default_factory=list)     # cmdeval.Word
    inputs: list = field(default_factory=list)    # [str] from the root, or $(BUILD_ROOT)/...
    tools: list = field(default_factory=list)     # [str] directories of tool programs
    peerdirs: list = field(default_factory=list)  # .PEERDIR of the macros it calls
    addincl: list = field(default_factory=list)   # output directories with addincl
    # the command lines as ya runs them (see render_argv): [{"args": [str],
    # "cwd": str or None, "stdout": str or None, "env": {str: str}}]
    argv: list = field(default_factory=list)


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
    self_peers: list = field(default_factory=list)  # variants of the same multimodule it depends on (.PEERDIRSELF)
    addincl: list = field(default_factory=list)    # [(dir, 'local'|'global'|'one_level', lang)]
    srcdirs: list = field(default_factory=list)
    flags: dict = field(default_factory=dict)
    vars: dict = field(default_factory=dict)
    commands: list = field(default_factory=list)
    recurse: list = field(default_factory=list)
    props: dict = field(default_factory=dict)
    unresolved: list = field(default_factory=list)  # sources found nowhere
    # the flags of the compile command of the conf (_SRC_cpp, _SRC_c) in the
    # module, less the compiler, -c, -o, the source and the include
    # directories: "cpp" -> [str], "c" -> [str]
    compile: dict = field(default_factory=dict)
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


def _input_path(text, root, moddir, srcdirs):
    if text.startswith("${ARCADIA_BUILD_ROOT}/"):
        text = "$(BUILD_ROOT)/" + text[len("${ARCADIA_BUILD_ROOT}/"):]
    elif text.startswith("${ARCADIA_ROOT}/"):
        text = "$(SOURCE_ROOT)/" + text[len("${ARCADIA_ROOT}/"):]
    if text.startswith("$(BUILD_ROOT)/"):
        return text
    if text.startswith("$(SOURCE_ROOT)/"):
        return text[len("$(SOURCE_ROOT)/"):]
    if text.startswith(root.rstrip("/") + "/"):
        return os.path.normpath(text[len(root.rstrip("/")) + 1:])
    for d in [moddir] + srcdirs + [""]:
        rel = os.path.normpath(os.path.join(d, text)) if d else os.path.normpath(text)
        if os.path.exists(os.path.join(root, rel)):
            return rel
    return os.path.normpath(os.path.join(moddir, text))


def _output_path(word, main_input, root, moddir, from_srcs=False):
    """Where ymake puts an output: $(BUILD_ROOT)/ as written; a relative one
    in the build directory of the module, or with norel in that of the
    main input (ya graph: draft/x.proto -> $(BUILD_ROOT)/<moddir>/draft/x.pb.h).
    A name without directories (nopath) made by SRCS (_SRC) from a file in a
    subdirectory of the module goes to <moddir>/_/<subdirectory> (ya graph:
    util datetime/parser.rl6 -> $(BUILD_ROOT)/util/_/datetime/parser.rl6.cpp;
    CHECK_CONFIG_H(src/lib/ares_setup.h) of c-ares is not moved)."""
    t = word.ref if word.ref is not None else word.text
    if t.startswith("$(BUILD_ROOT)/"):
        return os.path.normpath(t).replace("$(BUILD_ROOT)", "$(BUILD_ROOT)", 1)
    if t.startswith(root.rstrip("/") + "/"):
        return "$(BUILD_ROOT)/" + os.path.normpath(t[len(root.rstrip("/")) + 1:])
    if word.has("norel") and main_input and not main_input.startswith("$("):
        # the directories of the name are those of the input already (SRC
        # cpp/src/generated/File.fbs -> <moddir>/cpp/src/generated/File.fbs.h)
        return "$(BUILD_ROOT)/" + os.path.normpath(os.path.join(os.path.dirname(main_input),
                                                                os.path.basename(t)))
    if from_srcs and word.has("_nopath") and "/" not in t and main_input and not main_input.startswith("$("):
        sub = os.path.relpath(os.path.dirname(main_input), moddir) if moddir else os.path.dirname(main_input)
        if sub not in ("", ".") and not sub.startswith(".."):
            return "$(BUILD_ROOT)/" + os.path.normpath(os.path.join(moddir, "_", sub, t))
    return "$(BUILD_ROOT)/" + os.path.normpath(os.path.join(moddir, t))


def make_command(ce, macro, cmd, frame, root, moddir, srcdirs, from_srcs=False):
    """Command of a .CMD evaluated by cmdeval.CmdEval `ce`."""
    got = ce.run(cmd, frame or {})
    inputs = []
    for w in got.with_role("input"):
        t = w.ref if w.ref is not None else w.text
        if t and not t.startswith("$") or t.startswith("$("):
            inputs.append(_input_path(t, root, moddir, srcdirs))
    main = next((i for i in inputs if not i.startswith("build/scripts/") and not i.endswith(".py")),
                None)
    outs, auto, addincl = [], [], []
    for w in got.with_role("output"):
        t = w.ref if w.ref is not None else w.text
        if not t or "$" in t.replace("$(BUILD_ROOT)", ""):
            continue
        path = _output_path(w, main, root, moddir, from_srcs)
        outs.append(path)
        if not w.has("noauto"):
            auto.append(path)
        if w.has("addincl"):
            d = os.path.dirname(path)
            if d not in addincl:
                addincl.append(d)
    tools = []
    for w in got.with_role("tool"):
        t = w.text.rsplit("=", 1)[-1].strip('"')
        if t.startswith(root.rstrip("/") + "/"):
            t = t[len(root.rstrip("/")) + 1:]
        if t and "$" not in t and t not in tools:
            tools.append(t)
    out = Command(macro, cmd, frame or {}, outs, auto, got.words, inputs, tools,
                  list(got.peerdirs), addincl)
    out.argv = render_argv(got.words, main, root, moddir, srcdirs, from_srcs)
    return out, got


# variables of the ya resources a command runs: the GN build has its own
# (gen.py turns the placeholders into the tools of args.gn)
RESOURCE_TOOLS = {
    "YMAKE_PYTHON3_RESOURCE_GLOBAL": "$(PYTHON3_ROOT)",
    "JDK17_RESOURCE_GLOBAL": "$(JDK_ROOT)",
    "CLANG16_RESOURCE_GLOBAL": "$(CLANG_ROOT)",
}
# include lists ymake makes from ADDINCL FOR <lang>: $(INCLUDE:<lang>) for gen.py
_LANG_INCLUDE_RE = re.compile(r"\$\{?_([A-Z]+)__INCLUDE\}?")


_CFG_NAME_RE = re.compile(r"@([A-Za-z0-9_]+)@|#cmakedefine(?:01)?[ \t]+([A-Za-z0-9_]+)")


def _cfg_vars(args, lookup, root):
    """$CFG_VARS of CONFIGURE_FILE, built into ymake: NAME=value of each
    variable the template names (@NAME@, #cmakedefine[01] NAME) that the
    module or the conf sets (`lookup`: the value or None), sorted, quotes and backslashes escaped as
    build/scripts/configure_file.py reads them."""
    k = next((i for i, a in enumerate(args) if a.endswith("build/scripts/configure_file.py")), None)
    if k is None or k + 1 >= len(args) or not args[k + 1].startswith("$(SOURCE_ROOT)/"):
        return
    path = os.path.join(root, args[k + 1][len("$(SOURCE_ROOT)/"):])
    try:
        with open(path, encoding="utf-8", errors="surrogateescape") as f:
            text = f.read()
    except OSError:
        return
    names = sorted({a or b for a, b in _CFG_NAME_RE.findall(text)})
    for n in names:
        v = lookup(n)
        if v is not None:
            if len(v) >= 2 and v[0] == v[-1] == '"':
                v = v[1:-1]
            args.append("%s=%s" % (n, v.replace("\\", "#BACKSLASH#").replace('"', "#DOUBLE_QUOTE#")))


def _input_ref_path(ref, root, moddir, srcdirs):
    """An input as $(SOURCE_ROOT)/x, or $(BUILD_ROOT)/x if a command makes it."""
    path = _input_path(ref, root, moddir, srcdirs)
    if path.startswith("$("):
        return path
    if not os.path.exists(os.path.join(root, path)):
        return "$(BUILD_ROOT)/" + path
    return "$(SOURCE_ROOT)/" + path


def render_argv(words, main, root, moddir, srcdirs, from_srcs=False):
    """The commands of the words of an evaluated .CMD as ya runs them (the
    ya graph): `&&` separates commands; ${input:X} is $(SOURCE_ROOT)/X or
    $(BUILD_ROOT)/X, with rootrel the path from the root; ${output:X}
    $(BUILD_ROOT)/...; ${tool:DIR} $(TOOL:DIR) (the program of DIR, given
    by gen.py); ${cwd:X} sets the directory of the command (rootdir: the
    source root) and ${stdout:X} its output, neither is an argument; hide
    and kv words are left out. A reference glued to text (--x=${output:Y})
    keeps the text. A plain argument naming an input of the command
    (RUN_PYTHON3(gen.py x.txt IN x.txt)) is that input's path, as ymake
    resolves it."""
    inputs = {}
    tmps = {}
    for w in words:
        ref = w.ref if w.ref is not None else w.text
        if w.has("input") and not w.has("tool") and not w.has("output") and ref and not ref.startswith("$"):
            inputs.setdefault(ref, _input_ref_path(ref, root, moddir, srcdirs))
        elif w.has("output") and ref and not ref.startswith("$"):
            # an argument naming an output (RUN_PROGRAM(... -o x.h OUT x.h))
            inputs.setdefault(ref, _output_path(w, main, root, moddir, from_srcs))
        elif w.has("tmp") and ref and not ref.startswith("$"):
            # a temporary file: an output of the same name if the command
            # has one (the header bison --defines writes, which _BISON_PP
            # names ${tmp;nopath...}), else in the build directory of the
            # module, so that modules do not share it (the .asm of
            # RODATA_COMPILE); also where a later step names it without the
            # role
            tmps.setdefault(ref, _output_path(w, main, root, moddir, from_srcs))
        elif w.has("tool") and ref and not ref.startswith("$"):
            # a tool named in the arguments: --plugin=x=contrib/tools/p
            # with TOOL contrib/tools/p
            d = ref.rsplit("=", 1)[-1].strip('"')
            if d.startswith(root.rstrip("/") + "/"):
                d = d[len(root.rstrip("/")) + 1:]
            inputs.setdefault(d, "$(TOOL:%s)" % d)
    for ref, path in tmps.items():
        inputs.setdefault(ref, path)
    segs = [{"args": [], "cwd": None, "stdout": None, "env": {}}]
    for w in words:
        if w.has("hide") or w.has("kv"):
            continue
        t = w.text
        if t == "&&":
            if segs[-1]["args"]:
                segs.append({"args": [], "cwd": None, "stdout": None, "env": {}})
            continue
        ref = w.ref if w.ref is not None else t
        rendered = None
        if w.has("tool"):
            d = ref.rsplit("=", 1)[-1].strip('"')
            if d.startswith(root.rstrip("/") + "/"):
                d = d[len(root.rstrip("/")) + 1:]
            rendered = "$(TOOL:%s)" % d
        elif w.has("output"):
            path = _output_path(w, main, root, moddir, from_srcs)
            rendered = path[len("$(BUILD_ROOT)/"):] if w.has("rootrel") else path
        elif w.has("tmp") and ref and not ref.startswith("$"):
            rendered = inputs[ref]     # see tmps above
        elif w.has("input") and ref and (not ref.startswith("$") or ref.startswith("$(")):
            path = _input_path(ref, root, moddir, srcdirs)
            if not path.startswith("$(") and not os.path.exists(os.path.join(root, path)):
                path = "$(BUILD_ROOT)/" + path   # made by a command (x.pb.h of GENERATE_ENUM_SERIALIZATION)
            if w.has("rootrel"):
                rendered = path[len("$(BUILD_ROOT)/"):] if path.startswith("$(BUILD_ROOT)/") else path
            elif path.startswith("$("):
                rendered = path
            else:
                rendered = "$(SOURCE_ROOT)/" + path
        if w.has("cwd"):
            if w.has("rootdir"):
                segs[-1]["cwd"] = "$(SOURCE_ROOT)"
            elif rendered:
                segs[-1]["cwd"] = os.path.dirname(rendered)
            elif t:
                # CWD ${ARCADIA_BUILD_ROOT}/dir: a directory, as written
                cwd = t.replace("${ARCADIA_BUILD_ROOT}", "$(BUILD_ROOT)").replace("$ARCADIA_BUILD_ROOT", "$(BUILD_ROOT)")
                cwd = cwd.replace("${ARCADIA_ROOT}", "$(SOURCE_ROOT)").replace("$ARCADIA_ROOT", "$(SOURCE_ROOT)")
                segs[-1]["cwd"] = cwd.replace(root.rstrip("/"), "$(SOURCE_ROOT)")
            continue
        if w.has("stdout"):
            segs[-1]["stdout"] = rendered
            continue
        if w.has("env"):
            # M4=${tool:M4_PATH}: the program; a path of the tree from the root
            k, _, v = t.partition("=")
            v = "$(TOOL:%s)" % v.strip('"') if w.has("tool") else inputs.get(v, v)
            segs[-1]["env"][k] = v.replace(root.rstrip("/"), "$(SOURCE_ROOT)")
            continue
        if rendered is not None:
            arg = t.replace(ref, rendered, 1) if ref in t else rendered
        else:
            arg = inputs.get(t, t)
            if arg == t and "=" in t:
                head, _, tail = t.rpartition("=")
                if tail in inputs:
                    arg = head + "=" + inputs[tail]
        for name, ph in RESOURCE_TOOLS.items():
            arg = arg.replace("${%s}" % name, ph).replace("$" + name, ph)
        arg = _LANG_INCLUDE_RE.sub(lambda m: "$(INCLUDE:%s)" % m.group(1).lower(), arg)
        arg = arg.replace(root.rstrip("/"), "$(SOURCE_ROOT)")
        if re.fullmatch(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?", arg):
            continue    # a variable nobody set: empty, as in ymake
        if len(arg) >= 2 and arg[0] == arg[-1] == "'":
            arg = arg[1:-1]     # ymake drops single quotes ('-passes="..."' of LLVM_BC)
        segs[-1]["args"].append(arg)
    return [s for s in segs if s["args"]]


def build(ev, root):
    """Module from an evaluate.Evaluated."""
    moddir = os.path.dirname(ev.path)
    node = (ev.props.get(".NODE_TYPE") or [""])[-1]
    m = Module(ev.path and moddir, ev.platform, ev.module, ev.multimodule,
               ev.vars.get("REALPRJNAME", ""), node, props=ev.props)
    ce = cmdeval.CmdEval(ev.evaluator, ev.scope)
    srcs_args = []
    single = []     # _SRC(ext file flags...) of SRC(), SRC_C_AVX2()...
    copies = []     # COPY_FILE(...) arguments
    for c in ev.calls:
        name = c.name
        if name == ".CMD" and c.via:
            cmd, got = make_command(ce, c.via[-1], c.args[0], c.frame, root, moddir, m.srcdirs,
                                    "SRCS" in c.via)
            if cmd.outputs or cmd.peerdirs or cmd.tools:
                m.commands.append(cmd)
            for d in cmd.peerdirs:
                if d not in m.peerdirs:
                    m.peerdirs.append(d)
            for d in cmd.addincl:
                m.addincl.append((d, "global", ""))
            _addincl_args(got.addincl, m)
            continue
        if name in (".PEERDIR", ".ADDINCL") and c.via:
            words = [w.text for w in ce.run(c.args[0], c.frame or {}).words]
            if name == ".PEERDIR":
                for d in words:
                    if d and "$" not in d and d not in m.peerdirs:
                        m.peerdirs.append(d)
            else:
                _addincl_args(words, m)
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
        if name == "RESOURCE":
            cmd = resource_command(c.args, root, moddir, m.srcdirs, m.platform,
                                   {o for x in m.commands for o in x.outputs})
            if cmd is not None:
                m.commands.append(cmd)
                m.sources.append(Source(cmd.outputs[0], True, True))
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
            _addincl_args(c.args, m)
        elif name == "SRCDIR":
            for a in c.args:
                rel = _root_rel(a, root, "")
                if rel is not None and rel not in m.srcdirs:
                    m.srcdirs.append(rel)
        elif name in ("EXTRALIBS", "PY_EXTRALIBS"):
            # libraries of the final link: EXTRALIBS is PY_EXTRALIBS in
            # modules (.ALIASES), build/plugins/extralibs.py adds -l to a
            # name and appends to OBJADDE_LIB_GLOBAL, whose words the link
            # command splits (EXTRALIBS("-framework CoreFoundation"))
            for a in c.args:
                lib = a.replace('"', "")
                if not lib.startswith("-"):
                    lib = "-l" + lib
                m.flags.setdefault("EXTRALIBS", []).extend(lib.split())
        elif name in ("RECURSE", "RECURSE_FOR_TESTS"):
            m.recurse.extend(os.path.normpath(os.path.join(moddir, a)) for a in c.args)
        elif name not in _HANDLED and not c.op:
            m.leaves[name] = m.leaves.get(name, 0) + 1
    m.self_peers = (ev.props.get(".PEERDIRSELF") or [""])[-1].split()
    # the variable PEERDIR: SET_APPEND(PEERDIR ...) and PEERDIR+= of the conf
    for a in ev.vars.get("PEERDIR", "").split():
        if a not in ("ADDINCL", "GLOBAL") and "$" not in a and a not in m.peerdirs:
            m.peerdirs.append(a)
    outputs = {}
    for cmd in m.commands:
        for o in cmd.outputs:
            outputs[o] = cmd
            outputs[os.path.basename(o)] = cmd
    # an input that is not in the tree but an output of the module (ARCHIVE
    # of the .pyc stage0pycc writes) is that output
    for cmd in m.commands:
        for k, i in enumerate(cmd.inputs):
            gen = "$(BUILD_ROOT)/" + i
            if not i.startswith("$(") and gen in outputs and not os.path.exists(os.path.join(root, i)):
                cmd.inputs[k] = gen
                if cmd.macro == "RESOURCE":
                    cmd.frame["Inputs"] = [gen if x == i else x for x in cmd.frame["Inputs"]]
    for cmd in m.commands:
        if cmd.macro in COPY_MACROS:
            continue
        for o in cmd.auto_outputs:
            ext = o.rsplit(".", 1)[-1] if "." in os.path.basename(o) else ""
            if ext in COMPILED or (ext == "o" and cmd.macro in OBJECT_MACROS):
                m.sources.append(Source(o, False, True))
            elif ext == "o" and cmd.macro == "_SRC" and not any(
                    i.rsplit(".", 1)[-1] in GN_COMPILED for i in cmd.inputs):
                # the object of a file the toolchain does not compile: .asm
                # (yasm), .rodata on x86_64 (rodata2asm.py and yasm)
                m.sources.append(Source(o, False, True))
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
            m.flags[v] = split_flags(val)
    # the system libraries of the link of a program (_EXE_FLAGS of
    # conf/linkers/ld.conf), variables of the conf, not of the module:
    # linux "-nodefaultlibs -Wl,-lpthread,-lc -lm", macos "-lm"
    for v in LINK_VARS:
        val = ev.evaluator.base(v, ev.scope)
        if val:
            m.flags[v] = split_flags(val)
    for cmd in m.commands:
        for seg in cmd.argv:
            _cfg_vars(seg["args"], lambda n: ev.vars[n] if n in ev.vars else ev.evaluator.base(n, ev.scope), root)
    for v in MODEL_VARS:
        if v in ev.vars:
            m.vars[v] = ev.vars[v]
    # the command evaluator drops the quotes of a word (-DX="v" -> -DX=v);
    # the flag variables keep them as the ya graph does
    # and splits a quoted value with spaces (-DG="a | b" -> -DG=a, |, b)
    quoted = [f for fs in m.flags.values() for f in fs if '"' in f]
    for lang in ("cpp", "c"):
        got = compile_flags(ce, lang, root)
        for f in quoted:
            pieces = f.replace('"', "").split()
            k = 0
            while k + len(pieces) <= len(got):
                if [p.replace('"', "") for p in got[k:k + len(pieces)]] == pieces:
                    got[k:k + len(pieces)] = [f]
                k += 1
        m.compile[lang] = join_flag_args(got)
    add_lang_cflags(m, ce, root)
    return m


_SRC_LANG = {"c": "c", "cc": "cpp", "cpp": "cpp", "cxx": "cpp", "C": "cpp"}


def add_lang_cflags(m, ce, root):
    """$_LANG_CFLAGS_VALUE_NEW of the conf: flags by the name of the source
    before its extension (${pre=$_LANG_CFLAGS_BISON;clear;ext=.y;noext;
    input:SRC}: re_parser.y.cpp gets -Wno-unused-but-set-variable ...).
    They come after SRCFLAGS in ya's command, so they go after the file's
    own flags. compile_flags runs the command on a probe name without
    such a part; here the probe gets the part of the source's name."""
    cache = {}
    for s in m.sources:
        stem, dot, e = os.path.basename(s.path).rpartition(".")
        lang = _SRC_LANG.get(e)
        if not dot or not lang or "." not in stem:
            continue
        inner = stem.split(".", 1)[1]
        key = (lang, inner)
        if key not in cache:
            base = compile_flags(ce, lang, root)
            got = compile_flags(ce, lang, root, "%s.%s.%s" % (_PROBE, inner, lang))
            extra = list(got)
            for f in base:
                if f in extra:
                    extra.remove(f)
            # pre= with a variable of several flags gives one word
            cache[key] = [f for w in extra for f in w.split()]
        s.flags = s.flags + [f for f in cache[key] if f not in s.flags]


# the compiler options whose argument is the next word: an option and its
# argument are one flag (FLAG_ARG_SEP between them), so that comparing and
# deduplicating flags never separates them (-Xclang -fdebug-compilation-dir
# -Xclang /tmp has the same option twice)
FLAG_ARG_OPTIONS = {
    "-Xclang", "-mllvm", "-Xlinker", "-Xpreprocessor", "-Xassembler",
    "-include", "-imacros", "-isystem", "-iquote", "-idirafter",
    "-arch", "-target", "-x", "-framework", "-weak_framework",
}
FLAG_ARG_SEP = "\x1f"


def join_flag_args(words):
    out = []
    i = 0
    while i < len(words):
        if words[i] in FLAG_ARG_OPTIONS and i + 1 < len(words):
            out.append(words[i] + FLAG_ARG_SEP + words[i + 1])
            i += 2
        else:
            out.append(words[i])
            i += 1
    return out


_PROBE = "__ya2gn_probe__"
UNSET_RE = re.compile(r"\$(?!\()")      # $NAME, ${...} left unexpanded (unset)


def compile_flags(ce, lang, root, probe=None):
    """The flags of `$_SRC_<lang>(file)` in the module: the part of the
    command that runs the compiler, without the compiler, -c, -o OUT, the
    file, the include directories (-I: the generator writes them from
    ADDINCL) and the references to unset variables."""
    probe = probe or "%s.%s" % (_PROBE, lang)
    words = [w.text for w in ce.run("$_SRC_%s(%s)" % (lang, probe), {}).words
             if not w.has("hide")]
    segments = [[]]
    for w in words:
        if w == "&&":
            segments.append([])
        else:
            segments[-1].append(w)
    run = next((s for s in segments if s and s[0] in ('clang', 'clang++', '"clang"', '"clang++"')), [])
    out = []
    skip = False
    for w in run[1:]:
        if skip:
            skip = False
            continue
        if w == "-o":
            skip = True
            continue
        if " " in w and UNSET_RE.search(w) and '"' not in w:
            # pre= of a variable of several flags is one word; drop its unset
            # part ("-Wno-x $_DISABLE_CLANG_COVERAGE_CFLAGS")
            w = " ".join(t for t in w.split() if not UNSET_RE.search(t))
            if not w:
                continue
        if w == "-c" or _PROBE in w or w.startswith("-I") or UNSET_RE.search(w):
            continue
        # ${ARCADIA_ROOT}: the root the evaluator was given, or "."
        w = w.replace(root.rstrip("/"), "$(SOURCE_ROOT)")
        if w.endswith("=."):
            w = w[:-1] + "$(SOURCE_ROOT)"
        w = w.replace("=.=", "=$(SOURCE_ROOT)=").replace("=./=", "=$(SOURCE_ROOT)/=")
        out.append(w)
    return out


_ROOTREL_RE = re.compile(r'\$\{rootrel;input:"([^"]*)"\}')
_QUOTED_VALUE_RE = re.compile(r'^([^="]*)="(.*)"$', re.S)
_RESOURCE_FLAGS = ("DONT_PARSE", "DONT_COMPRESS", "FORCE_TEXT")


def resource_command(args, root, moddir, srcdirs, platform="", outputs=()):
    """RESOURCE([FORCE_TEXT] [Src Key]* [- Key=Value]*), built into ymake: the
    files go into an object of the module, compressed by tools/rescompressor,
    with the registration tools/rescompiler writes (build/scripts/objcopy.py
    on darwin and linux). The object is a GLOBAL source (the resources are
    found at run time, nothing refers to them)."""
    words = [a for a in args if a not in _RESOURCE_FLAGS]
    inputs, keys, kvs = [], [], []
    i = 0
    while i < len(words):
        if words[i] == "-":
            if i + 1 < len(words):
                kv = _ROOTREL_RE.sub(lambda mm: _input_path(mm.group(1), root, moddir, srcdirs), words[i + 1])
                # the quotes of a value are dropped as for any argument
                # (py/no_check_imports/ID="masks" -> ...=masks in the ya graph)
                kv = _QUOTED_VALUE_RE.sub(r"\1=\2", kv)
                kvs.append(kv)
            i += 2
            continue
        if i + 1 < len(words):
            inputs.append(_input_path(words[i], root, moddir, srcdirs))
            keys.append(words[i + 1])
        i += 2
    if not inputs and not kvs:
        return None
    digest = hashlib.md5("\n".join(inputs + keys + kvs).encode()).hexdigest()[:26]
    out = "$(BUILD_ROOT)/%s/objcopy_%s.o" % (moddir, digest)
    # a file of the module that is not in the tree is its output: RESOURCE of
    # LLVM_BC gets YtCodecFuncs_optimized.16.bc ($(BUILD_ROOT)/... in the ya
    # graph). The name of the object keeps the digest of the name as written
    inputs = ["$(BUILD_ROOT)/" + p if not p.startswith("$(") and not os.path.exists(os.path.join(root, p))
              and "$(BUILD_ROOT)/" + p in outputs else p for p in inputs]
    cmd = Command("RESOURCE", "", {"Inputs": inputs, "Keys": keys, "Kvs": kvs}, [out], [],
                  inputs=list(inputs), tools=["tools/rescompressor", "tools/rescompiler"])
    # the command of the ya graph (keys in base64, as objcopy.py reads them)
    args = ["$(PYTHON3_ROOT)/bin/python3", "$(SOURCE_ROOT)/build/scripts/objcopy.py",
            "--compiler", "$(CLANG_ROOT)/bin/clang++", "--objcopy", "$(CLANG_ROOT)/bin/llvm-objcopy",
            "--compressor", "$(TOOL:tools/rescompressor)", "--rescompiler", "$(TOOL:tools/rescompiler)",
            "--output_obj", out, "--target", "$(TARGET_TRIPLE)"]   # the same command on every platform
    if inputs:
        args += ["--inputs"] + [i if i.startswith("$(") else "$(SOURCE_ROOT)/" + i for i in inputs]
        args += ["--keys"] + [base64.b64encode(k.encode()).decode() for k in keys]
    if kvs:
        args += ["--kvs"] + kvs
    cmd.argv = [{"args": args, "cwd": None, "stdout": None, "env": {}}]
    return cmd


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


def _addincl_args(args, m):
    """ADDINCL arguments: GLOBAL / ONE_LEVEL / FOR lang apply to the next
    directory."""
    scope, lang = "local", ""
    args = list(args)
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
            if a and ("$" not in a or a.startswith("$(BUILD_ROOT)")):
                m.addincl.append((a, scope, lang))
            scope, lang = "local", ""
        i += 1


def split_flags(text):
    """The words of a flag variable, as a command line gets them: split at
    whitespace outside quotes (a quote may be escaped: backslash-quote),
    then backslash-quote and backslash-backslash unescaped once."""
    words = []
    cur = []
    quoted = False
    i = 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text) and text[i + 1] in '"\\':
            if text[i + 1] == '"':
                quoted = not quoted
            cur.append(text[i + 1])
            i += 2
            continue
        if c == '"':
            quoted = not quoted
            cur.append(c)
        elif c.isspace() and not quoted:
            if cur:
                words.append("".join(cur))
                cur = []
        else:
            cur.append(c)
        i += 1
    if cur:
        words.append("".join(cur))
    return words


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
