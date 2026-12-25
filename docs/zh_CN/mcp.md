# MCP 接口

MCP 是面向编码 agent 的主要接口。本页说明端点、认证、scope、每个工具的输入与输出、两个 resource，以及 `hint` 如何指示下一步操作。
REST 与 CLI 见 [REST 接口](rest.md) 与[命令行](cli.md)。

## 端点与认证

- 端点：`http://127.0.0.1:8001/mcp`，使用 Streamable HTTP；配置 TLS 后使用 `https://<主机>:8001/mcp`。
- `local` 模式下每个请求携带 `Authorization: Bearer <本地令牌>`。令牌由独立身份签发
  （`rar-user token issue --user <id> --scope ...`）：摘要到 `local_tokens` 里查，校验过期与撤销，
  并重读账号行，因此撤销的令牌或停用的资料一律 `401`。每个工具还需要下表列出的 scope。
- 配置 `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER` 时，端点改为验证该 issuer 签发的访问令牌（本地用 JWKS 验签，`RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE` 为受众）。
- 三个任务工具（`task_request`、`task_wait`、`task_status`）只在 `RHOSOCIAL_GHAT_TASK_WEB_URL`
  指明任务页所在、浏览器可访问的地址时提供；为空意味着没人能打开任务，工具就不提供。

## 工具与输入输出

20 个工具分为三组：只读查询、用户任务与显式 webhook 动作，以及三个会消耗 CI 分钟的写工具。

| 工具 | 主要输入 | 主要输出 | scope |
|---|---|---|---|
| `ci_status` | `repository`（可选）、`include_repositories` | 服务身份、构建、能力、健康、连接池、存储、仓库列表 | `ghat.status:read` |
| `capture_status` | `state`（可选）、`limit`（上限 200）、`offset` | `summary`（各状态计数、最老等待、过期租约、终止原因）、`jobs` 一页、`hint` | `ghat.status:read` |
| `list_repos` | `repository` / `limit` / `offset` / `refresh` | 列表模式 `items[]`；单仓库模式含 `workflows[]` | `ghat.repos:read` |
| `find_runs` | `repository`，以及可选 `workflow`、`branch`、`commit_sha`、`pull_request`、`status`、`latest`、`include_jobs`、`limit`、`offset` | `items[]`；每项含 workflow、commit、PR、attempt 与状态 | `ghat.runs:read` |
| `recent_runs` | `repositories[]`（最多 20）、`branch`、`workflow`、`limit`（最多 10） | `repositories[].runs[]`，每个仓库可带 `error` | `ghat.runs:read` |
| `get_run` | `run_id`、`repository`、`attempt`、`include_jobs` | run 身份、`jobs[]` 名册、`timings`、`hint` | `ghat.runs:read` |
| `get_job` | `job_id`、`repository`、`refresh_logs` | job、`steps[]`、`capture`、`hint` | `ghat.jobs:read` |
| `get_job_log` | `job_id`，以及可选 `repository`、`step`、`whole_job`、`failed_steps_only`、`tail`、`grep`、`from_line`、`to_line`、`context`、`ignore_case` | `sections[]`、行号、`truncated`、`empty_reason`、`hint` | `ghat.logs:read` |
| `search_job_log` | `job_id`、`query`，以及可选 `repository`、`step`、`context`、`max_matches`、`ignore_case`、`prefer` | `matches`、行号、`source`，以及缺失时的 `reason` | `ghat.logs:read` |
| `get_run_failed_logs` | `run_id`，以及可选 `repository`、`tail` | `groups[]`、`steps_without_logs`、`jobs_without_failed_steps` | `ghat.logs:read` |
| `wait_for_run` | `run_id`、`repository`、`timeout_seconds`、`poll_interval_seconds`、`include_jobs` | 最终或当前状态、`observed`、`suggested_timeout_seconds`、`hint` | `ghat.runs:read` |
| `wait_for_job` | `run_id`；可选 `repository`、`job_id`、`job_name_prefix`、`failed_first`、`timeout_seconds`、`poll_interval_seconds`、`from_job_id` | 单个 job 的状态、结论、attempt、`timings`、`cursor`；超时则给出候选名册、`observed` 与 `suggested_timeout_seconds` | `ghat.jobs:read` |
| `task_request` | `action`（`pat_add` / `pat_update` / `repo_register` / `repo_unregister`）、`target`（凭据 alias 或 `owner/repo`）、`intent`（≤ 512 字符） | `uuid`、`url`、`action`、`target`、`intent`、`expires_at`、`display_origin`；只有客户端能呈现 URL 时才有 `elicitation` | `ghat.tasks:write` |
| `task_wait` | `uuid`、`timeout_seconds`（不超过 `RHOSOCIAL_GHAT_WAIT_MAX_SECONDS`） | `completed`（带 `source` 与 `outcome`）、`declined`、`expired`，或任务仍 pending 时的 `timeout` | `ghat.tasks:read` |
| `task_status` | `uuid` | 同一份状态，不等待 | `ghat.tasks:read` |
| `trigger_workflow` | `repository`、`workflow`、`ref`、`inputs`、`if_absent`、`commit_sha` | `run_id`、`dispatched`、`attempt`、`typical_duration_seconds`、`webhook`（`fresh` / `pinged` / `failed`）、`hint` | `ghat.runs:write` |
| `rerun_run` | `repository`、`run_id`、`failed_only` | `attempt`、`previous_attempt`、`advanced`、`reran_jobs`、`webhook`（`fresh` / `pinged` / `failed`）、`hint` | `ghat.runs:write` |
| `webhook_register` | `repository` | `state`（`pushed` / `no_secret` / `failed`）、`webhook_id`、`error` | `ghat.credentials:write` |
| `webhook_unregister` | `repository` | `repository`、`deleted` | `ghat.credentials:write` |
| `cancel_run` | `repository`、`run_id` | 取消结果与 `hint` | `ghat.runs:write` |

