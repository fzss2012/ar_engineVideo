/*
 * Copyright (c) 2026
 * Licensed under the Apache License, Version 2.0.
 */

import { sensor } from '@kit.SensorServiceKit';
import { fileIo } from '@kit.CoreFileKit';
import { BusinessError } from '@kit.BasicServicesKit';

/** 批量落盘周期：200 ms（约每 20 行 accel + 20 行 gyro）。 */
const FLUSH_INTERVAL_MS: number = 200;
/** 内存缓冲上限，超过立即落盘。 */
const MAX_BUFFER_LINES: number = 2000;
/** 传感器采样周期：10 ms，即 100 Hz，与 manifest imu_spec.target_rate_hz 一致。 */
const SENSOR_INTERVAL_NS: number = 10000000;
const CSV_HEADER: string = 'timestamp_ns,sensor,x,y,z\n';

/**
 * 每次采集创建独立实例。前一次解绑后迟到的回调无法写入下一次采集。
 * 只有两种传感器都收到有效样本且文件持久化后，才发布 imu.csv。
 * 保留原始传感器时戳，不用首帧和首样本的间隔推断时钟偏移。
 */
export class ImuRecorder {
  private file: fileIo.File | null = null;
  private path: string = '';
  private buffer: string[] = [];
  private flushTimer: number = -1;
  private active: boolean = false;
  private lastError: string = '';
  private startTimestampNs: number = 0;
  private sampleCount: number = 0;
  private hasAccel: boolean = false;
  private hasGyro: boolean = false;
  private published: boolean = false;
  private gyroListener: ((timestampNs: number, x: number, y: number, z: number) => void) | null = null;

  // Issue P0-2: optional tap forwards each valid gyroscope sample (rad/s) to native.
  constructor(gyroListener?: (timestampNs: number, x: number, y: number, z: number) => void) {
    this.gyroListener = gyroListener ?? null;
  }

  private accelCallback: (data: sensor.AccelerometerResponse) => void =
    (data: sensor.AccelerometerResponse): void => {
      this.append('accel', data.timestamp, data.x, data.y, data.z);
    };

  private gyroCallback: (data: sensor.GyroscopeResponse) => void =
    (data: sensor.GyroscopeResponse): void => {
      this.append('gyro', data.timestamp, data.x, data.y, data.z);
      if (this.active && this.gyroListener !== null && Number.isFinite(data.timestamp) && data.timestamp > 0 &&
        Number.isFinite(data.x) && Number.isFinite(data.y) && Number.isFinite(data.z)) {
        this.gyroListener(data.timestamp, data.x, data.y, data.z);
      }
    };

  start(bundlePath: string): boolean {
    if (this.path.length > 0 || bundlePath.length === 0) {
      this.lastError = 'IMU 采集路径无效或实例已使用';
      return false;
    }
    this.path = `${bundlePath}/imu.csv`;
    try {
      this.file = fileIo.openSync(this.path + '.part',
        fileIo.OpenMode.CREATE | fileIo.OpenMode.WRITE_ONLY | fileIo.OpenMode.TRUNC);
      if (!this.writeAll(CSV_HEADER)) {
        this.abort();
        return false;
      }
      this.active = true;
      sensor.on(sensor.SensorId.ACCELEROMETER, this.accelCallback, { interval: SENSOR_INTERVAL_NS });
      sensor.on(sensor.SensorId.GYROSCOPE, this.gyroCallback, { interval: SENSOR_INTERVAL_NS });
      this.flushTimer = setInterval(() => this.flush(), FLUSH_INTERVAL_MS);
      return true;
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `IMU 启动失败：${err.message}`;
      this.abort();
      return false;
    }
  }

  isReady(): boolean {
    return this.active && this.hasAccel && this.hasGyro && this.lastError.length === 0;
  }

  getLastError(): string {
    return this.lastError;
  }

  getStartTimestampNs(): number {
    return this.startTimestampNs;
  }

  getSampleCount(): number {
    return this.published ? this.sampleCount : 0;
  }

  stop(): boolean {
    if (!this.active) {
      return this.published;
    }
    if (!this.isReady()) {
      this.abort();
      return false;
    }
    this.stopSensors();
    this.flush();
    if (this.file === null || this.lastError.length > 0) {
      this.abort();
      return false;
    }
    try {
      fileIo.fsyncSync(this.file.fd);
      fileIo.closeSync(this.file);
      this.file = null;
      fileIo.renameSync(this.path + '.part', this.path);
      this.published = true;
      return true;
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `IMU 文件提交失败：${err.message}`;
      this.abort();
      return false;
    }
  }

  abort(): void {
    this.stopSensors();
    this.buffer = [];
    if (this.file !== null) {
      try {
        fileIo.closeSync(this.file);
      } catch (error) {
        // 文件未提交，继续清理临时文件。
      }
      this.file = null;
    }
    if (this.path.length > 0 && !this.published) {
      try {
        fileIo.unlinkSync(this.path + '.part');
      } catch (error) {
        // 未创建文件，或临时文件已清理。
      }
    }
  }

  private append(kind: string, timestamp: number, x: number, y: number, z: number): void {
    if (!this.active || !Number.isFinite(timestamp) || timestamp <= 0 ||
      !Number.isFinite(x) || !Number.isFinite(y) || !Number.isFinite(z)) {
      return;
    }
    if (this.startTimestampNs === 0) {
      this.startTimestampNs = timestamp;
    }
    if (kind === 'gyro') {
      this.hasGyro = true;
    } else {
      this.hasAccel = true;
    }
    this.sampleCount += 1;
    this.buffer.push(`${timestamp},${kind},${x.toFixed(6)},${y.toFixed(6)},${z.toFixed(6)}\n`);
    if (this.buffer.length >= MAX_BUFFER_LINES) {
      this.flush();
    }
  }

  private flush(): void {
    if (this.file === null || this.buffer.length === 0) {
      return;
    }
    if (!this.writeAll(this.buffer.join(''))) {
      this.abort();
      return;
    }
    this.buffer = [];
  }

  private writeAll(text: string): boolean {
    if (this.file === null) {
      this.lastError = 'IMU 文件未打开';
      return false;
    }
    try {
      // CSV 只包含 ASCII，已写字节数与字符串下标一致。
      let offset: number = 0;
      while (offset < text.length) {
        const written: number = fileIo.writeSync(this.file.fd, text.substring(offset));
        if (written <= 0 || written > text.length - offset) {
          this.lastError = 'IMU 文件写入不完整';
          return false;
        }
        offset += written;
      }
      return true;
    } catch (error) {
      const err = error as BusinessError;
      this.lastError = `IMU 写盘失败：${err.message}`;
      return false;
    }
  }

  private stopSensors(): void {
    if (!this.active) {
      return;
    }
    this.active = false;
    if (this.flushTimer >= 0) {
      clearInterval(this.flushTimer);
      this.flushTimer = -1;
    }
    try {
      sensor.off(sensor.SensorId.ACCELEROMETER, this.accelCallback);
    } catch (error) {
      // 传感器可能未成功订阅。
    }
    try {
      sensor.off(sensor.SensorId.GYROSCOPE, this.gyroCallback);
    } catch (error) {
      // 传感器可能未成功订阅。
    }
  }
}
