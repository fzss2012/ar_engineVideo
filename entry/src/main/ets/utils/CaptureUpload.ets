import { taskpool, util } from '@kit.ArkTS';
import { BusinessError } from '@kit.BasicServicesKit';
import { asset } from '@kit.AssetStoreKit';
import { fileIo } from '@kit.CoreFileKit';
import { http } from '@kit.NetworkKit';
import { FileEntry, Inventory, readBundleChoices, readInventory, readCheckedBytes } from './CaptureBundle';

const SHA256 = /^[a-f0-9]{64}$/;
const UUID = /^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$/;
export const DEFAULT_CAPTURE_API_BASE: string = 'https://118.24.79.47/capture/';
const API_BASE = /^https:\/\/(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:]+\])(?::[0-9]{1,5})?(?:\/[a-zA-Z0-9_-][a-zA-Z0-9_.~-]*)*$/;

export class Receipt {
  upload_id: string = '';
  capture_id: string = '';
  dataset: string = '';
  state: string = '';
  capture_status: string = '';
  file_count: number = 0;
  total_bytes: number = 0;
  inventory_sha256: string = '';
  published_at: string = '';
}

export class Job {
  client_upload_id: string = '';
  folder_id: string | null = null;
  purpose: string = '';
  files: FileEntry[] = [];
  fingerprint: string = '';
  total: number = 0;
  origin: string = '';
  subject: string = '';
  dataset: string = '';
  bundle: string = '';
  uploadId: string = '';
  captureId: string = '';
  state: string = 'local';
  issue: string = '';
  receipt?: Receipt;
}

class CreateBody {
  client_upload_id: string = '';
  folder_id: string | null = null;
  purpose: string = '';
  files: FileEntry[] = [];
}

class RemoteFile {
  file_id: string = '';
  path: string = '';
  verified: boolean = false;
}

class PutResult {
  file_id: string = '';
  verified: boolean = false;
  verified_bytes: number = 0;
}

class TaskStatus {
  upload_id: string = '';
  capture_id: string = '';
  state: string = '';
  verified_bytes: number = 0;
  total_bytes: number = 0;
  files: RemoteFile[] = [];
  receipt?: Receipt | null;
  last_error?: ErrorBody | null;
}

class ErrorDetails {
  path?: string;
  line?: number;
  errors?: string[];
}

class ErrorBody {
  code: string = '';
  message: string = '';
  retryable: boolean = false;
  details?: ErrorDetails;
}

class HttpResult {
  body: string = '';
  retry: number = 0;
}

class PasswordLogin {
  username: string = '';
  password: string = '';
}

class TokenGrant {
  access_token: string = '';
  refresh_token: string = '';
  subject_id: string = '';
}

class SavedSession {
  origin: string = '';
  refresh_token: string = '';
}

class RenewBody {
  refresh_token: string = '';
}

export class RestoredConnection {
  origin: string = '';
  datasets: DatasetChoice[] = [];
}

class HttpError extends Error {
  code: string;
  retryable: boolean;
  retryAfter: number;
  status: number;

  constructor(code: string, message: string, retryable: boolean, retryAfter: number = 0, status: number = 0) {
    super(message);
    this.code = code;
    this.retryable = retryable;
    this.retryAfter = retryAfter;
    this.status = status;
  }
}

export class DatasetChoice {
  slug: string = '';
  title: string = '';
  role: string = '';
}

class Datasets {
  items: DatasetChoice[] = [];
}

export class FolderChoice {
  folder_id: string = '';
  name: string = '';
}

class Folders {
  items: FolderChoice[] = [];
  breadcrumb: FolderChoice[] = [];
}

class Identity {
  subject_id: string = '';
}

@Concurrent
export function listBundles(root: string): string {
  return readBundleChoices(root);
}

@Concurrent
function buildInventory(path: string, purpose: string): string {
  return readInventory(path, purpose);
}

