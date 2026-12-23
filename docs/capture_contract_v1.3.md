# 采集契约 v1.3：整体 + 细节两阶段（实现契约）

2026-12-16 · 状态：实现已落地，T0 实机参数待标定

本文件是 [issue 001](issues/001-detail-closeup-capture.md) 与评审建议落地后的实现契约，补充 [v1.2 契约](capture_contract_v1.2.md)。v1.2 文档继续描述无细节阶段的采集包，字段与行为不变。

## 1. 版本与兼容性

- 未进入细节阶段的采集继续输出 `schema_version=gsplat_arengine_capture_v1.2`，`manifest.json`、`frames.jsonl` 与 v1.2 完全一致。
- 一旦调用 `beginDetailPhase` 进入细节阶段，最终清单输出 `schema_version=gsplat_arengine_capture_v1.3`，包含 `capture_phases` 与 `max_total_frames`。
- 校验器同时接受 v1.1、v1.2、v1.3；旧 v1.1/v1.2 采集包走原逻辑。旧 v1.2 校验器会拒绝 v1.3 包（`num_frames` 可超过 `mode_config.max_frames`，细节帧距离带不同），因此含细节包只承诺由 v1.3 读取方与 v1.3 服务端接收。
- `capture_mode` 仍为 `object`；细节不是新的公开采集模式。

## 2. 阶段与状态机

- `overall`：现有物体模式协议，0.40–0.60 m、目标 90 / 上限 120 帧、36 覆盖格、AUTO 对焦，参数与实现不变。
- `detail`：仅物体模式可用，每个采集包最多一个细节阶段，且不可返回 `overall`。
- 进入条件（`beginDetailPhase`）：`recording` 且跟踪正常；整体阶段已锁定锚点；整体已提交帧满足 `CoverageReady`（60–120 帧且 36 格全覆盖）；当前无挂起锚点请求。未满足时返回 `false`，错误写入 `last_error`。
- 进入后：停止接收整体帧；重置本阶段选帧门控、覆盖与锚点；异步执行细节锚点定位（12 s 超时）。定位失败或超时后，可在细节阶段尚未入队任何细节帧、且没有挂起定位请求时调用 `lockDetailAnchor` 重试；定位进行中、细节锚点已锁定或已入队任何细节帧后调用返回 `false` 并写入 `last_error`，不得重锁或改写已锁定的参考方位。
- 细节阶段完成（用户结束、或细节帧数达到上限）沿用 `draining → finishing → finished` 收尾一次，产出单个采集包。整体阶段在 120 帧时仍按原行为自动结束；因此用户需在整体自动结束前点击细节补拍。
- 失跟、时间跳变、格式变化、写入失败沿用现有中止逻辑：只要已有帧入队，整段进入 `draining` 并以 `aborted` 收尾。细节阶段失跟同样中止整包（包括已完成的整体帧），只能诊断上传。
- 细节阶段帧上限（64）达到时自动结束整段。整包物理上限 = 整体上限 + 细节上限 = 184 帧。

### 2.1 细节阶段候选参数（待 T0 实机标定后冻结）

| 参数 | 值 | 说明 |
|---|---|---|
| min_frames_for_report | 20 | 细节阶段 `ready` 的最低帧数 |
| target_frames | 45 | 建议目标 |
| max_frames | 64 | 8 扇区 × 2 层 × 每格 4 张 |
| min_interval_ms | 300 | 选帧最小间隔 |
| keyframe_translation_m | 0.01 | 细节阶段要求真实平移 ≥ 1 cm，纯旋转不计入 |
| keyframe_rotation_deg | 3.0 | 保留字段；细节阶段需同时满足平移门槛 |
| distance_band_m | [0.20, 0.40] | 上限与整体下限 0.40 衔接；下限不预设 0.15 |
| sector_count / elevation_layers | 8 / 2 | 扇区为细节锚点正前方 ±90° 的 180° 扇形（每扇区 22.5°，相对参考方位角），而非整圈 360°；层 0：0–<35° 水平斜视；层 1：35–85° 俯视内腔；`coverage_goal.azimuth_deg` 冻结为 180.0 |
| 每格张数 | 未满格时 3，全 16 格后最多 4 | 与整体规则一致 |
| 格内方位间隔 | 6° | 沿用整体 |
| sharpness_threshold | 60.0 | 候选值，待 T0 标定（可在 55–75 调整） |
| luma_band | [35, 235] | 沿用 |
| requires_anchor | true | 细节帧按细节锚点计算距离/覆盖 |

