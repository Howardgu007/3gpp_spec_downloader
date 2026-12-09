# 3GPP Spec Downloader & Clause Retrieval

从 3GPP 官方归档下载指定 Release 和版本的规范，校验并解压 ZIP，将 DOCX 建成可按版本查询的条款索引。检索结果返回条款号、原文摘录和归档地址，便于在分析 5G 核心网流程时回查证据。

**已验证的示例**是在 WSL 上下载 TS 23.502 V17.15.0，生成 **859 条索引记录**，精确检索到 **4.2.2.2.2 General Registration**。

## 快速开始

需要 Python 3.10+，其 SQLite 需要支持 FTS5。下载和 CLI 检索使用 Python 标准库，MCP 服务使用独立依赖。以下命令适用于 Linux 和 WSL，首次下载需要访问 3GPP 官方归档。

在包含本 README 的仓库根目录运行。源码保留在仓库中，下载文件和索引写入用户数据目录。

```bash
cd 5GC_Agent_3GPP_SpecSync_v0.1
data_root="$HOME/.local/share/3gpp-rag"

python3 -m ingestion.download_specs --root "$data_root" download \
  --spec 23.502 --release 17 --version 17.15.0 &&
python3 -m spec_rag --root "$data_root" index \
  --spec 23.502 --version 17.15.0 &&
python3 -m spec_rag --root "$data_root" search \
  --spec 23.502 --version 17.15.0 --query '4.2.2.2.2'
```

预期结果包含 `spec_id` = `23.502`、`release` = `17`、`version` = `17.15.0`、`clause` = `4.2.2.2.2` 和 `title` = `General Registration`，并带有 `excerpt`、`source_url`、`document` 和 `document_sha256`。

英文关键词查询示例：

```bash
python3 -m spec_rag --root "$data_root" search \
  --spec 23.502 --version 17.15.0 --query 'registration request' --limit 5
```

## 下载、检索和订阅

| 能力 | 当前实现 |
| --- | --- |
| 归档下载 | 按 Release 或具体版本选择官方 ZIP。支持生成固定版本计划、带校验器的续传、ZIP CRC 检查、安全解压和 SHA256 校验。 |
| 条款索引 | 读取下载清单并复核解压文件，解析有显式编号的 DOCX 标题、正文和简单表格。重建时按规范和版本替换索引，保留其他版本。 |
| 条款检索 | 通过 SQLite FTS5 匹配英文词项，或按完整条款号精确查询。查询须指定规范号及完整版本，或显式选择指定 Release 的活动版本。 |
| 版本订阅 | 轮询指定 Release，归档校验后将版本事件写入 SQLite outbox。可按订阅者投递 HMAC 签名的 Webhook，由 SQLite inbox 按事件 ID 去重。 |
| 自动索引 | Worker 从 inbox 取出版本，核验语料并运行回归，通过后更新活动版本。固定版本检索仍可查询历史版本。 |

| 流程 | 步骤 |
| --- | --- |
| 固定版本检索 | 官方归档 → 下载、校验与解压 → DOCX 和下载清单 → 按版本建立 SQLite FTS5 索引 → 条款查询与引用 |
| 版本订阅 | Release 轮询 → 下载、校验与解压 → 版本事件 outbox → 签名 Webhook → 订阅 inbox |

从快速开始所在目录运行以下命令，可查看可用版本、校验已有下载或检查订阅事件：

```bash
python3 -m ingestion.download_specs --root "$data_root" list \
  --spec 23.502 --release 17
python3 -m ingestion.download_specs --root "$data_root" verify
python3 -m ingestion.spec_watcher --root "$data_root" watch \
  --spec 23.502 --release 17 --once
python3 -m ingestion.spec_watcher --root "$data_root" events
```

watcher 首次运行时选取指定 Release 的最新归档，后续按版本升序处理更新。它与上面的固定版本检索可以各自运行。签名事件成功进入 inbox 后，可在同一数据根目录运行 `worker --once` 批量建索引。活动查询只选择经回归批准的版本。

```bash
python3 -m spec_rag --root "$data_root" worker --once
python3 -m spec_rag --root "$data_root" search \
  --spec 23.502 --release 17 --active --query '4.2.2.2.2'
```

默认提供 TS 23.502 V17.15.0 的用例集。新增版本须有适用的回归用例集。缺少用例集或断言失败时，worker 记录原因并保留原活动版本。修复后可用 `worker --once --retry-event <事件ID>` 重试。

## MCP 查询

在完成上面的索引后，从源码子目录安装服务依赖并启动本地 MCP：

