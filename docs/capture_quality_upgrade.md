# 采集质量升级实施记录

对应问题单：`ISSUE-capture-quality-20261213_173650`（证据 E1–E11，要求 P0-1 ～ P2-2，§4 KPI 表，§6 重建侧配套）。
本文记录本次在仓库内落地的改动、数据契约变化、验证方式、离线实跑结果，以及仍需真机完成的 5 个 spike。

## 1. 范围与结论

仓库内已完成（可在主机上复现和验证）：

| 要求 | 本次落地内容 | 状态 |
|---|---|---|
| P0-2 | 曝光窗口 ±30 ms 陀螺仪均值/峰值统计；`imu_angular_speed_rad_s`、`imu_angular_speed_max_rad_s`、`imu_sample_count` 逐帧落盘；可选 `kShake` 拒帧门控（默认阈值 0.10 rad/s，需 ≥3 个样本）；NAPI/ArkTS 接线；离线时钟偏移与门限模拟脚本 | 已完成，真机阈值待 spike 5 校准 |
| P0-3 | 4×4 分块清晰度/亮度；按 `scene_anchors.object_anchor_world_xyz` + `approx_object_radius_m` 投影 ROI 并聚合（tile 重叠面积 ≥25% 才计入）；`roi_sharpness`/`roi_mean_luma`/`roi_tiles`/`sharpness_tiles`/`luma_tiles` 落盘；可选 ROI 清晰度门控（默认关闭） | 已完成；相对中位数门控未做（见 §10） |
| P1-1 | 深度布局解析 `ResolveDepthLayout`：接受 `pixelStride=1` 的“样本跨度”与“字节跨度”两种 SDK 上报；失败时写 `depth_spec.sdk_status` / `depth_spec.last_reject_reason` 与 `DepthReject` 诊断码 | 已完成；真机拒绝原因待 spike 1 确认 |
| P1-3（部分） | `frame_span_ms`（首末帧时间跨度）与 `duration_ms`（会话时长）分离，并纳入校验器 | 已完成 |
| P2-2 | `training_ready` 不再依赖应用自报：新增离线 KPI 审计脚本，服务端校验结果附带 audit 摘要并投影到目录/界面 | 已完成（advisory，不阻塞准入） |
| §4 KPI | `scripts/audit_capture_bundle.py` 重算全部 KPI（MUST/SHOULD/结果指标）并给出 `training_ready` | 已完成 |
| §6.1 | 离线审计脚本 + 服务端展示 | 已完成 |

仍需真机完成（本机 `hdc list targets` 为空，本次只给出步骤，见 §9）：

- P0-1 AE/AWB/AF 锁定与逐帧 `camera_meta`（AR Engine 无对应锁定接口，需 CameraKit 能力探针）。
- P0-4 高分辨率静帧流（≥2048×1536）与拍距收紧（0.25–0.35 m、面积占比 20–35%）。
- P0-5 标定来源 `calibration_source/calibration_id` 与显式位姿-图像变换（`orientation_source` 不得为 `grid_assumption`）。
- P1-2 标定垫、`ground_truth.dimensions_mm`、回环收尾 `loop_closed`。
- P0-2 SHOULD 的“停拍静帧”协议（当前是连续采集下的拒帧门控，不是停拍状态机）。

## 2. 目标架构与当前落点

目标流程是**标定垫锚定的停拍静帧**：移动 → 停稳 ≥300 ms → 门控通过 → 单帧静帧落盘 → 标定垫给出尺度真值与桌面特征；停拍期间可暂停 AR 预览抓全分辨率静帧（依赖 spike 2/3 的平台能力）。

本次把其中不依赖新硬件能力的部分做成可开关的增量能力，默认全部关闭，旧流程与旧数据包不受影响：

1. **IMU 门控**：`ProcessFrame` 在质量计算后查询 ±30 ms 窗口的 `ImuWindowStats`，样本数 ≥3 且 `imu_angular_speed_rad_s > imuGateRadS` 时计 `imuRejects`、`selection_=kShake`、不落盘，UI 提示“手抖或移动过快，请停稳后再拍”。即使门控关闭，窗口统计仍会写入帧质量与运行时状态。
2. **ROI 清晰度门控**：锚点存在时把物体锚点投影到当前帧并聚合分块指标；门控开启且 `roiTiles > 0` 时 `blur = roi_sharpness < sharpnessThreshold`，否则保持原整幅清晰度判定。写入器会按同一规则复核，防止元数据与门控结果不一致。
3. **停拍状态机**：未实现（需要真机验证停拍延迟与 AR 预览切换行为）。