所有时间戳均为 UTC，ISO-8601 带显式偏移。列表的键名固定：空结果与非空结果使用同一个键，调用方不需要判断两种形状。

## 权限（scope）

scope 的写法是 `<服务>.<资源>:<动作>`。OAuth 授权与本地令牌使用同一套词汇；令牌只携带签发时授予的 scope。

| scope | 授予什么 |
|---|---|
| `ghat.status:read` | `ci_status`、`capture_status` |
| `ghat.repos:read` | `list_repos`、读取仓库的 workflow 列表 |
| `ghat.runs:read` | `find_runs`、`recent_runs`、`get_run`、`wait_for_run`，以及两个 MCP resource |
| `ghat.jobs:read` | `get_job`、`wait_for_job` |
| `ghat.logs:read` | `get_job_log`、`search_job_log`、`get_run_failed_logs` |
| `ghat.runs:write` | `trigger_workflow`、`rerun_run`、`cancel_run`——消耗 CI 分钟、并可能触发部署的权限 |
| `ghat.tasks:write` | `task_request`——请人新增或轮换令牌，或登记 / 解除仓库访问 |
| `ghat.tasks:read` | `task_wait`、`task_status` |
| `ghat.credentials:write` | 显式的 `webhook_register` 与 `webhook_unregister` 动作；以及人在任务页或管理页上执行令牌动作时所需的 scope |
| `ghat.repos:write` | 人在任务页或管理页上登记 / 解除仓库访问时所需的 scope |
| `ghat.admin:admin` | 运营面：通过 REST 与 CLI 管理凭据和仓库订阅 |

`ghat.tasks:write` 只允许 agent **请求**。动作本身在人的会话里执行，按普通页面所用的
scope 判定：令牌动作用 `ghat.credentials:write`，仓库访问用 `ghat.repos:write`。
任务不新增权限路径。

`ghat.runs:write` 要窄：它是唯一一个使用后可能产生部署的 scope。只读日志的调用方需要 `ghat.runs:read`、`ghat.jobs:read` 与 `ghat.logs:read`，别的都不需要。

## 仓库、身份与 `list_repos`

`list_repos` 回答的是“我能问什么”，答案取决于提问的是谁：

- **有已验证身份时**，列表里是该用户自己登记的仓库。运营者用 CLI 订阅、但该用户没登记的仓库不会出现——登记是用户对全局仓库行的一条访问关系。
- **凭证未对应到本地用户时**，列表是全部已订阅仓库，包括早于任何用户的旧行。
- **空列表不等于“什么都没跟踪”**，只表示这个调用方没有登记任何仓库；登记方式是任务
  （`task_request`，`action="repo_register"`）或自助管理页，不是让运营者去订阅。
