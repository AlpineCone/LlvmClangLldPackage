// Smoke test for the single-file LLVM/Clang static library.
//
// It links ONLY against LLVMClangStatic + plain OS libraries, so if anything
// (a missing LLVM component, zlib, zstd, libxml2, a target, ...) is not inside
// the merged archive, this fails to link or reports FAIL at runtime.
//
// usage: smoke_test <clang-resource-dir>
//        smoke_test clangd <options of clangd>
//
//  1. zlib + zstd round trip             (vendored compression libs)
//  2. Windows manifest merge             (vendored libxml2)
//  3. clang C++ API: C source -> LLVM IR (frontend + resource headers)
//  4. LLVM interpreter runs the IR       (portable execution)
//  5. O2 pipeline + native object emit   (optimizer + host codegen)
//  6. ORC LLJIT runs native code         (JIT; reported but non-fatal)
//  7. libclang C API parses the source   (static libclang)
//  8. lld links ELF / Mach-O / COFF / Wasm in-process, and the host-format
//     shared library is loaded and called (LLD as a library)
//  9. clang driver + frontend + lld build a C++ program with the libc++ and
//     compiler-rt of the package, all in-process, and the program is started

#include "clang-c/Index.h"
#include "clang/Basic/Diagnostic.h"
#include "clang/Basic/DiagnosticIDs.h"
#include "clang/Basic/DiagnosticOptions.h"
#include "clang/CodeGen/CodeGenAction.h"
#include "clang/Driver/Compilation.h"
#include "clang/Driver/Driver.h"
#include "clang/Driver/Job.h"
#include "clang/Frontend/CompilerInstance.h"
#include "clang/Frontend/CompilerInvocation.h"
#include "clang/Frontend/TextDiagnosticPrinter.h"
#include "clang/FrontendTool/Utils.h"
#include "clang/Lex/PreprocessorOptions.h"
#include "clangd/ClangdMain.h"
#include "lld/Common/Driver.h"

#include "llvm/ADT/SmallVector.h"
#include "llvm/BinaryFormat/Magic.h"
#include "llvm/ExecutionEngine/ExecutionEngine.h"
#include "llvm/ExecutionEngine/GenericValue.h"
#include "llvm/ExecutionEngine/Interpreter.h"
#include "llvm/ExecutionEngine/Orc/LLJIT.h"
#include "llvm/ExecutionEngine/Orc/ThreadSafeModule.h"
#include "llvm/IR/LLVMContext.h"
#include "llvm/IR/LegacyPassManager.h"
#include "llvm/IR/Module.h"
#include "llvm/IR/Verifier.h"
#include "llvm/MC/TargetRegistry.h"
#include "llvm/Object/MachO.h"
#include "llvm/Passes/PassBuilder.h"
#include "llvm/Support/Compression.h"
#include "llvm/Support/DynamicLibrary.h"
#include "llvm/Support/Error.h"
#include "llvm/Support/FileSystem.h"
#include "llvm/Support/Path.h"
#include "llvm/Support/Program.h"
#include "llvm/Support/MemoryBuffer.h"
#include "llvm/Support/TargetSelect.h"
#include "llvm/Support/raw_ostream.h"
#include "llvm/Target/TargetMachine.h"
#include "llvm/Target/TargetOptions.h"
#include "llvm/TargetParser/Host.h"
#include "llvm/TargetParser/Triple.h"
#include "llvm/Transforms/Utils/Cloning.h"
#include "llvm/WindowsManifest/WindowsManifestMerger.h"

#include <cstring>
#include <memory>
#include <string>
#include <vector>

// Declares lld::coff::link, lld::elf::link, ... (all are in the static library).
LLD_HAS_DRIVER(coff)
LLD_HAS_DRIVER(elf)
LLD_HAS_DRIVER(mingw)
LLD_HAS_DRIVER(macho)
LLD_HAS_DRIVER(wasm)

static int Failures = 0;

static void check(bool OK, const std::string &What) {
  llvm::outs() << (OK ? "  PASS  " : "  FAIL  ") << What << "\n";
  llvm::outs().flush();
  if (!OK)
    ++Failures;
}

static bool noError(llvm::Error E, const std::string &What) {
  if (!E)
    return true;
  llvm::errs() << What << ": " << llvm::toString(std::move(E)) << "\n";
  return false;
}

