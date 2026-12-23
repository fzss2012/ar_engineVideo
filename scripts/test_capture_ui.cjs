// Run with node --test scripts/test_capture_ui.cjs (Node 18+, DevEco Studio).
// The host harness exercises the actual page controller and IMU code. ArkUI
// rendering, permissions, SDK timing and sensor accuracy still need a device.
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { test } = require('node:test');

const sdk = process.env.DEVECO_SDK_HOME || 'C:/Program Files/Huawei/DevEco Studio/sdk';
const ts = require(path.resolve(sdk, 'default/openharmony/ets/build-tools/ets-loader/node_modules/typescript'));

function source(relative) {
  const filename = path.resolve(__dirname, '../entry/src/main/ets', relative);
  const input = fs.readFileSync(filename, 'utf8');
  const options = {
    ets: {
      render: { method: ['build'], decorator: ['Builder'] },
      components: ['Text', 'Button', 'Column', 'Row', 'TextInput', 'Checkbox', 'Toggle',
        'Scroll', 'Stack', 'Progress', 'LoadingProgress', 'Blank', 'XComponent'],
      syntaxComponents: { paramsUICallback: ['ForEach'] }
    }
  };
  const parsed = ts.createSourceFile(filename, input, ts.ScriptTarget.Latest, true, ts.ScriptKind.ETS, options);
  assert.equal(parsed.parseDiagnostics.length, 0, `ETS syntax error in ${relative}`);
  return input.replace(/^import .+$/gm, '');
}

// Only the component declarations are ArkUI-specific. Replace the shell and
// omit @Builder/render methods after the full file has passed the ETS parser.
const controller = source('pages/Index.ets').split(/^  @Builder/m)[0]
  .replace(/^PersistentStorage.+$/gm, '')
  .replace(/^@(Entry|Component)\s*$/gm, '')
  .replace('struct Index', 'class Index')
  .replace(/@State /g, '') + '\n}';
const recorder = source('utils/ImuRecorder.ets').replace('export class ImuRecorder', 'class ImuRecorder');
const js = ts.transpileModule(recorder + '\n' + controller, {
  compilerOptions: { target: ts.ScriptTarget.ES2020 },
  reportDiagnostics: true,
  fileName: 'controller.ts'
});
assert.equal(js.diagnostics.length, 0);
const compiled = new vm.Script(js.outputText + '\nIndex;', { filename: 'capture-ui.host.js' });

function harness() {
  const timers = new Map();
  const files = new Map();
  const fds = new Map();
  const callbacks = {};
  const events = [];
  const faults = {};
  let id = 0;
  let session = 0;
  let manifest;
  const status = {};
  const sensor = {
    SensorId: { GYROSCOPE: 'gyro', ACCELEROMETER: 'accel' },
    on(kind, fn) {
      if (kind === 'gyro' && faults.gyro) throw Error('gyro unavailable');
      callbacks[kind] = fn;
    },
    off(kind, fn) {
      if (callbacks[kind] === fn) delete callbacks[kind];
    }
  };
  const fileIo = {
    OpenMode: { CREATE: 1, TRUNC: 2, WRITE_ONLY: 4 },
    openSync(file) {
      files.set(file, '');
      fds.set(++id, file);
      return { fd: id };
    },
    writeSync(fd, text) {
      if (faults.write) throw Error('disk full');
      const part = text.slice(0, 8); // every row requires multiple writes
      const file = fds.get(fd);
      files.set(file, files.get(file) + part);
      return part.length;
    },
    fsyncSync() {
      if (faults.sync) throw Error('fsync error');
    },
    closeSync(file) { fds.delete(file.fd); },
    unlinkSync(file) { files.delete(file); },
    renameSync(from, to) {
      if (faults.rename) throw Error('rename error');
      events.push('publish');
      files.set(to, files.get(from));
      files.delete(from);
    },
    readTextSync(file) {
      assert.equal(file, status.bundle_path + '/manifest.json');
      return JSON.stringify(manifest);
    }
  };
  const arCapture = {
    getStatus() { return JSON.stringify(status); },
    setCaptureMode(_, mode) { status.capture_mode = mode; return true; },
    setDepthEnabled(_, value) { status.depth_enabled = value; return true; },
    setImuGate(_, limit) { status.imu_gate_rad_s = limit; return true; },
    setRoiSharpnessGate(_, enabled) { status.roi_sharpness_gate = enabled; return true; },
    pushImuSample(_, timestamp, x, y, z) {
      status.imu_pushed = (status.imu_pushed || 0) + 1;
      status.imu_last_sample = [timestamp, x, y, z];
    },
    startCapture() {
      Object.assign(status, { state: 'recording', capturing: true, waiting_for_imu: true,
        bundle_path: '/mock/session' + (++session) });
      return true;
    },
    lockAnchor(_, assume45cm) {
      status.manualRequest = assume45cm;
      status.anchor_pending = true;
      events.push('locate');
      return true;
    },
    beginDetailPhase() {
      events.push('detail-begin');
      if (faults.beginDetail) {
        status.last_error = faults.beginDetail;
        return false;
      }
      if (status.state !== 'recording' || status.tracking_state !== 0) {
        status.last_error = '当前不在采集中，无法进入细节补拍';
        return false;
      }
      if (status.capture_mode !== 'object' || status.phase !== 'overall' || status.detail_started) {
        status.last_error = '当前模式或阶段不支持细节补拍';
        return false;
      }
      if (status.anchor_pending || !status.anchor_locked) {
        status.last_error = '请先完成整体锚点定位';
        return false;
      }
      if (!status.coverage_ready) {
        status.last_error = '整体阶段覆盖尚未达标，请先完成整体环绕';
        return false;
      }
      Object.assign(status, {
        phase: 'detail', detail_started: true, anchor_locked: false, anchor_pending: true,
        anchor_estimated: false, anchor_method: 'none', anchor_baseline_m: 0,
        detail_frames: 0, detail_frames_enqueued: 0, detail_cells_hit: 0,
        detail_layer_masks: [0, 0], detail_sectors_hit: 0, detail_layers_hit: 0,
        detail_completion_ratio: 0, detail_coverage_ready: false,
        distance_m: 0, distance_ok: false, distance_min_m: 0.2, distance_max_m: 0.4,
        max_total_frames: (status.max_frames || 120) + (status.detail_max_frames || 64),
        last_error: ''
      });
      return true;
    },
    lockDetailAnchor() {
      events.push('detail-locate');
      status.detailAnchorRequests = (status.detailAnchorRequests || 0) + 1;
      if (faults.detailAnchor) {
        status.last_error = faults.detailAnchor;
        return false;
      }
      if (status.phase !== 'detail' || status.detail_started !== true) {
        status.last_error = '尚未进入细节阶段';
        return false;
      }
      if (status.anchor_pending) {
        status.last_error = '正在定位细节锚点';
        return false;
      }
      if (status.anchor_locked || (status.detail_frames_enqueued || 0) > 0) {
        status.last_error = '细节锚点已锁定，不能重新定位';
        return false;
      }
      status.anchor_pending = true;
      return true;
    },
    setImuStart(_, timestamp) {
      status.waiting_for_imu = false;
      events.push(timestamp);
    },
    beginDrain() {
      events.push('drain');
      if (faults.drain) throw Error('bridge unavailable');
      Object.assign(status, { state: 'draining', capturing: false, waiting_for_imu: false });
    },
    stopCapture() {
      events.push('commit');
      Object.assign(status, { state: 'finishing', capturing: false });
      return status.bundle_path;
    },
    hide() { events.push('hide'); },
    show() {}
  };
  const Index = compiled.runInNewContext({
    sensor, fileIo, arCapture,
    setInterval(fn) { timers.set(++id, fn); return id; },
    clearInterval(timer) { timers.delete(timer); }
  });
  Index.prototype.getUIContext = () => ({
    getHostContext: () => ({ resourceManager: {}, filesDir: '/mock' }),
    getPromptAction: () => ({ showToast: (options) => { events.push('toast:' + options.message); } })
  });
  const page = new Index();
  Object.assign(page, { permissionGranted: true, arStarted: true, tracking: 0 });
  const Status = page.hud.constructor;
  function start(mode = 'object') {
    page.resetToStart();
    // startCapture requires a ready AR session and TRACKING (0).
    Object.assign(status, new Status(), { session_ready: true, depth_supported: true, tracking_state: 0 });
    Object.assign(page, { phase: 'countdown', captureMode: mode, hud: status, isUpdate: true });
    page.startCaptureNow();
    assert.equal(page.phase, 'capturing');
  }
  function samples(timestamp) {
    callbacks.accel({ timestamp, x: 0, y: 9.8, z: 0 });
    callbacks.gyro({ timestamp: timestamp + 50, x: 1, y: -1, z: 2 });
  }
  function ready(timestamp = 1000) {
    assert(status.waiting_for_imu);
    samples(timestamp);
    timers.get(page.imuRetryTimer)();
    assert.equal(status.waiting_for_imu, false);
    assert.equal(events.at(-1), timestamp);
  }
  function finish(state = 'finished', frames = 8, overrides = {}, statusOverrides = {}) {
    Object.assign(status, { frames, state }, statusOverrides);
    manifest = {
      schema_version: 'gsplat_arengine_capture_v1.2',
      status: 'completed', error: null, num_frames: frames,
      session_id: path.basename(status.bundle_path), capture_mode: page.captureMode,
      quality_summary: {
        grade: 'C', coverage_ready: false, tracking_ok: true, frames_band_ok: false,
        coverage: { layer_masks: [3, 0, 32], layers_total: 3, sectors_total: 12, cells_hit: 3, sectors_hit: 3 }
      },
      mode_config: { distance_band_m: [0.4, 0.6], target_frames: 90, max_frames: 120, min_frames_for_report: 60 },
      capture_stats: { duration_ms: 3000, frames, sharpness_pass_rate: 0.9, capture_fps: 2,
        writer_discarded: 0, frames_enqueued: frames, depth_frames: 0, blur_rejects: 0 },
      scene_anchors: { estimated: true }, depth_spec: { enabled: false },
      image_spec: { width: 1440, height: 1080, source: 'arengine_camera_image_capi' },
      imu_spec: { present: files.has(status.bundle_path + '/imu.csv'), clock_aligned: false },
      ...overrides
    };
    page.refreshStatus();
  }
  return { page, status, timers, callbacks, files, fds, events, faults, start, samples, ready, finish };
}