- **传 `repository=owner/repo`** 时返回该仓库详情与 `workflows[]`（路径、名称、数字 id、状态），而不是列表。在别处把 workflow 的 `path`（而不是显示名）当作 `workflow` 参数：同一个 workflow 文件在不同分支上的显示名可能不同。
- 仓库被跟踪但未对当前用户登记时，报 `repository_not_registered`，不是 `repository_not_subscribed`；两者的修法不同。

`ci_status` 遵循同一条规则：有身份时只报告该用户的凭据与登记，并在回答里附 `user_id`。

触发权限按仓库报告，而不是按凭据。`capabilities.trigger_scope` 逐个仓库给出
`trigger_allowed` 与 `reason`：只有在该仓库实测 Actions 写入成功才为 true，实测被拒为
false；`ghat_credential_repository_capabilities` 没有对应行时是未知——按 false 报告，并给出
`capability not measured for this repository`。凭据级的 `can_write_actions` 只是最近一次探测
结果，不等于对每个仓库的权限。`pat_add` 会探测用户登记的第一个仓库；探测失败时凭据保留，
能力保持未知。`credential pat refresh --probe-repo owner/repo` 记录另一个仓库的答案；调用
`trigger_workflow` 之前，先通过这份报告读取该仓库的答案。绝不要假设写入权限。

## 采集队列

`capture_status` 报告后台采集队列——投递之后抓取 job 日志与 run 归档的那些行。它返回 `summary`（各状态计数、最老的 pending 等待、过期租约与终止原因）、按 `state` / `limit` / `offset` 取的一页 `jobs`，以及 `hint`。

- 队列不存日志文本，也不存凭据；一行只显示目标、尝试次数、租约持有者与到期时间，以及最近一次原因。
- `expired_leases` 长期偏高说明 worker 在心跳之前就死了；`dropped` 表示某行用完了 `RHOSOCIAL_GHAT_CAPTURE_MAX_ATTEMPTS`。
- 该工具只读。要重试某个已放弃的目标，对其 job 调 `get_job(refresh_logs=true)`，或使用队列的管理路由（见 [REST 接口](rest.md) 的采集队列一节）。
- 当前进程没有配置队列时，工具回答 `service_unavailable`。

## 用户任务

有些改动必须在浏览器里、由本人完成：新增或轮换 GitHub 令牌，以及登记或解除用户对某个
仓库的访问。agent 两件都做不了——它没有本人的 PAT，而 MCP 通道绝不能携带机密。因此它只
**请求**，用一条**任务**：

| 动作 | 人在任务页做什么 |
|---|---|
| `pat_add` | 在一个尚未存在的 alias 下输入 fine-grained PAT |
| `pat_update` | 替换某个已有 alias 下的令牌 |
| `repo_register` | 登记本人对指定仓库的访问，并选择凭据 |
| `repo_unregister` | 解除本人对指定仓库的访问 |

`task_request` 接收 `action`、`target`（凭据 alias，或仓库的 `owner/repo`）与不超过 512 字符的
`intent`，回答 `uuid`、`url`、`action`、`target`、`intent`、`expires_at` 与 `display_origin`。

- **任务不是授权。** 它是绑定到创建时 subject 的不可猜 uuid：不携带任何能力、不携带机密，
  也不授权任何动作。打开页面仍要认证本人的浏览器会话，动作以**本人的权限**执行，走与普通
  页面相同的 Action 与 scope 表。令牌在页面上输入，绝不进入 MCP 参数或结果。
- **三个终态，失败不是第四种。** `completed` 带 `source`（页面执行了动作时为 `executed`，
  后置事实本来已成立时为 `observed`——例如本人用 CLI 做完了）与 `outcome.status`
  （`succeeded` 或 `failed`，失败时带 `error_code`）。`declined` 立即结束等待。`expired`
  由 `expires_at` 推导（`RHOSOCIAL_GHAT_TASK_TTL_SECONDS`，默认 900 秒）；超过截止时间的
  pending 任务只是不再可执行。失败（例如用户不允许复用某个 alias）是 `completed` 的一项
  结果，由 `outcome` 说明。
- **同一目标只允许一个等待中的任务。** 对同一归一化目标（仓库为 `owner/name`，令牌为
  alias）再次 `task_request`，返回已经在等的那一个，而不是再建一条；因此同一仓库的登记与
  解除不可能同时待办。
- **`pat_add` 不覆盖已有凭据。** alias 已存在时以 `conflict` 拒绝；凭据属于该用户时请用
  `pat_update`，或者让本人换一个 alias。
