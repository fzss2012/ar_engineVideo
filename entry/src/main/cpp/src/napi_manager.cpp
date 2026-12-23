/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

#include "napi_manager.h"

#include "capture/capture_app.h"
#include "utils/log.h"

#include <cstdint>
#include <string>

NapiManager NapiManager::manager_;

void NapiManager::OnSurfaceCreatedCB(OH_NativeXComponent *component, void *window)
{
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    uint64_t idSize = OH_XCOMPONENT_ID_LEN_MAX + 1;
    if (OH_NativeXComponent_GetXComponentId(component, idStr, &idSize) != OH_NATIVEXCOMPONENT_RESULT_SUCCESS) {
        return;
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id, component);
    if (app != nullptr) {
        app->OnSurfaceCreated(component, window);
    }
}

void NapiManager::OnSurfaceChangedCB(OH_NativeXComponent *component, void *window)
{
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    uint64_t idSize = OH_XCOMPONENT_ID_LEN_MAX + 1;
    if (OH_NativeXComponent_GetXComponentId(component, idStr, &idSize) != OH_NATIVEXCOMPONENT_RESULT_SUCCESS) {
        return;
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id, component);
    if (app != nullptr) {
        app->OnSurfaceChanged(component, window);
    }
}

void NapiManager::OnSurfaceDestroyedCB(OH_NativeXComponent *component, void *window)
{
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    uint64_t idSize = OH_XCOMPONENT_ID_LEN_MAX + 1;
    if (OH_NativeXComponent_GetXComponentId(component, idStr, &idSize) != OH_NATIVEXCOMPONENT_RESULT_SUCCESS) {
        return;
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id, component);
    if (app != nullptr) {
        app->OnSurfaceDestroyed(component, window);
    }
    NapiManager::GetInstance()->Release(id, component);
}

void NapiManager::DispatchTouchEventCB(OH_NativeXComponent *component, void *window)
{
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    uint64_t idSize = OH_XCOMPONENT_ID_LEN_MAX + 1;
    if (OH_NativeXComponent_GetXComponentId(component, idStr, &idSize) != OH_NATIVEXCOMPONENT_RESULT_SUCCESS) {
        return;
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id, component);
    if (app != nullptr) {
        app->DispatchTouchEvent(component, window);
    }
}

void NapiManager::DispatchMouseEventCB(OH_NativeXComponent *component, void *window)
{
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    uint64_t idSize = OH_XCOMPONENT_ID_LEN_MAX + 1;
    if (OH_NativeXComponent_GetXComponentId(component, idStr, &idSize) != OH_NATIVEXCOMPONENT_RESULT_SUCCESS) {
        return;
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id, component);
    if (app != nullptr) {
        app->DispatchMouseEvent(component, window);
    }
}

NapiManager::NapiManager()
{
    callback_.OnSurfaceCreated = NapiManager::OnSurfaceCreatedCB;
    callback_.OnSurfaceChanged = NapiManager::OnSurfaceChangedCB;
    callback_.OnSurfaceDestroyed = NapiManager::OnSurfaceDestroyedCB;
    callback_.DispatchTouchEvent = NapiManager::DispatchTouchEventCB;
    mouseEventcallback_.DispatchMouseEvent = NapiManager::DispatchMouseEventCB;
}

bool NapiManager::Export(napi_env env, napi_value exports)
{
    napi_value exportInstance = nullptr;
    OH_NativeXComponent *nativeXComponent = nullptr;
    napi_status status = napi_get_named_property(env, exports, OH_NATIVE_XCOMPONENT_OBJ, &exportInstance);
    if (status != napi_ok) {
        LOGE("NapiManager::Export: XComponent object missing");
        return false;
    }
    status = napi_unwrap(env, exportInstance, reinterpret_cast<void **>(&nativeXComponent));
    if (status != napi_ok || nativeXComponent == nullptr) {
        LOGE("NapiManager::Export: unwrap failed");
        return false;
    }
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    uint64_t idSize = OH_XCOMPONENT_ID_LEN_MAX + 1;
    if (OH_NativeXComponent_GetXComponentId(nativeXComponent, idStr, &idSize) != OH_NATIVEXCOMPONENT_RESULT_SUCCESS) {
        LOGE("NapiManager::Export: id unavailable");
        return false;
    }
    std::string id(idStr);
    SetNativeXComponent(id, nativeXComponent);
    return true;
}

