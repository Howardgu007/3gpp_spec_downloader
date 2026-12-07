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