const OVERALL_MODE_CONFIG = {
  min_frames_for_report: 60, target_frames: 90, max_frames: 120, min_interval_ms: 250,
  keyframe_translation_m: 0.02, keyframe_rotation_deg: 3.0, distance_band_m: [0.4, 0.6],
  coverage_goal: { azimuth_deg: 330.0, elevation_layers: 3, sector_count: 12 },
  sharpness_threshold: 55.0, luma_band: [35.0, 235.0]
};
const DETAIL_MODE_CONFIG = {
  min_frames_for_report: 20, target_frames: 45, max_frames: 64, min_interval_ms: 300,
  keyframe_translation_m: 0.01, keyframe_rotation_deg: 3.0, distance_band_m: [0.2, 0.4],
  coverage_goal: { azimuth_deg: 330.0, elevation_layers: 2, sector_count: 8 },
  sharpness_threshold: 60.0, luma_band: [35.0, 235.0]
};

// Mirrors the v1.3 contract section 6 capture_phases entries.
function overallPhase(frames = 72, ready = true) {
  return {
    phase: 'overall', index: 0, mode_config: OVERALL_MODE_CONFIG, frames,
    frame_id_start: frames > 0 ? 0 : null, frame_id_end: frames > 0 ? frames - 1 : null,
    start_timestamp_ns: 1000000000, end_timestamp_ns: 40000000000,
    capture_stats: {
      frames, quality_candidates: 82, blur_rejects: 6, light_rejects: 2,
      candidate_sharpness_pass_rate: 0.9268, sharpness_pass_rate: 1.0, mean_luma_avg: 120.5, depth_frames: 0
    },
    coverage: {
      cells_hit: 36, layer_masks: [4095, 4095, 4095], azimuth_deg: 360.0,
      sectors_hit: 12, sectors_total: 12, layers_hit: 3, layers_total: 3, loop_closed: false
    },
    ready,
    anchor: {
      method: 'aim_rays', estimated: true, object_anchor_world_xyz: [0.1, -0.2, -0.5],
      ray_fit: { rays: 6, baseline_m: 0.15, spread_deg: 12.5, residual_m: 0.004 }
    }
  };
}

const DETAIL_COVERAGE_FULL = {
  cells_hit: 16, layer_masks: [255, 255], azimuth_deg: 360.0,
  sectors_hit: 8, sectors_total: 8, layers_hit: 2, layers_total: 2, loop_closed: false
};

function detailPhase(frames, opts = {}) {
  const coverage = opts.coverage || (frames > 0 ? DETAIL_COVERAGE_FULL : {
    cells_hit: 0, layer_masks: [0, 0], azimuth_deg: 0, sectors_hit: 0, sectors_total: 8,
    layers_hit: 0, layers_total: 2, loop_closed: false
  });
  const candidates = opts.candidates !== undefined ? opts.candidates : (frames > 0 ? 55 : 0);
  const rate = opts.rate !== undefined ? opts.rate : (candidates > 0 ? 0.8182 : null);
  return {
    phase: 'detail', index: 1, mode_config: DETAIL_MODE_CONFIG, frames,
    frame_id_start: frames > 0 ? 72 : null, frame_id_end: frames > 0 ? 72 + frames - 1 : null,
    start_timestamp_ns: frames > 0 ? 41000000000 : null, end_timestamp_ns: frames > 0 ? 59000000000 : null,
    capture_stats: {
      frames, quality_candidates: candidates, blur_rejects: opts.blur !== undefined ? opts.blur : (frames > 0 ? 10 : 0),
      light_rejects: frames > 0 ? 4 : 0, candidate_sharpness_pass_rate: rate,
      sharpness_pass_rate: 1.0, mean_luma_avg: 118.5, depth_frames: 0
    },
    coverage,
    ready: opts.ready === true,
    anchor: {
      method: opts.anchorMethod || 'aim_rays', estimated: true,
      object_anchor_world_xyz: [0.12, -0.31, -0.52],
      ray_fit: { rays: 7, baseline_m: 0.061, spread_deg: 14.2, residual_m: 0.003 }
    }
  };
}

function v13Bundle(total, phases) {
  return {
    schema_version: 'gsplat_arengine_capture_v1.3',
    num_frames: total,
    max_total_frames: 184,
    mode_config: OVERALL_MODE_CONFIG,
    capture_phases: phases,
    scene_anchors: { estimated: true, method: 'aim_rays' },
    quality_summary: {
      grade: 'A', coverage_ready: true, tracking_ok: true, frames_band_ok: true,
      coverage: {
        cells_hit: 36, layer_masks: [4095, 4095, 4095], sectors_hit: 12, sectors_total: 12,
        layers_hit: 3, layers_total: 3, loop_closed: false, azimuth_deg: 360
      }
    },
    capture_stats: {
      frames: total, frames_enqueued: total, writer_discarded: 0, duration_ms: 95000,
      capture_fps: 1.19, quality_candidates: 137, blur_rejects: 16, light_rejects: 6,
      candidate_sharpness_pass_rate: 0.883, sharpness_pass_rate: 1.0, depth_frames: 0
    }
  };
}

// Drives the real controller from an overall-ready object capture into the detail phase.
function enterDetail(objectFrames = 72) {
  const h = harness();
  h.start('object');
  h.ready();
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    coverage_ready: true, cells_hit: 36, cells_total: 36, frames_enqueued: objectFrames,
    frames: objectFrames, target_frames: 90, max_frames: 120, capture_fps: 2.1,
    distance_m: 0.52, distance_ok: true, distance_min_m: 0.4, distance_max_m: 0.6
  });
  h.page.refreshStatus();
  h.page.tapDetailEntry();
  h.page.tapDetailEntry();
  assert.equal(h.page.isDetailPhase(), true);
  return h;
}

