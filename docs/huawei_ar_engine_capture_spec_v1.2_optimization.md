# AR 3DGS 采集 App 真机问题评估、代码审查与 Spec v1.2 优化建议

- 文档日期：2026-12-11
- 评估对象：`docs/device_test_findings.md`、`docs/huawei_ar_engine_capture_spec_v1.1.md`、本仓库 `entry/src/main` 采集链路
- 目标设备：HUAWEI Mate 70 Pro+（PLA-AL10，OpenHarmony-7.0.0.111 / API 26）
- 范围：只讨论“用当前 App 采集高质量 3DGS 输入数据”；不讨论端侧/云端重建算法本身
- 结论：当前 App 已能打通 RGB + 位姿采集，但还不足以稳定产出高质量 3DGS 数据。必须先解决 4 个 P0：内参方向错配、同步编码写盘导致的低帧率、固定焦点导致的失焦、缺少采集模式选择。2K photo 与深度是 P1 能力问题；即使继续不可用，只要回退路径与元数据诚实，仍可先做 1440×1080 的高质量采集。

## 0. 结论摘要（先看这里）

### 0.1 四个 P0

| ID | 问题 | 关键证据 | 对 3DGS 的影响 | 建议 |
|---|---|---|---|---|
| P0-1 | 内参方向与图像方向错配 | 帧文件 `image_wh=[1440,1080]`，但 `intrinsics.reference_wh=[1080,1440]`、`scaled=false`、`cx=539.09, cy=726.86` | 相机模型错误，COLMAP/3DGS 训练无法正确收敛，重投影整体偏移 | 按图像与内参参考尺寸的旋转关系变换 `fx/fy/cx/cy`，再做统一缩放；每帧写入 `rotation_deg_applied` 与 `reference_wh`；用靶标重投影验收 |
| P0-2 | 采集时同步做 YUV→RGB、JPEG/PNG 编码和写盘 | `capture_app.cpp:526-565` 回退路径在 AR 更新线程同步写；`capture_writer.cpp:217-247` 每帧 JPEG + JSONL flush；`task_queue.h:36-41` 队列无界 | 实测 73 帧/27.45 s，帧间隔中位数 366.9 ms，约 2.7 fps；预览被拖到同一节奏 | 采集与写盘解耦：有界 writer 队列 + 独立编码线程；更新任务“只保留最新一帧”；编码移出 AR 线程 |
| P0-3 | 固定焦点（FIXED）导致近距失焦 | `capture_app.cpp:172` 固定 `ARENGINE_FOCUS_MODE_FIXED`；AR Engine 同源枚举注释为“固定对焦到无穷远”；样张 frame 000000/000040 整体模糊 | 物体细节丢失，3DGS 高频细节变糊，模糊帧污染训练 | 物体/房间模式默认 `AUTO`；实时清晰度评分 + 模糊帧拒收；引导 0.4–0.6 m；不要承诺 AF/AE 锁定 |
| P0-4 | 没有采集模式选择，房间采集不可用 | `Index.ets:392-421` 只有物体名称输入和开始按钮；`capture_app.cpp:353-392` 覆盖角按首帧位移近似；`maxFrames=120` | 用户不知道该怎么扫；房间/自由视角得到错误引导；bundle 没有 `capture_mode`，下游无法判定质量目标 | 开始前选择 物体 / 人像 / 房间 / 自由；每种模式独立路径、关键帧阈值、覆盖判定、元数据与验收 |

### 0.2 建议先做的决策

1. **模式先行**：把“采物体还是采房间”做成开始采集前的第一屏选择，而不是让用户在同一个“环绕物体”流程里猜。参考 Remy 的物体/人像/室内/自由四分法（见第 6 节）。
2. **对焦默认 AUTO**：AR Engine 只提供 FIXED/AUTO，且没有对焦距离、AF 状态、AE/AWB 锁定接口；近距采集继续用 FIXED 必然失焦。用清晰度评分兜底，而不是假设能锁焦。
3. **采集与写盘解耦**：AR 更新线程只做 `Update`、取图、拷贝原始平面；编码、JPEG/PNG、JSONL、PLY 全部移到 writer 线程。更新队列改为“最新一帧”语义，禁止无限堆积。
4. **内参按方向修正**：先旋转到图像方向，再统一缩放；不要用宽高比 2% 的检查直接把错配放过。每帧记录 `reference_wh`、`image_wh`、`rotation_deg_applied`、`scaled`。
5. **元数据诚实**：2K/深度/photo stream 是否真的可用，必须写实际值；回退路径也要写 `source`、`fallback_reason`、`actual_wh`，不能在 UI 或 manifest 里继续写“2K photo stream”。
6. **停止异步化**：`stopCapture` 不在 UI 线程等待 photo 回调、不在 UI 线程排序 150 万点 PLY；立即返回路径，后台完成后再出质量报告。

### 0.3 目标指标

| 指标 | 当前 | 目标 |
|---|---:|---:|
| 预览帧率（采集中） | 约 2.7 fps（被写盘阻塞） | ≥30 fps，理想 60 fps |
| AR 更新耗时 p95 | 未统计，推测 >300 ms | ≤33 ms |
| 采集关键帧率（物体） | 约 2.7 fps | 5–10 fps |
| 采集关键帧率（房间） | 不可用 | 3–6 fps |
| UI 卡顿 | Stop 时可能 2 s+ | 单次 ≤200 ms |
| 清晰帧通过率 | 未统计，样张偏糊 | ≥80% |
| 内参重投影误差 | 未验证，主点明显错 | ≤2 px（去畸变后） |
| 物体覆盖 | 方位提示 125°（近似） | 方位 ≥330°，12 扇区 × 3 俯仰层 |
| 房间覆盖 | 无 | 墙面扇区 ≥80%，有回环 |

## 1. 评估范围与证据

### 1.1 审查对象

| 类别 | 内容 |
|---|---|
| 真机发现 | `docs/device_test_findings.md`（2026-12-11，80 行） |
| 现行规范 | `docs/huawei_ar_engine_capture_spec_v1.1.md`（320 行） |
| 历史评审 | `docs/huawei_ar_engine_capture_spec_review.md`（对 v1.0 的评审，477 行） |
| 采集 Core | `capture_app.cpp/.h`、`capture_writer.cpp/.h`、`image_utils.cpp/.h`、`capture_types.h` |
| 渲染/生命周期 | `capture_render_manager.cpp`、`RenderContext.cpp`、`RenderSurface.cpp`、`task_queue.h`、`napi_manager.cpp` |
| UI/IMU | `Index.ets`、`ImuRecorder.ets`、`module.json5`、`build-profile.json5` |
| 真机 bundle | `captures/capture_object_20261211_205638/` |

### 1.2 真机 bundle 复核

以下数字由 bundle 现场复算，不是转述：

| 项目 | 实测 | 说明 |
|---|---|---|
| 帧数 / 时长 | 73 帧 / 29.862 s | 与 findings 一致 |
| 图像 | 73 张 JPEG，1440×1080，23,391,422 B | 不是 2K；`stb_image_write` 未写 EXIF |
| 帧时间戳跨度 | 27.45 s | 首帧比 IMU 首行晚 1.917 s，符合 2 s photo 超时后回退 |
| 帧间隔 | min 333.6 / median 366.9 / max 667.2 ms | 实际采集约 2.7 fps |
| IMU | 6551 行（含表头），accel 3591 @121.3 Hz，gyro 2959 @100.0 Hz | 时间跨度 29.6 s |
| 时间基 | 首帧 − IMU 首行 = +1.917 s；IMU 末行 − 末帧 = +0.229 s | 两者都在 1.78e15 ns 量级，疑似同一 boot 时钟；需对齐检查确认 |
| 内参 | `fx=1019.84, fy=1021.53, cx=539.09, cy=726.86`，`reference_wh=[1080,1440]`，`scaled=false` | 图像是 1440×1080；主点 (539,727) 明显不是 1440×1080 的中心附近 |
| manifest | `photo_latency_ms_* = 0`、`depth_frames=0`、`point_samples=0`、`source=arengine_photo_capi`、`photo_stream_mode=true` | 回退路径没有留下真实来源与延迟 |
| 输出目录 | 无 `depth/`、`confidence/`、`dense_points.ply` | 与 0 深度一致；也可能是旧构建未创建空目录 |
| 样张 | frame_000000、frame_000040 整体模糊且画面横置 90° | 与固定焦点、近距/运动模糊、方向错配同时吻合 |

