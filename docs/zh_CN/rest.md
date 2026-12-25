# REST 接口

REST 面向脚本与命令行以外的程序化调用。MCP 与 CLI 见 [MCP 接口](mcp.md) 与[命令行](cli.md)。

## 端点、认证与文档

- 基础路径：`/api/v1`；webhook 接收端是 `/webhooks/github`，供 GitHub 调用，不属于用户接口。
- 认证随部署的身份模式：`local` 模式下每个请求携带 `Authorization: Bearer <本地令牌>`
  （由独立身份签发，`rar-user token issue`）；`agentplane`（OAuth）模式下携带
  `Authorization: Bearer <access token>`
  ——Keycloak 签发的 JWT，由与 MCP 面同一个验证器本地验签。`agentplane` 模式下凭证被拒是
  `401`，带 `WWW-Authenticate: Bearer` 挑战并指向 RFC 9728 资源元数据文档
  （`/.well-known/oauth-protected-resource`）；`local` 模式下该文档回答 `404`，挑战也不指向它。
  令牌有效但缺少该路由的 scope 是 `403`。
- 自动文档：`GET /docs` 提供交互式 OpenAPI 页面，`GET /openapi.json` 提供机器可读的完整 schema。
  参数与响应字段以这份 schema 为准。

## 身份模式

服务有两种身份模式，选哪一种属于部署装配的选择，业务核心不变。模式在部署时固定，不能更改；
没有按请求回退，也没有匿名模式。

| 模式 | 适用 | 身份来源 |
|---|---|---|
| 独立身份（`local`，默认） | 单用户、自部署、小团队 | `LocalLoginSurface` 接收用户名与密码；REST 与 MCP 接受不透明本地令牌，每次都重读 `local_tokens` 与账号行，因此撤销或提升 `session_epoch` 立即生效 |
| 控制台身份（`agentplane`） | 小型组织 | 短期 Keycloak JWT：REST 与 MCP 用 issuer 的缓存 JWKS 本地验签（同一个验证器），浏览器读父域 `RHOSOCIAL_ACCESS` cookie |

- **REST 接受该部署的凭证。** `local` 模式下令牌自带 scope，`agentplane` 模式下 REST
  接受与 MCP 相同的控制台 JWT；两种模式都按每条路由需要的 scope 放行，
  用的是同一套词汇（`ghat.<resource>:<action>`）；已验证的身份会把“属于该用户”的答案收窄，
  而控制器只收到解析出的 `user_id`——**身份绝不作为参数**。
- **只有 `agentplane` 发布 RFC 9728 元数据。** 此时
  `/.well-known/oauth-protected-resource` 回答 `200` 并指向 Keycloak。`local` 没有外部发行者
  可公布：同一路径回答 `404`，`401` 挑战也不带 `resource_metadata`。
- **MCP 两者皆可。** 设置 `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` 后，工具调用按授权携带的 scope 放行；见 [MCP 接口](mcp.md) 的权限一节。
- **浏览器页面用会话 cookie。** `local` 模式下 web 监听器提供
  `rhosocial.user.identity.web.LocalLoginSurface`，并在每次请求时用 host-only 签名 cookie
  核对账号；`agentplane` 模式下 web 监听器本地验证同一个 issuer，请求路径上不回源。
- **两种模式保留不同的表。** `local` 把身份行（`users`、`user_infos`、`password_auths`、
  `local_tokens`）放在应用自己的 schema，且没有跨应用 SSO；`agentplane` 没有身份库的用户/角色
  表：`ghat_users` 只是应用对 `(issuer, subject)` 的不透明所有者映射，不是 Keycloak 目录的副本。
- **身份永不作为输入。** 领域所有者键是不透明的 `(issuer, kind, subject)`，应用与身份库之间
  没有共享表或外键。
- `local` 模式的登录来自独立身份库；仓库登记、委托确认页与身份墓碑都以“已登录的人”为前提。

## 响应约定

