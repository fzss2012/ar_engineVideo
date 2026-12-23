/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

import { abilityAccessCtrl, common } from '@kit.AbilityKit';
import { display } from '@kit.ArkUI';
import { BusinessError, deviceInfo } from '@kit.BasicServicesKit';
import { fileIo } from '@kit.CoreFileKit';
import { resourceManager } from '@kit.LocalizationKit';
import arCapture from 'libentry.so';
import { ImuRecorder } from '../utils/ImuRecorder';

PersistentStorage.persistProp('lastCaptureMode', 'object');

const MODE_OBJECT: string = 'object';
const MODE_PORTRAIT: string = 'portrait';
const MODE_ROOM: string = 'room';
const MODE_FREE: string = 'free';

const PHASE_NOT_STARTED: string = 'notStarted';
const PHASE_COUNTDOWN: string = 'countdown';
const PHASE_CAPTURING: string = 'capturing';
const PHASE_SAVING: string = 'saving';
const PHASE_FINISHED: string = 'finished';
const PHASE_FAILED: string = 'failed';

const UPDATE_INTERVAL_MS: number = 33;
const STATUS_POLL_MS: number = 500;
const SAVING_POLL_MS: number = 300;
const SAVE_TIMEOUT_MS: number = 15000;
const COUNTDOWN_SECONDS: number = 3;
const IMU_START_RETRY_MS: number = 100;
const IMU_START_MAX_RETRIES: number = 10;
// Issue P0-2: stillness gate limit for the mean |omega| in the +/-30 ms gyro window.
const IMU_GATE_LIMIT_RAD_S: number = 0.10;

const COLOR_TEXT_PRIMARY: string = '#FFFFFFFF';
const COLOR_TEXT_SECONDARY: string = '#CCFFFFFF';
const COLOR_TEXT_HINT: string = '#99FFFFFF';
const COLOR_ACCENT: string = '#1E6FFF';
const COLOR_OK: string = '#33D17A';
const COLOR_WARN: string = '#FFAA33';
const COLOR_DANGER: string = '#FF4D4F';
const COLOR_PANEL: string = '#99000000';

/** Native 状态快照。只有 writer 最终提交并通过 manifest 校验，才显示保存成功。 */
class CaptureStatus {
  state: string = 'idle';
  session_ready: boolean = false;
  capturing: boolean = false;
  waiting_for_imu: boolean = false;
  frames_enqueued: number = 0;
  frames: number = 0;
  target_frames: number = 0;
  max_frames: number = 0;
  capture_mode: string = '';
  mode_label: string = '';
  bundle_path: string = '';
  last_error: string = '';
  tracking_state: number = 2;
  tracking_reason: number = 0;
  tracking_interrupted: boolean = false;
  tracking_state_label: string = 'STOPPED';
  photo_wh: number[] = [];
  depth_supported: boolean = false;
  depth_enabled: boolean = false;
  depth_frames: number = 0;
  depth_attempts: number = 0;
  depth_errors: number = 0;
  depth_error_code: number = 0;
  depth_probe_available: boolean = false;
  depth_probe_status: number = 0;
  depth_probe_wh: number[] = [];
  depth_ever_available: boolean = false;
  depth_sdk_status: number = 0;
  depth_reject_reason: number = 0;
  imu_angular_speed_rad_s: number = 0;
  imu_angular_speed_max_rad_s: number = 0;
  imu_samples: number = 0;
  imu_gate_rad_s: number = 0;
  imu_rejects: number = 0;
  roi_sharpness_gate: boolean = false;
  image_rotation_deg: number = 0;
  pose_rotation_deg: number = 0;
  focus_mode: string = 'UNKNOWN';
  sharpness: number = 0;
  mean_luma: number = 0;
  is_sharp: boolean = false;
  quality_candidates: number = 0;
  light_rejects: number = 0;
  blur_rejects: number = 0;
  distance_m: number = 0;
  distance_ok: boolean = false;
  distance_min_m: number = 0;
  distance_max_m: number = 0;
  azimuth_deg: number = 0;
  elevation_deg: number = 0;
  azimuth_coverage_deg: number = 0;
  sectors_hit: number = 0;
  sectors_total: number = 12;
  layers_hit: number = 0;
  layers_total: number = 0;
  completion_ratio: number = 0;
  coverage_ready: boolean = false;
  layer_masks: number[] = [];
  active_layer: number = -1;
  active_sector: number = -1;
  cells_hit: number = 0;
  cells_total: number = 0;
  anchor_pending: boolean = false;
  anchor_baseline_m: number = 0;
  anchor_method: string = 'none';
  anchor_locked: boolean = false;
  anchor_estimated: boolean = false;
  loop_closed: boolean = false;
  capture_fps: number = 0;
  preview_fps: number = 0;
  update_ms_p50: number = 0;
  update_ms_p95: number = 0;
  writer_queue_depth: number = 0;
  writer_queue_drops: number = 0;
  quality_grade: string = '';
  hint: string = '';
  // v1.3 two-phase capture fields. Older native builds omit these in
  // getStatus(); normalizeStatus() fills them with safe defaults.
  phase: string = 'overall';
  detail_started: boolean = false;
  overall_frames: number = 0;
  detail_frames: number = 0;
  detail_frames_enqueued: number = 0;
  detail_min_frames: number = 20;
  detail_target_frames: number = 45;
  detail_max_frames: number = 64;
  detail_cells_hit: number = 0;
  detail_cells_total: number = 16;
  detail_layer_masks: number[] = [0, 0];
  detail_sectors_hit: number = 0;
  detail_sectors_total: number = 8;
  detail_layers_hit: number = 0;
  detail_layers_total: number = 2;
  detail_completion_ratio: number = 0;
  detail_coverage_ready: boolean = false;
  max_total_frames: number = 0;
}

function statusNumber(value: number | undefined, fallback: number): number {
  return typeof value === 'number' && Number.isFinite(value) ? value : fallback;
}

// getStatus() may come from an older native build without the v1.3 detail
// fields. Fill defaults in place so later checks never see undefined.
function normalizeStatus(status: CaptureStatus): CaptureStatus {
  if (status.phase !== 'overall' && status.phase !== 'detail') {
    status.phase = status.detail_started === true ? 'detail' : 'overall';
  }
  if (typeof status.detail_started !== 'boolean') {
    status.detail_started = status.phase === 'detail';
  }
  const frames: number = statusNumber(status.frames, 0);
  status.overall_frames = statusNumber(status.overall_frames, frames);
  status.detail_frames = statusNumber(status.detail_frames, 0);
  status.detail_frames_enqueued = statusNumber(status.detail_frames_enqueued, 0);
  status.detail_min_frames = statusNumber(status.detail_min_frames, 20);
  status.detail_target_frames = statusNumber(status.detail_target_frames, 45);
  status.detail_max_frames = statusNumber(status.detail_max_frames, 64);
  status.detail_cells_hit = statusNumber(status.detail_cells_hit, 0);
  status.detail_cells_total = statusNumber(status.detail_cells_total, 16);
  if (!Array.isArray(status.detail_layer_masks)) {
    status.detail_layer_masks = [0, 0];
  } else {
    while (status.detail_layer_masks.length < 2) {
      status.detail_layer_masks.push(0);
    }
  }
  status.detail_sectors_hit = statusNumber(status.detail_sectors_hit, 0);
  status.detail_sectors_total = statusNumber(status.detail_sectors_total, 8);
  status.detail_layers_hit = statusNumber(status.detail_layers_hit, 0);
  status.detail_layers_total = statusNumber(status.detail_layers_total, 2);
  status.detail_completion_ratio = statusNumber(status.detail_completion_ratio, 0);
  if (typeof status.detail_coverage_ready !== 'boolean') {
    status.detail_coverage_ready = false;
  }
  status.max_total_frames = statusNumber(status.max_total_frames, statusNumber(status.max_frames, 0));
  if (typeof status.depth_probe_available !== 'boolean') {
    status.depth_probe_available = false;
  }
  status.depth_probe_status = statusNumber(status.depth_probe_status, 0);
  if (!Array.isArray(status.depth_probe_wh)) {
    status.depth_probe_wh = [];
  }
  if (typeof status.depth_ever_available !== 'boolean') {
    status.depth_ever_available = false;
  }
  status.depth_sdk_status = statusNumber(status.depth_sdk_status, 0);
  status.depth_reject_reason = statusNumber(status.depth_reject_reason, 0);
  status.imu_angular_speed_rad_s = statusNumber(status.imu_angular_speed_rad_s, 0);
  status.imu_angular_speed_max_rad_s = statusNumber(status.imu_angular_speed_max_rad_s, 0);
  status.imu_samples = statusNumber(status.imu_samples, 0);
  status.imu_gate_rad_s = statusNumber(status.imu_gate_rad_s, 0);
  status.imu_rejects = statusNumber(status.imu_rejects, 0);
  if (typeof status.roi_sharpness_gate !== 'boolean') {
    status.roi_sharpness_gate = false;
  }
  return status;
}

function parseStatus(raw: string): CaptureStatus {
  const parsed = JSON.parse(raw) as CaptureStatus;
  if (!parsed || typeof parsed !== 'object') {
    return new CaptureStatus();
  }
  return normalizeStatus(parsed);
}

interface ManifestCoverageGoal {
  azimuth_deg: number;
  elevation_layers: number;
  sector_count: number;
}

interface ManifestModeConfig {
  target_frames: number;
  min_frames_for_report: number;
  max_frames: number;
  min_interval_ms: number;
  keyframe_translation_m: number;
  keyframe_rotation_deg: number;
  distance_band_m: number[];
  coverage_goal: ManifestCoverageGoal;
  sharpness_threshold: number;
  luma_band: number[];
}

interface ManifestCaptureStats {
  frames: number;
  duration_ms: number;
  capture_fps: number;
  preview_fps_avg: number;
  update_ms_p50: number;
  update_ms_p95: number;
  invalid_frames: number;
  frames_enqueued: number;
  writer_discarded: number;
  depth_frames: number;
  quality_candidates: number;
  candidate_sharpness_pass_rate: number | null;
  light_rejects?: number;
  blur_rejects: number;
  writer_queue_drops: number;
  sharpness_pass_rate: number;
  mean_luma_avg: number;
}

interface ManifestCoverage {
  azimuth_deg: number;
  sectors_hit: number;
  sectors_total: number;
  layers_hit: number;
  layers_total: number;
  loop_closed: boolean;
  layer_masks: number[];
  cells_hit: number;
}

interface ManifestQualitySummary {
  grade: string;
  coverage: ManifestCoverage;
  coverage_ready: boolean;
  sharpness_pass_rate: number;
  mean_luma_avg: number;
  frames_band_ok: boolean;
  tracking_ok: boolean;
}

interface ManifestAnchors {
  estimated: boolean;
  method?: string;
  ray_fit?: ManifestRayFit | null;
}

interface ManifestRayFit {
  rays: number;
  baseline_m: number;
  spread_deg: number;
  residual_m: number;
}

interface ManifestPhaseCoverage {
  cells_hit: number;
  layer_masks: number[];
  azimuth_deg: number;
  sectors_hit: number;
  sectors_total: number;
  layers_hit: number;
  layers_total: number;
  loop_closed: boolean;
}

interface ManifestPhaseStats {
  frames: number;
  quality_candidates: number;
  blur_rejects: number;
  light_rejects?: number;
  candidate_sharpness_pass_rate: number | null;
  sharpness_pass_rate: number;
  mean_luma_avg: number;
  depth_frames: number;
}

interface ManifestPhaseAnchor {
  method: string;
  estimated: boolean;
  object_anchor_world_xyz?: number[] | null;
  ray_fit?: ManifestRayFit | null;
}

interface ManifestCapturePhase {
  phase: string;
  index: number;
  mode_config: ManifestModeConfig;
  frames: number;
  frame_id_start: number | null;
  frame_id_end: number | null;
  start_timestamp_ns: number | null;
  end_timestamp_ns: number | null;
  capture_stats: ManifestPhaseStats;
  coverage: ManifestPhaseCoverage;
  ready: boolean;
  anchor: ManifestPhaseAnchor;
}

interface ManifestImageSpec {
  format: string;
  width: number;
  height: number;
  source: string;
  requested_wh: number[];
  actual_wh: number[];
  image_rotation_deg: number;
}

interface ManifestDepthSpec {
  supported: boolean;
  enabled: boolean;
  present: boolean;
  width?: number;
  height?: number;
  attempts?: number;
  errors?: number;
  error_code?: number | null;
}

interface ManifestImuSpec {
  present: boolean;
  path: string;
  start_ns: number;
  clock_aligned: boolean;
}

interface BundleManifest {
  schema_version: string;
  session_id: string;
  capture_mode: string;
  duration_ms: number;
  mode_config: ManifestModeConfig;
  capture_stats: ManifestCaptureStats;
  quality_summary: ManifestQualitySummary;
  scene_anchors: ManifestAnchors;
  image_spec: ManifestImageSpec;
  depth_spec: ManifestDepthSpec;
  imu_spec: ManifestImuSpec;
  error: string | null;
  num_frames: number;
  status: string;
  capture_phases?: ManifestCapturePhase[];
  max_total_frames?: number;
}

