# HUAWEI AR Engine 3DGS 采集 APP 输出规范 v1.2

- **适用平台**：HarmonyOS NEXT（Stage / ArkTS + NAPI）
- **目标设备**：HUAWEI Mate 70 Pro / Mate 70 Pro+（AR Engine C API 6.1.0(23)+ 优先；6.0.2(22) 需做 API 版本判断）
- **参考实现**：`entry/src/main/cpp/src/capture/*`、`entry/src/main/ets/**`（APP v1.2）
- **冻结契约**：[capture_contract_v1.2.md](./capture_contract_v1.2.md)；本规范与契约冲突时**以契约为准**
- **状态**：v1.2 实现规范；编译/静态检查已按本规范落地，真机 T0–T7 验证待执行
- **修订日期**：2026-12-11

> **v1.2 相对 v1.1 的关键修正**
>
> 1. **内参方向**：先按图像方向旋转参考内参，再统一比例缩放；每帧记录 `reference_wh`、`rotation_deg_applied`、`scaled`，并增加 T0 方向探针覆盖 image/pose 旋转。
> 2. **异步写盘**：AR 更新线程只取 pose/内参/深度并拷贝原始图像平面；YUV→RGB、JPEG、PNG、JSONL、PLY 全部在独立 writer 线程用有界队列完成；Stop 立即返回，状态经 `finishing → finished`。
> 3. **对焦与清晰度**：物体/人像/房间模式使用 `ARENGINE_FOCUS_MODE_AUTO`；逐帧计算 `sharpness`（中心 ROI Laplacian 方差）与 `mean_luma`，模糊帧拒收、低光提示。**不再承诺 AF/AE/AWB 锁定**。
> 4. **四种采集模式**：`object` / `portrait` / `room` / `free` 是采集协议而非 UI 皮肤，路径、距离、帧数、关键帧阈值、覆盖判定与元数据均不同。
> 5. **元数据诚实**：`image_spec.source`、`actual_wh`、`photo_stream_mode`、photo 延迟、深度能力/错误码按真实值写；缺失值写 `null`，禁止用 0 冒充；删除恒真字段。
> 6. **质量报告与校验**：manifest 增加 `quality_summary`；`scripts/validate_capture.py` 支持 v1.2，并提供 `--strict-v1-2` 回归开关与合成 bundle 自测。

---

## 一、采集链路（必须固定）

```text
ArkTS UI（先选模式：物体/人像/房间/自由）
  └─ XComponent(SURFACE) + NAPI
       └─ C API AREngine_ARSession（AR 更新线程）
            ├─ SetPreviewSize(1440, 1080)              # AR 预览尺寸，不是屏幕尺寸
            ├─ SetImageStreamMode(PREVIEW_AND_PHOTO)
            ├─ SetPhotoStreamSize(2048, 1536)          # 仅 4:3；失败回退 1440×1080
            ├─ SetFocusMode(AUTO)                      # object/portrait/room 必须 AUTO
            ├─ CheckSupported(DEPTH) → 支持才 SetDepthMode
            ├─ 内参方向探针（T0 结论 / 设置页覆盖）
            └─ 每帧：ARSession_Update
                 ├─ 预览：SetCameraGLTexture + GL 背景渲染
                 ├─ 位姿/内参：ARCamera_GetPose / GetImageIntrinsics
                 ├─ 关键帧判定 / 覆盖更新 / 距离与清晰度门控
                 ├─ 深度（若启用）：AcquireDepthImage16Bits / AcquireDepthConfidenceImage
                 ├─ 拷贝原始图像平面（photo 回调或 AcquireCameraImage）
                 └─ EnqueueFrame(FrameJob) → 有界 writer 队列
       writer 线程（独立）
            ├─ YUV/RGBA → RGB888
            ├─ JPEG q92 + 16-bit 深度 PNG + 8-bit 置信度 PNG
            ├─ frames.jsonl（每 8 帧或 Stop 时 flush）
            ├─ dense_points.ply（depth 反投影 + 1 cm 体素去重）
            └─ manifest.json（含 quality_summary）→ state=finished
```

### 1.1 硬性约束

1. 必须使用 **C API/NAPI** 创建 AR 会话；ArkTS `ARViewContext` 与 C API 不是同一个会话入口。
2. 不允许 **Camera Kit 与 AR Engine 同时打开同一后摄**；本版本不采用 Camera Kit 并发路线。
3. 采集期间**禁止切换镜头**（超广角/长焦会改变内参/FOV，整段数据作废）。
4. 设备系统必须 ≥ HarmonyOS 6.0.2(22)；`HMS_AREngine_CheckSupported` 起始版本为 6.1.0(23)，在 6.0.2 上调用前必须做 API 版本判断，退化为“尝试开启深度 + 错误码上报”。
5. photo stream 只支持 4:3；**2048×1536 是请求值，不是保证**。设备拒绝时回退 1440×1080；photo stream 不可用时允许以 `AcquireCameraImage` 1440×1080 基线采集，只有两条路径都不可用时才拒绝开始采集。
6. **不得承诺** AF/AE/AWB 锁定、对焦距离、曝光时间、ISO、白平衡；AR Engine 不暴露这些接口，manifest 对应字段只能是 `false`/`null`。

### 1.2 更新线程只做轻活

`AREngine_ARSession_Update` 调用栈上只允许：

- `Draw` 预览；
- 取 pose、内参、tracking state/reason；
- 关键帧判定、清晰度/亮度评估（中心 50% ROI，单帧 <2 ms）、覆盖更新；
- 拷贝原始图像平面/深度/置信度到 `FrameJob`；
- `EnqueueFrame`。

**禁止**在更新线程做 YUV→RGB、JPEG/PNG、JSONL flush、PLY 生成或文件写。更新任务采用 **latest-only** 语义：上一帧 update 未完成时丢弃本次 timer 回调并计数，禁止无界排队。

### 1.3 photo 回调只拷贝

