# python-github-actions-tracker 项目规则

## 项目定位

GitHub Actions 运行、作业、步骤与日志的跟踪与自动化服务。核心价值是将"触发 CI → 等待 → 取回结果"的循环自动化，
让大模型和第三方工具可以简单地异步调用，稍后查询结果。

## 架构原则

1. **GitHub 是 run 状态的源头，数据库是它的缓存与历史**：run 级问题（存在性、状态、列表、latest）每次都回源 GitHub，接口不可访问就报错，绝不降级返回缓存；响应与本地不同则写回。服务实例无状态
2. **用户自带令牌**：每个用户提供自己的 GitHub Fine-grained PAT，系统加密存储，不维护中心令牌池。进程没有 ambient PAT 时，按 `ghat_repository_bindings` 逐仓库解析；未绑定即匿名读
3. **单向分层**：`adapters（MCP / REST / CLI）→ controllers → services → models`，只允许向下调用。例外是三个横切包：`authorization/`（认证快照，见"谁可以读模型"）被适配层在控制器之前调用、`credentials/` 由 controller 使用、`schema/` 只被启动检查与部署命令使用；它们各自只有一个 import `models` 的文件，且都只读不写
4. **被动式双通道**：webhook 推送只降低延迟、补历史，不是权威来源。无后台轮询、无定时任务、无队列
5. **探针分开**：`/livez` 只证明进程活着（**零 I/O**，失败才该重启）；`/readyz` 证明这个实例现在能接请求（**一次数据库往返**，失败只摘流）。`/health`、`/healthz` 是 `/readyz` 的别名。数据库只进 readiness；GitHub 两个都不进（第三方抖动不该摘掉全部实例，探针还会烧配额，GitHub 可达性归 `ci_status`）

### 部署身份模式：`agentplane` 或 `local`

本项目**始终基于 python-agentplane**，并为 **python-user（独立身份库）** 提供一个可选的
运行时：同一份代码支持两种身份体系，由部署装配时选择，业务核心不变。选择与坐标来自**统一
身份块**（组织约定：每个应用同名、只换前缀），解析只有一处
——`config.IdentitySettings` 与 `config.LocalIdentitySettings`，适配层与 CLI 不得自行读这些变量。

| 运行时形态 | `GHAT_IDENTITY_SYSTEM` | 身份来源 | 用户管理 |
|---|---|---|---|
| **agentplane**（console） | `agentplane` | Keycloak 签发 JWT；本地 JWKS 验签（`AsyncJwksCache` + `JwtTokenVerifier`，仅非对称算法），请求路径不回源发行者 | user_app + 登记关系（console 管理） |
| **local**（独立身份，默认） | `local` | 用户名 + 密码登录（浏览器），签名会话 cookie，以及 REST / MCP 的不透明本地令牌；账号状态与 `session_epoch` 每次重读 | 独立身份库：`users` / `user_infos` / `password_auths` / `local_tokens` |

`local` 模式**没有静态密钥，也没有未认证回退**：没有凭证的请求一律 `401`；未设置
`LOCAL_SESSION_SECRET` 的本地部署在装配阶段即被拒绝（`serve` 在启动预检里给出明确错误并退出）。

身份块（canonical 名称）：

| 变量 | 默认 | 含义 |
|---|---|---|
| `GHAT_IDENTITY_SYSTEM` | 由已配置的凭据推断：有 issuer 即 `agentplane`，否则 `local` | 该部署唯一的身份体系；选定后不按请求切换 |
| `GHAT_IDENTITY_OAUTH_ISSUER` | 空 | 受信任的发行者（Keycloak realm）；`agentplane` 模式必填 |
| `GHAT_IDENTITY_OAUTH_AUDIENCE` | `ghat` | 令牌必须携带的 `aud`（发行者绑定到本应用的 API id） |
| `GHAT_IDENTITY_OAUTH_JWKS_URI` | issuer + `/protocol/openid-connect/certs` | 发行者公布签名密钥的位置 |
| `GHAT_IDENTITY_RESOURCE` | `<GHAT_PUBLIC_URL>/mcp`（MCP 面）或 public URL 本身 | 本面的 RFC 8707 resource 标识；`agentplane` 模式必填其一 |
| `GHAT_PUBLIC_URL` | 空 | 部署对自己的称呼（绝对 action URL、manifest、证书主机名共用同一来源） |
| `GHAT_ACCESS_COOKIE` | `RHOSOCIAL_ACCESS` | `agentplane` 模式 Web 面读取的浏览器会话 cookie 名，与 user_app 签发的名称一致 |

独立身份块（`local` 模式；变量名为 `<BRAND>_GHAT_LOCAL_*`）：

| 变量 | 默认 | 含义 |
|---|---|---|
| `LOCAL_SESSION_SECRET` | 空 | **必填**：签名浏览器会话的 HMAC 密钥；空值在装配/启动预检时被拒绝 |
| `LOCAL_SESSION_COOKIE` | `GHAT_SESSION` | 本进程写入并读取的 host-only 会话 cookie 名 |
| `LOCAL_SESSION_SECURE` | `true` | 会话 cookie 的 `Secure`；仅明文 loopback 调试设为 `false` |
| `LOCAL_SESSION_MAX_AGE` | `28800` | 一次签名会话的有效期（秒） |
| `LOCAL_CSRF_COOKIE` | `GHAT_CSRF` | 登录表单的双提交 cookie |

- 两种身份体系**互斥**：`agentplane` 模式不构造独立身份，也不读取 `local_tokens` 或
  `users`；`local` 模式不保留 issuer / JWKS 坐标，也不构造控制台验证器。
- **local 的登录面由 web 监听器自己提供**：`rhosocial.user.identity.web.LocalLoginSurface`
  挂在调用方的 web 应用上（同 origin、host-only cookie、共享 `/static/webui` 资源），
  每次页面请求都重读账号行验证会话；停用账号、改密码（bump `session_epoch`）立即让旧
  cookie 失效。登录用户持有该部署的整套 scope 词表（单用户部署只有一个角色）。
- **local 的 REST 与 MCP 共用一个 `AsyncLocalTokenVerifier` 实例**（`Container.local_identity`）：
  摘要查 `local_tokens`，校验 `expires_at` / `revoked_at`，再读账号行；撤销或停用对两个面
  同时生效。令牌由 `rar-user token issue` 签发，原值只出现一次。
- **agentplane 的 Web 会话凭据是 `RHOSOCIAL_ACCESS`**，由同一身份块（同 issuer / audience /
  JWKS）经 agentplane 的 `AsyncKeycloakResolver`（背后是 `AsyncJwksCache`）验签，不是第二套实现。
- **agentplane 的 REST 与 MCP 复用同一个验证器对象**（`Container.identity_verifier`，一个
  `JwksCache`、一套 issuer / audience）。401 带 `WWW-Authenticate: Bearer` 挑战并指向
  RFC 9728 资源元数据文档（该文档由 REST 面自己发布），缺少 scope 则是 403；路由到 scope
  的映射与工具用同一套词表。解析出的 principal 发布在 `request.state.principal`（与 Web 面
  同一个接缝），控制器只收 `user_id`，**身份永不作为参数**。
- `local` 模式**不发布** RFC 9728 文档：没有外部发行者可发现，`/.well-known/...` 回答
  `404`，401 挑战不带 `resource_metadata`。
