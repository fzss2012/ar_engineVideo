# [Feature] 支持近距细节与内腔采集：整体环绕 + 细节补拍

| 字段 | 内容 |
|---|---|
| 类型 | Feature / 采集协议 |
| 优先级 | P1（影响微小结构、纹理与内腔等高质量 3DGS 细节） |
| 状态 | 实现中/部分实现：T0 实机标定与真机验收待完成 |
| 日期 | 2026-12-15（2026-12-16 更新） |
| 关联文档 | [采集契约 v1.3](../capture_contract_v1.3.md) · [采集契约 v1.2](../capture_contract_v1.2.md) · [single_source_v2](../single_source_v2.md) · [真机操作](../device_test.md) · [T0 实机标定](../detail_calibration_t0.md) |
| 涉及代码 | `entry/src/main/cpp/src/capture/*`、`entry/src/main/ets/pages/Index.ets`、`scripts/validate_capture.py`、`capture_api/*` |

## 1. 背景与问题

采集端目前以物体模式（三圈环绕，0.40–0.60 m）作为首个验收场景，可以从整体上重建桌面物体。但用户需要进一步捕捉**微小结构**（细纹理、文字、边缘）以及**内腔/内部结构**；一旦将手机靠近目标，HUD 会提示“估算距离太近，请往后退一点，回到提示范围后继续采集”，该帧被拒收，无法进入采集包。

### 复现步骤

1. 选择“物体”模式，按现有流程完成侧移定位，距物体约 45–50 cm 开始采集。
2. 将手机靠近目标，希望拍摄细纹理、细部结构或内腔。
3. 当相机到估算锚点的距离小于 0.40 m 时，HUD 出现“估算距离太近”提示，帧被以 `kDistance` 拒收。

### 现状与根因

- **距离带是协议硬编码，不是硬件限制。** 物体模式 `distanceBandMinM = 0.40`、`distanceBandMaxM = 0.60`（[capture_app.cpp](../../entry/src/main/cpp/src/capture/capture_app.cpp) `MakeModeConfig`）；人物模式为 1.0–1.5 m。
- **提示与拒收来自锚点距离检查。** `requiresAnchor` 为真时，距离小于下限即提示“估算距离太近”（[capture_app.cpp](../../entry/src/main/cpp/src/capture/capture_app.cpp) `UpdateHintLocked`），`CaptureGate::CheckView` 返回 `kDistance` 并计入 `selection_skips.distance`（[capture_gate.h](../../entry/src/main/cpp/src/capture/capture_gate.h)、[capture_app.cpp](../../entry/src/main/cpp/src/capture/capture_app.cpp) `ProcessFrame`）。
- **距离不是真实深度测量。** 当前冻结版本中深度默认关闭，`distance_m` 是相机位姿到估算锚点的几何距离；锚点来自初始视线 0.45 m 假定或侧移瞄准射线。靠近物体时几何距离自然跌破 0.40 m。
- **物体模式的帧预算与覆盖格不适合细节补拍。** 目标 90 帧、上限 120 帧，36 个覆盖格（12 扇区 × 3 俯仰层，每格 3–4 张），规则围绕整体环绕设计；近景会占用格子名额，总帧数无法同时容纳整体环绕与大量细节。
- **校验器也固定了距离带。** `scripts/validate_capture.py` 的 `MODE_SPECS` 固定 object 距离带 0.40–0.60 m，`--capture-quality` 会排除带外帧，因此只改 native 配置会造成校验失败。
- **AR Engine 能力边界。** 只能设置 `AUTO`/`FIXED` 对焦，没有对焦距离、变焦、镜头切换、AE/AWB/AF 锁定或曝光时间接口；近距拍摄只能依赖物理靠近、AUTO 对焦收敛和清晰度门控。当前图像源为 1440×1080 CameraImage，JPEG 95。
- **当前临时可行路径。** 自由模式 `requiresAnchor = false`，没有锚点距离带检查，因此不会触发过近提示且上限 300 帧；但自由模式没有整体锚点、完成标准和细节引导，只能作为临时补拍，不适合作为正式的多尺度重建数据方案。