// Loads the real CaptureBundle.ets with only the @kit dependencies stubbed so
// manifestAt can be exercised on v1.2 and v1.3 manifests.
function loadCaptureBundle(manifest) {
  const input = source('utils/CaptureBundle.ets').replace(/^import .+$/gm, '') +
    '\nexport { manifestAt as __manifestAt };\n';
  const out = ts.transpileModule(input, {
    compilerOptions: { target: ts.ScriptTarget.ES2020, module: ts.ModuleKind.CommonJS },
    reportDiagnostics: true,
    fileName: 'capture-bundle.ts'
  });
  assert.equal(out.diagnostics.length, 0);
  const path = '/mock/bundle';
  const files = new Map([[path + '/manifest.json', JSON.stringify(manifest)]]);
  const fileIo = {
    OpenMode: { READ_ONLY: 0, NOFOLLOW: 0 },
    lstatSync(target) {
      if (!files.has(target)) throw new Error('ENOENT ' + target);
      return {
        size: files.get(target).length, mtime: 1,
        isSymbolicLink: () => false, isFile: () => true, isDirectory: () => false
      };
    },
    openSync(target) { return { fd: target }; },
    readSync(fd, block, opts) {
      const data = Buffer.from(files.get(fd), 'utf8');
      const length = Math.min(opts.length, data.length - opts.offset);
      new Uint8Array(block).set(data.subarray(opts.offset, opts.offset + length));
      return length;
    },
    statSync(fd) { return { size: files.get(fd).length, mtime: 1 }; },
    closeSync() {}
  };
  const util = {
    TextDecoder: { create: () => ({ decodeToString: (data) => Buffer.from(data).toString('utf8') }) },
    TextEncoder: class { encodeInto(text) { return new Uint8Array(Buffer.from(text, 'utf8')); } }
  };
  const module = { exports: {} };
  vm.runInNewContext(out.outputText, {
    module, exports: module.exports, util, fileIo, cryptoFramework: {}
  }, { filename: 'capture-bundle.host.js' });
  return { path, manifestAt: module.exports.__manifestAt };
}

test('anchor acknowledgement, sparse coverage and automatic drain include the last samples', () => {
  const h = harness();
  h.start();
  assert(h.page.anchorRequested);
  assert(!h.page.canRequestAnchor());
  h.ready();
  Object.assign(h.status, { anchor_pending: false, anchor_locked: true, anchor_estimated: true,
    frames_enqueued: 2, layer_masks: [1, 0, 1 << 11] });
  h.page.refreshStatus();
  assert(!h.page.canRequestAnchor());
  assert(h.page.anchorIsEstimate());
  assert(h.page.isCovered(2, 11));
  assert(!h.page.isCovered(1, 0));
  assert(!h.page.isCovered(2, 0));
  Object.assign(h.status, { frames: 114, max_frames: 120 });
  h.page.refreshStatus();
  h.samples(2000);
  Object.assign(h.status, { state: 'draining', capturing: false });
  h.page.refreshStatus();
  assert.deepEqual(h.events.slice(-3), ['drain', 'publish', 'commit']);
  const csv = h.files.get(h.status.bundle_path + '/imu.csv');
  assert.equal(csv.split('\n').length, 6);
  assert(csv.startsWith('timestamp_ns,sensor,x,y,z\n'));
  assert(csv.endsWith('2050,gyro,1.000000,-1.000000,2.000000\n'));
  assert.equal(h.fds.size, 0);
  h.finish();
  assert.equal(h.page.phase, 'finished');
  assert(!h.page.reportIssuesOk);
  assert(h.page.reportIssues.some(s => s.includes('3、4、5')));
  assert.equal(h.page.finalImuSamples, 4);
});

test('late callbacks stay in their old session and pause always drains before hide', () => {
  const h = harness();
  h.start();
  const old = h.callbacks.accel;
  const timer = h.timers.get(h.page.imuRetryTimer);
  h.ready();
  h.page.stopCapture();
  h.finish();
  h.start();
  old({ timestamp: 3512, x: 1, y: 2, z: 3 });
  timer();
  assert(h.status.waiting_for_imu);
  h.ready(4000);
  h.page.onPageHide();
  assert.deepEqual(h.events.slice(-4), ['drain', 'publish', 'commit', 'hide']);
  assert.equal(h.page.finalImuSamples, 2);
  h.finish('failed');
  assert.equal(h.page.phase, 'failed');
});

test('one sensor cannot release pre-roll before timeout', () => {
  const h = harness();
  h.start();
  h.callbacks.accel({ timestamp: 5000, x: 0, y: 0, z: 1 });
  const retry = h.timers.get(h.page.imuRetryTimer);
  retry();
  assert(h.status.waiting_for_imu);
  for (let tick = 1; tick < 10; tick++) retry();
  assert.equal(h.events.at(-1), 0);
  assert.equal(h.files.size, 0);
  assert.equal(h.fds.size, 0);
  assert(!h.callbacks.gyro);
  h.page.stopCapture();
  h.finish('finished', 0);
  assert.equal(h.page.phase, 'failed');
});

for (const fault of ['gyro', 'write', 'sync', 'rename']) {
  test(`IMU ${fault} failure discards partial data and records an unavailable sensor`, () => {
    const h = harness();
    if (fault === 'gyro') h.faults.gyro = true;
    h.start();
    if (fault !== 'gyro') h.ready();
    h.faults[fault] = true;
    if (fault === 'write') {
      h.timers.get(h.page.imuRecorder.flushTimer)();
      h.page.refreshStatus();
    }
    h.page.stopCapture();
    assert(h.events.includes(0));
    assert.equal(h.events.at(-1), 'commit');
    assert.equal(h.files.size, 0);
    assert.equal(h.fds.size, 0);
    assert(!h.callbacks.accel && !h.callbacks.gyro);
    h.finish();
    assert.equal(h.page.phase, 'finished');
    assert.equal(h.page.finalImuSamples, 0);
  });
}

test('never accept an aborted, uncommitted, stale or mismatched manifest', () => {
  const h = harness();
  for (const override of [{ status: 'aborted' }, { status: 'recording' }, { session_id: 'old' },
    { num_frames: 9 }, { capture_mode: 'room' }, { error: 'disk full' }]) {
    h.start();
    h.ready();
    h.page.stopCapture();
    h.finish('finished', 8, override);
    assert.equal(h.page.phase, 'failed');
    assert.equal(h.page.reportLines.length, 0);
  }
});

test('bridge fallback still commits and a room depth preference does not leak into free capture', () => {
  const h = harness();
  h.start('room');
  assert.equal(h.status.depth_enabled, true);
  h.ready();
  h.faults.drain = true;
  h.page.stopCapture();
  assert.deepEqual(h.events.slice(-3), ['drain', 'publish', 'commit']);
  h.finish();
  h.start('free');
  assert.equal(h.status.depth_enabled, false);
  h.ready();
  h.page.stopCapture();
  h.finish();
  assert.equal(h.fds.size, 0);
});

