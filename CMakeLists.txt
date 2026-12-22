cmake_minimum_required(VERSION 3.25)
project(x360shot LANGUAGES C)

add_library(x360shot OBJECT x360shot.c)
target_compile_options(x360shot PRIVATE -O2 -Wall -Wextra)
target_include_directories(x360shot PRIVATE "${CMAKE_CURRENT_SOURCE_DIR}")

# Safe base address on retail kernel 17559:
# hud.xex ends at 0x91429000, exfat plugin starts at 0x91580000, ximecore.xex starts at 0x91680000.
xsdk_add_plugin(x360shot BASE 0x91480000)
