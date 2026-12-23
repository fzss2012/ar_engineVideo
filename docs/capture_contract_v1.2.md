# 采集链路 v1.2 实现契约（native ⇄ ArkTS ⇄ validator）

> **适用范围**：本文仅描述**无细节阶段**的采集包（`gsplat_arengine_capture_v1.2`）。含细节补拍的采集包升级为 `gsplat_arengine_capture_v1.3`，见[采集契约 v1.3](capture_contract_v1.3.md)。旧 v1.2 包继续按本文校验与读取，字段与行为不变。

- 文档日期：2026-12-11
- 依据：[huawei_ar_engine_capture_spec_v1.2_optimization.md](./huawei_ar_engine_capture_spec_v1.2_optimization.md) 第 3/6/7 节
- 适用代码：`entry/src/main/cpp/src/capture/*`、`entry/src/main/cpp/src/napi_manager.*`、`entry/src/main/ets/**`、`scripts/validate_capture.py`
- 状态：**冻结契约**。本文件是 native、ArkTS、validator 三方并行的唯一接口来源；任何字段改名必须同时改三方。

## 1. NAPI 接口（`libentry.so`）

| 方法 | 参数 | 返回 | 说明 |
|---|---|---|---|
| `init` | `resMgr` | `void` | 初始化 rawfile 资源 |
| `start` | `id: string, Int32Array([key,value,...])` | `void` | key=1 为屏幕 rotation |
| `show` / `hide` | `id` | `void` | 页面显示/隐藏（Pause/Resume） |
| `update` | `id` | `number` | 推入一帧；返回 tracking state（0 TRACKING/1 PAUSED/2 STOPPED） |
| `stop` | `id` | `void` | 销毁会话 |
| `setDeviceInfo` | `id, model, osVersion` | `void` | 写入机型/系统版本 |
| **`setImuStart`** | `id, imuStartNs: number` | `void` | 新增：IMU 首行传感器时间戳（ns），用于 manifest 时钟对齐字段 |
| **`setCaptureMode`** | `id, mode: string` | `boolean` | 新增：`object`/`portrait`/`room`/`free`；开始前设置，非法值返回 false |
| **`startCapture`** | `id, baseDir, name, mode: string` | `boolean` | 第 4 参数为模式；缺省按 `object`；成功返回 true |
| **`stopCapture`** | `id` | `string` | **立即返回** bundle 路径；保存（PLY/manifest）在 writer 线程继续，用 `getStatus.state` 观察 `finishing → finished` |
| `getStatus` | `id` | `string`(JSON) | 见第 3 节 |
| **`lockAnchor`** | `id` | `boolean` | 新增：物体/人像模式锁定物体中心（准星射线 ∩ 深度，无深度用 0.45 m） |
| **`setImageRotation`** | `id, deg: number` | `boolean` | 新增：T0 方向探针覆盖内参旋转（0/90/180/270，逆时针） |
| **`setPoseRotation`** | `id, deg: number` | `boolean` | 新增：T0 方向探针覆盖位姿旋转（0/90/180/270） |
| **`setDepthEnabled`** | `id, enabled: boolean` | `boolean` | 新增：单次采集的深度开关；设备不支持时返回 false；未调用时按模式默认（物体/人像/自由关，房间开） |

## 2. 采集模式（`capture_types.h: ModeConfigFor`）

| 模式 | 目标帧 | 上限 | 关键帧平移/旋转/间隔 | 距离带 | 覆盖目标 | 对焦 | 深度 |
|---|---:|---:|---|---|---|---|---|
| `object` 物体 | 90 | 120 | 2 cm / 3° / 250 ms | 0.40–0.60 m | 方位 ≥330°，12 扇区 × 3 俯仰层 | AUTO | 默认关（探测支持才可选） |
| `portrait` 人像 | 90 | 120 | 3 cm / 3° / 300 ms | 1.0–1.5 m | 方位 ≥300°，12 扇区 × 2 层 | AUTO | 关 |
| `room` 房间 | 240 | 400 | 10 cm / 8° / 300 ms | 离墙 0.8–1.5 m | 墙面扇区 ≥80% + 回环 | AUTO | 支持则开 |
| `free` 自由 | 120 | 300 | 3 cm / 5° / 250 ms | 0.30–2.00 m | 只显示热力/覆盖率，不强制完成 | AUTO | 可选 |

