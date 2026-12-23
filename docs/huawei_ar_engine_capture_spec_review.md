# 《华为 Mate 70 Pro（HUAWEI AR Engine）3DGS 采集 APP 输出规范》评审报告

- **评审对象**：[docs/huawei_ar_engine_capture_spec.md](./huawei_ar_engine_capture_spec.md)（v1.0，2026-12-11，308 行）
- **评审日期**：2026-12-11
- **评审方式**：全文审查 + HarmonyOS AR Engine 5.1/6.x 官方 API 对照 + 示例数值反算 + 工作区代码/工程配置检查
- **评审结论**：**不建议作为开发冻结版直接下发**。文档的管线设计、优先级分层和采集协议整体是成熟的，但它把 **Android AR Engine / ARCore / Camera2 的采集模型**套用到了 **HarmonyOS AR Engine** 上，存在 4 个阻断项。其中深度位掩码和置信度映射按文档实现会**直接污染 P1 数据**；2048×1536 的 P0 图像在 ArkTS API 下**没有可闭环的采集路径**，目前有官方接口支撑的 C API photo stream 路径在规范中完全缺失，异步拍照回调与位姿/内参的同步也未定义。

## 0. 评分与一句话结论

| 维度 | 评分 | 说明 |
|---|---:|---|
| 设计完整性 | 8/10 | P0/P1/P2 分层、bundle 结构、拍摄协议、验收清单都很完整，能看出有真实管线经验 |
| 平台可实施性 | 4/10 | 高清 RGB 需要 C API/NAPI 的 photo stream，规范未提；ArkTS-only 路径只有 640×480 或预览分辨率 |
| 数据契约严谨性 | 5/10 | 字段丰富，但缺机器可读 schema、缺必填/可选/空值约定，且示例本身不满足验收项 |
| 可测试/可验收性 | 5/10 | 8 项验收方向正确，但多数是人工目检，缺少可自动化的 validator 与真值测试 |
| 下游集成可验证性 | 3/10 | 本机未找到 `gsplat-3dgs` / `sam3_allview_v1` 代码或样例包，规范中的 preset、命令行、字段消费方式无法核对 |

**总评：作为设计草案 7/10；作为可直接排期开发的接口契约 4/10。**

## 1. 评审依据与工作区现状

### 1.1 工作区现状

`C:\Projects\ar_engineVideo` 是一个 **HarmonyOS Stage 模型空白模板工程**：

- `build-profile.json5`：`compatibleSdkVersion` / `targetSdkVersion` 均为 `6.1.1(24)`，`runtimeOS: HarmonyOS`；
- `entry/src/main/ets` 下只有 `Hello World` 与默认 `EntryAbility`，无 AR Engine、Camera Kit、IMU、文件导出代码；
- 无 `requestPermissions`（相机/陀螺仪/加速度计）声明；
- 无 `gsplat-3dgs` / `sam3_allview_v1` 代码、样例采集包或 `run_sam3_baseline.py`。

因此本评审只能对**规范本身**和**平台 API 可行性**下结论；凡涉及“下游已支持”“preset 名称”“1 分钟 BA 到 0.5 px”等声明，均属于**未在本次工作区验证**的外部假设。

本报告按工作区实际目标（HarmonyOS Stage/ArkTS，API 24）评估。如果该采集 APP 实际要出 Android 版，则 `Camera2` / `DEPTH16` / `AR Engine 4.x` 的写法需要单独评审；两套平台不能共用同一份字段语义而不加 `platform` 分支。

### 1.2 主要对照资料

- HarmonyOS AR Engine ArkTS API（`acquireDepthImage16Bits`、`acquireDepthConfidenceImage`、`ARCameraIntrinsics`、`ARPose`、`ARConfig` 等）
- HarmonyOS AR Engine 深度估计指南与附录（技术局限/免责声明）
- HarmonyOS AR Engine C API（photo stream：`SetImageStreamMode` / `SetPhotoStreamSize` / `AcquireCameraPhotoImage`；内参尺寸：`ARCameraIntrinsics_GetImageDimensions`）
- HarmonyOS AR Engine 坐标系说明、获取设备位姿指南、管理 AR 会话指南
- AR Engine 常见问题：弱纹理/反光/暗光、遮挡后位姿跳变
- HUAWEI Mate 70 Pro 官方规格（主摄 24.5 mm 等效、f/1.4–f/4.0）
- Android `ImageFormat.DEPTH16` 与 ARCore Raw Depth 的位布局（用于解释规范中 13 位深度/3 位置信度的来源）

> 说明：Huawei 文档站为前端渲染，部分页面正文通过开发者问答/官方 API 摘要核对；关键结论均可在下方“参考资料”中找到对应页面。

## 2. 阻断级问题（必须解决后才能冻结）

### B1. P0 的 2048×1536：ArkTS 路径不可行，规范漏掉了 C API photo stream 这条主路径

**位置**：L18–L26（P0 表）、L83–L93（`image_spec`）、L231–L234（4:3 高分辨率约束）、L301–L308（验收）。

**事实**：

1. 如果只按规范正文提到的 ArkTS 接口实现：`ARFrame.acquireCameraImage()` 起始 26.0.0，目标 API 24 不可用；5.0.5(17) 的 C API 预览流在开发者实测中是 **640×480**（官方回复称 5.1 修复，但未承诺 2K）；ARView 截图是显示分辨率/显示朝向，不是 2K 原图。**按这条路线，2048×1536 确实无法实现。**
2. 规范漏掉了真正可行的那条路：**HarmonyOS AR Engine C API 6.0.2(22)+ 支持 `ARENGINE_IMAGE_STREAM_MODE_PREVIEW_AND_PHOTO`**，配套接口包括：
   - `HMS_AREngine_ARConfig_SetImageStreamMode(..., ARENGINE_IMAGE_STREAM_MODE_PREVIEW_AND_PHOTO)`；
   - `HMS_AREngine_ARConfig_SetPhotoStreamSize(..., width, height)`：**仅支持 4:3**；超出范围时系统自动取设备在 4:3 下的最高分辨率；
   - `HMS_AREngine_ARFrame_AcquireCameraPhotoImage(..., callback)`：通过回调拿到拍照流 `ARImage`；
   - 尺寸可先用 `OH_CameraManager_GetSupportedCameraOutputCapability` 查询。
   本工程目标 API 24（6.1.1）包含 6.0.2(22)，所以 Mate 70 Pro 上 **2048×1536（4:3）在能力上是有可能的**，前提是走 NAPI/C API 并在真机确认。
   部署前提：photo stream 需要设备系统 ≥ 6.0.2(22)；如果现场 Mate 70 Pro 仍停在 HarmonyOS 5.x，则该路径不可用，必须回退到 Camera Kit/离线 SfM。规范应写 `min_os_version`。
