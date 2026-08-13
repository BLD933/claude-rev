# g4f (gpt4free v8.1.2) Performance Findings

Date: 2026-08-13
Install: `/home/bld/.local/lib/python3.14/site-packages/g4f`
Server on port 1337: `python -m g4f --port 1337 --debug` (PID 312977 at time of testing)

## Summary

- `/v1/models` is fast (15ms). Model map loading is not a bottleneck.
- The only working free path is `openai-fast` → Pollinations, ~0.4s/request.
- Most other models fail fast (401/500) because they need auth cookies or pass a Cloudflare challenge.
- The ~0.4s floor is ~50-60% TCP/TLS + HTTP session creation **per request** (no session reuse), plus provider auto-selection churn.
- Providers that launch a browser (zendriver/CDP) cost seconds per request.

## Benchmark results

### curl vs API server (localhost:1337)

| Endpoint / model | Result | Latency |
|---|---|---|
| `GET /v1/models` | 200, 270 models | 15ms |
| `deepseek-chat` | 401 | 32ms |
| `deepseek-v3` | 500 | 14ms |
| `phind-ai` | 500 (Cloudflare 403) | 4.4s |
| `qwen` | 500 (Cloudflare captcha) | 445ms |
| `openai-fast` (Pollinations) | **200** | 637ms |
| `pollinations` | 500 | 348ms |

### Python AsyncClient (Pollinations / openai-fast)

- Single request: 0.37-0.41s (range 0.35-0.55s across 10 sequential).
- 10 concurrent on one client: 0.9-1.0s direct provider, 1.3-1.5s default client.
- 20 concurrent: 1.8s.
- 5 sequential: ~1.9-2.3s (per-request ~0.4s each).

### Raw network layer (no g4f, same Pollinations endpoint)

- `curl_cffi.AsyncSession` fresh session: 0.44s first, 0.31s, 0.26s after warmup (avg 0.30s over 5).
- `curl_cffi` reused session steady-state: 0.17-0.29s/request.
- `aiohttp.ClientSession` fresh: 0.55s; reused: 0.23s/request after warmup.

Conclusion: connection setup (TCP+TLS+pool init) costs ~0.2-0.3s of the ~0.4s total for the working provider.

## Root causes

1. **No persistent HTTP session.** Nearly every provider opens a fresh `ClientSession`/`StreamSession` per request via `async with ... as session:`. Each is a new TCP+TLS handshake + new connection pool.
   - `Pollinations.py`: lines 455 (image), 549 (text).
   - `DeepSeek.py`: **5 separate `StreamSession` blocks** per request (PoW challenge, chat-session create, file upload, completion, delete).
   - `OpenaiTemplate.py`, `Qwen.py`, `PhindAi.py`, `Perplexity.py`, and ~40 others: same pattern.
   - `g4f/requests/curl_cffi.py` `StreamSession` wraps `curl_cffi.AsyncSession`; `g4f/requests/aiohttp.py` `StreamSession` wraps `aiohttp.ClientSession` — both created/destroyed per call.

2. **Browser/CDP per request** for many providers. `get_args_from_nodriver` / `get_args_from_cdp` / `get_nodriver_session` are called inside request paths for Copilot, Gemini, Grok, Qwen, DeepInfra, Cloudflare, LMArena, HuggingChat, HailuoAI, ElevenLabs, GoogleSearch, etc. This launches a headless browser, waits for the challenge, harvests cookies → seconds per request. `get_nodriver` lock-file serialization (`/tmp/.../.browser_is_open`) adds sleeps.

3. **Sequential retry/rotation.** `retry_provider.py` `RotatedProvider`/`IterListProvider` try providers one at a time and re-run on failure — each failed provider burns full session/browser setup before the next is tried. No parallel fallback, no connection reuse across retries.

4. **Auth-gated providers fail fast but noisy.** DeepSeek requires HAR cookies / `authorization` (`needs_auth/DeepSeek.py`). `AnyProvider` shuffles provider list → MissingAuthError churn.

## What is NOT the bottleneck

- `/v1/models` loading (15ms).
- API server itself (singleton `self.client = AsyncClient()` created once).
- g4f request-handling overhead after connection reuse (remaining ~0.2s is provider network latency).

## Possible fixes (not implemented)

1. Share one persistent `curl_cffi.AsyncSession` / `aiohttp.ClientSession` per provider across requests.
2. Share a single persistent nodriver/CDP browser session across requests.
3. Run provider fallback concurrently rather than sequentially.
4. Pin the server to Pollinations (`openai-fast`) to skip AnyProvider churn.
5. Supply DeepSeek HAR cookies to make the deepseek model work.