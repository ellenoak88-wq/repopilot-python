# Docker 部署

在项目目录运行 `docker compose up -d --build --wait`，访问 <http://127.0.0.1:3211>。基础镜像使用 Docker 官方 Python 镜像在 AWS Public ECR 的副本，便于网络受限环境拉取。

## 配置

从 `.env.example` 创建 `.env`，填写随机的 `POSTGRES_PASSWORD` 和所需模型配置。数据库端口不映射到宿主机。`REPOPILOT_PORT` 控制宿主机端口，容器内固定 3211。`REPOPILOT_DATA_DIR` 控制模型、报告和旧 SQLite 文件所在目录，默认 `./data`。Linux bind mount 目录需允许 UID/GID 1000 写入，例如先 `mkdir -p data`，必要时由管理员设置该目录所有者。

宿主机代理需要通过 `DOCKER_HTTPS_PROXY=http://host.docker.internal:端口` 传入；容器中的 `127.0.0.1` 指容器自身。此配置仅用于运行时网络。如果构建时 pip 也需要代理，可使用：

```powershell
docker compose build --build-arg HTTPS_PROXY=http://host.docker.internal:10808
docker compose up -d --no-build --wait
```

按本机实际代理端口调整。不要把 API Key 写入 Dockerfile 或构建参数。`.dockerignore` 仅允许源码、前端、锁定依赖和测试进入镜像构建上下文。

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
