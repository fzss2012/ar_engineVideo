# 华为 Mate 70 Pro（HUAWEI AR Engine）3DGS 采集 APP 输出规范

- **适用管线**：`gsplat-3dgs` / `sam3_allview_v1`（SAM3 蒙版全视角 3D 高斯重建基线）
- **目标设备**：HUAWEI Mate 70 Pro / Mate 70 Pro+（HUAWEI AR Engine + Camera2 / Camera Kit + IMU）
- **版本**：`v1.0`（2026-12-11）

---

## 一、设计目标与优先级分层

相比纯静态照片 + 离线 COLMAP SfM，接入 HUAWEI AR Engine 后可直接解决物体 3DGS 重建中的三大核心痛点：
1. **无纹理/低角度不丢位姿**：利用 VIO/SLAM + IMU 融合，直接稳定输出 360° 低角度侧视（如纯白塑料杯盖）位姿，大幅减少离线位姿锁定的失败风险。
2. **原生真实物理尺度（米制）**：无需额外拍摄卷尺标定照，导出的 `.ply` 天然满足 `1 unit = 1 meter` 且世界系 `+Y` 朝上（重力反方向），可直接对接 Houdini / OpenUSD / 仿真平台。
3. **光滑与中空表面几何先验**：Depth Image + 稠密点云可直接替代或补强稀疏 SfM 初始化点云，并可在后续训练中提供深度/视觉外壳先验。

为平衡 APP 开发成本与重建上限，产物按优先级分为 **P0（必须产出）**、**P1（强烈推荐，显著提质）** 与 **P2（可选扩展）**：

| 优先级 | 产出内容 | 核心作用 |
|---|---|---|
| **P0（必须）** | 高清 RGB 关键帧（`images/`） | 3DGS 外观监督与 SAM3 前景分割的直接输入 |
| **P0（必须）** | 逐帧 AR Engine 相机位姿 + 精确内参（`frames.jsonl`） | 替代或强初始化 COLMAP SfM，提供真实米制尺度与重力方向 |
| **P0（必须）** | 会话元数据与相机/坐标系声明（`manifest.json`） | 防止坐标系、畸变模型、画面旋转与单位歧义 |
| **P1（强烈推荐）** | 逐帧 16-bit 深度图 + 8-bit 置信度图（`depth/`、`confidence/`） | 补齐纯白/低纹理/中空内壁 3D 种子点，剔除反光桌面错误深度 |
| **P1（强烈推荐）** | 融合后的米制点云（`dense_points.ply`）+ 物体中心/桌面锚点 | 一步生成高质量 3DGS 初始点云与自动桌面裁剪平面（`y = y_table`） |
| **P1（强烈推荐）** | 锁定曝光/白平衡/定焦 + 记录每帧曝光元数据 | 消除 Mate 70 Pro 自动曝光漂移导致的跨视角色差与 PSNR 衰减 |
| **P2（可选）** | 高频 IMU 原始日志（`imu.csv`）与 `ARSceneMesh`（`scene_mesh.obj`） | 离线精检运动模糊、重力精细校准、粗网格遮挡剔除 |

---

## 二、标准采集输出目录结构（Capture Bundle）

每次扫描物体导出为一个独立文件夹（或打包为 `.zip` / `.tar` 传输至重建机）：

```text
capture_<object_name>_<YYYYMMDD_HHMMSS>/
├── manifest.json              # [P0] 会话级配置、设备信息、坐标系约定、桌面平面/锚点、锁参信息
├── frames.jsonl               # [P0] 逐帧位姿、内参、畸变、时间戳、跟踪状态、曝光与模糊指标（每行一帧）
├── images/                    # [P0] 高清 RGB 关键帧（000000.jpg 或 000000.png，顺序编号）
│   ├── frame_000000.jpg
│   ├── frame_000001.jpg
│   └── ...
├── depth/                     # [P1] 16-bit 无符号单通道 PNG，单位：毫米 (mm)，0 表示无效
│   ├── frame_000000.png
│   └── ...
├── confidence/                # [P1] 8-bit 单通道 PNG，深度置信度 [0..255]，0=无效，255=最高
│   ├── frame_000000.png
│   └── ...
├── dense_points.ply           # [P1] 扫描结束导出的米制点云（二进制小端 PLY，含 xyz + rgb + confidence）
├── imu.csv                    # [P2] 扫描全程高频 IMU（加速度计 + 陀螺仪，>=100 Hz）
└── scene_mesh.obj             # [P2] 可选 ARSceneMesh 环境/桌面网格
```

