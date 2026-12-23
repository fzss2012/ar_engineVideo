# 采集重构记录与验收边界

2026-12-12（2026-12-16 补充细节补拍 v1.3） · HarmonyOS AR Engine · `single_source_v2`

**范围限定为采集端。** 关注相机取帧、画质、视角覆盖、传感器记录、写入可靠性和数据导出。[首轮真机短包](capture_device_20261212.md)已完成，完整三圈仍待实测。详见[真机操作步骤](device_test.md)。

2026-12-16 起，物体模式支持**整体 + 细节两阶段采集**（见第 4 节）：未进入细节补拍时仍输出 v1.2 包，进入后整包为 v1.3。细节参数为待 T0 实机标定的候选值。

## 1. 重构前问题与实现

对应[重构前审查](gsplat_capture_review.md)中的编号，原审查里的源码行号和测试结果属于当时的版本。

| 问题 | 当前实现 | 尚需验证 |
|---|---|---|
| P0-1 写入出错仍能显示完成 | 每帧暂存 JPEG 和可选 PNG，发布文件后追加 JSONL 并刷新。当前行失败时尝试截回上一有效偏移，撤销本帧文件。首个错误停止接收，零帧或错误禁止进入成功态 | 设备存储耗尽、应用被杀和掉电。逐行 flush 不保证物理持久化 |
| P0-2 内参与位姿存在歧义 | 同时保留原始与变换后的观测。检查位姿、焦距、尺寸、旋转和纵横比。图像网格和位姿绕光轴分别变换，无法适配时拒收 | 标定板实测裁剪、变焦、去畸变、轴向以及相机实际输出对应关系 |
| P0-3 异步 photo 回调归属不明 | 移除线上 photo 回调和超时换源。当前 ARFrame 取 CameraImage、位姿、相机模型和各自可用的时间戳。会话内固定源和尺寸 | 同一 ARFrame 的读出仍需验证曝光时刻、实际镜头和像素网格。2K photo 暂停使用 |
| P0-4 中心超时与共享状态 | 物体侧移定位最长 12 秒，手动指定初距或人像最长 3 秒，过期代次的结果丢弃。首帧入队后禁止重锁。组件回调核对实例，结束旧页面不会释放同 ID 的新实例 | 高频切后台、页面切换、真实调度延迟 |
| P0-5 文件保存成功与采集达标混用 | 分别检查文件完整性、采集质量和中断情况。界面核对当前包名和帧数 | 完整三圈、不同光照和长时间运行 |
| P1 覆盖、中心、计时和深度 | 按真实扇区置位，用提交后的帧更新进度。中心标为估算。加速度和陀螺仪一起启动或明确降级。保留可选深度和置信度，停用端上 PLY | 估计中心可能偏离主体，覆盖格不保证主体可见。深度和 IMU 需要另测精度与时序 |

## 2. 采集链与坐标

