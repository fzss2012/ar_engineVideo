# 采集服务部署与验收

HarmonyOS 在「采集包上传」中连接 HTTPS 服务。浏览器通过同一地址打开资料库。两端使用身份系统签发的短期 Bearer 令牌。服务校验 RS256、签发方、受众、主体、签发与过期时间，令牌有效期最长一小时。部署时提供签名公钥，采集服务以令牌的 sub 作为数据集成员标识。手机的上传任务和回执在应用沙箱内保存，身份令牌只在内存中使用。重启后用同一服务地址和身份重新连接，再从「上传任务」继续。

## 初始化

1. 用管理员核实目标数据库 usd 存在、capture schema 可用、MinIO 桶 simready-capture 已建立。轮换此前共享的管理员凭据。迁移角色拥有 schema，运行角色单独创建并仅授予运行权限。
2. 在项目根目录安装 Python 3.10+ 运行依赖。以迁移角色执行建表脚本，再授予运行角色权限。以下示例通过环境变量提供连接配置。

~~~sh
python -m pip install -r capture_api/requirements.txt
psql "$CAPTURE_MIGRATION_DSN" -v ON_ERROR_STOP=1 -f capture_api/migrations/001.sql -f capture_api/migrations/002_password_auth.sql -f capture_api/migrations/003_login_name.sql
psql "$CAPTURE_MIGRATION_DSN" -v runtime_role=capture_runtime -f capture_api/migrations/grant_runtime.sql -f capture_api/migrations/grant_password_runtime.sql
~~~

3. 给 MinIO 服务账号应用 [前缀权限示例](../capture_api/migrations/minio-runtime-policy.json)。自定义桶名时同步替换 ARN。使用受限网络或同机服务。服务账号只在 uploads/ 有删除权限。
4. 以受限的运行身份注入下列环境变量，再执行初始化。先用隔离的数据集和桶验证部署权限及并发防覆盖行为。

| 环境变量 | 值 |
| --- | --- |
| CAPTURE_DSN | 运行角色 DSN。同机可用本地套接字，远程使用 sslmode=verify-full 与可信 CA |
| CAPTURE_S3_ENDPOINT | MinIO S3 入口。远程用 HTTPS，同机允许 HTTP 回环地址 |
| CAPTURE_S3_BUCKET | 默认 simready-capture |
| CAPTURE_S3_ACCESS_KEY / CAPTURE_S3_SECRET_KEY | MinIO 服务账号，由部署环境注入 |
| CAPTURE_S3_CA | 可选，私有 CA 文件路径 |
| CAPTURE_JWT_ISSUER / CAPTURE_JWT_AUDIENCE | 身份系统签发方和采集 API 受众 |
| CAPTURE_JWT_PUBLIC_KEY | RS256 PEM 公钥文件路径 |
| CAPTURE_CURSOR_SECRET | 至少 32 字节随机密钥，各 API 实例使用相同值 |
| CAPTURE_SCRATCH | 校验及下载使用的专用临时目录 |
| CAPTURE_MAX_FILE / CAPTURE_MAX_BUNDLE / CAPTURE_MAX_FILES / CAPTURE_MAX_PIXELS | 默认 32 MiB / 512 MiB / 3000 / 每张 2000 万像素 |
| CAPTURE_UPLOAD_HOURS / CAPTURE_LEASE_SECONDS | 默认 24 小时 / 90 秒 |
| CAPTURE_STAGING_GRACE / CAPTURE_FAILED_RETENTION / CAPTURE_AUDIT_INTERVAL | 默认 3600 / 604800 / 3600 秒 |
| CAPTURE_TRANSFERS / CAPTURE_SCRATCH_RESERVE | 每进程传输并发默认 4，磁盘预留默认 512 MiB |

~~~sh
python -m capture_api check-conditional-write
python -m capture_api bootstrap --slug arengine-objects --title '物体采集' --manager "$CAPTURE_MANAGER_SUB"
~~~

现有用户可由管理者通过成员接口赋予 viewer、uploader 或 manager 角色。成员接口使用 GET /v1/datasets/{slug}/members 查看成员，使用 PUT /v1/datasets/{slug}/members/{subject} 提交 role，使用 DELETE 移除成员。最后一名管理者必须保留。

## 运行

在 Linux VPS 上将 API 和工作进程分别交给进程管理器。API 绑定回环地址，由反向代理提供 HTTPS。gunicorn 启动前从进程环境读取连接配置。应用支持单进程多线程及独立工作进程。

~~~sh
gunicorn --bind 127.0.0.1:8080 --workers 1 --threads 12 --timeout 120 'capture_api.app:create_app()'
python -m capture_api worker
~~~

在 HTTPS 站点对应的 Nginx location / 使用 HTTP/1.1 转发并关闭请求和响应缓冲。生产证书须对手机可信。客户端始终从 HTTPS 入口请求，代理读写超时按文件大小和链路配置。调整客户端或服务器文件限额时，同时核对代理上限。应用日志和代理日志保留请求 ID 与状态，代理可记录限流和上游错误。

~~~nginx
client_max_body_size 32m;
client_body_timeout 60s;
proxy_http_version 1.1;
proxy_request_buffering off;
proxy_buffering off;
proxy_read_timeout 120s;
proxy_send_timeout 120s;
proxy_pass http://127.0.0.1:8080;
~~~

### 挂载在 /capture/

手机服务地址可包含路径前缀，例如 https://118.24.79.47/capture/。请求 /capture/v1/me 须由代理转发到 Capture API 的 /v1/me。资料库的静态资源也走 /capture/。

