"""OpenAI-compatible server harness for claude-rev (claude.ai)."""
import asyncio
import json
import uuid
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel
from typing import List, Optional, Union

from claude_rev.config import resolve_model, DEFAULT_MODEL, MODEL_ALIASES, org_from_jar
from claude_rev.api import load_cookies, send_prompt, get_thread_tail
from claude_rev.tools import send_with_tools
from claude_rev.mcp import MCPManager

app = FastAPI(title="Claude-Rev OpenAI-Compatible Proxy")


def get_cookies_path() -> str:
    return "/tmp/claude-rev-cookies.json"


class Message(BaseModel):
    role: str
    content: Union[str, List[dict]]


class ChatCompletionRequest(BaseModel):
    model: str = "sonnet"
    messages: List[Message]
    stream: Optional[bool] = False
    temperature: Optional[float] = 1.0
    max_tokens: Optional[int] = 4000


@app.get("/v1/models")
async def list_models():
    return {
        "object": "list",
        "data": [
            {"id": "sonnet", "object": "model", "owned_by": "anthropic"},
            {"id": "haiku", "object": "model", "owned_by": "anthropic"},
            {"id": "opus", "object": "model", "owned_by": "anthropic"},
            {"id": "claude-sonnet-4-6", "object": "model", "owned_by": "anthropic"},
            {"id": "claude-haiku-4-5", "object": "model", "owned_by": "anthropic"},
            {"id": "claude-opus-4-7", "object": "model", "owned_by": "anthropic"},
        ]
    }


@app.post("/v1/chat/completions")
async def chat_completions(req: ChatCompletionRequest, request: Request):
    cookies_path = get_cookies_path()
    try:
        cookies = load_cookies(cookies_path)
    except Exception:
        raise HTTPException(status_code=500, detail="Cookie jar not found at /tmp/claude-rev-cookies.json. Run python3 -m claude_rev --refresh first.")

    org = org_from_jar(cookies_path)
    if not org:
        org = cookies.get("lastActiveOrg", "")

    model = resolve_model(req.model)

    # Extract last user prompt
    prompt = "Hello"
    for m in reversed(req.messages):
        if m.role == "user":
            if isinstance(m.content, str):
                prompt = m.content
            elif isinstance(m.content, list):
                prompt = " ".join([c.get("text", "") for c in m.content if isinstance(c, dict)])
            break

    completion_id = f"chatcmpl-{uuid.uuid4()}"

    if not req.stream:
        # Non-streaming call: capture the text stream instead of printing it
        try:
            captured = []
            writer = type("W", (), {
                "write": lambda self, t: captured.append(t),
                "flush": lambda self: None,
            })()
            r = send_prompt(
                cookies=cookies,
                org=org,
                chat_id=None,
                prompt=prompt,
                model=model,
                stream=True,
                auto_refresh=True,
                cookies_path=cookies_path,
                is_new_chat=True,
                writer=writer
            )
            text = "".join(captured) or r.get("text", "")
            return {
                "id": completion_id,
                "object": "chat.completion",
                "created": int(asyncio.get_event_loop().time()),
                "model": req.model,
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": r.get("stop") or "stop"
                }],
                "usage": {
                    "prompt_tokens": r.get("usage", {}).get("in", 0),
                    "completion_tokens": r.get("usage", {}).get("out", 0),
                    "total_tokens": r.get("usage", {}).get("in", 0) + r.get("usage", {}).get("out", 0)
                }
            }
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    # Streaming call via Server-Sent Events (SSE)
    async def event_generator():
        queue = asyncio.Queue()
        loop = asyncio.get_event_loop()

        class StreamCaptureWriter:
            def write(self, text):
                loop.call_soon_threadsafe(queue.put_nowait, text)
            def flush(self):
                pass

        writer = StreamCaptureWriter()

        def background_send():
            try:
                send_prompt(
                    cookies=cookies,
                    org=org,
                    chat_id=None,
                    prompt=prompt,
                    model=model,
                    stream=True,
                    auto_refresh=True,
                    cookies_path=cookies_path,
                    is_new_chat=True,
                    writer=writer
                )
            except Exception as e:
                loop.call_soon_threadsafe(queue.put_nowait, RuntimeError(str(e)))
            finally:
                loop.call_soon_threadsafe(queue.put_nowait, None) # Sentinel

        t = asyncio.get_running_loop().run_in_executor(None, background_send)

        # Send initial chunk
        init_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(asyncio.get_event_loop().time()),
            "model": req.model,
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}, "finish_reason": None}]
        }
        yield f"data: {json.dumps(init_chunk)}\n\n"

        while True:
            item = await queue.get()
            if item is None:
                break
            if isinstance(item, Exception):
                raise item
            chunk = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": int(asyncio.get_event_loop().time()),
                "model": req.model,
                "choices": [{"index": 0, "delta": {"content": item}, "finish_reason": None}]
            }
            yield f"data: {json.dumps(chunk)}\n\n"

        # Final chunk
        final_chunk = {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": int(asyncio.get_event_loop().time()),
            "model": req.model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
        }
        yield f"data: {json.dumps(final_chunk)}\n\n"
        yield "data: [DONE]\n\n"

    return StreamingResponse(event_generator(), media_type="text/event-stream")


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000)