3. 这条路径有两个规范没有处理的难点：
   - **异步**：photo 是回调返回，不是 `ARFrame` 同步返回；不能假设“同一个 ARFrame 的位姿 + 同一帧 2K 图”。
   - **时间基**：`ARImage_GetTimestamp` 的官方说明明确“不同来源的图像时间戳可能有不同时基，不应相互比较”；必须记录 photo 时间戳、ARFrame 时间戳，并定义关联/插值规则。
4. Camera Kit 并发仍然是风险，但**不是必须**：如果 photo stream 能稳定出 2K，就不需要 Camera Kit；规范中的“Camera2 / Camera Kit”应删除或降为备选。
5. `ARViewContext` 仍然持有相机并负责预览；C API photo stream 则属于 native AR 会话（C API 示例使用 `XComponent` + GL/`SetCameraGLTexture`），`ARViewContext` 没有公开的 native session handle。两者不是同一个入口；采用 photo stream 意味着 APP 需要走 NAPI + XComponent 架构，不能继续只用 `ARView`。规范必须明确这一点。

**影响**：

- APP 团队按规范正文只接 ArkTS，会停在 640×480/预览分辨率，或者错误地尝试 Camera Kit 并发并撞上相机冲突；
- 规范没有承认“ArkTS ARView”与“C API/XComponent”是两套架构，团队可能在错误的骨架上排期；
- 规范没有规定 photo stream 的配置、回调队列、超时、丢帧策略，P0 的“零缺失帧”无法保证；
- 规范没有定义 photo 与 pose 的时间关联，`frames.jsonl` 的“同帧严格同步”不成立。

**建议**：在规范中增加“采集链路”章节，首选 **C API/NAPI photo stream**：

- 配置顺序：`SetImageStreamMode(PREVIEW_AND_PHOTO)` → `SetPhotoStreamSize(2048,1536)` → 每帧 `AcquireCameraPhotoImage(callback)`；
- 回调中记录 `photo_timestamp_ns`、实际 `width/height`、请求尺寸、`frame_id`、回调耗时；
- photo stream 通常是 YUV_420_888，APP 需要做 YUV→RGB→JPEG（或 PNG）转换，并保证转换不改变几何；验收加入色彩/朝向检查；
- 明确 photo 与 ARFrame 的关联规则（如：以最近时间戳的 ARFrame 位姿为准，差值超过阈值则标记 `pose_interpolated` 或丢弃）；
- 保留 1440×1080 作为设备不支持 2K 时的回退；把 `image_spec.width/height` 写成运行时实测值；
- 删除 Camera2 引用；Camera Kit 只作为“photo stream 不可用时的备选”，并要求先做并发 spike。

> 结论：2K 并非不可行，但**可行路径不在规范里**；不补这条，P0 仍然是空头承诺。

### B2. 深度/置信度编码完全按 Android DEPTH16 写，HarmonyOS 会读错

**位置**：L42–L47（目录说明）、L189–L196（深度/置信度格式）、L305（验收第 5 项）。

**规范原文**：

- `depth/`：16-bit 无符号单通道 PNG，单位 mm，`0` 无效，最大 65.535 m；
- 同段又说：AR Engine 原始 16-bit buffer“低 13 位为深度毫米值、高 3 位为置信度”，要求 `depth_mm = raw & 0x1FFF`、`conf_3bit = (raw >> 13) & 0x7`；
- `confidence/`：8-bit，`0` 无效、`255` 最高，可从 3-bit 线性映射或“直接读取 `acquireDepthConfidenceImage`”。

**事实**：

1. HarmonyOS `ARFrame.acquireDepthImage16Bits()` 的官方定义是：**索引 0 处的单个 16 位平面，每个像素是到相机平面的距离，单位 mm，范围 0–65535 mm（约 65 m）**。这里 **16 位全部是深度**，不存在“高 3 位置信度”。
2. 置信度由独立的 `ARFrame.acquireDepthConfidenceImage()` 返回，官方语义是 **0、1、2 三级**（0 最低、2 最高），宽高与深度图一致，不是 0–255。
3. 规范里的 `8592` 恰好等于 `(1 << 13) | 400`：这是 **Android `ImageFormat.DEPTH16`** 的“高 3 位置信度、低 13 位深度”布局，不是 HarmonyOS 16-bit 深度 API 的布局。ARCore Raw Depth 也是 13 位深度（高 3 位保留），同样不是 HarmonyOS 的格式。
4. 若按规范实现：
   - 所有 < 8.191 m 的深度像素高 3 位为 0，`conf_3bit` 恒为 0 → **置信度图全黑**；
   - > 8.191 m 的深度会被 `& 0x1FFF` 回绕成错误值；
   - 与规范自己写的“最大 65.535 m”自相矛盾（13 位最大只有 8.191 m）。

**影响**：P1 深度/置信度不是“精度略差”，而是**语义错误**；下游若按 0–255 归一化，会把全部置信度当作无效或极低，直接丢弃深度监督/种子点。

**建议**：

