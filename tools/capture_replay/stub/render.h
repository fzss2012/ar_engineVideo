// Only the renderer is replaced. The capture and writer threads are real.
#pragma once
#define AR_CAPTURE_RENDER_MANAGER_H
namespace ARCapture {
class CaptureRenderManager {
public:
    bool IsInitialized() const { return ready_; }
    void Initialize(void *, void *) { ready_ = true; }
    void Release() { ready_ = false; }
    void Draw(void *, void *, int, int) {}
private:
    bool ready_ = false;
};
}