### 1.3 证据边界

- bundle 的会话时间是 20:56:38–20:57:08，而当前 `capture_app.cpp` / `Index.ets` 的最后修改时间是 21:55–21:56，bundle 早于当前源码约 1 小时。部分结论（尤其 2K 请求、回退标志、UI 文案）需要重新构建后复测。
- 本文把 bundle 当作“已发生的回退路径证据”，不把它当作“当前版本的完整回归结果”。
- 所有代码位置均以当前工作区文件为准；行号可能随修改漂移，引用时同时给出函数名。

## 2. 对 device_test_findings.md 的评估

### 2.1 逐条判定

| findings 条目 | 判定 | 复核结果 | 需要补充 |
|---|---|---|---|
| 1. 2K photo stream 回调不触发，回退 1440×1080 | **成立（部分）** | bundle 中 73 张均为 1440×1080，`photo_latency=0`，说明没有走 photo 回调；`source` 仍写 `arengine_photo_capi` | 当前源码请求的是 1440×1080（`capture_app.cpp:181`），bundle 不能证明 2048×1536 也失败；需恢复 2K 请求并记录 `AcquireCameraPhotoImage` 返回码、回调超时次数、实际 buffer 尺寸 |
| 2. 深度完全不可用 | **成立，但根因未证** | `depth_frames=0`、`depth_spec.present=false` | 没有调用 `HMS_AREngine_CheckSupported(ARENGINE_FEATURE_TYPE_DEPTH)`；没有检查 `SetDepthMode` 返回值；没有把 `AcquireDepthImage16Bits`/confidence 的错误码写入 status/manifest；官方说明深度仅在部分设备可用 |
| 3. manifest 元数据与实际回退不一致 | **成立，且更严重** | `image_spec.source=arengine_photo_capi`、`photo_stream_mode=true`、`photo_latency=0`、`preview_wh=[1316,2598]`（屏幕尺寸，不是预览尺寸） | 还要补：`intrinsics.reference_wh` 与 `image_wh` 方向不一致、`scaled=false`、`photo_timestamp_source` 与真实来源不符、`depth_timestamp_ns=0` 与缺失语义不符 |
| 4. UI 计数与摘要不一致 | **成立** | `capture_app.cpp:697` 在 stop 后 `writer_==nullptr`，`GetStatus().frames=0` | 修复不能只改 UI；CaptureApp 要保留 `lastFrameCount_`，Stop 后继续返回最终帧数；同时把 Stop 改成异步 |
| 5. 覆盖/质量提示 | **成立，但算法不对** | `UpdateOrbit`（`capture_app.cpp:353-392`）用首帧位移近似方位/仰角，不是物体中心轨道角 | 物体模式要先建立 object anchor（准星射线 + 深度/平面/0.45 m 假设），再算相机相对 anchor 的球坐标；房间模式要换成轨迹/墙面扇区 |
| 6. IMU 时间基未确认 | **部分成立** | 首帧−IMU 首行 = 1.917 s（正好是 2 s photo 超时），末帧与 IMU 末行只差 0.229 s；数值像同一 boot 时钟 | 规范不能只写 `clock=sensor_ns`；要加 `imu_start_ns`、`frame_start_ns`、`clock_offset_ns`、`aligned` 与对齐误差统计 |

### 2.2 findings 漏掉的关键问题

1. **内参方向错配**：这是比“深度缺失”更致命的数据错误。深度可不用，内参错了整批数据都不能用于 3DGS。
2. **同步写盘导致低帧率**：findings 把低帧率归因于 photo 回调，但没有指出回退路径在 AR 线程做 YUV→RGB + JPEG + JSONL flush，也没有指出 TaskQueue 无界堆积。
3. **固定焦点/失焦**：findings 完全没提对焦；用户反馈的“失焦”很可能就是 `FOCUS_MODE_FIXED`（对无穷远）在 0.4–0.6 m 物体上失焦。
4. **关键帧门控逻辑写反**：`ShouldAcceptPose` 当前是“三项都低于阈值才拒绝”，等价于“时间到就收/动了就收”，与 v1.1 规范“≥3.5 cm 或 ≥7° 且 ≥250 ms”不一致。
5. **没有模式选择**：物体与房间的路径、覆盖、完成判定完全不同；当前只有“围绕物体缓慢移动”一句提示。
6. **没有实时质量反馈**：没有清晰度、亮度、FPS、模糊拒收、覆盖扇区；用户只能在 stop 后看到“帧数偏少/环绕不足”。
7. **StartCapture 被 photo stream 硬门控**：`capture_app.cpp:647` 在 photo stream 不可用时直接拒绝开始，导致“只能走 AcquireCameraImage 回退”的设备完全不能采集。
8. **photoFallback 粘滞**：`photoFallback_` 一旦置 true 不会在 StartCapture 重置；一次超时后本次进程内所有后续采集都走回退。

## 3. 代码审查：问题清单

### 3.1 P0 级问题

#### P0-1 内参方向与图像方向错配

**位置**：`capture_app.cpp:292-333`（`ReadIntrinsics`）、`:435`（颜色内参按参考尺寸读取）、`:546`（回退路径按图像尺寸重读）、`:630`（photo 回调里 `ScaleIntrinsics`）、`capture_writer.cpp:124-137`（内参写 JSON）。

**现象**：真机 bundle 的每一帧都写的是

```text
image_wh                  = [1440, 1080]
intrinsics.reference_wh   = [1080, 1440]
intrinsics.fx/fy          = 1019.84 / 1021.53
intrinsics.cx/cy          = 539.09 / 726.86
intrinsics.scaled         = false
```

而 1440×1080 图像的中心应接近 `(720, 540)`。当前 `cx,cy` 是 1080×1440 参考图的主点；`ScaleIntrinsics`（`capture_app.cpp:44-63`）检测到 `scaleX=1.333`、`scaleY=0.75`，宽高比误差 43.75% > 2%，于是**原样返回**，只在日志里打一条 `intrinsics aspect mismatch`。结果就是“图像 1440×1080 + 内参 1080×1440 主点”，相机模型彻底错位。

**量级**：在主点附近，180 px 的主点误差在 0.5 m、fx≈1020 时约等于 9 cm 的射线偏移；对 3DGS/COLMAP 来说，这不是精度问题，而是整批数据不可用。

**正确修法**：

1. 取 `ARCamera_GetImageIntrinsics` 的 `reference_wh`（当前是 1080×1440）与**实际图像方向**（1440×1080）比较。
2. 如果长宽互换，先对参考内参做 90° 旋转，再缩放。以逆时针 90° 为例：`fx' = fy, fy' = fx, cx' = cy, cy' = W_ref - 1 - cx`；以顺时针 90° 为例：`fx' = fy, fy' = fx, cx' = H_ref - 1 - cy, cy' = cx`。两种旋转得到的主点都在 `(712–727, 539–540)` 附近，而不是 `(539, 727)`。
3. 旋转到图像方向后，再做**统一比例**缩放：1440×1080 用 `1440/1440 = 1.0`；2048×1536 用 `2048/1440 = 1.4222`；深度 640×480 用 `640/1440 = 0.4444`。此时 `scaleX == scaleY`，2% 的宽高比检查才会通过。
4. 每帧写清楚 `reference_wh`、`image_wh`、`rotation_deg_applied`、`scaled`、`camera_model`。
5. 用棋盘格/已知尺寸靶标做一次“3D 点投影回图像”的验收：去畸变后重投影误差 ≤2 px；主点与图像中心偏差 ≤10%。

