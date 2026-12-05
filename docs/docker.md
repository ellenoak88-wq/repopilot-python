# Docker 部署

在项目目录运行 `docker compose up -d --build --wait`，访问 <http://127.0.0.1:3211>。基础镜像使用 Docker 官方 Python 镜像在 AWS Public ECR 的副本，便于网络受限环境拉取。

默认启动后，在 Docker Desktop 的 Containers 页面展开 `repopilot-python` 即可看到 `nginx`。本机浏览器通过它访问 Python API，默认地址为 <http://127.0.0.1:3211>。使用 `docker compose ps nginx` 可查看入口的状态和端口映射。

## 配置

从 `.env.example` 创建 `.env`，填写随机的 `POSTGRES_PASSWORD` 和所需模型配置。数据库端口不映射到宿主机。`REPOPILOT_PORT` 控制宿主机端口，容器内固定 3211。`REPOPILOT_DATA_DIR` 控制模型、报告和旧 SQLite 文件所在目录，默认 `./data`。Linux bind mount 目录需允许 UID/GID 1000 写入，例如先 `mkdir -p data`，必要时由管理员设置该目录所有者。

宿主机代理需要通过 `DOCKER_HTTPS_PROXY=http://host.docker.internal:端口` 传入；容器中的 `127.0.0.1` 指容器自身。此配置仅用于运行时网络。如果构建时 pip 也需要代理，可使用：

```powershell
docker compose build --build-arg HTTPS_PROXY=http://host.docker.internal:10808
docker compose up -d --no-build --wait
```

按本机实际代理端口调整。不要把 API Key 写入 Dockerfile 或构建参数。`.dockerignore` 仅允许源码、前端、锁定依赖和测试进入镜像构建上下文。

## 通过 Nginx 提供 HTTPS 访问

公网配置适用于共用项目和会话的团队。通过 Basic Auth 的成员都能读取和修改同一工作区的数据。PostgreSQL 17 保存会话和问答，Redis 传递更新通知和后台任务。只有 Nginx 发布端口，HTTP 请求重定向到 HTTPS，流式回答通过代理实时转发。

1. 将域名指向服务器，开放 TCP 80 和 443。准备与域名匹配的证书。把完整证书链 `fullchain.pem` 和私钥 `privkey.pem` 放到只读挂载的目录中，确保文件或符号链接的目标在容器内可读。
2. 在服务器上使用 `htpasswd -cB /srv/repopilot/htpasswd 用户名` 创建第一个账号，交互输入密码。添加后续账号时使用 `htpasswd -B /srv/repopilot/htpasswd 用户名`。允许 Nginx worker 读取该文件。
3. 在原有 `.env` 中设置以下变量。域名使用小写，末尾省略斜线。已有部署请沿用原 Compose 项目名、数据库卷、数据库密码及数据目录。

   ```dotenv
   PUBLIC_ORIGIN=https://agent.example.com
   REPOPILOT_TLS_DIR=/srv/repopilot/tls
   REPOPILOT_HTPASSWD=/srv/repopilot/htpasswd
   CHAT_MAX_CONCURRENT=20
   ```

4. 在项目目录运行以下命令。Compose 需支持 `!override`。登录后打开项目即可提问。

   ```sh
   docker compose -f compose.yaml -f compose.production.yaml config -q
   docker compose -f compose.yaml -f compose.production.yaml up -d --build --wait
   curl -I http://agent.example.com/
   curl -u 用户名 https://agent.example.com/api/health
   ```

HTTP 应返回 308，未认证的 HTTPS 请求应返回 401，认证后的健康检查应返回 `{"status":"ok"}`。通过脚本提交公网写请求时，携带与 `PUBLIC_ORIGIN` 完全一致的 `Origin`。证书由运维方签发和续期，替换后执行 `docker compose -f compose.yaml -f compose.production.yaml exec nginx nginx -s reload`。

### 问答并发

默认允许 20 个不同会话并行，可用 `CHAT_MAX_CONCURRENT` 调整到 1–20。部署使用一个 API 进程和一个线程池聊天 worker。新任务入队和暂停后恢复都检查剩余额度。单一会话已有任务时返回 409，实例满载时返回 429，稍后可重试。已暂停的任务保留会话，释放并发名额。客户端重试同一后台任务可复用原来的 runId，断线后可以重新订阅。

在本地 Docker Desktop，用同一仓库的 20 个独立会话经 HTTPS 同时提问。测试模型等到 20 个请求全部到达才返回，20 个 SSE 客户端均收到完成事件，并逐一从 PostgreSQL 核对会话和答案。在目标机器上，实际吞吐和内存取决于仓库大小、是否启用本地向量模型以及模型服务配额。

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