@Concurrent
function checkedBytes(root: string, relative: string, size: number, digest: string): ArrayBuffer {
  return readCheckedBytes(root, relative, size, digest);
}

function errorMessage(error: ErrorBody): string {
  const where = error.details?.path;
  const line = error.details?.line;
  const first = error.details?.errors?.[0];
  return (where ? where + (line ? ' 第 ' + line + ' 行' : '') + '：' : '') +
    (error.message || error.code) + (first ? ' · ' + first : '');
}

export class CaptureUploads {
  private directory: string;
  private origin: string = '';
  private token: string = '';
  private refreshToken: string = '';
  private renewal?: Promise<void>;
  private subject: string = '';
  private halted: boolean = false;

  constructor(filesDir: string) {
    this.directory = filesDir + '/.capture_uploads';
  }

  async login(origin: string, token: string): Promise<DatasetChoice[]> {
    this.origin = this.checkedOrigin(origin);
    if (!token.trim()) {
      throw new Error('请输入短期身份令牌');
    }
    this.token = token.trim();
    this.refreshToken = '';
    this.subject = '';
    return this.loadDatasets();
  }

  async loginWithPassword(origin: string, username: string, password: string): Promise<DatasetChoice[]> {
    this.origin = this.checkedOrigin(origin);
    this.subject = '';
    this.token = '';
    this.refreshToken = '';
    const login = new PasswordLogin();
    login.username = username.trim();
    login.password = password;
    const response = await this.send('/v1/auth/login', http.RequestMethod.POST, JSON.stringify(login), '');
    await this.acceptTokens(response);
    return this.loadDatasets();
  }

  async restore(): Promise<RestoredConnection | undefined> {
    let entries: asset.AssetMap[];
    const query = this.assetAlias();
    query.set(asset.Tag.RETURN_TYPE, asset.ReturnType.ALL);
    try {
      entries = await asset.query(query);
    } catch (caught) {
      if ((caught as BusinessError).code === asset.ErrorCode.NOT_FOUND) {
        return undefined;
      }
      throw new Error('暂时无法读取设备保存的登录凭据');
    }
    const secret = entries[0]?.get(asset.Tag.SECRET) as Uint8Array | undefined;
    if (!secret) {
      return undefined;
    }
    const saved = JSON.parse(util.TextDecoder.create('utf-8').decodeToString(secret)) as SavedSession;
    this.origin = this.checkedOrigin(saved.origin);
    this.refreshToken = saved.refresh_token;
    await this.renew();
    const restored = new RestoredConnection();
    restored.origin = this.origin;
    restored.datasets = await this.loadDatasets();
    return restored;
  }

  async logout(): Promise<void> {
    this.stop();
    try {
      if (this.renewal) {
        await this.renewal;
      }
      if (this.refreshToken) {
        const body = new RenewBody();
        body.refresh_token = this.refreshToken;
        await this.send('/v1/auth/logout', http.RequestMethod.POST, JSON.stringify(body), '');
      }
    } finally {
      await this.forget();
    }
  }

  private checkedOrigin(origin: string): string {
    const clean = origin.trim().replace(/\/+$/, '');
    if (!API_BASE.test(clean)) {
      throw new Error('请输入有效的 HTTPS 服务地址');
    }
    return clean;
  }

  private assetAlias(): asset.AssetMap {
    const attributes: asset.AssetMap = new Map<asset.Tag, asset.Value>();
    attributes.set(asset.Tag.ALIAS, new util.TextEncoder().encodeInto('capture-upload-login-v1'));
    return attributes;
  }

  private async forget(): Promise<void> {
    this.refreshToken = '';
    this.token = '';
    this.subject = '';
    try {
      await asset.remove(this.assetAlias());
    } catch (caught) {
      if ((caught as BusinessError).code !== asset.ErrorCode.NOT_FOUND) {
        throw new Error('设备保存的登录凭据未能清除');
      }
    }
  }