**还要确认 pose 是否也要旋转**：如果 `ARCamera_GetPose` 的相机系与 `reference_wh` 的 1080×1440 方向一致，而图像被旋转到 1440×1080，则不仅内参要转，`R_c2w` 也要右乘一个绕 Z 轴的 ±90° 旋转；如果 pose 本身已经是图像方向，则只需转内参。这一点不能靠猜，必须做一次方向探针（见 8.2 的 T0 用例），并把结论写进 manifest。也可以选择把图像旋转回内参方向（1080×1440）再编码；两种方案等价，但必须保证 image/intrinsics/pose 三者同向，并在 bundle 里记录。推荐保留原始传感器方向，只转内参/pose，避免额外重编码。

#### P0-2 同步编码/写盘 + 无界更新队列导致低帧率

**位置**：`capture_app.cpp:280-289`（`OnUpdate` 把 Update+Draw+ProcessFrame 放到 TaskQueue）、`:484-592`（`ProcessFrame`）、`:526-565`（回退路径同步 `ARImageToRgb` + `WriteFrame`）、`:605-638`（photo 回调里持锁 `NativeBufferToRgb` + `WriteFrame`）；`capture_writer.cpp:197-271`（`WriteFrame` 内 JPEG/PNG/JSONL）、`:217`（`stbi_write_jpg`）、`:246-247`（每帧 `flush`）；`task_queue.h:36-41`（无界队列）；`Index.ets:143-147`（33 ms `setInterval`）。

**现象**：真机 bundle 73 帧 / 27.45 s，帧间隔中位数 366.9 ms，约 2.7 fps。findings 把原因归到 photo 回调不触发，但回退路径本身就把 AR 更新线程堵死了：

```text
UI setInterval(33ms)
  -> TaskQueue.Push(update)        // 队列无界，不检查上一帧是否完成
  -> ARSession_Update
  -> ProcessFrame
       -> pending photo 超时 2s
       -> AcquireCameraImage         // CPU 拷贝
       -> ARImageToRgb               // 1440*1080 逐像素 YUV->RGB
       -> WriteFrame                 // stbi JPEG q95 + JSONL flush
       -> 全部在 AR 更新线程上，期间持 mutex_
  -> 下一帧 timer 又 push 一个 update
```

1440×1080 约 156 万像素，`stbi_write_jpg` 单线程 q95 在 ARM 上通常要几十到上百毫秒；再叠加 YUV 转换、`AcquireCameraImage`、文件 flush，单帧 300–400 ms 与实测吻合。更糟的是 `TaskQueue` 没有“只保留最新任务”的语义：33 ms 的 timer 持续 push，而每个任务要 300+ ms，队列会越积越长，预览延迟和掉帧被进一步放大。

**正确修法**：

1. **更新任务只保留最新一帧**：给 `TaskQueue` 增加 `PushLatest`（容量 1）或 `std::atomic_flag updateInFlight_`；上一帧未完成时直接丢弃本次 timer 回调，不要排队。
2. **writer 线程独立**：`ProcessFrame` 只取 pose/内参/深度和原始图像平面，快速拷进 `FrameJob`，然后 `enqueue` 到有界队列（容量 2–4）；YUV→RGB、JPEG、PNG、JSONL、PLY 全在 writer 线程做。队列满时丢弃并记录 `writer_queue_drops`，绝不阻塞 AR 线程。
3. **photo 回调不在锁内编码**：回调里只 `memcpy`/映射需要的 YUV 平面到 `FrameJob`，尽快 `Unmap`/返回；不要持 `mutex_` 做 `NativeBufferToRgb`/JPEG。`pending_` 的状态切换用短锁。
4. **编码选型**：MVP 可继续 stb，但要移出 AR 线程；正式版建议 libjpeg-turbo 或系统硬件编码（ImagePacker/PixelMap），q90–q92 足够 3DGS，能明显降耗时。
5. **停止异步化**：`StopCapture` 只置停止标志并返回路径；writer 线程完成剩余队列、PLY 和 manifest 后，通过 status 回报 `finishing/finished`。UI 显示“保存中”，不要在 UI 线程等 2 s photo 回调或排序 150 万点。
6. **每帧 flush 改为批量 flush**：`frames.jsonl` 每 N 帧或 stop 时 flush；文件系统同步写不是每帧必需。

**预期**：AR 更新 p95 从 >300 ms 降到 ≤33 ms；采集关键帧率从 2.7 fps 提到 5–10 fps；预览恢复到 30 fps 量级。

#### P0-3 固定焦点（FIXED）导致近距失焦

**位置**：`capture_app.cpp:172`（`ARConfig_SetFocusMode(..., ARENGINE_FOCUS_MODE_FIXED)`）、`:173`（`focusMode_="FIXED"`）、`capture_writer.cpp:463-465`（manifest/帧写入 `focus_mode: FIXED`）。

**事实**：AR Engine 只有 `ARENGINE_FOCUS_MODE_FIXED=0` 和 `ARENGINE_FOCUS_MODE_AUTO=1` 两种模式；同源 Android 枚举注释明确 `FIXED = 固定对焦到无穷远`。v1.1 规范要求单次扫描 0.40–0.55 m，这正好落在固定无穷远焦点的景深之外。真机样张 frame_000000 / frame_000040 整体发软，与“固定焦点 + 近距”一致。

**正确修法**：

1. 物体/人像/房间模式默认 `ARENGINE_FOCUS_MODE_AUTO`；远景/自由模式可保留 FIXED 选项，但要在 UI 标明“远景固定焦点”。
2. 不要承诺“点击对焦后锁定 AF/AE/AWB”：AR Engine 没有对焦距离、AF 状态、曝光/ISO/WB 接口；C API photo 回调也只给图像。规范应删除这类不可实现承诺。
3. 实时清晰度评分：对采集帧（或降采样 ROI）算 Laplacian 方差/Tenengrad，低于阈值标记 `blur` 并拒收；连续两帧清晰才允许入集。把 `sharpness`、`mean_luma` 写进每帧 JSON。
4. 距离引导：物体模式 0.40–0.60 m（推荐 0.45–0.55 m）；房间模式离墙 0.8–1.5 m。若深度可用，显示实测距离；不可用则用文案 + 清晰度反馈。
5. 低光/运动模糊：AR Engine 不暴露曝光时间，无法直接锁 AE；用 `mean_luma` 提醒补光，用 pose/IMU 角速度限制移动速度，必要时降低采集节奏。
6. 验收：对同一物体，AUTO 模式中心 ROI 的 Laplacian 方差中位数应显著高于 FIXED；清晰帧通过率 ≥80%；不能出现“整段都糊”的 bundle。

#### P0-4 没有采集模式选择，房间采集不可用

**位置**：`Index.ets:392-421`（只有物体名称输入 + 开始按钮）、`:85`（默认 `objectName='object'`）、`:68`（`maxFrames=120`）；`capture_app.cpp:353-392`（`UpdateOrbit` 按首帧位移算方位/仰角）、`:25-27`（固定 3.5 cm / 7° / 250 ms 阈值）。

**现象**：UI 只写“采集中：请围绕物体缓慢移动”。如果用户想扫房间：

- 没有“房间”入口，也没有“先站中心环拍、再贴墙刷墙、最后补细节”的路径；
- 覆盖角按首帧位移近似，不是房间轨迹/墙面覆盖；
- 120 帧上限对房间可能不够；对物体又太多，容易采到大量重复帧；
- bundle 没有 `capture_mode`，下游无法按模式设定质量目标（物体看 360° 轨道，房间看墙面/回环）。

**修法**：见第 6 节。模式不是 UI 皮肤，而是采集协议：路径、距离、关键帧阈值、覆盖判定、完成条件、元数据都不同。

### 3.2 P1 级问题