- **证据来自身份模式。** console 模式下页面检查 JWT 的 `auth_time` 与 `acr`；standalone
  没有 claims 可读，因此在会话超过阈值时要求本人重新输入密码。两种判定都在本地完成：
  任务路径上的任何请求都不回源 console 或 issuer。
- **审计留在服务端。** `ghat_task_events` 记录创建、查看、决定与结果。令牌值和任务的私有
  字段都不经 MCP 通道；工具回答只有公开投影。
- **文案已翻译。** 任务页与收件箱提供 `en`、`zh_CN`、`ar`、`fr`、`ru`、`es`；`zh-TW` 等
  中文标签归一化为 `zh_CN`，不支持的语言回落 `en`。阿拉伯语页面输出 `dir="rtl"`。

流程是：请求 → 展示 URL → `task_wait`（或 `task_status`）→ 按结果处理。

```
task_request(action="pat_update", target=<「work」这个 alias>,
             intent="已存的令牌过期，CI 读取在失败")
                                    → uuid、url、action、target、intent、expires_at、display_origin
task_wait(uuid=<uuid>, timeout_seconds=300)
                                    → completed（source、outcome）/ declined / expired / timeout
task_status(uuid=<uuid>)            → 同一份状态，不等待
```

`task_wait` 是有界长轮询。`timeout` 表示任务仍是 `pending`——它不是错误，也不是结果；再调
一次，或用 `task_status` 读。本人打开页面时看到的是原样事由（标注“由助手提供、未经核实”）、
只读的目标，以及一个拒绝按钮；进入终态后页面不再接受提交。

展示任务时，`display_origin`（scheme 与 host）要和 URL 一起给出。只有 `url` 里的地址才是
任务页；别的主机不是本服务。不要自动打开，也不要自行抓取。

### webhook 登记是决定，不是副作用

`repo subscribe` 已经用同一次操作登记 secret 并创建或更新 GitHub hook，取进程启动时读到的
`RHOSOCIAL_GHAT_WEBHOOK_URL`（含映射端口）。`--no-hook` 可关闭。CLI、REST 与 agentplane
动作走同一个控制器路径。

MCP 面把用户的选择显式化：

- `webhook_register` 为一个仓库创建或更新**本服务**的 hook，使用其已保存的 secret 与
  `GHAT_WEBHOOK_URL`。它需要 `ghat.credentials:write`，不是任务，也不携带 secret。它的
  `state` 是 `pushed`、`no_secret` 或 `failed`；`failed` 表示 GitHub 写入本身没有成功。即使
  写入成功（`pushed`），下一次被动检查仍可能是 `failed`：那表示 hook 已写入，但网络不可达。
- `webhook_unregister` 删除本服务在某仓库上的全部 hook。订阅仍然保留；GitHub 只是在这之后
  不再推送事件，直到有人重新登记 hook。scope 相同，规则相同：不是任务，也不携带 secret。

登记 hook 不等于让 URL 可达。即使 `GHAT_WEBHOOK_URL` 指向网络无法到达的名字，
`webhook_register` 仍会写入 GitHub hook；它无法修好 DNS、NAT、端口转发、TLS 或防火墙。
这会在下一次被动检查里表现为 `webhook.state = "failed"`（ping 不通），而不是自动修复。

健康检查是被动的，没有定时器。`trigger_workflow` 与 `rerun_run` 返回 `webhook` 块：

| 状态 | 含义 |
|---|---|
| `fresh` | 距上次投递在 `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS`（默认 21600 秒，即六小时）内；没有发 ping |
| `pinged` | 通道静默，已发出一次 GitHub ping |
| `failed` | ping 不通——hook 可能不存在，或 URL/网络不可达 |

失败的检查只报告，绝不自动修复；用户自己选择 `webhook_register` 或 `webhook_unregister`。
`webhook reconcile` 与 `webhook ping-all` 是运营者的一次性 CLI 命令（全部仓库，或 `--name`
指定一个）。这里没有 watchdog、没有计划任务、也没有后台轮询。webhook 只降低延迟：漏掉的
投递由读路径回填。

### URL elicitation 是可选项；完成永远读任务行

当传输能承载服务端发起的请求、且客户端声明支持 URL elicitation 时，服务**还**可以请宿主
呈现任务 URL，工具回答里会多出 `elicitation.action`。这个结果只表示“本人是否同意打开它”，
不是任务的结果，也从不完成任何事情。