---

## 三、核心文件格式与精确 Schema 规范

### 1. `manifest.json`（P0，会话级元信息）

```json
{
  "schema_version": "gsplat_arengine_capture_v1",
  "session_id": "capture_luckin_cup_20261211_153000",
  "created_at_utc": "2026-12-11T06:30:00Z",
  "device": {
    "manufacturer": "HUAWEI",
    "model": "Mate 70 Pro",
    "os_version": "HarmonyOS 5.x / Android",
    "ar_engine_version": "4.x.x",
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
    "notes": "Server converts OpenGL c2w to OpenCV/COLMAP via c2w_cv = c2w_gl @ diag(1, -1, -1, 1)"
  },
  "image_spec": {
    "format": "jpeg",
    "jpeg_quality": 95,
    "width": 2048,
    "height": 1536,
    "color_space": "sRGB",
    "is_undistorted": false,
    "distortion_model": "OPENCV",
    "sensor_orientation_deg": 90,
    "applied_image_rotation_deg": 0
  },
  "depth_spec": {
    "present": true,
    "width": 640,
    "height": 480,
    "min_valid_m": 0.15,
    "max_valid_m": 4.0,
    "aligned_to_rgb_fov": true
  },
  "camera_controls": {
    "ae_locked": true,
    "awb_locked": true,
    "af_locked": true,
    "zoom_ratio": 1.0,
    "locked_exposure_ns": 8333333,
    "locked_iso": 100,
    "locked_focus_distance_diopter": 2.2
  },
  "scene_anchors": {
    "object_anchor_world_xyz": [0.012, -0.345, -0.480],
    "table_plane_y_world": -0.412,
    "table_plane_normal_world": [0.0, 1.0, 0.0],
    "approx_object_radius_m": 0.08
  },
  "num_frames": 60,
  "loop_closed": true
}
```

> **重要字段说明**：
> - `units.depth_type` 必须明确标注 `"planar_z"`（沿相机光轴 Z 的垂直深度，绝大多数深度 API 默认值）或 `"ray_distance"`（到光心的欧氏距离），避免 3D 反投影时产生球面畸变。
> - `scene_anchors.table_plane_y_world` 与 `object_anchor_world_xyz`：如果用户在扫描开始前点击屏幕在桌面物体中心放置一个 `ARAnchor`（并获取对应 `ARPlane` 平面高度 `y`），后端就能**零误差自动定位物体中心并一键切掉桌面**！

---

### 2. `frames.jsonl`（P0，逐帧位姿与内参，每行一个合法 JSON 对象）

```json
{
  "frame_id": 0,
  "image_path": "images/frame_000000.jpg",
  "depth_path": "depth/frame_000000.png",
  "confidence_path": "confidence/frame_000000.png",
  "timestamp_ns": 1733898600123456789,
  "depth_timestamp_ns": 1733898600124100000,
  "tracking_state": "TRACKING",
  "image_wh": [2048, 1536],
  "intrinsics": {
    "fx": 1641.26,
    "fy": 1641.28,
    "cx": 1023.97,
    "cy": 767.98,
    "distortion_coeffs": [0.0911, -0.182, 0.0, 0.0, 0.0]
  },
  "depth_wh": [640, 480],
  "depth_intrinsics": {
    "fx": 512.89,
    "fy": 512.90,
    "cx": 319.99,
    "cy": 239.99
  },
  "pose_c2w_gl": {
    "q_xyzw": [0.123456, -0.456789, 0.089123, 0.876543],
    "t_xyz": [0.0521, -0.1842, -0.0915],
    "matrix_4x4": [
      [0.5761, 0.0812, -0.8133, 0.0521],
      [-0.2441, 0.9682, -0.0548, -0.1842],
      [0.7799, 0.2367, 0.5792, -0.0915],
      [0.0, 0.0, 0.0, 1.0]
    ]
  },
  "camera_meta": {
    "exposure_time_ns": 8333333,
    "iso": 100,
    "wb_gains_rggb": [1.82, 1.0, 1.0, 1.54],
    "focus_distance_diopter": 2.21,
    "lens_aperture": 1.4
  },
  "motion_quality": {
    "gyro_norm_rad_s": 0.12,
    "accel_norm_m_s2": 9.81,
    "sharpness_laplacian_var": 142.5,
    "is_keyframe": true
  }
}
```