## 2. 目标

1. 在不改变现有物体模式整体协议的前提下，允许用户在标定后的近距离带内采集细节与内腔，不再误报“过近”。
2. 在**同一 AR 会话、同一世界坐标系、同一个采集包**内完成“整体环绕 + 细节补拍”，保证位姿和尺度一致。
3. 细节阶段有自己的锚点、覆盖引导、帧预算和清晰度门控，并且所有数据真实可追溯（不伪造深度、对焦距离、变焦或镜头信息）。
4. native、ArkTS、validator、服务端准入与契约文档同步更新；旧版本采集包继续通过校验。
5. 为后续精细化 3DGS 重建（微纹理、内腔可见面）提供可用输入。

## 3. 非目标

- 不把物体模式 0.40–0.60 m 距离带直接放宽作为最终方案（会破坏整体环绕协议、覆盖格语义和既有校验约定）。
- 不取消清晰度/亮度门控；不承诺任何距离下都能对焦清晰。
- 不承诺重建镜头无法看到的隐藏内部区域；内腔只采集视线可达的可见内壁。
- 不在本期重新启用 2K photo stream、数字变焦、超广角微距镜头切换或 AE/AWB/AF 锁定。
- 本期不实现多个细节区域（多个 `detail_region`）与独立 `detail` 模式（见“备选方案”）。
- 本期不修改重建/训练流水线；服务端只同步 v1.2/v1.3 准入与校验类型。v1.3 包中的 `capture_phases` 与帧阶段字段需由重建端按阶段识别，相关改造与验收不在本期。
- 本期不实现显式手动近距估算；仅作为 T0 标定失败后的 fallback（见第 4.2 节与第 8 节）。

## 4. 方案设计（物体模式内的两阶段采集）

### 4.1 总体流程

1. **整体阶段（overall）**：保持现有物体模式协议不变：0.40–0.60 m、目标 90 / 上限 120 帧、36 覆盖格、AUTO 对焦、现有清晰度/亮度门控。未进入细节补拍时，行为与产物完全同 v1.2。
2. **进入细节补拍（detail）**：仅当采集中（`recording`）、跟踪正常、整体锚点已锁定、整体已提交帧满足 `coverage_ready`（60–120 帧且 36 格全覆盖）且无挂起锚点请求时允许进入，由 `beginDetailPhase` 校验；不满足时返回 `false` 并写入 `last_error`。进入后停止接收整体帧，页面切换为细节阶段，重置选帧门控、覆盖与锚点。将准星对准要补拍的细节或内腔开口，缓慢侧移约 5–8 cm，以 `aim_rays` 重新定位**细节锚点**（同一世界坐标系，12 s 超时，不回退到 0.45 m 假定）；超时可在尚未入队细节帧前通过 `lockDetailAnchor` 重试。整体阶段达到 120 帧仍自动结束，因此需在此之前进入细节。
3. **细节阶段**：按细节配置收帧；HUD 显示“阶段：细节”、细节帧数/目标/上限、细节覆盖格、当前估算距离与细节距离带（0.20–0.40 m，候选）以及补拍方向提示。细节扇区以锁定锚点时的相机方位为参考，只覆盖正前方 ±90° 的 180° 扇形（8 扇区 × 22.5° × 2 层），不要求绕整圈。细节每包最多一个阶段且不可返回 `overall`。用户可随时结束；达到细节上限 64 帧时自动结束整段。
4. **收尾**：整体阶段和细节阶段共用现有 `draining → finishing → finished` 收尾顺序，最终只产出一个 bundle。细节阶段失跟、时间跳变、格式变化或写入失败沿用现有中止逻辑：已有帧入队则整段以 `aborted` 收尾（包括已完成的整体帧），只能按诊断包上传。

### 4.2 细节阶段参数（候选初值，待 T0 实机标定后冻结）