- 业务代码不得静态 import `rhosocial.user`；需要处只允许**动态 import**（`authorization/local.py`、
  `adapters/web/local_login.py`、`schema/identity.py`），缺包时给出明确错误而不是 import 崩溃。
- 身份表随本项目的 provision 计划一起建（库的命名查询 + `schema=GHAT_DB_SCHEMA`），
  外键也随之限定；`db init` 可重复执行。
- Keycloak 集成测试保持 opt-in（`AP_KEYCLOAK_E2E=1`），CI 不依赖 Keycloak。
- 守护：`tests/app/test_identity_modes.py`（无 `rhosocial.user` 静态 import、动态 import 只出现在上述三处、
  无必需的 OAuth 配置、无硬依赖声明）与 `tests/app/test_identity_settings.py`（canonical 身份坐标、
  `agentplane` 模式不构造独立身份、Web 面同一验证器、REST 与 MCP 共用 `Container.identity_verifier`
  的同一个对象）、`tests/adapters/test_local_identity.py`（登录 → 会话 → 页面、停用拒绝、本地令牌
  授权 REST/MCP、撤销即 401、PRM 404、限定 schema 的 DDL）。

### 委托链接：事由必填，且只能从服务词表里选

`delegated_request` 与 `repo.manage.request` 不直接执行动作，只签发一条一次性确认链接，
因此"为什么"必须随链接落库。两者都要求 `reason_codes`：本服务注册的两个 purpose 都有词表，
所以实际都必须给出事由；`repo.manage.request` 的字段声明为至少一条。

- 事由是**服务拥有的封闭词表**，不是自由文本。空选取 → `delegation.reason_required`；
  不在词表里的值（**包括任何自由文本句子**）→ `delegation.reason_unknown`；同一 code 给了
  两次 → `delegation.reason_duplicate`；条数不符合该 purpose 的基数 →
  `delegation.reason_cardinality`。四个码稳定，MCP / REST / Web 共用同一套判定。
- **先读再写**：只读工具 `delegated_purposes` 回答每个已注册 purpose 的词表，含每个 code
  的 label 与 risk、`reason_cardinality` / `reason_max_selected` 与 `reason_version`。
  `purpose` 可省略（省略即全部 purpose），`locale` 可省略（默认 `en`，`zh_CN` 可用）。
- **词表会变，所以必须在调用时读**：增加或退役 code 不触发工具 schema 变更，链接保留签发时
  快照的 label 与 version。把 code 列表背进提示词或硬编码在脚本里，迟早会过期，表现为
  `delegation.reason_unknown`——那不是权限问题，是读到了一份旧词表。

### 探针

| 路径 | 问什么 | 检查 | 失败后果 |
|---|---|---|---|
| `/livez` | 进程活着、事件循环能响应 | 无 | 重启容器 |
| `/readyz`、`/healthz`、`/health` | 这个实例能接请求吗 | `Database.ping()`（`SELECT 1`，2 秒上限） | 摘流，不重启 |

- 探针路径豁免身份凭证，也豁免任何数据库连接（探针要么零 I/O，要么自带一次短查询，不借用控制器的连接）。
- schema 一次性在启动时检查（`missing_tables`），结果写进 `/readyz` 的 body，但**不参与就绪判定**：建表是部署的事（命名查询由 backend CLI 应用），摘流不会把表建出来。
- ambient PAT 缺失、台账为空都**不算** not-ready：前者是按仓库绑定的正常模式，后者只是还没收到投递。
- `/readyz` 的 `auth_cache` 只对 **webhook 面**生效：webhook 的每次投签都从内存快照验，快照从未加载说明它无法回答任何投递，因此 webhook 面 503；快照过期但已加载仍 ready（旧的照样能验签），只在 body 里报 `stale: true`。REST / MCP 面只报告快照状态，不因它 not-ready——它们的凭证来自身份块（`local` 的本地令牌或控制台的 JWT），与快照无关。
- 各面通过 `Container.readiness(surface=...)` 传入自己是哪一个（`rest` / `webhook` / `mcp`）；REST 与 webhook 共用同一个 `create_app` 外壳（中间件、探针、metrics），但**路由不相交**：REST 只挂 `/api/v1/*`，webhook 只挂 `/webhooks/github`。
- `/livez`、`/readyz` 与 `ci_status.service` 都带 `build` 块（`revision` / `short_revision` /
  `number` / `built_at`）。`version` 是源码常量，区分不了两次构建；判断“线上是不是我刚推的
  那次”只能看 `build.revision`。它来自镜像环境变量（构建时由 `images.yml` 传入），
  **`null` 表示这个镜像是没盖章的（本地/自建），不是旧版本**。


### 分区维护：库拥有语法，本项目拥有口径

`schema/partitions.py` 曾是手写的：拼 `CREATE TABLE ... PARTITION OF` 字符串、自己
`BEGIN`/`COMMIT`、自己查 `pg_inherits`。这三件事现在都在
`python-activerecord-postgres` 的 partition 包里（`PostgresPartitionPlan` +
`AsyncPostgresPartitionMaintenance`，随 release 线分发），本项目只保留它故意不拥有的部分：

| 留在 tracker | 交给库 |
|---|---|
| 哪两张表、哪个分区列（`attempt_created_at`） | 计划语法、目录查询、DDL 渲染 |
| "一个月就是一个分区"这个业务口径 | 事务单元（两表一个事务） |
| `db partitions` 的 JSON 形状与文案 | `PairedDifference` 的成对漂移判定 |
| UTC 边界（显式 `+00`，不靠 session zone） | `relpartbound` 解析、dry-run |

两种计划形状，差别是重点：

- **无界策略**（早锚点 + 月 interval，无 horizon）用来**读**目录。库返回活树并附一条
  `issues` 说明没有有限视界——这是诚实的：本模块不声称知道"该有哪些月"，只描述
  "实际有哪些"；
- **有界策略**（已知月份的显式 bounds）用来**改**目录：创建用已知月份，删除先读
  出已有月份再造计划。

删除的 cutoff 必须是 aware datetime：库拿叶子的 `range_end`（本模块总写成 UTC instant）
与它比较，类型不配对是调用方错误，不是该静默转换成错误答案的东西。


### 日志：级别现在真的生效，但掩码仍靠手动

`GHAT_LOG_LEVEL` 从 setting 存在之日起就被读进 `settings.service.log_level`，
然后**从未被应用**——库的 quiet 默认（`WARNING`）一直生效，所以运维设 `INFO`
想拿查询日志，得到的和 `WARNING` 一样安静。`observability/bootstrap.py` 补上这
一步：根 logger 装一个 handler（库按设计从不自装），库的命名空间通过框架自己的
`configure_logging(level=...)` 设级。

框架把它设为"库自己的决定"，所以应用之后在某个具体 logger 上覆盖仍然赢——
`tests/observability/test_logging_policy.py` 守住这条，以及"重申策略不叠 handler"。

**凭据掩码由库负责，本项目不再有手动开关。** ORM 的 SQL 参数行只记 `DEBUG`（`INFO`
看不到），且未命名位置元组渲染为 `<N params: types>` 而不打印值——所以
`GHAT_LOG_LEVEL=INFO` 的生产默认下，PAT 与 webhook secret 不会进日志。曾经
`credentials/redaction.py` 用"把 logger 抬到 WARNING"兜住这件事，分支
`feature/logging-execution` 合入后该文件已删除。

