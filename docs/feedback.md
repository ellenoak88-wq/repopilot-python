# 中央反馈中心

使用项目标题旁的「反馈」选择问题类型和关联对象。在预览中核对将要发出的文字，可返回编辑或删除附件。默认只提交类型和说明，发送成功后会得到 FB 编号。断线后保留打开的表单，用相同内容重试会返回同一编号。

## 启动中央服务

在中央服务器的项目目录创建仅管理员可读的 `.env.feedback`。设置 `FEEDBACK_ADMIN_USER`、`FEEDBACK_ADMIN_PASSWORD`、`FEEDBACK_DB_PASSWORD`，为两个密码分别生成随机值。Compose 自动创建独立数据库和持久化卷。

```powershell
docker compose --env-file .env.feedback -f compose.feedback.yaml up -d --build --wait
```

打开 http://127.0.0.1:3212/admin/feedback ，在浏览器的登录窗口填写管理员凭据。默认列出「待处理」，可以按状态、类型、已附上的项目名筛选。点开一条反馈可以调整分类，填写处理备注并关闭。原始快照保留用户提交时的内容。可以从浏览器私密窗口登录，在窗口关闭时结束该窗口的认证会话。

## 配置 RepoPilot 实例

在每个提交端的服务端环境中设置 `FEEDBACK_SERVICE_URL` 为中央服务的根地址。Docker Desktop 同机联调使用 `http://host.docker.internal:3212`，直接在主机运行 RepoPilot 可使用 `http://127.0.0.1:3212`。更改项目的 `.env` 后运行 `docker compose up -d app`。

公网部署时用 HTTPS 反向代理连接中央服务的回环端口，例如配置为 `https://feedback.example.org`。管理员使用 HTTP Basic 认证，公网连接必须启用 TLS。匿名收件与受保护的管理 API 共用应用；管理凭据只配置在中央服务。服务按连接来源每分钟限制提交和失败的认证尝试，反向代理场景应同时在代理层按真实客户端限流。部署默认使用单 worker。数据库使用独立的 `inbox` 卷，备份此数据库即可保留反馈和处理结果。

## 证据范围

新回答记录实际返回给模型的检索命中、已读片段、路径、行号与工具，以及最终回答中的引用编号。清单和关联问答取自表单打开时的项目快照。历史回答缺少检索快照时，界面会提示并允许附上已有的问答和原文。可选附件允许编辑，超过单项长度的节选会明确标注在预览中。

## 复现引用和检索反馈

用户在「回答有误或缺乏依据」或「没找到相关内容」中选择原回答，勾选「授权复现此回答的引用与检索记录」。反馈后台详情中的「复现评审」接受来源编号及逐字引文，或一个预期命中的仓库相对路径。点击发起后可关闭窗口；任务、租约和报告保存在反馈数据库，重新打开可继续查看。相同反馈与检查条件复用已完成的报告。没有授权的旧反馈可针对原回答重新提交。

本机部署时，将同一个随机生成的 `FEEDBACK_REVIEW_KEY` 配置到 RepoPilot 的 `.env`、`.env.feedback` 和 expense-review-agent 的 `.env`。构建 RepoPilot 时将 `REPOPILOT_RELEASE` 设为 Git 提交编号，重建主应用与反馈中心。在 expense-review-agent 目录运行 `docker compose build api` 和 `docker compose --profile feedback up -d feedback-worker`。执行器默认访问 Docker Desktop 宿主机端口 3211、3212，可通过 `FEEDBACK_REPLAY_URL` 和 `FEEDBACK_INBOX_URL` 显式指定。复现服务应指向保存原回答的实例，当前部署面向单个受信任的本机实例。

评审先核对原回答，再按回答保存的构建编号、仓库 SHA 与文件快照指纹重放。引用评审检查和 [S编号] 相邻的逐字引文及其原行范围。检索评审核对历史返回路径，并用保存的词与 glob 重放原始字面搜索。报告只返回判定、路径、版本、行号或搜索次数。语义重新检索、重新调用模型、任意文件上传和自动改代码不属于本版。缺少构建、回答或快照时，报告列出原因。

## 关联缺陷与上线验收

确认缺陷后，在反馈详情的「工程跟踪」填写 GitHub Issue URL 或 `owner/repo#编号`。同一缺陷的反馈使用同一个编号，可点击「查看同一 Issue 的全部反馈」跨状态查看，或直接在列表按 Issue 筛选。需要建 Issue 时，在对应仓库填写脱敏后的复现材料，再将链接粘贴回来。反馈中心仅保存关联，用户提交的附件保存在反馈中心。

在「回归用例」填写可定位的 pytest 节点（例如 `tests/test_checklist.py::test_marketplace_tasks_follow_manifest_and_ci_instead_of_catalog_keywords`）或评测集和样例 ID。修复部署并验收后再填写「修复上线版本」，在处理备注记录验证结论。每条反馈独立验收，可关联同一 Issue。

新清单和回答在生成时保存 RepoPilot 发布版本，用户可在发送预览前勾选；界面类问题取当前运行版本。项目提交 SHA 仍由「仓库版本与定位信息」单独提供。旧清单、旧问答和未附版本的反馈保留未知状态。

发布时优先升级中央服务，再升级提交端。构建镜像前可设置 `REPOPILOT_RELEASE` 为发布标签或构建提交 SHA，直接从源码运行时也支持此环境变量。未指定时取 `pyproject.toml` 中的项目版本。例如，在干净的工作区运行：

```powershell
$env:REPOPILOT_RELEASE = git rev-parse --short=12 HEAD
docker compose --env-file .env.feedback -f compose.feedback.yaml up -d --build --wait
docker compose up -d --wait app
```