| 参数 | 当前值/候选 | 说明 |
|---|---|---|
| `capture_mode` | 仍为 `object` | 细节不是新的公开采集模式，通过 `capture_phases` 区分阶段 |
| 版本 | 进入细节输出 `gsplat_arengine_capture_v1.3`；未进入保持 `v1.2` | 不是 v1.2 的可选字段扩展 |
| 距离带 | 0.20–0.40 m（候选，待 T0 标定） | 上限与整体下限 0.40 衔接；下限不预设 0.15，由 T0 取清晰率 ≥80% 且跟踪稳定的最远接近距离 |
| 锚点 | 细节目标表面，`aim_rays` + 独立近距拟合参数：≥6 位置、基线 ≥0.05 m、夹角 ≥8°、RMS ≤0.006 m、单射线偏差 ≤0.012 m、深度 0.10–0.60 m、超时 12 s | 与整体锚点同世界坐标系但不可直接比较；方法写入 `capture_phases[detail].anchor` 与 `ray_fit`；手动近距估算本期不做，留作 T0 失败 fallback |
| 关键帧 | 平移 ≥1 cm 且间隔 ≥300 ms；`keyframe_rotation_deg=3.0` 保留，纯旋转不计入 | 比整体更密，便于近距离视差 |
| 帧预算 | 最少 20 / 目标 45 / 上限 64 | 8 扇区 × 2 层 × 每格 4 张；整包物理上限 184 = 整体 120 + 细节 64，写入 `max_total_frames` |
| 覆盖目标 | 8 扇区 × 2 层，共 16 格；扇区为参考方位 ±90° 的 180° 扇形（每扇区 22.5°），不绕整圈；层 0 水平斜视 0–<35°，层 1 俯视内腔 35–85° | 未满 16 格时每格最多 3 张，满格后最多 4 张；格内方位间隔 ≥6°；35° 分层待 T0 确认 |
| 参考方位 | 锁定细节锚点时的相机方位记为 `reference_azimuth_deg` | 扇区按相对方位落在 ±90° 内映射为 0–7；相对方位超过 ±90° 的位置不计入覆盖（锚点背面） |
| 清晰度阈值 | 60.0（候选，T0 可在 55–75 调整） | 中心 50% ROI 拉普拉斯方差；整体保持 55 |
| 亮度带 | 35–235 | 内腔偏暗需补光；低于下限拒收并提示 |
| 对焦 | AUTO | AR Engine 无对焦距离/AF 状态接口，清晰度门控兜底 |
| 深度 | 默认关闭 | 与整体一致；不把估算距离写成实测深度 |
| 要求锚点 | `requires_anchor=true` | 细节帧按细节锚点计算距离与覆盖 |

### 4.3 提示与引导

- 细节阶段不再显示“估算距离太近”，改为显示当前估计距离与细节距离带；超出细节带仍提示并拒收。
- 细节阶段按细节锚点与参考方位 ±90° 扇形计算扇区与层，给出“水平斜视/俯视内腔/补光/放慢移动”等短提示；细节覆盖达标提示“细节覆盖已达标，可以结束”。
- 以锁定视角为前方，覆盖左右各 90° 的 180° 扇形；绕到锚点背面（相对方位超过 ±90°）不计入覆盖，也不会填入细节格。
- 内腔方向提示示例：将准星指向开口中心，从上方和侧向斜视内壁；避免纯旋转和快速移动；画面清晰后再移动。
- 细节阶段发生跟踪中断、格式变化或写入失败时，沿用现有中止/错误处理，整包中止且不静默丢弃已写入帧；页面与报告显示已提交帧数与本段中止状态。

### 4.4 数据契约（已定稿，详见采集契约 v1.3）