- 删除 `& 0x1FFF` / `>> 13` 整段；深度 PNG 直接写 16-bit 毫米值，`0` 无效；
- 置信度二选一并在 manifest 中声明：
  - **原始枚举**：`confidence_encoding: "arengine_enum_0_1_2"`，PNG 里存 0/1/2；
  - **归一化**：`confidence_encoding: "mapped_0_255"`，按 `0→0, 1→128, 2→255` 映射；
- 验收第 5 项改为：0.4 m 处像素值应在 400 附近（如 395–405）；置信度直方图必须出现 0/1/2（或映射后的 0/128/255）；`8592` 不能再作为“未拆包”的证据，因为在 HarmonyOS 上 8592 是合法的 8.592 m；
- `depth_spec.width/height` 改为运行时从 `ARImage.width/height` 读取并写入 manifest，不要硬编码 640×480。

### B3. AE/AWB/AF 锁定与逐帧曝光元数据在 AR Engine 上不可得

**位置**：L102–L110（`camera_controls`）、L164–L170（`camera_meta`）、L235–L238（锁定 AE/AWB/AF）、L245–L249（对焦/距离）。

**事实**：

1. 在相机控制方面，`ARConfig` 只暴露 `focusMode: ARFocusMode`，取值为 **FIXED / AUTO**；没有曝光时间、ISO、白平衡增益、对焦距离（屈光度）的控制或读取接口。
2. `ARCamera` 只暴露 `state`、`stateReason`、`viewMatrix`、`getPose()`、`getDisplayOrientedPose()`、`getProjectionMatrix()`、`getImageIntrinsics()`；没有 `exposure_time_ns`、`iso`、`wb_gains`、`focus_distance`。
3. 规范要求“点击物体对焦测光一次，随后锁定 AE/AWB/AF”，但 AR Engine 只提供固定/自动对焦模式，不提供点按对焦、对焦距离锁定、AE/AWB 锁定。
4. 规范自己写了兜底：“若无法硬件锁死，必须逐帧真实记录 `exposure_time_ns`、`iso`、`wb_gains_rggb`”。但 AR Engine 同样不提供这些元数据；**即使走 C API photo stream，回调也只返回 `ARImage`（图片 + 时间戳）**，没有曝光/ISO/WB；Camera Kit 若不能并发，兜底也不成立。
5. `ARCamera` 的 `getImageIntrinsics()` 与 photo stream 也不包含“这张图是什么传感器模式/曝光参数”的完整上下文，无法替代 Camera Kit 的 `CaptureResult`。

**影响**：

- `manifest.camera_controls` 与 `frames.jsonl.camera_meta` 的多个字段**无法填写真实值**；
- 规范中“锁定后 PSNR +3–6 dB”的可复现前提不存在；
- 若 APP 为了填字段而伪造/估算曝光参数，会污染训练数据的可追溯性。

**建议**：

- 把 `camera_controls` / `camera_meta` 拆成“能力探测后的可选字段”：只保留 `focus_mode: "FIXED" | "AUTO"`（来自 `ARConfig`），其余字段允许 `null`，并增加 `metadata_source: "ar_engine" | "camera_kit" | "unavailable"`；
- 删除“点击对焦后锁定 AE/AWB/AF”的硬性要求，改为“AR Engine 固定对焦；开始前确认目标距离处的对焦质量；AUTO 模式下检测到对焦变化则丢弃该段”；
- 若业务必须锁定曝光/白平衡，必须在规范中把 Camera Kit 自定义采集链路写成独立 profile，并明确它与 AR 位姿的同步方案（目前无公开 API，需华为确认）；在 AR Engine photo stream 路径下，只能接受自动曝光/白平衡，并把 `ae_locked/awb_locked` 置 false、相关数值置 `null`。

### B4. 内参、位姿与拍照流处于不同同步域；ArkTS 还缺参考分辨率

**位置**：L76–L93（坐标系与 `image_spec`）、L154–L162（`pose_c2w_gl`）、L180–L185（“按准确缩放/裁剪公式换算”）。

**事实**：

1. ArkTS `ARCameraIntrinsics` 只暴露 `fx/fy/cx/cy/distortion`，**类型定义没有图像宽高字段**；C API 有 `ARCameraIntrinsics_GetImageDimensions`，但规范没有要求 APP 记录参考分辨率。
2. `ARCamera_GetImageIntrinsics` 是“物理相机离线内参”；photo stream 是 4:3、可配置尺寸。必须验证 `GetImageDimensions` 的宽高与 `SetPhotoStreamSize` 的实际输出一致，否则缩放/裁剪公式没有依据。
3. photo stream 是**异步回调**，且 `ARImage_GetTimestamp` 官方说明“不同来源图像的时间戳可能有不同时基，不应相互比较”；`ARFrame_GetTimestamp` 单位 ns。规范没有 `photo_timestamp_ns`、`pose_timestamp_ns`、`association_method` 字段，无法证明图和位姿是同一次曝光。
4. AR 流可能带 **EIS/AR 裁切**。Mate 70 Pro 主摄官方等效焦距是 **24.5 mm**；规范示例 `fx=1641.26 @ 2048` 反算约 **27.7 mm（按 43.27 mm 对角线）或 28.9 mm（按 36 mm 宽度）**，相当于约 **1.13× 裁切**。如果 photo stream 是全传感器 4:3，`fx` 应接近 1450；示例可能是预览/裁切流的内参，不能直接用于 2K photo。
5. 规范推荐“`getPose()` 传感器物理位姿 + 未旋转的传感器原图”，但 photo stream 的朝向要与 `getPose()` 一致；ARView 是显示朝向，`getDisplayOrientedPose()`/`viewMatrix` 才对应屏幕预览。`getPose()` 与 ARView 截图混用会带来旋转错位。
6. `ARPose.getMatrix()` 返回 **列主序（column-major）** 的 16 个浮点数；规范示例是嵌套的“行”数组，但没有声明 `matrix_layout`。实现者直接把 `getMatrix()` 展平写入，就会得到转置矩阵。

