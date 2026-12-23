# ar_engineVideo · HarmonyOS 3DGS 采集端

应用采集静态场景的多视角图像、相机位姿、内参和可选传感器数据。当前以 **Mate 70 Pro / Pro+ 上静态桌面物体的三圈环绕** 为首个验收场景。应用还保留人像、房间和自由模式。

当前实现使用 `single_source_v2`。物体模式支持**整体 + 细节两阶段采集**：未进入细节补拍时，数据包仍为 `gsplat_arengine_capture_v1.2`；点击“细节补拍”进入近距细节阶段后，整包升级为 `gsplat_arengine_capture_v1.3`，在同一采集包、同一世界坐标系内追加细节与内腔帧。v1.2 无细节包保持兼容，校验器与服务端准入同时支持 v1.2 与 v1.3。细节补拍的实机参数（距离带、清晰度阈值、锚点拟合参数）仍待 T0 实机标定。每次采集只使用 AR Engine CameraImage，预览请求 1440×1080，JPEG 质量 95。已在 Mate 70 Pro+ 实机完成 v1.2 短包和跟踪中断验证，详见[真机记录](docs/capture_device_20261212.md)。

- [实现、数据约定及验收边界](docs/single_source_v2.md)
- [采集契约 v1.3（整体 + 细节两阶段）](docs/capture_contract_v1.3.md)
- [采集质量升级实施记录（KPI 审计、IMU/ROI 门控、深度布局）](docs/capture_quality_upgrade.md)
- [细节补拍方案与决策记录（issue 001）](docs/issues/001-detail-closeup-capture.md)
- [细节补拍 T0 实机标定方案与记录模板](docs/detail_calibration_t0.md)
- [采集数据上传、存储与目录管理规范（MinIO + PostgreSQL）](docs/capture_upload_spec.md)
- [真机短包记录与问题修复](docs/capture_device_20261212.md)
- [真机安装、采集和导出](docs/device_test.md)
- [重构前的架构与代码审查](docs/gsplat_capture_review.md)
- [原始采集规范](docs/huawei_ar_engine_capture_spec.md) · [采集契约 v1.2（无细节阶段）](docs/capture_contract_v1.2.md)
- [采集服务部署与联调](docs/capture_upload_deploy.md)

## 开始使用