- **版本策略**：未进入细节阶段输出 `gsplat_arengine_capture_v1.2`，字段与行为不变；调用 `beginDetailPhase` 后整包输出 `gsplat_arengine_capture_v1.3`，含 `capture_phases` 与 `max_total_frames`。校验器同时接受 v1.1、v1.2、v1.3；旧 v1.2 校验器会拒绝 v1.3 包。服务端 `capture_api` 准入同时接受 v1.2 与 v1.3（`capture_profile` 仍为 `single_source_v2`），校验类型分别记录 `strict-v1-2`、`strict-v1-3`。
- **`manifest.json`**：`capture_mode` 仍为 `object`。顶层 `mode_config`、`scene_anchors`、`quality_summary` 仅描述整体阶段，与 v1.2 同义；`num_frames`、`capture_stats.frames` 为全包总帧数（等于 `frames.jsonl` 行数及两阶段帧数之和）；`capture_stats` 其余字段为全包汇总（`selection_skips` 各键求和，`quality_candidates`、`blur_rejects`、`light_rejects` 求和，`candidate_sharpness_pass_rate` 用汇总分子/分母重算，`sharpness_pass_rate`、`mean_luma_avg`、`depth_frames` 按全包已提交帧汇总）。新增 `max_total_frames`（物体模式 184）与 `capture_phases` 数组；进入细节阶段时固定包含 `overall`、`detail` 两项（detail 即使 0 帧也保留）。每项含 `phase`、`index`、`mode_config`、`frames`、`frame_id_start`、`frame_id_end`、`start_timestamp_ns`、`end_timestamp_ns`、`capture_stats`、`coverage`、`ready`、`anchor`；`anchor.method` 为 `aim_rays` 或 `none`，`reference_azimuth_deg` 仅细节阶段锁定后为数值（其余为 `null`），`ray_fit` 仅 `aim_rays` 时非空；0 帧阶段的起止字段为 `null`；阶段 `quality_candidates` 等由 producer 计数，`frames`/`depth_frames`/`sharpness_pass_rate` 由 writer 已提交帧计数，`ready = CoverageReady(阶段覆盖, 阶段 mode_config, 阶段帧数)`（不含 `tracking_ok`）。
- **`frames.jsonl`**：整体阶段帧保持 v1.2 字段，不新增字段；缺省 `capture_phase` 即 `overall`，其 `phase_frame_id == frame_id`。细节帧新增 `"capture_phase":"detail"` 与阶段内从 0 开始的 `"phase_frame_id"`。`frame_id` 全包从 0 连续递增，图像路径规则不变；`pose`、`intrinsics`、`quality`、`coverage` 结构与 v1.2 相同；细节帧覆盖相对细节锚点与细节配置计算，`sector` 按 `reference_azimuth_deg ± 90°` 的 22.5° 扇形映射，阶段 `coverage.azimuth_deg` 为 180° 扇形的已覆盖跨度（满覆盖 180.0）。
- **NAPI 与状态 JSON**：新增 `beginDetailPhase(id): boolean`、`lockDetailAnchor(id): boolean`；`lockAnchor` 语义不变。`getStatus` 新增 `phase`、`detail_started`、`overall_frames`、`detail_frames`、`detail_frames_enqueued`、`detail_min_frames`、`detail_target_frames`、`detail_max_frames`、`detail_cells_hit`、`detail_cells_total`、`detail_layer_masks`、`detail_sectors_hit`、`detail_sectors_total`、`detail_layers_hit`、`detail_layers_total`、`detail_completion_ratio`、`detail_coverage_ready`、`max_total_frames`。原有 `frames`、`frames_enqueued` 保持全包已提交/已入队总帧数（`manifest.num_frames == status.frames`）；`target_frames`、`max_frames`、覆盖等字段仍表示整体阶段；距离、方位、仰角、当前格等表示当前阶段。完整列表见[契约 v1.3 第 4.2 节](../capture_contract_v1.3.md)。
- **校验器**：v1.1/v1.2 沿用原校验路径；v1.3 逐阶段校验：整体沿用 object 上限 120 与 0.40–0.60 m，细节使用冻结常量（不从 manifest 自报值放行）：≤64 帧、0.20–0.40 m、8×2 层、格内重复间隔 6°、35° 层界，扇区按 `reference_azimuth_deg ± 90°` 的 22.5° 扇形映射（`sector` 0–7），相对方位超过 ±90° 与层越界视为无效覆盖；每帧按阶段归属校验（缺省 `capture_phase` 视为 `overall`，`detail` 帧 `phase_frame_id` 从 0 连续，阶段只能 `overall → detail`）；按阶段锚点重算覆盖与投影；校验顶层与阶段统计一致性；`--strict-v1-2` 对 v1.3 检查结构/统计/阶段/文件，`--capture-quality` 额外要求整体 A/B 级完整覆盖与跟踪正常，且细节 `ready=true`、候选清晰率 ≥0.80（候选数 > 0 时）。
- **重建端**：本期不修改重建流水线。下游需按 `capture_phases` 与帧的 `capture_phase` 识别阶段，不能把两阶段帧混作同一环绕。

