# 功能

## 三层对象，一层一个工具

从一次失败的 run 定位到失败的 step，本项目只提供一条路径：

```
get_run(run_id)              → run 本体与 job 名册（job_id / name / 状态 / 结论 / 耗时 / failed）
get_job(job_id)              → 一个 job 的全部 step（状态、结论、起止、耗时、failed、has_log）
get_job_log(job_id, step=N)  → 该 step 的原文
get_job_log(job_id)          → 失败 job 的失败 step；否则整个 job 的合并文本
get_job_log(job_id, whole_job=true)   → 明确要求合并文本
get_run_failed_logs(run_id)  → 整个 run 中失败 job 的失败 step，按文本分组
```

- step 只属于 `get_job`：`get_run` 不接受 `include_steps`，也不返回 failure 块；日志摘录同样只在 `get_job_log` 中提供。
- `get_job_log(failed_steps_only=true)` 是批量便利：一次读取全部失败 step 的文本，省去多次调用。该参数不是第二套“哪个 step 失败”的判定方式。
- 失败 job 在不指定作用域时，从失败的 step 读起，并带 `scoped_to_failed: true`。作用域由 step 的结论决定，不由日志文本决定。
- 全部通过的 job 不会被催促读取日志：`has_log` 仍然如实为 `true`，数据已经存在，只是提示不会主动推荐读取。

## 一条 run 自己说清楚是谁

同一个提交上常常有两条 run（`test.yml` 与 `changelog-check.yml`），所以 `find_runs` / `recent_runs` / `get_run`
的返回都带四组身份信息，缺一组调用方就可能做错决定：

| 组 | 字段 | 回答什么 |
|---|---|---|
| 哪个 workflow | `workflow: {name, path}` | 同一 sha 上的两条 run 靠它区分 |
| 哪个提交 | `commit: {sha, message, author, committed_at}` | `author` 是写代码的人，`actor` 是触发这次 run 的人 |
| 哪个 PR | `pr_number`、`base_ref` | 从 run 反查所属 PR 与目标分支 |
| 代码从哪来 | `head_repo`、`display_title` | fork PR 的代码不在本仓库；标题是 GitHub 对这次 run 的一句话 |

`base_ref` 是补出来的，不是 run 自带的：GitHub 在 PR 关闭后就不再随 run 返回 `base.ref`，于是会出现
`pr_number` 有值而 `base_ref` 为空。读单条 run 时会向该 PR 查一次并写回，之后不再产生调用。

## 两个日志来源

| 来源 | 内容 | 可得性 |
|---|---|---|
| `GET /actions/jobs/{id}/logs` | 一个 job 的合并文本 | 90 天内随时可读，并存入 `ghat_job_logs` |
| `GET /actions/runs/{id}/logs` | zip：合并文件 + `<job>/<step 号>_<step 名>.txt` | 按 step 拆分的文件只由 GitHub 在 run 结束后约一小时内提供 |

**这一小时是取回截止时间，不是保存期限。** 取回并写入 `ghat_step_logs` 的文本就是普通数据，可以永久读取。截止时间唯一决定的是是否还能继续补采。

## 引用一个 workflow：path、文件名、数字 id

显示名不是引用方式。`name:` 写在 workflow 文件里，因此同一个文件在不同分支可以有不同的名字。请使用 path 或数字 id。

例如，`vistart/Dockerfiles` 的 `build_and_deploy.yml` 就同时使用过 "php - Build and Deploy"、
"vlmcsd - Build and Deploy" 和 "ubuntu - Build and Deploy" 这几个名字。

`ghat_workflows.workflow_id = 0` 表示**未解析**，永远不等于"全部 workflow"：按 workflow 过滤时会回源解析并
写回；解析不到就报 `workflow_not_found`。静默去掉过滤会让调用方拿到全量还以为筛选成功。

## 失败判定

