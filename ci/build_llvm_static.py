#!/usr/bin/env python3
"""
Build LLVM + Clang + LLD, plus vendored zlib, zstd and libxml2, and merge everything
into ONE self-contained static library per platform.

Subcommands (run in order; each one reuses the work directory of the previous):

  deps     clone + build zlib, zstd, libxml2 as static libs
  llvm     configure + build + install LLVM/Clang static libs against those deps
  clangd   build clangd as a static library of its own, with the headers from the llvm step
  runtimes build compiler-rt and libc++ (with libc++abi and libunwind) for the host,
           using the clang that the previous step built
  package  merge every archive into one library, write headers, CMake config,
           link-flags file and licenses, add the runtimes, then compress the result
  test     configure, build and run ci/smoke_test against an extracted package
           (works on a fresh machine: only needs the package + a C++ compiler)

Works on Linux (GCC), macOS (Apple Clang) and Windows (MSVC, run from a
Developer Command Prompt / after ilammy/msvc-dev-cmd).
"""
from __future__ import annotations

import argparse
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import textwrap
import zipfile
from pathlib import Path

# ----------------------------------------------------------------------------
# Pinned dependency versions (bump these when you want newer ones)
# ----------------------------------------------------------------------------
DEPS = {
    "zlib": ("https://github.com/madler/zlib.git", "v1.4"),
    "zstd": ("https://github.com/facebook/zstd.git", "v1.6.0"),
    "libxml2": ("https://github.com/GNOME/libxml2.git", "v2.15.4"),
}

CLANGD_BASENAME = "ClangdStatic"  # next to it, because not every program wants a language server
LIB_BASENAME = "LLVMClangStatic"  # -> libLLVMClangStatic.a / LLVMClangStatic.lib

IS_WIN = sys.platform == "win32"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")
LIB_EXT = ".lib" if IS_WIN else ".a"
HERE = Path(__file__).resolve().parent


# ----------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------
def log(msg: str) -> None:
    print(f"\n=== {msg}", flush=True)


def run(cmd, cwd=None, env=None, input_text=None) -> None:
    cmd = [str(c) for c in cmd]
    print("+ " + " ".join(cmd), flush=True)
    subprocess.run(cmd, cwd=cwd, env=env, check=True, text=True, input=input_text)


def run_logged(cmd, log: Path) -> None:
    """Like run(), but also appends all output to `log` (kept for CI artifacts)."""
    cmd = [str(c) for c in cmd]
    print("+ " + " ".join(cmd), flush=True)
    with open(log, "a", encoding="utf-8", errors="replace") as fh:
        fh.write("+ " + " ".join(cmd) + "\n")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                text=True, errors="replace")
        for line in proc.stdout:
            sys.stdout.write(line)
            fh.write(line)
        rc = proc.wait()
        fh.write(f"[exit code {rc}]\n")
    sys.stdout.flush()
    if rc != 0:
        raise subprocess.CalledProcessError(rc, cmd)


def capture(cmd) -> str:
    return subprocess.run([str(c) for c in cmd], check=True, text=True,
                          capture_output=True).stdout.strip()


def host_arch() -> str:
    m = platform.machine().lower()
    if m in ("x86_64", "amd64", "x64"):
        return "x64"
    if m in ("arm64", "aarch64"):
        return "arm64"
    raise SystemExit(f"unsupported architecture: {m}")


def platform_name() -> str:
    osname = "windows" if IS_WIN else "macos" if IS_MAC else "linux"
    return f"{osname}-{host_arch()}"


def msvc_runtime(crt: str) -> str:
    return {"MD": "MultiThreadedDLL", "MT": "MultiThreaded"}[crt]


def find_one(directory: Path, patterns: list[str]) -> Path:
    for pat in patterns:
        hits = sorted(directory.glob(pat))
        if hits:
            return hits[0]
    raise SystemExit(f"could not find any of {patterns} in {directory}")


def common_cmake_args(a, windows_compiler: str | None = None) -> list[str]:
    args = [
        "-G", "Ninja",
        "-DCMAKE_BUILD_TYPE=Release",
        "-DCMAKE_POSITION_INDEPENDENT_CODE=ON",  # lets users link into .so/.dylib too
    ]
    if IS_MAC:
        mac_arch = "arm64" if host_arch() == "arm64" else "x86_64"
        args += [f"-DCMAKE_OSX_DEPLOYMENT_TARGET={a.macos_min}",
                 f"-DCMAKE_OSX_ARCHITECTURES={mac_arch}"]
    if IS_WIN:
        # "cl" (MSVC) or "clang-cl" (MSVC-compatible)
        cc = windows_compiler or a.windows_compiler
        args += [f"-DCMAKE_C_COMPILER={cc}", f"-DCMAKE_CXX_COMPILER={cc}",
                 "-DCMAKE_POLICY_DEFAULT_CMP0091=NEW",
                 f"-DCMAKE_MSVC_RUNTIME_LIBRARY={msvc_runtime(a.msvc_crt)}"]
    if a.launcher and shutil.which(a.launcher):
        args += [f"-DCMAKE_C_COMPILER_LAUNCHER={a.launcher}",
                 f"-DCMAKE_CXX_COMPILER_LAUNCHER={a.launcher}"]
    return args


def paths(a):
    w = Path(a.work).resolve()
    return {
        "src": w / "src",
        "deps_build": w / "deps-build",
        "deps": w / "deps",            # install prefix of zlib/zstd/libxml2
        "llvm_build": w / "llvm-build",
        "llvm_install": w / "llvm-install",
        "clangd_build": w / "clangd-build",
        "runtimes_build": w / "runtimes-build",
        "runtimes": w / "runtimes-install",
        "pkg_root": w / "package",
    }


def runtime_triple() -> str:
    """The folder name for everything in the runtimes that depends on the target.
    Each platform has its own, so the runtimes of several packages can be copied
    into one folder without overwriting each other."""
    arch = "aarch64" if host_arch() == "arm64" else "x86_64"
    if IS_WIN:
        return f"{arch}-pc-windows-msvc"
    if IS_MAC:
        return ("arm64" if arch == "aarch64" else arch) + "-apple-darwin"
    return f"{arch}-unknown-linux-gnu"


def dep_libs(deps_prefix: Path) -> dict[str, Path]:
    lib = deps_prefix / "lib"
    if IS_WIN:
        return {
            "zlib": find_one(lib, ["libz*.lib", "zlibstatic.lib", "zs.lib"]),
            "zstd": find_one(lib, ["zstd_static.lib"]),
            "libxml2": find_one(lib, ["libxml2s.lib", "libxml2.lib", "xml2*.lib"]),
        }
    return {
        "zlib": find_one(lib, ["libz.a"]),
        "zstd": find_one(lib, ["libzstd.a"]),
        "libxml2": find_one(lib, ["libxml2.a"]),
    }


