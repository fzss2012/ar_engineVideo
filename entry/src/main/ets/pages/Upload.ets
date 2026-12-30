import { common } from '@kit.AbilityKit';
import { taskpool } from '@kit.ArkTS';
import { BundleChoice } from '../utils/CaptureBundle';
import { CaptureUploads, DatasetChoice, DEFAULT_CAPTURE_API_BASE, FolderChoice, Job, listBundles } from '../utils/CaptureUpload';

interface UploadRoute {
  current?: string;
}

@Extend(Button)
function uploadAction(primary: boolean) {
  .height(44)
  .padding({ left: 16, right: 16 })
  .fontSize(15)
  .fontWeight(FontWeight.Medium)
  .fontColor(primary ? Color.White : $r('app.color.upload_text'))
  .backgroundColor(primary ? $r('app.color.upload_accent') : $r('app.color.upload_surface'))
  .border({ color: primary ? $r('app.color.upload_accent') : $r('app.color.upload_border'), width: 1, radius: 10 })
}

@Entry
@Component
struct Upload {
  private context: common.UIAbilityContext = this.getUIContext().getHostContext() as common.UIAbilityContext;
  private client: CaptureUploads = new CaptureUploads(this.context.filesDir);
  private pauseRequested: boolean = false;

  @State origin: string = '';
  @State token: string = '';
  @State username: string = 'capture-device';
  @State password: string = '';
  @State usePassword: boolean = true;
  @State connected: boolean = false;
  @State scanning: boolean = true;
  @State working: boolean = false;
  @State transferring: boolean = false;
  @State message: string = '';
  @State progress: number = 0;
  @State packages: BundleChoice[] = [];
  @State datasets: DatasetChoice[] = [];
  @State folders: FolderChoice[] = [];
  @State trail: FolderChoice[] = [];
  @State slug: string = '';
  @State chosen: string = '';
  @State jobs: Job[] = [];

  aboutToAppear(): void {
    this.origin = AppStorage.get<string>('captureUploadOrigin') || DEFAULT_CAPTURE_API_BASE;
    const route = this.getUIContext().getRouter().getParams() as UploadRoute;
    this.chosen = route?.current || '';
    this.loadLocal();
    this.restoreLogin();
  }

  aboutToDisappear(): void {
    this.pauseTransfer();
  }

  onPageHide(): void {
    this.pauseTransfer();
  }

  private pauseTransfer(): void {
    this.pauseRequested = true;
    this.client.stop();
  }

  private async loadLocal(): Promise<void> {
    try {
      this.packages = JSON.parse(await taskpool.execute(listBundles, this.context.filesDir) as string) as BundleChoice[];
      if (!this.packages.some((item: BundleChoice) => item.path === this.chosen)) {
        this.chosen = this.packages[0]?.path || '';
      }
    } catch (error) {
      this.message = '本地采集包读取失败：' + (error as Error).message;
    } finally {
      this.scanning = false;
    }
  }

  private async connect(): Promise<void> {
    this.working = true;
    this.connected = false;
    this.jobs = [];
    try {
      const datasets = this.usePassword
        ? await this.client.loginWithPassword(this.origin, this.username, this.password)
        : await this.client.login(this.origin, this.token);
      await this.showConnection(datasets);
    } catch (error) {
      this.message = (error as Error).message;
    } finally {
      this.password = '';
      this.token = '';
      this.working = false;
    }
  }

  private async restoreLogin(): Promise<void> {
    this.working = true;
    try {
      const restored = await this.client.restore();
      if (restored) {
        this.origin = restored.origin;
        await this.showConnection(restored.datasets);
      }
    } catch (error) {
      this.message = (error as Error).message;
    } finally {
      this.working = false;
    }
  }

  private async showConnection(datasets: DatasetChoice[]): Promise<void> {
    this.connected = true;
    this.datasets = datasets;
    AppStorage.setOrCreate('captureUploadOrigin', this.origin);
    this.jobs = await this.client.matchingJobs();
    if (datasets.length > 0) {
      await this.chooseDataset(datasets[0].slug);
    } else {
      this.slug = '';
      this.message = '此身份没有可上传的数据集';
    }
  }