test('object depth toggle is sent per capture and depth failures surface with error codes', () => {
  const h = harness();
  h.page.depthEnabled = true;
  h.start('object');
  assert.equal(h.status.depth_enabled, true);
  h.ready();
  Object.assign(h.status, {
    depth_enabled: true, depth_frames: 0, depth_attempts: 3, depth_errors: 3, depth_error_code: 1009200001
  });
  h.page.refreshStatus();
  assert.match(h.page.depthHudText(), /深度接口调用失败/);
  assert.equal(h.page.depthProbeText(), '');
  Object.assign(h.status, {
    depth_supported: true, depth_probe_available: true, depth_probe_status: 0, depth_probe_wh: [256, 256]
  });
  h.page.refreshStatus();
  assert.match(h.page.depthProbeText(), /256×256/);
  Object.assign(h.status, { depth_probe_available: false, depth_probe_status: 1009200001, depth_probe_wh: [] });
  h.page.refreshStatus();
  assert.match(h.page.depthProbeText(), /1009200001/);
  Object.assign(h.status, { depth_frames: 5, depth_attempts: 5, depth_errors: 0, depth_error_code: 0 });
  h.page.refreshStatus();
  assert.equal(h.page.depthHudText(), '深度帧 5');
  h.page.stopCapture();
  h.finish('finished', 8, {
    depth_spec: {
      enabled: true, supported: true, present: false, width: 0, height: 0,
      attempts: 3, errors: 3, error_code: 1009200001
    }
  });
  assert.equal(h.page.phase, 'finished');
  assert(h.page.reportLines.includes('深度帧：0 帧 · 失败 3/3（错误码 1009200001）'));
  assert(h.page.reportIssues.some(line => line.includes('尝试 3 次，失败 3 次，错误码 1009200001')));
  assert(h.page.reportIssues.some(line => line.includes('1009200001 为 AR Engine 深度接口调用失败')));
});

test('late AR startup updates permission, preview and tracking gates on the first screen', () => {
  // The host harness strips decorators. Verify the actual page declares the
  // dependency needed to refresh the initially disabled ArkUI button.
  assert.match(source('pages/Index.ets'), /@State\s+(?:private\s+)?arStarted\s*:/);
  const { page } = harness();
  page.arStarted = false;
  assert.equal(page.canStart(), false);
  page.arStarted = true;
  assert.equal(page.canStart(), false);
  page.hud.session_ready = true;
  assert.equal(page.canStart(), true);
  assert.match(page.headerStatus(), /已就绪/);
  page.tracking = 1;
  assert.equal(page.canStart(), false);
  assert.match(page.headerStatus(), /暂停/);
});

test('report uses the candidate denominator observed on device, independently of saved image quality', () => {
  const h = harness();
  h.start();
  h.ready();
  h.page.stopCapture();
  h.finish('finished', 18, { capture_stats: {
    duration_ms: 75074, frames: 18, frames_enqueued: 18, writer_discarded: 0, capture_fps: 0.259,
    quality_candidates: 30, blur_rejects: 12, light_rejects: 0,
    candidate_sharpness_pass_rate: 0.6, sharpness_pass_rate: 1, depth_frames: 0
  } });
  assert.equal(h.page.phase, 'finished');
  assert(h.page.reportLines.includes('候选清晰率 60%（18/30）'));
  assert(h.page.reportIssues.some(line => line.includes('模糊拒收较多')));
});

// Opt-in controller replay of a completed on-device capture. Only reads the manifest.
if (process.env.CAPTURE_MANIFEST) {
  test('display the actual capture counts and candidate sharpness in the report', () => {
    const m = JSON.parse(fs.readFileSync(process.env.CAPTURE_MANIFEST, 'utf8'));
    const h = harness();
    h.start(m.capture_mode);
    h.ready();
    h.page.stopCapture();
    h.status.bundle_path = h.page.savePath = '/mock/' + m.session_id;
    h.finish('finished', m.num_frames, m);
    assert.equal(h.page.phase, 'finished');
    const stats = m.capture_stats;
    const total = stats.quality_candidates;
    assert(total > 0);
    const clear = total - stats.blur_rejects;
    const expected = `候选清晰率 ${Math.round(clear * 100 / total)}%（${clear}/${total}）`;
    assert(h.page.reportLines.includes(expected));
    assert(h.page.reportLines.some(line => line.startsWith(`帧数：${m.num_frames} 帧`)));
    console.log(expected);
  });
}

test('centre estimation prompts for lateral movement, and a preset distance requires a tap', () => {
  const h = harness();
  h.start();
  h.ready();
  h.status.anchor_baseline_m = 0.06;
  h.page.refreshStatus();
  assert.equal(h.status.manualRequest, false);
  assert.match(h.page.hintText(), /侧移.*已移 6 cm/);
  Object.assign(h.status, { anchor_pending: false, anchor_locked: false, last_error: 'timeout' });
  h.page.refreshStatus();
  assert(h.page.canRequestAnchor());
  h.page.tryLockAnchor(true);
  assert.equal(h.status.manualRequest, true);
  Object.assign(h.status, { anchor_pending: false, anchor_locked: true, frames_enqueued: 1,
    anchor_method: 'manual_45cm', elevation_deg: 12.2, last_error: '' });
  h.page.refreshStatus();
  assert.match(h.page.anchorLockText(), /12°/);
  assert(!h.page.canRequestAnchor());
});

test('tracking interruption retains the partial frame count without reporting a complete capture', () => {
  const h = harness();
  h.start();
  h.ready();
  Object.assign(h.status, { state: 'draining', tracking_interrupted: true, frames: 56, capturing: false });
  h.page.refreshStatus();
  Object.assign(h.status, { state: 'failed', last_error: '跟踪中断' });
  h.page.refreshStatus();
  assert.equal(h.page.phase, 'failed');
  assert.match(h.page.statusText, /已写入 56 帧，本段未完成/);
});

test('detail entry is object-only, gated on overall coverage and anchor, and needs two taps', () => {
  const h = harness();
  h.start('object');
  h.ready();
  // Native beginDetailPhase also requires trackingState == TRACKING (0). Either the
  // update-loop tracking state or the polled status field being non-zero blocks entry.
  Object.assign(h.status, { tracking_state: 1 });
  h.page.refreshStatus();
  assert.equal(h.page.detailEntryVisible(), true);
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.match(h.page.detailEntryBlockReason(), /跟踪尚未就绪/);
  assert.match(h.page.detailEntryHelpText(), /暂不可进入细节补拍：AR 跟踪尚未就绪/);
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, false);
  assert(!h.events.includes('detail-begin'));
  Object.assign(h.status, { tracking_state: 0 });
  h.page.tracking = 2;
  h.page.refreshStatus();
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.match(h.page.detailEntryBlockReason(), /跟踪尚未就绪/);
  h.page.tracking = 0;
  h.page.refreshStatus();

  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    coverage_ready: false, cells_hit: 20, cells_total: 36, frames_enqueued: 20, frames: 20, max_frames: 120
  });
  h.page.refreshStatus();
  assert.equal(h.page.detailEntryVisible(), true);
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.match(h.page.detailEntryBlockReason(), /覆盖未达标/);
  assert.match(h.page.detailEntryHelpText(), /暂不可进入细节补拍/);
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, false);
  assert(!h.events.includes('detail-begin'));

  Object.assign(h.status, { coverage_ready: true, anchor_pending: true });
  h.page.refreshStatus();
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.match(h.page.detailEntryBlockReason(), /正在定位/);

  Object.assign(h.status, { anchor_pending: false, anchor_locked: false });
  h.page.refreshStatus();
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.match(h.page.detailEntryBlockReason(), /尚未锁定/);

  Object.assign(h.status, { anchor_locked: true, coverage_ready: true });
  h.page.refreshStatus();
  assert.equal(h.page.detailEntryEnabled(), true);
  assert.equal(h.page.detailEntryButtonText(), '细节补拍');
  assert.match(h.page.detailEntryHelpText(), /120 帧自动结束前/);
  assert.match(h.page.detailEntryHelpText(), /距离以细节距离带提示为准/);
  assert(!h.page.detailEntryHelpText().includes('0.20–0.40'));

  // First tap only arms the confirmation; the warning names the irreversible transition.
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, true);
  assert.equal(h.page.detailEntryButtonText(), '确认进入细节阶段');
  assert.match(h.page.detailEntryHelpText(), /进入后停止整体接收、不能返回；结束时统一收尾/);
  assert.equal(h.page.isDetailPhase(), false);
  assert.equal(h.status.phase, 'overall');
  assert(!h.events.includes('detail-begin'));

  // Second tap enters detail; native starts the detail anchor automatically.
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, false);
  assert.equal(h.page.isDetailPhase(), true);
  assert.equal(h.status.phase, 'detail');
  assert.equal(h.status.detail_started, true);
  assert.equal(h.events.filter(entry => entry === 'detail-begin').length, 1);
  assert.equal(h.page.detailEntryVisible(), false);
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.equal(h.page.canRequestAnchor(), false);
  assert.equal(h.page.hud.anchor_pending, true);
  assert(!h.page.canRetryDetailAnchor());
  assert.match(h.page.statusText, /对准.*缓慢侧移/);
  assert.match(h.page.hintText(), /对准细节位置，缓慢侧移约 5–8 cm/);
  assert(!h.page.hintText().includes('15 cm'));
  assert.equal(h.page.anchorLockText(), '细节定位中');

  // Other modes never expose the detail entry.
  const portrait = harness();
  portrait.page.privacyAgreed = true;
  portrait.start('portrait');
  portrait.ready();
  Object.assign(portrait.status, {
    anchor_pending: false, anchor_locked: true, coverage_ready: true, cells_hit: 24, cells_total: 24
  });
  portrait.page.refreshStatus();
  assert.equal(portrait.page.detailEntryVisible(), false);
  assert.equal(portrait.page.detailEntryEnabled(), false);
  portrait.page.tapDetailEntry();
  assert.equal(portrait.page.detailConfirming, false);
  assert(!portrait.events.includes('detail-begin'));
});