细节锚点使用 `aim_rays`（同一世界坐标系），但采用独立于整体的近距拟合参数（初值，待 T0 验证）：至少 6 个位置、横向基线 ≥ 0.05 m、射线夹角 ≥ 8°、RMS 残差 ≤ 0.006 m、单射线偏差 ≤ 0.012 m、拟合深度 0.10–0.60 m、超时 12 s。方法写入 manifest 的 `capture_phases[detail].anchor.method` 与 `ray_fit`。

细节锚点是物体表面/内壁上的一个可见点，相机只能位于其可见半球内；因此细节扇区不按整圈 360° 划分，而是以锁定锚点时的相机方位作为 `reference_azimuth_deg`，取相对方位 `delta = normalize(azimuth - reference_azimuth_deg)` 落在 `[-90°, +90°]` 内的视野，按 22.5° 划分为 8 个扇区。`|delta| > 90°` 的位置不计入覆盖（也不应拍摄，视为在锚点背面）。帧中的 `azimuth_deg` 仍为世界坐标系下的绝对方位角，`sector` 为相对参考方位计算出的 0–7 扇区。

细节阶段清晰率/亮度门控使用上表阈值；整体阶段仍使用 55 / 35–235。

## 3. 距离与覆盖语义

- `distance_m` 始终是相机到**当前阶段锚点**的几何距离估算，不是实测深度。整体锚点通常近物体中心，细节锚点是瞄准点/可见表面，二者不可直接比较。
- 细节帧的 `coverage.azimuth_deg / elevation_deg / sector / layer / distance_m` 相对细节锚点与细节配置计算；`azimuth_deg` 为绕世界 +Y 的绝对方位角，`sector` 按 `reference_azimuth_deg ± 90°` 扇形划分。阶段覆盖汇总 `coverage.azimuth_deg` 为已覆盖扇形跨度（满覆盖 180°）。
- 细节帧进入采集包前严格满足细节距离带；提示文案显示当前估算距离与细节带。

## 4. NAPI 与状态 JSON

### 4.1 新增 NAPI

```ts
export const beginDetailPhase: (id: string) => boolean;
export const lockDetailAnchor: (id: string) => boolean;
```

`lockAnchor` 语义不变（整体阶段首帧前定位）。`lockDetailAnchor` 仅在细节阶段、细节锚点定位失败或超时后且尚未入队任何细节帧时可重试；定位进行中、锚点已锁定或已有细节帧入队均返回 `false`。

### 4.2 `getStatus` 增量字段

原有字段语义：`frames`、`frames_enqueued` 保持**全包已提交/已入队总帧数**（与现状一致，`manifest.num_frames == status.frames`）；`target_frames`、`max_frames`、`layer_masks`、`cells_hit`、`cells_total`、`sectors_hit`、`sectors_total`、`layers_hit`、`layers_total`、`coverage_ready`、`completion_ratio`、`quality_grade` 表示**整体阶段**；`distance_m`、`distance_ok`、`distance_min_m`、`distance_max_m`、`azimuth_deg`、`elevation_deg`、`active_layer`、`active_sector`、`anchor_pending`、`anchor_locked`、`anchor_method`、`anchor_estimated`、`anchor_baseline_m` 表示**当前阶段**（未进入细节时就是整体）。

新增字段：

- `phase`: `"overall" | "detail"`
- `detail_started`: boolean
- `overall_frames`: 已提交整体帧数
- `detail_frames`: 已提交细节帧数
- `detail_frames_enqueued`: 已入队细节帧数
- `detail_min_frames`, `detail_target_frames`, `detail_max_frames`
- `detail_cells_hit`, `detail_cells_total`
- `detail_layer_masks`: 长度为 2 的数组
- `detail_sectors_hit`, `detail_sectors_total`
- `detail_layers_hit`, `detail_layers_total`
- `detail_completion_ratio`, `detail_coverage_ready`
- `max_total_frames`: 184（物体模式）；其他模式为当前模式上限
- `overall_distance_m` 等不新增；HUD 使用当前阶段距离字段
- 深度状态（v1.2 已有并在此文档统一列出）：`depth_supported`、`depth_enabled`、`depth_frames`、`depth_attempts`、`depth_errors`、`depth_error_code`；空闲探测字段 `depth_probe_available`、`depth_probe_status`、`depth_probe_wh`、`depth_ever_available`。`depth_probe_status = 1009200001` 表示 `AcquireDepthImage16Bits` 返回接口调用失败（FATAL），不是“继续等待即可”的单帧未就绪。