# ----------------------------------------------------------------------------
# deps
# ----------------------------------------------------------------------------
def cmd_deps(a) -> None:
    p = paths(a)
    p["src"].mkdir(parents=True, exist_ok=True)
    for name, (url, tag) in DEPS.items():
        dst = p["src"] / name
        if not dst.exists():
            log(f"clone {name} {tag}")
            run(["git", "-c", "advice.detachedHead=false", "clone", "--depth", "1",
                 "--branch", tag, url, dst])

    # The C dependencies are always built with MSVC cl on Windows: MSVC's
    # lib.exe rejected clang-cl-built libxml2 objects on ARM64 (LNK1235), and
    # cl handles plain C fine on every arch. Only LLVM itself uses clang-cl.
    base = common_cmake_args(a, "cl" if IS_WIN else None) + [f"-DCMAKE_INSTALL_PREFIX={p['deps']}",
                                   "-DBUILD_SHARED_LIBS=OFF"]
    specs = {
        "zlib": (p["src"] / "zlib", [
            "-DZLIB_BUILD_SHARED=OFF", "-DZLIB_BUILD_STATIC=ON",
            "-DZLIB_BUILD_TESTING=OFF"]),
        "zstd": (p["src"] / "zstd" / "build" / "cmake", [
            "-DZSTD_BUILD_SHARED=OFF", "-DZSTD_BUILD_STATIC=ON",
            "-DZSTD_BUILD_PROGRAMS=OFF", "-DZSTD_BUILD_TESTS=OFF",
            "-DZSTD_BUILD_CONTRIB=OFF", "-DZSTD_LEGACY_SUPPORT=OFF",
            "-DZSTD_MULTITHREAD_SUPPORT=OFF"]),
        "libxml2": (p["src"] / "libxml2", [
            "-DLIBXML2_WITH_ICONV=OFF", "-DLIBXML2_WITH_ICU=OFF",
            "-DLIBXML2_WITH_LZMA=OFF", "-DLIBXML2_WITH_ZLIB=OFF",
            "-DLIBXML2_WITH_PYTHON=OFF", "-DLIBXML2_WITH_PROGRAMS=OFF",
            "-DLIBXML2_WITH_TESTS=OFF", "-DLIBXML2_WITH_DOCS=OFF",
            "-DLIBXML2_WITH_HTTP=OFF", "-DLIBXML2_WITH_MODULES=OFF",
            "-DLIBXML2_WITH_READLINE=OFF"]),
    }
    for name, (src, extra) in specs.items():
        log(f"build {name}")
        bdir = p["deps_build"] / name
        run(["cmake", "-S", src, "-B", bdir] + base + extra)
        run(["cmake", "--build", bdir])
        run(["cmake", "--install", bdir])

    for name, lib in dep_libs(p["deps"]).items():
        print(f"{name}: {lib}")


# ----------------------------------------------------------------------------
# llvm
# ----------------------------------------------------------------------------
def cmd_llvm(a) -> None:
    p = paths(a)
    src = Path(a.llvm_src).resolve() / "llvm"
    libs = dep_libs(p["deps"])
    inc = p["deps"] / "include"

    env = os.environ.copy()
    pc_dir = p["deps"] / "lib" / "pkgconfig"
    env["PKG_CONFIG_PATH"] = str(pc_dir) + os.pathsep + env.get("PKG_CONFIG_PATH", "")

    args = common_cmake_args(a) + [
        f"-DCMAKE_INSTALL_PREFIX={p['llvm_install']}",
        f"-DCMAKE_PREFIX_PATH={p['deps']}",
        "-DLLVM_ENABLE_PROJECTS=clang;lld",
        f"-DLLVM_TARGETS_TO_BUILD={a.targets}",
        "-DLLVM_ENABLE_ASSERTIONS=OFF",
        "-DBUILD_SHARED_LIBS=OFF",
        "-DLLVM_BUILD_LLVM_DYLIB=OFF",
        "-DLLVM_LINK_LLVM_DYLIB=OFF",
        # On Windows LLVM otherwise builds LLVM-C.dll and installs its import
        # library LLVM-C.lib next to the static libs -- merging that in made
        # every user binary depend on LLVM-C.dll at runtime.
        "-DLLVM_BUILD_LLVM_C_DYLIB=OFF",
        "-DLLVM_BUILD_TOOLS=OFF",       # libraries only (tools still get build targets)
        "-DLLVM_BUILD_UTILS=OFF",
        "-DCLANG_BUILD_TOOLS=OFF",
        "-DLLD_BUILD_TOOLS=OFF",        # lld as libraries only (no ld.lld binary)
        "-DLLVM_INCLUDE_TESTS=OFF", "-DCLANG_INCLUDE_TESTS=OFF",
        "-DLLVM_INCLUDE_EXAMPLES=OFF", "-DLLVM_INCLUDE_BENCHMARKS=OFF",
        "-DLLVM_INCLUDE_DOCS=OFF", "-DCLANG_INCLUDE_DOCS=OFF",
        "-DLLVM_ENABLE_BINDINGS=OFF",
        "-DLLVM_ENABLE_LIBEDIT=OFF", "-DLLVM_ENABLE_LIBPFM=OFF",
        "-DLLVM_ENABLE_CURL=OFF", "-DLLVM_ENABLE_HTTPLIB=OFF",
        "-DLLVM_ENABLE_FFI=OFF",
        "-DLLVM_ENABLE_Z3_SOLVER=OFF",
        "-DCLANG_PLUGIN_SUPPORT=OFF",
        "-DLIBCLANG_BUILD_STATIC=ON",   # static C API (libclang) too
        # --- vendored compression / xml libraries -----------------------------
        "-DLLVM_ENABLE_ZLIB=FORCE_ON",
        f"-DZLIB_LIBRARY={libs['zlib']}",
        f"-DZLIB_LIBRARY_RELEASE={libs['zlib']}",
        f"-DZLIB_INCLUDE_DIR={inc}",
        "-DLLVM_ENABLE_ZSTD=FORCE_ON",
        "-DLLVM_USE_STATIC_ZSTD=ON",
        f"-Dzstd_LIBRARY={libs['zstd']}",
        f"-Dzstd_STATIC_LIBRARY={libs['zstd']}",
        f"-Dzstd_INCLUDE_DIR={inc}",
        "-DLLVM_ENABLE_LIBXML2=FORCE_ON",
        f"-DLIBXML2_LIBRARY={libs['libxml2']}",
        f"-DLIBXML2_STATIC_LIBRARY={libs['libxml2']}",
        f"-DLIBXML2_INCLUDE_DIR={inc / 'libxml2'}",
    ]
    if IS_WIN:
        # LLVM_ENABLE_PIC=OFF is what makes libclang build as a static .lib with
        # MSVC (PIC is meaningless for COFF anyway). LIBXML_STATIC stops the
        # libxml2 headers from using dllimport; bcrypt is libxml2's RNG dep.
        # *_INIT so CMake's own MSVC defaults (/EHsc, /machine:...) are kept.
        args += ["-DLLVM_ENABLE_PIC=OFF",
                 "-DCMAKE_C_FLAGS_INIT=/DLIBXML_STATIC",
                 # Non-constexpr std::mutex: keeps the library working with
                 # older msvcp140.dll versions than the build toolset's.
                 "-DCMAKE_CXX_FLAGS_INIT=/DLIBXML_STATIC /D_DISABLE_CONSTEXPR_MUTEX_CONSTRUCTOR",
                 "-DCMAKE_EXE_LINKER_FLAGS_INIT=bcrypt.lib",
                 "-DCMAKE_SHARED_LINKER_FLAGS_INIT=bcrypt.lib"]
    if a.parallel_link_jobs:
        args += [f"-DLLVM_PARALLEL_LINK_JOBS={a.parallel_link_jobs}"]

    log("configure LLVM")
    run(["cmake", "-S", src, "-B", p["llvm_build"]] + args, env=env)
    log("build LLVM")
    run(["cmake", "--build", p["llvm_build"]], env=env)
    # llvm-ar is only needed to merge archives on Linux.
    if IS_LINUX:
        run(["cmake", "--build", p["llvm_build"], "--target", "llvm-ar"], env=env)
    log("install LLVM")
    run(["cmake", "--install", p["llvm_build"]], env=env)