模型写入上的日志上下文由库自己给：`save()` 的 insert/update 路径都带
`LogContext(model=..., operation="insert"/"update", object_name=..., schema=...)`，
所以每条 SQL 行能回答"是哪张表、哪个模型、什么操作"。调用方仍无法在模型写入上
挂自己的 `ParamMeta`——`save()` 没有透传参数的口子；但也不需要，上述两条默认
规则已经覆盖。真要按字段名精确掩码（例如某个业务自定义字段），在直接
`backend.execute(sql, params, options=...)` 的调用点传
`LogContext(param_meta=(ParamMeta(index=0, field="token", sensitive=True),))`。

### 读取规则（缓存一致性）

| 问题 | 回答来源 |
|---|---|
| run 的存在性 / 状态 / 列表 / latest | 每次都读 GitHub；读不到即报错 |
| attempt / job / step / log | 问了才读；已终结的执行（含其日志）是终态，此后缓存即答案——**但 step 分片例外**，见下 |
| "webhook 通道活不活" | 投递台账 `ghat_webhook_delivery`，只回答通道自身 |

webhook 可能丢失，run 也常在本系统之外创建、第一次被问到；所以正确性不能依赖它。
`find_runs` 这类读路径本身就能补齐漏收的 webhook。ETag 条件请求让"每次回源"不烧配额
（304 不计入额度）。

- **wait_for_run 不是后台轮询**：它是单次调用内的同步等待，逐轮读 GitHub，直到终态或超时。
- **不做的**：后台定时轮询、任务队列、轮询终止能力。

### 日志：一份合并文本，和一份限时才能取回的分片

GitHub 有两个日志来源，**不是一回事**：

| 来源 | 内容 | 可得性 |
|---|---|---|
| `GET /actions/jobs/{job_id}/logs` | 一个 job 的合并文本 | 90 天内随时可读，原样进 `ghat_job_logs`（**流程未变**） |
| `GET /actions/runs/{run_id}/logs` | zip：合并文件 + `<job>/<step 号>_<step 名>.txt` + `system.txt` | 合并文件与上面**逐字节相同**；按 step 拆分的文件只由 GitHub 在 run 结束后约 **1 小时**内提供 |

因此：

- **一小时是取回的截止时间，不是保存期限。** 取回并写进 `ghat_step_logs` 的文本就是普通数据，
  永久可读，任何读路径都不看这个窗口；窗口只决定"还能不能再补采"。
- **step 日志是采集，不是读取**。窗口外同一接口只返回合并文件，step 边界不可恢复；
  采集发生在 run 完成投递（`workflow_run` completed）与窗口内的读取请求，两者都是尽力而为，
  失败只记日志，不影响投递本身。**不在 `workflow_job` 完成时抓**：归档是 run 级的，
  run 结束前该端点一律 404（实测 12 job 矩阵，每个 job 完成都 404）。
- 归档文件异步写入，run 刚结束可能只有几份；读取路径重试（每次重新拉取，间隔 60 秒，
  最多 6 次），404/502/503 视为"还没好"同样重试。**webhook 侧的重试与读路径分开**：
  它只做 3 次 × 5 秒，拿不到就放弃，由窗口内的读请求补采，绝不占住投递。
- **webhook 触发的采集是异步的，并且已经落成持久化队列**（`controllers/capture.py` +
  `controllers/capture_worker.py`）：投递只做验签、落库、入队（`ghat_capture_jobs`），
  然后立刻回 GitHub；下载归档与写 step 日志由任一进程里的 worker 在租约下完成
  （`GHAT_CAPTURE_WORKER_ENABLED`，`SKIP LOCKED` 保证跨进程不重复）。按 run/job 去重、
  失败指数退避、超过 `GHAT_CAPTURE_MAX_ATTEMPTS` 即 `dropped`，已完成的行按
  `GHAT_CAPTURE_RETENTION_DAYS`（默认 7）清理。`ci_status.health.capture` 报各状态计数、
  最老 pending 等待、过期租约与终止原因。投递台账不再记 `capture` note——异步任务拿不到同步结果。
- 重试用尽后仍缺时，`get_job(refresh_logs=true)` 是显式的再试入口（同样 6 次预算）；
  `get_job` 的 `capture` 计数是**日志文件数**（`expected_logs` / `captured_logs`），不是 step 数：
  skipped 与从未开始的 step 在 GitHub 侧也没有文件。
  `capture.state` 为 `partial` 表示还可以再等，`closed` 表示 GitHub 已停止
  提供这个 run 的 step 分片、再试也补不回来（已采到的照常可读）——这两个状态就是给
  调用方判断"要不要再试"的。措辞上不要说成"日志过期"：过期的是 GitHub 的提供窗口，
  不是我们存下来的行。
- `ghat_step_logs` 与 step 一对一、**允许缺失**；缺行是答案（"没赶上采集"），不是可重试的 cache miss。
  读 step 时缺行必须如实报 `steps_without_logs` 与原因，**绝不拿别的 step 的文本顶替**。
**从 run 走到失败 step 的日志，只有一条路**（三层对象，一层一个工具，不重复）：

```
get_run(run_id)            → run 自身 + job 名册：job_id / name / status /
                             conclusion / duration_seconds / failed
get_job(job_id)            → 一个 job + 它的全部 step：状态、结论、起止、耗时、
                             failed、has_log / log_lines
get_job_log(job_id, step=N)→ 该 step 的原文
get_job_log(job_id)        → 失败 job 的失败 step；否则整个 job 的合并文本
get_job_log(job_id, whole_job=true) → 明确要合并文本
get_run_failed_logs(run_id)→ run 内失败 job 的失败 step，按逐字节相同的文本分组
```

- **steps 只属于 `get_job`**：`get_run` 不接受 `include_steps`，也不返回 failure 块；
  日志摘录同理，只在 `get_job_log`。run 级调用不会随矩阵规模膨胀，也不会出现两种拿 step 的方式。
- `get_run` 的 `jobs[].failed` 是唯一需要的导航字段；hint 直接给出 `get_job(job_id=…)`。
- `get_job` 的 hint 直接给出 `get_job_log(job_id=…, step=N)`；该 step 没采集到日志时，
  改指整个 job。
- `get_job_log(failed_steps_only=true)` 保留：一次拿全部失败 step 的文本，省掉多次调用；
  它是批量便利，不是第二套"哪个 step 失败"的判定。
- **不指定作用域时，失败 job 从失败 step 读起**（`default_failed_scope`，MCP 默认开启）：
  判断依据是 step 的**结论**，不是日志文本；回答带 `scoped_to_failed: true`，自行缩小范围的
  回答不能读起来像完整文档。`whole_job=true` 是明确的退路。失败 step 全都没采集到时**回退到
  合并文本**并附 `scope_note`，不能返回一个"step 里什么都没有"的空回答。默认路径**不重试**
  （只尝试一次采集，`retry=False`）：明确点名 step 的读取可以等归档，服务替调用方选的默认不能。
  REST/CLI 保持显式参数语义（默认不启用），默认值是模型工具的策略，不是核心流程的分支。