只有 `FAILED_CONCLUSIONS` 判定为失败，包括 failure、cancelled、timed_out、startup_failure、
action_required 与 stale。`conclusion = null` **不算失败**，那表示 GitHub 仍在生成元数据。

## webhook 降低延迟，但不是权威来源

webhook 投递可能丢失，run 也常在本系统之外创建。因此 run 的存在性、状态、列表与 latest
每次都回源 GitHub；读不到就报错，服务绝不降级返回缓存答案。

`repo subscribe` 已经完成应用侧的工作：生成或保留该仓库的 secret，并用该 secret 与配置的
`RHOSOCIAL_GHAT_WEBHOOK_URL` 创建或更新 GitHub hook（`--no-hook` 可关闭）。CLI、REST 与
agentplane 动作走同一条路径。GitHub 拒绝时（没有 Administration 写权限）secret 保持待推送
状态并只显示一次；这不是自动修复。

健康检查是被动的，没有后台定时器。`trigger_workflow` 与 `rerun_run` 返回 `webhook` 块：
距上次投递在 `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS`（默认 21600 秒，即六小时）内为
`fresh`；通道静默、已发出一次 GitHub ping 为 `pinged`；ping 不通为 `failed`。失败只报告，
绝不自动修复。用户自己选择 `webhook_register` 或 `webhook_unregister`；两者都是需要
`ghat.credentials:write` 的明确 MCP 动作，都不是任务，也不携带 secret。
`webhook reconcile` 与 `webhook ping-all` 是运营者的一次性 CLI 命令，不是 watchdog。

## 两种身份模式，一个领域核心

部署装配时选定一套身份模式并保持不变：`local` 或 `agentplane`。业务核心不变。

| | `local`（独立身份） | `agentplane`（控制台） |
|---|---|---|
| 浏览器登录 | `rhosocial.user.identity.web.LocalLoginSurface`：用户名与密码 | Keycloak OIDC |
| 浏览器 cookie | host-only 签名会话 cookie，带 `session_epoch` | 父域 `RHOSOCIAL_ACCESS` |
| REST / MCP 凭证 | 不透明本地令牌，只存摘要 | 短期 Keycloak JWT，本地验签 |
| RFC 9728 元数据 | `404`——没有外部发行者可公布 | `200`，指向 Keycloak |
| 身份表 | 位于应用自己的 schema | 没有身份库的用户/角色表；`ghat_users` 只是应用的不透明所有者映射，不是发行者目录的副本 |
| SSO | 跨应用没有 | 控制台的 realm |

模式是部署时的选择，没有运行时回退。身份永不作为领域动作的输入；服务只保存不透明的
`(issuer, kind, subject)` 所有者键，与身份库之间没有共享表或外键。

## 用户任务与自助页

有些改动必须由人在浏览器里完成：把 GitHub 令牌放进本服务，以及登记或解除用户对某个仓库
的访问。agent 做不了这两件事——它没有你的 PAT，而 MCP 通道在结构上不能携带机密。因此
tracker 交给本人的是**用户任务（user task）**，不是一条授予权限的链接：

| agent 做什么 | 人做什么 | 行记录什么 |
|---|---|---|
| `task_request` 指明一个动作（`pat_add`、`pat_update`、`repo_register`、`repo_unregister`）、一个目标与一段事由 | 在自己的会话里打开 `/admin/tasks/{uuid}`：读事由、看只读的目标、填写表单、提交或拒绝 | `pending` → `completed` / `declined` / `expired`，并带 `source` 与 `outcome` |
| `task_wait`（有界长轮询）或 `task_status` | 完成后不必再做别的 | 同一行 |

- **任务不携带任何能力。** 它是绑定到创建时 subject 的不可猜 uuid：不是签名令牌，也不授予
  任何东西。打开它仍要认证本人的浏览器会话，动作以**本人的权限**执行，走与普通页面完全相同的
  Action 与 scope 表。任务不新增权限路径。
