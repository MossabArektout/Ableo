"""Start Ableo's MCP server (stdio). AI apps run this file themselves:

    claude mcp add ableo -- <ableo>/.venv/Scripts/python <ableo>/mcp_server

It works from any folder: the AI app starts it inside the developer's project, not inside Ableo's.
"""

import sys
from pathlib import Path

ROOT = str(Path(__file__).resolve().parent.parent)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from mcp_server.server import mcp  # noqa: E402  (needs ROOT on the path)

if __name__ == "__main__":
    mcp.run()