所有模式：`sharpness < sharpnessThreshold`（默认 55）→ `blur=true` 并**拒收**（不入集、不占用帧号）；`mean_luma` 超出 35–235 → `low_light=true`，仍可入集但在 HUD 提示补光。

## 3. `getStatus` JSON（ArkTS 直接 `JSON.parse`）

```json
{
  "state": "recording",
  "capturing": true,
  "saving": false,
  "frames": 73,
  "target_frames": 90,
  "max_frames": 120,
  "capture_mode": "object",
  "mode_label": "物体",
  "bundle_path": "/data/.../capture_cup_20261211_205638",
  "last_error": "",
  "tracking_state": 0,
  "tracking_reason": 0,
  "tracking_state_label": "TRACKING",
  "photo_stream_available": true,
  "photo_stream_ok": false,
  "photo_fallback": true,
  "photo_fallback_reason": "callback_timeout",
  "photo_requested_wh": [2048, 1536],
  "photo_wh": [1440, 1080],
  "depth_supported": false,
  "depth_enabled": false,
  "depth_frames": 0,
  "depth_attempts": 0,
  "depth_errors": 0,
  "depth_error_code": 0,
  "depth_probe_available": false,
  "depth_probe_status": 0,
  "depth_probe_wh": [0, 0],
  "depth_ever_available": false,
  "image_rotation_deg": 90,
  "pose_rotation_deg": 0,
  "focus_mode": "AUTO",
  "sharpness": 182.36,
  "mean_luma": 110.21,
  "is_sharp": true,
  "blur_rejects": 2,
  "distance_m": 0.47,
  "distance_ok": true,
  "distance_min_m": 0.4,
  "distance_max_m": 0.6,
  "azimuth_deg": 12.3,
  "elevation_deg": -5.1,
  "azimuth_coverage_deg": 312.4,
  "sectors_hit": 11,
  "sectors_total": 12,
  "layers_hit": 2,
  "layers_total": 3,
  "completion_ratio": 0.87,
  "coverage_ready": false,
  "anchor_locked": true,
  "loop_closed": false,
  "capture_fps": 4.21,
  "preview_fps": 29.83,
  "update_ms_p50": 12.4,
  "update_ms_p95": 27.1,
  "writer_queue_depth": 0,
  "writer_queue_drops": 0,
  "photo_timeouts": 1,
  "quality_grade": "B",
  "hint": "向右继续环绕"
}
```

规则：

- `state`：`idle`（未开始）/`recording`/`finishing`（点结束后 writer 仍在保存）/`finished`（本次 bundle 已落盘）。
- `capturing` 等价于 `state == "recording"`；`saving` 等价于 `state == "finishing"`。
- `frames`：**已落盘帧数**；Stop 之后由 `lastFrameCount_` 保持，不归零。达到 `max_frames` 时 native 会自动异步结束（`state` 变 `finishing`）。
- `photo_fallback=true` 时 `photo_wh` 是 `AcquireCameraImage` 实际尺寸；UI 不得再显示"2K photo stream"。
- `hint` 为中文短句，直接显示在 HUD（如"向右继续环绕"/"抬高一些"/"靠近一点"/"光线不足，请补光"/"回到起点"）。
- 深度字段：`depth_attempts` 为进入深度读取的候选帧数，`depth_errors` 为其中未得到深度帧的次数，`depth_error_code` 为最近一次失败码（成功或未尝试为 0）。空闲（未采集）时 native 每 0.5 秒探测一次 AR Engine 深度管线：`depth_probe_available` / `depth_probe_status` / `depth_probe_wh` 是最近一次探测结果，`depth_ever_available` 表示本会话是否曾成功取到深度图；`depth_probe_status = 1009200001` 表示 `AcquireDepthImage16Bits` 返回接口调用失败（FATAL），不是单帧“未就绪”。
- 数值字段统一保留 2 位小数（C++ 用 `std::fixed << std::setprecision(2)`）；`sectors_hit` 等为整数。