| ID | 位置 | 问题 | 修法 | 验收 |
|---|---|---|---|---|
| P1-1 | `capture_app.cpp:179-189` | 源码当前请求 1440×1080，UI 却按 `photoFallback` 显示“2K photo stream”；findings 的 2K 结论无法由当前构建复现 | 恢复 2048×1536 请求；记录 `SetImageStreamMode`/`SetPhotoStreamSize`/`AcquireCameraPhotoImage` 的返回码；2 s 超时回退 1440；实际尺寸以 buffer 为准 | 2K 成功则写 2048×1536；失败则 `source`/`fallback_reason` 诚实，UI 不写 2K |
| P1-2 | `capture_app.cpp:170`、`:438-474` | 深度模式返回值被忽略；没有能力探测；depth/confidence 错误码不上报 | 启动时 `HMS_AREngine_CheckSupported(ARENGINE_FEATURE_TYPE_DEPTH)`；失败则不启用深度并记录；每次 `AcquireDepthImage16Bits` 失败计数/错误码 | `depth_spec.supported/enabled/attempts/error_code` 与真实一致；不支持时采集不被阻塞 |
| P1-3 | `capture_app.cpp:647`、`Index.ets:407` | `StartCapture` 在 `photoStreamAvailable_==false` 时直接返回 false，按钮也被 `photoStream` 门控，回退-only 设备无法采集；`Configure` 失败也未回滚 `photoStreamAvailable_` | 允许 `photo_stream` 不可用时以 `AcquireCameraImage` 1440 基线启动；只在两者都不可用时拒绝；`Configure` 失败时标记不可用 | photo 不可用设备也能采 1440；UI/StartCapture 都不再被 photo 硬门控 |
| P1-4 | `capture_app.cpp:697` | Stop 后 `writer_` 释放，`GetStatus().frames` 回到 0 | 保留 `lastFrameCount_`/`lastBundlePath_`；非采集中返回最终值 | Stop 后 UI 仍显示 73/120 |
| P1-5 | `capture_app.cpp:669-692` | `StopCapture` 在调用线程（UI）等待最多 2 s，并在 `Finish` 里排序/写 PLY | Stop 异步化；writer 线程完成 Finish；UI 轮询 `finishing/finished` | Stop 点击到 UI 可响应 ≤200 ms；PLY 后台完成 |
| P1-6 | `capture_app.cpp:335-350` | 关键帧逻辑是“三项都低才拒绝”，等价于“时间到就收/动了就收”；与规范“≥3.5 cm 或 ≥7° 且 ≥250 ms”不一致 | 改为 `elapsed >= minInterval && (translation >= t 或 rotation >= r) && sharp`；按模式给阈值 | 静态时不会每 250 ms 收重复帧；快速移动时不会超过目标帧率 |
| P1-7 | `capture_app.cpp:435`、`:444` | 每帧创建/销毁 `ARCameraIntrinsics` 两次（颜色 + 深度） | 会话内缓存；配置/尺寸变化时刷新 | 每帧无重复 Create/Destroy；update p95 降低 |
| P1-8 | `Index.ets:143-147`、`ImuRecorder.ets:49-52` | 更新由 UI `setInterval(33ms)` 驱动；IMU 200 Hz 回调通常在 ArkTS 主线程做字符串格式化/同步写（需实测确认） | 原生 vsync/独立渲染线程；IMU 只入环形缓冲，异步批量写；或至少 100 ms 批量 flush | 预览不受 UI 抖动影响；IMU 写入不阻塞 UI |
| P1-9 | `Index.ets:344-351` | UI 文案 `2K photo stream`/`兼容 640×480` 与真实 1440×1080 不符；`photo_wh` 固定为请求值 | 显示 manifest/status 的实际 `image_wh` 与 `source`；删除硬编码 2K/640 | UI 文案与实际 bundle 一致 |
| P1-10 | `capture_writer.cpp:454-472` | `image_spec.source` 永远 `arengine_photo_capi`、`photo_stream_mode` 永远 true、`preview_wh` 用屏幕尺寸、`depth_timestamp_ns=0` | 用真实来源/尺寸/时间戳；缺失字段用 `null`；`preview_wh` 写 AR 预览尺寸，另加 `display_wh` | validator 能区分 photo/回退/无深度 |
| P1-11 | `capture_app.cpp:286` | `ARSession_Update` 返回值被忽略；失败仍 Draw/ProcessFrame | 检查返回值，失败计数并可恢复；连续失败提示 | 状态里能看到 update 错误，不静默 |
| P1-12 | `image_utils.cpp:321-359` | `AcquireCameraImage` 的 2-plane 分支默认按 NV21 取 U/V；未验证实际格式/色彩矩阵（BT.601 vs BT.709/sRGB） | 在真机用已知色卡验证颜色；按 `ARImage` 格式/色彩空间选择转换；必要时交换 U/V | 色卡 ΔE 可接受；不出现红蓝互换 |
| P1-13 | `capture_app.cpp:397-404` | 只记录 tracking state，不记录 `GetTrackingStateReason`；PAUSED 恢复后没有稳定窗口，位姿跳变无检测 | 记录 reason；PAUSED 期间不入集；恢复后连续 N 帧 TRACKING 且运动低于阈值再继续；检测单帧平移/旋转跳变并作废该段 | 轨迹连续；PAUSED 段不进入 frames；manifest 有 pause/relocalization 计数 |

### 3.3 P2 级问题

1. **生命周期竞态**：`NapiManager::OnSurfaceDestroyedCB` 先 `app->OnSurfaceDestroyed` 再 `Release(id)` 直接 `delete`（`napi_manager.cpp:44-57`、`:148-156`）；此时 TaskQueue 里可能还有捕获 `this` 的任务，存在 use-after-free 风险。建议用 `shared_ptr`/弱引用，或确保队列排空后再销毁。
2. **TaskQueue::Stop 可能丢任务**：`task_queue.h:64-74` 先置 `isRunning=false` 再 join，队列里未执行的任务（包括析构函数里 push 的 `ReleaseSession`）可能被跳过。Stop 前应 drain，或把清理做成同步调用。
3. **Surface 尺寸数据竞争**：`OnSurfaceChanged` 在 XComponent 回调线程写 `surfaceWidth_/Height_`，`OnUpdate` 在 TaskQueue 线程读，未加锁。用 atomic 或只在 TaskQueue 内更新。
4. **全局单例**：`g_captureApp`（`capture_app.cpp:30`）只支持一个实例；photo 回调与析构存在竞态。改为 `weak_ptr`/实例注册表更稳。
5. **屏幕常亮/温控/存储**：长房间采集没有 keep-screen-on、热状态、剩余空间检查；2K/400 帧可能 200 MB+。启动前检查空间，采集中提示过热。
6. **JSON/schema/validator**：manifest 与 frames 仍是手写字符串；建议 JSON Schema + `validate_capture.py`，CI 跑 golden bundle。
7. **EXIF/方向**：stb 不写 EXIF（好事），但 `applied_image_rotation_deg` 固定 0 是错的；要写真实旋转来源。
8. **隐私**：人像模式需要明确同意、提示不要拍无关人员；房间模式可能拍到隐私物品；导出前提示。
9. **本地化/可访问性**：UI 文案中英混用；按钮/提示缺少对比度与大字体适配。
10. **相机镜头固定**：规范应明确采集期间禁止切换镜头（超广角/长焦会改变内参/FOV）；当前 `camera_lens` 固定写 `rear_wide_1x`，需验证。

## 4. 帧率低专项分析

### 4.1 实测与解释

- 采集帧率：73 帧 / 27.45 s ≈ **2.66 fps**（首帧到末帧）；帧间隔中位数 366.9 ms。
- 预览更新：JS `setInterval(33ms)` 目标 30 fps；但每个 update 任务要等前一个 300+ ms 的任务，队列无界，实际预览被拖到采集节奏。
- 首帧延迟：IMU 首行比首帧早 1.917 s，正好对应 2 s photo 超时；说明开始采集后先空等 2 s 才回退。
- 2K 请求不是当前瓶颈：当前源码请求 1440×1080；即使 2K 回调恢复，同步编码只会更慢。

### 4.2 根因链