**影响**：

- `intrinsics` 无法证明对应 `images/frame_*.jpg`；
- 验收第 4 项（反投影对齐 <20 px）可能因为裁切/FOV 差异直接失败；
- photo 与 pose 的时间关联不明确，可能出现“2K 图配了相邻帧位姿”；
- 位姿旋转或矩阵转置会造成“上下颠倒/左右镜像/fx/fy 缩放错位”，与规范自己警告的问题一致。

**建议**：

- manifest 增加 `image_source`（`arengine_photo_capi` / `arengine_camera_image_capi` / `arview_snapshot`）、`pose_source`（`getPose` / `getDisplayOrientedPose`）、`intrinsics_reference_wh`、`photo_timestamp_ns`、`pose_timestamp_ns`、`association_method`、`matrix_layout`、`distortion_coeff_order`、`crop`/`eis_enabled`；
- 要求 APP 用 C API 读取 `ARCameraIntrinsics_GetImageDimensions`，并与 `SetPhotoStreamSize` 的实际输出核对；跨流必须重新标定（棋盘格/已知尺寸靶标），不能只按分辨率缩放；
- 若继续用 `getPose()`，必须确认 photo 是传感器原生朝向；若用 ARView/显示流，则改用 `getDisplayOrientedPose()` 并记录每帧显示旋转；
- 示例内参不要写成“看起来像真值”的固定数，标注“示例，需按真机标定”，并给出反算 FOV/等效焦距供核对。

> 说明：photo stream 的 `SetPhotoStreamSize` 支持 4:3，`2048×1536` 在能力上可能成立；但“能力上可能”不等于“规范已定义”，必须用真机确认内参与尺寸。

## 3. 高优先级问题

### H1. 示例四元数与矩阵互相矛盾，且示例矩阵不满足自己的验收项

**位置**：L154–L162（`pose_c2w_gl`）、L302（验收第 2 项）。

按示例 `q_xyzw = [0.123456, -0.456789, 0.089123, 0.876543]` 反算旋转矩阵，与示例 `matrix_4x4` 的 3×3 部分比较：

| 检查项 | 结果 | 验收要求 | 判定 |
|---|---:|---:|---|
| 四元数模长 | 1.000084 | 应接近 1 | 略超，可归一化 |
| q→R 与示例矩阵最大元素差 | **0.3502** | < 1e-4 | **失败** |
| 示例矩阵 `RᵀR` 与单位阵最大偏差 | **0.0180** | < 1e-4 | **失败** |
| 示例矩阵行列式 | **0.999662** | 1 ± 1e-4 | **失败**（偏差 3.38e-4） |

也就是说，**规范自己的示例无法通过规范第 2 项验收**。实现者若照抄示例做单元测试，会把一个非法矩阵当成“正确样例”。

**建议**：

- 用示例四元数重新生成矩阵（或反之），保留 6 位小数，并跑一遍 `RᵀR=I`、`det=1`、q 一致性检查；
- 验收第 2 项明确范数：`max|RᵀR−I| < 1e-4`、`|det−1| < 1e-4`；四元数比较用 `min(||q−q_R||, ||q+q_R||)` 处理符号二义性；
- 增加 `matrix_layout: "row_major"`，并说明 `ARPose.getMatrix()` 原始输出是列主序，APP 必须显式转换。

### H2. 畸变系数顺序、去畸变责任方都没有定义

**位置**：L83–L93（`distortion_model: OPENCV`、`is_undistorted: false`）、L145（`distortion_coeffs`）、L185（“从 Camera2 读取”）。

**事实**：

- HarmonyOS `ARCameraIntrinsics.distortion` 的官方顺序是 **`k1, k2, k3, p1, p2`**（前 3 个径向、后 2 个切向）。
- OpenCV/COLMAP 的 5 参数顺序是 **`k1, k2, p1, p2, k3`**。
- 规范只写 `distortion_model: "OPENCV"`，没有写系数顺序；示例 `[0.0911, -0.182, 0, 0, 0]` 如果按 OpenCV 解释，会把 `k3=-0.182` 当成 `p2=-0.182`，产生明显的切向畸变。
- 规范也没有说谁负责去畸变：APP 保存原图 + 服务端去畸变，还是 APP 保存去畸变图并把 `is_undistorted` 置 true？3DGS 光栅化通常是 pinhole 模型，若直接喂带 `k1=0.09, k2=-0.18` 的原图而不去畸变，边缘会出现明显配准误差。
- “从 Camera2 `LENS_DISTORTION` / `LENS_INTRINSIC_CALIBRATION` 读取”是 Android API；HarmonyOS 没有 Camera2，AR Engine 自己就提供 5 个畸变系数。

**建议**：

- 增加 `distortion_coeff_order: "k1,k2,k3,p1,p2"`（AR Engine 原生）或强制 APP 重排为 OpenCV 顺序，并在 schema 中固定；
- 明确去畸变责任方与产物：若 APP 不去畸变，服务端必须在 BA/训练前去畸变并同步更新内参；若 APP 去畸变，设置 `is_undistorted: true` 且 `distortion_coeffs: []`；
- 用棋盘格/直线靶标做一次“原图 vs 去畸变图”的重投影对比，纳入验收。

### H3. 位姿鲁棒性被高估：弱纹理/反光/遮挡正是 AR Engine 的已知失效场景

**位置**：L11–L14（“无纹理/低角度不丢位姿”）、L229–L253（拍摄约束）、L296–L297（VIO 误差与 BA）。

**事实**：