## 5. `frames.jsonl` 增量

- 整体阶段帧保持 v1.2 字段，不加字段；缺省 `capture_phase` 即 `overall`，其 `phase_frame_id == frame_id`。
- 细节阶段帧新增：`"capture_phase":"detail"` 与 `"phase_frame_id":<该阶段从 0 开始的序号>`。
- `frame_id` 保持全包从 0 连续递增，图像文件路径规则不变。
- 帧的 `pose`、`intrinsics`、`quality`、`coverage` 结构与 v1.2 相同。

## 6. `manifest.json` v1.3

顶层字段与 v1.2 相同的部分：`schema_version`、`capture_profile`、`mode_config`、`scene_anchors`、`quality_summary`、`num_frames`、`capture_stats`、`image_spec`、`depth_spec`、`imu_spec`、`capability_probe`、`capture_config`、`camera_controls` 等。语义：

- `mode_config`、`scene_anchors`、`quality_summary`：**仅整体阶段**，与 v1.2 同义。
- `num_frames`、`capture_stats.frames`：全包总帧数，等于 `frames.jsonl` 行数，也等于各阶段帧数之和。
- `capture_stats` 其余字段：全包汇总（`selection_skips` 各键求和；`quality_candidates`、`blur_rejects`、`light_rejects` 求和；`candidate_sharpness_pass_rate` 用汇总分子/分母重算；`sharpness_pass_rate`、`mean_luma_avg`、`depth_frames` 按全包已提交帧汇总）。
- 新增 `max_total_frames`：`overall.max_frames + detail.max_frames`（物体模式为 184）。
- 新增 `capture_phases`：数组，进入细节阶段时包含 `overall`、`detail` 两项（顺序固定）；detail 阶段即使 0 帧也保留。每项字段：

```json
{
  "phase": "detail",
  "index": 1,
  "mode_config": {
    "min_frames_for_report": 20, "target_frames": 45, "max_frames": 64,
    "min_interval_ms": 300, "keyframe_translation_m": 0.01, "keyframe_rotation_deg": 3.0,
    "distance_band_m": [0.2, 0.4],
    "coverage_goal": {"azimuth_deg": 180.0, "elevation_layers": 2, "sector_count": 8},
    "sharpness_threshold": 60.0, "luma_band": [35.0, 235.0]
  },
  "frames": 41,
  "frame_id_start": 72,
  "frame_id_end": 112,
  "start_timestamp_ns": 1760000000000000000,
  "end_timestamp_ns": 1760000018000000000,
  "capture_stats": {
    "frames": 41,
    "quality_candidates": 55,
    "blur_rejects": 10,
    "light_rejects": 4,
    "candidate_sharpness_pass_rate": 0.8182,
    "sharpness_pass_rate": 1.0,
    "mean_luma_avg": 118.5,
    "selection_skips": {"motion": 12, "distance": 3, "elevation": 0, "cell_full": 2, "repeat_angle": 1},
    "depth_frames": 0
  },
  "coverage": {
    "cells_hit": 16, "layer_masks": [255, 255], "azimuth_deg": 180.0,
    "sectors_hit": 8, "sectors_total": 8, "layers_hit": 2, "layers_total": 2, "loop_closed": false
  },
  "ready": true,
  "anchor": {
    "method": "aim_rays", "estimated": true,
    "object_anchor_world_xyz": [0.12, -0.31, -0.52],
    "reference_azimuth_deg": 12.5,
    "ray_fit": {"rays": 7, "baseline_m": 0.061, "spread_deg": 14.2, "residual_m": 0.003}
  }
}
```