### 4.5 改动清单

- **native**（`entry/src/main/cpp/src/capture/`）：阶段状态机与 `DetailModeConfig`、细节锚点重定位与独立近距参数、按阶段选帧/覆盖/提示/状态 JSON、细节帧自动上限、writer 分阶段统计与 `capture_phases`/帧阶段字段/manifest 输出；保持整体阶段常量与旧字段不变。
- **ArkTS**（`entry/src/main/ets/pages/Index.ets` 及 NAPI 类型）：状态结构新增阶段字段；“细节补拍”入口与确认提示；HUD 显示阶段、细节帧数/覆盖/距离；报告页展示分阶段结果；模式说明更新，并兼容旧状态 JSON。
- **validator**（`scripts/validate_capture.py`、`scripts/test_validate_capture.py`）：v1.3 阶段校验与冻结细节常量、帧阶段字段、阶段帧数上限、覆盖与质量检查、旧包兼容与测试用例。
- **服务端准入**（`capture_api/`）：同时接受 v1.2 与 v1.3，调用同一校验器；v1.2 校验类型 `strict-v1-2`，v1.3 校验类型 `strict-v1-3`；不修改重建流水线。
- **文档**：新增[采集契约 v1.3](../capture_contract_v1.3.md)与[T0 标定方案](../detail_calibration_t0.md)，更新 [single_source_v2.md](../single_source_v2.md)、[device_test.md](../device_test.md)、[README.md](../../README.md)、[capture_upload_spec.md](../capture_upload_spec.md) 与 [capture_contract_v1.2.md](../capture_contract_v1.2.md) 的适用范围说明。

## 5. 实施任务

- [ ] **T0 实机标定（先做，决定参数；待真机，当前未执行）**
  - [ ] 按 [T0 标定方案](../detail_calibration_t0.md)，在 0.40 / 0.35 / 0.30 / 0.25 / 0.20 / 0.15 / 0.12 m 各至少 3 次试验，记录候选清晰率、合焦耗时、模糊拒收、亮度拒收、VIO 中断、细节锚点锁定成功与耗时、残差与绝对误差。
  - [ ] 选择清晰率 ≥80% 且跟踪稳定的最远接近距离为细节距离带下限，标定细节清晰度阈值；覆盖低纹理、高光、杯盒内腔与不同补光。
  - [ ] 产出标定记录，确认后的距离带、阈值、锚点参数冻结到 native、validator 与契约文档。
- [x] **T1 契约与 schema**：确定 v1.3 版本策略、阶段字段、`max_total_frames` 与阶段预算语义；[采集契约 v1.3](../capture_contract_v1.3.md) 与 T0 标定模板已写入。
- [x] **T2 native**：阶段状态机、细节锚点（独立近距参数）、距离带/覆盖/提示、`getStatus` 增量、`beginDetailPhase`/`lockDetailAnchor` NAPI、writer 分阶段统计与 `capture_phases`/帧阶段字段/manifest 输出；补 native 主机测试。
- [x] **T3 ArkTS**：阶段状态与类型、细节补拍入口与确认、HUD 阶段/细节覆盖/距离提示、报告分阶段展示、旧状态 JSON 兼容；补页面测试。
- [x] **T4 validator 与服务端准入**：v1.3 阶段校验（冻结细节常量、帧归属、阶段统计一致性、覆盖与锚点投影），v1.1/v1.2 原路径保留；服务端准入 v1.2/v1.3 与 `strict-v1-2`/`strict-v1-3` 校验类型；同步 `scripts/test_validate_capture.py` 与服务端测试。
- [x] **T5 主机回归**：
  - [x] 新增阶段相关主机用例（native、ArkTS 页面、validator、服务端准入）。
  - [x] `scripts/syntax_check.ps1`（14/14）、`node --test scripts/test_capture_ui.cjs`（21/21）、`python -B scripts/test_validate_capture.py`（全部通过）、writer smoke（18/18，含 `--detail`）、capture replay（整体 72 + 细节 64，v1.3 包通过 strict 与 capture-quality）全部通过；服务端 `ValidationAdmission` 4/4 通过（需 PostgreSQL/MinIO 的集成用例未在本轮运行）；DevEco hvigor Debug `assembleHap` 构建通过。