- [采集控制](../entry/src/main/cpp/src/capture/capture_app.cpp)请求 1440×1080 预览和 AUTO 对焦，记录配置读回值。若含深度的配置失败，用新的 RGB 配置重试。AUTO 不代表 AF、AE 或 AWB 已锁定。2K photo 若重新引入，应独立成段，先证明请求归属、视场、标定与时间配对。
- [图像读取](../entry/src/main/cpp/src/capture/image_utils.cpp)只接受可核实的三平面 YUV_420_888。逐行核对行跨度、像素跨度和末行长度，允许 U/V 共享底层缓冲区。复制后释放 SDK 图像，异步转 RGB 和 JPEG 95。无法确认布局时报告尺寸、平面数、格式和 SDK 状态。
- [几何变换](../entry/src/main/cpp/src/capture/capture_geometry.h)保留 SDK 参考网格。原始字段为 `intrinsics_raw`、`pose_raw_c2w_gl`，导出结果为 `intrinsics`、`pose_c2w_gl`。位姿为相机到世界，平移单位米，四元数 xyzw，矩阵按行写出。相机约定 GL 右、上、后。转换为 OpenCV 相机轴时右乘 `diag(1,-1,-1,1)`，需要世界到相机时再求逆。
- 首帧按实际纵横比选择参考内参方向，同向用 0°，宽高互换暂用逆时针 90°，其他比例拒收。选择依据写入 `orientation_source=grid_assumption`，首次入队后固定。几何比例本身不能确定正反方向或 180° 翻转。位姿补偿独立，默认 0°。旋转只改变对应的坐标表示，原始 JPEG 网格保留。逆时针 90° 的点变换为 `(u,v) → (v,W−1−u)`，之后等比缩放采用像素中心 `s·(u+0.5)−0.5`。按 Brown 模型假设切向项变为 `(−p2,p1)`。文件系数顺序为 `k1,k2,k3,p1,p2`，传给其他库前按目标模型显式重排。相同纵横比仍可能有裁剪，`calibration_verified=false`。
- `timestamp_ns` 记录 ARFrame 时间，`rgb_timestamp_ns` 和 `depth_timestamp_ns` 分别记录对应图像时间，缺失值保留为空。先后收到的传感器样本和首张图像不能测得时钟偏移，故 `clock_offset_ns=null`、`clock_aligned=false`。使用 64 位整数读取纳秒值。深度以毫米 uint16 PNG 保存，`alignment_verified=false`。AR Engine 深度图为低分辨率（实测 256×256），与 RGB 1440×1080 宽高比不同；深度内参由 RGB 参考内参旋转后按深度尺寸独立缩放 x/y，并在帧记录写 `uniform_scale=false`、`alignment_verified=false`，不丢弃深度帧。深度时间戳缺失时写 `null`。
- 深度读取时点：候选帧在同一 ARFrame 上**先取深度再取 RGB CameraImage**（首帧需先用 RGB 尺寸确定网格方向，故首帧在 RGB 之后取深度）。若首次请求返回 `ARENGINE_ERROR_FATAL`（1009200001），在 RGB 拷贝后重试一次，日志会写 `depth image available only after RGB acquisition (retry succeeded)` 以区分两种顺序。深度读取失败不阻塞 RGB；失败次数与错误码写入状态、报告和 `depth_spec`，首次成功写 `depth image acquired: WxH frame=N`。
- 深度可用性探测：未采集（idle/finished）时 workflow 每 0.5 秒调用一次 `AcquireDepthImage16Bits` 后立即释放，日志在状态变化时写 `depth probe: available WxH` 或 `depth probe: unavailable status=<code>`；结果写入 `getStatus` 的 `depth_probe_available`、`depth_probe_status`、`depth_probe_wh`、`depth_ever_available`。`1009200001` 按华为 AR Engine 错误码文档是“接口调用失败”（内部创建对象失败、内部运行异常、或设备可能不支持该特性），不保证等待后可用；若探测与采集期持续返回该码，按设备/系统深度管线问题记录（重启应用后再复测），不要把它当作单帧“数据尚未就绪”。

## 3. 如何判定完成

[选帧](../entry/src/main/cpp/src/capture/capture_gate.h)与[覆盖计算](../entry/src/main/cpp/src/capture/coverage_policy.h)使用不同的更新时机。入队成功才移动选帧参考，文件和 JSONL 提交后才增加覆盖、帧数和已保存帧率。队列容量 3，队满跳过并计数。跟踪在第一帧前中断会清空旧中心，允许重新定位。已经入队后失跟、时间倒退或轨迹突跳会终止该段。

| 物体模式 | 初始策略 |
|---|---|
| 中心和位置 | 默认通过移动瞄准计算初始中心，手动按 0.45 m 估算需要明确点击。深度只作辅助记录。只在估算距离 0.40–0.60 m 内消耗采集格名额，超界时提示调整。估算有偏时需要重开一段 |
| 关键帧 | 4 次稳定观测起步。距上次入队至少 250 ms，平移 ≥2 cm 或旋转 ≥3°，同时平移 ≥8 mm，排除原地转动 |
| 图像 | 中心区域宽、高各取 50%。拉普拉斯方差初值 ≥55，平均亮度 35–235。阈值需真机校正 |
| 三圈 | 仰角分段 [0°,22°)、[22°,52°)、[52°,85°]，建议沿 5–15°、30–45°、60–75° 拍摄。每层 12 扇区，每格最多先收 3 张，格内方位差至少 6°。36 格齐后每格可补至 4 张 |
| 保存和评级 | 最少 60 帧，目标 90，上限 120。达标要求三层掩码均为 4095。跟踪不连续、覆盖或数量不足均为 C。A/B 只描述采集情况。已保存帧经过筛选，清晰度通过率可能接近 100%，需同时看候选帧通过率和拒帧数 |

上表是整体阶段（未进入细节补拍时）的口径；进入细节补拍后的参数、锚点与阶段判定见第 4 节。

