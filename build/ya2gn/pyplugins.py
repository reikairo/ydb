"""The Python macros of build/plugins/pybuild.py (and _REGISTER_NO_CHECK_IMPORTS,
ADD_CHECK_PY_IMPORTS of ytest.py) reimplemented: each function takes the arguments, the evaluator
and the module scope, and gives the calls the plugin makes (unit.onX(args)
-> ("X", args), unit.on_x -> ("_X", args)), in order.

What the build does not need is left out: lint checks, the dump of
PYTHON_BUILD_DUMP_DIR, cython coverage, the external py files mode of IDEs.
"""

import base64
import hashlib
import json
import os

PY_NAMESPACE_PREFIX = "py/namespace"
BUILTIN_PROTO = "builtin_proto"
PY3_RESFS_PACK_GROUP = 32


class _Unit:
    """What pybuild.py asks ymake's unit for."""

    def __init__(self, ev, scope):
        self.ev = ev
        self.scope = scope
        self.root = ev.root.rstrip("/")
        self.moddir = scope.builtin["MODDIR"]
        self.calls = []

    def get(self, name):
        got = self.ev.lookup(name, self.scope)
        return got if got else ""

    def path(self):
        return "$S/" + self.moddir

    def srcdirs(self):
        out = []
        for c in self.scope.calls:
            if c.name == "SRCDIR":
                for a in c.args:
                    if a.startswith("${ARCADIA_ROOT}/"):
                        a = a[len("${ARCADIA_ROOT}/"):]
                    elif a.startswith(self.root + "/"):
                        a = a[len(self.root) + 1:]
                    out.append(os.path.normpath(a))
        return out

    def resolve_arc_path(self, path):
        """$S/... for a file of the tree: from ${ARCADIA_ROOT}, else in the
        module directory, then the SRCDIRs (ya graph: contrib/tools/python3/
        lib2/py SRCDIR(contrib/tools/python3/Lib) -> srcx Lib/...; a file
        copied to BINDIR is not found: LLVM_BC of yt codec), else ''."""
        if path.startswith("${ARCADIA_ROOT}/"):
            cands = [path[len("${ARCADIA_ROOT}/"):]]
        elif path.startswith(self.root + "/"):
            cands = [path[len(self.root) + 1:]]
        elif path.startswith("${CURDIR}/"):
            cands = [os.path.join(self.moddir, path[len("${CURDIR}/"):])]
        elif path.startswith("$") or path.startswith("/"):
            return ""
        else:
            cands = [os.path.join(d, path) for d in [self.moddir] + self.srcdirs()]
        for rel in cands:
            rel = os.path.normpath(rel)
            if os.path.isfile(os.path.join(self.root, rel)):
                return "$S/" + rel
        return ""

    def call(self, name, args):
        self.calls.append((name, list(args)))


# -- _common.py --------------------------------------------------------------

def pathid(path):
    return base64.b32encode(hashlib.md5(path.encode("utf-8")).digest()).lower().strip(b"=").decode("utf-8")


def listid(items):
    return pathid(str(sorted(items)))


def stripext(fname):
    return fname[: fname.rfind(".")]


def rootrel_arc_src(src, unit):
    if src.startswith("${ARCADIA_ROOT}/"):
        return src[16:]
    if src.startswith("${ARCADIA_BUILD_ROOT}/"):
        return src[22:]
    if src.startswith("${CURDIR}/"):
        return unit.moddir + "/" + src[10:]
    resolved = unit.resolve_arc_path(src)
    if resolved.startswith("$S/"):
        return resolved[3:]
    return src


# -- pybuild.py ----------------------------------------------------------------

def _root_relative(path, unit):
    rel = rootrel_arc_src(path, unit)
    if rel.startswith("${BINDIR}/"):
        return unit.moddir + "/" + rel[len("${BINDIR}/"):]
    resolved = unit.resolve_arc_path(rel)
    if resolved.startswith(("$S/", "$B/")):
        return resolved[3:]
    return rel


def _pack_groups(items, group_size):
    group = []
    for item in sorted(items, key=lambda item: item[1]):
        group.append(item)
        boundary = int(hashlib.md5(item[1].encode("utf-8")).hexdigest()[:8], 16) % group_size == 0
        if boundary or len(group) >= 4 * group_size:
            yield group
            group = []
    if group:
        yield group


