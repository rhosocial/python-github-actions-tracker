# python-github-actions-tracker

[![Test and lint](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/test.yml)
[![Publish docs](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml/badge.svg)](https://github.com/rhosocial/python-github-actions-tracker/actions/workflows/pages.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](LICENSE)

一个自托管的 GitHub Actions CI 跟踪服务：让编码 Agent 或脚本查询、触发并等待 CI。GitHub 始终是事实来源；服务在本地保留 run / job / log 的历史，重复读取不消耗 API 配额，日志在 GitHub 保留期过后仍然可以搜索。

[English](README.md) | 简体中文

## 两种部署形态：standalone 与 console

本项目是 RhoSocial 领域的应用。与本系列的所有领域应用一样，它在部署装配时只选择两种形态之一：

| | **standalone**（`local`） | **console**（`agentplane`） |
|---|---|---|
| 适用对象 | 单人、固定的小团队、离线或边缘部署 | 已有 Keycloak、user_app 与 console 的组织 |
| 登录 | 应用自带的用户名 / 密码登录面 | Keycloak OIDC |
| 浏览器会话 | host-only 签名 cookie，`session_epoch` 使其可被撤销 | 父域 `RHOSOCIAL_ACCESS` cookie |
| REST / MCP 凭据 | 不透明本地令牌，数据库只存哈希 | 短期 JWT，本地缓存 JWKS 验签 |
| RFC 9728 元数据 | `404`（没有可发现的发行者） | `200`，指向 Keycloak |
| 用户 / 角色 / 群组 | 本部署自己的 schema | console / user_app；tracker 不存用户或角色表 |
| 跨应用 SSO | 无 | 与其他领域应用共享 |

配置取值是 `local` 或 `agentplane`；**standalone** 与 **console** 是这两种部署形态的名称。同一份代码实现两者，但模式在启动时固定，不会按请求切换。切换模式意味着一次新的部署和一套不同的身份 schema，不是原地升级。

选择 **standalone** 的条件：由一个人（或固定的小团队）运行 tracker，且不想引入外部身份提供方。选择 **console** 的条件：tracker 是组织里的一个应用，组织已经在用 Keycloak 与 console——登录、用户和角色都来自那套系统。

两种形态都提供同一套委托链接：绑定/轮换 PAT，登记/移除仓库。唯一区别是页面背后的登录方式：standalone 用应用自带的用户名 / 密码登录，console 用 Keycloak。链接的 subject 绑定、会话检查、CSRF token 与 step-up 要求完全一致。操作员也可以直接用 CLI（`credential pat add`、`repo subscribe`）完成同样的步骤，而不签发链接。

## 能做什么

| 想做的事 | 使用 |
|---|---|
| 查看某仓库的最新 CI | `list_repos`、`find_runs`、`get_run` |
| 找出失败的 job 与 step | `get_run` 给出 job 名册，`get_job` 给出它的 step |
| 读取某个失败 step，或搜索整个 job 日志 | `get_job_log`、`search_job_log` |
| 触发 workflow，或只重跑失败的 job | `trigger_workflow`、`rerun_run` |
| 等待完成而不轮询 | `wait_for_run`，有界，时长来自该 workflow 自己的历史 |
| 保留可搜索的历史 | PostgreSQL 存储；run、job、log 都是普通行 |
| 让 Agent 直接使用 | MCP（Streamable HTTP） |
| 从脚本或终端使用 | REST 与 CLI |
| 在浏览器里确认敏感变更 | 一次性的委托确认页 |

同一批操作由 MCP、REST 与 CLI 暴露；Web 面承载确认页。协议适配层只做转换。

## 工作原理

- **GitHub 是 run 状态的事实来源。** 关于某个 run、它的 job 或日志的问题都会回源 GitHub；本地数据库是历史，不是 GitHub 还能回答时的替代答案。读路径会补齐漏收的 webhook。
- **Webhook 降低延迟，不是正确性的前提。** 订阅仓库时会登记 secret，并用部署配置的公网 webhook URL 创建或更新 GitHub hook。触发动作会顺带检查通道并报告 `fresh` / `pinged` / `failed`；它绝不会在背后替用户修复 hook。`webhook_register` 与 `webhook_unregister` 是显式的用户选择。
- **写权限按仓库测量。** PAT 的 Actions 权限是仓库范围的；服务按 `(credential, repository)` 保存探测结果，并逐仓库报告 `trigger_allowed`。未知不等于有权限。
- **敏感变更走浏览器。** 绑定/轮换 PAT，或登记仓库，都会生成一次性链接。链接绑定一个 subject；页面同时检查浏览器会话与 CSRF token，并可能要求近期登录（step-up）。secret 只在页面输入，永不经过 MCP。

## 快速开始

前置条件：Python 3.10+，以及用于持久化的 PostgreSQL。

```bash
# 1. 创建数据库与服务 schema（数据库本身必须先存在）
rhosocial-github-actions-tracker-db init

# 2. 启动一个 MCP 监听器
rhosocial-github-actions-tracker serve mcp --host 127.0.0.1 --port 8001
```

启动前配置数据库坐标（`RHOSOCIAL_GHAT_DB_*`）和身份块。standalone 模式必须提供本地会话 secret；console 模式必须提供 issuer、audience 与 JWKS 坐标。[安装文档](docs/zh_CN/installation.md)给出完整矩阵；已发布的容器镜像已经包含运行时。

## 接入 Agent

让 MCP 客户端指向 `http://127.0.0.1:8001/mcp`：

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

standalone 模式下该端点需要本地令牌：用 `rar-user token issue --user <id> --scope ghat.status:read,ghat.runs:read` 签发，并以 `Authorization: Bearer <token>` 发送。若 Agent 要签发 PAT 链接，再加入 `ghat.credentials:write`；要登记仓库，再加入 `ghat.repos:write`——只有读 scope 无法签发委托链接。console 模式下客户端通过 Keycloak 登录，客户端配置里不保存令牌。

先用 `ci_status` 看清调用者能做什么，再用 `find_runs` / `get_run`。不要在对话里向人要 PAT：`delegated_request` 会给他一个一次性页面自行输入。

## Webhook 与网络边界

订阅仓库后会自动创建或更新 hook，使用的是运维配置的 `RHOSOCIAL_GHAT_WEBHOOK_URL`——完整的公网 URL，包含实际映射的端口。触发动作随后报告被动检查结果：

- `fresh`——在 `RHOSOCIAL_GHAT_WEBHOOK_STALE_SECONDS`（默认 6 小时）内收到过投递，不再额外调用 GitHub；
- `pinged`——通道沉默超过阈值，已发一次 ping；
- `failed`——ping 不通。登记或取消 hook 仍由用户决定。

服务从不创建 DNS 记录、证书或 NAT / UPnP / 路由器端口映射，也从不与网关对话。在 IPv4 内网部署中，选择公网地址、发布 `A` 记录、把 webhook 端口转发出去，都是运维方的事。GitHub 的 webhook 投递走 IPv4；`AAAA` 记录可以服务普通 IPv6 客户端，但不是 GitHub 的路径。

## 文档

在线阅读：<https://rhosocial.github.io/python-github-actions-tracker/> · [English](https://rhosocial.github.io/python-github-actions-tracker/)

- [功能](docs/zh_CN/features.md)、[MCP](docs/zh_CN/mcp.md)、[REST](docs/zh_CN/rest.md)、[CLI](docs/zh_CN/cli.md)、[日志](docs/zh_CN/logs.md)
- [安装](docs/zh_CN/installation.md)、[配置](docs/zh_CN/configuration.md)、[部署](docs/zh_CN/deployment.md)、[运维](docs/zh_CN/operations.md)
- 领域应用的共享开发指南在 `python-agentplane`：
  [docs/domain-app-developer-guide.md](https://github.com/rhosocial/python-agentplane/blob/main/docs/domain-app-developer-guide.md)。

## 许可

[Apache License 2.0](LICENSE)。