test('detail phase HUD switches to detail counters and retries the detail anchor after timeout', () => {
  const h = harness();
  h.start('object');
  h.ready();
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    coverage_ready: true, cells_hit: 36, cells_total: 36, frames_enqueued: 72, frames: 72,
    target_frames: 90, max_frames: 120, capture_fps: 2.1,
    distance_m: 0.52, distance_ok: true, distance_min_m: 0.4, distance_max_m: 0.6
  });
  h.page.refreshStatus();
  h.page.tapDetailEntry();
  h.page.tapDetailEntry();
  assert.equal(h.page.isDetailPhase(), true);

  // Entering detail makes native start the detail anchor; no extra lockDetailAnchor call yet.
  assert.equal(h.page.hud.anchor_pending, true);
  assert(!h.events.includes('detail-locate'));
  assert.match(h.page.statusText, /对准.*缓慢侧移/);
  assert.match(h.page.hintText(), /对准细节位置/);
  assert.equal(h.page.anchorLockText(), '细节定位中');
  assert.equal(h.page.canRetryDetailAnchor(), false);
  assert.equal(h.page.canRequestAnchor(), false);

  // Anchor fitting times out: the retry entry and reason appear.
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: false, anchor_estimated: false, anchor_baseline_m: 0.04,
    last_error: 'detail anchor timeout'
  });
  h.page.refreshStatus();
  assert.equal(h.page.lastError, 'detail anchor timeout');
  assert.equal(h.page.canRetryDetailAnchor(), true);
  assert.match(h.page.statusText, /细节锚点未锁定：请点击“重新定位细节”/);
  assert.match(h.page.hintText(), /细节锚点未锁定/);
  assert.match(h.page.detailStagePrompt(), /重新定位细节/);
  assert.equal(h.page.anchorLockText(), '细节未定位');

  h.page.tryLockDetailAnchor();
  assert.equal(h.events.filter(entry => entry === 'detail-locate').length, 1);
  assert.equal(h.status.anchor_pending, true);
  assert.equal(h.status.detailAnchorRequests, 1);
  assert.equal(h.page.canRetryDetailAnchor(), false);
  h.page.tryLockDetailAnchor();
  assert.equal(h.status.detailAnchorRequests, 1);
  h.page.refreshStatus();
  assert.equal(h.page.detailAnchorRequested, true);
  assert.match(h.page.statusText, /对准.*缓慢侧移/);

  // Native locks aim_rays detail anchors with anchor_estimated=true. Before the detail
  // coverage is ready the HUD shows estimated coverage and the live (calibratable) band.
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    anchor_baseline_m: 0.061, distance_m: 0.3, distance_ok: true, distance_min_m: 0.22, distance_max_m: 0.38,
    detail_frames: 5, detail_frames_enqueued: 5, detail_cells_hit: 2, detail_cells_total: 16,
    detail_layer_masks: [3, 0], detail_sectors_hit: 2, detail_sectors_total: 8,
    detail_layers_hit: 1, detail_layers_total: 2, detail_completion_ratio: 0.125,
    detail_coverage_ready: false, overall_frames: 72, frames: 77, hint: '', last_error: ''
  });
  h.page.refreshStatus();
  assert.equal(h.page.anchorLockText(), '细节估算');
  assert.equal(h.page.detailCoverageLabel(), '估算细节覆盖，仅供引导');
  assert.match(h.page.statusText, /靠近目标 0\.22–0\.38 m/);
  assert.match(h.page.hintText(), /保持 0\.22–0\.38 m/);
  assert.equal(h.page.distanceCaption(), '细节距离');
  assert.equal(h.page.distanceBandCaption(), '细节带 0.22–0.38 m');
  assert.match(h.page.distanceText(), /约 0\.30 m/);

  // Committed detail frames rebuild the detail HUD from the status fields.
  Object.assign(h.status, {
    anchor_baseline_m: 0.061, distance_m: 0.31, distance_ok: true, distance_min_m: 0.2, distance_max_m: 0.4,
    detail_frames: 41, detail_frames_enqueued: 43, detail_cells_hit: 16, detail_cells_total: 16,
    detail_layer_masks: [255, 255], detail_sectors_hit: 8, detail_sectors_total: 8,
    detail_layers_hit: 2, detail_layers_total: 2, detail_completion_ratio: 0.91,
    detail_coverage_ready: true, overall_frames: 72, frames: 113, hint: '', last_error: ''
  });
  h.page.refreshStatus();
  assert.equal(h.page.detailAnchorRequested, false);
  assert.equal(h.page.canRetryDetailAnchor(), false);
  assert.equal(h.page.anchorLockText(), '细节估算');
  assert.match(h.page.statusText, /覆盖已达标/);
  assert.equal(h.page.detailCompletionPercent(), 91);
  assert.equal(h.page.detailCoverageText(), '视角格 16/16 · 扇区 8/8 · 层 2/2');
  assert.equal(h.page.detailCoverageLabel(), '细节覆盖已达标');
  assert.equal(h.page.isDetailCovered(0, 0), true);
  assert.equal(h.page.isDetailCovered(1, 7), true);
  assert.equal(h.page.isDetailCovered(0, 8), false);
  assert.equal(h.page.distanceCaption(), '细节距离');
  assert.equal(h.page.distanceBandCaption(), '细节带 0.20–0.40 m');
  assert.match(h.page.distanceText(), /0\.31 m/);
  assert.match(h.page.detailStagePrompt(), /覆盖已达标/);
  assert.match(h.page.hintText(), /保持 0\.20–0\.40 m/);
  assert.equal(h.page.detailCompletionPercent(), 91);
  assert.equal(h.page.detailCoverageText(), '视角格 16/16 · 扇区 8/8 · 层 2/2');
  assert.equal(h.page.detailCoverageLabel(), '细节覆盖已达标');

  // Manual finish from detail still saves one bundle and opens the v1.3 report.
  h.page.stopCapture();
  assert.equal(h.page.phase, 'saving');
  assert.deepEqual(h.events.slice(-3), ['drain', 'publish', 'commit']);
  h.finish('finished', 113, v13Bundle(113, [overallPhase(72, true), detailPhase(41, { ready: true })]));
  assert.equal(h.page.phase, 'finished');
  assert.equal(h.page.reportIssuesOk, true);
  assert(h.page.reportLines.includes('整包帧数：113 帧（整体 72 · 细节 41）'));
  assert(h.page.reportLines.includes('采集进度：整体 100% · 细节 100%'));
  assert(h.page.reportLines.includes('阶段 细节：41 帧（下限 20 · 目标 45 · 上限 64） · 已达标'));
});