- **三个终态，失败不是其中之一。** `completed` 记录 `source`：页面执行了动作时为
  `executed`，后置事实本来就已经成立时为 `observed`（例如本人用 CLI 做完了）。
  `outcome.status` 为 `succeeded` 或 `failed`，失败时带 `error_code`。`declined` 立即结束
  等待；`expired` 由 `expires_at` 推导（`RHOSOCIAL_GHAT_TASK_TTL_SECONDS`，默认 900 秒），
  从不作为状态存储。`task_wait` 超时不是结果：任务仍是 pending。
- **同一目标只允许一个等待中的任务。** 对同一归一化目标（仓库为 `owner/name`，令牌为
  alias）再次 `task_request`，返回已经在等的那一个，而不是再建一条；因此同一仓库的登记与
  解除不可能同时待办。
- **收件箱找得到。** `/admin/tasks` 列出本主体等待中的任务，以及最近 24 小时内过期的任务。
  已完成的历史属于审计与 agent，不进收件箱。
- **自助页不需要任务。** `/admin/manage` 是本人的页面，做同一批事——PAT 列表、新增、轮换、
  移除；仓库登记与解除——并显示 webhook 状态。

页面原样显示 agent 的事由，并标明“由助手提供、未经核实”。目标是只读的，表单只包含该动作
需要的字段，本人无法改变做什么、对谁做。页面就地提交；进入终态后不再接受提交。文案提供
`en`、`zh_CN`、`ar`、`fr`、`ru`、`es` 六种语言，阿拉伯语页面输出 `dir="rtl"`。

**证据来自身份模式，不来自页面。** console 检查 JWT 的 `auth_time` 与 `acr`；standalone
没有 claims 可读，因此在会话超过阈值时要求本人重新输入密码。两种判定都在本地完成：这些
路径上的任何请求都不回源 console 或 issuer。只有 `RHOSOCIAL_GHAT_TASK_WEB_URL` 指明了
浏览器真正能打开的地址时，任务工具才会提供。

## 权限是测出来的，不是假设的

fine-grained PAT 的 Actions 权限按仓库生效，因此凭据级的 `can_write_actions` 不等于对每个
仓库都有权限。探测结果保存在 `ghat_credential_repository_capabilities`，按
`(凭据, 仓库)` 唯一。`ci_status.trigger_scope` 逐个仓库报告 `trigger_allowed`：只有实测
Actions 写入成功才为 true，实测被拒为 false；没有行时是未知——按 false 报告，并给出
`capability not measured for this repository`。

`pat_add` 探测用户登记的第一个仓库。探测失败时凭据保留，能力保持未知。
`credential pat refresh --name … --probe-repo owner/repo` 记录另一个仓库的答案；调用
`trigger_workflow` 之前，先读工具的能力报告。本服务无法铸造或轮换 PAT——GitHub 没有这样的
API——因此令牌经任务页送达，由本人自己创建并粘贴；对本人已持有的令牌，`pat_update`
就是这次交接。

## 自动化边界

属于自动完成（本服务负责）：`repo subscribe` 成功时的 hook 与 secret；被动 `webhook` 检查
与明确的 `webhook_register` / `webhook_unregister` 动作；凭据探测与按仓库记录能力；
任务的生命周期——创建、去重、过期与收件箱。

不属于自动完成（运营者负责）：公网域名、DNS、TLS 证书、路由器/防火墙规则，以及网关端口
转发 / UPnP / NAT。本服务只写 GitHub hook，从不与网关通信，也从不创建 DNS 记录、证书或
端口映射。GitHub 的 webhook 投递只走 IPv4，因此 webhook 路径需要 DNS `A` 记录与公网 IPv4
路由；`AAAA` 记录可以服务一般的 IPv6 客户端，但不是 webhook 的路径。`GHAT_WEBHOOK_URL`
必须已经是可达的 URL，并带上真实映射端口。URL 不可达时，`webhook_register` 仍会写入 hook，
但无法让网络工作：被动检查会一直报告 `failed`，直到运营者修好 DNS / NAT / UPnP / 防火墙。