- `get_run_failed_logs` 只做**逐字节相等**的分组：一份原文 + 打印它的那些 step。不做任何
  "意思相同"的判断（那属于解释）。没采集到的失败 step 列在 `steps_without_logs`，绝不顶替；
  没有失败 step 的失败 job（`startup_failure`）列在 `jobs_without_failed_steps`，否则
  `jobs_failed` 的数对不上账。默认 `retry=False`：分组读取不等归档。
- `search_job_log` 与 `get_job_log` **同一个作用域参数**：不带 `step` 搜合并文本，带 `step=N`
  搜该 step 的文本；返回里的 `source`/`step` 说明行号属于哪个作用域。step 没采集到时
  报 `reason`（`capture_closed` / `not_a_step_archive` ...），**不把"没文档"说成"没匹配"**。
- `search_job_log` 默认 `prefer="tail"`：日志边跑边追加，结论在末尾；给**最后**那些匹配配
  上下文，匹配位置照样全报。`prefer="head"` 是"第一次出现在什么时候"的问法。
- 全绿的 job 不催着读日志——`has_log` 仍如实为 `true`，数据在那儿，只是 hint 不推。
- 失败判定只认 `FAILED_CONCLUSIONS`（failure / cancelled / timed_out / startup_failure /
  action_required / stale）：**`conclusion = null` 不算失败**，那是 GitHub 元数据还在生成中，
  "不是 success 就算失败"会虚报。

**step 日志是尽力而为的**：采集到就存，采集不到就不存。一个 job 的所有 step 都没有行时，
  读路径返回空 `sections` + `reason`，调用方的下一步是**读同一个 job 的合并日志**
  （`ghat_job_logs` / `whole_job=true` 或显式 `failed_steps_only` 之外的 `get_job_log`）自己分析——
  而不是指望我们再猜一次 step 边界。部分 step 有、部分没有时，同样只报有行的那几段。
- `system.txt` 是 runner 的调度记录（`Requested labels` / `Job defined at`），**不入库**。
- 判别归档形态只看结构：目录里有没有 `<step 号>_*.txt`。`system.txt` 与合并文件两种形态都有，
  不能当信号。
- 合并视图（`whole_job=true`、或 job 未失败 / 未运行时）走的是 `ghat_job_logs`，行为与引入
  step 日志之前完全一致。失败 job 的无参读取是**唯一**偏离该默认的路径，且回答自报
  `scoped_to_failed`。

### 连接池：一次数据库操作占一条连接

连接作用域是**每操作**的：控制器持有一个 `ConnectionSource`（`Database` 就是它的实现），
每个触及数据库的方法在数据库语句外面套 `async with self.connection()`，出块即归还。

- 每个正在执行的**数据库操作**占 `GHAT_POOL_MAX`（默认 10）里的一个名额，而不是每个请求；
- **长等待不算**：`wait_for_run` 在等 GitHub 的 300 秒里不占连接，只在每轮读库时短暂借用一次；
  日志下载、重试 `sleep`、空闲的 MCP 会话同理；
- 因此 `GHAT_POOL_MAX` 只需要覆盖"并发 SQL 数"，不需要覆盖并发请求数或长轮询数。

**这条是可以测出来的**，不是描述：池设 2、10 个并发请求、每个先等 8 秒再读库——
"先借后等"成功率 8/10、中位 24.6 秒；"先等后借"成功率 10/10、中位 8.6 秒
（`scripts/probe_connection_scope.py`）。适配层现在**一次都不借**，这也由会计数的假数据库
守着（`test_mcp_database`、`test_rest_auth_before_db`、`test_webhook_route_wiring`）。

**认证在这一层之前**。REST 与 MCP 先决定"这是谁"，控制器后借连接：

- 没有凭证 —— 直接 401，**零连接、零写入**；
- `agentplane` 的 JWT —— 用缓存的 JWKS 本地验签，不查库；
- `local` 的本地令牌 —— 摘要查 `local_tokens` 再读账号行，**一次短借用**（撤销与停用即时生效的代价）；
- webhook —— 从内存快照验签，不借连接。

所以一个未认证的请求不会先占住一条连接，也不会写库；那几个适配层测试用会计数的假数据库守住这条
（本地令牌那一次借用是显式的，测试按它计数）。新增的请求路径若先取连接再问"这是谁"，
就是退回了这个修复之前的形状。

快照本身每 TTL 最多刷新一次（`GHAT_AUTH_CACHE_TTL_SECONDS`，默认 30；`0` 关掉缓存回退到
按请求短查询），三个容器各一份，**没有后台轮询**：只有 webhook 流量会触发一次刷新。

**2026-10-30 的事故**：外部 PostgreSQL 在 10:20:28Z 终止了所有后端（`terminating connection due to
administrator command`），`/readyz` 的 2 秒预算在连接仍在建立时取消了 `acquire`，而库里的
`acquire` 只 `except Exception`——`CancelledError` 是 `BaseException`，于是**每取消一次就漏掉一个
许可**。十来个探测之后池子报 `available=0, in_use=0`，此后每个请求都等满 30 秒再 500，直到重启容器。
修复在 `python-activerecord` 的 `a55ebbd9`（本镜像从 `feature/backend-suggestions` 安装该库）；
在此之前若再遇到同样的日志，重启 web/mcp 容器即可恢复。

### 触发：默认照办，去重要显式要

`trigger_workflow` 默认就是**触发**——调用方说触发，就花 CI 分钟。要"确保这个提交跑过"而不是
"再起一次"，传 `if_absent=true`：按 workflow + sha 查 GitHub（不是查缓存，别人起的 run 恰恰可能是
缓存里没有的那个），已有则返回它并带 `dispatched: false`，一个 run 都不新起。MCP / REST / CLI 三处
参数同名（CLI 为 `--if-absent`）。

sha 从哪来：优先用调用方传的 `commit_sha`；不传才去读 `ref` 的 head。**读 head 需要 Contents read**，
只授了 Actions 的 fine-grained PAT 读不到（`Resource not accessible by personal access token`），
这时报 `invalid_argument` 并明说要传 `commit_sha`——**绝不因为查不了就照旧 dispatch**，那正是它要防的事。

**"已经跑过"指同一个 workflow**：同一 sha 上 `test.yml` 与 `images.yml` 各是各的，只有请求的那个
workflow 有 run 才算数。

### 连接池是健康的一部分

`ci_status` 的 `health.pool` 报 `in_use` / `available` / `max_size` / `acquire_timeouts`。
`available = 0` 且 `in_use <= 1`（读它的这次调用自己占一条）而 `max_size > 1` 是**许可丢失**而不是饱和：
等待不会恢复，只能重启——2026-10-30 的事故正是这个形状，而当时从外部看服务一切正常。
（不要用 `in_use = 0` 判定：这个调用本身必然持有连接，那个条件永远不会成立。）

### 时间与"最新"的语义

| 字段 / 参数 | 含义 |
|---|---|
| `created_at` | **GitHub 的创建时间**（attempt 的 `github_created_at`），不是本地入库时间 |
| `stored_at` | 本地入库时间，只回答"这个进程最近写了多少"，不要当成 run 的年龄 |
| `started_at` / `completed_at` | GitHub 的执行时间 |
| `latest`（`find_runs` / `/latest-run` / CLI `latest`） | **最新一次 run，不限分支**。要 main 就显式 `branch=main`；隐式回落到默认分支会安静地返回一条陈旧答案 |

