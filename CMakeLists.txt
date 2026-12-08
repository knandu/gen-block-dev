cmake_minimum_required(VERSION 3.20)
project(genblock VERSION 0.1.0 LANGUAGES CXX)

if(NOT CMAKE_SYSTEM_NAME STREQUAL "Linux")
    message(FATAL_ERROR "genblock requires Linux; on Windows build inside WSL.")
endif()

option(GENBLOCK_WITH_UBLK "Build the libublksrv adapter" ON)
option(GENBLOCK_PRIVILEGED_TESTS "Enable destructive tests on a newly created ublk device" OFF)
option(GENBLOCK_WITH_EXT2FS "Build experimental offline ext4 materialization when libext2fs is available" ON)

set(CMAKE_CXX_STANDARD 20)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)
add_compile_definitions(_FILE_OFFSET_BITS=64 _GNU_SOURCE)
add_compile_options(-Wall -Wextra -Wpedantic -Wconversion -Wshadow)

add_library(genblock_engine src/engine.cpp src/request.cpp src/volume.cpp)
target_include_directories(genblock_engine PUBLIC include)
add_executable(genblock src/main.cpp)
target_link_libraries(genblock PRIVATE genblock_engine)
if(GENBLOCK_WITH_UBLK)
    find_package(PkgConfig REQUIRED)
    pkg_check_modules(UBLKSRV REQUIRED ublksrv>=1.9)
    pkg_check_modules(URING REQUIRED IMPORTED_TARGET liburing>=2.2)
    # libublksrv 1.9's .pc file declares these directories but omits -I/-L.
    find_path(UBLKSRV_INCLUDE_DIR ublksrv.h
        HINTS ${UBLKSRV_INCLUDEDIR} ${UBLKSRV_INCLUDE_DIRS} REQUIRED)
    find_library(UBLKSRV_LIBRARY ublksrv
        HINTS ${UBLKSRV_LIBDIR} ${UBLKSRV_LIBRARY_DIRS} REQUIRED)
    find_package(Threads REQUIRED)
    target_sources(genblock PRIVATE src/ublk.cpp)
    target_include_directories(genblock SYSTEM PRIVATE ${UBLKSRV_INCLUDE_DIR})
    target_link_libraries(genblock PRIVATE ${UBLKSRV_LIBRARY} PkgConfig::URING Threads::Threads)
    target_compile_definitions(genblock PRIVATE GENBLOCK_WITH_UBLK=1)
endif()

if(GENBLOCK_WITH_EXT2FS)
    find_package(PkgConfig QUIET)
    if(PkgConfig_FOUND)
        pkg_check_modules(EXT2FS QUIET ext2fs)
    endif()
    find_path(EXT2FS_INCLUDE_DIR ext2fs/ext2fs.h HINTS ${EXT2FS_INCLUDE_DIRS})
    find_library(EXT2FS_LIBRARY ext2fs HINTS ${EXT2FS_LIBRARY_DIRS})
    find_library(COM_ERR_LIBRARY com_err)
    if(EXT2FS_INCLUDE_DIR AND EXT2FS_LIBRARY AND COM_ERR_LIBRARY)
        add_executable(procedural-ext4-materialize tools/ext4_materialize.cpp)
        target_include_directories(procedural-ext4-materialize SYSTEM PRIVATE ${EXT2FS_INCLUDE_DIR})
        target_link_libraries(procedural-ext4-materialize PRIVATE genblock_engine ${EXT2FS_LIBRARY} ${COM_ERR_LIBRARY})
        if(GENBLOCK_WITH_UBLK)
            target_include_directories(procedural-ext4-materialize SYSTEM PRIVATE ${UBLKSRV_INCLUDE_DIR})
            target_link_libraries(procedural-ext4-materialize PRIVATE ${UBLKSRV_LIBRARY} PkgConfig::URING)
            target_compile_definitions(procedural-ext4-materialize PRIVATE GENBLOCK_WITH_UBLK=1)
        endif()
        install(TARGETS procedural-ext4-materialize RUNTIME DESTINATION bin)
    else()
        message(STATUS "Offline ext4 materialization disabled: install libext2fs development headers/libraries")
    endif()
endif()