test('detail anchor hint asks for 5–8 cm and advances at the 5 cm baseline threshold', () => {
  const h = enterDetail();
  for (const [baselineM, expectedCm] of [[0.04, 4], [0.049, 4], [0.05, 5], [0.06, 6]]) {
    Object.assign(h.status, {
      anchor_pending: true, anchor_locked: false, anchor_estimated: false, anchor_baseline_m: baselineM
    });
    h.page.refreshStatus();
    const hint = h.page.hintText();
    assert(!hint.includes('15 cm'));
    assert(!hint.includes('10 cm'));
    if (baselineM < 0.05) {
      assert.equal(hint, `对准细节位置，缓慢侧移约 5–8 cm · 已移 ${expectedCm} cm`);
    } else {
      assert.equal(hint, '保持准星对准细节位置，继续缓慢侧移');
    }
  }
  // Even just below the threshold, rounding must not claim 5 cm while still asking to move.
  Object.assign(h.status, { anchor_baseline_m: 0.0499 });
  h.page.refreshStatus();
  assert.equal(h.page.hintText(), '对准细节位置，缓慢侧移约 5–8 cm · 已移 4 cm');
  assert.match(h.page.statusText, /正在定位细节锚点/);
});

test('detail anchor retry is only offered before any detail frame is enqueued and surfaces native refusal', () => {
  const h = enterDetail();
  // Anchor locked and detail frames already committed/enqueued: retry unavailable, direct call is a no-op.
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    anchor_baseline_m: 0.061, detail_frames: 4, detail_frames_enqueued: 5, detail_cells_hit: 2,
    detail_cells_total: 16, detail_layer_masks: [3, 0], detail_sectors_hit: 2, detail_sectors_total: 8,
    detail_layers_hit: 1, detail_layers_total: 2, detail_completion_ratio: 0.125,
    detail_coverage_ready: false, overall_frames: 72, frames: 76, hint: '', last_error: ''
  });
  h.page.refreshStatus();
  assert.equal(h.page.canRetryDetailAnchor(), false);
  h.page.tryLockDetailAnchor();
  assert(!h.events.includes('detail-locate'));
  assert.equal(h.status.anchor_locked, true);

  // Boundary: even before anchor_locked is reported, an enqueued detail frame suppresses
  // the retry (native LockDetailAnchor checks phaseFramesEnqueued_[1] > 0 as well).
  Object.assign(h.status, { anchor_locked: false, detail_frames: 0, detail_frames_enqueued: 2 });
  h.page.refreshStatus();
  assert.equal(h.page.canRetryDetailAnchor(), false);
  h.page.tryLockDetailAnchor();
  assert(!h.events.includes('detail-locate'));
  assert.equal(h.status.anchor_pending, false);

  // Timeout state: retry offered. Native refusal is surfaced through last_error and does
  // not leave the request flag set.
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: false, anchor_estimated: false, anchor_method: 'none',
    anchor_baseline_m: 0.02, detail_frames: 0, detail_frames_enqueued: 0, last_error: ''
  });
  h.page.refreshStatus();
  assert.equal(h.page.canRetryDetailAnchor(), true);
  assert.match(h.page.hintText(), /细节锚点未锁定/);
  h.faults.detailAnchor = '细节锚点已锁定，不能重新定位';
  h.page.tryLockDetailAnchor();
  assert.equal(h.status.detailAnchorRequests, 1);
  assert.equal(h.page.detailAnchorRequested, false);
  assert.equal(h.page.lastError, '细节锚点已锁定，不能重新定位');
  assert.equal(h.page.canRetryDetailAnchor(), true);

  // Accepted retry marks the request pending until a poll observes it settle.
  h.faults.detailAnchor = '';
  h.page.tryLockDetailAnchor();
  assert.equal(h.status.detailAnchorRequests, 2);
  assert.equal(h.status.anchor_pending, true);
  assert.equal(h.page.detailAnchorRequested, true);
  assert.equal(h.page.canRetryDetailAnchor(), false);
  assert.equal(h.page.lastError, '');
  assert.match(h.page.hintText(), /对准细节位置，缓慢侧移约 5–8 cm · 已移 2 cm/);

  // Timeout clears the pending flag and restores the retry action.
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: false, anchor_estimated: false, anchor_method: 'none',
    last_error: '细节锚点定位未完成，请对准细节后点击重新定位'
  });
  h.page.refreshStatus();
  assert.equal(h.page.detailAnchorRequested, false);
  assert.equal(h.page.canRetryDetailAnchor(), true);
  assert.equal(h.page.lastError, '细节锚点定位未完成，请对准细节后点击重新定位');
});

test('detail frame limit auto-drain finishes one bundle and reports both phases', () => {
  const h = enterDetail();
  // Native drains by itself when the 64-frame detail limit is reached.
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    anchor_baseline_m: 0.061, detail_frames: 64, detail_frames_enqueued: 64, detail_cells_hit: 16,
    detail_cells_total: 16, detail_layer_masks: [255, 255], detail_sectors_hit: 8,
    detail_sectors_total: 8, detail_layers_hit: 2, detail_layers_total: 2,
    detail_completion_ratio: 1, detail_coverage_ready: true, overall_frames: 72, frames: 136,
    frames_enqueued: 136, state: 'draining', capturing: false, waiting_for_imu: false,
    distance_m: 0.3, distance_ok: true, distance_min_m: 0.2, distance_max_m: 0.4,
    hint: '正在保存采集数据…'
  });
  h.page.refreshStatus();
  assert.equal(h.page.phase, 'saving');
  assert.deepEqual(h.events.slice(-3), ['drain', 'publish', 'commit']);
  h.finish('finished', 136, v13Bundle(136, [overallPhase(72, true), detailPhase(64, { ready: true })]));
  assert.equal(h.page.phase, 'finished');
  assert.equal(h.page.reportIssuesOk, true);
  assert(h.page.reportLines.includes('整包帧数：136 帧（整体 72 · 细节 64）'));
  assert(h.page.reportLines.includes('采集进度：整体 100% · 细节 100%'));
  assert(h.page.reportLines.includes('阶段 整体：72 帧（目标 90，上限 120） · 已达标'));
  assert(h.page.reportLines.includes('阶段 细节：64 帧（下限 20 · 目标 45 · 上限 64） · 已达标'));
});

test('tracking loss in the detail phase aborts the whole bundle and surfaces the interruption', () => {
  const h = enterDetail();
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, anchor_estimated: true, anchor_method: 'aim_rays',
    detail_frames: 30, detail_frames_enqueued: 30, detail_cells_hit: 10, detail_cells_total: 16,
    detail_layer_masks: [31, 3], detail_sectors_hit: 5, detail_sectors_total: 8,
    detail_layers_hit: 2, detail_layers_total: 2, detail_completion_ratio: 0.625,
    detail_coverage_ready: false, overall_frames: 72, frames: 102, frames_enqueued: 102,
    distance_m: 0.3, distance_ok: true, distance_min_m: 0.2, distance_max_m: 0.4, hint: '', last_error: ''
  });
  h.page.refreshStatus();
  assert.equal(h.page.isDetailPhase(), true);
  // Tracking is lost after frames were enqueued: native drains, then the commit fails as interrupted.
  Object.assign(h.status, {
    state: 'draining', capturing: false, waiting_for_imu: false, tracking_state: 1,
    tracking_interrupted: true, frames: 102, last_error: '移动过快导致失跟，请慢速重新采集'
  });
  h.page.refreshStatus();
  assert.equal(h.page.phase, 'saving');
  assert.equal(h.page.detailAnchorRequested, false);
  Object.assign(h.status, { state: 'failed' });
  h.page.refreshStatus();
  assert.equal(h.page.phase, 'failed');
  assert.match(h.page.statusText, /采集中断，已写入 102 帧，本段未完成/);
  assert.equal(h.page.reportLines.length, 0);
  assert.equal(h.page.reportPath, '');
  assert.equal(h.page.saveManifestError, '移动过快导致失跟，请慢速重新采集');
  assert.equal(h.page.canOpenUploads(), true);
});

