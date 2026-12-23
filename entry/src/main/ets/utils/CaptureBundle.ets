import { util } from '@kit.ArkTS';
import { fileIo } from '@kit.CoreFileKit';
import { cryptoFramework } from '@kit.CryptoArchitectureKit';

const MAX_FILE = 32 * 1024 * 1024;
const MAX_BYTES = 512 * 1024 * 1024;
const MAX_FILES = 3000;

class LocalManifest {
  status: string = '';
  schema_version: string = '';
  capture_profile: string = '';
  session_id: string = '';
  num_frames: number = -1;
  error: string | null = null;
  capture_stats?: LocalStats;
  imu_spec?: LocalImu;
}

class LocalStats {
  frames: number = -1;
  frames_enqueued: number = -1;
  writer_discarded: number = -1;
}

class LocalImu {
  present: boolean = false;
  path?: string;
}

class LocalFrame {
  frame_id: number = -1;
  image_path: string = '';
  depth_path?: string | null;
  confidence_path?: string | null;
}

export class BundleChoice {
  path: string = '';
  title: string = '';
  purpose: string = '';
  issue: string = '';
}

export class FileEntry {
  path: string = '';
  size_bytes: number = 0;
  sha256: string = '';
}

export class Inventory {
  files: FileEntry[] = [];
  fingerprint: string = '';
  total: number = 0;
}

function safeStat(path: string, directory: boolean): fileIo.Stat {
  const stat = fileIo.lstatSync(path);
  if (stat.isSymbolicLink() || (directory ? !stat.isDirectory() : !stat.isFile())) {
    throw new Error('路径不是普通文件或目录');
  }
  return stat;
}

function boundedRead(path: string, expected: number = -1): ArrayBuffer {
  const stat = safeStat(path, false);
  if (stat.size > MAX_FILE || (expected >= 0 && stat.size !== expected)) {
    throw new Error('文件大小超限或本地文件已变化');
  }
  const file = fileIo.openSync(path, fileIo.OpenMode.READ_ONLY | fileIo.OpenMode.NOFOLLOW);
  try {
    const data = new ArrayBuffer(stat.size);
    let offset = 0;
    const block = new ArrayBuffer(Math.min(262144, stat.size));
    const output = new Uint8Array(data);
    while (offset < stat.size) {
      const n = fileIo.readSync(file.fd, block, { offset: offset, length: Math.min(block.byteLength, stat.size - offset) });
      if (n <= 0) {
        throw new Error('文件已截断');
      }
      output.set(new Uint8Array(block, 0, n), offset);
      offset += n;
    }
    if (fileIo.statSync(file.fd).size !== stat.size || fileIo.statSync(file.fd).mtime !== stat.mtime) {
      throw new Error('读取期间文件已变化');
    }
    return data;
  } finally {
    fileIo.closeSync(file);
  }
}

function hexDigest(data: Uint8Array): string {
  const md = cryptoFramework.createMd('SHA256');
  if (data.byteLength > 0) {
    md.updateSync({ data: data });
  }
  return Array.from(md.digestSync().data).map((byte: number) => byte.toString(16).padStart(2, '0')).join('');
}

function textOf(data: ArrayBuffer): string {
  return util.TextDecoder.create('utf-8', { fatal: true, ignoreBOM: true }).decodeToString(new Uint8Array(data));
}

// JSON.parse validates JSON syntax. Track each object scope to detect duplicate keys before consuming the record.
function uniqueJson(source: string): void {
  const tokens = /"(?:[^"\\]|\\.)*"|[{}\[\]:,]|[^{}\[\]:,"\s]+/g;
  const scopes: Array<Set<string> | null> = [];
  let key: string = '';
  let previous: string = '';
  let match = tokens.exec(source);
  while (match !== null) {
    const token = match[0];
    if (token === '{') {
      scopes.push(new Set<string>());
    } else if (token === '[') {
      scopes.push(null);
    } else if (token === '}' || token === ']') {
      scopes.pop();
    } else if (token === ':') {
      const fields = scopes[scopes.length - 1];
      if (fields !== null && fields !== undefined) {
        if (fields.has(key)) {
          throw new Error('JSON 存在重复字段');
        }
        fields.add(key);
      }
    } else if (token.startsWith('"') && (previous === '{' || previous === ',')) {
      key = JSON.parse(token) as string;
    } else if (/^-?[0-9]/.test(token) && !Number.isFinite(Number(token))) {
      throw new Error('JSON 数值超出范围');
    }
    previous = token;
    match = tokens.exec(source);
  }
}

function manifestAt(path: string): LocalManifest {
  const source = textOf(boundedRead(path + '/manifest.json'));
  const manifest = JSON.parse(source) as LocalManifest;
  uniqueJson(source);
  if (!manifest || (manifest.schema_version !== 'gsplat_arengine_capture_v1.2' &&
    manifest.schema_version !== 'gsplat_arengine_capture_v1.3') ||
    manifest.capture_profile !== 'single_source_v2') {
    throw new Error('不支持的采集包版本');
  }
  if (manifest.status !== 'completed' && manifest.status !== 'aborted') {
    throw new Error('采集包尚未结束');
  }
  return manifest;
}