## 4. `manifest.json`（schema `gsplat_arengine_capture_v1.2`）

```json
{
  "schema_version": "gsplat_arengine_capture_v1.2",
  "session_id": "capture_cup_20261211_205638",
  "created_at_utc": "2026-12-11T11:56:38Z",
  "ended_at_utc": "2026-12-11T11:57:08Z",
  "duration_ms": 29862,
  "platform": "harmonyos",
  "device": {"manufacturer": "HUAWEI", "model": "PLA-AL10", "os_version": "OpenHarmony-7.0.0.111",
             "ar_engine_version": "unknown", "camera_lens": "rear_wide_1x"},
  "units": {"pose_translation": "meter", "depth_image": "millimeter_uint16", "depth_type": "planar_z"},
  "coordinate_system": {"world_frame": "ar_engine_right_handed_y_up",
                        "camera_frame": "ar_engine_opengl_x_right_y_up_z_back",
                        "pose_direction": "camera_to_world", "quaternion_order": "xyzw",
                        "matrix_layout": "row_major",
                        "notes": "Server converts GL c2w to OpenCV/COLMAP via c2w_cv = c2w_gl @ diag(1,-1,-1,1)"},
  "capture_mode": "object",
  "mode_config": {
    "target_frames": 90, "max_frames": 120, "min_interval_ms": 250,
    "keyframe_translation_m": 0.02, "keyframe_rotation_deg": 3.0,
    "distance_band_m": [0.4, 0.6],
    "coverage_goal": {"azimuth_deg": 330, "elevation_layers": 3, "sector_count": 12},
    "sharpness_threshold": 55.0, "luma_band": [35.0, 235.0]
  },
  "capability_probe": {
    "depth_supported": false, "depth_check_status": 0, "depth_enabled": false,
    "photo_stream_supported": true, "photo_stream_ok": false,
    "photo_stream_mode_status": 0, "photo_stream_size_status": 7400102,
    "photo_stream_requested_wh": [2048, 1536], "photo_stream_actual_wh": [1440, 1080],
    "photo_stream_fallback_reason": "callback_timeout", "photo_stream_error": 0,
    "photo_timeouts": 1, "update_errors": 0,
    "ar_engine_version": "unknown", "min_os_version": "6.1.0(23)", "capability_check_min_os": "6.1.0(23)"
  },
  "image_spec": {
    "format": "jpeg", "jpeg_quality": 92, "width": 1440, "height": 1080, "color_space": "sRGB",
    "is_undistorted": false, "distortion_model": "OPENCV", "distortion_coeff_order": "k1,k2,k3,p1,p2",
    "source": "arengine_camera_image_capi",
    "requested_wh": [2048, 1536], "actual_wh": [1440, 1080],
    "intrinsics_reference_wh": [1080, 1440], "image_rotation_deg": 90,
    "orientation_source": "config", "pose_frame": "sensor", "pose_rotation_deg": 0
  },
  "depth_spec": {"supported": false, "enabled": false, "present": false,
                 "width": 0, "height": 0, "unit": "millimeter_uint16",
                 "min_valid_m": 0.0, "max_valid_m": 65.535,
                 "confidence_encoding": "mapped_0_255", "source": "arengine_depth16",
                 "attempts": 0, "errors": 0, "error_code": null},
  "camera_controls": {"focus_mode": "AUTO", "focus_mode_source": "ar_engine",
                      "ae_locked": false, "awb_locked": false, "af_locked": false},
  "scene_anchors": {"object_anchor_world_xyz": [0.12, -0.31, -0.52],
                    "approx_object_radius_m": 0.12,
                    "home_pose_world_xyz": null,
                    "table_plane_y_world": null, "table_plane_normal_world": [0.0, 1.0, 0.0]},
  "capture_config": {"preview_wh": [1440, 1080], "display_wh": [1316, 2598],
                     "requested_photo_wh": [2048, 1536], "actual_photo_wh": [1440, 1080],
                     "photo_stream_mode": false, "min_os_version": "6.1.0(23)",
                     "intrinsics_scaled": true, "writer_queue_capacity": 3,
                     "imu_start_ns": 1777830790338214, "frame_start_ns": 1777830792257156,
                     "clock_offset_ns": 1918942, "clock_aligned": true},
  "point_cloud": {"present": false, "path": null, "num_points": 0,
                  "source": "depth_backprojection", "subsample": 4,
                  "min_depth_m": 0.15, "max_depth_m": 4.0, "voxel_size_m": 0.01,
                  "deduplicated": true, "samples_raw": 0},
  "imu_spec": {"present": true, "path": "imu.csv", "format": "timestamp_ns,sensor,x,y,z",
               "clock": "sensor_ns", "target_rate_hz": 100,
               "start_ns": 1777830790338214, "clock_aligned": true},
  "capture_stats": {
    "frames": 73, "duration_ms": 29862, "capture_fps": 2.66,
    "preview_fps_avg": 29.83, "update_ms_p50": 12.4, "update_ms_p95": 27.1,
    "photo_latency_ms_avg": null, "photo_latency_ms_max": null,
    "photo_timeouts": 1, "depth_attempts": 0, "depth_errors": 0,
    "depth_frames": 0, "confidence_frames": 0,
    "blur_rejects": 2, "tracking_pauses": 0, "relocalizations": 0,
    "writer_queue_drops": 0, "point_count": 0, "point_samples_raw": 0,
    "sharpness_pass_rate": 0.94, "mean_luma_avg": 110.2
  },
  "quality_summary": {
    "grade": "B",
    "coverage": {"azimuth_deg": 312.4, "sectors_hit": 11, "sectors_total": 12,
                 "layers_hit": 2, "layers_total": 3, "loop_closed": false},
    "sharpness_pass_rate": 0.94, "mean_luma_avg": 110.2,
    "frames_band_ok": true, "tracking_ok": true
  },
  "num_frames": 73,
  "status": "completed"
}
```