`AcquireCameraPhotoImage` 回调中只允许 `map → 逐行 memcpy → unmap → 入 writer 队列`；不得持大锁做色彩转换或编码。清晰度不达标的帧在回调/判定阶段直接丢弃并计入 `blur_rejects`，不写盘、不占用 `frame_id`。

photo 回调不提供时间戳。每帧记录：

- `photo_request_ns`：发起请求时的单调时钟（ns）；
- `photo_callback_ns`：回调到达时的单调时钟（ns）；
- `photo_latency_ns = photo_callback_ns - photo_request_ns`（容差 1 ms）。

`AcquireCameraImage` 回退帧：`photo_request_ns=0`、`photo_callback_ns=null`、`photo_latency_ns=null`，禁止伪造回调延迟。

### 1.4 内参方向修正

AR Engine 返回的内参对应**原始传感器参考尺寸**（例如 1080×1440），而编码图像可能已旋转为 1440×1080。正确顺序：

1. 取 `reference_wh`（AR Engine 原始内参尺寸）与图像方向 `image_rotation_deg`；
2. 若 90°/270° 宽高互换，先旋转内参：逆时针 90° 用 `fx'=fy, fy'=fx, cx'=cy, cy'=(W_ref-1)-cx`；顺时针 90° 用 `fx'=fy, fy'=fx, cx'=(H_ref-1)-cy, cy'=cx`；
3. 旋转后按**统一比例**缩放：`scale = image_w / rotated_ref_w`，两轴缩放比例相对误差必须 <2%；
4. 每帧写 `reference_wh`、`rotation_deg_applied`、`scaled=true`、`camera_model="OPENCV"`。

验收：主点与图像中心偏差 ≤10%（validator 以 WARN 提示）；靶标/棋盘格“3D 点投影回图像”重投影误差 ≤2 px。深度内参同样要做方向修正，按 `depth_wh` 统一缩放。

### 1.5 T0 方向探针

**不能靠猜** pose 与图像方向的关系。T0 用例：打印棋盘格/ArUco，固定手机拍 5 个角度，用已知 3D 点投影回图像。

- 若 pose 仍是原始传感器方向：`pose.frame="sensor"`，`pose.image_rotation_applied_deg=0`，下游必须自行旋转；
- 若 App 已把 pose 旋转到图像方向：`pose.frame="image"`，`pose.image_rotation_applied_deg` 等于 `image_rotation_deg`；
- 探针结论通过 `setImageRotation(deg)` / `setPoseRotation(deg)` 覆盖，`orientation_source` 写 `"probe"`（默认配置写 `"config"`），并把结论写进 manifest。

### 1.6 异步 Stop 与保存状态

`stopCapture` **立即返回** bundle 路径；writer 线程排空队列 → PLY → 最终 manifest → `state=finished`。UI 显示“保存中…”（`getStatus.state="finishing"`，`saving=true`），轮询 `getStatus` 直到 `finished`。Stop 后 `frames` 由 `lastFrameCount_` 保持，不归零。Stop 点击到 UI 可响应目标 ≤200 ms。达到 `max_frames` 时 native 自动异步结束（`state` 变 `finishing`）。

### 1.7 NAPI 接口

| 方法 | 参数 | 返回 | 说明 |
|---|---|---|---|
| `init` | `resMgr` | `void` | 初始化 rawfile 资源 |
| `start` | `id: string, Int32Array([key,value,...])` | `void` | key=1 为屏幕 rotation |
| `show` / `hide` | `id` | `void` | 页面显示/隐藏（Pause/Resume） |
| `update` | `id` | `number` | 推入一帧；返回 tracking state（0 TRACKING/1 PAUSED/2 STOPPED） |
| `stop` | `id` | `void` | 销毁会话 |
| `setDeviceInfo` | `id, model, osVersion` | `void` | 写入机型/系统版本 |
| `setImuStart` | `id, imuStartNs: number` | `void` | IMU 首行传感器时间戳（ns），用于时钟对齐字段 |
| `setCaptureMode` | `id, mode: string` | `boolean` | `object`/`portrait`/`room`/`free`；开始前设置，非法值返回 false |
| `startCapture` | `id, baseDir, name, mode: string` | `boolean` | 第 4 参数为模式；缺省按 `object`；成功返回 true |
| `stopCapture` | `id` | `string` | **立即返回** bundle 路径；保存继续在 writer 线程 |
| `getStatus` | `id` | `string`(JSON) | 见契约 §3；`state=idle/recording/finishing/finished` |
| `lockAnchor` | `id` | `boolean` | 物体/人像模式锁定物体中心（准星射线 ∩ 深度，无深度用 0.45 m） |
| `setImageRotation` | `id, deg: number` | `boolean` | T0 方向探针覆盖内参旋转（0/90/180/270，逆时针） |
| `setPoseRotation` | `id, deg: number` | `boolean` | T0 方向探针覆盖位姿旋转（0/90/180/270） |
| `setDepthEnabled` | `id, enabled: boolean` | `boolean` | 单次采集的深度开关；设备不支持时返回 false；未调用时按模式默认（物体/人像/自由关，房间开） |

---

## 二、Bundle 目录

```text
capture_<object>_<YYYYMMDD_HHMMSS>/
├── manifest.json                   # v1.2 schema，含 capture_mode / mode_config / quality_summary
├── frames.jsonl                    # 每行一帧（仅关键帧）
├── images/frame_000000.jpg         # JPEG，实际尺寸见 image_spec.actual_wh
├── depth/frame_000000.png          # 16-bit 单通道，毫米（深度启用时）
├── confidence/frame_000000.png     # 8-bit 单通道，0/128/255（深度启用时）
├── dense_points.ply                # depth 反投影点云（可选；有 depth 才可能生成）
└── imu.csv                         # 加速度计 + 陀螺仪（可选，随采集启动）
```

