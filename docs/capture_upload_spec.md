# 采集数据上传、存储与目录管理规范

**版本 v0.2 · 2026-12-12 · 2026-12-16 更新 v1.3 准入/目录阶段字段/导出元数据 · 接口已实现（`capture_api/`）**

适用范围为 HarmonyOS 采集包落盘后的上传、接收校验、归档、浏览、整理与原包下载。接口版本为 `/v1`，采集包支持无细节阶段的 `gsplat_arengine_capture_v1.2` 与含细节阶段的 `gsplat_arengine_capture_v1.3`。

## 1. 目标与部署边界

一次采集生成一个独立的采集包。用户选择数据集和目录后上传，网络中断可以续传。管理端用同一套 API 浏览目录、预览图片、核对元数据、移动记录和取回原包。**收到回执的条件是原文件已核验并写入 MinIO，且 PostgreSQL 发布事务已提交。** 进度达到 100% 时仍可能处于校验中。

```text
HarmonyOS App ──┐
                ├── HTTPS ── Capture API ──┬── PostgreSQL / usd / capture
目录管理端 ──────┘                          └── MinIO / simready-capture
                                  后台任务 ─── 校验、发布、预览、对账
```

| 组件 | 职责 |
|---|---|
| App | 从已关闭的本地包生成文件清单，持久化上传任务，按文件重试，保存回执 |
| Capture API | 认证与数据集授权、任务分配、流式接收、目录查询和下载。后台任务可先与 API 同机运行 |
| MinIO | 保存原始字节、暂存对象和可再生成的预览与说明文件 |
| PostgreSQL | 管理目录、文件与对象键映射、任务进度、发布可见性和回执。列表与统计直接查询数据库 |

**实现状态**　下文的 `capture` schema、上传/校验/发布/目录/下载接口与后台任务已在 `capture_api/` 实现，单进程 `gunicorn` 与独立工作进程的部署方式、凭据和当前 VPS 入口见[部署与联调](capture_upload_deploy.md)。`capture_api/test_integration.py` 包含不依赖 PostgreSQL/MinIO 的准入与投影单测，完整集成用例在隔离的数据库与桶上运行。数据集、目录、成员和测试桶权限由部署步骤创建与核实。项目同时保留 `scripts/receive_capture.ps1` 的 HDC 导出路径。

首版在同一 VPS 上由 API 代理文件流，客户端只连接 HTTPS 入口。MinIO 和 PostgreSQL 仅供服务端访问。第二轮两份真机样本分别约 18.4 MB 和 27.8 MB，且由独立图片组成，首版按文件续传，单个中断文件从头重传。

## 2. 从用户目录到对象键

### 2.1 管理端所见

```text
arengine-objects  /  物体采集                         [上传]  [新建目录]
├─ 全部采集
├─ 桌面物体
│  ├─ 音箱       ← 当前目录
│  └─ 容器
├─ 上传任务
├─ 中止诊断
└─ 回收站

物体采集 / 桌面物体 / 音箱                            [筛选]  [移动]
[封面]  音箱 01    41 帧    18.41 MB    覆盖 15/36    评级 C    已接收
```

`桌面物体/音箱` 是用户建立的逻辑目录。“全部采集”“上传任务”“中止诊断”“回收站”是筛选视图。将“音箱 01”移到“容器”只更新数据库中的 `folder_id`，文件、回执和下载地址保持有效。示例界面用本地短包说明字段，未在服务器创建这些记录。

### 2.2 MinIO 布局