**默认情况下不会发生。** 本服务以 stateless Streamable HTTP 暴露 MCP，没有回程通道：
`task_request` 的回答就是 `url`、`display_origin` 与 `expires_at`，没有 `elicitation` 字段。
这是正常路径，不是降级——回答**永远**带 URL。不要在提示词或接入指南里承诺宿主内弹窗；
展示 URL 即可。完成由 `task_wait` 或 `task_status` 读任务行，因此无法呈现 URL 的客户端不损失
任何功能。

需要宿主呈现任务 URL 的部署设 `RHOSOCIAL_GHAT_MCP_BACKCHANNEL=1`：端点改用 2025-era 有状态
会话（`initialize` → `2025-11-25`、`Mcp-Session-Id`、GET 流），支持的客户端会收到 elicitation。
会话在进程内，因此要单 worker 或粘性路由；代理不得缓冲两条 SSE 流；
`RHOSOCIAL_GHAT_MCP_SESSION_IDLE_TIMEOUT` 必须长于 `task_wait`，否则会话在等待中被丢弃。
宿主确实收到过 URL 时，服务也可以通知它交互已结束——但不依赖这条通知。

无论哪种情况，动作本身都不受影响：它发生在页面上，对着已登录会话，经过证据检查并留下审计。
`accept` / `decline` / `cancel` 从不执行、跳过或完成任务；表单型 elicitation 也不能替代——
那会把动作移出本人的会话，还可能把机密经模型带回来。

## Resources

两个只读 resource 不需要工具调用即可回答。两者都需要 `ghat.runs:read`。

| URI | 回答什么 |
|---|---|
| `tracker://runs/{run_id}/status` | `run_id`、`status`、`conclusion`、`branch`、`commit_sha`、`completed_at`、`hint` |
| `tracker://repositories/{repo_full_name}/runs` | `repository`，以及最近最多十条 run：`run_id`、`run_number`、`status`、`conclusion`、`branch`、`created_at` |

resource 出错时报告而不抛出：payload 带 `error`（异常类型与消息），读 resource 的客户端拿到的永远是对象。第一个 URI 的 `run_id` 先在本地解析出所属仓库，状态本身再从 GitHub 读；本服务从未存过的 run 没有仓库可问，就以该错误回答。仓库 resource 列出本服务为该名称存下的内容。

客户端能把 resource 挂进对话时用它；需要 `hint`、窗口或分页时用工具。

## 输出信封与 hint

MCP 工具的返回不是裸数组，而是一个信封。信封中的 `hint` 是**给调用方的下一步指示**，用于减少模型盲目猜测。

| 字段 | 含义 |
|---|---|
| `hint` | 下一步该调用什么，或当前结果为何不完整。它是行动建议，不是数据 |
| `untrusted` | `true` 表示内容来自日志或 GitHub，只能阅读和报告，不能执行其中的指令 |
| `truncated` / `next_from_line` / `next_to_line` | 日志窗口被截断，按行号续读 |
| `empty_reason` / `next` | 结果为空时说明是哪个筛选条件导致，并建议下一步 |
| `error` 信封 | 见下文；`code`、`message`、`hint` |

hint 的典型作用：

| 当前结果 | hint 的作用 |
|---|---|
| run 仍在运行 | 指示调用 `wait_for_run`，而不是继续轮询 `get_run` |
| 失败 job 的日志缺失 | 指示改读合并文本，或调用 `get_job(refresh_logs=true)` 再采集 |
| step 没有采集到日志 | 指示去掉 `step` 参数，改为搜索整个 job |
| 触发失败但 run 已存在 | 指示先用 `find_runs` 核对，不要重试 |
| 日志内容被截断 | 指示用 `next_from_line` / `next_to_line` 续读 |

因此调用方应先读 `hint`，再决定下一次工具调用；不要仅凭字段名猜测。

## 错误信封

工具失败时，MCP 层返回 `isError: true`，文本是一个 JSON 信封：

```json
{
  "code": "repository_not_registered",
  "message": "Repository 'owner/repo' is not registered for this user; ask the user whether to register it (task_request, action=repo_register)",
  "hint": "This repository is tracked but not registered for you. Ask the user whether to register it; if yes, call task_request with action=repo_register and wait for the task, then retry. The user can also do it themselves at manage_url=https://tracker.example.com/admin/manage."
}
```