@Entry
@Component
struct Index {
  private context: common.UIAbilityContext = this.getUIContext().getHostContext() as common.UIAbilityContext;
  private resMgr: resourceManager.ResourceManager = this.context.resourceManager;
  private xComponentId: string = Date.now().toString() + 'ARCapture';
  private xLoaded: boolean = false;
  // The initial render can precede XComponent.onLoad. The start button
  // must observe this transition even if its checks short-circuit before hud.
  @State arStarted: boolean = false;
  private updateTimer: number = -1;
  private statusTimer: number = -1;
  private statusPollMs: number = 0;
  private countdownTimer: number = -1;
  private imuRetryTimer: number = -1;
  private isUpdate: boolean = true;
  private updateErrorShown: boolean = false;
  private imuRecorder: ImuRecorder = new ImuRecorder();
  private saveStartMs: number = 0;
  private savePath: string = '';
  private sectorIndexes: number[] = [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11];
  private detailSectorIndexes: number[] = [0, 1, 2, 3, 4, 5, 6, 7];

  @State permissionGranted: boolean = false;
  @State phase: string = PHASE_NOT_STARTED;
  @State tracking: number = 2;
  @State hud: CaptureStatus = new CaptureStatus();
  @State captureMode: string = MODE_OBJECT;
  @State objectName: string = 'object';
  @State roomName: string = 'room';
  @State privacyAgreed: boolean = false;
  @State depthEnabled: boolean = false;
  @State imuGateEnabled: boolean = false;
  @State roiSharpnessGate: boolean = false;
  @State countdownValue: number = 0;
  @State statusText: string = '正在申请相机权限…';
  @State lastError: string = '';
  @State imuWarning: string = '';
  @State anchorRequested: boolean = false;
  @State detailConfirming: boolean = false;
  @State detailAnchorRequested: boolean = false;
  @State saveTimedOut: boolean = false;
  @State saveElapsedSec: number = 0;
  @State reportGrade: string = '';
  @State reportHeadline: string = '';
  @State reportLines: string[] = [];
  @State reportIssues: string[] = [];
  @State reportIssuesOk: boolean = false;
  @State reportPath: string = '';
  @State saveManifestError: string = '';
  @State finalCompletionRatio: number = 0;
  @State finalImuSamples: number = 0;

  aboutToAppear(): void {
    const saved: string | undefined = AppStorage.get<string>('lastCaptureMode');
    if (saved === MODE_OBJECT || saved === MODE_ROOM || saved === MODE_FREE || saved === MODE_PORTRAIT) {
      this.captureMode = saved;
    }
    this.requestCameraPermission();
  }

  aboutToDisappear(): void {
    this.cleanup();
  }

  onPageShow(): void {
    this.isUpdate = true;
    if (!this.arStarted) {
      this.startIfReady();
    } else {
      try {
        arCapture.show(this.xComponentId);
        this.refreshStatus();
      } catch (error) {
        const err = error as BusinessError;
        this.lastError = `AR 恢复失败：${err.message}`;
      }
    }
  }

  onPageHide(): void {
    this.isUpdate = false;
    if (this.phase === PHASE_COUNTDOWN) {
      this.cancelCountdown();
    } else if (this.phase === PHASE_CAPTURING) {
      // 同一采集不跨越后台暂停，不混用暂停前后的 AR 坐标和 IMU 时间段。
      this.stopCapture();
    }
    if (this.arStarted) {
      try {
        arCapture.hide(this.xComponentId);
      } catch (error) {
        const err = error as BusinessError;
        this.lastError = `AR 暂停失败：${err.message}`;
      }
    }
  }

  // ---------------------------------------------------------------------------
  // 权限与 AR 会话
  // ---------------------------------------------------------------------------

  private requestCameraPermission(): void {
    const atManager = abilityAccessCtrl.createAtManager();
    atManager.requestPermissionsFromUser(this.context, ['ohos.permission.CAMERA'])
      .then((result) => {
        if (result.authResults.length > 0 && result.authResults[0] === 0) {
          this.permissionGranted = true;
          this.statusText = '相机权限已授予，正在启动 AR…';
          this.startIfReady();
        } else {
          this.statusText = '相机权限被拒绝，无法采集';
          this.lastError = '请在系统设置中允许相机权限后重新进入页面';
        }
      })
      .catch((error: BusinessError) => {
        this.statusText = `权限申请失败：${error.message}`;
      });
  }

  private startIfReady(): void {
    if (!this.permissionGranted || !this.xLoaded || !this.isUpdate || this.arStarted) {
      return;
    }
    this.arStarted = true;
    try {
      arCapture.init(this.resMgr);
      const rotation: number = display.getDefaultDisplaySync().rotation;
      arCapture.start(this.xComponentId, new Int32Array([1, rotation]));
      try {
        arCapture.setDeviceInfo(this.xComponentId, deviceInfo.productModel, deviceInfo.osFullName);
      } catch (error) {
        const err = error as BusinessError;
        this.lastError = `设备信息写入失败：${err.message}`;
      }
      this.updateErrorShown = false;
      this.statusText = 'AR 已启动，等待跟踪就绪…';
      this.updateTimer = setInterval(() => {
        this.updateFrame();
      }, UPDATE_INTERVAL_MS);
      this.setStatusPollMs(STATUS_POLL_MS);
    } catch (error) {
      this.arStarted = false;
      const err = error as BusinessError;
      this.statusText = `AR 启动失败：${err.message}`;
      this.lastError = this.statusText;
    }
  }

  private updateFrame(): void {
    if (!this.isUpdate || !this.arStarted) {
      return;
    }
    try {
      const state: number = arCapture.update(this.xComponentId);
      if (state !== this.tracking) {
        this.tracking = state;
      }
    } catch (error) {
      if (!this.updateErrorShown) {
        this.updateErrorShown = true;
        const err = error as BusinessError;
        this.lastError = `AR 更新失败：${err.message}`;
      }
    }
  }

  private refreshStatus(): void {
    if (!this.arStarted) {
      return;
    }
    try {
      const status: CaptureStatus = parseStatus(arCapture.getStatus(this.xComponentId));
      this.hud = status;
      if (this.phase === PHASE_SAVING) {
        this.handleSavingStatus(status);
        return;
      }
      if (this.phase !== PHASE_CAPTURING) {
        return;
      }
      if (status.last_error.length > 0) {
        this.lastError = status.last_error;
      }
      if (status.state === 'draining') {
        // 帧上限和 writer 错误都走同一收尾路径，IMU 持续到最后一帧。
        this.stopCapture();
        return;
      }
      if (status.state === 'finished' || status.state === 'failed' || status.state === 'finishing') {
        this.beginSaving(status.bundle_path);
        this.finalizeImu();
        this.handleSavingStatus(status);
        return;
      }
      if (this.imuRecorder.getLastError().length > 0 && this.imuWarning.length === 0) {
        this.disableImu(this.imuRecorder.getLastError());
      }
      if (!this.detailEntryVisible() || this.detailEntryBlockReason().length > 0) {
        this.detailConfirming = false;
      }
      const detailPhase: boolean = this.isDetailPhase();
      if (detailPhase) {
        // 整体定位请求不再阻塞细节阶段；细节重试只跟随细节 anchor_pending。
        this.anchorRequested = false;
        if (this.detailAnchorRequested && !status.anchor_pending) {
          this.detailAnchorRequested = false;
        }
      } else {
        this.detailAnchorRequested = false;
        if (this.anchorRequested && !status.anchor_pending) {
          this.anchorRequested = false;
        }
      }
      if (status.waiting_for_imu) {
        this.statusText = '正在等待加速度计和陀螺仪数据…';
      } else if (detailPhase) {
        this.statusText = this.detailStatusText();
      } else if (this.needsAnchor() && status.anchor_pending) {
        this.statusText = this.captureMode === MODE_OBJECT ?
          '先定位后收帧。保持准星对准物体上的同一点' : '正在定位目标，请保持手机稳定';
      } else {
        this.statusText = this.modeGuideShort(this.captureMode);
      }
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `状态读取失败：${err.message}`;
    }
  }

  private setStatusPollMs(intervalMs: number): void {
    if (this.statusTimer >= 0 && this.statusPollMs === intervalMs) {
      return;
    }
    this.clearStatusTimer();
    this.statusPollMs = intervalMs;
    if (!this.arStarted) {
      return;
    }
    this.statusTimer = setInterval(() => {
      this.refreshStatus();
    }, intervalMs);
  }

  // ---------------------------------------------------------------------------
  // 倒计时后创建采集包，启动 IMU、请求中心定位，再开放原生收帧。
  // ---------------------------------------------------------------------------

  private selectMode(mode: string): void {
    if (this.phase !== PHASE_NOT_STARTED) {
      return;
    }
    this.captureMode = mode;
    AppStorage.setOrCreate<string>('lastCaptureMode', mode);
  }

  private beginCountdown(): void {
    if (this.phase !== PHASE_NOT_STARTED) {
      return;
    }
    const reason: string = this.startBlockReason();
    if (reason.length > 0) {
      this.lastError = reason;
      this.toast(reason);
      return;
    }
    this.lastError = '';
    this.anchorRequested = false;
    this.detailConfirming = false;
    this.detailAnchorRequested = false;
    this.imuWarning = '';
    this.countdownValue = COUNTDOWN_SECONDS;
    this.phase = PHASE_COUNTDOWN;
    this.statusText = '倒计时中，请保持手机稳定';
    this.countdownTimer = setInterval(() => {
      if (this.phase !== PHASE_COUNTDOWN || !this.isUpdate) {
        this.cancelCountdown();
        return;
      }
      this.countdownValue -= 1;
      if (this.countdownValue <= 0) {
        this.clearCountdownTimer();
        this.startCaptureNow();
      }
    }, 1000);
  }

  private cancelCountdown(): void {
    this.clearCountdownTimer();
    this.countdownValue = 0;
    if (this.phase === PHASE_COUNTDOWN) {
      this.phase = PHASE_NOT_STARTED;
      this.statusText = '已取消，等待开始';
    }
  }

  private startCaptureNow(): void {
    // 跟踪和授权可能在倒计时期间改变。尚未建包时才允许设置模式、深度。
    const reason: string = this.startBlockReason();
    if (this.phase !== PHASE_COUNTDOWN || !this.isUpdate || reason.length > 0) {
      this.cancelCountdown();
      this.lastError = reason;
      return;
    }
    this.savePath = '';
    // Issue P0-2: forward every gyroscope sample to native so each committed
    // frame records the +/-30 ms angular-speed mean/peak and the optional gate.
    this.imuRecorder = new ImuRecorder((timestampNs: number, x: number, y: number, z: number): void => {
      try {
        arCapture.pushImuSample(this.xComponentId, timestampNs, x, y, z);
      } catch (error) {
        // A missing native hook must not break sensor recording.
      }
    });
    try {
      const mode = this.captureMode;
      const depth: boolean = mode === MODE_ROOM ? this.hud.depth_supported :
        mode === MODE_OBJECT && this.depthEnabled;
      if (!arCapture.setCaptureMode(this.xComponentId, mode) ||
        !arCapture.setDepthEnabled(this.xComponentId, depth) ||
        !arCapture.setImuGate(this.xComponentId, this.imuGateEnabled ? IMU_GATE_LIMIT_RAD_S : 0) ||
        !arCapture.setRoiSharpnessGate(this.xComponentId, this.roiSharpnessGate)) {
        this.cancelCountdown();
        this.lastError = '未应用本次采集设置，请核对模式和画质门控选项';
        return;
      }
      if (!arCapture.startCapture(this.xComponentId, this.context.filesDir, this.currentName(), mode)) {
        this.cancelCountdown();
        const rejected = parseStatus(arCapture.getStatus(this.xComponentId));
        this.lastError = rejected.last_error || '采集未开始，请确认相机和跟踪状态';
        return;
      }
      this.phase = PHASE_CAPTURING;
      this.setStatusPollMs(STATUS_POLL_MS);
      this.statusText = '正在准备采集…';
      this.hud = parseStatus(arCapture.getStatus(this.xComponentId));
      this.savePath = this.hud.bundle_path;
      if (this.hud.state !== 'recording' || this.savePath.length === 0) {
        this.lastError = this.hud.last_error || '采集目录创建失败';
        this.stopCapture();
        return;
      }
      this.startImu();
      if (this.needsAnchor()) {
        this.tryLockAnchor();
      }
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `开始采集异常：${err.message}`;
      if (this.phase === PHASE_CAPTURING) {
        this.stopCapture();
      } else {
        this.cancelCountdown();
      }
    }
  }

  private startImu(): void {
    this.clearImuRetryTimer();
    const recorder = this.imuRecorder;
    if (!recorder.start(this.savePath)) {
      this.disableImu(recorder.getLastError());
      return;
    }
    let retries: number = 0;
    this.imuRetryTimer = setInterval(() => {
      // clearInterval 后已排队的旧回调不能释放新一次采集的收帧门控。
      if (this.phase !== PHASE_CAPTURING || recorder !== this.imuRecorder || this.imuWarning.length > 0) {
        return;
      }
      if (recorder.getLastError().length > 0) {
        this.disableImu(recorder.getLastError());
      } else if (recorder.isReady()) {
        this.clearImuRetryTimer();
        try {
          arCapture.setImuStart(this.xComponentId, recorder.getStartTimestampNs());
        } catch (error) {
          const err = error as BusinessError;
          this.disableImu(`IMU 起始时间戳写入失败：${err.message}`);
        }
      } else if (++retries >= IMU_START_MAX_RETRIES) {
        this.disableImu('未能同时收到加速度计和陀螺仪数据');
      }
    }, IMU_START_RETRY_MS);
  }