def _group_size(unit):
    return max(1, int(unit.get("PY3_RESFS_PACK_GROUP") or PY3_RESFS_PACK_GROUP))


def _add_py3_resfs_packs(unit, items, with_py, with_pyc, kv):
    if not with_py and not with_pyc:
        return False
    flags = []
    if not with_py:
        flags.append("--no-py")
    if not with_pyc:
        flags.append("--no-pyc")
    for idx, group in enumerate(_pack_groups(items, _group_size(unit))):
        extra = kv if idx == 0 else []
        # json of lists, as pybuild.py hashes its tuples
        name = hashlib.md5(json.dumps([flags, [list(g) for g in group], extra]).encode("utf-8")).hexdigest()[:16]
        args = ["pyres_{}.pyres".format(name)]
        if flags:
            args += ["FLAGS"] + flags
        args += ["SRCX"] + [srcx for srcx, _, _ in group]
        args += ["DEST"] + [dest for _, dest, _ in group]
        args += ["SRC"] + [path for _, _, path in group]
        if extra:
            args += ["KV"] + extra
        unit.call("_PY3_RESFS_PACK", args)
    return True


def _split_macro_call(unit, macro, data, item_size, chunk_size=1024, compress=False):
    index = 0
    offset = item_size * chunk_size
    while index + 1 < len(data):
        unit.call(macro, ([] if compress else ["DONT_COMPRESS"]) + data[index:index + offset])
        index += offset


def is_arc_src(src, unit):
    return (src.startswith("${ARCADIA_ROOT}/") or src.startswith("${CURDIR}/")
            or unit.resolve_arc_path(src).startswith("$S/"))


def is_extended_source_search_enabled(path, unit):
    if not is_arc_src(path, unit):
        return False
    if unit.get("NO_EXTENDED_SOURCE_SEARCH") == "yes":
        return False
    if unit.resolve_arc_path(path).startswith(("$S/contrib/python", "$S/contrib/tools/python3")):
        return False
    return True


def to_build_root(path, unit):
    if is_arc_src(path, unit):
        return "${ARCADIA_BUILD_ROOT}/" + rootrel_arc_src(path, unit)
    return path


def uniq_suffix(path, unit):
    if "/" not in path:
        return ""
    return ".{}".format(pathid(unit.path())[:4])


def pb2_arg(suf, path, mod, py_ver, unit):
    return "{path}__int{py_ver}__{suf}={mod}{modsuf}".format(
        path=stripext(to_build_root(path, unit)), suf=suf, mod=mod, modsuf=stripext(suf), py_ver=py_ver)


def ev_arg(path, mod, py_ver, unit):
    return "{}__int{}___ev_pb2.py={}_ev_pb2".format(stripext(to_build_root(path, unit)), py_ver, mod)


def mangle(name):
    if "." not in name:
        return name
    return "".join("{}{}".format(len(s), s) for s in name.split("."))


def is_py3(unit):
    return unit.get("PYTHON2") != "yes"


def py_program(unit, py3):
    if unit.get("USE_ARCADIA_PYTHON") == "yes":
        if py3:
            peers = ["library/python/runtime_py3/main"]
            if unit.get("PYTHON_SQLITE3") != "no":
                peers.append(unit.get("PYTHON3_TOOL_PEERDIR") + "/Modules/_sqlite")
        else:
            peers = ["library/python/runtime/main"]
            if unit.get("PYTHON_SQLITE3") != "no":
                peers.append("contrib/tools/python/src/Modules/_sqlite")
        unit.call("PEERDIR", peers)
    if unit.get("OS_WINDOWS") == "yes":
        unit.call("WINDOWS_LONG_PATH_MANIFEST", [])


def py_register(unit, func, py3):
    unit.call("_PY3_REGISTER" if py3 else "_PY_REGISTER", [func])


def py_main(unit, arg):
    if unit.get("IGNORE_PY_MAIN"):
        return
    if unit.get("MODULE_TYPE") in ("PROGRAM", "DLL"):
        py_program(unit, is_py3(unit))
    unit.call("RESOURCE", ["DONT_COMPRESS", "-", "PY_MAIN={}".format(arg)])


