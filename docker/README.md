# docker

GitHub Actions Tracker 的镜像与部署文件。镜像只包含 Python 运行时和服务代码；数据库、证书、PAT
都在运行时提供，代理也只在运行时按需注入（中国大陆用户）。

| 文件 | 用途 |
|---|---|
| `../Dockerfile` | 多阶段构建：builder 装依赖进 venv，runtime 只搬 venv |
| `entrypoint.sh` | 通用 runner：首次启动按序执行 `/docker-entrypoint-init.d/*.sh`，然后 exec 命令 |
| `init.d/` | 运营初始化脚本：`10-schema.sh` 建库建表，`20-pat.sh` 注入 / 轮换 PAT |
| `../docker-compose.yml` | `init` + `rest` + `webhook` + `web` + `mcp`，数据库外置 |
| `../docker-compose.bundled.yml` | 叠加官方 `postgres:18` 的一体化形态 |
| `../docker-bake.hcl` | 多架构构建定义 |
| `stack.env.example` | compose 插值变量样例（secrets、数据库、PAT、legacy） |

更完整的说明（端口、环境变量全表、TLS、验证、代理）见仓库根目录 `README.md` 的“部署”一节。

## 架构

多架构，平台列表与 `python:3.15-slim` 官方一致：`linux/amd64`、`linux/arm64/v8`、
`linux/arm/v7`、`linux/arm/v5`、`linux/386`、`linux/ppc64le`、`linux/riscv64`、
`linux/s390x`。生产默认只构建 `amd64` 与 `arm64/v8` 两个平台；实际部署实例可以
是 armv8 服务器，直接用对应平台的 manifest，不需要在 arm 上模拟 amd64。

```powershell
# 日常：两个生产平台（四个兄弟仓库作为命名构建上下文）
$env:AGENTPLANE_CONTEXT = "..\python-agentplane"
$env:WEBUI_CONTEXT = "..\agentplane-webui"
$env:ACTIVERECORD_CONTEXT = "..\python-activerecord"
$env:ACTIVERECORD_POSTGRES_CONTEXT = "..\python-activerecord-postgres"
docker buildx bake --load

# 全量：八个平台，推送到仓库（一次构建产出多架构 manifest）
docker buildx bake github-actions-tracker-all --push

# 指定单个平台
docker buildx bake --set github-actions-tracker.platform=linux/amd64 --load

# 不用 bake 时，显式给命名上下文
docker build --build-context agentplane=..\python-agentplane `
  --build-context webui=..\agentplane-webui `
  --build-context activerecord=..\python-activerecord `
  --build-context activerecord-postgres=..\python-activerecord-postgres `
  -t github-actions-tracker:local .
```

镜像依赖四个兄弟仓库，它们都不在包索引上（core 的最新线
`feature/backend-suggestions` 也尚未合入 release），因此 Dockerfile 用
`COPY --from=<name>` 读取同名构建上下文。CI 在 `images.yml` 中把兄弟仓库检岀到
`siblings/` 并通过 `build-contexts` 传入，各 `*_ref` 输入决定使用哪个分支；本地则把
上面四个环境变量指向要打进镜像的 worktree。

依赖来源是 sibling 仓库的分支（agentplane 使用其吸收分支），与 CI 检出的 ref 相同；
核心库与 Postgres 后端都从 `feature/backend-suggestions` 安装（两者必须同一条线）。
`agentplane-webui` 目前是私有仓库，CI 的默认令牌可能读不到它——读不到时为工作流配置
`WEBUI_CHECKOUT_TOKEN` secret。将来发布到 PyPI 后，把 `Dockerfile` 里的本地路径换成
版本钉死即可。

镜像不包含任何代理或镜像源配置；`images.yml` 在构建前会扫描 `Dockerfile` 与
`docker/entrypoint.sh`，`tests/app/test_image_hygiene.py` 也做同样的断言。

## 服务划分

```text
init    一次性：首次启动执行 init.d 脚本（建库建表、PAT），成功后退出
rest    serve rest     REST JSON 8000（默认只绑 127.0.0.1）
webhook serve webhook  GitHub 回调 18080（对外，TLS）
web     serve web      登录页 + 任务页 + 收件箱/管理页 + 采集控制台 8002（默认只绑 127.0.0.1）
mcp     serve mcp      MCP 8001（默认只绑 127.0.0.1）
```

