/*
 * Copyright (c) 2024-2025 Huawei Device Co., Ltd.
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

import { resourceManager } from '@kit.LocalizationKit';

export const start: (id: string, params: Int32Array) => void;
export const show: (id: string) => void;
export const hide: (id: string) => void;
export const update: (id: string) => number;
export const stop: (id: string) => void;
export const init: (resmgr: resourceManager.ResourceManager) => void;

/**
 * Prepares a bundle. Frame intake starts after setImuStart and, for object
 * and portrait captures, the asynchronous anchor request. Modes include
 * "object" | "portrait" | "room" | "free".
 * The 4th argument is optional on the native side: when omitted the previously
 * selected mode is used.
 */
export const startCapture: (id: string, baseDir: string, objectName: string, mode: string) => boolean;
/** Freeze frame intake before flushing IMU. Also safe when already draining. */
export const beginDrain: (id: string) => void;
/** Commit after beginDrain and IMU finalization, including automatic stops. */
export const stopCapture: (id: string) => string;
export const getStatus: (id: string) => string;
export const setDeviceInfo: (id: string, model: string, osVersion: string) => void;

/** Selects the capture mode before a capture starts. */
export const setCaptureMode: (id: string, mode: string) => boolean;

/** Enqueues an anchor request. Read anchor_pending, anchor_locked and anchor_estimated from getStatus. */
export const lockAnchor: (id: string, assume45cm?: boolean) => boolean;

/**
 * Contract v1.3: enters the single detail phase of an object capture after the
 * overall phase has reached coverage readiness, then starts the close-range
 * detail anchor request. Returns false and writes status.last_error on failure.
 */
export const beginDetailPhase: (id: string) => boolean;
/** Retries the detail anchor after a failed/timed-out fit, before any detail frame has been queued and while the anchor is not locked. */
export const lockDetailAnchor: (id: string) => boolean;

/** Release frame intake with the first raw sensor timestamp in ns, or 0 for unavailable IMU. */
export const setImuStart: (id: string, imuStartNs: number) => void;

/**
 * Issue P0-2: forwards one gyroscope sample (rad/s, sensor ns) from the ArkTS
 * sensor callback. The native side keeps a ring buffer and writes the mean and
 * peak |omega| of the +/-30 ms window around each frame timestamp into
 * frames.jsonl quality.
 */
export const pushImuSample: (id: string, timestampNs: number, gx: number, gy: number, gz: number) => void;

/**
 * Optional stillness gate: rejects candidate frames whose mean |omega| in the
 * +/-30 ms window exceeds limitRadS. 0 disables the gate (default). Returns
 * false while a capture is active or the limit is outside 0..5 rad/s.
 */
export const setImuGate: (id: string, limitRadS: number) => boolean;

/**
 * Issue P0-3: when enabled, the blur decision uses quality.roi_sharpness (the
 * projected anchor ROI) instead of the full-frame centre ROI. Default off.
 */
export const setRoiSharpnessGate: (id: string, enabled: boolean) => boolean;

/** T0 orientation probe overrides: 0/90/180/270 degrees counter-clockwise. */
export const setImageRotation: (id: string, deg: number) => boolean;
export const setPoseRotation: (id: string, deg: number) => boolean;

/**
 * Per-capture depth preference. Returns false when the device does not support
 * depth (status.depth_supported == false). When never called, each capture mode
 * uses its default (object/portrait/free: off, room: on).
 */
export const setDepthEnabled: (id: string, enabled: boolean) => boolean;