数据集入口借鉴 [Hugging Face 数据集卡片](https://huggingface.co/docs/hub/datasets-cards) 的 `README.md`，借鉴 [LeRobotDataset v3](https://huggingface.co/docs/lerobot/lerobot-dataset-v3) 的 `meta/` 与 `data/` 分层。这里每个采集包都可单独下载，文件格式遵循本项目采集契约。

```text
simready-capture/
├── datasets/
│   └── arengine-objects/
│       ├── README.md
│       ├── meta/
│       │   └── info.json
│       ├── data/
│       │   └── <capture_id>/
│       │       ├── manifest.json
│       │       ├── frames.jsonl
│       │       ├── images/frame_000000.jpg
│       │       ├── depth/frame_000000.png          可选
│       │       ├── confidence/frame_000000.png     可选
│       │       └── imu.csv                         可选
│       ├── diagnostics/
│       │   └── <capture_id>/                       中止包，保持包内相对路径
│       └── previews/
│           └── <capture_id>/
│               ├── cover.jpg
│               └── thumbs/frame_000000.jpg
└── uploads/
    └── <upload_id>/<file_id>/<attempt_id>          私有暂存对象
```

- `dataset_id` 为数据库 UUID。`slug` 为不可变的外部标识，例如 `arengine-objects`，匹配 `^[a-z0-9]+(-[a-z0-9]+)*$`。标题与描述可改。用户目录名、设备名、用户输入的采集标题都不参与对象键拼接。
- `capture_id` 是服务端分配的 UUID。设备 `manifest.session_id` 原样映射为 `source_session_id`，允许不同设备重名。`upload_id` 标识一次服务端任务，`file_id` 标识该任务中的一个原始文件。所有对象键由服务端生成。
- 最终键为 `datasets/{slug}/{area}/{capture_id}/{path}`。`area` 由服务端核对清单状态后确定，正常包用 `data`，中止包用 `diagnostics`。`path` 取第 3 节规定的原始相对路径。对象键不含桶名和前导斜杠。
- `README.md` 由数据集标题、说明和格式说明生成。`meta/info.json` 包含 `layout_version`、`slug`、`title`、`schema_version`、`schema_versions`、`capture_profile`、`generated_at` 和正常包统计（不含中止诊断包计数）。`schema_versions` 升序列出该数据集已发布且未删除的完成包（与正常包统计、`capture_count` 同口径，不含中止诊断包）实际使用的 `schema_version`；`schema_version` 取其中最新（最高）版本。已知版本顺序为 v1.1 < v1.2 < v1.3，未知版本排在已知版本之后并按字典序；仅有 v1.2 包时为 v1.2，含任一 v1.3 包时为 `gsplat_arengine_capture_v1.3`；尚无已发布完成包时 `schema_version=null`、`schema_versions=[]`。两者由数据库异步导出，可重建，允许滞后。实时目录、权限和回执以数据库为准。

## 3. 采集包准入与完整性

实现基线为 `docs/single_source_v2.md`、[采集契约 v1.3](capture_contract_v1.3.md)、`entry/src/main/cpp/src/capture/capture_writer.cpp` 和 `scripts/validate_capture.py`。接口 v1 要求 `manifest.json` 的 `capture_profile=single_source_v2`，且 `schema_version` 为 `gsplat_arengine_capture_v1.2`（无细节阶段）或 `gsplat_arengine_capture_v1.3`（整体 + 细节两阶段）。单独传递版本号不足以确定采集配置。

### 3.1 何时可以上传

| 本地情况 | 上传入口 | 服务端接收条件与去向 |
|---|---|---|
| 已收尾，`status=completed` | 常规上传，`purpose=archive` | 严格完整性检查通过后进入正常目录，允许 C 级短包 |
| 已收尾，`status=aborted` | 用户明确选择“上传诊断”，`purpose=diagnostic` | 通过诊断结构检查后仅进入中止诊断。保留 `error` 与可用的 `stop_tracking_reason` |
| 正在写入、`recording`、缺失最终清单或日志损坏 | 不进入上传队列 | 保留本地文件并显示具体原因。禁止截断日志、补帧或改写采集状态 |

App 当次采集需等待写入器结束，`draining` 和 `finishing` 期间禁止扫描。历史包从 `manifest.json` 与 `frames.jsonl` 所在层读取，确认没有活跃写入器。不要从设备目录名、时间后缀或 HDC 导出目录推断采集模式和唯一性。

v1.3 包在细节阶段失跟、时间跳变、格式变化或写入失败时整包为 `aborted`（包括已完成的整体帧），只能按 `purpose=diagnostic` 上传，不能走常规归档；`completed` 的 v1.3 包按常规归档接收。

### 3.2 原文件集合

| 相对路径 | 约束 |
|---|---|
| `manifest.json` | UTF-8 清单，保留原始字节。上传目的必须和 `status` 匹配 |
| `frames.jsonl` | 按换行提交，一行一个 JSON 对象，最后一行也要有换行。`frame_id` 从 0 连续递增 |
| `images/frame_NNNNNN.jpg` | 每帧一个 `image_path`，六位十进制编号对应 `frame_id` |
| `depth/frame_NNNNNN.png` | `depth_path` 非空时必需，毫米单位、16 位无符号 PNG |
| `confidence/frame_NNNNNN.png` | `confidence_path` 非空时必需，8 位 PNG，必须同时存在对应深度 |
| `imu.csv` | `imu_spec.present=true` 时必须提供且 `imu_spec.path=imu.csv` |

客户端按引用生成文件集合，排除缓存、导出外层目录、`.tmp`、`.part` 与未声明文件。服务端只接收表内路径，逐项核对引用集合与上传清单完全相等。拒绝绝对路径、反斜杠、空段、点段、符号链接、重名、越界引用和重复帧文件。禁止把任意本地目录递归上传。无深度时无需创建空目录或占位文件。

### 3.3 服务端校验规则

1. 所有文件先核对实际字节数与 SHA-256，按已验证路径还原临时只读包。限制文件数、单文件与整包大小、图像解码像素和临时空间。JSON 解析拒绝重复键和非有限数。纳秒时间戳以 64 位整数处理，API 向前端返回十进制字符串或 `null`。
2. 常规接收调用与本地校验器一致的严格完整性检查，并按版本记录校验类型：v1.2 包为 `strict-v1-2`（等价 `python -B scripts/validate_capture.py <bundle> --strict-v1-2`），v1.3 包为 `strict-v1-3`（同一校验器按 `schema_version` 走 v1.3 阶段校验路径）；其他版本（如 v1.1、未知或读取不到 `schema_version`）以及校验器自身抛出未预期异常时记录 `unknown`，不得回退记为 `strict-v1-2`。v1.3 包在 `manifest.schema_version` 为 v1.3 时即按 v1.3 统计归类，即使校验器在处理中因异常失败也按已登记清单的 schema 归类。要求 `error=null`、帧行数等于 `num_frames`、`capture_stats.frames` 和 `capture_stats.frames_enqueued`，且大于零，`writer_discarded=0`；v1.3 包还校验 `capture_phases` 与帧阶段归属、各阶段帧数与覆盖、阶段锚点及顶层/阶段统计一致性。保存 `validation.validator_version`（当前 `capture-v1.1+single_source_v2+v1.3`）、校验类型、结果、错误与警告摘要。`--capture-quality` 仅用于独立质量评估，评级和覆盖率单独展示；对 v1.3 包评估时额外要求细节阶段 `ready=true` 且候选清晰率 ≥0.80（候选数 > 0 时）。**归档准入只要求严格完整性**：已进入细节阶段但细节 0 帧或 `detail.ready=false` 的 v1.3 包仍可通过严格校验并按完成包发布（`status=completed`），其细节状态由目录接口与页面展示，不因此改变归档准入或顶层评级。
3. 诊断接收单独实现结构检查。要求 `aborted`、日志全部可解析、`num_frames=capture_stats.frames=行数`，逐行验证帧号、时间戳、位姿结构、引用文件、图像解码与尺寸，按声明检查 IMU。允许零帧配空日志，此时无封面。若只读到部分有效前缀，整包拒收并指出断点。`--inspect-interrupted` 正常扫描也返回 1，只用于排查，服务端须读取结构化检查结果。
4. 原文件不重新序列化、不转码、不覆盖。采集时未记录的时间戳和中断原因保留空值。设备支持深度、用户启用深度和本包实际含深度分别建模。预览、回执、校验结果均存于原包之外。

### 3.4 版本与阶段

| `schema_version` | 内容 | 服务端校验类型 | 准入说明 |
|---|---|---|---|
| `gsplat_arengine_capture_v1.2` | 无细节阶段 | `strict-v1-2` | 与既有 v1.2 包一致，按原规则接收 |
| `gsplat_arengine_capture_v1.3` | 整体 + 细节两阶段，含 `capture_phases` 与 `max_total_frames` | `strict-v1-3` | 进入细节阶段后整包升级为 v1.3，同一校验器按版本走对应检查 |

- 两种版本的 `capture_profile` 都必须为 `single_source_v2`。接口 v1 准入仅接受 v1.2 与 v1.3；本地校验器同时接受 v1.1、v1.2、v1.3，v1.1/v1.2 走原校验路径。
- 服务端记录的校验类型取值为 `strict-v1-2`（v1.2 归档）、`strict-v1-3`（v1.3 归档）、`diagnostic`（诊断上传通过或失败）与 `unknown`（其他/缺失版本或校验器未预期失败）；`validation` 为 JSONB，无额外数据库枚举约束。
- v1.3 包顶层 `mode_config`、`scene_anchors`、`quality_summary` 只描述整体阶段；`num_frames` 与 `capture_stats.frames` 为两阶段总帧数；`capture_phases` 按 `overall`、`detail` 顺序给出各阶段配置、帧号范围、统计、覆盖、`ready` 与锚点。目录列表的 `grade` 仍取 `quality_summary.grade`（仅整体阶段），不因细节阶段变化。
- **细节阶段可见性**：v1.3 包即使细节阶段 `frames=0` 或未达标也会按完成包归档；目录接口为列表和详情提供 `schema_version`、`detail_started`、`detail_frames`、`detail_ready`、`detail_cells_hit`、`detail_cells_total`、`detail_target_frames`、`detail_max_frames` 摘要。v1.2 包返回 `detail_started=false`、其余 detail 字段为 `null`；v1.3 包返回 `detail_started=true` 与 `capture_phases[detail]` 的实际值（0 帧时 `detail_ready=false`）。目录只读取 `manifest` 中所列阶段字段，不把细节阶段混入顶层 `grade`/`coverage`。
- **重建端识别**：v1.3 包中整体帧缺省 `capture_phase` 即 `overall`，细节帧带 `capture_phase=detail` 与阶段内 `phase_frame_id`。整体帧与细节帧的距离带、覆盖定义和锚点不同，重建/训练端需按阶段识别并分别使用对应阶段锚点，不能把两阶段帧混作同一环绕。**本规范不表示重建流水线已支持阶段识别或已修改**；相关改造需另行实施与验收。

## 4. PostgreSQL 映射

在 `usd` 数据库内使用独立的 `capture` schema。表名在 SQL 中带上 schema，迁移角色与运行角色分离，显式授予权限。参考 [PostgreSQL Schemas](https://www.postgresql.org/docs/current/ddl-schemas.html)。

| 表 | 关键字段 | 约束与用途 |
|---|---|---|
| `capture.datasets` | `dataset_id, slug, title, description, revision` | 主键 `dataset_id`，`slug` 全局唯一。`revision` 用于目录缓存与快照刷新 |
| `capture.members` | `dataset_id, subject_id, role` | 两个 ID 联合主键，外部身份映射到数据集成员 |
| `capture.folders` | `folder_id, dataset_id, parent_id, name, version` | `parent_id=null` 表示一级目录。同一父目录下名称唯一，根层也须唯一 |
| `capture.sessions` | `capture_id, dataset_id, folder_id, title, source_session_id, capture_status, captured_at, mode, num_frames, grade, total_bytes, manifest, integrity_state, published_at, deleted_at, version` | 一次采集一行。`folder_id=null` 为根目录。`manifest` 用 JSONB 保存可查询副本，原文以 MinIO 为准 |
| `capture.uploads` | `upload_id, capture_id, subject_id, client_upload_id, purpose, request_hash, inventory_sha256, state, expires_at, lease_token, lease_until, last_error, validation, receipt` | `capture_id` 唯一，`(subject_id, client_upload_id)` 唯一。创建参数冻结，`receipt` 在发布事务内一次写入 |
| `capture.files` | `file_id, capture_id, path, kind, frame_id, size_bytes, sha256, staging_key, verified_at, object_key` | `(capture_id, path)` 唯一。预期大小和摘要不可改，`staging_key` 指向核验成功的尝试，最终 `object_key` 非空时唯一 |
| `capture.previews` | `capture_id, state, cover_key, source_frame_id, attempts, next_retry_at, last_error` | 每包一行，记录派生任务。缩略图按 `frame_id` 定位 |

- 任务创建时以一个事务写入 `sessions`、`uploads` 与全量 `files`，此时 `published_at=null`。采集字段在服务端读取原件后填充。默认标题取 `source_session_id`，`mode` 取 `capture_mode`。`captured_at` 取 `created_at_utc`，接收时间取服务器 `published_at`，统一存为 `timestamptz`。`total_bytes` 仅汇总原包字节。
- `sessions.capture_status` 取原包 `status`，`uploads.state` 表达传输结果，`grade` 取 `quality_summary.grade`。`validation` 保存 `kind, validator_version, result, warnings, errors`；`kind` 为 `strict-v1-2`、`strict-v1-3`、`diagnostic` 或 `unknown`（见 3.4 节）。诊断通过时 `kind=diagnostic`，不产生严格校验通过的结论。
- `integrity_state` 在发布时设置为 `verified`。后续发现原件丢失或摘要不符时改为 `damaged`，在列表显著标注，并在重新核验通过前阻止下载。历史回执只证明接收时的结果。
- 目录父子及采集归属使用含 `dataset_id` 的复合外键，禁止跨数据集关联。在数据集级串行处理目录结构修改，事务中检查祖先链，防止并发移动形成环。同级名称去首尾空白并做 Unicode NFC 规范化后比较，禁止空名、点段和路径分隔符。
- 普通列表要求 `published_at IS NOT NULL`、`deleted_at IS NULL`、`capture_status='completed'`。诊断列表切换到 `aborted`。回收站只列已发布且已软删除的记录。所有查询均按用户有权访问的数据集限定。统计沿用同一组条件。
- 目录分页建立 `(dataset_id, folder_id, capture_status, captured_at DESC, capture_id DESC)` 的在库记录索引，跨目录浏览另建去掉 `folder_id` 的索引。后台任务按 `(state, lease_until)` 找回超时工作，文件按 `(capture_id, kind, frame_id)` 获取帧序列。

## 5. 上传接口与断点续传

### 5.1 创建任务

App 调用 `POST /v1/datasets/{slug}/uploads` 创建任务。首次点击上传时生成并持久化 UUID `client_upload_id`，与当前登录身份、目标数据集、目录和原包清单一起保存。在首次请求超时或重启后复用该 ID。以下为单帧无 IMU 的合成协议示例，摘要为演示值。

```json
{
  "client_upload_id": "f480e807-9a07-40a1-8d57-48327fdc5df5",
  "folder_id": null,
  "purpose": "archive",
  "files": [
    {
      "path": "manifest.json",
      "size_bytes": 10000,
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    {
      "path": "frames.jsonl",
      "size_bytes": 2030,
      "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    },
    {
      "path": "images/frame_000000.jpg",
      "size_bytes": 435000,
      "sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
    }
  ]
}
```

文件摘要为原始字节 SHA-256 的 64 位小写十六进制文本。`size_bytes` 用非负整数字节数，只有零帧诊断日志允许为 0。`inventory_sha256` 在两端按下列规则独立计算，文件顺序不影响结果。

```text
按 path 的 ASCII 字节升序排列，每个文件生成一行
path + TAB + size_bytes 的无前导零十进制文本 + TAB + sha256 + LF
串联全部行，保留末尾 LF，取 UTF-8 字节的 SHA-256，编码为小写十六进制
```

服务端对 `slug`、`folder_id`（根用 `root`）、`purpose`、`inventory_sha256` 依次以 LF 连接，不加末尾换行，取 UTF-8 字节的 SHA-256 作为 `request_hash`。UUID 统一为带连字符的小写文本。首次创建返回 `201`。同一身份、同一客户端 ID、同一请求摘要返回原任务及当前进度 `200`，摘要不同返回 `409 IDEMPOTENCY_CONFLICT`。同一包主动传到另一个数据集须另建任务。重放请求始终重新鉴权。

```json
{
  "upload_id": "c60ce775-fdc7-4450-b999-c556b86522bc",
  "capture_id": "da5eabb4-2ad1-41d5-a576-b598b3957cad",
  "state": "pending",
  "expires_at": "2026-12-13T05:00:00Z",
  "verified_bytes": 0,
  "total_bytes": 447030,
  "files": [
    {"file_id": "2cbf54a6-d60f-46c6-9279-14b0c3fc552d", "path": "manifest.json", "verified": false},
    {"file_id": "25802408-5ed8-4dcc-b9ab-093224d35c15", "path": "frames.jsonl", "verified": false},
    {"file_id": "592224bc-c7da-45b1-b741-ff5bd689d98a", "path": "images/frame_000000.jpg", "verified": false}
  ]
}
```

### 5.2 传输与完成

| 接口 | 行为与返回 |
|---|---|
| `GET /v1/uploads/{upload_id}` | 返回创建响应中的任务字段、逐文件核验状态、可用的 `last_error` 和 `receipt`。已发布时 `expires_at=null` |
| `PUT /v1/uploads/{upload_id}/files/{file_id}` | `Content-Type: application/octet-stream`，`Content-Length` 等于登记大小，正文为原字节。通过后返回 `200` 和 `file_id, verified, verified_bytes`，字节数为整项任务已核验的合计。同文件重复成功不累计进度 |
| `POST /v1/uploads/{upload_id}/complete` | 缺文件返回 `409 FILES_MISSING` 与缺失 ID。首次受理及处理中返回 `202` 与状态查询地址，已接收返回 `200` 与原回执 |
| `POST /v1/uploads/{upload_id}/cancel` | 仅开放给 `pending/uploading`，重复取消返回 `200`，校验中或已接收返回 `409` |

App 在采集线程之外计算摘要和发送文件。首次优先传清单与日志。每次恢复先查任务，仅传 `verified=false` 的文件。进度按服务器已验证字节数除以总字节数计算。网络超时先查询再重试，退避并加随机抖动。若本地文件已变化，停止本次任务并保留原错误，重新建立清单后才能发起新任务。

**回执示例**　以下对应前面的合成清单。客户端核对任务 ID、采集 ID、文件数、总字节数和清单摘要，持久化回执后显示“已接收”。接收成功保留手机原件。

```json
{
  "upload_id": "c60ce775-fdc7-4450-b999-c556b86522bc",
  "capture_id": "da5eabb4-2ad1-41d5-a576-b598b3957cad",
  "dataset": "arengine-objects",
  "state": "received",
  "capture_status": "completed",
  "file_count": 3,
  "total_bytes": 447030,
  "inventory_sha256": "d64ab2246f326741bca6fba089de0059a4bd69bb45cdcfba5a8ce297cf98dea0",
  "published_at": "2026-12-12T05:03:21Z"
}
```

### 5.3 状态和错误

| `uploads.state` | 含义 | 可转入 |
|---|---|---|
| `pending` | 已登记，尚无已验证文件 | `uploading / canceled / expired` |
| `uploading` | 首次文件核验已通过，仍可传输或补传 | `finalizing / canceled / expired` |
| `finalizing` | 清单冻结，后台校验和发布，暂时性故障在本态重试 | `received / failed` |
| `received` | 发布事务成功，回执可查 | 终态，预览失败不改变此状态 |
| `failed` | 包结构或最终对象冲突等不可自行恢复的错误 | 终态，保留原因和排查记录 |
| `canceled / expired` | 用户取消或超过服务端公布的上传期限 | 终态，重新上传用新的客户端 ID |

错误体统一为 `{code, message, retryable, request_id, details}`。异步校验错误通过任务的 `last_error` 返回相同结构。`details` 可含相对路径、帧号和缺失文件 ID，避免暴露内部地址与堆栈。

| HTTP | 代表性情况 | 客户端动作 |
|---|---|---|
| `400 / 413` | 路径或结构非法、超出配置限额 | 展示被拒字段或限额，修正后再提交 |
| `401 / 403 / 404` | 登录失效、缺权限、资源不存在或不属于当前可见范围 | 更新登录或停止，禁止跨用户续传 |
| `409 / 410` | 参数冲突、缺文件、状态冲突或任务已过期 | 按错误码查询任务、补传或新建 |
| `422` | 本次 PUT 长度或摘要与登记值不符 | 保持未核验，复核本地字节再重传 |
| `429 / 503` | 被限流或依赖暂不可用 | 尊重 `Retry-After` 并按原任务重试 |

## 6. MinIO 与 PostgreSQL 如何保持一致

**同步粒度分两层。** 每个文件通过校验后，数据库立即保存续传进度。整包通过校验且所有最终对象可读后，数据库一次发布目录记录和回执。MinIO 请求放在数据库事务外，业务可见性由短事务控制。参考 [PostgreSQL Transactions](https://www.postgresql.org/docs/current/tutorial-transactions.html)。

```mermaid
sequenceDiagram
    participant A as App
    participant S as API 与后台任务
    participant P as PostgreSQL
    participant M as MinIO
    A->>S: 创建任务，提交预期文件清单
    S->>P: 幂等登记任务、采集与文件
    S-->>A: 返回 ID 和已有进度
    loop 仅上传未验证文件
        A->>S: PUT 原文件
        S->>M: 流式写入独立暂存键
        S->>P: 字节与摘要匹配后登记暂存键
        S-->>A: 返回已验证字节数
    end
    A->>S: complete
    S->>P: 检查齐套，冻结任务并置为 finalizing
    S-->>A: 202，查询任务状态
    S->>M: 读取已登记暂存对象，校验整包
    S->>M: 写入最终键，逐个核对原件
    S->>P: 单次事务发布目录、回执与预览任务
    A->>S: GET 任务状态
    S-->>A: received 与回执
```

1. **单文件接收。** 每次 PUT 使用新的 `attempt_id`。流式计算实际大小与 SHA-256，确认对象写入成功且摘要匹配后，在短事务内锁定上传任务并复核状态，登记该文件的首个成功暂存键。重复请求只认可相同内容，后到请求不得改写已登记键。若任务已冻结或取消，迟到的写入留给暂存清理。禁止用 ETag 代替协议摘要。
2. **冻结。** `complete` 与文件登记使用相同的行锁，检查文件齐全才改为 `finalizing`。该状态本身就是持久化待办，服务重启后可继续扫描。工作进程领取有期限的 `lease_token`，长任务续租，租约过期后由其他进程接管。只有持有当前有效租约的进程能提交结果。
3. **生成最终对象。** 仅从数据库登记的暂存键读取，重新核对摘要并执行第 3 节校验。按确定的最终键写入，使用“仅新建”写入语义。目标已存在时读回核对大小与 SHA-256，一致则跳过，不一致则停止并报告 `OBJECT_CONFLICT`，禁止覆盖。每个最终对象都须读回验证。部署测试必须验证所用 MinIO 版本与客户端的并发写入行为。
4. **发布。** 在同一个 PG 事务中核对租约、授权和目录，写入原文件最终键、清单摘要与采集字段，设置 `published_at`，保存回执并置 `received`，登记预览待办并递增数据集 `revision`。无图诊断的预览状态为 `none`。提交后才能被目录和下载接口看到。对象通知可触发对账，单个对象到达无权宣布收齐。
5. **故障恢复。** MinIO 写到一半、PG 提交失败或回包丢失时，按 `upload_id` 先查状态。已接收则重放回执，仍在发布则续做缺项。短时网络故障保留 `finalizing` 并退避，连续失败告警。永久校验错误转 `failed` 并记录可定位的原因，不发布目录条目。

| 对账情形 | 处理要求 |
|---|---|
| 已登记的暂存文件丢失 | 排除暂时性故障。冻结前锁定任务，撤销相应核验标记并通知补传。冻结后优先核对已写的最终副本，若两处均缺失则转 `failed`，提示重新发起 |
| 上传者取消或超时 | 原子地转到终态，拒绝继续登记。仅清理过保留期且没有活动写入的暂存对象 |
| 存在未登记的上传尝试 | 给写入和提交留出宽限期，复查任务及文件引用后清理。活跃任务已登记的暂存键必须保留 |
| 发布已经成功或校验永久失败 | 成功后异步回收暂存对象，保留文件摘要、最终键与回执。失败任务的暂存文件超过排查保留期后清理，保留失败摘要 |
| 最终键存在，目录没有发布 | 先按 `capture_id` 查找未完成任务，能安全续做则继续。无归属或有冲突时隔离报告，禁止自动导入或删除 |
| 在库原件缺失或与摘要不符 | 标记完整性异常，告警并阻止损坏下载，从独立备份核验恢复。保留历史回执 |
| 缩略图或数据集说明丢失 | 从原图或数据库重新生成，不改变原包或回执 |

## 7. 目录、预览与下载 API

### 7.1 浏览与管理

以下路径均以 `/v1` 开头。数据集权限分为 `viewer`（浏览与下载）、`uploader`（另可上传和管理自己的任务）、`manager`（另可管理本数据集的目录、采集与成员）。同一套鉴权适用于列表、详情、诊断、预览和下载。首个数据集与管理员通过部署初始化创建。

| 方法与路径 | 约定 |
|---|---|
| `GET /datasets`、`GET /datasets/{slug}` | 返回可见数据集、说明和正常包统计，包括包数、帧数、总字节与最近接收时间。中止包单独计数 |
| `PATCH /datasets/{slug}` | 更新标题或说明，保留 `slug`，触发说明文件刷新 |
| `GET /datasets/{slug}/folders` | 以 `parent_id=root` 或目录 UUID 查询直接子目录，返回 ID、名称、父 ID、版本、直属采集数及面包屑 |
| `POST /datasets/{slug}/folders` | 提交 `parent_id, name`。根目录写入时用 JSON `null`，同级重名返回 `409` |
| `PATCH /folders/{folder_id}`、`DELETE /folders/{folder_id}` | 改名、同数据集移动或删除空目录。存在子目录、在库包、回收站记录或活动上传均返回 `409` |
| `GET /datasets/{slug}/uploads` | 展示任务状态、已验证字节、总字节、错误和恢复入口。上传者只看本人，管理者可查看本数据集 |
| `GET /datasets/{slug}/captures` | `view=library` 为默认，也可选 `diagnostics` 或 `trash`。`folder_id=root` 只看根层，指定 UUID 只看该目录，省略则跨目录。每项除目录摘要外还返回包格式与细节阶段字段（见 3.4 节） |
| `GET /captures/{capture_id}` | 返回目录、标题、采集摘要、完整性状态、校验结果、预览状态、回执，以及 3.4 节的 `schema_version` 与细节阶段字段；`coverage` 的 `goal` 由 `mode_config.coverage_goal` 的 `sector_count × elevation_layers` 得出（若带 `cells_required` 则优先），无法得出时为 `null` |
| `PATCH /captures/{capture_id}` | 修改显示标题或 `folder_id`。移动到根层传 `null`。不可更改原始清单或数据集 |
| `DELETE /captures/{capture_id}`、`POST /captures/{capture_id}/restore` | 软删除至回收站或恢复到原目录。回收站仅管理者可见，恢复前禁用媒体读取。首版不提供物理删除原件的接口 |

每个目录或采集记录返回 `version`，修改、删除或恢复已有记录时用 `If-Match` 传回版本，过期返回 `412` 并重新加载。移动目录、修改归属和删除目录要与新任务登记互斥检查。终态未发布任务解除目录占用，保留原始请求摘要供幂等重放。目录结构、显示内容或统计变更与 `revision` 递增在同一事务完成。

采集列表支持 `mode`、`grade`、`from`、`to` 和标题或源会话 ID 搜索。时间按 UTC 左闭右开。按 `captured_at DESC, capture_id DESC` 键集分页，返回 `items, next_cursor`。游标绑定数据集、筛选条件与排序位置。首屏只取摘要和封面地址，禁止每页扫描对象桶。

例如，列表请求 `GET /v1/datasets/arengine-objects/captures?view=library&mode=object&grade=C` 会查找此数据集所有目录下评级 C 的物体采集。进入“音箱”时再带上该目录的 `folder_id`，面包屑由父级关系生成。

### 7.2 预览与原包

| 方法与路径 | 返回 |
|---|---|
| `GET /captures/{capture_id}/cover` | 从已提交的第一个可解码 RGB 帧生成的等比例封面 |
| `GET /captures/{capture_id}/frames` | 按 `frame_id` 升序分页，返回时间、图像尺寸、缩略图地址及 RGB、深度与置信度文件 ID。无对应文件则为 `null` |
| `GET /captures/{capture_id}/frames/{frame_id}/thumb` | 按帧生成的小图，预览可重试 |
| `GET /captures/{capture_id}/files/{file_id}` | 检查文件归属后按数据库映射读取原字节，支持清单、日志、图片和 IMU |
| `GET /captures/{capture_id}/download` | 以 ZIP 流返回原包，根层含 `manifest.json` 和 `frames.jsonl`，相对路径与摘要保持一致，排除封面、回执和临时文件 |

管理端使用目录树、面包屑、卡片列表和详情面板。卡片显示包版本与细节阶段状态（如“v1.3 包 · 细节已达标 45/64 帧”“v1.2 包 · 细节阶段未进行”）。详情显示设备、采集时间、模式、帧数、容量、包版本、细节阶段（未进行 / 已达标 / 未达标，含帧数、目标/上限与覆盖格）、评级、覆盖格、IMU 与深度实际存在情况。预览条按需加载，选中后才读取原图。诊断视图突出中止原因和已提交帧数，未知值显示“未记录”。

预览状态为 `pending / ready / failed / none`。等待中和失败时显示占位图，有读取权限的用户仍可按需查看原图。后台失败可重试，零帧诊断显示“无图像”。所有媒体路由先查所属数据集和发布状态，拒绝客户端传入任意桶名、对象键或文件系统路径。

## 8. 安全、部署与恢复

- **网络。** 为 App 增加 `ohos.permission.INTERNET`。App 与管理端只持有短期身份令牌，经 HTTPS 访问 API。服务端优先使用同机套接字或受限的本机网络，禁止经公网明文传输文件。跨主机连接须校验可信证书及主机身份。参考 [MinIO 网络加密](https://docs.min.io/aistor/installation/linux/network-encryption/) 和 [PostgreSQL 证书校验](https://www.postgresql.org/docs/current/libpq-ssl.html)。
- **凭据与权限。** 上线前轮换此前共享的管理员凭据。运行服务使用独立数据库角色和 MinIO 服务账号，凭据仅由服务端注入。运行角色仅访问所需表与前缀。暂存清理权限限定在 `uploads/`，原件禁止业务删除。日志只记录请求 ID、任务 ID、阶段、耗时、计数和错误码，禁止记录令牌、口令或图像内容。
- **部署验证。** 确认 `usd` 存在并核对 `capture` 命名冲突。先在隔离测试数据集验证建表与回滚、对象读写权限、原件防覆盖、HTTPS 和身份授权，再启用正式入口。服务端配置任务有效期、限额、重试、清理宽限期和并发数。评估暂存、正式副本及校验临时空间的峰值占用。
- **恢复。** 同机故障会同时影响文件与目录。分别备份数据库和原件到独立故障域，保留对应恢复时间点。恢复时先暂停发布，再核对文件清单、摘要与目录映射，重建预览和说明文件后开放访问。仅凭 MinIO 目录不能恢复成员权限、用户目录和回执。

## 9. 验收清单

### 9.1 本地基准样本

下表为 2026-12-12 导出的本地 v1.2（无细节阶段）样本。文件数和字节数按第 3 节的清单集合计算。接收去向属于预期结果，未向外部服务发送样本。采集记录见 `docs/capture_device_20261212.md`。

| 本地会话时间后缀 | 状态 | 帧数 | 文件数 | 字节数 | 应有结果 |
|---|---|---:|---:|---:|---|
| `115834` | completed | 18 | 21 | 6,485,401 | 严格检查通过，C 级，正常接收 |
| `123116` | completed | 41 | 44 | 18,414,529 | 严格检查通过，C 级，显示覆盖 15/36 |
| `122816` | aborted | 56 | 59 | 27,772,919 | 只读检查可读 56 行，手动诊断接收，正常包数不增加 |
| `115655` | aborted | 0 | 3 | 10,818 | 允许上传空日志诊断，显示中止信息，无预览 |

### 9.2 联调验收

| 编号 | 操作或注入的故障 | 通过条件 |
|---|---|---|
| U01 | 上传 41 帧样本并下载解压 | 44 个相对路径、字节数和逐文件 SHA-256 全部一致，重新严格检查通过 |
| U02 | 使用中止包请求常规归档，或提交未完成日志 | 无正常目录条目，无成功回执，错误可定位到清单或日志行 |
| U03 | 模拟断网、进程退出、首次创建响应丢失 | 重启后取得相同 ID，仅重传未核验文件，进度无重复累计 |
| U04 | 同一客户端 ID 更换目录或文件，重复 PUT 不同字节 | 创建冲突或文件拒收，已经核验的内容保持不变 |
| U05 | 漏传一张图、重复路径、伪造大小、坏图、路径越界 | 分阶段拒绝，原件不可见。可补传的缺项返回对应文件 ID |
| U06 | 并发完成、迟到的 PUT、工作进程在复制一半时退出 | 冻结清单保持不变，接管后只发布一次，重复完成返回同一回执 |
| U07 | 最终对象已写完时模拟 PG 提交失败或成功响应丢失 | 事务失败期间目录不可见，恢复后同一采集只有一条记录、一份回执 |
| U08 | 目录改名、采集移动、并发互移父子目录、删除非空目录 | 合法变更仅更新 PG，原件键不变。环和误删被拒绝 |
| U09 | 越权枚举任务、跨数据集读取图像、回收站中直接访问媒体 | 无权主体拿不到内容。恢复记录后按原授权访问 |
| U10 | 预览失败、删除派生图、从备份恢复 | 原包仍可核验，派生文件可重建，目录和权限可复原 |
| U11 | 检查含深度、置信度和可选 IMU 的合成包 | 声明与实际文件一致时可往返，缺失引用或置信度脱离深度时拒收 |
| U12 | 取消、超时、清理暂存与活跃上传同时发生 | 活跃任务可续传，终态任务不能再写，已发布原件与回执不受影响 |
| U13 | 上传无细节 v1.2 包与含细节 v1.3 包；再篡改 v1.3 的阶段统计或帧阶段归属；另试细节 0 帧的 v1.3 包 | v1.2 记录校验类型 `strict-v1-2`、v1.3 记录 `strict-v1-3`，正常包通过准入；篡改包被拒收且不发布目录条目；v1.2 目录项 `detail_started=false`、`detail_ready=null`，细节 0 帧 v1.3 包按严格完整性通过并显示 `detail_started=true`、`detail_frames=0`、`detail_ready=false` |
| U14 | 对仅 v1.2、含 v1.3、无完成包的数据集刷新说明文件；对 v1.1 或未知 `schema_version` 的归档包执行校验 | `meta/info.json` 按 2.2 节给出该数据集的 `schema_version`/`schema_versions`；未知版本失败校验类型记录为 `unknown`，不记为 `strict-v1-2` |