[页面控制](../entry/src/main/ets/pages/Index.ets)协调 [IMU](../entry/src/main/ets/utils/ImuRecorder.ets) 与[异步写盘](../entry/src/main/cpp/src/capture/capture_writer.cpp)。手动结束和达到帧数上限使用同一收尾顺序。

1. `recording` 等待 IMU 启动或明确停用，再开放收帧。启动阶段可并行估算中心。
2. `draining` 关闭入队，结束传感器记录。IMU 临时文件写完、同步并改名后才作为有效文件交付。
3. `finishing` 排空队列并核实日志长度，发布最终清单。成功时原生为 `finished`、清单为 `completed`。失败时原生为 `failed`，尽力写 `aborted`，若清单本身无法发布，目录可能保留 `recording`。
4. [校验器](../scripts/validate_capture.py)用 `--strict-v1-2` 检查数据完整性。`--capture-quality` 增加新配置、有效唯一图片、基线、目标投影、距离、每层覆盖及最大方位缺口等检查。仍需抽查实际主体是否在画面内、纹理是否清晰。房间模式的回起点判断只使用位置，不能证明视觉闭环。

### 首帧前的侧移定位

[OrbitCenter](../entry/src/main/cpp/src/capture/orbit_center.h) 从各相机位置出发，沿相机局部 −Z 轴计算瞄准射线。移动时要让准星落在物体同一细节上。估算值对应瞄准点，不能视为真实几何中心。

- 至少 6 个不同位置，最多保留 32 个。有效横向跨度至少 8.5 cm，视线夹角至少 7°。重复位置、纯旋转及时间跳变不能形成有效结果。
- 至少 75% 的位置支持同一估计，最后一个位置必须有效。支持点的射线偏差不超过 18 mm，均方根偏差不超过 10 mm。这些阈值限制内部一致性，不代表实际空间精度。
- 首帧入队前可重试，开始收帧后冻结中心。物体模式定位超时不自动切换成 45 cm。手动选择时写入 `scene_anchors.method=manual_45cm`。侧移成功写入 `aim_rays` 以及 `ray_fit` 的位置数、横向跨度、夹角和均方根偏差。
- 中断后通过 `stop_tracking_reason` 保留失跟时 SDK 提供的原因。SDK 没提供原因时不推断。页面显示已写入帧数，本段仍保持中止状态。

### 选帧提示与统计口径

- 采集时若距上次入队超过 1.2 秒，按情况提示侧移、继续绕行或切换已拍满的格子。距离过近、过远及高度超界独立提示。中心依赖估算，不能据此断言物体已出画。
- `capture_stats.selection_skips` 按跟踪观测次数分别统计位移不足、距离超界、仰角超界、当前格已满和方位重复。重复时间戳、起步期和最小时间间隔内的观察不计入。主动跳过不计入写盘丢帧。
- `quality_candidates` 是进入图像质量检查的候选数。`candidate_sharpness_pass_rate` 等于（候选数 − 模糊拒收数）÷ 候选数。新报告使用这一口径。若清晰度和亮度都不合格，仅计为模糊。通过清晰度检查后仍可能被亮度检查拒绝或因队列满而跳过。
- `sharpness_pass_rate` 只统计已保存图片。正式完成的新版采集包应满足候选数等于模糊拒收、亮度不合格、写盘队列丢弃和成功入队之和。

## 4. 细节补拍阶段（v1.3）

物体模式可在同一次采集、同一 AR 会话与同一世界坐标系内，从整体环绕进入一次近距细节补拍，最终仍只生成一个采集包。实现契约见[采集契约 v1.3](capture_contract_v1.3.md)，标定方案见[T0 实机标定](detail_calibration_t0.md)。以下细节参数除注明外均为候选初值，待 T0 冻结。

### 4.1 版本与阶段状态机