  private disableImu(reason: string): void {
    this.clearImuRetryTimer();
    this.imuRecorder.abort();
    this.imuWarning = `${reason}，本次不记录 IMU`;
    try {
      arCapture.setImuStart(this.xComponentId, 0);
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `IMU 状态更新失败：${err.message}`;
      this.stopCapture();
    }
  }

  private finalizeImu(): void {
    const preRolling: boolean = this.imuRetryTimer >= 0;
    this.clearImuRetryTimer();
    if (this.imuWarning.length > 0) {
      return;
    }
    if (!this.imuRecorder.stop()) {
      this.disableImu(this.imuRecorder.getLastError() || 'IMU 样本不足');
      return;
    }
    this.finalImuSamples = this.imuRecorder.getSampleCount();
    // 早于预滚定时器停止时，记录成功发布的文件所对应的真实起始时间。
    if (preRolling) {
      try {
        arCapture.setImuStart(this.xComponentId, this.imuRecorder.getStartTimestampNs());
      } catch (error) {
        const err = error as BusinessError;
        this.lastError = `IMU 元数据写入失败：${err.message}`;
      }
    }
  }

  private canRequestAnchor(): boolean {
    return !this.isDetailPhase() && this.needsAnchor() && this.phase === PHASE_CAPTURING &&
      this.hud.state === 'recording' &&
      !this.anchorRequested && !this.hud.anchor_pending && this.hud.frames_enqueued === 0 && this.hud.frames === 0;
  }

  private tryLockAnchor(assume45cm: boolean = false): void {
    if (!this.canRequestAnchor()) {
      return;
    }
    try {
      this.anchorRequested = arCapture.lockAnchor(this.xComponentId, assume45cm);
      if (!this.anchorRequested) {
        this.lastError = '未能提交定位请求，请对准中心后重试';
      } else {
        this.lastError = '';
      }
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `中心定位请求失败：${err.message}`;
    }
  }

  // ---------------------------------------------------------------------------
  // v1.3 细节阶段：整体覆盖达标后在物体模式内进入，不可返回。
  // ---------------------------------------------------------------------------

  private isDetailPhase(): boolean {
    return this.hud.phase === 'detail' || this.hud.detail_started;
  }

  private detailEntryVisible(): boolean {
    return this.phase === PHASE_CAPTURING && this.captureMode === MODE_OBJECT &&
      this.hud.state === 'recording' && this.hud.phase === 'overall' && !this.hud.detail_started;
  }

  // Native beginDetailPhase also requires trackingState == TRACKING (0). this.tracking
  // is refreshed by update(); hud.tracking_state comes from the status poll and may be
  // absent in older status JSON. Either being non-zero blocks the entry so the button
  // matches the native precondition instead of failing only after a tap.
  private entryTrackingBlocked(): boolean {
    const hudTracking: number = this.hud.tracking_state;
    return this.tracking !== 0 || (typeof hudTracking === 'number' && hudTracking !== 0);
  }

  private detailEntryBlockReason(): string {
    if (this.entryTrackingBlocked()) {
      return 'AR 跟踪尚未就绪，请保持手机稳定后再进入细节';
    }
    if (this.hud.anchor_pending) {
      return '整体锚点正在定位，请等待定位完成';
    }
    if (!this.hud.anchor_locked) {
      return '整体锚点尚未锁定，请先完成中心定位';
    }
    if (!this.hud.coverage_ready) {
      return `整体覆盖未达标（${this.hud.cells_hit}/${this.hud.cells_total} 视角格），补满后再进入细节`;
    }
    return '';
  }

  private detailEntryEnabled(): boolean {
    return this.detailEntryVisible() && this.detailEntryBlockReason().length === 0;
  }

  private detailEntryButtonText(): string {
    return this.detailConfirming ? '确认进入细节阶段' : '细节补拍';
  }

  private detailEntryHelpText(): string {
    if (!this.detailEntryVisible()) {
      return '';
    }
    const reason: string = this.detailEntryBlockReason();
    if (reason.length > 0) {
      return `暂不可进入细节补拍：${reason}`;
    }
    if (this.detailConfirming) {
      return '进入后停止整体接收、不能返回；结束时统一收尾';
    }
    return `进入后靠近目标补拍内腔细节，距离以细节距离带提示为准；整体 ${this.hud.max_frames} 帧自动结束前可进入，需连续点击两次确认`;
  }

  private tapDetailEntry(): void {
    if (!this.detailEntryVisible()) {
      return;
    }
    const reason: string = this.detailEntryBlockReason();
    if (reason.length > 0) {
      this.detailConfirming = false;
      this.lastError = reason;
      this.toast(reason);
      return;
    }
    if (!this.detailConfirming) {
      this.detailConfirming = true;
      this.lastError = '';
      return;
    }
    this.enterDetailPhase();
  }

  private enterDetailPhase(): void {
    if (this.phase !== PHASE_CAPTURING || !this.detailEntryEnabled()) {
      this.detailConfirming = false;
      return;
    }
    try {
      const accepted: boolean = arCapture.beginDetailPhase(this.xComponentId);
      this.detailConfirming = false;
      if (!accepted) {
        this.refreshStatus();
        this.lastError = this.hud.last_error || '未能进入细节阶段，请确认整体覆盖与锚点状态';
        this.toast(this.lastError);
        return;
      }
      this.lastError = '';
      this.detailAnchorRequested = false;
      // 进入后 native 会自动发起细节锚点定位；下一次状态刷新显示 anchor_pending。
      this.refreshStatus();
      this.toast('已进入细节阶段：停止接收整体帧，靠近目标补拍细节');
    } catch (error) {
      this.detailConfirming = false;
      const err = error as BusinessError;
      this.lastError = `进入细节阶段失败：${err.message}`;
    }
  }

  private canRetryDetailAnchor(): boolean {
    return this.phase === PHASE_CAPTURING && this.captureMode === MODE_OBJECT && this.isDetailPhase() &&
      this.hud.state === 'recording' && !this.hud.anchor_locked && this.hud.detail_frames === 0 &&
      this.hud.detail_frames_enqueued === 0 && !this.hud.anchor_pending && !this.detailAnchorRequested;
  }

  private tryLockDetailAnchor(): void {
    if (!this.canRetryDetailAnchor()) {
      return;
    }
    try {
      const accepted: boolean = arCapture.lockDetailAnchor(this.xComponentId);
      if (!accepted) {
        this.detailAnchorRequested = false;
        this.refreshStatus();
        this.lastError = this.hud.last_error || '未能提交细节定位请求，请对准补拍位置后重试';
        return;
      }
      this.detailAnchorRequested = true;
      this.lastError = '';
    } catch (error) {
      this.detailAnchorRequested = false;
      const err = error as BusinessError;
      this.lastError = `细节定位请求失败：${err.message}`;
    }
  }

  private detailStatusText(): string {
    if (this.hud.anchor_pending || this.detailAnchorRequested) {
      return '正在定位细节锚点：保持准星对准补拍位置，缓慢侧移';
    }
    if (!this.hud.anchor_locked && this.hud.detail_frames === 0) {
      return '细节锚点未锁定：请点击“重新定位细节”，对准补拍位置后缓慢侧移';
    }
    if (this.hud.detail_coverage_ready) {
      return '细节阶段：覆盖已达标，可继续补拍或点击“结束采集”统一收尾';
    }
    return `细节阶段：靠近目标 ${this.distanceBandText()}，缓慢环绕补拍内腔与侧面细节`;
  }

  private detailStagePrompt(): string {
    if (this.hud.anchor_pending || this.detailAnchorRequested) {
      return '正在定位细节锚点：保持准星对准补拍位置，缓慢侧移';
    }
    if (!this.hud.anchor_locked && this.hud.detail_frames === 0) {
      return '细节锚点未锁定：请点击“重新定位细节”，对准后缓慢侧移';
    }
    if (this.hud.detail_coverage_ready) {
      return '细节覆盖已达标：可继续补拍，或结束采集统一收尾';
    }
    return `细节补拍：围绕目标补拍至下限 ${this.hud.detail_min_frames} 帧，覆盖 ${this.detailSectorCount()} 扇区 × ${this.hud.detail_layers_total} 层`;
  }

  private detailCompletionPercent(): number {
    return Math.round(this.clampRatio(this.hud.detail_completion_ratio) * 100);
  }

  private detailSectorCount(): number {
    return this.hud.detail_sectors_total > 0 ? this.hud.detail_sectors_total : 8;
  }

  private detailLayerMask(layer: number): number {
    const masks: number[] = this.hud.detail_layer_masks;
    if (layer >= 0 && layer < masks.length && typeof masks[layer] === 'number') {
      return masks[layer];
    }
    return 0;
  }

  private isDetailCovered(layer: number, sector: number): boolean {
    return (this.detailLayerMask(layer) & (1 << sector)) !== 0;
  }

  private isDetailActive(layer: number, sector: number): boolean {
    return layer === this.hud.active_layer && sector === this.hud.active_sector;
  }

  private detailLayerLabel(layer: number): string {
    return layer === 0 ? '水平斜视' : '俯视内腔';
  }

  private detailCoverageText(): string {
    return `视角格 ${this.hud.detail_cells_hit}/${this.hud.detail_cells_total} · 扇区 ` +
      `${this.hud.detail_sectors_hit}/${this.hud.detail_sectors_total} · 层 ` +
      `${this.hud.detail_layers_hit}/${this.hud.detail_layers_total}`;
  }

  private detailCoverageLabel(): string {
    if (this.hud.detail_coverage_ready) {
      return '细节覆盖已达标';
    }
    if (this.anchorIsEstimate()) {
      return '估算细节覆盖，仅供引导';
    }
    return '请补足细节视角';
  }

  // ---------------------------------------------------------------------------
  // 结束采集与异步保存
  // ---------------------------------------------------------------------------

  private stopCapture(): void {
    if (this.phase !== PHASE_CAPTURING) {
      return;
    }
    // 先冻结收帧，再收尾传感器文件，最后允许 writer 提交整包。
    try {
      arCapture.beginDrain(this.xComponentId);
    } catch (error) {
      const err = error as BusinessError;
      // stopCapture 也会停止收帧。仍须清理订阅并完成剩余文件的提交。
      this.lastError = `停止收帧失败，正在尝试结束采集：${err.message}`;
    }
    this.beginSaving(this.hud.bundle_path);
    this.finalizeImu();
    this.requestCommit();
  }

  private beginSaving(path: string): void {
    this.phase = PHASE_SAVING;
    this.detailConfirming = false;
    this.detailAnchorRequested = false;
    this.saveStartMs = Date.now();
    this.saveTimedOut = false;
    this.saveElapsedSec = 0;
    this.saveManifestError = '';
    this.statusText = '正在保存本次采集…';
    this.setStatusPollMs(SAVING_POLL_MS);
    if (this.savePath.length === 0) {
      this.savePath = path;
    }
  }

  private requestCommit(): void {
    try {
      const path: string = arCapture.stopCapture(this.xComponentId);
      if (this.savePath.length === 0) {
        this.savePath = path;
      }
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `提交保存失败，将重试：${err.message}`;
    }
  }

  private showFailure(message: string): void {
    this.phase = PHASE_FAILED;
    this.saveManifestError = message;
    this.statusText = '未确认采集包完整，请检查原因后补采';
    this.setStatusPollMs(STATUS_POLL_MS);
  }

  private handleSavingStatus(status: CaptureStatus): void {
    const elapsed: number = Date.now() - this.saveStartMs;
    this.saveElapsedSec = Math.floor(elapsed / 1000);
    if (this.savePath.length === 0) {
      this.savePath = status.bundle_path;
    }
    if (status.bundle_path !== this.savePath) {
      this.showFailure('当前目录与本次采集不一致，已停止读取');
      return;
    }
    if (status.state === 'failed') {
      if (status.tracking_interrupted && status.frames > 0) {
        this.showFailure(status.last_error || '跟踪中断，请另起一段');
        this.statusText = `采集中断，已写入 ${status.frames} 帧，本段未完成`;
      } else {
        this.showFailure(status.last_error || '写入失败或没有有效帧，请检查剩余空间和相机状态');
      }
      return;
    }
    if (status.state === 'finished') {
      this.finalCompletionRatio = status.completion_ratio;
      this.loadReport(status);
      return;
    }
    if (status.state === 'draining' || status.state === 'recording') {
      this.requestCommit();
    } else if (status.state !== 'finishing') {
      this.showFailure('采集已中断，未收到保存结果');
      return;
    }
    if (!this.saveTimedOut && elapsed >= SAVE_TIMEOUT_MS) {
      this.saveTimedOut = true;
      this.statusText = '仍在等待保存结果，请保持页面打开';
    }
  }

  private attemptReloadReport(): void {
    try {
      const status = parseStatus(arCapture.getStatus(this.xComponentId));
      this.handleSavingStatus(status);
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `保存状态读取失败：${err.message}`;
    }
  }

