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
