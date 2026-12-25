# 配置

所有设置都通过环境变量提供，服务没有配置文件。时区固定为 UTC：每个连接作用域都会执行
`SET TIME ZONE 'UTC'`。相关列的类型是 `timestamptz`，返回值取自会话时区，而会话时区来自服务器配置。

应用读取的变量名统一为 `<BRAND>_GHAT_<FIELD>`：`<BRAND>` 取自 `APP_BRAND`（默认 `RHOSOCIAL`），
设成 `ACME` 即得 `ACME_GHAT_*`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `RHOSOCIAL_GHAT_DB_HOST/PORT` | `localhost:5432`（compose 内为 `postgres:5432`） | PostgreSQL 地址与端口 |
| `RHOSOCIAL_GHAT_DB_USER/PASSWORD/NAME` | `root` / `password` / `test_db` | 数据库账号 |
| `RHOSOCIAL_GHAT_DB_SSLMODE` | `prefer` | libpq 的 sslmode |
| `RHOSOCIAL_GHAT_DB_SCHEMA` | `ghat` | 本服务拥有的 PostgreSQL schema；连接时作为会话 `search_path`（`<schema>,public`）一次性选定 |
| `RHOSOCIAL_GHAT_POOL_MIN/MAX` | `1` / `10` | 连接池。作用域是**每次数据库操作**：控制器只在数据库语句外套 `async with self.connection()`，出块即还；`wait_for_run` 等 GitHub 时不占连接，只需覆盖并发 SQL 数 |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET` | 空 | **`local` 模式必填**：签名浏览器会话的 HMAC 密钥 |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_COOKIE` | `GHAT_SESSION` | host-only 会话 cookie 名 |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECURE` | `true` | 会话 cookie 的 `Secure` 属性 |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_MAX_AGE` | `28800` | 签名会话有效期（秒） |
| `RHOSOCIAL_GHAT_LOCAL_CSRF_COOKIE` | `GHAT_CSRF` | 登录表单的双提交 cookie |
| `RHOSOCIAL_GHAT_AUTH_CACHE_TTL_SECONDS` | `30` | 认证快照的缓存时长。`0` 关闭缓存、回退到按请求短查询（回滚开关）；见[运维文档的探针一节](operations.md#探针livez-与-readyz) |
| `RHOSOCIAL_GHAT_AUTH_CACHE_MAX_ENTRIES` | `50000` | 快照缓存的仓库上限；超出会报告而非静默丢弃 |
| `RHOSOCIAL_GHAT_AUTH_CACHE_REFRESH_BACKOFF_SECONDS` | `5` | 刷新失败后，下一次请求多久才允许再试 |
| `RHOSOCIAL_GHAT_WEBHOOK_MAX_BODY_BYTES` | `26214400` | 投递正文上限（25 MB）；超过直接拒绝 |
| `RHOSOCIAL_GHAT_WEBHOOK_READ_TIMEOUT_SECONDS` | `10` | 读取一次投递正文的超时；超时则拒绝该请求 |
| `RHOSOCIAL_GHAT_PAT_NAME` | `default` | 默认使用的凭据别名 |
| `RHOSOCIAL_GHAT_REST_HOST/PORT` | `0.0.0.0:8000` | REST 监听地址 |
| `RHOSOCIAL_GHAT_MCP_HOST/PORT` | `0.0.0.0:8001` | MCP 监听地址 |
| `RHOSOCIAL_GHAT_WEBHOOK_HOST/PORT` | `0.0.0.0:18080` | webhook 监听地址 |
| *(webhook secret)* | — | **不是环境变量。** 每个仓库的 secret 保存在 `ghat_repo_webhook_secrets` 中；
  `repo subscribe` 在仓库没有 secret 时生成一个（也可用 `--webhook-secret-file` 提供），并推送到 hook。
  `webhook rotate-secret --name owner/repo` 是显式轮换路径。没有 secret 的仓库会被拒绝，原因是 `secret_not_configured` |
| `RHOSOCIAL_GHAT_WEBHOOK_URL` | 空 | **完整的公网 webhook URL**，包含映射端口，例如 `https://tracker.example.com:18080/webhooks/github`。启动时读取一次；为空会导致 hook 登记失败。DNS `A` 记录、IPv4 路由/端口映射与 TLS 证书由运营者负责，服务从不创建它们 |
| `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS` | 21600 | 触发动作仅在距上次收到任何投递超过该秒数时发一次 ping；没有后台定时器 |
| `RHOSOCIAL_GHAT_PUBLIC_URL` | 空 | 部署对自己使用的绝对 URL：action URL 的前缀、MCP resource 的默认来源，也是校验证书主机名的来源 |
| `RHOSOCIAL_GHAT_REST_PUBLIC_URL` | 空 | MCP 与 REST 分主机名时，REST/Web 面的规范 origin；“添加仓库”提示优先使用它，未设置时回退 `RHOSOCIAL_GHAT_PUBLIC_URL` |
| `RHOSOCIAL_GHAT_IDENTITY_SYSTEM` | 由已配置的凭据推断 | 该部署唯一的身份体系：`agentplane`（中心发行者签发 JWT、本地验签：MCP 面、REST 面的 `Authorization: Bearer` 与 Web 会话 cookie）或 `local`（独立身份：浏览器登录、签名会话、不透明本地令牌）。未设置时按已配置的凭据推断——有 issuer 即 `agentplane`，否则 `local`。一个部署只选一套 |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` | 空 | 受信任的发行者（Keycloak realm），本服务本地验签、请求路径不回源。`agentplane` 模式必填 |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE` | `ghat` | 令牌必须携带的 `aud` |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_JWKS_URI` | issuer + `/protocol/openid-connect/certs` | 发行者公布签名密钥的位置 |
| `RHOSOCIAL_GHAT_IDENTITY_RESOURCE` | `<RHOSOCIAL_GHAT_PUBLIC_URL>/mcp` | 本面的 RFC 8707 resource 标识，例如 `https://tracker-mcp.example.com:8001/mcp`。**MCP 需要公网访问时必须设置**：SDK 强制的 Host/Origin 白名单由该地址推导 |
| `RHOSOCIAL_GHAT_ACCESS_COOKIE` | `RHOSOCIAL_ACCESS` | Web 面读取的浏览器会话 cookie 名，与 user_app 签发的名称一致。只有整套栈重命名共享 cookie 时才需要改 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE/KEYFILE` | 空 | webhook TLS 证书与私钥。为空表示明文 HTTP |
| `RHOSOCIAL_GHAT_REST_SSL_CERTFILE/KEYFILE` | 空 | REST TLS 证书与私钥。为空表示明文 HTTP |
| `RHOSOCIAL_GHAT_MCP_SSL_CERTFILE/KEYFILE` | 空 | MCP TLS 证书与私钥。为空表示明文 HTTP |
| `RHOSOCIAL_GHAT_WEB_ASSET_BASE_URL` | 空 | 共享 webui 样式（`tokens.css`、`base.css`）的链接前缀；为空时由本进程在 `/static/webui` 提供。无论是否设置，本地挂载都保留 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_HOSTNAME` | 空 | 校验证书时使用的主机名。为空时从 `RHOSOCIAL_GHAT_PUBLIC_URL` 或 `RHOSOCIAL_GHAT_WEBHOOK_URL` 推导；两者都未设置则跳过校验 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CAFILE` | 空 | 附加信任锚，用于私有 CA。当证书链顶端是交叉签名根、本机信任库没有该根时，也可以把它指向同一份 fullchain，使服务下发的根进入信任锚集合 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CRLFILE` | 空 | 需要查询的吊销清单，仅本地读取，不联网 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_EXPIRY_WARN_DAYS` | `30` | 距离到期多少天时开始告警 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CHECK_OCSP` | `0` | 设为 `1` 时询问 OCSP 响应者。查询有超时上限，失败时不判定证书无效 |
| `RHOSOCIAL_GHAT_MCP_ALLOWED_HOSTS` | 空 | 额外允许的 `Host`，用逗号分隔，`example.com:*` 表示通配端口。默认取 resource 的主机名与 loopback |
| `RHOSOCIAL_GHAT_MCP_ALLOWED_ORIGINS` | 空 | 额外允许的 `Origin`。默认取 resource 的 origin；仅当请求携带 `Origin` 头时才校验 |
| `RHOSOCIAL_GHAT_DEFAULT_EVENTS` | `workflow_run,workflow_job` | 订阅的事件 |
| `RHOSOCIAL_GHAT_WAIT_MAX_SECONDS` | `300` | 一次 `wait_for_run` 或 `wait_for_job` 调用的上限；也是 `task_wait` 的 `timeout_seconds` 上限 |
| `RHOSOCIAL_GHAT_TASK_WEB_URL` | 空 | 浏览器访问任务页的地址；任务 URL 以它为前缀。为空时不提供任务工具 |
| `RHOSOCIAL_GHAT_TASK_TTL_SECONDS` | `900` | 任务可执行的时长；超过后 pending 任务读作 `expired` |
| `RHOSOCIAL_GHAT_LOG_CAPTURE` | `1` | 是否采集 step 日志。设为 `0` 时全部退回整 job 合并文本 |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_WINDOW_MINUTES` | `60` | run 结束后多久之内仍然尝试采集。实测 GitHub 在 56–70 分钟之间压平分片 |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_RETRIES` | `6` | 归档仍在写入期间的重试次数 |
| `RHOSOCIAL_GHAT_LOG_CAPTURE_RETRY_DELAY_SECONDS` | `60` | 重试间隔，单位为秒。以上四个是**读路径**预算；采集队列有自己的一套，见下方 `RHOSOCIAL_GHAT_CAPTURE_*` |
| `RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED` | `0` | 是否在本进程启动采集队列的消费者。默认关闭：webhook 永远是生产者，一个部署只应有一个进程消费 |
| `RHOSOCIAL_GHAT_CAPTURE_WORKERS` | `1` | 每个消费进程的采集循环数（并发下载数） |
| `RHOSOCIAL_GHAT_CAPTURE_FRESHNESS_SECONDS` | `900` | 该目标在此时间内已采集成功，就不再入队 |
| `RHOSOCIAL_GHAT_CAPTURE_MAX_ATTEMPTS` | `3` | 同一队列行被领取多少次后丢弃 |
| `RHOSOCIAL_GHAT_CAPTURE_TIMEOUT_SECONDS` | `120` | 单次下载的总时长预算 |
| `RHOSOCIAL_GHAT_CAPTURE_HEARTBEAT_SECONDS` | `15` | 续租与检查取消请求的间隔 |
| `RHOSOCIAL_GHAT_CAPTURE_RETENTION_DAYS` | `7` | 已结束的队列行保留天数，超过由 worker 的保留期清理删除 |
| `RHOSOCIAL_GHAT_CAPTURE_WEBHOOK_RETRIES` | `3` | 单次归档下载内部的重试次数 |
| `RHOSOCIAL_GHAT_CAPTURE_WEBHOOK_RETRY_DELAY_SECONDS` | `5` | 上述重试的间隔，单位为秒 |
| `GHAT_INITDB` | `auto` | 可选 `auto` / `force` / `skip` |
| `GHAT_INITDB_DIR` | `/docker-entrypoint-init.d` | init.d 目录位置 |
| `GHAT_LEGACY` | `0` | 设为 `1` 等价于 `GHAT_INITDB=skip` |
| `GHAT_BOOTSTRAP_PAT` | 空 | 首次初始化时注入的 PAT |
| `GHAT_BOOTSTRAP_PAT_FILE` | 空 | 从文件读取 PAT，避免其出现在 `docker inspect` 中 |
| `GHAT_BOOTSTRAP_PAT_NAME` | `default` | 凭据别名 |
| `GHAT_BOOTSTRAP_PROBE_REPO` | 空 | 用于验证 Actions 写权限的 `owner/repo` |
| `GHAT_IMAGE` | 发布镜像 | compose 使用的镜像 |
| `GHAT_WEBHOOK_PORT_HOST` | `18080` | 宿主发布的 webhook 端口 |
| `GHAT_MCP_PORT_HOST` | `8001` | 宿主发布的 MCP 端口 |
| `RHOSOCIAL_GHAT_BUILD_REVISION` | 空 | 镜像构建时写入；`/livez`、`/readyz` 与 `ci_status` 都会回报该值 |
| `RHOSOCIAL_GHAT_BUILD_NUMBER` | 空 | 发布工作流的构建号 |
| `RHOSOCIAL_GHAT_BUILD_BUILT_AT` | 空 | 构建时间，ISO 8601 UTC |

**身份模式是部署时的选择。** `RHOSOCIAL_GHAT_IDENTITY_SYSTEM` 在装配时一次性选定 `local` 或
`agentplane`；两者互斥，没有按请求回退，也没有匿名模式。`local` 必须设置
`RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET`；`agentplane` 必须有 issuer。身份永不作为领域动作的
输入，应用与身份库之间没有共享表或外键，只保留不透明的 `(issuer, kind, subject)` 键。

**webhook 可达性不是服务能靠配置自行满足的。** `GHAT_WEBHOOK_URL` 必须是运营者已经打通公网
可达性的 URL（DNS `A`、IPv4 路由、映射端口、TLS）。GitHub 的 webhook 投递只走 IPv4；
`AAAA` 记录可以服务其他 IPv6 客户端，但不是 webhook 的路径。URL 不可达时，
`webhook_register` 仍会写入 GitHub hook，被动检查会一直报告 `failed`，直到运营者修好
NAT / DNS。`webhook reconcile` 与 `webhook ping-all` 是一次性运营命令；这里没有 watchdog。