- 未进入细节阶段时，清单仍为 `gsplat_arengine_capture_v1.2`，字段、帧记录与行为不变。调用 `beginDetailPhase` 后整包输出 `gsplat_arengine_capture_v1.3`，新增 `capture_phases` 与 `max_total_frames`。仓库校验器同时接受 v1.1、v1.2、v1.3；旧 v1.2 校验器不能可靠读取 v1.3 包。服务端准入同时接受 v1.2 与 v1.3，校验类型分别记为 `strict-v1-2`、`strict-v1-3`，其他/未知版本或校验器未预期异常记为 `unknown`（不回退成 `strict-v1-2`）；归档只做严格完整性准入，细节 0 帧或未达标的 v1.3 包仍可发布，由目录接口与页面展示细节状态。
- 阶段顺序为 `overall` → `detail` → 收尾。整体阶段保持现有物体协议（0.40–0.60 m、目标 90 / 上限 120 帧、36 格）。细节阶段每包最多一次，不可返回 `overall`；达到 64 帧自动结束整段，用户也可随时结束。两个阶段共用一次 `draining → finishing → finished` 收尾，只生成一个采集包。
- 整体阶段达到 120 帧仍自动结束，用户需在此之前点击细节补拍。跟踪中断、时间跳变、格式变化、写入失败沿用现有中止逻辑：只要已有帧入队，整段进入 `draining` 并以 `aborted` 收尾。细节阶段失跟同样中止整包（包括已完成的整体帧），只能诊断上传；正常归档只接收 `completed` 的 v1.2/v1.3 包。

### 4.2 进入条件

`beginDetailPhase` 仅在同时满足以下条件时返回 `true`：状态为 `recording` 且跟踪正常；整体锚点已锁定；整体已提交帧满足 `CoverageReady`（60–120 帧且 36 格全覆盖）；当前无挂起锚点请求。不满足时返回 `false` 并写 `last_error`，阶段不变。进入后停止接收整体帧，重置细节阶段的选帧门控、覆盖与锚点；细节锚点异步定位（12 s 超时）。定位失败或超时后、且尚无细节帧入队时可调用 `lockDetailAnchor` 重试；定位进行中、锚点已锁定或已入队任何细节帧时返回 `false`，锁定后的 `reference_azimuth_deg` 不再改变。

### 4.3 参数

| 项目 | 整体阶段（不变） | 细节阶段（候选初值） |
|---|---|---|
| 距离带 | 0.40–0.60 m | 0.20–0.40 m |
| 帧数（最少 / 目标 / 上限） | 60 / 90 / 120 | 20 / 45 / 64 |
| 覆盖 | 12 扇区 × 3 层 = 36 格（整圈 360°），每格 3–4 张，格内方位间隔 ≥6° | 8 扇区 × 2 层 = 16 格，每格 3–4 张，格内方位间隔 ≥6°；扇区为参考方位 ±90° 的 180° 扇形（每扇区 22.5°），不绕整圈；层 0 为 0–<35° 水平斜视，层 1 为 35–85° 俯视内腔 |
| 关键帧 | 间隔 ≥250 ms；平移 ≥2 cm 或旋转 ≥3°（同时平移 ≥8 mm） | 间隔 ≥300 ms；平移 ≥1 cm，纯旋转不计入 |
| 清晰度 / 亮度 | 55 / 35–235 | 60（T0 可在 55–75 调整）/ 35–235 |
| 锚点 | `aim_rays`（整体拟合参数） | `aim_rays` + 独立近距拟合参数 |
| 对焦 / 深度 | AUTO / 默认关 | AUTO / 默认关 |
| 整包帧数上限 | — | 184（120 + 64），写入 `max_total_frames` |

细节阶段 `keyframe_rotation_deg=3.0` 保留在配置中，但需同时满足平移门槛，纯旋转不能填入细节覆盖格；`requires_anchor=true`，距离与覆盖按细节锚点计算。细节清晰度/亮度门控使用上表阈值，整体阶段保持 55 / 35–235。

### 4.4 锚点与覆盖