# ----------------------------------------------------------------------------
# clangd
# ----------------------------------------------------------------------------
def clangd_file() -> str:
    return CLANGD_BASENAME + ".lib" if IS_WIN else f"lib{CLANGD_BASENAME}.a"


def cmd_clangd(a) -> None:
    p = paths(a)
    log("build clangd")
    run(["cmake", "-S", HERE / "clangd", "-B", p["clangd_build"]] + common_cmake_args(a) + [
        f"-DLLVM_SRC={Path(a.llvm_src).resolve().as_posix()}",
        f"-DLLVM_INSTALL={p['llvm_install'].as_posix()}"])
    run(["cmake", "--build", p["clangd_build"]])


def add_clangd(p, pkg: Path, llvm_src: Path) -> None:
    log("add clangd")
    shutil.copy(p["clangd_build"] / clangd_file(), pkg / "lib" / clangd_file())
    (pkg / "include" / "clangd").mkdir()
    shutil.copy(llvm_src / "clang-tools-extra/clangd/tool/ClangdMain.h", pkg / "include" / "clangd")


# ----------------------------------------------------------------------------
# runtimes
# ----------------------------------------------------------------------------
def cmd_runtimes(a) -> None:
    """compiler-rt and libc++ are for the programs that a compiler makes with this
    package, not for the compiler itself. So they stay out of the merged library."""
    p = paths(a)
    major = llvm_version(p).split(".")[0]
    src = Path(a.llvm_src).resolve() / "runtimes"
    tools = p["llvm_build"] / "bin"
    exe = ".exe" if IS_WIN else ""

    # libc++ supports only recent compilers, so build it with the clang from the llvm step.
    log("build clang and the tools for the runtimes")
    run(["cmake", "--build", p["llvm_build"], "--target", "clang", "llvm-ar"]
        + ([] if IS_MAC else ["lld"]))
    # These programs look at their own name to know what to do.
    for alias, tool in [("clang++", "clang"), ("clang-cl", "clang"),
                        ("llvm-ranlib", "llvm-ar"), ("llvm-lib", "llvm-ar")]:
        if not (tools / (alias + exe)).exists():
            shutil.copy(tools / (tool + exe), tools / (alias + exe))

    triple = runtime_triple()
    args = common_cmake_args(a)
    if IS_WIN:
        clang_cl = tools / "clang-cl.exe"
        args = [x for x in args if not x.startswith(("-DCMAKE_C_COMPILER=", "-DCMAKE_CXX_COMPILER="))]
        args += [f"-DCMAKE_C_COMPILER={clang_cl.as_posix()}",
                 f"-DCMAKE_CXX_COMPILER={clang_cl.as_posix()}",
                 f"-DCMAKE_AR={(tools / 'llvm-lib.exe').as_posix()}",
                 # libc++ chooses the ISO meaning of %s in wprintf for itself, although it
                 # never uses it. Then only programs that chose the same could link to it.
                 "-DCMAKE_CXX_FLAGS_INIT=/U_CRT_STDIO_ISO_WIDE_SPECIFIERS "
                 "/D_CRT_STDIO_ARBITRARY_WIDE_SPECIFIERS"]
    else:
        args += [f"-DCMAKE_C_COMPILER={tools / 'clang'}",
                 f"-DCMAKE_CXX_COMPILER={tools / 'clang++'}"]
        if not IS_MAC:
            args += [f"-DCMAKE_AR={tools / 'llvm-ar'}",
                     f"-DCMAKE_RANLIB={tools / 'llvm-ranlib'}"]

    # Windows takes the C++ ABI and the unwinder from vcruntime, and macOS has an
    # unwinder in libSystem, which every program there uses.
    names = ["compiler-rt", "libcxx"]
    if not IS_WIN:
        names.append("libcxxabi")
    if IS_LINUX:
        names.append("libunwind")

    def flag(name: str, value: bool) -> str:
        return f"-D{name}={'ON' if value else 'OFF'}"

    args += [
        f"-DCMAKE_INSTALL_PREFIX={p['runtimes']}",
        f"-DLLVM_ENABLE_RUNTIMES={';'.join(names)}",
        "-DLLVM_INCLUDE_TESTS=OFF",
        "-DLLVM_INCLUDE_DOCS=OFF",
        # --- compiler-rt ------------------------------------------------------
        # With the type, because CMake would otherwise put the current folder in front.
        f"-DCOMPILER_RT_INSTALL_PATH:STRING=lib/clang/{major}",
        flag("COMPILER_RT_BUILD_BUILTINS", True),
        flag("COMPILER_RT_BUILD_PROFILE", True),
        # The ones for Windows need DLLs next to the program, so they are left out.
        flag("COMPILER_RT_BUILD_SANITIZERS", not IS_WIN),
        "-DCOMPILER_RT_BUILD_XRAY=OFF", "-DCOMPILER_RT_BUILD_LIBFUZZER=OFF",
        "-DCOMPILER_RT_BUILD_CTX_PROFILE=OFF", "-DCOMPILER_RT_BUILD_MEMPROF=OFF",
        "-DCOMPILER_RT_BUILD_ORC=OFF", "-DCOMPILER_RT_BUILD_GWP_ASAN=OFF",
        "-DCOMPILER_RT_INCLUDE_TESTS=OFF",
        # --- libc++ -----------------------------------------------------------
        "-DLIBCXX_ENABLE_SHARED=OFF", "-DLIBCXX_ENABLE_STATIC=ON",
        "-DLIBCXX_INCLUDE_TESTS=OFF", "-DLIBCXX_INCLUDE_BENCHMARKS=OFF",
    ]
    if IS_MAC:
        # Only macOS. The runners have the SDKs of all Apple systems.
        args += ["-DCOMPILER_RT_ENABLE_IOS=OFF", "-DCOMPILER_RT_ENABLE_WATCHOS=OFF",
                 "-DCOMPILER_RT_ENABLE_TVOS=OFF", "-DCOMPILER_RT_ENABLE_XROS=OFF",
                 "-DLIBCXXABI_USE_LLVM_UNWINDER=OFF",
                 # Unlike the clang of Xcode, this one does not look for the SDK on its own.
                 "-DCMAKE_OSX_SYSROOT=" + capture(["xcrun", "--sdk", "macosx", "--show-sdk-path"]),
                 # LLVM has no folder per target on macOS. Without one, -L<pkg>/lib
                 # would make programs pick this libc++ instead of the one of the system.
                 f"-DLIBCXX_INSTALL_LIBRARY_DIR:STRING=lib/{triple}",
                 f"-DLIBCXX_INSTALL_INCLUDE_TARGET_DIR:STRING=include/{triple}/c++/v1",
                 f"-DLIBCXXABI_INSTALL_LIBRARY_DIR:STRING=lib/{triple}"]
    else:
        args += ["-DLLVM_ENABLE_PER_TARGET_RUNTIME_DIR=ON",
                 f"-DLLVM_DEFAULT_TARGET_TRIPLE={triple}",
                 "-DCOMPILER_RT_DEFAULT_TARGET_ONLY=ON"]
        args += [f"-DCMAKE_{lang}_COMPILER_TARGET={triple}" for lang in ("C", "CXX", "ASM")]
    if not IS_WIN:
        # libc++.a contains libc++abi, so one library is enough to link C++ programs.
        args += ["-DLIBCXXABI_ENABLE_SHARED=OFF", "-DLIBCXXABI_INCLUDE_TESTS=OFF",
                 "-DLIBCXX_ENABLE_STATIC_ABI_LIBRARY=ON"]
    if IS_LINUX:
        # <pkg>/include is also for the compiler itself, which has an unwind.h already.
        args += [f"-DLIBUNWIND_INSTALL_INCLUDE_DIR:STRING=include/{triple}/unwind",
                 "-DLIBUNWIND_ENABLE_SHARED=OFF", "-DLIBUNWIND_INCLUDE_TESTS=OFF",
                 "-DLIBCXXABI_USE_LLVM_UNWINDER=ON"]

    log(f"configure {', '.join(names)} for {triple}")
    run(["cmake", "-S", src, "-B", p["runtimes_build"]] + args)
    log("build the runtimes")
    run(["cmake", "--build", p["runtimes_build"]])
    log("install the runtimes")
    if p["runtimes"].exists():
        shutil.rmtree(p["runtimes"])
    run(["cmake", "--install", p["runtimes_build"]])
    check_runtimes(p["runtimes"], major)


