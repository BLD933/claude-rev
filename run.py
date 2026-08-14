#!/usr/bin/env python3
"""Run OpenAI-compatible server for claude-rev."""
import os
import uvicorn
from server import app

if __name__ == "__main__":
    port = int(os.environ.get("CLAUDE_REV_PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port)