- 命名规则：`frame_%06d`；`object` 只允许 `[A-Za-z0-9_-]`，最长 40 字符。
- `capture_mode` 记录在 `manifest.json`（不单独建目录）；下游按模式选择质量阈值与重建策略。
- 质量报告放在 `manifest.quality_summary`，**不新增** `quality.json`。
- 文件名与 `frames.jsonl` 的 `image_path`/`depth_path`/`confidence_path` 必须一一对应；路径不得逃逸 bundle。
- 同一 bundle 内相机分辨率、镜头、图像方向不得变化。

---

## 三、`manifest.json`（schema `gsplat_arengine_capture_v1.2`）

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

### 3.1 通用字段规则

- `schema_version`：固定 `gsplat_arengine_capture_v1.2`。
- `session_id`：bundle 目录名。
- `created_at_utc` / `ended_at_utc`：UTC ISO-8601；`duration_ms` 为采集时长（毫秒）。
- `status`：`recording` / `completed` / `aborted`。
- `device`：`model`/`os_version` 由 `deviceInfo.productModel`/`osFullName` 写入；读取失败允许 `unknown`。
- `units`：`pose_translation=meter`、`depth_image=millimeter_uint16`、`depth_type=planar_z`。
- `coordinate_system`：固定 AR Engine 世界系与 GL 相机系；`pose_direction=camera_to_world`、`quaternion_order=xyzw`、`matrix_layout=row_major`。

### 3.2 `capture_mode` 与 `mode_config`

`capture_mode` 枚举：`object` / `portrait` / `room` / `free`。`mode_config` 必须与该模式冻结参数一致：

| 字段 | object | portrait | room | free |
|---|---:|---:|---:|---:|
| `target_frames` | 90 | 90 | 240 | 120 |
| `max_frames` | 120 | 120 | 400 | 300 |
| `min_interval_ms` | 250 | 300 | 300 | 250 |
| `keyframe_translation_m` | 0.02 | 0.03 | 0.10 | 0.03 |
| `keyframe_rotation_deg` | 3.0 | 3.0 | 8.0 | 5.0 |
| `distance_band_m` | 0.40–0.60 | 1.00–1.50 | 0.80–1.50（离墙） | 0.30–2.00 |
| `coverage_goal` | 方位 330°，12 扇区 × 3 层 | 方位 300°，12 扇区 × 2 层 | 墙面扇区 ≥80% + 回环 | 不强制完成 |
| 对焦 | AUTO | AUTO | AUTO | AUTO（FIXED 仅远景可选） |
| 深度 | 默认关，探测支持才可选 | 关 | 支持则开 | 可选 |

`mode_config` 另含 `sharpness_threshold`（默认 55.0）与 `luma_band`（默认 `[35.0, 235.0]`）；`target_frames` 是完成目标，`max_frames` 是硬上限。

### 3.3 `capability_probe`

记录启动时的真实能力探测结果，不允许恒真：

- `depth_supported`：`CheckSupported(DEPTH)` 结果；`depth_check_status` 为原始返回码。
- `photo_stream_supported`：`SetImageStreamMode(PREVIEW_AND_PHOTO)` 是否成功；`photo_stream_ok`：`SetPhotoStreamSize` 是否成功。
- `photo_stream_mode_status` / `photo_stream_size_status` / `photo_stream_error`：原始返回码/错误码。
- `photo_stream_requested_wh` / `photo_stream_actual_wh`：请求与实际 size。
- `photo_stream_fallback_reason`：`""`（成功）或 `mode_rejected` / `size_rejected` / `callback_timeout` / `photo_error` / `camera_image_unavailable`。
- `photo_timeouts` / `update_errors`：超时与更新失败计数。
- `ar_engine_version` / `min_os_version` / `capability_check_min_os`：版本信息。

### 3.4 `image_spec`

- `source`：真实来源，只能是 `arengine_photo_capi`（全程 photo stream）、`arengine_camera_image_capi`（全程 `AcquireCameraImage` 回退）或 `mixed`（本次采集中途回退，两类帧都有；此时 `capability_probe.photo_stream_fallback_reason` 必须写明原因）。
- `requested_wh`：请求的 photo size；`actual_wh`：**实际编码图像尺寸**，必须等于首帧 `image_wh` 和 `capture_config.actual_photo_wh`。
- `intrinsics_reference_wh`：AR Engine 原始内参参考尺寸；`image_rotation_deg`：0/90/180/270（逆时针）。
- `orientation_source`：`config`（默认方向配置）/ `probe`（T0 探针结论）/ `manual`（设置页覆盖）。
- `pose_frame`：`sensor` 或 `image`；`pose_rotation_deg`：pose 实际旋转，`sensor` 时必须为 0，`image` 时等于 `image_rotation_deg`。
- `jpeg_quality`≥90（推荐 92）；`is_undistorted=false`，下游先按 `distortion_coeffs` 去畸变。

### 3.5 `depth_spec`

- `supported` / `enabled` / `present`：能力探测、是否启用、bundle 是否含深度。
- `width` / `height`：深度图实际尺寸（无深度时建议 0）。
- `unit=millimeter_uint16`、`min_valid_m` / `max_valid_m`（典型 0.0 / 65.535）。
- `confidence_encoding=mapped_0_255`（AR Engine 0/1/2 → 0/128/255）。
- `source=arengine_depth16`；`attempts` / `errors` / `error_code` 为真实计数与错误码。
- 无深度：`present=false`、`width/height=0`。`error_code` 分两种语义：`supported=false`（设备不支持）写 `null`；`supported=true` 但采集失败（`attempts>0` 且 `errors==attempts`）写真实错误码并计入 `errors`。**不得写假的 0 表示缺失**。

### 3.6 `camera_controls`

- `focus_mode`：`AUTO` / `FIXED`；object/portrait/room **必须 AUTO**；free 默认 AUTO，允许 FIXED 用于远景并明确标注。
- `focus_mode_source`：`ar_engine`。
- `ae_locked` / `awb_locked` / `af_locked`：**必须为 false**。AR Engine 不提供 AF/AE/AWB 锁定；写 true 属于伪造承诺。