test('beginDetailPhase failure surfaces last_error and needs a fresh two-tap confirmation', () => {
  const h = harness();
  h.start('object');
  h.ready();
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, coverage_ready: true,
    cells_hit: 36, cells_total: 36, frames_enqueued: 72, frames: 72
  });
  h.page.refreshStatus();
  h.faults.beginDetail = '整体锚点请求挂起，无法进入细节';
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, true);
  h.page.tapDetailEntry();
  assert.equal(h.page.phase, 'capturing');
  assert.equal(h.page.isDetailPhase(), false);
  assert.equal(h.page.detailConfirming, false);
  assert.equal(h.page.lastError, '整体锚点请求挂起，无法进入细节');
  assert.equal(h.events.filter(entry => entry === 'detail-begin').length, 1);
  assert.match(h.page.detailEntryHelpText(), /暂不可进入细节补拍|靠近目标/);

  // Native can still reject the armed confirmation (e.g. tracking dropped between the
  // last status poll and the second tap); its last_error is surfaced and the user must
  // arm the confirmation again.
  h.faults.beginDetail = '当前不在采集中，无法进入细节补拍';
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, true);
  h.page.tapDetailEntry();
  assert.equal(h.page.phase, 'capturing');
  assert.equal(h.page.isDetailPhase(), false);
  assert.equal(h.page.detailConfirming, false);
  assert.equal(h.page.lastError, '当前不在采集中，无法进入细节补拍');
  assert(h.events.includes('toast:当前不在采集中，无法进入细节补拍'));

  h.faults.beginDetail = '';
  h.page.tapDetailEntry();
  assert.equal(h.page.detailConfirming, true);
  assert.equal(h.status.phase, 'overall');
  assert(!h.events.includes('detail-locate'));
  h.page.tapDetailEntry();
  assert.equal(h.page.isDetailPhase(), true);
  assert.equal(h.page.detailConfirming, false);
  assert.equal(h.page.lastError, '');
  assert.equal(h.page.hud.anchor_pending, true);
});

test('v1.3 report shows both phases, detail coverage, anchors, distance bands and detail sharpness', () => {
  const h = harness();
  h.start('object');
  h.ready();
  Object.assign(h.status, {
    phase: 'detail', detail_started: true, anchor_pending: false, anchor_locked: true,
    anchor_estimated: true, coverage_ready: true, overall_frames: 72, detail_frames: 41,
    detail_coverage_ready: true, detail_cells_hit: 16, detail_cells_total: 16,
    detail_sectors_hit: 8, detail_sectors_total: 8, detail_layers_hit: 2, detail_layers_total: 2,
    detail_layer_masks: [255, 255], detail_min_frames: 20, detail_target_frames: 45,
    detail_max_frames: 64, detail_completion_ratio: 0.91, max_total_frames: 184,
    detail_frames_enqueued: 41, capture_fps: 1.19
  });
  h.page.refreshStatus();
  assert.equal(h.page.isDetailPhase(), true);
  const phases = [overallPhase(72, true), detailPhase(41, { ready: true })];
  // Detail frame limit reached: native finishes on its own while the page is still capturing.
  h.finish('finished', 113, v13Bundle(113, phases));
  assert.equal(h.page.phase, 'finished');
  assert.equal(h.page.reportGrade, 'A');
  assert.equal(h.page.reportIssuesOk, true);
  const lines = h.page.reportLines;
  assert(lines.includes('整包帧数：113 帧（整体 72 · 细节 41）'));
  assert(!lines.some(line => line.startsWith('帧数：')));
  assert(lines.includes('采集进度：整体 100% · 细节 100%'));
  assert(lines.includes('候选清晰率 88%（121/137）'));
  assert(lines.includes('距离带：0.40–0.60 m'));
  assert(lines.includes('阶段 整体：72 帧（目标 90，上限 120） · 已达标'));
  assert(lines.includes('阶段 细节：41 帧（下限 20 · 目标 45 · 上限 64） · 已达标'));
  assert(lines.includes('细节覆盖：视角格 16/16 · 扇区 8/8 · 层 2/2 · 细节 ready 已满足'));
  assert(lines.includes('锚点方法：整体 侧移瞄准拟合（aim_rays） · 细节 侧移瞄准拟合（aim_rays）'));
  assert(lines.includes('阶段距离带：整体 0.40–0.60 m · 细节 0.20–0.40 m'));
  assert(lines.includes('细节候选清晰率 82%（45/55）'));
  assert(lines.includes('细节锚点拟合：7 条射线 · 基线 0.061 m · 夹角 14.2° · 残差 0.003 m'));
  assert.equal(h.page.reportIssues.length, 1);
  assert.match(h.page.reportIssues[0], /本次采集检查通过/);
});

test('v1.3 report raises detail issues for zero frames, short frames and incomplete coverage', () => {
  // Entered detail but saved no detail frames.
  const empty = harness();
  empty.start('object');
  empty.ready();
  Object.assign(empty.status, {
    phase: 'detail', detail_started: true, overall_frames: 72, detail_frames: 0
  });
  empty.page.refreshStatus();
  empty.page.stopCapture();
  empty.finish('finished', 72, v13Bundle(72, [overallPhase(72, true), detailPhase(0, { ready: false })]));
  assert.equal(empty.page.phase, 'finished');
  assert.equal(empty.page.reportGrade, 'A');
  assert.equal(empty.page.reportIssuesOk, false);
  assert(empty.page.reportLines.includes('整包帧数：72 帧（整体 72 · 细节 0）'));
  assert(empty.page.reportLines.includes('采集进度：整体 100% · 细节 0%'));
  assert(empty.page.reportLines.includes('阶段 整体：72 帧（目标 90，上限 120） · 已达标'));
  assert(empty.page.reportLines.includes('阶段 细节：0 帧（下限 20 · 目标 45 · 上限 64） · 未达标'));
  assert(empty.page.reportLines.includes('细节覆盖：视角格 0/16 · 扇区 0/8 · 层 0/2 · 细节 ready 未满足'));
  assert(empty.page.reportLines.includes('细节候选清晰率：无候选'));
  assert(empty.page.reportIssues.some(line => line.includes('细节阶段为 0 帧')));

  // Too few frames and missing detail cells.
  const short = harness();
  short.start('object');
  short.ready();
  Object.assign(short.status, {
    phase: 'detail', detail_started: true, overall_frames: 72, detail_frames: 12
  });
  short.page.refreshStatus();
  short.page.stopCapture();
  const partial = {
    cells_hit: 5, layer_masks: [3, 1], azimuth_deg: 120, sectors_hit: 4, sectors_total: 8,
    layers_hit: 2, layers_total: 2, loop_closed: false
  };
  short.finish('finished', 84, v13Bundle(84, [
    overallPhase(72, true), detailPhase(12, { ready: false, coverage: partial })
  ]));
  assert.equal(short.page.phase, 'finished');
  assert.equal(short.page.reportIssuesOk, false);
  assert(short.page.reportLines.includes('整包帧数：84 帧（整体 72 · 细节 12）'));
  assert(short.page.reportLines.includes('采集进度：整体 100% · 细节 31%'));
  assert(short.page.reportLines.includes('阶段 细节：12 帧（下限 20 · 目标 45 · 上限 64） · 未达标'));
  assert(short.page.reportLines.includes('细节覆盖：视角格 5/16 · 扇区 4/8 · 层 2/2 · 细节 ready 未满足'));
  assert(short.page.reportIssues.some(line => line.includes('细节帧数不足（12/20 帧）')));
  assert(short.page.reportIssues.some(line => line.includes('细节覆盖未达标（视角格 5/16，扇区 4/8，层 2/2）')));

  // Full coverage but fewer than min_frames_for_report: not ready, only the frame-count
  // issue fires (18 committed frames can cover 16 cells; native writes ready=false).
  const notReady = harness();
  notReady.start('object');
  notReady.ready();
  Object.assign(notReady.status, {
    phase: 'detail', detail_started: true, overall_frames: 72, detail_frames: 18
  });
  notReady.page.refreshStatus();
  notReady.page.stopCapture();
  notReady.finish('finished', 90, v13Bundle(90, [
    overallPhase(72, true), detailPhase(18, { ready: false })
  ]));
  assert.equal(notReady.page.phase, 'finished');
  assert.equal(notReady.page.reportIssuesOk, false);
  assert(notReady.page.reportLines.includes('整包帧数：90 帧（整体 72 · 细节 18）'));
  assert(notReady.page.reportLines.includes('采集进度：整体 100% · 细节 90%'));
  assert(notReady.page.reportLines.includes('阶段 细节：18 帧（下限 20 · 目标 45 · 上限 64） · 未达标'));
  assert(notReady.page.reportLines.includes('细节覆盖：视角格 16/16 · 扇区 8/8 · 层 2/2 · 细节 ready 未满足'));
  assert(notReady.page.reportIssues.some(line => line.includes('细节帧数不足（18/20 帧）')));
  assert(!notReady.page.reportIssues.some(line => line.includes('细节覆盖未达标')));

  // Existing v1.2 reports keep their text and gain no phase lines.
  const legacy = harness();
  legacy.start('object');
  legacy.ready();
  legacy.page.stopCapture();
  legacy.finish('finished', 72, {
    num_frames: 72,
    quality_summary: {
      grade: 'A', coverage_ready: true, tracking_ok: true, frames_band_ok: true,
      coverage: {
        cells_hit: 36, layer_masks: [4095, 4095, 4095], sectors_hit: 12, sectors_total: 12,
        layers_hit: 3, layers_total: 3, loop_closed: false
      }
    },
    mode_config: OVERALL_MODE_CONFIG,
    capture_stats: {
      frames: 72, frames_enqueued: 72, writer_discarded: 0, duration_ms: 40000,
      capture_fps: 1.8, quality_candidates: 72, blur_rejects: 0, light_rejects: 0,
      candidate_sharpness_pass_rate: 1.0, sharpness_pass_rate: 1.0, depth_frames: 0
    }
  }, { completion_ratio: 0.5 });
  assert.equal(legacy.page.phase, 'finished');
  assert.equal(legacy.page.reportIssuesOk, true);
  assert(legacy.page.reportLines.includes('帧数：72 帧（目标 90，上限 120）'));
  assert(legacy.page.reportLines.includes('采集进度 50%'));
  assert(!legacy.page.reportLines.some(line => line.includes('整包帧数') || line.includes('采集进度：')));
  assert(!legacy.page.reportLines.some(line => line.startsWith('阶段 ')));
  assert(!legacy.page.reportLines.some(line => line.includes('细节')));
  assert(legacy.page.reportLines.includes('距离带：0.40–0.60 m'));
});