// Includes a header from Clang's resource dir; -ffreestanding keeps it from
// needing the platform SDK / libc headers.
static const char *Source = R"c(
#include <stdint.h>
#include <stddef.h>
int fact(int n) { return n <= 1 ? 1 : n * fact(n - 1); }
int64_t sum_to(int64_t n) { int64_t s = 0; for (int64_t i = 1; i <= n; ++i) s += i; return s; }
size_t ptr_size(void) { return sizeof(void *); }
)c";

// ---------------------------------------------------------------------------
static void testCompression() {
  llvm::outs() << "[compression]\n";
  using namespace llvm::compression;
  check(zlib::isAvailable(), "zlib is compiled in");
  check(zstd::isAvailable(), "zstd is compiled in");

  std::string Text;
  for (int I = 0; I < 2000; ++I)
    Text += "LLVM static library smoke test. ";
  llvm::ArrayRef<uint8_t> In(reinterpret_cast<const uint8_t *>(Text.data()),
                             Text.size());

  if (zlib::isAvailable()) {
    llvm::SmallVector<uint8_t, 0> C, D;
    zlib::compress(In, C);
    bool OK = noError(zlib::decompress(C, D, Text.size()), "zlib");
    check(OK && D.size() == Text.size() &&
              std::memcmp(D.data(), Text.data(), Text.size()) == 0 &&
              C.size() < Text.size(),
          "zlib round trip (" + std::to_string(Text.size()) + " -> " +
              std::to_string(C.size()) + " bytes)");
  }
  if (zstd::isAvailable()) {
    llvm::SmallVector<uint8_t, 0> C, D;
    zstd::compress(In, C);
    bool OK = noError(zstd::decompress(C, D, Text.size()), "zstd");
    check(OK && D.size() == Text.size() &&
              std::memcmp(D.data(), Text.data(), Text.size()) == 0 &&
              C.size() < Text.size(),
          "zstd round trip (" + std::to_string(Text.size()) + " -> " +
              std::to_string(C.size()) + " bytes)");
  }
}

// ---------------------------------------------------------------------------
static void testLibXml2() {
  llvm::outs() << "[libxml2]\n";
  const char *M1 =
      R"(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <trustInfo xmlns="urn:schemas-microsoft-com:asm.v3">
    <security><requestedPrivileges>
      <requestedExecutionLevel level="asInvoker" uiAccess="false"/>
    </requestedPrivileges></security>
  </trustInfo>
</assembly>)";
  const char *M2 =
      R"(<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">
  <dependency><dependentAssembly>
    <assemblyIdentity type="win32" name="Smoke.Test" version="1.0.0.0"/>
  </dependentAssembly></dependency>
</assembly>)";
  llvm::windows_manifest::WindowsManifestMerger Merger;
  bool OK = noError(Merger.merge(llvm::MemoryBufferRef(M1, "a.manifest")),
                    "manifest a") &&
            noError(Merger.merge(llvm::MemoryBufferRef(M2, "b.manifest")),
                    "manifest b");
  std::unique_ptr<llvm::MemoryBuffer> Out = OK ? Merger.getMergedManifest()
                                               : nullptr;
  llvm::StringRef S = Out ? Out->getBuffer() : "";
  check(OK && S.contains("requestedExecutionLevel") &&
            S.contains("Smoke.Test"),
        "merge two manifests with libxml2");
}

