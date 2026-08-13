#!/usr/bin/env python3
"""Run OpenAI-compatible server for claude-rev."""
import uvicorn
from server import app

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