- [ ] **T6 真机验收（待真机）**：完成一包“整体 + 细节”采集，v1.3 包通过 `--strict-v1-2` 与 `--capture-quality`；对同一物体做无细节/含细节两组重建对比。T0 完成前不开始。

## 6. 验收标准

- **功能**：在标定后的细节距离带内靠近目标不再出现“估算距离太近”的误报；超出细节带仍正确提示并计入 `selection_skips.distance`；未进入细节补拍时整体流程与行为不变；未满足进入条件时 `beginDetailPhase` 返回 `false`。
- **数据**：含整体 + 细节的 v1.3 采集包通过 `--strict-v1-2` 与 `--capture-quality`；无细节包仍为 v1.2 并通过原校验；服务端准入按 `strict-v1-2` / `strict-v1-3` 记录校验类型；每帧可追溯到 `capture_phase`、阶段锚点（细节阶段含 `reference_azimuth_deg`）与阶段覆盖；旧版采集包回归校验通过。
- **质量**：实机标定距离带内，细节候选清晰率 ≥80%（可后续提高到 ≥90%）；验收采集无跟踪中断、无写入丢弃；模糊/过暗帧被正确拒收并给出提示。
- **重建**：同一物体的“仅整体”与“整体 + 细节”两组样本对比，细纹理、文字边缘和内腔可见面在重建结果中有可辨认改善。
- **回归**：现有主机测试全部通过，新增阶段切换、进入条件、细节距离带、细节覆盖、总帧数上限、失跟整包中止、旧包兼容与服务端准入测试。

## 7. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 近距 AUTO 对焦慢或无法合焦 | 细节帧清晰率低、采集挫败 | T0 标定最小可用距离与清晰度阈值（候选 60）；HUD 提示稍作停留、稳定对焦后再移动；不承诺固定对焦能力 |
| 近距离浅景深导致边缘失焦 | 细节帧被拒 | 清晰度门控 + 实机阈值标定；主体占据画面中心；必要时后退 2–5 cm |
| 画面被物体占满、纹理不足导致 VIO 跟踪中断 | 采集中止，整包（含整体帧）只能诊断上传 | 提示保留部分有纹理背景、缓慢平移、避免纯旋转；T0 覆盖低纹理与内腔目标；沿用现有失跟中止逻辑 |
| 内腔偏暗触发亮度拒收 | 内腔帧进不了包 | HUD 保持低光提示；使用外部补光；不降低亮度门控 |
| 细节锚点近距拟合不可用 | 细节阶段无法开始 | 12 s 超时后允许在尚未入队细节帧前调用 `lockDetailAnchor` 重试；T0 验证近距参数；失败时启用 fallback（手动距离估算、锚点策略或阈值/带调整）并更新契约 |
| 三端字段/协议不同步 | 包校验失败或旧包回归 | 以契约 v1.3 为唯一来源；native/ArkTS/validator/服务端同步；validator 加旧包兼容测试 |
| 阶段切换与异步写盘并发 | 统计串阶段、帧号/覆盖错乱 | 整体与细节共用一次收尾；帧携带阶段与阶段内帧号；writer 按已提交帧分阶段统计；新增阶段切换与异常中断测试 |
| 无法拍摄的隐藏内部区域被误认为可重建 | 预期偏差 | 文档与 UI 明确仅采集视线可达内壁 |

## 8. 决定记录（原待确认问题）

