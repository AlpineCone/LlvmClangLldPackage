# Builds clangd as one static library, without the checks of clang-tidy and
# without its programs. LLVM itself can only build it together with everything
# else in clang-tools-extra, which takes far longer.
#
#   LLVM_SRC      checkout of llvm-project with clang-tools-extra
#   LLVM_INSTALL  where LLVM and Clang are installed, for their headers
cmake_minimum_required(VERSION 3.20)
project(clangd_static LANGUAGES CXX)
find_package(Python3 REQUIRED COMPONENTS Interpreter)

set(extra "${LLVM_SRC}/clang-tools-extra")
set(generated "${CMAKE_CURRENT_BINARY_DIR}/generated")

# What clangd can do beyond its core.
set(CLANGD_BUILD_XPC 0)
set(CLANGD_ENABLE_REMOTE 0)
set(ENABLE_GRPC_REFLECTION 0)
set(CLANGD_MALLOC_TRIM 0)
set(CLANGD_TIDY_CHECKS 0)
set(CLANGD_DECISION_FOREST 1)
configure_file("${extra}/clangd/Features.inc.in" "${generated}/Features.inc")
configure_file("${extra}/clang-tidy/clang-tidy-config.h.cmake" "${generated}/clang-tidy-config.h")

# How good a suggestion is.
include("${extra}/clangd/quality/CompletionModel.cmake")
gen_decision_forest("${extra}/clangd/quality/model" CompletionModel clang::clangd::Example)

set(sources "")
foreach(folder IN ITEMS clangd clangd/support clangd/index clangd/index/dex clangd/index/remote/unimplemented
    clangd/refactor clangd/refactor/tweaks clang-tidy clang-tidy/utils include-cleaner/lib)
  file(GLOB files "${extra}/${folder}/*.cpp")
  if(NOT files)
    message(FATAL_ERROR "There are no sources in ${extra}/${folder}. Has LLVM moved them?")
  endif()
  list(APPEND sources ${files})
endforeach()

# On Windows, InitLLVM reads the command line of the process again. For a program
# that contains clangd, that has other words in it, so those that the program
# gives to clangdMain stay.
file(READ "${extra}/clangd/tool/ClangdMain.cpp" main)
set(start "llvm::InitLLVM X(argc, argv);")
string(FIND "${main}" "${start}" place)
if(place EQUAL -1)
  message(FATAL_ERROR "clangdMain does not begin with '${start}' any more. Look at what it does with its arguments on Windows.")
endif()
string(REPLACE "${start}" "int givenCount = argc; char **given = argv; ${start} argc = givenCount; argv = given;" main "${main}")
file(CONFIGURE OUTPUT "${generated}/ClangdMain.cpp" CONTENT "@main@" @ONLY)
set_source_files_properties("${generated}/ClangdMain.cpp" PROPERTIES INCLUDE_DIRECTORIES "${extra}/clangd/tool")

list(APPEND sources "${generated}/ClangdMain.cpp" "${extra}/clangd/tool/Check.cpp")
list(REMOVE_ITEM sources "${extra}/clang-tidy/ClangTidyMain.cpp")

add_library(ClangdStatic STATIC ${sources} "${CMAKE_CURRENT_BINARY_DIR}/CompletionModel.cpp")
set_target_properties(ClangdStatic PROPERTIES CXX_STANDARD 17 CXX_STANDARD_REQUIRED ON CXX_EXTENSIONS OFF)
target_include_directories(ClangdStatic PRIVATE "${generated}" "${CMAKE_CURRENT_BINARY_DIR}" "${extra}/clangd"
  "${extra}/include-cleaner/include" "${extra}/clang-tidy" "${extra}" "${LLVM_INSTALL}/include")
target_compile_definitions(ClangdStatic PRIVATE CLANG_BUILD_STATIC)
# As LLVM itself is built. The warnings are for the people who write clangd.
if(MSVC)
  target_compile_options(ClangdStatic PRIVATE /w /GR- /bigobj /utf-8 /permissive-)
  if(CMAKE_CXX_COMPILER_ID STREQUAL "MSVC")
    target_compile_options(ClangdStatic PRIVATE /Zc:preprocessor /Zc:__cplusplus)
  endif()
  target_compile_definitions(ClangdStatic PRIVATE _CRT_SECURE_NO_WARNINGS _DISABLE_CONSTEXPR_MUTEX_CONSTRUCTOR)
else()
  target_compile_options(ClangdStatic PRIVATE -w -fno-rtti)
endif()