1. **AR 线程做重活**：YUV→RGB、stb JPEG、PNG、JSONL flush 全部在 `ProcessFrame` 调用栈上。
2. **锁粒度太大**：`WriteFrame` 在 `mutex_` 内，`GetStatus`/photo 回调/下一帧都要等。
3. **队列无界**：33 ms timer 不管上一帧是否完成，TaskQueue 持续增长；`ARENGINE_UPDATE_MODE_LATEST` 只能丢 AR 内部旧帧，不能阻止任务堆积。
4. **UI 线程驱动更新**：`setInterval` 受 UI 主线程调度影响；IMU 200 Hz 回调通常在 ArkTS 主线程（需实测确认），JSON 解析、状态刷新也在 UI 线程。
5. **每帧额外开销**：`SetDisplayGeometry` 每帧调用、内参对象每帧创建/销毁、深度/confidence 在关键帧判定前读取。

### 4.3 修复方案（按收益排序）

| 顺序 | 动作 | 预期收益 | 风险/注意 |
|---|---|---|---|
| 1 | writer 线程 + 有界队列，AR 线程只拷贝原始平面 | 采集帧率 2.7 → 5–10 fps；预览恢复 | 需要管理 buffer 生命周期；photo 回调必须尽快拷贝/Unmap |
| 2 | 更新任务“最新一帧”语义 + `updateInFlight` | 消除队列堆积和延迟累积 | 丢帧策略要计数，不能静默 |
| 3 | 编码移出锁；q90–q92 或硬件 JPEG | 单帧编码耗时降 2–5× | 质量需验证；3DGS 对 JPEG 伪影敏感，q≥90 |
| 4 | 原生 vsync/渲染线程替代 JS timer | 预览稳定 30/60 fps；UI 不拖累 | 需要 OH_NativeVSync/displaySync 接入 |
| 5 | 关键帧判定先于深度读取；缓存内参；`SetDisplayGeometry` 只在变化时调用 | 每帧省几到几十 ms | 深度模式行为要回归 |
| 6 | Stop 异步化；PLY 后台排序/写入 | 消除 Stop 卡顿 2 s+ | 需要 `finishing` 状态与完成回调 |

### 4.4 验收指标

- 采集中预览 ≥30 fps（目标 60）；`update_ms_p50 ≤16 ms`、`p95 ≤33 ms`。
- 物体模式关键帧 5–10 fps；房间模式 3–6 fps；`writer_queue_drops=0`（正常闪存）。
- Stop 点击到 UI 可响应 ≤200 ms；保存完成提示 ≤5 s（120 帧、无深度）。
- 连续采集 10 分钟无句柄/内存增长、无热降频导致的持续掉帧。

## 5. 失焦专项分析

### 5.1 证据

- `capture_app.cpp:172` 固定 `ARENGINE_FOCUS_MODE_FIXED`；枚举语义为固定对焦到无穷远。
- 目标物距 0.4–0.6 m；固定无穷远焦点下景深不足，主体必然发软。
- 样张 frame_000000 / frame_000040 整体模糊，不是局部噪声；同时画面横置 90°，说明图像方向也未处理。
- 低光环境（暖色床头灯）会进一步拉长曝光，增加运动模糊；当前没有亮度/模糊检测。

### 5.2 根因

1. **对焦模式选错**：FIXED 适合远景/AR 跟踪，不适合近距物体纹理采集。
2. **没有清晰度门控**：模糊帧照样入集，直到 stop 后才提示“帧数偏少”。
3. **没有距离/运动引导**：用户不知道 0.4–0.6 m、不知道移动多快；AR Engine 又不暴露曝光时间。
4. **没有 AE/AWB 能力**：不能锁曝光/白平衡，低光下只能靠环境光和拍摄节奏。

### 5.3 修复方案

1. 默认 AUTO；物体/人像/房间模式不允许 FIXED。
2. 采集帧质量评估：`sharpness`（Laplacian 方差，中心 ROI）、`mean_luma`、`motion_blur`（pose/IMU 角速度）；低于阈值拒收并提示“请靠近/补光/慢一点”。
3. 距离带引导：物体 0.40–0.60 m；人像 1.0–1.5 m；房间离墙 0.8–1.5 m。
4. 低光策略：提示开灯/靠近窗；不要用数码变焦；不要切换镜头。
5. 采集前 1–2 s 预热：让 AUTO 对焦收敛；UI 显示“对焦中/清晰”状态（用清晰度分数代替 AF 状态）。
6. 如果 AUTO 在真机上导致跟踪抖动，退回“AUTO + 清晰度门控”，不要退回 FIXED；必要时在 photo 前短暂 AUTO、photo 后恢复，但要有实测依据。

### 5.4 验收

- 同一物体、同一光照，AUTO vs FIXED 的清晰帧通过率对比；AUTO ≥80%，FIXED 明显低于 AUTO。
- 样张中心 ROI 的 Laplacian 方差达到阈值；人工目检主体边缘可辨。
- 不允许出现“整段 73 帧都糊”的 bundle；模糊帧应被拒收或标记，不能静默入集。

## 6. 采集模式设计（参考 Remy）

### 6.1 Remy 的可借鉴点

根据公开资料，Remy 的采集体验有几个明确特征：

- **引导球/实时方向提示**：不要求用户理解建模概念，实时指示“往哪个方向移动、扫哪个区域”，核心是“对准、环绕、等待”。
- **先选模式**：公开教程与截图能看到 **物体 / 人像 / 室内 / 自由** 四类入口；物体模式要求把画面圆圈对准物体中心，环绕拍摄，最后回到起点；室内模式给了三步法；自由模式面向熟练用户。
- **室内三步法**：第一步站在房间中央向四周拍；第二步后退到墙边，像“刷墙”一样上下、边走边拍，覆盖全部墙面；第三步自由移动，环绕空间内物品做细节补拍；最后点“结束”。
- **物体模式**：对准物体中心环绕，回到起点结束；强调围绕物体而不是原地转手机。
- **自由扫描**：给熟练用户自定义路径，保留更精细重建的空间。

这些是 **UX 参考**，不是数据契约。Remy 的具体采集格式、云端/端侧流程不是本文依据；我们只借鉴“先选模式 + 分模式引导 + 覆盖反馈 + 结束质量报告”的产品结构。

参考链接见第 10 节。

### 6.2 建议的四种模式

| 模式 | 适用对象 | 路径 | 距离 | 目标帧数 | 关键帧阈值 | 完成判定 | 相机/深度 |
|---|---|---|---|---|---|---|---|
| **物体** | 杯子、手办、鞋、小家具、商品 | 以物体中心为锚点，绕 360°；低/中/高 3 圈 | 0.40–0.60 m | 72–120 | 平移 ≥2 cm 或旋转 ≥3°，间隔 ≥250 ms，清晰 | 方位 ≥330°；12 扇区 × 3 俯仰层均有帧；清晰率 ≥80% | AUTO 对焦；平面检测关；深度可选（默认关，验证后再开） |
| **人像** | 单人/多人合影（第二批实现） | 以人物中心为锚点，绕 360°；2 个高度层 | 1.0–1.5 m | 60–120 | 平移 ≥3 cm 或旋转 ≥3°，间隔 ≥300 ms，清晰 | 方位 ≥300°；8–12 扇区 × 2 层；人物保持静止 | AUTO；深度关；隐私提示与同意 |
| **房间** | 卧室、客厅、店铺、桌面空间 | 三分段：中心环拍 → 贴墙刷墙 → 自由补拍 | 离墙 0.8–1.5 m | 150–400 | 平移 ≥10 cm 或旋转 ≥8°，间隔 ≥300 ms，清晰 | 墙面扇区 ≥80%；地面/天花有覆盖；回到起点附近形成回环；清晰率 ≥75% | AUTO；平面检测水平；深度支持则开，不支持不阻塞 |
| **自由** | 熟练用户、复杂场景 | 用户自定义；实时覆盖热力图 | 0.3–2.0 m | 40–300 | 平移 ≥3 cm 或旋转 ≥5°，间隔 ≥250 ms，清晰 | 不强制完成；显示覆盖/清晰率，由用户结束 | AUTO；深度可选；平面可选 |