  private async disconnect(): Promise<void> {
    this.working = true;
    this.connected = false;
    this.slug = '';
    this.datasets = [];
    this.folders = [];
    this.trail = [];
    this.jobs = [];
    try {
      await this.client.logout();
      this.message = '已退出登录';
    } catch (error) {
      this.message = '退出登录：' + (error as Error).message;
    } finally {
      this.working = false;
    }
  }

  private async chooseDataset(slug: string): Promise<void> {
    this.working = true;
    this.slug = slug;
    this.trail = [];
    this.folders = [];
    try {
      this.folders = await this.client.folders(slug, null);
      this.message = '';
    } catch (error) {
      this.message = (error as Error).message;
    } finally {
      this.working = false;
    }
  }

  private async openFolder(trail: FolderChoice[]): Promise<void> {
    this.working = true;
    try {
      const children = await this.client.folders(this.slug, trail[trail.length - 1]?.folder_id || null);
      this.trail = trail;
      this.folders = children;
      this.message = '';
    } catch (error) {
      this.message = (error as Error).message;
    } finally {
      this.working = false;
    }
  }

  private selected(): BundleChoice | undefined {
    return this.packages.find((item: BundleChoice) => item.path === this.chosen);
  }

  private folder(): string | null {
    return this.trail[this.trail.length - 1]?.folder_id || null;
  }

  private activeJob(): Job | undefined {
    return this.jobs.find((item: Job) => item.bundle === this.chosen && item.dataset === this.slug &&
      item.folder_id === this.folder() &&
      (item.state === 'local' || item.state === 'pending' || item.state === 'uploading' ||
        item.state === 'finalizing'));
  }

  private async transfer(existing?: Job): Promise<void> {
    if (this.working || this.transferring) {
      return;
    }
    const selected = this.selected();
    if (!existing && (!selected || !selected.purpose)) {
      return;
    }
    this.pauseRequested = false;
    this.transferring = true;
    this.progress = 0;
    try {
      let job: Job;
      if (existing) {
        job = existing;
      } else if (selected) {
        this.message = '正在核对本地文件并计算摘要';
        job = await this.client.prepare(selected.path, this.slug, this.folder(), selected.purpose);
      } else {
        return;
      }
      if (this.pauseRequested) {
        this.message = '已暂停，可继续上传';
        return;
      }
      await this.client.run(job, (label: string, percent: number) => {
        this.message = label;
        this.progress = percent;
      });
    } catch (error) {
      this.message = (error as Error).message;
    } finally {
      await this.refreshJobs();
      this.transferring = false;
    }
  }

  private async cancel(job: Job): Promise<void> {
    this.working = true;
    try {
      await this.client.cancel(job);
      this.message = '已取消上传';
    } catch (error) {
      this.message = (error as Error).message;
    } finally {
      await this.refreshJobs();
      this.working = false;
    }
  }

  private async refreshJobs(): Promise<void> {
    try {
      this.jobs = await this.client.matchingJobs();
    } catch (error) {
      this.message = '本地上传任务读取失败：' + (error as Error).message;
    }
  }

  private jobLabel(job: Job): string {
    if (job.receipt) {
      return '已接收 · ' + job.receipt.published_at + '\n' + job.receipt.capture_id;
    }
    if (job.issue) {
      return job.issue;
    }
    switch (job.state) {
      case 'finalizing': return '校验中';
      case 'failed': return '接收失败';
      case 'canceled': return '已取消';
      case 'expired': return '已过期';
      default: return '可继续';
    }
  }

