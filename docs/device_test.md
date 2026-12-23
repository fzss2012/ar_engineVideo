# 真机首轮验证 · single_source_v2

[首轮实测记录](capture_device_20261212.md) · 适用 Mate 70 Pro / Pro+，从项目根目录运行 PowerShell。第一轮只需手机、数据线、光线稳定的桌面和一件有文字、侧面有纹理的静止物品。将物品放稳，手机绕它移动。请先关闭深度。标定板用于后续精度测量，连接设备时可以暂不准备。

## 1. 连接与部署

用 USB 连接已解锁的手机，开启 USB 调试，在手机上允许这台电脑连接。用当前目标列表确认连接，历史测试记录中的地址不代表当前设备。

```powershell
$hdc = 'C:\Program Files\Huawei\DevEco Studio\sdk\default\openharmony\toolchains\hdc.exe'
& $hdc list targets
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\device_spike.ps1
```

多台设备时给脚本传 `-Target <connectkey>`，后续 HDC 命令也用 `-t <connectkey>` 指定同一设备。脚本检查签名配置和 HAP 文件，使用 `install -r` 安装并启动 EntryAbility。签名不匹配时保留旧应用及数据，在 DevEco Studio 重新核对调试签名和设备授权后再构建。只在受测应用中授权相机和所需传感器。

## 2. 最短闭环

1. 允许相机访问，确认预览正常，跟踪达到 TRACKING。选择物体模式，关闭深度。用有红、蓝色块和方向明确的文字包装盒，避免透明、镜面和屏幕光源。
2. 手机距物体约 45–50 cm，位置略高于主体。点击“开始采集”，倒计时后保持准星对准物体中心附近同一个细节，同时平稳侧移约 15 cm。移动时需要跟随目标转动镜头，避免站在原地转动。定位前不收帧。12 秒未完成时可以点“重新定位中心”。若实际量过约 45 cm，也可手动选择该估算。
3. 页面显示仰角后，将镜头降至略高于物体中心，估算仰角为 5–15°。绕行约 60–100°，观察低位格是否点亮。等已保存帧数达到 5–10，点击“结束采集”，等保存完成。记录包名、状态和首个错误。短包应为 C，覆盖不足符合预期。
4. 导出后检查 JPEG 中的文字朝向、左右顺序、红蓝颜色和细节。观察相机实际尺寸、参考网格、图像及位姿旋转、RGB 与 AR 时间戳、对焦模式、丢帧和 IMU 状态。先判定能否稳定取得一组配对的 RGB 和位姿。

若没有收帧，先检查 HUD 的跟踪、传感器、中心定位、亮度和清晰度提示。若报告 `unsupported CameraImage`，保留实际宽高、平面数、格式和各 SDK 返回码。若报告参考网格与图像尺寸冲突，先确认方向和裁剪，避免强行缩放或改低分辨率绕过。

物理握姿和图像网格要分开记录。应用使用竖屏布局，横握手机仍可能记录竖向预览区域。以 `image_spec.intrinsics_reference_wh` 与 `image_spec.actual_wh` 确认参考网格是否同向，不凭手机握法断言命中了某条适配路径。

## 3. 细节补拍（物体模式，v1.3）

细节补拍在同一世界坐标系、同一采集包内追加近距细节与内腔帧，不另起采集包。距离带 0.20–0.40 m、清晰度阈值 60、细节锚点参数和 35° 层划分均为候选初值，以 [T0 标定](detail_calibration_t0.md) 结果为准。

