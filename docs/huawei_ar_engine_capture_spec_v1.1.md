# HUAWEI AR Engine 3DGS 采集 APP 输出规范 v1.1

- **适用平台**：HarmonyOS NEXT（Stage / ArkTS + NAPI）
- **目标设备**：HUAWEI Mate 70 Pro / Mate 70 Pro+（AR Engine C API 6.0.2(22)+）
- **参考实现**：本仓库 `entry/src/main/cpp/src/capture`（APP v0.1）
- **状态**：实现对齐草案；已通过编译验证，待 Mate 70 Pro 真机验证
- **修订日期**：2026-12-11

> v1.1 相对 v1.0 的关键修正：
> 1. 明确 2K RGB 必须走 **AR Engine C API photo stream**（`ARENGINE_IMAGE_STREAM_MODE_PREVIEW_AND_PHOTO` + `SetPhotoStreamSize` + `AcquireCameraPhotoImage`），不是 ArkTS `acquireCameraImage`，也不是 Camera Kit 并发。
> 2. 删除 13 位深度 / 3 位置信度掩码；HarmonyOS 深度是 **16 位毫米全量程**，置信度独立且只有 0/1/2 三级。
> 3. 相机控制只保留 AR Engine 可提供的 `focus_mode`；AE/AWB/曝光/ISO/白平衡字段允许 `null`。
> 4. 增加 `photo_timestamp_ns`、`photo_callback_latency_ns`、`intrinsics_reference_wh`、`matrix_layout`、`distortion_coeff_order`。
> 5. 明确 photo 回调是异步的，规范不再承诺“photo 与 pose 严格同帧”。

## 一、采集链路（必须固定）

```text
ArkTS UI
  └─ XComponent (SURFACE) + NAPI
       └─ C API AREngine_ARSession
            ├─ SetPreviewSize(1440, 1080)
            ├─ SetImageStreamMode(PREVIEW_AND_PHOTO)
            ├─ SetPhotoStreamSize(2048, 1536)   # 仅 4:3；失败回退 1440×1080
            ├─ SetDepthMode(AUTOMATIC)
            ├─ SetFocusMode(FIXED)
            └─ 每帧：ARSession_Update
                 ├─ 预览：SetCameraGLTexture + GL 背景渲染
                 ├─ 位姿/内参：ARCamera_GetPose / GetImageIntrinsics
                 ├─ 深度：AcquireDepthImage16Bits / AcquireDepthConfidenceImage
                 └─ 拍照：AcquireCameraPhotoImage(callback)
```

**硬性约束**：

- 必须使用 C API/NAPI 创建 AR 会话；ArkTS `ARViewContext` 与 C API 不是同一个会话入口。
- 设备系统必须 ≥ HarmonyOS 6.0.2(22)；低于该版本时 photo stream 不可用，APP 应禁用采集按钮并提示。
- 不允许 Camera Kit 与 AR Engine 同时打开同一后摄；v1.1 不采用该路线。
- photo stream 只支持 4:3；推荐 2048×1536，设备不支持时回退 1440×1080，并写入实际尺寸。

## 二、Bundle 目录

```text
capture_<object>_<YYYYMMDD_HHMMSS>/
├── manifest.json
├── frames.jsonl
├── images/frame_000000.jpg
├── depth/frame_000000.png          # 16-bit 单通道，毫米
├── confidence/frame_000000.png     # 8-bit 单通道，0/128/255
├── dense_points.ply                # depth 反投影点云（可选）
└── imu.csv                         # 加速度计 + 陀螺仪（可选）
```

命名规则：`frame_%06d`，`object` 只允许 `[A-Za-z0-9_-]`，最长 40 字符。

## 三、`manifest.json`