#### 关键实现细节（APP 端必读）
1. **原始 `ARPose` 直接导出**：直接从 `ARCamera.getPose()`（或 `getDisplayOrientedPose()`，二者必须在 `manifest.json` 中写明，**强烈推荐直接用 `getPose()` 传感器物理位姿 + 未旋转的传感器原图**，彻底规避屏幕横竖屏旋转带来的内参/旋转错乱！）。
2. **`intrinsics` 必须与实际保存的 `images/frame_*.jpg` 像素坐标系严格对应**：
   - AR Engine 的 `ARCameraIntrinsics.getFocalLength()` / `getPrincipalPoint()` / `getImageDimensions()` 默认对应 AR 纹理分辨率（如 `640×480` 或 `1280×960`）。
   - 如果 APP 将高清 RGB 流（如 `2048×1536`）与 AR 会话分辨率不同步导出，**必须在写入 `frames.jsonl` 时按准确缩放/裁剪公式换算到保存图像像素系**（并确认宽高比一致，避免 16:9 与 4:3 中心裁剪导致 `cx/cy` 或 `fx/fy` 错配）。
3. **优先直接读取畸变系数**：从 Camera2 `LENS_DISTORTION` / `LENS_INTRINSIC_CALIBRATION` 获取出厂标定参数写入 `distortion_coeffs`；若无法获取则置 `[]`，后端可用 COLMAP/OpenCV 做一键内参精修。

---

### 3. `depth/*.png` 与 `confidence/*.png`（P1）

- **深度图（`depth/frame_XXXXXX.png`）**：
  - 格式：**16-bit 无符号单通道灰度 PNG（`CV_16UC1`）**，严禁保存为 8-bit 或 JPEG（会毁掉毫米级精度）。
  - 数值定义：像素值 `d_u16 = round(depth_meters * 1000.0)`，即 **1 像素值 = 1 mm**，最大表示 `65.535 m`；**`0` 表示无效/超出量程**。
  - 来源：HUAWEI AR Engine `ARFrame.acquireDepthImage16Bits()`（注意：AR Engine 原始 16-bit 深度 buffer 中，部分设备低 13 位为深度毫米值、高 3 位为置信度，**APP 端必须按官方文档拆包位掩码 `depth_mm = raw & 0x1FFF`、`conf_3bit = (raw >> 13) & 0x7`** 后分别保存为纯 16-bit 毫米深度图和 8-bit 置信度图！不要直接把带高 3 位掩码的原始 uint16 当深度写出去！）。
- **置信度图（`confidence/frame_XXXXXX.png`）**：
  - 格式：**8-bit 无符号单通道 PNG（`CV_8UC1`）**，`0` = 无效/最低，`255` = 最高（若从 3-bit 拆包则线性映射到 `0..255`，或直接读取 `acquireDepthConfidenceImage`）。

---

### 4. `dense_points.ply`（P1，融合点云）

- 格式：**标准二进制小端（`binary_little_endian 1.0`）PLY**，坐标系与 `frames.jsonl` 的世界系（米制，Y-up）完全一致。
- 必需顶点属性：
  ```text
  property float x
  property float y
  property float z
  property uchar red
  property uchar green
  property uchar blue
  property float confidence
  ```
- 若 AR Engine 仅给出每帧稀疏特征点云（`ARFrame.acquirePointCloud()`，仅含 `x, y, z, confidence` 无颜色），可在 APP 端累计去重，或由后端基于 `depth/` + `confidence/` + `images/` + `SAM3 masks` 自动反投影融合成更干净的纯前景稠密点云（**两者皆可，后端完全支持**）。

---

### 5. `imu.csv`（P2，高频惯性日志）

```csv
timestamp_ns,ax_m_s2,ay_m_s2,az_m_s2,gx_rad_s,gy_rad_s,gz_rad_s
1733898600005000000,0.12,-9.78,0.45,0.012,-0.034,0.008
```
- `timestamp_ns` 必须与 `frames.jsonl` 使用**同一单调时钟源**（`SystemClock.elapsedRealtimeNanos()` / `ARFrame.getTimestampNs()`）。

---

## 四、APP 端拍摄与采集控制硬性约束（避坑清单）

根据此前 `cup` 与 `lid` 实战排查出的核心瓶颈，APP 采集端必须落实以下 6 条约束：

