# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Running the project

```bash
# Install dependencies
pip install -r requirements.txt

# Authenticate with Strava (only if using Strava; one-time, saves tokens to .tokens.json)
python auth.py

# Run the Telegram bot
python bot.py

# Run the CLI interface (--source garmin|strava and --model claude|qwen are optional)
python cli.py
```

There are no tests or linting configurations in this project.

## Environment variables

Copy `.env.example` to `.env`. Required variables:

- `ANTHROPIC_API_KEY` — Anthropic console
- `GARMIN_API_KEY` and/or `STRAVA_CLIENT_ID` + `STRAVA_CLIENT_SECRET` — at least one data source
- `DEFAULT_SOURCE` — `garmin` or `strava` (optional; otherwise Strava if set up, else Garmin)
- `OLLAMA_BASE_URL` + `OLLAMA_MODEL` — self-hosted Qwen in Ollama (optional; both needed)
- `DEFAULT_MODEL` — `claude` or `qwen` (optional; otherwise Claude)
- `TELEGRAM_BOT_TOKEN` / `TELEGRAM_ALLOWED_USER_ID` — for bot mode only
- `DATABASE_URL` — PostgreSQL connection string (optional; falls back to in-memory)

On Railway (no `.tokens.json`), set `STRAVA_ACCESS_TOKEN`, `STRAVA_REFRESH_TOKEN`, and `STRAVA_TOKEN_EXPIRES_AT` as env vars instead.

## Architecture

Two entry points share the same core logic:

- **`bot.py`** — Telegram bot; creates a single `CoachSession` at startup, routes Telegram messages to `coach.agent.CoachSession.chat(chat_id, message)`. Supports `/source` and `/model` (inline buttons), `/reset`, `/memory`, `/clearmemory` commands.
- **`cli.py`** — local interactive REPL; runs a standalone agentic loop directly (no `CoachSession`; no DB persistence, no memory tool).

### CoachSession (`coach/agent.py`)

The core class used by the bot. It owns:
- One persistent MCP subprocess per configured source (`strava_mcp/server.py`, `garmin_mcp/server.py`, over stdio) shared across all chats. Each runs in its own task (`_run_server`) because MCP contexts must be closed by the task that opened them; a source that fails to start is skipped
- The data source per chat (`get_source` / `set_source`). Switching clears history, because activity IDs differ between sources, but keeps memory
- The language model per chat (`get_model` / `set_model`). Switching keeps history and memory
- Per-chat in-memory history (`_histories`) and athlete facts (`_memories`), both lazy-loaded from PostgreSQL on first message
- A `save_memory` tool defined inline (not in the MCP server) that persists athlete facts to DB

`chat()` drives an agentic loop: send messages → if `tool_use`, call the MCP tool → append result → repeat until `end_turn`. History is only updated once there is a reply, so a failed message leaves no half-finished exchange behind.

### Models (`coach/models.py`)

`create_message(model, ...)` sends a request to Claude or to Qwen, for both the bot and the CLI. Ollama has an Anthropic-compatible API, so both use the `anthropic` client and one message format. For Qwen it removes `cache_control`, turns thinking off and uses a long timeout. `content_to_dicts()` drops thinking blocks, so history written by one model is valid for the other. There is no automatic fallback from Qwen to Claude, because that would send the athlete's data to Anthropic without being asked.

### Token management

History trimming happens in two passes before every API call:
1. **`_truncate()`** — caps message count at `_MAX_HISTORY` (10) and total serialised size at `_MAX_HISTORY_CHARS` (40 000), always removing oldest pairs
2. **`_compress_old_tool_results()`** — replaces tool result content in messages older than `_KEEP_FULL_TOOL_RESULTS` (6) with `[data used above]`

Tool results from the MCP server are also truncated to `_MAX_TOOL_RESULT_CHARS` (3000) on receipt.

**Prompt caching** (Claude only) is applied to two layers:
- The static `SYSTEM_PROMPT` plus the active source's `SOURCE_PROMPTS` section in `coach/prompts.py` — cached with `cache_control: ephemeral`
- The last tool definition in the tools list — cached so the full tool list (which is static per session) is reused across calls

### MCP servers (`strava_mcp/server.py`, `garmin_mcp/server.py`)

Use FastMCP to expose each API as tools. Run as subprocesses — **stdout is reserved for the MCP protocol; never add `print()` calls here**. Use `sys.stderr` for logging. Weather comes from the shared `weather.py`.

In the Strava server, response fields are filtered via `_ACTIVITY_KEEP` / `_ACTIVITY_SUMMARY_KEEP` / `_BEST_EFFORT_KEEP` sets to strip coaching-irrelevant data (map polylines, social counts, segment efforts) before returning to Claude.

Garmin specifics:
- Auth: `GARMIN_API_KEY` is exchanged for a 24-hour token, returned as a plain-text JWT and kept in memory only
- No lap endpoint: `fit.py` reads laps from the downloaded FIT file, in memory
- Zone times and fastest splits only exist in the activity search response, so `get_activity` also searches that day
- Lists are returned as `{"columns", "rows"}` tables to fit within `_MAX_TOOL_RESULT_CHARS`
- Weight is returned in grams, although Garmin documents kilograms

### Database (`db.py`)

`asyncpg`-based pool. Three tables: `chat_history` (JSONB messages per chat_id, including tool results), `user_memory` (JSONB facts list per chat_id) and `chat_settings` (data source and language model per chat_id). All functions are no-ops if `DATABASE_URL` is not set — the bot falls back to the in-memory dicts on `CoachSession`. Tables are created on `init_pool()` at startup.

### Token/config (`config.py`)

`available_sources()` lists the sources that are fully set up, and `available_models()` the language models. `Config` loads Strava tokens from `.tokens.json` first, then falls back to env vars. `update_tokens()` writes back to `.tokens.json` (used by `auth.py` after OAuth and by the Strava client after token refresh).