硬性规则：

- `status`：`recording` / `completed` / `aborted`。
- `image_spec.source` 必须是真实来源：`arengine_photo_capi`（全程 photo 回调）、`arengine_camera_image_capi`（全程 `AcquireCameraImage`）或 **`mixed`**（本次采集中途从 photo 回退，两者都有）。非 `mixed` 时必须与每帧 `photo_source` 一致；`mixed` 时每帧只能是前两者之一，且 `capability_probe.photo_stream_fallback_reason` 必须说明回退原因。
- `photo_stream_mode` 为真实布尔；回退路径必须为 `false`。
- `capture_config.preview_wh` 是 **AR 预览尺寸**（1440×1080），`display_wh` 是屏幕尺寸（旧的"preview_wh 写屏幕"必须消失）。
- 无深度：`depth_spec.present=false`、`width/height` 可为 0；`error_code` 语义分两种：设备不支持（`supported=false`）时写 `null`；设备支持但采集失败（`attempts>0 && errors==attempts`）时写真实错误码。不得用"假的 0 表示缺失"。
- 回退路径：`photo_latency_ms_avg/max` 为 `null`（不是 0）；`mixed` 会话中若存在 photo 帧则为真实数值（`max >= avg`）。
- `loop_closed`：物体/人像模式为 `false`；房间模式按回环检测真实结果写。
- `point_cloud.point_count`（原 `point_samples`）与 `point_samples_raw` 分列；`point_cloud.num_points` == 去重后数量。
- `capture_stats.frames == num_frames`。
- `quality_summary.grade`：A 需 `coverage_ready && sharpness_pass_rate>=0.9 && tracking_ok`；B 需 `sharpness_pass_rate>=0.8`；否则 C。
- `quality_summary.coverage.azimuth_deg` 是本次采集的**方位覆盖跨度**（等同 status 的 `azimuth_coverage_deg`），不是结束时相机的瞬时方位。
- `quality_summary.tracking_ok` 定义为 `tracking_pauses==0 && relocalizations==0`；HUD 的 `quality_grade` 使用同一定义。