- Huawei 官方 FAQ 明确：**反光、暗光、弱纹理（单色柜子/桌面/墙面）会导致点云变少甚至没有，平面出现缓慢或无法生成**；建议提示用户移动相机。
- 另一条 FAQ 明确：**摄像头被遮挡一段时间后再放开，位姿可能跳变**；若 `state == PAUSED` 且原因是 `INSUFFICIENT_FEATURES` 或 `EXCESSIVE_MOTION`，建议恢复后**重新初始化 session**，否则会错误匹配旧数据。
- 规范的拍摄对象恰好包括“纯白塑料杯盖”“中空杯内壁”“深色反光桌面”等弱纹理/反光场景；这与“AR Engine 直接解决无纹理位姿”的前提相冲突。
- 规范没有要求逐帧记录 `stateReason`，也没有定义“PAUSED 后多少帧才允许重新入集”“如何检测位姿跳变”“跳变后是否作废整个 session”。验收项只检查 `tracking_state == TRACKING`，无法发现“TRACKING 状态下的跳变”。

**影响**：采集端可能产出“状态都是 TRACKING、但轨迹在某一帧跳了 10 cm”的数据；3DGS 训练表现为整体糊或重影，且很难从日志定位。

**建议**：

- 增加逐帧 `tracking_state_reason`、`relocalization_count`、`pose_jump` 标记；
- 定义入集门控：`PAUSED` 后至少连续 N 帧（如 30 帧）TRACKING 且位移/旋转速度低于阈值才恢复；检测到单帧平移 >2 cm 或旋转 >5° 时作废当前段并要求重新扫描；
- 对弱纹理/反光物体，把“先贴临时纹理标记/在桌面铺哑光纸/增加环境光”写入拍摄前置条件，而不是假设 VIO 一定能扛住；
- 验收增加“轨迹连续性”检查：相邻帧位移/旋转上限、回环前后一致性、与 IMU 积分的一致性。

### H4. 平台与版本信息写错，Android API 名称混入 HarmonyOS 规范

**位置**：L4（`AR Engine + Camera2 / Camera Kit + IMU`）、L64–L70（`os_version: "HarmonyOS 5.x / Android"`、`ar_engine_version: "4.x.x"`）、L185（Camera2）、L223（`SystemClock.elapsedRealtimeNanos()`）。

**事实**：

- 本工程是 HarmonyOS Stage/ArkTS，`runtimeOS: HarmonyOS`，目标 API 24；没有 Android 运行时。
- HarmonyOS AR Engine 的 ArkTS API 起始版本是 **5.1.0(18)**，photo stream 的 C API 起始版本是 **6.0.2(22)**；`ar_engine_version: "4.x.x"` 是 Android AR Engine Server 的版本号习惯，不适用于本工程。
- HarmonyOS 没有 `Camera2`、`SystemClock.elapsedRealtimeNanos()`；对应能力是 `@kit.CameraKit` / `@kit.SensorServiceKit`，时间戳来自 `ARFrame.timestamp`（ns）、`ARImage.imageTimestamp`（ns）、`onFrameUpdate` 的 `sysBootTs`（**us**）。
- `os_version` 同时写 HarmonyOS 和 Android，会让下游无法分支处理，也无法做兼容性校验。

**建议**：

- 明确只支持 HarmonyOS NEXT（或单独出 Android 版规范），`os_version` 写成单值（如 `HarmonyOS 6.1.1`）；
- `ar_engine_version` 改为 5.1.0/6.x 的实际 Kit 版本，并增加 `min_api_level` / `min_arengine_version`；
- 所有 API 名称改为 HarmonyOS ArkTS 名称，并在 manifest 中记录 `capability_probe`（`isARTypeSupported(ARENGINE_FEATURE_TYPE_DEPTH)` 等）。

### H5. 深度被当成 ToF/几何真值，但 HarmonyOS 当前只有运动算法深度

**位置**：L11–L14、L23–L25（深度作用）、L189–L196、L250–L253。

**事实**：

- `ARDepthMode.AUTOMATIC` 的官方说明：深度源通常有“运动算法”和“硬件深度传感器（ToF）”，**目前仅支持运动算法**。
- 官方附录明确：深度估计精度受强光/弱光/反光、透明/镜面/单色物体、硬件差异、动态场景影响，且**不作为质量保证**。
- 规范却写“Depth + 稠密点云可直接替代或补强稀疏 SfM 初始化”“补齐纯白/低纹理/中空内壁 3D 种子点”“ToF/立体深度失效”等，属于对能力的高估。

**建议**：

- 把 P1 深度的定位改为“**可选的、带置信度的运动估计深度先验**”，不是几何真值；
- 明确置信度过滤阈值、多视一致性剔除、与 RGB 边缘对齐检查；
- 在规范中引用官方免责声明，并要求做 A/B：有深度种子 vs 无深度种子的 3DGS 指标对比；若没有稳定增益，P1 降为 P2；
- 删除“ToF”相关表述，避免误导实现者以为 Mate 70 Pro 的 AR 深度是硬件深度。

## 4. 中优先级问题

### M1. 防模糊门控过松：0.35 rad/s 在 2K 下约 4.8 px 拖影

**位置**：L242–L244。

按 `fx=1641`、曝光 8.33 ms 估算，纯旋转造成的像移约为：

`0.35 rad/s × 0.00833 s × 1641 px ≈ 4.8 px`

这还没有算平移分量和手持抖动。规范一边要求“微距字迹/细纹理清晰”，一边允许 ~5 px 的运动模糊，门槛偏松。

**建议**：把陀螺门限降到 `≤0.10–0.15 rad/s`（约 1.4–2.1 px），或保留 0.35 但增加逐帧 `sharpness_laplacian_var` 下限与“连续两帧清晰”条件；曝光时间未知时，用清晰度而非仅 IMU 门控。

### M2. 固定对焦 + 0.28 m 最近距离与景深不匹配

**位置**：L235–L238（锁定 AF）、L250–L251（0.28–0.65 m）。

以 Mate 70 Pro 主摄 24.5 mm 等效、f/1.4、2K 下 2 px 弥散圆粗略估算，固定对焦在 0.45 m 时：