  private loadReport(status: CaptureStatus): void {
    const path: string = this.savePath;
    if (path.length === 0 || status.frames <= 0) {
      this.showFailure('未保存有效帧，请确认跟踪稳定、光照充分并缓慢环绕');
      return;
    }
    try {
      const manifest = JSON.parse(fileIo.readTextSync(`${path}/manifest.json`)) as BundleManifest;
      if (manifest.status !== 'completed' || manifest.error || !Number.isInteger(manifest.num_frames) ||
        manifest.num_frames <= 0 || manifest.num_frames !== status.frames ||
        manifest.capture_stats.writer_discarded !== 0 ||
        manifest.capture_stats.frames_enqueued !== manifest.num_frames ||
        manifest.num_frames !== manifest.capture_stats.frames || manifest.capture_mode !== this.captureMode ||
        manifest.session_id !== path.substring(path.lastIndexOf('/') + 1)) {
        this.showFailure(manifest.error || '采集包尚未完成，或目录、帧数与本次采集不一致');
        return;
      }
      this.buildReport(manifest);
      this.saveManifestError = '';
      this.reportPath = path;
      this.phase = PHASE_FINISHED;
      this.statusText = '采集包已保存，请核对帧数、画质和覆盖情况';
      this.setStatusPollMs(STATUS_POLL_MS);
    } catch (error) {
      const err = error as BusinessError;
      this.showFailure(`质量报告读取失败：${err.message}`);
    }
  }

  private buildReport(manifest: BundleManifest): void {
    const stats: ManifestCaptureStats = manifest.capture_stats;
    const quality: ManifestQualitySummary = manifest.quality_summary;
    const modeCfg: ManifestModeConfig = manifest.mode_config;
    const lines: string[] = [];
    const issues: string[] = [];

    const targetFrames: number = modeCfg.target_frames;
    const maxFrames: number = modeCfg.max_frames;
    const seconds: string = (stats.duration_ms / 1000).toFixed(1);
    const candidates: number = stats.quality_candidates;
    const hasCandidates: boolean = candidates > 0 && typeof stats.candidate_sharpness_pass_rate === 'number';
    const passRate: number = hasCandidates ? Math.round((stats.candidate_sharpness_pass_rate ?? 0) * 100) : 0;
    const grade: string = quality.grade || '未评估';
    const coverage: ManifestCoverage = quality.coverage;
    const phaseList: ManifestCapturePhase[] =
      Array.isArray(manifest.capture_phases) ? manifest.capture_phases : [];
    let overallPhase: ManifestCapturePhase | null = null;
    let detailPhase: ManifestCapturePhase | null = null;
    for (const phase of phaseList) {
      if (phase.phase === 'overall') {
        overallPhase = phase;
      } else if (phase.phase === 'detail') {
        detailPhase = phase;
      }
    }
    const overallFrames: number = detailPhase === null ? stats.frames :
      (overallPhase !== null ? overallPhase.frames : (manifest.num_frames - detailPhase.frames));

    lines.push(`模式：${this.modeLabelOf(manifest.capture_mode)}`);
    if (detailPhase !== null) {
      lines.push(`整包帧数：${stats.frames} 帧（整体 ${overallFrames} · 细节 ${detailPhase.frames}）`);
    } else {
      lines.push(`帧数：${stats.frames} 帧（目标 ${targetFrames}，上限 ${maxFrames}）`);
    }
    lines.push(`时长：${seconds} 秒 · 采集帧率 ${stats.capture_fps.toFixed(2)} 帧/秒`);
    if (hasCandidates) {
      lines.push(`候选清晰率 ${passRate}%（${candidates - stats.blur_rejects}/${candidates}）`);
    }
    lines.push(`模糊拒收 ${stats.blur_rejects} 帧` +
      (typeof stats.light_rejects === 'number' ? ` · 亮度不合格 ${stats.light_rejects} 帧` : ''));
    const depthSpec: ManifestDepthSpec = manifest.depth_spec;
    let depthLine: string = `深度帧：${stats.depth_frames} 帧`;
    if (depthSpec.enabled) {
      if (stats.depth_frames > 0 && typeof depthSpec.width === 'number' && typeof depthSpec.height === 'number' &&
        depthSpec.width > 0 && depthSpec.height > 0) {
        depthLine += `（${depthSpec.width}×${depthSpec.height}，对齐未验证）`;
      }
      if (typeof depthSpec.attempts === 'number' && typeof depthSpec.errors === 'number' && depthSpec.errors > 0) {
        depthLine += ` · 失败 ${depthSpec.errors}/${depthSpec.attempts}`;
        if (typeof depthSpec.error_code === 'number') {
          depthLine += `（错误码 ${depthSpec.error_code}）`;
        }
      }
    }
    lines.push(depthLine);
    if (manifest.capture_mode === MODE_OBJECT || manifest.capture_mode === MODE_PORTRAIT) {
      const method = manifest.scene_anchors.method;
      if (method === 'aim_rays') {
        lines.push('中心由侧移瞄准估算，覆盖仅供引导');
      } else if (method === 'manual_45cm') {
        lines.push('中心按初始距离 45 cm 估算，覆盖仅供引导');
      } else {
        lines.push(manifest.scene_anchors.estimated ? '中心与距离均为估算，覆盖仅供引导' : '中心位置未经验证');
      }
    }
    if (manifest.capture_mode !== MODE_FREE) {
      lines.push(`方位扇区 ${coverage.sectors_hit}/${coverage.sectors_total} · 视角格 ${coverage.cells_hit}`);
    }
    if (manifest.capture_mode === MODE_ROOM) {
      lines.push(coverage.loop_closed ? '回环：已回到起点附近' : '回环：未闭合');
    }
    const band: number[] = modeCfg.distance_band_m;
    if (band.length >= 2) {
      lines.push(`距离带：${band[0].toFixed(2)}–${band[1].toFixed(2)} m`);
    }
    let progressLine: string = `采集进度 ${Math.round(this.clampRatio(this.finalCompletionRatio) * 100)}%`;
    if (detailPhase !== null) {
      const detailCfg: ManifestModeConfig = detailPhase.mode_config;
      const detailStats: ManifestPhaseStats = detailPhase.capture_stats;
      const detailCov: ManifestPhaseCoverage = detailPhase.coverage;
      const detailFrames: number = detailPhase.frames;
      const overallReady: boolean = overallPhase !== null ? overallPhase.ready === true : quality.coverage_ready;
      const detailReady: boolean = detailPhase.ready === true;
      const detailCellsTotal: number = detailCov.sectors_total * detailCov.layers_total;
      const overallCellsTotal: number = coverage.sectors_total * coverage.layers_total;
      progressLine = `采集进度：整体 ${this.phaseProgressPercent(overallFrames, modeCfg.min_frames_for_report, coverage.cells_hit, overallCellsTotal)}%` +
        ` · 细节 ${this.phaseProgressPercent(detailFrames, detailCfg.min_frames_for_report, detailCov.cells_hit, detailCellsTotal)}%`;
      lines.push(`阶段 整体：${overallFrames} 帧（目标 ${modeCfg.target_frames}，上限 ${modeCfg.max_frames}）` +
        `${overallReady ? ' · 已达标' : ' · 未达标'}`);
      lines.push(`阶段 细节：${detailFrames} 帧（下限 ${detailCfg.min_frames_for_report} · 目标 ${detailCfg.target_frames} · 上限 ${detailCfg.max_frames}）` +
        `${detailReady ? ' · 已达标' : ' · 未达标'}`);
      lines.push(`细节覆盖：视角格 ${detailCov.cells_hit}/${detailCellsTotal} · 扇区 ${detailCov.sectors_hit}/${detailCov.sectors_total} · 层 ${detailCov.layers_hit}/${detailCov.layers_total} · 细节 ready ${detailReady ? '已满足' : '未满足'}`);
      const overallMethod: string = manifest.scene_anchors.method ||
        (overallPhase !== null ? overallPhase.anchor.method : 'none');
      lines.push(`锚点方法：整体 ${this.anchorMethodLabel(overallMethod)} · 细节 ${this.anchorMethodLabel(detailPhase.anchor.method)}`);
      const rayFit: ManifestRayFit | null | undefined = detailPhase.anchor.ray_fit;
      if (detailPhase.anchor.method === 'aim_rays' && rayFit) {
        if (typeof rayFit.rays === 'number' && typeof rayFit.baseline_m === 'number' &&
          typeof rayFit.spread_deg === 'number' && typeof rayFit.residual_m === 'number') {
          lines.push(`细节锚点拟合：${rayFit.rays} 条射线 · 基线 ${rayFit.baseline_m.toFixed(3)} m · 夹角 ${rayFit.spread_deg.toFixed(1)}° · 残差 ${rayFit.residual_m.toFixed(3)} m`);
        }
      }
      lines.push(`阶段距离带：整体 ${this.manifestBandText(modeCfg.distance_band_m)} · 细节 ${this.manifestBandText(detailCfg.distance_band_m)}`);
      const detailCandidates: number = detailStats.quality_candidates;
      const detailBlur: number = detailStats.blur_rejects;
      const detailRate: number | null = detailStats.candidate_sharpness_pass_rate;
      if (detailCandidates > 0 && typeof detailRate === 'number') {
        lines.push(`细节候选清晰率 ${Math.round((detailRate ?? 0) * 100)}%（${detailCandidates - detailBlur}/${detailCandidates}）`);
      } else {
        lines.push('细节候选清晰率：无候选');
      }
      if (detailFrames === 0) {
        issues.push('细节阶段为 0 帧：已进入细节补拍但未保存细节帧，请重新采集并补拍细节');
      } else if (!detailReady) {
        let flagged: boolean = false;
        if (detailFrames < detailCfg.min_frames_for_report) {
          issues.push(`细节帧数不足（${detailFrames}/${detailCfg.min_frames_for_report} 帧），请继续补拍细节`);
          flagged = true;
        }
        const coverageMissing: boolean = detailCov.cells_hit < detailCellsTotal ||
          detailCov.sectors_hit < detailCov.sectors_total || detailCov.layers_hit < detailCov.layers_total;
        if (coverageMissing) {
          issues.push(`细节覆盖未达标（视角格 ${detailCov.cells_hit}/${detailCellsTotal}，扇区 ${detailCov.sectors_hit}/${detailCov.sectors_total}，层 ${detailCov.layers_hit}/${detailCov.layers_total}），请补拍缺少的细节视角`);
          flagged = true;
        }
        if (!flagged) {
          issues.push(`细节阶段未达到 ready 状态（${detailFrames} 帧），请重新补拍细节`);
        }
      }
    }
    lines.push(progressLine);
    lines.push(`图像 ${this.manifestImageText(manifest)}`);
    if (manifest.imu_spec.present && this.finalImuSamples > 0) {
      lines.push(`IMU ${this.finalImuSamples} 条 · ${manifest.imu_spec.clock_aligned ? '已校时' : '未校时'}`);
    } else {
      lines.push(this.imuWarning || '本次未记录 IMU');
    }
    if (!quality.frames_band_ok) {
      issues.push(`帧数未达标，建议采集 ${modeCfg.min_frames_for_report}–${maxFrames} 帧并分散视角`);
    }
    if (hasCandidates && stats.blur_rejects >= candidates * 0.2) {
      issues.push('模糊拒收较多，请补充均匀光照，移动到新视角后停稳再拍');
    }
    if (hasCandidates && (stats.light_rejects ?? 0) >= candidates * 0.2) {
      issues.push('亮度不合格的画面较多，请避开背光或强反光，保持光照稳定');
    }
    if (!quality.tracking_ok) {
      issues.push('跟踪曾中断，请在纹理丰富的固定背景前重拍，并检查轨迹连续性');
    }
    if (!quality.coverage_ready && manifest.capture_mode !== MODE_FREE) {
      const layers = manifest.capture_mode === MODE_ROOM ? 1 : coverage.layers_total;
      for (let layer = 0; layer < layers; layer++) {
        const missing: number[] = [];
        for (let sector = 0; sector < coverage.sectors_total; sector++) {
          if ((coverage.layer_masks[layer] & (1 << sector)) === 0) {
            missing.push(sector + 1);
          }
        }
        if (missing.length > 0) {
          issues.push(`${this.layerLabel(layer)} 缺少扇区 ${missing.join('、')}`);
        }
      }
      if (manifest.capture_mode === MODE_ROOM && !coverage.loop_closed) {
        issues.push('未形成回环，请在结束前回到起点附近');
      }
    }
    if (depthSpec.enabled && stats.depth_frames === 0) {
      let detail: string = '';
      if (typeof depthSpec.attempts === 'number' && typeof depthSpec.errors === 'number' && depthSpec.attempts > 0) {
        detail = `（尝试 ${depthSpec.attempts} 次，失败 ${depthSpec.errors} 次`;
        if (typeof depthSpec.error_code === 'number') {
          detail += `，错误码 ${depthSpec.error_code}`;
        }
        detail += '）';
      }
      issues.push(`本次未获取深度帧${detail}，请按 RGB 采集包处理`);
      if (typeof depthSpec.error_code === 'number' && depthSpec.error_code === 1009200001) {
        issues.push('错误码 1009200001 为 AR Engine 深度接口调用失败：可重启应用后重试，仍失败请保留日志');
      }
    }
    if (stats.invalid_frames > 0) {
      issues.push(`无效帧 ${stats.invalid_frames} 张，请核查内参、图像与时间戳`);
    }
    if (stats.writer_queue_drops > 0) {
      issues.push(`队列丢帧 ${stats.writer_queue_drops} 次，请降低移动速度并检查存储空间`);
    }
    if (grade === 'C' && issues.length === 0) {
      issues.push('建议增加有效视角后重新采集');
    }
    this.reportIssuesOk = issues.length === 0;
    if (this.reportIssuesOk) {
      issues.push('本次采集检查通过，请确认目标清晰且未被遮挡。');
    }
    this.reportGrade = grade;
    this.reportHeadline = this.reportIssuesOk ? '采集包已保存 · 采集检查通过' : '采集包已保存 · 请核查质量';
    this.reportLines = lines;
    this.reportIssues = issues;
  }