### 3.7 `scene_anchors`

- 物体/人像：`object_anchor_world_xyz`（米，世界系）、`approx_object_radius_m`。
- 房间：`home_pose_world_xyz`（回到起点/回环基准）、`table_plane_y_world`、`table_plane_normal_world`。
- 自由：可为 `null`。

### 3.8 `capture_config`

- `preview_wh`：**AR 预览尺寸**（1440×1080），不是屏幕尺寸；`display_wh`：屏幕尺寸。两者不得相同。
- `requested_photo_wh` / `actual_photo_wh`：与 `image_spec` 一致。
- `photo_stream_mode`：真实布尔；回退路径必须为 `false`（即 `photo_stream_mode == (source == "arengine_photo_capi")`）。
- `min_os_version`；`intrinsics_scaled`：是否已旋转/缩放内参（v1.2 应为 true）。
- `writer_queue_capacity`：writer 有界队列容量（建议 2–4，契约示例 3）。
- `imu_start_ns` / `frame_start_ns` / `clock_offset_ns` / `clock_aligned`：IMU 与 AR 帧时钟对齐；`clock_offset_ns = frame_start_ns - imu_start_ns`（容差 1 ms）。未对齐或时间戳不可用时这三个数值字段允许 `null`（不是 0）。

### 3.9 `point_cloud`

- `present` / `path`：是否有 PLY 及相对路径；无点时 `present=false`、`path=null`。
- `num_points`：**去重后**点数，必须等于 PLY 头 `element vertex`。
- `samples_raw`：去重前采样点数，必须 ≥ `num_points`。
- `source=depth_backprojection`；`subsample`（4 px）、`min_depth_m`/`max_depth_m`、`voxel_size_m`（1 cm）、`deduplicated=true`。
- 无有效点时不得生成 PLY；点云依赖深度，`depth_spec.present=false` 时 `point_cloud.present` 必须为 false。

### 3.10 `imu_spec`

- `present` / `path`（`imu.csv`） / `format=timestamp_ns,sensor,x,y,z` / `clock=sensor_ns` / `target_rate_hz`。
- `start_ns`：采集启动时 IMU 首行时间戳，与 `capture_config.imu_start_ns` 一致；不可用时允许 `null`。
- `clock_aligned`：是否已实测/对齐到 ARFrame 时钟；未验证时写 false，不得只声明 `sensor_ns` 就当作已对齐。

### 3.11 `capture_stats`

必须齐全且非负：`frames`、`duration_ms`、`capture_fps`、`preview_fps_avg`、`update_ms_p50`、`update_ms_p95`、`photo_latency_ms_avg`、`photo_latency_ms_max`、`photo_timeouts`、`depth_attempts`、`depth_errors`、`depth_frames`、`confidence_frames`、`blur_rejects`、`tracking_pauses`、`relocalizations`、`writer_queue_drops`、`point_count`、`point_samples_raw`、`sharpness_pass_rate`、`mean_luma_avg`。

- `frames == num_frames`；`update_ms_p95 >= update_ms_p50`；`sharpness_pass_rate` 在 0–1。
- photo 成功路径：`photo_latency_ms_avg/max` 为数值；回退路径：两者为 `null`（不是 0）。
- `depth_frames` / `confidence_frames` 必须等于 `frames.jsonl` 中带深度/置信度路径的帧数。
- `point_count == point_cloud.num_points`；`point_samples_raw == point_cloud.samples_raw`。
- `capture_stats.frames` 是已落盘帧数；Stop 后保持最终值。

### 3.12 `quality_summary`

- `grade`：`A` / `B` / `C`。
  - `A`：`coverage_ready && sharpness_pass_rate>=0.9 && tracking_ok`；
  - `B`：`sharpness_pass_rate>=0.8`；
  - 否则 `C`。
- `coverage.azimuth_deg` 是本次采集的**方位覆盖跨度**（等同 status 的 `azimuth_coverage_deg`），不是结束时相机瞬时方位；其余字段为 `sectors_hit`、`sectors_total`、`layers_hit`、`layers_total`、`loop_closed`。`loop_closed=true` 仅房间模式允许；物体/人像/自由必须 false。
- `sharpness_pass_rate` / `mean_luma_avg` 与 `capture_stats` 一致；`frames_band_ok`（距离带）、`tracking_ok`（`tracking_pauses==0 && relocalizations==0`）为真实布尔；HUD 的 `quality_grade` 与最终报告的 `grade` 使用同一判定。

### 3.13 硬性一致性

- `image_spec.actual_wh == 首帧 image_wh == JPEG 尺寸 == capture_config.actual_photo_wh == capability_probe.photo_stream_actual_wh`。
- `image_spec.source` 与每帧 `photo_source` 一致（`source="mixed"` 时每帧只能是 `arengine_photo_capi` 或 `arengine_camera_image_capi`）；`photo_stream_mode` 与 `source` 不矛盾（仅 `source="arengine_photo_capi"` 时为 `true`）。
- `image_spec.intrinsics_reference_wh` / `image_rotation_deg` 与首帧内参/旋转一致。
- `capture_stats.frames == num_frames`；`capture_stats.duration_ms == duration_ms`。
- `point_cloud.num_points == PLY 头顶点数`；`samples_raw >= num_points`。
- 无深度时帧内 `depth_timestamp_ns`、`depth_wh`、`depth_intrinsics`、`depth_path`、`confidence_path` 必须为 `null`。

---

## 四、`frames.jsonl`（每行一个对象）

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

### 4.1 字段规则