四个常驻服务等 `init` 以 `service_completed_successfully` 结束后才启动；`init` 失败
（数据库不可达、建表失败、PAT 校验失败）时它们都不会启动。它们共用同一数据库与同一
镜像，可以只起其中一个，也可以任意组合。采集队列的消费者默认只在 `webhook` 上开启
（`RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED`，其余服务默认 0）。

每个常驻服务各自持有一个连接池（`RHOSOCIAL_GHAT_POOL_MAX`，默认 10）。拆分部署时四个池之和
要低于 PostgreSQL 的 `max_connections`；单进程混合形态只算一份。

## 形态零：单用户、无反向代理

不需要 Caddy、证书或 `web`（因此也没有任务页）。`rest` / `mcp` 默认只绑 `127.0.0.1`，
本机直接访问即可；需要从别的机器用时走 SSH 隧道，或显式改绑定地址。

```powershell
# 只起初始化、REST 与 MCP（外置 PostgreSQL）
docker compose --env-file docker\stack.env up -d init rest mcp

# 或者原生运行，连 uvicorn 都不需要额外代理
.\.venv3.15\Scripts\rhosocial-github-actions-tracker.exe serve rest
```

- **webhook 可选**：不起 `webhook` 就没有公网回调；`find_runs` / `get_run` 等读路径
  会按需回源 GitHub 补齐，功能不受影响，只是首次查询多一次往返。
- 不开 `webhook` 时也不要做队列消费者：`RHOSOCIAL_GHAT_CAPTURE_WORKER_ENABLED=0`（默认）。
- `RHOSOCIAL_GHAT_TASK_WEB_URL` 留空，MCP 不提供任务工具；单用户使用本地令牌即可。

## 形态一：外部 PostgreSQL（四个服务可任意组合）

```powershell
# 1. 配置（两个文件都在 docker/ 下，均被 git 忽略）
cp docker\stack.env.example docker\stack.env
#     填 RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET、数据库、PAT（webhook secret 见下文，不在这里）
cp <证书目录>\fullchain.pem docker\certs\
cp <证书目录>\privkey.pem  docker\certs\

# 2. 启动
docker compose --env-file docker\stack.env up -d

# 3. 确认
curl https://<你的域名>:18080/readyz   # 就绪：含一次数据库往返
docker compose logs -f init rest webhook web mcp
```

`stack.env` 里以 `RHOSOCIAL_GHAT_DB_*` 指向外部数据库；`RHOSOCIAL_GHAT_DB_HOST` 不设时 compose
默认用 `postgres`（只有一体化形态才有这个主机名），所以外置形态必须显式设置。

## 形态二：一体化 postgres:18

```powershell
docker compose -f docker-compose.yml -f docker-compose.bundled.yml `
  --env-file docker\stack.env up -d