1. **待定（T0）**：细节距离带与清晰度阈值的最终数值以 T0 实机标定为准；当前候选为距离带 0.20–0.40 m、清晰度阈值 60（可在 55–75 调整）。T0 未完成前不得视作实测结论；失败时按 T0 文档的 fallback 处理。
2. **已决定**：细节阶段仅在整体阶段 `coverage_ready`（60–120 帧且 36 格全覆盖）、整体锚点已锁定、`recording` 且跟踪正常、无挂起锚点请求时允许进入；由 `beginDetailPhase` 校验，不满足返回 `false` 并写 `last_error`。
3. **已决定**：细节帧预算为最少 20 / 目标 45 / 上限 64；整包物理上限 184 = 整体 120 + 细节 64，由 `max_total_frames` 表达；顶层 `mode_config` 保持整体阶段语义（`max_frames=120`），总帧数与阶段数据由 `capture_phases` 承载。
4. **已决定**：本期只支持单个细节区域、每包最多一个细节阶段且不可返回整体；多个细节区域与独立 `detail` 模式留待后续。
5. **已决定**：采用版本分离：未进入细节阶段输出 v1.2（字段与行为不变）；进入细节阶段后整包输出 v1.3。校验器接受 v1.1/v1.2/v1.3；服务端准入同时接受 v1.2 与 v1.3，校验类型分别记录 `strict-v1-2` 与 `strict-v1-3`；重建端需按 `capture_phases` 识别阶段，本期不修改重建流水线。
6. **已决定**：细节覆盖不影响顶层 `quality_summary.grade`（只描述整体阶段）；细节达标单独写入 `capture_phases[detail].ready` 与状态 `detail_coverage_ready`；`--capture-quality` 对 v1.3 额外要求细节 `ready=true` 且候选清晰率 ≥0.80（候选数 > 0 时）。
7. **已决定**：本期不实现显式手动近距估算；细节锚点使用 `aim_rays` + 独立近距拟合参数。手动近距估算保留为 T0 失败后的 fallback，启用前需更新契约。
8. **已决定**：细节阶段失跟、时间跳变、格式变化或写入失败时整包中止（含已完成的整体帧）；已有帧入队即以 `aborted` 收尾，只能诊断上传。
9. **已决定**：细节锚点是表面/内壁上的可见点，相机只能位于其可见半球；细节覆盖按锁定锚点时的相机方位 `reference_azimuth_deg` 取 ±90° 的 180° 扇形（8 扇区 × 22.5° × 2 层），不要求整圈 360°；相对方位超过 ±90° 不计入覆盖，阶段覆盖汇总 `azimuth_deg` 满覆盖 180.0。

## 9. 评审缺口与处理