1. 先按第 2 节完成物体模式整体阶段。点击“细节补拍”前，整体阶段须已锁定锚点，且已提交帧达到 60–120 帧、36 个覆盖格全部点亮（`coverage_ready`）；整体阶段达到 120 帧会自动结束，需在此之前操作。未达标时入口会被拒绝并显示原因。
2. 点击“细节补拍”，再点击变为“确认进入细节阶段”的按钮确认。整体帧停止接收，页面切换到细节阶段并重新定位细节锚点（最多 12 秒，不使用 0.45 m 假定）。将准星对准要补拍的细节或内腔开口，保持目标位置不变，缓慢侧移约 5–8 cm；定位期间先不要靠近或大幅转动。定位失败或超时后，在尚未拍下任何细节帧前可点击“重新定位细节”重试；定位进行中、锚点已锁定或已拍下细节帧后不能重锁，参考方位保持不变。
3. 锚点锁定后，页面显示当前阶段、估算距离与细节距离带（0.20–0.40 m）。锚点锁定时的相机方位作为参考方位，覆盖范围是锚点正前方相对参考方位 ±90° 的 180° 扇形（8 扇区 × 22.5° × 2 层）；不需要也不能绕整圈，绕到锚点背面（相对方位超过 ±90°）不计入覆盖。靠近到带内，按 HUD 提示缓慢侧移：先在水平斜视层（0–<35°）拍，再抬高手机俯视内壁（35–85°），逐格补齐 16 格。画面清晰后再移动；模糊、过暗、超出距离带或超出扇形的帧会被拒收，原地纯转动不会消耗细节帧。内腔偏暗时先补光。
4. 细节阶段目标 45 帧、上限 64 帧；至少 20 帧且扇形内 16 格全部点亮后细节覆盖达标。达到 64 帧会自动结束整段，也可在达标后点击“结束采集”。结束时整体与细节统一收尾（draining → finishing → finished），只生成一个包；进入过细节阶段的包版本为 `gsplat_arengine_capture_v1.3`。
5. 细节阶段不可返回整体阶段，每包只支持一个细节阶段。若细节阶段失跟、时间跳变、格式变化或写入失败，整包中止（包括已完成的整体帧），不能按正常包归档，只能按诊断包上传；中止后按第 4 节 `--inspect-interrupted` 只读检查。
6. 导出与校验：`--strict-v1-2` 对 v1.3 包检查文件、统计、阶段归属与阶段数据；`--capture-quality` 额外要求整体阶段达标且细节阶段 `ready=true`、候选清晰率 ≥0.80（候选数 > 0 时）。未进入细节阶段的包仍为 v1.2，按原口径检查。

## 4. 导出和复核

推荐使用已在真机验证的导出脚本。先将 `$target` 和 `$name` 替换为设备列表里的连接地址与页面显示的包名。它只读取指定目录，另建本地目录并执行严格校验。若包已中止则只做中断检查。

```powershell
$target = '<connectkey>'
$name = 'capture_实际包名'
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\receive_capture.ps1 -Target $target -Name $name
# 将 BUNDLE_PATH 的值设为 $bundle 后，可在本机复查完整采集的视角和画质
python -B scripts/validate_capture.py $bundle --capture-quality
```

也可通过 DevEco Studio 的 Device File Browser 导出整个采集目录，或手动从 HDC 调试应用沙箱导出。在受测设备上，调试 shell 从沙箱根目录开始。以下示例适用于只连接一台设备且应用目录下可见 `data/storage/el2/base/haps/entry/files` 的环境。用实际目录替换示例包名，检查接收后的路径层级。

```powershell
$app = 'com.example.ar_enginevideo'
& $hdc shell -b $app ls -l data/storage/el2/base/haps/entry/files
$name = 'capture_实际包名'
$dest = Join-Path $PWD ('captures\device_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $dest | Out-Null
& $hdc file recv -b $app "data/storage/el2/base/haps/entry/files/$name" $dest
$bundle = (Get-ChildItem -LiteralPath $dest -Recurse -File -Filter manifest.json | Select-Object -First 1).DirectoryName
if (!$bundle) { throw 'No manifest found. Check export path or inspect the interrupted capture.' }
python -B scripts/validate_capture.py $bundle --strict-v1-2
```

严格校验要求 `status=completed`，帧记录、图像与汇总一致，文件可完整解码。首轮还应确认 `capture_profile=single_source_v2` 和 `image_spec.source=arengine_camera_image_capi`。含细节阶段的 v1.3 包还应有 `capture_phases`（含 `overall`、`detail` 两项）和 `max_total_frames`；若细节阶段失跟或出错导致整包中止，只能按诊断包处理，不能作为正常归档包提交。若应用中断、目录缺少最终清单，直接给下列命令传实际的采集目录。诊断会返回非零状态并保留原文件。

```powershell
python -B scripts/validate_capture.py $bundle --inspect-interrupted
```

## 5. 首包通过后的顺序