| 拍摄距离 | 景深（约） | 对 16 cm 深物体的影响 |
|---:|---:|---|
| 0.28 m | ~49 mm | 前后表面明显出焦 |
| 0.45 m | ~129 mm | 基本覆盖，边缘略软 |
| 0.65 m | ~275 mm | 足够 |

若在 0.28 m 对焦，景深更浅；规范却允许 0.28–0.65 m 的整个区间。AR Engine 又只能 FIXED/AUTO，不能设置对焦距离，实际固定焦点未必落在 0.45 m。

**建议**：

- 把单次扫描的物距限制在 0.40–0.55 m（推荐 0.45 m 附近），或按物距分档做对焦锁定；
- 若必须覆盖 0.28 m，增加 focus bracketing 或使用微距长焦（但会改变 FOV/内参，需单独标定）；
- 在验收中加入“对焦清晰度”：主体 ROI 的 Laplacian 方差下限，或与中心对焦帧的清晰度比值。

### M3. 时间戳时钟域混用，示例值不是单调时钟

**位置**：L136–L137（`timestamp_ns`）、L217–L223（IMU 同一时钟）、L303（<10 ms）。

**事实**：

- `ARFrame.timestamp` 单位 ns；`ARImage.imageTimestamp` 单位 ns；`onFrameUpdate` 的 `sysBootTs` 单位 **us**；IMU 传感器时间戳是另一套时钟域。`ARImage_GetTimestamp` 的官方说明还特别指出：**不同来源的图像时间戳可能有不同时基，不应相互比较**。
- 示例 `1733898600123456789` 解析为 **2024-12-11T06:30:00.123Z**，而 `created_at_utc` 是 **2026-12-11**；它更像 Unix epoch 纳秒，而不是 AR Engine 的 boot 单调时钟（通常 ~1e13–1e14 量级）。这与规范“必须使用同一单调时钟源”的要求矛盾。
- 规范没有要求记录 `clock_domain` / `utc_offset` / `boot_to_utc` 映射，IMU CSV 与 AR 帧的对齐没有可验证依据。

**建议**：

- 明确 `timestamp_ns` 取自 `ARFrame.timestamp`，`depth_timestamp_ns` 取自 `ARImage.imageTimestamp`，并增加 `clock_domain: "system_boot_ns"`、`capture_start_utc`；
- 若用 `sysBootTs`，在 manifest 标注单位 us 并做 ×1000 转换；
- IMU 行增加 `ar_frame_timestamp_ns` 或记录 `sensor_clock_offset_ns`，验收只检查相对差，不假设 epoch。

### M4. Schema 缺口：必填/可选/空值、流来源、矩阵布局、EXIF 朝向未定义

**位置**：L57–L119（manifest）、L128–L177（frames）。

具体缺口：

| 缺口 | 影响 |
|---|---|
| `depth_path`/`confidence_path` 在 P1 缺失时没有 `null`/省略约定 | 解析器无法区分“无深度”和“文件缺失” |
| 正文要求 manifest 写明 `getPose()` 还是 `getDisplayOrientedPose()`（L181），但 schema 没有 `pose_source` 字段 | 位姿语义不可追溯 |
| 没有 `image_source`、`intrinsics_reference_wh`、`crop`/`eis_enabled` | 内参与图像对应关系不可验证 |
| 没有 `matrix_layout`、`distortion_coeff_order` | 转置/系数顺序错误无法自动发现 |
| 没有 `exif_orientation` / “是否剥离 EXIF” | PIL/ffmpeg/COLMAP 可能自动旋转，导致图像与位姿错位 |
| 没有 `app_version`、`device_capabilities`、`depth_supported` | 复现和降级策略缺失 |
| `image_spec.applied_image_rotation_deg` 是会话级常量，但屏幕旋转可能逐帧变化 | 横竖屏切换时旋转信息不足 |
| `tracking_state` 未枚举取值（`TRACKING/PAUSED/STOPPED`?） | 跨端解析歧义 |

**建议**：提供 `schema/manifest.schema.json` + `schema/frame.schema.json`，明确 required/optional/nullable/enum，并在 CI 中用 JSON Schema 校验；所有“流来源”和“布局”字段进入 P0。

### M5. 未定义 AR Engine 对象的释放生命周期

**位置**：全文；L130–L177 的逐帧示例、L180–L185 的实现细节。

`ARFrame`、`ARImage`、`ARPose`、`ARAnchor`、`ARSceneMesh`、`ARPlane` 都有显式 `release()`/`release(): Promise<void>`；在 30 fps 下逐帧获取 `getFrame()`、`acquireDepthImage16Bits()`、`acquireDepthConfidenceImage()`、`getPose()` 却不释放，会快速耗尽 native 资源，表现为掉帧、相机不可用或 `1009200008 Resource exhausted`。

**建议**：在规范中加入“每帧 finally 释放”伪代码，并要求 `ARViewContext.pause/resume/destroy` 与前后台生命周期绑定；验收增加“连续采集 10 分钟内存/句柄不增长”。

### M6. 深度保存没有处理 rowStride/pixelStride，容易写出花屏/错位 PNG

**位置**：L191–L196。

`ARImage.planes[0]` 是 `ImageComponent`，包含 `rowStride`、`pixelStride`、`buffer`；官方深度示例把 `buffer` 转成 `Int32Array` 再按 `height*width/2 + width/2` 取中心点，这种写法只有在“每个像素占 4 字节/或每 32 位打包两个 16 位深度”时才成立。规范只写“16-bit 单通道 PNG”，没有要求：

- 检查 `planes[0].pixelStride` 是否等于 2；
- 按 `rowStride` 逐行拷贝（行尾可能有 padding）；
- 处理 YUV_420_888 多平面（`acquireCameraImage` 时）与 DEPTH16 单平面的差异；
- 用 `Uint16Array` 而不是 `Int32Array` 解释 16-bit 深度。

**建议**：在 APP 实现要求中写明按 `rowStride/pixelStride` 读取、逐行写入 `Uint16Array`，并用合成深度图（已知梯度）做单元测试；验收增加“深度图与 RGB 边缘对齐”的可视化检查。

