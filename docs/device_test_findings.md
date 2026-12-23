# 真机首轮测试发现（2026-12-11）

设备：

```text
target: 192.168.124.10:35963
model:  PLA-AL10（HUAWEI Mate 70 Pro+）
os:     OpenHarmony-7.0.0.111 / API 26
```

签名与安装已打通：DevEco 自动签名生成 `entry-default-signed.hap`，设备安装、启动成功。

## 首轮结果

- 跟踪：`TRACKING` 可用，预览正常。
- 采集：73 帧，29.9 s，约 23.8 MB。
- 图像：1440×1080 JPEG，实际来自 `AcquireCameraImage` 回退，不是 2K photo stream。
- IMU：6551 行，约 219 行/s（accel+gyro 合计，约 110 Hz/传感器）。
- 深度：0 帧，`depth/`、`confidence/` 不存在。
- PLY：0 点，`dense_points.ply` 不存在。
- validator：结构校验 `OK`，但它只验证已有字段，不会把“缺深度/缺 PLY”判为失败。

## 测试中已修复

1. **会话未 Resume**：首轮日志反复出现 `update without resume`，预览黑屏、`STOPPED`。已在 `CreateSession` 中调用 `ARSession_Resume`，并用 `sessionResumed_` 去重。
2. **开始按钮不可用**：按钮被 `this.started && this.photoStream` 门控，实际渲染时 `started` 未触发重建；改为只依赖 `photoStream`。
3. **2K photo 回调超时**：`AcquireCameraPhotoImage` 返回 success，但 2 s 内无回调。增加 `AcquireCameraImage` 回退，拿到 1440×1080 图像后成功写入 73 帧。

## 未解决问题

### 1. 2K photo stream 回调不触发

- `SetImageStreamMode(PREVIEW_AND_PHOTO)` + `SetPhotoStreamSize` 返回成功。
- `AcquireCameraPhotoImage` 返回 success，但 `HMS_AREngine_PhotoAvailableCallback` 从未触发。
- 日志中重复出现：
  `SetLogicCameraWhiteListState ... get use logic camera failed, ret = 7400102`
- 当前用 `AcquireCameraImage` 回退，实际 1440×1080；2K 尚未拿到。
- 当前测试构建为定位问题，已把请求尺寸临时改为 1440×1080；正式恢复 2K 尝试前需重新验证。

### 2. 深度完全不可用

- `ARConfig_SetDepthMode(AUTOMATIC)` 已调用，但 `depth_frames=0`。
- `manifest.depth_spec.present=false`，没有 `depth/`、`confidence/`。
- 尚未调用 `HMS_AREngine_CheckSupported(ARENGINE_FEATURE_TYPE_DEPTH)`，也没有把 `AcquireDepthImage16Bits` 的错误码暴露到 status/manifest。
- 需要确认是设备/系统不支持，还是调用时机/配置问题。

### 3. manifest 元数据与实际回退不一致

- `manifest.image_spec.source` 仍写 `arengine_photo_capi`，实际是 `AcquireCameraImage` 回退。
- `capture_config.photo_stream_mode` 仍为 `true`，实际 photo stream 未产出帧。
- UI 文案写“2K photo stream”或“兼容 640×480”，实际 JPEG 是 **1440×1080**。
- `capture_stats.photo_latency_ms_*` 为 0（回退路径没有 photo 回调），需要记录 fallback 标志。

### 4. UI 计数与摘要不一致

- Stop 后顶部帧计数显示 `0 / 120`，摘要显示 `73`。
- 原因：stop 后 `writer_` 已释放，`getStatus().frames` 回到 0；应保留最终帧数。

### 5. 覆盖/质量提示

- 首轮方位覆盖 125°、仰角覆盖 23°，提示“环绕不足”合理。
- 由于无深度，提示“无深度”合理。
- 覆盖角仍基于首帧位移近似，不是物体中心轨道角。

### 6. IMU 时间基

- CSV 格式与行率正常，但尚未确认传感器时间戳与 ARFrame 时间戳是否同一 boot 时基。
- `imu_spec.clock=sensor_ns` 只是声明，不是已验证的对齐结果。

## 下一步优先级

1. 修正 manifest/UI：记录 fallback、实际分辨率 1440×1080、photo_stream 未产出。
2. 增加 `CheckSupported(DEPTH)` + depth 错误码上报；若设备支持则修深度采集，不支持则在 UI/manifest 明确标注。
3. 恢复 2K 尝试并保留 1440 回退；必要时改用 `AcquireCameraImage` 作为 v0.1 基线。
4. 修 Stop 后帧计数。
5. 用 `imu.csv` 与 `frames.jsonl.timestamp_ns` 做一次实际对齐检查。

首轮 bundle 证据：

`C:\Projects\ar_engineVideo\captures\capture_object_20261211_205638`