## 3. 实施步骤

1. **离线 spike 1（先量化，不改采集行为）**
   - `scripts/analyze_pose_imu_lag.py`：从 `frames.jsonl` + `imu.csv` 估计时钟偏移（相邻 AR 位姿旋转角 vs 陀螺积分扫描），计算每帧 ±30 ms 窗口的均值/峰值与候选门限（0.10/0.15/0.20/0.35 rad/s）通过率；附单测。
   - 对仓库样本包实跑，确认时钟是否对齐、0.10 rad/s 门控下能保留多少帧（结果见 §7）。
2. **离线审计脚本**
   - `scripts/audit_capture_bundle.py`：按 §4 重算 KPI，可选读入重建侧 `--external` 报告，输出文本或 JSON；`training_ready` 仅在全部 MUST 通过时为 true；退出码 0/1/2。附单测。
3. **Native P0-2**
   - `ImuWindow`（512 样本环形缓冲、互斥锁、闭区间查询、忽略非正时间戳与非有限值）。
   - `FrameQuality` 增 IMU 字段；`CaptureApp::PushImuSample`、`SetImuGate`（0–5 rad/s，采集中不可改）、`SetRoiSharpnessGate`；状态 JSON、manifest、阶段统计同步；NAPI 与 ArkTS 接线。
   - 主机回放测试：高角速度帧被拒、停稳帧保留并带陀螺元数据、配置非法值被拒、采集中不可改。
4. **Native P0-3 / P1-1**
   - `MeasureImageQuality` 改为统一 luma 采样并增加 4×4 tile 网格（每 tile 上限 12500 样本）。
   - `ProjectAnchorToImage` / `ComputeRoiMetrics`（GL c2w 约定，`depth=-zc`，`radiusPx` 夹在 `[0.06, 0.30×min(w,h)]`）。
   - `ResolveDepthLayout` + `DepthReject` 诊断码；`ReadDepthImage` 错误信息带 `w×h rowStride pixelStride length`。
   - `frame_span_ms` 与 `duration_ms` 分离；写入器质量复核与 JSON 输出。
5. **校验器与服务端**
   - `validate_capture.py` 增加新可选字段的类型/一致性检查（不要求旧包提供）；`test_validate_capture.py` 增加 `test_quality_metadata` 覆盖合法与逐项损坏用例。
   - `capture_api/validation.py` 校验通过后调用 `audit_capture_bundle.audit_bundle`，把 `training_ready`、MUST 失败/未知项与原因写入 `summary.audit`；审计异常降级为 advisory 失败结果，不影响校验结论。
   - `capture_api/catalog.py` 投影 `training_ready` / `audit_reasons`；`web/app.js` 详情面板显示“训练就绪”。
6. **文档与全量回归**（本文与 README 更新、全部主机测试复跑）。

## 4. 改动范围

新增：

- `scripts/analyze_pose_imu_lag.py`、`scripts/test_analyze_pose_imu_lag.py`
- `scripts/audit_capture_bundle.py`、`scripts/test_audit_capture_bundle.py`
- `entry/src/main/cpp/src/capture/imu_window.h`、`entry/src/main/cpp/src/capture/roi_metrics.h`
- `docs/capture_quality_upgrade.md`（本文）

修改（Native）：

- `capture_types.h`：`ModeConfig::roiSharpnessGate`；`FrameQuality` 增 IMU、tile 与 ROI 字段；`DepthReject`；`FrameMeta` 增 `depthSdkStatus/depthRejectReason`；`CapabilityProbe` 与 `CaptureStats` 增对应字段。
- `capture_gate.h`：`Decision::kShake`。
- `image_utils.h/.cpp`：tile 清晰度/亮度、`ResolveDepthLayout`、`ReadDepthImage` 诊断。
- `capture_app.h/.cpp`：IMU 窗口与门控、锚点投影 ROI、状态 JSON、重置/统计/提示。
- `capture_writer.h/.cpp`：配置透传、质量复核、帧 JSON 与 manifest 新字段。
- `app_napi.h`、`napi_manager.h/.cpp`、`module.cpp`、`types/libentry/index.d.ts`：`pushImuSample`、`setImuGate`、`setRoiSharpnessGate`。

修改（ArkTS）：

- `utils/ImuRecorder.ets`：构造器接受陀螺回调，在追加样本后转发给 native。
- `pages/Index.ets`：状态字段与默认值；采集开始时挂接回调；切换模式/深度时同步两个门控；物体模式设置面板新增“防抖门控（IMU）”“主体 ROI 清晰度门控”两个开关（仅未开始阶段可改）。

