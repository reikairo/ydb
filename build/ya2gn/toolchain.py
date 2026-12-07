"""The compiler and linker part of build/ymake_conf.py for the toolchain GN
builds with: clang 20 from the tree's toolchain, relwithdebinfo, open
source, a native build on linux or macos, x86_64 or arm64.

ymake_conf.py prints these after `@import ymake.core.conf`
(YMake.print_core_conf, then Build.print_build): GnuToolchain.print_toolchain,
GnuCompiler.print_compiler and LD.print_linker, each a list of emit (=) and
append (+=), and the imports of conf/compilers/gnu_compiler.conf and
conf/linkers/ld.conf. Here: `items(os_name, arch)` gives them as
(name, op, value) and the imports as ("@import", path, "").

Left out on purpose: the sysroot, SDK and -B flags of the ya resources (the
GN toolchain gives its own sysroot), TOOLCHAIN_ENV, the compiler paths (the
GN toolchain runs its compiler: C_COMPILER/CXX_COMPILER are the bare names,
the first word of a command).
"""

MACOS_VERSION_MIN = "11.0"


def _triple(os_name, arch):
    """get_target_triple of ymake_conf.py."""
    if os_name == "linux":
        return "x86_64-linux-gnu" if arch == "x86_64" else "aarch64-linux-gnu"
    return "x86_64-apple-darwin14" if arch == "x86_64" else "arm64-apple-macos11"


def triple(platform):
    """The target triple of a platform name of evaluate.PLATFORMS."""
    os_name, arch = platform.split("-", 1)
    return _triple("macos" if os_name == "darwin" else os_name, "x86_64" if arch == "x86_64" else "arm64")


def items(os_name, arch):
    linux = os_name == "linux"
    macos = os_name == "macos"
    x86_64 = arch == "x86_64"
    out = []

    def emit(name, value):
        out.append((name, "=", " ".join(value) if isinstance(value, list) else value))

    def append(name, value):
        out.append((name, "+=", " ".join(value)))

    # GnuToolchain: --target, then the target flags
    platform = ["--target=" + _triple(os_name, arch)]
    if linux and not x86_64:
        platform.append("-march=armv8-a")
    if macos:
        platform.append("-mmacosx-version-min=" + MACOS_VERSION_MIN)
    emit("C_FLAGS_PLATFORM", platform)
    # the linux sysroot ya builds with: LINUX_SDK_DEFAULT, Ubuntu 16.04 (glibc
    # 2.23: libc_compat gives it getrandom and sys/random.h); the GN build
    # takes the same resource as linux_sysroot (BUILDCONFIG.gn)
    if linux:
        emit("PERL_SDK", "ubuntu-16")
        emit("OS_SDK", "ubuntu-16")

    # GnuCompiler (is_release: relwithdebinfo is a release type)
    debug_info = ["-g", "-fdebug-default-version=4"]
    if linux:
        debug_info.append("-ggnu-pubnames")
    foptions = ["-fno-common", "-ffunction-sections", "-fdata-sections"]
    if not x86_64:
        foptions.append("-fsigned-char")     # ARM defaults to unsigned char
    foptions += ["-fsized-deallocation", "-fexceptions"]
    if linux:
        foptions.append("-fuse-init-array")
    foptions += ["-fcolor-diagnostics", "-faligned-allocation"]
    defines = ["${hide:CPP_FAKEID}",
               "-DARCADIA_ROOT=${ARCADIA_ROOT}", "-DARCADIA_BUILD_ROOT=${ARCADIA_BUILD_ROOT}",
               "-D_THREAD_SAFE", "-D_PTHREADS", "-D_REENTRANT",
               "-D_LARGEFILE_SOURCE", "-D__STDC_CONSTANT_MACROS", "-D__STDC_FORMAT_MACROS",
               "-D_FILE_OFFSET_BITS=64"]
    if linux:
        defines.append("-D_GNU_SOURCE")
        if x86_64:
            defines.append("-D_YNDX_LIBUNWIND_ENABLE_EXCEPTION_BACKTRACE")
    c_flags = ["$CL_DEBUG_INFO", "$CL_DEBUG_INFO_DISABLE_CACHE__NO_UID__", "-pipe"]
    if x86_64:
        c_flags.append("-m64")
    c_flags.append("$OPTIMIZE")
    emit("CLANG", "yes")
    emit("COMPILER_ID", "CLANG")
    emit("COMPILER_VERSION", "20")
    emit("C_COMPILER", '"clang"')
    emit("OPTIMIZE", "")
    emit("_DEBUG_INFO_FLAGS", debug_info)
    emit("_C_FLAGS", c_flags)
    emit("_C_FOPTIONS", foptions)
    emit("_CXX_FOPTIONS", "")
    emit("_STD_CXX_VERSION", "c++20")
    append("C_DEFINES", defines)
    append("C_WARNING_OPTS", ["-Werror", "-Wall", "-Wextra", "-Wno-parentheses",
                              "-Wno-implicit-const-int-float-conversion",
                              "-Wno-unknown-warning-option"])
    append("CXX_WARNING_OPTS", ["-Wimport-preprocessor-directive-pedantic", "-Woverloaded-virtual",
                                "-Wno-ambiguous-reversed-operator", "-Wno-defaulted-function-deleted",
                                "-Wno-deprecated-anon-enum-enum-conversion",
                                "-Wno-deprecated-enum-enum-conversion",
                                "-Wno-deprecated-enum-float-conversion", "-Wno-deprecated-volatile",
                                "-Wno-pessimizing-move", "-Wno-undefined-var-template"])
    emit("CXX_COMPILER", '"clang++"')
    emit("CXX_COMPILER_OLD_UNQUOTED", "clang++")
    emit("CXX_COMPILER_OLD", "${quo:CXX_COMPILER_OLD_UNQUOTED}")
    emit("USE_ARC_PROFILE", "no")
    emit("_HAS_TIME_TRACE", "yes")
    out.append(("@import", "${CONF_ROOT}/conf/compilers/gnu_compiler.conf", ""))

    # LD
    ld_flags = []
    if linux:
        ld_flags += ["-ldl", "-lrt", "-Wl,--no-as-needed"]
    ld_sdk = ""
    if macos:
        ld_sdk = "-Wl,-platform_version,macos,%s,11.0" % MACOS_VERSION_MIN
        ld_flags.append(ld_sdk)
    emit("AR_TOOL", "llvm-ar")
    emit("AR_TYPE", "LLVM_AR")
    emit("_LD_LLVM_AR_FORMAT", "darwin" if macos else "gnu")
    emit("_LD_AR_PLUGIN", "None")
    emit("_LD_FLAGS", ld_flags)
    emit("LD_SDK_VERSION", ld_sdk)
    emit("_LD_ARCH_FLAG", "--arch=" + ("DARWIN" if macos else "LINUX"))
    out.append(("@import", "${CONF_ROOT}/conf/linkers/ld.conf", ""))
    return out