def _py_srcs(unit, args):
    upath = unit.moddir
    py3 = is_py3(unit)
    py_ver = unit.get("_PYTHON_VER") or ("py3" if py3 else "py2")
    py_main_only = unit.get("PROCESS_PY_MAIN_ONLY")
    with_py = not unit.get("PYBUILD_NO_PY")
    with_pyc = not unit.get("PYBUILD_NO_PYC")
    in_proto_library = unit.get("PY_PROTO") or unit.get("PY3_PROTO")
    need_gazetteer_peerdir = False
    trim = 0

    if (not upath.startswith("contrib/tools/python") and not upath.startswith("library/python/runtime")
            and unit.get("NO_PYTHON_INCLS") != "yes"):
        unit.call("PEERDIR", ["contrib/libs/python"])

    unit_needs_main = unit.get("MODULE_TYPE") in ("PROGRAM", "DLL")
    if unit_needs_main:
        py_program(unit, py3)

    ns_value = unit.get("PY_NAMESPACE_VALUE")
    ns = "" if ns_value == "." else (ns_value or upath.replace("/", ".")) + "."

    cythonize_py = False
    cython_directives = []
    pyx_kinds = {k: [] for k in ("c", "c_h", "c_api_h", "cpp", "cpp_h", "cpp_api_h")}
    pyxs = pyx_kinds["cpp"]
    swigs_c, swigs_cpp = [], []
    swigs = swigs_cpp
    pys, pyis, protos, evs, fbss = [], [], [], [], []
    py_namespaces = {}

    it = iter(args)
    for arg in it:
        if arg == "TOP_LEVEL":
            ns = ""
        elif arg == "NAMESPACE":
            ns = next(it, "") + "."
        elif arg.startswith("CYTHON_") and arg[len("CYTHON_"):].lower() in pyx_kinds:
            pyxs = pyx_kinds[arg[len("CYTHON_"):].lower()]
        elif arg == "CYTHON_DIRECTIVE":
            cython_directives += ["-X", next(it, "")]
        elif arg == "CYTHONIZE_PY":
            cythonize_py = True
        elif arg == "SWIG_C":
            swigs = swigs_c
        elif arg == "SWIG_CPP":
            swigs = swigs_cpp
        elif arg == "GLOBAL" or not in_proto_library and arg.endswith(".gztproto"):
            pass
        elif arg == "_MR":
            trim = len(unit.path()) + 14
        else:
            main_mod = arg == "MAIN"
            if main_mod:
                arg = next(it, "")
            if "=" in arg:
                main_py = False
                path, mod = arg.split("=", 1)
            else:
                if trim:
                    arg = arg[trim:]
                if arg.endswith(".gztproto"):
                    need_gazetteer_peerdir = True
                    path = "{}.proto".format(arg[:-9])
                else:
                    path = arg
                main_py = path == "__main__.py" or path.endswith("/__main__.py")
                if not py3 and unit_needs_main and main_py:
                    mod = "__main__"
                else:
                    if arg.startswith("/"):
                        continue
                    mod_name = stripext(arg).replace("/", ".")
                    if py3 and path.endswith(".py") and is_extended_source_search_enabled(path, unit):
                        root_rel_path = rootrel_arc_src(path, unit)
                        mod_root_path = root_rel_path[: -(len(path) + 1)]
                        py_namespaces.setdefault(mod_root_path, set()).add(ns if ns else ".")
                    mod = ns + mod_name
                    if in_proto_library:
                        mod = mod.replace("-", "_")
            if main_mod:
                py_main(unit, mod + ":main")
            elif py3 and unit_needs_main and main_py:
                py_main(unit, mod)
            if py_main_only:
                continue
            pathmod = (path, mod)
            if path.endswith(".py"):
                (pyxs if cythonize_py else pys).append(pathmod)
            elif path.endswith(".pyx"):
                pyxs.append(pathmod)
            elif path.endswith(".proto"):
                protos.append(pathmod)
            elif path.endswith(".ev"):
                evs.append(pathmod)
            elif path.endswith(".swg"):
                swigs.append(pathmod)
            elif path.endswith(".pyi"):
                pyis.append(pathmod)
            elif path.endswith(".fbs"):
                fbss.append(pathmod)

    cython_macros = [("c", "_BUILDWITH_CYTHON_C_DEP"), ("c_h", "_BUILDWITH_CYTHON_C_H"),
                     ("c_api_h", "_BUILDWITH_CYTHON_C_API_H"), ("cpp", "_BUILDWITH_CYTHON_CPP_DEP"),
                     ("cpp_h", "_BUILDWITH_CYTHON_CPP_H"), ("cpp_api_h", "_BUILDWITH_CYTHON_CPP_API_H")]
    for kind, macro in cython_macros:
        for path, mod in pyx_kinds[kind]:
            filename = rootrel_arc_src(path, unit)
            dep = path
            if path.endswith(".py"):
                pxd = "/".join(mod.split(".")) + ".pxd"
                if unit.resolve_arc_path(pxd):
                    dep = pxd
            unit.call(macro, [path, dep, "--module-name", mod, "--init-suffix", mangle(mod),
                              "--source-root", "${ARCADIA_ROOT}", "-X",
                              "set_initial_path={}".format(filename)] + cython_directives)
            py_register(unit, mod, py3)

    for swig_list, macro in ((swigs_c, "_SWIG_PYTHON_C"), (swigs_cpp, "_SWIG_PYTHON_CPP")):
        for path, mod in swig_list:
            prefix = path[: path.rfind("/") + 1] + mod.rsplit(".", 1)[-1]
            swg_py = "{}/{}/{}.py".format("${ARCADIA_BUILD_ROOT}", upath, prefix)
            unit.call(macro, [path, prefix])
            unit.call("PY_REGISTER", [mod + "_swg"])
            unit.call("PY_SRCS", [swg_py + "=" + mod])

    if pys:
        res = []
        if py3:
            mod_list_md5 = hashlib.md5()
            static_pack = unit.get("_PY3_RESFS_STATIC") == "yes"
            pack_items = []
            for path, mod in pys:
                mod_list_md5.update(mod.encode("utf-8"))
                dest = "py/" + mod.replace(".", "/") + ".py"
                if static_pack:
                    pack_items.append((_root_relative(path, unit) + "-", dest, path))
                else:
                    if with_py:
                        res += ["DEST", dest, path]
                    if with_pyc:
                        root_rel_path = rootrel_arc_src(path, unit)
                        dst = path + uniq_suffix(path, unit)
                        if path.startswith("${ARCADIA_ROOT}/"):
                            dst = to_build_root(dst, unit)
                        unit.call("_PY3_COMPILE_BYTECODE", [root_rel_path + "-", path, dst])
                        res += ["DEST", dest + ".yapyc3", dst + ".yapyc3"]
            ns_packed = False
            if pack_items:
                ns_kv = []
                for path, nss in sorted(py_namespaces.items()):
                    record = "{}={}".format(path, ":".join(sorted(nss)))
                    ns_kv.append("{}/{}/{}".format(PY_NAMESPACE_PREFIX,
                                                   hashlib.md5(record.encode("utf-8")).hexdigest(), record))
                ns_packed = _add_py3_resfs_packs(unit, pack_items, with_py, with_pyc, ns_kv)
            if py_namespaces and not ns_packed:
                ns_res = ["DONT_COMPRESS"]
                for path, nss in sorted(py_namespaces.items()):
                    key = "{}/{}/{}".format(PY_NAMESPACE_PREFIX, mod_list_md5.hexdigest(), path)
                    ns_res += ["-", '{}="{}"'.format(key, ":".join(sorted(nss)))]
                unit.call("RESOURCE", ns_res)
            _split_macro_call(unit, "RESOURCE_FILES", res, (3 if with_py else 0) + (3 if with_pyc else 0))
        else:
            for path, mod in pys:
                root_rel_path = rootrel_arc_src(path, unit)
                if with_py:
                    key = "/py_modules/" + mod
                    res += [path, key, "-", 'resfs/src/{}=${{rootrel;input:"{}"}}'.format(key, path)]
                if with_pyc:
                    src = path
                    dst = path + uniq_suffix(path, unit)
                    unit.call("_PY_COMPILE_BYTECODE", [root_rel_path + "-", src, dst])
                    res += [dst + ".yapyc", "/py_code/" + mod]
            _split_macro_call(unit, "RESOURCE", res, (4 if with_py else 0) + (2 if with_pyc else 0))

    if pyis:
        res = ["DONT_COMPRESS"]
        for path, mod in pyis:
            res += ["DEST", "py/" + mod.replace(".", "/") + ".pyi", path]
        unit.call("RESOURCE_FILES", res)

    if unit.get("USE_VANILLA_PROTOC") == "yes":
        cpp_runtime_path, py_runtime_path = "contrib/libs/protobuf_std", "contrib/python/protobuf_std"
    else:
        cpp_runtime_path, py_runtime_path = "contrib/libs/protobuf", "contrib/python/protobuf"
    builtin_proto_path = cpp_runtime_path + "/" + BUILTIN_PROTO

    if protos:
        if (not upath.startswith(py_runtime_path) and not upath.startswith(builtin_proto_path)
                and "protobuf_old" not in upath):
            unit.call("PEERDIR", [py_runtime_path])
        unit.call("PEERDIR", unit.get("PY_PROTO_DEPS").split())
        unit.call("_GENERATE_PY_PROTOS_INTERNAL", [path for path, mod in protos])
        unit.call("PY_SRCS", [pb2_arg(suf, path, mod, py_ver, unit) for path, mod in protos
                              for suf in unit.get("PY_PROTO_SUFFIXES").split()])
        if unit.get("OPTIMIZE_PY_PROTOS_FLAG") == "yes" and need_gazetteer_peerdir:
            unit.call("PEERDIR", ["kernel/gazetteer/proto"])

    if evs:
        unit.call("PEERDIR", [cpp_runtime_path])
        unit.call("_GENERATE_PY_EVS_INTERNAL", [path for path, mod in evs])
        unit.call("PY_SRCS", [ev_arg(path, mod, py_ver, unit) for path, mod in evs])

    if fbss:
        unit.call("PEERDIR", unit.get("_PY_FBS_DEPS").split())
        base = listid(fbss)
        if py3:
            unit.call("FBS_TO_PYSRC", [base] + [path for path, _ in fbss])
            unit.call("SRCS", ["GLOBAL", "{}.py3.fbs.pysrc".format(base)])
        else:
            unit.call("FBS_TO_PY2SRC", [base] + [path for path, _ in fbss])
            unit.call("SRCS", ["GLOBAL", "{}.py2.fbs.pysrc".format(base)])