void NapiManager::SetNativeXComponent(std::string &id, OH_NativeXComponent *nativeXComponent)
{
    if (nativeXComponent == nullptr) {
        return;
    }
    std::shared_ptr<AppNapi> retired;
    {
        std::lock_guard<std::mutex> lock(appsMutex_);
        auto it = nativeXComponentMap_.find(id);
        if (it != nativeXComponentMap_.end() && it->second == nativeXComponent) {
            return;
        }
        nativeXComponentMap_[id] = nativeXComponent;
        auto &slot = appNapiMap_[id];
        retired = std::move(slot);
        slot = std::make_shared<ARCapture::CaptureApp>(id);
    }
    OH_NativeXComponent_RegisterCallback(nativeXComponent, &callback_);
    OH_NativeXComponent_RegisterMouseEventCallback(nativeXComponent, &mouseEventcallback_);
}

std::shared_ptr<AppNapi> NapiManager::GetApp(const std::string &id, OH_NativeXComponent *component)
{
    std::lock_guard<std::mutex> lock(appsMutex_);
    const auto active = nativeXComponentMap_.find(id);
    if (component && (active == nativeXComponentMap_.end() || active->second != component)) {
        return nullptr; // The page has already reused this id for a new component.
    }
    auto it = appNapiMap_.find(id);
    return it == appNapiMap_.end() ? nullptr : it->second;
}

void NapiManager::Release(const std::string &id, OH_NativeXComponent *component)
{
    std::shared_ptr<AppNapi> retired;
    {
        std::lock_guard<std::mutex> lock(appsMutex_);
        const auto active = nativeXComponentMap_.find(id);
        if (active == nativeXComponentMap_.end() || active->second != component) {
            return;
        }
        retired = std::move(appNapiMap_.at(id));
        appNapiMap_.erase(id);
        nativeXComponentMap_.erase(active);
    }
    // CaptureApp shutdown may join the writer thread. Keep it outside the registry lock.
}

napi_value NapiManager::NapiOnPageAppear(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);

    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);

    AppNapi::ConfigParams params{};
    if (argc >= 2 && args[1] != nullptr) {
        napi_typedarray_type type;
        void *data = nullptr;
        size_t length = 0;
        // N-API returns the element count and the start of the view, including its byte offset.
        if (napi_get_typedarray_info(env, args[1], &type, &length, &data, nullptr, nullptr) == napi_ok &&
            type == napi_int32_array && data != nullptr) {
            const auto *values = static_cast<const int32_t *>(data);
            for (size_t i = 0; i + 1 < length; i += 2) {
                if (values[i] == AppNapi::ROTATION) {
                    params.rotation = values[i + 1];
                }
            }
        }
    }

    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->OnStart(params);
    }
    return nullptr;
}

napi_value NapiManager::NapiOnPageShow(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->OnResume();
    }
    return nullptr;
}

napi_value NapiManager::NapiOnPageHide(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->OnPause();
    }
    return nullptr;
}

napi_value NapiManager::NapiOnPageUpdate(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app == nullptr) {
        return nullptr;
    }
    app->OnUpdate();
    napi_value result = nullptr;
    napi_create_int32(env, app->GetTrackingState(), &result);
    return result;
}

napi_value NapiManager::NapiOnPageDisappear(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->OnStop();
    }
    return nullptr;
}

napi_value NapiManager::NapiStartCapture(napi_env env, napi_callback_info info)
{
    size_t argc = 4;
    napi_value args[4] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);

    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    char baseDir[1024] = {};
    size_t baseDirSize = 0;
    napi_get_value_string_utf8(env, args[1], baseDir, sizeof(baseDir), &baseDirSize);
    char objectName[256] = {};
    size_t objectNameSize = 0;
    napi_get_value_string_utf8(env, args[2], objectName, sizeof(objectName), &objectNameSize);
    char modeName[32] = {};
    size_t modeNameSize = 0;
    if (argc >= 4 && args[3] != nullptr) {
        napi_valuetype modeType = napi_undefined;
        napi_typeof(env, args[3], &modeType);
        if (modeType == napi_string) {
            napi_get_value_string_utf8(env, args[3], modeName, sizeof(modeName), &modeNameSize);
        }
    }

    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool started =
        app != nullptr && app->StartCaptureWithMode(std::string(baseDir), std::string(objectName), std::string(modeName));
    napi_value result = nullptr;
    napi_get_boolean(env, started, &result);
    return result;
}

