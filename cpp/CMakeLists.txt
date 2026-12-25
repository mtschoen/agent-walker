cmake_minimum_required(VERSION 3.20)
# --version string is authoritative in cpp/common.hpp (walker::VERSION);
# keep this in sync for packaging metadata.
project(walker VERSION 0.6.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

include(FetchContent)

# simdjson — built from source via FetchContent. The on-demand API
# eliminates per-line allocation that nlohmann/json incurred.
set(SIMDJSON_DEVELOPER_MODE OFF CACHE BOOL "" FORCE)
FetchContent_Declare(
    simdjson
    GIT_REPOSITORY https://github.com/simdjson/simdjson.git
    GIT_TAG v4.6.4
    GIT_SHALLOW TRUE
)
FetchContent_MakeAvailable(simdjson)

# libzstd - built from source via FetchContent, static, exactly like simdjson
# above. zstd's CMake lives in a subdirectory of the repo, hence SOURCE_SUBDIR.
# Programs, shared library, tests, and legacy format support are all off: the
# walker needs only the decompression entry points.
set(ZSTD_BUILD_PROGRAMS OFF CACHE BOOL "" FORCE)
set(ZSTD_BUILD_SHARED OFF CACHE BOOL "" FORCE)
set(ZSTD_BUILD_STATIC ON CACHE BOOL "" FORCE)
set(ZSTD_BUILD_TESTS OFF CACHE BOOL "" FORCE)
set(ZSTD_LEGACY_SUPPORT OFF CACHE BOOL "" FORCE)
FetchContent_Declare(
    zstd
    GIT_REPOSITORY https://github.com/facebook/zstd.git
    GIT_TAG v1.5.7
    GIT_SHALLOW TRUE
    SOURCE_SUBDIR build/cmake
)
FetchContent_MakeAvailable(zstd)

add_executable(walker main.cpp beacons.cpp events.cpp pace_hourly.cpp search.cpp)
target_link_libraries(walker PRIVATE simdjson::simdjson libzstd_static)

if(MSVC)
    target_compile_options(walker PRIVATE /W3 $<$<CONFIG:Release>:/O2>)
    # /GL + /LTCG = whole-program optimization (MSVC's LTO). clang-cl ignores
    # /GL, so its Release build has no link-time optimization.
    if(CMAKE_CXX_COMPILER_ID STREQUAL "MSVC")
        target_compile_options(walker PRIVATE $<$<CONFIG:Release>:/GL>)
        target_link_options(walker PRIVATE $<$<CONFIG:Release>:/LTCG>)
    endif()
    # Lock standard ECMAScript non-multiline ^/$ behavior on MSVC STL (LWG-2503).
    target_compile_definitions(walker PRIVATE _REGEX_LEGACY_MULTILINE_MODE=0)
    # UTF-8 activeCodePage manifest: argv and narrow path APIs arrive UTF-8
    # (rust/go/zig get this for free via wide-char argv APIs).
    target_sources(walker PRIVATE walker.manifest)
else()
    # -flto matches the MSVC /GL+/LTCG whole-program path: the GCC/Clang Release
    # binary (Linux CI + the shipped install.sh build) was previously -O3 only,
    # with no cross-TU inlining. -flto must be on both compile and link.
    # Portable (not a -march=native CPU-specific flag), so the install artifact
    # still runs anywhere.
    target_compile_options(walker PRIVATE $<$<CONFIG:Release>:-O3 -flto>)
    target_link_options(walker PRIVATE $<$<CONFIG:Release>:-flto>)
endif()

# Clang source-based coverage. Applied to the walker target only so vendored
# simdjson (build/_deps) stays uninstrumented; system/STL headers that leak
# coverage mapping are filtered out of the report via -ignore-filename-regex
# in shared/coverage.py. Configure a dedicated build dir with
# -DWALKER_COVERAGE=ON (Clang required) — never mix with the Release build.
option(WALKER_COVERAGE "Build walker with Clang source-based coverage instrumentation" OFF)
if(WALKER_COVERAGE)
    target_compile_options(walker PRIVATE -fprofile-instr-generate -fcoverage-mapping -O0 -g)
    target_link_options(walker PRIVATE -fprofile-instr-generate -fcoverage-mapping)
endif()

# Native unit tests (error arms the conformance harness cannot reach
# portably). The test TU #includes the production .cpp files to call their
# internal-linkage functions, so it must NOT be linked against them.
option(WALKER_BUILD_TESTS "Build the native unit-test binary" OFF)
if(WALKER_BUILD_TESTS)
    add_executable(walker_unit_tests tests/unit_tests.cpp)
    target_link_libraries(walker_unit_tests PRIVATE simdjson::simdjson libzstd_static)
    if(MSVC)
        target_compile_definitions(walker_unit_tests PRIVATE _REGEX_LEGACY_MULTILINE_MODE=0)
    endif()
    if(WALKER_COVERAGE)
        target_compile_options(walker_unit_tests PRIVATE -fprofile-instr-generate -fcoverage-mapping -O0 -g)
        target_link_options(walker_unit_tests PRIVATE -fprofile-instr-generate -fcoverage-mapping)
    endif()
endif()
