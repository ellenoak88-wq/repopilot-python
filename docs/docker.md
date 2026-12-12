# Docker 部署

在项目目录运行 `docker compose up -d --build --wait`，访问 <http://127.0.0.1:3211>。基础镜像使用 Docker 官方 Python 镜像在 AWS Public ECR 的副本，便于网络受限环境拉取。

默认启动后，在 Docker Desktop 的 Containers 页面展开 `repopilot-python` 即可看到 `nginx`。本机浏览器通过它访问 Python API，默认地址为 <http://127.0.0.1:3211>。使用 `docker compose ps nginx` 可查看入口的状态和端口映射。

升级后服务停止读写项目 Wiki，新数据库不创建相关表。现有 PostgreSQL 中的旧 Wiki 表会保留。从旧 SQLite 迁移时会跳过这些表，继续迁移仓库、会话和索引。

## 配置

从 `.env.example` 创建 `.env`，填写随机的 `POSTGRES_PASSWORD` 和所需模型配置。数据库端口不映射到宿主机。`REPOPILOT_PORT` 控制宿主机端口，容器内固定 3211。`REPOPILOT_DATA_DIR` 控制模型、报告和旧 SQLite 文件所在目录，默认 `./data`。Linux bind mount 目录需允许 UID/GID 1000 写入，例如先 `mkdir -p data`，必要时由管理员设置该目录所有者。

宿主机代理需要通过 `DOCKER_HTTPS_PROXY=http://host.docker.internal:端口` 传入；容器中的 `127.0.0.1` 指容器自身。此配置仅用于运行时网络。如果构建时 pip 也需要代理，可使用：

```powershell
docker compose build --build-arg HTTPS_PROXY=http://host.docker.internal:10808
docker compose up -d --no-build --wait
```

按本机实际代理端口调整。不要把 API Key 写入 Dockerfile 或构建参数。`.dockerignore` 仅允许源码、前端、锁定依赖和测试进入镜像构建上下文。

## 通过 Nginx 提供 HTTPS 访问

公网配置为每个 登录账号创建私人工作区。仓库、对话、清单和后台任务按账号隔离。PostgreSQL 17 保存会话和问答，Redis 传递更新通知和后台任务。只有 Nginx 发布端口，HTTP 请求重定向到 HTTPS，流式回答通过代理实时转发。

1. 将域名指向服务器，开放 TCP 80 和 443。准备与域名匹配的证书。把完整证书链 `fullchain.pem` 和私钥 `privkey.pem` 放到只读挂载的目录中，确保文件或符号链接的目标在容器内可读。
2. 在服务器上使用 `htpasswd -cB /srv/repopilot/htpasswd 用户名` 创建第一个账号，交互输入密码。添加后续账号时使用 `htpasswd -B /srv/repopilot/htpasswd 用户名`。应用容器使用 UID/GID 1000 读取密码文件。可执行 `sudo chown root:1000 /srv/repopilot/htpasswd && sudo chmod 640 /srv/repopilot/htpasswd`。已有 bcrypt 账号可以直接沿用。
3. 用 `openssl rand -hex 32` 生成 JWT 签名密钥，填入下方的 `REPOPILOT_JWT_SECRET`。后端使用该密钥签发和验证设备凭证。保护服务器上的 `.env`。在原有 `.env` 中设置以下变量。域名使用小写，末尾省略斜线。已有部署请沿用原 Compose 项目名、数据库卷、数据库密码及数据目录。

   ```dotenv
   PUBLIC_ORIGIN=https://agent.example.com
   REPOPILOT_JWT_SECRET=填写生成的64位十六进制密钥
   REPOPILOT_TLS_DIR=/srv/repopilot/tls
   REPOPILOT_HTPASSWD=/srv/repopilot/htpasswd
   CHAT_MAX_CONCURRENT=20
   ```

4. 在项目目录运行以下命令。Compose 需支持 `!override`。登录后打开项目即可提问。

   ```sh
   docker compose -f compose.yaml -f compose.production.yaml config -q
   docker compose -f compose.yaml -f compose.production.yaml up -d --build --wait
   curl -I http://agent.example.com/
   curl -fsS https://agent.example.com/login >/dev/null
   ```

首次登录会获得一个空工作区。原单用户数据保存在原 schema，不会自动分给首位登录者。登录名和工作区的映射保存在 PostgreSQL 的 `repopilot_accounts` 表中，请勿将原登录名重新分配给另一人。使用完整的 `pg_dump` 备份账号映射及所有用户 schema，同时备份 `data/workspaces/` 下的索引和评测文件。保留一个 Web 进程；每个已创建的工作区使用一个常驻数据库连接，数据库连接预算应计入账号数和活跃 Worker。

HTTP 应返回 308。浏览器访问 HTTPS 首页时跳转到登录表单，未登录的 API 请求返回 401，登录后的健康检查返回 `{"status":"ok"}`。通过脚本提交公网写请求时，携带与 `PUBLIC_ORIGIN` 完全一致的 `Origin`。证书由运维方签发和续期，替换后执行 `docker compose -f compose.yaml -f compose.production.yaml exec nginx nginx -s reload`。

### 登录凭证

浏览器在 `/login` 提交账号和密码。后端验证 bcrypt 后，将 HS256 JWT 写入仅本站可用的 Secure、HttpOnly、SameSite=Lax Cookie。每次登录创建独立的 Redis 记录，有效期固定为 12 小时。每次新的受保护请求都会检查签名、签发站点、有效期、设备记录和当前密码文件。点击「退出登录」会撤销本设备，其他设备可以继续使用。已开始的流和后台问答沿用原有生命周期。

