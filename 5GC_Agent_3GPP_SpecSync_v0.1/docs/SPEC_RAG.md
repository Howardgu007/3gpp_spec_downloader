# 3GPP 条款检索

从已完成下载的清单中读取指定版本，校验解压文件，再按 DOCX 的显式编号标题建立 SQLite FTS5 索引。索引按规范和版本重建，失败时保留已有版本。

## WSL 快速验证

从 Git 仓库根目录进入源码子目录。运行数据在 WSL 的 HOME 下。

```bash
cd 5GC_Agent_3GPP_SpecSync_v0.1
root="$HOME/.local/share/3gpp-rag"
python3 -m ingestion.download_specs --root "$root" download --spec 23.502 --release 17 --version 17.15.0
python3 -m spec_rag --root "$root" index --spec 23.502 --version 17.15.0
python3 -m spec_rag --root "$root" search --spec 23.502 --version 17.15.0 --query '4.2.2.2.2'
python3 -m spec_rag --root "$root" search --spec 23.502 --version 17.15.0 --query 'registration request'
```

查询返回规范号、Release、版本、条款号、标题、正文摘录、归档 URL 和 DOCX SHA256。索引生成于 `$root/data/index/spec_clauses.sqlite3`。英文关键词采用词项匹配，输入完整条款号时执行精确查找。

## 首版覆盖范围

支持 Word 正文和简单表格中的文本。条款号须出现在标题文本中。Word 自动编号、图片、公式、语义检索和答案生成待后续覆盖。合成 DOCX 回归覆盖引用字段、重复入库、版本隔离及校验失败后保留已有索引。真实 TS 23.502 DOCX 的验收需要在可访问 3GPP 官方归档的环境执行。

```bash
python3 -m unittest discover -s tests -p test_spec_rag.py -v
```

## 本机 MCP 查询（阶段 4A）

服务提供只读工具 `search_3gpp_clauses`，默认入口为 `http://127.0.0.1:8765/mcp`。启动参数 `--root` 指向 worker 使用的数据根目录。依赖单独安装，原有 CLI 可继续使用 Python 标准库运行。

在 WSL 的 `5GC_Agent_3GPP_SpecSync_v0.1` 目录执行。用已完成 TC-18 的数据根目录验证官方样本。

```bash
# 若 Ubuntu 缺少 ensurepip，先安装与系统解释器对应的 venv 包，例如 python3.12-venv。
MCP_VENV="$HOME/.venvs/3gpp-mcp"
python3 -m venv "$MCP_VENV" &&
"$MCP_VENV/bin/python" -m pip install -r requirements-mcp.txt &&
"$MCP_VENV/bin/python" -B -m spec_rag.mcp_server --root "$DATA_ROOT"
```

在第二个终端进入同一目录，使用相同的虚拟环境运行客户端。

```bash
"$HOME/.venvs/3gpp-mcp/bin/python" -B -m spec_rag.mcp_smoke
```

Smoke 使用官方 SDK 和 Streamable HTTP，要求数据根目录的 Release 17 活动版为 `17.15.0`。它验证工具发现、两个版本范围、引用哈希、空结果和错误语义。普通 MCP 客户端可连接同一 URL，调用参数示例如下。

```json
{"spec_id":"23.502","scope":{"mode":"version","version":"17.15.0"},"query":"4.2.2.2.2","limit":1}
```

活动版本范围写为 `{"mode":"active","release":17}`。成功结果的 `structuredContent` 包含 `schema_version`、`spec_id`、`release`、`resolved_version` 和 `hits`。单次调查首次取得活动版后，用返回的完整版本固定后续查询。各命中包含规范号、条款、标题、摘录、官方归档 URL、DOCX 名和 SHA-256。工具错误的调用结果设置 `isError`，正常空结果的 `hits` 为 `[]`。

评审运行命令。

```bash
python3 -B -m unittest discover -s tests -v
python3 -B -m unittest discover -s tests_mcp -v
```

## Docker 本地演示

从仓库根目录在 WSL 运行。需要可用的 Docker Linux 引擎、Docker Compose，以及首次构建和初始化所需的网络。已有本机 MCP 使用 8765 时，可以在启动前设置 `SPEC_MCP_PORT=8766`。

```bash
docker version
docker compose up --build -d --wait --wait-timeout 420 query
docker compose exec -T query python -m spec_rag.mcp_smoke
```

一次性 `bootstrap` 将固定的 TS 23.502 V17.15.0 下载到命名卷，核对 ZIP 和 DOCX 的基准 SHA-256，再通过现有 inbox、worker 和 golden 用例批准。容器重建可复用已校验的索引和归档。镜像构建上下文限定为代码、测试和基准元数据。

`query` 容器以非 root 用户运行，只读挂载同一数据卷。本机入口为 `http://127.0.0.1:8765/mcp`，仅发布查询端口。修改端口后，给 smoke 命令附上 `--url http://127.0.0.1:<端口>/mcp`。独立的公网演示入口将在后续交付，并限制输出字段。

运行容器冒烟。它使用一个独立的 Compose 项目和数据卷，默认宿主端口为 18765，运行结束清理其测试容器和数据卷。测试包含冷启动、查询容器重建、宿主回环访问和候选回归失败保护。

```bash
bash deploy/smoke.sh
```

停止日常演示时使用 `docker compose down`，命名卷会保留。