1. **【强烈要求】固定画幅与高分辨率（4:3 全传感优先）**：
   - 推荐输出 **`2048×1536`** 或 **`1920×1440`**（最低不低于 `1440×1080`），JPEG Quality `>= 95` 或 PNG。
   - **禁止**使用 AR Engine 默认 `640×480` 预览图直接训练（微距字迹与细纹理会完全糊掉）。
   - **禁止**触发自动切换超广角微距镜头或数码变焦（必须锁死 `1.0x` 主摄定焦）。
2. **【强烈要求】锁定 AE / AWB / AF**：
   - 扫描开始前点击物体对焦测光一次，随后锁定 **曝光时间（AE）**、**白平衡（AWB）** 和 **对焦距离（AF）**。
   - 之前 Mate 70 Pro+ 自动曝光导致不同角度间存在 `5%–10%` 亮度跳变，锁定后可直接提升重建 PSNR `3–6 dB` 并消除纯白物体灰斑。
   - 若部分机型/AR 会话下无法硬件锁死，必须在 `frames.jsonl` 中逐帧真实记录 `exposure_time_ns`、`iso`、`wb_gains_rggb`。
3. **【必须】同帧严格时间同步**：
   - `image`、`pose`、`intrinsics`、`depth` 必须取自同一个 `ARFrame`（或 Camera2 硬件时间戳对齐 `|t_rgb - t_depth| < 5 ms`）。
   - 仅当 `tracking_state == "TRACKING"` 时才允许落盘关键帧。
4. **【必须】防运动模糊门控 + 智能关键帧抽帧**：
   - **目标帧数**：单个中等物体（如杯子、杯盖）采集 **45–80 张高质量关键帧** 即可达到最优性价比（无需几百上千张冗余帧）。
   - **自动抽帧条件**：相对上一关键帧满足 `(平移 >= 3.5 cm 或 旋转 >= 7°)` **且** 当前 IMU 角速度 `||gyro|| < 0.35 rad/s`（约 `20°/s`），避免甩动造成的拖影废片。
   - **引导轨迹（UI 提示）**：建议 3 层环绕轨道——
     - 第 1 圈：**低仰角平视（5°–15°）** 绕一圈（约 15–20 帧，保侧壁与裙边轮廓）；
     - 第 2 圈：**中仰角（30°–45°）** 绕一圈（约 20–25 帧，保主体纹理与衔接）；
     - 第 3 圈：**高俯角（60°–75°）** 绕一圈（约 15–20 帧，保顶面浮雕或中空杯内壁）；
     - **闭环收尾**：回到起始位置停留 1–2 秒，若 AR Engine 提供了后端更新后的轨迹/锚点，导出最终一致位姿。
5. **【必须】拍摄距离控制在深度有效区间**：
   - 保持手机距物体 **`0.28 m – 0.65 m`**（过近 `< 0.20 m` 会导致 ToF/立体深度失效且出现强烈浅景深虚化；过远则物体占比 `< 5%` 损失微距清晰度）。
6. **【建议】尽量避免深色强反光镜面桌面**：
   - 若不得不在深色反光桌上拍摄白色/浅色物体，APP 端记录的 `table_plane_y_world` + `depth/` 可以帮助后端在 SAM3 之前/之后把桌面反光像素一刀切净。

---

## 五、坐标系转换数学定义（供 APP 与重建端联调对齐）

HUAWEI AR Engine 默认采用 **OpenGL 右手坐标系**，而 COLMAP / OpenCV / `gsplat-3dgs` 采用 **OpenCV 右手坐标系**：

| 轴向 | HUAWEI AR Engine (OpenGL 相机系) | COLMAP / OpenCV / `gsplat-3dgs` 相机系 |
|---|---|---|
| `+X` | 向右 | 向右 |
| `+Y` | **向上** | **向下** |
| `+Z` | **向后（指向拍摄者）** | **向前（指向场景）** |

**标准精确转换公式（服务端统一执行，APP 只需原样输出 OpenGL `c2w`）**：
$$
\mathbf{S} = \mathrm{diag}(1,\,-1,\,-1,\,1), \qquad
\mathbf{T}_{\text{c2w}}^{\text{OpenCV}} = \mathbf{T}_{\text{c2w}}^{\text{GL}} \cdot \mathbf{S}, \qquad
\mathbf{T}_{\text{w2c}}^{\text{OpenCV}} = \left(\mathbf{T}_{\text{c2w}}^{\text{OpenCV}}\right)^{-1}
$$