def runtime_files(root: Path, major: str) -> dict[str, Path]:
    """What a program needs from the runtimes, inside a package or install folder."""
    triple = runtime_triple()
    rt = root / "lib" / "clang" / major / "lib"
    if IS_WIN:
        builtins = rt / triple / "clang_rt.builtins.lib"
    elif IS_MAC:
        builtins = rt / "darwin" / "libclang_rt.osx.a"
    else:
        builtins = rt / triple / "libclang_rt.builtins.a"
    files = {
        "C++ headers": root / "include" / "c++" / "v1" / "vector",
        "C++ configuration": root / "include" / triple / "c++" / "v1" / "__config_site",
        "libc++": root / "lib" / triple / ("libc++.lib" if IS_WIN else "libc++.a"),
        "compiler-rt builtins": builtins,
    }
    if IS_LINUX:
        files["libunwind"] = root / "lib" / triple / "libunwind.a"
    return files


def check_runtimes(root: Path, major: str) -> None:
    missing = [f"{name}: {f}" for name, f in runtime_files(root, major).items() if not f.is_file()]
    if missing:
        for f in sorted((root / "lib").rglob("*")):
            if f.is_file() and f.suffix in (".a", ".lib"):
                print(f.relative_to(root))
        raise SystemExit("missing in the runtimes:\n  " + "\n  ".join(missing))


def add_runtimes(p, pkg: Path, major: str) -> None:
    log("add compiler-rt and libc++")
    shutil.copytree(p["runtimes"], pkg, dirs_exist_ok=True, symlinks=True)
    check_runtimes(pkg, major)


# ----------------------------------------------------------------------------
# package
# ----------------------------------------------------------------------------
def clang_cl_builtins() -> Path | None:
    """clang-cl may emit calls to compiler-rt helpers (e.g. 128-bit division)
    that MSVC's libraries don't provide. Bundle clang's builtins library so
    MSVC users can still link the package with plain link.exe."""
    try:
        res = Path(capture(["clang-cl", "/clang:-print-resource-dir"]))
    except (OSError, subprocess.CalledProcessError):
        return None
    arch = "aarch64" if host_arch() == "arm64" else "x86_64"
    for pat in [f"lib/windows/clang_rt.builtins-{arch}.lib",
                f"lib/{arch}-pc-windows-msvc/clang_rt.builtins.lib",
                "lib/*windows*/clang_rt.builtins*.lib"]:
        hits = sorted(res.glob(pat))
        if hits:
            return hits[0]
    return None


