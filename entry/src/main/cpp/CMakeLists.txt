#
# Copyright (c) 2026
# Licensed under the Apache License, Version 2.0.
#

cmake_minimum_required(VERSION 3.5.0)

project(arEngineVideoCapture)

set(CMAKE_CXX_STANDARD 17)
set(NATIVE_ROOT_PATH ${CMAKE_CURRENT_SOURCE_DIR})

find_library(arengine-lib libarengine_ndk.z.so)

include_directories(
    ${NATIVE_ROOT_PATH}/src
    ${NATIVE_ROOT_PATH}/src/utils
    ${NATIVE_ROOT_PATH}/src/graphic
    ${NATIVE_ROOT_PATH}/thirdparty/stb
)

add_library(entry SHARED
    ${NATIVE_ROOT_PATH}/src/module.cpp
    ${NATIVE_ROOT_PATH}/src/napi_manager.cpp
    ${NATIVE_ROOT_PATH}/src/global.cpp

    ${NATIVE_ROOT_PATH}/src/graphic/GLUtils.cpp
    ${NATIVE_ROOT_PATH}/src/graphic/RenderAttribute.cpp
    ${NATIVE_ROOT_PATH}/src/graphic/RenderContext.cpp
    ${NATIVE_ROOT_PATH}/src/graphic/RenderSurface.cpp
    ${NATIVE_ROOT_PATH}/src/world/world_background_renderer.cpp

    ${NATIVE_ROOT_PATH}/src/capture/capture_app.cpp
    ${NATIVE_ROOT_PATH}/src/capture/capture_render_manager.cpp
    ${NATIVE_ROOT_PATH}/src/capture/capture_writer.cpp
    ${NATIVE_ROOT_PATH}/src/capture/image_utils.cpp
    ${NATIVE_ROOT_PATH}/src/capture/png_writer.cpp
    ${NATIVE_ROOT_PATH}/src/capture/stb_impl.cpp
)

target_link_libraries(entry PUBLIC
    EGL
    GLESv3
    hilog_ndk.z
    ace_ndk.z
    ace_napi.z
    z
    rawfile.z
    native_buffer
    ${arengine-lib}
)
