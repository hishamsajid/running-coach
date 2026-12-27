"""Reusable coaching session — wraps the MCP connections and the language model.

One session can serve multiple chats (e.g. a Telegram bot) by maintaining
per-chat conversation history. One MCP subprocess per data source (Strava,
Garmin) stays alive for the lifetime of the session, and each chat uses one.
"""
import asyncio
import json
import logging
import os
import sys
from pathlib import Path

from anthropic import RateLimitError
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import db
from coach.models import content_to_dicts, create_message
from coach.prompts import build_cached_system
from config import get_config

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).parent.parent

# Keep at most this many messages in history to avoid token bloat.
# Tool call pairs (assistant + user) are always kept together, so this
# should be an even number. ~10 messages ≈ 5 back-and-forth exchanges.
_MAX_HISTORY = 10

# Secondary guard: drop oldest pairs if total serialised history exceeds this.
# 40 000 chars ≈ 10 000 tokens, leaving headroom for system prompt, tools, and
# the new user message within the model's context window.
_MAX_HISTORY_CHARS = 40_000

# Truncate large tool results to keep token counts under control.
# Activity API responses can be very large JSON blobs.
_MAX_TOOL_RESULT_CHARS = 3000

# Tool results older than this many recent messages are compressed to a
# placeholder before sending to the API. Claude has already synthesised
# older results into its replies — the raw JSON is no longer needed.
_KEEP_FULL_TOOL_RESULTS = 6

# Seconds to wait for an MCP server to start before giving up on that source
_SERVER_START_TIMEOUT = 60

_SAVE_MEMORY_TOOL = {
    "name": "save_memory",
    "description": (
        "Save an important fact about this athlete to long-term memory. "
        "Call this when the athlete mentions something worth remembering across conversations: "
        "goals, race targets, injury history, training preferences, schedule constraints, "
        "personal bests, or measurement preference (metric/imperial). "
        "Do not save generic training advice — only athlete-specific facts."
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "fact": {
                "type": "string",
                "description": "A concise fact to remember, e.g. 'Training for Berlin Marathon in September 2026'",
            }
        },
        "required": ["fact"],
    },
}


def _truncate(messages: list) -> list:
    """Drop oldest messages when history exceeds limits, keeping pairs intact.

    Applies two limits in order:
    1. Message count (_MAX_HISTORY) — a fast ceiling on round-trips.
    2. Total serialised size (_MAX_HISTORY_CHARS) — guards against a small
       number of tool-heavy messages that are individually large.
    Pairs are always removed together so tool_use/tool_result blocks stay matched.
    """
    # 1. Message count limit
    if len(messages) > _MAX_HISTORY:
        messages = messages[len(messages) - _MAX_HISTORY:]

    # 2. Character size limit — trim oldest pairs until under budget
    while len(messages) > 2:
        if sum(len(json.dumps(m)) for m in messages) <= _MAX_HISTORY_CHARS:
            break
        messages = messages[2:]

    return messages


def _compress_old_tool_results(messages: list) -> list:
    """Return a copy of messages with old tool results replaced by a placeholder.

    Tool result content for messages older than the last _KEEP_FULL_TOOL_RESULTS
    messages is replaced with '[data used above]'. This reduces tokens sent to
    the API without affecting what is stored in the database. The tool_use /
    tool_result pairing structure required by the Anthropic API is preserved.
    """
    cutoff = len(messages) - _KEEP_FULL_TOOL_RESULTS
    if cutoff <= 0:
        return messages

    result = []
    for i, msg in enumerate(messages):
        if (
            i < cutoff
            and msg["role"] == "user"
            and isinstance(msg["content"], list)
            and any(
                isinstance(b, dict) and b.get("type") == "tool_result"
                for b in msg["content"]
            )
        ):
            compressed_content = [
                {**b, "content": "[data used above]"}
                if isinstance(b, dict) and b.get("type") == "tool_result"
                else b
                for b in msg["content"]
            ]
            result.append({**msg, "content": compressed_content})
        else:
            result.append(msg)
    return result


def _serialize_messages(messages: list) -> list:
    """Convert Anthropic SDK content blocks to plain dicts for JSON storage."""
    result = []
    for msg in messages:
        content = msg["content"]
        if isinstance(content, list):
            content = [
                block.model_dump() if hasattr(block, "model_dump") else block
                for block in content
            ]
        result.append({"role": msg["role"], "content": content})
    return result