  build() {
    Column() {
      Row({ space: 14 }) {
        Button('返回', { type: ButtonType.Normal })
          .uploadAction(false)
          .onClick(() => this.getUIContext().getRouter().back())
        Text('采集包上传')
          .fontWeight(FontWeight.Bold)
          .fontSize(22)
          .fontColor($r('app.color.upload_text'))
      }
      .width('100%')
      .padding({ left: 16, right: 16, top: 12, bottom: 12 })
      .backgroundColor($r('app.color.upload_surface'))

      Divider().color($r('app.color.upload_border'))
      Scroll() {
        Column({ space: 16 }) {
          Column({ space: 8 }) {
            Text('服务地址')
              .fontSize(14)
              .fontColor($r('app.color.upload_secondary'))
            TextInput({ placeholder: 'https://', text: this.origin })
              .id('capture-upload-origin')
              .fontColor($r('app.color.upload_text'))
              .placeholderColor($r('app.color.upload_secondary'))
              .caretColor($r('app.color.upload_accent'))
              .backgroundColor($r('app.color.upload_surface'))
              .border({ color: $r('app.color.upload_border'), width: 1 })
              .borderRadius(10)
              .height(48)
              .enabled(!this.connected && !this.working && !this.transferring)
              .onChange((value: string) => this.origin = value)
            if (this.connected) {
              Button('退出登录', { type: ButtonType.Normal })
                .uploadAction(false)
                .enabled(!this.working && !this.transferring)
                .onClick(() => this.disconnect())
            } else {
              if (this.usePassword) {
                Text('用户名')
                  .fontSize(14)
                  .fontColor($r('app.color.upload_secondary'))
                TextInput({ placeholder: '采集账号', text: this.username })
                  .id('capture-upload-username')
                  .fontColor($r('app.color.upload_text'))
                  .placeholderColor($r('app.color.upload_secondary'))
                  .backgroundColor($r('app.color.upload_surface'))
                  .border({ color: $r('app.color.upload_border'), width: 1, radius: 10 })
                  .height(48)
                  .maxLength(128)
                  .enabled(!this.working)
                  .onChange((value: string) => this.username = value)
              }
              Text(this.usePassword ? '密码' : '身份令牌')
              .fontSize(14)
              .fontColor($r('app.color.upload_secondary'))
              .margin({ top: 6 })
              TextInput({ placeholder: this.usePassword ? '输入采集账号密码' : '粘贴短期令牌',
                text: this.usePassword ? this.password : this.token })
              .id('capture-upload-secret')
              .type(InputType.Password)
              .fontColor($r('app.color.upload_text'))
              .placeholderColor($r('app.color.upload_secondary'))
              .caretColor($r('app.color.upload_accent'))
              .backgroundColor($r('app.color.upload_surface'))
              .border({ color: $r('app.color.upload_border'), width: 1 })
              .borderRadius(10)
              .height(48)
              .enabled(!this.working && !this.transferring)
              .onChange((value: string) => {
                if (this.usePassword) {
                  this.password = value;
                } else {
                  this.token = value;
                }
              })
              Row({ space: 10 }) {
                Button('登录', { type: ButtonType.Normal })
                  .uploadAction(true)
                  .enabled(!this.working && (this.usePassword
                    ? this.username.trim().length > 0 && this.password.length > 0 : this.token.length > 0))
                  .onClick(() => this.connect())
                Button(this.usePassword ? '使用短期令牌' : '使用密码', { type: ButtonType.Normal })
                  .uploadAction(false)
                  .enabled(!this.working)
                  .onClick(() => {
                    this.password = '';
                    this.token = '';
                    this.usePassword = !this.usePassword;
                  })
              }
            }
          }
          .width('100%')
          .alignItems(HorizontalAlign.Start)

          if (this.connected && this.datasets.length > 0) {
            Text('目标数据集')
              .fontWeight(FontWeight.Medium)
              .fontColor($r('app.color.upload_text'))
            Select(this.datasets.map((item: DatasetChoice): SelectOption => ({ value: item.title })))
              .selected(this.datasets.findIndex((item: DatasetChoice) => item.slug === this.slug))
              .value(this.datasets.find((item: DatasetChoice) => item.slug === this.slug)?.title || '')
              .fontColor($r('app.color.upload_text'))
              .backgroundColor($r('app.color.upload_surface'))
              .optionFontColor($r('app.color.upload_text'))
              .selectedOptionFontColor($r('app.color.upload_text'))
              .menuBackgroundColor($r('app.color.upload_surface'))
              .border({ color: $r('app.color.upload_border'), width: 1 })
              .width('100%')
              .enabled(!this.working && !this.transferring)
              .onSelect((index: number) => this.chooseDataset(this.datasets[index].slug))
            Text('目标目录 · ' + (this.trail.map((item: FolderChoice) => item.name).join(' / ') || '根目录'))
              .fontColor($r('app.color.upload_secondary'))
            if (this.trail.length > 0) {
              Button('上一级', { type: ButtonType.Normal })
                .uploadAction(false)
                .enabled(!this.working && !this.transferring)
                .onClick(() => this.openFolder(this.trail.slice(0, -1)))
            }
            ForEach(this.folders, (item: FolderChoice) => {
              Button(item.name, { type: ButtonType.Normal })
                .uploadAction(false)
                .enabled(!this.working && !this.transferring)
                .onClick(() => this.openFolder([...this.trail, item]))
            }, (item: FolderChoice) => item.folder_id)
          }

          Text('本地采集').fontWeight(FontWeight.Medium).fontColor($r('app.color.upload_text'))
          if (this.scanning) {
            Text('正在读取已落盘的采集包').fontColor($r('app.color.upload_secondary'))
          } else if (this.packages.length === 0) {
            Text('还没有本地采集包').fontColor($r('app.color.upload_secondary'))
          } else {
            Select(this.packages.map((item: BundleChoice): SelectOption => ({ value: item.title })))
              .selected(this.packages.findIndex((item: BundleChoice) => item.path === this.chosen))
              .value(this.selected()?.title || '')
              .fontColor($r('app.color.upload_text'))
              .backgroundColor($r('app.color.upload_surface'))
              .optionFontColor($r('app.color.upload_text'))
              .selectedOptionFontColor($r('app.color.upload_text'))
              .menuBackgroundColor($r('app.color.upload_surface'))
              .border({ color: $r('app.color.upload_border'), width: 1 })
              .width('100%')
              .enabled(!this.working && !this.transferring)
              .onSelect((index: number) => this.chosen = this.packages[index].path)
            if (this.selected()?.issue) {
              Text(this.selected()?.issue || '').fontColor($r('app.color.upload_error'))
            }
            if (this.activeJob()) {
              Button('继续现有任务', { type: ButtonType.Normal })
                .uploadAction(true)
                .enabled(!this.working && !this.transferring)
                .onClick(() => this.transfer(this.activeJob()))
            } else {
              Button(this.selected()?.purpose === 'diagnostic' ? '上传诊断' : '上传归档', { type: ButtonType.Normal })
                .uploadAction(true)
                .enabled(this.connected && this.slug.length > 0 && !!this.selected()?.purpose &&
                  !this.working && !this.transferring)
                .onClick(() => this.transfer())
            }
          }
          if (this.transferring || this.progress > 0) {
            Progress({ value: this.progress, total: 100, type: ProgressType.Linear })
              .color($r('app.color.upload_accent'))
              .backgroundColor($r('app.color.upload_border'))
              .width('100%')
            Text('服务端已核验 ' + this.progress + '%').fontColor($r('app.color.upload_secondary'))
          }
          if (this.transferring) {
            Button('暂停', { type: ButtonType.Normal }).uploadAction(false).onClick(() => this.pauseTransfer())
          }
          if (this.message) {
            Text(this.message).width('100%').fontColor($r('app.color.upload_text'))
          }
          if (this.jobs.length > 0) {
            Text('上传任务').fontWeight(FontWeight.Medium).fontColor($r('app.color.upload_text'))
            ForEach(this.jobs, (job: Job) => {
              Column({ space: 6 }) {
                Text(job.bundle.substring(job.bundle.lastIndexOf('/') + 1) + ' · ' + job.dataset)
                  .fontSize(14)
                  .fontColor($r('app.color.upload_text'))
                Text(this.jobLabel(job)).fontSize(13).fontColor($r('app.color.upload_secondary'))
                if (job.state === 'local' || job.state === 'uploading' || job.state === 'pending' ||
                  job.state === 'finalizing') {
                  Row({ space: 10 }) {
                    Button('继续', { type: ButtonType.Normal })
                      .uploadAction(false)
                      .enabled(!this.working && !this.transferring)
                      .onClick(() => this.transfer(job))
                    if (job.state !== 'finalizing') {
                      Button('取消任务', { type: ButtonType.Normal })
                        .uploadAction(false)
                        .enabled(!this.working && !this.transferring)
                        .onClick(() => this.cancel(job))
                    }
                  }
                }
              }
              .width('100%')
              .alignItems(HorizontalAlign.Start)
              .padding(12)
              .backgroundColor($r('app.color.upload_surface'))
              .border({ color: $r('app.color.upload_border'), width: 1 })
              .borderRadius(10)
            }, (job: Job) => job.client_upload_id + job.state)
          }
        }
        .width('100%')
        .alignItems(HorizontalAlign.Start)
        .padding({ left: 16, right: 16, top: 16, bottom: 30 })
      }
      .align(Alignment.TopStart)
      .layoutWeight(1)
      .width('100%')
    }
    .width('100%')
    .height('100%')
    .backgroundColor($r('app.color.upload_background'))
  }
}