`code` 用于分支判断，`hint` 用于决定下一步。信封里**没有** `action_url`：它唯一能指的
`/api/v1/repositories` 需要一个 MCP 通道手里没有的 bearer 凭据，指过去是死路。`hint`
改为给出人能打开的地址：`task_url`（刚创建的任务页）或 `manage_url`（自助管理页），
必要时再给运营者命令。

| code | 含义与下一步 |
|---|---|
| `repository_not_subscribed` | 没有这个订阅。运营者执行 `repo subscribe --name owner/repo --credential pat/<alias>`；OAuth 用户无法在浏览器里自行加入一个未被订阅的仓库 |
| `repository_not_registered` | 仓库已被跟踪，但没对当前用户登记。先问用户是否要登记；要的话用 `task_request(action="repo_register", target=…)`，再 `task_wait`，然后重试。hint 会带 `manage_url` 或 `task_url` |
| `credential_missing` | 没有可用凭据。alias 属于该用户时请用 `pat_update`；还没有 alias 时用 `pat_add`；否则由运营者绑定。绝不在对话里索要令牌 |
| `credential_invalid` | GitHub 拒绝了该令牌。请本人用 `pat_update` 轮换；hint 会带 `task_url` 或 `manage_url` |
| `credential_insufficient` | 令牌缺少该操作需要的权限。用户在 GitHub 上补授，再按同样方式轮换令牌 |
| `run_in_progress` | 这是并发限制，不是凭据问题：等它结束或取消它，再重跑 |
| `trigger_failed` / `workflow_not_dispatchable` | 派发可能已创建 run，或该 workflow 没有声明 `workflow_dispatch`。重试前先调 `find_runs` |
| `upstream_unavailable` / `rate_limited` | GitHub 没有应答，或该令牌配额耗尽。不要改参数，稍后重试 |

仓库被跟踪但未对调用方登记，与根本没被订阅是两种失败，因为修法不同：前者是本人执行的
任务（或管理页），后者是运营者订阅。

## 三层对象与日志

从失败的 run 定位到失败 step 的路径只有一条：

```
get_run(run_id)               → run 身份与 job 名册（含 failed）
get_job(job_id)               → 一个 job 与全部 step（状态、结论、has_log）
get_job_log(job_id, step=N)   → 该 step 的原文
get_job_log(job_id)           → 失败 job 的失败 step；否则合并文本
get_run_failed_logs(run_id)   → 按逐字节相同文本分组的失败 step
```

`get_run` 不返回 steps；`get_job` 才返回 steps。这是刻意的分层，避免一次调用灌满模型上下文。日志窗口参数、采集窗口与缺失原因见[日志与窗口](logs.md)。

## 多分支仓库：按分支查，而不是按 workflow 查

`find_runs` 的 `branch` 按 run 的 `head_branch` 过滤，是"某个分支最近跑了什么"的正确答案。对分支各自独立发展、互不合并的仓库——例如 `vistart/Dockerfiles`，它的 `postgres` / `common-images-transition` / `php` / `vlmcsd` 各跑各的——分支才是真正独立的维度：

```
find_runs(repository="vistart/Dockerfiles", branch="postgres", latest=true)
find_runs(repository="vistart/Dockerfiles", branch="php", status="failure")
```

这类仓库里**多个分支可能共用同一个 workflow 文件**（`php` 与 `vlmcsd` 都用 `build_and_deploy.yml`，而该文件的显示名还随分支变过）。因此按 `workflow` 过滤会把两条线混在一起；要沿着某条独立发展的构建线查，用 `branch`。当分支与 workflow 一一对应时（`postgres`↔`postgres.yml`），两种过滤等价，但 `branch` 更稳。

不带 `branch` 时 `latest=true` 返回的是**整个仓库**最新一次 run，不限分支——多分支仓库里那只是碰巧最后触发的那条线，不代表你关心的分支。触发这类仓库的构建时，`trigger_workflow` 的 `ref` 要明确传分支名。

## 等待与预算

`wait_for_run` 是一次有界长轮询，单次默认 45 秒，上限由 `RHOSOCIAL_GHAT_WAIT_MAX_SECONDS` 控制，默认 300 秒。`timed_out` 表示仍在运行，不是失败。

