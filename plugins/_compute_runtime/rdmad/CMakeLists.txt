cmake_minimum_required(VERSION 3.16)
project(bobi-rdmad VERSION 0.2.0 LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
if(NOT CMAKE_BUILD_TYPE)
  set(CMAKE_BUILD_TYPE Release)
endif()

add_executable(bobi-rdmad src/main.cpp src/engine.cpp src/bundle.cpp src/bundle_ops.cpp)
target_compile_definitions(bobi-rdmad PRIVATE BOBI_RDMAD_VERSION="${PROJECT_VERSION}")
target_compile_options(bobi-rdmad PRIVATE -Wall -Wextra)

# MXL as installed (image: /usr/local; MXL builder stage: /opt/mxl-install, pass CMAKE_PREFIX_PATH).
# The installed package config exports mxl::mxl and mxl::mxl-fabrics, the latter linking
# PkgConfig::libfabric: that imported target must exist before the config is loaded.
find_package(PkgConfig QUIET)
if(PkgConfig_FOUND)
  pkg_check_modules(libfabric QUIET IMPORTED_TARGET libfabric)
endif()
if(TARGET PkgConfig::libfabric)
  find_package(mxl CONFIG QUIET)
endif()

if(TARGET mxl::mxl AND TARGET mxl::mxl-fabrics)
  message(STATUS "bobi-rdmad: using mxl::mxl / mxl::mxl-fabrics from ${mxl_DIR}")
  target_link_libraries(bobi-rdmad PRIVATE mxl::mxl-fabrics mxl::mxl)
else()
  find_path(MXL_INCLUDE_DIR mxl/fabrics.h HINTS /usr/local/include ${MXL_ROOT}/include REQUIRED)
  find_library(MXL_LIB mxl HINTS /usr/local/lib ${MXL_ROOT}/lib REQUIRED)
  find_library(MXL_FABRICS_LIB mxl-fabrics HINTS /usr/local/lib ${MXL_ROOT}/lib REQUIRED)
  message(STATUS "bobi-rdmad: using ${MXL_FABRICS_LIB} ${MXL_LIB} (no CMake package)")
  target_include_directories(bobi-rdmad PRIVATE ${MXL_INCLUDE_DIR})
  target_link_libraries(bobi-rdmad PRIVATE ${MXL_FABRICS_LIB} ${MXL_LIB})
  # libmxl-fabrics pulls libfabric; let the linker find it next to MXL when not on the default path.
  get_filename_component(_mxl_libdir ${MXL_LIB} DIRECTORY)
  target_link_options(bobi-rdmad PRIVATE "-Wl,-rpath-link,${_mxl_libdir}")
endif()

find_package(Threads REQUIRED)
target_link_libraries(bobi-rdmad PRIVATE Threads::Threads)

install(TARGETS bobi-rdmad RUNTIME DESTINATION bin)