- 时间戳：全部为 UTC，ISO-8601 带显式 `+00:00` 偏移。
- 列表：直接返回数组；分页由 `per_page` 与 `page` 控制。
- 错误：`{"error": "<code>", "message": "<text>", "details": {...}}`，HTTP 状态码与 `code` 对应。
- 创建成功：`201`；触发与重跑：`202`；删除：`204`；就绪失败：`503`。

## 端点

### 仓库

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `GET /repositories` | 无 | 仓库数组：`id`、`full_name`、`owner`、`name`、`is_private`、`default_branch`、`subscribed_at` |
| `POST /repositories` | JSON：`full_name`、`token_name` | `201`，返回仓库对象 |
| `DELETE /repositories/{repo_id}` | 路径 `repo_id` | `204` |

`token_name` 可以写 CLI 显示的 `work`，也可以写其他接口显示的 `pat/work`。

`POST /repositories` 与 `repo subscribe` 走同一条路径：登记该仓库的 webhook secret，并用它与
`GHAT_WEBHOOK_URL` 创建或更新 GitHub hook。响应是仓库对象；GitHub 拒绝 hook 时，secret 保持
待推送，CLI 是它只显示一次的地方。这条路由没有 `--no-hook`——只想登记 secret、不做 GitHub
写入的调用方使用 CLI。

### Workflow

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `GET /workflows` | 查询 `repository` | workflow 数组：`id`、`workflow_id`、`name`、`path`、`state` |
| `GET /workflows/{workflow_id}` | 查询 `repository` | 单个 workflow 对象 |
| `POST /workflows/{workflow_id}/trigger` | JSON：`repository`、`ref`、`inputs`、`commit_sha`、`if_absent` | `202`：`run_id`、`status`、`message`、`html_url`、`conclusion`、`attempt`、`dispatched` |

`workflow_id` 是数字 id；`if_absent=true` 时，如果该 workflow 在目标提交上已有 run，则返回该 run 且 `dispatched=false`。

### Run

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `GET /runs` | 查询 `repository`，可选 `workflow`、`branch`、`status`、`per_page`（1–100，默认 30）、`page`（默认 1） | run 数组 |
| `GET /runs/{run_id}` | 查询 `repository`、`attempt` | 单个 run |
| `GET /runs/{run_id}/failed-logs` | 查询 `repository` | `run_id`、`jobs_failed`、`groups[]`、`steps_without_logs`、`jobs_without_failed_steps` |
| `POST /runs/{run_id}/rerun` | 查询 `repository`、`failed_only` | `202`：`attempt`、`previous_attempt`、`advanced`、`reran_jobs[]` |
| `POST /runs/{run_id}/refresh` | 查询 `repository` | `created`、`changed`、`jobs_synced`、`steps_synced`、`html_url` |
| `GET /latest-run` | 查询 `repository`，可选 `branch`、`workflow` | 最新的 run，或 `null` |
| `GET /pull-request-runs` | 查询 `repository`、`number` | run 数组；空数组合法 |

`latest-run` 不传 `branch` 时表示“该仓库最新的 run”，不是“默认分支最新的 run”。`refresh` 每次都回源 GitHub，
可用于补回漏收的 webhook。

### Job

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `GET /runs/{run_id}/jobs` | 查询 `repository` | job 数组，每项含 steps 与日志存在性 |
| `GET /jobs/{job_id}` | 查询 `repository` | 单个 job |
| `GET /jobs/{job_id}/logs` | 查询 `repository`，可选 `tail`、`step`、`failed_steps_only` | 日志响应：`content`、`sections[]`、`reason`、`line_count` |

REST 返回完整日志文本，不按模型上下文窗口截断；窗口由调用方自行处理。`step` 未采集到时返回 `reason`，
不会用其他 step 的文本顶替。