  private async acceptTokens(response: HttpResult): Promise<void> {
    const issued = JSON.parse(response.body) as TokenGrant;
    if (!issued.access_token || !/^[a-zA-Z0-9_-]{43}$/.test(issued.refresh_token) ||
      !issued.subject_id || (this.subject && this.subject !== issued.subject_id)) {
      throw new Error('采集服务返回的登录凭据有误');
    }
    const saved = new SavedSession();
    saved.origin = this.origin;
    saved.refresh_token = issued.refresh_token;
    const attrs = this.assetAlias();
    attrs.set(asset.Tag.SECRET, new util.TextEncoder().encodeInto(JSON.stringify(saved)));
    attrs.set(asset.Tag.ACCESSIBILITY, asset.Accessibility.DEVICE_UNLOCKED);
    attrs.set(asset.Tag.CONFLICT_RESOLUTION, asset.ConflictResolution.OVERWRITE);
    try {
      await asset.add(attrs);
    } catch (_) {
      // Revoke the newly issued session if its rotated credential could not be saved.
      const body = new RenewBody();
      body.refresh_token = issued.refresh_token;
      try {
        await this.send('/v1/auth/logout', http.RequestMethod.POST, JSON.stringify(body), '');
      } catch (_) {
        // No credential is retained in the app on this failure.
      }
      this.refreshToken = '';
      this.token = '';
      this.subject = '';
      throw new Error('无法在系统安全存储中保存登录凭据，请重新登录');
    }
    this.token = issued.access_token;
    this.refreshToken = issued.refresh_token;
    this.subject = issued.subject_id;
  }

  private async renew(): Promise<void> {
    if (!this.renewal) {
      this.renewal = this.refreshSession();
    }
    const pending = this.renewal;
    try {
      await pending;
    } finally {
      if (this.renewal === pending) {
        this.renewal = undefined;
      }
    }
  }

  private async refreshSession(): Promise<void> {
    const body = new RenewBody();
    body.refresh_token = this.refreshToken;
    try {
      const response = await this.send('/v1/auth/refresh', http.RequestMethod.POST, JSON.stringify(body), '');
      await this.acceptTokens(response);
    } catch (caught) {
      if ((caught as HttpError).status === 401) {
        await this.forget();
      }
      throw caught as Error;
    }
  }

  private async loadDatasets(): Promise<DatasetChoice[]> {
    const identity = JSON.parse((await this.request('/v1/me')).body) as Identity;
    if (!identity.subject_id) {
      throw new Error('服务未返回身份');
    }
    this.subject = identity.subject_id;
    const datasets = JSON.parse((await this.request('/v1/datasets')).body) as Datasets;
    return datasets.items.filter((item: DatasetChoice) => item.role === 'uploader' || item.role === 'manager');
  }

  async folders(slug: string, parent: string | null): Promise<FolderChoice[]> {
    const url = '/v1/datasets/' + encodeURIComponent(slug) + '/folders?parent_id=' + (parent || 'root');
    return (JSON.parse((await this.request(url)).body) as Folders).items;
  }

  async matchingJobs(): Promise<Job[]> {
    if (!await fileIo.access(this.directory)) {
      await fileIo.mkdir(this.directory);
    }
    const results: Job[] = [];
    const names: string[] = await fileIo.listFile(this.directory);
    for (const name of names) {
      if (!name.endsWith('.json') || !UUID.test(name.slice(0, -5))) {
        continue;
      }
      try {
        const data: string = await fileIo.readText(this.directory + '/' + name);
        const job: Job = JSON.parse(data) as Job;
        if (job.origin === this.origin && job.subject === this.subject && job.client_upload_id === name.slice(0, -5)) {
          results.push(job);
        }
      } catch (_) {
        // A corrupt local entry cannot resume or replace any other task.
      }
    }
    return results;
  }

  stop(): void {
    this.halted = true;
  }