### M7. 验收项偏人工、缺少真值与自动化

**位置**：L299–L308。

问题：

- 第 2 项矩阵检查的阈值与示例冲突（见 H1）；
- 第 4 项“反投影边缘对齐 <20 px”与第 6 节“BA 到 <0.5 px”相差 40 倍，且“物体边缘”没有标注规范，无法自动判定；
- 第 5 项以 `8592` 为异常值，前提错误（见 B2）；
- 没有检查 EXIF 朝向、置信度分布、深度-RGB 对齐、轨迹连续性、覆盖角度、重复帧；
- 没有真值：位姿漂移、尺度误差、FOV/裁切误差都没有 ground truth 测试方法；
- 没有规定验收环境（光照、桌面材质、物体类型）和通过/失败样本量。

**建议**：把验收拆成“自动 validator + 真机抽检 + 已知尺寸/轨迹真值”三层；提供 `validate_capture.py`（或等价工具）和 3 个 golden bundle（正常/无深度/低纹理失败）；在采集端 UI 实时显示覆盖率、模糊、跟踪状态，而不是事后才发现废片。

## 5. 低优先级与编辑问题

| ID | 位置 | 问题 | 建议 |
|---|---|---|---|
| L1 | L38–L44 | 目录说明写 `000000.jpg`，示例写 `frame_000000.jpg`，命名不一致 | 统一为 `frame_%06d.jpg`，并规定 `object_name` 只允许 `[a-z0-9_-]` |
| L2 | L124、L274、L290 | “零误差自动定位物体中心”“100% 对齐 Houdini/OpenUSD”“1 分钟 BA 到 <0.5 px”属于营销式断言 | 改为可测指标/条件，注明前提与验证方法 |
| L3 | L118、L175 | `loop_closed: true`、`is_keyframe` 无 API 依据/语义 | 删除 `loop_closed` 或改为 `relocalization_events`；若只导出关键帧，`is_keyframe` 恒真，建议去掉或定义“候选帧” |
| L4 | L48、L200–L213 | `dense_points.ply` 实际来自 AR 稀疏点云或后端融合，命名误导 | 改名 `points.ply` 或明确 `point_source: "ar_feature" / "depth_fusion"` |
| L5 | 全文 | 没有 JSON Schema 文件、样例 bundle、validator、版本迁移说明 | 增加 `schema/`、`samples/`、`validate_capture.py`，CI 校验 |
| L6 | L286–L297 | 下游 `gsplat-3dgs` / `sam3_allview_v1` 的 preset/CLI/字段消费未验证，且没有 adapter 接口 | 固定管线 commit/版本，给出 `capture bundle → COLMAP/gsplat` adapter 的命令与验收；否则 P0/P1 只是单端承诺 |
| L7 | L231–L234 | “禁止 640×480 预览图训练”正确，但没有给出替代链路的可执行方案 | 与 B1 合并，写出具体采集 API、分辨率、回退策略 |

## 6. 建议的 v1.1 修订清单（按顺序）

| 优先级 | 修订项 | 产出/验收 |
|---|---|---|
| P0-1 | 采用 C API/NAPI photo stream（6.0.2+），实测 2048×1536 与 1440×1080 回退 | 真机 10 分钟连续采集，记录实际分辨率、回调耗时、帧率、发热、丢帧；更新 P0 分辨率 |
| P0-2 | 重写深度/置信度章节 | 删除 13 位掩码；定义 0/1/2 枚举映射；样例 bundle 的深度图能被 validator 正确读取 |
| P0-3 | 重写相机控制/元数据章节 | 明确可用字段与 `null` 语义；删除不可实现的锁定承诺 |
| P0-4 | 定义“流来源—内参—位姿—图像”的一一对应，含 photo/pose 时间关联 | 棋盘格标定 + 反投影 <2 px（去畸变后）；manifest 含 `intrinsics_reference_wh`、`photo_timestamp_ns`、`association_method` |
| P0-5 | 修正示例四元数/矩阵、布局、畸变顺序 | 示例通过 `RᵀR`/det/q 一致性检查；schema 固定 `matrix_layout` 与 `distortion_coeff_order` |
| P1-1 | 增加跟踪门控与跳变检测 | 弱纹理/遮挡场景采集测试；PAUSED 后 N 帧恢复；跳变段作废 |
| P1-2 | 增加自动 validator 与 golden bundle | CI 跑通正常/无深度/低纹理三套样例 |
| P1-3 | 补齐 EXIF/旋转/时间戳时钟域 | 图片与位姿无旋转错位；IMU 与 AR 帧可对齐 |
| P2-1 | 与下游管线对齐 adapter 契约 | `run_sam3_baseline.py` 能消费 bundle，产出可复现的 model.ply |
| P2-2 | 清理营销式断言与命名 | 文档中的每个数字都有测试方法或标注“示例/假设” |

## 7. 数值复核附录

### 7.1 示例位姿

- `q = [0.123456, -0.456789, 0.089123, 0.876543]`，`||q|| = 1.000084`；
- 由 q 反算 R 与示例矩阵最大元素差 **0.3502**；
- 示例矩阵 `max|RᵀR − I| = 0.0180`，`det = 0.999662`；
- 结论：示例矩阵不是合格旋转矩阵，示例 q 与矩阵不是同一姿态。

### 7.2 深度编码

- `8592 = 0x2190`；`8592 & 0x1FFF = 400`；`(8592 >> 13) & 0x7 = 1`；
- 即 `8592 = 400 | (1 << 13)`，正是 Android DEPTH16 的“置信度 1 + 深度 400 mm”；
- HarmonyOS 16-bit 深度 API 的 16 位全部是深度，最大 65535 mm；13 位掩码最大 8191 mm，与规范“65.535 m”矛盾。

### 7.3 FOV / 等效焦距 / 裁切

