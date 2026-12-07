# 3GPP Specification Sync — Phase 1

独立模块，可合并到 Windows 主仓库 `D:\AI\5GC_Agent`。只使用 Python 3.10+ 标准库，不修改 free5GC 上游仓库。
本阶段已经实现 下载 → 校验 → 安全解压 → 版本事件 → 签名 Webhook → 持久客户端 inbox。
**尚未实现** DOCX 解析、切块、Embedding、Qdrant 索引与版本激活；inbox 中的 pending 事件是后续 RAG worker 的输入。

## 1. Windows 安装

先将本 ZIP 解压到临时目录，确认内容后将其中 ingestion、tests、docs 及 SPEC_SYNC_README.md 合并到主仓库。不要覆盖已有同名文件，不要把上游代码和原始规范提交 Git。建议补充 .gitignore：

```gitignore
data/raw/
data/processed/
data/manifests/*.sqlite3*
data/manifests/3gpp_specs.json
.env
__pycache__/
*.pyc
```

```powershell
Set-Location D:\AI\5GC_Agent
python --version
python -m unittest discover -s tests -v
python -m ingestion.download_specs list --spec 23.502 --release 17
python -m ingestion.download_specs plan --spec 23.502 --release 17 --output data/manifests/spec_plan.json
python -m ingestion.download_specs download --plan data/manifests/spec_plan.json
python -m ingestion.download_specs verify
```

Release 17 仅为下载闭环演示，不代表已验证当前本地 free5GC 与 Rel-17 一致。先核对 free5GC tag、NF 子模块及功能实现，再选择真实语料基线。也可用 `download --spec 23.502 --version 17.15.0` 精确指定版本。使用 plan 固定版本后重复下载不会静默漂移。

批量下载八份核心规范：

```powershell
python -m ingestion.download_specs plan --release 17 --output data/manifests/core_plan.json
python -m ingestion.download_specs download --plan data/manifests/core_plan.json
```

## 2. Subscription / Pub-Sub

首次订阅每个 spec/Release 当前最新归档版本，后续按数字版本升序处理所有高于已发布版本的 ZIP。如果中断，已验证下载会被复用；Outbox 唯一 event_id 防止重复发布。
默认每 6 小时轮询一次；最短常驻间隔 15 分钟。也可以用操作系统计划任务执行 --once。首次返回的版本不代表“刚发布”，它是初始化历史基线。

```powershell
python -m ingestion.spec_watcher watch --once --spec 23.502 --release 17
python -m ingestion.spec_watcher events
python -m ingestion.spec_watcher watch --spec 23.501 23.502 24.501 --release 17 --interval 21600
```

如果需要同时跟踪多个 Release，使用 `--release 17 18`；不要默认把其他 Release 当作适用版本。

### Webhook 订阅客户端（本地端到端）

为两个 PowerShell 窗口设定同一个强随机密钥（使用本地安全配置，不提交 Git）。以下是占位示例，不要使用字面占位值。

终端 A：

```powershell
$env:SPEC_WEBHOOK_SECRET = "<your-random-secret>"
python -m ingestion.spec_subscriber serve --port 8810
```

终端 B：

```powershell
$env:SPEC_WEBHOOK_SECRET = "<same-secret>"
python -m ingestion.spec_watcher watch --once --spec 23.502 --release 17 --webhook http://127.0.0.1:8810/spec-events --subscriber local-rag
python -m ingestion.spec_subscriber list
```

常驻时去掉 --once。失败的投递在下一次 poll / 投递命令重试；无需重新下载：

```powershell
python -m ingestion.spec_watcher deliver --webhook http://127.0.0.1:8810/spec-events --subscriber local-rag
```

签名计算：HMAC-SHA256(secret, timestamp + "." + raw HTTP request body)。接收端检查时间窗、签名和 event_id；只有 inbox 持久化后返回 202。发送端为每个 subscriber_id 独立记录回执。网络故障可能导致重复投递，因此语义是 at-least-once + 客户端幂等，不是 exactly-once。客户端远程部署时请使用 HTTPS，并通过官方网址获取文档或受控对象存储；事件中的本地路径不能在其他主机直接读取。不要把接收器裸露到互联网：当前示例仅绑定 127.0.0.1。

## 3. 数据目录和契约

```text
data/
  raw/3gpp/<spec_id>/<version>/
    <filename>.zip
    extracted/
  manifests/
    3gpp_specs.json
    spec_events.sqlite3
    spec_inbox.sqlite3
```

事件 `spec.version.available` 含 event_id、spec_id、release、version、sha256、source_url、归档/解压路径和逐文件 checksum，index_status=pending。
SHA256 用于本地完整性和重复检测，不是 3GPP 发布者提供的独立签名证明；来源使用 HTTPS 官方归档路径。
ZIP 检测 CRC、拒绝特殊文件、路径穿越、Windows 保留路径，并限制文件数量及总解压规模。
归档下载遇到有效 ETag 或 Last-Modified 时尝试 Range/If-Range 续传；服务端不支持 Range 或没有可靠 validator 时从头下载。
当前以单 writer 模式操作同一个 root（不要同时启动下载器和 watcher 写同一清单）；订阅客户端 SQLite inbox 可并发读取。Watch 发现的是新版本 ZIP 名称，不追踪同版本静默替换/低版本补发/CR 草案；后续可加入条件 HEAD/GET 重校验、全版本 reconcile 和 CR feed。
未验证 3GPP 官方提供面向普通客户端的规范发布 Webhook；当前 Pub/Sub 是本项目自己构建的轮询检测层。

## 4. 后续 RAG worker 设计（未实现）

1. 消费 inbox.pending；使用唯一 event_id 幂等领取。
2. 校验 ZIP 和解压记录与事件 SHA256 一致。
3. 解析 DOCX 的 section、表格等结构，保留 spec_id/release/version/clause/source_hash。
4. 计算 chunk_content_hash；以 model_version + normalized_content_hash 复用未变化内容的 embedding（版本引用对象仍独立）。
5. 写入 Qdrant staging generation，保存每个版本的独立 point ID；不要覆盖旧 Release。
6. 运行 parser 完整性检查及版本相关 golden set；失败保留旧 active generation，标记本次构建 failed。
7. 验收通过后在 PostgreSQL 中事务更新 active generation mapping；检索持有一次请求开始时的 generation 快照，Redis key 纳入 generation。
8. 将 inbox 状态更新为 indexed；失败可重试；历史版本按需检索及回滚。

建议查询模式：explicit version / latest approved within release / incident-pinned version。高版本发布不等于与现场 free5GC 实现兼容。

## 5. 真实验收

2026-12-06，Linux，Python 3.12.16。真实官网下载 TS 23.502 V17.15.0（23502-hf0.zip）。
归档 13,004,821 字节；DOCX 13,928,159 字节；SHA256、CRC、逐文件校验成功；重新下载跳过；首次 watch 产生 1 事件，第二次 0。
见 docs/benchmarks/3gpp_smoke_manifest.json。14 项自动化测试通过，其中断点续传测试使用受控响应模拟，Webhook 使用真实 loopback HTTP 请求并测试错误签名和重复投递。未在 Windows 上运行；未连接用户本地 free5GC，也未启动长期订阅服务或外部 webhook。