**实现顺序建议**：物体 + 房间先做（覆盖用户当前最主要的两类需求）；自由模式紧随；人像模式涉及隐私与动态主体，放到第二批。

**物体模式的边界**：3DGS 会把背景一起重建，不会自动只留物体。App 要做的是：记录物体 anchor/半径，引导用户让物体始终在画面中心并占足够比例；下游可用 anchor + 分割模型裁出物体。不要向用户承诺“只采物体、背景不进模型”。

### 6.3 开始采集前的流程

建议把当前“一屏 + 物体名输入 + 开始按钮”改成四步：

```text
1. 权限/跟踪就绪
   -> 相机权限、IMU 权限、AR 会话 TRACKING
2. 选择采集类型（第一屏，必须显式选择）
   [物体]  [人像]  [房间]  [自由]
   每个卡片一行说明 + 推荐场景；记住上次选择
3. 模式设置
   物体：名称（可选）、距离提示、背景建议、深度开关（若支持）
   人像：人数、隐私同意、保持静止提示
   房间：房间名、三步法示意、先站中心
   自由：无硬性设置，显示覆盖热力图说明
4. 开始 -> 3 秒倒计时 -> 采集 -> 结束 -> 质量报告
```

**开始按钮的 gating** 不应只看 `photoStream`：

- `tracking == TRACKING` 且稳定（例如连续 10 帧）；
- 清晰度分数达到阈值（AUTO 对焦已收敛）；
- 环境光 `mean_luma` 在合理区间；
- 存储空间足够（按模式估算 2K/1440、目标帧数）；
- 图像源可用：photo stream 或 1440 回退至少一个；
- 深度开关只在 `depth_supported` 时可见。

### 6.4 分模式引导与完成判定

**物体模式**：

1. 用户把准星对准物体中心，点“锁定中心”；
2. 用准星射线与深度（若可用）求交；无深度时沿射线取 0.45 m 处的点作为近似 anchor（或用桌面平面），得到 `object_anchor_world_xyz`；
3. 每帧把相机位置换算到 anchor 球坐标：方位 `atan2(x,z)`、仰角 `asin(y/r)`、距离 `r`；
4. HUD 显示 12 个方位扇区 × 3 个俯仰层的环形进度；箭头指向最近的未覆盖扇区；
5. 完成：方位覆盖 ≥330°、每层每扇区至少 2 帧、清晰率 ≥80%；提示“回到起点”后结束。

**房间模式**：

1. **中心环拍**：站房间中央，原地缓慢转一圈，覆盖四周墙面；
2. **贴墙刷墙**：退到一面墙边，手机对着对面墙，像刷墙一样上下、左右移动；依次四面墙；
3. **自由补拍**：对家具、桌面、角落做细节环绕；
4. HUD 显示 2D 平面小地图 + 墙面扇区覆盖；完成：墙面扇区 ≥80%、地面/天花有覆盖、轨迹回到起点附近；
5. 房间模式不追求“物体轨道”，而是“人在空间里走”，关键帧按平移/旋转和墙面覆盖收。

**自由模式**：只显示覆盖热力图与清晰率，不强制完成；适合熟练用户。

### 6.5 为什么必须先选模式

- **路径不同**：物体是“绕物体转”，房间是“人在空间里走”；用物体提示去扫房间，用户会原地转手机，得到纯旋转、无平移基线的退化数据。
- **关键帧/帧数不同**：物体 60–120 帧，房间 150–400 帧；统一 120 帧会把房间截断。
- **覆盖判定不同**：物体看球面方位/仰角；房间看墙面/地面/回环。
- **元数据不同**：下游要知道 `capture_mode` 才能选质量阈值和重建策略。
- **Remy 的产品实践表明**：先选物体/人像/室内/自由，再给对应引导，是降低新手门槛的有效做法。

## 7. Spec v1.2 数据契约与协议增量

> 本节是在 v1.1 基础上的增量建议，不重复 v1.1 已正确的部分（坐标系、GL→CV、深度 16 位毫米、畸变顺序等）。

### 7.1 manifest 新增/修正字段

```json
{
"capture_mode": "object",
"mode_config": {
  "target_frames": 90,
  "min_interval_ms": 250,
  "keyframe_translation_m": 0.02,
  "keyframe_rotation_deg": 3.0,
  "distance_band_m": [0.4, 0.6],
  "coverage_goal": {"azimuth_deg": 330, "elevation_layers": 3, "sector_count": 12}
},
"capability_probe": {
  "depth_supported": false,
  "depth_check_status": -1,
  "photo_stream_supported": true,
  "photo_stream_ok": false,
  "photo_stream_actual_wh": [1440, 1080],
  "photo_stream_fallback_reason": "callback_timeout",
  "photo_stream_error": 7400102,
  "ar_engine_version": "unknown",
  "min_os_version": "6.0.2(22)",
  "capability_check_min_os": "6.1.0(23)"
},
"image_spec": {
  "source": "arengine_camera_image_capi",
  "requested_wh": [2048, 1536],
  "actual_wh": [1440, 1080],
  "intrinsics_reference_wh": [1080, 1440],
  "image_rotation_deg": 90,
  "orientation_source": "probe",
  "is_undistorted": false
},
"camera_controls": {
  "focus_mode": "AUTO",
  "focus_mode_source": "ar_engine",
  "ae_locked": false,
  "awb_locked": false,
  "af_locked": false
},
"depth_spec": {
  "supported": false,
  "enabled": false,
  "attempts": 0,
  "error_code": null,
  "present": false
},
"capture_stats": {
  "preview_fps_avg": 29.8,
  "update_ms_p50": 12.0,
  "update_ms_p95": 28.0,
  "capture_fps": 3.2,
  "writer_queue_drops": 0,
  "photo_timeouts": 1,
  "depth_attempts": 0,
  "depth_errors": 0,
  "blur_rejects": 2,
  "tracking_pauses": 0,
  "relocalizations": 0
},
"quality_summary": {
  "grade": "B",
  "coverage": {"azimuth_deg": 312, "sectors_hit": 11, "sectors_total": 12},
  "sharpness_pass_rate": 0.92,
  "mean_luma_avg": 110,
  "tracking_ok": true
}
}
```

> `HMS_AREngine_CheckSupported` 起始版本是 6.1.0(23)；若最低版本仍写 6.0.2(22)，调用前要做 API 版本判断，6.0.2 上退化为“尝试开启深度 + 错误码上报”。当前工程 target 6.1.1(24)、真机 API 26，可直接调用。

**修正/删除**：

- `capture_config.preview_wh` 当前写的是屏幕尺寸 `[1316,2598]`，应改为 AR 预览尺寸 `[1440,1080]`，另加 `display_wh`。
- `image_spec.source` 必须按真实来源写 `arengine_photo_capi` / `arengine_camera_image_capi`；`photo_stream_mode` 不要无条件 true。
- `loop_closed` 当前永远 false，要么实现回环检测，要么删除，避免误导。
- `motion_quality.is_keyframe` 当前永远 true；要么按真实关键帧写，要么删除。
- `depth_timestamp_ns` 在无深度时用 `null`，不要用 0；`photo_callback_latency_ns` 在回退路径用 `null`。
- `capture_stats.point_samples` 当前写的是去重后的点数；改名为 `point_count`，另保留 `point_samples_raw`。

### 7.2 frames.jsonl 新增/修正字段

```json
{
  "frame_id": 0,
  "image_path": "images/frame_000000.jpg",
  "image_timestamp_ns": 1777830792257156,
  "photo_request_ns": 1777830792257156,
  "photo_callback_ns": 1777830832000000,
  "photo_latency_ns": 397442844,
  "photo_source": "arengine_photo_capi",
  "image_rotation_deg": 90,
  "intrinsics": {
    "fx": 1021.53, "fy": 1019.84,
    "cx": 726.86, "cy": 539.91,
    "reference_wh": [1080, 1440],
    "rotation_deg_applied": 90,
    "scaled": true
  },
  "pose": {"source": "ARPose", "frame": "image", "image_rotation_applied_deg": 90},
  "quality": {"sharpness": 0.42, "mean_luma": 110, "blur": false, "imu_angular_speed_rad_s": 0.08},
  "tracking": {"state": "TRACKING", "reason": "NONE"},
  "motion_quality": {"is_keyframe": true, "overlap_prev": 0.72}
}
```