class CoachSession:
    def __init__(self):
        self._sessions: dict[str, ClientSession] = {}  # keyed by data source
        self._tools: dict[str, list[dict]] = {}  # keyed by data source
        self._sources: dict[int, str | None] = {}  # chosen source per chat
        self._models: dict[int, str | None] = {}  # chosen language model per chat
        self._histories: dict[int, list] = {}
        self._memories: dict[int, list[str]] = {}
        self._server_tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Event()

    def _build_system(self, chat_id: int, source: str) -> list:
        """Build the system prompt, injecting today's date and known facts about the athlete."""
        from datetime import date
        today = date.today().strftime("%A %Y-%m-%d")
        facts = self._memories.get(chat_id, [])
        extra_parts = [f"Today's date is {today}."]
        if facts:
            facts_text = "\n".join(f"- {f}" for f in facts)
            extra_parts.append(f"\nWhat you already know about this athlete:\n{facts_text}")
        return build_cached_system(source, "\n".join(extra_parts))

    async def _handle_save_memory(self, chat_id: int, fact: str) -> str:
        """Persist a new memory fact and return a confirmation."""
        existing = self._memories.get(chat_id, [])
        updated = existing + [fact]
        self._memories[chat_id] = updated
        try:
            await db.save_memory(chat_id, updated)
        except Exception:
            pass  # in-memory update already applied; DB failure is non-fatal
        return json.dumps({"saved": fact})

    async def start(self):
        """Start one MCP server subprocess per configured data source.

        A source that fails to start is logged and skipped, so the bot still
        works with the others.
        """
        loop = asyncio.get_running_loop()
        ready = []
        for source in get_config().available_sources():
            started = loop.create_future()
            ready.append(started)
            self._server_tasks.append(
                asyncio.create_task(self._run_server(source, started))
            )
        await asyncio.gather(*ready)
        if not self._sessions:
            await self.stop()
            raise RuntimeError("No data source could be started")

    async def _run_server(self, source: str, started: asyncio.Future):
        """Own one MCP subprocess from start to stop.

        The MCP contexts must be closed by the task that opened them, so each
        server lives in its own task until stop() is called.
        """
        server_params = StdioServerParameters(
            command=sys.executable,
            args=[str(PROJECT_ROOT / f"{source}_mcp" / "server.py")],
            env=os.environ.copy(),
        )
        try:
            async with (
                stdio_client(server_params) as (read, write),
                ClientSession(read, write) as session,
            ):
                async with asyncio.timeout(_SERVER_START_TIMEOUT):
                    await session.initialize()
                    tools_result = await session.list_tools()
                self._tools[source] = self._build_tools(tools_result.tools)
                self._sessions[source] = session
                logger.info("%s MCP server ready", source)
                started.set_result(None)
                await self._stopping.wait()
        except Exception:
            logger.exception("%s MCP server failed", source)
        finally:
            self._sessions.pop(source, None)
            if not started.done():
                started.set_result(None)

    @staticmethod
    def _build_tools(mcp_tools: list) -> list[dict]:
        """Convert MCP tool definitions to the Anthropic format and add save_memory."""
        tools = [
            {
                "name": tool.name,
                "description": tool.description,
                "input_schema": tool.inputSchema,
            }
            for tool in mcp_tools
        ]
        # Mark the last tool as a cache breakpoint so the entire tools list is
        # cached.  Tool definitions are static for the lifetime of the session
        # and can be 1 500–3 000 tokens — caching them saves cost on every call.
        return tools + [{**_SAVE_MEMORY_TOOL, "cache_control": {"type": "ephemeral"}}]

    async def stop(self):
        """Shut down the MCP server subprocesses."""
        self._stopping.set()
        await asyncio.gather(*self._server_tasks)

    def available_sources(self) -> list[str]:
        """Return the data sources that are running, in a stable order."""
        return [s for s in get_config().available_sources() if s in self._sessions]

    async def get_source(self, chat_id: int) -> str:
        """Return the chat's data source, or the default if unset or unavailable."""
        if chat_id not in self._sources:
            try:
                self._sources[chat_id] = await db.load_source(chat_id)
            except Exception:
                logger.exception("Could not load the data source for chat %s", chat_id)
        available = self.available_sources()
        if not available:
            raise RuntimeError("No data source is running")
        for source in (self._sources.get(chat_id), get_config().default_source()):
            if source in available:
                return source
        return available[0]

    async def set_source(self, chat_id: int, source: str) -> bool:
        """Switch the chat's data source. Returns False if it was already active.

        Switching clears the conversation, because activity IDs and data from one
        source are meaningless in the other. Athlete memory is kept.
        """
        if source not in self.available_sources():
            raise ValueError(f"Data source not available: {source}")
        changed = source != await self.get_source(chat_id)
        self._sources[chat_id] = source
        if changed:
            # An empty list, not a removed entry, so old history is never reloaded
            self._histories[chat_id] = []
        try:
            await db.save_source(chat_id, source)
            if changed:
                await db.clear_history(chat_id)
        except Exception:
            # The in-memory switch already applies; it just may not survive a restart
            logger.exception("Could not save the data source for chat %s", chat_id)
        return changed

    def available_models(self) -> list[str]:
        """Return the language models that are configured."""
        return get_config().available_models()

    async def get_model(self, chat_id: int) -> str:
        """Return the chat's language model, or the default if unset or unavailable."""
        if chat_id not in self._models:
            try:
                self._models[chat_id] = await db.load_model(chat_id)
            except Exception:
                logger.exception("Could not load the model for chat %s", chat_id)
        model = self._models.get(chat_id)
        return model if model in self.available_models() else get_config().default_model()

    async def set_model(self, chat_id: int, model: str) -> bool:
        """Switch the chat's language model. Returns False if it was already active.

        The conversation is kept, so the new model continues where the last one
        left off and is sent the recent history with the next message.
        """
        if model not in self.available_models():
            raise ValueError(f"Model not available: {model}")
        changed = model != await self.get_model(chat_id)
        self._models[chat_id] = model
        try:
            await db.save_model(chat_id, model)
        except Exception:
            # The in-memory switch already applies; it just may not survive a restart
            logger.exception("Could not save the model for chat %s", chat_id)
        return changed

    async def _load_chat(self, chat_id: int):
        """Load history and memory from the database if not already in memory.

        They are loaded independently: clearing the history must not discard the
        athlete facts, which only exist in memory when there is no database.
        """
        for cache, load in (
            (self._histories, db.load_history),
            (self._memories, db.load_memory),
        ):
            if chat_id not in cache:
                try:
                    cache[chat_id] = await load(chat_id)
                except Exception:
                    cache[chat_id] = []

    async def chat(self, chat_id: int, user_message: str) -> str:
        """Process one user message and return the coach's reply.

        History is loaded from the database on first message per chat (falling
        back to in-memory if DB is unavailable), then persisted after each reply.
        The history is only updated once there is a reply, so a failed message
        never leaves a half-finished exchange behind.
        """
        await self._load_chat(chat_id)
        source = await self.get_source(chat_id)
        model = await self.get_model(chat_id)

        messages = _truncate(
            self._histories[chat_id] + [{"role": "user", "content": user_message}]
        )

        while True:
            for attempt in range(3):
                try:
                    api_messages = _compress_old_tool_results(messages)
                    response = await create_message(
                        model,
                        system=self._build_system(chat_id, source),
                        tools=self._tools[source],
                        messages=api_messages,
                    )
                    break
                except RateLimitError:
                    if attempt == 2:
                        raise
                    await asyncio.sleep(30 * (attempt + 1))
            else:
                raise RuntimeError("Exhausted retries")

            u = response.usage
            logger.info(
                "tokens chat_id=%s model=%s in=%d out=%d cache_write=%d cache_read=%d",
                chat_id,
                model,
                u.input_tokens,
                u.output_tokens,
                getattr(u, "cache_creation_input_tokens", 0) or 0,
                getattr(u, "cache_read_input_tokens", 0) or 0,
            )

            if response.stop_reason == "end_turn":
                text = next(
                    (b.text for b in response.content if b.type == "text"), ""
                )
                if not text:
                    return ""
                messages.append(
                    {"role": "assistant", "content": content_to_dicts(response.content)}
                )
                self._histories[chat_id] = messages
                try:
                    await db.save_history(chat_id, _serialize_messages(messages))
                except Exception:
                    pass
                return text

            elif response.stop_reason == "tool_use":
                messages.append(
                    {"role": "assistant", "content": content_to_dicts(response.content)}
                )
                tool_results = []

                for block in response.content:
                    if block.type == "tool_use":
                        try:
                            if block.name == "save_memory":
                                content = await self._handle_save_memory(
                                    chat_id, block.input.get("fact", "")
                                )
                            else:
                                result = await self._sessions[source].call_tool(
                                    block.name, block.input
                                )
                                content = result.content[0].text if result.content else "{}"
                                if len(content) > _MAX_TOOL_RESULT_CHARS:
                                    content = content[:_MAX_TOOL_RESULT_CHARS] + "\n... [truncated]"
                        except Exception as e:
                            content = json.dumps({"error": str(e)})

                        tool_results.append(
                            {
                                "type": "tool_result",
                                "tool_use_id": block.id,
                                "content": content,
                            }
                        )

                messages.append({"role": "user", "content": tool_results})

            else:
                logger.warning("%s stopped early: %s", model, response.stop_reason)
                return ""

    async def clear_history(self, chat_id: int):
        """Reset the conversation history for a chat."""
        self._histories.pop(chat_id, None)
        await db.clear_history(chat_id)

    async def get_memory(self, chat_id: int) -> list[str]:
        """Return the stored facts for a chat, loading them if needed."""
        await self._load_chat(chat_id)
        return self._memories.get(chat_id, [])

    async def clear_memory(self, chat_id: int):
        """Wipe all stored facts for a chat."""
        self._memories.pop(chat_id, None)
        await db.clear_memory(chat_id)