// ---------------------------------------------------------------------------
static std::unique_ptr<llvm::Module>
compileC(llvm::LLVMContext &Ctx, const std::string &ResourceDir,
         std::string Triple = llvm::sys::getDefaultTargetTriple()) {
  // These are cc1 (frontend) arguments, not driver arguments. The clang
  // driver normally adds the builtin header dir itself; at the cc1 level we
  // must pass -internal-isystem <resource-dir>/include ourselves, otherwise
  // even <stdint.h>/<stddef.h> are "not found" for Linux/Windows/macOS/Wasm.
  std::string BuiltinInc = ResourceDir + "/include";
  std::vector<const char *> Args = {"-triple",           Triple.c_str(),
                                    "-O1",               "-ffreestanding",
                                    "-resource-dir",     ResourceDir.c_str(),
                                    "-internal-isystem", BuiltinInc.c_str(),
                                    "-x",                "c",
                                    "input.c"};

  auto Inv = std::make_shared<clang::CompilerInvocation>();
  {
    clang::DiagnosticOptions DiagOpts;
    clang::DiagnosticsEngine Diags(clang::DiagnosticIDs::create(), DiagOpts);
    if (!clang::CompilerInvocation::CreateFromArgs(*Inv, Args, Diags))
      return nullptr;
  }
  clang::CompilerInstance CI(Inv);
  CI.createVirtualFileSystem();
  CI.createDiagnostics(); // prints to stderr
  CI.getPreprocessorOpts().addRemappedFile(
      "input.c", llvm::MemoryBuffer::getMemBuffer(Source).release());

  clang::EmitLLVMOnlyAction Act(&Ctx);
  if (!CI.ExecuteAction(Act))
    return nullptr;
  return Act.takeModule();
}

// ---------------------------------------------------------------------------
static void testClangAndLLVM(const std::string &ResourceDir) {
  llvm::outs() << "[clang frontend]\n";
  llvm::LLVMContext Ctx;
  std::unique_ptr<llvm::Module> M = compileC(Ctx, ResourceDir);
  check(M != nullptr, "compile C source (with <stdint.h>) to LLVM IR");
  if (!M)
    return;
  check(!llvm::verifyModule(*M, &llvm::errs()), "IR verifies");
  check(M->getFunction("fact") && M->getFunction("sum_to"),
        "IR contains fact() and sum_to()");

  // --- interpreter -------------------------------------------------------
  llvm::outs() << "[interpreter]\n";
  {
    std::string Err;
    std::unique_ptr<llvm::ExecutionEngine> EE(
        llvm::EngineBuilder(llvm::CloneModule(*M))
            .setEngineKind(llvm::EngineKind::Interpreter)
            .setErrorStr(&Err)
            .create());
    check(EE != nullptr, "create interpreter " + Err);
    if (EE) {
      std::vector<llvm::GenericValue> A(1);
      A[0].IntVal = llvm::APInt(32, 5);
      llvm::GenericValue R = EE->runFunction(EE->FindFunctionNamed("fact"), A);
      check(R.IntVal.getSExtValue() == 120, "interpret fact(5) == 120");
      A[0].IntVal = llvm::APInt(64, 100);
      R = EE->runFunction(EE->FindFunctionNamed("sum_to"), A);
      check(R.IntVal.getSExtValue() == 5050, "interpret sum_to(100) == 5050");
    }
  }

  // --- optimizer + codegen -------------------------------------------------
  llvm::outs() << "[optimizer + codegen]\n";
  std::string Err;
  const llvm::Target *T = llvm::TargetRegistry::lookupTarget(M->getTargetTriple(), Err);
  check(T != nullptr, "lookup target for " + M->getTargetTriple().str() + " " + Err);
  if (!T)
    return;
  llvm::TargetOptions Opts;
  std::unique_ptr<llvm::TargetMachine> TM(T->createTargetMachine(
      M->getTargetTriple(), "generic", "", Opts, llvm::Reloc::PIC_));
  check(TM != nullptr, "create TargetMachine");
  if (!TM)
    return;
  M->setDataLayout(TM->createDataLayout());

  {
    llvm::LoopAnalysisManager LAM;
    llvm::FunctionAnalysisManager FAM;
    llvm::CGSCCAnalysisManager CGAM;
    llvm::ModuleAnalysisManager MAM;
    llvm::PassBuilder PB(TM.get());
    PB.registerModuleAnalyses(MAM);
    PB.registerCGSCCAnalyses(CGAM);
    PB.registerFunctionAnalyses(FAM);
    PB.registerLoopAnalyses(LAM);
    PB.crossRegisterProxies(LAM, FAM, CGAM, MAM);
    llvm::ModulePassManager MPM =
        PB.buildPerModuleDefaultPipeline(llvm::OptimizationLevel::O2);
    MPM.run(*M, MAM);
  }
  check(!llvm::verifyModule(*M, &llvm::errs()), "O2 pipeline + verify");

  llvm::SmallVector<char, 0> Obj;
  {
    llvm::raw_svector_ostream OS(Obj);
    llvm::legacy::PassManager PM;
    bool Bad = TM->addPassesToEmitFile(PM, OS, nullptr,
                                       llvm::CodeGenFileType::ObjectFile);
    check(!Bad, "set up object emission");
    if (!Bad)
      PM.run(*M);
  }
  check(Obj.size() > 64, "emit native object (" + std::to_string(Obj.size()) +
                             " bytes)");

  // --- JIT (native execution; non-fatal) -----------------------------------
  llvm::outs() << "[jit]\n";
  auto J = llvm::orc::LLJITBuilder().create();
  if (!J) {
    llvm::outs() << "  WARN  LLJIT unavailable: " << llvm::toString(J.takeError())
                 << "\n";
    return;
  }
  auto Ctx2 = std::make_unique<llvm::LLVMContext>();
  auto M2 = compileC(*Ctx2, ResourceDir);
  if (!M2) {
    check(false, "recompile for JIT");
    return;
  }
  if (auto E = (*J)->addIRModule(
          llvm::orc::ThreadSafeModule(std::move(M2), std::move(Ctx2)))) {
    llvm::outs() << "  WARN  JIT addIRModule: " << llvm::toString(std::move(E))
                 << "\n";
    return;
  }
  auto Sym = (*J)->lookup("fact");
  if (!Sym) {
    llvm::outs() << "  WARN  JIT lookup: " << llvm::toString(Sym.takeError())
                 << "\n";
    return;
  }
  int (*Fact)(int) = Sym->toPtr<int (*)(int)>();
  int R = Fact(6);
  llvm::outs() << (R == 720 ? "  PASS  " : "  WARN  ")
               << "JIT native fact(6) == 720 (got " << R << ")\n";
}