- `fx=1641.26 @ 2048` → 水平 FOV ≈ **63.92°**，垂直 FOV ≈ **50.15°**；
- 按 43.27 mm 对角线折算，等效焦距 ≈ **27.74 mm**；按 36 mm 宽度折算 ≈ **28.85 mm**；
- Mate 70 Pro 主摄官方等效焦距 **24.5 mm**；示例相当于约 **1.13× 裁切**。这提示“AR 流 EIS/AR 裁切”与“全传感器拍照”不是同一 FOV，不能直接按分辨率缩放内参。

### 7.4 重投影与模糊

- 3 mm / 0.35 m × 1641 px ≈ **14.07 px**，规范“10–15 px”正确；
- 0.35 rad/s × 8.333 ms × 1641 px ≈ **4.79 px**，说明 0.35 rad/s 门控偏松；
- 0.45 m 处 f/1.4、2 px 弥散圆景深约 **129 mm**；0.28 m 处约 **49 mm**（假设 6.56 mm 物理焦距、1/1.3" 4:3 传感器，仅作量级参考）。

### 7.5 时间戳

- `1733898600123456789 ns` = **2024-12-11T06:30:00.123Z**；
- `created_at_utc` = **2026-12-11T06:30:00Z**，相差一年；
- 该值更像 Unix epoch 纳秒，不是 AR Engine boot 单调时钟；示例应改为真实 boot ns 或明确时钟域。

## 8. 值得保留的优点

1. **P0/P1/P2 分层**和 bundle 目录结构清晰，能让 APP、算法、数据三方快速对齐。
2. **`planar_z` vs `ray_distance`** 的提醒非常关键，能避免深度反投影的球面化错误。
3. **GL→OpenCV 的 `S = diag(1,−1,−1,1)` 右乘公式**正确；世界系保持米制 Y-up 的选择也合理。
4. **拍摄协议**（三圈轨道、45–80 帧、3.5 cm/7° 抽帧、闭环收尾）有实操价值。
5. **验收清单的结构**（完整性/矩阵/时间/内参/深度/尺度/曝光/分辨率）方向正确，只需把阈值和真值补齐。
6. **“3 mm @ 35 cm ≈ 10–15 px”** 的推理正确，说明作者理解位姿误差如何传导到 2K 图像；这也是“必须做 BA 精修”的合理动机。

## 9. 未验证/需外部确认的事项

1. **`gsplat-3dgs` / `sam3_allview_v1` 的实际接口**：本机未找到代码与样例包；规范中的 preset、`scripts/run_sam3_baseline.py`、`points3D.bin` 初始化能力均未核实。
2. **C API photo stream 在 Mate 70 Pro/Pro+ 上的实际能力**：需实测 2048×1536 是否被 `SetPhotoStreamSize` 接受、回调延迟/丢帧、photo 与 depth 是否可同时开启、photo/ARFrame 时间戳是否同基；Camera Kit 并发只作为备选 spike，并记录错误码（如 7400107 Camera Conflict）。
3. **Mate 70 Pro 的 AR Engine 深度/网格能力**：需用 `arViewController.isARTypeSupported` 在目标机实测；规范应把“能力探测失败”作为一等公民。
4. **AR photo stream 的真实分辨率与裁切**：需读取 `ARImage.width/height`、`ARCameraIntrinsics`、`getProjectionMatrix` 反算 FOV，与 C API photo stream 的 2K 图对比，确认是否同一 FOV。
5. **深度估计在纯白/中空/反光物体上的实际增益**：需 A/B 实验；在无数据前不应把 P1 写成“必须/显著提质”。

## 10. 参考资料

- HarmonyOS AR Engine ArkTS API（`arEngine`）  
  https://developer.huawei.com/consumer/cn/doc/harmonyOS-references/arengine-api-arengine
- HarmonyOS AR Engine 深度估计指南（ArkTS）  
  https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arengine-get-depth
- HarmonyOS AR Engine 附录（深度/高精几何重建技术局限与免责声明）  
  https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arengine-appendix
- HarmonyOS AR Engine 坐标系说明  
  https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arengine-coordinate
- HarmonyOS AR Engine 管理 AR 会话（`ARViewContext`）  
  https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arengine-arsession
- HarmonyOS AR Engine 常见问题：弱纹理/反光/暗光无法识别平面  
  https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arengine-faq-3
- HarmonyOS AR Engine C API（`SetImageStreamMode` / `SetPhotoStreamSize` / `AcquireCameraPhotoImage` / `ARImage_GetTimestamp` / `ARCameraIntrinsics_GetImageDimensions`）  
  https://developer.huawei.com/consumer/cn/doc/harmonyOS-references/arengine-capi-arengine
- Huawei 开发者问答：纯血鸿蒙 AR Engine 如何获取高清图像（5.0.5 实测 640×480）  
  https://developer.huawei.com/consumer/cn/forum/topic/0202190984360416220
- Huawei 开发者问答：AR Engine 操作 Camera 时三方应用能否同时使用  
  https://developer.huawei.com/consumer/cn/forum/topic/41598731
- HUAWEI Mate 70 Pro 规格参数（主摄 24.5 mm 等效）  
  https://consumer.huawei.com/cn/phones/mate70-pro/specs/
- Android `ImageFormat.DEPTH16`（高 3 位置信度、低 13 位深度）  
  https://developer.android.com/reference/android/graphics/ImageFormat#DEPTH16
- ARCore `ArFrame_acquireRawDepthImage16Bits`（高 3 位保留、13 位深度）  
  https://developers.google.com/ar/reference/c/group/ar-frame

---

**评审人结论**：这份规范最值得肯定的地方是“把 3DGS 采集当成数据契约来设计”，而不是只列 APP 功能。当前最需要做的不是补更多字段，而是先做一次**C API photo stream 真机采集链路 spike**，把“图像从哪来、内参对应哪条流、深度到底是什么编码”这三件事钉死；否则后续 schema、验收、管线对接都会建立在错误前提上。