### 令牌

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `GET /tokens` | 无 | 令牌元数据数组（不含明文） |
| `POST /tokens` | JSON：`name`、`token` | `201`，令牌元数据 |
| `POST /tokens/{name}/verify` | 路径 `name` | 探测结果：账号、权限与可访问范围 |
| `PATCH /tokens/{name}` | JSON：`token`、`expires_at` | 轮换后的元数据；id 与绑定保留 |
| `DELETE /tokens/{name}` | 路径 `name` | `204` |

### 采集队列

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `GET /capture/queue` | 查询 `state`（可选）、`limit`（1–200，默认 50）、`offset` | `items[]`、`total`、`limit`、`offset`、`state` |
| `POST /capture/queue/{job_id}/requeue` | 路径 `job_id` | `204`；尝试次数与租约清零 |
| `POST /capture/queue/{job_id}/drop` | 路径 `job_id` | `204`；持有租约的 worker 会在下次心跳时停止 |

一行包含目标（`kind`、`run_id`、`job_id`）、本地 `repository_id`、生命周期（`state`、`attempts`、`last_reason`）、租约（`lease_owner`、`lease_expires`、`heartbeat_at`）、`cancel_requested`、`deadline` 与各时间戳——不含日志正文，也不含凭据。该操作不适用的行回答 `404`，不会假装改动过。这三条路由属于运营者；MCP 的 `capture_status` 是同一批对象的只读视图，而 `dropped` 之后的刻意重试在这里发起。

### 用户

| 方法与路径 | 输入 | 输出 |
|---|---|---|
| `POST /users/delete` | JSON：`issuer`、`subject`，可选 `reason` | `tombstoned`、`user_removed`、`registrations_removed`、`credentials_removed` |

删除某个人的登记关系与已存凭据，并写入墓碑，使同一身份再次登录时被拒绝。墓碑先于任何删除写入，因此该调用是幂等的：部分失败后重试会完成清除并报告找到了什么。仓库行保留——它们是全局的。该路由只在配置了用户目录时存在，且仅限运营者。

### 探针与指标

| 方法与路径 | 说明 |
|---|---|
| `GET /livez` | 进程存活，零 I/O |
| `GET /readyz`、`/healthz`、`/health` | 一次数据库往返；`503` 表示当前实例不能接请求 |
| `GET /metrics` | Prometheus 文本格式的计数器 |

探针不需要身份凭证，也不借用控制器的数据库连接（`/livez` 零 I/O，`/readyz` 自带一次短查询）。

## 浏览器页面

有两组页面不属于 JSON 接口，也不接受 REST bearer：它们跑在 web 监听器上（`RHOSOCIAL_GHAT_WEB_PORT`，默认 8002），读会话 cookie，写入由 CSRF 保护。

| 页面 | 路径 | 谁可以打开 |
|---|---|---|
| 委托确认页 | `/auth/delegated/{token}` | 链接签发时的 subject |
| 采集队列控制台 | `/admin/capture` | 带 `ghat.admin:admin` 的主体，或 Keycloak realm 角色 `service-admin` |

**委托确认页。** 页面显示用途、按查看者语言呈现的事由标签与过期时间，然后就地提交：表单用 `fetch` 提交，请求期间按钮与输入禁用，结果出现在表单下方。之后不跳转——链接已在那个 POST 里被兑换，跳转或刷新会让一个已消费的 URL 重新打开，把已成功的操作显示成“链接已过期”。页面唯一会做的跳转是服务端要求的 step-up 重定向。请求偏好 JSON（`Accept: application/json`）时，回答是 `state`、`decision`、`error_code`、`error_message`、`purpose`、`redirect`、`csrf_token`、`note`，目标有返回值时再加 `result`。再次提交只读取链接已达成的状态，不会重新决定或重复执行。

**采集队列控制台。** 队列的浏览器视图：与 `GET /capture/queue` 相同的行，每行一个表单用于重新入队或放弃。它挂在 `/admin` 下，反向代理可以把它留在内网，而确认页仍对外可达。

页面语言为 `en`、`zh_CN`、`ar`、`fr`、`ru`、`es`，语言切换器在顶栏，当前语言即选中项。`zh-TW` 等中文标签归一化为 `zh_CN`，无关语言回落 `en`。阿拉伯语页面输出 `dir="rtl"`。