阶段 `capture_stats.quality_candidates` 等由 producer 侧计数，`frames`/`depth_frames`/`sharpness_pass_rate` 由 writer 已提交帧计数；`ready = CoverageReady(phase coverage, phase mode_config, phase frames)`（不含 `tracking_ok`）。`anchor.method` 可为 `aim_rays` 或 `none`；`ray_fit` 仅在 `aim_rays` 时非空；`reference_azimuth_deg` 仅细节阶段锁定后为数值，其余为 `null`；0 帧阶段的 `frame_id_start`、`frame_id_end`、`start_timestamp_ns`、`end_timestamp_ns` 为 `null`。

服务端目录接口从已存储的 manifest 投影只读摘要供页面展示：`schema_version`、`detail_started`、`detail_frames`、`detail_ready`、`detail_cells_hit`、`detail_cells_total`、`detail_target_frames`、`detail_max_frames`。v1.2 包（无 `capture_phases`）返回 `detail_started=false`、detail 各字段为 `null`；v1.3 包返回 `detail` 阶段的实际值，0 帧或未达标时 `detail_ready=false`。这些字段只用于观察，不改变归档准入（`status=completed` 的 v1.3 包经严格完整性校验即可归档，细节 0 帧亦同）或顶层 `quality_summary.grade`。

## 7. 校验器规则

- `schema_version` 接受 v1.1、v1.2、v1.3。v1.1/v1.2 沿用原校验路径。
- 本地 CLI 的 `--strict-v1-2` 与 `--strict-v1-3` 是同义的严格完整性入口（均接受 v1.1/v1.2/v1.3）；服务端按 manifest schema 将其记录为 `strict-v1-2` 或 `strict-v1-3`。
- v1.3 中顶层 `mode_config` 仍按 object 规范校验，但不再用 `mode_config.max_frames` 作为总帧数上限；改为逐阶段校验：整体阶段的帧数范围（60–120）、帧数上限 120、距离带 0.40–0.60、关键帧与覆盖格门控使用校验器内冻结的整体阶段常量（object 规范），不读取顶层 `mode_config` 或 `capture_phases[overall].mode_config` 的自报值放行；细节阶段使用冻结的细节常量（上表；不从 manifest 自报值放行），帧数 ≤ 64、距离带 0.20–0.40、覆盖 8×2 层、格内重复间隔 6°、细节层划分 35°，扇区按 `reference_azimuth_deg ± 90°` 的 22.5° 扇形映射、`sector` 0–7，`|delta|>90°` 与层越界均视为无效覆盖。
- 每帧按阶段归属校验：缺少 `capture_phase` 视为 `overall`（其 `phase_frame_id` 应等于 `frame_id`）；`detail` 帧必须有 `capture_phase=detail` 且 `phase_frame_id` 从 0 连续；阶段顺序必须为 overall → detail，不允许回退。
- 覆盖与锚点可见性按阶段锚点重算；细节帧投影检查使用 `capture_phases[detail].anchor.object_anchor_world_xyz`。
- 顶层 `capture_stats` 检查与阶段统计、帧数据的一致性；`quality_summary` 只按整体阶段帧/覆盖/清晰度重建。
- `--strict-v1-2`（严格完整性）对 v1.3 检查结构、统计、阶段与文件，不要求达到质量帧数/覆盖；`--capture-quality` 对 v1.3 额外要求整体阶段 A/B 级完整覆盖与跟踪正常，且细节阶段 `ready=true`、候选清晰率 ≥ 0.80（candidate_sharpness_pass_rate，候选数 > 0 时）。若细节阶段 0 帧，integrity 通过但 quality 失败。
- 服务端 `capture_api` 准入同时接受 v1.2 与 v1.3，调用同一校验器，并保留 v1.2 包的 `strict-v1-2` 校验类型；v1.3 记录 `strict-v1-3`。其他版本（v1.1、未知或缺失 `schema_version`）以及校验器未预期异常记为 `unknown`；诊断上传记为 `diagnostic`。服务端只做严格完整性准入，不因细节阶段 0 帧或未 `ready` 拒绝归档，相关状态经目录接口展示。

## 8. 真机 T0 标定项（尚未完成）

以下数值是候选初值，T0 完成前不得视作实测结论：细节距离带 0.20–0.40 m、清晰度阈值 60、锚点拟合参数、层级划分 35°、自动对焦在 0.20 m 附近的清晰率与跟踪稳定性、内腔目标上的锚点锁定成功率。标定步骤与记录模板见 [detail_calibration_t0.md](detail_calibration_t0.md)。