- 细节锚点沿用侧移瞄准 `aim_rays`（同一世界坐标系），采用独立于整体的近距拟合参数：至少 6 个位置、横向基线 ≥0.05 m、射线夹角 ≥8°、RMS 残差 ≤0.006 m、单射线偏差 ≤0.012 m、拟合深度 0.10–0.60 m、超时 12 s。这些是初值，需 T0 验证；失败时不回退到 0.45 m 假定。手动近距估算本期不做，留作 T0 失败后的 fallback。
- 细节锚点是物体表面或内壁上的一个可见点，相机只能位于其可见半球内；细节扇区不按整圈 360° 划分。锁定锚点时的相机方位记为 `reference_azimuth_deg`，取相对方位 `delta = normalize(azimuth − reference_azimuth_deg)` 落在 [−90°, +90°] 内的 180° 扇形，按 22.5° 划分为 8 个扇区，`sector` 为 0–7。`|delta| > 90°` 的位置不计入覆盖（也不应拍摄，视为锚点背面）。帧内 `azimuth_deg` 仍为绕世界 +Y 的绝对方位角。
- 细节锚点结果写入 `capture_phases[detail].anchor`：`method`（`aim_rays` 或 `none`）、`estimated`、`object_anchor_world_xyz`、`reference_azimuth_deg`（仅细节阶段锁定后为数值，其余为 `null`）与 `ray_fit`（`rays`、`baseline_m`、`spread_deg`、`residual_m`；仅 `aim_rays` 时非空）。
- `distance_m` 始终是相机到当前阶段锚点的几何距离估算，不是实测深度；整体锚点与细节锚点不可直接比较。细节帧的 `coverage`（`distance_m`、`azimuth_deg`、`elevation_deg`、`sector`、`layer`）相对细节锚点与细节配置计算，`sector` 按参考方位 ±90° 扇形划分；阶段覆盖汇总 `coverage.azimuth_deg` 为已覆盖扇形跨度，满覆盖 180.0。细节帧入包前严格满足细节距离带；HUD 显示当前估算距离与细节带。

### 4.5 写盘、统计与清单增量

- **帧记录**：整体帧保持 v1.2 字段，不新增字段；缺省 `capture_phase` 即 `overall`，`phase_frame_id == frame_id`。细节帧新增 `"capture_phase":"detail"` 与阶段内从 0 开始的 `"phase_frame_id"`。`frame_id` 全包从 0 连续递增，`images/frame_NNNNNN.jpg` 路径规则不变；`pose`、`intrinsics`、`quality`、`coverage` 结构与 v1.2 相同。
- **writer 分阶段统计**：进入细节后，整体阶段的覆盖与 `quality_summary` 只统计整体帧（含切换时已入队、随后提交的整体帧），不因细节帧改动；writer 按已提交帧分别累计两阶段的 `frames`、`sharpness_pass_rate`、`mean_luma_avg`、`depth_frames` 与覆盖，`quality_candidates`、`blur_rejects`、`light_rejects`、`selection_skips` 等由 producer 侧按阶段计数。顶层 `capture_stats` 为全包汇总（候选清晰率用汇总分子/分母重算），`capture_stats.frames`、`num_frames` 为两阶段总和。
- **manifest 增量**：新增 `max_total_frames`（物体模式 184）与 `capture_phases` 数组。进入细节阶段时固定包含 `overall`、`detail` 两项（顺序固定，detail 0 帧也保留）。每项含 `phase`、`index`、`mode_config`、`frames`、`frame_id_start`、`frame_id_end`、`start_timestamp_ns`、`end_timestamp_ns`、`capture_stats`、`coverage`、`ready`、`anchor`；0 帧阶段的起止帧号与时间戳为 `null`。顶层 `mode_config`、`scene_anchors`、`quality_summary` 仅描述整体阶段；`ready = CoverageReady(phase coverage, phase mode_config, phase frames)`。未进入细节阶段时不写 `capture_phases` 与 `max_total_frames`，与 v1.2 完全一致。
- **校验**：`--strict-v1-2` 对 v1.3 检查结构、统计、阶段归属与文件；`--capture-quality` 对 v1.3 还要求整体阶段 A/B 级完整覆盖与跟踪正常，且细节阶段 `ready=true`、候选清晰率 ≥0.80（候选数 > 0 时）。校验器对细节使用冻结常量，不信任 manifest 自报值。详见[采集契约 v1.3](capture_contract_v1.3.md) 第 7 节与[上传规范](capture_upload_spec.md)。
- **服务端目录与导出**：目录列表/详情从 `manifest` 投影 `schema_version`、`detail_started`、`detail_frames`、`detail_ready`、`detail_cells_hit`、`detail_cells_total`、`detail_target_frames`、`detail_max_frames`；v1.2 包返回 `detail_started=false` 与空 detail 字段，v1.3 细节 0 帧或未达标时 `detail_ready=false`，页面卡片与详情显示包版本和细节阶段状态。`coverage.goal` 按 `coverage_goal.sector_count × elevation_layers` 计算；数据集 `meta/info.json` 的 `schema_version`/`schema_versions` 按已发布完成包（与 `capture_count` 同口径，不含诊断包）的实际版本统计，含 v1.3 时最新版本为 `gsplat_arengine_capture_v1.3`，无完成包时为 `null`/`[]`。