## 影响这些接口的设置

| 变量 | 默认 | 含义 |
|---|---|---|
| `RHOSOCIAL_GHAT_WEB_HOST/PORT` | `0.0.0.0:8002` | 浏览器监听：委托页与 `/admin/capture` |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` | 空 | MCP 与 web 监听器本地验签所用的 issuer，如 `https://auth.example.com/realms/rhosocial`；为空保持独立身份（`local`）模式 |
| `RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE` | 空 | 期望的受众，如 `ghat`；web 监听器为空时回落到 `RHOSOCIAL_GHAT_IDENTITY_RESOURCE` |
| `RHOSOCIAL_GHAT_LOGIN_URL` | 空 | 匿名浏览器被送往的地址，如 `https://<host>:8081/auth/continue`；本服务会追加 `next=<url>`。为空则匿名页面保持匿名 |
| `RHOSOCIAL_GHAT_DELEGATED_WEB_URL` | 空 | 委托链接指向的浏览器地址，如 `https://ci.example.com`。为空时 MCP 不提供委托工具——没人能打开的链接比没有链接更糟 |
| `RHOSOCIAL_GHAT_STEP_UP_URL` | 空 | step-up 检查把浏览器送往的地址；默认由 `RHOSOCIAL_GHAT_LOGIN_URL` 把 `/auth/continue` 换成 `/auth/step-up` 得到 |
| `RHOSOCIAL_GHAT_DELEGATED_STEP_UP_MAX_AGE` | `300` | 敏感决定允许的令牌 `auth_time` 上限（秒） |
| `RHOSOCIAL_GHAT_DELEGATED_STEP_UP_ACR` | 空 | 设置后要求令牌的 `acr` 与该值相符，例如 MFA 上下文 |
| `RHOSOCIAL_GHAT_DIRECTORY_SYNC_TOKEN` | 空 | user-app 调 `POST /internal/users/status` 的共享密钥；为空即关闭该端点 |
| `RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED` | `0` | 本进程是否消费采集队列。一个部署只应有一个进程打开 |

## 示例

```bash
curl -H "Authorization: Bearer $RHOSOCIAL_GHAT_LOCAL_TOKEN" \
  "https://tracker.example.com:8000/api/v1/runs?repository=owner/repo&branch=main&per_page=10"

curl -X POST -H "Authorization: Bearer $RHOSOCIAL_GHAT_LOCAL_TOKEN" -H "Content-Type: application/json" \
  -d '{"repository":"owner/repo","ref":"main"}' \
  "https://tracker.example.com:8000/api/v1/workflows/12345/trigger"

curl -H "Authorization: Bearer $RHOSOCIAL_GHAT_LOCAL_TOKEN" \
  "https://tracker.example.com:8000/api/v1/capture/queue?state=dropped&limit=20"
```

错误示例：

```json
{
  "error": "not_found",
  "message": "Repository 'owner/repo' is not tracked",
  "details": {}
}
```

REST 使用面向 HTTP 的错误码集合（`not_found`、`forbidden`、`conflict`、`validation_error`、`upstream_unavailable` 等）。MCP 把同一批失败细化为可操作的业务码，见 [MCP 接口](mcp.md) 的错误信封一节，因为模型依据的是下一步而不是状态码。

## 与 MCP 的差异

- REST 返回完整日志，不裁剪；MCP 为模型上下文提供窗口与 `hint`。
- REST 没有 `hint` 字段，调用方按 `error` / `reason` / `next_offset` 分支。
- REST 的 workflow 引用是数字 id；MCP 还接受显示名、文件名与完整路径。
- MCP 把队列做成只读的 `capture_status`；重新入队与放弃在 REST 里发起。
- 委托工具与两个 resource 只在 MCP 提供；REST 两者都没有——链接在浏览器里打开，而不是用 bearer 调用。