## 5. `frames.jsonl`（每行一个对象）

```json
{"frame_id":0,
 "image_path":"images/frame_000000.jpg",
 "depth_path":null,
 "confidence_path":null,
 "timestamp_ns":1777830792257156,
 "depth_timestamp_ns":null,
 "photo_request_ns":0,
 "photo_callback_ns":null,
 "photo_latency_ns":null,
 "photo_source":"arengine_camera_image_capi",
 "image_wh":[1440,1080],
 "image_rotation_deg":90,
 "intrinsics":{"fx":1021.53,"fy":1019.84,"cx":726.86,"cy":539.91,
   "distortion_coeffs":[0.0911,-0.182,0.0,0.0,0.0],
   "distortion_coeff_order":"k1,k2,k3,p1,p2",
   "reference_wh":[1080,1440],"rotation_deg_applied":90,"scaled":true,
   "camera_model":"OPENCV"},
 "depth_wh":null,"depth_intrinsics":null,
 "pose":{"source":"ARPose","frame":"sensor","image_rotation_applied_deg":0},
 "pose_c2w_gl":{"q_xyzw":[0.123446,-0.456751,0.089116,0.876469],
   "t_xyz":[0.0521,-0.1842,-0.0915],
   "matrix_4x4":[[0.5669,-0.2690,-0.7787,0.0521],
                 [0.0434,0.9536,-0.2978,-0.1842],
                 [0.8227,0.1350,0.5523,-0.0915],
                 [0.0,0.0,0.0,1.0]],
   "matrix_layout":"row_major"},
 "tracking":{"state":"TRACKING","reason":"NONE"},
 "quality":{"sharpness":182.36,"mean_luma":110.21,"blur":false,"low_light":false,
            "imu_angular_speed_rad_s":null},
 "coverage":{"distance_m":0.47,"azimuth_deg":12.3,"elevation_deg":-5.1,
             "sector":0,"layer":1},
 "motion_quality":{"is_keyframe":true}}
```

规则：

- `image_wh` == JPEG 实际尺寸 == `image_spec.actual_wh`。
- `intrinsics.reference_wh` + `rotation_deg_applied` + `scaled` 必须能推导出 `image_wh`：`rotation_deg_applied ∈ {0,90,180,270}`，旋转后参考尺寸为 `wh_rot`，则 `scaled=true` 时 `image_wh == wh_rot`（90/270 时宽高互换）。
- `photo_source` 与 manifest 的 `image_spec.source` 同源；回退帧 `photo_request_ns=0`、`photo_callback_ns=null`、`photo_latency_ns=null`。
- `pose.frame` 只能是 `"sensor"` 或 `"image"`；`pose.image_rotation_applied_deg` 必须与 `image_rotation_deg` 一致或为 0。
- `tracking.state` 为 `TRACKING`/`PAUSED`/`STOPPED`，`reason` 为 `NONE`/`EXCESSIVE_MOTION`/`INSUFFICIENT_FEATURES`（unknown 用 `UNKNOWN`）。
- `q_xyzw` 与 `matrix_4x4` 同源：`max|RᵀR−I|<1e-4`、`|det−1|<1e-4`。
- 无深度时 `depth_timestamp_ns`、`depth_wh`、`depth_intrinsics` 均为 `null`。
- 深度图分辨率由 SDK 决定（AR Engine 实测可为 256×256，与 RGB 1440×1080 宽高比不同）。有深度时 `depth_intrinsics` 由 RGB 参考内参旋转后按 `depth_wh` 缩放得到，`alignment_verified` 必为 `false`；宽高比与参考网格不同时需独立缩放 x/y，并同时写 `uniform_scale=false` 与 `alignment_verified=false`，否则校验器按无法推导 `depth_wh` 拒绝。深度时间存在但 SDK 未给出时间戳时 `depth_timestamp_ns` 写 `null`，不因此丢弃深度帧。
- `motion_quality.is_keyframe`：v1.2 只写真实关键帧（本站只入集关键帧，因此恒为 true 但来源真实）；`overlap_prev` 不写。

