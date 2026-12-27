cmake_minimum_required(VERSION 3.24)
project(llvm_clang_static_smoke_test LANGUAGES C CXX)

# Consumes the package exactly like a user would:
#   cmake -DCMAKE_PREFIX_PATH=<extracted package dir> ...
find_package(LLVMClangStatic REQUIRED)
message(STATUS "LLVMClangStatic ${LLVMClangStatic_LLVM_VERSION} targets=${LLVMClangStatic_TARGETS}")

add_executable(smoke_test smoke_test.cpp)
target_link_libraries(smoke_test PRIVATE LLVMClangStatic::LLVMClangStatic LLVMClangStatic::clangd)

# LLVM is built without RTTI; match it (required if you subclass LLVM/Clang classes).
if(MSVC)
  target_compile_options(smoke_test PRIVATE /GR-)
else()
  target_compile_options(smoke_test PRIVATE -fno-rtti)
endif()
