/*
 * Copyright (c) 2024-2025 Huawei Device Co., Ltd.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#ifndef APP_NAPI_H_
#define APP_NAPI_H_

#include <ace/xcomponent/native_interface_xcomponent.h>
#include <cstdint>
#include <string>

class AppNapi {
public:
    using ParamType = enum { DEPTH_RENDER_MODE = 0, ROTATION, SEMANTICDENSEMODE };
    using ConfigParams = struct {
        bool depthRenderMode;
        int32_t rotation;
        int32_t semanticDenseMode;
    };

public:
    explicit AppNapi(std::string &id) : id_(id){};
    virtual ~AppNapi() = default;

    // XComponent Callback
    virtual void OnSurfaceCreated(OH_NativeXComponent *component, void *window){};
    virtual void OnSurfaceChanged(OH_NativeXComponent *component, void *window){};
    virtual void OnSurfaceDestroyed(OH_NativeXComponent *component, void *window){};
    virtual void DispatchTouchEvent(OH_NativeXComponent *component, void *window){};
    virtual void DispatchMouseEvent(OH_NativeXComponent *component, void *window){};

    // Lifecycle method on the service side.
    virtual void OnStart(const ConfigParams &params){};
    virtual void OnPause(){};
    virtual void OnResume(){};
    virtual void OnUpdate(){};
    virtual void OnStop(){};
    virtual int32_t GetTrackingState() { return 0; }

    // Capture control (spec v1.2).
    virtual bool StartCapture(const std::string &baseDir, const std::string &objectName)
    {
        (void)baseDir;
        (void)objectName;
        return false;
    }
    // Mode aware start: "object" | "portrait" | "room" | "free".
    virtual bool StartCaptureWithMode(const std::string &baseDir, const std::string &objectName,
                                      const std::string &modeName)
    {
        (void)modeName;
        return StartCapture(baseDir, objectName);
    }
    // Freeze incoming frames before closing ArkTS sensor logs.
    virtual void BeginDrain() {}
    virtual std::string StopCapture() { return ""; }
    virtual std::string GetStatus() { return "{}"; }
    virtual void SetDeviceInfo(const std::string &model, const std::string &osVersion)
    {
        (void)model;
        (void)osVersion;
    }
    virtual bool SetCaptureMode(const std::string &modeName)
    {
        (void)modeName;
        return false;
    }
    // Locks the object anchor from the crosshair ray (object/portrait modes).
    virtual bool LockAnchor(bool = false) { return false; }
    // Contract v1.3: enter the single detail phase of an object capture and
    // (re)request its close-range anchor.
    virtual bool BeginDetailPhase() { return false; }
    virtual bool LockDetailAnchor() { return false; }
    // Orientation probe overrides (spec v1.2 T0): 0/90/180/270 CCW.
    virtual bool SetImageRotation(int32_t deg)
    {
        (void)deg;
        return false;
    }
    virtual bool SetPoseRotation(int32_t deg)
    {
        (void)deg;
        return false;
    }
    // Per-capture depth preference (tri-state on the implementation side:
    // unset = follow the capture mode default).
    virtual bool SetDepthEnabled(bool enabled)
    {
        (void)enabled;
        return false;
    }
    // IMU start timestamp (sensor ns) for the manifest clock alignment fields.
    virtual void SetImuStart(int64_t imuStartNs) { (void)imuStartNs; }
    // Issue P0-2 / P0-3: gyroscope samples forwarded from ArkTS (rad/s, sensor ns)
    // and optional quality gates.
    virtual void PushImuSample(int64_t timestampNs, float gx, float gy, float gz)
    {
        (void)timestampNs;
        (void)gx;
        (void)gy;
        (void)gz;
    }
    virtual bool SetImuGate(float limitRadS)
    {
        (void)limitRadS;
        return false;
    }
    virtual bool SetRoiSharpnessGate(bool enabled)
    {
        (void)enabled;
        return false;
    }

public:
    std::string id_;
};

#endif // APP_NAPI_H_