- 世界坐标系保持 AR Engine 原生 **米制 Y-up（`+Y` 竖直向上）**，无需旋转；转换后的 `.ply` 导出即与 Houdini / OpenUSD（Y-up，1 unit = 1 m）**原生 100% 对齐**！
- **深度图反投影验证公式（OpenCV 相机系）**：
  对于像素 `(u, v)` 处有效深度 $z = d_{\text{u16}} / 1000.0$（单位米）：
  $$
  \mathbf{p}_{\text{cam}} = \begin{bmatrix} (u - c_x) \cdot z / f_x \\ (v - c_y) \cdot z / f_y \\ z \end{bmatrix}, \qquad
  \mathbf{p}_{\text{world}} = \mathbf{R}_{\text{c2w}}^{\text{OpenCV}} \mathbf{p}_{\text{cam}} + \mathbf{t}_{\text{c2w}}^{\text{OpenCV}}
  $$

---

## 六、重建端对接流程与 APP 联调验收标准

### 1. 接入 `gsplat-3dgs`（`sam3_allview_v1`）后的端到端流水线
```text
Mate 70 Pro AR Engine 采集包
  ├─▶ [1] 坐标系转换 (GL c2w -> COLMAP PINHOLE w2c，保留米制真尺度)
  ├─▶ [2] （强烈建议）用 AR Engine 位姿做先验跑快速局部 BA / 位姿精修（将 VIO ~3–8 mm 漂移压至 < 0.5 px 亚像素级！）
  ├─▶ [3] SAM3 分割前景蒙版 + 桌面平面 y_table 自动去桌面反光边
  ├─▶ [4] Depth + Confidence 反投影初始化高密米制前景 points3D.bin（无需担心白塑/中空缺种子点）
  └─▶ [5] 直接运行基线技能：scripts/run_sam3_baseline.py --preset textured_hollow|smooth_solid -> 交付真尺度 model.ply
```

> **特别提醒（为什么仍建议对 AR Engine 位姿做轻量精修）**：
> 手机 AR Engine 的 VIO 位姿在绝对尺度与防丢帧上极强（典型误差 `3–10 mm` / `0.5°–1.5°`），但在 2K 图像中 `3 mm` 误差在 `35 cm` 拍距下约等于 **`10–15 px` 重投影偏差**——直接固定不精修会让微距文字发糊。因此正确用法是：**用 AR Engine 位姿做真尺度初值与 360° 全视角锚定，后端用 COLMAP 位姿先验 BA 或可微 SE(3) 在 1 分钟内把位姿压到 `< 0.5 px` 亚像素精度，同时严格锁定 AR Engine 的真实米制尺度！**

### 2. APP 交付前联调验收清单（8 项必检）

1. **文件完整度**：`manifest.json`、`frames.jsonl`、`images/` 一一对应，零空文件、零缺失帧。
2. **矩阵合法性**：每帧 `pose_c2w_gl.matrix_4x4` 左上 `3×3` 满足正交且 $\det(\mathbf{R}) = +1 \pm 10^{-4}$；`q_xyzw` 与 `matrix_4x4` 一致误差 `< 1e-4`。
3. **时间同步性**：所有关键帧满足 `tracking_state == "TRACKING"` 且 `|timestamp_ns - depth_timestamp_ns| < 10 ms`。
4. **内参一致性**：将 `dense_points.ply` 或单帧深度反投影至相邻 2 帧 RGB，物体边缘对齐误差 `< 20 px`（排除上下颠倒、左右镜像或 `fx/fy` 缩放错位）。
5. **深度位掩码正确**：`depth/*.png` 确认为纯 16-bit 毫米值（物体距离 0.4 m 处像素值约为 `400`，绝不能出现 `8592` 这类未拆高 3 位置信度掩码的异常值）。
6. **真尺度验证**：用反投影点云测量已知物理尺寸物体（如 9.0 cm 杯口），误差应在 **`±3%`（±3 mm）** 以内。
7. **曝光与清晰度**：相邻关键帧主体平均亮度跳变 `< 5%`，无明显拖影模糊帧。
8. **分辨率达标**：`images/` 实际分辨率 `>= 1440×1080`（推荐 `2048×1536` 4:3 原生画幅）。