| 字段 | 规则 |
|---|---|
| `frame_id` | 从 0 连续递增；模糊帧不占号 |
| `image_path` | 相对 bundle；JPEG 必须存在且非空 |
| `image_wh` | 等于 JPEG 实际尺寸、`image_spec.actual_wh`，bundle 内恒定 |
| `timestamp_ns` | `ARFrame_GetTimestamp()`，ns；跨帧单调不减 |
| `depth_path` / `depth_wh` / `depth_intrinsics` / `depth_timestamp_ns` | 有深度时为真实值；无深度时全部 `null` |
| `depth_timestamp_ns` | `ARImage_GetTimestamp()`，ns；无深度时必须 `null`（不是 0） |
| `photo_request_ns` / `photo_callback_ns` / `photo_latency_ns` | photo 路径：正数、`request<=callback`、`latency==callback-request`（容差 1 ms）；回退路径：`0/null/null` |
| `photo_source` | 与 `image_spec.source` 同源，只能是 `arengine_photo_capi` 或 `arengine_camera_image_capi` |
| `image_rotation_deg` | 0/90/180/270（逆时针），等于 `intrinsics.rotation_deg_applied` 与 manifest 值 |
| `intrinsics` | 见 4.2；`camera_model="OPENCV"`、`distortion_coeff_order="k1,k2,k3,p1,p2"` |
| `pose` | `source="ARPose"`；`frame` 为 `sensor`/`image`；`image_rotation_applied_deg` 与 `image_rotation_deg`/manifest 自洽 |
| `pose_c2w_gl` | row-major 4×4；`max|RᵀR−I|<1e-4`、`|det−1|<1e-4`；q 与 R 同源（处理 q/−q） |
| `tracking.state` | `TRACKING`/`PAUSED`/`STOPPED`（未知用 `UNKNOWN`）；入集帧必须为 `TRACKING` |
| `tracking.reason` | `NONE`/`EXCESSIVE_MOTION`/`INSUFFICIENT_FEATURES`（未知用 `UNKNOWN`） |
| `quality.sharpness` | 中心 50% ROI 的 Laplacian 方差（8-bit 单位），逐帧写入 |
| `quality.mean_luma` | 同 ROI 平均亮度 0–255；超出 `luma_band` 时 `low_light=true` |
| `quality.blur` | 入集帧必须为 `false`；`sharpness < sharpness_threshold` 的帧应拒收而不是写入 |
| `quality.imu_angular_speed_rad_s` | IMU 角速度（rad/s）或 `null`；用于运动模糊分析 |
| `coverage` | object/portrait 必填：`distance_m`、`azimuth_deg`、`elevation_deg`、`sector`、`layer`；room/free 可选 |
| `motion_quality.is_keyframe` | v1.2 只写真实关键帧，因此为 `true`；`overlap_prev` 不写 |

### 4.2 内参几何一致性

对每帧颜色内参：

1. `rotation_deg_applied ∈ {0,90,180,270}`；90/270 时参考尺寸宽高互换得到 `wh_rot`。
2. `scale_x = image_w / wh_rot_w`、`scale_y = image_h / wh_rot_h`，两轴相对误差必须 <2%（旋转后统一比例缩放）。
3. `scaled=true` 表示 `fx/fy/cx/cy` 已旋转并缩放到编码图像方向；v1.2 颜色内参必须为 true。
4. 主点必须在图像范围内；与图像中心偏差 ≤10%，超过则由 validator 给出 WARN。
5. 畸变系数固定 AR Engine 原生顺序 `k1,k2,k3,p1,p2`；下游若用 OpenCV 顺序必须显式重排。
6. 深度内参同样先方向修正、再按 `depth_wh` 统一缩放。

---

## 五、深度与置信度

### 5.1 能力探测与错误码（不阻塞采集）

- 会话创建时调用 `HMS_AREngine_CheckSupported(ARENGINE_FEATURE_TYPE_DEPTH)`：
  - 支持且用户开启 → `SetDepthMode(AUTOMATIC)`；
  - 不支持或开启失败 → 不启用深度、不阻塞采集，写 `depth_spec.supported/enabled/error_code` 与 `capture_stats.depth_attempts/depth_errors`。
- 每次 `AcquireDepthImage16Bits` 失败要计数并记录错误码；不能忽略返回值。
- 无深度是**正常状态**：采集继续，只是没有深度先验；下游 3DGS 仍可使用 RGB + pose。

### 5.2 深度 PNG

- `depth/*.png`：16-bit 无符号单通道，像素值 = 毫米，`0` 表示无效；范围 0–65535 mm。
- **禁止** `raw & 0x1FFF` / `raw >> 13` 拆包；HarmonyOS 16 位深度没有置信度高位。
- 尺寸从 `ARImage_GetWidth/Height` 读取，不得硬编码 640×480；按 `GetPlaneRowStride/GetPlanePixelStride` 逐行拷贝并处理行 padding。
- 深度图与颜色图方向不同时，深度内参必须按同一规则旋转/缩放。

### 5.3 置信度 PNG

- `confidence/*.png`：8-bit 单通道；AR Engine 原始值 0/1/2 映射为 0/128/255，manifest 写 `confidence_encoding="mapped_0_255"`。
- 置信度尺寸应与深度图一致；逐帧可缺失（采集失败时），缺失时该帧 `confidence_path=null`，但不得伪造 0/128/255。

### 5.4 `dense_points.ply`

- 由每帧 `depth` + `depth_intrinsics` + `pose_c2w_gl` 反投影到 AR Engine 世界系（米制 Y-up）。
- 反投影先在 OpenCV 相机系计算 `(x_cv, y_cv, z)`，再转 GL 相机系 `(x_cv, -y_cv, -z)`，最后乘 `c2w_gl`。
- 采样步长 4 px；只保留深度 0.15–4.0 m 且置信度 ≥128 的像素；颜色从同帧 RGB 最近邻采样。
- 二进制小端 PLY：`x,y,z` float + `r,g,b` uchar + `confidence` float（19 字节/点）；先按 1 cm 体素去重（同体素保留置信度最高点），不做跨帧法线/可见性融合。
- `samples_raw` 记录去重前点数，`num_points` 记录去重后点数；无有效点时不生成 PLY。

