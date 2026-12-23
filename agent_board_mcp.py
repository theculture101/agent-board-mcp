#!/usr/bin/env python3
"""Drop-in launcher so you can run `python3 /path/to/agent_board_mcp.py` with zero install."""

from agent_board_mcp.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