```bash
python3 -m pip install -r requirements-mcp.txt
python3 -m spec_rag.mcp_server --root "$data_root" --port 8765
```

服务地址为 `http://127.0.0.1:8765/mcp`，使用 Streamable HTTP，提供只读工具 `search_3gpp_clauses`。以下为工具参数，固定查询 TS 23.502 V17.15.0 的注册条款：

```json
{"spec_id":"23.502","scope":{"mode":"version","version":"17.15.0"},"query":"4.2.2.2.2","limit":1}
```

用 `{"mode":"active","release":17}` 查询指定 Release 的活动版本。返回值包含 `resolved_version`，每条命中都携带条款号、原文摘录、归档地址及 DOCX SHA-256。现有 [5GC 排障 Agent](https://github.com/Howardgu007/5GC_troubleshooting_agent/tree/master) 使用固定版本取证。

## 目录与数据

| 位置 | 用途 |
| --- | --- |
| `5GC_Agent_3GPP_SpecSync_v0.1/ingestion/` | 下载器、版本 watcher 和 Webhook 接收端 |
| `5GC_Agent_3GPP_SpecSync_v0.1/spec_rag/` | DOCX 条款解析、版本索引和查询 CLI |
| `5GC_Agent_3GPP_SpecSync_v0.1/tests/` | 下载、订阅和条款检索测试 |
| `$data_root/data/raw/3gpp/` | 规范 ZIP 和解压文件 |
| `$data_root/data/manifests/` | 下载清单、事件 outbox 和订阅 inbox |
| `$data_root/data/index/spec_clauses.sqlite3` | 本地条款索引 |

原始规范从官方站点获取。下载件、SQLite 数据库和本地密钥放在运行数据目录或本地环境配置中。

## 测试与验收

在源码子目录执行。全量测试包含真实 HTTP 回环用例，运行环境须允许连接 `127.0.0.1`。

```bash
python3 -m unittest discover -s tests -p test_spec_rag.py -v
python3 -B -m unittest discover -s tests -v
```

在仓库根目录的 WSL 终端启用推送前测试：

```bash
git config --local core.hooksPath .githooks
```

启用后，`git push` 会测试待推送的分支提交。测试失败时推送终止。

- 真实样本使用 TS 23.502 V17.15.0，ZIP 大小为 13,004,821 字节。WSL 验收生成 859 条索引记录，精确查询命中目标条款，DOCX SHA256 与基准清单一致。见[归档基准清单](5GC_Agent_3GPP_SpecSync_v0.1/docs/benchmarks/3gpp_smoke_manifest.json)。
- 三项条款检索测试覆盖引用字段、重复入库、版本隔离，以及校验失败后保留旧索引。见[条款检索说明](5GC_Agent_3GPP_SpecSync_v0.1/docs/SPEC_RAG.md)。
- 归档同步与签名 Webhook 的历史 Linux 验收见[同步验收记录](5GC_Agent_3GPP_SpecSync_v0.1/docs/benchmarks/SPEC_SYNC_TEST_RESULTS.md)。

**自动索引验收**。TS 23.502 V17.15.0 已在 WSL 经签名投递、候选回归和活动查询完成 TC-18。命中目标条款，索引共 859 条。[验收记录](5GC_Agent_3GPP_SpecSync_v0.1/docs/specs/03-3gpp-rag-test-case-spec.md#tc-18-官方样本证据)

## 联合验收与后续工作

| 范围 | 已验证 |
| --- | --- |
| Release 17 条款与 MCP | TS 23.502 V17.15.0 的 859 条验收记录和 TC-18 通过。联合项目已对 14 份 AMF 及周边规范完成本地索引，覆盖 6,043 条 SQLite 记录和 6,897 个向量片段，验收包含 42 项条款回归和 28 次 MCP 固定版及活动版查询。 |
| Release 16 历史版本发布回放 | TS 23.502 V16.18.0 → V16.19.0 使用官方原件和实际 Ollama/Milvus 完成。每版有 700 个条款和 258 条经回读验证的向量。活动版成功切换，固定查询仍可回查 V16.18.0。 |

本服务负责归档订阅、SQLite 索引和 MCP 查询。Ollama/Milvus 向量构建、向量回执门禁及混合检索由 [联合项目](https://github.com/Howardgu007/5GC_troubleshooting_agent/tree/master#replay-an-official-historical-upgrade) 提供。

后续验收包括轮询发现下一次官方新增版本、扩展其他规范的向量自动发布范围，以及用固定问题集比较 FTS5 与混合检索的 Recall@5 和 MRR@5。