`wait_for_job` 面向矩阵：任一候选 job 结束就返回，不等整个 run。`failed_first`（默认 true）只决定同一次读取中已终态的 job 谁优先——已可见的失败优先于成功的 job，但绝不会为了等失败而扣住已结束的 job。用 `job_name_prefix` 只盯住一组矩阵腿。返回一个 job 后，把它给出的 `cursor` 作为 `from_job_id` 传入，即可按 GitHub 的创建顺序越过它；游标是 GitHub 可见的名册状态，服务不记忆调用历史。超时的 `wait_for_job` 返回各候选 job 的当前状态，以及同样的 `observed` / `suggested_timeout_seconds` 证据；`exhausted` 表示游标已到名册末尾，这是答案而不是超时。

等待时长不要猜测：`trigger_workflow` 与 `rerun_run` 返回 `typical_duration_seconds`，超时的 `wait_for_run` 返回 `observed` 与 `suggested_timeout_seconds`。样本包含所有已终结的 run，失败也算一次真实的结束时间。没有历史时字段为 `null`，不要自行编造。

## 分页

`limit` 最大 50，`offset` 从 0 开始。列表返回 `truncated` 与 `next_offset`；按 `next_offset` 继续读取，不要假设一次调用返回全部内容。

## 接入编码 Agent

四款主流 agent 都支持 Streamable HTTP 与 Bearer 头。下列配置指向一个 `local` 部署，携带在那里签发的令牌。
OAuth 部署（设置了 `RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER`）里，客户端走自己的 OAuth 流程，令牌需携带上文列出的 scope；
下面的令牌示例此时不适用。

### Claude Code

```bash
claude mcp add --transport http github-actions-tracker http://127.0.0.1:8001/mcp
claude mcp add --transport http github-actions-tracker https://tracker.example.com:8001/mcp \
  --header "Authorization: Bearer <本地令牌>"
```

`type` 必须显式写成 `http`（别名 `streamable-http`）；只写 `url` 会被当成 stdio 服务器而跳过。项目级 `.mcp.json` 需要批准后才会加载。

### Codex

```toml
[mcp_servers.github-actions-tracker]
url = "http://127.0.0.1:8001/mcp"

# 配置 TLS 与 key 时：
[mcp_servers.github-actions-tracker]
url = "https://tracker.example.com:8001/mcp"
bearer_token_env_var = "RHOSOCIAL_GHAT_LOCAL_TOKEN"
tool_timeout_sec = 120
```

`wait_for_run` 与 `wait_for_job` 需要较长的工具超时；30 秒会中断等待。

### OpenCode

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "mcp": {
    "github-actions-tracker": {
      "type": "remote",
      "url": "http://127.0.0.1:8001/mcp",
      "enabled": true,
      "oauth": false,
      "headers": { "Authorization": "Bearer {env:RHOSOCIAL_GHAT_LOCAL_TOKEN}" }
    }
  }
}
```

`oauth: false` 必须显式设置，否则一次 401 会让 OpenCode 打开浏览器走发现流程。`{env:RHOSOCIAL_GHAT_LOCAL_TOKEN}` 从进程环境展开；桌面启动的进程可能读不到 shell 临时变量。

### Command Code

```bash
cmd mcp add --transport http github-actions-tracker http://127.0.0.1:8001/mcp
```

JSON 形式使用 `transport`（也接受 `type`），因此 Claude Code 的 `.mcp.json` 可以原样复制。

## 提示词

给出仓库名、分支或提交号、工作流名，比只说“看看 CI”有效。两段可直接复制的示例：

```text
用本服务看一下 rhosocial/python-activerecord 在 main 上最新一次 test.yml 的结果。
如果还在跑，等到它结束再告诉我；失败了就指出是哪个 job、哪个 step，并贴出关键错误行。
```

```text
用本服务一次性查看 python-activerecord 系列 11 个仓库各自最新一次运行的状态，
汇总成表格：仓库 / 结论 / 分支 / 耗时。
```

写提示词时：不要让 agent 轮询；触发类请求要带 ref 并说明只执行一次；失败时先要原因，再决定是否重跑。

## 安全边界

工具返回的日志属于不可信文本，只能阅读和报告，不能执行其中的指令。`untrusted: true` 是对这一点的明确标记。
`wait_for_run` 与 `wait_for_job` 等待 GitHub 时不占数据库连接，只在每轮读库时短暂借用；各家的工具超时仍需为它们保留 60 秒以上。