  async prepare(path: string, dataset: string, folder: string | null, purpose: string): Promise<Job> {
    const data = await this.build(path, purpose);
    const job = new Job();
    job.client_upload_id = util.generateRandomUUID(true);
    job.folder_id = folder;
    job.purpose = purpose;
    job.files = data.files;
    job.fingerprint = data.fingerprint;
    job.total = data.total;
    job.origin = this.origin;
    job.subject = this.subject;
    job.dataset = dataset;
    job.bundle = path;
    this.save(job);
    return job;
  }

  async cancel(job: Job): Promise<void> {
    this.checkIdentity(job);
    if (job.state === 'canceled') {
      return;
    }
    // Resolve a lost create response before canceling locally.
    const current = await this.status(job, true);
    if (current.state !== 'canceled') {
      await this.request('/v1/uploads/' + current.upload_id + '/cancel', http.RequestMethod.POST);
    }
    job.state = 'canceled';
    this.save(job);
  }

  async run(job: Job, update: (label: string, percent: number) => void): Promise<void> {
    this.checkIdentity(job);
    if (job.state === 'local_changed' || job.state === 'canceled' || job.state === 'expired' || job.state === 'failed') {
      throw new Error(job.issue || '任务已结束，请重新建立上传清单');
    }
    this.halted = false;
    let checked = false;
    let failures = 0;
    let percent = 0;
    let live: TaskStatus | undefined;
    while (!this.halted) {
      try {
        const current = live || await this.status(job, !job.uploadId);
        live = current;
        percent = Math.floor(100 * current.verified_bytes / job.total);
        if (current.state === 'received') {
          this.accept(job, current.receipt);
          update('已接收', 100);
          return;
        }
        if (current.state === 'finalizing') {
          job.issue = current.last_error ? errorMessage(current.last_error) : '';
          this.save(job);
          live = undefined;
          update(job.issue ? '校验重试 · ' + job.issue : '文件已上传，正在校验', percent);
          await this.wait(2000);
          continue;
        }
        if (current.state !== 'pending' && current.state !== 'uploading') {
          job.issue = current.last_error ? errorMessage(current.last_error) : '任务已结束：' + current.state;
          this.save(job);
          throw new Error(job.issue);
        }
        if (!checked) {
          try {
            const local = await this.build(job.bundle, job.purpose);
            if (local.fingerprint !== job.fingerprint) {
              throw new Error('清单指纹已变化');
            }
          } catch (error) {
            this.localChanged(job, error as Error);
          }
          checked = true;
        }
        if (this.halted) {
          break;
        }
        update('正在上传', percent);
        const next = current.files.find((file: RemoteFile) => !file.verified);
        if (!next) {
          await this.request('/v1/uploads/' + job.uploadId + '/complete', http.RequestMethod.POST);
          live = undefined;
        } else {
          const original = job.files.find((file: FileEntry) => file.path === next.path);
          if (!original || !UUID.test(next.file_id)) {
            throw new Error('服务返回的上传文件与本地清单不一致');
          }
          let bytes = new ArrayBuffer(0);
          try {
            bytes = await taskpool.execute(checkedBytes, job.bundle, original.path,
              original.size_bytes, original.sha256) as ArrayBuffer;
          } catch (error) {
            this.localChanged(job, error as Error);
          }
          if (this.halted) {
            break;
          }
          const response = await this.request('/v1/uploads/' + job.uploadId + '/files/' + next.file_id,
            http.RequestMethod.PUT, bytes);
          const accepted = JSON.parse(response.body) as PutResult;
          if (accepted.file_id !== next.file_id || !accepted.verified ||
            !Number.isSafeInteger(accepted.verified_bytes) || accepted.verified_bytes > job.total ||
            accepted.verified_bytes < current.verified_bytes) {
            throw new Error('服务端返回的核验进度与任务不一致');
          }
          next.verified = true;
          current.verified_bytes = accepted.verified_bytes;
        }
        failures = 0;
      } catch (caught) {
        live = undefined;
        const error = caught as HttpError;
        if (error.code === 'UPLOAD_EXPIRED') {
          job.state = 'expired';
          job.issue = error.message;
          this.save(job);
        }
        const queryAgain = error.code === 'FILES_MISSING' || error.code === 'UPLOAD_STATE_CONFLICT';
        if ((!error.retryable && !queryAgain) || ++failures > 7) {
          throw new Error(error.message || '上传失败');
        }
        update('连接中断，正在查询任务并重试', percent);
        await this.wait(Math.max(error.retryAfter || 0, Math.min(30000, 750 * Math.pow(2, failures))) +
          Math.floor(Math.random() * 750));
      }
    }
    update('已暂停，可继续上传', percent);
  }

