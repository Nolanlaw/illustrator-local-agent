cmake_minimum_required(VERSION 3.24)
project(IllustratorLocalAgent VERSION 1.0.0 LANGUAGES CXX)

include(CTest)
option(ILLUSTRATOR_BUILD_AIP "Build the Windows Illustrator plugin with the user-supplied SDK" ON)
if(BUILD_TESTING)
    add_executable(bridge_protocol_test tests/BridgeProtocolTest.cpp)
    target_include_directories(bridge_protocol_test PRIVATE include)
    target_compile_features(bridge_protocol_test PRIVATE cxx_std_20)
    add_test(NAME bridge_protocol COMMAND bridge_protocol_test)
endif()
if(NOT ILLUSTRATOR_BUILD_AIP)
    return()
endif()
if(NOT WIN32 OR NOT MSVC OR NOT CMAKE_SIZEOF_VOID_P EQUAL 8)
    message(FATAL_ERROR "The Illustrator 30.x AIP requires a Windows x64 MSVC toolchain.")
endif()
enable_language(RC)

set(ILLUSTRATOR_SDK_ROOT "" CACHE PATH "Directory of the user's Illustrator 30.x SDK")
set(ILLUSTRATOR_PIPL_PYTHON "" CACHE FILEPATH "Interpreter supported by the SDK's create_pipl.py")
set(ILLUSTRATOR_VERIFIED_HOST "" CACHE STRING "Exact Illustrator.exe file version for the verified commands")
set(ILLUSTRATOR_EVIDENCE_ID "read-only" CACHE STRING "Identifier of the operator's host acceptance record")
set(ILLUSTRATOR_VERIFIED_COMMANDS "" CACHE STRING "Semicolon-separated commands verified in that record")

find_path(AI_HEADERS AIArtStyleParser.h PATHS
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi/illustrator" NO_DEFAULT_PATH REQUIRED)
find_path(PICA_HEADERS SPBasic.h PATHS
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi/pica_sp"
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi/pica"
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi/illustrator" NO_DEFAULT_PATH REQUIRED)
find_file(PIPL_TOOL create_pipl.py PATHS
    "${ILLUSTRATOR_SDK_ROOT}/tools/pipl"
    "${ILLUSTRATOR_SDK_ROOT}/buildtools/tools/pipl" NO_DEFAULT_PATH REQUIRED)
if(NOT ILLUSTRATOR_PIPL_PYTHON)
    find_package(Python3 REQUIRED COMPONENTS Interpreter)
    set(ILLUSTRATOR_PIPL_PYTHON "${Python3_EXECUTABLE}")
endif()
if(NOT ILLUSTRATOR_EVIDENCE_ID MATCHES "^[a-zA-Z0-9_.-]+$")
    message(FATAL_ERROR "Use a portable evidence identifier.")
endif()
string(LENGTH "${ILLUSTRATOR_EVIDENCE_ID}" EVIDENCE_LENGTH)
if(EVIDENCE_LENGTH GREATER 63)
    message(FATAL_ERROR "The evidence identifier must fit in 63 ASCII bytes.")
endif()
set(VERIFIED_MASK 0)
if(ILLUSTRATOR_VERIFIED_COMMANDS)
    if(NOT ILLUSTRATOR_VERIFIED_HOST MATCHES "^30\\.[0-9]+\\.[0-9]+\\.[0-9]+$"
       OR ILLUSTRATOR_EVIDENCE_ID STREQUAL "read-only")
        message(FATAL_ERROR "Verified commands require an exact 30.x host version and acceptance record ID.")
    endif()
    foreach(COMMAND_NAME IN LISTS ILLUSTRATOR_VERIFIED_COMMANDS)
        if(COMMAND_NAME STREQUAL "edit_art_style_layers")
            math(EXPR VERIFIED_MASK "${VERIFIED_MASK} | 4")
        elseif(COMMAND_NAME STREQUAL "reorder_art_style")
            math(EXPR VERIFIED_MASK "${VERIFIED_MASK} | 8")
        elseif(COMMAND_NAME STREQUAL "preserve_unknown_effects")
            math(EXPR VERIFIED_MASK "${VERIFIED_MASK} | 16")
        elseif(COMMAND_NAME STREQUAL "dispatch_action_id")
            math(EXPR VERIFIED_MASK "${VERIFIED_MASK} | 32")
        else()
            message(FATAL_ERROR "Unknown verified command ${COMMAND_NAME}")
        endif()
    endforeach()
endif()
if(ILLUSTRATOR_VERIFIED_HOST AND NOT ILLUSTRATOR_VERIFIED_HOST MATCHES "^30\\.[0-9]+\\.[0-9]+\\.[0-9]+$")
    message(FATAL_ERROR "Use a four-component Illustrator 30.x file version.")
endif()

set(PIPL_FILE "${CMAKE_CURRENT_BINARY_DIR}/IllustratorLocalAgent.pipl")
add_custom_command(OUTPUT "${PIPL_FILE}"
    COMMAND "${ILLUSTRATOR_PIPL_PYTHON}" "${PIPL_TOOL}"
            -input "[{\"name\":\"IllustratorLocalAgent\"}]" -output "${PIPL_FILE}"
    COMMAND "${CMAKE_COMMAND}" -E copy_if_different "${CMAKE_CURRENT_BINARY_DIR}/plugin.pipl" "${PIPL_FILE}"
    WORKING_DIRECTORY "${CMAKE_CURRENT_BINARY_DIR}"
    DEPENDS "${PIPL_TOOL}" VERBATIM)
configure_file(resources/IllustratorLocalAgent.rc.in IllustratorLocalAgent.rc @ONLY)
set_source_files_properties("${CMAKE_CURRENT_BINARY_DIR}/IllustratorLocalAgent.rc"
    PROPERTIES OBJECT_DEPENDS "${PIPL_FILE}")
add_custom_target(illustrator_pipl DEPENDS "${PIPL_FILE}")

add_library(IllustratorLocalAgent MODULE
    src/PluginMain.cpp src/PipeServer.cpp src/AppContextDispatcher.cpp src/ArtStyleCommands.cpp
    "${CMAKE_CURRENT_BINARY_DIR}/IllustratorLocalAgent.rc")
add_dependencies(IllustratorLocalAgent illustrator_pipl)
set_target_properties(IllustratorLocalAgent PROPERTIES PREFIX "" SUFFIX ".aip")
target_include_directories(IllustratorLocalAgent PRIVATE include
    "${AI_HEADERS}" "${PICA_HEADERS}"
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi/ate"
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi/illustrator"
    "${ILLUSTRATOR_SDK_ROOT}/illustratorapi")
target_compile_features(IllustratorLocalAgent PRIVATE cxx_std_20)
target_compile_options(IllustratorLocalAgent PRIVATE $<$<COMPILE_LANGUAGE:CXX>:/W4> $<$<COMPILE_LANGUAGE:CXX>:/EHsc>)
target_compile_definitions(IllustratorLocalAgent PRIVATE WIN_ENV WIN32_LEAN_AND_MEAN NOMINMAX _WIN32_WINNT=0x0A00
    ILA_VERIFIED_MASK=${VERIFIED_MASK} ILA_VERIFIED_HOST="${ILLUSTRATOR_VERIFIED_HOST}"
    ILA_EVIDENCE_ID="${ILLUSTRATOR_EVIDENCE_ID}")
target_link_libraries(IllustratorLocalAgent PRIVATE advapi32 bcrypt version)