// ---------------------------------------------------------------------------
// LLD: compile the C source for several object formats, link each with lld
// in-process, and load + call the one that matches the host.
static bool emitObject(llvm::Module &M, llvm::SmallVectorImpl<char> &Obj,
                       std::string &Err) {
  const llvm::Target *T =
      llvm::TargetRegistry::lookupTarget(M.getTargetTriple(), Err);
  if (!T)
    return false;
  llvm::TargetOptions Opts;
  std::unique_ptr<llvm::TargetMachine> TM(T->createTargetMachine(
      M.getTargetTriple(), "generic", "", Opts, llvm::Reloc::PIC_));
  if (!TM) {
    Err = "no TargetMachine";
    return false;
  }
  M.setDataLayout(TM->createDataLayout());
  llvm::raw_svector_ostream OS(Obj);
  llvm::legacy::PassManager PM;
  if (TM->addPassesToEmitFile(PM, OS, nullptr,
                              llvm::CodeGenFileType::ObjectFile)) {
    Err = "cannot emit object";
    return false;
  }
  PM.run(M);
  return true;
}

static bool lldLink(const std::vector<std::string> &Args, std::string &Log) {
  std::vector<const char *> Argv;
  for (const std::string &A : Args)
    Argv.push_back(A.c_str());
  llvm::raw_string_ostream Out(Log), Err(Log);
  lld::Result R = lld::lldMain(Argv, Out, Err, LLD_ALL_DRIVERS);
  if (!R.canRunAgain)
    Log += "\n(lld reports it cannot run again in this process)";
  return R.retCode == 0;
}

