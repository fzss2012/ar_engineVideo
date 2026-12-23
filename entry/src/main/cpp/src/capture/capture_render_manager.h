/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#ifndef AR_CAPTURE_RENDER_MANAGER_H
#define AR_CAPTURE_RENDER_MANAGER_H

#include "graphic/RenderContext.h"
#include "graphic/RenderSurface.h"
#include "world/world_background_renderer.h"

#include <GLES2/gl2.h>
#include <ar/ar_engine_core.h>

namespace ARCapture {

class CaptureRenderManager {
public:
    CaptureRenderManager() = default;
    ~CaptureRenderManager() = default;

    void Initialize(void *window, AREngine_ARSession *session);
    void Release();
    void Draw(AREngine_ARSession *session, AREngine_ARFrame *frame, int32_t width, int32_t height);
    GLuint PreviewTextureId() const { return background_.GetTextureId(); }
    bool IsInitialized() const { return initialized_; }

private:
    RenderContext context_;
    RenderSurface surface_;
    ARWorld::WorldBackgroundRenderer background_;
    bool initialized_ = false;
};

} // namespace ARCapture

#endif // AR_CAPTURE_RENDER_MANAGER_H