### 4.6 状态 JSON 与 NAPI 增量

- 新增 NAPI：`beginDetailPhase(id): boolean`、`lockDetailAnchor(id): boolean`。`lockAnchor` 语义不变，仍用于整体阶段首帧前定位；`lockDetailAnchor` 仅在细节锚点定位失败或超时后、且尚未入队任何细节帧时可重试，定位进行中、已锁定或已有细节帧入队均返回 `false`。
- `getStatus` 原有字段中，`frames`、`frames_enqueued` 保持**全包已提交/已入队总帧数**（`manifest.num_frames == status.frames`）；`target_frames`、`max_frames`、`layer_masks`、`cells_hit`、`cells_total`、`sectors_hit`、`sectors_total`、`layers_hit`、`layers_total`、`coverage_ready`、`completion_ratio`、`quality_grade` 表示整体阶段；`distance_m`、`distance_ok`、`distance_min_m`、`distance_max_m`、`azimuth_deg`、`elevation_deg`、`active_layer`、`active_sector`、`anchor_pending`、`anchor_locked`、`anchor_method`、`anchor_estimated`、`anchor_baseline_m` 表示当前阶段（未进入细节时即整体）。
- 新增字段：`phase`（`"overall"`/`"detail"`）、`detail_started`、`overall_frames`、`detail_frames`、`detail_frames_enqueued`、`detail_min_frames`、`detail_target_frames`、`detail_max_frames`、`detail_cells_hit`、`detail_cells_total`、`detail_layer_masks`（长度 2）、`detail_sectors_hit`、`detail_sectors_total`、`detail_layers_hit`、`detail_layers_total`、`detail_completion_ratio`、`detail_coverage_ready`、`max_total_frames`（物体模式 184）。完整语义见[采集契约 v1.3](capture_contract_v1.3.md) 第 4.2 节。

## 5. 主机验证记录

复现命令见 [README](../README.md)。细节补拍（v1.3）实现后的主机回归结果：

| 检查 | 结果 |
|---|---|
| DevEco hvigor Debug 构建（native + ArkTS，`assembleHap` 含签名打包） | 通过 |
| Native 语法检查 `scripts/syntax_check.ps1` | 14/14 编译单元通过（`RenderContext.h` 2 条既有未使用字段警告） |
| ArkTS 页面、IMU 与报告主机测试 `node --test scripts/test_capture_ui.cjs` | 25/25 通过（含细节入口/确认与跟踪条件、细节 5–8 cm 提示、细节 HUD/锚点重试、v1.3 报告与分阶段进度、细节自动收尾/失跟中止、CaptureBundle v1.3 准入、旧状态兼容） |
| Python 校验器 `scripts/test_validate_capture.py` | 全部通过（含 v1.3 通过/拒绝用例与 v1.1/v1.2 旧包回归） |
| 服务端准入与投影单测 `python -B -m unittest capture_api.test_integration.ValidationAdmission capture_api.test_integration.CatalogMetadata` | 15/15 通过：`ValidationAdmission` 8 项（v1.2/v1.3 校验类型、兼容分类、未预期异常归类、0 细节帧归档与目录标记）与 `CatalogMetadata` 7 项（细节阶段摘要、`coverage.goal`、schema 版本统计与导出元数据）；需要 PostgreSQL/MinIO 的集成用例未在本轮运行 |
| Writer `tools/writer_smoke/build_and_run.ps1 -Suite` | 18/18 通过（含 `--detail`：72 整体 + 48 细节，细节参考方位角 30°（非零）；v1.3 清单通过校验器 strict 与 capture-quality） |
| 控制器回放 `tools/capture_replay/run.ps1` | 通过：整体 72 帧 + 细节 64 帧；细节锚点参考方位角为非零 26.565°（`atan2(0.12, 0.24)`），主程序断言 overall 的 `reference_azimuth_deg=null`、detail 的数值与期望一致、相对方位扇区边界（±90.5° 越界、纯旋转不计入）与格内绕回重复间隔；细节包 `--strict-v1-2` 与 `--capture-quality` 通过 |

新增的 v1.3 完整发布链路集成用例（上传→严格校验→发布→目录/详情投影）位于 `capture_api/test_integration.py`，需要 PostgreSQL/MinIO 测试环境，本轮未运行。真机 T0 标定与 T6 验收尚未执行，候选参数与界面流程需按 T0 文档在真机确认。