def coff_import_members(lib: Path) -> list[str]:
    """Names of short-import members in a COFF .lib (i.e. "load this function
    from a DLL" stubs). An empty list means a genuine static library."""
    found = []
    with open(lib, "rb") as fh:
        if fh.read(8) != b"!<arch>\n":
            return found
        while True:
            hdr = fh.read(60)
            if len(hdr) < 60:
                break
            name = hdr[:16].decode("latin-1").strip()
            size = int(hdr[48:58].decode("latin-1").strip() or 0)
            head = fh.read(min(size, 6))
            fh.seek(size - len(head) + (size & 1), 1)  # data is 2-byte aligned
            # skip the linker members ("/", "//", "/<ECSYMBOLS>/", ...);
            # regular members are "name.obj/" or "/<offset>" long-name refs
            if name.startswith("/") and not name[1:2].isdigit():
                continue
            # IMPORT_OBJECT_HEADER: Sig1=0, Sig2=0xFFFF, Version=0
            # (a bigobj COFF header has the same signature but Version=2)
            if len(head) == 6 and head[:4] == b"\x00\x00\xff\xff" and head[4:6] == b"\x00\x00":
                found.append(name)
    return found


def collect_archives(p, a) -> list[Path]:
    lib = p["llvm_install"] / "lib"
    if IS_WIN:
        pats = ["LLVM*.lib", "clang*.lib", "libclang.lib", "lld*.lib"]
    else:
        pats = ["libLLVM*.a", "libclang*.a", "liblld*.a"]
    found: list[Path] = []
    for pat in pats:
        found += sorted(lib.glob(pat))
    found = sorted(set(found))
    if IS_WIN:
        static = []
        for f in found:
            if coff_import_members(f):
                print(f"skipping import library (not static code): {f.name}", flush=True)
            else:
                static.append(f)
        found = static
    if len(found) < 50:
        raise SystemExit(f"only {len(found)} LLVM/Clang archives found in {lib}")
    lld = [f for f in found if f.name.lower().startswith(("liblld", "lld"))]
    if len(lld) < 6:  # lldCommon, lldCOFF, lldELF, lldMachO, lldMinGW, lldWasm
        raise SystemExit(f"expected 6 lld archives, found {[f.name for f in lld]}")
    found += list(dep_libs(p["deps"]).values())
    if IS_WIN and a.windows_compiler == "clang-cl":
        rt = clang_cl_builtins()
        if rt:
            print(f"bundling compiler-rt builtins: {rt}")
            found.append(rt)
        else:
            print("WARNING: clang_rt.builtins not found; MSVC users may hit "
                  "unresolved __udivti3-style symbols", flush=True)
    return found


def check_no_import_members(lib: Path) -> None:
    imports = coff_import_members(lib)
    if imports:
        raise SystemExit(
            f"{lib.name} contains {len(imports)} DLL import stubs (e.g. {imports[:3]}); "
            "binaries linked against it would need a DLL at runtime. "
            "An import library slipped into the merge.")