生产 Compose 单独启动 `auth-redis`，使用命名卷持久化会话。服务不可用时，应用返回 503；恢复后仍有效的设备可继续使用。清空会话卷或轮换签名密钥会让所有用户重新登录。更新密码或删除账号后，若 `htpasswd` 替换了宿主机文件，请执行 `docker compose -f compose.yaml -f compose.production.yaml up -d --force-recreate --no-deps app` 刷新文件挂载。登录名继续映射到原来的私人工作区。

### 问答并发

默认允许 20 个不同会话并行，可用 `CHAT_MAX_CONCURRENT` 调整到 1–20。部署使用一个 API 进程和一个线程池聊天 worker。新任务入队和暂停后恢复都检查剩余额度。单一会话已有任务时返回 409，实例满载时返回 429，稍后可重试。已暂停的任务保留会话，释放并发名额。客户端重试同一后台任务可复用原来的 runId，断线后可以重新订阅。

在本地 Docker Desktop，用同一仓库的 20 个独立会话经 HTTPS 同时提问。测试模型等到 20 个请求全部到达才返回，20 个 SSE 客户端均收到完成事件，并逐一从 PostgreSQL 核对会话和答案。在目标机器上，实际吞吐和内存取决于仓库大小、是否启用本地向量模型以及模型服务配额。

## 测试环境的检索评测

默认镜像 `runtime` 保留项目代码搜索、Agent 和遥测。黄金题集、评测程序和网页评测控件仅随 `evaluation` 构建目标交付。在独立测试目录使用测试专属的 `.env`，设置 `REPOPILOT_PORT=3311` 和 `REPOPILOT_EVAL_DATA_DIR=./data-evaluation`，并使用独立的数据库密码和模型密钥。测试服务通过回环端口访问。

```sh
docker compose -p repopilot-evaluation -f compose.yaml -f compose.evaluation.yaml build app
docker compose -p repopilot-evaluation -f compose.yaml -f compose.evaluation.yaml up -d --no-build --wait
```

打开测试端口，在匹配题集快照的 Tencent/LoopForge 项目中进入「代码搜索」。评测依旧要求对应的向量索引就绪。原生 Python 从完整源码启动时，显式设置 `REPOPILOT_ENABLE_EVALUATION=1` 才会加载评测。离线脚本仍可由 CI 或开发者直接运行。上线前的登录、项目导入和问答验收应另用下文发布的生产镜像，在预发布数据上执行。

## ECS 仅部署运行镜像

推送到 main 后，GitHub Actions 在矩阵测试通过后将 Linux amd64 运行镜像发布至 GHCR，并提供 `repopilot-deploy` 构件。下载构件，将其中的 `repopilot-deploy.tar.gz` 传到 ECS，在原生产部署目录解压。包中的 `release.env` 指向该提交的镜像。首次部署按上文准备生产 `.env`、密码文件和证书。使用私有镜像时，先用有该包读取权限的账号登录 ghcr.io。后续升级沿用原项目名和原数据路径。

```sh
dc() { docker compose --env-file .env --env-file release.env -f compose.yaml -f compose.production.yaml -f compose.release.yaml "$@"; }
dc config -q && dc pull && dc up -d --no-build --wait
```

## 运维

```powershell
docker compose ps
docker compose logs --tail 50
docker compose restart
docker compose down
```

`docker compose down` 保留数据库卷与宿主机 `data`，不要使用 `down -v`。数据库健康检查通过后才启动应用；HTTP 健康检查使用 `/api/health`。

**升级与回退**：停止旧应用写入，将旧镜像另打回退标签，保留 `data/`，再首次启动新版。也可手动 `docker compose run --rm app python -m repopilot.migrate_pg --source /app/data/repopilot.db`。只迁移已识别的 RepoPilot 表；发现不支持的数据时整批回滚。切换后若需回退，用旧镜像和遗留 SQLite 文件重启旧应用；切换后在 PostgreSQL 新增的记录不会自动反向同步。

**备份 PostgreSQL**：`docker compose exec -T db pg_dump -U repopilot -d repopilot -Fc -f /tmp/repopilot.dump`，再 `docker compose cp db:/tmp/repopilot.dump ./repopilot.dump`。同时备份 `data/` 中的模型等文件。验证备份时，在独立、空的数据库执行 `pg_restore --exit-on-error --single-transaction -d 新数据库 备份文件`；不要覆盖运行中的库。更换 `.env` 密码不会修改现有数据库角色密码。

## 本地向量模型

混合检索使用 CPU，不要求 GPU 或 Embedding API Key。首次建立向量索引需下载模型；完整缓存位于 `/app/data/models`，随现有数据卷保留。`vector_indexes` 与 `vector_batches` 保存在 PostgreSQL 数据卷。模型权重不会进入 Git 或构建上下文。现有 Docker HTTP/HTTPS 代理配置同样用于模型下载；`HF_HUB_DISABLE_XET=1` 使用常规 HTTP 下载。索引完成后，缓存完整时可离线查询。
### 多账号运行资源


私有站点按需加载工作区。单个 Web 进程共用一个调度器和一组遥测导出器。工作区默认闲置 600 秒后释放，活跃请求、问答、导入和索引任务会阻止释放。可用 `REPOPILOT_WORKSPACE_IDLE_SECONDS` 调整。

`REPOPILOT_WEB_POOL_SIZE` 默认 8，限制 Web 工作区的同步 PostgreSQL 连接，取值 1 到 64。注册表、独立快照读取、后台线程及 Celery 连接需要另行预留。继续使用单 Web 进程。升级时需要数据库账号有创建表、函数和触发器的权限。私有模式在注册表 schema 中维护 `repopilot_chat_slots`，排队、执行和暂停过渡中的问答共用 `CHAT_MAX_CONCURRENT` 名额。服务重启会对账并恢复离线账号的任务。