规则：

- `image_wh` 必须等于实际 JPEG 尺寸；`intrinsics.reference_wh` 必须能通过 `rotation_deg_applied + scaled` 推导到 `image_wh`。
- `sharpness`、`mean_luma`、`imu_angular_speed_rad_s` 逐帧可复算；模糊帧要么不入集，要么 `blur=true` 并说明原因。
- `photo_source` 与 `image_spec.source` 一致；回退帧不能写 `photo_callback_latency_ns` 为 0 假装有回调。
- `pose.frame` 只能是 `sensor` 或 `image`：`image` 表示 App 已把 pose 旋转到图像方向；`sensor` 表示 pose 仍是原始传感器方向，下游必须自行旋转。`image_rotation_deg` 与 `intrinsics.rotation_deg_applied` 必须自洽。
- `q_xyzw` 与 `matrix_4x4` 必须来自同一 pose；`RᵀR≈I`、`det≈1`。

### 7.3 采集协议修订

| 项 | v1.1 现状 | v1.2 建议 |
|---|---|---|
| 对焦 | 固定 FIXED | 物体/人像/房间 AUTO；自由可 FIXED；删除 AF/AE/AWB 锁定承诺 |
| 关键帧 | ≥3.5 cm 或 ≥7°，且 ≥250 ms | 按模式给阈值；逻辑必须是 `elapsed >= min && (translation >= t 或 rotation >= r) && sharp` |
| 深度 | 默认 AUTOMATIC | 先能力探测；支持才启用；不支持不阻塞；错误码入 manifest |
| photo | 2K 优先，失败回退 | 请求 2048×1536；2 s 超时回退 1440 或 `AcquireCameraImage`；来源/尺寸/延迟诚实 |
| 停止 | 同步 Finish | 异步 Finish；UI 显示保存中；最终帧数保留 |
| 时间戳 | frame/depth/photo | 增加 image 时间戳、photo request/callback、IMU 对齐字段；无值用 null |
| 内参 | 按分辨率缩放 | 先按方向旋转，再统一缩放；每帧记录参考尺寸/旋转/缩放 |
| 覆盖 | 首帧位移近似 | 物体用 anchor 球坐标；房间用轨迹/墙面扇区；自由用热力图 |
| 跟踪 | 只接受 TRACKING | 记录 `GetTrackingStateReason`；PAUSED 暂停入集；恢复稳定窗口；单帧跳变作废该段 |
| 帧数 | 45–80 建议 | 物体 72–120（最低 60）；房间 150–400；人像 60–120；自由 40–300 |

### 7.4 验收清单（v1.2）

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

### 7.5 validator 规则建议

新增 `scripts/validate_capture.py`（或等价工具），至少检查：

- 目录/文件齐全；`num_frames` 与 `frames.jsonl` 行数一致；JPEG 可解码且尺寸匹配；
- `image_wh`、`intrinsics.reference_wh`、`rotation_deg_applied`、`scaled` 的几何一致性；
- q→R 一致性、`det`、`RᵀR`；
- `timestamp_ns` 单调；`photo_request_ns <= photo_callback_ns`；`photo_latency_ns` 与两者一致；
- 深度存在时：尺寸、0 无效、置信度只含 0/128/255；不存在时路径为 null；
- `capture_mode` 合法；`source` 与 `photo_stream_mode` 不矛盾；
- 质量统计存在且可复算（清晰率、覆盖、FPS）。

### 7.6 对 v1.1 文档的具体编辑清单

| v1.1 位置 | 修改 |
|---|---|
| 一、采集链路 | 把 `SetFocusMode(FIXED)` 改为按模式 AUTO；增加“内参方向探针”；把“每帧同步写盘”改为“writer 线程 + 有界队列” |
| 二、Bundle 目录 | 增加 `quality.json`（可选）或把 `quality_summary` 放进 manifest；增加 `capture_mode` 目录/字段说明 |
| 三、manifest | 按 7.1 增加 `capture_mode`、`mode_config`、`capability_probe`、`quality_summary`；修正 `source`/`preview_wh`/`photo_stream_mode` |
| 四、frames.jsonl | 按 7.2 增加 image 时间戳、photo request/callback、rotation、quality、tracking reason；删除恒真字段 |
| 五、深度与置信度 | 增加能力探测与错误码；明确“无深度不阻塞”；深度内参同样要方向修正 |
| 七、拍摄约束 | 按模式重写：物体/人像/房间/自由；AUTO 对焦；清晰度门控；关键帧 AND 逻辑 |
| 八、验收清单 | 换成 7.4；增加性能、方向/内参、清晰率、模式覆盖 |
| 九、已知限制 | 增加“AR Engine 无 AF/AE/AWB 锁定/距离”；“2K/深度可能不可用”；“IMU 时钟需对齐验证” |

## 8. 修复计划与真机验证

### 8.1 迭代计划

| 优先级 | 任务 | 主要改动 | 工作量 | 验收 |
|---|---|---|---:|---|
| P0-0 | 重建基线并复测 | 用当前源码重新构建，采 1 个物体 bundle；记录 logcat/AR 错误码 | 0.5 d | 复现 73 帧/2.7 fps；拿到当前版本真实 manifest |
| P0-1 | 内参方向修正 + 方向探针 | `ReadIntrinsics`/`ScaleIntrinsics`；新增 `RotateIntrinsics90`；writer 写 `rotation_deg_applied`；靶标测试 | 1 d | 靶标重投影 ≤2 px；`image_wh`/`reference_wh` 可复算 |
| P0-2 | 异步 writer + latest-only 更新 | `CaptureWriter` 拆出 writer 线程；`FrameJob` 队列；`TaskQueue::PushLatest`；photo 回调只拷贝 | 2 d | 采集 5–10 fps；预览 ≥30 fps；无 UI 阻塞 |
| P0-3 | AUTO 对焦 + 清晰度门控 | `CreateSession` 改 AUTO；`image_utils` 增加 sharpness/luma；status/UI 实时提示 | 1 d | 清晰率 ≥80%；样张可辨；模糊帧被拒收 |
| P0-4 | 模式选择 + 物体/房间引导 | `Index.ets` 模式页/设置页/HUD；`CaptureApp` 模式状态；anchor/覆盖；bundle `capture_mode` | 3 d | 物体 360° 覆盖；房间三步可完成；元数据齐全 |
| P1-1 | 2K 协商与回退 | 请求 2048；记录返回码/超时；回退 1440；UI/元数据诚实 | 0.5 d | 2K 成功或明确回退；不再写“2K”假文案 |
| P1-2 | 深度能力探测/错误上报 | `HMS_AREngine_CheckSupported`；`SetDepthMode` 返回值；depth/confidence 错误计数 | 0.5 d | `depth_spec.supported/enabled/error_code` 真实 |
| P1-3 | Stop 异步化 + 最终帧数 | `StopCapture` 状态机；`lastFrameCount_`；PLY 后台 | 1 d | Stop UI ≤200 ms；结束后显示 73/120 |
| P1-4 | 关键帧/覆盖算法 | `ShouldAcceptPose` AND 逻辑；模式阈值；anchor 球坐标 | 1 d | 静态不重复收帧；覆盖扇区准确 |
| P1-5 | IMU 启动/时钟对齐 | 先启 IMU 再首帧；记录 `imu_start_ns`/`frame_start_ns`；对齐统计 | 0.5 d | manifest 有 offset/误差；不再只声明 sensor_ns |
| P2-1 | validator/schema/golden bundle | `scripts/validate_capture.py`；schema；3 套样例 | 1–2 d | CI 通过；坏 bundle 被拒 |
| P2-2 | 生命周期/温控/存储/看门狗 | 析构/队列 drain；keep-screen-on；空间检查；热提示 | 1 d | 10 分钟无崩溃/无句柄增长 |