static void testLld(const std::string &ResourceDir) {
  llvm::outs() << "[lld]\n";
  llvm::Triple Host(llvm::sys::getProcessTriple());
  bool Arm = Host.getArch() == llvm::Triple::aarch64;
  std::string Arch = Arm ? "aarch64" : "x86_64";
  std::string MachOArch = Arm ? "arm64" : "x86_64";

  llvm::SmallString<128> Dir;
  if (llvm::sys::fs::createUniqueDirectory("lld-smoke", Dir)) {
    check(false, "create temp dir");
    return;
  }
  auto PathIn = [&](const char *Name) {
    llvm::SmallString<128> P(Dir);
    llvm::sys::path::append(P, Name);
    return std::string(P);
  };

  struct Case {
    const char *Name;
    std::string Triple;
    bool IsHost;
    llvm::file_magic Expect;
    std::string Obj, Out;
    std::vector<std::string> Args; // {obj} and {out} filled in below
  };
  std::vector<Case> Cases;
  {
    std::string O = PathIn("elf.o"), X = PathIn("libsmoke.so");
    Cases.push_back({"ELF (ld.lld)", Arch + "-unknown-linux-gnu",
                     Host.isOSBinFormatELF(),
                     llvm::file_magic::elf_shared_object, O, X,
                     {"ld.lld", "-shared", O, "-o", X}});
  }
  {
    std::string O = PathIn("macho.o"), X = PathIn("libsmoke.dylib");
    Cases.push_back({"Mach-O (ld64.lld)", MachOArch + "-apple-macosx11.0.0",
                     Host.isOSBinFormatMachO(),
                     llvm::file_magic::macho_dynamically_linked_shared_lib, O, X,
                     {"ld64.lld", "-dylib", "-arch", MachOArch,
                      "-platform_version", "macos", "11.0", "11.0",
                      "-install_name", "@rpath/libsmoke.dylib", O, "-o", X}});
  }
  {
    std::string O = PathIn("coff.obj"), X = PathIn("smoke.dll");
    Cases.push_back({"COFF (lld-link)", Arch + "-pc-windows-msvc",
                     Host.isOSBinFormatCOFF(), llvm::file_magic::pecoff_executable,
                     O, X,
                     {"lld-link", "/nologo", "/dll", "/noentry", "/nodefaultlib",
                      Arm ? "/machine:arm64" : "/machine:x64", "/export:fact",
                      "/export:sum_to", O, "/out:" + X}});
  }
  {
    std::string O = PathIn("wasm.o"), X = PathIn("smoke.wasm");
    Cases.push_back({"Wasm (wasm-ld)", "wasm32-unknown-unknown", false,
                     llvm::file_magic::wasm_object, O, X,
                     {"wasm-ld", "--no-entry", "--export=fact", O, "-o", X}});
  }

  for (Case &C : Cases) {
    std::string Err;
    if (!llvm::TargetRegistry::lookupTarget(llvm::Triple(C.Triple), Err)) {
      llvm::outs() << "  SKIP  " << C.Name << ": target not built\n";
      continue;
    }
    llvm::LLVMContext Ctx;
    std::unique_ptr<llvm::Module> M = compileC(Ctx, ResourceDir, C.Triple);
    llvm::SmallVector<char, 0> Obj;
    if (!M || !emitObject(*M, Obj, Err)) {
      check(false, std::string(C.Name) + ": compile for " + C.Triple + " " + Err);
      continue;
    }
    {
      std::error_code EC;
      llvm::raw_fd_ostream F(C.Obj, EC, llvm::sys::fs::OF_None);
      if (EC) {
        check(false, std::string(C.Name) + ": write object: " + EC.message());
        continue;
      }
      F.write(Obj.data(), Obj.size());
    }
    std::string Log;
    bool Linked = lldLink(C.Args, Log);
    if (!Linked)
      llvm::errs() << Log << "\n";
    llvm::file_magic Magic = llvm::file_magic::unknown;
    bool MagicOK = Linked && !llvm::identify_magic(C.Out, Magic) &&
                   Magic == C.Expect;
    check(MagicOK, std::string(C.Name) + ": link shared library for " + C.Triple);
    if (!MagicOK || !C.IsHost)
      continue;

    // Load the freshly linked library and call into it.
    std::string LoadErr;
    auto Lib = llvm::sys::DynamicLibrary::getPermanentLibrary(C.Out.c_str(),
                                                              &LoadErr);
    void *Sym = Lib.isValid() ? Lib.getAddressOfSymbol("fact") : nullptr;
    int Got = Sym ? reinterpret_cast<int (*)(int)>(Sym)(7) : -1;
    bool CallOK = Got == 5040;
    std::string What = std::string(C.Name) + ": load it and call fact(7) == 5040" +
                       (CallOK ? "" : " (got " + std::to_string(Got) + " " + LoadErr + ")");
#ifdef __APPLE__
    // A dylib linked without libSystem is unusual; report but don't fail on it.
    if (!CallOK) {
      llvm::outs() << "  WARN  " << What << "\n";
      continue;
    }
#endif
    check(CallOK, What);
  }
}