include(CTest)
if(BUILD_TESTING)
    add_executable(engine_tests tests/engine_tests.cpp)
    target_link_libraries(engine_tests PRIVATE genblock_engine)
    add_executable(volume_crash_driver tests/volume_crash_driver.cpp)
    target_link_libraries(volume_crash_driver PRIVATE genblock_engine)
    add_test(NAME engine COMMAND engine_tests)
    find_package(Python3 COMPONENTS Interpreter REQUIRED)
    add_test(NAME cli COMMAND ${Python3_EXECUTABLE} ${CMAKE_CURRENT_SOURCE_DIR}/tests/cli_test.py
        $<TARGET_FILE:genblock> $<TARGET_FILE:volume_crash_driver>)
    add_test(NAME capacity_harness COMMAND ${Python3_EXECUTABLE}
        ${CMAKE_CURRENT_SOURCE_DIR}/tests/ext4_capacity_test.py)
    add_test(NAME preallocate_file COMMAND ${Python3_EXECUTABLE}
        ${CMAKE_CURRENT_SOURCE_DIR}/tests/preallocate_file_test.py)
    if(TARGET procedural-ext4-materialize)
        add_test(NAME ext4_offline_images COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/ext4_offline_test.py $<TARGET_FILE:procedural-ext4-materialize>
            $<TARGET_FILE:genblock>)
        set_tests_properties(ext4_offline_images PROPERTIES SKIP_RETURN_CODE 77 TIMEOUT 180)
    endif()
    if(GENBLOCK_PRIVILEGED_TESTS)
        if(NOT GENBLOCK_WITH_UBLK)
            message(FATAL_ERROR "Privileged tests require GENBLOCK_WITH_UBLK=ON")
        endif()
        add_test(NAME ublk_integration COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/integration.py $<TARGET_FILE:genblock>)
        set_tests_properties(ublk_integration PROPERTIES SKIP_RETURN_CODE 77 LABELS privileged TIMEOUT 180)
        add_test(NAME ublk_directory_integration COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/integration.py $<TARGET_FILE:genblock> --directory)
        set_tests_properties(ublk_directory_integration PROPERTIES SKIP_RETURN_CODE 77 LABELS privileged TIMEOUT 180)
        add_executable(recovery_test_driver src/main.cpp src/ublk.cpp)
        target_include_directories(recovery_test_driver SYSTEM PRIVATE ${UBLKSRV_INCLUDE_DIR})
        target_link_libraries(recovery_test_driver PRIVATE genblock_engine
            ${UBLKSRV_LIBRARY} PkgConfig::URING Threads::Threads)
        target_compile_definitions(recovery_test_driver PRIVATE
            GENBLOCK_WITH_UBLK=1 GENBLOCK_RECOVERY_TEST_HOOKS=1)
        add_executable(ublk_probe tests/ublk_probe.cpp)
        target_include_directories(ublk_probe SYSTEM PRIVATE ${UBLKSRV_INCLUDE_DIR})
        target_link_libraries(ublk_probe PRIVATE ${UBLKSRV_LIBRARY} PkgConfig::URING)
        add_test(NAME ublk_recovery COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/recovery.py $<TARGET_FILE:genblock>
            $<TARGET_FILE:recovery_test_driver> $<TARGET_FILE:ublk_probe>)
        set_tests_properties(ublk_recovery PROPERTIES SKIP_RETURN_CODE 77 LABELS privileged TIMEOUT 300)
        add_test(NAME materialization_integration COMMAND ${Python3_EXECUTABLE}
            ${CMAKE_CURRENT_SOURCE_DIR}/tests/ext4_materialization.py
            --run --binary $<TARGET_FILE:genblock>
            --storage ${CMAKE_CURRENT_BINARY_DIR} --smoke)
        set_tests_properties(materialization_integration PROPERTIES
            SKIP_RETURN_CODE 77 LABELS privileged TIMEOUT 180)
        if(TARGET procedural-ext4-materialize)
            add_test(NAME ext4_offline_integration COMMAND ${Python3_EXECUTABLE}
                ${CMAKE_CURRENT_SOURCE_DIR}/tests/ext4_offline_integration.py
                --run --binary $<TARGET_FILE:genblock>
                --materializer $<TARGET_FILE:procedural-ext4-materialize>
                --storage ${CMAKE_CURRENT_BINARY_DIR} --negative-tests)
            set_tests_properties(ext4_offline_integration PROPERTIES
                SKIP_RETURN_CODE 77 LABELS privileged TIMEOUT 180)
            foreach(RECIPE_CASE written zero-tail)
                set(RECIPE_GEOMETRY normal)
                if(RECIPE_CASE STREQUAL "zero-tail")
                    set(RECIPE_GEOMETRY bigalloc)
                endif()
                add_test(NAME recipe_${RECIPE_CASE}_integration COMMAND ${Python3_EXECUTABLE}
                    ${CMAKE_CURRENT_SOURCE_DIR}/tests/ext4_offline_integration.py
                    --run --binary $<TARGET_FILE:genblock>
                    --materializer $<TARGET_FILE:procedural-ext4-materialize>
                    --storage ${CMAKE_CURRENT_BINARY_DIR}
                    --capacity-bytes 67108864 --file-bytes 8388608
                    --geometry ${RECIPE_GEOMETRY} --recipe-case ${RECIPE_CASE})
                set_tests_properties(recipe_${RECIPE_CASE}_integration PROPERTIES
                    SKIP_RETURN_CODE 77 LABELS privileged TIMEOUT 180)
            endforeach()
        endif()
    endif()
endif()

install(TARGETS genblock RUNTIME DESTINATION bin)