### 8.2 真机测试矩阵

| 用例 | 目的 | 步骤 | 通过标准 |
|---|---|---|---|
| T0 方向探针 | 确定 intrinsics/pose 与图像方向的对应关系 | 打印棋盘格/ArUco，固定手机拍 5 个角度；用已知 3D 点投影回图像 | 重投影 ≤2 px；确定是否需要旋转 pose；把结论写进 manifest |
| T1 物体 1440 回退 | 验证回退路径质量 | 关闭 photo 回调/强制回退；采杯子 60–120 帧 | 5–10 fps；清晰率 ≥80%；内参可复算；覆盖 ≥330° |
| T2 2K photo | 验证 2048×1536 是否可用 | 请求 2048；记录回调/超时/实际尺寸 | 成功则 2048 且内参正确；失败则回退诚实，不阻塞 |
| T3 深度探测 | 确认设备是否支持 | `CheckSupported(DEPTH)`；开/关深度各采一次 | 支持则 depth_frames>0 且错误码为 0；不支持则 `supported=false` 且采集正常 |
| T4 房间三步 | 验证房间模式 | 中心环拍 → 贴墙刷墙 → 补拍，150+ 帧 | 墙面覆盖 ≥80%；回环；清晰率 ≥75%；无纯旋转退化 |
| T5 长采集/热 | 验证稳定性 | 连续 10 分钟或 400 帧 | 无崩溃；FPS 不持续掉；内存/句柄稳定；热提示有效 |
| T6 低光/运动 | 验证失焦/模糊门控 | 暖光、快速移动、近距离 | 模糊帧被拒收或标记；提示有效；不产生整段糊片 |
| T7 Stop/保存 | 验证 UI 不卡 | 120 帧后点 Stop | UI ≤200 ms 响应；保存完成提示；帧数保留 |

### 8.3 预期收益

| 项 | 修复前 | 修复后 |
|---|---:|---:|
| 采集帧率 | 2.7 fps | 5–10 fps |
| 预览 | 被拖到 2.7 fps | ≥30 fps |
| 内参可用性 | 不可用（方向错） | 可复算，重投影 ≤2 px |
| 清晰率 | 未知，样张偏糊 | ≥80% |
| 2K/深度 | 不可用且元数据不诚实 | 可用则用，不可用则明确回退 |
| 房间采集 | 不可用 | 三步法 + 覆盖判定 |
| 下游 3DGS | 内参错，难以收敛 | 可直接进入 COLMAP/3DGS（仍需 BA） |

### 8.4 不建议做的事

- 不要为了“2K”继续用 Camera Kit 与 AR Engine 并发抢后摄；冲突风险高，且位姿/内参同步没有公开保证。
- 不要把 `FIXED` 当“锁定对焦”用；它是对无穷远固定焦点，不是对当前物体锁焦。
- 不要用 AR Engine 深度当几何真值；官方明确它是运动算法估计，受反光/暗光/弱纹理影响。
- 不要在 AR 更新线程做 JPEG/PNG/文件写；这是当前 2.7 fps 的直接原因。
- 不要在采集过程中切换镜头（超广角/长焦）；内参会变，整段数据作废。
- 不要把“帧数多”当质量高；重复帧、模糊帧、纯旋转帧对 3DGS 没有帮助。

## 9. 风险与未决问题

1. **pose 与图像方向的关系未确认**：当前只能确定“内参与图像方向不一致”；pose 是否也要旋转，必须用 T0 探针确认。若 pose 方向也错，影响同样是 P0。
2. **2K photo 回调失败可能是设备/系统问题**：findings 的日志有 `SetLogicCameraWhiteListState ... 7400102`；需要完整 logcat、AR Engine 版本、系统版本，必要时提华为工单。短期以 1440 回退为基线，不要阻塞采集。
3. **深度是否支持未知**：官方说只在部分设备支持；Mate 70 Pro+ 需实测 `CheckSupported`。若不支持，3DGS 仍可做，只是少了深度先验。
4. **AUTO 对焦对跟踪的影响未知**：需要 T1/T6 对比；若 AUTO 导致跟踪抖动，用清晰度门控 + 更慢的采集节奏，而不是回到 FIXED。
5. **IMU 与 AR 帧是否同一 boot 时钟**：bundle 数值上很像同域（首帧差 1.9 s，末帧差 0.2 s），但仍需对齐检查；规范不能只写 `clock=sensor_ns`。
6. **Remy 的资料来自公开报道/教程**：用于 UX 参考，不代表其内部实现；不要在我们的 spec 里声称“与 Remy 相同”。
7. **下游 3DGS/COLMAP 适配未在本仓库验证**：本文只保证采集数据契约自洽；下游消费方仍需按 v1.2 字段更新 adapter。
8. **阈值需真机标定**：清晰度、亮度、关键帧、覆盖扇区都要用 T1–T6 的样张校准；不要直接拍脑袋写死。
9. **存储/热**：房间 400 帧 2K 可能 200 MB+；长时间采集会热降频；需要空间检查、热提示、分段保存。
10. **隐私**：房间/人像会拍到隐私内容；需要同意提示、导出前确认；不要默认上传。

## 10. 参考资料

### 仓库内

- [device_test_findings.md](./device_test_findings.md)
- [huawei_ar_engine_capture_spec_v1.1.md](./huawei_ar_engine_capture_spec_v1.1.md)
- [huawei_ar_engine_capture_spec_review.md](./huawei_ar_engine_capture_spec_review.md)
- 真机 bundle：`captures/capture_object_20261211_205638/`

### 华为 AR Engine

- AR Engine C API 模块（含 `SetFocusMode`、`SetDepthMode`、`SetImageStreamMode`、`SetPhotoStreamSize`、`AcquireCameraPhotoImage`、`GetTrackingStateReason`）：https://developer.huawei.com/consumer/cn/doc/harmonyOS-references/arengine-capi-arengine
- AR Engine 头文件/结构体说明（英文）：https://developer.huawei.com/consumer/en/doc/doccenter-references/api/arengine-header-file
- 获取深度图（C/C++，含“仅部分设备支持”约束）：https://developer.huawei.com/consumer/en/doc/doccenter-capabilities/arengine-c-get-depth
- `HMS_AREngine_CheckSupported`（6.1.0(23)+）：https://developer.huawei.com/consumer/en/doc/harmonyos-references/arengine-capi-arengine
- AR Engine 对焦模式枚举（Android 同源，FIXED=固定对焦到无穷远）：https://developer.huawei.com/consumer/cn/doc/graphics-references/ndk_enum_focusmode-0000001059883373
- AR Engine 深度估计指南/附录（技术局限）：https://developer.huawei.com/consumer/cn/doc/harmonyos-guides/arengine-appendix

### Remy（UX 参考）

- 华为开发者故事《手机扫一圈就出 3D 模型，3DGS 端侧重建技术让创作更简单》：https://developer.huawei.com/consumer/cn/information/stories/032407f8c34449d29f35a5187c522d6d
- InfoQ 同题报道：https://www.infoq.cn/article/XLAhzWchEPgYjQevw4Wg
- 36Kr《把现实世界“搬进”3D，这家公司融资数亿元》：https://www.36kr.com/p/3974164394438918
- 百度百科 Remy（物体中心环绕、2026-02 增加房间扫描与多人扫描）：https://baike.baidu.com/item/Remy/66930437
- Remy 拍摄技巧（物体/人像/室内/自由；室内三步法）：https://www.xiaohongshu.com/discovery/item/6a54d61b00000000060363dc

---

**一句话结论**：先把“内参方向、异步写盘、AUTO 对焦、模式选择”四件事做对，再谈 2K 和深度。对高质量 3DGS 来说，**清晰、覆盖够、内参对、位姿连续**比“分辨率更高/有深度”更重要。