修改（脚本 / 测试 / 服务端）：

- `scripts/validate_capture.py`、`scripts/test_validate_capture.py`、`scripts/test_capture_ui.cjs`
- `tools/capture_replay/stub/ar/ar_engine_core.h`、`tools/capture_replay/main.cpp`
- `capture_api/validation.py`、`capture_api/catalog.py`、`capture_api/web/app.js`、`capture_api/test_integration.py`
- `README.md`

## 5. 数据契约变更（全部为可选新增，旧包继续通过）

`frames.jsonl` → `quality`：

| 字段 | 类型 | 说明 |
|---|---|---|
| `imu_angular_speed_rad_s` | number \| null | ±30 ms 窗口内 `‖ω‖` 均值；无样本或为 0 时为 null |
| `imu_angular_speed_max_rad_s` | number \| null | 同窗口峰值，且 ≥ 均值 |
| `imu_sample_count` | int ≥0 | 窗口内样本数；为 0 时上面两项必须为 null |
| `roi_sharpness` | number \| null | ROI 内面积加权清晰度；`roi_tiles=0` 时 null |
| `roi_mean_luma` | number \| null | ROI 内面积加权平均亮度（0–255） |
| `roi_tiles` | int 0–16 | 与 ROI 重叠面积 ≥25% 的 tile 数 |
| `sharpness_tiles` / `luma_tiles` | 各 16 个 number | 4×4 分块清晰度 / 亮度（行优先） |

`manifest.json`：

| 字段 | 说明 |
|---|---|
| `frame_span_ms` | 首末落盘帧时间跨度；帧数 ≤1 时为 0。与 `duration_ms` 分离 |
| `depth_spec.sdk_status` | 最近一次深度采集 SDK 返回码 |
| `depth_spec.last_reject_reason` | `DepthReject` 码：0 无 / 1 获取失败 / 2 元数据 / 3 平面数据 / 4 布局 / 5 内参拟合 |
| `capture_config.imu_gate_rad_s` | 0 表示关闭，否则 0–5 rad/s |
| `capture_config.roi_sharpness_gate` | bool |
| `capture_stats.selection_skips.imu_shake` | 被 IMU 门控拒绝的候选帧数 |
| `capture_stats.imu_rejects` | 与 `imu_shake` 相等；各阶段同名字段之和等于顶层值 |

运行时状态 JSON（`getStatus`）新增：`depth_sdk_status`、`depth_reject_reason`、`imu_angular_speed_rad_s`、`imu_angular_speed_max_rad_s`、`imu_samples`、`imu_gate_rad_s`、`imu_rejects`、`roi_sharpness_gate`。

NAPI：`pushImuSample(id, timestampNs, gx, gy, gz)`、`setImuGate(id, limitRadS): boolean`、`setRoiSharpnessGate(id, enabled): boolean`。

校验器新增规则：`frame_span_ms ≥0`；`imu_gate_rad_s ∈ [0,5]`；`roi_sharpness_gate` 为 bool；IMU 峰值 ≥ 均值且 `imu_sample_count=0` 时两者为 null；`roi_tiles` 与 ROI 值/null 一致、`roi_mean_luma ∈ [0,255]`；tile 数组长度 16 且亮度 ≤255；`capture_stats.imu_rejects == selection_skips.imu_shake` 且等于阶段之和；`depth_spec.error_code≠0` 而 `last_reject_reason=0` 给出告警（兼容旧写入器）。

## 6. 审计脚本与服务端语义

`scripts/audit_capture_bundle.py`：

```powershell
python -B scripts/audit_capture_bundle.py $bundle
python -B scripts/audit_capture_bundle.py $bundle --external recon_report.json --json audit.json
```

- 退出码：0 = `training_ready=true`；1 = 非就绪；2 = 用法错误（目录不存在或 external 不可读）。
- KPI 级别：MUST（`camera_lock`、`camera_meta_complete`、`luma_jump_p90`、`imu_omega_peak_p90`、`roi_sharpness_low_frames`、`resolution`、`object_area_median`、`ba_focal_delta_pct`、`ba_principal_point_px`、`calibration_verified`、`orientation_explicit`、`clock_aligned`）、SHOULD（`depth_valid_rate`、`vio_ba_center_p90_mm`、`vio_ba_rotation_mean_deg`、`table_plane_residual_mm`、`ground_truth_error`、`loop_closed`、`max_frame_gap_ms`）、结果指标（`usable_frame_rate`、`mask_iou_median`、`psnr_holdout_db`）。
- `training_ready` 仅在存在帧且 MUST 无 fail、无 unknown 时为 true；不采信应用自报的 `quality_summary` 或常量 `training_ready`。
- 服务端 `capture_api/validation.py` 的 `VERSION = "capture-v1.1+single_source_v2+v1.3+kpi-audit1"`；校验通过后附带 `audit`（`training_ready`、`summary`、`reasons` 最多 20 条截断 200 字、`must_fail`、`must_unknown`）。审计失败只降级为 `training_ready=false`，不改变校验结论，也不阻塞归档；`catalog.detail()` 投影 `training_ready` 与 `audit_reasons`，界面详情显示“训练就绪：是/否 + 前 3 条原因”。

