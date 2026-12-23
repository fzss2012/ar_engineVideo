/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#include "capture_render_manager.h"

#include "utils/log.h"

namespace ARCapture {

void CaptureRenderManager::Initialize(void *window, AREngine_ARSession *session)
{
    if (initialized_ || window == nullptr || session == nullptr) {
        return;
    }
    if (!context_.Init()) {
        LOGE("CaptureRenderManager: failed to initialize EGL context");
        return;
    }
    if (!surface_.Create(window)) {
        LOGE("CaptureRenderManager: failed to create EGL surface");
        context_.Release();
        return;
    }
    if (!context_.MakeCurrent(&surface_)) {
        LOGE("CaptureRenderManager: failed to make EGL context current");
        surface_.Release();
        context_.Release();
        return;
    }
    background_.InitializeBackGroundGlContent();
    CHECK(HMS_AREngine_ARSession_SetCameraGLTexture(session, background_.GetTextureId()));
    initialized_ = true;
    LOGI("CaptureRenderManager initialized, preview texture=%{public}u", background_.GetTextureId());
}

void CaptureRenderManager::Release()
{
    if (!initialized_) {
        return;
    }
    context_.ReleaseCurrent();
    surface_.Release();
    context_.Release();
    initialized_ = false;
}

void CaptureRenderManager::Draw(AREngine_ARSession *session, AREngine_ARFrame *frame, int32_t width, int32_t height)
{
    if (!initialized_ || session == nullptr || frame == nullptr || width <= 0 || height <= 0) {
        return;
    }
    glViewport(0, 0, width, height);
    glClearColor(0.0f, 0.0f, 0.0f, 1.0f);
    glClear(GL_COLOR_BUFFER_BIT | GL_DEPTH_BUFFER_BIT);
    background_.Draw(session, frame);
    context_.SwapBuffers(&surface_);
}

} // namespace ARCapture