// ---------------------------------------------------------------------------
static enum CXChildVisitResult countFunctions(CXCursor C, CXCursor,
                                              CXClientData Data) {
  if (clang_getCursorKind(C) == CXCursor_FunctionDecl &&
      clang_Location_isFromMainFile(clang_getCursorLocation(C)))
    ++*static_cast<int *>(Data);
  return CXChildVisit_Continue;
}

static void testLibclang(const std::string &ResourceDir) {
  llvm::outs() << "[libclang C API]\n";
  CXIndex Index = clang_createIndex(/*excludeDeclarationsFromPCH=*/0,
                                    /*displayDiagnostics=*/1);
  CXUnsavedFile File = {"unsaved.c", Source,
                        static_cast<unsigned long>(std::strlen(Source))};
  const char *Args[] = {"-ffreestanding", "-resource-dir", ResourceDir.c_str()};
  CXTranslationUnit TU = clang_parseTranslationUnit(
      Index, "unsaved.c", Args, 3, &File, 1, CXTranslationUnit_None);
  check(TU != nullptr, "parse translation unit");
  if (TU) {
    unsigned Errors = 0;
    for (unsigned I = 0, N = clang_getNumDiagnostics(TU); I < N; ++I) {
      CXDiagnostic D = clang_getDiagnostic(TU, I);
      if (clang_getDiagnosticSeverity(D) >= CXDiagnostic_Error)
        ++Errors;
      clang_disposeDiagnostic(D);
    }
    int Functions = 0;
    clang_visitChildren(clang_getTranslationUnitCursor(TU), countFunctions,
                        &Functions);
    check(Errors == 0, "no errors");
    check(Functions == 3, "found 3 functions (got " + std::to_string(Functions) + ")");
    clang_disposeTranslationUnit(TU);
  }
  clang_disposeIndex(Index);
}

// ---------------------------------------------------------------------------
// The runtimes of the package: build a C++ program the way a self-contained
// compiler would, without any other compiler or linker, and start it.
static const char *CxxSource = R"cpp(
#include <iostream>
#include <map>
#include <memory>
#include <stdexcept>
#include <string>
#include <vector>

#ifndef _LIBCPP_VERSION
#error "This is not libc++"
#endif

struct Base { virtual ~Base() = default; virtual int value() const = 0; };
struct Derived : Base { int value() const override { return 40; } };

int main() {
  std::map<std::string, int> counts;
  for (std::string word : std::vector<std::string>{"green", "fish", "blue", "fish"})
    ++counts[word];

  int caught = 0;
  try {
    (void)counts.at("missing");
  } catch (const std::out_of_range &) {
    caught = 1;
  }

  std::unique_ptr<Base> base = std::make_unique<Derived>();
  int cast = dynamic_cast<Derived *>(base.get()) ? base->value() : 0;

  // Dividing 128-bit integers takes a function of compiler-rt.
  volatile __int128 big = (__int128)1 << 100;
  volatile __int128 divisor = (__int128)1 << 90;
  int quotient = (int)(big / divisor);

  int exact = 1;
#ifdef __SIZEOF_FLOAT128__
  // So does every calculation with __float128.
  volatile __float128 third = (__float128)1 / 3;
  exact = third * 3 == 1 && (double)third != third;
#endif

  std::cout << "libc++ " << counts["fish"] + cast << " " << caught << " "
            << quotient << " " << exact << std::endl;
  return 0;
}
)cpp";

static bool runCC1(llvm::ArrayRef<const char *> Args) {
  auto Inv = std::make_shared<clang::CompilerInvocation>();
  {
    clang::DiagnosticOptions DiagOpts;
    clang::TextDiagnosticPrinter Printer(llvm::errs(), DiagOpts);
    clang::DiagnosticsEngine Diags(clang::DiagnosticIDs::create(), DiagOpts,
                                   &Printer, /*ShouldOwnClient=*/false);
    if (!clang::CompilerInvocation::CreateFromArgs(*Inv, Args.drop_front(), Diags))
      return false;
  }
  clang::CompilerInstance CI(Inv);
  CI.createVirtualFileSystem();
  CI.createDiagnostics();
  return clang::ExecuteCompilerInvocation(&CI);
}