### 5.5 `imu.csv` 与时钟对齐

- 由 ArkTS `SensorServiceKit` 在采集期间记录；目标 100 Hz，加速度计与陀螺仪共用一个文件。
- 长格式：`timestamp_ns,sensor,x,y,z`；`sensor` 为 `accel` 或 `gyro`；`timestamp_ns` 为传感器原始时间戳。
- **先启动 IMU 再采首帧**；通过 `setImuStart(imuStartNs)` 传给 native，manifest 写 `imu_spec.start_ns`、`capture_config.imu_start_ns/frame_start_ns/clock_offset_ns/clock_aligned`。
- 传感器与 ARFrame 时间戳可能不是同一时基；`clock_aligned` 只有在实测/对齐后才写 true。下游不得直接把 `imu.csv.timestamp_ns` 与 `frames.jsonl.timestamp_ns` 相减。

---

## 六、坐标系转换

HUAWEI AR Engine 相机系为 OpenGL：`+X` 右、`+Y` 上、`+Z` 向后。COLMAP/OpenCV 为：`+X` 右、`+Y` 下、`+Z` 向前。

$$
\mathbf{S}=\mathrm{diag}(1,-1,-1,1),\quad
\mathbf{T}_{c2w}^{CV}=\mathbf{T}_{c2w}^{GL}\mathbf{S},\quad
\mathbf{T}_{w2c}^{CV}=(\mathbf{T}_{c2w}^{CV})^{-1}
$$

世界系保持 AR Engine 原生米制 Y-up；深度反投影：

$$
\mathbf{p}_{cam}=\left[\frac{(u-c_x)z}{f_x},\frac{(v-c_y)z}{f_y},z\right],\quad
\mathbf{p}_{world}=\mathbf{R}_{c2w}^{CV}\mathbf{p}_{cam}+\mathbf{t}_{c2w}^{CV}
$$

- `pose_c2w_gl` 是 row-major 4×4；`ARPose_GetMatrix()` 原始输出是 column-major，APP 必须转置后写入。
- `q_xyzw` 与 `matrix_4x4` 必须同源；处理 `q`/`−q` 二义性。
- 图像方向：`image_rotation_deg`/`intrinsics.rotation_deg_applied` 描述参考内参到编码图像的旋转（逆时针）；`pose.frame="sensor"` 时下游需自行旋转 pose，`"image"` 时 pose 已同向。该关系必须由 T0 探针确定，不能猜。

---

## 七、四种采集模式协议

### 7.1 模式总表

| 模式 | 适用对象 | 目标/上限帧 | 关键帧（平移/旋转/间隔） | 距离带 | 覆盖完成判定 | 对焦 | 深度 |
|---|---|---:|---|---|---|---|---|
| **object** 物体 | 杯子、手办、鞋、小家具、商品 | 90 / 120 | 2 cm / 3° / 250 ms | 0.40–0.60 m | 方位 ≥330°；12 扇区 × 3 俯仰层 | AUTO | 默认关，探测支持才可选 |
| **portrait** 人像 | 单人/多人合影 | 90 / 120 | 3 cm / 3° / 300 ms | 1.0–1.5 m | 方位 ≥300°；12 扇区 × 2 层；人物保持静止 | AUTO | 关 |
| **room** 房间 | 卧室、客厅、店铺、桌面空间 | 240 / 400 | 10 cm / 8° / 300 ms | 离墙 0.8–1.5 m | 墙面扇区 ≥80% + 回环 | AUTO | 支持则开，不支持不阻塞 |
| **free** 自由 | 熟练用户、复杂场景 | 120 / 300 | 3 cm / 5° / 250 ms | 0.30–2.00 m | 只显示热力/覆盖率，不强制完成 | AUTO（远景可 FIXED） | 可选 |

所有模式：

- 关键帧逻辑必须是 `elapsed >= min_interval_ms && (translation >= t || rotation >= r) && sharp`；不再使用“三项都低才拒绝”的旧逻辑。
- `sharpness < sharpness_threshold`（默认 55）→ `blur=true` 并**拒收**（不入集、不占用帧号）；`mean_luma` 超出 35–235 → `low_light=true`，仍可入集但在 HUD 提示补光。
- 只接受 `TRACKING` 帧；`PAUSED` 时暂停入集并记录 reason；恢复后连续若干帧 TRACKING 且运动低于阈值再继续；单帧平移/旋转跳变作废该段。

### 7.2 开始采集前流程

```text
1. 权限/跟踪就绪：相机权限、IMU 权限、AR 会话 TRACKING
2. 选择采集类型（必须显式选择）：[物体] [人像] [房间] [自由]
3. 模式设置：
   物体：名称（可选）、距离提示、背景建议、深度开关（仅支持时可见）
   人像：人数、隐私同意（未勾选不能开始）、保持静止提示
   房间：房间名、三步法示意、先站中心
   自由：无硬性设置，显示覆盖热力图说明
4. 开始 → 3 秒倒计时 → 采集 → 结束 → 质量报告
```

开始按钮 gating 不能只看 photo stream：

- `tracking == TRACKING` 且稳定（例如连续 10 帧）；
- 清晰度达到阈值（AUTO 对焦已收敛）；
- `mean_luma` 在合理区间；
- 存储空间足够（按模式估算 1440/2K × 目标帧数）；
- 图像源可用：photo stream 或 `AcquireCameraImage` 至少一个；
- 深度开关只在 `depth_supported` 时可见。

### 7.3 物体模式（object）

1. 用户把准星对准物体中心，点“锁定中心”；
2. 准星射线与深度求交（无深度时沿射线取 0.45 m，或用桌面平面）得到 `object_anchor_world_xyz`；
3. 每帧把相机位置换算到 anchor 球坐标：方位 `atan2(x,z)`、仰角 `asin(y/r)`、距离 `r`；
4. HUD 显示 12 个方位扇区 × 3 个俯仰层的环形进度，箭头指向最近的未覆盖扇区；
5. 完成：方位覆盖 ≥330°、每层每扇区均有帧、清晰率 ≥80%，提示“回到起点”后结束。