```

overlay 只新增 `postgres:18`，并强制 `init` 与四个常驻服务都使用 `postgres:5432`，
`stack.env` 中的外部数据库地址不会误生效。数据在命名卷 `pgdata`；`down` 保留，
`down -v` 删除。

## 首次启动初始化（init.d）

镜像里只有通用 runner，业务初始化是 `./docker/init.d` 下的运营脚本，机制与 MySQL 镜像的
`/docker-entrypoint-initdb.d` 相同。`init` 服务把该目录只读挂载到
`/docker-entrypoint-init.d`，首次启动按文件名顺序执行：

| 脚本 | 作用 |
|---|---|
| `10-schema.sh` | `rhosocial-github-actions-tracker-db init`：库不存在则先建库，再建全部表（幂等） |
| `20-pat.sh` | 配置了 PAT 时执行 `credential pat ensure`：不存在则新增，存在则原地轮换 |
| `21-pat-dockerfiles.sh` | 同上，注入第二个仓库级 PAT（默认 `pat/dockerfiles`，覆盖主令牌够不到的仓库） |

“首次”按数据库状态判定，不看容器文件系统：runner 先执行
`rhosocial-github-actions-tracker-db is-initialized`，全部 `ghat_*` 表都存在就跳过脚本，否则执行。
因此容器重建、镜像升级都不会重复初始化。四个常驻服务都显式设置
`GHAT_INITDB=skip`，不会与 `init` 抢着建表或轮换同一个凭据。

`20-pat.sh` 从环境读取以下变量（`docker/stack.env`）：

```dotenv
GHAT_BOOTSTRAP_PAT=github_pat_xxx
GHAT_BOOTSTRAP_PAT_NAME=work
GHAT_BOOTSTRAP_PROBE_REPO=owner/repo
```

`credential pat ensure` 会先在 GitHub 校验令牌，再写库：校验失败则 `init` 失败，坏令牌不会
入库；`--probe-repo` 额外测量该仓库的 Actions 写权限。令牌需要的权限：`Actions: Read and
write`、`Metadata: Read`；需要自动创建 webhook 时再加 `Administration: Read and write`。

不想让令牌出现在 `docker inspect` 时用文件形式：把令牌放进一个**目录**，把该目录只读挂载进
`init`，并设置 `GHAT_BOOTSTRAP_PAT_FILE=/run/secrets/github-actions-tracker-pat`。脚本用
`--token-file` / `--token-stdin` 传递，令牌不会出现在进程参数里。

> **挂目录，不要挂单个文件。** Docker Desktop 的 Hyper-V 后端上，单文件 bind mount 会让容器
> 在宿主机路径不可达时变成无法删除的状态：`docker rm -f`、`docker compose down`、
> `docker start` 全部阻塞，只能重启引擎。目录挂载没有这个失败模式：
>
> ```yaml
> volumes:
>   - ./docker/secrets:/run/secrets:ro     # 目录
> ```

### 重跑与自定义

首次启动之后脚本不会自动再跑。改过脚本、或首次启动时还没配 PAT，之后补上令牌时：

```powershell
docker compose run --rm -e GHAT_INITDB=force init
```

也可以在 `docker/init.d/` 里加自己的 `*.sh`（按文件名排序，任一失败即停止）。这些脚本是部署
数据，只读挂载，不会被烘进镜像。

手工方式（不使用 init.d 时）：

```powershell
docker compose exec rest rhosocial-github-actions-tracker credential pat ensure `
  --name work --token <PAT> --probe-repo owner/repo
docker compose exec rest rhosocial-github-actions-tracker credential pat show `
  --name work --probe-repo owner/repo