  // Phase progress as emitted by native for object captures:
  // min(1, frames / min_frames_for_report, cells_hit / cells_total), rounded to percent.
  private phaseProgressPercent(frames: number, minFrames: number, cellsHit: number, cellsTotal: number): number {
    const frameRatio: number = Math.min(1, frames / Math.max(1, minFrames));
    const cellRatio: number = cellsHit / Math.max(1, cellsTotal);
    return Math.round(Math.max(0, Math.min(frameRatio, cellRatio)) * 100);
  }

  private manifestImageText(manifest: BundleManifest): string {
    const spec = manifest.image_spec;
    const source = spec.source === 'arengine_camera_image_capi' ? 'CameraImage' : '来源未知';
    return `${spec.width}×${spec.height} · ${source}`;
  }

  private anchorMethodLabel(method: string | undefined): string {
    if (method === 'aim_rays') {
      return '侧移瞄准拟合（aim_rays）';
    }
    if (method === 'manual_45cm') {
      return '初始 45 cm 估算（manual_45cm）';
    }
    if (method === undefined || method.length === 0 || method === 'none') {
      return '未定位（none）';
    }
    return method;
  }

  private manifestBandText(band: number[]): string {
    if (!Array.isArray(band) || band.length < 2 || typeof band[0] !== 'number' || typeof band[1] !== 'number') {
      return '未知';
    }
    return `${band[0].toFixed(2)}–${band[1].toFixed(2)} m`;
  }

  private resetToStart(): void {
    this.clearCountdownTimer();
    this.clearImuRetryTimer();
    this.imuRecorder.abort();
    this.phase = PHASE_NOT_STARTED;
    this.hud = new CaptureStatus();
    this.savePath = '';
    this.saveTimedOut = false;
    this.saveElapsedSec = 0;
    this.saveManifestError = '';
    this.reportGrade = '';
    this.reportHeadline = '';
    this.reportLines = [];
    this.reportIssues = [];
    this.reportIssuesOk = false;
    this.reportPath = '';
    this.finalCompletionRatio = 0;
    this.finalImuSamples = 0;
    this.imuWarning = '';
    this.anchorRequested = false;
    this.detailConfirming = false;
    this.detailAnchorRequested = false;
    this.lastError = '';
    this.statusText = '准备开始新的采集';
    this.setStatusPollMs(STATUS_POLL_MS);
  }

  // ---------------------------------------------------------------------------
  // 清理
  // ---------------------------------------------------------------------------

  private cleanup(): void {
    this.isUpdate = false;
    if (this.phase === PHASE_CAPTURING) {
      this.stopCapture();
    }
    this.imuRecorder.abort();
    this.clearUpdateTimer();
    this.clearStatusTimer();
    this.clearCountdownTimer();
    this.clearImuRetryTimer();
    if (this.arStarted) {
      try {
        arCapture.stop(this.xComponentId);
      } catch (error) {
        // Surface 可能已经销毁，忽略关闭错误。
      }
      this.arStarted = false;
    }
  }

  private clearUpdateTimer(): void {
    if (this.updateTimer >= 0) {
      clearInterval(this.updateTimer);
      this.updateTimer = -1;
    }
  }

  private clearStatusTimer(): void {
    if (this.statusTimer >= 0) {
      clearInterval(this.statusTimer);
      this.statusTimer = -1;
    }
    this.statusPollMs = 0;
  }

  private clearCountdownTimer(): void {
    if (this.countdownTimer >= 0) {
      clearInterval(this.countdownTimer);
      this.countdownTimer = -1;
    }
  }

  private clearImuRetryTimer(): void {
    if (this.imuRetryTimer >= 0) {
      clearInterval(this.imuRetryTimer);
      this.imuRetryTimer = -1;
    }
  }

  private toast(message: string): void {
    try {
      this.getUIContext().getPromptAction().showToast({ message: message, bottom: 160 });
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `提示失败：${err.message}`;
    }
  }

  // ---------------------------------------------------------------------------
  // 文案与数值辅助
  // ---------------------------------------------------------------------------

  private currentName(): string {
    if (this.captureMode === MODE_OBJECT) {
      const trimmed: string = this.objectName.trim();
      return trimmed.length > 0 ? trimmed : 'object';
    }
    if (this.captureMode === MODE_ROOM) {
      const trimmed: string = this.roomName.trim();
      return trimmed.length > 0 ? trimmed : 'room';
    }
    return this.captureMode;
  }