> 3DGS 会把背景一起重建，不会自动只留物体。App 记录 anchor/半径并引导物体居中；下游可用 anchor + 分割模型裁出物体。**不要向用户承诺“只采物体、背景不进模型”**。

### 7.4 人像模式（portrait）

- 以人物中心为锚点，绕 360°、2 个高度层；距离 1.0–1.5 m。
- 12 扇区 × 2 层，方位 ≥300°，人物保持静止；深度关闭。
- **隐私**：采集前必须明确同意，提示不要拍摄无关人员；导出前再次确认。

### 7.5 房间模式（room）

三步法：

1. **中心环拍**：站房间中央，原地缓慢转一圈，覆盖四周墙面；
2. **贴墙刷墙**：退到墙边，手机对着对面墙，像刷墙一样上下、左右移动，依次四面墙；
3. **自由补拍**：对家具、桌面、角落做细节环绕。

- 离墙 0.8–1.5 m；目标 240 帧、上限 400 帧；关键帧 10 cm / 8° / 300 ms。
- 覆盖：8 方位墙面扇区 ≥80%、地面/天花有覆盖、轨迹回到起点附近形成回环（`loop_closed` 按真实检测写）。
- 清晰率目标 ≥75%（由 T4 真机标定，不作为 v1.2 元数据硬保证）。
- 房间模式不追求“物体轨道”，而是“人在空间里走”，关键帧按平移/旋转和墙面覆盖收。

### 7.6 自由模式（free）

- 用户自定义路径，0.30–2.00 m；目标 120 帧、上限 300 帧；3 cm / 5° / 250 ms。
- 只显示覆盖热力图与清晰率，不强制完成，由用户结束。
- 适合熟练用户；深度可选；仍需遵守清晰度门控与 TRACKING 门控。

---

## 八、拍摄与质量约束

1. **对焦**：object/portrait/room 必须 `ARENGINE_FOCUS_MODE_AUTO`；free 默认 AUTO，远景可选 FIXED 并在 UI 标注。不得把 FIXED 当“锁定当前物体”，它是固定对焦到无穷远。
2. **清晰度门控**：中心 50% ROI、Laplacian 方差（8-bit）；低于阈值拒收；`sharpness`、`mean_luma`、`blur`、`low_light` 逐帧写入。
3. **亮度**：`mean_luma` 超出 35–235 提示补光；AR Engine 不暴露曝光时间，无法锁 AE，只能靠环境光与采集节奏。
4. **距离引导**：物体 0.40–0.60 m、人像 1.0–1.5 m、房间离墙 0.8–1.5 m；深度可用时显示实测距离，否则用文案 + 清晰度反馈。
5. **跟踪门控**：只接受 TRACKING；记录 `tracking.state` 与 `tracking.reason`；PAUSED 段不入集；恢复后稳定窗口；单帧跳变作废该段。
6. **2K 协商**：先请求 2048×1536，失败再请求 1440×1080；两次都失败但 photo stream mode 可用时仍可采集（实际尺寸以 buffer 为准）。首次 photo 回调 2 s 超时 → 本次采集切换到 `AcquireCameraImage`，写 `photo_stream_fallback_reason="callback_timeout"`；回退标志每次 `startCapture` 重置。**“2K photo stream”不是保证**，UI 必须显示实际尺寸与来源。
7. **深度**：能力探测；不支持不阻塞；错误码入 manifest；不得把 AR Engine 深度当几何真值。
8. **拍照与位姿**：photo 回调与 pose 非严格同次曝光；用 `photo_request_ns`/`photo_callback_ns` 关联，下游不得假设严格同帧。
9. **IMU**：先启动 IMU 再采首帧；记录起始时间戳与对齐字段；未对齐时不得把 sensor 时间基当已对齐。
10. **存储/热**：启动前检查剩余空间（400 帧 2K 可能 200 MB+）；长采集提示热降频/分段保存；不可无界增长。
11. **镜头**：采集期间禁止切换镜头；相机分辨率/内参变化会使整段数据作废。
12. **元数据诚实**：photo 来源、回退、2K、深度、延迟、时钟对齐全部按真实值写；缺失字段用 `null`，禁止 0/true 冒充。
13. **隐私**：人像/房间可能拍到隐私内容；需要同意提示、导出前确认，不默认上传。

---

## 九、验收清单

### 9.1 v1.2 验收项（与 optimization §7.4 一致）

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 文件完整 | manifest/frames/images 对应；`frames` 行数 = `num_frames`；无 0 字节 |
| 2 | 图像尺寸 | `image_wh` 与 JPEG 实际尺寸一致；`actual_wh` 与之一致 |
| 3 | 内参 | 方向/缩放可复算；主点与图像中心偏差 ≤10%；靶标重投影 ≤2 px |
| 4 | 位姿 | q 与 R 一致；`RᵀR≈I`、`det≈1`；相邻帧无异常跳变 |
| 5 | 时间戳 | 单调；photo request/callback 可解释；IMU 对齐误差有统计 |
| 6 | 图像质量 | 清晰率 ≥80%；无整段模糊；`mean_luma` 在合理区间；JPEG q≥90 |
| 7 | 覆盖 | 物体：方位 ≥330°、12 扇区 × 3 层；房间：墙面 ≥80%、有回环 |
| 8 | 性能 | 预览 ≥30 fps；update p95 ≤33 ms；采集 ≥3 fps；Stop UI 响应 ≤200 ms |
| 9 | 元数据诚实 | photo/回退/深度/2K 标志与实际一致；缺失字段为 null |
| 10 | 可复现 | validator 通过；golden bundle 可回归 |

### 9.2 工具与命令

