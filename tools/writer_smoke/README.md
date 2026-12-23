# CaptureWriter 主机回归

在 Windows x64 上用合成的 NV12 / NV21 帧驱动生产版 `CaptureWriter`。测试直接编译 `image_utils.cpp`、`capture_writer.cpp`、`stb_impl.cpp` 和 `png_writer.cpp`，使用真实 YUV 解码、清晰度计算、JPEG 和 zlib PNG 编码。主机替身只隔离不可用的 AR 设备 API 和日志。测试不调用相机，不构建 HAP。

## 运行

从项目根目录执行以下命令。每次调用创建新的 `tools/writer_smoke/build/<GUID>/`，既有样本和编译目录保持不变。

```powershell
# 完整套件
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Suite

# 单独复现 JSONL 提交失败
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Fault journal

# 只检查带深度和 IMU 的短包
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Depth -WithImu

# 单独运行物体模式整体环绕 / 整体 + 细节两阶段用例
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Orbit
powershell -NoProfile -ExecutionPolicy Bypass -File tools\writer_smoke\build_and_run.ps1 -Detail
```

需要 LLVM 的 `clang++` 和 `llvm-dlltool`、MSVC C++ 工具链、Python 3.10+ 及 Pillow。脚本默认从 DevEco SDK 复制 zlib 头文件，在测试目录链接 Git for Windows 的 `zlib1.dll`。安装路径可用 `-LLVM`、`-ZlibInclude` 和 `-ZlibDll` 指定。`prepare_zlib.ps1 -BuildDir <目录>` 可供其他主机测试复用。

## 检查范围

`-Suite` 运行 18 个案例（7 个正常/模式/两阶段输入 + 11 个故障注入，其中 `--detail` 为整体 + 细节两阶段）。若只跑单项，可用 `-Orbit`、`-Detail`、`-Mode object|free`、`-PathMode fallback|photo|mixed`、`-Depth`、`-DepthSquare`、`-DepthProbeFail`、`-WithImu` 或 `-Fault`。`-Orbit`、`-Detail` 只用于 `object` 模式且不能与深度、IMU、photo 或故障注入叠加，也不与 `-Suite` 同用；其它组合直接报错。参数 `fallback` 表示当前 CameraImage 基准路径，`photo` 只构造回调元数据，`mixed` 预期拒绝。`-DepthSquare` 用 256×256 深度图复现 AR Engine 与 1440×1080 RGB 宽高比不同的情形。`-SkipValidate` 跳过采集包校验脚本，仍执行写入和独立解码断言。

| 输入 | 预期 |
|---|---|
| 3 帧 CameraImage、NV21 深度 + IMU + 位姿旋转 270°、256×256 深度、自由模式深度探测失败、模拟 photo 共 5 项 | 正常完成，严格格式检查通过。短包为 C 级，覆盖或深度提示符合预期；256×256 深度内参标记 `uniform_scale=false`、`alignment_verified=false` |
| 三层合成轨迹 72 帧 | 每层 12 个扇区，共 36 格，A 级。通过 `--strict-v1-2` 完整性检查和 `--capture-quality` 画质与取景覆盖检查 |
| 物体模式整体 + 细节两阶段（72 整体 + 48 细节帧） | 清单为 `gsplat_arengine_capture_v1.3`，含 `max_total_frames=184` 与 `capture_phases`（`overall`、`detail`）；整体 72 帧覆盖 36 格，细节 48 帧覆盖 16 格、参考方位角固定为 30°（非零，覆盖相对方位映射）；整体帧无 `capture_phase`，细节帧带 `capture_phase=detail` 与 `phase_frame_id` 0–47。通过 `--strict-v1-2` 与 `--capture-quality` |
| `empty`、`cancel` | 零帧和主动中断均为 aborted |
| `decode`、`timestamp`、`format`、`mixed`、`size` | 第二帧分别注入缺失平面、重复时间戳、格式变化、来源变化、分辨率变化。只保留首帧，禁止继续写入 |
| `jpeg`、`rename`、`journal` | 分别阻止 JPEG 临时文件创建、最后一个 PNG 发布和第二条 JSONL 追加。Windows 文件区间锁触发真实写失败。检查计数、回滚、连续帧号和文件对应关系 |
| `manifest` | 持续阻止终态清单写入。原始 recording 清单仍可解析，原生层明确报告失败 |

`run_cases.py` 用 Pillow 完整解码每张落盘图像，检查色彩通道顺序、深度毫米值、置信度及文件集合。失败样本必须被 `scripts/validate_capture.py --strict-v1-2` 拒绝。

`--capture-quality` 会排除重复、亮度异常、超出距离带或中心点不在画面内的观测，按剩余帧统计可用取景。物体模式要求三层各覆盖 12 个扇区，每层相邻方位最大空隙不超过 45°。候选清晰率按 `(quality_candidates - blur_rejects) / quality_candidates` 计算，已提交帧清晰率单独统计。无候选记录时，候选清晰率留空。

## 结论边界

图像是程序生成的色块，轨迹、曝光事件与 IMU 数据为合成输入。通过测试说明写入与采集包检查能协同工作。实际焦点、机身朝向、RGB 与深度对应关系和时钟对齐仍需真机验证。每帧 flush 和同目录重命名能处理被检测到的 I/O 异常，未验证突发掉电下的存储持久性。

`--detail` 直接把 72 帧整体与 48 帧细节的 `FrameMeta`、锚点和分阶段统计交给生产 writer，不经过 `CaptureApp` 控制器状态机；控制器阶段切换与 `beginDetailPhase`/`lockDetailAnchor` 由 `tools/capture_replay` 覆盖。