napi_value NapiManager::NapiBeginDrain(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {};
    char id[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t size = 0;
    if (napi_get_cb_info(env, info, &argc, args, nullptr, nullptr) == napi_ok && argc == 1 &&
        napi_get_value_string_utf8(env, args[0], id, sizeof(id), &size) == napi_ok) {
        if (auto app = GetInstance()->GetApp(id)) {
            app->BeginDrain();
        }
    }
    return nullptr;
}

napi_value NapiManager::NapiStopCapture(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const std::string path = app != nullptr ? app->StopCapture() : "";
    napi_value result = nullptr;
    napi_create_string_utf8(env, path.c_str(), path.length(), &result);
    return result;
}

napi_value NapiManager::NapiGetStatus(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const std::string status = app != nullptr ? app->GetStatus() : "{}";
    napi_value result = nullptr;
    napi_create_string_utf8(env, status.c_str(), status.length(), &result);
    return result;
}

napi_value NapiManager::NapiSetDeviceInfo(napi_env env, napi_callback_info info)
{
    size_t argc = 3;
    napi_value args[3] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    char model[256] = {};
    size_t modelSize = 0;
    napi_get_value_string_utf8(env, args[1], model, sizeof(model), &modelSize);
    char osVersion[256] = {};
    size_t osVersionSize = 0;
    napi_get_value_string_utf8(env, args[2], osVersion, sizeof(osVersion), &osVersionSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->SetDeviceInfo(std::string(model), std::string(osVersion));
    }
    return nullptr;
}

napi_value NapiManager::NapiSetCaptureMode(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    char modeName[32] = {};
    size_t modeNameSize = 0;
    napi_get_value_string_utf8(env, args[1], modeName, sizeof(modeName), &modeNameSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->SetCaptureMode(std::string(modeName));
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiLockAnchor(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    bool assume45cm = false;
    if (argc > 1) {
        napi_get_value_bool(env, args[1], &assume45cm);
    }
    const bool ok = app != nullptr && app->LockAnchor(assume45cm);
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiBeginDetailPhase(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->BeginDetailPhase();
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiLockDetailAnchor(napi_env env, napi_callback_info info)
{
    size_t argc = 1;
    napi_value args[1] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->LockDetailAnchor();
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiSetImageRotation(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    int32_t deg = 0;
    if (argc >= 2 && args[1] != nullptr) {
        napi_get_value_int32(env, args[1], &deg);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->SetImageRotation(deg);
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiSetPoseRotation(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    int32_t deg = 0;
    if (argc >= 2 && args[1] != nullptr) {
        napi_get_value_int32(env, args[1], &deg);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->SetPoseRotation(deg);
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiSetDepthEnabled(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    bool enabled = false;
    if (argc >= 2 && args[1] != nullptr) {
        napi_get_value_bool(env, args[1], &enabled);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->SetDepthEnabled(enabled);
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiSetImuStart(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    int64_t imuStartNs = 0;
    if (argc >= 2 && args[1] != nullptr) {
        napi_get_value_int64(env, args[1], &imuStartNs);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->SetImuStart(imuStartNs);
    }
    return nullptr;
}

napi_value NapiManager::NapiPushImuSample(napi_env env, napi_callback_info info)
{
    size_t argc = 5;
    napi_value args[5] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    int64_t timestampNs = 0;
    double gx = 0.0;
    double gy = 0.0;
    double gz = 0.0;
    if (argc >= 5) {
        napi_get_value_int64(env, args[1], &timestampNs);
        napi_get_value_double(env, args[2], &gx);
        napi_get_value_double(env, args[3], &gy);
        napi_get_value_double(env, args[4], &gz);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    if (app != nullptr) {
        app->PushImuSample(timestampNs, static_cast<float>(gx), static_cast<float>(gy), static_cast<float>(gz));
    }
    return nullptr;
}

napi_value NapiManager::NapiSetImuGate(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    double limitRadS = 0.0;
    if (argc >= 2 && args[1] != nullptr) {
        napi_get_value_double(env, args[1], &limitRadS);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->SetImuGate(static_cast<float>(limitRadS));
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}

napi_value NapiManager::NapiSetRoiSharpnessGate(napi_env env, napi_callback_info info)
{
    size_t argc = 2;
    napi_value args[2] = {nullptr};
    napi_get_cb_info(env, info, &argc, args, nullptr, nullptr);
    char idStr[OH_XCOMPONENT_ID_LEN_MAX + 1] = {};
    size_t idSize = 0;
    napi_get_value_string_utf8(env, args[0], idStr, OH_XCOMPONENT_ID_LEN_MAX + 1, &idSize);
    bool enabled = false;
    if (argc >= 2 && args[1] != nullptr) {
        napi_get_value_bool(env, args[1], &enabled);
    }
    std::string id(idStr);
    auto app = NapiManager::GetInstance()->GetApp(id);
    const bool ok = app != nullptr && app->SetRoiSharpnessGate(enabled);
    napi_value result = nullptr;
    napi_get_boolean(env, ok, &result);
    return result;
}
