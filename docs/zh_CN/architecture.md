# 架构

本项目采用 Service-MVC-App 设计模式，依赖方向只有一个：App → Controller → Service → Model。
Adapter 属于 App 层，负责参数绑定、认证、序列化与错误码映射；`container.py` 负责装配。

```
App（adapters / container.py）   参数绑定、认证、序列化、错误码映射、装配
      ↓
Controller（MVC 的 C）            一组流程：触发、查询、订阅、投递、凭据
      ↓
Service                          GitHub 能力封装：协议 + 实现
      ↓
Model（MVC 的 M）                 每个模型封装自己的数据行为（ActiveRecord）
      ↑
PostgreSQL
```

三种职责分别说明：

- **Service**：封装可调用的能力，目前是 GitHub API。这一层不定义流程，也不直接写库；
  新能力只新增协议与实现，不应复制一份已有流程。
- **MVC**：Model 封装数据行为与校验；Controller 只编排流程；`views.py` 定义输出结构。
  规则尽量放在 Model 中，Controller 保持薄。
- **App**：负责装配与协议适配。`container.py` 一次性构造 settings、数据库连接与控制器，
  各适配层共用同一个容器。

本项目同时遵循**胖模型、瘦控制器**：

- Model 保存表的映射、关系、状态机与行级校验。一次 `save()` 就是一次完整的写；本项目没有 unit of work，也没有跨模型事务。
- Controller 只决定“先读什么、再调用哪个能力、最后写哪一行”，不重复实现数据规则。
- Service 只回答“这个能力怎么调用”，不决定流程，也不感知模型。

`config.py`、`database.py`、`container.py` 与 `views.py` 位于包根目录；`adapters/` 下每种协议对应一个 App。

## 架构守住的几条横切边界

- **身份在装配时选定，不按请求查。** `config.identity` 是读取规范身份块的唯一位置。`local`
  部署构造 `rhosocial.user.identity.web.LocalLoginSurface`，以及签名会话与本地令牌验证器；
  `agentplane` 部署用 issuer 的缓存 JWKS 构造一个 `AsyncKeycloakResolver` 验证器。两者互斥、
  在装配时选定、没有运行时回退。控制器只收到解析后的 `user_id`；身份永不作为参数，领域
  所有者键是不透明的 `(issuer, kind, subject)`。应用与身份库之间没有共享表或外键。
- **推送通道是被动的。** 一条 webhook 投递是一次写序列，不是 unit of work；从 GitHub 的
  读路径才是修复路径。`repo subscribe` 负责应用侧的 hook 登记，`trigger_workflow` /
  `rerun_run` 报告一次被动 `webhook` 检查。这里没有 watchdog、计划任务或后台轮询——网络可达性
  （DNS `A`、IPv4 路由、端口映射、TLS）属于运营者，不属于控制器。
- **能力是按仓库的数据。** 凭据实测的 Actions 写权限保存在
  `ghat_credential_repository_capabilities`，按 `(凭据, 仓库)` 唯一；触发闸门读这一行，缺行
  视为未知，绝不当作有权限。

每一步取舍的理由见[设计取舍](design.md)；二次开发见[自定义开发](extending.md)。