def merge_archives(p, inputs: list[Path], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    log(f"merge {len(inputs)} archives -> {out.name}")
    if IS_WIN:
        rsp = out.with_suffix(".rsp")
        rsp.write_text("\n".join(f'"{i}"' for i in inputs) + "\n")
        try:
            run(["lib", "/NOLOGO", f"/OUT:{out}", f"@{rsp}"])
        except subprocess.CalledProcessError:
            llvm_lib = shutil.which("llvm-lib")
            if not llvm_lib:
                raise
            print("lib.exe failed; merging with llvm-lib instead", flush=True)
            out.unlink(missing_ok=True)
            run([llvm_lib, "/NOLOGO", f"/OUT:{out}", f"@{rsp}"])
        rsp.unlink()
    elif IS_MAC:
        run(["libtool", "-static", "-no_warning_for_no_symbols", "-o", out] + inputs)
    else:
        ar = p["llvm_build"] / "bin" / "llvm-ar"
        ar = ar if ar.exists() else Path(shutil.which("ar"))
        for i in inputs + [out]:
            if any(ch in str(i) for ch in " ;*+"):
                raise SystemExit(f"MRI scripts cannot handle this path: {i}")
        script = [f"CREATE {out}"] + [f"ADDLIB {i}" for i in inputs] + ["SAVE", "END"]
        run([ar, "-M"], input_text="\n".join(script) + "\n")
        ranlib = p["llvm_build"] / "bin" / "llvm-ranlib"
        run([ranlib if ranlib.exists() else "ranlib", out])


def system_libs(p) -> list[str]:
    """Collect the plain system libraries LLVM's exported targets link to."""
    texts = []
    for f in [p["llvm_install"] / "lib/cmake/llvm/LLVMExports.cmake",
              p["llvm_install"] / "lib/cmake/clang/ClangTargets.cmake",
              p["llvm_install"] / "lib/cmake/lld/LLDTargets.cmake"]:
        if f.exists():
            texts.append(f.read_text(errors="replace"))
    found: list[str] = []
    for text in texts:
        for m in re.finditer(r'INTERFACE_LINK_LIBRARIES "([^"]*)"', text):
            for tok in m.group(1).split(";"):
                tok = re.sub(r"^\$<LINK_ONLY:(.*)>$", r"\1", tok.strip())
                if (not tok or "::" in tok or "$<" in tok or "/" in tok or "\\" in tok
                        or tok.startswith(("LLVM", "clang", "obj.", "libclang", "lld"))
                        or tok.endswith((".a", ".lib", ".so", ".dylib"))):
                    continue
                if tok not in found:
                    found.append(tok)
    # baseline that must always be there
    if IS_WIN:
        base = ["psapi", "shell32", "ole32", "uuid", "advapi32", "ws2_32",
                "ntdll", "version", "bcrypt"]
    elif IS_MAC:
        base = ["m"]
    else:
        base = ["pthread", "dl", "m", "rt"]
    out = []
    for lib in base + found:
        norm = lib[2:] if lib.startswith("-l") else lib
        if norm == "-pthread":
            norm = "pthread"
        if norm not in out:
            out.append(norm)
    return out


def write_cmake_config(pkg: Path, version: str, sys_libs: list[str], targets: str,
                       crt: str) -> None:
    cfg_dir = pkg / "lib" / "cmake" / LIB_BASENAME
    cfg_dir.mkdir(parents=True, exist_ok=True)
    lib_file = (LIB_BASENAME + ".lib") if IS_WIN else ("lib" + LIB_BASENAME + ".a")
    major = version.split(".")[0]
    triple = runtime_triple()
    builtins = runtime_files(pkg, major)["compiler-rt builtins"].relative_to(pkg).as_posix()
    n = LIB_BASENAME
    link = ([] if IS_WIN else ["Threads::Threads"]) + sys_libs
    lines = [
        "# Generated by ci/build_llvm_static.py",
        "# Usage:",
        f"#   find_package({n} REQUIRED)   # with CMAKE_PREFIX_PATH=<package dir>",
        f"#   target_link_libraries(app PRIVATE {n}::{n})",
        "include(CMakeFindDependencyMacro)",
    ]
    if not IS_WIN:
        lines.append("find_dependency(Threads)")
    lines += [
        'get_filename_component(_lcs_prefix "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)',
        "",
        f'set({n}_LLVM_VERSION "{version}")',
        f'set({n}_TARGETS "{targets}")',
        f'set({n}_MSVC_RUNTIME "{msvc_runtime(crt) if IS_WIN else ""}")',
        "# Clang's builtin headers (stddef.h, stdarg.h, intrinsics...). Use it as the",
        "# resource dir (-resource-dir / HeaderSearchOptions::ResourceDir) when the",
        "# code you compile includes system headers.",
        f'set({n}_RESOURCE_DIR "${{_lcs_prefix}}/lib/clang/{major}")',
        "# compiler-rt and libc++, for the programs that your compiler makes. They are",
        "# not linked into your compiler. The first of the include folders has to come first.",
        f'set({n}_RUNTIME_TRIPLE "{triple}")',
        f'set({n}_LIBCXX_INCLUDE_DIRS "${{_lcs_prefix}}/include/{triple}/c++/v1"',
        '    "${_lcs_prefix}/include/c++/v1")',
        f'set({n}_LIBCXX_LIBRARY_DIR "${{_lcs_prefix}}/lib/{triple}")',
        f'set({n}_COMPILER_RT_BUILTINS "${{_lcs_prefix}}/{builtins}")',
        "",
        f"if(NOT TARGET {n}::{n})",
        f"  add_library({n}::{n} STATIC IMPORTED)",
        f"  set_target_properties({n}::{n} PROPERTIES",
        f'    IMPORTED_LOCATION "${{_lcs_prefix}}/lib/{lib_file}"',
        '    IMPORTED_LINK_INTERFACE_LANGUAGES "CXX"',
        '    INTERFACE_INCLUDE_DIRECTORIES "${_lcs_prefix}/include"',
        '    INTERFACE_COMPILE_FEATURES "cxx_std_17"',
        '    INTERFACE_COMPILE_DEFINITIONS "CINDEX_NO_EXPORTS"',
        f'    INTERFACE_LINK_LIBRARIES "{";".join(link)}"',
    ]
    if IS_WIN:
        # Headers of Clang have macros that the old preprocessor of MSVC gets wrong.
        lines.append('    INTERFACE_COMPILE_OPTIONS "$<$<COMPILE_LANG_AND_ID:CXX,MSVC>:/Zc:__cplusplus;/Zc:preprocessor>"')
    lines += [
        "  )",
        "endif()",
        "",
        "# clangd is a library of its own, with the header clangd/ClangdMain.h. All of it gets",
        "# linked, because it finds some of its parts only through global variables. CMake can",
        "# say that since 3.24.",
        f"if(NOT TARGET {n}::clangd AND NOT CMAKE_VERSION VERSION_LESS 3.24)",
        f"  add_library({n}::clangdArchive STATIC IMPORTED)",
        f"  set_target_properties({n}::clangdArchive PROPERTIES",
        f'    IMPORTED_LOCATION "${{_lcs_prefix}}/lib/{clangd_file()}"',
        '    IMPORTED_LINK_INTERFACE_LANGUAGES "CXX"',
        f"    INTERFACE_LINK_LIBRARIES {n}::{n})",
        f"  add_library({n}::clangd INTERFACE IMPORTED)",
        f"  set_target_properties({n}::clangd PROPERTIES INTERFACE_LINK_LIBRARIES",
        f'    "$<LINK_LIBRARY:WHOLE_ARCHIVE,{n}::clangdArchive>;{n}::{n}")',
        "endif()",
        "unset(_lcs_prefix)",
        "",
    ]
    (cfg_dir / f"{n}Config.cmake").write_text("\n".join(lines))
    (cfg_dir / f"{LIB_BASENAME}ConfigVersion.cmake").write_text(textwrap.dedent(f"""\
        set(PACKAGE_VERSION "{version}")
        if(PACKAGE_FIND_VERSION VERSION_GREATER PACKAGE_VERSION)
          set(PACKAGE_VERSION_COMPATIBLE FALSE)
        else()
          set(PACKAGE_VERSION_COMPATIBLE TRUE)
          if(PACKAGE_FIND_VERSION STREQUAL PACKAGE_VERSION)
            set(PACKAGE_VERSION_EXACT TRUE)
          endif()
        endif()
        """))


def llvm_version(p) -> str:
    cfg = (p["llvm_install"] / "include/llvm/Config/llvm-config.h").read_text()
    return re.search(r'#define LLVM_VERSION_STRING "([^"]+)"', cfg).group(1)


def cmd_package(a) -> None:
    p = paths(a)
    version = llvm_version(p)
    name = f"llvm-clang-static-{version}-{a.platform or platform_name()}"
    if IS_WIN and a.msvc_crt != "MT":   # /MT is the default, so it gets no suffix
        name += f"-{a.msvc_crt.lower()}"
    pkg = p["pkg_root"] / name
    if pkg.exists():
        shutil.rmtree(pkg)
    (pkg / "lib").mkdir(parents=True)

    lib_file = (LIB_BASENAME + ".lib") if IS_WIN else ("lib" + LIB_BASENAME + ".a")
    merge_archives(p, collect_archives(p, a), pkg / "lib" / lib_file)
    if IS_WIN:
        check_no_import_members(pkg / "lib" / lib_file)

    log("copy headers")
    shutil.copytree(p["llvm_install"] / "include", pkg / "include")
    major = version.split(".")[0]
    shutil.copytree(p["llvm_install"] / "lib" / "clang" / major,
                    pkg / "lib" / "clang" / major)
    add_runtimes(p, pkg, major)
    add_clangd(p, pkg, Path(a.llvm_src).resolve())

    sys_libs = system_libs(p)
    write_cmake_config(pkg, version, sys_libs, a.targets, a.msvc_crt)

    if IS_WIN:
        flags = " ".join([lib_file] + [f"{l}.lib" for l in sys_libs])
    else:
        flags = " ".join([f"-l{LIB_BASENAME}"] + [f"-l{l}" for l in sys_libs])
    info = textwrap.dedent(f"""\
        LLVM/Clang/LLD {version} as a single static library
        platform      : {a.platform or platform_name()}
        llvm ref      : {a.llvm_ref}
        llvm targets  : {a.targets}
        zlib/zstd/xml2: {', '.join(f'{k} {v[1]}' for k, v in DEPS.items())} (vendored)
        """)
    if IS_WIN:
        info += f"MSVC runtime  : {msvc_runtime(a.msvc_crt)} (/{a.msvc_crt}); link a Release config\n"
        info += f"compiled with : {a.windows_compiler} (MSVC ABI; link with MSVC link.exe or lld-link)\n"
        tools = os.environ.get("VCToolsVersion", "").strip()
        if tools and a.msvc_crt == "MD":
            info += (f"MSVC toolset  : {tools} -> apps need a Visual C++ 2015-2022+ "
                     f"redistributable at least this new (or ship it app-locally)\n")
    if IS_MAC:
        info += f"macOS minimum : {a.macos_min}\n"
    info += textwrap.dedent(f"""
        Compile flags : -std=c++17 -I<pkg>/include -DCINDEX_NO_EXPORTS{' /Zc:__cplusplus /Zc:preprocessor' if IS_WIN else ''}
        Link flags    : -L<pkg>/lib {flags}
        CMake         : find_package({LIB_BASENAME}) with CMAKE_PREFIX_PATH=<pkg>
        Resource dir  : <pkg>/lib/clang/{major}  (clang builtin headers, needed at runtime
                        when the code you compile includes system headers)

        clangd        : <pkg>/lib/{clangd_file()}, as the CMake target {LIB_BASENAME}::clangd.
                        clangd/ClangdMain.h declares its main function. Without CMake, link
                        the whole archive (--whole-archive, -force_load or /WHOLEARCHIVE).
                        It has none of the checks of clang-tidy.

        For the programs that your compiler makes:
        libc++        : <pkg>/lib/{runtime_triple()}, with the headers in
                        <pkg>/include/{runtime_triple()}/c++/v1 and <pkg>/include/c++/v1
        compiler-rt   : <pkg>/lib/clang/{major}/lib
        """)
    (pkg / "BUILD-INFO.txt").write_text(info)
    (pkg / "link-flags.txt").write_text(flags + "\n")
    print(info)

    lic = pkg / "LICENSES"
    lic.mkdir()
    src = Path(a.llvm_src).resolve()
    for dst, f in [("LLVM-LICENSE.txt", src / "llvm/LICENSE.TXT"),
                   ("CLANG-LICENSE.txt", src / "clang/LICENSE.TXT"),
                   ("CLANG-TOOLS-EXTRA-LICENSE.txt", src / "clang-tools-extra/LICENSE.TXT"),
                   ("LLD-LICENSE.txt", src / "lld/LICENSE.TXT"),
                   ("COMPILER-RT-LICENSE.txt", src / "compiler-rt/LICENSE.TXT"),
                   ("LIBCXX-LICENSE.txt", src / "libcxx/LICENSE.TXT"),
                   ("LIBCXXABI-LICENSE.txt", src / "libcxxabi/LICENSE.TXT"),
                   ("LIBUNWIND-LICENSE.txt", src / "libunwind/LICENSE.TXT"),
                   ("ZLIB-LICENSE.txt", p["src"] / "zlib/LICENSE"),
                   ("ZSTD-LICENSE.txt", p["src"] / "zstd/LICENSE"),
                   ("LIBXML2-COPYRIGHT.txt", p["src"] / "libxml2/Copyright")]:
        if f.exists():
            shutil.copy(f, lic / dst)

    size_mb = (pkg / "lib" / lib_file).stat().st_size / 1e6
    log(f"{lib_file}: {size_mb:.0f} MB")

    out_dir = Path(a.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    if IS_WIN:
        archive = out_dir / f"{name}.zip"
        log(f"zip -> {archive}")
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as z:
            for f in sorted(pkg.rglob("*")):
                z.write(f, f.relative_to(p["pkg_root"]))
    else:
        archive = out_dir / f"{name}.tar.xz"
        log(f"tar -> {archive}")
        env = dict(os.environ, XZ_OPT="-6 -T0")
        run(["tar", "-cJf", archive, "-C", p["pkg_root"], name], env=env)
    gh_out = os.environ.get("GITHUB_OUTPUT")
    if gh_out:
        with open(gh_out, "a") as fh:
            fh.write(f"archive={archive}\nname={name}\n")


# ----------------------------------------------------------------------------
# test
# ----------------------------------------------------------------------------
def extract(archive: Path, dest: Path) -> Path:
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as z:
            z.extractall(dest)
    else:
        with tarfile.open(archive) as t:
            if hasattr(tarfile, "data_filter"):
                t.extractall(dest, filter="data")
            else:
                t.extractall(dest)
    (root,) = [d for d in dest.iterdir() if d.is_dir()]
    return root


STATUS_DLL_NOT_FOUND = 0xC0000135
STATUS_ENTRYPOINT_NOT_FOUND = 0xC0000139


def windows_dll_report(exe: Path, log_file: Path) -> list[str]:
    """Print each DLL the exe imports, where Windows would load it from and its
    version. Explains 0xC0000135 / 0xC0000139 (missing DLL / missing export)."""
    lines = ["DLL dependencies (search order: exe dir, System32, PATH):"]
    try:
        dump = capture(["dumpbin", "/nologo", "/dependents", exe])
    except (OSError, subprocess.CalledProcessError) as e:
        dump = ""
        lines.append(f"  dumpbin failed: {e}")
    dlls = [l.strip() for l in dump.splitlines() if l.strip().lower().endswith(".dll")]
    sysdir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"
    search = [exe.parent, sysdir] + [Path(d) for d in os.environ.get("PATH", "").split(os.pathsep) if d]
    for dll in dlls:
        where = next((d / dll for d in search if (d / dll).is_file()), None)
        ver = ""
        if where:
            try:
                ver = capture(["powershell", "-NoProfile", "-Command",
                               f"(Get-Item '{where}').VersionInfo.FileVersion"])
            except (OSError, subprocess.CalledProcessError):
                pass
        lines.append(f"  {dll:<40} {ver:<22} {where or 'NOT FOUND (api-set or missing)'}")
    lines.append(f"  build toolset (VCToolsVersion): {os.environ.get('VCToolsVersion', '?')}")
    text = "\n".join(lines)
    print(text, flush=True)
    log_file.parent.mkdir(parents=True, exist_ok=True)
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return dlls


def check_static_crt(dlls: list[str]) -> None:
    """With /MT the exe must not import any Visual C++ or UCRT runtime DLL."""
    if not dlls:
        raise SystemExit("could not read the exe's DLL imports, so /MT is unverified")
    crt = [d for d in dlls if re.match(r"(msvcp|vcruntime|concrt|ucrtbase|api-ms-win-crt)", d, re.I)]
    if crt:
        raise SystemExit("built with /MT but still imports: " + ", ".join(crt))


def copy_app_local_crt(exe: Path) -> list[str]:
    """Copy the toolset's own VC++ runtime DLLs next to the exe (app-local
    deployment: the exe's directory is searched before System32)."""
    redist = os.environ.get("VCToolsRedistDir", "")
    arch = "arm64" if host_arch() == "arm64" else "x64"
    copied = []
    for dll in sorted(Path(redist).glob(f"{arch}/Microsoft.VC*.CRT/*.dll")) if redist else []:
        shutil.copy(dll, exe.parent / dll.name)
        copied.append(dll.name)
    return copied


def cmd_test(a) -> None:
    archive = Path(a.archive).resolve()
    work = Path(a.work).resolve() / "test"
    pkg = extract(archive, work / "pkg")
    log(f"testing {pkg.name}")
    bdir = work / "build"
    if bdir.exists():
        shutil.rmtree(bdir)
    args = ["-G", "Ninja", "-DCMAKE_BUILD_TYPE=Release", f"-DCMAKE_PREFIX_PATH={pkg}"]
    if IS_WIN:
        args += ["-DCMAKE_C_COMPILER=cl", "-DCMAKE_CXX_COMPILER=cl",
                 "-DCMAKE_POLICY_DEFAULT_CMP0091=NEW",
                 f"-DCMAKE_MSVC_RUNTIME_LIBRARY={msvc_runtime(a.msvc_crt)}"]
    if IS_MAC:
        args += [f"-DCMAKE_OSX_DEPLOYMENT_TARGET={a.macos_min}"]
    log_file = work / "smoke_test.log"
    log_file.unlink(missing_ok=True)
    print(f"(full output also saved to {log_file})")
    run_logged(["cmake", "-S", HERE / "smoke_test", "-B", bdir] + args, log_file)
    run_logged(["cmake", "--build", bdir, "--verbose"], log_file)
    exe = bdir / ("smoke_test.exe" if IS_WIN else "smoke_test")
    if IS_MAC:  # where the headers of macOS are, for the C++ program that the test builds
        os.environ.setdefault("SDKROOT", capture(["xcrun", "--sdk", "macosx", "--show-sdk-path"]))
    if not IS_WIN:
        log("dynamic dependencies of the test executable")
        if IS_MAC:
            run_logged(["otool", "-L", exe], log_file)
        else:
            run_logged(["ldd", exe], log_file)
    (resource_dir,) = sorted((pkg / "lib" / "clang").iterdir())
    if not IS_WIN:
        run_logged([exe, resource_dir], log_file)
    else:
        dlls = windows_dll_report(exe, log_file)
        if a.msvc_crt == "MT":
            check_static_crt(dlls)
        try:
            run_logged([exe, resource_dir], log_file)
        except subprocess.CalledProcessError as e:
            rc = e.returncode & 0xFFFFFFFF
            if rc not in (STATUS_DLL_NOT_FOUND, STATUS_ENTRYPOINT_NOT_FOUND):
                raise
            log(f"Windows could not start the exe (0x{rc:08X}): a DLL or DLL export is "
                f"missing -- almost always a VC++ runtime older than the build toolset")
            copied = copy_app_local_crt(exe)
            if not copied:
                raise
            print("retrying with app-local runtime DLLs: " + ", ".join(copied), flush=True)
            windows_dll_report(exe, log_file)
            run_logged([exe, resource_dir], log_file)
            print("::warning::smoke test only passed with the VC++ runtime DLLs copied next "
                  "to the exe; this runner's installed runtime is older than the MSVC "
                  "toolset. Apps using the library need an up-to-date VC++ "
                  "redistributable (or to ship it app-locally).", flush=True)
    test_clangd(exe, resource_dir, work, log_file)
    log("smoke test passed")


def test_clangd(exe: Path, resource_dir: Path, work: Path, log_file: Path) -> None:
    """The smoke test can also be clangd, which looks at a file here. One of its
    refactorings must be there, because the linker drops them all without the whole archive."""
    log("clangd reads a file")
    source = work / "forClangd.cpp"
    source.write_text("#include <stddef.h>\nint isSmall(size_t a) { return a < 3; }\n")
    proc = subprocess.run([str(exe), "clangd", f"--check={source}", f"--resource-dir={resource_dir}", "--log=verbose"],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
    with open(log_file, "a", encoding="utf-8") as fh:
        fh.write(proc.stdout)
    if proc.returncode != 0 or "tweak: SwapBinaryOperands" not in proc.stdout:
        print(proc.stdout)
        raise SystemExit(f"clangd ended with {proc.returncode}, or it has no refactorings")


# ----------------------------------------------------------------------------
def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["deps", "llvm", "clangd", "runtimes", "package", "test"])
    ap.add_argument("--work", default="_work", help="scratch directory")
    ap.add_argument("--llvm-src", default="llvm-project", help="llvm-project checkout")
    ap.add_argument("--llvm-ref", default="unknown", help="for BUILD-INFO.txt only")
    ap.add_argument("--targets", default="all",
                    help="LLVM_TARGETS_TO_BUILD (e.g. 'all', 'X86;AArch64;WebAssembly')")
    ap.add_argument("--platform", default="", help="package name suffix (default: auto)")
    ap.add_argument("--out", default="dist", help="where the package archive goes")
    ap.add_argument("--archive", help="package archive to test (test command)")
    ap.add_argument("--msvc-crt", default="MT", choices=["MD", "MT"],
                    help="MSVC runtime: MD = /MD (DLL CRT), MT = /MT (static CRT)")
    ap.add_argument("--macos-min", default="11.0", help="macOS deployment target")
    ap.add_argument("--windows-compiler", default="cl", choices=["cl", "clang-cl"],
                    help="compiler used to BUILD on Windows (the test always uses MSVC cl)")
    ap.add_argument("--launcher", default="", help="compiler launcher, e.g. ccache")
    ap.add_argument("--parallel-link-jobs", type=int, default=0)
    a = ap.parse_args()
    {"deps": cmd_deps, "llvm": cmd_llvm, "clangd": cmd_clangd, "runtimes": cmd_runtimes, "package": cmd_package, "test": cmd_test}[a.command](a)


if __name__ == "__main__":
    main()