  private modeLabelOf(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '物体';
    }
    if (mode === MODE_PORTRAIT) {
      return '人像';
    }
    if (mode === MODE_ROOM) {
      return '房间';
    }
    if (mode === MODE_FREE) {
      return '自由';
    }
    return '未知';
  }

  private modeBadge(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '物';
    }
    if (mode === MODE_PORTRAIT) {
      return '人';
    }
    if (mode === MODE_ROOM) {
      return '房';
    }
    return '自';
  }

  private modeDescription(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '绕拍三圈，建议仰角 5–15°、30–45°、60–75°';
    }
    if (mode === MODE_PORTRAIT) {
      return '以人物为中心环绕，覆盖 12 扇区 × 2 层';
    }
    if (mode === MODE_ROOM) {
      return '中心环拍 → 贴墙刷墙 → 自由补拍';
    }
    return '自定义路径，实时覆盖热力，不强制完成';
  }

  private modeRecommended(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '杯子、手办、鞋、小家具、商品';
    }
    if (mode === MODE_PORTRAIT) {
      return '单人合影、人物记录（需征得同意）';
    }
    if (mode === MODE_ROOM) {
      return '卧室、客厅、店铺';
    }
    return '熟练用户、复杂场景';
  }

  private modeFramesTag(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '360° 环绕';
    }
    if (mode === MODE_PORTRAIT) {
      return '人物静止';
    }
    if (mode === MODE_ROOM) {
      return '三步法';
    }
    return '热力覆盖';
  }

  private modeDistanceHint(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '距离 0.40–0.60 m';
    }
    if (mode === MODE_PORTRAIT) {
      return '距离 1.0–1.5 m';
    }
    if (mode === MODE_ROOM) {
      return '离墙 0.8–1.5 m';
    }
    return '距离 0.3–2.0 m';
  }

  private modeGuideShort(mode: string): string {
    if (mode === MODE_OBJECT) {
      return '请让目标保持居中。先低位环绕，再提高到中、高两圈';
    }
    if (mode === MODE_PORTRAIT) {
      return '采集中：请绕人物缓慢环绕，请被拍摄者保持静止';
    }
    if (mode === MODE_ROOM) {
      return '采集中：先中心环拍，再贴墙刷墙，最后自由补拍';
    }
    return '采集中：任意路径采集，保持交叉视角';
  }

  private currentModeLabel(): string {
    return this.modeLabelOf(this.captureMode);
  }

  private needsAnchor(): boolean {
    return this.captureMode === MODE_OBJECT || this.captureMode === MODE_PORTRAIT;
  }

  private trackingText(): string {
    if (this.tracking === 0) {
      return '跟踪正常';
    }
    if (this.tracking === 1) {
      return '跟踪暂停';
    }
    if (this.tracking === 2) {
      return '跟踪停止';
    }
    return '跟踪未知';
  }

  private startBlockReason(): string {
    if (!this.permissionGranted) {
      return '等待相机权限';
    }
    if (!this.arStarted) {
      return '正在启动 AR';
    }
    if (!this.hud.session_ready) {
      return this.hud.last_error || '等待相机初始化';
    }
    if (this.tracking !== 0) {
      return `等待 AR 跟踪就绪（当前：${this.trackingText()}）`;
    }
    if (this.hud.capturing || this.hud.state === 'recording') {
      return '采集正在进行中';
    }
    if (this.hud.state === 'finishing' || this.hud.state === 'draining') {
      return '上一次采集仍在保存，请稍候';
    }
    if (this.captureMode === MODE_PORTRAIT && !this.privacyAgreed) {
      return '请先勾选人像隐私同意';
    }
    return '';
  }

  private headerStatus(): string {
    if (this.phase === PHASE_NOT_STARTED && this.permissionGranted && this.arStarted) {
      return this.startBlockReason() || '相机与跟踪已就绪，请确认采集设置';
    }
    return this.statusText;
  }

  private canStart(): boolean {
    return this.phase === PHASE_NOT_STARTED && this.startBlockReason().length === 0;
  }

  private completionPercent(): number {
    return Math.round(this.clampRatio(this.hud.completion_ratio) * 100);
  }

  private clampRatio(value: number): number {
    if (value < 0) {
      return 0;
    }
    if (value > 1) {
      return 1;
    }
    return value;
  }

  private sectorCount(): number {
    if (this.hud.sectors_total > 0) {
      return this.hud.sectors_total;
    }
    return 12;
  }

  private layerLabel(layer: number): string {
    if (this.captureMode === MODE_ROOM) {
      return '房间';
    }
    if (this.captureMode === MODE_OBJECT) {
      return layer === 0 ? '低 5–15°' : (layer === 1 ? '中 30–45°' : '高 60–75°');
    }
    if (this.captureMode === MODE_PORTRAIT) {
      return layer === 0 ? '平视' : '俯视';
    }
    return layer === 0 ? '低位' : (layer === 1 ? '中位' : '高位');
  }

  private isCovered(layer: number, sector: number): boolean {
    return (this.hud.layer_masks[layer] & (1 << sector)) !== 0;
  }

  private isActive(layer: number, sector: number): boolean {
    return (this.captureMode === MODE_ROOM || layer === this.hud.active_layer) &&
      sector === this.hud.active_sector;
  }

  private anchorIsEstimate(): boolean {
    return this.hud.anchor_estimated || (this.needsAnchor() && !this.hud.anchor_locked);
  }

  private coverageLabel(): string {
    if (this.captureMode === MODE_FREE) {
      return '视角参考';
    }
    if (this.anchorIsEstimate()) {
      return '估算覆盖，仅供引导';
    }
    return this.hud.coverage_ready ? '采集目标已达成' : '请补足视角';
  }

  private hintText(): string {
    if (this.hud.waiting_for_imu) {
      return '请保持稳定，正在准备传感器';
    }
    if (this.isDetailPhase()) {
      if (this.detailAnchorRequested || this.hud.anchor_pending) {
        const baselineM: number = this.hud.anchor_baseline_m;
        const cm: number = Math.floor(baselineM * 100 + 1e-6);
        return baselineM < 0.05 ? `对准细节位置，缓慢侧移约 5–8 cm · 已移 ${cm} cm` :
          '保持准星对准细节位置，继续缓慢侧移';
      }
      if (!this.hud.anchor_locked && !this.hud.anchor_estimated) {
        return '细节锚点未锁定，请点击“重新定位细节”';
      }
      if (this.hud.hint.length > 0) {
        return this.hud.hint;
      }
      return `细节阶段：保持 ${this.distanceBandText()}，环绕补拍内腔与侧面细节`;
    }
    if (this.needsAnchor() && (this.anchorRequested || this.hud.anchor_pending)) {
      if (this.captureMode === MODE_OBJECT) {
        const cm = Math.round(this.hud.anchor_baseline_m * 100);
        return cm < 10 ? `对准同一点，缓慢侧移约 15 cm · 已移 ${cm} cm` :
          '保持准星对准同一点，继续缓慢侧移';
      }
      return '请把准星对准目标中心';
    }
    if (this.needsAnchor() && !this.hud.anchor_locked && !this.hud.anchor_estimated) {
      return '请对准目标中心后重试定位';
    }
    if (this.hud.hint.length > 0) {
      return this.hud.hint;
    }
    return this.modeGuideShort(this.captureMode);
  }

  private distanceText(): string {
    if (this.hud.distance_m <= 0) {
      return '待测';
    }
    return `${this.anchorIsEstimate() ? '约 ' : ''}${this.hud.distance_m.toFixed(2)} m`;
  }

  private distanceBandText(): string {
    return `${this.hud.distance_min_m.toFixed(2)}–${this.hud.distance_max_m.toFixed(2)} m`;
  }

  private distanceCaption(): string {
    if (this.captureMode === MODE_ROOM) {
      return '距起点';
    }
    return this.isDetailPhase() ? '细节距离' : '距离';
  }

  private distanceBandCaption(): string {
    if (this.captureMode === MODE_ROOM) {
      return '用于判断回环';
    }
    if (this.isDetailPhase()) {
      return `细节带 ${this.distanceBandText()}`;
    }
    return this.distanceBandText();
  }

  private lumaWarningText(): string {
    if (this.hud.mean_luma <= 0) {
      return '';
    }
    if (this.hud.mean_luma < 35) {
      return '光线不足，请补光';
    }
    if (this.hud.mean_luma > 235) {
      return '画面过曝，请避开强光';
    }
    return '';
  }

  private photoSizeText(): string {
    const wh: number[] = this.hud.photo_wh;
    if (wh.length >= 2 && wh[0] > 0 && wh[1] > 0) {
      return `${wh[0]}×${wh[1]}`;
    }
    return '尺寸未知';
  }

  private depthHudText(): string {
    if (!this.hud.depth_enabled) {
      return '';
    }
    if (this.hud.depth_frames > 0) {
      let text: string = `深度帧 ${this.hud.depth_frames}`;
      if (this.hud.depth_errors > 0) {
        text += ` · 失败 ${this.hud.depth_errors}/${this.hud.depth_attempts}`;
        if (this.hud.depth_error_code !== 0) {
          text += `（错误码 ${this.hud.depth_error_code}）`;
        }
      }
      return text;
    }
    if (this.hud.depth_errors > 0) {
      if (this.hud.depth_error_code === 1009200001) {
        return '深度接口调用失败（1009200001），可重启应用后重试';
      }
      return `深度获取失败 ${this.hud.depth_errors}/${this.hud.depth_attempts}（错误码 ${this.hud.depth_error_code}）`;
    }
    return '等待深度帧';
  }

  private depthProbeText(): string {
    if (!this.hud.depth_supported) {
      return '';
    }
    if (this.hud.depth_probe_available === true) {
      const wh: number[] = Array.isArray(this.hud.depth_probe_wh) ? this.hud.depth_probe_wh : [];
      const size: string = wh.length >= 2 && wh[0] > 0 && wh[1] > 0 ? `（${wh[0]}×${wh[1]}）` : '';
      return `AR Engine 深度接口已出帧${size}`;
    }
    const probeStatus: number = typeof this.hud.depth_probe_status === 'number' ? this.hud.depth_probe_status : 0;
    if (probeStatus !== 0) {
      return `AR Engine 深度接口暂不可用（错误码 ${probeStatus}），启用后可能拿不到深度帧`;
    }
    return '';
  }

  private anchorLockText(): string {
    if (this.isDetailPhase()) {
      if (this.detailAnchorRequested || this.hud.anchor_pending) {
        return '细节定位中';
      }
      if (!this.hud.anchor_locked) {
        return '细节未定位';
      }
      return this.hud.anchor_estimated ? '细节估算' : '细节已锁定';
    }
    if (this.anchorRequested || this.hud.anchor_pending) {
      return '正在定位';
    }
    if (this.hud.anchor_locked && this.captureMode === MODE_OBJECT) {
      return `当前仰角约 ${Math.round(this.hud.elevation_deg)}°`;
    }
    return this.hud.anchor_locked ? '估算中心' : '尚未定位';
  }

  private qualityPending(): boolean {
    return this.hud.frames_enqueued === 0 && this.hud.blur_rejects === 0 && this.hud.mean_luma <= 0;
  }

  private gradeColor(): string {
    if (this.reportGrade === 'A') {
      return '#2E7D32';
    }
    if (this.reportGrade === 'B') {
      return COLOR_ACCENT;
    }
    return '#B00020';
  }

  private feedbackPanelColor(active: boolean): string {
    return active ? '#552E7DFF' : COLOR_PANEL;
  }

  // ---------------------------------------------------------------------------
  // 视图
  // ---------------------------------------------------------------------------

  private canOpenUploads(): boolean {
    return this.phase !== PHASE_CAPTURING && this.phase !== PHASE_COUNTDOWN && this.phase !== PHASE_SAVING &&
      this.hud.state !== 'recording' && this.hud.state !== 'draining' && this.hud.state !== 'finishing';
  }

  @Builder
  TopBar() {
    Column() {
      Row() {
        Text('AR 3DGS 采集')
          .fontSize(18)
          .fontWeight(FontWeight.Bold)
          .fontColor(COLOR_TEXT_PRIMARY)
        Blank()
        if (this.canOpenUploads()) {
          Button(this.phase === PHASE_NOT_STARTED ? '采集包上传' : '上传采集包')
            .height(34)
            .margin({ left: 8 })
            .onClick(() => {
              if (this.canOpenUploads()) {
                this.getUIContext().getRouter().pushUrl({
                  url: 'pages/Upload',
                  params: { current: this.reportPath || this.savePath }
                });
              }
            })
        }
        Text(this.currentModeLabel())
          .fontSize(12)
          .fontColor(COLOR_TEXT_PRIMARY)
          .padding({ left: 8, right: 8, top: 3, bottom: 3 })
          .backgroundColor('#331E6FFF')
          .borderRadius(10)
        Text(this.trackingText())
          .fontSize(12)
          .fontColor(this.tracking === 0 ? COLOR_OK : COLOR_WARN)
          .margin({ left: 8 })
      }
      .width('100%')
      .padding({ left: 16, right: 16 })
      .alignItems(VerticalAlign.Center)

      Text(this.headerStatus())
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width('100%')
        .padding({ left: 16, right: 16, top: 4 })
        .maxLines(2)

      if (this.lastError.length > 0) {
        Text(this.lastError)
          .fontSize(12)
          .fontColor(COLOR_DANGER)
          .width('100%')
          .padding({ left: 16, right: 16, top: 2 })
          .maxLines(2)
      }
    }
    .width('100%')
  }

  @Builder
  ModeCard(mode: string) {
    Column() {
      Row() {
        Row() {
          Text(this.modeBadge(mode))
            .fontSize(16)
            .fontWeight(FontWeight.Bold)
            .fontColor(Color.White)
        }
        .width(34)
        .height(34)
        .justifyContent(FlexAlign.Center)
        .backgroundColor(this.captureMode === mode ? COLOR_ACCENT : '#44556688')
        .borderRadius(9)

        Column() {
          Row() {
            Text(this.modeLabelOf(mode))
              .fontSize(15)
              .fontWeight(FontWeight.Medium)
              .fontColor(COLOR_TEXT_PRIMARY)
            Text(this.modeFramesTag(mode))
              .fontSize(11)
              .fontColor(COLOR_TEXT_HINT)
              .margin({ left: 8 })
          }
          .width('100%')
          Text(this.modeDescription(mode))
            .fontSize(12)
            .fontColor(COLOR_TEXT_SECONDARY)
            .width('100%')
            .maxLines(1)
            .margin({ top: 2 })
          Text(`推荐：${this.modeRecommended(mode)}`)
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
            .width('100%')
            .maxLines(1)
            .margin({ top: 1 })
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        .margin({ left: 10 })

        if (this.captureMode === mode) {
          Text('已选')
            .fontSize(11)
            .fontColor(COLOR_OK)
            .margin({ left: 6 })
        }
      }
      .width('100%')
      .alignItems(VerticalAlign.Center)
    }
    .width('100%')
    .padding(12)
    .backgroundColor(this.captureMode === mode ? '#332E7DFF' : COLOR_PANEL)
    .borderRadius(12)
    .border({ width: 1, color: this.captureMode === mode ? COLOR_ACCENT : '#22FFFFFF' })
    .onClick(() => {
      this.selectMode(mode);
    })
  }

  @Builder
  ObjectSettings() {
    Column({ space: 8 }) {
      Text('物体名称（可选）')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
      TextInput({ placeholder: '例如：cup / 手办', text: this.objectName })
        .height(44)
        .width('100%')
        .fontSize(14)
        .fontColor(COLOR_TEXT_PRIMARY)
        .placeholderColor(COLOR_TEXT_HINT)
        .backgroundColor('#55000000')
        .borderRadius(8)
        .onChange((value: string) => {
          this.objectName = value;
        })
      Row() {
        Text('距离提示')
          .fontSize(12)
          .fontColor(COLOR_TEXT_SECONDARY)
        Blank()
        Text('0.40–0.60 m')
          .fontSize(12)
          .fontColor(COLOR_ACCENT)
      }
      .width('100%')
      Text('倒计时结束后，准星对准物体上的同一点，缓慢侧移约 15 cm。定位完成后，按低、中、高各绕一圈。')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width('100%')
      if (this.hud.depth_supported) {
        Row() {
          Column() {
            Text('深度采集')
              .fontSize(13)
              .fontColor(COLOR_TEXT_PRIMARY)
            Text('仅作辅助记录，启用后请在报告中核对有效帧数')
              .fontSize(11)
              .fontColor(COLOR_TEXT_HINT)
              .width('100%')
          }
          .layoutWeight(1)
          .alignItems(HorizontalAlign.Start)
          Toggle({ type: ToggleType.Switch, isOn: this.depthEnabled })
            .width(46)
            .height(26)
            .onChange((isOn: boolean) => {
              if (this.phase === PHASE_NOT_STARTED) {
                this.depthEnabled = isOn;
              }
            })
        }
        .width('100%')
        .alignItems(VerticalAlign.Center)
        if (this.depthProbeText().length > 0) {
          Text(this.depthProbeText())
            .fontSize(11)
            .fontColor(this.hud.depth_probe_available ? COLOR_OK : COLOR_WARN)
            .width('100%')
        }
      } else {
        Text('当前深度不可用，将采集 RGB 与相机位姿')
          .fontSize(11)
          .fontColor(COLOR_TEXT_HINT)
          .width('100%')
      }
      Row() {
        Column() {
          Text('防抖门控（IMU）')
            .fontSize(13)
            .fontColor(COLOR_TEXT_PRIMARY)
          Text('落盘前要求 ±30 ms 角速度均值 ≤ 0.10 rad/s，建议停拍时开启')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
            .width('100%')
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        Toggle({ type: ToggleType.Switch, isOn: this.imuGateEnabled })
          .width(46)
          .height(26)
          .onChange((isOn: boolean) => {
            if (this.phase === PHASE_NOT_STARTED) {
              this.imuGateEnabled = isOn;
            }
          })
      }
      .width('100%')
      .alignItems(VerticalAlign.Center)
      Row() {
        Column() {
          Text('主体 ROI 清晰度门控')
            .fontSize(13)
            .fontColor(COLOR_TEXT_PRIMARY)
          Text('按投影锚点区域评估清晰度，代替整幅画面中心区域')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
            .width('100%')
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        Toggle({ type: ToggleType.Switch, isOn: this.roiSharpnessGate })
          .width(46)
          .height(26)
          .onChange((isOn: boolean) => {
            if (this.phase === PHASE_NOT_STARTED) {
              this.roiSharpnessGate = isOn;
            }
          })
      }
      .width('100%')
      .alignItems(VerticalAlign.Center)
    }
    .width('100%')
    .padding(12)
    .backgroundColor(COLOR_PANEL)
    .borderRadius(12)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  PortraitSettings() {
    Column({ space: 8 }) {
      Text('隐私说明')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
      Text('人像采集会拍摄人物影像，数据仅保存在本机；请确保已征得被拍摄者同意，不要拍摄无关人员。')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width('100%')
      Row() {
        Checkbox({ name: 'portraitPrivacy', group: 'capturePrivacy' })
          .select(this.privacyAgreed)
          .selectedColor(COLOR_ACCENT)
          .onChange((value: boolean) => {
            this.privacyAgreed = value;
          })
        Text('我已阅读并同意上述隐私说明')
          .fontSize(13)
          .fontColor(this.privacyAgreed ? COLOR_OK : COLOR_TEXT_PRIMARY)
          .margin({ left: 6 })
          .onClick(() => {
            this.privacyAgreed = !this.privacyAgreed;
          })
      }
      .width('100%')
      .alignItems(VerticalAlign.Center)
      Text('距离 1.0–1.5 m；请被拍摄者保持静止，缓慢环绕 360°。')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width('100%')
    }
    .width('100%')
    .padding(12)
    .backgroundColor(COLOR_PANEL)
    .borderRadius(12)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  RoomSettings() {
    Column({ space: 8 }) {
      Text('房间名称（可选）')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
      TextInput({ placeholder: '例如：客厅 / 卧室', text: this.roomName })
        .height(44)
        .width('100%')
        .fontSize(14)
        .fontColor(COLOR_TEXT_PRIMARY)
        .placeholderColor(COLOR_TEXT_HINT)
        .backgroundColor('#55000000')
        .borderRadius(8)
        .onChange((value: string) => {
          this.roomName = value;
        })
      Text('三步采集法')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
      Row() {
        Text('1')
          .fontSize(11)
          .fontWeight(FontWeight.Bold)
          .fontColor(Color.White)
          .width(20)
          .height(20)
          .textAlign(TextAlign.Center)
          .backgroundColor(COLOR_ACCENT)
          .borderRadius(10)
        Column() {
          Text('中心环拍')
            .fontSize(13)
            .fontColor(COLOR_TEXT_PRIMARY)
          Text('站在房间中央，原地缓慢转一圈，覆盖四周墙面')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        .margin({ left: 8 })
      }
      .width('100%')
      .alignItems(VerticalAlign.Top)
      Row() {
        Text('2')
          .fontSize(11)
          .fontWeight(FontWeight.Bold)
          .fontColor(Color.White)
          .width(20)
          .height(20)
          .textAlign(TextAlign.Center)
          .backgroundColor(COLOR_ACCENT)
          .borderRadius(10)
        Column() {
          Text('贴墙刷墙')
            .fontSize(13)
            .fontColor(COLOR_TEXT_PRIMARY)
          Text('退到墙边，像刷墙一样上下、左右移动，依次覆盖四面墙')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        .margin({ left: 8 })
      }
      .width('100%')
      .alignItems(VerticalAlign.Top)
      Row() {
        Text('3')
          .fontSize(11)
          .fontWeight(FontWeight.Bold)
          .fontColor(Color.White)
          .width(20)
          .height(20)
          .textAlign(TextAlign.Center)
          .backgroundColor(COLOR_ACCENT)
          .borderRadius(10)
        Column() {
          Text('自由补拍')
            .fontSize(13)
            .fontColor(COLOR_TEXT_PRIMARY)
          Text('对家具、桌面和角落做细节环绕，结束前回到起点附近')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        .margin({ left: 8 })
      }
      .width('100%')
      .alignItems(VerticalAlign.Top)
      Row() {
        Text('距离提示')
          .fontSize(12)
          .fontColor(COLOR_TEXT_SECONDARY)
        Blank()
        Text('离墙 0.8–1.5 m')
          .fontSize(12)
          .fontColor(COLOR_ACCENT)
      }
      .width('100%')
    }
    .width('100%')
    .padding(12)
    .backgroundColor(COLOR_PANEL)
    .borderRadius(12)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  FreeSettings() {
    Column({ space: 8 }) {
      Text('覆盖热力说明')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
      Text('自由模式面向熟练用户：任意路径采集，HUD 只显示覆盖热力与清晰率，不强制完成。')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width('100%')
      Text('建议保持 0.3–2.0 m 距离，避免原地纯旋转，多换角度并让画面有交叉。')
        .fontSize(12)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width('100%')
    }
    .width('100%')
    .padding(12)
    .backgroundColor(COLOR_PANEL)
    .borderRadius(12)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  SetupView() {
    Scroll() {
      Column({ space: 10 }) {
        Text('选择采集类型')
          .fontSize(15)
          .fontWeight(FontWeight.Medium)
          .fontColor(COLOR_TEXT_PRIMARY)
          .width('100%')
        Text('不同模式对应不同路径、距离与完成标准，请先选择。')
          .fontSize(12)
          .fontColor(COLOR_TEXT_HINT)
          .width('100%')
        this.ModeCard(MODE_OBJECT)
        this.ModeCard(MODE_PORTRAIT)
        this.ModeCard(MODE_ROOM)
        this.ModeCard(MODE_FREE)
        Text(`${this.modeLabelOf(this.captureMode)}设置`)
          .fontSize(15)
          .fontWeight(FontWeight.Medium)
          .fontColor(COLOR_TEXT_PRIMARY)
          .width('100%')
          .margin({ top: 4 })
        if (this.captureMode === MODE_OBJECT) {
          this.ObjectSettings()
        } else if (this.captureMode === MODE_PORTRAIT) {
          this.PortraitSettings()
        } else if (this.captureMode === MODE_ROOM) {
          this.RoomSettings()
        } else {
          this.FreeSettings()
        }

        Button('开始采集')
          .width('100%')
          .height(50)
          .fontSize(17)
          .fontWeight(FontWeight.Medium)
          .fontColor(Color.White)
          .backgroundColor(this.canStart() ? COLOR_ACCENT : '#33556688')
          .enabled(this.canStart())
          .margin({ top: 4 })
          .onClick(() => {
            this.beginCountdown();
          })
        Text(this.canStart() ? '跟踪就绪，3 秒倒计时后开始采集' : this.startBlockReason())
          .fontSize(12)
          .fontColor(this.canStart() ? COLOR_OK : COLOR_WARN)
          .width('100%')
          .textAlign(TextAlign.Center)
        Text(this.hud.bundle_path.length > 0 ? `输出：${this.hud.bundle_path}` : '输出：开始采集后创建')
          .fontSize(10)
          .fontColor(COLOR_TEXT_HINT)
          .width('100%')
          .maxLines(2)
      }
      .width('100%')
      .padding({ left: 16, right: 16, bottom: 20 })
      .alignItems(HorizontalAlign.Start)
    }
    .width('100%')
    .layoutWeight(1)
    .scrollBar(BarState.Off)
  }

  @Builder
  CountdownView() {
    Column({ space: 12 }) {
      Text(`${this.countdownValue}`)
        .fontSize(96)
        .fontWeight(FontWeight.Bold)
        .fontColor(Color.White)
      Text(this.captureMode === MODE_OBJECT ? '对准同一点，倒计时结束后缓慢侧移约 15 cm' : '请保持手机稳定，将目标置于画面中心')
        .fontSize(15)
        .fontColor(COLOR_TEXT_SECONDARY)
      Text(this.modeDistanceHint(this.captureMode))
        .fontSize(13)
        .fontColor(COLOR_ACCENT)
      Button('取消')
        .width(160)
        .height(44)
        .fontSize(14)
        .fontColor(COLOR_TEXT_PRIMARY)
        .backgroundColor('#33FFFFFF')
        .margin({ top: 12 })
        .onClick(() => {
          this.cancelCountdown();
        })
    }
    .width('100%')
    .layoutWeight(1)
    .justifyContent(FlexAlign.Center)
    .alignItems(HorizontalAlign.Center)
  }

  @Builder
  CoverageRow(layer: number) {
    Row({ space: 2 }) {
      Text(this.layerLabel(layer))
        .fontSize(10)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width(54)
      ForEach(this.sectorIndexes, (sector: number) => {
        if (sector < this.sectorCount()) {
          Text(`${sector + 1}`)
            .fontSize(10)
            .fontColor(this.isCovered(layer, sector) ? Color.White : COLOR_TEXT_SECONDARY)
            .textAlign(TextAlign.Center)
            .layoutWeight(1)
            .height(17)
            .borderRadius(3)
            .backgroundColor(this.isCovered(layer, sector) ? COLOR_ACCENT : '#33FFFFFF')
            .border({ width: this.isActive(layer, sector) ? 1 : 0, color: COLOR_WARN })
        }
      }, (sector: number) => `${layer}-${sector}-${this.sectorCount()}-${this.isCovered(layer, sector)}-${this.isActive(layer, sector)}`)
    }
    .width('100%')
  }

  @Builder
  DetailCoverageRow(layer: number) {
    Row({ space: 2 }) {
      Text(this.detailLayerLabel(layer))
        .fontSize(10)
        .fontColor(COLOR_TEXT_SECONDARY)
        .width(54)
      ForEach(this.detailSectorIndexes, (sector: number) => {
        if (sector < this.detailSectorCount()) {
          Text(`${sector + 1}`)
            .fontSize(10)
            .fontColor(this.isDetailCovered(layer, sector) ? Color.White : COLOR_TEXT_SECONDARY)
            .textAlign(TextAlign.Center)
            .layoutWeight(1)
            .height(17)
            .borderRadius(3)
            .backgroundColor(this.isDetailCovered(layer, sector) ? COLOR_ACCENT : '#33FFFFFF')
            .border({ width: this.isDetailActive(layer, sector) ? 1 : 0, color: COLOR_WARN })
        }
      }, (sector: number) => `detail-${layer}-${sector}-${this.detailSectorCount()}-${this.isDetailCovered(layer, sector)}-${this.isDetailActive(layer, sector)}`)
    }
    .width('100%')
  }

  @Builder
  DetailFramesCard() {
    Column({ space: 6 }) {
      Row() {
        Text('阶段：细节')
          .fontSize(13)
          .fontWeight(FontWeight.Medium)
          .fontColor(Color.White)
          .padding({ left: 8, right: 8, top: 2, bottom: 2 })
          .backgroundColor('#AA8A2BE2')
          .borderRadius(8)
        Blank()
        Text(`细节进度 ${this.detailCompletionPercent()}%`)
          .fontSize(12)
          .fontColor(COLOR_TEXT_SECONDARY)
      }
      .width('100%')
      .alignItems(VerticalAlign.Center)
      Row() {
        Text('细节帧数')
          .fontSize(12)
          .fontColor(COLOR_TEXT_HINT)
        Text(`${this.hud.detail_frames}`)
          .fontSize(28)
          .fontWeight(FontWeight.Bold)
          .fontColor(Color.White)
          .margin({ left: 4 })
        Text(` / 目标 ${this.hud.detail_target_frames}`)
          .fontSize(15)
          .fontColor(COLOR_TEXT_SECONDARY)
        Blank()
        Text(`下限 ${this.hud.detail_min_frames} · 上限 ${this.hud.detail_max_frames} 帧`)
          .fontSize(11)
          .fontColor(COLOR_TEXT_HINT)
      }
      .width('100%')
      .alignItems(VerticalAlign.Center)
      Progress({ value: this.detailCompletionPercent(), total: 100, type: ProgressType.Linear })
        .color(COLOR_ACCENT)
        .backgroundColor('#33FFFFFF')
        .width('100%')
        .height(6)
      Row() {
        Text(`细节已入队 ${this.hud.detail_frames_enqueued} 帧`)
          .fontSize(11)
          .fontColor(COLOR_TEXT_HINT)
        Blank()
        Text(`整体 ${this.hud.overall_frames} 帧 · 整包上限 ${this.hud.max_total_frames} 帧`)
          .fontSize(11)
          .fontColor(COLOR_TEXT_HINT)
      }
      .width('100%')
      Text(this.detailStagePrompt())
        .fontSize(11)
        .fontColor(COLOR_WARN)
        .width('100%')
    }
    .width('100%')
    .padding(10)
    .backgroundColor(COLOR_PANEL)
    .borderRadius(12)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  DetailCoverageCard() {
    Column({ space: 4 }) {
      Row() {
        Text(`细节覆盖 ${this.detailCoverageText()}`)
          .fontSize(11)
          .fontColor(COLOR_TEXT_SECONDARY)
        Blank()
        Text(this.detailCoverageLabel())
          .fontSize(11)
          .fontColor(this.hud.detail_coverage_ready && !this.anchorIsEstimate() ? COLOR_OK : COLOR_WARN)
      }
      .width('100%')
      this.DetailCoverageRow(0)
      if (this.hud.detail_layers_total >= 2) {
        this.DetailCoverageRow(1)
      }
    }
    .width('100%')
    .padding(10)
    .backgroundColor(COLOR_PANEL)
    .borderRadius(12)
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  DetailEntryPanel() {
    Column({ space: 4 }) {
      Button(this.detailEntryButtonText())
        .width('100%')
        .height(44)
        .fontSize(15)
        .fontWeight(FontWeight.Medium)
        .fontColor(Color.White)
        .backgroundColor(this.detailEntryEnabled() ? (this.detailConfirming ? '#CC8A2BE2' : COLOR_ACCENT) : '#33556688')
        .enabled(this.detailEntryEnabled())
        .onClick(() => {
          this.tapDetailEntry();
        })
      Text(this.detailEntryHelpText())
        .fontSize(11)
        .fontColor(this.detailEntryEnabled() ? (this.detailConfirming ? COLOR_WARN : COLOR_TEXT_SECONDARY) : COLOR_WARN)
        .width('100%')
        .textAlign(TextAlign.Center)
    }
    .width('100%')
    .padding({ left: 4, right: 4 })
    .alignItems(HorizontalAlign.Center)
  }

  @Builder
  CaptureHud() {
    Column({ space: 8 }) {
      Row() {
        Text(this.currentModeLabel())
          .fontSize(13)
          .fontColor(COLOR_TEXT_PRIMARY)
          .padding({ left: 8, right: 8, top: 2, bottom: 2 })
          .backgroundColor('#331E6FFF')
          .borderRadius(8)
        if (this.isDetailPhase()) {
          Text('阶段：细节')
            .fontSize(12)
            .fontColor(Color.White)
            .padding({ left: 8, right: 8, top: 3, bottom: 3 })
            .backgroundColor('#AA8A2BE2')
            .borderRadius(8)
            .margin({ left: 6 })
        }
        Text(this.hud.waiting_for_imu || this.hud.anchor_pending || this.detailAnchorRequested ? '准备中' : '采集中')
          .fontSize(13)
          .fontColor(COLOR_OK)
          .margin({ left: 8 })
        Blank()
        if (this.needsAnchor()) {
          Text(this.anchorLockText())
            .fontSize(12)
            .fontColor(this.anchorIsEstimate() ? COLOR_WARN : COLOR_OK)
        }
      }
      .width('100%')
      .padding({ left: 12, right: 12 })
      .alignItems(VerticalAlign.Center)

      if (this.isDetailPhase()) {
        this.DetailFramesCard()
      } else {
      Column({ space: 6 }) {
        Row() {
          Text('帧数')
            .fontSize(12)
            .fontColor(COLOR_TEXT_HINT)
          Text(`${this.hud.frames}`)
            .fontSize(28)
            .fontWeight(FontWeight.Bold)
            .fontColor(Color.White)
            .margin({ left: 4 })
          Text(` / ${this.hud.target_frames}`)
            .fontSize(15)
            .fontColor(COLOR_TEXT_SECONDARY)
          Blank()
          Text(`采集进度 ${this.completionPercent()}%`)
            .fontSize(12)
            .fontColor(COLOR_TEXT_SECONDARY)
        }
        .width('100%')
        .alignItems(VerticalAlign.Center)
        Progress({ value: this.completionPercent(), total: 100, type: ProgressType.Linear })
          .color(COLOR_ACCENT)
          .backgroundColor('#33FFFFFF')
          .width('100%')
          .height(6)
        Row() {
          Text(`上限 ${this.hud.max_frames} 帧`)
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
          Blank()
          Text(`采集帧率 ${this.hud.capture_fps.toFixed(2)} 帧/秒`)
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
        }
        .width('100%')
      }
      .width('100%')
      .padding(10)
      .backgroundColor(COLOR_PANEL)
      .borderRadius(12)
      .alignItems(HorizontalAlign.Start)
      }

      if (this.isDetailPhase()) {
        this.DetailCoverageCard()
      } else {
      Column({ space: 4 }) {
        Row() {
          Text(`视角格 ${this.hud.cells_hit}/${this.hud.cells_total} · 蓝色已保存`)
            .fontSize(11)
            .fontColor(COLOR_TEXT_SECONDARY)
          Blank()
          Text(this.coverageLabel())
            .fontSize(11)
            .fontColor(this.hud.coverage_ready && !this.anchorIsEstimate() ? COLOR_OK : COLOR_WARN)
        }
        .width('100%')
        this.CoverageRow(0)
        if (this.captureMode !== MODE_ROOM && this.hud.layers_total >= 2) {
          this.CoverageRow(1)
        }
        if (this.captureMode !== MODE_ROOM && this.hud.layers_total >= 3) {
          this.CoverageRow(2)
        }
      }
      .width('100%')
      .padding(10)
      .backgroundColor(COLOR_PANEL)
      .borderRadius(12)
      .alignItems(HorizontalAlign.Start)
      }

      // 把取景中心留给目标，避免质量卡片盖住准星。
      Blank()

      Row({ space: 8 }) {
        Column() {
          Text('清晰度')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
          Text(`${this.hud.sharpness.toFixed(0)}`)
            .fontSize(17)
            .fontWeight(FontWeight.Medium)
            .fontColor(this.hud.is_sharp ? COLOR_OK : COLOR_DANGER)
          Text(this.qualityPending() ? '待测' : (this.hud.is_sharp ? '清晰' : '模糊'))
            .fontSize(10)
            .fontColor(this.hud.is_sharp ? COLOR_OK : COLOR_DANGER)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        Column() {
          Text('亮度')
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
          Text(`${this.hud.mean_luma.toFixed(0)}`)
            .fontSize(17)
            .fontWeight(FontWeight.Medium)
            .fontColor(this.lumaWarningText().length > 0 ? COLOR_WARN : COLOR_TEXT_PRIMARY)
          Text(this.hud.mean_luma <= 0 ? '待测' : (this.lumaWarningText().length > 0 ? '需调整' : '正常'))
            .fontSize(10)
            .fontColor(this.lumaWarningText().length > 0 ? COLOR_WARN : COLOR_TEXT_HINT)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
        Column() {
          Text(this.distanceCaption())
            .fontSize(11)
            .fontColor(COLOR_TEXT_HINT)
          Text(this.distanceText())
            .fontSize(17)
            .fontWeight(FontWeight.Medium)
            .fontColor(this.hud.distance_ok && !this.anchorIsEstimate() ? COLOR_OK : COLOR_WARN)
          Text(this.distanceBandCaption())
            .fontSize(10)
            .fontColor(COLOR_TEXT_HINT)
        }
        .layoutWeight(1)
        .alignItems(HorizontalAlign.Start)
      }
      .width('100%')
      .padding(10)
      .backgroundColor(COLOR_PANEL)
      .borderRadius(12)

      Column({ space: 3 }) {
        Text(`图像 ${this.photoSizeText()} · CameraImage`)
          .fontSize(11)
          .fontColor(COLOR_TEXT_SECONDARY)
          .width('100%')
        Text(`候选 ${this.hud.quality_candidates} · 模糊 ${this.hud.blur_rejects} · 亮度不合格 ${this.hud.light_rejects} · 队列丢弃 ${this.hud.writer_queue_drops}`)
          .fontSize(11)
          .fontColor(this.hud.writer_queue_drops > 0 ? COLOR_WARN : COLOR_TEXT_HINT)
          .width('100%')
        if (this.hud.depth_enabled) {
          Text(this.depthHudText())
            .fontSize(11)
            .fontColor(this.hud.depth_frames > 0 ? COLOR_TEXT_SECONDARY : COLOR_WARN)
            .width('100%')
        }
        Text(`对焦 ${this.hud.focus_mode} · 预览 ${this.hud.preview_fps.toFixed(1)} 帧/秒`)
          .fontSize(11)
          .fontColor(COLOR_TEXT_HINT)
          .width('100%')
      }
      .width('100%')
      .padding(10)
      .backgroundColor(COLOR_PANEL)
      .borderRadius(12)
      .alignItems(HorizontalAlign.Start)

      Text(this.hintText())
        .fontSize(16)
        .fontWeight(FontWeight.Medium)
        .fontColor('#FFD54F')
        .width('100%')
        .textAlign(TextAlign.Center)
        .padding(8)
        .backgroundColor('#66000000')
        .borderRadius(10)

      if (this.imuWarning.length > 0) {
        Text(this.imuWarning)
          .fontSize(11)
          .fontColor(COLOR_WARN)
          .width('100%')
          .textAlign(TextAlign.Center)
      }

      if (this.detailEntryVisible()) {
        this.DetailEntryPanel()
      }

      Row({ space: 10 }) {
        if (this.canRequestAnchor()) {
          Button('重新定位中心')
            .layoutWeight(1)
            .height(48)
            .fontSize(14)
            .fontColor(COLOR_TEXT_PRIMARY)
            .backgroundColor('#33FFFFFF')
            .onClick(() => {
              this.tryLockAnchor();
            })
        }
        if (this.captureMode === MODE_OBJECT && this.canRequestAnchor() && !this.hud.anchor_locked) {
          Button('按 45 cm 估算')
            .layoutWeight(1)
            .height(48)
            .fontSize(12)
            .fontColor(COLOR_TEXT_PRIMARY)
            .backgroundColor('#33FFFFFF')
            .onClick(() => {
              this.tryLockAnchor(true);
            })
        }
        if (this.canRetryDetailAnchor()) {
          Button('重新定位细节')
            .layoutWeight(1)
            .height(48)
            .fontSize(14)
            .fontColor(Color.White)
            .backgroundColor('#8A2BE2')
            .onClick(() => {
              this.tryLockDetailAnchor();
            })
        }
        Button('结束采集')
          .layoutWeight(1)
          .height(48)
          .fontSize(16)
          .fontWeight(FontWeight.Medium)
          .fontColor(Color.White)
          .backgroundColor('#B00020')
          .onClick(() => {
            this.stopCapture();
          })
      }
      .width('100%')
      .padding({ left: 12, right: 12, bottom: 4 })
    }
    .width('100%')
    .layoutWeight(1)
    .padding({ left: 12, right: 12 })
    .alignItems(HorizontalAlign.Start)
  }

  @Builder
  SavingView() {
    Column({ space: 10 }) {
      LoadingProgress()
        .width(46)
        .height(46)
        .color(COLOR_ACCENT)
      Text('保存中…')
        .fontSize(22)
        .fontWeight(FontWeight.Bold)
        .fontColor(COLOR_TEXT_PRIMARY)
      Text('正在写入图像、IMU 与 manifest，请勿退出页面')
        .fontSize(13)
        .fontColor(COLOR_TEXT_SECONDARY)
      Text(`已等待 ${this.saveElapsedSec} 秒`)
        .fontSize(12)
        .fontColor(COLOR_TEXT_HINT)
      if (this.saveTimedOut) {
        Text('保存超时（超过 15 秒）')
          .fontSize(14)
          .fontColor(COLOR_WARN)
        Text(this.saveManifestError.length > 0 ? this.saveManifestError : '可稍后重新读取结果')
          .fontSize(12)
          .fontColor(COLOR_TEXT_SECONDARY)
          .maxLines(2)
          .textAlign(TextAlign.Center)
        Row({ space: 10 }) {
          Button('重新读取结果')
            .height(44)
            .fontSize(14)
            .fontColor(COLOR_TEXT_PRIMARY)
            .backgroundColor('#33FFFFFF')
            .onClick(() => {
              this.attemptReloadReport();
            })
        }
        .margin({ top: 8 })
      }
      Text(this.savePath.length > 0 ? `输出：${this.savePath}` : '输出：等待 native 返回路径')
        .fontSize(10)
        .fontColor(COLOR_TEXT_HINT)
        .maxLines(2)
        .textAlign(TextAlign.Center)
        .padding({ left: 24, right: 24 })
        .margin({ top: 8 })
    }
    .width('100%')
    .layoutWeight(1)
    .justifyContent(FlexAlign.Center)
    .alignItems(HorizontalAlign.Center)
  }

  @Builder
  ReportView() {
    Scroll() {
      Column({ space: 10 }) {
        if (this.reportLines.length > 0) {
          Row() {
            Row() {
              Text(this.reportGrade)
                .fontSize(28)
                .fontWeight(FontWeight.Bold)
                .fontColor(Color.White)
            }
            .width(56)
            .height(56)
            .justifyContent(FlexAlign.Center)
            .backgroundColor(this.gradeColor())
            .borderRadius(12)
            Column() {
              Text(this.reportHeadline)
                .fontSize(17)
                .fontWeight(FontWeight.Medium)
                .fontColor(COLOR_TEXT_PRIMARY)
              Text('评级依据已保存帧数、清晰度、跟踪和覆盖情况')
                .fontSize(12)
                .fontColor(COLOR_TEXT_SECONDARY)
                .margin({ top: 2 })
            }
            .layoutWeight(1)
            .alignItems(HorizontalAlign.Start)
            .margin({ left: 12 })
          }
          .width('100%')
          .alignItems(VerticalAlign.Center)

          Column({ space: 5 }) {
            ForEach(this.reportLines, (line: string) => {
              Text(line)
                .fontSize(13)
                .fontColor(COLOR_TEXT_SECONDARY)
                .width('100%')
            }, (line: string, index: number) => `${index}-${line}`)
          }
          .width('100%')
          .padding(12)
          .backgroundColor(COLOR_PANEL)
          .borderRadius(12)
          .alignItems(HorizontalAlign.Start)

          Column({ space: 5 }) {
            Text(this.reportIssuesOk ? '检查结果' : '质量提示')
              .fontSize(13)
              .fontWeight(FontWeight.Medium)
              .fontColor(this.reportIssuesOk ? COLOR_OK : COLOR_WARN)
              .width('100%')
            ForEach(this.reportIssues, (issue: string) => {
              Text(`• ${issue}`)
                .fontSize(12)
                .fontColor(this.reportIssuesOk ? COLOR_OK : COLOR_WARN)
                .width('100%')
            }, (issue: string, index: number) => `${index}-${issue}`)
          }
          .width('100%')
          .padding(12)
          .backgroundColor(this.feedbackPanelColor(this.reportIssuesOk))
          .borderRadius(12)
          .alignItems(HorizontalAlign.Start)

          Text(`输出：${this.reportPath}`)
            .fontSize(10)
            .fontColor(COLOR_TEXT_HINT)
            .width('100%')
            .maxLines(3)

          Button('再次开始')
            .width('100%')
            .height(50)
            .fontSize(17)
            .fontWeight(FontWeight.Medium)
            .fontColor(Color.White)
            .backgroundColor(COLOR_ACCENT)
            .margin({ top: 4 })
            .onClick(() => {
              this.resetToStart();
            })
        } else {
          Text(this.hud.tracking_interrupted ? '跟踪中断 · 本段未完成' : '采集包未通过保存检查')
            .fontSize(20)
            .fontWeight(FontWeight.Bold)
            .fontColor(COLOR_TEXT_PRIMARY)
            .width('100%')
            .textAlign(TextAlign.Center)
            .margin({ top: 24 })
          Text(this.saveManifestError.length > 0 ? this.saveManifestError : '未能读取 manifest.json')
            .fontSize(13)
            .fontColor(COLOR_WARN)
            .width('100%')
            .textAlign(TextAlign.Center)
            .maxLines(3)
          Text(this.savePath.length > 0 ? `输出：${this.savePath}` : '输出：路径未知')
            .fontSize(10)
            .fontColor(COLOR_TEXT_HINT)
            .width('100%')
            .textAlign(TextAlign.Center)
            .maxLines(3)
          Row({ space: 10 }) {
            Button('重新读取')
              .layoutWeight(1)
              .height(46)
              .fontSize(14)
              .fontColor(COLOR_TEXT_PRIMARY)
              .backgroundColor('#33FFFFFF')
              .onClick(() => {
                this.attemptReloadReport();
              })
            Button('返回开始')
              .layoutWeight(1)
              .height(46)
              .fontSize(14)
              .fontColor(Color.White)
              .backgroundColor(COLOR_ACCENT)
              .onClick(() => {
                this.resetToStart();
              })
          }
          .width('100%')
          .margin({ top: 12 })
        }
      }
      .width('100%')
      .padding({ left: 16, right: 16, bottom: 20 })
      .alignItems(HorizontalAlign.Start)
    }
    .width('100%')
    .layoutWeight(1)
    .scrollBar(BarState.Off)
  }

  build(): void {
    Stack({ alignContent: Alignment.TopStart }) {
      XComponent({ id: this.xComponentId, type: XComponentType.SURFACE, libraryname: 'entry' })
        .width('100%')
        .height('100%')
        .onLoad(() => {
          this.xLoaded = true;
          this.startIfReady();
        })
        .onDestroy(() => {
          this.xLoaded = false;
          this.cleanup();
        })

      if (this.phase === PHASE_CAPTURING || this.phase === PHASE_COUNTDOWN) {
        Text('＋')
          .width(26)
          .height(26)
          .fontSize(22)
          .fontColor(Color.White)
          .textAlign(TextAlign.Center)
          .backgroundColor('#44000000')
          .borderRadius(13)
          .position({ x: '50%', y: '50%' })
          .translate({ x: -13, y: -13 })
          .hitTestBehavior(HitTestMode.None)
      }

      Column() {
        this.TopBar()
        if (this.phase === PHASE_NOT_STARTED) {
          this.SetupView()
        } else if (this.phase === PHASE_COUNTDOWN) {
          this.CountdownView()
        } else if (this.phase === PHASE_CAPTURING) {
          this.CaptureHud()
        } else if (this.phase === PHASE_SAVING) {
          this.SavingView()
        } else {
          this.ReportView()
        }
      }
      .width('100%')
      .height('100%')
      .padding({ top: 28, bottom: 14 })
      .alignItems(HorizontalAlign.Start)
    }
    .width('100%')
    .height('100%')
    .backgroundColor(Color.Black)
  }
}