对 /capture/v1/ 单独配置代理，在这一段使用 Capture API 自己的 Bearer 鉴权。若门户把鉴权配置在 server 层，须调整门户规则，让该 API 前缀进入 Capture API。门户其他路径可以继续使用现有登录。若使用 auth_request，专用代理 location 可用 auth_request off 覆盖继承配置，并保留 Authorization 头。以下示例需要同时应用上一段的流式传输配置。

~~~nginx
location ^~ /capture/v1/ {
    auth_request off;
    proxy_set_header Authorization $http_authorization;
    proxy_pass http://127.0.0.1:8080/v1/;
}
location /capture/ {
    proxy_pass http://127.0.0.1:8080/;
}
~~~

无令牌请求 /capture/v1/me 应得到 Capture API 的 JSON 401。有效令牌应收到 JSON 200。若得到门户登录的 302，应用会显示入口鉴权提示。[Nginx proxy_pass 路径规则](https://nginx.org/en/docs/http/ngx_http_proxy_module.html#proxy_pass)

Windows 本地联调可运行 python -m capture_api dev，再启动 worker。这个入口绑定回环地址，可用于同机浏览器调试。HarmonyOS 联调走有可信证书的 HTTPS 前置代理。

按 maximum bundle × 同时校验数和并发下载数估算临时空间，并为 MinIO 暂存与最终副本保留空间。部署多个进程时分别配置临时卷预算。工作进程会继续尚未发布的任务，重试生成预览和数据集说明，并扫描暂存和在库原件。

## 当前 VPS 入口

HarmonyOS 默认连接 https://118.24.79.47/capture/。浏览器资料库位于 https://118.24.79.47/capture/library/。应用 API 使用 capture-upload-api.service，后台任务使用 capture-upload-worker.service。两者以专用身份访问本机 PostgreSQL 和 MinIO，配置存放在 /etc/capture-upload-api/service.env。

管理员可在 VPS 上执行 sudo /usr/local/sbin/capture-upload-token capture-admin 来签发 15 分钟有效的令牌。手机上传使用 sudo /usr/local/sbin/capture-upload-token capture-device，最多可用 --ttl 3600 签发一小时令牌。capture-device 对 arengine-objects 只有上传者权限。qa-harmony-upload 为真机联调测试数据集，仅对测试身份授权。

## 密码与设备会话

手机和目录管理页支持密码登录和短期令牌登录。VPS 上用 sudo /usr/local/sbin/capture-upload-password set-password capture-device 设置或重置手机账号密码。添加 --username fzss 可修改登录名，内部账号标识继续用于关联权限和上传任务。密码须非空，接口接受最多 1024 个 UTF-8 字节。命令隐藏输入，密码哈希使用 Argon2id。账号沿用已有数据集成员角色，登录接口限制失败尝试频率。 [OWASP 密码存储指南](https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html)

密码登录签发 15 分钟访问令牌和最长 30 天的设备会话。手机在系统安全存储保存可撤销的续期凭据，浏览器只在当前页面会话中保留令牌。续期会轮换凭据，检测到旧凭据被再次使用时撤销该设备会话。 [续期令牌安全实践](https://www.rfc-editor.org/rfc/rfc9700.html#section-4.14)

在 VPS 上用 sudo /usr/local/sbin/capture-upload-password list-sessions capture-device 查看活动会话，用 sudo /usr/local/sbin/capture-upload-password revoke-session SESSION_ID 撤销一台设备。重置密码会撤销该账号的密码会话。服务端用 systemd 的 LoadCredential 注入 JWT 私钥，现网代理通过 X-Capture-Client-IP 覆盖源地址。只在受控的回环代理后启用 CAPTURE_AUTH_TRUST_PROXY=1。 [systemd 服务凭据](https://www.freedesktop.org/software/systemd/man/latest/systemd.exec.html#Credentials)

## 联调与恢复

用独立测试数据库和测试 MinIO 账号运行集成测试。运行前迁移空库并给账号测试桶的建桶、删桶及对象权限。测试使用每次运行独有的临时桶，并读取项目 captures 下的四份真机样本。执行的 S3 写操作由 CAPTURE_TEST_S3 指定测试环境。

~~~sh
# 不依赖 PostgreSQL/MinIO 的准入、目录投影与导出元数据单测
python -B -m unittest -v capture_api.test_integration.ValidationAdmission capture_api.test_integration.CatalogMetadata
# 完整集成用例（未设置 CAPTURE_TEST_DSN 时自动跳过）
export CAPTURE_TEST_DSN='host=127.0.0.1 dbname=capture_integration user=capture_runtime'
export CAPTURE_TEST_S3='http://127.0.0.1:59069'
# 通过环境注入 CAPTURE_TEST_S3_KEY 和 CAPTURE_TEST_S3_SECRET
python -B -m unittest -v capture_api.test_integration
~~~

独立备份 PostgreSQL 和 MinIO 原件并记录一致的恢复时间点。在隔离数据库按顺序执行 [登录名迁移回滚](../capture_api/migrations/003_login_name_down.sql)、[密码迁移回滚](../capture_api/migrations/002_password_auth_down.sql) 和 [采集迁移回滚](../capture_api/migrations/001_down.sql) 验证迁移可逆。该脚本删除 capture schema 及其表，回滚生产时须先备份数据并停用 API 和工作进程。

恢复原包时先暂停发布，从独立备份恢复到原对象键，然后运行 python -m capture_api verify CAPTURE_ID。服务重新核对原文件字节数与 SHA-256，通过后解除 damaged 标记。预览与数据集说明由后台重新生成。恢复后按 [接口和验收规范](capture_upload_spec.md) 检查权限、目录、正式对象和历史回执。

条件写入行为见 [MinIO S3 API 兼容性](https://docs.min.io/aistor/developers/s3-api-compatibility/)。远程 PostgreSQL 的证书连接配置见 [libpq SSL 支持](https://www.postgresql.org/docs/current/libpq-ssl.html)。