**一条 run 必须自解释。** run 的返回（`find_runs` / `recent_runs` / `get_run`）带四组身份信息，缺一样
调用方就会做错决定：

| 组 | 字段 | 回答什么 |
|---|---|---|
| 哪个 workflow | `workflow: {name, path}` | 同一 sha 上常常有两个 run（`test.yml` + `changelog-check.yml`），只有这个能区分 |
| 哪个提交 | `commit: {sha, message, author, committed_at}` | 不用再回 shell 跑 `git log`；`author` 是写代码的人，`actor` 是触发的人 |
| 哪个 PR | `pr_number`、`base_ref` | 从 run 反查它属于哪个 PR、目标分支是什么 |
| 代码从哪来 | `head_repo`、`display_title` | fork PR 的代码不在本仓库；标题是 GitHub 给这次 run 的一句话 |

**`base_ref` 是补出来的，不是 run 自带的。** run 的 `pull_requests` 里才有 `base.ref`，而 GitHub
在 PR 关闭后就不再随 run 返回它——于是同一条 run 会出现 `pr_number: 127` 配 `base_ref: null`，
读起来像数据坏了。读单条 run（`get_run`）时若 `pr_number` 有值而 `base_ref` 为空，就向该 PR
查一次并写回（`QueryController._fill_base_ref`，尽力而为、失败不影响这次读），此后不再产生调用；
`find_runs(pull_request=N)` 走的是同一修复，因为它本来就把 PR 拿在手里。

`ghat_workflows.workflow_id = 0` 表示**未解析**，永远不等于"全部 workflow"：按 workflow 过滤时，
0 必须回源解析并写回；解析不到就报 `workflow_not_found`，静默去掉过滤会让调用方拿到全量还以为是筛选结果。

**等待预算来自历史，不是猜测。** `wait_for_run` 的 `timeout_seconds` 由该 workflow 最近完成 run 的
p90 决定：`trigger_workflow` / `rerun_run` 返回 `typical_duration_seconds`（`samples` / `p50` / `p90`），
超时的 `wait_for_run` 返回 `observed`（同样三项）与 `suggested_timeout_seconds`（p90 向上取整，
限制在 `[10, wait_max_seconds]`）。样本取**所有已终结**的 run，不只成功的：问题"多久结束"里，
二十秒就失败的那种也是一次真实的结束时间，只取成功会让常失败的工作流被低估。
新订阅 / 新 workflow 没有历史时，这两个字段是 `null`——**不要编一个数**，`hint` 会说明原因。

403 不都是权限问题：`This workflow is already running` 一类是 run 的状态冲突（`run_in_progress`），
只有真正的权限拒绝才是凭据问题。分类发生在 HTTP 客户端（`handle_error`），因为一旦抛成
`TokenPermissionError`，后面的 `map_api_error` 只会原样透传。

`ci_status` 的 `health.ingest` 用 `runs_added_last_5m/1h` 与 `backfill_suspected` 区分"还在回填"和"数据没了"。

### 分层：Model / Service / Controller / App

四个角色各有明确含义，**不要混用它们的名字**：

```
                    ┌─────────────────────────────────────────────────────┐
                    │ Authorization（authorization/）                     │
                    │ - **横切能力**：认证快照与验证，被适配层在控制器之前调用 │
                    │ - 唯一允许只读模型的横切包（loader.py 一个文件）      │
                    └─────────────────────────────────────────────────────┘
                         │                            │
        ┌────────────────┘                            └────────────────┐
        ▼                                                              ▼
┌─────────────────────────────────────────────────────┐
│  适配层（adapters/mcp、rest、cli）                   │
│  - 参数绑定/验证、认证接入、序列化、错误码映射        │
│  - 只调 controller，不碰模型                         │
└─────────────────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────┐
│  Controller（controllers/）                          │
│  - **一组流程**：触发、查询、订阅、投递、令牌…        │
│  - 取数、调 GitHub、落库的顺序写在这里                │
│  - 唯一写 ORM 查询的地方                             │
└─────────────────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────┐
│  Service（services/github/）                         │
│  - **能力封装**：GitHub 各资源的接口（协议 + 实现）  │
│  - 没有问题流程、没有存储、不 import models          │
└─────────────────────────────────────────────────────┘
                         │
                         ▼
┌─────────────────────────────────────────────────────┐
│  Model（models/）                                    │
│  - 只封装自己的数据行为：表映射、状态机、payload 解析 │
│  - 叶子，不反向依赖任何层                            │
└─────────────────────────────────────────────────────┘
```

**关键推论**：

1. **新增协议零改动核心**：加 GraphQL 或 gRPC 只加适配层
2. **流程只写一份**：判断与顺序在 controller，能力在 service，不因协议重复
3. **测试分层**：业务核心测试一份，协议适配层只测转换正确性

### 谁可以读模型

`authorization/` 与 `credentials/` 是两个横切能力包，它们各自只有一个文件 import
`models`，做的是**读**而不是流程：

| 包 | 读模型的那个文件 | 读的是什么 |
|---|---|---|
| `credentials/` | `pat/provider.py`、`resolver.py` | `ghat_pat_credentials`：凭据解析 |
| `authorization/` | `loader.py`（唯一） | `ghat_repo_webhook_secrets` + `ghat_repositories`：webhook 验签密钥快照 |

为什么值得开这个口子：**认证必须在拿到数据库连接之前发生**。webhook 的签名密钥按仓库
存在一张表里，"不读库就无法验签"意味着每个未认证请求都能先占一条连接；把这些 secret
一次批量读进快照（TTL 30 秒，懒刷新、单飞、copy-on-write）之后，验签就是内存比较，
认证失败的请求零连接、零写入。`GHAT_AUTH_CACHE_TTL_SECONDS=0` 关掉缓存，回退到旧的按请求
短查询——那是回滚开关，不是第二套实现。

`authorization/` 不得 import `controllers/` 或 `adapters/`（`tests/adapters/test_no_model_access.py`
守住这条），`services/` 仍然不得 import `models`，适配层仍然不得 import `models`。

### 硬规则（由测试守住）

| 规则 | 守住它的测试 |
|---|---|
| **禁止 unit of work**：没有跨模型事务、没有"这些模型一起提交"的 scope、没有提交后延迟任务，也没有为它们服务的锁与诊断 | `tests/core/test_no_unit_of_work.py` |
| 适配层不得在运行时 import `models` | `tests/adapters/test_no_model_access.py` |
| `services/` 不得在运行时 import `models`（它只封装能力） | 同上 |
| 只有 `MODEL_READERS` 列出的包可以读模型（`controllers`、`credentials`、`authorization`，以及 `models`/`core`/`database`/`views` 这些叶子） | 同上（`test_only_the_listed_packages_import_the_models`） |
| `authorization/` 不得 import `controllers/` 或 `adapters/`（它被这两层调用，不能反向依赖） | 同上（`test_the_authorization_package_imports_neither_layer_above_it`） |
| 必须能 `save()` 一次就是一次完整写；一条投递中途失败就停在那里，由下一次读修复 | 代码评审 + `tests/core/test_webhook_idempotence.py` |