| 测试 | 采集方法 | 判定与后续动作 |
|---|---|---|
| 连续性 | 开始后立即停止，重开。再在有帧时使跟踪中断，恢复后另起一段。采集中切后台再回来 | 零帧、失跟段和写入错误均不显示成功。切后台要能停止收帧，已完成的数据与 UI 一致，无跨包帧或 IMU |
| 图像与位姿 | 用非对称、可量尺寸的标定板，拍近中远、中心四角、不同倾角及手机方向。留出整组视角用于验证 | 检查畸变顺序、像素中心、裁剪、翻转、物理相机轴和 AR 相对运动。留出角点重投影初始目标为中位数 ≤1 px、P95 ≤2 px。分开报告板拟合与 AR 位姿投影误差 |
| 时间与画质 | 同一场景静止、慢移和较快移动各一段，比较 RGB/AR 间隔、角速度和图像运动。观察灰卡、边缘和文字 | 确认时间戳的实际来源、缺失率、偏差和漂移。复核 AUTO 对焦行为、运动模糊、曝光和白平衡变化，再调整采集阈值 |
| 三圈物体 | 低 5–15°、中 30–45°、高 60–75° 各一圈。距离约 40–60 cm，逐层补齐暗格，在起点附近结束 | 目标约 90 张，60–120 张，完整 36 格。执行 `python -B scripts/validate_capture.py $bundle --capture-quality`，检查每层最大方位缺口 ≤45°。逐层核对主体清晰、没有截断和遮挡 |
| 细节补拍 | 按第 3 节完成一包整体 + 细节：整体覆盖达标后进入细节，在参考方位 ±90° 扇形内先水平斜视再俯视内壁，内腔偏暗时补光 | v1.3 包通过 `--strict-v1-2` 与 `--capture-quality`；整体阶段达标，细节阶段至少 20 帧、上限 64 帧且扇形内 16 格全亮，候选清晰率 ≥80%；核对 `capture_phases` 分阶段统计、阶段锚点（含 `reference_azimuth_deg`）与帧阶段归属；用同一物体对“仅整体”和“整体 + 细节”两组数据做重建对比 |
| 可选深度 | 在同一场景中另开一包启用深度，检查边缘、已知平面距离、置信度和相对时间 | 核验深度相机模型、单位、RGB 配准和时序。分别记录有效深度帧数、置信度覆盖情况和时间差。AR Engine 深度图实测为 256×256，与 1440×1080 RGB 宽高比不同：帧记录应写 `depth_wh=[256,256]`、`depth_intrinsics.uniform_scale=false`、`alignment_verified=false`。先不开始采集，观察日志 `depth probe: available 256x256` / `depth probe: unavailable status=…`（每 0.5 秒一次）确认深度管线是否出帧；开始采集后看 `depth image acquired: 256x256` 或 `depth image unavailable: status=…`。`1009200001` 按官方错误码文档是接口调用失败（内部创建对象失败/内部运行异常/设备可能不支持），不是“再等等就好”：持续出现时重启应用复测并保留日志；采集报告里的“尝试 N 次，失败 M 次，错误码 …”与 `depth_spec` 可直接对照 |

若需日志，在复现时仅保留采集模块相关行。分享前移除设备标识和私人图像。

```powershell
& $hdc hilog | Select-String 'ARSample|ARCapture|CaptureApp|CameraImage'
```

## 6. T0 实机标定（待执行）

细节距离带 0.20–0.40 m、清晰度阈值 60、细节锚点拟合参数与 35° 层划分均为候选值，T0 完成前不得当作实测结论。操作流程、指标定义、判定规则与空白记录表见 [细节补拍 T0 实机标定方案与记录模板](detail_calibration_t0.md)。

- **目的**：确定细节距离带下限与清晰度阈值，验证 `aim_rays` 近距锚点参数在低纹理、高光、杯盒内腔与不同补光下的锁定成功率、耗时和精度，并把结论冻结到 native、validator 与契约文档。
- **执行要点**：在 0.40 / 0.35 / 0.30 / 0.25 / 0.20 / 0.15 / 0.12 m 各做至少 3 次试验；每次按“靠近到距离点 → 静止合焦 → 侧移约 5–8 cm 并覆盖参考方位 ±90° 扇形”的顺序采集。记录候选清晰率、合焦耗时、模糊拒收、亮度拒收、VIO 中断、细节锚点锁定成功与耗时（含 `reference_azimuth_deg`）、`ray_fit` 残差，以及估算距离与卷尺实测距离的绝对误差。候选距离带为 0.20–0.40 m，0.15/0.12 m 点会被正式距离门控拒收，需使用临时放宽下限的标定构建并注明，临时值不得写入正式契约。
- **记录要求**：每次试验保留导出包名与原始数据；记录设备、系统、应用构建、目标类型、光照/补光、量距方式与日期；失败与中断的试验也要记录，不得删改或补造数据；汇总表与结论按模板填写，未测项留空并注明。标定完成前不开始 T6 真机验收。
