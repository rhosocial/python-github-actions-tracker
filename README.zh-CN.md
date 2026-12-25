# python-github-actions-tracker

[![CI](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml)
[![Image build](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/images.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/images.yml)
[![Docker Pulls](https://img.shields.io/docker/pulls/vistart/github-actions-tracker)](https://hub.docker.com/r/vistart/github-actions-tracker)
[![Docker Image Size](https://img.shields.io/docker/image-size/vistart/github-actions-tracker/latest)](https://hub.docker.com/r/vistart/github-actions-tracker/tags)
[![Python](https://img.shields.io/badge/python-3.15-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)
[![Docs](https://img.shields.io/badge/docs-en_US_%2F_zh__CN-green.svg)](https://rhosocial.github.io/python-github-actions-tracker/)

**一个自建服务，回答"刚才那次 CI 到底怎么了"——通过 MCP、REST、CLI 三种接口。**

它读取 GitHub Actions 的 run、job、step 与日志：后台没有轮询，不维护中央令牌池，
GitHub 还能回答时，绝不用缓存充当真相。

[English](README.md) | 简体中文

---

## 你能得到什么

| | |
|---|---|
| **一次调用，协议不限** | `ci_status`、`find_runs`、`get_run`、`get_job`、`get_job_log`、`search_job_log`、`get_run_failed_logs`、`wait_for_run`、`trigger_workflow`——MCP（Streamable HTTP）/ REST / CLI 三处同构。一条流程，三种形态；模型和脚本拿到的是同一份答案 |
| **身份是部署时的选择** | 同一份代码，两种模式。`local` 由独立身份提供用户名密码登录、host-only 签名会话 cookie（带 `session_epoch`，改密码或停用即令旧 cookie 失效），以及 REST / MCP 使用的不透明摘要令牌；它的 RFC 9728 元数据回答 `404`，也没有跨应用 SSO。`agentplane` 本地验签 Keycloak 签发的 JWT（缓存 JWKS），读取父域 `RHOSOCIAL_ACCESS` cookie，并发布指向 Keycloak 的 RFC 9728 元数据。模式在装配时选定，绝不按请求切换，也没有匿名回退 |
| **先登记 hook，再被动观察** | `repo subscribe` 在同一条命令里生成或保留仓库的 secret，并创建或更新 GitHub hook（`--no-hook` 可关闭）。触发或重跑时被动检查通道：近期有投递为 `fresh`，静默时发过一次 ping 为 `pinged`，ping 不通为 `failed`。服务不会背着你修东西；`webhook_register` 与 `webhook_unregister` 是明确的选择 |
| **写权限是测出来的** | fine-grained PAT 的 Actions 权限按仓库生效。服务按 `(凭据, 仓库)` 保存探测结果，`ci_status.trigger_scope` 逐个仓库回答 `trigger_allowed`：只有实测写入成功才为 true，实测被拒为 false；没人测过时按 false 并给出原因 |
| **三层对象，一次一层** | `get_run` 指出失败的 job，`get_job` 指出失败的 step，`get_job_log` 给出它的文本。没有哪个调用一次答两层，调用方也就不必判断自己在看哪一层。失败的 job 不指定作用域时从失败的 step 读起；`whole_job=true` 才要全部 |
| **十二个 job 同一条失败，一个组** | `get_run_failed_logs` 按逐字节相同的文本给 run 的失败 step 分组：原文一份 + 打印它的那些 job。一个原因还是十二个？一次调用，且不判断"意思是否相同" |
| **step 级日志，存得住** | GitHub 只在 run 结束后约一小时提供按 step 拆分的文件，之后同一接口只剩合并文档。服务趁窗口存在时抓取、以普通行入库、之后永久可读。没抓到就如实报告，绝不用别的 step 文本顶替 |
| **窗口只寻址，不解释** | `tail`、显式行号区间，或你自己的正则。`search_job_log` 默认给**最后**那些匹配配上下文——日志的结论在末尾；匹配位置照样全报。不猜测试摘要、不猜收尾日志——通用跟踪器不知道任何项目会打印什么 |
| **触发与等待，不白烧分钟** | `trigger_workflow` 按请求派发；`if_absent=true` 表示"这个提交已经跑过"，不再起第二次。`wait_for_run` 是有界长轮询，超时预算来自该 workflow 自己的历史 |
| **明确只支持 PostgreSQL** | 日志表按月分区，清旧数据是一次 `DROP TABLE`；三元组索引（`pg_trgm`，硬盘开销约为日志文本的 1 倍）加快搜索；schema 由服务自己的渲染器生成；测试套件跑在真实数据库上 |

| **预算来自真实耗时，不含排队** | 每次读 run 都带 `timings`：job 的跨度、排队时间、通过 job 的跨度——等待预算依据的就是它们，被别处仓库堵在队列里的时间不会抬高 p50/p90。`db usage` 与 `ci_status.storage` 报告数据库实际占用 |
| **一个镜像，两个 registry** | `images.yml` 把同一个多架构构建发布到阿里云（`vistart_public/github-actions-tracker`）与 Docker Hub（`vistart/github-actions-tracker`），tag 只有 `latest`。两处各自一套 secret，缺一个也不影响另一个。只在被要求时才运行，"跑的是哪一版"由 `build.revision` 回答 |
| **标准格式的指标** | REST 监听上的 `GET /metrics` 以 Prometheus 文本格式回答：webhook 投递、GitHub 调用（按 status code）、工具调用（按 outcome），连接池 gauge 经 `ci_status.health`。进程内计数，跨实例由抓取方求和 |

## 为什么用

三件不同的事，第三件最容易被低估。

- **上下文**：四千行的 job 日志变成 `grep` 加几行上下文，12 job 的矩阵变成 12 行名册。
  有些日志根本装不进上下文窗口，所以这不是"便宜一点"，而是"原本做不了"。
- **时间**：`wait_for_run` 是一次有界调用而不是轮询循环；`cancel_run` 与
  `if_absent=true` 省下本来会白烧的分钟；`trigger_workflow` 还回报 p50/p90，
  让你决定先等哪个。
- **错误结论**：`attempt`/`is_latest` 把容量抖动和坏掉的后端分开；`has_log` + `reason`
  把"没有输出"和"没有采集到"分开；`ci_status.health.alerts` 把自己的静默降级变成
  可执行清单。

详细版——含一位使用者实测的会话数据，以及我们用在自己身上看到的——见
[它省下什么](docs/zh_CN/value.md)。

## 本地缓存的优势

日志落库之后，读它就是一次本地查询——而本地查询便宜、可重复、可并行：

- **过滤在本地。** `find_runs` 按 commit、PR、分支、workflow 文件或状态在已存的行上
  收敛；`recent_runs` 一次回答十几个仓库。这些都不花 GitHub 配额。
- **文本也在本地。** 窗口、`grep` 与检索都对着同一份已存文档，所以"读一部分"是常态
  而不是例外。
- **模式由调用方给。** 失败、错误、警告、测试结论——服务返回调用方的 pattern 命中的行
  与行号。换一套测试框架只改一个字符串，跟踪器不必重新学你的输出是什么意思。
- **数据库承压。** 一次读就是一次查询，不是轮询：没有后台任务、没有队列，
  PostgreSQL 的并行读与级联删除接住过滤后的量。

## 用编码 Agent 接入

MCP 端点是 `http://127.0.0.1:8001/mcp`（Streamable HTTP）。每个 agent 一行——完整配置参考
（含共享文件的形态、各家的批准关卡）见 [MCP 接口](docs/zh_CN/mcp.md)：

```bash
claude mcp add --transport http github-actions-tracker http://127.0.0.1:8001/mcp   # Claude Code
codex mcp add github-actions-tracker --url http://127.0.0.1:8001/mcp               # Codex (TOML)
opencode:  "mcp": { "github-actions-tracker": { "type": "remote", "url": "…", "oauth": false } }   # opencode.json
cmd mcp add --transport http github-actions-tracker http://127.0.0.1:8001/mcp      # Command Code
```

`local` 模式下 MCP 端点需要一枚不透明本地令牌：用
`rar-user token issue --user <id> --scope ghat.status:read,ghat.runs:read` 签发
（原始值只打印一次，数据库只保存摘要），然后 Claude Code / Command Code 加
`--header "Authorization: Bearer <token>"`，Codex 用 `bearer_token_env_var`，
OpenCode 用 `Authorization` 头并写 `oauth: false`。`agentplane` 模式下客户端走
自己的 OAuth 流程。

应用读取的变量名统一为 `<BRAND>_GHAT_<FIELD>`（`<BRAND>` 取自 `APP_BRAND`，默认
`RHOSOCIAL`）。

## 委托链接：一次性的确认，不是权限

有两个工具不直接执行，只签发浏览器链接：`delegated_request`（用途 `add_pat` 绑定第一个
PAT，或 `update_pat` 替换已存的）与 `request_repo_management`（用途 `manage_repos`，登记或
移除一个指定仓库）。链接是绑定签发时 subject 的一次性能力；每次页面请求与提交还会认证
浏览器会话（`agentplane` 模式读 Keycloak 访问 cookie，`local` 模式读签名会话 cookie），
核对链接 subject 与当前主体一致，并使用 CSRF 双提交令牌。**CSRF 不是认证，链接也不是授权
许可**；目标动作收到的 `user` 来自链接的 subject，绝不来自表单，机密在页面上输入，绝不出现
在 MCP 参数或结果里。

`add_pat` / `update_pat` 链接有效期 900 秒；`manage_repos` 是 300 秒的会话窗口，可在窗口内
多次操作。事由是服务拥有的封闭词表：空选取、自由文本、未知 code、重复 code 或条数不符都会
被拒绝；先读 `delegated_purposes` 再签发。客户端支持 URL elicitation 时，宿主可以呈现链接，
但 `accept` / `decline` / `cancel` 只表示是否打开，不是批准。默认的 stateless MCP 端点没有
回程通道，工具直接返回 URL，这是正常路径。

## 服务做什么，也明确不做什么

应用侧的通道由本服务负责，网络路径由运营者负责。把这条界线写清楚，是为了避免把
“服务创建了 hook”理解成“服务让部署可达”。

**自动完成（属于本服务的职责）：**

- `repo subscribe` 成功时，生成或保留该仓库的 webhook secret，并用运营者配置的
  `RHOSOCIAL_GHAT_WEBHOOK_URL` 创建或更新 GitHub hook。
- `trigger_workflow` / `rerun_run` 上的被动健康检查（`fresh` / `pinged` / `failed`），
  以及明确的 MCP 动作 `webhook_register` / `webhook_unregister`。
- `add_pat` 时的凭据探测、按仓库记录能力，以及委托链接的生命周期。探测失败不会删除
  凭据，能力保持未知。

**不自动完成，也不是本服务的职责：**

- 公网域名、DNS 记录、TLS 证书、路由器或防火墙配置，以及网关端口转发 / UPnP / NAT。
  在 IPv4 内网部署中，本服务**不会**向网关登记 UPnP 端口映射，它只写 GitHub hook。
- `RHOSOCIAL_GHAT_WEBHOOK_URL` 必须已经是公网可达的 URL，并带上真实映射端口。DNS 的
  `A` 记录、WAN 端口路由与 TLS 证书由运营者负责。GitHub 的 webhook 投递走 IPv4；
  `AAAA` 记录可以服务一般的 IPv6 客户端，但不是 webhook 的路径。
- URL 不可达时，`webhook_register` 仍会写入 GitHub hook，但无法让网络变得可达。被动
  检查会一直报告 `failed`，直到运营者修好 DNS / NAT / UPnP / 防火墙。这里没有 watchdog、
  没有计划任务、也没有后台轮询。

读路径会回填，因此漏一次投递只影响延迟，不影响正确性。

身份方面还有两条界线：身份永不作为领域动作的输入；本服务与身份库之间没有共享表或
外键，它只用一个不透明的 `(issuer, kind, subject)` 所有者键认识一个人。

## 细节在哪里

在线阅读（无需 checkout）：<https://rhosocial.github.io/python-github-actions-tracker/zh_CN/> · [English](https://rhosocial.github.io/python-github-actions-tracker/)

- [文档（简体中文）](docs/zh_CN/README.md)——部署、接口、CLI、开发
- [Documentation (English)](docs/en_US/README.md)

## 许可

[Apache License 2.0](LICENSE)。