**unit of work 是反模式，全局禁止出现。** 本项目的持久化语义是 ActiveRecord：

- 一个模型写自己的一行，写完整即完成；
- run / attempt / job / step 是一条投递里的**写序列**，不是原子单元。第 3 步失败就停在第 3 步，
  第 4 步不执行；下一次读（以 GitHub 为准）把缺的补上，投递台账记下"这次没处理成功"。
- 因此不需要 `transaction()`、`write_scope()`、`delivery_lock()`、`pending_*` 队列、
  事务状态诊断。出现其中之一，说明思路回到了 unit of work，应当删除而不是迁移。

> **看到 `TransactionError: No active transaction to rollback` 时先看时间。** 这条消息只可能来自
> ORM 的 `TransactionManager.rollback()` 在 level 0 上被调用，而本仓库没有任何代码开启事务
> （`tests/core/test_no_unit_of_work.py` 守住整个事务 API 面）。台账里 2026-10-30 06:13Z 之前的
> 4 条是拆除 UoW 之前的旧镜像留下的；之后的 80 条投递 0 失败。若将来再出现，那不是本项目的调用，
> 而是库的兜底掩蔽缺陷：`AsyncBackendPool.transaction()` 的 `except` 会用 rollback 的
> `TransactionError` 覆盖原始异常，真正的错误（例如重复插入的 `IntegrityError`）被藏起来了。

### 敏感决定的 step-up

换发 PAT 这类决定在提交前会检查令牌证据，而不是只信页面：

- `auth_time` 必须在 `GHAT_DELEGATED_STEP_UP_MAX_AGE`（默认 300 秒）之内；
- 配置了 `GHAT_DELEGATED_STEP_UP_ACR` 时，令牌的 `acr` 必须等于该值（例如要求 MFA）；
- 不满足时以 303 跳到重新认证地址：`GHAT_STEP_UP_URL`，默认由
  `GHAT_LOGIN_URL` 把 `/auth/continue` 换成 `/auth/step-up` 得到；`next` 指回当前
  链接页面，认证完成后回到这里重新提交（决定尚未记录，链接仍是 `pending`）。

重新认证由 user-app 的 `/auth/step-up` 发起（`prompt=login`、`max_age=0`、
`USER_STEP_UP_ACR`），完成后回到受信 `next`。决定与审计仍在资源服务器这一侧，客户端与
MCP 通道都不参与。

### 页面设计：一事一页面一操作

一个页面只服务一个操作，页面上的东西不许有二义性。这条对委托确认页、将来的控制台页面、
以及任何“从前端发起一次写操作”的页面都成立：

- **操作与目标由链接（或领域对象）决定，不由页面决定。** 页面负责呈现和发出“决定”，
  不负责选择“做什么、对谁做”。`manage_repos` 链接在签发时就带 `operation` 与
  `repository`，表单里没有任何能改这两样的字段；服务端也不读表单里的这两个名字——
  前端隐藏字段只是装饰，删掉它必须不影响结果。
- **一个页面只有一种动作。** 登记页不出现移除表单，移除页不出现登记表单；需要展示的
  其他信息（已登记仓库、链接详情）是只读上下文，不带可提交控件。
- **能确定的事情不要问。** 链接已指定仓库，页面就把仓库写出来，不再给一个可编辑输入框
  让用户“再选一次”。
- **共用组件抽出来**：头部（有效期、事由、剩余次数）、答案行、仓库列表、提交脚本各只有
  一份实现；页面之间的差异只体现在那一个动作上。
- **判据**：如果页面能产生两种不同的写操作，或者表单里存在能改变目标/操作的字段，就是
  二义性，应当拆成两页（或把该字段移进链接）。

### 委托确认页：页面内 AJAX，终态幂等

确认页（`delegated_view.html` / `manage_repos_register.html` /
`manage_repos_unregister.html`）的提交走 `fetch`，答案显示在页面上的状态区域，
**不跳转、不刷新**。原因不是风格：链接在 POST 时已经被兑换，跳到 POST
的结果页会让刷新、后退或重新打开落到一个已消费的 URL 上，把已经成功的操作显示成
"链接已过期"。

- 页面脚本是**框架的那一份**（`agentplane` 的 `shell/web/static/delegated.js`，
  经 `AgentplaneAssets` 挂载在 `/static/agentplane`），本仓库不再维护自己的提交脚本：
  它发送 `Accept: application/json` 与 `X-Requested-With: XMLHttpRequest`，
  `build_delegated_web_app` 的路由按内容协商回答 JSON（框架的
  `shell/web/delegated_json.py` 契约）：`state` / `decision` / `error_code` /
  `error_message` / `purpose` / `redirect` / `csrf_token` / `note`，执行有返回值时
  再加 `result`。提交监听挂在 document 上，页面重绘换掉表单后无需重新绑定。
- **本仓库只加一件东西**：`static/repo_list.js`。它监听共享脚本派发的
  `delegated:settled`，把 `detail.message` 写到列表上方的固定状态行，按
  `detail.answer.repositories` 用页面里的 `<template>` 重建列表（`textContent`，
  无 `innerHTML`），按 `detail.answer.row.registered` 与页面的 `data-window-mode`
  切换动作区。它不提交、不判定、不自己编文案，**也不发第二次请求**——答案里已经
  带着行与当前列表。
- 请求期间按钮与输入禁用；终态（completed / approved / denied / expired / invalid）
  之后整页的表单都不再提交。失败直接显示服务端的 `error_message`，页面不自行编造原因；
  成功与拒绝的文案来自 `_delegated_messages.html`（`<template data-delegated-messages>`
  里的 `data-state` 节点），六种语言齐全。
- 已消费的链接再次 POST 返回当前终态（幂等读取），不重新决定、不重复执行；`/result`
  的 payload 仍由 store 只发放一次，第二次读取回答状态与解释而不是 410。
- **step-up 是唯一允许的跳转**：JSON 回答带 `redirect` 时脚本才
  `window.location.assign`；HTML 回退仍是 303。
- 语言切换器与 CSRF 隐藏字段不变；`<noscript>` 说明无 JS 时答案会留在页面上、下方
  表单仍按原方式提交（HTML 回退）。阿拉伯语页面仍输出 `dir="rtl"`。
- **CSP**：两个 Web 应用（委托页与 capture 页）都带
  `Content-Security-Policy-Report-Only`（`adapters/web/security.py`），策略以
  `script-src 'self'` 起头；页面里不允许内联 `<script>` 或 `on*=`，因此脚本一律是
  静态文件、语言切换用 `locale.js` 的 `change` 监听。观察期结束后把同一策略切成强制头。

### 时间显示：存储 UTC、协议带偏移、页面本地并标时区

- **存储 / 领域**：aware `datetime`，恒 UTC。数据库连接用 libpq
  `options={"timezone": "UTC"}` 钉住会话时区，读出来就是 UTC。
- **协议**（MCP / REST / webhook）：ISO 8601 带偏移，统一 `+00:00`；绝不输出
  "2026-12-17 09:18 UTC" 这类本地化串。
- **页面**：`<time datetime="{{ value|instant_iso }}">{{ value|instant }}</time>`。
  服务端渲染 UTC 兜底并写明 UTC；`static/time_local.js` 在加载后按
  `Intl.DateTimeFormat` 换成读者时区并带时区名，`title` 保留 ISO。两个过滤器
  （`instant` / `instant_iso`）在 `adapters/web/format.py`，委托页与 capture 页的
  Jinja 环境都装了。