```json
{
  "schema_version": "gsplat_arengine_capture_v1.1",
  "session_id": "capture_cup_20261211_193000",
  "created_at_utc": "2026-12-11T10:30:00Z",
  "ended_at_utc": "2026-12-11T10:32:30Z",
  "duration_ms": 150000,
  "platform": "harmonyos",
  "device": {
    "manufacturer": "HUAWEI",
    "model": "Mate 70 Pro",
    "os_version": "HarmonyOS 6.x",
    "ar_engine_version": "6.x",
    "camera_lens": "rear_wide_1x"
  },
  "units": {
    "pose_translation": "meter",
    "depth_image": "millimeter_uint16",
    "depth_type": "planar_z"
  },
  "coordinate_system": {
    "world_frame": "ar_engine_right_handed_y_up",
    "camera_frame": "ar_engine_opengl_x_right_y_up_z_back",
    "pose_direction": "camera_to_world",
    "quaternion_order": "xyzw",
    "matrix_layout": "row_major",
    "notes": "Server: c2w_cv = c2w_gl @ diag(1,-1,-1,1)"
  },
  "image_spec": {
    "format": "jpeg",
    "jpeg_quality": 95,
    "width": 2048,
    "height": 1536,
    "color_space": "sRGB",
    "is_undistorted": false,
    "distortion_model": "OPENCV",
    "distortion_coeff_order": "k1,k2,k3,p1,p2",
    "source": "arengine_photo_capi",
    "sensor_orientation_deg": null,
    "applied_image_rotation_deg": 0
  },
  "depth_spec": {
    "present": true,
    "width": 640,
    "height": 480,
    "unit": "millimeter_uint16",
    "min_valid_m": 0.0,
    "max_valid_m": 65.535,
    "confidence_encoding": "mapped_0_255",
    "source": "arengine_depth16"
  },
  "camera_controls": {
    "focus_mode": "FIXED",
    "ae_locked": false,
    "awb_locked": false,
    "af_locked": false,
    "metadata_source": "ar_engine"
  },
  "scene_anchors": {
    "object_anchor_world_xyz": null,
    "table_plane_y_world": null,
    "table_plane_normal_world": [0.0, 1.0, 0.0],
    "approx_object_radius_m": null
  },
  "capture_config": {
    "preview_wh": [1440, 1080],
    "requested_photo_wh": [2048, 1536],
    "actual_photo_wh": [2048, 1536],
    "photo_stream_mode": true,
    "min_os_version": "6.0.2(22)",
    "intrinsics_scaled": true
  },
  "point_cloud": {
    "present": true,
    "path": "dense_points.ply",
    "num_points": 120000,
    "source": "depth_backprojection",
    "subsample": 4,
    "min_depth_m": 0.15,
    "max_depth_m": 4.0,
    "voxel_size_m": 0.01,
    "deduplicated": true
  },
  "imu_spec": {
    "present": true,
    "path": "imu.csv",
    "format": "timestamp_ns,sensor,x,y,z",
    "clock": "sensor_ns",
    "target_rate_hz": 100
  },
  "capture_stats": {
    "frames": 60,
    "duration_ms": 18000,
    "photo_latency_ms_avg": 42.5,
    "photo_latency_ms_max": 120.0,
    "depth_frames": 60,
    "confidence_frames": 60,
    "point_samples": 1200000
  },
  "num_frames": 60,
  "loop_closed": false,
  "status": "completed"
}
```

**字段规则**：

- `status`：`recording` / `completed` / `aborted`。
- `device.model` / `device.os_version` 由 APP 通过 `deviceInfo.productModel` / `osFullName` 写入；读取失败时允许 `unknown`。
- `capture_stats` 为采集端 QA 统计；`frames` 应与 `num_frames` 一致，延迟单位 ms。
- `image_spec.width/height` 必须是**实际 photo 尺寸**；`requested_photo_wh` 记录请求值。
- `camera_controls` 中只有 `focus_mode` 是真实可得的；其余字段为 `false`/`null`，不允许伪造。
- `depth_spec.present=false` 时，允许 `width/height=0`，`frames.jsonl` 的深度路径为 `null`。

## 四、`frames.jsonl`

每行一个 JSON 对象：