```

## legacy / 手工模式

```dotenv
GHAT_INITDB=skip
```

`init` 不执行任何脚本，四个常驻服务也不建表、不碰 PAT。`GHAT_LEGACY=1` 是等价写法。

legacy 模式下自行执行：

```powershell
docker compose run --rm rest rhosocial-github-actions-tracker-db init
docker compose exec rest rhosocial-github-actions-tracker credential pat add --name work --token <PAT>
```

## 清理

```powershell
docker compose exec rest rhosocial-github-actions-tracker-db is-initialized   # 0=已初始化
docker compose exec rest rhosocial-github-actions-tracker-db stats           # 各表行数
docker compose exec rest rhosocial-github-actions-tracker-db usage           # 库总大小 / 每表体积 / pg_trgm
docker compose exec rest rhosocial-github-actions-tracker-db cleanup --runs-before 90d --logs-before 365d
docker compose exec rest rhosocial-github-actions-tracker-db reset --yes    # 删表重建
docker compose exec rest rhosocial-github-actions-tracker-db drop --yes     # 删整个库
docker compose -f docker-compose.yml -f docker-compose.bundled.yml down -v
```

`reset` 会删掉全部表（包括凭据行）。之后要恢复自动注入：

```powershell
docker compose run --rm -e GHAT_INITDB=force init
```

## 环境变量

完整列表见根目录 `README.md`。最常用的：

| 变量 | 默认 | 说明 |
|---|---|---|
| `RHOSOCIAL_GHAT_DB_*` | `postgres:5432` / `the tracker` | 数据库坐标；外置形态必须覆盖 |
| `RHOSOCIAL_GHAT_LOCAL_SESSION_SECRET` | 空 | `local` 模式必填：签名浏览器会话的密钥 |
| `RHOSOCIAL_GHAT_REST_HOST/PORT` | `0.0.0.0:8000` | REST 监听，容器内 |
| `RHOSOCIAL_GHAT_MCP_HOST/PORT` | `0.0.0.0:8001` | MCP 监听 |
| `RHOSOCIAL_GHAT_WEBHOOK_HOST/PORT` | `0.0.0.0:18080` | webhook 监听，**固定 18080** |
| *(webhook secret)* | — | **不是环境变量。** 每个仓库在 `ghat_repo_webhook_secrets`
  里有自己的 secret；用 `webhook rotate-secret --name owner/repo` 生成/轮换，
  它会同时推送到该仓库的 hook。没有 secret 的仓库会被以 `secret_not_configured` 拒绝。 |
| `RHOSOCIAL_GHAT_WEBHOOK_SSL_CERTFILE/KEYFILE` | `/certs/*.pem` | webhook 的 fullchain 与私钥；显式置空可走前置反代 |
| `RHOSOCIAL_GHAT_PUBLIC_URL` | 空 | MCP action URL 的绝对前缀 |
| `GHAT_BOOTSTRAP_PAT[_FILE]` | 空 | 首次初始化注入的 PAT（由 `20-pat.sh` 读取） |
| `GHAT_BOOTSTRAP_PAT_NAME` | `default` | 凭据别名 |
| `GHAT_BOOTSTRAP_PROBE_REPO` | 空 | 验证 Actions 写权限的仓库 |
| `GHAT_BOOTSTRAP_PAT_DOCKERFILES[_FILE]` | 空 | 第二个仓库级 PAT（由 `21-pat-dockerfiles.sh` 读取） |
| `GHAT_BOOTSTRAP_PAT_DOCKERFILES_NAME` | `dockerfiles` | 第二个凭据的别名 |
| `GHAT_BOOTSTRAP_PROBE_REPO_DOCKERFILES` | 空 | 第二个凭据的 Actions 写权限验证仓库 |
| `GHAT_INITDB` | `auto` | `auto` 首次启动执行 init.d / `force` 强制执行 / `skip` 关闭 |
| `GHAT_INITDB_DIR` | `/docker-entrypoint-init.d` | init.d 脚本目录（compose 只读挂载） |
| `GHAT_LEGACY` | `0` | `1` 等价于 `GHAT_INITDB=skip` |
| `RHOSOCIAL_GHAT_LOG_LEVEL` | `INFO` | 日志级别；一律走 stdout |

## 备注

- **证书不进镜像**：只以 `-v` 只读挂载，续期后替换宿主机文件并重启 `webhook`。
- **日志不持久化**：uvicorn 访问日志与应用日志都走 stdout/stderr。
- **compose 与已在跑的实例并存**：`GHAT_WEBHOOK_PORT_HOST` / `GHAT_MCP_PORT_HOST`
  可改宿主机端口，容器内端口不变。
- GitHub webhook 要求 https 回调：没有证书时监听器返回明文 HTTP，GitHub 会拒绝注册。
- **宿主端口可能静默失效（WSL 镜像网络）**：`~/.wslconfig` 为 `networkingMode=mirrored` 时，
  Docker 发布的端口由 WSL 侧持有，宿主机不一定拿得到监听。表现为 `127.0.0.1` 通、局域网 IP
  一律超时。绕法是让 Windows 自己持有一个 Docker **没有**发布的端口，用
  `scripts/tcp_relay.py --port 18444 --target 127.0.0.1:18080` 转发；证书只看域名不看端口。
- **REST / Web / MCP 默认只绑 `127.0.0.1`**：对外由反向代理；本机探测也可走 `scripts/rest_check.ps1`。
- **代理只在运行时**：需要代理的部署通过本地覆盖文件（不提交到仓库）注入 `HTTP(S)_PROXY`；
  代理主机必须能从容器内路由到，并把数据库主机加入 `NO_PROXY`。具体地址只写在不提交的本地配置里。