static void testRuntimes(const std::string &ResourceDir, const char *Self) {
  llvm::outs() << "[libc++ and compiler-rt]\n";
  llvm::Triple Host(llvm::sys::getProcessTriple());
  std::string Arch = Host.getArch() == llvm::Triple::aarch64 ? "aarch64" : "x86_64";
  std::string Triple = Arch + "-unknown-linux-gnu", Folder = Triple;
  if (Host.isOSDarwin()) {
    Folder = (Arch == "aarch64" ? "arm64" : Arch) + "-apple-darwin";
    Triple = (Arch == "aarch64" ? "arm64" : Arch) + "-apple-macosx11.0.0";
  } else if (Host.isOSWindows()) {
    Triple = Folder = Arch + "-pc-windows-msvc";
  }

  // The resource dir is <package>/lib/clang/<major>.
  llvm::StringRef Package = ResourceDir;
  for (int I = 0; I < 3; ++I)
    Package = llvm::sys::path::parent_path(Package);
  auto InPackage = [&](const std::string &Path) {
    llvm::SmallString<128> P(Package);
    llvm::sys::path::append(P, Path);
    return std::string(P);
  };

  llvm::SmallString<128> Dir;
  if (llvm::sys::fs::createUniqueDirectory("runtimes-smoke", Dir)) {
    check(false, "create temp dir");
    return;
  }
  auto PathIn = [&](const char *Name) {
    llvm::SmallString<128> P(Dir);
    llvm::sys::path::append(P, Name);
    return std::string(P);
  };
  std::string Input = PathIn("program.cpp"), Exe = PathIn("program.exe"),
              Output = PathIn("output.txt");
  {
    std::error_code EC;
    llvm::raw_fd_ostream F(Input, EC);
    if (EC) {
      check(false, "write program.cpp: " + EC.message());
      return;
    }
    F << CxxSource;
  }

  std::string Linker = llvm::sys::fs::getMainExecutable(
      Self, reinterpret_cast<void *>(&runCC1));
  std::vector<std::string> Args = {
      "clang++", "--target=" + Triple, "-std=c++20", "-O1",
      "-resource-dir", ResourceDir,
      "-nostdinc++",
      "-isystem", InPackage("include/" + Folder + "/c++/v1"),
      "-isystem", InPackage("include/c++/v1"),
      Input, "-o", Exe,
      // The driver wants a file that it can start. The link step below runs in
      // this process instead, so any program will do.
      "--ld-path=" + Linker, "-fuse-ld=lld",
      "-nostdlib++", "-L" + InPackage("lib/" + Folder)};
  if (Host.isOSWindows()) {
    for (const char *A : {"-fms-runtime-lib=static", "-llibc++", "-llibcpmt"})
      Args.push_back(A);
    Args.push_back(InPackage("lib/clang/" + llvm::sys::path::filename(ResourceDir).str() +
                             "/lib/" + Folder + "/clang_rt.builtins.lib"));
  } else {
    Args.push_back("-lc++");
    if (!Host.isOSDarwin())
      for (const char *A : {"--rtlib=compiler-rt", "--unwindlib=libunwind",
                            "-static-libgcc"})
        Args.push_back(A);
  }
  std::vector<const char *> Argv;
  for (const std::string &A : Args)
    Argv.push_back(A.c_str());

  clang::DiagnosticOptions DiagOpts;
  clang::TextDiagnosticPrinter Printer(llvm::errs(), DiagOpts);
  clang::DiagnosticsEngine Diags(clang::DiagnosticIDs::create(), DiagOpts,
                                 &Printer, /*ShouldOwnClient=*/false);
  clang::driver::Driver D(InPackage("bin/clang++"), Triple, Diags);
  D.setCheckInputsExist(false);
  std::unique_ptr<clang::driver::Compilation> C(D.BuildCompilation(Argv));
  check(C && !Diags.hasErrorOccurred(), "plan the build with the clang driver");
  if (!C || Diags.hasErrorOccurred())
    return;

  for (const clang::driver::Command &Job : C->getJobs()) {
    const llvm::opt::ArgStringList &JobArgs = Job.getArguments();
    bool IsCompile = !JobArgs.empty() && llvm::StringRef(JobArgs[0]) == "-cc1";
    bool OK;
    if (IsCompile) {
      OK = runCC1(JobArgs);
    } else {
      std::vector<std::string> LinkArgs = {Host.isOSDarwin()    ? "ld64.lld"
                                           : Host.isOSWindows() ? "lld-link"
                                                                : "ld.lld"};
      LinkArgs.insert(LinkArgs.end(), JobArgs.begin(), JobArgs.end());
      std::string Log;
      OK = lldLink(LinkArgs, Log);
      if (!OK)
        llvm::errs() << Log << "\n";
    }
    check(OK, IsCompile ? "compile C++ with the libc++ headers"
                        : "link with libc++ and compiler-rt");
    if (!OK) {
      Job.Print(llvm::errs(), "\n", /*Quote=*/true);
      return;
    }
  }

  std::string Err;
  std::optional<llvm::StringRef> Redirects[] = {std::nullopt, llvm::StringRef(Output),
                                                std::nullopt};
  int Code = llvm::sys::ExecuteAndWait(Exe, {Exe}, std::nullopt, Redirects,
                                       /*SecondsToWait=*/60, /*MemoryLimit=*/0, &Err);
  auto Text = llvm::MemoryBuffer::getFile(Output);
  std::string Got = Text ? (*Text)->getBuffer().rtrim().str() : "";
  check(Code == 0 && Got == "libc++ 42 1 1024 1",
        "start the program (exit code " + std::to_string(Code) + ", printed \"" +
            Got + "\") " + Err);

  auto Program = llvm::MemoryBuffer::getFile(Exe);
  bool IsStatic = bool(Program);
  if (Program && Host.isOSDarwin()) {
    // libc++abi itself has the names of some libraries in it, so look at the
    // ones that the program really loads.
    auto File = llvm::object::ObjectFile::createMachOObjectFile((*Program)->getMemBufferRef());
    if (!File) {
      llvm::errs() << llvm::toString(File.takeError()) << "\n";
      IsStatic = false;
    } else {
      for (const auto &Command : (*File)->load_commands()) {
        if (Command.C.cmd != llvm::MachO::LC_LOAD_DYLIB)
          continue;
        const auto Dylib = (*File)->getDylibIDLoadCommand(Command);
        const llvm::StringRef Name(Command.Ptr + Dylib.dylib.name);
        if (!Name.contains("libSystem")) {
          llvm::errs() << "the program loads " << Name << "\n";
          IsStatic = false;
        }
      }
    }
  } else if (Program) {
    for (const char *Name : {"libc++.so", "libstdc++", "libgcc_s", "libunwind.so",
                             "c++.dll", "msvcp140"})
      if ((*Program)->getBuffer().contains_insensitive(Name)) {
        llvm::errs() << "the program mentions " << Name << "\n";
        IsStatic = false;
      }
  }
  check(IsStatic, "the program needs no C++ library where it runs");
  llvm::sys::fs::remove_directories(Dir);
}