  private async status(job: Job, create: boolean): Promise<TaskStatus> {
    let result: HttpResult;
    if (create && !job.uploadId) {
      const body = new CreateBody();
      body.client_upload_id = job.client_upload_id;
      body.folder_id = job.folder_id;
      body.purpose = job.purpose;
      body.files = job.files;
      result = await this.request('/v1/datasets/' + encodeURIComponent(job.dataset) + '/uploads',
        http.RequestMethod.POST, JSON.stringify(body));
    } else {
      if (!UUID.test(job.uploadId)) {
        throw new Error('本地上传任务 ID 有误');
      }
      result = await this.request('/v1/uploads/' + job.uploadId);
    }
    const remote = JSON.parse(result.body) as TaskStatus;
    if (!UUID.test(remote.upload_id) || !UUID.test(remote.capture_id) || remote.total_bytes !== job.total ||
      (job.uploadId && job.uploadId !== remote.upload_id) || (job.captureId && job.captureId !== remote.capture_id) ||
      !Array.isArray(remote.files) || remote.files.length !== job.files.length ||
      !Number.isSafeInteger(remote.verified_bytes) || remote.verified_bytes < 0 || remote.verified_bytes > job.total) {
      throw new Error('服务端任务与本地文件清单不一致');
    }
    if (job.state !== remote.state || !job.uploadId) {
      job.uploadId = remote.upload_id;
      job.captureId = remote.capture_id;
      if (remote.state !== 'received') {
        job.state = remote.state;
      }
      this.save(job);
    }
    return remote;
  }

  private accept(job: Job, receipt?: Receipt | null): void {
    if (!receipt || receipt.state !== 'received' || receipt.upload_id !== job.uploadId ||
      receipt.capture_id !== job.captureId || receipt.dataset !== job.dataset ||
      receipt.file_count !== job.files.length || receipt.total_bytes !== job.total ||
      !SHA256.test(receipt.inventory_sha256) || receipt.inventory_sha256 !== job.fingerprint ||
      receipt.capture_status !== (job.purpose === 'archive' ? 'completed' : 'aborted') ||
      !Number.isFinite(Date.parse(receipt.published_at))) {
      throw new Error('服务端回执与本地任务不一致');
    }
    job.receipt = receipt;
    job.state = 'received';
    job.issue = '';
    this.save(job);
  }

  private localChanged(job: Job, error: Error): never {
    job.state = 'local_changed';
    job.issue = '本地采集包已变化：' + (error.message || '文件无法读取');
    this.save(job);
    throw new Error(job.issue);
  }

  private async build(path: string, purpose: string): Promise<Inventory> {
    return JSON.parse(await taskpool.execute(buildInventory, path, purpose) as string) as Inventory;
  }

  private checkIdentity(job: Job): void {
    if (!this.subject || job.origin !== this.origin || job.subject !== this.subject) {
      throw new Error('请使用创建该上传任务的服务地址与身份');
    }
  }

  private ensureDirectory(): void {
    if (!fileIo.accessSync(this.directory)) {
      fileIo.mkdirSync(this.directory);
    }
  }