- 相对时间（"5 分钟后"）与绝对时刻来自同一个 instant，绝对时刻放进 `title` /
  `aria-label`，两者永远一致。
- 时长（`p90`、`max_age=300`、`timeout_seconds`）不参与时区换算。
- 不用 `%Z`：跨平台输出不一致，甚至可能是空串。

## 国际化（Web 界面）

界面语言固定为联合国六种工作语言：`en`、`zh_CN`、`ar`、`fr`、`ru`、`es`，源语言 `en`。
中文一律按现代汉语（简体中文）交付，`zh-TW` / `zh-Hant` 等标签也归一化为 `zh_CN`；
其他语言就近匹配（`fr-*`→`fr`、`es-*`→`es`、`ar-*`→`ar`、`ru-*`→`ru`；`pt`/`gl`/`ca`→`es`、
`uk`/`be`→`ru`、`fa`/`ur`→`ar`），其余回落 `en`。目录在
`adapters/web/locales/<code>/LC_MESSAGES/messages.po`，UTF-8，保留占位符。

阿拉伯语为 RTL：`base.html` 必须输出 `dir="rtl"`，样式不得用物理左右承载布局关键规则。
语言切换器位于顶栏，是下拉选择，列出六种语言的本语言名，当前语言即选中项；它不在页脚
重复出现。界面文案与方向按静态渲染测试验证，不为此走登录流程。

## Web 样式

浏览器页面的设计令牌与元素级样式来自共享包 `rhosocial-webui`（导入名
`rhosocial.webui`），本仓库只保留自己的布局与组件（`adapters/web/static/app.css`）。
`base.html` 依次加载 `tokens.css`、`base.css`、`app.css`；`app.css` 不得重新定义共享
令牌或做暗色令牌覆盖，派生令牌用共享令牌 `color-mix` 得到。

这些文件默认由本进程提供：委托页挂在 `/static/webui`，管理台（`/admin`）下是
`/admin/static/webui`，离线部署无需外网。`GHAT_WEB_ASSET_BASE_URL` 只替换模板里的
链接前缀（CDN / 反向代理），本地挂载始终保留。

## 委托链接与 MCP URL Elicitation

MCP 客户端支持 URL 模式的 elicitation 时（`mcp` SDK 2.x，`mode="url"`），签发的链接会
作为一次 elicitation 下发给宿主：服务器请求宿主把用户带到该 URL，返回的
`accept` / `decline` / `cancel` 只表示「用户是否同意打开」，**不是**对操作的批准。

- 两个 request 工具的返回都带 `display_origin`（scheme + host）与 `purpose_label`；
  宿主必须展示来源域名，**不得自动打开**，模型也不得自行抓取。
- elicitation 的 `elicitationId` 就是链接 uuid；`delegated_wait` 在任一终态发
  `send_elicit_complete` 通知宿主「站外交互已结束」。
- 决定与执行仍只发生在 `decide` / `execute`：subject 绑定、Keycloak 会话、参数摘要、
  授权窗口、执行次数与 `delegation_events` 都不经过客户端。
- `delegated_wait` 的终态词汇与 elicitation 对齐：`completed` / `declined` /
  `cancelled` / `expired`（内部状态仍是 `denied`，对外报 `declined`）。
- 失败是终态，但原因不能丢：`delegated_status` 的返回与 `delegated_wait` 的失败结果都带
  `error_code` 与 `error_message`（例如 `forbidden` + 服务端解释），调用方不必回到页面才知道该修什么。
  解释由服务端在失败时快照落库，后续轮询返回同一内容。
- 不支持 URL elicitation 的客户端行为不变：返回 URL 由调用方展示。
- **有回程通道才谈得上 elicitation**：MCP 的「能力」只是客户端声明，能不能把请求送回去
  取决于传输。默认 MCP 端点是 stateless Streamable HTTP（2026-07-28 单次交换），没有会话、
  没有回程，`elicit_url` 只能回落为返回 URL——这是正常路径，不是错误，日志里不应出现
  `NoBackChannelError` 堆栈。
- `GHAT_MCP_BACKCHANNEL=1` 显式改用 2025-era 有状态会话（`initialize` → `2025-11-25`、
  `Mcp-Session-Id`、GET 流），宿主才真正收到 `elicitation/create`。开启后的约束：会话在
  进程内（单 worker 或粘性路由，另一进程回 404）、代理不得缓冲 SSE 且读超时覆盖最长等待、
  `GHAT_MCP_SESSION_IDLE_TIMEOUT`（默认 1800）必须长于 `delegated_wait`
  （`GHAT_WAIT_MAX_SECONDS`，默认 300），否则会话在等待中被丢弃；没有
  `GHAT_DELEGATED_WEB_URL` 时开关没有可承载的工具。启动时对后两种错配各打一条 warning。
- `accept` / `decline` / `cancel` 只回答「是否同意打开」，都不是批准：链接仍为 `pending`，
  不触发执行，决定与执行仍只发生在 `decide` / `execute`。
- **完成通知按会话归属**：链接行记录「哪个 MCP 会话真正收到过 elicitation」
  （`elicitation_session`）与「是否已通知」（`elicitation_notified_at`，条件更新抢占）。
  只有该会话、且只发一次；未下发（回落）、换会话、重复读终态都不发。通知失败不重试，
  也不影响业务状态。这两列随本次 schema 变更新增；本项目无迁移，重建 schema 生效
  （存量链接 TTL 很短，重建不影响在办的业务数据）。

- **两种链接模式**：`once`（一次性兑换，`update_pat` / `add_pat`）与
  `session_window`（限时重复，`manage_repos`）。两者都强制绑定具体用户。
  - `manage_repos` 链接在签发时**同时指明操作与仓库**（`request_repo_management`
    的 `operation` / `repository` 都是必填）；目标输入的 `user` / `operation` /
    `repository` 全部由链接映射而来，页面提交的只有“决定”（移除页另加确认勾选）。
    因此同一链接既不能改操作、也不能改仓库，服务端也不读表单里的这两个字段。
  - 页面按操作分成两页：`manage_repos_register.html` 只有登记动作，
    `manage_repos_unregister.html` 只有移除动作；已登记仓库列表是只读上下文，不带表单。
  - `session_window` 的权威来自会话而不是 token：每次提交都要求本人登录、CSRF 与
    权限判定；未登录先走 OIDC 并回到原链接。
  - 窗口由 `expires_at` 限定，可选 `max_uses`；达到次数、过期或被撤销即失效。
  - 每次使用写入 `ghat_delegated_link_uses`（subject、action、参数摘要、结果），
    `uses` 计数用比较并交换的条件更新递增，跨进程不会超用。
  - 它没有单一终态，**不参与** elicitation 完成通知；`delegated_wait` 对它只会等到超时。
  - 页面在每个操作完成后保持可用，只有过期/撤销/次数用尽才锁定。
- 运维入口：`delegated revoke <token>`、`delegated uses <token> [--json]`、
  `delegated fail-stale <token> --older-than <seconds>`。
- 这两组列与新表随 schema 变更提供；本项目无迁移，重建 schema 或手工 ALTER 后生效。