## 6. 行为约束（实现必须满足）

1. **更新线程只做轻活**：`AREngine_ARSession_Update` → `Draw` → 取 pose/内参/深度 → 拷贝原始图像平面 → `EnqueueFrame`。禁止在更新线程做 YUV→RGB、JPEG/PNG、JSONL、PLY。更新任务 latest-only：上一帧未完成则丢弃本次 timer 回调并计数。
2. **photo 回调只拷贝**：`map → 逐行 memcpy → unmap → 入 writer 队列`；模糊帧在回调里直接丢弃并计数（`blur_rejects`），不写盘。
3. **清晰度**：中心 50% ROI、Laplacian 方差（8-bit）；`mean_luma` 同 ROI。两者逐帧写入 `frames.jsonl`。
4. **内参**：先按方向旋转（`image_rotation_deg`），再统一比例缩放；参考尺寸保持 AR Engine 原始值。
5. **对焦**：物体/人像/房间模式 `ARENGINE_FOCUS_MODE_AUTO`；自由模式允许 FIXED 但默认 AUTO。不得承诺 AF/AE/AWB 锁定。
6. **关键帧**：`elapsed >= minIntervalMs && (translation >= t || rotation >= r) && sharp`。
7. **Stop**：`stopCapture` 立即返回；writer 线程排空队列 → PLY → manifest → `state=finished`；UI 显示"保存中"。
8. **2K 协商**：先请求 2048×1536，失败再请求 1440×1080；两次都失败但 photo stream mode 可用时仍可采集（实际尺寸以 buffer 为准）。首次 photo 回调 2 s 超时 → 本次采集切换到 `AcquireCameraImage` 回退，并写 `photo_stream_fallback_reason=callback_timeout`。回退标志每次 `startCapture` 重置。
9. **深度**：会话创建时 `HMS_AREngine_CheckSupported(ARENGINE_FEATURE_TYPE_DEPTH)`；不支持则不启用、不阻塞采集、错误码入 manifest。
10. **方向覆盖**：物体/人像用 anchor 球坐标（12 扇区 × 3/2 层）；房间用 home 位置 8 方位墙面扇区 + 回环；自由只统计热力。

## 7. 验收（与 spec v1.2 第 7.4 节一致）

| # | 检查 | 工具 |
|---|---|---|
| 1 | `scripts/syntax_check.ps1` 全部 OK | clang `-fsyntax-only` |
| 2 | `scripts/build.ps1` exit 0，HAP 生成 | hvigor |
| 3 | `python scripts/validate_capture.py <bundle>` exit 0 | validator |
| 4 | `getStatus` 字段齐全且与本节一致 | UI + 日志 |
| 5 | manifest 字段与 §4 一致（无恒真/假 2K/假深度） | validator + 人工 |
| 6 | 真实 writer 代码在 host 上产出的 bundle 通过 `--strict-v1-2` | `tools/writer_smoke/build_and_run.ps1`（stub 头 + 真实 capture_writer.cpp） |
