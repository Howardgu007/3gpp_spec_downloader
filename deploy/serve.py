"""Run the existing read-only MCP application on the container interface."""

import logging
import os
from pathlib import Path

import uvicorn

from spec_rag.mcp_server import create_app


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    root = Path(os.environ["SPEC_DATA_ROOT"])
    port = int(os.environ["SPEC_MCP_PORT"])
    uvicorn.run(create_app(root, port=port), host="0.0.0.0", port=port, proxy_headers=False)