function pathsFor(path: string, purpose: string): string[] {
  const manifest = manifestAt(path);
  if ((manifest.status === 'completed' ? 'archive' : 'diagnostic') !== purpose) {
    throw new Error('采集状态与上传用途不一致');
  }
  const expected: string[] = ['manifest.json', 'frames.jsonl'];
  const journal = textOf(boundedRead(path + '/frames.jsonl'));
  if (journal.length > 0 && !journal.endsWith('\n')) {
    throw new Error('帧日志最后一行没有换行');
  }
  const lines = journal.length === 0 ? [] : journal.slice(0, -1).split('\n');
  const count = lines.length;
  if (count > MAX_FILES || manifest.num_frames !== count || manifest.capture_stats?.frames !== count) {
    throw new Error('清单中的帧数与日志不一致或超限');
  }
  if (purpose === 'archive' && (count === 0 || manifest.error !== null ||
    manifest.capture_stats?.frames_enqueued !== count || manifest.capture_stats?.writer_discarded !== 0)) {
    throw new Error('采集包未完整收尾');
  }
  for (let index = 0; index < count; index++) {
    try {
      if (lines[index].length > 262144) {
        throw new Error('日志行超限');
      }
      const frame = JSON.parse(lines[index]) as LocalFrame;
      uniqueJson(lines[index]);
      const name = 'frame_' + index.toString().padStart(6, '0');
      if (!frame || frame.frame_id !== index || frame.image_path !== 'images/' + name + '.jpg') {
        throw new Error('帧号或 RGB 路径有误');
      }
      expected.push(frame.image_path);
      if (frame.depth_path !== null && frame.depth_path !== undefined) {
        if (frame.depth_path !== 'depth/' + name + '.png') {
          throw new Error('深度路径有误');
        }
        expected.push(frame.depth_path);
      }
      if (frame.confidence_path !== null && frame.confidence_path !== undefined) {
        if (!frame.depth_path || frame.confidence_path !== 'confidence/' + name + '.png') {
          throw new Error('置信度路径有误或缺少深度');
        }
        expected.push(frame.confidence_path);
      }
    } catch (error) {
      throw new Error('帧日志第 ' + (index + 1) + ' 行有误：' + (error as Error).message);
    }
  }
  if (typeof manifest.imu_spec?.present !== 'boolean' ||
    (manifest.imu_spec.present && manifest.imu_spec.path !== 'imu.csv')) {
    throw new Error('IMU 声明有误');
  }
  if (manifest.imu_spec.present) {
    expected.push('imu.csv');
  }
  if (expected.length > MAX_FILES) {
    throw new Error('采集包文件数超限');
  }
  return expected;
}

export function readBundleChoices(root: string): string {
  const items: BundleChoice[] = [];
  for (const name of fileIo.listFileSync(root)) {
    if (name.startsWith('.') || name.includes('/') || name.includes('\\')) {
      continue;
    }
    const path = root + '/' + name;
    try {
      safeStat(path, true);
    } catch (_) {
      continue;
    }
    const item = new BundleChoice();
    item.path = path;
    item.title = name;
    try {
      const manifest = manifestAt(path);
      item.title = manifest.session_id || name;
      item.purpose = manifest.status === 'aborted' ? 'diagnostic' : 'archive';
    } catch (error) {
      item.issue = (error as Error).message || '无法读取最终清单';
    }
    items.push(item);
  }
  items.sort((a: BundleChoice, b: BundleChoice) => b.path.localeCompare(a.path));
  return JSON.stringify(items);
}

export function readInventory(path: string, purpose: string): string {
  safeStat(path, true);
  const inventory = new Inventory();
  const paths = pathsFor(path, purpose);
  const folders = new Set<string>();
  for (const relative of paths) {
    const slash = relative.indexOf('/');
    if (slash >= 0 && !folders.has(relative.slice(0, slash))) {
      const folder = relative.slice(0, slash);
      safeStat(path + '/' + folder, true);
      folders.add(folder);
    }
    try {
      const bytes = boundedRead(path + '/' + relative);
      const file = new FileEntry();
      file.path = relative;
      file.size_bytes = bytes.byteLength;
      if (file.size_bytes === 0 && (purpose !== 'diagnostic' || relative !== 'frames.jsonl')) {
        throw new Error('文件为空');
      }
      inventory.total += file.size_bytes;
      if (inventory.total > MAX_BYTES) {
        throw new Error('采集包大小超限');
      }
      file.sha256 = hexDigest(new Uint8Array(bytes));
      inventory.files.push(file);
    } catch (error) {
      throw new Error(relative + '：' + (error as Error).message);
    }
  }
  let canonical = '';
  for (const relative of paths.slice().sort()) {
    const file = inventory.files.find((item: FileEntry) => item.path === relative) as FileEntry;
    canonical += relative + '\t' + file.size_bytes + '\t' + file.sha256 + '\n';
  }
  inventory.fingerprint = hexDigest(new util.TextEncoder().encodeInto(canonical));
  return JSON.stringify(inventory);
}

export function readCheckedBytes(root: string, relative: string, size: number, digest: string): ArrayBuffer {
  if (!/^(manifest\.json|frames\.jsonl|imu\.csv|images\/frame_[0-9]{6}\.jpg|(depth|confidence)\/frame_[0-9]{6}\.png)$/
    .test(relative)) {
    throw new Error('无效的原文件路径');
  }
  safeStat(root, true);
  const slash = relative.indexOf('/');
  if (slash >= 0) {
    safeStat(root + '/' + relative.slice(0, slash), true);
  }
  const bytes = boundedRead(root + '/' + relative, size);
  if (hexDigest(new Uint8Array(bytes)) !== digest) {
    throw new Error(relative + ' 已变化');
  }
  return bytes;
}
