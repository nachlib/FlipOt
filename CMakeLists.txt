cmake_minimum_required(VERSION 3.15)
project(flipot VERSION 1.2.1 LANGUAGES C RC)

# ── Build settings ──
set(CMAKE_C_STANDARD 11)

# Static link CRT so the .exe has zero runtime dependencies
set(CMAKE_MSVC_RUNTIME_LIBRARY "MultiThreaded$<$<CONFIG:Debug>:Debug>")

# For MinGW: static link libgcc
if(MINGW)
    set(CMAKE_EXE_LINKER_FLAGS "${CMAKE_EXE_LINKER_FLAGS} -static")
endif()

# ── Source files ──
set(SOURCES
    src/flipot.c
    src/flipot.rc
)

# ── Build as Windows GUI application (no console window) ──
add_executable(flipot WIN32 ${SOURCES})

target_include_directories(flipot PRIVATE src)

# ── Link Windows libraries ──
target_link_libraries(flipot PRIVATE
    user32
    shell32
    gdi32
)

# ── Compiler warnings ──
if(MSVC)
    target_compile_options(flipot PRIVATE /W4 /WX /utf-8)
    # Disable specific warnings that are noise for this project
    target_compile_options(flipot PRIVATE /wd4100) # unreferenced formal parameter
elseif(MINGW OR CMAKE_C_COMPILER_ID STREQUAL "GNU")
    target_compile_options(flipot PRIVATE -Wall -Wextra -Werror -municode)
endif()

# ── Install ──
install(TARGETS flipot RUNTIME DESTINATION .)