在 Windows 上用 DevEco Studio 打开工程，安装项目 SDK 及依赖，使用调试设备对应的签名。以下命令从项目根目录执行。脚本默认使用 `C:\Program Files\Huawei\DevEco Studio`。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\build.ps1
# 设备接入、授权调试后执行。多台设备时加 -Target <connectkey>
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\device_spike.ps1
```

签名文件位于 `entry/build/default/outputs/default/entry-default-signed.hap`。部署脚本使用覆盖安装，请先核对签名和目标设备。不要通过卸载来绕过签名问题。

选物体模式并关闭深度，手机距离静止物体约 45–50 cm。按下开始，倒计时后将准星对准物体上的同一点，同时缓慢侧移约 15 cm。定位后会显示当前估计仰角。先在低位拍 5–10 张，再检查取景和覆盖格。定位超时可以重新定位，或在确定起始距离约为 45 cm 时手动选用这个估算值。

### 细节补拍（v1.3）

1. 先按上述步骤完成整体阶段。进入细节前，整体阶段须已锁定锚点且覆盖达标（60–120 帧、36 格全部点亮）；整体达到 120 帧会自动结束，需在此之前操作。
2. 点击“细节补拍”并确认。整体帧停止接收，将准星对准要补拍的细节或内腔开口，缓慢侧移约 5–8 cm 定位细节锚点（最多 12 秒）；定位失败或超时后，在尚未拍下任何细节帧前可点击“重新定位细节”重试（已锁定或已拍下细节帧后不可重锁）。
3. 在细节距离带（候选 0.20–0.40 m）内按提示拍水平斜视和俯视内壁：覆盖范围是锁定视角正前方 ±90° 的 180° 扇形，无需绕整圈。目标 45 帧、上限 64 帧、至少 20 帧且扇形内 16 格全覆盖；到达上限或点击“结束采集”后统一收尾，只生成一个包。
4. 细节阶段失跟、时间跳变或写入失败会中止整包（包括已完成的整体帧），只能按诊断包上传。未进入细节阶段的包仍是 v1.2，行为不变。
5. 细节距离带、清晰度阈值 60 与锚点参数都是候选初值，真机标定（T0）尚未完成，执行与记录要求见 [T0 标定方案](docs/detail_calibration_t0.md) 和 [真机操作](docs/device_test.md)。

## 验收导出的数据

Python 3.10+ 及 Pillow 用于校验。将 `$bundle` 设为包含 `manifest.json` 和 `frames.jsonl` 的目录。

```powershell
python -B scripts/validate_capture.py $bundle --strict-v1-2
python -B scripts/validate_capture.py $bundle --capture-quality
python -B scripts/audit_capture_bundle.py $bundle
python -B scripts/audit_capture_bundle.py $bundle --external recon_report.json --json audit.json
```

校验器接受 v1.1、v1.2、v1.3 采集包。无细节的 v1.2 包按原规则检查：第一条检查文件和数据一致性，短包可以通过；第二条面向完整采集，检查有效帧、视差、覆盖和跟踪等条件。含细节阶段的 v1.3 包第一条检查文件、统计、阶段归属与阶段数据一致性，第二条额外要求整体阶段达标，且细节阶段 `ready=true`、候选清晰率 ≥0.80（候选数 > 0 时）。文件完整和视角拍全分别给出结果。服务端准入同时接受 v1.2 与 v1.3 包（`capture_profile` 仍为 `single_source_v2`），校验类型分别记为 `strict-v1-2` 与 `strict-v1-3`，其他/未知版本或校验器未预期异常记为 `unknown`；归档只要求严格完整性，细节 0 帧或未达标的 v1.3 包仍可发布，资料库卡片与详情会显示包版本及细节阶段状态（未进行 / 已达标 / 未达标与帧数、覆盖）。若采集异常中断，用 `--inspect-interrupted` 只读检查残留文件，该模式有意返回非零状态。

`audit_capture_bundle.py` 按[采集质量升级实施记录](docs/capture_quality_upgrade.md)重算 §4 KPI：退出码 0 表示 `training_ready=true`（全部 MUST KPI 通过），1 表示未就绪，2 为用法错误；服务端校验结果附带同一审计摘要并投影到目录与详情，仅作提示，不阻塞归档。v1.2/v1.3 包新增的可选字段（`frame_span_ms`、`depth_spec.sdk_status/last_reject_reason`、`capture_config.imu_gate_rad_s/roi_sharpness_gate`、帧 `quality` 的 IMU 与 ROI/tile 指标、`capture_stats.imu_rejects/selection_skips.imu_shake`）缺省时旧包仍通过校验。物体模式设置面板另有“防抖门控（IMU）”与“主体 ROI 清晰度门控”两个开关（默认关闭，仅未开始阶段可改），其阈值与限制见该文档。旧包做姿态/IMU 时钟偏移与门限分析可运行 `python -B scripts/analyze_pose_imu_lag.py $bundle`。

## 主机回归

需要 DevEco Studio、Node.js 18+、Python、Pillow、LLVM、MSVC 和 Git for Windows。[写盘测试说明](tools/writer_smoke/README.md)列出了 zlib 的来源和路径设置。

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\syntax_check.ps1
node --test scripts/test_capture_ui.cjs
python -B scripts/test_validate_capture.py
python -B -m unittest scripts.test_analyze_pose_imu_lag scripts.test_audit_capture_bundle
python -B docs/gsplat_capture_review/probe_validator.py .
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Suite
powershell -NoProfile -ExecutionPolicy Bypass -File tools\capture_replay\run.ps1
```

主机测试使用合成图像及模拟的 AR 接口，新增细节阶段、IMU 门控、ROI 分块与深度布局用例随上述命令执行。`scripts/test_analyze_pose_imu_lag.py` 与 `scripts/test_audit_capture_bundle.py` 仅用标准库；`scripts/analyze_pose_imu_lag.py` 与 `scripts/audit_capture_bundle.py` 也可直接对任意含 `frames.jsonl` 的采集包运行。测试产物在各自的 `build/<GUID>/` 目录中，和真机数据分开存放。细节补拍的实机标定步骤与记录模板见 [T0 实机标定方案](docs/detail_calibration_t0.md)；T0 尚未实测，本文不记录未测得的通过数字。

服务端准入、目录投影与导出元数据的纯函数单测需安装 `capture_api/requirements.txt`，运行 `python -B -m unittest capture_api.test_integration.ValidationAdmission capture_api.test_integration.CatalogMetadata`；需要 PostgreSQL/MinIO 的完整集成用例见[部署与联调](docs/capture_upload_deploy.md)。