**不要**把委托链接改写成表单型 elicitation 的输入 schema：那会丢掉状态机、授权窗口与
审计，也无法保证机密不经 MCP 通道回到模型。

## 技术栈

- **ORM**: rhosocial-activerecord（PostgreSQL 后端）
- **MCP 基础层**: rhosocial-agentplane（`[mcp]` extra）
- **身份/RBAC**: python-user（可选集成）
- **Python**: 3.10+

## 代码规范

1. **文件头注释**: 每个 .py 文件必须以路径注释开头（`# src/rhosocial/github_actions_tracker/xxx.py`）
2. **行宽限制**: 100 字符
3. **类型注解**: 使用 Python 3.8+ 兼容语法
4. **Sync/Async 对称**: 同步和异步 API 方法名完全一致，类名加 `Async` 前缀
### 同步与异步：谁对等，谁只有异步

**服务本身端到端异步**：adapters（REST/MCP 天然异步，CLI 用 `asyncio.run` 起一个循环）
→ controllers → services 的资源组（`GithubRuns` / `GithubRepositories` / `GithubWebhooks` /
`GithubCredentials`）→ `AsyncGithubClient` → `AsyncX` 模型。控制器里没有同步的 I/O 方法，
同步 `def` 只出现在 `__init__`、纯谓词和格式化助手上。

对等只存在于两层：

| 层 | 对等 | 说明 |
|---|---|---|
| `models/` | **是**，11 对 `X` / `AsyncX` | 关系加载器也有 `OrderedHasMany` / `AsyncOrderedHasMany`。同步孪生是给库外使用者保留的，**本服务不调用** |
| `services/github/client.py` | **是**，`GithubClient` / `AsyncGithubClient` | 唯一使用同步版的地方是调试命令 `adapters/cli/github_debug.py`（它会在事件循环里阻塞，仅调试用） |
| services 资源组 / controllers / adapters | **否，只有异步** | 协议（`RunReader` 等）就是异步的；不要期待存在 `SyncGithubRuns` |

`tests/models/test_sync_twins.py` 守住两件事：同步孪生能跑通一条完整链路（repo → … → step log），
以及每个同步类都有同表的 `Async` 孪生。新增实体时两半都要写，否则这条测试会失败。

5. **行结束符**: 使用 LF（Unix 风格）
6. **面向对象**: 领域逻辑放在对象上，不写成模块级自由函数。模块级函数只允许是协议适配层的
   路由/tool/命令处理器，或纯粹的格式化助手
7. **绝不手写 SQL，也绝不直接操纵后端**：数据存取一律先定义 ActiveRecord 模型，再通过模型
   与查询构造器（`where` / `update_all` / `delete_all` / `aggregate` / …）封装操作，由
   controller 组织流程、adapter 只调 controller。连接、驱动、语句文本都不是应用代码的事。
   **例外只有建表**：见"建表：命名查询 + 部署应用"。

### 建表：命名查询 + 部署应用

建表（含索引、schema、扩展、分区）**不在运行时代码里发生**，也不由本应用渲染 SQL 文本：

- 定义在 `schema/named_queries.py`：可导入模块里的普通函数，第一个参数是**该后端方言**，返回
  **PostgreSQL 类型化 DDL 语句**（`CreateTableStatement` / `PostgresCreateIndexExpression` /
  `PostgresCreateExtensionStatement` / `PostgresCreatePartitionStatement` / `DropTableStatement`）。
  语法与选项全部走该后端自己的 DDL，不新造跨后端抽象，也不复活模型级 `create_table` 一类入口。
- 应用由 `schema/provisioning.py` 决定：哪些语句、什么顺序、带什么参数，经
  `resolve_named_expression` 解析同一批点名后执行；`db init` / `db reset` / 测试夹具 / 部署脚本
  都只走这一条。
- 部署用 backend CLI 应用，**不经过应用代码**：

  ```sh
  python -m rhosocial.activerecord.backend.impl.postgres named-expression \
      rhosocial.github_actions_tracker.schema.named_queries.create_table \
      --force --param table=ghat_users --param schema=ghat
  ```

  `--force` 是必需的（CLI 默认拒绝非 SELECT 语句）；`--list` / `--describe` / `--dry-run` 用来读
  定义而不执行。`rhosocial-github-actions-tracker-db schema --commands` 按顺序打印整批命令，
  `--statements` 打印渲染后的 SQL（供评审），两者都不执行。
- 本项目的 schema 只有**一份**：`schema/model.py` 是数据，命名查询是它的 PostgreSQL 拼写，
  不存在第二份渲染供人对照。
- **唯一待在运行时的是月度分区**：写入落在哪个月取决于该次执行的触发时间（回填、跨月都可能），
  部署时无法预知，因此仍由 `schema/partitions.py` 在需要时创建（库的类型化分区维护）。
  这是有意的例外，不是漏网的 DDL。

## 测试规范

- 业务核心测试：协议无关，只写一份
- 协议适配层测试：每个协议各一份，只覆盖差异化部分
- 本地测试只涉及当前改动部分，单次任务不超过 180 秒

### 界面呈现：静态验证优先

模板、样式与文案的改动**静态验证即可**，不要为了「看一眼」而启动服务、登录、走完整跳转：

| 要验证的 | 怎么做 | 不要做 |
|---|---|---|
| 布局/间距/元素归属 | 用真实模板 + 真实 CSS 渲染一次，断言类名、结构、文案 | 起服务、登录、点进页面截图 |
| 文案与翻译 | 断言渲染结果里的字符串 | 走流程确认某句话 |
| 时间/数值格式 | 抽成纯函数（如 `_expiry_label`）后单测 | 等页面显示再读 |
| 样式类是否还存在 | 断言 `app.css` 里有对应选择器 | 目测 |

**登录、跳转、回调、CSRF、一次性兑换这类流程属于集成测试**：要验证的是流程本身（且通常是 opt-in、需要真实 Keycloak），不是页面长什么样。改样式时跑静态渲染测试 + 相关页面测试即可；不要用「走一遍」来当视觉检查。

参考：`tests/adapters/test_delegated_page_static.py`（无数据库、无 HTTP）。

## 目录结构

```
src/rhosocial/github_actions_tracker/
├── models/          # M：表映射、状态机、payload 解析（叶子）
├── services/        # S：能力封装，目前只有 github/（协议 + REST 客户端）
├── controllers/     # C：一组流程 + 它用到的行操作（run/repository/webhook）
├── authorization/   # A：认证快照与验证（loader.py 是唯一的模型读取点）
├── views.py         # V：协议无关的返回数据
├── config.py        # 设置：环境变量 → dataclass
├── database.py      # 连接池与每协程连接作用域
├── container.py     # 组合根：一次构造 settings + database + controllers
└── adapters/        # 协议适配层（每个协议一个 App）
    ├── mcp/         #   app.py + tools/ + resources/
    ├── rest/        #   app.py + routes/ + schemas/
    └── cli/         #   main.py + commands/ + db.py
```

`credentials/`（凭据 provider，自带表）、`authorization/`（认证快照，见上文"谁可以读模型"）
与 `schema/`（DDL）是横切能力包：`credentials` 与 `authorization` 各只有一个 import
`models` 的文件，且都只读不写。