def _run(fn):
    def plugin(args, ev, scope):
        unit = _Unit(ev, scope)
        fn(unit, list(args))
        return unit.calls
    return plugin


def _py_main_macro(unit, args):
    arg = (args[0] if args else "").replace("/", ".")
    if ":" not in arg:
        arg += ":main"
    py_main(unit, arg)


def _py_constructor(unit, args):
    arg = args[0] if args else ""
    arg = arg + "=init" if ":" not in arg else arg.replace(":", "=", 1)
    unit.call("RESOURCE", ["DONT_COMPRESS", "-", "py/constructors/{}".format(arg)])


def _py_register_macro(unit, args):
    py3 = is_py3(unit)
    for name in args:
        py_register(unit, name, py3)
        if "." in name:
            short = name.rsplit(".", 1)[1]
            if py3:
                unit.call("CFLAGS", ["-DPyInit_{}=PyInit_{}".format(short, mangle(name))])
            else:
                unit.call("CFLAGS", ["-Dinit{}=init{}".format(short, mangle(name))])
            unit.call("CFLAGS", ["-Dinit_module_{}=init_module_{}".format(short, mangle(name))])


def _py_program_macro(unit, args):
    py_program(unit, is_py3(unit))


def _register_no_check_imports(unit, args):
    s = unit.get("NO_CHECK_IMPORTS_FOR_VALUE")
    if s not in ("", "None"):
        unit.call("RESOURCE", ["DONT_COMPRESS", "-", 'py/no_check_imports/{}="{}"'.format(pathid(s), s)])


def _add_check_py_imports(unit, args):
    """ADD_CHECK_PY_IMPORTS of ytest.py: the import test needs its library
    (the test record itself is not part of the build)."""
    if unit.get("CPP_ANALYSIS_MODE") == "yes":
        return
    if unit.get("NO_CHECK_IMPORTS_FOR_VALUE").strip() == "":
        return
    unit.call("PEERDIR", ["library/python/testing/import_test"])


PLUGINS = {
    "ADD_CHECK_PY_IMPORTS": _run(_add_check_py_imports),
    "PY_SRCS": _run(_py_srcs),
    "PY_MAIN": _run(_py_main_macro),
    "PY_CONSTRUCTOR": _run(_py_constructor),
    "PY_REGISTER": _run(_py_register_macro),
    "_PY_PROGRAM": _run(_py_program_macro),
    "_REGISTER_NO_CHECK_IMPORTS": _run(_register_no_check_imports),
}