// ---------------------------------------------------------------------------
int main(int argc, char **argv) {
  if (argc > 1 && std::string(argv[1]) == "clangd")
    return clang::clangd::clangdMain(argc - 1, argv + 1);
  if (argc != 2) {
    llvm::errs() << "usage: " << argv[0] << " <clang-resource-dir>\n";
    return 2;
  }
  std::string ResourceDir = argv[1];

  llvm::InitializeAllTargetInfos();
  llvm::InitializeAllTargets();
  llvm::InitializeAllTargetMCs();
  llvm::InitializeAllAsmPrinters();
  llvm::InitializeAllAsmParsers();

  llvm::outs() << "LLVM " << LLVM_VERSION_STRING << ", host triple "
               << llvm::sys::getDefaultTargetTriple() << ", targets:";
  for (const llvm::Target &T : llvm::TargetRegistry::targets())
    llvm::outs() << " " << T.getName();
  llvm::outs() << "\n";

  testCompression();
  testLibXml2();
  testClangAndLLVM(ResourceDir);
  testLibclang(ResourceDir);
  testLld(ResourceDir);
  testRuntimes(ResourceDir, argv[0]);

  llvm::outs() << (Failures ? "\nSMOKE TEST FAILED (" + std::to_string(Failures) +
                                  " failures)\n"
                            : std::string("\nALL CHECKS PASSED\n"));
  return Failures ? 1 : 0;
}