```json
{
  "frame_id": 0,
  "image_path": "images/frame_000000.jpg",
  "depth_path": "depth/frame_000000.png",
  "confidence_path": "confidence/frame_000000.png",
  "timestamp_ns": 1234567890123,
  "depth_timestamp_ns": 1234567890456,
  "photo_timestamp_ns": 1234567890123,
  "photo_timestamp_source": "frame_request",
  "photo_callback_latency_ns": 38000000,
  "tracking_state": "TRACKING",
  "image_wh": [2048, 1536],
  "intrinsics": {
    "fx": 1641.26,
    "fy": 1641.28,
    "cx": 1023.97,
    "cy": 767.98,
    "distortion_coeffs": [0.0911, -0.182, 0.0, 0.0, 0.0],
    "distortion_coeff_order": "k1,k2,k3,p1,p2",
    "reference_wh": [1440, 1080],
    "scaled": true
  },
  "depth_wh": [640, 480],
  "depth_intrinsics": {
    "fx": 512.89,
    "fy": 512.90,
    "cx": 319.99,
    "cy": 239.99,
    "distortion_coeffs": [0.0911, -0.182, 0.0, 0.0, 0.0],
    "distortion_coeff_order": "k1,k2,k3,p1,p2",
    "reference_wh": [1440, 1080],
    "scaled": true
  },
  "pose_c2w_gl": {
    "q_xyzw": [0.123446, -0.456751, 0.089116, 0.876469],
    "t_xyz": [0.0521, -0.1842, -0.0915],
    "matrix_4x4": [
      [0.5669, -0.2690, -0.7787, 0.0521],
      [0.0434, 0.9536, -0.2978, -0.1842],
      [0.8227, 0.1350, 0.5523, -0.0915],
      [0.0, 0.0, 0.0, 1.0]
    ],
    "matrix_layout": "row_major"
  },
  "camera_meta": {
    "focus_mode": "FIXED",
    "metadata_source": "ar_engine"
  },
  "motion_quality": {
    "is_keyframe": true
  }
}
```

**关键规则**：

- `timestamp_ns`：`ARFrame_GetTimestamp()`，ns；`depth_timestamp_ns`：`ARImage_GetTimestamp()`，ns。
- photo 回调不提供时间戳；`photo_timestamp_ns` 取**发起请求的 ARFrame 时间戳**，并记录 `photo_timestamp_source: "frame_request"` 与 `photo_callback_latency_ns`。下游不得把 photo 当作与 pose 严格同一次曝光。
- `matrix_4x4` 是 **row-major**；`ARPose_GetMatrix()` 原始输出是 column-major，APP 必须转置后写入。
- `q_xyzw` 与 `matrix_4x4` 必须来自同一 pose；验收要求 `max|RᵀR−I| < 1e-4`、`|det−1| < 1e-4`，四元数比较处理 `q`/`−q` 二义性。
- `distortion_coeffs` 顺序固定为 AR Engine 原生 `k1,k2,k3,p1,p2`；下游若用 OpenCV 顺序必须显式重排。
- `intrinsics.reference_wh` 是 AR Engine 内参对应的原始尺寸；`scaled=true` 表示已按实际图像尺寸缩放。缩放只在宽高比误差 <2% 时允许。
- `is_undistorted=false` 表示 JPEG 是原始畸变图；服务端必须先按 `distortion_coeffs` 去畸变，再进入 3DGS/BA。

## 五、深度与置信度

- `depth/*.png`：16-bit 无符号单通道 PNG，像素值 = 毫米，`0` 表示无效；范围 0–65535 mm。
- **禁止** `raw & 0x1FFF` / `raw >> 13` 拆包；HarmonyOS 16 位深度没有置信度高位。
- `confidence/*.png`：8-bit 单通道 PNG；AR Engine 原始值 0/1/2，APP 映射为 `0/128/255`，manifest 记录 `confidence_encoding: "mapped_0_255"`。
- 深度图宽高从 `ARImage_GetWidth/Height` 读取；不得硬编码 640×480。
- 保存时按 `ARImage_GetPlaneRowStride/GetPlanePixelStride` 逐行拷贝，处理行 padding。

### 5.1 `dense_points.ply`

- 由每帧 `depth` + `depth_intrinsics` + `pose_c2w_gl` 反投影到 AR Engine 世界系（米制 Y-up）。
- 反投影先在 OpenCV 相机系计算 `(x_cv, y_cv, z)`，再转 GL 相机系 `(x_cv, -y_cv, -z)`，最后乘 `c2w_gl`。
- 采样步长 4 px；只保留深度 0.15–4.0 m 且置信度 ≥128 的像素；颜色从同帧 RGB 最近邻采样。
- 二进制小端 PLY：`x,y,z` float + `r,g,b` uchar + `confidence` float；先按 1 cm 体素去重（同体素保留置信度最高点），不做额外融合。
- `manifest.point_cloud` 记录 `present/path/num_points/source/subsample/voxel_size_m/deduplicated`；无有效点时 `present=false`、`path=null`。

