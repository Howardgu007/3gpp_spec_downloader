FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    SPEC_DATA_ROOT=/var/lib/spec-sync \
    SPEC_MCP_PORT=8765
WORKDIR /app

COPY 5GC_Agent_3GPP_SpecSync_v0.1/requirements-mcp.txt .
RUN python -m pip install --no-cache-dir -r requirements-mcp.txt \
    && python -c "import sqlite3; sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE probe USING fts5(content)')" \
    && install -d -m 0750 -o 10001 -g 10001 /var/lib/spec-sync/data

COPY 5GC_Agent_3GPP_SpecSync_v0.1/ingestion/ ./ingestion/
COPY 5GC_Agent_3GPP_SpecSync_v0.1/spec_rag/ ./spec_rag/
COPY 5GC_Agent_3GPP_SpecSync_v0.1/tests/ ./tests/
COPY 5GC_Agent_3GPP_SpecSync_v0.1/docs/benchmarks/3gpp_smoke_manifest.json ./docs/benchmarks/
COPY deploy/ ./deploy/

USER 10001:10001
CMD ["python", "-m", "deploy.serve"]