```powershell
# 结构校验（v1.1 / v1.2 自适应；v1.1 新规则降级 WARN 并注明 known defect）
python scripts/validate_capture.py <capture_bundle_dir>

# 回归：把 v1.1 降级项升级为错误
python scripts/validate_capture.py <capture_bundle_dir> --strict-v1-2

# validator 自测（合成 v1.2 bundle + 破坏用例 + 旧真机 bundle）
python scripts/test_validate_capture.py

# native 快速语法门禁（不链接、不需要设备）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\syntax_check.ps1

# 完整构建（需要 DevEco SDK）
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build.ps1
```

validator 退出码：`0` 结构通过（允许 WARN）；`1` 校验失败；`2` 参数/路径错误。它不替代重建质量、绝对位姿精度与真机性能评估。

### 9.3 真机测试矩阵

| 用例 | 目的 | 通过标准 |
|---|---|---|
| T0 方向探针 | 确定 intrinsics/pose 与图像方向 | 重投影 ≤2 px；结论写进 manifest |
| T1 物体 1440 回退 | 验证回退路径质量 | 5–10 fps；清晰率 ≥80%；内参可复算；覆盖 ≥330° |
| T2 2K photo | 2048×1536 是否可用 | 成功则 2048 且内参正确；失败则回退诚实、不阻塞 |
| T3 深度探测 | 确认设备深度支持 | 支持则 depth_frames>0 且错误码 0；不支持则 `supported=false` 且采集正常 |
| T4 房间三步 | 验证房间模式 | 墙面覆盖 ≥80%；有回环；无纯旋转退化 |
| T5 长采集/热 | 连续 10 分钟或 400 帧 | 无崩溃；FPS 不持续掉；内存/句柄稳定 |
| T6 低光/运动 | 失焦/模糊门控 | 模糊帧被拒收；提示有效；无整段糊片 |
| T7 Stop/保存 | UI 不卡 | UI ≤200 ms 响应；保存完成提示；帧数保留 |

---

## 十、已知限制

1. **AR Engine 没有 AF/AE/AWB 锁定、对焦距离、AF 状态、曝光/ISO/白平衡接口**。本规范只使用 `focus_mode`（AUTO/FIXED）与清晰度/亮度反馈；不得承诺“点击对焦后锁定 AF/AE/AWB”，也不得伪造相应元数据。
2. **2K photo stream 可能不可用**：2048×1536 只是请求值，设备/系统可能拒绝或回调超时；失败时回退 1440×1080 或 `AcquireCameraImage`，元数据必须如实反映，UI 不得写死“2K”。
3. **深度可能不可用**：AR Engine 深度仅在部分设备支持，且是运动算法估计而非 ToF 真值；弱纹理/反光/暗光下置信度低。无深度不阻塞采集，但下游只能使用 RGB + pose。
4. **IMU 时钟需对齐**：传感器时间戳与 ARFrame 时间戳可能不同域；`clock_aligned=true` 只有在实测/对齐后才允许写；下游必须校验 `imu_start_ns`/`frame_start_ns`/`clock_offset_ns`。
5. **pose 与图像方向关系不能猜**：必须用 T0 方向探针确定 pose 是否要随图像旋转；结论写入 `pose.frame`/`pose_rotation_deg`/`orientation_source`。否则内参正确也可能整批位姿不可用。
6. **阈值需真机标定**：清晰度阈值 55、亮度带 35–235、关键帧阈值、覆盖扇区等都要用 T1–T6 样张校准；不要直接当作绝对质量指标。
7. **photo 与 pose 非严格同帧**：photo 回调只给图像 buffer，没有曝光时间戳；只能用“请求帧时间戳 + 回调延迟”关联，不能假设严格同次曝光。
8. **不得在采集期间切换镜头**：超广角/长焦会改变内参/FOV，整段数据作废；`camera_lens` 固定写后摄主摄。
9. **PLY 不做跨帧融合**：1 cm 体素去重后仅保留单帧反投影点，未做法线/可见性/多帧一致性优化；PAUSED 段与低置信度点依赖上游过滤。
10. **真机验证待执行**：当前完成实现与静态/合成校验；T0–T7（尤其 2K、深度、IMU 时钟、AUTO 对焦对跟踪的影响）必须在 Mate 70 Pro / Pro+ 上实测。设备签名与 HAP 安装步骤见 `docs/device_test.md`。
11. **隐私与合规**：人像/房间采集可能包含个人信息；需要用户同意、导出前确认，不上传默认云。

---

## 十一、版本历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v1.0 | 2026-12-11 | 初版（Android/ARCore/Camera2 混合假设） |
| v1.1 | 2026-12-11 | 改为 C API photo stream；修正深度/置信度；相机元数据可空；增加 photo/pose 关联、矩阵/畸变顺序、`dense_points.ply`（1 cm 体素去重）与 `imu.csv` |
| v1.2 | 2026-12-11 | 内参方向修正 + T0 探针；异步 writer/有界队列/异步 Stop；AUTO 对焦 + 清晰度/亮度门控；四种采集模式协议；深度能力探测与错误码；photo 2K 协商与诚实回退；v1.2 manifest/frames 字段（`capture_mode`/`mode_config`/`capability_probe`/`quality_summary`/`capture_stats` 新字段）；validator v1.2 + `--strict-v1-2` + 自测；删除恒真/伪造字段与 AF/AE/AWB 锁定承诺 |

---

## 附：与冻结契约的对应关系

- NAPI、getStatus、模式参数、manifest/frames 全字段、行为约束与验收：见 [capture_contract_v1.2.md](./capture_contract_v1.2.md) §1–§7。
- 本规范给出**数据格式与协议语义**；实现细节（线程、队列、状态机）若与契约冲突，以契约为准并同时修改 native/ArkTS/validator 三方。
- 下游适配：任何字段改名必须同步 `entry/src/main/cpp`、`entry/src/main/ets`、`scripts/validate_capture.py` 与本规范，禁止单边修改。