### 5.2 `imu.csv`

- 由 ArkTS `SensorServiceKit` 在采集期间记录；目标 100 Hz，加速度计与陀螺仪共用一个文件。
- 长格式：`timestamp_ns,sensor,x,y,z`；`sensor` 为 `accel` 或 `gyro`；`timestamp_ns` 为传感器原始时间戳。
- 传感器时间戳与 ARFrame 时间戳可能不是同一时基；manifest 记录 `clock: "sensor_ns"`，下游必须自行确认/对齐，不能直接与 `frames.jsonl.timestamp_ns` 相减。
- `manifest.imu_spec.present=false` 时文件可不存在。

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

## 七、拍摄约束（APP v0.1）

1. **固定对焦**：`ARConfig_SetFocusMode(FIXED)`；不承诺 AE/AWB 锁定，不记录不存在的曝光/ISO/WB。
2. **距离**：单次扫描建议 0.40–0.55 m；v1.1 不再宣称 0.28–0.65 m 全区间都清晰。
3. **关键帧**：相对上一关键帧平移 ≥3.5 cm 或旋转 ≥7°，且距上次采集 ≥250 ms。
4. **跟踪门控**：只接受 `TRACKING`；`PAUSED` 时暂停入集；恢复后需稳定若干帧再继续。
5. **目标帧数**：45–80 帧；三圈轨迹（低/中/高）仍适用。
6. **防模糊**：目标角速度 ≤0.15 rad/s（2K 下约 2 px）；APP 端以清晰度/跟踪状态为主，IMU 为辅。
7. **photo 超时**：2 s 未回调则丢弃该次请求并记录错误，不阻塞下一帧。

## 八、验收清单

| # | 检查项 | 通过标准 |
|---|---|---|
| 1 | 文件完整 | manifest/frames/images 一一对应，无 0 字节；`frames` 行数 = `num_frames` |
| 2 | 矩阵 | `max|RᵀR−I| < 1e-4`，`|det−1| < 1e-4`，q 与 R 一致（处理符号） |
| 3 | 时间戳 | `depth_timestamp_ns` 与 `timestamp_ns` 同源可解释；photo 记录 `frame_request` 与延迟 |
| 4 | 内参 | `reference_wh` 与实际 `image_wh` 关系可复算；缩放仅在同宽高比下发生 |
| 5 | 深度 | 0.4 m 处值≈400；无 13 位掩码；行 stride 正确；置信度只含 0/128/255 |
| 6 | 真尺度 | 已知 9 cm 物体反投影误差 ≤3% |
| 7 | 位姿连续性 | 相邻帧平移/旋转无跳变；`PAUSED` 段未入集 |
| 8 | 图像质量 | 分辨率 ≥1440×1080；主体清晰；无 EXIF 自动旋转导致的位姿错位 |
| 9 | 覆盖 | 方位覆盖 ≥300°，低/中/高三个俯仰层均有帧 |
| 10 | 可复现 | 同一 bundle 经 `validate_capture.py` 通过；下游 adapter 可读取 |

## 九、已知限制（v0.1）

- photo 回调只给 `OH_NativeBuffer`，不提供时间戳/曝光元数据；关联方式为“请求帧时间戳 + 回调延迟”。
- 不支持 AE/AWB 锁定、曝光/ISO/白平衡记录；`camera_meta` 只写 `focus_mode`。
- 深度为 AR Engine 运动算法估计，不是 ToF 真值；弱纹理/反光/暗光下置信度低。
- 2K photo 依赖设备能力；失败时回退 1440×1080。
- `dense_points.ply` 已由 depth 反投影生成；`imu.csv` 已由 ArkTS 记录，但传感器与 ARFrame 时间基需真机确认。
- 尚未在 Mate 70 Pro 真机验证；当前仅完成编译与打包验证。

## 十、版本历史

| 版本 | 日期 | 变更 |
|---|---|---|
| v1.0 | 2026-12-11 | 初版（Android/ARCore/Camera2 混合假设） |
| v1.1 | 2026-12-11 | 改为 C API photo stream；修正深度/置信度；相机元数据可空；增加 photo/pose 关联、矩阵/畸变顺序、`dense_points.ply`（1 cm 体素去重）与 `imu.csv` |