## 7. 离线实跑结果

样本包 `captures/capture_object_20261211_205638`（旧 v1.2 包，无 IMU 门控、无 ROI 字段）：

```powershell
python -B scripts/analyze_pose_imu_lag.py captures/capture_object_20261211_205638
```

- 帧数 73，`frame_span_ms = 27453.7`，`duration_ms = 29862`（差值即停拍/准备间隔，旧字段无法区分）。
- 时钟：最佳偏移 -5 ms，残差 rms 1.155，相关系数 0.962 → 同一单调时钟，偏移在容差内。
- ±30 ms 窗口 `‖ω‖` 均值：p50 0.2378、p90 0.5319、max 0.8407 rad/s。
- 门限模拟（通过帧 / 73）：≤0.10 rad/s 均值 12、峰值 7、曝光后置窗口 13；≤0.35 rad/s 均值 54、峰值 48。
- 结论：按 P0-2 的 0.10 rad/s 门控，连续移动抓帧只能保留 7–13 帧，无法满足 60–120 帧覆盖；必须采用“移动 → 停稳 → 抓帧”的停拍协议，门控应作为停拍后的落盘确认。

审计样本（当前旧包预期非就绪，因为缺少 `camera_controls`、`camera_meta`、`calibration_verified`、显式位姿变换等字段）：

```powershell
python -B scripts/audit_capture_bundle.py captures/capture_object_20261211_205638
```

