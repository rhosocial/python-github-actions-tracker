# python-github-actions-tracker

[![Test and lint](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml)
[![Publish docs](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

一个自托管的 GitHub Actions CI 服务：编码 Agent 或脚本可以在其中查询、触发并等待 CI。
GitHub 始终是事实来源；服务在本地保留 run / job / log 的历史，重复读取不消耗 API 配额，
日志在 GitHub 的保留期过后仍然可读。

[English](README.md) | 简体中文

## 两种运行形态：standalone 与 console

本项目是 RhoSocial 的领域应用。本系列中的每个领域应用都只在两种形态之一运行，形态在部署
装配时固定：

| | **standalone**（`local`） | **console**（`agentplane`） |
|---|---|---|
| 适用对象 | 单人、固定的小团队、离线或边缘部署 | 已有 Keycloak、user_app 与 console 的组织 |
| 登录 | 应用自带的用户名 / 密码登录页 | Keycloak OIDC |
| 浏览器会话 | host-only 签名 cookie，`session_epoch` 使其可撤销 | 父域 `RHOSOCIAL_ACCESS` cookie |
| REST / MCP 凭据 | 不透明本地令牌，数据库只存摘要 | 短期 JWT，本地用缓存的 JWKS 验签 |
| RFC 9728 元数据 | `404`（没有可发现的发行者） | `200`，指向 Keycloak |
| 用户与角色 | 本部署自己的 schema | console / user_app；tracker 不存用户或角色表 |
| 跨应用 SSO | 无 | 与其他领域应用共享 |

配置取值是 `local` 或 `agentplane`；**standalone** 与 **console** 是这两种部署形态的名称。
同一份代码实现两者，但模式在启动时固定，不会按请求切换。切换模式意味着一次新的部署和一套
不同的身份 schema，不是原地升级。

两种形态交给人的都是同样的**用户任务（user task）**。有些事 agent 做不了：只有人才能把
GitHub 令牌放进本服务，也只有人才能决定是否在这里登记自己对某个仓库的访问。承载 MCP 的
通道从不携带机密，因此 agent 只**请求**，不动手：

- `task_request` 指明一个动作（`pat_add`、`pat_update`、`repo_register`、
  `repo_unregister`）、一个只读目标和一段简短事由，返回 `uuid`、任务页的 `url`、
  `expires_at` 与页面所在的 `display_origin`；
- 本人在**自己的浏览器会话**里打开该页面：页面显示 agent 陈述的事由、只读的目标、
  该动作需要的表单，以及一个拒绝按钮；
- 页面上没有任何东西授予权限。任务是绑定到这个人的不可猜 uuid，不是能力、也不是令牌；
- `task_wait` 读取终态——`completed`（带 `source` `executed` 或 `observed`，以及
  `outcome.status` `succeeded` 或 `failed`）、`declined` 或 `expired`；
  `task_status` 不等待，直接读同一行。失败的动作是 `completed` 的一项结果，不是第四种状态。

两种形态的任务机制相同，只有页面背后的身份与敏感动作的证据不同：console 读 JWT 的
`auth_time` 与 `acr`，standalone 在会话超过阈值时要求重新输入密码。`/admin/tasks`
是本人的收件箱：等待中的任务，以及最近 24 小时内过期的任务；`/admin/manage` 是自助页，
同样的工作——PAT 列表、新增、轮换、移除；仓库登记与解除；webhook 状态——不必经过任务
也能完成。操作员也可以直接用 CLI（`credential pat add`、`repo subscribe`）。

## 它给你什么

- **直接回答“什么失败了”** — `get_run` 给出失败的 job，`get_job` 给出它的 step，
  `get_job_log` 返回文本。不必为了找一个 step 去读整条 run。
- **触发并等待，不必轮询** — `trigger_workflow` 起一次 run；`wait_for_run` 的等待上限来自
  该 workflow 自己的历史；`rerun_run` 可以只重跑失败的 job。
- **可搜索的历史** — run、job、log 都是 PostgreSQL 里的普通行。GitHub 保留期过后日志仍可读，
  搜索它不消耗 API 配额。
- **按仓库测量的权限** — PAT 的 Actions 权限是仓库范围的。服务按 `(credential, repository)`
  探测，并逐仓库报告 `trigger_allowed`。未知不等于有权限。
- **低延迟的通知，以及诚实的退路** — webhook 让完成事件更早到达，但漏收一次只损失延迟：
  读取会从 GitHub 补齐。触发时顺带被动检查通道，绝不在背后替用户修复它。
- **同一批动作可用 MCP、REST 与 CLI 调用** — Web 面承载任务页与自助管理页。协议适配层只做转换。

## 快速开始

### standalone

适用：由一个人（或固定的小团队）运行 tracker，且不想引入 Keycloak。

前置条件：Python 3.10+、PostgreSQL，以及独立身份包（`rhosocial-user`，`rar-user` CLI 来自
用户应用包 `rhosocial-user-app`，两者都从源码安装）。

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e . -e ".[local-identity]"
```

配置数据库与独立身份：

```bash
export RHOSOCIAL_GHAT_DB_HOST=127.0.0.1
export RHOSOCIAL_GHAT_DB_PORT=5432
export RHOSOCIAL_GHAT_DB_USER=tracker
export RHOSOCIAL_GHAT_DB_PASSWORD=change-me
export RHOSOCIAL_GHAT_DB_NAME=github_actions_tracker
export RHOSOCIAL_GHAT_IDENTITY_SYSTEM=local
export RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET="$(openssl rand -base64 32)"
export RHOSOCIAL_GHAT_LOCAL_SESSION_SECURE=false   # 仅用于 loopback HTTP 调试
export RHOSOCIAL_GHAT_TASK_WEB_URL=http://127.0.0.1:8002   # 浏览器访问任务页的地址
```

建 schema、建第一个账号、签发一个本地令牌。身份 CLI 必须指向与 tracker 相同的数据库和
schema（它写的行就是本服务读的行）：

```bash
rhosocial-github-actions-tracker-db init
rar-user user create --username admin --password 'change-me'
rar-user token issue --user <id> --scope ghat.status:read,ghat.runs:read,ghat.credentials:write,ghat.repos:write
```

启动监听器：

```bash
rhosocial-github-actions-tracker serve all
# 也可以只起一个：
#   serve rest      REST API          :8000
#   serve web       登录页 + 任务页    :8002
#   serve mcp       MCP               :8001
#   serve webhook   GitHub 回调        :18080
```

在 tracker 自己的登录页（`serve web`）登录。没有 Keycloak、没有 console，也不涉及父域
cookie。任务页由同一个监听器提供；`RHOSOCIAL_GHAT_TASK_WEB_URL` 就是任务里 `url`
所带的地址，必须是浏览器真正能访问的地址。留空则完全不提供任务工具——没人能打开的
页面比没有页面更糟。

### console

适用：tracker 是组织里的一个应用，组织已经在用 Keycloak、user_app 与 console。

前置条件：一个为该 tracker 准备了 client 与 audience 的 Keycloak realm、user_app 与
console，以及一个 PostgreSQL 数据库。

```bash
python -m venv .venv
. .venv/bin/activate
pip install -e .
```

```bash
export RHOSOCIAL_GHAT_DB_HOST=127.0.0.1
export RHOSOCIAL_GHAT_DB_PORT=5432
export RHOSOCIAL_GHAT_DB_USER=tracker
export RHOSOCIAL_GHAT_DB_PASSWORD=change-me
export RHOSOCIAL_GHAT_DB_NAME=github_actions_tracker
export RHOSOCIAL_GHAT_IDENTITY_SYSTEM=agentplane
export RHOSOCIAL_GHAT_IDENTITY_OAUTH_ISSUER=https://id.example.com/realms/rhosocial
export RHOSOCIAL_GHAT_IDENTITY_OAUTH_AUDIENCE=ghat
export RHOSOCIAL_GHAT_IDENTITY_RESOURCE=https://tracker.example.com/mcp
export RHOSOCIAL_GHAT_ACCESS_COOKIE=RHOSOCIAL_ACCESS
export RHOSOCIAL_GHAT_LOGIN_URL=https://user.example.com/auth/login
export RHOSOCIAL_GHAT_TASK_WEB_URL=https://tracker.example.com   # 浏览器访问任务页的地址
export RHOSOCIAL_GHAT_WEBHOOK_URL=https://tracker.example.com/webhooks/github
```

```bash
rhosocial-github-actions-tracker-db init
rhosocial-github-actions-tracker serve all
```

`serve all` 会起全部四个监听器（`rest` 8000、`web` 8002、`mcp` 8001、`webhook` 18080）；
`serve rest|web|mcp|webhook` 只起其中一个。用户来自 user_app 与 console，tracker 不存本地
账号。通过组织的登录入口登录；Keycloak JWT 用配置的 issuer 与 audience 在本地验签。
任务页仍是 tracker 自己的页面，由它的 `web` 监听器提供：console 提供身份，不托管页面。

## 接入编码 Agent

让 MCP 客户端指向监听器：

```jsonc
{
  "mcp": {
    "servers": {
      "github-actions-tracker": {
        "type": "remote",
        "url": "https://tracker.example.com/mcp"
      }
    }
  }
}
```

**standalone** 需要本地令牌：按 Agent 需要的 scope 签发，并以 bearer 头发送
（`oauth: false`）：

```jsonc
"headers": { "Authorization": "Bearer <local token>" }
```

读操作需要 `ghat.status:read` 与 `ghat.runs:read`；让人去做一件事需要 `ghat.tasks:write`，
读回那件事的结果需要 `ghat.tasks:read`；webhook 登记需要 `ghat.credentials:write`。

**console** 用客户端自己的 OAuth 流程对 Keycloak 登录，配置里不保存令牌。令牌必须携带
`ghat` audience 与 Agent 要用的工具的 scope。

先用 `ci_status` 看清调用者能做什么，再用 `find_runs` / `get_run`。PAT 永远不在对话里输入：
`task_request` 请本人在自己的会话里打开页面新增或轮换，`task_wait` 读回结果——包括本人
拒绝或截止时间已过的情况。

## Webhook：自动登记，被动检查

订阅仓库会使用运维配置的 `RHOSOCIAL_GHAT_WEBHOOK_URL`（完整的公网 URL，包含映射后的端口）
自动创建或更新该仓库的 GitHub hook。触发动作随后报告通道的被动检查结果：

- `fresh` — 在 `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS`（默认 6 小时）内收到过投递，
  没有额外调用 GitHub；
- `pinged` — 通道此前沉默，已发一次 ping；
- `failed` — ping 不通。登记或取消 hook 仍是用户的决定。

服务从不创建 DNS 记录、证书或 NAT / UPnP / 路由器端口映射，也从不与网关对话。在 IPv4
内网部署中，选择公网地址、发布 `A` 记录、把 webhook 端口转发出去，都是运维方的事。
GitHub 的 webhook 投递走 IPv4；`AAAA` 记录可以服务普通 IPv6 客户端，但不是 GitHub 的路径。

`webhook_register` 与 `webhook_unregister` 是显式的 MCP 动作；没有看门狗、没有计划任务、
没有后台轮询。

## 文档

在线阅读：<https://rhosocial.github.io/python-github-actions-tracker/zh_CN/> ·
[English](https://rhosocial.github.io/python-github-actions-tracker/)

- [安装](docs/zh_CN/installation.md)、[配置](docs/zh_CN/configuration.md)、
  [部署](docs/zh_CN/deployment.md)、[运维](docs/zh_CN/operations.md)
- [功能](docs/zh_CN/features.md)、[MCP](docs/zh_CN/mcp.md)、
  [REST](docs/zh_CN/rest.md)、[CLI](docs/zh_CN/cli.md)、[日志](docs/zh_CN/logs.md)
- 领域应用的共享开发指南在 `python-agentplane`：
  [docs/domain-app-developer-guide.md](https://github.com/rhosocial/python-agentplane/blob/main/docs/domain-app-developer-guide.md)。

## 许可

[Apache License 2.0](LICENSE)。