  private save(job: Job): void {
    this.ensureDirectory();
    const path = this.directory + '/' + job.client_upload_id + '.json';
    const file = fileIo.openSync(path + '.part', fileIo.OpenMode.CREATE | fileIo.OpenMode.WRITE_ONLY |
      fileIo.OpenMode.TRUNC | fileIo.OpenMode.NOFOLLOW);
    try {
      const data = new util.TextEncoder().encodeInto(JSON.stringify(job));
      const count = fileIo.writeSync(file.fd, data.buffer);
      if (count !== data.byteLength) {
        throw new Error('上传任务保存不完整');
      }
      fileIo.fsyncSync(file.fd);
    } finally {
      fileIo.closeSync(file);
    }
    fileIo.renameSync(path + '.part', path);
  }

  private async wait(ms: number): Promise<void> {
    const until = Date.now() + ms;
    while (!this.halted && Date.now() < until) {
      await new Promise<void>((resolve) => setTimeout(resolve, Math.min(400, until - Date.now())));
    }
  }

  private async request(path: string, method: http.RequestMethod = http.RequestMethod.GET,
    body?: string | ArrayBuffer): Promise<HttpResult> {
    const usedToken = this.token;
    try {
      return await this.send(path, method, body, usedToken);
    } catch (caught) {
      if ((caught as HttpError).status !== 401 || !this.refreshToken) {
        throw caught as Error;
      }
      if (usedToken === this.token) {
        await this.renew();
      }
      return this.send(path, method, body, this.token);
    }
  }

  private async send(path: string, method: http.RequestMethod, body: string | ArrayBuffer | undefined,
    bearer: string): Promise<HttpResult> {
    const options: http.HttpRequestOptions = {
      method: method, expectDataType: http.HttpDataType.STRING, connectTimeout: 12000, readTimeout: 60000,
      usingCache: false, maxRedirects: 0, maxLimit: 4 * 1024 * 1024
    };
    const headers: Record<string, string> = {};
    if (bearer) {
      headers['Authorization'] = 'Bearer ' + bearer;
    }
    if (typeof body === 'string') {
      options.extraData = body;
      headers['Content-Type'] = 'application/json';
    } else if (body !== undefined) {
      if (body.byteLength > 0) {
        options.extraData = body;
      }
      headers['Content-Type'] = 'application/octet-stream';
      headers['Content-Length'] = body.byteLength.toString();
    }
    options.header = headers;
    const client = http.createHttp();
    let response: http.HttpResponse;
    try {
      response = await client.request(this.origin + path, options);
    } catch (caught) {
      const error = caught as BusinessError;
      if (error.code === 2300047) {
        throw new HttpError('REDIRECT', '采集服务返回重定向，请检查 HTTPS 入口的 Bearer 鉴权配置', false);
      }
      if (error.code === 2300060) {
        throw new HttpError('TLS_CERTIFICATE', '采集服务的 HTTPS 证书验证失败', false);
      }
      throw new HttpError('NETWORK', '无法连接采集服务', true);
    } finally {
      client.destroy();
    }
    const result = new HttpResult();
    result.body = typeof response.result === 'string' ? response.result : '';
    const receivedHeaders = response.header as Record<string, string>;
    const retry = receivedHeaders['retry-after'] || receivedHeaders['Retry-After'] || '';
    const seconds = Number(retry);
    result.retry = Math.max(0, Number.isFinite(seconds) ? seconds * 1000 : Date.parse(retry) - Date.now()) || 0;
    if (response.responseCode >= 300 && response.responseCode < 400) {
      throw new HttpError('REDIRECT', '采集服务返回重定向，请检查 HTTPS 入口的 Bearer 鉴权配置', false);
    }
    if (response.responseCode < 200 || response.responseCode >= 300) {
      let error = new ErrorBody();
      try {
        error = JSON.parse(result.body) as ErrorBody;
      } catch (_) {
        error.message = 'HTTP ' + response.responseCode;
      }
      const retryable = error.retryable || response.responseCode === 429 || response.responseCode >= 500;
      throw new HttpError(error.code, errorMessage(error), retryable, result.retry, response.responseCode);
    }
    return result;
  }
}