## 8. 验证命令与本次结果

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\syntax_check.ps1
node --test scripts/test_capture_ui.cjs
python -B scripts/test_validate_capture.py
python -B -m unittest scripts.test_analyze_pose_imu_lag scripts.test_audit_capture_bundle
powershell -NoProfile -ExecutionPolicy Bypass -File tools\capture_replay\run.ps1
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Suite
python -B -m unittest capture_api.test_integration capture_api.test_password_auth
```

本次结果：

- `syntax_check.ps1`：14 个文件通过。
- `test_capture_ui.cjs`：26/26 通过（新增 IMU 样本转发与门控开关下发用例）。
- `test_validate_capture.py`：ALL TESTS PASSED（新增 `test_quality_metadata` 合法与 13 项损坏用例）。
- `scripts` 单测：21 项通过（`analyze_pose_imu_lag` 10 + `audit_capture_bundle` 11）。
- `capture_replay/run.ps1`：全部通过，含 `QualityTests`（IMU 窗口、锚点 ROI 投影、tile 聚合、深度布局 9 种布局、stub 深度读取）、IMU 门控、ROI 门控、`depth layout ps1_bytes/ps1_samples/bad_layout`；产物再经 `validate_capture.py --capture-quality` 与 `--strict-v1-2` 通过。
- `writer_smoke -Suite`：PASS 18 个写入器用例；`--free --depth-probe-fail` 出现预期告警 `last_reject_reason=0`（旧 stub 仅写 `error_code`）。
- `capture_api`：27 项通过（10 项需 PostgreSQL/MinIO 跳过），含 audit 降级、`training_ready` 投影与 v1.3 详情往返。

## 9. 真机 Spike 步骤（待执行）

前置：`scripts\build.ps1` 构建并安装；`hdc list targets` 有设备；采集后取回包并执行 `validate_capture.py` 与 `audit_capture_bundle.py`。当前机器无连接设备，以下步骤未实测。

### Spike 1：深度拒绝原因

1. 物体模式打开深度采集，拍 10–20 帧后结束。
2. 采集期间抓 hilog：`hdc shell hilog | Select-String "depth image rejected|depth"`，记录 `copied=.. reason=..` 与 `depth_spec.sdk_status/last_reject_reason`。
3. 查看 `manifest.json` 的 `depth_spec`：`present`、`error_code`、`sdk_status`、`last_reject_reason`、`frames`。
4. 判据：`depth_valid_rate ≥95%`；若仍失败，按 `reason` 区分 1 获取失败 / 2 元数据 / 3 平面数据 / 4 布局 / 5 内参拟合。若 `reason=4` 且 `rowStride/pixelStride` 仍不满足当前三种布局，回填日志中的实际数值。若硬件/会话确实不支持，改为 `depth_spec.supported=false` 且不再每帧重试。

### Spike 2：AR 预览与静帧分辨率

1. 在 AR Engine 会话中探测 `AcquireCameraImage` 实际返回尺寸与支持的配置，以及能否并行开启 photo stream（此前记录 `photo_stream_supported=false`，回调 `ret=7400102`）。
2. 验证停拍时暂停 AR 预览、抓一张全分辨率静帧再恢复预览的可行性与恢复耗时。
3. 判据：落盘图像 ≥2048×1536；若平台限制无法达到，在文档中书面记录限制并采用替代方案（停拍静帧）。

### Spike 3：CameraKit AE/AWB/AF 锁定与逐帧 `camera_meta`

1. 检查 AR Engine 会话能否并发使用 CameraKit 会话读取/锁定 AE、AWB、AF 与逐帧曝光元数据；或在启动 AR 会话前完成锁定并验证会话期间保持不变。
2. 能取到则在 manifest `camera_controls` 写 `ae_locked/awb_locked/af_locked=true`，逐帧写 `camera_meta` 六项（`exposure_time_ns`、`iso`、`wb_gains_rggb`、`focus_distance_diopter`、`zoom_ratio`、`lens_id`），并记录 `SENSOR_ROLLING_SHUTTER_SKEW`（如可得）。
3. 判据：`camera_lock` 与 `camera_meta_complete` 两项 MUST 通过；若不可行，记录平台限制，以 IMU 稳定性门控 + ROI 亮度跳变作为替代验收项，并在审计中保留 FAIL/UNKNOWN 不伪造通过。

### Spike 4：标定垫 PnP 与 AR 位姿对比

1. 制作 A3 哑光 ChArUco 标定垫（格边长 ≥25 mm），物体置于垫中央，四周外露。
2. 采集 20+ 帧含标定垫的图像，离线做 PnP 得每帧 `c2w_pad`，与 `frames.jsonl` 的 `pose_c2w_gl` 对比。
3. 判据：尺度一致性（标定垫尺度 vs VIO 尺度偏差）、旋转残差（去掉常量偏置后应明显小于当前 0.49°）、桌面平面拟合残差 `<0.5 mm`。回填标定垫规格、`ground_truth.dimensions_mm` 与 `calibration_source/calibration_id`。

### Spike 5：参考会话旋转残差 vs 角速度回归

1. 用真实采集包运行 `analyze_pose_imu_lag.py --json`，得到每帧窗口均值/峰值。
2. 重建侧计算掩码偏移或 VIO/BA 旋转残差，对 `‖ω‖` 做线性回归估计滚动快门读出时间，并核对 0.10 rad/s 门限下的偏移是否 ≤3 px。
3. 判据：落盘帧 `imu_angular_speed_max_rad_s` p90 ≤0.10、max ≤0.15；偏移中位数 ≤3 px。据此决定是否调整 UI 常量 `IMU_GATE_LIMIT_RAD_S` 与 `capture_config.imu_gate_rad_s`，并在真机记录中写明实测门限。

## 10. 已知限制与后续

- **停拍状态机未实现**：当前 IMU 门控在连续采集流程中拒帧，默认关闭；按离线样本，启用 0.10 rad/s 后连续移动几乎无法通过，正式采集必须改用停拍静帧流程。
- **ROI 相对门控未实现**：当前 ROI 门控为 `roi_sharpness < sharpnessThreshold`（绝对阈值），尚未实现“≥0.6×会话滚动中位数 + 绝对下限 120”的相对条件；`quality_summary.sharpness_pass_rate` 仍按原逻辑统计。
- **未改的应用侧能力**：AE/AWB/AF 锁定、`camera_meta`、高分辨率静帧、拍距限制、`calibration_verified` 与显式位姿变换、标定垫与真值、回环、低仰角覆盖。
- **审计的未知项**：`camera_lock` 等在旧包中为 unknown 并导致 `training_ready=false`，这是预期行为；重建侧 KPI（BA、VIO/BA 残差、平面残差、真值误差、IoU、PSNR）需 `--external` 报告。
- **writer_smoke 告警**：旧测试 stub 仅设置 `error_code` 不写 `last_reject_reason`，产生校验器告警，属兼容性提示，不影响用例通过。
- 离线阈值与滚动快门读出时间均为候选值，需 spike 5 实测后固化。