1. **版本/服务端**：细节包升级为 v1.3、无细节保持 v1.2；旧 v1.2 校验器会拒绝 v1.3 包，因此含细节包只承诺由 v1.3 读取方与服务端接收。服务端 `capture_api` 准入同时接受 v1.2 与 v1.3（`capture_profile` 仍为 `single_source_v2`），校验类型记为 `strict-v1-2` / `strict-v1-3`。重建流水线本期未改；下游需按 `capture_phases` 与帧的 `capture_phase` 识别阶段。详见[上传规范](../capture_upload_spec.md) 3.4 节。
2. **锚点可行性**：细节锚点不能沿用 0.45 m 假定，也不直接套用整体 `aim_rays` 的宽阈值；沿用同一世界坐标系的 `aim_rays`，另设近距拟合参数（≥6 位置、基线 ≥0.05 m、夹角 ≥8°、RMS ≤0.006 m、单射线偏差 ≤0.012 m、深度 0.10–0.60 m、12 s 超时），锁定结果写入 `capture_phases[detail].anchor`。细节锚点是表面/内壁上的一个可见点，相机只能位于其可见半球；覆盖按锁定视角参考方位 ±90° 的 180° 扇形（8 扇区 × 22.5° × 2 层）计算，不要求整圈 360°，`reference_azimuth_deg` 写入 `capture_phases[detail].anchor`。参数仍是初值，需 T0 在内腔、低纹理和高光目标上验证锁定成功率与耗时；手动近距估算本期不做，作为 T0 失败后的 fallback。
3. **并发写盘**：阶段切换不与写盘线程并发修改共享状态。进入细节后整体帧停止入队，细节帧从 0 编号并携带 `capture_phase`/`phase_frame_id`；整体阶段的覆盖与 `quality_summary` 只统计整体帧（含切换时已入队、随后提交的整体帧），不因细节帧改变；writer 按已提交帧分别累计两阶段统计，最终清单只在统一的 `draining → finishing → finished` 收尾时发布一次。
4. **validator 重构**：原校验器仅支持单一 `mode_config`、单一距离带与 `mode_config.max_frames` 总上限。v1.3 改为逐阶段校验：整体沿用 object 常量，细节使用校验器内冻结的细节常量（不信任 manifest 自报值）；校验帧阶段归属、阶段顺序、阶段统计与顶层统计一致性、覆盖与阶段锚点投影；旧 v1.1/v1.2 保持原校验路径；`--strict-v1-2` 与 `--capture-quality` 对 v1.3 增加阶段要求。
5. **预算矛盾**：原提案“细节 45/90、总上限 210”与顶层 `mode_config.max_frames=120` 冲突，且旧 v1.2 校验器/读取方会把 `num_frames > max_frames` 判为异常。现改为细节最少 20 / 目标 45 / 上限 64（8 扇区 × 2 层 × 4 张），整包物理上限 184（120 + 64），顶层新增 `max_total_frames`；顶层 `mode_config.max_frames=120` 只约束整体阶段。
6. **失跟整包作废**：细节阶段与整体阶段同属一个采集包和世界坐标系，不能把已完成的整体帧单独成包。细节阶段失跟、时间跳变、格式变化或写入失败时，已有帧入队即整段收尾为 `aborted`（含整体帧），只能诊断上传；正常归档准入只接收 `completed` 包。该行为在契约 v1.3 第 2 节与上传规范 3.1 节中一致。

## 10. 备选方案

- **独立 `detail` 模式**：新增 `CaptureMode::kDetail` 及独立配置、UI 卡片和校验规则，作为单独 bundle 采集；实现隔离，但两次采集可能不在同一 AR 世界坐标系，且下游需合并两个包。作为两阶段方案不可行时的退路。
- **仅放宽物体模式距离带**：改动最小，但会破坏整体环绕协议和覆盖格语义（近景占用 36 格名额、120 帧上限不足），且仍会被 validator 拒绝，不采纳。
- **自由模式补拍**：当前即可用（`requiresAnchor=false`，无过近提示），适合临时应急；无整体锚点、覆盖引导与完成标准，不作为正式方案。
- **手动近距估算（T0 失败后的 fallback）**：细节锚点锁定失败或近距 `aim_rays` 不可用时，允许用户显式选择/输入近距估算值；需在 manifest 如实记录锚点方法与来源并同步 validator 规则。本期不实现，见第 8 节第 7 条与 [T0 标定方案](../detail_calibration_t0.md)。

## 11. 参考

- [采集契约 v1.3](../capture_contract_v1.3.md)
- [采集契约 v1.2](../capture_contract_v1.2.md)
- [细节补拍 T0 实机标定方案与记录模板](../detail_calibration_t0.md)
- [single_source_v2 实现与验收边界](../single_source_v2.md)
- [采集数据上传、存储与目录管理规范](../capture_upload_spec.md)
- [真机采集记录 2026-12-12](../capture_device_20261212.md)
- [真机安装、采集和导出](../device_test.md)
- [capture_app.cpp](../../entry/src/main/cpp/src/capture/capture_app.cpp)
- [capture_gate.h](../../entry/src/main/cpp/src/capture/capture_gate.h)
- [coverage_policy.h](../../entry/src/main/cpp/src/capture/coverage_policy.h)
- [capture_types.h](../../entry/src/main/cpp/src/capture/capture_types.h)
- [Index.ets](../../entry/src/main/ets/pages/Index.ets)
- [validate_capture.py](../../scripts/validate_capture.py)