test('CaptureBundle accepts v1.2 and v1.3 manifests with single_source_v2 and rejects other schemas', () => {
  const v12 = {
    schema_version: 'gsplat_arengine_capture_v1.2', capture_profile: 'single_source_v2',
    status: 'completed', error: null, num_frames: 72
  };
  const v13 = {
    schema_version: 'gsplat_arengine_capture_v1.3', capture_profile: 'single_source_v2',
    status: 'completed', error: null, num_frames: 113, max_total_frames: 184,
    capture_phases: [overallPhase(72, true), detailPhase(41, { ready: true })]
  };

  const old = loadCaptureBundle(v12);
  assert.equal(old.manifestAt(old.path).schema_version, 'gsplat_arengine_capture_v1.2');

  const current = loadCaptureBundle(v13);
  const parsed = current.manifestAt(current.path);
  assert.equal(parsed.schema_version, 'gsplat_arengine_capture_v1.3');
  assert.equal(parsed.capture_profile, 'single_source_v2');
  assert.equal(parsed.capture_phases.length, 2);
  assert.equal(parsed.capture_phases[1].phase, 'detail');

  // Aborted v1.3 bundles still open for diagnostic upload.
  const aborted = loadCaptureBundle({ ...v13, status: 'aborted', error: 'tracking lost' });
  assert.equal(aborted.manifestAt(aborted.path).status, 'aborted');

  for (const bad of [
    { ...v13, schema_version: 'gsplat_arengine_capture_v1.4' },
    { ...v13, schema_version: 'gsplat_arengine_capture_v1.1' },
    { ...v13, capture_profile: 'legacy' },
    { ...v13, status: 'recording' }
  ]) {
    const loaded = loadCaptureBundle(bad);
    assert.throws(() => loaded.manifestAt(loaded.path), /不支持的采集包版本|采集包尚未结束/);
  }
});

test('older native status without detail fields normalizes safely and keeps overall HUD behavior', () => {
  const h = harness();
  h.start('object');
  h.ready();
  const detailKeys = [
    'phase', 'detail_started', 'overall_frames', 'detail_frames', 'detail_frames_enqueued',
    'detail_min_frames', 'detail_target_frames', 'detail_max_frames', 'detail_cells_hit',
    'detail_cells_total', 'detail_layer_masks', 'detail_sectors_hit', 'detail_sectors_total',
    'detail_layers_hit', 'detail_layers_total', 'detail_completion_ratio',
    'detail_coverage_ready', 'max_total_frames'
  ];
  for (const key of detailKeys) delete h.status[key];
  Object.assign(h.status, {
    anchor_pending: false, anchor_locked: true, coverage_ready: false,
    cells_hit: 12, cells_total: 36, frames_enqueued: 20, frames: 20, max_frames: 120,
    target_frames: 90, completion_ratio: 0.5, layer_masks: [1, 0, 0], layers_total: 3
  });
  h.page.refreshStatus();
  assert.equal(h.page.hud.phase, 'overall');
  assert.equal(h.page.hud.detail_started, false);
  assert.equal(h.page.hud.overall_frames, 20);
  assert.equal(h.page.hud.detail_frames, 0);
  assert.equal(h.page.hud.detail_min_frames, 20);
  assert.equal(h.page.hud.detail_target_frames, 45);
  assert.equal(h.page.hud.detail_max_frames, 64);
  assert.equal(h.page.hud.detail_cells_total, 16);
  assert.equal(h.page.hud.detail_sectors_total, 8);
  assert.equal(h.page.hud.detail_layers_total, 2);
  assert.deepEqual(Array.from(h.page.hud.detail_layer_masks), [0, 0]);
  assert.equal(h.page.hud.detail_coverage_ready, false);
  assert.equal(h.page.hud.max_total_frames, 120);
  assert.equal(h.page.isDetailPhase(), false);
  assert.equal(h.page.detailEntryVisible(), true);
  assert.equal(h.page.detailEntryEnabled(), false);
  assert.equal(h.page.detailEntryBlockReason().includes('覆盖未达标'), true);
  assert.equal(h.page.completionPercent(), 50);
  assert.equal(h.page.coverageLabel(), '请补足视角');
  assert.equal(h.page.isCovered(0, 0), true);
  assert.equal(h.page.isCovered(1, 0), false);
  assert.equal(h.page.anchorIsEstimate(), false);
  assert.equal(h.page.hintText(), h.page.modeGuideShort('object'));
  assert.match(h.page.anchorLockText(), /当前仰角约/);

  // Detail helpers stay safe even though the old status has no detail arrays.
  assert.equal(h.page.isDetailCovered(0, 0), false);
  assert.equal(h.page.detailCoverageText(), '视角格 0/16 · 扇区 0/8 · 层 0/2');
});

test('IMU samples are forwarded and quality gates reach native before capture', () => {
  const h = harness();
  h.page.imuGateEnabled = true;
  h.page.roiSharpnessGate = true;
  h.start('object');
  assert.equal(h.status.imu_gate_rad_s, 0.10);
  assert.equal(h.status.roi_sharpness_gate, true);
  h.ready(2000);
  assert.equal(h.status.imu_pushed, 1);
  assert.deepEqual(h.status.imu_last_sample, [2050, 1, -1, 2]);
  // A fresh capture with the toggles off disables both gates again.
  h.page.imuGateEnabled = false;
  h.page.roiSharpnessGate = false;
  h.start('object');
  assert.equal(h.status.imu_gate_rad_s, 0);
  assert.equal(h.status.roi_sharpness_gate, false);
});
